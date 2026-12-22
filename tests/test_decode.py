"""The decoders: what a good file becomes, and every way a bad one is refused."""

from __future__ import annotations

import contextlib
import datetime as dt
import lzma
import struct
from decimal import Decimal, localcontext

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from fx_tick_fetch import decode
from fx_tick_fetch.decode import (
    CandleRow,
    TickRow,
    below_zero,
    decode_candles,
    decode_ticks,
    format_price,
    format_volume,
    is_flat,
    iter_ticks,
    out_of_range,
    scale_digits,
)
from fx_tick_fetch.errors import DecodeError, FetchError
from fx_tick_fetch.layout import (
    Unit,
    day_unit_month,
    day_unit_year,
    hour_unit,
    minute_unit,
    tick_unit,
)

from .fakes import CANDLE, TICK, candles_file, one_candle, ticks_file

DAY = 86_400
U32 = 2**32 - 1
MIDNIGHT_MS = 1_796_860_800_000  # 2026-12-10T00:00:00Z

MINUTE = minute_unit("USDJPY", "BID", dt.date(2026, 12, 10))
HOUR_MONTH = hour_unit("USDJPY", "BID", 2026, 12)  # 31 days
DAY_MONTH = day_unit_month("USDJPY", "BID", 2024, 2)  # 29 days
DAY_YEAR = day_unit_year("USDJPY", "BID", 2024)  # 366 days
DAY_YEAR_COMMON = day_unit_year("USDJPY", "BID", 2023)  # 365 days
TICKS = tick_unit("USDJPY", dt.date(2026, 12, 10))

Row = tuple[int, int, int, int, int, float]


def ms_of(unit: Unit) -> int:
    return int(unit.start.timestamp()) * 1000


def raw_lzma(payload: bytes) -> bytes:
    return lzma.compress(payload, format=lzma.FORMAT_ALONE)


def rec(sec: int, o: int = 1000, c: int = 1010, lo: int = 990, hi: int = 1020) -> Row:
    return (sec, o, c, lo, hi, 1.0)


# ------------------------------------------------------- decoding candles


def test_the_fixture_midnight_is_the_start_of_the_unit() -> None:
    assert ms_of(MINUTE) == MIDNIGHT_MS


def test_a_candle_record_is_read_in_the_files_field_order() -> None:
    # the file stores open, close, low, high; the row is open, high, low, close
    data = candles_file([(0, 14000500, 14001000, 14000000, 14002000, 1.5)])

    assert decode_candles(data, MINUTE) == [
        CandleRow(
            MIDNIGHT_MS, open=14000500, high=14002000, low=14000000, close=14001000, volume=1.5
        )
    ]


def test_minute_file_times_are_utc_milliseconds() -> None:
    data = candles_file([rec(0), rec(60), rec(86_340)])

    assert [r.time_ms for r in decode_candles(data, MINUTE)] == [
        MIDNIGHT_MS,
        MIDNIGHT_MS + 60_000,
        MIDNIGHT_MS + 86_340_000,
    ]


def test_a_full_minute_day_is_1440_records() -> None:
    data = candles_file([rec(s) for s in range(0, DAY, 60)])
    rows = decode_candles(data, MINUTE)

    assert len(rows) == 1440
    assert rows[-1].time_ms == MIDNIGHT_MS + (DAY - 60) * 1000


def test_hour_month_file_times_count_from_the_start_of_the_month() -> None:
    last = 31 * DAY - 3600
    rows = decode_candles(candles_file([rec(0), rec(3600), rec(DAY), rec(last)]), HOUR_MONTH)
    dec1 = int(dt.datetime(2026, 12, 1, tzinfo=dt.UTC).timestamp()) * 1000

    assert [r.time_ms for r in rows] == [
        dec1,
        dec1 + 3_600_000,
        dec1 + 86_400_000,
        int(dt.datetime(2026, 12, 31, 23, tzinfo=dt.UTC).timestamp()) * 1000,
    ]


def test_a_full_hour_month_is_744_records() -> None:
    data = candles_file([rec(s) for s in range(0, 31 * DAY, 3600)])

    assert len(decode_candles(data, HOUR_MONTH)) == 744


def test_day_month_file_times_step_by_days_and_a_leap_february_has_29() -> None:
    data = candles_file([rec(d * DAY) for d in range(29)])
    rows = decode_candles(data, DAY_MONTH)
    feb1 = int(dt.datetime(2024, 2, 1, tzinfo=dt.UTC).timestamp()) * 1000

    assert len(rows) == 29
    assert rows[0].time_ms == feb1
    assert rows[-1].time_ms == int(dt.datetime(2024, 2, 29, tzinfo=dt.UTC).timestamp()) * 1000


