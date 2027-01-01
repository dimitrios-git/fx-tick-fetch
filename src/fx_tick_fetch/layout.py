"""Which bucket key holds what, and when it is final.

Every file this tool fetches is a :class:`Unit`: a key, the moment its time counts from, and
the last UTC day it covers. See ``docs/data-format.md`` for how these were found.

Months count from 00: January is ``00``.
"""

from __future__ import annotations

import calendar
import datetime as dt
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from .errors import FetchError

__all__ = [
    "MAX_UNITS",
    "MONTH_FILES_FROM",
    "PRODUCTS",
    "SETTLE_DAYS",
    "SIDES",
    "TIMEFRAMES",
    "YEAR_FILE_DAYS",
    "Unit",
    "can_be_absent",
    "check_key",
    "day_unit_month",
    "day_unit_year",
    "days",
    "folder",
    "hour_unit",
    "is_folder",
    "is_key",
    "listing_prefix",
    "minute_unit",
    "month_files",
    "months",
    "settled",
    "tick_unit",
    "units",
    "utc_today",
    "year_file_due",
    "year_file_of",
]

#: a file is fetched only once the last day it covers is this many days old: a newer file may
#: still be written or revised. This is the tool's own margin, not a Dukascopy rule.
SETTLE_DAYS = 3
#: how long after a year's end its daily candles are still taken from the month files, as
#: during the year: when a finished year's year-level file is first written was not observed
YEAR_FILE_DAYS = 31
#: the first year seen to have month-level daily files; an earlier year has its year file only
MONTH_FILES_FROM = 2003
#: the most day-level files one command plans. Far above any instrument's whole history (the
#: ticks, or both sides of the minutes, of every day since 2003 are under 20,000 files): it
#: stops a mistyped year from building millions of them
MAX_UNITS = 100_000
SIDES = ("BID", "ASK")
TIMEFRAMES = ("1m", "1h", "1d")
PRODUCTS = ("ticks", *TIMEFRAMES)

_KEY = re.compile(r"[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*")
_MONTH_DAY_KEY = re.compile(r"([A-Za-z0-9_-]+/[0-9]{4})/[0-9]{2}/((?:BID|ASK)_candles_day_1\.bi5)")
_NAME = re.compile(r"[A-Za-z0-9_./-]+")
_FOLDER = re.compile(r"[A-Za-z0-9_-]+")
_STEP = {"1m": 60, "1h": 3600, "1d": 86400}
_DAY = 86400


@dataclass(frozen=True, slots=True)
class Unit:
    """One file of the bucket."""

    key: str
    product: str  # "ticks", "1m", "1h" or "1d"
    side: str | None  # "BID", "ASK", or None for ticks
    start: dt.datetime  # UTC moment the file's times count from
    end_day: dt.date  # the last UTC day the file covers
    span_s: int  # seconds from ``start`` that the file covers

    @property
    def step_s(self) -> int | None:
        """Seconds between candle records; None for ticks."""
        return _STEP.get(self.product)


def utc_today() -> dt.date:
    return dt.datetime.now(dt.UTC).date()


def folder(name: str) -> str:
    """The bucket's folder for an instrument: 'DEU.IDX/EUR' or 'deuidxeur' -> 'DEUIDXEUR'.

    A name typed in one case is upper-cased: that is how nearly every folder is written. The
    bucket's names are case-sensitive, though, and a few have lowercase letters in them
    ('BAYGnDEEUR'), so a name typed in mixed case is taken as it is written.
    """
    typed = name.strip()
    f = typed.replace("/", "").replace(".", "")
    if f in (f.upper(), f.lower()):
        f = f.upper()

    if ".." in name or not _NAME.fullmatch(typed) or not _FOLDER.fullmatch(f):
        raise FetchError(
            f"{name!r} is not an instrument name (letters, digits, '/', '.', '_' and '-')"
        )

    return f


def is_folder(name: str) -> bool:
    """True for a name that can be an instrument folder: letters, digits, '_' and '-' only.
    A listing is the bucket's to write: a name with anything else in it (a control character,
    a path) is never printed, cached or fetched."""
    return bool(_FOLDER.fullmatch(name))


