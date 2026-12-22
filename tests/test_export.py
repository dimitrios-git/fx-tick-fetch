"""``export.py``: decode what the store holds into CSV, exactly, and never fetch."""

from __future__ import annotations

import contextlib
import csv
import datetime as dt
import errno
import io
import os
import secrets
import stat
import struct
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from fx_tick_fetch import export
from fx_tick_fetch.errors import DecodeError, FetchError
from fx_tick_fetch.export import ExportResult, atomic_text_file, day_candle_units, export_csv
from fx_tick_fetch.layout import (
    Unit,
    day_unit_month,
    day_unit_year,
    hour_unit,
    minute_unit,
    tick_unit,
)
from fx_tick_fetch.store import Store

from .fakes import candles_file, delete, one_candle, one_tick, ticks_file

F = "EURUSD"
#: a date long past, so that nothing in these tests depends on the real clock
TODAY = dt.date(2026, 12, 10)
CANDLE_HEADER = "time_ms,open,high,low,close,volume"
TICK_HEADER = "time_ms,ask,bid,ask_volume,bid_volume"

# UTC midnights in ms, written out so that the tests do not reuse the code under test
JAN_1_2022 = 1_640_995_200_000
JAN_2_2022 = 1_641_081_600_000
JAN_3_2022 = 1_641_168_000_000
MAR_1_2022 = 1_646_092_800_000
JUN_1_2022 = 1_654_041_600_000
DAY_MS = 86_400_000
HOUR_MS = 3_600_000


def put(store: Store, unit: Unit, data: bytes) -> None:
    store.store(unit.key, data, "etag")


def run(
    product: str,
    store: Store,
    start: dt.date,
    end: dt.date,
    *,
    scale: int = 100_000,
    instrument: str = "EUR/USD",
    side: str = "BID",
    drop_flat: bool = False,
    today: dt.date = TODAY,
) -> tuple[list[list[str]], ExportResult]:
    """The CSV rows (header included, parsed) and the result of one export."""
    out = io.StringIO()
    result = export_csv(
        product, store, instrument, scale, start, end, out, side, drop_flat, today=today
    )

    return list(csv.reader(io.StringIO(out.getvalue()))), result


def day(y: int, m: int, d: int) -> dt.date:
    return dt.date(y, m, d)


# ---- ticks ------------------------------------------------------------------------------


def test_ticks_header_and_row_are_exact(store: Store) -> None:
    put(store, tick_unit(F, day(2022, 6, 1)), one_tick())

    rows, result = run("ticks", store, day(2022, 6, 1), day(2022, 6, 1))

    assert rows == [
        TICK_HEADER.split(","),
        [str(JUN_1_2022 + 8508), "1.60722", "1.60658", "0.5", "0.25"],
    ]
    assert (result.files, result.rows, result.missing) == (1, 1, [])
    assert result.first_row == rows[1]


def test_ticks_of_several_days_come_in_order_with_their_own_day_base(store: Store) -> None:
    put(store, tick_unit(F, day(2022, 6, 1)), ticks_file([(1, 100000, 99999, 1.0, 2.0)]))
    put(store, tick_unit(F, day(2022, 6, 2)), ticks_file([(0, 100001, 100000, 1.5, 2.5)]))

    rows, result = run("ticks", store, day(2022, 6, 1), day(2022, 6, 2))

    assert [r[0] for r in rows[1:]] == [str(JUN_1_2022 + 1), str(JUN_1_2022 + DAY_MS)]
    assert rows[2][1:] == ["1.00001", "1.00000", "1.5", "2.5"]
    assert result.files == 2
    assert result.rows == 2


@pytest.mark.parametrize(
    ("scale", "ask", "bid", "want_ask", "want_bid"),
    [
        (100_000, 1, 123_456, "0.00001", "1.23456"),
        (100_000, 100_000, 99_999, "1.00000", "0.99999"),
        (1_000, 160_722, 160_658, "160.722", "160.658"),
        (1_000, 5, 10_005, "0.005", "10.005"),
        (10, 15, 100, "1.5", "10.0"),
        (1, 7, 123, "7", "123"),
    ],
)
def test_prices_are_exact_decimals_for_each_scale(
    store: Store, scale: int, ask: int, bid: int, want_ask: str, want_bid: str
) -> None:
    put(store, tick_unit(F, day(2022, 6, 1)), ticks_file([(0, ask, bid, 1.0, 1.0)]))

    rows, _ = run("ticks", store, day(2022, 6, 1), day(2022, 6, 1), scale=scale)

    assert rows[1][1:3] == [want_ask, want_bid]


@pytest.mark.parametrize(
    ("volume", "text"),
    [
        (0.0, "0"),
        (1.0, "1"),
        (1.5, "1.5"),
        (0.25, "0.25"),
        (123_456.875, "123456.875"),  # the shortest text that reads back as the same float32
        (12_345_678.0, "12345678"),  # large values never turn into exponent notation
    ],
)
def test_volumes_are_written_without_float_artefacts(
    store: Store, volume: float, text: str
) -> None:
    put(store, tick_unit(F, day(2022, 6, 1)), ticks_file([(0, 1, 1, volume, volume)]))

    rows, _ = run("ticks", store, day(2022, 6, 1), day(2022, 6, 1))

    assert rows[1][3:] == [text, text]


def test_a_day_without_ticks_gives_the_header_alone(store: Store) -> None:
    put(store, tick_unit(F, day(2022, 6, 1)), ticks_file([]))

    rows, result = run("ticks", store, day(2022, 6, 1), day(2022, 6, 1))

    assert rows == [TICK_HEADER.split(",")]
    assert (result.files, result.rows, result.first_row) == (1, 0, None)


def test_the_output_is_written_with_unix_line_endings(store: Store) -> None:
    put(store, tick_unit(F, day(2022, 6, 1)), one_tick())
    out = io.StringIO()

    export_csv("ticks", store, "EUR/USD", 100_000, day(2022, 6, 1), day(2022, 6, 1), out)

    assert out.getvalue().count("\n") == 2
    assert "\r" not in out.getvalue()


# ---- minute candles ---------------------------------------------------------------------


def test_minute_candles_put_high_before_low_and_close_last(store: Store) -> None:
    # the file's order is open, close, low, high; the CSV's is open, high, low, close
    put(
        store,
        minute_unit(F, "BID", day(2022, 6, 1)),
        candles_file([(0, 1000, 1010, 990, 1020, 1.0), (60, 1010, 1005, 1000, 1030, 2.0)]),
    )

    rows, result = run("1m", store, day(2022, 6, 1), day(2022, 6, 1))

    assert rows == [
        CANDLE_HEADER.split(","),
        [str(JUN_1_2022), "0.01000", "0.01020", "0.00990", "0.01010", "1"],
        [str(JUN_1_2022 + 60_000), "0.01010", "0.01030", "0.01000", "0.01005", "2"],
    ]
    assert (result.files, result.rows, result.missing) == (1, 2, [])


def test_the_side_chooses_the_file(store: Store) -> None:
    put(store, minute_unit(F, "BID", day(2022, 6, 1)), candles_file([(0, 10, 10, 10, 10, 1.0)]))
    put(store, minute_unit(F, "ASK", day(2022, 6, 1)), candles_file([(0, 20, 20, 20, 20, 2.0)]))

    bid, _ = run("1m", store, day(2022, 6, 1), day(2022, 6, 1), scale=1)
    ask, _ = run("1m", store, day(2022, 6, 1), day(2022, 6, 1), scale=1, side="ASK")

    assert bid[1][1] == "10"
    assert ask[1][1] == "20"


def test_a_side_that_is_not_held_is_missing_not_substituted(store: Store) -> None:
    put(store, minute_unit(F, "BID", day(2022, 6, 1)), one_candle())

    rows, result = run("1m", store, day(2022, 6, 1), day(2022, 6, 1), side="ASK")

    assert rows == [CANDLE_HEADER.split(",")]
    assert result.missing == [minute_unit(F, "ASK", day(2022, 6, 1))]


def test_an_unknown_side_is_refused(store: Store) -> None:
    with pytest.raises(FetchError, match="BID or ASK"):
        run("1m", store, day(2022, 6, 1), day(2022, 6, 1), side="MID")


# ---- open or close outside low..high ----------------------------------------------------


def test_rows_with_open_or_close_outside_low_to_high_are_written_and_counted(
    store: Store,
) -> None:
    """The bucket's old daily candles have them: exported as published, and counted."""
    put(
        store,
        day_unit_year(F, "BID", 2003),
        candles_file(
            [
                (0, 1000, 1010, 990, 1020, 1.0),  # in order
                (86_400, 1000, 980, 990, 1020, 1.0),  # close below low
                (2 * 86_400, 1030, 1000, 990, 1020, 1.0),  # open above high
            ]
        ),
    )

    rows, result = run("1d", store, day(2003, 1, 1), day(2003, 1, 3))

    assert result.rows == 3
    assert result.out_of_range == 2
    assert result.below_zero == 0
    # open, high, low, close: the close is written below the low, as the file has it
    assert rows[2][1:5] == ["0.01000", "0.01020", "0.00990", "0.00980"]


def test_ticks_with_a_volume_below_zero_are_written_unchanged_and_counted(store: Store) -> None:
    """The bucket has them (USD/JPY, early 2008): exported as published, and counted."""
    put(
        store,
        tick_unit(F, day(2022, 6, 1)),
        ticks_file([(0, 100, 99, 1.0, -0.1), (1, 100, 99, -0.7, 2.0), (2, 100, 99, 1.0, 2.0)]),
    )

    rows, result = run("ticks", store, day(2022, 6, 1), day(2022, 6, 1))

    assert result.rows == 3
    assert result.below_zero == 2
    assert [r[3:5] for r in rows[1:]] == [["1", "-0.1"], ["-0.7", "2"], ["1", "2"]]


def test_a_tick_with_both_volumes_below_zero_is_one_row_below_zero(store: Store) -> None:
    """The count is of rows, as the notice says: not of volumes."""
    put(
        store,
        tick_unit(F, day(2022, 6, 1)),
        ticks_file([(0, 100, 99, -0.5, -0.25), (1, 100, 99, 1.0, 2.0)]),
    )

    rows, result = run("ticks", store, day(2022, 6, 1), day(2022, 6, 1))

    assert result.rows == 2
    assert result.below_zero == 1
    assert [r[3:5] for r in rows[1:]] == [["-0.5", "-0.25"], ["1", "2"]]


def test_below_zero_counts_only_the_rows_written(store: Store) -> None:
    put(store, tick_unit(F, day(2022, 6, 1)), ticks_file([(0, 100, 99, -0.1, 1.0)]))
    put(store, tick_unit(F, day(2022, 6, 2)), ticks_file([(0, 100, 99, 1.0, 1.0)]))

    _, outside_the_range = run("ticks", store, day(2022, 6, 2), day(2022, 6, 2))
    _, inside = run("ticks", store, day(2022, 6, 1), day(2022, 6, 2))

    assert outside_the_range.below_zero == 0
    assert inside.below_zero == 1


