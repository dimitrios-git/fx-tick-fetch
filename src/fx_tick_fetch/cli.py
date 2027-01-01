"""Command line: fx-tick-fetch ping | instruments | info | ticks | candles | export | stats |
verify | gaps."""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import functools
import math
import os
import random
import re
import sys
import traceback
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import IO, NoReturn

from . import __version__
from .checks import VerifyResult, gaps, label, plan_refetch, ranges, select_keys, verify
from .cost import estimate, size
from .decode import same_content
from .errors import DecodeError, FetchError, NotFoundError, RemoteError, StoreError
from .export import atomic_text_file, export_csv
from .fetch import (
    DEFAULT_CAP,
    DEFAULT_MAX_LISTINGS,
    MAX_JOBS,
    Abandoned,
    Plan,
    check_cap,
    execute,
    make_plan,
)
from .instruments import history_start, known_scales, list_instruments, scale_of
from .layout import (
    SETTLE_DAYS,
    SIDES,
    TIMEFRAMES,
    Unit,
    folder,
    is_folder,
    month_files,
    settled,
    units,
    utc_today,
    year_file_of,
)
from .remote import Remote, open_remote, without_credentials
from .store import REPLACED, Store, home_expanded

README = "https://github.com/dimitrios-git/fx-tick-fetch#readme"
ISSUES = "https://github.com/dimitrios-git/fx-tick-fetch/issues"
#: the exit code of an error the tool did not expect: its own defect, or a library's. Not 1,
#: which `verify` and `gaps` give when they found something
INTERNAL_ERROR = 70
NOTICE = (
    "Not affiliated with Dukascopy. The data is Dukascopy's: read their terms of use first, "
    f"see the README: {README}"
)
MakeRemote = Callable[[Store], Remote]


def parse_day(s: str) -> dt.date:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", s):  # not \d: that is any script's digits
        raise argparse.ArgumentTypeError(f"{s!r} is not a day: write it YYYY-MM-DD")
    try:
        return dt.datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        raise argparse.ArgumentTypeError(f"{s!r} is not a day of the calendar") from None


#: the largest --max-mb accepted: far beyond any disk, and small enough that the cap in bytes
#: stays a number a float can hold
MAX_MB = 1e12


def dir_arg(s: str) -> Path:
    """--dir: ``Path("")`` is the current directory, which must never become the store."""
    if not s.strip():
        raise argparse.ArgumentTypeError("must not be empty: give the folder for the store")

    return _home_expanded(s)


def _home_expanded(s: str) -> Path:
    """A path as typed, its ``~`` at the start being the home folder also where the shell
    left it standing (``--dir=~/x``)."""
    try:
        return home_expanded(s, "the path")
    except FetchError:
        raise argparse.ArgumentTypeError(
            f"{s!r} starts with a home folder that cannot be found: write the path out "
            "(./~ is a folder named ~ here)"
        ) from None


def out_arg(s: str) -> str:
    """What was typed, not a path yet: ``-`` is standard output, ``./-`` a file of that name."""
    if not s.strip():
        raise argparse.ArgumentTypeError("must not be empty: give a file name")

    return s


def positive_mb(s: str) -> float:
    try:
        v = float(s)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{s!r} is not a number") from None
    if not math.isfinite(v) or not 0 <= v <= MAX_MB:
        raise argparse.ArgumentTypeError(
            f"must be a number of megabytes, 0 to {MAX_MB:,.0f} (a cap, not 'infinite')"
        )

    return v


def jobs_arg(s: str) -> int:
    try:
        v = int(s)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{s!r} is not a whole number") from None
    if not 1 <= v <= MAX_JOBS:
        raise argparse.ArgumentTypeError(f"must be between 1 and {MAX_JOBS}")

    return v


def count_arg(s: str) -> int:
    try:
        v = int(s)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{s!r} is not a whole number") from None
    if v < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")

    return v


def side_arg(s: str) -> str:
    """--side in any case: BID, ASK, both."""
    return "both" if s.lower() == "both" else s.upper()


def files(n: int) -> str:
    return f"{n:,} file" if n == 1 else f"{n:,} files"


def rows(n: int) -> str:
    return f"{n:,} row" if n == 1 else f"{n:,} rows"


def _one_or_more(n: int) -> tuple[str, str, str]:
    """The words of a notice about rows that differ between one row and several."""
    return ("has", "it", "it is") if n == 1 else ("have", "them", "they are")


def mb(n: int) -> str:
    return size(n)  # megabytes, or kilobytes for a file too small to show in them


def say(*parts: object) -> None:
    _print(sys.stdout, parts)


def warn(*parts: object) -> None:
    try:
        _print(sys.stderr, parts)
    except OSError:
        # nobody reads standard error any more (`2>&1 | tee log`, and the Ctrl-C ended tee
        # too), or it cannot take the line: a log on a full disk, a terminal that was closed
        # under a run left in the background. Nothing more can be said there: the command's
        # own outcome stands, and a fetch goes on to its end
        _discard(sys.stderr)
    except ValueError:
        # the same for a stream that was closed; any other ValueError is not about the stream
        if not getattr(sys.stderr, "closed", False):
            raise


def _print(stream: IO[str] | None, parts: Sequence[object]) -> None:
    if stream is None:
        # the process was started with this stream closed. Nothing is written: print()
        # would send a message meant for standard error to standard output, into the CSV
        return
    try:
        print(*parts, file=stream, flush=True)
    except UnicodeEncodeError:
        # a path with a character the terminal's encoding lacks must not end the command
        enc = getattr(stream, "encoding", None) or "ascii"
        text = " ".join(str(p) for p in parts)
        print(text.encode(enc, "backslashreplace").decode(enc), file=stream, flush=True)