def test_day_year_file_times_count_from_the_start_of_the_year() -> None:
    data = candles_file([rec(0), rec(59 * DAY), rec(365 * DAY)])
    rows = decode_candles(data, DAY_YEAR)

    assert [r.time_ms for r in rows] == [
        int(dt.datetime(2024, 1, 1, tzinfo=dt.UTC).timestamp()) * 1000,
        int(dt.datetime(2024, 2, 29, tzinfo=dt.UTC).timestamp()) * 1000,
        int(dt.datetime(2024, 12, 31, tzinfo=dt.UTC).timestamp()) * 1000,
    ]


def test_the_366th_day_exists_in_a_leap_year_only() -> None:
    data = candles_file([rec(365 * DAY)])

    assert len(decode_candles(data, DAY_YEAR)) == 1
    with pytest.raises(DecodeError, match="record 0 has time"):
        decode_candles(data, DAY_YEAR_COMMON)


def test_volume_is_a_float32() -> None:
    data = candles_file([(0, 1, 1, 1, 1, 0.25), (60, 1, 1, 1, 1, 123456.875)])

    assert [r.volume for r in decode_candles(data, MINUTE)] == [0.25, 123456.875]


def test_a_flat_record_with_no_volume_is_accepted() -> None:
    rows = decode_candles(candles_file([(0, 5000, 5000, 5000, 5000, 0.0)]), DAY_MONTH)

    assert rows == [CandleRow(ms_of(DAY_MONTH), 5000, 5000, 5000, 5000, 0.0)]
    assert is_flat(rows[0])


def test_open_and_close_may_touch_low_and_high() -> None:
    assert decode_candles(candles_file([(0, 990, 1020, 990, 1020, 1.0)]), MINUTE)
    assert decode_candles(candles_file([(0, 1020, 990, 990, 1020, 1.0)]), MINUTE)


def test_prices_up_to_the_largest_uint32_are_kept_whole() -> None:
    row = decode_candles(candles_file([(0, U32, U32, 0, U32, 1.0)]), MINUTE)[0]

    assert (row.open, row.high, row.low, row.close) == (U32, U32, 0, U32)


def test_empty_input_is_no_rows() -> None:
    assert decode_candles(b"", MINUTE) == []


def test_a_valid_lzma_file_with_no_records_is_no_rows() -> None:
    assert decode_candles(raw_lzma(b""), MINUTE) == []
    assert decode_candles(candles_file([]), MINUTE) == []


# ------------------------------------------------ refusing a bad candle file


@pytest.mark.parametrize(
    "data",
    [b"this is not lzma at all", b"\xff" * 64, b"PK\x03\x04" + b"\x00" * 40],
)
def test_data_that_is_not_lzma_is_refused(data: bytes) -> None:
    with pytest.raises(DecodeError, match="not a valid LZMA file"):
        decode_candles(data, MINUTE)


def test_a_file_that_does_not_unpack_is_named_in_the_error() -> None:
    whole = candles_file([rec(0)])

    for data, why in (
        (b"this is not lzma at all", "not a valid LZMA file"),
        (whole[:-4], "the LZMA stream ends early"),
        (whole + b"xx", "2 bytes follow the end of the LZMA stream"),
    ):
        with pytest.raises(DecodeError) as candle:
            decode_candles(data, MINUTE)
        with pytest.raises(DecodeError) as tick:
            list(iter_ticks(data, TICKS))

        assert str(candle.value).startswith(f"{MINUTE.key}: {why}")
        assert str(tick.value).startswith(f"{TICKS.key}: {why}")


@pytest.mark.parametrize("keep", [1, 5, 13, 20, -1, -8])
def test_a_truncated_lzma_stream_is_refused(keep: int) -> None:
    data = candles_file([rec(s) for s in range(0, 600, 60)])
    cut = data[:keep]

    with pytest.raises(DecodeError, match="truncated"):
        decode_candles(cut, MINUTE)


def test_garbage_after_the_lzma_stream_is_refused() -> None:
    with pytest.raises(DecodeError):
        decode_candles(one_candle() + b"GARBAGE", MINUTE)


def test_a_zero_filled_file_is_not_an_empty_file() -> None:
    with pytest.raises(DecodeError):
        decode_candles(b"\x00" * 64, MINUTE)


def test_a_truncated_tick_file_is_refused_too() -> None:
    data = ticks_file([(i, 100, 99, 1.0, 1.0) for i in range(50)])

    with pytest.raises(DecodeError, match="truncated"):
        decode_ticks(data[:-3], TICKS)


def test_a_decompression_bomb_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(decode, "MAX_TICK_RAW", 100)
    bomb = raw_lzma(b"\x00" * 1_000_000)

    assert len(bomb) < 1_000
    # a candle file may not hold more than its period's records: 1,440 minutes of 24 bytes
    with pytest.raises(DecodeError, match="more than 34,560 bytes"):
        decode_candles(bomb, MINUTE)
    with pytest.raises(DecodeError, match="more than 100 bytes"):
        decode_ticks(bomb, TICKS)


