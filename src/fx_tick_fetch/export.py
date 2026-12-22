"""Decode what the store holds into CSV. Never fetches."""

from __future__ import annotations

import contextlib
import csv
import datetime as dt
import errno
import os
import secrets
import stat
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, TextIO

from .decode import (
    CandleRow,
    below_zero,
    decode_candles,
    format_price,
    format_volume,
    is_flat,
    iter_ticks,
    out_of_range,
    scale_digits,
)
from .errors import FetchError
from .layout import (
    MONTH_FILES_FROM,
    PRODUCTS,
    Unit,
    day_unit_month,
    day_unit_year,
    folder,
    months,
    units,
    utc_today,
    year_file_due,
)
from .store import Store

__all__ = ["ExportResult", "atomic_text_file", "day_candle_units", "export_csv"]

CANDLE_HEADER = ["time_ms", "open", "high", "low", "close", "volume"]
TICK_HEADER = ["time_ms", "ask", "bid", "ask_volume", "bid_volume"]


class Writable(Protocol):
    """Where rows are written: an open text file, or whatever stands for standard output."""

    def write(self, text: str, /) -> object: ...


@dataclass
class ExportResult:
    files: int = 0
    rows: int = 0
    #: files the range needs that the store neither holds nor knows the bucket not to have
    missing: list[Unit] = field(default_factory=list)
    first_row: list[str] | None = None
    #: candle rows written whose open or close lies outside low..high (as the bucket has them)
    out_of_range: int = 0
    #: rows written, ticks or candles, with a volume below zero (as the bucket has them)
    below_zero: int = 0
    #: month files read whose last record, inside the range, is flat: since July 2026 the
    #: bucket's month files end with a placeholder, whatever was traded (docs/data-format.md)
    flat_ends: list[Unit] = field(default_factory=list)


#: the first month whose month-level hourly and daily files were seen to end with a flat
#: placeholder record (docs/data-format.md, "The last record of a month file")
PLACEHOLDER_FROM = dt.date(2026, 7, 1)


def _ms(day: dt.date) -> int:
    return int(dt.datetime(day.year, day.month, day.day, tzinfo=dt.UTC).timestamp()) * 1000


def day_candle_units(
    store: Store, f: str, side: str, start: dt.date, end: dt.date, today: dt.date
) -> tuple[list[Unit], list[Unit]]:
    """(held, missing) files for a range of daily candles: a year file where held, else the
    month files that are.

    What is missing is named the way a fetch asks for it: the year file for a year old
    enough to have one (``layout.year_file_due``), its month files otherwise, and also when
    the bucket is known to have no year file for it.
    """
    held: list[Unit] = []
    missing: list[Unit] = []

    for y in range(start.year, end.year + 1):
        year = day_unit_year(f, side, y)
        state = store.state(year.key)
        if state == "have":
            held.append(year)
            continue
        if y >= MONTH_FILES_FROM:
            lo, hi = max(start, dt.date(y, 1, 1)), min(end, dt.date(y, 12, 31))
            month_files = [day_unit_month(f, side, y, m) for _, m in months(lo, hi)]
        else:
            month_files = []  # such a year has its year file only
        got = [u for u in month_files if store.state(u.key) == "have"]
        rest = [u for u in month_files if u not in got]
        held += got
        if state == "absent":
            # no year file in the bucket: the months are the source. A year with nothing in
            # any of them is one absent year, not twelve absent months
            nothing = all(store.state(u.key) == "absent" for u in month_files)
            missing += [year] if nothing else rest
        elif year_file_due(y, today) and not got:
            missing.append(year)  # a finished year is one file: ask for that
        else:
            missing += rest

    return held, missing