def is_key(key: str) -> bool:
    """True for a key this tool will touch: plain path segments, never '..', never absolute."""
    return bool(_KEY.fullmatch(key)) and not {".", ".."} & set(key.split("/"))


def check_key(key: str) -> str:
    if not is_key(key):
        raise FetchError(f"not a bucket key this tool will touch: {key!r}")

    return key


def listing_prefix(key: str) -> str:
    """The one listing that tells whether a key exists and how big it is.

    A day or month file shares its month's listing (``F/YYYY/MM/``, about a hundred keys). A
    key one level up (a year file, a monthly minute file, ``metadata/...``) is its own prefix.
    """
    parts = check_key(key).split("/")

    if len(parts) <= 3:
        return key

    return "/".join(parts[:3]) + "/"


def days(start: dt.date, end: dt.date) -> Iterator[dt.date]:
    # by ordinal: adding a day to 9999-12-31 would overflow
    for n in range(start.toordinal(), end.toordinal() + 1):
        yield dt.date.fromordinal(n)


def settled(unit: Unit, today: dt.date | None = None) -> bool:
    """True once the last day the file covers is at least SETTLE_DAYS old (UTC dates)."""
    return ((today or utc_today()) - unit.end_day).days >= SETTLE_DAYS


def can_be_absent(unit: Unit, today: dt.date | None = None) -> bool:
    """True once a file the bucket does not list may be recorded as not existing.

    For a day's or a month's file that is when it is settled: those were seen to be written
    within a day of their period's end. When a finished year's file is written was not
    observed, so it is called absent only YEAR_FILE_DAYS after the year: recorded too early,
    it would never be asked for again.
    """
    wait = YEAR_FILE_DAYS if unit.span_s > 31 * 86_400 else SETTLE_DAYS

    return ((today or utc_today()) - unit.end_day).days >= wait


def year_file_due(year: int, today: dt.date | None = None) -> bool:
    """True once a finished year's daily candles are asked for as its one year-level file:
    YEAR_FILE_DAYS after the year ended. Until then they come from the month files."""
    return ((today or utc_today()) - dt.date(year, 12, 31)).days >= YEAR_FILE_DAYS


def _utc(y: int, m: int = 1, d: int = 1) -> dt.datetime:
    return dt.datetime(y, m, d, tzinfo=dt.UTC)


def _check_side(side: str) -> str:
    if side not in SIDES:
        raise FetchError(f"side is BID or ASK, not {side!r}")

    return side


def tick_unit(f: str, day: dt.date) -> Unit:
    key = f"{f}/{day.year:04d}/{day.month - 1:02d}/{day.day:02d}_ticks.bi5"

    return Unit(key, "ticks", None, _utc(day.year, day.month, day.day), day, _DAY)


def minute_unit(f: str, side: str, day: dt.date) -> Unit:
    key = (
        f"{f}/{day.year:04d}/{day.month - 1:02d}/{day.day:02d}/"
        f"{_check_side(side)}_candles_min_1.bi5"
    )

    return Unit(key, "1m", side, _utc(day.year, day.month, day.day), day, _DAY)


def _month_unit(f: str, side: str, product: str, y: int, m: int) -> Unit:
    name = "hour" if product == "1h" else "day"
    ndays = calendar.monthrange(y, m)[1]
    key = f"{f}/{y:04d}/{m - 1:02d}/{_check_side(side)}_candles_{name}_1.bi5"

    return Unit(key, product, side, _utc(y, m), dt.date(y, m, ndays), ndays * _DAY)


def hour_unit(f: str, side: str, y: int, m: int) -> Unit:
    """A month of hourly candles. It exists once the month is over."""
    return _month_unit(f, side, "1h", y, m)


def day_unit_month(f: str, side: str, y: int, m: int) -> Unit:
    """A month of daily candles. It exists once the month is over."""
    return _month_unit(f, side, "1d", y, m)


def day_unit_year(f: str, side: str, y: int) -> Unit:
    """A year of daily candles. The only daily file before 2003; later it exists once the
    year is over."""
    ndays = 366 if calendar.isleap(y) else 365
    key = f"{f}/{y:04d}/{_check_side(side)}_candles_day_1.bi5"

    return Unit(key, "1d", side, _utc(y), dt.date(y, 12, 31), ndays * _DAY)


