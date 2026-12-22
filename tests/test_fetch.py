"""Plan, cap, fetch: one listing per prefix, no download over the cap, a store that stays true."""

from __future__ import annotations

import datetime as dt
import functools
import hashlib
import os
import runpy
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Empty, SimpleQueue
from typing import Any, ClassVar, NoReturn

import pytest

from fx_tick_fetch import fetch as fetch_mod
from fx_tick_fetch.errors import CapExceeded, FetchError, RemoteError
from fx_tick_fetch.fetch import (
    DEFAULT_CAP,
    MAX_JOBS,
    Abandoned,
    Plan,
    Result,
    check_cap,
    etag_ok,
    execute,
    make_plan,
)
from fx_tick_fetch.layout import (
    Unit,
    day_unit_month,
    day_unit_year,
    hour_unit,
    minute_unit,
    month_files,
    tick_unit,
    utc_today,
)
from fx_tick_fetch.store import Store

from .fakes import FakeRemote, delete, one_candle

F = "EURUSD"
DAY = dt.date(2020, 1, 6)
LONG_AGO = dt.date(2021, 1, 1)  # every unit used below is settled by then


def _day(i: int) -> dt.date:
    return DAY + dt.timedelta(days=i)


def _data(i: int) -> bytes:
    """A distinct payload per index. fetch never decodes, and it must not end in a zero byte:
    ``FakeRemote.lie_about_bytes`` rewrites the last byte to zero (every LZMA-alone file ends
    in zero, so a real candle or tick file would be left unchanged by the lie)."""
    return f"synthetic payload number {i}".encode() * 3


def _md5(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


def _world(n: int) -> tuple[list[Unit], FakeRemote]:
    """n tick days of January 2020, all on the bucket."""
    units = [tick_unit(F, _day(i)) for i in range(n)]

    return units, FakeRemote({u.key: _data(i) for i, u in enumerate(units)})


def _assert_store_is_true(store: Store, remote: FakeRemote) -> None:
    """Every indexed key has a file of the indexed size, with the bucket's bytes, and the index
    on disk reads back whole."""
    reread = Store(store.root, create=False)
    assert reread.damaged_rows == 0
    assert reread.index == store.index
    for key in store.held():
        assert store.state(key) == "have", key
        assert store.read(key) == remote.objects[key], key
    assert list(store.root.rglob("*.part")) == []


# ---- etag_ok -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "etag", "ok"),
    [
        (b"abc", "900150983cd24fb0d6963f7d28e17f72", True),
        (b"abc", "900150983cd24fb0d6963f7d28e17f73", False),
        (b"abc", "0" * 32, False),
        (b"abc", "", False),
        (b"", "d41d8cd98f00b204e9800998ecf8427e", True),
        (b"abd", "900150983cd24fb0d6963f7d28e17f72", False),
        (b"anything at all", "d41d8cd98f00b204e9800998ecf8427e-3", True),  # multipart: size only
        (b"", "-", True),
    ],
)
def test_etag_ok(data: bytes, etag: str, ok: bool) -> None:
    assert etag_ok(data, etag) is ok


def test_limits_are_the_documented_ones() -> None:
    assert DEFAULT_CAP == 100 * 1024 * 1024
    assert MAX_JOBS == 16


# ---- make_plan -----------------------------------------------------------------------------


def test_plan_sorts_units_into_have_known_absent_fetch_and_missing(store: Store) -> None:
    units, remote = _world(4)
    have, absent, fetch, _ = units
    missing = tick_unit(F, _day(10))  # same month, not on the bucket
    store.store(have.key, remote.objects[have.key], remote.etag(have.key))
    store.store_absent(absent.key)

    plan = make_plan([*units, missing], remote, store)

    assert plan.have == [have]
    assert plan.known_absent == [absent]
    assert [u for u, _, _ in plan.fetch] == [units[2], units[3]]
    assert plan.fetch[0] == (fetch, len(remote.objects[fetch.key]), remote.etag(fetch.key))
    assert plan.missing == [missing]
    assert plan.units == [*units, missing]
    assert plan.bytes == sum(len(remote.objects[u.key]) for u in units[2:])


def test_plan_downloads_nothing_and_records_nothing(store: Store) -> None:
    units, remote = _world(3)

    make_plan(units, remote, store)

    assert remote.gets == 0
    assert remote.requested == []
    assert store.index == {}
    assert not store.index_file.exists()
    assert not store.log_file.exists()


def test_plan_does_one_listing_per_month_whatever_the_unit_kind(store: Store) -> None:
    units = [
        tick_unit(F, DAY),
        tick_unit(F, _day(1)),
        minute_unit(F, "BID", DAY),
        minute_unit(F, "ASK", _day(2)),
        hour_unit(F, "BID", 2020, 1),
        day_unit_month(F, "BID", 2020, 1),
        tick_unit(F, dt.date(2020, 2, 3)),  # another month
        day_unit_year(F, "BID", 2019),  # a year file is its own prefix
        day_unit_year(F, "ASK", 2019),
    ]
    remote = FakeRemote({u.key: one_candle() for u in units})

    plan = make_plan(units, remote, store)

    assert remote.lists == plan.list_requests == 4  # January, February, two year files
    assert len(plan.fetch) == len(units)
    assert plan.missing == []
    assert remote.dir_lists == 0


def test_plan_with_nothing_to_ask_lists_nothing(store: Store) -> None:
    units, remote = _world(2)
    for u in units:
        store.store(u.key, remote.objects[u.key], remote.etag(u.key))

    plan = make_plan(units, remote, store)

    assert plan.have == units
    assert plan.fetch == []
    assert plan.missing == []
    assert plan.bytes == 0
    assert plan.list_requests == remote.lists == remote.dir_lists == 0


def test_plan_of_no_units_is_empty(store: Store) -> None:
    remote = FakeRemote({})

    plan = make_plan([], remote, store)

    assert plan == Plan(units=[])
    assert remote.lists == 0


def test_known_absent_units_are_not_asked_again(store: Store) -> None:
    units, remote = _world(2)
    store.store_absent(units[0].key)

    plan = make_plan(units, remote, store)

    assert plan.known_absent == [units[0]]
    assert [u for u, _, _ in plan.fetch] == [units[1]]


def test_refetch_absent_asks_again_and_finds_what_was_published_since(store: Store) -> None:
    units, remote = _world(2)
    for u in units:
        store.store_absent(u.key)
    del remote.objects[units[1].key]

    plan = make_plan(units, remote, store, refetch_absent=True)

    assert plan.known_absent == []
    assert [u for u, _, _ in plan.fetch] == [units[0]]
    assert plan.missing == [units[1]]
    assert remote.lists == 1


def test_refetch_absent_leaves_held_files_alone(store: Store) -> None:
    units, remote = _world(2)
    store.store(units[0].key, remote.objects[units[0].key], remote.etag(units[0].key))
    store.store_absent(units[1].key)

    plan = make_plan(units, remote, store, refetch_absent=True)

    assert plan.have == [units[0]]
    assert [u for u, _, _ in plan.fetch] == [units[1]]


def test_files_recorded_with_more_fields_than_this_version_writes_are_not_fetched_again(
    store: Store,
) -> None:
    """An index a later version added a column to: every file in it is still held."""
    units, remote = _world(2)
    for u in units:
        store.store(u.key, remote.objects[u.key], remote.etag(u.key))
    lines = store.index_file.read_bytes().split(b"\r\n")
    assert len(lines) == 4  # the header, two files, and nothing after the last line end
    store.index_file.write_bytes(b"".join(line + b",later\r\n" for line in lines[:-1]))

    reopened = Store(store.root)
    plan = make_plan(units, remote, reopened)

    assert reopened.damaged_rows == 0
    assert plan.have == units
    assert plan.fetch == []
    assert plan.missing == []


@pytest.mark.parametrize("damage", ["deleted", "wrong size"])
def test_a_damaged_file_is_planned_again(store: Store, damage: str) -> None:
    units, remote = _world(2)
    for u in units:
        store.store(u.key, remote.objects[u.key], remote.etag(u.key))
    victim = store.path(units[0].key)
    if damage == "deleted":
        delete(victim)
    else:
        victim.chmod(0o644)
        victim.write_bytes(b"x")

    plan = make_plan(units, remote, store)

    assert plan.have == [units[1]]
    assert [u for u, _, _ in plan.fetch] == [units[0]]
    assert plan.missing == []


def test_a_damaged_file_the_bucket_no_longer_lists_is_missing(store: Store) -> None:
    units, remote = _world(1)
    store.store(units[0].key, remote.objects[units[0].key], remote.etag(units[0].key))
    delete(store.path(units[0].key))
    del remote.objects[units[0].key]
    remote.objects[f"{F}/2019/11/30_ticks.bi5"] = _data(9)  # the instrument folder still exists

    plan = make_plan(units, remote, store)

    assert plan.missing == units
    assert not plan.have
    assert not plan.fetch


def test_the_plan_carries_the_listed_size_and_etag(store: Store) -> None:
    units, remote = _world(1)

    plan = make_plan(units, remote, store)

    _, size, etag = plan.fetch[0]
    assert size == len(remote.objects[units[0].key])
    assert etag == _md5(remote.objects[units[0].key])


# ---- the typo guard ------------------------------------------------------------------------


def test_nothing_listed_and_no_such_instrument_folder_is_an_error(store: Store) -> None:
    units = [tick_unit("EURUDS", _day(i)) for i in range(3)]
    remote = FakeRemote({"EURUSD/2020/00/06_ticks.bi5": _data(0)})

    with pytest.raises(FetchError, match="instruments") as raised:
        make_plan(units, remote, store)

    assert "EURUDS" in str(raised.value)
    assert raised.value.exit_code == 2
    assert remote.dir_lists == 1
    assert remote.gets == 0
    assert store.index == {}


