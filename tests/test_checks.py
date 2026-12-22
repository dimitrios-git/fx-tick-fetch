"""``checks.py``: which held files to check, whether they are intact, and what is missing."""

from __future__ import annotations

import datetime as dt
import hashlib

import pytest

from fx_tick_fetch.checks import GapReport, VerifyResult, gaps, label, ranges, select_keys, verify
from fx_tick_fetch.errors import FetchError
from fx_tick_fetch.layout import (
    Unit,
    day_unit_month,
    day_unit_year,
    hour_unit,
    minute_unit,
    tick_unit,
)
from fx_tick_fetch.store import Store

from .fakes import FakeRemote, delete, one_candle, one_tick

F = "EURUSD"
TODAY = dt.date(2026, 12, 10)


def md5(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


def hold(store: Store, key: str, data: bytes | None = None, etag: str | None = None) -> bytes:
    """Store ``data`` under ``key`` with its true MD5 as ETag unless ``etag`` is given."""
    data = one_tick() if data is None else data
    store.store(key, data, md5(data) if etag is None else etag)

    return data


def tick_key(d: int, month: int = 6) -> str:
    return tick_unit(F, dt.date(2022, month, d)).key


def corrupt(store: Store, key: str, data: bytes) -> None:
    """Overwrite a held file behind the store's back (it is read-only on disk)."""
    path = store.path(key)
    path.chmod(0o644)
    path.write_bytes(data)


def remote_of(store: Store, keys: list[str]) -> FakeRemote:
    """A bucket holding exactly what the store holds for ``keys``."""
    return FakeRemote({k: store.path(k).read_bytes() for k in keys})


# ---- select_keys ------------------------------------------------------------------------

KEYS = [f"K{i:03d}" for i in range(10)]


def test_no_sample_means_every_key_sorted() -> None:
    assert select_keys(["b", "c", "a"], None) == ["a", "b", "c"]


@pytest.mark.parametrize("sample", [10, 11, 1_000])
def test_a_sample_of_the_size_or_more_means_every_key(sample: int) -> None:
    assert select_keys(list(reversed(KEYS)), sample) == KEYS


@pytest.mark.parametrize("sample", [0, -1, -50])
def test_a_sample_of_zero_or_less_means_none(sample: int) -> None:
    assert select_keys(KEYS, sample) == []
    assert select_keys(KEYS, sample, seed=3) == []


def test_nothing_held_gives_nothing() -> None:
    assert select_keys([], None) == []
    assert select_keys([], 5) == []
    assert select_keys([], 5, seed=1) == []


@pytest.mark.parametrize(
    ("sample", "expected"),
    [
        (1, [0]),
        (2, [0, 5]),
        (3, [0, 3, 6]),
        (4, [0, 2, 5, 7]),
        (5, [0, 2, 4, 6, 8]),
        (9, [0, 1, 2, 3, 4, 5, 6, 7, 8]),
    ],
)
def test_without_a_seed_the_sample_is_evenly_spaced(sample: int, expected: list[int]) -> None:
    assert select_keys(KEYS, sample) == [KEYS[i] for i in expected]


def test_even_spacing_does_not_depend_on_the_order_given() -> None:
    assert select_keys(list(reversed(KEYS)), 3) == select_keys(KEYS, 3)


def test_even_spacing_is_the_same_every_time() -> None:
    many = [f"K{i:04d}" for i in range(1_000)]

    assert select_keys(many, 50) == select_keys(many, 50)
    assert len(set(select_keys(many, 50))) == 50


MANY = [f"K{i:03d}" for i in range(100)]


def test_a_seeded_sample_repeats() -> None:
    assert select_keys(MANY, 10, seed=42) == select_keys(MANY, 10, seed=42)


def test_different_seeds_give_different_samples() -> None:
    a, b = select_keys(MANY, 10, seed=1), select_keys(MANY, 10, seed=2)

    assert a != b


def test_a_seeded_sample_is_sorted_unique_and_of_the_keys_held() -> None:
    got = select_keys(MANY, 10, seed=7)

    assert got == sorted(got)
    assert len(set(got)) == 10
    assert set(got) <= set(MANY)


def test_a_seeded_sample_differs_from_the_even_one() -> None:
    assert select_keys(MANY, 10, seed=1) != select_keys(MANY, 10)


def test_a_seed_does_not_matter_when_every_key_is_asked_for() -> None:
    assert select_keys(KEYS, None, seed=5) == KEYS
    assert select_keys(KEYS, 10, seed=5) == KEYS


def test_select_keys_does_not_change_its_argument() -> None:
    held = ["c", "a", "b"]

    select_keys(held, 2, seed=1)

    assert held == ["c", "a", "b"]


# ---- verify: offline --------------------------------------------------------------------


def test_verify_offline_of_intact_files(store: Store) -> None:
    keys = [tick_key(d) for d in (1, 2, 3)]
    for k in keys:
        hold(store, k)

    res = verify(store, keys, None)

    assert res == VerifyResult(checked=3, ok=3)
    assert res.problems == 0
    assert res.asked_bucket is False


def test_verify_of_nothing(store: Store) -> None:
    res = verify(store, [], None)

    assert (res.checked, res.ok, res.problems) == (0, 0, 0)


def test_a_file_of_the_wrong_size_is_damaged(store: Store) -> None:
    key = tick_key(1)
    data = hold(store, key)
    corrupt(store, key, data + b"\x00")

    res = verify(store, [key], None)

    assert res.damaged == [key]
    assert (res.ok, res.problems) == (0, 1)


def test_a_file_of_the_wrong_hash_is_damaged(store: Store) -> None:
    key = tick_key(1)
    data = hold(store, key)
    corrupt(store, key, data[:-1] + bytes([data[-1] ^ 0xFF]))  # same size, one byte differs

    res = verify(store, [key], None)

    assert res.damaged == [key]
    assert res.ok == 0


def test_a_file_the_index_has_but_the_disk_lacks_is_missing_local(store: Store) -> None:
    key = tick_key(1)
    hold(store, key)
    delete(store.path(key))

    res = verify(store, [key], None)

    assert res.missing_local == [key]
    assert (res.ok, res.problems) == (0, 1)


@pytest.mark.parametrize("etag", ["d41d8cd98f00b204e9800998ecf8427e-3", ""])
def test_files_that_cannot_be_hashed_are_counted_not_failed(store: Store, etag: str) -> None:
    key = tick_key(1)
    hold(store, key, etag=etag)

    res = verify(store, [key], None)

    assert (res.ok, res.unhashed, res.problems) == (1, 1, 0)


def test_an_unhashed_file_of_the_wrong_size_is_still_damaged(store: Store) -> None:
    key = tick_key(1)
    data = hold(store, key, etag="abc-2")
    corrupt(store, key, data + b"x")

    res = verify(store, [key], None)

    assert (res.damaged, res.unhashed, res.ok) == ([key], 0, 0)


def test_each_problem_goes_to_its_own_list(store: Store) -> None:
    fine, wrong_size, wrong_hash, gone = (tick_key(d) for d in (1, 2, 3, 4))
    for k in (fine, wrong_size, wrong_hash, gone):
        hold(store, k)
    corrupt(store, wrong_size, b"short")
    data = store.path(wrong_hash).read_bytes()
    corrupt(store, wrong_hash, bytes(len(data)))
    delete(store.path(gone))

    res = verify(store, [fine, wrong_size, wrong_hash, gone], None)

    assert res.checked == 4
    assert res.ok == 1
    assert res.damaged == [wrong_size, wrong_hash]
    assert res.missing_local == [gone]
    assert res.problems == 3


# ---- verify: against the bucket ---------------------------------------------------------


def test_verify_against_a_bucket_that_agrees(store: Store) -> None:
    keys = [tick_key(d) for d in (1, 2)]
    for k in keys:
        hold(store, k)
    remote = remote_of(store, keys)

    res = verify(store, keys, remote)

    assert (res.checked, res.ok, res.problems) == (2, 2, 0)
    assert res.asked_bucket is True
    assert remote.gets == 0  # nothing is downloaded to verify


def test_a_different_etag_in_the_bucket_is_changed(store: Store) -> None:
    key = tick_key(1)
    data = hold(store, key)
    remote = FakeRemote({key: data}, etags={key: "f" * 32})

    res = verify(store, [key], remote)

    assert res.changed == [key]
    assert (res.ok, res.problems) == (0, 1)


def test_a_different_size_in_the_bucket_is_changed(store: Store) -> None:
    key = tick_key(1)
    data = hold(store, key)
    remote = FakeRemote({key: data + b"\x00"}, etags={key: md5(data)})

    res = verify(store, [key], remote)

    assert res.changed == [key]


def test_a_file_the_bucket_no_longer_lists_is_gone(store: Store) -> None:
    key, other = tick_key(1), tick_key(2)
    hold(store, key)
    other_data = hold(store, other)
    remote = FakeRemote({other: other_data})

    res = verify(store, [key, other], remote)

    assert res.gone == [key]
    assert res.ok == 1
    assert res.changed == []


def test_a_multipart_etag_that_matches_the_bucket_is_fine(store: Store) -> None:
    key = tick_key(1)
    data = hold(store, key, etag="abc-2")
    remote = FakeRemote({key: data}, etags={key: "abc-2"})

    res = verify(store, [key], remote)

    assert (res.ok, res.unhashed, res.problems) == (1, 1, 0)


def test_a_multipart_etag_that_differs_from_the_bucket_is_changed(store: Store) -> None:
    key = tick_key(1)
    data = hold(store, key, etag="abc-2")
    remote = FakeRemote({key: data}, etags={key: "abc-3"})

    assert verify(store, [key], remote).changed == [key]


def test_an_empty_recorded_etag_is_compared_by_presence_only(store: Store) -> None:
    key = tick_key(1)
    data = hold(store, key, etag="")

    present = verify(store, [key], FakeRemote({key: data + b"!"}))
    absent = verify(store, [key], FakeRemote({}))

    assert (present.changed, present.gone, present.ok) == ([], [], 1)
    assert absent.gone == [key]


def test_a_file_bad_on_disk_is_not_asked_about_in_the_bucket(store: Store) -> None:
    key = tick_key(1)
    hold(store, key)
    delete(store.path(key))
    remote = FakeRemote({})

    res = verify(store, [key], remote)

    assert res.missing_local == [key]
    assert res.gone == []
    assert remote.lists == 0
    assert res.asked_bucket is True


def test_a_remote_with_nothing_to_ask_is_still_a_bucket_check(store: Store) -> None:
    remote = FakeRemote({})

    res = verify(store, [], remote)

    assert (res.asked_bucket, remote.lists) == (True, 0)


def test_problems_add_up_every_kind(store: Store) -> None:
    res = VerifyResult(changed=["a"], gone=["b", "c"], damaged=["d"], missing_local=["e"])

    assert res.problems == 5
    assert VerifyResult(unhashed=9).problems == 0


def test_there_is_one_listing_per_distinct_prefix(store: Store) -> None:
    same_month = [tick_key(1), tick_key(2)]
    other_month = [tick_key(1, month=7)]
    minute = minute_unit(F, "BID", dt.date(2022, 6, 1)).key  # shares the June listing
    year = day_unit_year(F, "BID", 2021).key  # a year file is its own prefix
    keys = [*same_month, *other_month, minute, year]
    for k in keys:
        hold(store, k, one_candle() if k in (minute, year) else None)
    remote = remote_of(store, keys)

    res = verify(store, keys, remote)

    assert res.ok == 5
    assert remote.lists == 3  # EURUSD/2022/05/, EURUSD/2022/06/ and the year file's own key
    assert remote.gets == 0


def test_two_files_of_one_month_are_one_listing(store: Store) -> None:
    keys = [tick_key(d) for d in range(1, 8)]
    for k in keys:
        hold(store, k)
    remote = remote_of(store, keys)

    verify(store, keys, remote)

    assert remote.lists == 1


# ---- gaps -------------------------------------------------------------------------------


def day(d: int, month: int = 6) -> dt.date:
    return dt.date(2022, month, d)


def test_gaps_for_ticks_split_held_absent_and_not_held(store: Store) -> None:
    hold(store, tick_key(1))
    store.store_absent(tick_key(2))  # the bucket was asked and had nothing
    hold(store, tick_key(3))
    delete(store.path(tick_key(3)))  # damaged on disk
    hold(store, tick_key(5))

    report = gaps(store, "ticks", "EUR/USD", day(1), day(5), today=TODAY)  # 4: never fetched

    assert report.product == "ticks"
    assert [u.key for u in report.held] == [tick_key(1), tick_key(5)]
    assert [u.key for u in report.absent] == [tick_key(2)]
    assert [u.key for u in report.not_held] == [tick_key(3), tick_key(4)]


def test_gaps_of_an_empty_store_has_everything_not_held(store: Store) -> None:
    report = gaps(store, "ticks", "EURUSD", day(1), day(3), today=TODAY)

    assert report == GapReport("ticks", [], [], list(report.not_held))
    assert len(report.not_held) == 3


def test_gaps_of_a_complete_range(store: Store) -> None:
    for d in (1, 2):
        hold(store, tick_key(d))

    report = gaps(store, "ticks", "EURUSD", day(1), day(2), today=TODAY)

    assert (len(report.held), report.absent, report.not_held) == (2, [], [])


def test_gaps_for_minute_candles_look_at_one_side(store: Store) -> None:
    bid = minute_unit(F, "BID", day(1))
    ask = minute_unit(F, "ASK", day(2))
    hold(store, bid.key, one_candle())
    hold(store, ask.key, one_candle())
    store.store_absent(minute_unit(F, "BID", day(2)).key)

    bid_report = gaps(store, "1m", "EURUSD", day(1), day(2), "BID", TODAY)
    ask_report = gaps(store, "1m", "EURUSD", day(1), day(2), "ASK", TODAY)

    assert bid_report.held == [bid]
    assert [u.key for u in bid_report.absent] == [minute_unit(F, "BID", day(2)).key]
    assert bid_report.not_held == []
    assert ask_report.held == [ask]
    assert ask_report.not_held == [minute_unit(F, "ASK", day(1))]


def test_gaps_for_hourly_candles_are_months(store: Store) -> None:
    jan = hour_unit(F, "BID", 2022, 1)
    hold(store, jan.key, one_candle())
    store.store_absent(hour_unit(F, "BID", 2022, 2).key)

    report = gaps(store, "1h", "EURUSD", dt.date(2022, 1, 15), dt.date(2022, 3, 2), today=TODAY)

    assert report.held == [jan]
    assert report.absent == [hour_unit(F, "BID", 2022, 2)]
    assert report.not_held == [hour_unit(F, "BID", 2022, 3)]


def test_gaps_for_daily_candles_use_a_held_year_file(store: Store) -> None:
    year = day_unit_year(F, "BID", 2022)
    hold(store, year.key, one_candle())

    report = gaps(store, "1d", "EURUSD", dt.date(2022, 1, 1), dt.date(2022, 12, 31), today=TODAY)

    assert report.held == [year]
    assert (report.absent, report.not_held) == ([], [])


def test_gaps_for_daily_candles_fall_back_to_month_files(store: Store) -> None:
    jan = day_unit_month(F, "BID", 2022, 1)
    hold(store, jan.key, one_candle())

    report = gaps(store, "1d", "EURUSD", dt.date(2022, 1, 1), dt.date(2022, 2, 28), today=TODAY)

    assert report.held == [jan]
    assert report.not_held == [day_unit_month(F, "BID", 2022, 2)]


def test_a_finished_year_with_nothing_held_is_one_missing_year_file(store: Store) -> None:
    report = gaps(store, "1d", "EURUSD", dt.date(2022, 1, 1), dt.date(2022, 12, 31), today=TODAY)

    assert report.not_held == [day_unit_year(F, "BID", 2022)]


def test_an_absent_year_file_is_reported_as_absent(store: Store) -> None:
    store.store_absent(day_unit_year(F, "BID", 2001).key)

    report = gaps(store, "1d", "EURUSD", dt.date(2001, 1, 1), dt.date(2001, 12, 31), today=TODAY)

    assert report.absent == [day_unit_year(F, "BID", 2001)]
    assert report.not_held == []


def test_a_current_year_is_asked_for_by_month(store: Store) -> None:
    report = gaps(store, "1d", "EURUSD", dt.date(2026, 1, 1), dt.date(2026, 2, 1), today=TODAY)

    assert report.not_held == [day_unit_month(F, "BID", 2026, m) for m in (1, 2)]


def test_gaps_does_not_apply_a_market_calendar(store: Store) -> None:
    saturday = dt.date(2022, 6, 4)

    report = gaps(store, "ticks", "EURUSD", saturday, saturday, today=TODAY)

    assert len(report.not_held) == 1


def test_gaps_reads_only_the_index_and_the_disk(store: Store) -> None:
    before = sorted(store.root.rglob("*"))

    gaps(store, "ticks", "EURUSD", day(1), day(3), today=TODAY)

    assert sorted(store.root.rglob("*")) == before


def test_gaps_refuses_an_end_before_the_start(store: Store) -> None:
    with pytest.raises(FetchError, match="before the start day"):
        gaps(store, "ticks", "EURUSD", day(2), day(1), today=TODAY)


def test_gaps_refuses_an_unknown_product(store: Store) -> None:
    with pytest.raises(FetchError, match="product is one of"):
        gaps(store, "1w", "EURUSD", day(1), day(2), today=TODAY)


# ---- label and ranges -------------------------------------------------------------------


def test_label_of_a_day_file() -> None:
    assert label(tick_unit(F, dt.date(2022, 6, 1))) == "2022-06-01"
    assert label(minute_unit(F, "ASK", dt.date(2022, 12, 31))) == "2022-12-31"


def test_label_of_a_month_file_counts_months_from_one_not_from_the_keys_zero() -> None:
    u = hour_unit(F, "BID", 2022, 1)

    assert "/2022/00/" in u.key
    assert label(u) == "2022-01"
    assert label(day_unit_month(F, "BID", 2022, 12)) == "2022-12"


def test_label_of_a_year_file() -> None:
    assert label(day_unit_year(F, "BID", 2022)) == "2022"


def tick_units(*days: dt.date) -> list[Unit]:
    return [tick_unit(F, d) for d in days]


def test_no_files_is_none() -> None:
    assert ranges([]) == "none"


def test_a_single_day() -> None:
    assert ranges(tick_units(dt.date(2024, 1, 3))) == "2024-01-03"


def test_consecutive_days_are_joined_and_others_are_listed() -> None:
    us = tick_units(*(dt.date(2024, 1, d) for d in (3, 4, 5)), dt.date(2024, 2, 1))

    assert ranges(us) == "2024-01-03..2024-01-05, 2024-02-01"


def test_a_run_may_cross_a_month_and_a_year() -> None:
    us = tick_units(dt.date(2023, 12, 30), dt.date(2023, 12, 31), dt.date(2024, 1, 1))

    assert ranges(us) == "2023-12-30..2024-01-01"


def test_days_are_sorted_and_deduplicated_before_joining() -> None:
    us = tick_units(
        dt.date(2024, 1, 5), dt.date(2024, 1, 3), dt.date(2024, 1, 4), dt.date(2024, 1, 3)
    )

    assert ranges(us) == "2024-01-03..2024-01-05"


def test_two_sides_of_a_day_count_once() -> None:
    us = [minute_unit(F, s, dt.date(2024, 1, d)) for d in (1, 2) for s in ("BID", "ASK")]

    assert ranges(us) == "2024-01-01..2024-01-02"


def test_a_gap_of_one_day_splits_a_run() -> None:
    us = tick_units(dt.date(2024, 1, 1), dt.date(2024, 1, 2), dt.date(2024, 1, 4))

    assert ranges(us) == "2024-01-01..2024-01-02, 2024-01-04"


def test_months_are_listed_one_by_one() -> None:
    us = [hour_unit(F, "BID", 2022, m) for m in (1, 2, 3)]

    assert ranges(us) == "2022-01, 2022-02, 2022-03"


def test_years_are_listed_one_by_one() -> None:
    us = [day_unit_year(F, "BID", y) for y in (2020, 2021)]

    assert ranges(us) == "2020, 2021"


def test_the_limit_cuts_the_list_and_counts_the_rest() -> None:
    us = tick_units(*(dt.date(2024, 1, d) for d in (1, 3, 5, 7, 9)))

    assert ranges(us, limit=2) == "2024-01-01, 2024-01-03, ... and 3 more"


def test_a_list_exactly_at_the_limit_is_not_cut() -> None:
    us = tick_units(*(dt.date(2024, 1, d) for d in (1, 3, 5)))

    assert ranges(us, limit=3) == "2024-01-01, 2024-01-03, 2024-01-05"


def test_the_limit_counts_ranges_not_days() -> None:
    us = tick_units(*(dt.date(2024, 1, d) for d in (1, 2, 3, 4, 10)))

    assert ranges(us, limit=1) == "2024-01-01..2024-01-04, ... and 1 more"


def test_the_limit_applies_to_months_too() -> None:
    us = [hour_unit(F, "BID", 2022, m) for m in range(1, 6)]

    assert ranges(us, limit=2) == "2022-01, 2022-02, ... and 3 more"


def test_the_default_limit_is_forty() -> None:
    us = tick_units(*(dt.date(2022, 1, 1) + dt.timedelta(days=2 * i) for i in range(45)))

    got = ranges(us)

    assert got.endswith(", ... and 5 more")
    assert got.count(",") == 40  # forty entries and the "... and 5 more" tail


def test_a_limit_of_zero_lists_nothing_but_the_count() -> None:
    assert ranges(tick_units(dt.date(2024, 1, 1)), limit=0) == ", ... and 1 more"


@pytest.mark.parametrize("product", ["ticks", "1m", "1h", "1d"])
@pytest.mark.parametrize(
    ("start", "end"),
    [
        (dt.date(2025, 2, 1), dt.date(2025, 1, 1)),  # reversed inside one year
        (dt.date(2025, 2, 1), dt.date(2024, 1, 1)),  # reversed across years
    ],
)
def test_gaps_of_reversed_dates_is_refused_for_every_product(
    store: Store, product: str, start: dt.date, end: dt.date
) -> None:
    with pytest.raises(FetchError, match=r"the end day .* is before the start day") as e:
        gaps(store, product, "EUR/USD", start, end, today=TODAY)

    assert e.value.exit_code == 2


def test_a_label_pads_a_year_before_1000_on_every_system() -> None:
    """strftime("%Y") does not, on some: the text must be a day the commands take back."""
    assert label(tick_unit("EURUSD", dt.date(999, 3, 4))) == "0999-03-04"
    assert label(hour_unit("EURUSD", "BID", 999, 3)) == "0999-03"
    assert label(day_unit_year("EURUSD", "BID", 999)) == "0999"