def year_file_of(key: str) -> str | None:
    """The key of the year-level daily file that covers a month-level daily file; None for
    any other key. Where that year file is held, nothing reads the month's file any more."""
    m = _MONTH_DAY_KEY.fullmatch(key)

    return f"{m[1]}/{m[2]}" if m else None


def unit_of(key: str) -> Unit | None:
    """The file a key names, or None for a key this tool does not write. The month in a key
    counts from 00."""
    parts = key.split("/")
    name = parts[-1]
    side = name.split("_")[0]
    try:
        y = int(parts[1])
        if name.endswith("_ticks.bi5"):
            u = tick_unit(parts[0], dt.date(y, int(parts[2]) + 1, int(side)))
        elif name.endswith("_candles_min_1.bi5"):
            u = minute_unit(parts[0], side, dt.date(y, int(parts[2]) + 1, int(parts[3])))
        elif name.endswith("_candles_hour_1.bi5"):
            u = hour_unit(parts[0], side, y, int(parts[2]) + 1)
        elif len(parts) == 3:
            u = day_unit_year(parts[0], side, y)
        else:
            u = day_unit_month(parts[0], side, y, int(parts[2]) + 1)
    except (FetchError, ValueError, IndexError):
        return None

    # every other way a key can be wrong shows here: what was built is not that key
    return u if u.key == key else None


def month_files(unit: Unit, start: dt.date, end: dt.date) -> list[Unit]:
    """The month-level daily files that hold what a year-level one would, for the UTC days
    start..end: what to fetch when the bucket has no year file. An instrument that stopped
    during a year has none for that year, yet has the files of its months.

    Empty for any other kind of file, and for a year before MONTH_FILES_FROM.
    """
    year = unit.start.year
    if unit.product != "1d" or unit.side is None or unit.span_s <= 31 * _DAY:
        return []
    if year < MONTH_FILES_FROM:
        return []
    lo, hi = max(start, dt.date(year, 1, 1)), min(end, dt.date(year, 12, 31))
    f = unit.key.split("/")[0]

    return [day_unit_month(f, unit.side, year, m) for _, m in months(lo, hi)]


def months(start: dt.date, end: dt.date) -> Iterator[tuple[int, int]]:
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def units(
    product: str,
    instrument: str,
    start: dt.date,
    end: dt.date,
    sides: Iterable[str] = SIDES,
    today: dt.date | None = None,
) -> list[Unit]:
    """The files to fetch for a product over UTC days start..end, in key order.

    Daily candles come from the year file for a year that ended at least YEAR_FILE_DAYS ago
    and from the month files for a newer year. ``month_files`` gives the files to use when
    the bucket turns out to have no year file.
    """
    if product not in PRODUCTS:
        raise FetchError(f"product is one of {', '.join(PRODUCTS)}, not {product!r}")
    if end < start:
        raise FetchError(f"the end day {end} is before the start day {start}")
    f = folder(instrument)
    sides = tuple(_check_side(s) for s in sides)
    n_days = end.toordinal() - start.toordinal() + 1
    n_files = n_days * {"ticks": 1, "1m": len(sides)}.get(product, 0)
    if n_files > MAX_UNITS:
        raise FetchError(
            f"{start} to {end} is {n_days:,} days and {n_files:,} files: more than one command "
            f"handles ({MAX_UNITS:,}). Is a year mistyped? Narrow the range"
        )
    today = today or utc_today()
    out: dict[str, Unit] = {}

    if product == "ticks":
        for d in days(start, end):
            u = tick_unit(f, d)
            out[u.key] = u
    elif product == "1m":
        for d in days(start, end):
            for s in sides:
                u = minute_unit(f, s, d)
                out[u.key] = u
    elif product == "1h":
        for y, m in months(start, end):
            for s in sides:
                u = hour_unit(f, s, y, m)
                out[u.key] = u
    else:
        for s in sides:
            for y in range(start.year, end.year + 1):
                if year_file_due(y, today):
                    u = day_unit_year(f, s, y)
                    out[u.key] = u
                    continue
                for _, m in months(max(start, dt.date(y, 1, 1)), min(end, dt.date(y, 12, 31))):
                    u = day_unit_month(f, s, y, m)
                    out[u.key] = u

    return [out[k] for k in sorted(out)]