def export_csv(
    product: str,
    store: Store,
    instrument: str,
    scale: int,
    start: dt.date,
    end: dt.date,
    out: Writable,
    side: str = "BID",
    drop_flat: bool = False,
    today: dt.date | None = None,
) -> ExportResult:
    """Write the rows of UTC days start..end that the store holds to ``out`` as CSV.

    Candles: time_ms,open,high,low,close,volume. Ticks: time_ms,ask,bid,ask_volume,bid_volume.
    Times are milliseconds since the Unix epoch, UTC; prices are exact decimals.
    """
    if product not in PRODUCTS:
        raise FetchError(f"export is one of {', '.join(PRODUCTS)}, not {product!r}")
    if end < start:
        raise FetchError(f"the end day {end} is before the start day {start}")
    digits = scale_digits(scale)
    today = today or utc_today()
    f = folder(instrument)
    result = ExportResult()
    lo_ms, hi_ms = _ms(start), _ms(end) + 86_400_000  # not end + 1 day: 9999-12-31 has none

    if product == "1d":
        held, lacking = day_candle_units(store, f, side, start, end, today)
    else:
        wanted = units(product, f, start, end, [side], today)
        held = [u for u in wanted if store.state(u.key) == "have"]
        lacking = [u for u in wanted if store.state(u.key) != "have"]
    # the header only now: a range that is refused has written nothing
    w = csv.writer(out, lineterminator="\n")
    w.writerow(TICK_HEADER if product == "ticks" else CANDLE_HEADER)
    # a file the bucket was asked for and does not have (a weekend) is not one to fetch
    result.missing = [u for u in lacking if store.state(u.key) != "absent"]

    for u in held:
        data = store.read(u.key)
        if data is None:  # pragma: no cover - state() said we hold it a moment ago
            result.missing.append(u)
            continue
        result.files += 1
        if product == "ticks":
            for t in iter_ticks(data, u):
                if lo_ms <= t.time_ms < hi_ms:
                    result.below_zero += below_zero(t)
                    row = [
                        str(t.time_ms),
                        format_price(t.ask, digits),
                        format_price(t.bid, digits),
                        format_volume(t.ask_volume),
                        format_volume(t.bid_volume),
                    ]
                    _emit(w, row, result)
        else:
            last = None
            for c in decode_candles(data, u):
                last = c
                if drop_flat and is_flat(c):
                    continue
                if lo_ms <= c.time_ms < hi_ms:
                    result.out_of_range += out_of_range(c)
                    result.below_zero += below_zero(c)
                    row = [
                        str(c.time_ms),
                        format_price(c.open, digits),
                        format_price(c.high, digits),
                        format_price(c.low, digits),
                        format_price(c.close, digits),
                        format_volume(c.volume),
                    ]
                    _emit(w, row, result)
            if last and _ends_with_a_placeholder(u, last) and lo_ms <= last.time_ms < hi_ms:
                result.flat_ends.append(u)

    return result


def _ends_with_a_placeholder(unit: Unit, last: CandleRow) -> bool:
    """A month's hourly or daily file, of a month from July 2026 on, whose last record is
    flat. Whether the market was closed then cannot be told from the file."""
    month_file = 86_400 < unit.span_s <= 31 * 86_400
    end_ms = (int(unit.start.timestamp()) + unit.span_s - (unit.step_s or 0)) * 1000
    recent = unit.start.date() >= PLACEHOLDER_FROM

    return month_file and recent and last.time_ms == end_ms and is_flat(last)


def _emit(w: Any, row: list[str], result: ExportResult) -> None:
    w.writerow(row)
    result.rows += 1
    if result.first_row is None:
        result.first_row = row


#: the name under which Linux keeps a file's access-control list
_ACL = "system.posix_acl_access"
#: a file has no such list, or its file system knows none (not every system has all three)
_NO_LIST = tuple(
    getattr(errno, name) for name in ("ENODATA", "ENOTSUP", "EOPNOTSUPP") if hasattr(errno, name)
)


