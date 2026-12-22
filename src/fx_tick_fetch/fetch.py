"""Plan, cap, fetch: making files present in the store without ever downloading twice.

``make_plan`` asks the bucket for sizes (one listing per month, or per year file) and
downloads nothing; a year without a year-level daily file is planned from its month files.
``check_cap`` refuses a plan that is too big. ``execute`` downloads.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import itertools
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from queue import Empty, SimpleQueue
from typing import Any, NoReturn

from .cost import size
from .errors import CapExceeded, FetchError, RemoteError, TooLong
from .layout import Unit, can_be_absent, listing_prefix
from .remote import Remote
from .store import Store

__all__ = [
    "DEFAULT_CAP",
    "DEFAULT_MAX_LISTINGS",
    "MAX_JOBS",
    "Abandoned",
    "Plan",
    "Result",
    "check_cap",
    "execute",
    "make_plan",
]

#: the most one run may download, whatever it was asked for
DEFAULT_CAP = 100 * 1024 * 1024
#: the most listing requests one command makes unless told otherwise: every month since 2003
#: is under 300, so only a range far beyond an instrument's history reaches it
DEFAULT_MAX_LISTINGS = 600
MAX_JOBS = 16


def _poll_for(system: str, python: tuple[int, int]) -> float:
    """How long the wait for a download to end lasts before it looks up, in seconds. On
    Windows before Python 3.14 that wait does not see Ctrl-C: the key is acted on only when
    the wait comes back, so there it comes back sooner than two key presses follow each
    other."""
    return 0.1 if system == "nt" and python < (3, 14) else 0.5


_POLL = _poll_for(os.name, sys.version_info[:2])
Progress = Callable[[int, int, int], None]
#: what a worker reports for a download: the file's ETag, and its bytes or its failure
_Ended = SimpleQueue[tuple[str, int | BaseException]]
#: the files to fetch in place of one the bucket does not have (none: an empty list)
Instead = Callable[[Unit], Sequence[Unit]]


#: two interrupts closer together than this, in seconds, are one key press: a wrapper that
#: passes the signal on (``timeout --foreground``) delivers every Ctrl-C twice
_SAME_PRESS = 0.2
#: gives the run up: it is told the failure nobody has reported yet, if one started the
#: wait, and how many downloads are in flight. It must end the process, not return
Abandon = Callable[[Exception | None, int], NoReturn]


class Abandoned(KeyboardInterrupt):
    """An interrupt while the downloads in flight were being finished. Their threads are
    still running and can still write to the store: whoever catches this must end the
    process without leaving ``store.exclusive()`` first.

    ``failure`` is the error that started the wait, when it was a failed download and not
    an interrupt: nobody has reported it yet. ``dropped`` is how many downloads were still
    in flight."""

    def __init__(self, failure: Exception | None = None, dropped: int = 0) -> None:
        super().__init__()
        self.failure = failure
        self.dropped = dropped


class _Interrupt(KeyboardInterrupt):
    """A Ctrl-C that ``_Watch`` took as a signal: ``execute`` raises it where it is safe."""


class _Watch:
    """Takes Ctrl-C as a signal while downloads run in parallel, so that none is raised at
    a line that cannot bear it. Python raises an interrupt between any two instructions of
    the main thread, also in the very lines that are dealing with the one before: no
    ``except`` can be made safe against that.

    The first Ctrl-C calls ``wake``: the loop stops handing out and finishes what is in
    flight. A later one, or the first after a failure has stopped the run, calls
    ``abandon``, which ends the process. Nothing is installed without ``abandon``, outside
    the main thread (no interrupt is raised anywhere else), or when the program that
    called has its own way with Ctrl-C, or ignores it."""

    def __init__(
        self, abandon: Abandon | None, wake: Callable[[], None], flying: Callable[[], int]
    ) -> None:
        self.abandon = abandon
        self.wake = wake
        self.flying = flying
        #: the failure that stopped the run, if one did: nobody has reported it yet
        self.failure: Exception | None = None
        #: when the first Ctrl-C was taken
        self.first: float | None = None
        self.leaving = False
        self.before: Any = None

    def __enter__(self) -> _Watch:
        if (
            self.abandon is not None
            and threading.current_thread() is threading.main_thread()
            and signal.getsignal(signal.SIGINT) is signal.default_int_handler
        ):
            self.before = signal.signal(signal.SIGINT, self._interrupted)

        return self

    def __exit__(self, *exc: object) -> None:
        if self.before is not None:
            signal.signal(signal.SIGINT, self.before)
        if exc[0] is None and self.first is not None:
            # it arrived as the last download ended: everything is stored, and the run was
            # interrupted all the same
            raise KeyboardInterrupt

    def stopped_by(self, cause: BaseException) -> None:
        if isinstance(cause, Exception):
            self.failure = cause
        elif self.first is None:  # an interrupt that came as an exception: the first key press
            self.first = time.monotonic()

    def _interrupted(self, signum: int, frame: object) -> None:
        now = time.monotonic()
        # Python takes a signal between two calls, also while this very handler runs. From
        # here to the line that claims the signal (`first` or `leaving` is set) nothing is
        # called, so no second run of the handler can decide on the same state: a wrapper's
        # copy of the signal, some microseconds later, was taken for a second key press
        first, give_up = self.first, self.abandon
        if self.leaving or give_up is None or (first is not None and now - first < _SAME_PRESS):
            return
        if first is None and self.failure is None:
            self.first = now
            self.wake()
            return
        self.leaving = True
        give_up(self.failure, self.flying())


@dataclass
class Plan:
    """What a run would do. Nothing in it has been downloaded or recorded."""

    units: list[Unit]
    have: list[Unit] = field(default_factory=list)
    known_absent: list[Unit] = field(default_factory=list)
    #: (unit, size, etag) for every file the bucket lists that the store lacks
    fetch: list[tuple[Unit, int, str]] = field(default_factory=list)
    #: files the store lacks and the bucket does not list
    missing: list[Unit] = field(default_factory=list)
    #: files the bucket does not have whose data other files hold (``instead``): those of
    #: which at least one such file is held or to download
    replaced: list[Unit] = field(default_factory=list)
    list_requests: int = 0

    @property
    def bytes(self) -> int:
        return sum(size for _, size, _ in self.fetch)


@dataclass
class Result:
    downloaded: int = 0
    bytes: int = 0
    #: files the bucket lacked, now recorded as absent (a weekend, a holiday)
    recorded_absent: int = 0
    #: files the bucket lacked that are too new to be called absent
    not_yet_published: int = 0
    #: files whose ETag is a multipart one: their size was checked, their content could not be
    unverified: int = 0


def etag_ok(data: bytes, etag: str) -> bool:
    """A single-part object's ETag is the MD5 of its bytes. Multipart ETags (a '-') are not."""
    return "-" in etag or hashlib.md5(data, usedforsecurity=False).hexdigest() == etag