def test_a_bomb_is_refused_before_it_is_unpacked_in_full() -> None:
    """Nothing near the real limit is ever held in memory for a candle file."""
    bomb = raw_lzma(b"\x00" * 50_000_000)

    with pytest.raises(DecodeError, match="more than 8,784 bytes"):
        decode_candles(bomb, DAY_YEAR)


def test_the_tick_limit_is_several_times_the_largest_day_seen() -> None:
    assert decode.MAX_TICK_RAW == 64 * 1024 * 1024
    assert decode.MAX_TICK_RAW > 3 * 16_924_580  # the largest day found in the bucket


@pytest.mark.parametrize(
    ("unit", "records"),
    [(MINUTE, 1440), (HOUR_MONTH, 744), (DAY_MONTH, 29), (DAY_YEAR, 366), (DAY_YEAR_COMMON, 365)],
)
def test_a_candle_file_holds_at_most_its_periods_records(unit: Unit, records: int) -> None:
    step = unit.step_s
    assert step is not None
    full = candles_file([rec(i * step) for i in range(records)])
    one_more = candles_file([rec(i * step) for i in range(records + 1)])

    assert len(decode_candles(full, unit)) == records
    with pytest.raises(DecodeError, match=f"more than {records * CANDLE.size:,} bytes"):
        decode_candles(one_more, unit)


@pytest.mark.parametrize("dictionary", [0x0800_0000, 0x4000_0000, 0x8000_0000, 0xFFFF_FFFF])
def test_a_header_that_declares_a_huge_dictionary_is_refused_not_allocated(
    dictionary: int,
) -> None:
    """Bytes 1 to 4 of an "LZMA alone" file say how much memory the decoder must set aside."""
    good = ticks_file([(i, 100, 99, 1.0, 1.0) for i in range(10)])
    hostile = good[:1] + struct.pack("<I", dictionary) + good[5:]

    with pytest.raises(DecodeError, match="asks for more than 128 MiB of memory"):
        decode_ticks(hostile, TICKS)
    with pytest.raises(DecodeError, match="not a valid LZMA file"):
        decode_candles(hostile, MINUTE)


def test_the_dictionary_every_real_file_declares_is_far_inside_the_limit() -> None:
    good = ticks_file([(i, 100, 99, 1.0, 1.0) for i in range(10)])
    four_mib = good[:1] + struct.pack("<I", 4 * 1024 * 1024) + good[5:]

    assert len(decode_ticks(four_mib, TICKS)) == 10


@pytest.mark.parametrize("size", [1, 23, 25, 47, 100])
def test_a_partial_candle_record_is_refused(size: int) -> None:
    with pytest.raises(DecodeError, match="not a whole number of 24-byte records"):
        decode_candles(raw_lzma(b"\x00" * size), MINUTE)


def test_one_good_record_followed_by_half_a_record_is_refused() -> None:
    payload = CANDLE.pack(*rec(0)) + CANDLE.pack(*rec(60))[:12]

    with pytest.raises(DecodeError, match="whole number"):
        decode_candles(raw_lzma(payload), MINUTE)


@pytest.mark.parametrize("sec", [1, 30, 59, 61, 3599])
def test_a_time_that_is_not_a_multiple_of_the_step_is_refused(sec: int) -> None:
    with pytest.raises(DecodeError, match=f"time {sec} s"):
        decode_candles(candles_file([rec(sec)]), MINUTE)


def test_an_hour_file_refuses_a_minute_step() -> None:
    assert len(decode_candles(candles_file([rec(3600)]), HOUR_MONTH)) == 1
    with pytest.raises(DecodeError, match="time 60 s"):
        decode_candles(candles_file([rec(60)]), HOUR_MONTH)


def test_a_day_file_refuses_an_hour_step() -> None:
    with pytest.raises(DecodeError, match="time 3600 s"):
        decode_candles(candles_file([rec(3600)]), DAY_MONTH)


@pytest.mark.parametrize(
    ("unit", "span"),
    [
        (MINUTE, DAY),
        (HOUR_MONTH, 31 * DAY),
        (DAY_MONTH, 29 * DAY),
        (DAY_YEAR, 366 * DAY),
        (DAY_YEAR_COMMON, 365 * DAY),
    ],
)
def test_a_time_at_or_beyond_the_span_is_refused(unit: Unit, span: int) -> None:
    assert unit.span_s == span
    step = unit.step_s
    assert step is not None

    assert len(decode_candles(candles_file([rec(span - step)]), unit)) == 1
    with pytest.raises(DecodeError, match=f"time {span} s"):
        decode_candles(candles_file([rec(span)]), unit)
    with pytest.raises(DecodeError, match=f"time {span + step} s"):
        decode_candles(candles_file([rec(span + step)]), unit)