# ---- fetching ---------------------------------------------------------------------------


def _check_settled(us: Sequence[Unit], allow_recent: bool) -> None:
    recent = [u for u in us if not settled(u)]

    if recent and not allow_recent:
        u = recent[0]
        if u.span_s > 86_400 and u.end_day >= utc_today():
            # the month is still running: nothing to override, the file is not written yet
            raise FetchError(
                f"the {u.product} file for {label(u)} does not exist yet: the bucket writes a "
                f"month's hourly and daily candles once the month is over. "
                f"{_newest_settled(u)}; ticks and minute candles exist for each finished day"
            )
        # the key is shown as the bucket spells it, whose months count from 00
        raise FetchError(
            f"the {u.product} file for {label(u)} ({u.key}; the bucket counts months from 00) "
            f"is not settled yet: it covers up to {u.end_day}, and a file is fetched only once "
            f"the last day it covers is {SETTLE_DAYS} days old, because a newer one may still "
            f"change or not exist yet. {_newest_settled(u)}. --allow-recent overrides"
        )


def _newest_settled(u: Unit) -> str:
    """The newest day or month whose file of ``u``'s kind is settled today."""
    newest = utc_today() - dt.timedelta(days=SETTLE_DAYS)
    after = newest + dt.timedelta(days=1)
    days = u.span_s // 86_400

    if days <= 1:
        return f"The newest day that qualifies today is {newest}"
    # a month's file: a year-level one is planned only long after it is settled
    month = after.replace(day=1) - dt.timedelta(days=1)

    return f"The newest month that qualifies today is {month:%Y-%m}"


def _summary(plan: Plan) -> str:
    return (
        f"{files(len(plan.units))}: {len(plan.have):,} already held, "
        f"{len(plan.known_absent):,} known to be absent, {len(plan.fetch):,} to download "
        f"({mb(plan.bytes)}), {len(plan.missing):,} not in the bucket"
    )


def _say_plan(plan: Plan) -> None:
    say(_summary(plan))
    if plan.replaced:
        say(
            f"the bucket has no year-level daily file for {ranges(plan.replaced)}: "
            f"the month files of the range are used instead"
        )


def _fetch(us: list[Unit], a: argparse.Namespace, store: Store, make_remote: MakeRemote) -> int:
    cap = int(a.max_mb * 1024 * 1024)
    _check_settled(us, a.allow_recent)
    remote = make_remote(store)

    # a year the bucket has no year-level daily file for is fetched as its month files
    instead = functools.partial(month_files, start=a.start, end=a.end)

    if a.dry_run:
        plan = make_plan(us, remote, store, a.refetch_absent, a.max_listings, instead, _listing)
        _say_plan(plan)
        if not plan.fetch and not plan.list_requests:
            say("dry run: nothing to download, and no request was made")

            return 0
        say(
            estimate(plan.bytes, len(plan.fetch), plan.list_requests).describe(
                plan.bytes, len(plan.fetch), plan.list_requests
            )
        )
        if plan.bytes > cap:
            say(f"that is over the cap of {mb(cap)}: a real run would refuse (raise --max-mb)")
        say(
            "dry run: nothing was downloaded. AWS bills the listings and, on a real run, "
            "the transfer: see README, Cost."
        )

        return 0
    with store.exclusive():
        plan = make_plan(us, remote, store, a.refetch_absent, a.max_listings, instead, _listing)
        _say_plan(plan)
        check_cap(plan, cap)
        if plan.fetch:
            say(
                estimate(plan.bytes, len(plan.fetch), plan.list_requests).describe(
                    plan.bytes, len(plan.fetch), plan.list_requests
                )
            )
        try:
            res = execute(
                plan,
                remote,
                store,
                jobs=a.jobs,
                progress=_progress,
                finishing=_finishing,
                lost=_lost,
                abandon=_abandon,
            )
        except Abandoned as e:
            _abandon(e.failure, e.dropped)
        except (FetchError, OSError) as e:
            _STOPPED_BY.append(e)
            kept = sum(store.state(u.key) == "have" for u, _, _ in plan.fetch)
            if kept:
                warn(f"{files(kept)} downloaded in this run: kept, run it again to carry on")
            raise
    say(
        f"downloaded {files(res.downloaded)} ({mb(res.bytes)}); {res.recorded_absent:,} "
        f"recorded as not in the bucket"
    )
    if res.not_yet_published:
        n = res.not_yet_published
        say(
            f"{files(n)} not published yet (too new to call absent); "
            f"{'it' if n == 1 else 'they'} will be asked for again"
        )
    if res.unverified:
        say(f"{files(res.unverified)} with a multipart ETag: size checked, hash not")
    _note_scale(us[0].key.split("/")[0] if us else "")

    return 0


def _listing(n: int) -> None:
    if n >= 20:
        warn(f"asking the bucket for up to {n:,} listings to size the download ...")


#: what stopped the fetch of this run, noted the moment it is known. It is reported at the
#: very end; a Ctrl-C on the way there ends the run as interrupted, and reads it here
_STOPPED_BY: list[Exception] = []


def _finishing(n: int, cause: BaseException) -> None:
    if isinstance(cause, Exception):
        _STOPPED_BY.append(cause)
    if not n:
        return
    them = "them" if n != 1 else "it"
    what = f"finishing the {n:,} download{'s' * (n != 1)} in flight, to keep {them}"
    if isinstance(cause, KeyboardInterrupt):
        warn(f"interrupted: {what} (Ctrl-C again drops {them})")
    else:
        failed = "a download failed" if isinstance(cause, RemoteError) else "the run failed"
        warn(f"{failed}: {what} (Ctrl-C drops {them})")