def test_the_missing_folder_error_says_names_are_case_sensitive(store: Store) -> None:
    units = [tick_unit("BAYGNDEEUR", _day(0))]
    remote = FakeRemote({"BAYGnDEEUR/2020/00/06_ticks.bi5": _data(0)})

    with pytest.raises(FetchError, match="case-sensitive"):
        make_plan(units, remote, store)


def test_a_folder_with_lowercase_letters_is_planned_like_any_other(store: Store) -> None:
    units = [tick_unit("BAYGnDEEUR", _day(0))]
    remote = FakeRemote({units[0].key: _data(0)})

    plan = make_plan(units, remote, store)

    assert plan.fetch == [(units[0], len(_data(0)), _md5(_data(0)))]
    assert units[0].key.startswith("BAYGnDEEUR/")


def test_nothing_listed_in_an_existing_instrument_folder_is_fine(store: Store) -> None:
    units = [tick_unit(F, _day(i)) for i in range(3)]
    remote = FakeRemote({f"{F}/2019/11/30_ticks.bi5": _data(0)})

    plan = make_plan(units, remote, store)

    assert plan.missing == units
    assert plan.fetch == []
    assert remote.dir_lists == 1
    assert plan.list_requests == remote.lists + remote.dir_lists == 2


def test_the_guard_is_not_asked_when_something_was_listed(store: Store) -> None:
    units, remote = _world(2)
    del remote.objects[units[1].key]

    make_plan(units, remote, store)

    assert remote.dir_lists == 0


def test_the_guard_is_not_asked_when_everything_is_already_decided(store: Store) -> None:
    unit = tick_unit("EURUDS", DAY)
    store.store_absent(unit.key)

    plan = make_plan([unit], FakeRemote({}), store)

    assert plan.known_absent == [unit]


def test_the_guard_checks_each_instrument_folder(store: Store) -> None:
    good, typo = tick_unit(F, DAY), tick_unit("GBPUDS", DAY)
    remote = FakeRemote({f"{F}/2019/11/30_ticks.bi5": _data(0)})

    with pytest.raises(FetchError, match="GBPUDS"):
        make_plan([good, typo], remote, store)

    assert remote.dir_lists == 2  # EURUSD exists (checked first), GBPUDS does not


# ---- check_cap -----------------------------------------------------------------------------


def _plan_of(sizes: list[int]) -> Plan:
    units = [tick_unit(F, _day(i)) for i in range(len(sizes))]

    return Plan(units=units, fetch=[(u, s, "e") for u, s in zip(units, sizes, strict=True)])


@pytest.mark.parametrize(
    ("sizes", "cap"), [([100], 100), ([60, 40], 100), ([], 0), ([1], 2), ([0, 0], 0)]
)
def test_a_plan_within_the_cap_passes(sizes: list[int], cap: int) -> None:
    check_cap(_plan_of(sizes), cap)


@pytest.mark.parametrize(("sizes", "cap"), [([101], 100), ([60, 41], 100), ([1], 0)])
def test_a_plan_over_the_cap_is_refused(sizes: list[int], cap: int) -> None:
    with pytest.raises(CapExceeded, match="nothing was downloaded") as raised:
        check_cap(_plan_of(sizes), cap)

    assert raised.value.exit_code == 3
    assert f"{sum(sizes):,} bytes" in str(raised.value)
    assert f"{len(sizes)} file{'s' * (len(sizes) != 1)} would be" in str(raised.value)


def test_the_refusal_speaks_in_megabytes_and_gives_the_bytes_too() -> None:
    """--max-mb is megabytes; the bytes tell a plan one byte over the cap from the cap."""
    cap = 100 * 1024 * 1024

    with pytest.raises(CapExceeded) as raised:
        check_cap(_plan_of([cap, 1]), cap)

    assert str(raised.value) == (
        "2 files would be 100.0 MB (104,857,601 bytes), over the cap of 100.0 MB: nothing was "
        "downloaded (raise --max-mb if you mean it)"
    )


def test_a_refusal_gives_a_size_in_bytes_once(store: Store) -> None:
    """ "1 file would be 1010 bytes (1,010 bytes)": the same number twice, one without its
    separator."""
    unit = tick_unit(F, dt.date(2024, 3, 8))
    plan = make_plan([unit], FakeRemote({unit.key: b"x" * 1010}), store)

    with pytest.raises(CapExceeded) as raised:
        check_cap(plan, 524)

    assert str(raised.value).startswith(
        "1 file would be 1,010 bytes, over the cap of 524 bytes: nothing was downloaded"
    )


def test_a_refused_plan_downloads_and_records_nothing(store: Store) -> None:
    units, remote = _world(3)
    plan = make_plan(units, remote, store)

    with pytest.raises(CapExceeded):
        check_cap(plan, plan.bytes - 1)

    assert remote.gets == 0
    assert store.index == {}
    assert not store.index_file.exists()
    assert not store.log_file.exists()
    assert [p.name for p in store.root.iterdir()] == [".gitignore"]


# ---- execute -------------------------------------------------------------------------------


def test_execute_downloads_stores_and_reports_progress(store: Store) -> None:
    units, remote = _world(3)
    plan = make_plan(units, remote, store)
    seen: list[tuple[int, int, int]] = []

    result = execute(plan, remote, store, progress=lambda *a: seen.append(a))

    sizes = [len(remote.objects[u.key]) for u in units]
    assert result == Result(downloaded=3, bytes=sum(sizes))
    assert seen == [
        (1, 3, sizes[0]),
        (2, 3, sizes[0] + sizes[1]),
        (3, 3, sum(sizes)),
    ]
    assert remote.requested == [u.key for u in units]
    for u in units:
        assert store.state(u.key) == "have"
        assert store.read(u.key) == remote.objects[u.key]
        assert store.index[u.key][:2] == (len(remote.objects[u.key]), remote.etag(u.key))
    _assert_store_is_true(store, remote)


@pytest.mark.parametrize(
    "unit",
    [
        tick_unit(F, DAY),
        minute_unit(F, "BID", DAY),
        hour_unit(F, "ASK", 2020, 1),
        day_unit_month(F, "BID", 2020, 1),
        day_unit_year(F, "ASK", 2019),
    ],
    ids=lambda u: u.product + "-" + u.key.rsplit("/", 1)[-1],
)
def test_execute_stores_every_kind_of_unit_under_its_key(store: Store, unit: Unit) -> None:
    remote = FakeRemote({unit.key: one_candle()})

    execute(make_plan([unit], remote, store), remote, store)

    assert (store.root / unit.key).read_bytes() == one_candle()


def test_execute_with_no_progress_callback(store: Store) -> None:
    units, remote = _world(2)

    assert execute(make_plan(units, remote, store), remote, store).downloaded == 2


def test_execute_of_an_empty_plan_does_nothing(store: Store) -> None:
    seen: list[tuple[int, int, int]] = []

    result = execute(Plan(units=[]), FakeRemote({}), store, progress=lambda *a: seen.append(a))

    assert result == Result()
    assert seen == []
    assert store.index == {}


def test_execute_does_not_download_what_is_held(store: Store) -> None:
    units, remote = _world(3)
    execute(make_plan(units, remote, store), remote, store)
    remote.gets = 0

    result = execute(make_plan(units, remote, store), remote, store)

    assert result == Result()
    assert remote.gets == 0


def test_a_run_interrupted_in_the_middle_resumes_with_the_rest(store: Store) -> None:
    units, remote = _world(4)
    remote.fail_on = {units[2].key}
    with pytest.raises(RemoteError):
        execute(make_plan(units, remote, store), remote, store)
    remote.fail_on = set()
    remote.requested.clear()

    plan = make_plan(units, remote, store)
    result = execute(plan, remote, store)

    assert plan.have == units[:2]
    assert result.downloaded == 2
    assert remote.requested == [units[2].key, units[3].key]
    _assert_store_is_true(store, remote)
    assert store.held() == sorted(u.key for u in units)


# ---- execute: what arrives must match the listing ------------------------------------------


def test_bytes_that_do_not_match_the_etag_are_not_stored(store: Store) -> None:
    units, remote = _world(2)
    plan = make_plan(units, remote, store)
    remote.lie_about_bytes = True

    with pytest.raises(RemoteError, match="does not match") as raised:
        execute(plan, remote, store)

    assert raised.value.exit_code == 4
    assert units[0].key in str(raised.value)
    assert store.index == {}
    assert not store.path(units[0].key).exists()
    assert list(store.root.rglob("*.part")) == []
    assert remote.gets == 1  # it stops at the first bad file


def test_more_bytes_than_the_listing_said_are_not_stored(store: Store) -> None:
    units, remote = _world(1)
    plan = make_plan(units, remote, store)
    remote.too_long = True

    with pytest.raises(RemoteError, match=r"more bytes than the listing said \(\d+\); not kept"):
        execute(plan, remote, store)

    assert store.index == {}
    assert not store.path(units[0].key).exists()


def test_fewer_bytes_than_the_listing_said_are_not_stored(store: Store) -> None:
    unit = tick_unit(F, DAY)
    remote = FakeRemote({unit.key: _data(0)})
    # the listing claimed more than the file has; the md5 would not match either way, so also
    # give a multipart ETag to prove it is the size check that refuses
    plan = Plan(units=[unit], fetch=[(unit, len(_data(0)) + 5, "abc-2")])

    with pytest.raises(RemoteError, match="does not match"):
        execute(plan, remote, store)

    assert store.index == {}