def test_a_time_that_is_far_beyond_the_span_is_refused() -> None:
    with pytest.raises(DecodeError, match="does not fit"):
        decode_candles(candles_file([rec(U32 - U32 % 60)]), MINUTE)


@pytest.mark.parametrize("times", [[60, 60], [0, 60, 60], [120, 60], [60, 0], [0, 120, 60]])
def test_times_that_do_not_increase_are_refused(times: list[int]) -> None:
    with pytest.raises(DecodeError, match="does not fit"):
        decode_candles(candles_file([rec(t) for t in times]), MINUTE)


def test_the_error_names_the_file_and_the_record() -> None:
    with pytest.raises(DecodeError) as err:
        decode_candles(candles_file([rec(0), rec(60), rec(60)]), MINUTE)

    assert MINUTE.key in str(err.value)
    assert "record 2" in str(err.value)


OUT_OF_RANGE_ROWS: list[Row] = [
    (0, 989, 1010, 990, 1020, 1.0),  # open below low
    (0, 1021, 1010, 990, 1020, 1.0),  # open above high
    (0, 1000, 989, 990, 1020, 1.0),  # close below low
    (0, 1000, 1021, 990, 1020, 1.0),  # close above high
    (0, 0, 0, 1, 2, 1.0),
]


@pytest.mark.parametrize("row", OUT_OF_RANGE_ROWS)
def test_open_or_close_outside_low_to_high_is_decoded_from_a_year_file(row: Row) -> None:
    """The bucket's old year-level daily files have such records: they are Dukascopy's
    numbers, so they are decoded as they are, not refused."""
    (got,) = decode_candles(candles_file([row]), DAY_YEAR)

    assert (got.open, got.close, got.low, got.high) == row[1:5]
    assert out_of_range(got)


@pytest.mark.parametrize("unit", [MINUTE, HOUR_MONTH, DAY_MONTH])
@pytest.mark.parametrize("row", OUT_OF_RANGE_ROWS)
def test_open_or_close_outside_low_to_high_is_refused_in_any_other_file(
    unit: Unit, row: Row
) -> None:
    """No such record was seen outside the year-level daily files. Elsewhere it means the
    layout is not the one this decoder knows, and a wrong layout must not pass as data."""
    with pytest.raises(DecodeError, match=r"record 0: open or close is outside low\.\.high"):
        decode_candles(candles_file([row]), unit)


def test_fields_in_another_order_do_not_pass_as_minute_candles() -> None:
    """A file written open, high, low, close (not the bucket's open, close, low, high) puts
    the high where the close belongs: refused at its first bar that moved."""
    ohlc = [(60 * i, 1000 + i, 1010 + i, 990 + i, 1005 + i, 1.0) for i in range(3)]

    with pytest.raises(DecodeError, match=r"outside low\.\.high"):
        decode_candles(candles_file(ohlc), MINUTE)


def test_a_record_inside_low_to_high_is_not_out_of_range() -> None:
    (got,) = decode_candles(candles_file([rec(0)]), MINUTE)
    (touching,) = decode_candles(candles_file([(0, 990, 1020, 990, 1020, 1.0)]), MINUTE)

    assert not out_of_range(got)
    assert not out_of_range(touching)


def test_low_above_high_is_refused() -> None:
    with pytest.raises(DecodeError, match="record 0: low is above high"):
        decode_candles(candles_file([(0, 1000, 1000, 1020, 990, 1.0)]), MINUTE)


def test_low_above_high_in_a_later_record_is_found_and_numbered() -> None:
    with pytest.raises(DecodeError, match="record 1: low is above high"):
        decode_candles(candles_file([rec(0), (60, 5, 5, 7, 6, 1.0)]), MINUTE)


def test_tick_rows_come_one_at_a_time_and_a_bad_one_raises_when_reached() -> None:
    data = ticks_file([(10, 100, 99, 1.0, 1.0), (20, 100, 99, 1.0, 1.0), (5, 100, 99, 1.0, 1.0)])
    rows = iter_ticks(data, TICKS)

    assert next(rows).time_ms == MIDNIGHT_MS + 10
    assert next(rows).time_ms == MIDNIGHT_MS + 20
    with pytest.raises(DecodeError, match="tick 2: time 5 ms is out of order"):
        next(rows)


def test_iter_ticks_checks_the_container_at_once() -> None:
    with pytest.raises(DecodeError, match="not a valid LZMA file"):
        iter_ticks(b"garbage that is not LZMA", TICKS)
    with pytest.raises(FetchError, match="is not a tick file"):
        iter_ticks(ticks_file([(1, 2, 1, 1.0, 1.0)]), MINUTE)