@contextlib.contextmanager
def atomic_text_file(path: Path) -> Iterator[TextIO]:
    """Write a text file that appears whole or not at all: a failure leaves no partial CSV
    and no ``.part`` file. A path that cannot be written (no file name, a directory, a file
    that is read-only or held open by another program, a missing or unwritable folder) is a
    FetchError naming it, raised before anything is written: that is the caller's mistake,
    not a failure of the store.

    A symbolic link is refused, not followed and not replaced. Followed, whoever made the
    name first in a folder others can write to (``/tmp``) would choose which of the user's
    files becomes a CSV; the system refuses a redirect through such a link, and only the
    system knows that rule. Replaced, the file the user meant would be left as it was.

    A name is looked at once and then never trusted again: in a folder others can write
    to, it can be made to mean another file between any two steps. What the old file was
    is read from one open handle of it; what the new file gets of that (see ``_as_before``)
    is given through the new file's own handle. Until then the new file is its owner's
    alone. The one thing done by name at the end is the rename, which moves whatever
    carries the temporary name and changes no other file."""
    if not path.name:
        raise FetchError(f"cannot write {str(path)!r}: it has no file name")
    try:
        was: os.stat_result | None = os.lstat(path)
    except FileNotFoundError:
        was = None
    except OSError as e:  # a folder that may not be searched, a name that is too long
        raise FetchError(f"cannot write {path}: {e.strerror or e}") from e
    not_a_file = (
        f"cannot write {path}: it is not a regular file. Use `--out -` and redirect the "
        f"output instead"
    )
    if was is not None:
        if stat.S_ISLNK(was.st_mode):
            raise FetchError(
                f"cannot write {path}: it is a symbolic link. Name the file it points to, or "
                f"use `--out -` and redirect the output"
            )
        if stat.S_ISDIR(was.st_mode):
            raise FetchError(f"cannot write {path}: it is a directory; give a file name")
        if not stat.S_ISREG(was.st_mode):
            # a pipe, a device: the finished file would take its place, and its reader get
            # nothing
            raise FetchError(not_a_file)
    old: os.stat_result | None = None
    listed: tuple[bool, bytes | None] = (True, None)
    if was is not None:
        # found out now, not when the finished file is put in its place: a read-only file,
        # one another program holds open (Windows). Opened for writing and closed again:
        # nothing of it changes. Never through a link, and never waiting on a pipe, should
        # the name have changed hands since the look above
        probe = os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(path, probe | getattr(os, "O_BINARY", 0))
            try:
                old = os.fstat(fd)
                listed = _acl_of(fd)
            finally:
                os.close(fd)
        except OSError as e:
            raise FetchError(f"cannot write {path}: {e.strerror or e}") from e
        if not stat.S_ISREG(old.st_mode):
            raise FetchError(not_a_file)
    # a name of this run's own: two exports to one file cannot write into each other's, and
    # nobody can put a link where the file will be made. It is made new, never opened
    # through a link, and in binary mode (Windows would turn every \n into \r\n otherwise).
    # In place of an existing file it is made for its owner alone: its group is not the old
    # file's yet, so the old file's bits would open it to the wrong people while it grows
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(4)}.part")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    made: int | None = None
    f: TextIO | None = None
    # one block from the making of the file to the rename: an interrupt is raised between
    # any two steps, also right after the call that made the file or the one that closed it
    try:
        made = os.open(tmp, flags, 0o666 if old is None else 0o600)
        f = os.fdopen(made, "w", newline="")
        yield f
        f.flush()
        os.fsync(f.fileno())
        if old is not None:
            _as_before(f.fileno(), old, listed)
        f.close()
        os.replace(tmp, path)
    except BaseException as e:
        try:
            with contextlib.suppress(OSError):
                if f is not None:
                    f.close()
                elif made is not None:
                    os.close(made)
        finally:
            # also when a second interrupt cut the closing short (a close can take its
            # time on a network share). Not when the file could not be made: what carries
            # the name then (it is taken: one chance in four thousand million, or
            # somebody's doing) is not this run's. After the rename nothing carries the
            # name any more
            if made is not None or not isinstance(e, OSError):
                with contextlib.suppress(OSError):  # the first error is the one to report
                    tmp.unlink(missing_ok=True)
        if isinstance(e, OSError):
            # the disk filled up, the folder went away: the store's own failures arrive as
            # StoreError, so a bare OSError here is this file's
            raise FetchError(f"cannot write {path}: {e.strerror or e}") from e
        raise