@pytest.mark.parametrize(
    ("product", "unit"),
    [
        ("1m", minute_unit(F, "BID", dt.date(2022, 6, 1))),
        ("1h", hour_unit(F, "BID", 2022, 6)),
        ("1d", day_unit_month(F, "BID", 2022, 6)),
    ],
)
def test_candles_with_a_volume_below_zero_are_written_unchanged_and_counted(
    store: Store, product: str, unit: Unit
) -> None:
    """The bucket has one minute candle of USD/JPY so: exported as published, and counted."""
    step = unit.step_s
    assert step is not None
    put(
        store,
        unit,
        candles_file(
            [(0, 5, 6, 4, 7, -11.0), (step, 5, 6, 4, 7, 2.0), (2 * step, 5, 6, 4, 7, -0.5)]
        ),
    )

    rows, result = run(product, store, day(2022, 6, 1), day(2022, 6, 3))

    assert result.rows == 3
    assert result.below_zero == 2
    assert result.out_of_range == 0
    assert [r[5] for r in rows[1:]] == ["-11", "2", "-0.5"]


def test_a_candle_out_of_range_and_below_zero_is_in_both_counts(store: Store) -> None:
    """The two counts are kept apart: a row can be in one, in the other, or in both."""
    put(
        store,
        day_unit_year(F, "BID", 2003),
        candles_file(
            [
                (0, 1000, 980, 990, 1020, -3.0),  # close below low, and a volume below zero
                (86_400, 1030, 1000, 990, 1020, 1.0),  # open above high
                (2 * 86_400, 1000, 1010, 990, 1020, 1.0),  # in order
            ]
        ),
    )

    rows, result = run("1d", store, day(2003, 1, 1), day(2003, 1, 3))

    assert result.rows == 3
    assert result.out_of_range == 2
    assert result.below_zero == 1
    assert [r[5] for r in rows[1:]] == ["-3", "1", "1"]


def test_drop_flat_keeps_and_counts_a_flat_priced_candle_with_a_volume_below_zero(
    store: Store,
) -> None:
    """Flat means no volume at all: a volume below zero is not that."""
    put(
        store,
        minute_unit(F, "BID", day(2022, 6, 1)),
        candles_file([(0, 5, 5, 5, 5, -1.0), (60, 5, 5, 5, 5, 0.0)]),
    )

    rows, result = run("1m", store, day(2022, 6, 1), day(2022, 6, 1), drop_flat=True)

    assert [r[5] for r in rows[1:]] == ["-1"]
    assert result.below_zero == 1


def test_below_zero_counts_only_the_candles_written(store: Store) -> None:
    """One file holds both days, so the row outside the range is read and not written."""
    put(
        store,
        day_unit_month(F, "BID", 2022, 6),
        candles_file([(0, 5, 6, 4, 7, -1.0), (86_400, 5, 6, 4, 7, 1.0)]),
    )

    _, outside_the_range = run("1d", store, day(2022, 6, 2), day(2022, 6, 2))
    _, inside = run("1d", store, day(2022, 6, 1), day(2022, 6, 2))

    assert outside_the_range.below_zero == 0
    assert inside.below_zero == 1


def test_out_of_range_counts_only_the_rows_written(store: Store) -> None:
    put(
        store,
        day_unit_year(F, "BID", 2003),
        candles_file([(0, 1000, 980, 990, 1020, 1.0), (86_400, 1000, 1010, 990, 1020, 1.0)]),
    )

    _, outside_the_range = run("1d", store, day(2003, 1, 2), day(2003, 1, 2))
    _, inside = run("1d", store, day(2003, 1, 1), day(2003, 1, 2))

    assert outside_the_range.out_of_range == 0
    assert inside.out_of_range == 1


def test_ticks_and_ordinary_candles_count_nothing_out_of_range(store: Store) -> None:
    put(store, tick_unit(F, day(2022, 6, 1)), ticks_file([(0, 100, 101, 1.0, 1.0)]))
    put(store, minute_unit(F, "BID", day(2022, 6, 1)), candles_file([(0, 5, 6, 4, 7, 1.0)]))

    _, ticks = run("ticks", store, day(2022, 6, 1), day(2022, 6, 1))
    _, candles = run("1m", store, day(2022, 6, 1), day(2022, 6, 1))

    assert ticks.out_of_range == 0  # a crossed quote is not a candle out of order
    assert candles.out_of_range == 0


# ---- drop_flat --------------------------------------------------------------------------


def test_drop_flat_removes_only_flat_records_without_volume(store: Store) -> None:
    put(
        store,
        minute_unit(F, "BID", day(2022, 6, 1)),
        candles_file(
            [
                (0, 500, 500, 500, 500, 0.0),  # flat, no volume: dropped
                (60, 500, 500, 500, 500, 1.0),  # flat but traded: kept
                (120, 500, 501, 500, 501, 0.0),  # moved but no volume: kept
                (180, 500, 500, 499, 500, 0.0),  # low differs: kept
                (240, 600, 600, 600, 600, 0.0),  # flat at another price: dropped
            ]
        ),
    )

    kept, _ = run("1m", store, day(2022, 6, 1), day(2022, 6, 1), drop_flat=True)
    everything, _ = run("1m", store, day(2022, 6, 1), day(2022, 6, 1))

    assert [r[0] for r in kept[1:]] == [str(JUN_1_2022 + s * 1000) for s in (60, 120, 180)]
    assert len(everything) == 6


def test_drop_flat_changes_first_row_and_row_count(store: Store) -> None:
    put(
        store,
        minute_unit(F, "BID", day(2022, 6, 1)),
        candles_file([(0, 5, 5, 5, 5, 0.0), (60, 6, 7, 6, 8, 1.0)]),
    )

    _, result = run("1m", store, day(2022, 6, 1), day(2022, 6, 1), drop_flat=True)

    assert result.rows == 1
    assert result.first_row is not None
    assert result.first_row[0] == str(JUN_1_2022 + 60_000)


def test_drop_flat_does_not_touch_ticks(store: Store) -> None:
    put(store, tick_unit(F, day(2022, 6, 1)), ticks_file([(0, 5, 5, 0.0, 0.0)]))

    rows, _ = run("ticks", store, day(2022, 6, 1), day(2022, 6, 1), drop_flat=True)

    assert len(rows) == 2


# ---- hourly (a month file) --------------------------------------------------------------


def hours(*seconds: int) -> bytes:
    return candles_file([(s, 100, 101, 99, 102, 1.0) for s in seconds])


def test_hourly_month_file_is_cut_to_the_requested_days(store: Store) -> None:
    put(
        store,
        hour_unit(F, "BID", 2022, 1),
        hours(0, 23 * 3600, 86_400, 86_400 + 3600, 172_800, 31 * 86_400 - 3600),
    )

    rows, result = run("1h", store, day(2022, 1, 2), day(2022, 1, 2))

    assert [r[0] for r in rows[1:]] == [str(JAN_2_2022), str(JAN_2_2022 + HOUR_MS)]
    assert result.files == 1  # the file was read, two of its six records were wanted
    assert result.rows == 2


def test_the_end_day_is_included_up_to_its_last_hour(store: Store) -> None:
    put(store, hour_unit(F, "BID", 2022, 1), hours(0, 86_400, 172_800 - 3600, 172_800))

    rows, _ = run("1h", store, day(2022, 1, 1), day(2022, 1, 2))

    assert [r[0] for r in rows[1:]] == [
        str(JAN_1_2022),
        str(JAN_2_2022),
        str(JAN_3_2022 - HOUR_MS),
    ]


def test_hourly_over_two_months_reads_both_files_and_reports_the_third(store: Store) -> None:
    put(store, hour_unit(F, "BID", 2022, 1), hours(0))
    put(store, hour_unit(F, "BID", 2022, 3), hours(0))

    rows, result = run("1h", store, day(2022, 1, 1), day(2022, 3, 31))

    assert [r[0] for r in rows[1:]] == [str(JAN_1_2022), str(MAR_1_2022)]
    assert result.missing == [hour_unit(F, "BID", 2022, 2)]


# ---- daily ------------------------------------------------------------------------------


def day_records(*days: int) -> bytes:
    """Daily records at the given day offsets from the file's start."""
    return candles_file([(d * 86_400, 1000 + d, 1001 + d, 999, 5000, 1.0) for d in days])


def test_daily_month_file(store: Store) -> None:
    put(store, day_unit_month(F, "BID", 2022, 1), day_records(0, 1, 30))

    rows, _ = run("1d", store, day(2022, 1, 1), day(2022, 1, 31))

    assert [r[0] for r in rows[1:]] == [
        str(JAN_1_2022),
        str(JAN_2_2022),
        str(JAN_1_2022 + 30 * DAY_MS),
    ]
    assert rows[2] == [str(JAN_2_2022), "0.01001", "0.05000", "0.00999", "0.01002", "1"]


def test_daily_year_file_is_cut_to_the_range(store: Store) -> None:
    put(store, day_unit_year(F, "BID", 2022), day_records(0, 58, 59, 60, 364))

    rows, result = run("1d", store, day(2022, 3, 1), day(2022, 3, 1))

    assert [r[0] for r in rows[1:]] == [str(MAR_1_2022)]
    assert result.missing == []


def test_the_range_is_start_midnight_to_the_end_of_the_end_day(store: Store) -> None:
    put(store, day_unit_year(F, "BID", 2022), day_records(0, 1, 2, 3))

    rows, _ = run("1d", store, day(2022, 1, 2), day(2022, 1, 3))

    assert [r[0] for r in rows[1:]] == [str(JAN_2_2022), str(JAN_3_2022)]


def test_a_held_year_file_is_preferred_over_month_files(store: Store) -> None:
    put(store, day_unit_year(F, "BID", 2022), day_records(0))
    put(store, day_unit_month(F, "BID", 2022, 1), day_records(0))

    rows, result = run("1d", store, day(2022, 1, 1), day(2022, 1, 31))

    assert len(rows) == 2  # not two copies of the same day
    assert result.files == 1


def test_month_files_serve_a_year_whose_file_is_not_held(store: Store) -> None:
    put(store, day_unit_month(F, "BID", 2022, 1), day_records(0))
    put(store, day_unit_month(F, "BID", 2022, 2), day_records(0))

    rows, result = run("1d", store, day(2022, 1, 1), day(2022, 3, 31))

    assert [r[0] for r in rows[1:]] == [str(JAN_1_2022), str(JAN_1_2022 + 31 * DAY_MS)]
    assert result.missing == [day_unit_month(F, "BID", 2022, 3)]


def test_a_finished_year_with_nothing_held_is_missing_as_one_year_file(store: Store) -> None:
    rows, result = run("1d", store, day(2022, 1, 1), day(2022, 12, 31))

    assert rows == [CANDLE_HEADER.split(",")]
    assert result.missing == [day_unit_year(F, "BID", 2022)]


