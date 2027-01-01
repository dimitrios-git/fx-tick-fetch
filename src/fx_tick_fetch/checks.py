"""Checks on what the store holds: ``verify`` (is it intact, is it still what the bucket has)
and ``gaps`` (what of a range is missing)."""

from __future__ import annotations

import datetime as dt
import hashlib
import random
from collections.abc import Sequence
from dataclasses import dataclass, field

from .errors import FetchError
from .export import day_candle_units
from .fetch import Plan
from .layout import Unit, folder, listing_prefix, unit_of, units, utc_today
from .remote import Remote
from .store import Store

__all__ = [
    "GapReport",
    "VerifyResult",
    "gaps",
    "label",
    "plan_refetch",
    "ranges",
    "select_keys",
    "verify",
]


@dataclass
class VerifyResult:
    checked: int = 0
    ok: int = 0
    #: the bucket's file is not the one held (ETag or size differ): it was revised
    changed: list[str] = field(default_factory=list)
    #: the bucket no longer lists the file
    gone: list[str] = field(default_factory=list)
    #: the file on disk has the wrong size or hash
    damaged: list[str] = field(default_factory=list)
    #: the index says we hold it but the file is not on disk
    missing_local: list[str] = field(default_factory=list)
    #: files whose bytes could not be hashed (multipart or unknown ETag)
    unhashed: int = 0
    asked_bucket: bool = False
    #: what the listings said, for the months that were asked about
    listed: dict[str, tuple[int, str]] = field(default_factory=dict)
    prefixes: set[str] = field(default_factory=set)

    @property
    def problems(self) -> int:
        return len(self.changed) + len(self.gone) + len(self.damaged) + len(self.missing_local)


def select_keys(held: Sequence[str], sample: int | None, seed: int | None = None) -> list[str]:
    """Which held keys to check. ``sample`` None means all. Without a seed the sample is
    evenly spaced over the sorted keys (the same every time); with one it is random but
    reproducible."""
    keys = sorted(held)
    if sample is None or sample >= len(keys):
        return keys
    if sample <= 0:
        return []
    if seed is not None:
        return sorted(random.Random(seed).sample(keys, sample))  # noqa: S311 - not for security

    return [keys[(i * len(keys)) // sample] for i in range(sample)]


def _local_state(store: Store, key: str, res: VerifyResult) -> bool:
    """Check one file on disk. True if it is fine (or cannot be judged further)."""
    size, etag, _ = store.index[key]
    path = store.path(key)

    if not path.exists():
        res.missing_local.append(key)

        return False
    if path.stat().st_size != size:
        res.damaged.append(key)

        return False
    if not etag or "-" in etag:
        res.unhashed += 1

        return True
    if hashlib.md5(path.read_bytes(), usedforsecurity=False).hexdigest() != etag:
        res.damaged.append(key)

        return False

    return True


def verify(store: Store, keys: Sequence[str], remote: Remote | None) -> VerifyResult:
    """Check held files: on disk (size and hash against the index) and, with a ``remote``,
    against the bucket's current listing (one listing per month; nothing is downloaded)."""
    res = VerifyResult(checked=len(keys))
    sound = [k for k in keys if _local_state(store, k, res)]
    bad_remote: set[str] = set()

    if remote is not None:
        res.asked_bucket = True
        listed = res.listed
        res.prefixes = {listing_prefix(k) for k in sound}
        for prefix in sorted(res.prefixes):
            listed.update(remote.list_prefix(prefix))
        for k in sound:
            size, etag, _ = store.index[k]
            got = listed.get(k)
            if got is None:
                res.gone.append(k)
                bad_remote.add(k)
            elif etag and got != (size, etag):
                res.changed.append(k)
                bad_remote.add(k)
    res.ok = len([k for k in sound if k not in bad_remote])

    return res


def plan_refetch(res: VerifyResult, remote: Remote) -> Plan:
    """What would replace the files ``verify`` found changed, damaged or missing on disk:
    the bucket's current version of each. One it no longer lists is left as it is."""
    wanted = [*res.changed, *res.damaged, *res.missing_local]
    # a month whose only held files are damaged or missing was not listed yet
    more = {listing_prefix(k) for k in wanted} - res.prefixes
    for prefix in sorted(more):
        res.listed.update(remote.list_prefix(prefix))
    res.prefixes |= more
    plan = Plan(units=[], list_requests=len(res.prefixes))

    for key in wanted:
        u, got = unit_of(key), res.listed.get(key)
        if u is None:
            continue
        plan.units.append(u)
        if got is None:
            plan.missing.append(u)
        else:
            plan.fetch.append((u, *got))

    return plan


@dataclass
class GapReport:
    product: str
    held: list[Unit] = field(default_factory=list)
    #: the bucket had no such file when it was asked (a weekend, a holiday, before the
    #: instrument's data starts, after it ends)
    absent: list[Unit] = field(default_factory=list)
    #: not fetched yet, or damaged on disk
    not_held: list[Unit] = field(default_factory=list)


def gaps(
    store: Store,
    product: str,
    instrument: str,
    start: dt.date,
    end: dt.date,
    side: str = "BID",
    today: dt.date | None = None,
) -> GapReport:
    """Which files of a range the store holds, knows to be absent, or has never settled.

    No market calendar is applied: whether a missing day is a holiday is the bucket's answer
    (``absent``), not this tool's guess.
    """
    if end < start:  # every product, 1d included (it does not go through ``units``)
        raise FetchError(f"the end day {end} is before the start day {start}")
    today = today or utc_today()
    report = GapReport(product)
    f = folder(instrument)

    if product == "1d":
        report.held, missing = day_candle_units(store, f, side, start, end, today)
    else:
        wanted = units(product, f, start, end, [side], today)
        report.held = [u for u in wanted if store.state(u.key) == "have"]
        missing = [u for u in wanted if store.state(u.key) != "have"]
    for u in missing:
        (report.absent if store.state(u.key) == "absent" else report.not_held).append(u)

    return report


def label(u: Unit) -> str:
    """A file's period as short text: a day, a month or a year."""
    # not strftime: it does not pad a year before 1000 on every system
    s = u.start
    if u.product in ("ticks", "1m"):
        return f"{s.year:04d}-{s.month:02d}-{s.day:02d}"

    return f"{s.year:04d}" if u.key.count("/") == 2 else f"{s.year:04d}-{s.month:02d}"


def ranges(us: Sequence[Unit], limit: int = 40) -> str:
    """Consecutive days joined into ranges: '2024-01-03..2024-01-05, 2024-02-01'."""
    if not us:
        return "none"
    out: list[str] = []
    if us[0].product not in ("ticks", "1m"):
        out = list(dict.fromkeys(label(u) for u in us))
    else:
        run: list[dt.date] = []
        ds = sorted({u.start.date() for u in us})
        for d in ds:
            if run and d - run[-1] == dt.timedelta(days=1):
                run.append(d)
            else:
                if run:
                    out.append(_run(run))
                run = [d]
        out.append(_run(run))
    if len(out) > limit:
        return ", ".join(out[:limit]) + f", ... and {len(out) - limit:,} more"

    return ", ".join(out)


def _run(run: list[dt.date]) -> str:
    return run[0].isoformat() if len(run) == 1 else f"{run[0].isoformat()}..{run[-1].isoformat()}"
