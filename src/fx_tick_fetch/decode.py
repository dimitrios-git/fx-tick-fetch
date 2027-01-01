"""Decoders for the bucket's files. Prices stay integers here; ``scale`` turns them into text.

A file that does not look like what its name says raises :class:`DecodeError` instead of
being guessed at. What the checks can and cannot catch is spelled out in each docstring. See
``docs/data-format.md`` for the layouts.
"""

from __future__ import annotations

import lzma
import math
import struct
from collections.abc import Iterator
from decimal import Decimal
from typing import NamedTuple

from .errors import DecodeError, FetchError
from .layout import Unit

__all__ = [
    "CandleRow",
    "TickRow",
    "below_zero",
    "decode_candles",
    "decode_ticks",
    "format_price",
    "format_volume",
    "is_flat",
    "iter_ticks",
    "out_of_range",
    "scale_digits",
]

CANDLE = struct.Struct(">IIIIIf")  # seconds, open, close, low, high, volume
_F32 = struct.Struct(">f")
TICK = struct.Struct(">IIIff")  # milliseconds, ask, bid, ask volume, bid volume
#: the most a tick file may decompress to: a bomb is refused. The largest day found in the
#: bucket (listings of twenty busy instrument-years, December 2026) was 16.1 MiB: 846,229 ticks
MAX_TICK_RAW = 64 * 1024 * 1024
#: the memory the LZMA decoder itself may use. Every file seen declares a 4 MiB dictionary; a
#: header that declares gigabytes is refused instead of allocated
LZMA_MEMLIMIT = 128 * 1024 * 1024
_DAY_MS = 86_400_000


class CandleRow(NamedTuple):
    time_ms: int
    open: int
    high: int
    low: int
    close: int
    volume: float


class TickRow(NamedTuple):
    time_ms: int
    ask: int
    bid: int
    ask_volume: float
    bid_volume: float


def _decompress(data: bytes, max_raw: int, key: str) -> bytes:
    """The bytes inside an "LZMA alone" file, never more than ``max_raw`` of them. ``key``
    names the file in the error: an export reads thousands of them."""
    if not data:
        return b""
    d = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE, memlimit=LZMA_MEMLIMIT)
    try:
        raw = d.decompress(data, max_length=max_raw + 1)
    except MemoryError:
        # the machine's memory, not the file: a header that asks for more than the decoder
        # may use is liblzma's own error, below. Not a DecodeError: the file may be sound
        raise FetchError(f"{key}: not enough memory to unpack it") from None
    except lzma.LZMAError as e:
        why = str(e)
        if "memory" in why.lower():
            # garbage read as an LZMA header usually "declares" a dictionary of gigabytes
            why = f"its header asks for more than {LZMA_MEMLIMIT // 2**20} MiB of memory"
        raise DecodeError(f"{key}: not a valid LZMA file: {why}") from None
    if len(raw) > max_raw:
        raise DecodeError(f"{key}: decompresses to more than {max_raw:,} bytes: refused")
    if not d.eof:
        raise DecodeError(f"{key}: the LZMA stream ends early: the file is truncated")
    if d.unused_data:
        raise DecodeError(f"{key}: {len(d.unused_data)} bytes follow the end of the LZMA stream")

    return raw


def same_content(old: bytes, new: bytes, key: str) -> bool | None:
    """Whether two versions of a file hold the same records, however they were packed. None
    if either cannot be unpacked."""
    try:
        return _decompress(old, MAX_TICK_RAW, key) == _decompress(new, MAX_TICK_RAW, key)
    except DecodeError:
        return None