def test_iter_ticks_and_decode_ticks_agree() -> None:
    data = ticks_file([(i * 7, 100 + i, 99 + i, 1.0, 0.5) for i in range(50)])

    assert list(iter_ticks(data, TICKS)) == decode_ticks(data, TICKS)


def test_a_candle_decoder_refuses_a_tick_unit() -> None:
    with pytest.raises(FetchError, match="is not a candle file") as err:
        decode_candles(one_candle(), TICKS)

    assert not isinstance(err.value, DecodeError)


def test_a_tick_decoder_refuses_every_candle_unit() -> None:
    for unit in (MINUTE, HOUR_MONTH, DAY_MONTH, DAY_YEAR):
        with pytest.raises(FetchError, match="is not a tick file") as err:
            decode_ticks(ticks_file([(0, 1, 1, 0.0, 0.0)]), unit)

        assert not isinstance(err.value, DecodeError)


def test_the_unit_is_checked_before_the_data() -> None:
    with pytest.raises(FetchError, match="is not a candle file"):
        decode_candles(b"garbage", TICKS)
    with pytest.raises(FetchError, match="is not a tick file"):
        decode_ticks(b"garbage", MINUTE)


# --------------------------------------------------------------- ticks


def test_a_tick_record_becomes_a_row_at_utc_milliseconds() -> None:
    data = ticks_file([(8508, 160722, 160658, 0.5, 0.25), (8610, 160725, 160660, 1.0, 2.0)])

    assert decode_ticks(data, TICKS) == [
        TickRow(MIDNIGHT_MS + 8508, 160722, 160658, 0.5, 0.25),
        TickRow(MIDNIGHT_MS + 8610, 160725, 160660, 1.0, 2.0),
    ]


def test_ticks_keep_ask_before_bid_as_in_the_file() -> None:
    row = decode_ticks(ticks_file([(0, 200, 100, 1.5, 2.5)]), TICKS)[0]

    assert (row.ask, row.bid, row.ask_volume, row.bid_volume) == (200, 100, 1.5, 2.5)


def test_ticks_count_from_the_start_of_the_days_unit() -> None:
    unit = tick_unit("F", dt.date(2024, 2, 29))
    row = decode_ticks(ticks_file([(1000, 1, 1, 0.0, 0.0)]), unit)[0]

    assert row.time_ms == int(dt.datetime(2024, 2, 29, tzinfo=dt.UTC).timestamp()) * 1000 + 1000


def test_ticks_in_the_same_millisecond_are_allowed() -> None:
    rows = decode_ticks(ticks_file([(5, 1, 1, 0.0, 0.0), (5, 2, 2, 0.0, 0.0)]), TICKS)

    assert [r.ask for r in rows] == [1, 2]


def test_ticks_from_the_first_to_the_last_millisecond_of_the_day() -> None:
    data = ticks_file([(0, 1, 1, 0.0, 0.0), (86_399_999, 1, 1, 0.0, 0.0)])
    rows = decode_ticks(data, TICKS)

    assert [r.time_ms for r in rows] == [MIDNIGHT_MS, MIDNIGHT_MS + 86_399_999]


def test_a_crossed_quote_is_kept() -> None:
    assert decode_ticks(ticks_file([(0, 100, 101, 1.0, 1.0)]), TICKS)[0].bid == 101


@pytest.mark.parametrize("times", [[10, 9], [0, 100, 99], [86_399_999, 0]])
def test_ticks_that_go_backwards_are_refused(times: list[int]) -> None:
    data = ticks_file([(t, 1, 1, 0.0, 0.0) for t in times])

    with pytest.raises(DecodeError, match="out of order or past the day"):
        decode_ticks(data, TICKS)


@pytest.mark.parametrize("ms", [86_400_000, 86_400_001, U32])
def test_a_tick_at_or_past_the_end_of_the_day_is_refused(ms: int) -> None:
    with pytest.raises(DecodeError, match=r"tick 1: time \d+ ms is out of order or past the day"):
        decode_ticks(ticks_file([(0, 1, 1, 0.0, 0.0), (ms, 1, 1, 0.0, 0.0)]), TICKS)


@pytest.mark.parametrize("size", [1, 19, 21, 39, 41])
def test_a_partial_tick_record_is_refused(size: int) -> None:
    with pytest.raises(DecodeError, match="not a whole number of 20-byte ticks"):
        decode_ticks(raw_lzma(b"\x00" * size), TICKS)


def test_ticks_empty_input_is_no_rows() -> None:
    assert decode_ticks(b"", TICKS) == []
    assert decode_ticks(ticks_file([]), TICKS) == []


def test_ticks_not_lzma_is_refused() -> None:
    with pytest.raises(DecodeError, match="not a valid LZMA file"):
        decode_ticks(b"definitely not lzma", TICKS)


# ------------------------------------------------------------ price text