def test_a_current_year_with_nothing_held_is_missing_as_month_files(store: Store) -> None:
    _, result = run("1d", store, day(2026, 1, 1), day(2026, 3, 31), today=day(2026, 12, 10))

    assert result.missing == [day_unit_month(F, "BID", 2026, m) for m in (1, 2, 3)]


def test_a_range_over_two_years_mixes_the_sources(store: Store) -> None:
    put(store, day_unit_year(F, "BID", 2021), day_records(0))
    put(store, day_unit_month(F, "BID", 2022, 6), day_records(0))

    rows, result = run("1d", store, day(2021, 1, 1), day(2022, 6, 30))

    assert [r[0] for r in rows[1:]] == [str(JAN_1_2022 - 365 * DAY_MS), str(JUN_1_2022)]
    # 2022 is finished and only June is held: the other months are asked for one by one
    assert result.missing == [day_unit_month(F, "BID", 2022, m) for m in (1, 2, 3, 4, 5)]


def test_daily_side_is_honoured(store: Store) -> None:
    put(store, day_unit_year(F, "ASK", 2022), day_records(0))

    bid, bid_result = run("1d", store, day(2022, 1, 1), day(2022, 1, 1))
    ask, _ = run("1d", store, day(2022, 1, 1), day(2022, 1, 1), side="ASK")

    assert len(bid) == 1
    assert bid_result.missing == [day_unit_year(F, "BID", 2022)]
    assert len(ask) == 2


# ---- day_candle_units on its own --------------------------------------------------------


def test_day_candle_units_splits_held_from_missing(store: Store) -> None:
    put(store, day_unit_month(F, "BID", 2026, 1), day_records(0))

    held, missing = day_candle_units(store, F, "BID", day(2026, 1, 1), day(2026, 2, 28), TODAY)

    assert held == [day_unit_month(F, "BID", 2026, 1)]
    assert missing == [day_unit_month(F, "BID", 2026, 2)]


def test_a_year_without_a_year_file_is_missing_by_month(store: Store) -> None:
    """The bucket had no year file (an instrument that stopped during the year has none):
    the months are the source, and one never asked for is not held."""
    store.store_absent(day_unit_year(F, "BID", 2022).key)
    put(store, day_unit_month(F, "BID", 2022, 1), day_records(0))

    held, missing = day_candle_units(store, F, "BID", day(2022, 1, 1), day(2022, 2, 28), TODAY)

    assert held == [day_unit_month(F, "BID", 2022, 1)]
    assert missing == [day_unit_month(F, "BID", 2022, 2)]


def test_a_year_with_no_year_file_and_no_month_file_is_one_absent_year(store: Store) -> None:
    store.store_absent(day_unit_year(F, "BID", 2022).key)
    for m in (1, 2):
        store.store_absent(day_unit_month(F, "BID", 2022, m).key)

    held, missing = day_candle_units(store, F, "BID", day(2022, 1, 1), day(2022, 2, 28), TODAY)

    assert held == []
    assert missing == [day_unit_year(F, "BID", 2022)]


def test_an_absent_year_before_the_month_files_is_one_absent_year(store: Store) -> None:
    store.store_absent(day_unit_year(F, "BID", 1990).key)

    held, missing = day_candle_units(store, F, "BID", day(1990, 1, 1), day(1990, 12, 31), TODAY)

    assert held == []
    assert missing == [day_unit_year(F, "BID", 1990)]


def test_a_year_that_has_just_ended_is_missing_by_month(store: Store) -> None:
    """Its year file is not asked for yet (``year_file_due``), so it is not what is missing."""
    january = dt.date(2027, 1, 10)

    held, missing = day_candle_units(store, F, "BID", day(2026, 11, 1), day(2026, 12, 31), january)

    assert held == []
    assert missing == [day_unit_month(F, "BID", 2026, 11), day_unit_month(F, "BID", 2026, 12)]


# ---- missing, first_row, errors ---------------------------------------------------------


def test_missing_lists_what_a_fetch_could_still_bring_in_key_order(store: Store) -> None:
    """A file recorded absent (a weekend) is not missing: no fetch would bring it."""
    put(store, tick_unit(F, day(2022, 6, 2)), one_tick())
    store.store_absent(tick_unit(F, day(2022, 6, 3)).key)
    put(store, tick_unit(F, day(2022, 6, 4)), one_tick())
    delete(store.path(tick_unit(F, day(2022, 6, 4)).key))  # damaged: the file is gone

    rows, result = run("ticks", store, day(2022, 6, 1), day(2022, 6, 4))

    assert len(rows) == 2
    assert result.files == 1
    assert result.missing == [tick_unit(F, day(2022, 6, d)) for d in (1, 4)]


def test_a_year_and_months_the_bucket_lacks_are_not_missing(store: Store) -> None:
    """An instrument that stopped in July: no year file, no month file after it."""
    store.store_absent(day_unit_year(F, "BID", 2017).key)
    put(store, day_unit_month(F, "BID", 2017, 6), day_records(0))
    for m in (7, 8):
        store.store_absent(day_unit_month(F, "BID", 2017, m).key)

    _, result = run("1d", store, day(2017, 6, 1), day(2017, 8, 31))

    assert result.files == 1
    assert result.missing == []


# ---- month files that end with a placeholder --------------------------------------------


def flat_at(*days: int, of: int) -> bytes:
    """A month's daily file of ``of`` days, traded on every day but the given ones."""
    return candles_file(
        [
            (d * 86_400, 1000, 1000, 1000, 1000, 0.0)
            if d in days
            else (d * 86_400, 1000 + d, 1001 + d, 999, 5000, 1.0)
            for d in range(of)
        ]
    )


def test_a_recent_month_file_that_ends_flat_is_reported(store: Store) -> None:
    """Since July 2026 the bucket's month files end with a placeholder for the last day."""
    july, august = (day_unit_month(F, "BID", 2026, m) for m in (7, 8))
    put(store, july, flat_at(30, of=31))
    put(store, august, flat_at(4, of=31))  # a flat day inside the month is a closed day

    rows, result = run("1d", store, day(2026, 7, 1), day(2026, 8, 31))

    assert len(rows) == 1 + 62
    assert result.flat_ends == [july]


def test_the_flat_end_is_reported_also_when_drop_flat_left_it_out(store: Store) -> None:
    july = day_unit_month(F, "BID", 2026, 7)
    put(store, july, flat_at(30, of=31))

    rows, result = run("1d", store, day(2026, 7, 1), day(2026, 7, 31), drop_flat=True)

    assert len(rows) == 1 + 30
    assert result.flat_ends == [july]


def test_a_flat_end_outside_the_range_or_before_july_2026_is_not_reported(store: Store) -> None:
    put(store, day_unit_month(F, "BID", 2026, 7), flat_at(30, of=31))
    put(store, day_unit_month(F, "BID", 2026, 6), flat_at(29, of=30))  # complete: a Saturday

    _, inside = run("1d", store, day(2026, 7, 1), day(2026, 7, 30))
    _, june = run("1d", store, day(2026, 6, 1), day(2026, 6, 30))

    assert inside.flat_ends == []
    assert june.flat_ends == []


def test_an_hourly_month_file_that_ends_flat_is_reported(store: Store) -> None:
    september = hour_unit(F, "BID", 2026, 9)
    last = 30 * 86_400 - 3600
    put(
        store,
        september,
        candles_file([(0, 100, 101, 99, 102, 1.0), (last, 100, 100, 100, 100, 0.0)]),
    )

    _, result = run("1h", store, day(2026, 9, 1), day(2026, 9, 30))

    assert result.flat_ends == [september]


def test_a_month_file_that_stops_early_is_not_called_a_placeholder(store: Store) -> None:
    put(store, day_unit_month(F, "BID", 2026, 7), flat_at(29, of=30))  # no record for the 31st

    _, result = run("1d", store, day(2026, 7, 1), day(2026, 7, 31))

    assert result.flat_ends == []


def test_first_row_is_the_first_written_and_is_a_copy_of_the_row(store: Store) -> None:
    put(store, tick_unit(F, day(2022, 6, 1)), ticks_file([(5, 100, 99, 1.0, 2.0), (6, 1, 1, 0, 0)]))

    rows, result = run("ticks", store, day(2022, 6, 1), day(2022, 6, 1))

    assert result.first_row == rows[1]
    assert result.first_row == [str(JUN_1_2022 + 5), "0.00100", "0.00099", "1", "2"]


def test_no_rows_means_no_first_row(store: Store) -> None:
    rows, result = run("ticks", store, day(2022, 6, 1), day(2022, 6, 3))

    assert rows == [TICK_HEADER.split(",")]
    assert result.first_row is None
    assert (result.files, result.rows) == (0, 0)
    assert len(result.missing) == 3


def test_the_end_before_the_start_is_refused(store: Store) -> None:
    with pytest.raises(FetchError, match="before the start day"):
        run("ticks", store, day(2022, 6, 2), day(2022, 6, 1))


@pytest.mark.parametrize("product", ["1w", "candles", "", "TICKS"])
def test_an_unknown_product_is_refused(store: Store, product: str) -> None:
    with pytest.raises(FetchError, match="export is one of ticks, 1m, 1h, 1d"):
        run(product, store, day(2022, 6, 1), day(2022, 6, 1))


@pytest.mark.parametrize("scale", [0, -10, 5, 2, 25, 150, 100_001, 2_000])
def test_a_scale_that_is_not_a_power_of_ten_is_refused(store: Store, scale: int) -> None:
    with pytest.raises(FetchError, match="the price scale must be"):
        run("ticks", store, day(2022, 6, 1), day(2022, 6, 1), scale=scale)


def test_an_instrument_that_is_not_a_name_is_refused(store: Store) -> None:
    with pytest.raises(FetchError, match="not an instrument name"):
        run("ticks", store, day(2022, 6, 1), day(2022, 6, 1), instrument="EUR USD")


def test_the_instrument_may_be_written_any_way_the_bucket_folder_is(store: Store) -> None:
    put(store, tick_unit("DEUIDXEUR", day(2022, 6, 1)), one_tick())

    rows, _ = run("ticks", store, day(2022, 6, 1), day(2022, 6, 1), instrument="deu.idx/eur")

    assert len(rows) == 2


def test_a_corrupt_held_file_raises_decode_error(store: Store) -> None:
    put(store, tick_unit(F, day(2022, 6, 1)), b"this is not lzma")

    with pytest.raises(DecodeError, match="not a valid LZMA"):
        run("ticks", store, day(2022, 6, 1), day(2022, 6, 1))


def test_a_candle_file_with_a_time_outside_its_period_raises_decode_error(store: Store) -> None:
    put(store, minute_unit(F, "BID", day(2022, 6, 1)), candles_file([(86_400, 1, 1, 1, 1, 1.0)]))

    with pytest.raises(DecodeError, match="does not fit"):
        run("1m", store, day(2022, 6, 1), day(2022, 6, 1))