def _lost(n: int, cause: BaseException) -> None:
    # besides the failure that stopped the run, if one did: that one is reported at the end
    more = "" if isinstance(cause, KeyboardInterrupt) else " more"
    warn(f"{n:,}{more} download{'s' * (n != 1)} ended in an error: not kept")


def _abandon(failure: BaseException | None, dropped: int) -> NoReturn:
    """Give the run up at once: a Ctrl-C while the downloads in flight were being finished.
    Their threads can still write, so the process ends here, inside the store's lock, which
    the system releases when the process is gone. ``execute`` calls this from its signal
    handler: whatever happens in it, the process ends. At once, unless standard error
    cannot take a line just then (a pipe whose reader has stopped reading): then when it
    can, and downloads go on being stored until it does."""
    lines = []
    if failure is not None:  # the failure that started the wait: not reported yet
        lines.append(f"fx-tick-fetch: {failure}")
    again = "" if failure is not None else " again"
    kept = "What was stored is kept, run it again to carry on"
    late = None
    if dropped:
        they = (
            f"the {dropped:,} downloads in flight are"
            if dropped != 1
            else "the download in flight is"
        )
        lines.append(f"interrupted{again}: {they} dropped. {kept}")
        late = f"interrupted{again}: downloads still in flight are dropped. {kept}"
    else:
        lines.append(f"interrupted{again}: what was downloaded is kept, run it again to carry on")
    try:
        try:
            while lines:
                warn(lines[0])
                del lines[0]
        except BaseException:
            # the signal arrived in the middle of a write to that stream, which may have
            # been waiting for its reader: the count can be old by the time this is read
            if lines and late is not None:
                lines[-1] = late
            os.write(2, "".join(f"{line}\n" for line in lines).encode(errors="replace"))
    finally:
        _leave(130)


def _failure_behind(e: BaseException) -> FetchError | None:
    """The failure an interrupt arrived on top of, if it did: a Ctrl-C in the moment a run
    fails takes the failure's place, and nobody would have seen it. For the instants before
    the failure is noted in ``_STOPPED_BY``; Python does not link the two at every
    instruction, which is why the note is there."""
    behind, steps = e.__context__, 0
    while behind is not None and steps < 8:
        if isinstance(behind, FetchError):
            return behind
        behind, steps = behind.__context__, steps + 1

    return None


def _leave(code: int) -> NoReturn:
    """End the process at once, without waiting for its threads. Hard, like a kill, which
    the store is built to survive: a file is in it whole or not at all."""
    try:
        for stream in (sys.stdout, sys.stderr):
            with contextlib.suppress(Exception):
                stream.flush()
    finally:  # whatever the flushing met, an interrupt included
        os._exit(code)


def _note_scale(f: str) -> None:
    if f and f not in known_scales():
        warn(f"note: {f} has no built-in price scale; `export` needs --scale N")


def _progress(done: int, total: int, nbytes: int) -> None:
    if done % 250 == 0 or done == total:
        warn(f"  {done:,}/{total:,} files, {mb(nbytes)}")


def cmd_ticks(a: argparse.Namespace, store: Store, make_remote: MakeRemote) -> int:
    return _fetch(units("ticks", a.instrument, a.start, a.end), a, store, make_remote)


def cmd_candles(a: argparse.Namespace, store: Store, make_remote: MakeRemote) -> int:
    sides = SIDES if a.side == "both" else (a.side,)

    return _fetch(units(a.timeframe, a.instrument, a.start, a.end, sides), a, store, make_remote)


# ---- the bucket -------------------------------------------------------------------------


def cmd_ping(a: argparse.Namespace, store: Store, make_remote: MakeRemote) -> int:
    ok = make_remote(store).ping()
    say("ok: the credentials work and the bucket answers" if ok else "answered, nothing listed")

    return 0


def cmd_instruments(a: argparse.Namespace, store: Store, make_remote: MakeRemote) -> int:
    cache = store.root / "instruments.txt"
    names: list[str] = []

    if cache.exists() and not a.refresh:
        # comments, blank lines and anything that is not a folder name are skipped: the file
        # is printed, so nothing in it is trusted
        text = cache.read_text(encoding="utf-8", errors="replace")
        names = [x for x in text.splitlines() if is_folder(x)]
    if not names:  # no list saved, --refresh, or a saved list with no name in it
        names = list_instruments(make_remote(store))
        _save_instruments(cache, names)
    table = known_scales()
    # folder names are case-sensitive and a few have lowercase letters: match in any case
    pat = (a.pattern or "").replace("/", "").replace(".", "").casefold()
    shown = [n for n in names if pat in n.casefold()]

    for n in shown:
        t = table.get(n)
        say(f"{n}\t{t['name']}\tscale {t['scale']}" if t else n)
    scaled = sum(n in table for n in shown)
    rest = len(shown) - scaled
    others = f" (the other{'s' * (rest != 1)} need{'s' * (rest == 1)} --scale to export)"
    scales = (
        "none has a built-in price scale (export needs --scale)"
        if rest and not scaled
        else f"{scaled:,} {'has' if scaled == 1 else 'have'} a built-in price scale"
        f"{others if rest else ''}"
    )
    warn(f"{len(shown):,} of {len(names):,} instruments; {scales}")

    return 0


def _save_instruments(cache: Path, names: Sequence[str]) -> None:
    """Whole or not at all: a half-written list is never read. A list that cannot be saved
    is still the answer AWS gave, and was paid for: say so and carry on."""
    # its own name for each run: two runs at once must not write one temporary file
    part = cache.with_name(f"{cache.name}.{os.getpid()}.part")
    text = f"# the bucket's instrument folders, {utc_today()}\n" + "\n".join(names) + "\n"
    try:
        with part.open("w", encoding="utf-8", newline="\n") as f:  # the same bytes everywhere
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(part, cache)
    except OSError as e:
        with contextlib.suppress(OSError):
            part.unlink(missing_ok=True)
        warn(
            f"warning: cannot save the list in {cache} ({e.strerror or e}): it will be asked "
            f"for again next time"
        )