@pytest.mark.parametrize(
    ("price", "digits", "text"),
    [
        (160722, 3, "160.722"),
        (14000500, 3, "14000.500"),
        (110524, 5, "1.10524"),
        (5, 5, "0.00005"),
        (50, 5, "0.00050"),
        (0, 5, "0.00000"),
        (0, 3, "0.000"),
        (1, 3, "0.001"),
        (999, 3, "0.999"),
        (1000, 3, "1.000"),
        (100000, 5, "1.00000"),
        (U32, 5, "42949.67295"),
        (U32, 3, "4294967.295"),
        (123, 0, "123"),
        (0, 0, "0"),
        (10**20 + 1, 3, "100000000000000000.001"),  # beyond what a float could keep
    ],
)
def test_format_price_is_exact(price: int, digits: int, text: str) -> None:
    assert format_price(price, digits) == text


@given(price=st.integers(0, 10**30), digits=st.integers(1, 12))
def test_format_price_is_exact_for_any_integer(price: int, digits: int) -> None:
    text = format_price(price, digits)

    with localcontext() as ctx:
        ctx.prec = 80
        assert Decimal(text) == Decimal(price) / Decimal(10) ** digits
    assert len(text.split(".")[1]) == digits


@pytest.mark.parametrize(
    ("scale", "digits"),
    [(1, 0), (10, 1), (100, 2), (1000, 3), (100000, 5), (10**9, 9), (10**18, 18)],
)
def test_scale_digits_accepts_powers_of_ten(scale: int, digits: int) -> None:
    assert scale_digits(scale) == digits


@pytest.mark.parametrize("scale", [0, -1, -10, -1000, 2, 5, 11, 20, 250, 1001, 2000, 99999, 100001])
def test_scale_digits_refuses_anything_else(scale: int) -> None:
    with pytest.raises(FetchError, match="price scale must be 1, 10, 100, 1000"):
        scale_digits(scale)


@pytest.mark.parametrize(
    ("volume", "text"),
    [
        (0.0, "0"),
        (1.0, "1"),
        (1.5, "1.5"),
        (0.25, "0.25"),
        (0.0001, "0.0001"),
        (123456.875, "123456.875"),  # nine digits: fewer would read back as another float32
        (123456.7, "123456.7"),
        (0.1, "0.1"),
        (16_777_216.0, "16777216"),
        (1e-5, "0.00001"),
        (1.17549435e-38, "0." + "0" * 37 + "11754944"),
        (1_000_000.0, "1000000"),
        (9_999_999.0, "9999999"),
        (10_000_000.0, "10000000"),
        (12_345_678.0, "12345678"),
        (1e10, "10000000000"),
        (3e15, "3000000000000000"),
    ],
)
def test_format_volume_never_uses_an_exponent_for_large_values(volume: float, text: str) -> None:
    assert format_volume(volume) == text
    assert "e" not in format_volume(volume)


def test_format_volume_keeps_a_small_volume_non_zero() -> None:
    assert format_volume(1e-5) != "0"


FLOAT32_MAX = 3.4028234663852886e38


@pytest.mark.parametrize("sign", [1, -1])
def test_format_volume_of_the_largest_float32_reads_back(sign: int) -> None:
    """Rounded to four digits the largest float32 is 3.403e+38, which no float32 can hold: a
    text that cannot be packed must not count as one that reads back. The property test
    below draws this value in some runs only, so it is written out here."""
    text = format_volume(sign * FLOAT32_MAX)

    assert text == ("-" if sign < 0 else "") + "34028235" + "0" * 31
    assert struct.unpack(">f", struct.pack(">f", float(text)))[0] == sign * FLOAT32_MAX


@given(st.floats(width=32, allow_nan=False, allow_infinity=False))
def test_format_volume_reads_back_as_the_same_float32(volume: float) -> None:
    """Every float32 a file can hold comes back exactly from the text written for it."""
    text = format_volume(volume)

    assert "e" not in text.lower()
    assert struct.unpack(">f", struct.pack(">f", float(text)))[0] == volume


@given(st.floats(width=32, allow_nan=False, allow_infinity=False))
def test_format_volume_is_never_longer_than_nine_significant_digits(volume: float) -> None:
    digits = format_volume(volume).lstrip("-").replace(".", "").strip("0")

    assert len(digits) <= 9


@pytest.mark.parametrize(
    ("volume", "text"), [(float("inf"), "inf"), (float("-inf"), "-inf"), (1e300, "1" + "0" * 300)]
)
def test_format_volume_of_what_the_decoders_refuse_does_not_fail(volume: float, text: str) -> None:
    """A caller's own number: the decoders hand on no volume that is not finite."""
    assert format_volume(volume) == text
    assert format_volume(float("nan")) == "nan"