def test_a_wrong_md5_is_refused_even_at_the_right_size(store: Store) -> None:
    unit = tick_unit(F, DAY)
    data = _data(0)
    remote = FakeRemote({unit.key: data})
    plan = Plan(units=[unit], fetch=[(unit, len(data), "0" * 32)])

    with pytest.raises(RemoteError, match="does not match"):
        execute(plan, remote, store)

    assert store.index == {}


def test_a_multipart_etag_is_accepted_and_counted_as_unverified(store: Store) -> None:
    units, remote = _world(3)
    remote.etags[units[1].key] = "0123456789abcdef0123456789abcdef-4"
    plan = make_plan(units, remote, store)

    result = execute(plan, remote, store)

    assert result.downloaded == 3
    assert result.unverified == 1
    assert store.index[units[1].key][1] == "0123456789abcdef0123456789abcdef-4"
    assert store.read(units[1].key) == remote.objects[units[1].key]


def test_a_multipart_etag_still_has_its_size_checked(store: Store) -> None:
    units, remote = _world(1)
    remote.etags[units[0].key] = "abc-2"
    plan = make_plan(units, remote, store)
    remote.too_long = True

    with pytest.raises(RemoteError):
        execute(plan, remote, store)

    assert store.index == {}


def test_a_failing_get_stores_nothing_for_that_key(store: Store) -> None:
    units, remote = _world(3)
    remote.fail_on = {units[1].key}

    with pytest.raises(RemoteError, match="injected failure"):
        execute(make_plan(units, remote, store), remote, store)

    assert store.held() == [units[0].key]  # the first one finished before the failure
    assert remote.requested == [units[0].key, units[1].key]  # and nothing after it was tried
    _assert_store_is_true(store, remote)


# ---- execute: what the bucket lacks --------------------------------------------------------


def test_absent_is_recorded_only_for_settled_units(store: Store) -> None:
    today = dt.date(2020, 1, 10)
    settled_units = [tick_unit(F, dt.date(2020, 1, 7)), tick_unit(F, dt.date(2020, 1, 6))]
    too_new = [tick_unit(F, dt.date(2020, 1, 8)), tick_unit(F, dt.date(2020, 1, 10))]
    there = tick_unit(F, dt.date(2020, 1, 1))
    remote = FakeRemote({there.key: _data(0)})
    plan = make_plan([*settled_units, *too_new, there], remote, store)
    assert plan.missing == [*settled_units, *too_new]

    result = execute(plan, remote, store, today=today)

    assert result == Result(
        downloaded=1, bytes=len(_data(0)), recorded_absent=2, not_yet_published=2
    )
    assert store.absent() == sorted(u.key for u in settled_units)
    for u in too_new:
        assert store.state(u.key) is None
        assert u.key not in store.index
        assert u.key not in store.index_file.read_text()
    assert Store(store.root).absent() == sorted(u.key for u in settled_units)


@pytest.mark.parametrize(
    ("days_old", "recorded"),
    [(0, False), (1, False), (2, False), (3, True), (4, True), (400, True)],
)
def test_the_settling_boundary_is_three_days(store: Store, days_old: int, recorded: bool) -> None:
    today = dt.date(2021, 6, 15)
    unit = tick_unit(F, today - dt.timedelta(days=days_old))
    plan = Plan(units=[unit], missing=[unit])

    result = execute(plan, FakeRemote({}), store, today=today)

    assert result.recorded_absent == int(recorded)
    assert result.not_yet_published == int(not recorded)
    assert store.state(unit.key) == ("absent" if recorded else None)


def test_a_month_file_is_settled_three_days_after_the_month_ends(store: Store) -> None:
    unit = hour_unit(F, "BID", 2020, 1)  # covers to 2020-01-31
    plan = Plan(units=[unit], missing=[unit])

    execute(plan, FakeRemote({}), store, today=dt.date(2020, 2, 2))
    assert store.state(unit.key) is None

    execute(plan, FakeRemote({}), store, today=dt.date(2020, 2, 3))
    assert store.state(unit.key) == "absent"


@pytest.mark.parametrize(
    ("today", "recorded"),
    [
        (dt.date(2021, 1, 3), False),  # settled, but a year's file may come later
        (dt.date(2021, 1, 30), False),
        (dt.date(2021, 1, 31), True),
        (dt.date(2024, 6, 1), True),
    ],
)
def test_a_missing_year_file_is_called_absent_only_a_month_after_the_year(
    store: Store, today: dt.date, recorded: bool
) -> None:
    """When a finished year's file is written was not observed: recorded as absent too
    early, it would never be asked for again."""
    unit = day_unit_year(F, "BID", 2020)  # covers to 2020-12-31
    plan = Plan(units=[unit], missing=[unit])

    result = execute(plan, FakeRemote({}), store, today=today)

    assert (result.recorded_absent, result.not_yet_published) == (int(recorded), int(not recorded))
    assert store.state(unit.key) == ("absent" if recorded else None)


def test_without_today_it_is_the_utc_date_of_now(store: Store) -> None:
    old, new = tick_unit(F, dt.date(2020, 1, 6)), tick_unit(F, utc_today())
    plan = Plan(units=[old, new], missing=[old, new])

    result = execute(plan, FakeRemote({}), store)

    assert (result.recorded_absent, result.not_yet_published) == (1, 1)
    assert store.absent() == [old.key]


def test_a_recorded_absent_unit_is_not_asked_again_but_a_new_one_is(store: Store) -> None:
    unit = tick_unit(F, DAY)
    remote = FakeRemote({f"{F}/2019/11/30_ticks.bi5": _data(0)})
    execute(make_plan([unit], remote, store), remote, store, today=LONG_AGO)
    remote.lists = 0

    assert make_plan([unit], remote, store).known_absent == [unit]
    assert remote.lists == 0

    remote.objects[unit.key] = _data(1)
    plan = make_plan([unit], remote, store, refetch_absent=True)
    execute(plan, remote, store, today=LONG_AGO)

    assert store.state(unit.key) == "have"
    assert store.absent() == []


def test_absent_and_downloads_are_both_settled_in_one_run(store: Store) -> None:
    units, remote = _world(3)
    gone = tick_unit(F, _day(9))

    result = execute(make_plan([*units, gone], remote, store), remote, store, today=LONG_AGO)

    assert (result.downloaded, result.recorded_absent, result.not_yet_published) == (3, 1, 0)
    assert store.held() == sorted(u.key for u in units)
    assert store.absent() == [gone.key]


# ---- execute: jobs -------------------------------------------------------------------------


@pytest.mark.parametrize("jobs", [2, 4, MAX_JOBS, 100])
def test_parallel_download_is_byte_identical_to_serial(tmp_path: Path, jobs: int) -> None:
    units, remote = _world(12)
    serial, parallel = Store(tmp_path / "serial"), Store(tmp_path / "parallel")
    expected = execute(make_plan(units, remote, serial), remote, serial, jobs=1)
    seen: list[tuple[int, int, int]] = []

    got = execute(
        make_plan(units, remote, parallel),
        remote,
        parallel,
        jobs=jobs,
        progress=lambda *a: seen.append(a),
    )

    assert got == expected == Result(downloaded=12, bytes=sum(len(_data(i)) for i in range(12)))
    for u in units:
        assert parallel.path(u.key).read_bytes() == serial.path(u.key).read_bytes()
        assert parallel.index[u.key][:2] == serial.index[u.key][:2]
    assert sorted(parallel.index) == sorted(serial.index)
    assert [(d, t) for d, t, _ in seen] == [(i, 12) for i in range(1, 13)]
    assert [b for _, _, b in seen] == sorted(b for _, _, b in seen)
    assert seen[-1][2] == got.bytes
    _assert_store_is_true(parallel, remote)
    # each of the twelve was asked for once by the serial run and once by the parallel one
    assert remote.gets == 24
    assert sorted(remote.requested) == sorted([u.key for u in units] * 2)


def test_parallel_download_counts_unverified_and_records_absent(store: Store) -> None:
    units, remote = _world(6)
    remote.etags[units[2].key] = "x-1"
    remote.etags[units[4].key] = "y-2"
    gone = tick_unit(F, _day(9))

    result = execute(
        make_plan([*units, gone], remote, store), remote, store, jobs=3, today=LONG_AGO
    )

    assert result.unverified == 2
    assert result.recorded_absent == 1
    assert result.downloaded == 6


class _GatedRemote(FakeRemote):
    """The first key's GET waits until another key's GET has returned, so that a second file is
    certain to complete while the first one fails."""

    def __init__(self, objects: dict[str, bytes], first: str) -> None:
        super().__init__(objects)
        self.first = first
        self.other_done = threading.Event()

    def get(self, key: str, max_bytes: int | None = None) -> bytes:
        if key == self.first:
            assert self.other_done.wait(timeout=30), "no other download ever finished"

            return super().get(key, max_bytes)
        try:
            return super().get(key, max_bytes)
        finally:
            self.other_done.set()


def test_one_failing_key_in_parallel_leaves_the_store_consistent(store: Store) -> None:
    units, plain = _world(12)
    remote = _GatedRemote(plain.objects, first=units[0].key)
    remote.fail_on = {units[0].key}
    plan = make_plan(units, remote, store)

    with pytest.raises(RemoteError, match="injected failure"):
        execute(plan, remote, store, jobs=2)

    held = store.held()
    assert units[0].key not in held
    assert store.state(units[0].key) is None
    assert units[1].key in held  # one that completed before the failure is kept, whole
    assert len(held) < len(units)
    _assert_store_is_true(store, remote)

    remote.fail_on = set()
    remote.other_done.set()
    again = make_plan(units, remote, store)
    assert again.have == [u for u in units if u.key in held]
    assert execute(again, remote, store, jobs=2).downloaded == len(units) - len(held)
    assert store.held() == sorted(u.key for u in units)
    _assert_store_is_true(store, remote)