_TICK_KEY = re.compile(r"[^/]+/[0-9]{4}/[0-9]{2}/[0-9]{2}_ticks\.bi5")
_MINUTE_KEY = re.compile(r"[^/]+/[0-9]{4}/[0-9]{2}/[0-9]{2}/(BID|ASK)_candles_min_1\.bi5")


def _day_of(key: str | None) -> str:
    """'EURUSD/2026/10/12_ticks.bi5' or '.../12/BID_candles_min_1.bi5' -> '2026-11-12'."""
    if not key:
        return "none found"
    p = key.split("/")
    day = p[3] if p[3][:2].isdigit() else ""

    return f"{p[1]}-{int(p[2]) + 1:02d}-{day[:2]}"


def cmd_info(a: argparse.Namespace, store: Store, make_remote: MakeRemote) -> int:
    f = folder(a.instrument)
    remote = make_remote(store)
    years = sorted(y for y in remote.list_dirs(f"{f}/") if re.fullmatch(r"[0-9]{4}", y))
    if not years:
        raise FetchError(
            f"the bucket has no instrument folder {f}: `fx-tick-fetch instruments` lists them "
            f"(the names are case-sensitive, and a few have lowercase letters)"
        )
    try:
        first = history_start(remote, f)
    except (NotFoundError, DecodeError) as e:
        # an undocumented file: without it the rest of the answer still stands
        first = {}
        warn(f"note: the first times are unknown ({e})")
    entry = known_scales().get(f)
    say(
        f"{f} ({entry['name']}), price scale {entry['scale']}"
        if entry
        else f"{f}: no built-in price scale (export needs --scale)"
    )
    for p, name in (
        ("ticks", "ticks"),
        ("1m", "minute candles"),
        ("1h", "hourly candles"),
        ("1d", "daily candles"),
    ):
        when = first.get(p)
        say(f"  first {name:<15} " + (f"{when:%Y-%m-%d %H:%M:%S} UTC" if when else "unknown"))

    # the newest three month folders, newest first, crossing into the year before when the
    # newest year has fewer (January, February: the month just finished is in last year's)
    recent_months: list[tuple[str, str]] = []
    for y in reversed(years):
        found = sorted(m for m in remote.list_dirs(f"{f}/{y}/") if re.fullmatch(r"[0-9]{2}", m))
        recent_months += [(y, m) for m in reversed(found)]
        if len(recent_months) >= 3:
            break
    last_tick = last_min = None
    newest: dict[str, str] = {}

    for last_year, m in recent_months[:3]:
        keys = sorted(remote.list_prefix(f"{f}/{last_year}/{m}/"))
        # only keys of the shape this tool knows: a listing is the bucket's to write
        ticks = [k for k in keys if _TICK_KEY.fullmatch(k)]
        mins = [k for k in keys if _MINUTE_KEY.fullmatch(k)]
        last_tick = last_tick or (ticks[-1] if ticks else None)
        last_min = last_min or (mins[-1] if mins else None)
        for p, tag in (("1h", "_candles_hour_1.bi5"), ("1d", "_candles_day_1.bi5")):
            if p not in newest and any(k.count("/") == 3 and k.endswith(tag) for k in keys):
                newest[p] = f"{last_year}-{int(m) + 1:02d}"
    say(f"  last tick file          {_day_of(last_tick)}")
    say(f"  last minute file        {_day_of(last_min)}")
    say(f"  newest hourly file      {newest.get('1h', 'none in the newest 3 months')}")
    say(f"  newest daily month file {newest.get('1d', 'none in the newest 3 months')}")
    warn(
        "hourly and daily files appear once their month is over"
        + (
            "; the first times come from the bucket's undocumented HistoryStart file: see "
            "docs/data-format.md"
            if first
            else ""
        )
    )

    return 0


# ---- the store --------------------------------------------------------------------------


def cmd_stats(a: argparse.Namespace, store: Store, make_remote: MakeRemote) -> int:
    _note_no_store(store)
    held = store.held()
    total = sum(store.index[k][0] for k in held)
    gets, lists, errors, moved = store.request_totals()
    say(
        f"store {store.root}: {files(len(held))}, {mb(total)}; {files(len(store.absent()))} "
        f"known absent"
    )
    say(f"requests so far: {gets:,} GET, {lists:,} LIST, {errors:,} failed; {mb(moved)} downloaded")
    old = _superseded(store, held)
    if n := sum(store.state(k) != "have" for k in held if k not in old):
        # the first line counts what the index records; a fetch, `gaps` and `export` also
        # look at the disk
        it = "it" if n == 1 else "them"
        warn(
            f"{files(n)} of those {'is' if n == 1 else 'are'} missing or changed on disk "
            f"(`verify --offline --all` names {it}): the next fetch that asks for {it} "
            f"downloads {it} again"
        )
    if n := store.damaged_rows:
        warn(
            f"{n:,} line{'s' * (n != 1)} of index.csv cannot be read (cut short, or not "
            f"{'a line' if n == 1 else 'lines'} this tool writes): a file recorded there is "
            f"fetched again by the next run that asks for it. The line{'s' * (n != 1)} "
            f"stay{'s' * (n == 1)}, and do{'es' * (n == 1)} no harm"
        )

    return 0