def test_export_reads_the_store_and_never_writes_to_it(store: Store, tmp_path: Path) -> None:
    put(store, tick_unit(F, day(2022, 6, 1)), one_tick())
    before = sorted(p.relative_to(store.root) for p in store.root.rglob("*"))

    run("ticks", store, day(2022, 6, 1), day(2022, 6, 3))

    assert sorted(p.relative_to(store.root) for p in store.root.rglob("*")) == before


def test_a_range_that_is_refused_has_written_nothing(store: Store) -> None:
    out = io.StringIO()

    with pytest.raises(FetchError, match="Is a year mistyped"):
        export_csv("ticks", store, "EUR/USD", 100_000, day(1000, 1, 1), day(9999, 12, 31), out)

    assert out.getvalue() == ""


# ---- atomic_text_file -------------------------------------------------------------------


def test_atomic_text_file_writes_the_whole_file(tmp_path: Path) -> None:
    target = tmp_path / "out.csv"

    with atomic_text_file(target) as f:
        f.write("a,b\n1,2\n")
        assert not target.exists()  # not there until it is whole
        assert len(list(tmp_path.glob("out.csv.????????.part"))) == 1

    assert target.read_text() == "a,b\n1,2\n"
    assert [p.name for p in tmp_path.iterdir()] == ["out.csv"]


def test_atomic_text_file_replaces_an_existing_target_on_success(tmp_path: Path) -> None:
    target = tmp_path / "out.csv"
    target.write_text("old\n")

    with atomic_text_file(target) as f:
        f.write("new\n")

    assert target.read_text() == "new\n"


def test_atomic_text_file_does_not_translate_newlines(tmp_path: Path) -> None:
    target = tmp_path / "out.csv"

    with atomic_text_file(target) as f:
        f.write("a\r\nb\n")

    assert target.read_bytes() == b"a\r\nb\n"


@pytest.mark.parametrize("error", [RuntimeError("boom"), KeyboardInterrupt()])
def test_a_failure_leaves_neither_part_file_nor_target(
    tmp_path: Path, error: BaseException
) -> None:
    target = tmp_path / "out.csv"

    with pytest.raises(type(error)), atomic_text_file(target) as f:
        f.write("half a file")
        raise error

    assert list(tmp_path.iterdir()) == []


def test_a_failure_leaves_an_existing_target_untouched(tmp_path: Path) -> None:
    target = tmp_path / "out.csv"
    target.write_text("precious\n")

    with pytest.raises(RuntimeError), atomic_text_file(target) as f:
        f.write("half a file")
        raise RuntimeError("boom")

    assert target.read_text() == "precious\n"
    assert [p.name for p in tmp_path.iterdir()] == ["out.csv"]


def test_a_decode_error_midway_leaves_no_csv(store: Store, tmp_path: Path) -> None:
    put(store, tick_unit(F, day(2022, 6, 1)), one_tick())
    put(store, tick_unit(F, day(2022, 6, 2)), b"corrupt")
    target = tmp_path / "ticks.csv"

    with pytest.raises(DecodeError), atomic_text_file(target) as f:
        export_csv("ticks", store, "EUR/USD", 100_000, day(2022, 6, 1), day(2022, 6, 2), f)

    assert not target.exists()
    assert not target.with_name("ticks.csv.part").exists()


def test_atomic_text_file_into_a_missing_directory_fails_at_once(tmp_path: Path) -> None:
    with (
        pytest.raises(FetchError, match=r"cannot write .*nope"),
        atomic_text_file(tmp_path / "nope" / "out.csv"),
    ):
        pytest.fail("the body must not run")  # pragma: no cover


# ---- the file an export writes: never through a link, never over a pipe -----------------


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="needs symlinks")
def test_a_link_at_the_very_name_of_the_temporary_file_is_not_written_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The temporary file has a name nobody can know beforehand; and were a link there all
    the same, the file is made new or not at all, never opened through it."""
    victim = tmp_path / "victim.txt"
    victim.write_text("untouched")
    monkeypatch.setattr(secrets, "token_hex", lambda n: "0a1b2c3d")
    (tmp_path / "out.csv.0a1b2c3d.part").symlink_to(victim)

    with (
        pytest.raises(FetchError, match=r"cannot write .*out\.csv: File exists"),
        atomic_text_file(tmp_path / "out.csv"),
    ):
        pytest.fail("the file was opened")  # pragma: no cover

    assert victim.read_text() == "untouched"
    assert not (tmp_path / "out.csv").exists()
    # and what carries the name is not this run's to remove: it could not make the file
    assert (tmp_path / "out.csv.0a1b2c3d.part").is_symlink()


def test_a_file_found_under_the_temporary_name_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clean-up after a failure removes the file this run made. When the run could not
    make it, because the name was taken, the file there is somebody else's."""
    monkeypatch.setattr(secrets, "token_hex", lambda n: "0a1b2c3d")
    taken = tmp_path / "out.csv.0a1b2c3d.part"
    taken.write_text("somebody's")

    with (
        pytest.raises(FetchError, match=r"cannot write .*out\.csv: "),
        atomic_text_file(tmp_path / "out.csv"),
    ):
        pytest.fail("the file was opened")  # pragma: no cover

    assert taken.read_text() == "somebody's"


def _interrupt_at(monkeypatch: pytest.MonkeyPatch, where: str) -> None:
    """A Ctrl-C that Python raises right after one call has come back. "As the file is
    made" closes the file first, which the real run cannot do (it never got the number):
    the instant as it is has a test of its own below."""
    real_open, real_replace = os.open, os.replace

    def opened(path: Any, *args: Any, **kwargs: Any) -> int:
        fd = real_open(path, *args, **kwargs)
        if str(path).endswith(".part"):
            os.close(fd)
            raise KeyboardInterrupt
        return fd

    def replaced(src: Any, dst: Any) -> None:
        if where == "after the rename":
            real_replace(src, dst)
        raise KeyboardInterrupt

    def wrapped(fd: int, *args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt

    if where == "as the file is made":
        monkeypatch.setattr(os, "open", opened)
    elif where == "once the file is made":
        monkeypatch.setattr(os, "fdopen", wrapped)
    else:
        monkeypatch.setattr(os, "replace", replaced)


@pytest.mark.parametrize(
    "where", ["as the file is made", "once the file is made", "after the close"]
)
@pytest.mark.parametrize("there", [True, False], ids=["over a file", "a new file"])
def test_ctrl_c_at_the_first_and_the_last_step_leaves_nothing_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str, there: bool
) -> None:
    """An interrupt is raised between any two steps: right after the call that made the
    temporary file (an empty one stayed), and after the last row, when the file was closed
    and not yet put in place (the whole export stayed, under a name nobody looks for)."""
    target = tmp_path / "out.csv"
    if there:
        target.write_text("old\n")
    _interrupt_at(monkeypatch, where)

    with pytest.raises(KeyboardInterrupt), atomic_text_file(target) as f:
        f.write("a,b\n")

    monkeypatch.undo()
    assert [p.name for p in tmp_path.iterdir()] == (["out.csv"] if there else [])
    if there:
        assert target.read_text() == "old\n"


def test_ctrl_c_before_the_tool_is_handed_the_new_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The instant as it is: the system has made and opened the file, and the interrupt is
    raised before the tool gets its number, so nobody can close it. The name is removed all
    the same. Not on Windows, which removes no file that is open: an empty file stays
    there, and docs/commands.md says so."""
    lost: list[int] = []
    real_open = os.open

    def opened(path: Any, *args: Any, **kwargs: Any) -> int:
        fd = real_open(path, *args, **kwargs)
        if str(path).endswith(".part"):
            lost.append(fd)
            raise KeyboardInterrupt
        return fd

    monkeypatch.setattr(os, "open", opened)
    try:
        with pytest.raises(KeyboardInterrupt), atomic_text_file(tmp_path / "out.csv"):
            pytest.fail("the file was opened")  # pragma: no cover
        monkeypatch.undo()

        left = [(p.suffix, p.stat().st_size) for p in tmp_path.iterdir()]
        assert left == ([(".part", 0)] if os.name == "nt" else [])
    finally:
        for fd in lost:
            os.close(fd)


def test_a_file_that_could_not_be_wrapped_is_closed_all_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file is made, and the call that wraps its number fails without taking it: the
    number is still the tool's to close. Left open it is lost for the rest of the run, and
    Windows would not let the name be removed."""
    made: list[int] = []
    closed: list[int] = []
    real_open, real_close = os.open, os.close

    def opened(path: Any, *args: Any, **kwargs: Any) -> int:
        fd = real_open(path, *args, **kwargs)
        if str(path).endswith(".part"):
            made.append(fd)
        return fd

    def close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    def refused(fd: int, *args: Any, **kwargs: Any) -> Any:
        raise OSError(errno.ENOMEM, "Cannot allocate memory")

    monkeypatch.setattr(os, "open", opened)
    monkeypatch.setattr(os, "close", close)
    monkeypatch.setattr(os, "fdopen", refused)

    with (
        pytest.raises(FetchError, match=r"cannot write .*out\.csv: Cannot allocate memory"),
        atomic_text_file(tmp_path / "out.csv"),
    ):
        pytest.fail("the file was opened")  # pragma: no cover

    monkeypatch.undo()
    assert len(made) == 1
    assert made[0] in closed
    assert list(tmp_path.iterdir()) == []


def test_the_file_is_closed_before_its_name_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The order of the clean-up: Windows removes no file that is open, so there the name
    stayed with the order turned round. On the other systems nothing else shows it."""
    closed_by_then: list[bool] = []
    real_unlink = Path.unlink

    with pytest.raises(RuntimeError), atomic_text_file(tmp_path / "out.csv") as f:

        def unlink(self: Path, missing_ok: bool = False) -> None:
            closed_by_then.append(f.closed)
            real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", unlink)
        f.write("a,b\n")
        raise RuntimeError("boom")

    monkeypatch.undo()
    assert closed_by_then == [True]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("held", ["the file", "its number"])
def test_a_second_ctrl_c_as_the_file_is_closed_still_removes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    """The key pressed again while the first press is cleared up after. A close can take
    its time (a network share) and the interrupt is raised as it comes back: the name was
    then never removed, and the whole export stayed under a name nobody looks for."""
    target = tmp_path / "out.csv"
    target.write_text("old\n")
    made: list[int] = []
    real_open, real_fdopen, real_close = os.open, os.fdopen, os.close

    def opened(path: Any, *args: Any, **kwargs: Any) -> int:
        fd = real_open(path, *args, **kwargs)
        if str(path).endswith(".part"):
            made.append(fd)
        return fd

    def wrapped(fd: int, *args: Any, **kwargs: Any) -> Any:
        if held == "its number":
            raise KeyboardInterrupt  # the first, when the tool has no more than the number
        f = real_fdopen(fd, *args, **kwargs)
        closing = f.close

        def close() -> None:
            closing()
            raise KeyboardInterrupt  # the second

        f.close = close
        return f

    def close(fd: int) -> None:
        real_close(fd)
        if fd in made:
            raise KeyboardInterrupt  # the second

    monkeypatch.setattr(os, "open", opened)
    monkeypatch.setattr(os, "fdopen", wrapped)
    monkeypatch.setattr(os, "close", close)

    with pytest.raises(KeyboardInterrupt), atomic_text_file(target) as f:
        f.write("a,b\n")
        raise KeyboardInterrupt  # the first

    monkeypatch.undo()
    assert [p.name for p in tmp_path.iterdir()] == ["out.csv"]
    assert target.read_text() == "old\n"


def test_ctrl_c_once_the_file_is_in_place_comes_too_late(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one instant docs/commands.md names: the rename has been made, the interrupt is raised
    after it. The file is the new one; nothing else is left, and nothing else is removed."""
    target = tmp_path / "out.csv"
    target.write_text("old\n")
    _interrupt_at(monkeypatch, "after the rename")

    with pytest.raises(KeyboardInterrupt), atomic_text_file(target) as f:
        f.write("a,b\n")

    monkeypatch.undo()
    assert [p.name for p in tmp_path.iterdir()] == ["out.csv"]
    assert target.read_text() == "a,b\n"