def test_a_bad_etag_in_parallel_is_never_stored(store: Store) -> None:
    units, remote = _world(8)
    plan = make_plan(units, remote, store)
    remote.lie_about_bytes = True

    with pytest.raises(RemoteError, match="does not match"):
        execute(plan, remote, store, jobs=4)

    assert store.index == {}
    assert [p for p in store.root.rglob("*") if p.is_file() and p.name != ".gitignore"] == []


class _SpyPool(ThreadPoolExecutor):
    created: ClassVar[list[int | None]] = []

    def __init__(self, max_workers: int | None = None, *args: Any, **kwargs: Any) -> None:
        _SpyPool.created.append(max_workers)
        super().__init__(max_workers, *args, **kwargs)


@pytest.mark.parametrize(
    ("jobs", "workers"),
    [(2, 2), (7, 7), (MAX_JOBS, MAX_JOBS), (MAX_JOBS + 1, MAX_JOBS), (10_000, MAX_JOBS)],
)
def test_jobs_above_one_are_clamped_to_max_jobs(
    store: Store, monkeypatch: pytest.MonkeyPatch, jobs: int, workers: int
) -> None:
    monkeypatch.setattr(fetch_mod, "ThreadPoolExecutor", _SpyPool)
    _SpyPool.created = []
    units, remote = _world(3)

    execute(make_plan(units, remote, store), remote, store, jobs=jobs)

    assert _SpyPool.created == [workers]


@pytest.mark.parametrize("jobs", [1, 0, -1, -100])
def test_jobs_below_one_mean_serial(
    store: Store, monkeypatch: pytest.MonkeyPatch, jobs: int
) -> None:
    monkeypatch.setattr(fetch_mod, "ThreadPoolExecutor", _SpyPool)
    _SpyPool.created = []
    units, remote = _world(3)

    result = execute(make_plan(units, remote, store), remote, store, jobs=jobs)

    assert _SpyPool.created == []
    assert result.downloaded == 3
    assert remote.requested == [u.key for u in units]  # in plan order


@pytest.mark.parametrize("n", [0, 1])
def test_a_plan_of_at_most_one_file_needs_no_pool(
    store: Store, monkeypatch: pytest.MonkeyPatch, n: int
) -> None:
    monkeypatch.setattr(fetch_mod, "ThreadPoolExecutor", _SpyPool)
    _SpyPool.created = []
    units, remote = _world(n)

    result = execute(make_plan(units, remote, store), remote, store, jobs=8)

    assert _SpyPool.created == []
    assert result.downloaded == n


# ---- a year without a year-level daily file is planned from its month files -------------


def _months_of(year: int, *ms: int, side: str = "BID") -> list[Unit]:
    return [day_unit_month(F, side, year, m) for m in ms]


def _instead(first: dt.date, last: dt.date) -> functools.partial[list[Unit]]:
    return functools.partial(month_files, start=first, end=last)


def test_a_year_without_a_year_file_is_planned_from_its_month_files(store: Store) -> None:
    """As in the bucket: an instrument that stopped during 2017 has the month files of that
    year and no year file."""
    year = day_unit_year(F, "BID", 2017)
    jan, feb, mar = _months_of(2017, 1, 2, 3)
    remote = FakeRemote({jan.key: _data(1), feb.key: _data(2)})

    plan = make_plan(
        [year], remote, store, instead=_instead(dt.date(2017, 1, 1), dt.date(2017, 3, 31))
    )

    assert plan.replaced == [year]
    assert plan.units == [year, jan, feb, mar]
    assert [u for u, _, _ in plan.fetch] == [jan, feb]
    assert plan.missing == [year, mar]
    # the year file, the folder (nothing was found, so: does the instrument exist?), 3 months
    assert (plan.list_requests, remote.lists, remote.dir_lists) == (5, 4, 1)


def test_the_month_files_are_fetched_and_the_year_file_is_recorded_absent(store: Store) -> None:
    year = day_unit_year(F, "BID", 2017)
    jan, feb, mar = _months_of(2017, 1, 2, 3)
    remote = FakeRemote({jan.key: _data(1), feb.key: _data(2)})
    instead = _instead(dt.date(2017, 1, 1), dt.date(2017, 3, 31))

    result = execute(make_plan([year], remote, store, instead=instead), remote, store)

    assert (result.downloaded, result.recorded_absent, result.not_yet_published) == (2, 2, 0)
    assert store.state(year.key) == store.state(mar.key) == "absent"
    assert store.state(jan.key) == store.state(feb.key) == "have"

    again = make_plan([year], remote, store, instead=instead)

    # the year file is known to be absent: its months answer from the store, nothing is asked
    assert again.replaced == again.known_absent[:1] == [year]
    assert again.have == [jan, feb]
    assert again.known_absent == [year, mar]
    assert (again.fetch, again.missing, again.list_requests) == ([], [], 0)
    assert remote.lists == 4


def test_a_year_file_that_is_there_needs_no_month_files(store: Store) -> None:
    year = day_unit_year(F, "BID", 2017)
    (jan,) = _months_of(2017, 1)
    remote = FakeRemote({year.key: _data(0), jan.key: _data(1)})

    plan = make_plan(
        [year], remote, store, instead=_instead(dt.date(2017, 1, 1), dt.date(2017, 12, 31))
    )

    assert plan.replaced == []
    assert plan.units == [year]
    assert [u for u, _, _ in plan.fetch] == [year]
    assert plan.list_requests == remote.lists == 1


def test_a_known_absent_year_file_sends_a_new_range_to_its_month_files(store: Store) -> None:
    """The year was recorded absent by an earlier, narrower run: a later month is still found."""
    year = day_unit_year(F, "BID", 2017)
    (june,) = _months_of(2017, 6)
    store.store_absent(year.key)
    remote = FakeRemote({june.key: _data(6)})

    plan = make_plan(
        [year], remote, store, instead=_instead(dt.date(2017, 6, 1), dt.date(2017, 6, 30))
    )

    assert plan.replaced == [year]
    assert [u for u, _, _ in plan.fetch] == [june]
    # June's listing, and one that asks whether the instrument has a 2017 at all
    assert (plan.list_requests, remote.lists, remote.dir_lists) == (2, 1, 1)


def test_both_sides_of_a_month_share_one_listing(store: Store) -> None:
    years = [day_unit_year(F, s, 2017) for s in ("ASK", "BID")]
    months_ = _months_of(2017, 1, 2, side="ASK") + _months_of(2017, 1, 2, side="BID")
    remote = FakeRemote({u.key: _data(i) for i, u in enumerate(months_)})

    plan = make_plan(
        years, remote, store, instead=_instead(dt.date(2017, 1, 1), dt.date(2017, 2, 28))
    )

    assert plan.replaced == years
    assert [u for u, _, _ in plan.fetch] == months_
    assert remote.lists == 2 + 2  # two year files, two months
    assert (plan.list_requests, remote.dir_lists) == (5, 1)  # and the folder, asked once


def test_nothing_at_all_for_a_year_still_asks_whether_the_instrument_exists(store: Store) -> None:
    year = day_unit_year("NOSUCH", "BID", 2017)
    instead = _instead(dt.date(2017, 1, 1), dt.date(2017, 2, 28))

    with pytest.raises(FetchError, match="no instrument folder NOSUCH"):
        make_plan([year], FakeRemote({}), store, instead=instead)


def test_the_listing_limit_counts_the_month_files_a_year_may_need(store: Store) -> None:
    """Refused before the first request: the limit has to hold for the worst case, a bucket
    with none of the year files."""
    years = [day_unit_year(F, "BID", y) for y in (2016, 2017)]
    remote = FakeRemote({})
    instead = _instead(dt.date(2016, 1, 1), dt.date(2017, 12, 31))

    with pytest.raises(CapExceeded, match=r"needs up to 27 listing requests .* limit of 26"):
        make_plan(years, remote, store, max_listings=26, instead=instead)
    assert (remote.lists, remote.dir_lists) == (0, 0)

    # 2 year files, 24 months and the listing of the instrument's years fit a limit of 27.
    # The first year file is not there, so the years are asked for at once: a misspelled
    # name costs 2 requests, not 27
    with pytest.raises(FetchError, match="no instrument folder"):
        make_plan(years, remote, store, max_listings=27, instead=instead)
    assert (remote.lists, remote.dir_lists) == (1, 1)


def test_the_listing_of_the_years_counts_against_the_limit(store: Store) -> None:
    """`--max-listings 1` let a run make two listing requests: the one that asks which years
    an instrument has is a request like the others, and was not counted."""
    day = [tick_unit(F, dt.date(2024, 3, 8))]
    remote = FakeRemote({})

    with pytest.raises(CapExceeded, match=r"this needs up to 2 listing requests \(one for each"):
        make_plan(day, remote, store, max_listings=1)
    assert (remote.lists, remote.dir_lists) == (0, 0)

    with pytest.raises(FetchError, match="no instrument folder"):
        make_plan(day, remote, store, max_listings=2)
    assert (remote.lists, remote.dir_lists) == (1, 1)


def test_a_misspelled_instrument_is_told_after_the_first_listing(store: Store) -> None:
    """23 years of daily candles of a name the bucket does not have: 46 year files were
    listed, then 276 months for each side, and only then was the folder asked for."""
    years = [day_unit_year("EURSUD", s, y) for s in ("ASK", "BID") for y in range(2003, 2026)]
    remote = FakeRemote({})
    announced: list[int] = []

    with pytest.raises(FetchError, match="no instrument folder EURSUD"):
        make_plan(
            years,
            remote,
            store,
            instead=_instead(dt.date(2003, 1, 1), dt.date(2025, 12, 31)),
            listing=announced.append,
        )

    assert (remote.lists, remote.dir_lists) == (1, 1)
    assert announced == [46]