def _acl_of(fd: int) -> tuple[bool, bytes | None]:
    """An open file's access-control list as Linux hands it out, and before it whether the
    answer can be relied on. With such a list the group's permission bits are not the
    group's: they are the most that anyone the list names may do. No list, or a system
    that keeps none this way: ``(True, None)``."""
    get = getattr(os, "getxattr", None)
    if get is None:
        return True, None
    try:
        return True, get(fd, _ACL)
    except OSError as e:
        return e.errno in _NO_LIST, None


#: where Linux says which number it shows for a group that has none in a user namespace, and
#: which groups have a number in this one
_OVERFLOW_GID = "/proc/sys/kernel/overflowgid"
_GID_MAP = "/proc/self/gid_map"
#: the number as the kernel starts with it, for a /proc that has no /proc/sys (one mounted
#: with subset=pid, as a hardened systemd unit has it) and still says which groups have one
_OVERFLOW_DEFAULT = 65534


def _a_stand_in(gid: int) -> bool:
    """True when ``gid`` may not be the file's group at all. In a user namespace (a rootless
    container) Linux shows one number, 65534 unless it was set otherwise, for every group
    the namespace has no number for, and in there that number is a group of its own: given
    it, the new file would belong to that group and not to the old file's. Whether a file
    shown with it has that group or one without a number cannot be told. Outside a user
    namespace, on another system, or where /proc does not say which groups have a number:
    False."""
    try:
        try:
            with open(_OVERFLOW_GID, encoding="ascii") as f:
                shown = int(f.read())
        except OSError:
            shown = _OVERFLOW_DEFAULT
        if gid != shown:
            return False
        with open(_GID_MAP, encoding="ascii") as f:
            # the first namespace has a number for every group: one line, "0 0 4294967295"
            return f.read().split() != ["0", "0", "4294967295"]
    except (OSError, ValueError):
        return False


def _as_before(fd: int, old: os.stat_result, listed: tuple[bool, bytes | None]) -> None:
    """Give the open file that is about to replace another the other's group, its
    access-control list (or none, if it had none) and its permission bits, so that nobody
    can read or write the new file who could not read or write the old one. Where the group
    or the list cannot be given, the group's bits are cut down to what everybody had. Never
    the setuid, setgid or sticky bit.

    All of it through the handle. By name it could be turned against another file: whoever
    may write the folder can put a link under the temporary name while the rows are written.

    Best effort, like the store's own files: where the system refuses, the file stays as it
    was made, for its owner alone."""
    mode = stat.S_IMODE(old.st_mode) & 0o777
    exact, acl = listed
    if _a_stand_in(old.st_gid):
        # nothing to pass on, and nothing to compare: the same number on the new file (a
        # folder gives its group to what is made in it) would say nothing either. Where the
        # two are in truth one group, its bits are cut all the same: it cannot be told
        exact = False
    else:
        try:
            if os.fstat(fd).st_gid != old.st_gid:
                os.fchown(fd, -1, old.st_gid)
        except (OSError, AttributeError):  # not a member of that group; no fchown (Windows)
            exact = False
    if hasattr(os, "setxattr"):
        try:
            if exact and acl is not None:
                os.setxattr(fd, _ACL, acl)
            else:
                # the folder may have given the new file a list of its own: the old file
                # had none, or one that cannot be passed on
                os.removexattr(fd, _ACL)
        except OSError as e:
            if (exact and acl is not None) or e.errno not in _NO_LIST:
                exact = False
    if exact:
        # a call that came back is not yet a thing done, should a file system take a
        # change and not make it: what counts is what the file has now
        try:
            exact = os.fstat(fd).st_gid == old.st_gid and _acl_of(fd) == (True, acl)
        except OSError:
            exact = False
    if not exact:
        mode = (mode & 0o707) | (mode & (mode << 3) & 0o070)
    with contextlib.suppress(OSError, AttributeError):  # no fchmod: Windows before 3.13
        os.fchmod(fd, mode)