NEEDS_LINKS = pytest.mark.skipif(
    not hasattr(os, "symlink") or os.name == "nt", reason="needs symlinks"
)
NOT_ROOT = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root may write a read-only file"
)


@NEEDS_LINKS
@pytest.mark.parametrize(
    "leads_to", ["a file", "nothing yet", "a folder that is not there", "itself"]
)
def test_a_link_at_the_target_is_refused(tmp_path: Path, leads_to: str) -> None:
    """It was replaced by the finished file once (the file it named kept its old content,
    and the tool said "written"), then written through: in a folder others can write to,
    whoever made the name first chose which of the user's files became a CSV. The system
    refuses a redirect through such a link; the tool cannot know the system's rule."""
    (tmp_path / "other").mkdir()
    real = tmp_path / "other" / "real.csv"
    real.write_text("old\n")
    link = tmp_path / "out.csv"
    link.symlink_to(
        {
            "a file": real,
            "nothing yet": tmp_path / "other" / "not-yet.csv",
            "a folder that is not there": tmp_path / "no-such-folder" / "real.csv",
            "itself": link,
        }[leads_to]
    )

    with pytest.raises(FetchError) as raised, atomic_text_file(link):
        pytest.fail("the file was opened")  # pragma: no cover

    assert raised.value.exit_code == 2
    assert str(raised.value) == (
        f"cannot write {link}: it is a symbolic link. Name the file it points to, or use "
        f"`--out -` and redirect the output"
    )
    assert link.is_symlink()
    assert real.read_text() == "old\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["other", "out.csv"]
    assert [p.name for p in real.parent.iterdir()] == ["real.csv"]