def test_format_volume_writes_a_negative_zero_as_zero() -> None:
    assert format_volume(-0.0) == "0"


@pytest.mark.parametrize("volume", [float("nan"), float("inf"), float("-inf")])
def test_a_candle_volume_that_is_not_a_finite_number_is_refused(volume: float) -> None:
    """Any four bytes are a float32: such a record is not a candle."""
    candle = candles_file([(0, 100, 101, 99, 102, volume)])

    with pytest.raises(DecodeError, match=r"record 0: the volume is not a finite number"):
        decode_candles(candle, MINUTE)


@pytest.mark.parametrize("volume", [-11.0, -0.1, -1e-30])
def test_a_candle_volume_below_zero_is_kept_and_told_apart(volume: float) -> None:
    """The bucket has one (USD/JPY, a minute of 2008-01-30): kept as published."""
    (v32,) = struct.unpack(">f", struct.pack(">f", volume))
    (got,) = decode_candles(candles_file([(0, 100, 101, 99, 102, volume)]), MINUTE)

    assert got.volume == v32
    assert below_zero(got)
    assert not is_flat(got)


@pytest.mark.parametrize("volume", [0.0, -0.0, 1.5])
def test_a_candle_with_a_volume_from_zero_up_is_not_below_zero(volume: float) -> None:
    (got,) = decode_candles(candles_file([(0, 100, 101, 99, 102, volume)]), MINUTE)

    assert not below_zero(got)


@pytest.mark.parametrize("volume", [float("nan"), float("inf"), float("-inf")])
def test_a_tick_volume_that_is_not_a_finite_number_is_refused(volume: float) -> None:
    """Any four bytes are a float32: such a record is not a tick."""
    for volumes in ((volume, 1.0), (1.0, volume)):
        tick = ticks_file([(5, 100, 99, *volumes)])

        with pytest.raises(DecodeError, match=r"tick 0: a volume is not a finite number"):
            list(iter_ticks(tick, TICKS))


@pytest.mark.parametrize("volume", [-1.0, -0.1, -1e-30])
def test_a_tick_volume_below_zero_is_kept_and_told_apart(volume: float) -> None:
    """The bucket has such ticks (three USD/JPY files of early 2008): they are its numbers."""
    (v32,) = struct.unpack(">f", struct.pack(">f", volume))
    for volumes in ((volume, 1.0), (1.0, volume)):
        (got,) = iter_ticks(ticks_file([(5, 100, 99, *volumes)]), TICKS)
        want = tuple(v32 if v == volume else v for v in volumes)

        assert (got.ask_volume, got.bid_volume) == want
        assert below_zero(got)


def test_a_tick_with_both_volumes_below_zero_is_one_record_below_zero() -> None:
    """below_zero answers yes or no for the record: it does not count the volumes."""
    (got,) = iter_ticks(ticks_file([(5, 100, 99, -0.5, -0.25)]), TICKS)

    assert below_zero(got) is True


def test_a_tick_with_volumes_from_zero_up_is_not_below_zero() -> None:
    plain, zero = iter_ticks(ticks_file([(5, 100, 99, 1.0, 0.0), (6, 100, 99, -0.0, 0.0)]), TICKS)

    assert not below_zero(plain)
    assert not below_zero(zero)


@pytest.mark.parametrize("volume", [0.1, 0.7, 1e-30, 123456.75])
def test_format_volume_below_zero_is_the_same_digits_with_a_minus(volume: float) -> None:
    assert format_volume(-volume) == "-" + format_volume(volume)
    assert format_volume(-0.1) == "-0.1"


def test_a_zero_volume_of_either_sign_is_accepted() -> None:
    assert decode_candles(candles_file([(0, 100, 101, 99, 102, -0.0)]), MINUTE)[0].volume == 0


@pytest.mark.parametrize(
    ("row", "flat"),
    [
        (CandleRow(0, 5, 5, 5, 5, 0.0), True),
        (CandleRow(0, 5, 5, 5, 5, 0.5), False),  # volume
        (CandleRow(0, 5, 5, 5, 5, -0.5), False),  # a volume below zero is a volume
        (CandleRow(0, 5, 6, 5, 5, 0.0), False),  # high differs
        (CandleRow(0, 5, 5, 4, 5, 0.0), False),  # low differs
        (CandleRow(0, 5, 5, 5, 4, 0.0), False),  # close differs
        (CandleRow(0, 4, 5, 5, 5, 0.0), False),  # open differs
        (CandleRow(0, 0, 0, 0, 0, 0.0), True),
    ],
)
def test_is_flat(row: CandleRow, flat: bool) -> None:
    assert is_flat(row) is flat


# ------------------------------------------------------------ hypothesis

_u32 = st.integers(0, U32)
_f32 = st.floats(width=32, allow_nan=False, allow_infinity=False)  # below zero too: kept
_UNITS = [MINUTE, HOUR_MONTH, DAY_MONTH, DAY_YEAR, DAY_YEAR_COMMON]