def test_a_misspelled_instrument_costs_two_requests_for_ticks_too(store: Store) -> None:
    """The early check covered daily candles only: two years of ticks of a misspelled name
    were still 24 listings before the folder was asked for."""
    days_ = [tick_unit("EURSUD", dt.date(2023, 1, 2) + dt.timedelta(days=n)) for n in range(700)]
    remote = FakeRemote({})

    with pytest.raises(FetchError, match="no instrument folder EURSUD"):
        make_plan(days_, remote, store)

    assert (remote.lists, remote.dir_lists) == (1, 1)


def test_years_before_an_instrument_started_are_not_listed_month_by_month(store: Store) -> None:
    """Daily candles asked from 2003 of an instrument that starts in 2024: every earlier year
    was planned as twelve months (252 more listings, 504 more lines recorded absent)."""
    years = [day_unit_year(F, "BID", y) for y in range(2003, 2026)]
    have = [y for y in years if y.key.split("/")[1] in ("2024", "2025")]
    remote = FakeRemote({u.key: _data(i) for i, u in enumerate(have)})
    announced: list[int] = []

    plan = make_plan(
        years,
        remote,
        store,
        instead=_instead(dt.date(2003, 1, 1), dt.date(2025, 12, 31)),
        listing=announced.append,
    )

    assert [u for u, _, _ in plan.fetch] == have
    lacking = [y for y in years if y not in have]
    assert plan.replaced == []  # nothing is "used instead" for a year that has nothing
    # their months are not in the bucket either, and a later run finds that in the store:
    # 21 year files and 252 month files, none of the months asked about
    assert len(plan.missing) == 21 + 21 * 12
    assert plan.missing[:21] == lacking
    # the year file of 2003, the question which years there are, and the two that exist
    assert (plan.list_requests, remote.lists, remote.dir_lists) == (4, 3, 1)
    assert announced == [23]  # and no second round of listings is announced


def test_what_a_year_without_a_folder_lacks_is_not_asked_about_twice(store: Store) -> None:
    """The months of such a year are recorded as absent like any file a listing lacked: the
    next run asks nothing, and `gaps` does not call them "not held"."""
    years = [day_unit_year(F, "BID", y) for y in (2022, 2023, 2024)]
    remote = FakeRemote({years[2].key: _data(1)})
    instead = _instead(dt.date(2022, 1, 1), dt.date(2024, 12, 31))
    first = make_plan(years, remote, store, instead=instead)
    for u, _, _ in first.fetch:
        store.store(u.key, _data(1), _md5(_data(1)))
    for u in first.missing:
        store.store_absent(u.key)
    remote = FakeRemote(remote.objects)

    again = make_plan(years, remote, store, instead=instead)

    assert (again.fetch, again.missing) == ([], [])
    assert len(again.known_absent) == 2 + 24
    assert (again.list_requests, remote.lists, remote.dir_lists) == (0, 0, 0)


def test_ticks_before_an_instrument_started_skip_the_years_it_lacks(store: Store) -> None:
    days_ = [tick_unit(F, dt.date(2022, 11, 1) + dt.timedelta(days=n)) for n in range(460)]
    held_from = dt.date(2024, 1, 1)
    remote = FakeRemote({u.key: _data(1) for u in days_ if u.start.date() >= held_from})

    plan = make_plan(days_, remote, store)

    assert len(plan.fetch) == sum(u.start.date() >= held_from for u in days_)
    # November 2022 (empty), the years, then only the two months of 2024 in the range
    assert (plan.list_requests, remote.lists, remote.dir_lists) == (4, 3, 1)


def test_a_weekend_in_a_month_with_files_asks_nothing_more(store: Store) -> None:
    """The folder was asked for whenever nothing WANTED was found: a second billed listing
    for every weekend, though the month's listing had just shown that the folder exists."""
    sat, sun = tick_unit(F, dt.date(2024, 3, 9)), tick_unit(F, dt.date(2024, 3, 10))
    remote = FakeRemote({tick_unit(F, dt.date(2024, 3, 8)).key: _data(1)})

    plan = make_plan([sat, sun], remote, store)

    assert plan.missing == [sat, sun]
    assert (plan.list_requests, remote.lists, remote.dir_lists) == (1, 1, 0)


def test_the_month_listings_are_announced_too(store: Store) -> None:
    year = day_unit_year(F, "BID", 2017)
    jan = day_unit_month(F, "BID", 2017, 1)
    remote = FakeRemote({jan.key: _data(1)})
    announced: list[int] = []

    make_plan(
        [year],
        remote,
        store,
        instead=_instead(dt.date(2017, 1, 1), dt.date(2017, 3, 31)),
        listing=announced.append,
    )

    assert announced == [1, 3]


def test_a_year_the_instrument_has_no_folder_for_is_one_absent_file(store: Store) -> None:
    """Nothing in the year file's listing: one listing asks which years there are, and a
    year that is not among them has no month files to ask about."""
    year = day_unit_year(F, "BID", 2017)
    other = tick_unit(F, dt.date(2020, 1, 6))
    remote = FakeRemote({other.key: _data(1)})  # the folder exists; it has no 2017

    plan = make_plan(
        [year], remote, store, instead=_instead(dt.date(2017, 1, 1), dt.date(2017, 2, 28))
    )

    jan, feb = _months_of(2017, 1, 2)
    assert (plan.fetch, plan.replaced, plan.missing) == ([], [], [year, jan, feb])
    assert (plan.list_requests, remote.lists, remote.dir_lists) == (2, 1, 1)


def test_a_year_folder_without_its_year_file_is_asked_about_once(store: Store) -> None:
    """The year has a folder and nothing the range wants: its months are listed, and the
    question which years there are is asked once, before them."""
    year = day_unit_year(F, "BID", 2017)
    other = tick_unit(F, dt.date(2017, 9, 4))
    remote = FakeRemote({other.key: _data(1)})

    plan = make_plan(
        [year], remote, store, instead=_instead(dt.date(2017, 1, 1), dt.date(2017, 2, 28))
    )

    assert (plan.fetch, plan.replaced) == ([], [])
    assert (plan.list_requests, remote.lists, remote.dir_lists) == (4, 3, 1)


def test_the_listing_limit_does_not_count_month_files_the_store_answers_for(store: Store) -> None:
    year = day_unit_year(F, "BID", 2017)
    jan, feb, mar = _months_of(2017, 1, 2, 3)
    store.store_absent(year.key)
    store.store(jan.key, _data(1), _md5(_data(1)))
    store.store_absent(feb.key)
    remote = FakeRemote({mar.key: _data(3)})
    instead = _instead(dt.date(2017, 1, 1), dt.date(2017, 3, 31))

    plan = make_plan([year], remote, store, max_listings=2, instead=instead)

    assert [u for u, _, _ in plan.fetch] == [mar]
    # March's listing, and the one that asks which years there are
    assert (plan.list_requests, remote.lists, remote.dir_lists) == (2, 1, 1)

    # asked again with --refetch-absent: the year file, February and March are asked about
    with pytest.raises(CapExceeded, match="needs up to 4 listing requests"):
        make_plan([year], remote, store, refetch_absent=True, max_listings=3, instead=instead)


def test_a_plan_says_the_most_listings_it_can_need(store: Store) -> None:
    us = [tick_unit(F, _day(0)), tick_unit(F, _day(40))]

    with pytest.raises(CapExceeded, match=r"this needs up to 3 listing requests"):
        make_plan(us, FakeRemote({}), store, max_listings=2)


# ---- Ctrl-C while files download in parallel --------------------------------------------

_REAL_SLEEP = time.sleep


class _Gated(FakeRemote):
    """A bucket whose downloads wait until the test lets them go, and that can stand for a
    Ctrl-C: the interrupt is raised in the caller's thread, where a real one arrives."""

    def __init__(self, objects: dict[str, bytes]) -> None:
        super().__init__(objects)
        self.started = threading.Semaphore(0)
        self.go = threading.Event()

    def get(self, key: str, max_bytes: int | None = None) -> bytes:
        self.started.release()
        assert self.go.wait(30), "the test never let the downloads go"

        return super().get(key, max_bytes)


def _let_them_finish(remote: _Gated, store: Store, n: int) -> None:
    """Let the downloads still in flight go, and wait for them: their threads must be done
    before the test's folder goes away."""
    remote.go.set()
    for _ in range(200):
        if len(store.held()) >= n:
            break
        _REAL_SLEEP(0.05)