def _note_no_store(store: Store) -> None:
    """These commands read a store and never create one: a wrong folder looks like an empty
    store unless it is said."""
    if not store.root.exists():
        warn(
            f"note: there is no store at {store.root} (the folder is ./fx-tick-data where the "
            f"command runs, or $FX_TICK_FETCH_DIR, or --dir PATH before the command)"
        )


def _superseded(store: Store, held: Sequence[str]) -> set[str]:
    """The month files of daily candles whose year file is held: nothing reads them any
    more, and a fetch of their days brings the year file, so a fault in one, or its absence
    from the disk, could never be put right and is no fault."""
    return {k for k in held if (y := year_file_of(k)) and store.state(y) == "have"}


def cmd_verify(a: argparse.Namespace, store: Store, make_remote: MakeRemote) -> int:
    _note_no_store(store)
    if not a.refetch and (a.max_mb is not None or a.jobs is not None):
        raise FetchError("--max-mb and --jobs go with --refetch: verify downloads nothing")
    # a store that does not exist holds nothing to replace, and is not created for that
    if not a.refetch or not store.root.exists():
        return _verify(a, store, make_remote)[0]
    with store.exclusive():
        code, res, remote = _verify(a, store, make_remote)
        if remote is None or not (res.changed or res.damaged or res.missing_local):
            return code

        return _refetch(a, store, remote, res)


def _verify(
    a: argparse.Namespace, store: Store, make_remote: MakeRemote
) -> tuple[int, VerifyResult, Remote | None]:
    held = store.held()
    old = _superseded(store, held)
    held = [k for k in held if k not in old]
    seed = a.seed
    if a.all:
        sample = None
    else:
        sample = a.sample
        if seed is None and a.random:
            seed = random.SystemRandom().randrange(1 << 32)
            say(f"random sample, seed {seed} (pass --seed {seed} to repeat it)")
    keys = select_keys(held, sample, seed)
    remote = None if a.offline else make_remote(store)
    res = verify(store, keys, remote)
    where = "on disk" if a.offline else "on disk and against the bucket"
    say(
        f"checked {res.checked:,} of {files(len(held))} held {where}: {res.ok:,} fine, "
        f"{res.problems:,} with a problem"
    )
    if old:
        say(
            f"{files(len(old))} not checked: month files of daily candles whose year's file "
            f"is held, which is the one that is read"
        )
    for title, items in (
        ("changed in the bucket", res.changed),
        ("gone from the bucket", res.gone),
        ("damaged on disk", res.damaged),
        ("missing on disk", res.missing_local),
    ):
        for k in items[:20]:
            say(f"  {title}: {k}")
        if len(items) > 20:
            say(f"  {title}: ... and {len(items) - 20:,} more")
    if res.unhashed:
        say(f"{files(res.unhashed)} could not be hashed (multipart or no ETag recorded)")
    if not a.refetch and (res.changed or res.damaged or res.missing_local):
        say("to replace a file that changed or is damaged: run verify again with --refetch")

    return 1 if res.problems else 0, res, remote


def _refetch(a: argparse.Namespace, store: Store, remote: Remote, res: VerifyResult) -> int:
    """Replace what ``verify`` found wrong. The caller holds ``store.exclusive()``."""
    plan = plan_refetch(res, remote)
    # before anything is copied or downloaded
    check_cap(plan, int((a.max_mb or DEFAULT_CAP / 1024 / 1024) * 1024 * 1024))
    if not plan.fetch:
        say("nothing to fetch again: the bucket does not list any of them")

        return 1
    changed = set(res.changed)
    old = {u.key: store.keep(u.key) for u, _, _ in plan.fetch if u.key in changed}
    say(f"fetching {files(len(plan.fetch))} again ({mb(plan.bytes)})")
    if old:
        say(f"the versions that changed are kept in {store.root / REPLACED}")
    say(
        estimate(plan.bytes, len(plan.fetch), plan.list_requests).describe(
            plan.bytes, len(plan.fetch), plan.list_requests
        )
    )
    try:
        done = execute(
            plan,
            remote,
            store,
            jobs=a.jobs or 4,
            progress=_progress,
            finishing=_finishing,
            lost=_lost,
            abandon=_abandon,
        )
    except Abandoned as e:
        _abandon(e.failure, e.dropped)
    except (FetchError, OSError) as e:
        _STOPPED_BY.append(e)
        raise
    say(f"downloaded {files(done.downloaded)} ({mb(done.bytes)})")
    if done.unverified:
        say(f"{files(done.unverified)} with a multipart ETag: size checked, hash not")
    if old:
        # one pair at a time: a bulk rewrite of the bucket changes thousands of files
        same = [same_content(copy.read_bytes(), store.read(k) or b"", k) for k, copy in old.items()]
        say(
            f"of the {files(len(old))} that had changed: {same.count(False):,} with other "
            f"records, {same.count(True):,} with the same records packed differently"
            + (f", {same.count(None):,} that could not be unpacked" if None in same else "")
        )

    # gone from the bucket, or a key this tool does not write: still not what it should be
    left = res.problems - len(plan.fetch)
    if left:
        say(f"{files(left)} left as {'it was' if left == 1 else 'they were'}")

    return 1 if left else 0