def make_plan(
    units: Sequence[Unit],
    remote: Remote,
    store: Store,
    refetch_absent: bool = False,
    max_listings: int | None = None,
    instead: Instead | None = None,
    listing: Callable[[int], None] | None = None,
) -> Plan:
    """Sort the units into held, known absent and to-fetch, asking the bucket for sizes.

    One listing per month (or per year-level file) covers every unit in it, so the total is
    known before a single file is downloaded. The listings are requests too: with
    ``max_listings`` a plan that could need more of them is refused before the first is made.
    The first listing that comes back empty is followed by one that asks which years the
    instrument has: with none the instrument does not exist, and nothing more is asked
    about a year it lacks: its files are not in the bucket (a misspelled name, or a range
    that starts before the instrument does, costs two requests instead of one for each
    month).

    ``instead`` names the files that hold the same data as a unit the bucket does not have
    (``layout.month_files``: the months of a year without a year-level daily file). They are
    planned, and listed, only for such a unit. ``listing`` is told how many listings are
    about to be made, before the first: a long range is silent for a while otherwise.
    """
    plan = Plan(units=list(units))
    todo = _sort(plan, plan.units, store, refetch_absent)
    spare: dict[str, list[Unit]] = {}

    if instead:
        for u in (*todo, *plan.known_absent):
            if subs := list(instead(u)):
                spare[u.key] = subs
    prefixes = {listing_prefix(u.key) for u in todo}
    # the most the plan can need: every year file asked for and, were none there, the months
    most = prefixes | {
        listing_prefix(s.key)
        for subs in spare.values()
        for s in subs
        if _wanted(store.state(s.key), refetch_absent)
    }
    # and one more, which asks which years the instrument has: made when a listing comes
    # back empty, or when the months stand in for a year file
    ceiling = len(most) + bool(most)
    if max_listings is not None and ceiling > max_listings:
        raise CapExceeded(
            f"this needs up to {ceiling:,} listing requests (one for each month, or year-level "
            f"file, of the range that is not held yet, and one for the instrument's years), "
            f"over the limit of {max_listings:,}: nothing was requested. Narrow the "
            f"range, or raise --max-listings if you mean it"
        )
    asked = _Listings(remote, plan)
    listed: dict[str, tuple[int, str]] = {}
    if listing and prefixes:
        listing(len(prefixes))

    for prefix in sorted(prefixes):
        listed.update(asked.under(prefix))
    _place(plan, todo, listed)
    # a unit the bucket does not have: plan the files that hold the same data
    plan.replaced = [u for u in (*plan.missing, *plan.known_absent) if u.key in spare]
    subs = list({s.key: s for u in plan.replaced for s in spare[u.key]}.values())
    plan.units += subs
    sub_todo = _sort(plan, subs, store, refetch_absent)
    if sub_todo:
        # a year the instrument has no folder for (it started later, or stopped before) has
        # no month files either: that is known from one listing, not from one for each month
        asked.years_of(sub_todo)
    more = {p for s in sub_todo if asked.may_have(p := listing_prefix(s.key))} - prefixes
    if listing and more:
        listing(len(more))

    for prefix in sorted(more):
        listed.update(asked.under(prefix))
    _place(plan, sub_todo, listed)
    # said of a year only when its month files have something of the range: a year from
    # before the instrument's start has none, and nothing is "used instead" there
    found = {u.key for u, _, _ in plan.fetch} | {u.key for u in plan.have}
    plan.replaced = [u for u in plan.replaced if any(s.key in found for s in spare[u.key])]

    return plan