def decode_candles(data: bytes, unit: Unit) -> list[CandleRow]:
    """A candle file (minute, hour or day; BID or ASK) as rows with times in ms since the epoch.

    LZMA, then 24-byte big-endian records. Checked on every record: the time is a whole
    number of steps, inside the period, and later than the record before; low is not above
    high; open and close lie inside low..high; the volume is a finite number. (One below zero
    is the bucket's and is kept: see :func:`below_zero`.) A wrong layout fails here, not in an
    analysis.
    A file with more records than its period has steps is refused before it is unpacked.

    One exception: in a year-level daily file an open or close outside low..high is NOT
    refused, because the bucket's old ones have such records (see :func:`out_of_range`). No
    minute, hourly or month-level daily file examined has one.
    These checks cannot tell a wrong *price scale*: nothing in the file says what the scale is.
    """
    step = unit.step_s
    if step is None:
        raise FetchError(f"{unit.key} is not a candle file")
    raw = _decompress(data, unit.span_s // step * CANDLE.size, unit.key)

    if len(raw) % CANDLE.size:
        raise DecodeError(
            f"{unit.key}: {len(raw)} bytes is not a whole number of {CANDLE.size}-byte records"
        )
    base = int(unit.start.timestamp())
    year_file = unit.span_s > 31 * 86_400
    out: list[CandleRow] = []
    last = -1

    for i in range(0, len(raw), CANDLE.size):
        sec, o, c, lo, hi, vol = CANDLE.unpack_from(raw, i)
        n = i // CANDLE.size
        if sec % step or sec >= unit.span_s or sec <= last:
            raise DecodeError(f"{unit.key}: record {n} has time {sec} s, which does not fit")
        if lo > hi:
            raise DecodeError(f"{unit.key}: record {n}: low is above high")
        if not (year_file or (lo <= o <= hi and lo <= c <= hi)):
            raise DecodeError(f"{unit.key}: record {n}: open or close is outside low..high")
        if not math.isfinite(vol):
            raise DecodeError(f"{unit.key}: record {n}: the volume is not a finite number")
        last = sec
        out.append(CandleRow((base + sec) * 1000, o, hi, lo, c, vol))

    return out


def iter_ticks(data: bytes, unit: Unit) -> Iterator[TickRow]:
    """A day's tick file, one row at a time, with times in ms since the epoch.

    LZMA, then 20-byte big-endian records. Times must not go backwards and must stay inside
    the day. (A crossed quote, bid above ask, is the market's and is kept.) A volume must be a
    finite number; one below zero is the bucket's and is kept: see :func:`below_zero`. Old
    files that count from the start of the hour would pass if they stayed small: see the
    data-format doc. The container is checked at once; a bad record raises when the rows
    reach it.
    """
    if unit.product != "ticks":
        raise FetchError(f"{unit.key} is not a tick file")
    raw = _decompress(data, MAX_TICK_RAW, unit.key)

    if len(raw) % TICK.size:
        raise DecodeError(
            f"{unit.key}: {len(raw)} bytes is not a whole number of {TICK.size}-byte ticks"
        )

    return _ticks(raw, unit)


def _ticks(raw: bytes, unit: Unit) -> Iterator[TickRow]:
    base = int(unit.start.timestamp()) * 1000
    last = -1

    for n, (ms, ask, bid, av, bv) in enumerate(TICK.iter_unpack(raw)):
        if ms < last or ms >= _DAY_MS:
            raise DecodeError(f"{unit.key}: tick {n}: time {ms} ms is out of order or past the day")
        if not (math.isfinite(av) and math.isfinite(bv)):
            raise DecodeError(f"{unit.key}: tick {n}: a volume is not a finite number")
        last = ms
        yield TickRow(base + ms, ask, bid, av, bv)


def decode_ticks(data: bytes, unit: Unit) -> list[TickRow]:
    """A day's tick file as a list of rows: :func:`iter_ticks`, all at once."""
    return list(iter_ticks(data, unit))


def scale_digits(scale: int) -> int:
    """The decimals of a price: 3 for scale 1000, 5 for 100000. Only powers of ten are
    allowed: anything else cannot be written exactly."""
    if not isinstance(scale, int) or isinstance(scale, bool) or not 1 <= scale <= 10**18:
        raise FetchError(f"the price scale must be 1, 10, 100, 1000 ...; not {scale!r}")
    s = str(scale)
    if s != "1" + "0" * (len(s) - 1):
        raise FetchError(f"the price scale must be 1, 10, 100, 1000 ...; not {scale}")

    return len(s) - 1


def format_price(price: int, digits: int) -> str:
    """An integer price as exact decimal text, without any floating point."""
    if digits == 0:
        return str(price)
    whole, frac = divmod(price, 10**digits)

    return f"{whole}.{frac:0{digits}d}"


def format_volume(v: float) -> str:
    """A volume as a short decimal that reads back as the same float32 (which is what the files
    store), never in exponent notation: ``0.1``, not ``0.10000000149011612``. It is the
    shortest such decimal except at a few powers of two, where it has nine digits."""
    try:
        (v32,) = _F32.unpack(_F32.pack(v))
    except OverflowError:  # too large for a float32: never from a file, only a caller's own
        v32 = v
    if v32 == 0:
        return "0"  # also for a negative zero
    s = f"{v32:.9g}"  # nine digits always tell two float32 apart

    for digits in range(1, 9):
        shorter = f"{v32:.{digits}g}"
        if _reads_back(shorter, v32):
            s = shorter
            break

    return format(Decimal(s), "f") if "e" in s else s


def _reads_back(text: str, v32: float) -> bool:
    try:
        return bool(_F32.unpack(_F32.pack(float(text)))[0] == v32)
    except OverflowError:  # rounded up past the largest float32
        return False


def is_flat(row: CandleRow) -> bool:
    """A record with no trading in it: all four prices equal and no volume."""
    return row.volume == 0 and row.open == row.high == row.low == row.close


def out_of_range(row: CandleRow) -> bool:
    """A record whose open or close lies outside low..high. The bucket has them: in
    year-level daily files, dated before an instrument's tick history starts
    (docs/data-format.md). They are Dukascopy's numbers, so they are decoded and exported as
    they are, and counted. In any other candle file such a record is refused."""
    return not (row.low <= row.open <= row.high and row.low <= row.close <= row.high)


def below_zero(row: CandleRow | TickRow) -> bool:
    """A record with a volume below zero. The bucket has them: in three USD/JPY tick files of
    early 2008, and in one minute candle of the first of those days (docs/data-format.md).
    They are Dukascopy's numbers, so they are decoded and exported as they are, and counted.
    A volume that is not a number, or is infinite, is refused."""
    if isinstance(row, CandleRow):
        return row.volume < 0

    return row.ask_volume < 0 or row.bid_volume < 0