def cmd_gaps(a: argparse.Namespace, store: Store, make_remote: MakeRemote) -> int:
    _note_no_store(store)
    product = "ticks" if a.kind == "ticks" else a.timeframe
    r = gaps(store, product, a.instrument, a.start, a.end, a.side)
    say(
        f"{_what(product, a.side)} {folder(a.instrument)} {a.start}..{a.end}: "
        f"{len(r.held):,} held, {len(r.absent):,} known absent, {len(r.not_held):,} not held"
    )
    # Files too new for `ticks`/`candles` to fetch (see layout.settled) are not a gap the user
    # can close: say so instead of telling them to fetch, and leave them out of the exit code,
    # so that `gaps` after a fetch up to today can reach 0. They are still printed.
    to_fetch = [u for u in r.not_held if settled(u)]
    too_new = [u for u in r.not_held if not settled(u)]
    if to_fetch:
        say(f"  not held (fetch {'it' if len(to_fetch) == 1 else 'them'}): {ranges(to_fetch)}")
    if too_new:
        say(f"  not held, too new to fetch ({_too_new(too_new)}): {ranges(too_new)}")
    if r.absent:
        say(f"  known absent: {ranges(r.absent)}")
        say(
            "  a file the bucket lacks is a weekend, a holiday, or a time before the "
            "instrument's data starts or after it ends; this tool applies no market calendar"
        )

    return 1 if to_fetch else 0


def _what(product: str, side: str) -> str:
    """'ticks', '1m BID candles': the files a command looked for."""
    return "ticks" if product == "ticks" else f"{product} {side} candles"


def _too_new(us: Sequence[Unit]) -> str:
    """Why files are too new to fetch, and what can be done about it."""
    today = utc_today()
    if all(u.span_s > 86_400 and u.end_day >= today for u in us):
        return "the bucket writes them once their month is over"

    return f"settled {SETTLE_DAYS} days after their last day; --allow-recent overrides"


class _Output:
    """Standard output, as ``export`` writes its rows to it.

    A failure to write them (a redirect onto a full disk) is the output's failure, exit 2,
    and is told apart here, where it happens. ``main`` cannot do it afterwards: the failed
    write empties Python's buffer, so that a second try succeeds and the error looks like
    one of the store, exit 6.
    """

    def write(self, text: str) -> int:
        try:
            # None when the process started with standard output closed: nowhere to write
            return len(text) if sys.stdout is None else sys.stdout.write(text)
        except BrokenPipeError:
            raise
        except OSError as e:
            raise _unwritable(e) from None

    def flush(self) -> None:
        try:
            if sys.stdout is not None:
                sys.stdout.flush()
        except BrokenPipeError:
            raise
        except OSError as e:
            raise _unwritable(e) from None


def _unwritable(e: OSError) -> FetchError:
    # shutdown would flush what is still buffered, fail again and complain
    _discard(sys.stdout)

    return FetchError(f"cannot write the output: {e.strerror or e}")


def _not_a_file_of_the_stores(out: Path, store: Store, typed: str) -> None:
    """Refuse an export onto a file the store keeps for itself: with the index replaced by a
    CSV the store has forgotten every file it holds, and the next fetch pays for them again.
    By the file, not by its spelling: another path to it, a link, another name of it."""
    for own in (
        store.index_file,
        store.log_file,
        store.root / ".lock",
        store.root / "instruments.txt",
        store.root / ".gitignore",
    ):
        if _same_file(out, own):
            raise FetchError(
                f"--out {typed}: that is the store's own {own.name}: give another name"
            )


def _same_file(a: Path, b: Path) -> bool:
    with contextlib.suppress(OSError):
        return os.path.samefile(a, b)  # both exist
    with contextlib.suppress(OSError, RuntimeError):  # RuntimeError: links in a circle
        return a.resolve() == b.resolve()  # one does not exist yet: where it would be

    return False


def cmd_export(a: argparse.Namespace, store: Store, make_remote: MakeRemote) -> int:
    _note_no_store(store)
    scale = scale_of(a.instrument, a.scale)
    product = "ticks" if a.kind == "ticks" else a.timeframe
    args = (product, store, a.instrument, scale, a.start, a.end)

    # "-" is standard output; a ~ at the start is the home folder, as for --dir
    out = None if a.out in (None, "-") else home_expanded(a.out, "--out")
    if out:
        _not_a_file_of_the_stores(out, store, a.out)
        with atomic_text_file(out) as f:
            r = export_csv(*args, f, a.side, a.drop_flat)
    else:
        to = _Output()
        r = export_csv(*args, to, a.side, a.drop_flat)
        to.flush()
    # the name as it was typed: `./-` is a file, and "written to -" would say standard output
    warn(f"{rows(r.rows)} from {files(r.files)}" + (f" written to {a.out}" if out else ""))
    what = _what(product, a.side)
    to_fetch = [u for u in r.missing if settled(u)]
    too_new = [u for u in r.missing if not settled(u)]
    if to_fetch:
        warn(
            f"{files(len(to_fetch))} of {what} the range needs not in the store (fetch "
            f"{'it' if len(to_fetch) == 1 else 'them'} first): {ranges(to_fetch)}"
        )
    if too_new:
        warn(
            f"{files(len(too_new))} of {what} the range needs not in the store and too new to "
            f"fetch ({_too_new(too_new)}): {ranges(too_new)}"
        )
    if r.out_of_range:
        have, them, are = _one_or_more(r.out_of_range)
        warn(
            f"{r.out_of_range:,} of the rows {have} an open or close outside low..high: that is "
            f"how the bucket has {them} (old daily candles do), and {are} written unchanged"
        )
    if r.below_zero:
        have, them, are = _one_or_more(r.below_zero)
        warn(
            f"{r.below_zero:,} of the rows {have} a volume below zero: that is how the bucket "
            f"has {them} (a few files of early 2008 do), and {are} written unchanged"
        )
    if r.flat_ends:
        n, last = len(r.flat_ends), "day" if product == "1d" else "hour"
        warn(
            f"{files(n)} end{'s' * (n == 1)} with a flat record, the last {last} of "
            f"{ranges(r.flat_ends)}: the bucket's month files written since August 2026 end "
            f"with such a placeholder whether or not the market traded then"
            + (" (--drop-flat left it out)" if a.drop_flat else "")
            + f". Minute candles have that {last}: see docs/data-format.md"
        )
    built_in = known_scales().get(folder(a.instrument))
    if a.scale is not None and built_in and built_in["scale"] != a.scale:
        warn(
            f"{folder(a.instrument)} has a built-in price scale of {built_in['scale']}: you "
            f"gave --scale {a.scale}, and the CSV uses yours"
        )
    elif a.scale is not None and not built_in and r.first_row:
        warn(
            f"you gave --scale {a.scale}: nothing in the files can confirm it. Compare the "
            f"first row, {','.join(r.first_row)}, with a price you know"
        )

    return 0