def _wanted(state: str | None, refetch_absent: bool) -> bool:
    """True for a file the plan has to ask the bucket about."""
    return state != "have" and (state != "absent" or refetch_absent)


def _sort(plan: Plan, units: Sequence[Unit], store: Store, refetch_absent: bool) -> list[Unit]:
    """File the units the store already answers for; return the ones to ask the bucket about."""
    todo: list[Unit] = []

    for u in units:
        s = store.state(u.key)
        if s == "have":
            plan.have.append(u)
        elif not _wanted(s, refetch_absent):
            plan.known_absent.append(u)
        else:
            todo.append(u)

    return todo


def _place(plan: Plan, todo: Sequence[Unit], listed: dict[str, tuple[int, str]]) -> None:
    for u in todo:
        if u.key in listed:
            size, etag = listed[u.key]
            plan.fetch.append((u, size, etag))
        else:
            plan.missing.append(u)


class _Listings:
    """The listings of one plan, counted. It learns which years an instrument has the first
    time a listing comes back empty, and asks nothing more about a year without a folder."""

    def __init__(self, remote: Remote, plan: Plan) -> None:
        self.remote = remote
        self.plan = plan
        self.years: dict[str, set[str]] = {}

    def under(self, prefix: str) -> dict[str, tuple[int, str]]:
        if not self.may_have(prefix):
            return {}
        self.plan.list_requests += 1
        found = self.remote.list_prefix(prefix)
        for key, (nbytes, _) in found.items():
            # the sizes are added up and held against the cap: one below zero hides a file
            if isinstance(nbytes, bool) or not isinstance(nbytes, int) or nbytes < 0:
                given = f"{nbytes:,}" if type(nbytes) is int else repr(nbytes)
                raise RemoteError(
                    f"LIST {prefix}: the listing gives {key} the size {given}, which no "
                    "file has: that is not an answer of S3's, and nothing was downloaded"
                )
        if not found:
            self._ask_years(prefix.split("/")[0])

        return found

    def may_have(self, key: str) -> bool:
        """False only when the instrument is known to have no folder for the key's year."""
        f, year = key.split("/")[:2]

        return f not in self.years or year in self.years[f]

    def years_of(self, units: Sequence[Unit]) -> None:
        for f in sorted({u.key.split("/")[0] for u in units}):
            self._ask_years(f)

    def _ask_years(self, f: str) -> None:
        if f in self.years:
            return
        self.plan.list_requests += 1
        self.years[f] = set(self.remote.list_dirs(f"{f}/"))
        if not self.years[f]:
            # say so, rather than calling every day of a misspelled instrument 'absent'
            raise FetchError(
                f"the bucket has no instrument folder {f}: `fx-tick-fetch instruments` lists them"
                " (the names are case-sensitive, and a few have lowercase letters)"
            )