@st.composite
def candle_files(draw: st.DrawFn) -> tuple[Unit, list[Row]]:
    unit = draw(st.sampled_from(_UNITS))
    step = unit.step_s
    assert step is not None
    slots = draw(st.lists(st.integers(0, unit.span_s // step - 1), unique=True, max_size=40))
    rows: list[Row] = []
    for slot in sorted(slots):
        lo = draw(_u32)
        hi = draw(st.integers(lo, U32))
        rows.append(
            (slot * step, draw(st.integers(lo, hi)), draw(st.integers(lo, hi)), lo, hi, draw(_f32))
        )

    return unit, rows


@settings(max_examples=100, deadline=None)
@given(candle_files())
def test_candle_round_trip(case: tuple[Unit, list[Row]]) -> None:
    unit, rows = case
    base = ms_of(unit)

    assert decode_candles(candles_file(rows), unit) == [
        CandleRow(base + sec * 1000, o, hi, lo, c, v) for sec, o, c, lo, hi, v in rows
    ]


@st.composite
def tick_rows(draw: st.DrawFn) -> list[tuple[int, int, int, float, float]]:
    times = sorted(draw(st.lists(st.integers(0, 86_399_999), max_size=40)))

    return [(t, draw(_u32), draw(_u32), draw(_f32), draw(_f32)) for t in times]


@settings(max_examples=100, deadline=None)
@given(tick_rows())
def test_tick_round_trip(rows: list[tuple[int, int, int, float, float]]) -> None:
    assert decode_ticks(ticks_file(rows), TICKS) == [
        TickRow(MIDNIGHT_MS + ms, ask, bid, av, bv) for ms, ask, bid, av, bv in rows
    ]


@settings(max_examples=300, deadline=None)
@given(st.binary(max_size=2000))
def test_arbitrary_bytes_decode_or_raise_decode_error(data: bytes) -> None:
    for unit, decoder in ((MINUTE, decode_candles), (TICKS, decode_ticks)):
        with contextlib.suppress(DecodeError):
            decoder(data, unit)


@settings(max_examples=300, deadline=None)
@given(st.binary(max_size=2000))
def test_arbitrary_payloads_inside_valid_lzma_decode_or_raise_decode_error(payload: bytes) -> None:
    data = raw_lzma(payload)

    for unit in (MINUTE, HOUR_MONTH, DAY_YEAR):
        with contextlib.suppress(DecodeError):
            decode_candles(data, unit)
    with contextlib.suppress(DecodeError):
        decode_ticks(data, TICKS)


@settings(max_examples=100, deadline=None)
@given(
    st.lists(st.tuples(*[_u32] * 5, _f32), max_size=20),
)
def test_arbitrary_candle_records_decode_or_raise_decode_error(rows: list[Row]) -> None:
    data = raw_lzma(b"".join(CANDLE.pack(*r) for r in rows))
    try:
        decoded = decode_candles(data, MINUTE)
    except DecodeError:
        return

    assert len(decoded) == len(rows)


def test_the_helpers_pack_what_the_decoder_expects() -> None:
    assert CANDLE.size == 24
    assert TICK.size == 20
    assert struct.calcsize(">IIIIIf") == CANDLE.size


@pytest.mark.parametrize("scale", [1000.0, 1000.5, True, "1000"])
def test_scale_digits_refuses_what_is_not_a_whole_number(scale: object) -> None:
    with pytest.raises(FetchError):
        scale_digits(scale)  # type: ignore[arg-type]


# ---- memory that ran out is not the file's fault -------------------------------------------


def test_memory_that_ran_out_is_not_called_a_bad_header(monkeypatch: pytest.MonkeyPatch) -> None:
    """The decoder is made with a limit of its own, so a header that asks for too much comes
    back as liblzma's error. A MemoryError is the machine's: the sentence about the header
    was false every time it was said for one, and it blamed a file that may be sound."""

    class NoMemory:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def decompress(self, *args: object, **kwargs: object) -> bytes:
            raise MemoryError

    good = ticks_file([(i, 100, 99, 1.0, 1.0) for i in range(10)])
    monkeypatch.setattr(lzma, "LZMADecompressor", NoMemory)

    with pytest.raises(FetchError) as raised:
        decode_ticks(good, TICKS)

    assert type(raised.value) is FetchError  # not a DecodeError: exit code 2, not 5
    assert raised.value.exit_code == 2
    assert str(raised.value) == f"{TICKS.key}: not enough memory to unpack it"

    with pytest.raises(FetchError) as raised:
        decode_candles(good, MINUTE)

    assert type(raised.value) is FetchError
    assert str(raised.value) == f"{MINUTE.key}: not enough memory to unpack it"