# ---- the parser -------------------------------------------------------------------------


_TIMEFRAME_HELP = "candles only: minute (1m, the default), hourly (1h) or daily (1d)"
_SIDE_HELP = "candles only: the bid candles (BID, the default) or the ask candles (ASK)"


class _Parser(argparse.ArgumentParser):
    """argparse, with one hint: ``--dir`` belongs to the tool, not to a command."""

    def error(self, message: str) -> NoReturn:
        if "unrecognized arguments" in message and "--dir" in message:
            message += " (--dir goes before the command: fx-tick-fetch --dir PATH COMMAND ...)"
        super().error(message)


def build_parser() -> argparse.ArgumentParser:
    ap = _Parser(
        prog="fx-tick-fetch",
        # an option is written in full: a prefix that works today would become "ambiguous",
        # or another option, the day an option is added
        allow_abbrev=False,
        description=f"Fetch Dukascopy's published tick and candle files from the requester-pays "
        f"bucket, with a download cap. {NOTICE}",
    )
    ap.add_argument("--version", action="version", version=__version__)
    ap.add_argument(
        "--dir",
        type=dir_arg,
        default=None,
        metavar="PATH",
        help="where the files are kept (default: $FX_TICK_FETCH_DIR or ./fx-tick-data)",
    )
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def command(name: str, text: str) -> argparse.ArgumentParser:
        """A command whose own --help says what it does, as the list of commands does."""
        return sub.add_parser(
            name, help=text, description=text[0].upper() + text[1:] + ".", allow_abbrev=False
        )

    name_help = '"EUR/USD", EURUSD, "DEU.IDX/EUR" or DEUIDXEUR'
    command("ping", "check that your AWS credentials work (one cheap listing)")
    ins = command("instruments", "list the bucket's instrument folders")
    ins.add_argument(
        "pattern", nargs="?", metavar="PATTERN", help="only names containing this, e.g. EUR"
    )
    ins.add_argument(
        "--refresh",
        action="store_true",
        help="ask the bucket again (3 listings) instead of reading the list saved in the store",
    )
    inf = command(
        "info", "when an instrument's data starts and what is newest (a few listings, one file)"
    )
    inf.add_argument("instrument", metavar="INSTRUMENT", help=name_help)
    command("stats", "what the store holds and what was requested (no request)")
    v = command(
        "verify",
        "check that held files are intact and still what the bucket has (a listing for each "
        "month checked)",
    )
    v.add_argument(
        "--sample",
        type=count_arg,
        default=50,
        metavar="N",
        help="how many held files to check, evenly spaced (default 50)",
    )
    v.add_argument("--all", action="store_true", help="check every held file that is still read")
    v.add_argument("--random", action="store_true", help="a random sample instead of an even one")
    v.add_argument(
        "--seed", type=int, default=None, metavar="N", help="make a random sample repeatable"
    )
    how = v.add_mutually_exclusive_group()
    how.add_argument(
        "--offline", action="store_true", help="only check the files on disk (no request)"
    )
    how.add_argument(
        "--refetch",
        action="store_true",
        help="fetch again what of the checked files changed in the bucket or is damaged, "
        "keeping the changed versions in the store's .replaced folder",
    )
    v.add_argument(
        "--max-mb",
        type=positive_mb,
        default=None,
        metavar="N",
        help="with --refetch: refuse, before downloading anything, if the files are more "
        f"megabytes than this (default {DEFAULT_CAP // 1024 // 1024})",
    )
    v.add_argument(
        "--jobs",
        type=jobs_arg,
        default=None,
        metavar="N",
        help=f"with --refetch: files downloaded at once, 1-{MAX_JOBS} (default 4)",
    )

    def span(p: argparse.ArgumentParser) -> None:
        p.add_argument("instrument", metavar="INSTRUMENT", help=name_help)
        p.add_argument("start", type=parse_day, metavar="START", help="first UTC day, YYYY-MM-DD")
        p.add_argument("end", type=parse_day, metavar="END", help="last UTC day, YYYY-MM-DD")

    def fetching(p: argparse.ArgumentParser) -> None:
        span(p)
        p.add_argument(
            "--max-mb",
            type=positive_mb,
            default=DEFAULT_CAP / 1024 / 1024,
            metavar="N",
            help="refuse, before downloading anything, if the files are more megabytes than "
            f"this (default {DEFAULT_CAP // 1024 // 1024})",
        )
        p.add_argument(
            "--max-listings",
            type=count_arg,
            default=DEFAULT_MAX_LISTINGS,
            metavar="N",
            help="refuse, before any request, if the range could need more listing requests "
            f"than this (default {DEFAULT_MAX_LISTINGS}: one listing covers a month, or one "
            "year-level daily file; one more asks which years the instrument has)",
        )
        p.add_argument(
            "--dry-run",
            action="store_true",
            help="count what would be downloaded, its size and cost; download nothing",
        )
        p.add_argument(
            "--jobs",
            type=jobs_arg,
            default=4,
            metavar="N",
            help=f"files downloaded at once, 1-{MAX_JOBS} (default 4)",
        )
        p.add_argument(
            "--allow-recent",
            action="store_true",
            help=f"also fetch files whose last day is under {SETTLE_DAYS} days old",
        )
        p.add_argument(
            "--refetch-absent",
            action="store_true",
            help="ask the bucket again for files recorded as not in it",
        )

    c = command("candles", "fetch candles (1m, 1h or 1d)")
    fetching(c)
    c.add_argument(
        "--timeframe",
        choices=TIMEFRAMES,
        default="1m",
        help="minute (1m, the default), hourly (1h) or daily (1d) candles",
    )
    c.add_argument(
        "--side",
        type=side_arg,
        choices=[*SIDES, "both"],
        default="both",
        help="the bid candles, the ask candles, or both (the default)",
    )
    t = command("ticks", "fetch every tick")
    fetching(t)

    kind_help = "which files: the ticks, or the candles of --timeframe and --side"
    e = command(
        "export",
        "decode what is held into CSV (fetches nothing; files not held are named, exit 0)",
    )
    e.add_argument("kind", choices=["candles", "ticks"], help=kind_help)
    span(e)
    e.add_argument("--timeframe", choices=TIMEFRAMES, default="1m", help=_TIMEFRAME_HELP)
    e.add_argument("--side", type=side_arg, choices=SIDES, default="BID", help=_SIDE_HELP)
    e.add_argument(
        "--drop-flat",
        action="store_true",
        help="candles only: leave out records with no trading (weekends, closed hours)",
    )
    e.add_argument(
        "--out",
        type=out_arg,
        default=None,
        metavar="FILE",
        help="a file, written whole or not at all (default, or -: standard output)",
    )
    e.add_argument(
        "--scale",
        type=int,
        default=None,
        metavar="N",
        help="price divisor: needed for an instrument not in the built-in table; for one "
        "that is in it, yours is used instead of the table's",
    )
    g = command("gaps", "which files of a range the store holds (no request)")
    g.add_argument("kind", choices=["candles", "ticks"], help=kind_help)
    span(g)
    g.add_argument("--timeframe", choices=TIMEFRAMES, default="1m", help=_TIMEFRAME_HELP)
    g.add_argument("--side", type=side_arg, choices=SIDES, default="BID", help=_SIDE_HELP)

    return ap