def check_cap(plan: Plan, cap_bytes: int) -> None:
    if plan.bytes > cap_bytes:
        n, exact = len(plan.fetch), f"{plan.bytes:,} bytes"
        text = size(plan.bytes)
        raise CapExceeded(
            f"{n:,} file{'s' * (n != 1)} would be {text}"
            + ("" if text == exact else f" ({exact})")
            + f", over the cap of {size(cap_bytes)}: nothing was downloaded (raise --max-mb "
            f"if you mean it)"
        )


def _download(unit: Unit, size: int, etag: str, remote: Remote, store: Store) -> int:
    try:
        data = remote.get(unit.key, max_bytes=size)
    except TooLong:
        raise RemoteError(
            f"{unit.key}: more bytes than the listing said ({size:,}); not kept"
        ) from None
    if len(data) != size or not etag_ok(data, etag):
        raise RemoteError(
            f"{unit.key}: what arrived does not match the bucket's size/ETag; not stored"
        )
    store.store(unit.key, data, etag)

    return len(data)


def execute(
    plan: Plan,
    remote: Remote,
    store: Store,
    jobs: int = 1,
    progress: Progress | None = None,
    today: dt.date | None = None,
    finishing: Callable[[int, BaseException], None] | None = None,
    lost: Callable[[int, BaseException], None] | None = None,
    abandon: Abandon | None = None,
) -> Result:
    """Download a plan that has passed ``check_cap``. The caller holds ``store.exclusive()``.

    A file the bucket lacks is recorded as absent only once it is old enough for that
    (``layout.can_be_absent``); a newer one is simply not published yet and is asked for
    again next time. With ``jobs`` above 1 files
    download in parallel; the cap was checked on the whole plan beforehand, so parallelism
    cannot spend more.

    With ``jobs`` above 1, an interrupt (Ctrl-C) or a failed download stops what has not
    started; the downloads in flight are finished and stored before it is raised again.
    ``finishing`` is first told how many those are and what stopped the run, and ``lost``
    afterwards how many more downloads ended in an error, if any did. With one job an
    interrupt ends the download in flight: nothing of it is kept.

    An interrupt during that wait gives the run up. With ``abandon``, Ctrl-C is taken as a
    signal for as long as downloads run in parallel (see ``_Watch``) and ``abandon`` is
    called from the signal's handler: it must end the process. Without it, or where no
    handler can be installed, the interrupt raises :class:`Abandoned`, which carries the
    failure if one started the wait.
    """
    jobs = max(1, min(jobs, MAX_JOBS))
    result = Result()
    total = len(plan.fetch)

    for u in plan.missing:
        if can_be_absent(u, today):
            store.store_absent(u.key)
            result.recorded_absent += 1
        else:
            result.not_yet_published += 1

    def done(n: int, etag: str) -> None:
        result.downloaded += 1
        result.bytes += n
        result.unverified += "-" in etag
        if progress:
            progress(result.downloaded, total, result.bytes)

    if jobs == 1 or total <= 1:
        for u, nbytes, etag in plan.fetch:
            done(_download(u, nbytes, etag, remote, store), etag)

        return result

    # Two rules make an interrupt safe wherever it lands. Only this thread hands out
    # downloads, one for each that ends, so when it stops nothing waits in a queue. And the
    # workers count themselves, in queues whose operations a signal cannot split: what is
    # in flight is known without a counter of this thread's that an interrupt could skip.
    pool = ThreadPoolExecutor(max_workers=jobs)
    ended: _Ended = SimpleQueue()
    began: SimpleQueue[None] = SimpleQueue()
    over: SimpleQueue[None] = SimpleQueue()
    stopped: list[bool] = []

    def one(u: Unit, size: int, etag: str) -> None:
        began.put(None)
        if stopped:  # stopped while this one was being handed over: ask for nothing
            over.put(None)
            return
        out: int | BaseException
        try:
            out = _download(u, size, etag, remote, store)
        except BaseException as e:  # raised again by the loop below, in its thread
            out = e
        # over before its result can be read: whoever reads a result and then counts what is
        # in flight must not count the download the result came from
        over.put(None)
        ended.put((etag, out))

    def in_flight() -> int:
        # a worker that was handed its file just as the run stopped is counted until it has
        # seen that, and then asks for nothing: one too many for a moment, never one too few
        return began.qsize() - over.qsize()

    watch = _Watch(abandon, lambda: ended.put(("", _Interrupt())), in_flight)
    todo = iter(plan.fetch)
    flying = 0
    with watch:
        try:
            for item in itertools.islice(todo, jobs):
                pool.submit(one, *item)
                flying += 1
            while flying:
                if (got := _next(ended)) is None:
                    continue
                flying -= 1
                etag, out = got
                if isinstance(out, BaseException):
                    raise out
                done(out, etag)
                if (more := next(todo, None)) is not None:
                    pool.submit(one, *more)
                    flying += 1
        except BaseException as e:
            watch.stopped_by(e)
            unsaid: Exception | None = None
            try:
                stopped.append(True)
                try:
                    if finishing:
                        finishing(in_flight(), e)
                except Exception as could_not_say:
                    unsaid = could_not_say
                # the downloads in flight finish and are stored, whatever the callback did.
                # Sleeping, not joining: a Ctrl-C must get through on every system
                while in_flight():
                    time.sleep(0.05)
                pool.shutdown(wait=True)
            except KeyboardInterrupt:
                # only where the watch could not be set up: an interrupt raised by Python,
                # wherever it landed. The caller ends the process
                failure = e if isinstance(e, Exception) else None
                raise Abandoned(failure, in_flight()) from None
            if unsaid is not None:
                raise unsaid from e
            failed = 0
            with contextlib.suppress(Empty):
                while True:
                    left = ended.get_nowait()[1]
                    failed += isinstance(left, BaseException) and not isinstance(left, _Interrupt)
            if failed and lost:
                lost(failed, e)
            raise
        pool.shutdown(wait=True)

    return result


def _next(ended: _Ended) -> tuple[str, int | BaseException] | None:
    """The next download that has ended, or None after ``_POLL`` seconds without one. A wait
    that comes back: on Windows, before Python 3.14, an endless one does not see Ctrl-C
    until a download ends. One completion costs the same however many files are pending."""
    try:
        return ended.get(timeout=_POLL)
    except Empty:
        return None