def _interrupt_once_two_are_in_flight(remote: _Gated, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the wait for the downloads raise KeyboardInterrupt once two have started."""

    def next_ended(ended: Any) -> Any:
        for _ in range(2):
            assert remote.started.acquire(timeout=30)
        raise KeyboardInterrupt

    monkeypatch.setattr(fetch_mod, "_next", next_ended)


def test_ctrl_c_finishes_the_downloads_in_flight_and_drops_the_rest(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    units, _ = _world(6)
    remote = _Gated({u.key: _data(i) for i, u in enumerate(units)})
    _interrupt_once_two_are_in_flight(remote, monkeypatch)
    told: list[tuple[int, type]] = []

    def finishing(n: int, cause: BaseException) -> None:
        told.append((n, type(cause)))
        remote.go.set()  # the user has been told: now the two in flight may finish

    with pytest.raises(KeyboardInterrupt) as e:
        execute(make_plan(units, remote, store), remote, store, jobs=2, finishing=finishing)

    assert not isinstance(e.value, Abandoned)
    assert told == [(2, KeyboardInterrupt)]
    assert remote.gets == 2  # the four that had not started were dropped
    assert len(store.held()) == 2  # and the two in flight were stored before the lock is left


def test_ctrl_c_without_a_listener_still_finishes_the_downloads_in_flight(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    units, _ = _world(3)
    remote = _Gated({u.key: _data(i) for i, u in enumerate(units)})
    _interrupt_once_two_are_in_flight(remote, monkeypatch)
    remote.go.set()

    with pytest.raises(KeyboardInterrupt):
        execute(make_plan(units, remote, store), remote, store, jobs=2)

    assert len(store.held()) >= 2


def test_a_second_ctrl_c_while_waiting_for_them_is_abandoned(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second interrupt arrives where the first one waits for the downloads in flight.
    Their threads are still running: the caller must know."""
    units, _ = _world(4)
    remote = _Gated({u.key: _data(i) for i, u in enumerate(units)})
    _interrupt_once_two_are_in_flight(remote, monkeypatch)
    real_sleep = time.sleep

    def sleep(seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(time, "sleep", sleep)
    try:
        with pytest.raises(Abandoned) as e:
            execute(make_plan(units, remote, store), remote, store, jobs=2)
        assert e.value.failure is None  # an interrupt started the wait, not a failed download
        assert e.value.dropped == 2
        assert store.held() == []  # nothing had arrived yet: the two are still in flight
    finally:
        monkeypatch.setattr(time, "sleep", real_sleep)
        _let_them_finish(remote, store, 2)


class _OneFails(_Gated):
    """The first file fails once the two others are in flight; those wait to be let go."""

    bad = ""

    def get(self, key: str, max_bytes: int | None = None) -> bytes:
        if key == self.bad:
            for _ in range(2):
                assert self.started.acquire(timeout=30)
            raise RemoteError(f"injected failure for {key}")

        return super().get(key, max_bytes)


def _one_fails_while_two_are_in_flight() -> tuple[list[Unit], _OneFails]:
    units, _ = _world(3)
    remote = _OneFails({u.key: _data(i) for i, u in enumerate(units)})
    remote.bad = units[0].key

    return units, remote


def test_a_failed_download_says_that_it_waits_for_the_ones_in_flight(store: Store) -> None:
    units, remote = _one_fails_while_two_are_in_flight()
    told: list[tuple[int, type]] = []

    def finishing(n: int, cause: BaseException) -> None:
        told.append((n, type(cause)))
        remote.go.set()

    lost: list[int] = []
    with pytest.raises(RemoteError, match="injected failure"):
        execute(
            make_plan(units, remote, store),
            remote,
            store,
            jobs=3,
            finishing=finishing,
            lost=lambda n, cause: lost.append(n),
        )

    assert told == [(2, RemoteError)]
    assert len(store.held()) == 2  # the two in flight were finished and kept
    assert lost == []  # and none of them is called lost


def test_ctrl_c_after_a_failed_download_still_carries_the_failure(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One Ctrl-C while the tool waits after a failure was reported as a second interrupt,
    and the failure itself was never shown."""
    units, remote = _one_fails_while_two_are_in_flight()
    real_sleep = time.sleep

    def sleep(seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(time, "sleep", sleep)
    try:
        with pytest.raises(Abandoned) as e:
            execute(make_plan(units, remote, store), remote, store, jobs=3)
        assert isinstance(e.value.failure, RemoteError)
        assert "injected failure" in str(e.value.failure)
    finally:
        monkeypatch.setattr(time, "sleep", real_sleep)
        _let_them_finish(remote, store, 2)


class _TrippingQueue(SimpleQueue):  # type: ignore[type-arg]
    """Its count raises a Ctrl-C once, when armed: an interrupt between two steps of the
    clean-up, where no test of a callback or of the sleep can put one."""

    armed: ClassVar[bool] = False

    def qsize(self) -> int:
        if _TrippingQueue.armed:
            _TrippingQueue.armed = False
            raise KeyboardInterrupt

        return super().qsize()


class _ShutdownTrips(ThreadPoolExecutor):
    """Its first shutdown is interrupted, as a Ctrl-C during the last join would."""

    tripped: ClassVar[bool] = False

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        if not _ShutdownTrips.tripped:
            _ShutdownTrips.tripped = True
            raise KeyboardInterrupt
        super().shutdown(wait, cancel_futures=cancel_futures)


@pytest.mark.parametrize("where", ["announcement", "count", "sleep", "shutdown"])
def test_a_second_ctrl_c_anywhere_in_the_clean_up_is_abandoned(
    store: Store, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """A second Ctrl-C a few milliseconds after the first lands in the clean-up, not in the
    wait. There it was not caught: the run went on downloading the rest of the plan in
    silence, or left the store's lock with downloads in flight, or hung."""
    units, _ = _world(6)
    remote = _Gated({u.key: _data(i) for i, u in enumerate(units)})
    _interrupt_once_two_are_in_flight(remote, monkeypatch)
    finishing = None
    if where == "announcement":

        def finishing(n: int, cause: BaseException) -> None:
            raise KeyboardInterrupt

    elif where == "count":
        monkeypatch.setattr(fetch_mod, "SimpleQueue", _TrippingQueue)
        _TrippingQueue.armed = True
    elif where == "sleep":

        def sleep(seconds: float) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr(time, "sleep", sleep)
    else:
        monkeypatch.setattr(fetch_mod, "ThreadPoolExecutor", _ShutdownTrips)
        _ShutdownTrips.tripped = False
        remote.go.set()  # the two in flight end, so the clean-up reaches the shutdown

    try:
        with pytest.raises(Abandoned) as e:
            execute(make_plan(units, remote, store), remote, store, jobs=2, finishing=finishing)
        assert e.value.failure is None
    finally:
        monkeypatch.setattr(time, "sleep", _REAL_SLEEP)
        _TrippingQueue.armed = False
        _let_them_finish(remote, store, 2)
    _REAL_SLEEP(0.1)
    assert remote.gets == 2  # nothing new was started: only the two in flight ever asked


def test_an_announcement_that_fails_still_waits_for_the_downloads_in_flight(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Standard error gone (`2>&1 | tee`, and Ctrl-C ends tee too): the line cannot be
    printed. The downloads in flight are still finished before the store's lock is left."""
    units, _ = _world(6)
    remote = _Gated({u.key: _data(i) for i, u in enumerate(units)})
    _interrupt_once_two_are_in_flight(remote, monkeypatch)

    def finishing(n: int, cause: BaseException) -> None:
        remote.go.set()
        raise BrokenPipeError("nobody reads standard error")

    with pytest.raises(BrokenPipeError):
        execute(make_plan(units, remote, store), remote, store, jobs=2, finishing=finishing)

    assert len(store.held()) == 2
    assert remote.gets == 2


def test_downloads_that_fail_while_the_run_is_ending_are_counted(store: Store) -> None:
    """They were announced as "finishing ..., to keep them" and then failed in silence."""
    units, remote = _one_fails_while_two_are_in_flight()
    remote.fail_on = {units[1].key}
    told: list[int] = []

    def finishing(n: int, cause: BaseException) -> None:
        remote.go.set()

    def lost(n: int, cause: BaseException) -> None:
        assert isinstance(cause, RemoteError)  # what stopped the run, not what was lost
        told.append(n)

    with pytest.raises(RemoteError, match=f"injected failure for {units[0].key}"):
        execute(
            make_plan(units, remote, store),
            remote,
            store,
            jobs=3,
            finishing=finishing,
            lost=lost,
        )

    assert told == [1]
    assert store.held() == [units[2].key]


# ---- Ctrl-C taken as a signal while files download in parallel ----------------------------
#
# The tests above raise the interrupt as Python does when the tool has no handler of its
# own (a caller without ``abandon``, or one that is not in the main thread). These send the
# process a real signal, as a terminal does.

_ctrl_c_is_pythons = pytest.mark.usefixtures("ctrl_c_is_pythons")


def test_the_wait_looks_up_sooner_where_it_cannot_see_ctrl_c() -> None:
    """Windows before Python 3.14: the handler runs only when the wait comes back. With half
    a second between looks, a second key press within some 0.7 s of the first was taken for
    the same press and ignored."""
    assert fetch_mod._poll_for("nt", (3, 11)) == fetch_mod._poll_for("nt", (3, 13)) == 0.1
    assert fetch_mod._poll_for("nt", (3, 14)) == 0.5
    assert fetch_mod._poll_for("posix", (3, 11)) == 0.5
    assert fetch_mod._poll_for("nt", (3, 13)) < fetch_mod._SAME_PRESS


def test_the_wait_in_use_is_the_one_chosen_for_the_system_that_runs() -> None:
    """Where the choice counts it can only be seen on Windows itself: there this fails if
    the wait is not the short one, or is chosen by another name of the system."""
    short = os.name == "nt" and sys.version_info < (3, 14)

    in_use = fetch_mod._POLL

    assert in_use == fetch_mod._poll_for(os.name, sys.version_info[:2])
    assert in_use == (0.1 if short else 0.5)


@pytest.mark.filterwarnings("ignore:.*found in sys.modules after import:RuntimeWarning")
def test_started_on_windows_before_python_3_14_the_wait_in_use_is_the_short_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The module's own start, run once more as it runs there: the choice is made at that
    moment, once, by the name Python has for the system. (Running a module that is loaded
    already is what the warning is about, and what is meant here: the loaded one stays.)"""
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(sys, "version_info", (3, 13, 0, "final", 0))

    as_there = runpy.run_module("fx_tick_fetch.fetch")

    assert as_there["_POLL"] == 0.1


def test_the_wait_for_a_download_is_as_long_as_was_chosen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Asked of the queue itself, so that no clock is in the test."""
    asked: list[float | None] = []

    class Ended(SimpleQueue[Any]):
        def get(self, block: bool = True, timeout: float | None = None) -> Any:
            asked.append(timeout)
            raise Empty

    monkeypatch.setattr(fetch_mod, "_POLL", 0.01)

    assert fetch_mod._next(Ended()) is None
    assert asked == [0.01]


class _Left(BaseException):
    """Stands for the end of the process: what ``abandon`` does in the tool."""


def _never(failure: Exception | None, dropped: int) -> NoReturn:
    raise AssertionError("the run was given up")


def _signal_once_two_are_in_flight(remote: _Gated, monkeypatch: pytest.MonkeyPatch) -> None:
    """Send the process one interrupt signal once two downloads have started."""
    wait = fetch_mod._next
    sent: list[bool] = []

    def next_ended(ended: Any) -> Any:
        if not sent:
            for _ in range(2):
                assert remote.started.acquire(timeout=30)
            sent.append(True)
            signal.raise_signal(signal.SIGINT)

        return wait(ended)

    monkeypatch.setattr(fetch_mod, "_next", next_ended)


@_ctrl_c_is_pythons
def test_a_ctrl_c_signal_finishes_the_downloads_in_flight_and_drops_the_rest(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    units, _ = _world(6)
    remote = _Gated({u.key: _data(i) for i, u in enumerate(units)})
    _signal_once_two_are_in_flight(remote, monkeypatch)
    told: list[tuple[int, bool]] = []

    def finishing(n: int, cause: BaseException) -> None:
        told.append((n, isinstance(cause, KeyboardInterrupt)))
        remote.go.set()

    with pytest.raises(KeyboardInterrupt):
        execute(
            make_plan(units, remote, store),
            remote,
            store,
            jobs=2,
            finishing=finishing,
            abandon=_never,
        )

    assert told == [(2, True)]
    assert remote.gets == 2
    assert len(store.held()) == 2
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler  # and it is Python's again


@_ctrl_c_is_pythons
def test_one_key_press_that_arrives_as_two_signals_is_one_ctrl_c(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under `timeout --foreground` the terminal sends the signal to the tool and to the
    wrapper, which passes it on: every Ctrl-C arrived twice, some microseconds apart, and
    the first key press dropped the downloads in flight ("interrupted again")."""
    units, _ = _world(6)
    remote = _Gated({u.key: _data(i) for i, u in enumerate(units)})
    _signal_once_two_are_in_flight(remote, monkeypatch)

    def finishing(n: int, cause: BaseException) -> None:
        signal.raise_signal(signal.SIGINT)
        _REAL_SLEEP(0)  # the handler has run by now
        remote.go.set()

    with pytest.raises(KeyboardInterrupt):
        execute(
            make_plan(units, remote, store),
            remote,
            store,
            jobs=2,
            finishing=finishing,
            abandon=_never,
        )

    assert len(store.held()) == 2


@_ctrl_c_is_pythons
def test_a_second_ctrl_c_signal_gives_the_run_up_from_the_handler(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second interrupt was raised as an exception and carried to the caller, who ended
    the process: a third one, raised on that way, took its place. The lock was left with
    downloads in flight, and the process stayed until they had ended, in silence."""
    units, _ = _world(6)
    remote = _Gated({u.key: _data(i) for i, u in enumerate(units)})
    _signal_once_two_are_in_flight(remote, monkeypatch)
    monkeypatch.setattr(fetch_mod, "_SAME_PRESS", 0.0)  # every signal is a key press
    given_up: list[tuple[Exception | None, int]] = []

    def finishing(n: int, cause: BaseException) -> None:
        signal.raise_signal(signal.SIGINT)
        _REAL_SLEEP(0)

    def abandon(failure: Exception | None, dropped: int) -> NoReturn:
        given_up.append((failure, dropped))
        signal.raise_signal(signal.SIGINT)  # a third, at once: nothing may come of it
        _REAL_SLEEP(0)
        raise _Left

    try:
        with pytest.raises(_Left):
            execute(
                make_plan(units, remote, store),
                remote,
                store,
                jobs=2,
                finishing=finishing,
                abandon=abandon,
            )
        assert given_up == [(None, 2)]
        assert store.held() == []  # the two are still in flight: the caller ends the process
    finally:
        _let_them_finish(remote, store, 2)
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


@_ctrl_c_is_pythons
def test_a_ctrl_c_signal_after_a_failed_download_hands_the_failure_over(store: Store) -> None:
    """ "a download failed: finishing ... (Ctrl-C drops them)": that one Ctrl-C gives the run
    up, and whoever ends the process is given the failure nobody has seen yet."""
    units, remote = _one_fails_while_two_are_in_flight()
    given_up: list[tuple[Exception | None, int]] = []

    def finishing(n: int, cause: BaseException) -> None:
        signal.raise_signal(signal.SIGINT)
        _REAL_SLEEP(0)

    def abandon(failure: Exception | None, dropped: int) -> NoReturn:
        given_up.append((failure, dropped))
        raise _Left

    try:
        with pytest.raises(_Left):
            execute(
                make_plan(units, remote, store),
                remote,
                store,
                jobs=3,
                finishing=finishing,
                abandon=abandon,
            )
        assert [(type(f), n) for f, n in given_up] == [(RemoteError, 2)]
        assert "injected failure" in str(given_up[0][0])
    finally:
        _let_them_finish(remote, store, 2)


@_ctrl_c_is_pythons
def test_a_ctrl_c_signal_just_before_a_failure_does_not_hide_it(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The signal is taken, and the next thing the run reads is a failed download: the run
    ends with that failure, and what was in flight is finished as after any failure."""
    units, remote = _one_fails_while_two_are_in_flight()
    wait = fetch_mod._next
    sent: list[bool] = []

    def next_ended(ended: Any) -> Any:
        got = wait(ended)
        if got is not None and not sent:  # the failure has been taken from the queue
            sent.append(True)
            signal.raise_signal(signal.SIGINT)
            _REAL_SLEEP(0)

        return got

    monkeypatch.setattr(fetch_mod, "_next", next_ended)
    lost: list[int] = []

    def finishing(n: int, cause: BaseException) -> None:
        signal.raise_signal(signal.SIGINT)  # the same key press, passed on by a wrapper
        _REAL_SLEEP(0)
        remote.go.set()

    with pytest.raises(RemoteError, match="injected failure"):
        execute(
            make_plan(units, remote, store),
            remote,
            store,
            jobs=3,
            finishing=finishing,
            lost=lambda n, cause: lost.append(n),
            abandon=_never,
        )

    assert len(store.held()) == 2
    assert lost == []  # the signal's own mark in the queue is not a failed download


def _watch(abandon: Any = _never) -> tuple[fetch_mod._Watch, list[str]]:
    woken: list[str] = []

    return fetch_mod._Watch(abandon, lambda: woken.append("woken"), lambda: 3), woken


@_ctrl_c_is_pythons
def test_a_ctrl_c_as_the_last_download_ends_is_still_an_interrupt() -> None:
    """Nobody reads the wake-up any more: without this the run ended with exit 0, as if no
    key had been pressed."""
    watch, woken = _watch()

    with pytest.raises(KeyboardInterrupt), watch:
        signal.raise_signal(signal.SIGINT)
        _REAL_SLEEP(0)

    assert woken == ["woken"]
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


@_ctrl_c_is_pythons
def test_a_run_that_ends_without_a_ctrl_c_ends_as_it_did(store: Store) -> None:
    units, remote = _world(4)

    result = execute(make_plan(units, remote, store), remote, store, jobs=2, abandon=_never)

    assert result.downloaded == 4
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_signals_that_arrive_while_the_process_is_ending_do_nothing() -> None:
    given_up: list[int] = []

    def abandon(failure: Exception | None, dropped: int) -> NoReturn:
        given_up.append(dropped)
        raise _Left

    watch, _ = _watch(abandon)
    watch.stopped_by(RemoteError("K: injected failure"))

    with pytest.raises(_Left):
        watch._interrupted(signal.SIGINT, None)
    watch._interrupted(signal.SIGINT, None)
    watch._interrupted(signal.SIGINT, None)

    assert given_up == [3]


def test_a_ctrl_c_raised_by_python_counts_as_the_first_key_press(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An interrupt that reached the run as an exception (raised in a callback, say) and a
    signal a moment later are one key press; a signal after that moment is the second."""
    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    given_up: list[tuple[Exception | None, int]] = []

    def abandon(failure: Exception | None, dropped: int) -> NoReturn:
        given_up.append((failure, dropped))
        raise _Left

    watch, woken = _watch(abandon)
    watch.stopped_by(KeyboardInterrupt())

    clock[0] += fetch_mod._SAME_PRESS / 2
    watch._interrupted(signal.SIGINT, None)
    assert (woken, given_up) == ([], [])

    clock[0] += fetch_mod._SAME_PRESS
    with pytest.raises(_Left):
        watch._interrupted(signal.SIGINT, None)
    assert (woken, given_up) == ([], [(None, 3)])


@pytest.mark.parametrize("taken", ["as the first is read", "as the run is woken"])
def test_a_signal_taken_while_another_is_being_handled_is_the_same_key_press(
    monkeypatch: pytest.MonkeyPatch, taken: str
) -> None:
    """Python runs the handler again inside itself when the next signal is there, at any
    call the handler makes. The second run found the state half decided, and one key press
    under `timeout --foreground` gave the run up in 3 of 50 runs."""
    woken: list[str] = []
    clock = [100.0]
    nested: list[bool] = []

    def again() -> None:
        if not nested:
            nested.append(True)
            watch._interrupted(signal.SIGINT, None)

    def monotonic() -> float:
        now = clock[0]
        clock[0] += 0.00002
        if taken == "as the first is read":
            again()

        return now

    def wake() -> None:
        woken.append("woken")
        if taken == "as the run is woken":
            again()

    watch = fetch_mod._Watch(_never, wake, lambda: 3)
    monkeypatch.setattr(time, "monotonic", monotonic)

    watch._interrupted(signal.SIGINT, None)

    assert nested == [True]
    assert woken == ["woken"]


def test_ctrl_c_is_left_alone_where_the_tool_cannot_or_must_not_take_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a way to end the process; outside the main thread, where Python lets nobody
    set a handler; and when the program that called has set its own, or ignores the key."""
    before = signal.getsignal(signal.SIGINT)
    seen: list[object] = []

    with fetch_mod._Watch(None, lambda: None, lambda: 0):
        seen.append(signal.getsignal(signal.SIGINT))

    def in_a_thread() -> None:
        with _watch()[0]:
            seen.append(signal.getsignal(signal.SIGINT))

    thread = threading.Thread(target=in_a_thread)
    thread.start()
    thread.join()

    monkeypatch.setattr(signal, "getsignal", lambda signum: signal.SIG_IGN)
    with _watch()[0] as watch:
        assert watch.before is None
    monkeypatch.undo()

    assert seen == [before, before]
    assert signal.getsignal(signal.SIGINT) is before


class _HeldAfterItsFailure(SimpleQueue):  # type: ignore[type-arg]
    """A download that has handed its failure over gets no further until the test lets it:
    the run reads the failure while that download has done nothing else yet."""

    go: ClassVar[threading.Event]

    def put(self, item: Any, block: bool = True, timeout: float | None = None) -> None:
        super().put(item)
        if isinstance(item, tuple) and isinstance(item[1], BaseException):
            assert self.go.wait(30), "the test never let the download go"


class _FailsOnceTheOtherIsIn(FakeRemote):
    """One file fails, and only when the run has taken the other one in: nothing else is in
    flight then, whatever the threads' timing."""

    def __init__(self, objects: dict[str, bytes], bad: str) -> None:
        super().__init__(objects)
        self.bad = bad
        self.other_is_in = threading.Event()

    def get(self, key: str, max_bytes: int | None = None) -> bytes:
        if key == self.bad:
            assert self.other_is_in.wait(30), "the other download was never taken in"
            raise RemoteError(f"injected failure for {key}")

        return super().get(key, max_bytes)


def test_the_download_that_failed_is_not_counted_as_in_flight(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its failure could be read before it had marked itself over: the last file of a run
    failed, and the tool said "finishing the 1 download in flight, to keep it"."""
    units, _ = _world(2)
    remote = _FailsOnceTheOtherIsIn({u.key: _data(i) for i, u in enumerate(units)}, units[0].key)
    _HeldAfterItsFailure.go = threading.Event()
    monkeypatch.setattr(fetch_mod, "SimpleQueue", _HeldAfterItsFailure)
    told: list[int] = []

    def finishing(n: int, cause: BaseException) -> None:
        told.append(n)
        _HeldAfterItsFailure.go.set()

    with pytest.raises(RemoteError, match="injected failure"):
        execute(
            make_plan(units, remote, store),
            remote,
            store,
            jobs=2,
            progress=lambda files, of, nbytes: remote.other_is_in.set(),
            finishing=finishing,
        )

    assert told == [0]
    assert store.held() == [units[1].key]


class _HoldsOneBack(ThreadPoolExecutor):
    """The second download handed to it starts only when the pool is shut down: one that
    was being handed over at the moment the run stopped."""

    held_back: ClassVar[list[tuple[Any, tuple[Any, ...]]]] = []
    seen: ClassVar[int] = 0

    def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Any:
        _HoldsOneBack.seen += 1
        if _HoldsOneBack.seen == 2:
            _HoldsOneBack.held_back.append((fn, args))

            return None

        return super().submit(fn, *args, **kwargs)

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        for fn, args in _HoldsOneBack.held_back:
            super().submit(fn, *args)
        _HoldsOneBack.held_back.clear()
        super().shutdown(wait, cancel_futures=cancel_futures)


def test_a_download_handed_over_as_the_run_stops_asks_for_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    units, remote = _world(4)
    remote.fail_on = {units[0].key}
    monkeypatch.setattr(fetch_mod, "ThreadPoolExecutor", _HoldsOneBack)
    _HoldsOneBack.seen = 0
    told: list[int] = []

    with pytest.raises(RemoteError, match="injected failure"):
        execute(
            make_plan(units, remote, store),
            remote,
            store,
            jobs=2,
            finishing=lambda n, cause: told.append(n),
        )

    assert remote.requested == [units[0].key]  # the one held back never asked the bucket
    assert told == [0]
    assert store.held() == []


def test_the_wait_looks_up_while_no_download_has_ended(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It comes back empty-handed, so that a Ctrl-C is seen on every system, and waits on."""
    units, remote = _world(3)
    monkeypatch.setattr(fetch_mod, "_POLL", 0.01)
    real_next = fetch_mod._next
    empty_handed: list[bool] = []

    def next_ended(ended: Any) -> Any:
        if not empty_handed:
            got = real_next(SimpleQueue())  # nothing can have ended in a queue of its own
            empty_handed.append(got is None)

            return got

        return real_next(ended)

    monkeypatch.setattr(fetch_mod, "_next", next_ended)

    result = execute(make_plan(units, remote, store), remote, store, jobs=2)

    assert empty_handed == [True]
    assert result.downloaded == 3


def test_many_files_in_parallel_all_arrive(store: Store) -> None:
    units, remote = _world(31)
    seen: list[int] = []

    result = execute(
        make_plan(units, remote, store),
        remote,
        store,
        jobs=8,
        progress=lambda n, total, nbytes: seen.append(n),
    )

    assert result.downloaded == 31
    assert seen == list(range(1, 32))
    assert len(store.held()) == 31
    assert remote.gets == 31
    assert sorted(remote.requested) == sorted(u.key for u in units)


@pytest.mark.parametrize("n", [4, 5, 12])
def test_a_serial_run_asks_for_each_file_once(store: Store, n: int) -> None:
    """No test with one download at a time and more than three files counted the requests:
    a run that fetched every file of such a plan twice would have passed, and been paid for."""
    units, remote = _world(n)

    result = execute(make_plan(units, remote, store), remote, store, jobs=1)

    assert result.downloaded == n
    assert remote.gets == n
    assert remote.requested == [u.key for u in units]


@pytest.mark.parametrize(("n", "jobs"), [(41, 4), (64, MAX_JOBS), (150, 8)])
def test_a_parallel_run_of_more_files_than_any_other_test_asks_for_each_once(
    store: Store, n: int, jobs: int
) -> None:
    units, remote = _world(n)

    result = execute(make_plan(units, remote, store), remote, store, jobs=jobs)

    assert result.downloaded == n
    assert remote.gets == n
    assert sorted(remote.requested) == sorted(u.key for u in units)


# ---- a listed size that is no size ---------------------------------------------------------


class _ListsWhatItIsTold(FakeRemote):
    """A bucket whose listing gives one key the size it is told to, whatever that is."""

    def __init__(self, units: list[Unit], key: str, size: Any) -> None:
        super().__init__({u.key: _data(i) for i, u in enumerate(units)})
        self.key = key
        self.size = size

    def list_prefix(self, prefix: str) -> dict[str, tuple[int, str]]:
        listed = super().list_prefix(prefix)

        return {k: ((self.size if k == self.key else n), e) for k, (n, e) in listed.items()}


@pytest.mark.parametrize(
    "size",
    [-1, -72, -(2**63), 1.5, 72.0, "72", None, True, False],
    ids=[
        "minus-one",
        "minus-a-file",
        "minus-a-lot",
        "fraction",
        "float",
        "text",
        "none",
        "true",
        "false",
    ],
)
def test_a_listed_size_that_no_file_has_is_refused_before_the_plan(store: Store, size: Any) -> None:
    """The sizes of a listing are added up and held against the cap. One key listed at minus
    the size of the file beside it made the total zero: the run started under `--max-mb 0`
    and the file was downloaded. Any size but a whole number from 0 up is no answer of S3's."""
    units, _ = _world(2)
    remote = _ListsWhatItIsTold(units, units[1].key, size)

    with pytest.raises(RemoteError) as raised:
        make_plan(units, remote, store)

    given = f"{size:,}" if type(size) is int else repr(size)
    assert str(raised.value) == (
        f"LIST {F}/2020/00/: the listing gives {units[1].key} the size {given}, which no file "
        "has: that is not an answer of S3's, and nothing was downloaded"
    )
    assert type(raised.value) is RemoteError
    assert remote.gets == 0
    assert store.held() == []


def test_a_listed_size_no_file_has_is_refused_also_for_a_key_nobody_asked_for(
    store: Store,
) -> None:
    units, _ = _world(3)
    remote = _ListsWhatItIsTold(units, units[2].key, -2_097_152)

    with pytest.raises(RemoteError, match="the size -2,097,152, which no file has"):
        make_plan(units[:2], remote, store)


@pytest.mark.parametrize("size", [0, 1, 2**63], ids=["zero", "one", "huge"])
def test_a_whole_number_from_zero_up_is_a_size(store: Store, size: int) -> None:
    units, _ = _world(2)
    remote = _ListsWhatItIsTold(units, units[1].key, size)

    plan = make_plan(units, remote, store)

    assert [n for _, n, _ in plan.fetch] == [len(_data(0)), size]