HANDLERS: dict[str, Callable[[argparse.Namespace, Store, MakeRemote], int]] = {
    "ping": cmd_ping,
    "instruments": cmd_instruments,
    "info": cmd_info,
    "stats": cmd_stats,
    "verify": cmd_verify,
    "candles": cmd_candles,
    "ticks": cmd_ticks,
    "export": cmd_export,
    "gaps": cmd_gaps,
}
#: commands that never write to the store, so they do not create it
READ_ONLY = {"stats", "verify", "export", "gaps", "ping", "info"}


def _open_remote(store: Store) -> Remote:
    return open_remote(store.log if store.root.exists() else None)


def _stdout_works() -> bool:
    if sys.stdout is None:
        return True
    try:
        sys.stdout.flush()
    except (OSError, ValueError):
        return False

    return True


def _discard(stream: IO[str] | None) -> None:
    """Point a standard stream whose reader is gone at the null device, so that what is still
    buffered goes nowhere instead of failing again when Python shuts down."""
    with contextlib.suppress(OSError, ValueError, AttributeError):
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, stream.fileno())  # type: ignore[union-attr]
        finally:
            os.close(devnull)


def main(argv: Sequence[str] | None = None, make_remote: MakeRemote = _open_remote) -> int:
    a = build_parser().parse_args(argv)
    _STOPPED_BY.clear()

    try:
        store = Store(a.dir, create=a.cmd not in READ_ONLY)

        code = HANDLERS[a.cmd](a, store, make_remote)
        # buffered output (export's CSV) is written here, where a failure is caught, not at
        # interpreter shutdown, where it would be 'Exception ignored' and exit 120
        if sys.stdout is not None:  # None when the process started with fd 1 closed
            sys.stdout.flush()

        return code
    except FetchError as e:
        warn(f"fx-tick-fetch: {e}")

        return e.exit_code
    except KeyboardInterrupt as e:
        fetching = (a.cmd in ("ticks", "candles") and not a.dry_run) or (
            a.cmd == "verify" and a.refetch
        )
        # the failure this interrupt arrived on top of, if it did: it has not been reported
        failure = _STOPPED_BY[0] if _STOPPED_BY else _failure_behind(e)
        if fetching and failure is not None:
            warn(f"fx-tick-fetch: {failure}")
        warn(
            "interrupted: what was downloaded is kept, run it again to carry on"
            if fetching
            else "interrupted"
        )

        return 130
    except BrokenPipeError:
        # `export | head`: the reader went away. Not an error; keep Python from complaining.
        _discard(sys.stdout)

        return 141
    except OSError as e:
        if not _stdout_works():
            # what a command printed cannot be written (`stats > file` on a full disk): not
            # the store's failure
            warn(f"fx-tick-fetch: {_unwritable(e)}")

            return FetchError.exit_code
        warn(f"fx-tick-fetch: {e}")

        return StoreError.exit_code
    except Exception as e:
        # none of the errors the tool expects: a defect of its own, or of a library under it.
        # Said as that, with a code of its own: Python's exit code for a traceback is 1,
        # which is `verify`'s and `gaps`'s "found something". Whatever the lines hold of the
        # AWS client's, no credential of the environment is in them: they are for a report
        said = without_credentials(f"{type(e).__name__}: {e}".rstrip(": "))
        warn(
            f"fx-tick-fetch: internal error ({said}). This is a defect of the tool, not of "
            f"your command: please report it, with the lines below, at {ISSUES}"
        )
        warn(without_credentials(traceback.format_exc().rstrip()))

        return INTERNAL_ERROR
