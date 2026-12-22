"""Instrument names, price scales, and what the bucket says about where an instrument starts."""

from __future__ import annotations

import datetime as dt
import functools
import json
import re
import struct
from importlib import resources
from typing import Any

from .decode import scale_digits
from .errors import DecodeError, FetchError, TooLong
from .layout import folder, is_folder
from .remote import Remote

__all__ = ["history_start", "known_scales", "list_instruments", "parse_history_start", "scale_of"]


@functools.cache
def known_scales() -> dict[str, dict[str, Any]]:
    """The built-in table: bucket folder -> {"name", "scale"}."""
    text = resources.files("fx_tick_fetch").joinpath("instruments.json").read_text()
    table: dict[str, dict[str, Any]] = json.loads(text)["instruments"]

    return table


def scale_of(name: str, override: int | None = None) -> int:
    """The price divisor of an instrument: the table's, or ``override`` for one it lacks."""
    if override is not None:
        scale_digits(override)

        return int(override)
    f = folder(name)
    table = known_scales()

    if f not in table and f.upper() in table:
        raise FetchError(
            f"no price scale for {f}: a name typed in mixed case is taken as it is written, "
            f"because the bucket's folder names are case-sensitive. {f.upper()} is in the "
            f"built-in table: type the name in one case"
        )
    if f not in table:
        raise FetchError(
            f"no price scale for {f}: it is not in the built-in table. Pass --scale N "
            f"(price = stored integer / N, e.g. 100000 for EUR/USD, 1000 for USD/JPY) "
            f"and check a decoded price against one you know"
        )

    return int(table[f]["scale"])


#: top-level folders that hold no instrument: two such "job-<uuid>" folders were in the
#: bucket in December 2026
_NOT_AN_INSTRUMENT = re.compile(r"metadata|job-[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def list_instruments(remote: Remote) -> list[str]:
    """Every instrument folder of the bucket (three listing requests at the time of writing).
    A name that could not be a folder this tool fetches (see ``layout.is_folder``) is left out."""
    return sorted(
        d for d in remote.list_dirs("") if is_folder(d) and not _NOT_AN_INSTRUMENT.fullmatch(d)
    )


_PERIODS = {0: "ticks", 60_000: "1m", 3_600_000: "1h", 86_400_000: "1d"}
#: the most HistoryStart.bi5 may be: the ones seen are under a hundred bytes
_HISTORY_MAX = 4096


def parse_history_start(data: bytes) -> dict[str, dt.datetime]:
    """``<F>/metadata/HistoryStart.bi5``: pairs of (period in ms, first time in ms) as big-endian
    int64, for ticks (0), minutes, hours and days. Not documented by Dukascopy: this is what
    was observed (docs/data-format.md). Unknown periods are ignored."""
    if len(data) % 16:
        raise DecodeError(f"HistoryStart is {len(data)} bytes, not a whole number of pairs")
    out: dict[str, dt.datetime] = {}

    for i in range(0, len(data), 16):
        period, first = struct.unpack_from(">qq", data, i)
        name = _PERIODS.get(period)
        if name and 0 < first < 4_102_444_800_000:
            out[name] = dt.datetime.fromtimestamp(first / 1000, dt.UTC)

    return out


def history_start(remote: Remote, instrument: str) -> dict[str, dt.datetime]:
    f = folder(instrument)
    key = f"{f}/metadata/HistoryStart.bi5"

    try:
        data = remote.get(key, max_bytes=_HISTORY_MAX)
    except TooLong:
        raise DecodeError(
            f"{key}: larger than {_HISTORY_MAX:,} bytes, not the small file this tool knows"
        ) from None

    return parse_history_start(data)