@NEEDS_LINKS
def test_a_link_put_there_while_the_export_runs_is_replaced_not_followed(tmp_path: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("untouched")
    target = tmp_path / "out.csv"

    with atomic_text_file(target) as f:
        f.write("a,b\n")
        target.symlink_to(victim)

    assert not target.is_symlink()
    assert target.read_text() == "a,b\n"
    assert victim.read_text() == "untouched"


POSIX_MODES = pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")


@pytest.fixture
def umask() -> Iterator[Callable[[int], int]]:
    """The usual umask for the test, which may set another; the runner's own comes back."""
    before = os.umask(0o022)
    try:
        yield os.umask
    finally:
        os.umask(before)


@POSIX_MODES
@pytest.mark.parametrize("mode", [0o600, 0o640, 0o664, 0o666, 0o660])
def test_an_existing_file_keeps_its_permissions(
    tmp_path: Path, umask: Callable[[int], int], mode: int
) -> None:
    """The new file got the mode of any new file: one its owner had made private became
    readable to the group, or to everyone. And a file open to everybody (0666) was taken
    for no file at all, and lost what the umask takes."""
    target = tmp_path / "out.csv"
    target.write_text("old\n")
    target.chmod(mode)
    seen: list[int] = []

    with atomic_text_file(target) as f:
        (part,) = [p for p in tmp_path.iterdir() if p.name.endswith(".part")]
        seen.append(stat.S_IMODE(part.stat().st_mode))
        f.write("a,b\n")

    assert stat.S_IMODE(target.stat().st_mode) == mode
    assert target.read_bytes() == b"a,b\n"
    # while it is written the new file is its owner's alone: its group is not the old file's
    # yet, and the old file's bits would open it to another group
    assert seen == [0o600]


@POSIX_MODES
def test_the_half_written_file_is_private_whatever_the_umask(
    tmp_path: Path, umask: Callable[[int], int]
) -> None:
    umask(0o000)
    target = tmp_path / "out.csv"
    target.write_text("old\n")
    target.chmod(0o666)

    with atomic_text_file(target) as f:
        (part,) = [p for p in tmp_path.iterdir() if p.name.endswith(".part")]
        seen = stat.S_IMODE(part.stat().st_mode)
        f.write("a,b\n")

    assert seen == 0o600
    assert stat.S_IMODE(target.stat().st_mode) == 0o666


@POSIX_MODES
@pytest.mark.parametrize(("mask", "mode"), [(0o022, 0o644), (0o077, 0o600), (0o000, 0o666)])
def test_a_new_file_gets_the_mode_of_any_new_file(
    tmp_path: Path, umask: Callable[[int], int], mask: int, mode: int
) -> None:
    umask(mask)

    with atomic_text_file(tmp_path / "out.csv") as f:
        f.write("a,b\n")

    assert stat.S_IMODE((tmp_path / "out.csv").stat().st_mode) == mode


@POSIX_MODES
@NOT_ROOT
def test_a_file_its_owner_can_write_but_not_read_is_written(tmp_path: Path) -> None:
    """The test whether the file can be written opened it for reading too: a file the shell
    writes with `>` was refused."""
    target = tmp_path / "out.csv"
    target.write_text("old\n")
    target.chmod(0o200)

    with atomic_text_file(target) as f:
        f.write("a,b\n")

    assert stat.S_IMODE(target.stat().st_mode) == 0o200
    target.chmod(0o600)
    assert target.read_bytes() == b"a,b\n"


@POSIX_MODES
def test_the_new_file_does_not_run_as_its_owner(tmp_path: Path) -> None:
    """The permission bits are kept, the set-user and set-group bits are not: nobody means a
    CSV to have them."""
    target = tmp_path / "out.csv"
    target.write_text("old\n")
    target.chmod(0o4755)
    if not target.stat().st_mode & stat.S_ISUID:  # pragma: no cover
        pytest.skip("this file system does not keep the set-user bit")

    with atomic_text_file(target) as f:
        f.write("a,b\n")

    assert stat.S_IMODE(target.stat().st_mode) == 0o755


def _with_group(real: os.stat_result, mode: int, gid: int) -> os.stat_result:
    fields = list(real[:10])
    fields[0], fields[5] = stat.S_IFREG | mode, gid

    return os.stat_result(fields)


@pytest.fixture
def part(tmp_path: Path) -> Iterator[tuple[int, Path]]:
    """A file as the export makes it in place of an existing one, open: for its owner alone."""
    path = tmp_path / "out.csv.0a1b2c3d.part"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        yield fd, path
    finally:
        os.close(fd)


@POSIX_MODES
def test_the_new_file_is_given_the_old_files_group(
    part: tuple[int, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file shared with a group (0660, the group not the user's first one): the new file
    had the user's own group, and the people it was shared with could not read it."""
    fd, new = part
    other_group = new.stat().st_gid + 1
    asked: list[tuple[Any, int, int]] = []
    real_fstat = os.fstat

    def fstat(f: int) -> os.stat_result:
        got = real_fstat(f)
        if not asked or f != fd:  # the test runner looks at files of its own
            return got
        return _with_group(got, stat.S_IMODE(got.st_mode), asked[-1][2])

    monkeypatch.setattr(os, "fchown", lambda f, uid, gid: asked.append((f, uid, gid)))
    monkeypatch.setattr(os, "fstat", fstat)

    export._as_before(fd, _with_group(new.stat(), 0o660, other_group), (True, None))

    assert asked == [(fd, -1, other_group)]  # the group alone: the owner is whoever writes
    assert stat.S_IMODE(new.stat().st_mode) == 0o660


def _a_second_group(fd: int) -> int:
    """A group this user may give the open file to, other than the one the file has."""
    first = os.fstat(fd).st_gid
    for group in os.getgroups():
        if group != first:
            with contextlib.suppress(OSError):  # a container may list a group it cannot use
                os.fchown(fd, -1, group)
                os.fchown(fd, -1, first)
                return group
    pytest.skip("no second group to give the file to")  # pragma: no cover


@POSIX_MODES
def test_a_real_change_of_group_is_seen_to_have_arrived(part: tuple[int, Path]) -> None:
    """Nothing faked: a group the user is in, the system's own calls. The look at the result
    must not take a change that was made for one that was not: every export over a file
    shared with a group would then cut the group's bits."""
    fd, new = part
    second = _a_second_group(fd)

    export._as_before(fd, _with_group(new.stat(), 0o660, second), (True, None))

    assert new.stat().st_gid == second
    assert stat.S_IMODE(new.stat().st_mode) == 0o660


@POSIX_MODES
@pytest.mark.parametrize(("old", "new"), [(0o660, 0o600), (0o664, 0o644), (0o640, 0o600)])
def test_a_change_of_group_that_is_taken_and_not_made_counts_as_not_made(
    part: tuple[int, Path], monkeypatch: pytest.MonkeyPatch, old: int, new: int
) -> None:
    """Should a file system answer a change of group with success and make none, the old
    file's bits went onto a file of another group: what counts is the group the file has
    afterwards, not that the call came back."""
    fd, path = part
    monkeypatch.setattr(os, "fchown", lambda f, uid, gid: None)

    export._as_before(fd, _with_group(path.stat(), old, path.stat().st_gid + 1), (True, None))

    assert stat.S_IMODE(path.stat().st_mode) == new


@POSIX_MODES
def test_a_look_at_the_result_that_fails_counts_as_not_made(
    part: tuple[int, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fd, path = part
    old = _with_group(path.stat(), 0o660, path.stat().st_gid)
    looks: list[int] = []
    real_fstat = os.fstat

    def fstat(f: int) -> os.stat_result:
        if f == fd:  # the test runner looks at files of its own
            looks.append(f)
            if len(looks) > 1:
                raise OSError(errno.EIO, "Input/output error")
        return real_fstat(f)

    monkeypatch.setattr(os, "fstat", fstat)

    export._as_before(fd, old, (True, None))

    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@POSIX_MODES
def test_the_bits_are_given_last_and_until_then_the_file_is_its_owners_alone(
    part: tuple[int, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The order is the protection: with the old file's bits on it before it has the old
    file's group and list, the new file is open for an instant to the writer's own group,
    which can keep it open."""
    fd, path = part
    seen: list[tuple[str, int]] = []

    def noting(name: str, real: Callable[..., Any]) -> Callable[..., Any]:
        def call(f: int, *args: Any) -> Any:
            seen.append((name, stat.S_IMODE(path.stat().st_mode)))
            return real(f, *args)

        return call

    monkeypatch.setattr(os, "fchown", noting("group", lambda f, uid, gid: None))
    if hasattr(os, "setxattr"):
        monkeypatch.setattr(os, "removexattr", noting("list", os.removexattr))
    monkeypatch.setattr(os, "fchmod", noting("bits", os.fchmod))

    export._as_before(fd, _with_group(path.stat(), 0o664, path.stat().st_gid + 1), (True, None))

    assert seen[0][0] == "group"
    assert seen[-1][0] == "bits"
    assert len(seen) == (3 if hasattr(os, "setxattr") else 2)
    assert {mode for _, mode in seen} == {0o600}


@POSIX_MODES
@pytest.mark.parametrize(
    ("old", "new"), [(0o660, 0o600), (0o664, 0o644), (0o640, 0o600), (0o666, 0o666), (0o600, 0o600)]
)
@pytest.mark.parametrize("why", ["not a member", "no such call"])
def test_a_group_that_cannot_be_kept_gets_no_more_than_everybody(
    part: tuple[int, Path], monkeypatch: pytest.MonkeyPatch, old: int, new: int, why: str
) -> None:
    """The user is not in the old file's group: the new file has another group, and that one
    must not be handed what the old group had."""

    def refused(f: int, uid: int, gid: int) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted")

    if why == "not a member":
        monkeypatch.setattr(os, "fchown", refused)
    else:
        monkeypatch.delattr(os, "fchown")
    fd, path = part

    export._as_before(fd, _with_group(path.stat(), old, path.stat().st_gid + 1), (True, None))

    assert stat.S_IMODE(path.stat().st_mode) == new


_CONTAINER = "         0       1000          1\n         1     100000      65536\n"
_FIRST = "         0          0 4294967295\n"
_PROC = (export._OVERFLOW_GID, export._GID_MAP)  # before the suite hides the second


@pytest.fixture
def proc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[str | None, str | None], None]:
    """What Linux would say of the user namespace the test stands in: the number shown for a
    group that has none in it, and the groups that have one. None: that file is not there."""
    folder = tmp_path / "proc"
    folder.mkdir()

    def says(overflow: str | None, gid_map: str | None) -> None:
        for constant, name, text in (
            ("_OVERFLOW_GID", "overflowgid", overflow),
            ("_GID_MAP", "gid_map", gid_map),
        ):
            if text is not None:
                (folder / name).write_text(text)
            monkeypatch.setattr(export, constant, str(folder / name))

    return says


@POSIX_MODES
@pytest.mark.parametrize(("old", "new"), [(0o660, 0o600), (0o664, 0o644), (0o640, 0o600)])
@pytest.mark.parametrize("shown_on_the_new_file_too", [False, True])
def test_a_group_the_container_has_no_number_for_is_not_passed_on(
    part: tuple[int, Path],
    monkeypatch: pytest.MonkeyPatch,
    proc: Callable[[str | None, str | None], None],
    old: int,
    new: int,
    shown_on_the_new_file_too: bool,
) -> None:
    """In a user namespace every group without a number in it is shown as one and the same
    number, and that number is a group of its own in there. The old file's group, shown so,
    cannot be asked for: the new file went to that other group with the old group's bits,
    also when no change was asked for at all (a folder that gives its group to new files)
    and the two numbers were the same."""
    fd, path = part
    mine = path.stat().st_gid
    shown = mine if shown_on_the_new_file_too else mine + 1
    proc(f"{shown}\n", _CONTAINER)
    asked: list[int] = []
    monkeypatch.setattr(os, "fchown", lambda f, uid, gid: asked.append(gid))

    export._as_before(fd, _with_group(path.stat(), old, shown), (True, None))

    assert asked == []
    assert stat.S_IMODE(path.stat().st_mode) == new


@POSIX_MODES
@pytest.mark.parametrize(
    "gid_map", ["0 0 65536\n", "0 0 4294967294\n", ""], ids=["65,536", "all but one", "none yet"]
)
def test_every_namespace_but_the_first_has_groups_without_a_number(
    part: tuple[int, Path], proc: Callable[[str | None, str | None], None], gid_map: str
) -> None:
    """Also one that gives the first groups their own numbers, and one whose groups have
    not been given numbers yet."""
    fd, path = part
    shown = path.stat().st_gid
    proc(f"{shown}\n", gid_map)

    export._as_before(fd, _with_group(path.stat(), 0o660, shown), (True, None))

    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@POSIX_MODES
@pytest.mark.parametrize(("the_kernels_own", "new"), [(0, 0o600), (1, 0o660)], ids=["it", "not it"])
def test_a_proc_without_its_sys_folder_still_says_which_groups_have_a_number(
    part: tuple[int, Path],
    monkeypatch: pytest.MonkeyPatch,
    proc: Callable[[str | None, str | None], None],
    the_kernels_own: int,
    new: int,
) -> None:
    """A /proc mounted with subset=pid (a hardened systemd unit) has no /proc/sys, and it
    has the map. The number is then the one the kernel starts with: the rule gave up at
    the first file, and the new file went to another group with the old group's bits."""
    fd, path = part
    mine = path.stat().st_gid
    monkeypatch.setattr(export, "_OVERFLOW_DEFAULT", mine + the_kernels_own)
    proc(None, _CONTAINER)

    export._as_before(fd, _with_group(path.stat(), 0o660, mine), (True, None))

    assert stat.S_IMODE(path.stat().st_mode) == new


@POSIX_MODES
@pytest.mark.parametrize(
    ("overflow", "gid_map"),
    [
        ("{shown}\n", _FIRST),  # not in a container: the number is that group's own
        ("{above}\n", _CONTAINER),  # a group the container has a number for
        ("{below}\n", _CONTAINER),  # and one with a number above the one shown for the rest
        (None, None),  # not Linux, or no /proc
        ("{shown}\n", None),
        ("\n", _CONTAINER),  # nothing to go by
        ("65534 65534\n", _CONTAINER),
    ],
    ids=[
        "first namespace",
        "a number above",
        "a number below",
        "no /proc",
        "no gid_map",
        "empty",
        "two numbers",
    ],
)
def test_a_group_that_is_shown_as_it_is_is_passed_on_as_ever(
    part: tuple[int, Path],
    monkeypatch: pytest.MonkeyPatch,
    proc: Callable[[str | None, str | None], None],
    overflow: str | None,
    gid_map: str | None,
) -> None:
    """The other side: only the one number, and only in a user namespace. Anything else
    would cut the group's bits on every export over a file shared with a group."""
    fd, path = part
    shown = path.stat().st_gid
    monkeypatch.setattr(export, "_OVERFLOW_DEFAULT", shown)  # the worst case for "no /proc"
    proc(overflow and overflow.format(shown=shown, above=shown + 1, below=shown - 1), gid_map)

    export._as_before(fd, _with_group(path.stat(), 0o660, shown), (True, None))

    assert stat.S_IMODE(path.stat().st_mode) == 0o660


def test_where_the_tool_looks_and_the_number_the_kernel_starts_with() -> None:
    """Named here a second time, so that a slip in the tool's own three lines is seen on
    every system (proc_sys_kernel(5), user_namespaces(7))."""
    assert _PROC == ("/proc/sys/kernel/overflowgid", "/proc/self/gid_map")
    assert export._OVERFLOW_DEFAULT == 65534


@pytest.mark.skipif(
    not all(Path(p).exists() for p in ("/proc/self/ns/user", *_PROC)),
    reason="needs /proc with /proc/sys",
)
def test_the_two_files_are_where_the_tool_looks_and_read_as_it_reads_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As Linux has them where the suite runs, not as a test wrote them. Which namespace
    that is, the system says in a third place: the first one has had the same number in
    every kernel that knows user namespaces."""
    overflow, gid_map = _PROC
    monkeypatch.setattr(export, "_GID_MAP", gid_map)
    shown = int(Path(overflow).read_text())
    groups = Path(gid_map).read_text().split()
    in_the_first_namespace = os.stat("/proc/self/ns/user").st_ino == 0xEFFFFFFD

    assert groups == _FIRST.split() or not in_the_first_namespace
    assert export._a_stand_in(shown) is (groups != _FIRST.split())
    assert export._a_stand_in(shown + 1) is False


@POSIX_MODES
def test_a_file_system_that_refuses_the_mode_does_not_cost_the_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """And the file is then as it was made, for its owner alone: never more open than asked."""

    def refused(f: int, mode: int) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "fchmod", refused)
    target = tmp_path / "out.csv"
    target.write_text("old\n")
    target.chmod(0o644)

    with atomic_text_file(target) as f:
        f.write("a,b\n")

    assert target.read_text() == "a,b\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


@POSIX_MODES
def test_a_system_without_a_call_for_the_mode_does_not_cost_the_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows before Python 3.13 has no fchmod; nor has it permission bits to keep."""
    monkeypatch.delattr(os, "fchmod")
    target = tmp_path / "out.csv"
    target.write_text("old\n")

    with atomic_text_file(target) as f:
        f.write("a,b\n")

    assert target.read_text() == "a,b\n"


@NEEDS_LINKS
@POSIX_MODES
def test_a_link_put_under_the_temporary_name_turns_nothing_against_another_file(
    tmp_path: Path, umask: Callable[[int], int]
) -> None:
    """The old file's mode and group were given to the new file BY NAME, after its rows were
    written. Whoever may write the folder moves the temporary file aside meanwhile and puts
    a link to another file of the user's under its name: that file was then made as open as
    the export (here: to everybody) and given its group."""
    umask(0o000)
    target = tmp_path / "shared" / "out.csv"
    target.parent.mkdir()
    target.write_text("old\n")
    target.chmod(0o666)
    private = tmp_path / "private.txt"
    private.write_text("mine\n")
    private.chmod(0o600)
    before = private.stat()

    with atomic_text_file(target) as f:
        f.write("a,b\n")
        (part,) = [p for p in target.parent.iterdir() if p.name.endswith(".part")]
        part.rename(target.parent / "aside")
        part.symlink_to(private)

    after = private.stat()
    assert stat.S_IMODE(after.st_mode) == 0o600
    assert (after.st_gid, after.st_uid) == (before.st_gid, before.st_uid)
    assert private.read_text() == "mine\n"
    # what the rows went into has the old file's mode; the rename moved the link, no more
    assert stat.S_IMODE((target.parent / "aside").stat().st_mode) == 0o666


# ---- access-control lists (Linux): the group's permission bits are then the list's mask -----

_ACL = "system.posix_acl_access"
_NOBODY = 65534
_NO_ID = 0xFFFFFFFF


def _acl(owner: int, named: int, group: int, mask: int, other: int) -> bytes:
    """A list as Linux keeps it: the owner, one named user, the group, the mask, the rest."""
    entries = [(1, owner, _NO_ID), (2, named, _NOBODY), (4, group, _NO_ID)]
    entries += [(16, mask, _NO_ID), (32, other, _NO_ID)]

    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *e) for e in entries)


def _list_of(path: Path) -> bytes | None:
    try:
        return os.getxattr(path, _ACL)
    except OSError as e:
        # none on the file, or a file system that keeps none (FAT, a network share)
        assert e.errno in (errno.ENODATA, errno.ENOTSUP)

        return None


def _give_list(path: Path, name: str, acl: bytes) -> None:
    try:
        os.setxattr(path, name, acl)
    except OSError as e:  # pragma: no cover
        pytest.skip(f"this file system keeps no access-control lists: {e}")


LISTS = pytest.mark.skipif(not hasattr(os, "setxattr"), reason="access-control lists as Linux")


@LISTS
def test_an_access_control_list_is_passed_on_whole(tmp_path: Path) -> None:
    """With a list on the old file, its mode shows the list's mask where the group's bits
    are. Copied as bits onto a new file without a list, the mask became the group's own
    right: here a group that could do nothing got to read and write."""
    target = tmp_path / "out.csv"
    target.write_text("old\n")
    acl = _acl(owner=6, named=6, group=0, mask=6, other=0)
    _give_list(target, _ACL, acl)
    assert stat.S_IMODE(target.stat().st_mode) == 0o660  # the mask, not the group's rights

    with atomic_text_file(target) as f:
        f.write("a,b\n")

    assert target.read_text() == "a,b\n"
    assert _list_of(target) == acl
    assert stat.S_IMODE(target.stat().st_mode) == 0o660


@LISTS
def test_a_list_the_folder_gives_new_files_is_not_given_to_a_file_that_had_none(
    tmp_path: Path, umask: Callable[[int], int]
) -> None:
    """The new file is made in the folder and takes the folder's default list. The old file
    had none: a user the folder's list names could then read what was the owner's and the
    group's alone."""
    target = tmp_path / "out.csv"
    target.write_text("old\n")
    target.chmod(0o640)
    _give_list(tmp_path, "system.posix_acl_default", _acl(7, 6, 5, 7, 0))
    assert _list_of(target) is None

    with atomic_text_file(target) as f:
        (part,) = [p for p in tmp_path.iterdir() if p.name.endswith(".part")]
        assert _list_of(part) is not None  # the folder's, as for any new file
        f.write("a,b\n")

    assert _list_of(target) is None
    assert stat.S_IMODE(target.stat().st_mode) == 0o640


@LISTS
def test_a_list_is_not_passed_on_to_another_group(
    part: tuple[int, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The list's entry for "the group" would then speak of another group."""

    def refused(f: int, uid: int, gid: int) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "fchown", refused)
    fd, path = part
    old = _with_group(path.stat(), 0o664, path.stat().st_gid + 1)

    export._as_before(fd, old, (True, _acl(6, 6, 6, 6, 4)))

    assert _list_of(path) is None
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


@LISTS
@pytest.mark.parametrize("old_has_one", [True, False])
def test_a_list_that_cannot_be_set_or_taken_off_leaves_the_group_what_everybody_had(
    part: tuple[int, Path], monkeypatch: pytest.MonkeyPatch, old_has_one: bool
) -> None:
    def refused(*a: object) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "setxattr", refused)
    monkeypatch.setattr(os, "removexattr", refused)
    fd, path = part
    listed = (True, _acl(6, 6, 0, 6, 4) if old_has_one else None)

    export._as_before(fd, _with_group(path.stat(), 0o664, path.stat().st_gid), listed)

    assert stat.S_IMODE(path.stat().st_mode) == 0o644


@LISTS
def test_a_list_that_is_taken_and_not_kept_leaves_the_group_what_everybody_had(
    part: tuple[int, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The call that gives the list came back, and the file has none: the old file's group
    bits were the list's mask, and would now be the group's own right."""
    monkeypatch.setattr(os, "setxattr", lambda f, name, value: None)
    fd, path = part
    old = _with_group(path.stat(), 0o674, path.stat().st_gid)

    export._as_before(fd, old, (True, _acl(6, 6, 0, 7, 4)))

    assert _list_of(path) is None
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


@LISTS
def test_a_list_of_the_folders_that_is_not_taken_off_leaves_the_group_what_everybody_had(
    part: tuple[int, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The folder gave the new file a list; the call that takes it off came back, and the
    list is still there: the people it names would get what the old file's group had."""
    fd, path = part
    _give_list(path, _ACL, _acl(6, 7, 7, 7, 0))
    monkeypatch.setattr(os, "removexattr", lambda f, name: None)

    export._as_before(fd, _with_group(path.stat(), 0o664, path.stat().st_gid), (True, None))

    assert _list_of(path) is not None
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


@LISTS
def test_a_list_that_cannot_be_read_back_counts_as_not_passed_on(
    part: tuple[int, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The look at the result asks for the new file's list. "It cannot be read" is not the
    old file's "there is none": what the folder gave the new file may still be on it."""

    def refused(f: int, name: str) -> bytes:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(os, "getxattr", refused)
    fd, path = part

    export._as_before(fd, _with_group(path.stat(), 0o660, path.stat().st_gid), (True, None))

    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@LISTS
def test_a_file_system_that_keeps_no_lists_keeps_the_bits(
    part: tuple[int, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing to take off the new file there, and that is no reason to cut anything down."""

    def no_such_thing(f: int, name: str) -> None:
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(os, "removexattr", no_such_thing)
    fd, path = part

    export._as_before(fd, _with_group(path.stat(), 0o664, path.stat().st_gid), (True, None))

    assert stat.S_IMODE(path.stat().st_mode) == 0o664


@LISTS
def test_a_list_that_cannot_be_read_leaves_the_group_what_everybody_had(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether the old file's group bits were the group's or a mask is then not known."""

    def refused(f: int, name: str) -> bytes:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(os, "getxattr", refused)
    target = tmp_path / "out.csv"
    target.write_text("old\n")
    target.chmod(0o660)

    with atomic_text_file(target) as f:
        f.write("a,b\n")

    assert stat.S_IMODE(target.stat().st_mode) == 0o600


@POSIX_MODES
def test_a_system_without_such_lists_keeps_the_bits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """macOS and the BSDs: Python has none of these calls there."""
    for call in ("getxattr", "setxattr", "removexattr"):
        monkeypatch.delattr(os, call, raising=False)
    target = tmp_path / "out.csv"
    target.write_text("old\n")
    target.chmod(0o660)

    with atomic_text_file(target) as f:
        f.write("a,b\n")

    assert stat.S_IMODE(target.stat().st_mode) == 0o660


@POSIX_MODES
@NOT_ROOT
@pytest.mark.parametrize("there", [True, False])
def test_a_folder_that_may_not_be_searched_is_a_file_that_cannot_be_written(
    tmp_path: Path, there: bool
) -> None:
    """Looking at the name raised an error of its own kind before Python 3.14: the command
    ended with the store's exit code and a bare "[Errno 13]"."""
    folder = tmp_path / "closed"
    folder.mkdir()
    target = folder / "out.csv"
    if there:
        target.write_text("old\n")
    folder.chmod(0o000)

    try:
        with (
            pytest.raises(FetchError, match=r"^cannot write .*out\.csv: Permission denied$"),
            atomic_text_file(target),
        ):
            pytest.fail("nothing may be written")  # pragma: no cover
    finally:
        folder.chmod(0o700)


@pytest.mark.skipif(not Path("/dev/null").is_char_device(), reason="needs /dev/null")
def test_a_name_that_stops_being_a_file_after_the_first_look_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between the look at the name and the opening of the file, the name was given to
    something else: what was opened decides."""
    a_file = tmp_path / "a-file"
    a_file.write_text("x")
    looked = a_file.lstat()
    monkeypatch.setattr(os, "lstat", lambda path: looked)

    with (
        pytest.raises(FetchError, match="not a regular file"),
        atomic_text_file(Path("/dev/null")),
    ):
        pytest.fail("nothing may be written")  # pragma: no cover


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_name_that_became_a_pipe_after_the_first_look_does_not_hold_the_export_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pipe nobody reads: opened for writing in the ordinary way, the export would wait
    there for as long as nobody does."""
    a_file = tmp_path / "a-file"
    a_file.write_text("x")
    looked = a_file.lstat()
    pipe = tmp_path / "out.csv"
    os.mkfifo(pipe)
    monkeypatch.setattr(os, "lstat", lambda path: looked)
    said: list[BaseException] = []

    def export_to_it() -> None:
        try:
            with atomic_text_file(pipe):
                pass  # pragma: no cover
        except BaseException as e:
            said.append(e)

    t = threading.Thread(target=export_to_it, daemon=True)
    t.start()
    t.join(10)
    stuck = t.is_alive()
    if stuck:  # pragma: no cover
        os.close(os.open(pipe, os.O_RDONLY | os.O_NONBLOCK))  # let it go: a reader
        t.join(10)

    assert not stuck
    assert [type(e) for e in said] == [FetchError]
    assert str(said[0]).startswith(f"cannot write {pipe}: ")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a-file", "out.csv"]


@NEEDS_LINKS
def test_a_name_that_became_a_link_after_the_first_look_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a_file = tmp_path / "a-file"
    a_file.write_text("x")
    looked = a_file.lstat()
    victim = tmp_path / "victim.txt"
    victim.write_text("untouched")
    link = tmp_path / "out.csv"
    link.symlink_to(victim)
    monkeypatch.setattr(os, "lstat", lambda path: looked)

    with pytest.raises(FetchError, match=r"cannot write .*out\.csv: "), atomic_text_file(link):
        pytest.fail("nothing may be written")  # pragma: no cover

    monkeypatch.undo()
    assert link.is_symlink()
    assert victim.read_text() == "untouched"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a-file", "out.csv", "victim.txt"]


@NOT_ROOT
def test_a_read_only_file_is_refused_before_anything_is_written(tmp_path: Path) -> None:
    """It was replaced without a word, where a redirect is refused by the shell."""
    target = tmp_path / "out.csv"
    target.write_text("keep\n")
    target.chmod(0o444)

    try:
        with (
            pytest.raises(FetchError, match=r"cannot write .*out\.csv: ") as raised,
            atomic_text_file(target),
        ):
            pytest.fail("the file was opened")  # pragma: no cover
    finally:
        target.chmod(0o644)

    assert raised.value.exit_code == 2
    assert target.read_text() == "keep\n"
    assert [p.name for p in tmp_path.iterdir()] == ["out.csv"]


def test_a_directory_is_refused_before_anything_is_written(tmp_path: Path) -> None:
    """It was refused only when the finished file was renamed: after the whole export."""
    target = tmp_path / "exports"
    target.mkdir()

    with (
        pytest.raises(FetchError, match="it is a directory; give a file name") as raised,
        atomic_text_file(target),
    ):
        pytest.fail("the file was opened")  # pragma: no cover

    assert str(raised.value).startswith(f"cannot write {target}: ")
    assert [p.name for p in tmp_path.iterdir()] == ["exports"]


def _cannot_remove(self: Path, missing_ok: bool = False) -> None:
    raise PermissionError(errno.EACCES, "Permission denied")


def test_a_temporary_file_that_cannot_be_removed_does_not_hide_the_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clean-up's own error replaced the real one: exit 6, a message naming no file."""

    def no_replace(src: Any, dst: Any) -> None:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(os, "replace", no_replace)
    monkeypatch.setattr(Path, "unlink", _cannot_remove)
    target = tmp_path / "out.csv"

    with (
        pytest.raises(FetchError, match=r"cannot write .*out\.csv: Input/output error"),
        atomic_text_file(target) as f,
    ):
        f.write("a,b\n")


def test_an_interrupt_stays_an_interrupt_when_the_clean_up_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "unlink", _cannot_remove)

    with pytest.raises(KeyboardInterrupt), atomic_text_file(tmp_path / "out.csv") as f:
        f.write("a,b\n")
        raise KeyboardInterrupt


def test_a_leftover_of_a_killed_export_is_not_in_the_way(tmp_path: Path) -> None:
    leftover = tmp_path / "out.csv.0a1b2c3d.part"
    leftover.write_text("half of an old export")

    with atomic_text_file(tmp_path / "out.csv") as f:
        f.write("a,b\n")

    assert (tmp_path / "out.csv").read_text() == "a,b\n"
    assert leftover.read_text() == "half of an old export"  # not this run's: left alone
    assert sorted(p.name for p in tmp_path.iterdir()) == ["out.csv", "out.csv.0a1b2c3d.part"]


def test_two_exports_to_one_file_do_not_write_into_each_other(tmp_path: Path) -> None:
    """With one fixed temporary name the second run removed the first one's file, and the
    first then put the second's half-written one in place."""
    target = tmp_path / "out.csv"

    with atomic_text_file(target) as first:
        first.write("first,whole\n")
        with atomic_text_file(target) as second:
            second.write("second,")
            first.flush()
            assert len(list(tmp_path.glob("out.csv.*.part"))) == 2
            second.write("whole\n")
        assert target.read_text() == "second,whole\n"

    assert target.read_text() == "first,whole\n"
    assert [p.name for p in tmp_path.iterdir()] == ["out.csv"]


def test_the_temporary_file_is_opened_in_binary_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows opens a file descriptor in text mode unless it is told otherwise, and then
    writes \\r\\n for every \\n. Where the system has no such flag, it is given one here."""
    real_flag = getattr(os, "O_BINARY", 0)
    flag = real_flag or 1 << 30
    real_open = os.open
    seen: list[int] = []

    def spy(path: os.PathLike[str], flags: int, mode: int = 0o777) -> int:
        if str(path).endswith(".part"):
            seen.append(flags)

        return real_open(path, flags if real_flag else flags & ~flag, mode)

    monkeypatch.setattr(os, "O_BINARY", flag, raising=False)
    monkeypatch.setattr(os, "open", spy)

    with atomic_text_file(tmp_path / "out.csv") as f:
        f.write("a\nb\n")

    assert len(seen) == 1
    assert seen[0] & flag
    assert (tmp_path / "out.csv").read_bytes() == b"a\nb\n"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_pipe_is_not_replaced_by_a_file(tmp_path: Path) -> None:
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)

    with (
        pytest.raises(FetchError, match=r"not a regular file\. Use `--out -`"),
        atomic_text_file(pipe),
    ):
        pytest.fail("the file was opened")  # pragma: no cover

    assert pipe.is_fifo()
    assert not (tmp_path / "pipe.part").exists()


# ---- the edges of the range, and of the rules about which file is read ---------------------

JAN_1_2003 = 1_041_379_200_000
JAN_1_2026 = 1_767_225_600_000
DEC_1_2026 = 1_796_083_200_000
JAN_1_2027 = 1_798_761_600_000
AUG_3_2026 = 1_785_715_200_000


def test_ticks_are_written_up_to_the_last_millisecond_of_the_end_day(store: Store) -> None:
    """No tick of any test lay after 23:59:00 of the last day asked for: an export that left
    out its last minute, second or millisecond passed. In the real files the last tick of a
    day lies in its last minute more often than not."""
    put(
        store,
        tick_unit(F, day(2022, 6, 1)),
        ticks_file([(0, 100000, 99999, 1.0, 2.0), (DAY_MS - 1, 100001, 100000, 1.5, 2.5)]),
    )
    put(store, tick_unit(F, day(2022, 6, 2)), ticks_file([(0, 100002, 100001, 3.0, 4.0)]))

    one_day, result = run("ticks", store, day(2022, 6, 1), day(2022, 6, 1))
    two_days, _ = run("ticks", store, day(2022, 6, 1), day(2022, 6, 2))

    assert [r[0] for r in one_day[1:]] == [str(JUN_1_2022), str(JUN_1_2022 + DAY_MS - 1)]
    assert one_day[2][1:] == ["1.00001", "1.00000", "1.5", "2.5"]
    assert (result.files, result.rows) == (1, 2)
    assert [r[0] for r in two_days[1:]] == [
        str(JUN_1_2022),
        str(JUN_1_2022 + DAY_MS - 1),
        str(JUN_1_2022 + DAY_MS),
    ]


def test_the_last_minute_and_the_last_hour_of_the_end_day_are_written(store: Store) -> None:
    put(
        store,
        minute_unit(F, "BID", day(2022, 6, 1)),
        candles_file([(0, 1000, 1010, 990, 1020, 1.0), (86_340, 1000, 1010, 990, 1020, 1.0)]),
    )

    rows, _ = run("1m", store, day(2022, 6, 1), day(2022, 6, 1))

    assert [r[0] for r in rows[1:]] == [str(JUN_1_2022), str(JUN_1_2022 + DAY_MS - 60_000)]


def test_two_years_read_from_month_files_give_each_day_once_and_in_order(store: Store) -> None:
    """Every January: the year just ended has no year file yet, so both years of a range
    over the new year are read from month files. Each year's months must stop at its own
    31 December, or the first year's January is read a second time, after its December."""
    january = dt.date(2027, 1, 20)
    put(store, day_unit_month(F, "BID", 2026, 1), day_records(*range(31)))
    put(store, day_unit_month(F, "BID", 2026, 12), day_records(*range(31)))
    put(store, day_unit_month(F, "BID", 2027, 1), day_records(*range(31)))

    rows, result = run("1d", store, day(2026, 1, 1), day(2027, 1, 31), today=january)

    times = [int(r[0]) for r in rows[1:]]
    assert times == (
        [JAN_1_2026 + d * DAY_MS for d in range(31)]
        + [DEC_1_2026 + d * DAY_MS for d in range(31)]
        + [JAN_1_2027 + d * DAY_MS for d in range(31)]
    )
    assert times == sorted(set(times))
    assert result.files == 3
    assert result.missing == [day_unit_month(F, "BID", 2026, m) for m in range(2, 12)]


def test_december_and_january_from_month_files_name_nothing_of_the_year_before(
    store: Store,
) -> None:
    january = dt.date(2027, 1, 20)
    put(store, day_unit_month(F, "BID", 2026, 12), day_records(0, 30))
    put(store, day_unit_month(F, "BID", 2027, 1), day_records(0, 30))

    rows, result = run("1d", store, day(2026, 12, 1), day(2027, 1, 31), today=january)

    assert [int(r[0]) for r in rows[1:]] == [
        DEC_1_2026,
        DEC_1_2026 + 30 * DAY_MS,
        JAN_1_2027,
        JAN_1_2027 + 30 * DAY_MS,
    ]
    assert (result.files, result.missing) == (2, [])


def test_a_minute_file_that_ends_flat_is_a_closed_market_not_a_placeholder(store: Store) -> None:
    """A day's file of minutes from July 2026 on whose last minute is flat: every day of a
    stock or an index, every Friday of a currency pair. Only a month's file is told of."""
    monday = minute_unit(F, "BID", day(2026, 8, 3))
    put(
        store,
        monday,
        candles_file([(0, 1000, 1010, 990, 1020, 1.0), (86_340, 1010, 1010, 1010, 1010, 0.0)]),
    )

    rows, result = run("1m", store, day(2026, 8, 3), day(2026, 8, 3))

    assert [r[0] for r in rows[1:]] == [str(AUG_3_2026), str(AUG_3_2026 + DAY_MS - 60_000)]
    assert result.flat_ends == []


def test_a_year_file_that_ends_flat_is_not_called_a_placeholder(store: Store) -> None:
    """31 December 2028 is a Sunday: the year's file ends with a flat record because the
    market was closed. Only a month's file is told of."""
    put(store, day_unit_year(F, "BID", 2028), flat_at(365, of=366))

    rows, result = run("1d", store, day(2028, 1, 1), day(2028, 12, 31), today=day(2029, 6, 1))

    assert len(rows) == 1 + 366
    assert result.flat_ends == []


def test_the_month_files_of_2003_are_read_when_the_year_has_no_year_file(store: Store) -> None:
    """2003 is the first year with month files: it is one of the years that have them."""
    store.store_absent(day_unit_year(F, "BID", 2003).key)
    put(store, day_unit_month(F, "BID", 2003, 1), day_records(0, 1, 30))

    rows, result = run("1d", store, day(2003, 1, 1), day(2003, 2, 28))

    assert [int(r[0]) for r in rows[1:]] == [
        JAN_1_2003,
        JAN_1_2003 + DAY_MS,
        JAN_1_2003 + 30 * DAY_MS,
    ]
    assert result.files == 1
    assert result.missing == [day_unit_month(F, "BID", 2003, 2)]


def test_a_year_without_a_year_file_whose_months_were_never_asked_for_is_missing_by_month(
    store: Store,
) -> None:
    """The bucket has no year file and nothing is known of the months: they are what a fetch
    would ask for, so they are what is missing. Named as the year, which is known to be
    absent, an empty year would be called complete."""
    store.store_absent(day_unit_year(F, "BID", 2022).key)
    months_of_the_range = [day_unit_month(F, "BID", 2022, m) for m in (1, 2, 3)]

    held, missing = day_candle_units(store, F, "BID", day(2022, 1, 1), day(2022, 3, 31), TODAY)
    _, result = run("1d", store, day(2022, 1, 1), day(2022, 3, 31))

    assert held == []
    assert missing == months_of_the_range
    assert result.missing == months_of_the_range


def test_the_day_the_caller_gives_decides_which_daily_files_are_missing(store: Store) -> None:
    """`today` is the caller's. In mid-2022 the year 2022 is not finished and its months are
    what is missing; a year later it is the year's file. The other tests give a day near the
    real one, so that an export that looked at the clock was told apart only by the calendar:
    from February 2027 on."""
    _, then = run("1d", store, day(2022, 1, 1), day(2022, 3, 31), today=day(2022, 6, 1))
    _, later = run("1d", store, day(2022, 1, 1), day(2022, 3, 31), today=day(2023, 6, 1))

    assert then.missing == [day_unit_month(F, "BID", 2022, m) for m in (1, 2, 3)]
    assert later.missing == [day_unit_year(F, "BID", 2022)]
