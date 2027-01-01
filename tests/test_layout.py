"""Which bucket key holds what: names, keys, listing prefixes, units and when they settle."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Iterator

import pytest

from fx_tick_fetch import layout
from fx_tick_fetch.errors import FetchError
from fx_tick_fetch.layout import (
    SETTLE_DAYS,
    Unit,
    can_be_absent,
    check_key,
    day_unit_month,
    day_unit_year,
    days,
    folder,
    hour_unit,
    listing_prefix,
    minute_unit,
    month_files,
    months,
    settled,
    tick_unit,
    unit_of,
    units,
    utc_today,
    year_file_due,
    year_file_of,
)

DAY = 86_400


def utc(y: int, m: int = 1, d: int = 1) -> dt.datetime:
    return dt.datetime(y, m, d, tzinfo=dt.UTC)


# ---------------------------------------------------------------- folder


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("USDJPY", "USDJPY"),
        ("usdjpy", "USDJPY"),
        ("USD/JPY", "USDJPY"),
        ("usd/jpy", "USDJPY"),
        ("DEU.IDX/EUR", "DEUIDXEUR"),
        ("deu.idx/eur", "DEUIDXEUR"),
        ("  EUR/USD \n", "EURUSD"),
        ("USATECH.IDX/USD", "USATECHIDXUSD"),
        ("a_b-c", "A_B-C"),
        ("1INCH", "1INCH"),
        ("1inch", "1INCH"),
    ],
)
def test_folder_normalises_an_instrument_name(name: str, expected: str) -> None:
    assert folder(name) == expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("BAYGnDEEUR", "BAYGnDEEUR"),
        ("BAYGn.DE/EUR", "BAYGnDEEUR"),
        ("ABTUNEquity", "ABTUNEquity"),
        (" SWEDaSTSEK\n", "SWEDaSTSEK"),
        ("Eur/Usd", "EurUsd"),  # not a folder of the bucket: the fetch says so
    ],
)
def test_a_name_typed_in_mixed_case_is_taken_as_written(name: str, expected: str) -> None:
    """The bucket's folder names are case-sensitive and a few have lowercase letters."""
    assert folder(name) == expected


def test_a_mixed_case_folder_gives_keys_in_that_case() -> None:
    unit = tick_unit(folder("BAYGn.DE/EUR"), dt.date(2026, 12, 1))

    assert unit.key == "BAYGnDEEUR/2026/11/01_ticks.bi5"
    assert folder(unit.key.split("/")[0]) == "BAYGnDEEUR"


@pytest.mark.parametrize(
    "name",
    [
        "",
        "   ",
        "/",
        ".",
        "./.",
        "USD JPY",
        "USD\\JPY",
        "USD:JPY",
        "USD\nJPY",
        "EUR$",
        "ÜBER",
        "€",
        "../x",
        "ß",
    ],
)
def test_folder_refuses_what_is_not_an_instrument_name(name: str) -> None:
    with pytest.raises(FetchError, match="is not an instrument name"):
        folder(name)


# ------------------------------------------------------------- check_key


@pytest.mark.parametrize(
    "key",
    [
        "a",
        "USDJPY/2026/11/10_ticks.bi5",
        "USDJPY/2026/00/05/BID_candles_min_1.bi5",
        "metadata/Instruments.bi5",
        "A_b-c.d/e",
        "a..b/c",
        "...",
    ],
)
def test_check_key_returns_a_plain_key_unchanged(key: str) -> None:
    assert check_key(key) == key


@pytest.mark.parametrize(
    "key",
    [
        "",
        "/",
        "/abs/path",
        "/USDJPY/2026",
        "a//b",
        "a/",
        "../x",
        "a/../b",
        "a/..",
        "..",
        "a b",
        " a",
        "a\\b",
        "a/b c",
        "a\tb",
        "a?b",
        "a*b",
        "ü/x",
        # a colon: on Windows a key with a drive in it leaves the folder it is joined to
        "C:/x",
        "C:x",
        "a/b:c",
        "EURUSD/2020/00/x:y",
    ],
)
def test_check_key_refuses_traversal_absolute_empty_segments_and_odd_characters(key: str) -> None:
    with pytest.raises(FetchError, match="not a bucket key"):
        check_key(key)
    assert not layout.is_key(key)


@pytest.mark.parametrize(
    "name",
    [
        "EURUSD",
        "BAYGnDEEUR",
        "A_b-c",
        "0",
        "job-shop",
    ],
)
def test_is_folder_takes_ascii_letters_digits_underscore_and_hyphen(name: str) -> None:
    assert layout.is_folder(name)


@pytest.mark.parametrize(
    "name",
    [
        "",
        "EUR USD",
        "EUR/USD",
        "dot.ted",
        "EUR:USD",
        "EURUSD\n",
        "\u0415URUSD",  # a Cyrillic letter that looks like E
        "EURUS\uff24",  # a full-width D
        "EURUSD\u0663",  # an Arabic-Indic digit
        "EURUSD\u00b2",  # a superscript two
        "\u00fc",
    ],
    ids=[
        "empty",
        "space",
        "slash",
        "dot",
        "colon",
        "newline",
        "cyrillic-letter",
        "full-width-letter",
        "arabic-indic-digit",
        "superscript",
        "umlaut",
    ],
)
def test_is_folder_refuses_everything_else_also_letters_and_digits_of_other_scripts(
    name: str,
) -> None:
    """The pattern names its characters: with `\\w` in its place a listed folder whose name
    has a look-alike letter, or a digit of another script, would be printed and cached."""
    assert not layout.is_folder(name)


def test_is_key_says_what_check_key_raises_for() -> None:
    assert layout.is_key("EURUSD/2020/00/06_ticks.bi5")
    assert not layout.is_key("EURUSD/../x")
    assert not layout.is_key("")
    assert not layout.is_key("EURUSD/2020/00/0\ufffd_ticks.bi5")


@pytest.mark.parametrize("side", ["BID", "ASK"])
def test_a_months_daily_file_names_its_years(side: str) -> None:
    month = day_unit_month("BAYGnDEEUR", side, 2017, 6)
    year = day_unit_year("BAYGnDEEUR", side, 2017)

    assert year_file_of(month.key) == year.key


@pytest.mark.parametrize(
    "unit",
    [
        day_unit_year("EURUSD", "BID", 2017),
        hour_unit("EURUSD", "BID", 2017, 6),
        minute_unit("EURUSD", "BID", dt.date(2017, 6, 1)),
        tick_unit("EURUSD", dt.date(2017, 6, 1)),
    ],
    ids=lambda u: u.key,
)
def test_no_other_file_has_a_year_file_over_it(unit: Unit) -> None:
    assert year_file_of(unit.key) is None


def test_check_key_refuses_a_trailing_newline() -> None:
    with pytest.raises(FetchError):
        check_key("USDJPY/2026/11/10_ticks.bi5\n")


# --------------------------------------------------------- listing_prefix


@pytest.mark.parametrize(
    ("key", "prefix"),
    [
        # day and month files share their month's listing
        ("USDJPY/2026/11/10_ticks.bi5", "USDJPY/2026/11/"),
        ("USDJPY/2026/00/05/BID_candles_min_1.bi5", "USDJPY/2026/00/"),
        ("USDJPY/2026/11/ASK_candles_hour_1.bi5", "USDJPY/2026/11/"),
        ("USDJPY/2026/11/BID_candles_day_1.bi5", "USDJPY/2026/11/"),
        # one level up: a year file, a monthly minute file, metadata: their own prefix
        ("USDJPY/2026/BID_candles_day_1.bi5", "USDJPY/2026/BID_candles_day_1.bi5"),
        ("USDJPY/2026/03_candles_min_1.bi5", "USDJPY/2026/03_candles_min_1.bi5"),
        ("USDJPY/2026/candles_day_1.bi5", "USDJPY/2026/candles_day_1.bi5"),
        ("USDJPY/metadata/HistoryStart.bi5", "USDJPY/metadata/HistoryStart.bi5"),
        ("metadata/HistoryStart.bi5", "metadata/HistoryStart.bi5"),
        ("metadata/Instruments.bi5", "metadata/Instruments.bi5"),
        ("lonely", "lonely"),
    ],
)
def test_listing_prefix(key: str, prefix: str) -> None:
    assert listing_prefix(key) == prefix


def test_a_year_level_key_is_never_cut_into_a_nonsense_prefix() -> None:
    # the old bug: a key one level up lost its last segment and listed 'F/YYYY' + '/'.
    key = "USDJPY/2026/BID_candles_day_1.bi5"

    assert listing_prefix(key) == key
    assert not listing_prefix(key).endswith("/")


def test_listing_prefix_refuses_a_bad_key() -> None:
    with pytest.raises(FetchError, match="not a bucket key"):
        listing_prefix("USDJPY/../x")


# ------------------------------------------------------------ days, months


def test_days_is_inclusive_on_both_ends() -> None:
    assert list(days(dt.date(2026, 2, 27), dt.date(2026, 3, 2))) == [
        dt.date(2026, 2, 27),
        dt.date(2026, 2, 28),
        dt.date(2026, 3, 1),
        dt.date(2026, 3, 2),
    ]


def test_days_includes_the_leap_day() -> None:
    assert dt.date(2024, 2, 29) in list(days(dt.date(2024, 2, 28), dt.date(2024, 3, 1)))


def test_days_of_one_day_and_of_a_reversed_range() -> None:
    assert list(days(dt.date(2026, 5, 5), dt.date(2026, 5, 5))) == [dt.date(2026, 5, 5)]
    assert list(days(dt.date(2026, 5, 6), dt.date(2026, 5, 5))) == []


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        (dt.date(2026, 4, 1), dt.date(2026, 3, 31), []),
        (dt.date(2026, 3, 31), dt.date(2026, 3, 1), [(2026, 3)]),  # days do not matter
        (dt.date(2026, 3, 1), dt.date(2026, 3, 31), [(2026, 3)]),
        (dt.date(2026, 3, 31), dt.date(2026, 4, 1), [(2026, 3), (2026, 4)]),
        (
            dt.date(2026, 11, 15),
            dt.date(2027, 2, 1),
            [(2026, 11), (2026, 12), (2027, 1), (2027, 2)],
        ),
        (dt.date(2025, 12, 31), dt.date(2026, 1, 1), [(2025, 12), (2026, 1)]),
    ],
)
def test_months_counts_from_one_and_rolls_over_the_year(
    start: dt.date, end: dt.date, expected: list[tuple[int, int]]
) -> None:
    assert list(months(start, end)) == expected


def test_months_covers_a_whole_year_in_order() -> None:
    got = list(months(dt.date(2026, 1, 31), dt.date(2026, 12, 1)))

    assert got == [(2026, m) for m in range(1, 13)]


def test_utc_today_is_a_utc_date() -> None:
    before = dt.datetime.now(dt.UTC).date()
    got = utc_today()
    after = dt.datetime.now(dt.UTC).date()

    assert type(got) is dt.date
    assert before <= got <= after


class _HalfPastElevenAtNightUtc(dt.datetime):
    """A clock that stands at 2026-12-21 23:30 UTC, which is 08:30 of the 22nd in Tokyo: the
    local time it gives is the next day's, whatever zone the tests run in."""

    @classmethod
    def now(cls, tz: dt.tzinfo | None = None) -> _HalfPastElevenAtNightUtc:
        if tz is None:
            return cls(2026, 12, 22, 8, 30)

        return cls(2026, 12, 21, 23, 30, tzinfo=dt.UTC).astimezone(tz)


class _TheDayAfterLocally(dt.date):
    @classmethod
    def today(cls) -> _TheDayAfterLocally:
        return cls(2026, 12, 22)


def test_utc_today_is_the_utc_day_where_the_local_day_is_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The test above passes for a function that returns the LOCAL date wherever the two are
    the same day, which on a machine set to UTC is always. Ahead of UTC such a function is a
    day early for hours of each day: a file two UTC days old would count as settled, and one
    the bucket lacks would be recorded absent a day too soon and never asked for again."""
    monkeypatch.setattr("fx_tick_fetch.layout.dt.datetime", _HalfPastElevenAtNightUtc)
    monkeypatch.setattr("fx_tick_fetch.layout.dt.date", _TheDayAfterLocally)

    got = utc_today()

    assert (got.year, got.month, got.day) == (2026, 12, 21)


# ------------------------------------------------------------ Unit builders


def test_tick_unit_counts_the_month_from_zero() -> None:
    u = tick_unit("USDJPY", dt.date(2026, 12, 10))

    assert u == Unit(
        key="USDJPY/2026/11/10_ticks.bi5",
        product="ticks",
        side=None,
        start=utc(2026, 12, 10),
        end_day=dt.date(2026, 12, 10),
        span_s=DAY,
    )
    assert u.step_s is None


@pytest.mark.parametrize(
    ("day", "key"),
    [
        (dt.date(2026, 1, 1), "F/2026/00/01_ticks.bi5"),
        (dt.date(2026, 1, 31), "F/2026/00/31_ticks.bi5"),
        (dt.date(2026, 2, 1), "F/2026/01/01_ticks.bi5"),
        (dt.date(2024, 2, 29), "F/2024/01/29_ticks.bi5"),
        (dt.date(2026, 12, 31), "F/2026/11/31_ticks.bi5"),
        (dt.date(1999, 7, 4), "F/1999/06/04_ticks.bi5"),
    ],
)
def test_tick_unit_keys(day: dt.date, key: str) -> None:
    u = tick_unit("F", day)

    assert u.key == key
    assert u.start == utc(day.year, day.month, day.day)
    assert u.end_day == day


def test_minute_unit() -> None:
    u = minute_unit("USDJPY", "BID", dt.date(2026, 1, 5))

    assert u == Unit(
        key="USDJPY/2026/00/05/BID_candles_min_1.bi5",
        product="1m",
        side="BID",
        start=utc(2026, 1, 5),
        end_day=dt.date(2026, 1, 5),
        span_s=DAY,
    )
    assert u.step_s == 60


def test_minute_unit_ask_in_december() -> None:
    u = minute_unit("DEUIDXEUR", "ASK", dt.date(2026, 12, 31))

    assert u.key == "DEUIDXEUR/2026/11/31/ASK_candles_min_1.bi5"
    assert u.side == "ASK"


@pytest.mark.parametrize(
    ("y", "m", "ndays", "mm"),
    [
        (2026, 1, 31, "00"),
        (2026, 2, 28, "01"),
        (2024, 2, 29, "01"),
        (2000, 2, 29, "01"),  # divisible by 400: leap
        (1900, 2, 28, "01"),  # divisible by 100 but not 400: not leap
        (2026, 4, 30, "03"),
        (2026, 11, 30, "10"),
        (2026, 12, 31, "11"),
    ],
)
def test_hour_unit_month_lengths_and_numbering(y: int, m: int, ndays: int, mm: str) -> None:
    u = hour_unit("F", "ASK", y, m)

    assert u == Unit(
        key=f"F/{y:04d}/{mm}/ASK_candles_hour_1.bi5",
        product="1h",
        side="ASK",
        start=utc(y, m),
        end_day=dt.date(y, m, ndays),
        span_s=ndays * DAY,
    )
    assert u.step_s == 3600


@pytest.mark.parametrize(
    ("y", "m", "ndays", "mm"),
    [
        (2026, 1, 31, "00"),
        (2026, 2, 28, "01"),
        (2024, 2, 29, "01"),
        (2026, 9, 30, "08"),
        (2026, 12, 31, "11"),
    ],
)
def test_day_unit_month_lengths_and_numbering(y: int, m: int, ndays: int, mm: str) -> None:
    u = day_unit_month("F", "BID", y, m)

    assert u == Unit(
        key=f"F/{y:04d}/{mm}/BID_candles_day_1.bi5",
        product="1d",
        side="BID",
        start=utc(y, m),
        end_day=dt.date(y, m, ndays),
        span_s=ndays * DAY,
    )
    assert u.step_s == DAY


@pytest.mark.parametrize(
    ("y", "ndays"),
    [(2023, 365), (2024, 366), (2000, 366), (1900, 365), (1986, 365), (2026, 365)],
)
def test_day_unit_year(y: int, ndays: int) -> None:
    u = day_unit_year("USDJPY", "BID", y)

    assert u == Unit(
        key=f"USDJPY/{y:04d}/BID_candles_day_1.bi5",
        product="1d",
        side="BID",
        start=utc(y),
        end_day=dt.date(y, 12, 31),
        span_s=ndays * DAY,
    )
    assert u.step_s == DAY


def test_a_year_before_1000_is_zero_padded() -> None:
    assert day_unit_year("F", "BID", 999).key == "F/0999/BID_candles_day_1.bi5"


def test_unit_is_frozen() -> None:
    u = tick_unit("F", dt.date(2026, 1, 1))

    with pytest.raises(AttributeError):
        u.key = "other"  # type: ignore[misc]


_SIDE_BUILDERS: list[Callable[[str], Unit]] = [
    lambda s: minute_unit("F", s, dt.date(2026, 1, 1)),
    lambda s: hour_unit("F", s, 2026, 1),
    lambda s: day_unit_month("F", s, 2026, 1),
    lambda s: day_unit_year("F", s, 2026),
]


@pytest.mark.parametrize("build", _SIDE_BUILDERS, ids=["minute", "hour", "day-month", "day-year"])
@pytest.mark.parametrize("side", ["bid", "MID", "", "BID ", "ticks"])
def test_every_candle_builder_refuses_an_unknown_side(
    build: Callable[[str], Unit], side: str
) -> None:
    with pytest.raises(FetchError, match="side is BID or ASK"):
        build(side)


# ---------------------------------------------------------------- settled


@pytest.fixture
def day_file() -> Unit:
    return tick_unit("F", dt.date(2026, 12, 1))


def test_settle_days_is_three() -> None:
    assert SETTLE_DAYS == 3


@pytest.mark.parametrize(
    ("today", "expected"),
    [
        (dt.date(2026, 11, 30), False),  # the file's day is in the future
        (dt.date(2026, 12, 1), False),  # the same day
        (dt.date(2026, 12, 2), False),
        (dt.date(2026, 12, 3), False),  # two days old
        (dt.date(2026, 12, 4), True),  # exactly SETTLE_DAYS old
        (dt.date(2026, 12, 5), True),
        (dt.date(2027, 6, 1), True),
    ],
)
def test_settled_flips_exactly_at_settle_days(
    day_file: Unit, today: dt.date, expected: bool
) -> None:
    assert settled(day_file, today) is expected


def test_settled_looks_at_the_last_day_a_file_covers() -> None:
    month = hour_unit("F", "BID", 2026, 11)  # ends 30 November

    assert not settled(month, dt.date(2026, 12, 2))
    assert settled(month, dt.date(2026, 12, 3))

    year = day_unit_year("F", "BID", 2025)  # ends 31 December 2025

    assert not settled(year, dt.date(2026, 1, 2))
    assert settled(year, dt.date(2026, 1, 3))


def test_settled_defaults_to_the_utc_today(monkeypatch: pytest.MonkeyPatch, day_file: Unit) -> None:
    monkeypatch.setattr(layout, "utc_today", lambda: dt.date(2026, 12, 3))
    assert not settled(day_file)

    monkeypatch.setattr(layout, "utc_today", lambda: dt.date(2026, 12, 4))
    assert settled(day_file)


def test_a_day_or_month_file_can_be_absent_as_soon_as_it_is_settled() -> None:
    day = tick_unit("F", dt.date(2026, 11, 30))
    minute = minute_unit("F", "BID", dt.date(2026, 11, 30))
    hours = hour_unit("F", "BID", 2026, 11)
    days = day_unit_month("F", "ASK", 2026, 11)

    for unit in (day, minute, hours, days):
        assert not can_be_absent(unit, dt.date(2026, 12, 2))
        assert can_be_absent(unit, dt.date(2026, 12, 3))


def test_a_year_file_can_be_absent_only_a_month_after_the_year() -> None:
    year = day_unit_year("F", "BID", 2025)  # ends 31 December 2025

    assert settled(year, dt.date(2026, 1, 3))
    assert not can_be_absent(year, dt.date(2026, 1, 3))
    assert not can_be_absent(year, dt.date(2026, 1, 30))
    assert can_be_absent(year, dt.date(2026, 1, 31))
    assert layout.YEAR_FILE_DAYS == 31


def test_can_be_absent_defaults_to_the_utc_today(monkeypatch: pytest.MonkeyPatch) -> None:
    year = day_unit_year("F", "BID", 2025)

    monkeypatch.setattr(layout, "utc_today", lambda: dt.date(2026, 1, 30))
    assert not can_be_absent(year)

    monkeypatch.setattr(layout, "utc_today", lambda: dt.date(2026, 1, 31))
    assert can_be_absent(year)


# ------------------------------------------------------------------ units()

TODAY = dt.date(2026, 12, 10)


def keys(found: list[Unit]) -> list[str]:
    return [u.key for u in found]


def test_ticks_one_per_day_across_a_month_and_year_boundary() -> None:
    found = units("ticks", "USD/JPY", dt.date(2025, 12, 30), dt.date(2026, 1, 2), today=TODAY)

    assert keys(found) == [
        "USDJPY/2025/11/30_ticks.bi5",
        "USDJPY/2025/11/31_ticks.bi5",
        "USDJPY/2026/00/01_ticks.bi5",
        "USDJPY/2026/00/02_ticks.bi5",
    ]
    assert {u.product for u in found} == {"ticks"}
    assert {u.side for u in found} == {None}


def test_ticks_have_no_sides_so_sides_do_not_matter() -> None:
    both = units("ticks", "USDJPY", TODAY, TODAY, today=TODAY)
    bid = units("ticks", "USDJPY", TODAY, TODAY, sides=("BID",), today=TODAY)

    assert both == bid
    assert keys(both) == ["USDJPY/2026/11/10_ticks.bi5"]


def test_the_leap_day_is_a_tick_day() -> None:
    found = units("ticks", "F", dt.date(2024, 2, 28), dt.date(2024, 3, 1), today=TODAY)

    assert keys(found) == [
        "F/2024/01/28_ticks.bi5",
        "F/2024/01/29_ticks.bi5",
        "F/2024/02/01_ticks.bi5",
    ]


def test_minutes_are_one_file_per_day_and_side_in_key_order() -> None:
    found = units("1m", "eurusd", dt.date(2026, 1, 31), dt.date(2026, 2, 1), today=TODAY)

    assert keys(found) == [
        "EURUSD/2026/00/31/ASK_candles_min_1.bi5",
        "EURUSD/2026/00/31/BID_candles_min_1.bi5",
        "EURUSD/2026/01/01/ASK_candles_min_1.bi5",
        "EURUSD/2026/01/01/BID_candles_min_1.bi5",
    ]
    assert [u.side for u in found] == ["ASK", "BID", "ASK", "BID"]
    assert {u.step_s for u in found} == {60}


def test_the_order_of_the_sides_asked_for_does_not_change_the_result() -> None:
    a = units("1m", "F", TODAY, TODAY, sides=("BID", "ASK"), today=TODAY)
    b = units("1m", "F", TODAY, TODAY, sides=("ASK", "BID"), today=TODAY)

    assert a == b
    assert [u.side for u in a] == ["ASK", "BID"]


@pytest.mark.parametrize("side", ["ASK", "BID"])
def test_one_side_only(side: str) -> None:
    found = units("1m", "F", TODAY, TODAY, sides=(side,), today=TODAY)

    assert [u.side for u in found] == [side]


def test_a_side_given_twice_is_fetched_once_and_a_generator_works() -> None:
    twice = units("1m", "F", TODAY, TODAY, sides=("BID", "BID"), today=TODAY)
    gen = units("1m", "F", TODAY, TODAY, sides=(s for s in ("BID", "ASK")), today=TODAY)

    assert len(twice) == 1
    assert [u.side for u in gen] == ["ASK", "BID"]


def test_no_sides_means_no_candle_files() -> None:
    assert units("1m", "F", TODAY, TODAY, sides=(), today=TODAY) == []
    assert units("1d", "F", TODAY, TODAY, sides=[], today=TODAY) == []


def test_an_unknown_side_is_refused_for_candles() -> None:
    with pytest.raises(FetchError, match="side is BID or ASK"):
        units("1m", "F", TODAY, TODAY, sides=("MID",), today=TODAY)


def test_hours_are_one_file_per_month_and_side() -> None:
    found = units("1h", "USD/JPY", dt.date(2026, 11, 15), dt.date(2027, 1, 10), today=TODAY)

    assert keys(found) == [
        "USDJPY/2026/10/ASK_candles_hour_1.bi5",
        "USDJPY/2026/10/BID_candles_hour_1.bi5",
        "USDJPY/2026/11/ASK_candles_hour_1.bi5",
        "USDJPY/2026/11/BID_candles_hour_1.bi5",
        "USDJPY/2027/00/ASK_candles_hour_1.bi5",
        "USDJPY/2027/00/BID_candles_hour_1.bi5",
    ]
    assert [u.end_day for u in found[::2]] == [
        dt.date(2026, 11, 30),
        dt.date(2026, 12, 31),
        dt.date(2027, 1, 31),
    ]


def test_hours_of_one_day_still_need_the_whole_month() -> None:
    found = units("1h", "F", dt.date(2024, 2, 29), dt.date(2024, 2, 29), sides=("BID",))

    assert keys(found) == ["F/2024/01/BID_candles_hour_1.bi5"]
    assert found[0].span_s == 29 * DAY


def test_hours_do_not_depend_on_today() -> None:
    a = units("1h", "F", dt.date(2020, 5, 1), dt.date(2020, 5, 2), today=dt.date(2020, 5, 2))
    b = units("1h", "F", dt.date(2020, 5, 1), dt.date(2020, 5, 2), today=dt.date(2031, 1, 1))

    assert a == b


def test_daily_candles_of_past_years_come_from_the_year_file() -> None:
    found = units("1d", "USDJPY", dt.date(2024, 3, 5), dt.date(2025, 2, 1), today=TODAY)

    assert keys(found) == [
        "USDJPY/2024/ASK_candles_day_1.bi5",
        "USDJPY/2024/BID_candles_day_1.bi5",
        "USDJPY/2025/ASK_candles_day_1.bi5",
        "USDJPY/2025/BID_candles_day_1.bi5",
    ]
    assert [u.span_s // DAY for u in found] == [366, 366, 365, 365]


def test_one_day_in_a_past_year_needs_the_whole_year_file() -> None:
    found = units("1d", "F", dt.date(1990, 6, 1), dt.date(1990, 6, 1), sides=("BID",), today=TODAY)

    assert keys(found) == ["F/1990/BID_candles_day_1.bi5"]


def test_daily_candles_of_the_current_year_come_from_month_files() -> None:
    found = units(
        "1d", "USDJPY", dt.date(2026, 2, 10), dt.date(2026, 4, 2), sides=("BID",), today=TODAY
    )

    assert keys(found) == [
        "USDJPY/2026/01/BID_candles_day_1.bi5",
        "USDJPY/2026/02/BID_candles_day_1.bi5",
        "USDJPY/2026/03/BID_candles_day_1.bi5",
    ]
    assert [u.span_s // DAY for u in found] == [28, 31, 30]


def test_daily_candles_of_a_later_year_come_from_month_files_too() -> None:
    found = units(
        "1d", "F", dt.date(2027, 12, 31), dt.date(2028, 1, 1), sides=("ASK",), today=TODAY
    )

    assert keys(found) == [
        "F/2027/11/ASK_candles_day_1.bi5",
        "F/2028/00/ASK_candles_day_1.bi5",
    ]


def test_daily_candles_across_a_past_year_the_current_year_and_a_future_year() -> None:
    found = units(
        "1d", "F", dt.date(2025, 11, 1), dt.date(2027, 1, 31), sides=("BID",), today=TODAY
    )

    assert keys(found) == [
        "F/2025/BID_candles_day_1.bi5",
        *[f"F/2026/{m:02d}/BID_candles_day_1.bi5" for m in range(12)],
        "F/2027/00/BID_candles_day_1.bi5",
    ]


@pytest.mark.parametrize(
    ("today", "first_key"),
    [
        (dt.date(2026, 1, 1), "F/2026/00/BID_candles_day_1.bi5"),  # the year has just begun
        (dt.date(2026, 12, 31), "F/2026/00/BID_candles_day_1.bi5"),
        (dt.date(2027, 1, 1), "F/2026/00/BID_candles_day_1.bi5"),  # over, its year file not due
        (dt.date(2027, 1, 30), "F/2026/00/BID_candles_day_1.bi5"),
        (dt.date(2027, 1, 31), "F/2026/BID_candles_day_1.bi5"),  # 31 days after the year
    ],
)
def test_the_year_file_is_used_only_a_month_after_the_year_is_over(
    today: dt.date, first_key: str
) -> None:
    """What was fetched by month on 31 December is fetched the same way in January: when a
    finished year's file is first written was not observed."""
    found = units(
        "1d", "F", dt.date(2026, 1, 15), dt.date(2026, 1, 20), sides=("BID",), today=today
    )

    assert keys(found) == [first_key]


def test_a_year_file_is_due_31_days_after_its_year() -> None:
    assert not year_file_due(2026, dt.date(2026, 6, 1))
    assert not year_file_due(2026, dt.date(2027, 1, 30))
    assert year_file_due(2026, dt.date(2027, 1, 31))
    assert year_file_due(1986, dt.date(2026, 12, 10))
    assert not year_file_due(9999, dt.date(2026, 12, 10))


def test_year_file_due_defaults_to_the_utc_today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(layout, "utc_today", lambda: dt.date(2027, 1, 30))
    assert not year_file_due(2026)

    monkeypatch.setattr(layout, "utc_today", lambda: dt.date(2027, 1, 31))
    assert year_file_due(2026)


def test_in_january_the_year_just_ended_is_planned_like_in_december() -> None:
    args = ("1d", "F", dt.date(2026, 6, 1), dt.date(2026, 6, 30), ("BID",))

    assert units(*args, today=dt.date(2026, 12, 31)) == units(*args, today=dt.date(2027, 1, 1))


# ---- the month files that stand in for a year file --------------------------------------


def test_month_files_of_a_year_file_are_the_months_of_the_range_in_that_year() -> None:
    year = day_unit_year("F", "ASK", 2017)

    found = month_files(year, dt.date(2016, 11, 5), dt.date(2017, 3, 2))

    assert found == [day_unit_month("F", "ASK", 2017, m) for m in (1, 2, 3)]


def test_month_files_of_a_whole_year() -> None:
    year = day_unit_year("BAYGnDEEUR", "BID", 2017)

    found = month_files(year, dt.date(2003, 1, 1), dt.date(2026, 12, 1))

    assert keys(found) == [f"BAYGnDEEUR/2017/{m:02d}/BID_candles_day_1.bi5" for m in range(12)]


def test_no_month_files_for_a_range_outside_the_year() -> None:
    year = day_unit_year("F", "BID", 2017)

    assert month_files(year, dt.date(2018, 1, 1), dt.date(2018, 6, 1)) == []
    assert month_files(year, dt.date(2015, 1, 1), dt.date(2016, 12, 31)) == []


def test_no_month_files_before_the_first_year_that_has_them() -> None:
    start, end = dt.date(1986, 1, 1), dt.date(2026, 1, 1)

    assert month_files(day_unit_year("F", "BID", 2002), start, end) == []
    assert len(month_files(day_unit_year("F", "BID", 2003), start, end)) == 12
    assert layout.MONTH_FILES_FROM == 2003


@pytest.mark.parametrize(
    "unit",
    [
        tick_unit("F", dt.date(2017, 3, 1)),
        minute_unit("F", "BID", dt.date(2017, 3, 1)),
        hour_unit("F", "BID", 2017, 3),
        day_unit_month("F", "BID", 2017, 3),
    ],
)
def test_only_a_year_file_has_month_files_to_stand_in(unit: Unit) -> None:
    assert month_files(unit, dt.date(2017, 1, 1), dt.date(2017, 12, 31)) == []


def test_the_default_today_is_the_utc_today(monkeypatch: pytest.MonkeyPatch) -> None:
    args = ("1d", "F", dt.date(2026, 3, 1), dt.date(2026, 3, 2), ("BID",))

    monkeypatch.setattr(layout, "utc_today", lambda: dt.date(2026, 6, 1))
    assert keys(units(*args)) == ["F/2026/02/BID_candles_day_1.bi5"]

    monkeypatch.setattr(layout, "utc_today", lambda: dt.date(2027, 6, 1))
    assert keys(units(*args)) == ["F/2026/BID_candles_day_1.bi5"]


def test_units_are_sorted_by_key_and_free_of_duplicates() -> None:
    found = units("1m", "F", dt.date(2025, 12, 31), dt.date(2026, 1, 2), today=TODAY)

    assert keys(found) == sorted(set(keys(found)))
    assert len(found) == 6


def test_units_carry_the_product_asked_for() -> None:
    for product in ("ticks", "1m", "1h", "1d"):
        found = units(product, "F", dt.date(2026, 3, 1), dt.date(2026, 3, 3), today=TODAY)

        assert found
        assert {u.product for u in found} == {product}


def test_a_range_of_one_day_is_allowed() -> None:
    assert len(units("ticks", "F", TODAY, TODAY, today=TODAY)) == 1


def test_an_end_before_the_start_is_an_error() -> None:
    with pytest.raises(FetchError, match="before the start day"):
        units("ticks", "F", dt.date(2026, 3, 2), dt.date(2026, 3, 1), today=TODAY)


@pytest.mark.parametrize("product", ["tick", "1M", "5m", "min", "", "BID"])
def test_an_unknown_product_is_an_error(product: str) -> None:
    with pytest.raises(FetchError, match="product is one of ticks, 1m, 1h, 1d"):
        units(product, "F", TODAY, TODAY, today=TODAY)


@pytest.mark.parametrize("instrument", ["", "USD JPY", "../x/y z"])
def test_a_bad_instrument_is_an_error(instrument: str) -> None:
    with pytest.raises(FetchError, match="is not an instrument name"):
        units("ticks", instrument, TODAY, TODAY, today=TODAY)


def test_every_unit_key_is_a_valid_key_with_a_sane_listing_prefix() -> None:
    every: Iterator[Unit] = iter(
        [
            *units("ticks", "DEU.IDX/EUR", dt.date(2026, 1, 1), dt.date(2026, 1, 2), today=TODAY),
            *units("1m", "DEU.IDX/EUR", dt.date(2026, 1, 1), dt.date(2026, 1, 2), today=TODAY),
            *units("1h", "DEU.IDX/EUR", dt.date(2026, 1, 1), dt.date(2026, 3, 2), today=TODAY),
            *units("1d", "DEU.IDX/EUR", dt.date(2024, 1, 1), dt.date(2026, 3, 2), today=TODAY),
        ]
    )

    for u in every:
        assert check_key(u.key) == u.key
        assert u.key.startswith("DEUIDXEUR/")
        assert u.key.startswith(listing_prefix(u.key))
        assert u.start.tzinfo is dt.UTC
        assert u.start.date() <= u.end_day


@pytest.mark.parametrize("key", ["a/./b", ".", "./a", "a/."])
def test_check_key_refuses_dot_segments(key: str) -> None:
    with pytest.raises(FetchError):
        check_key(key)


def test_units_checks_the_side_for_ticks_too() -> None:
    with pytest.raises(FetchError):
        units("ticks", "EURUSD", dt.date(2024, 1, 1), dt.date(2024, 1, 2), sides=("XX",))


# ------------------------------------------------- the most files one command names


def _days_from(start: dt.date, n: int) -> tuple[dt.date, dt.date]:
    """A range of ``n`` days that begins at ``start``."""
    return start, start + dt.timedelta(days=n - 1)


def test_units_names_exactly_a_hundred_thousand_tick_files_and_refuses_one_more() -> None:
    """The limit was tested only with ranges of centuries, hundreds of times past it: `>`
    for `>=`, or a count of days one short, passed."""
    start = dt.date(1700, 1, 1)

    most = units("ticks", "EUR/USD", *_days_from(start, 100_000))

    assert len(most) == 100_000
    with pytest.raises(FetchError) as refused:
        units("ticks", "EUR/USD", *_days_from(start, 100_001))
    assert str(refused.value) == (
        "1700-01-01 to 1973-10-17 is 100,001 days and 100,001 files: more than one command "
        "handles (100,000). Is a year mistyped? Narrow the range"
    )


def test_minute_files_are_counted_one_for_each_side_asked_for() -> None:
    start = dt.date(1700, 1, 1)

    both = units("1m", "EUR/USD", *_days_from(start, 50_000), today=dt.date(2026, 12, 10))
    one = units("1m", "EUR/USD", *_days_from(start, 100_000), ["ASK"], dt.date(2026, 12, 10))

    assert len(both) == 100_000
    assert len(one) == 100_000
    with pytest.raises(FetchError, match=r"is 50,001 days and 100,002 files: more than one"):
        units("1m", "EUR/USD", *_days_from(start, 50_001))
    with pytest.raises(FetchError, match=r"is 100,001 days and 100,001 files: more than one"):
        units("1m", "EUR/USD", *_days_from(start, 100_001), ["BID"])


@pytest.mark.parametrize(("product", "files"), [("1h", 2 * 3286), ("1d", 2 * 274)])
def test_the_limit_counts_files_not_days_for_the_month_and_year_files(
    product: str, files: int
) -> None:
    """100,001 days of hourly or daily candles are a few thousand files, not 100,001."""
    start, end = _days_from(dt.date(1700, 1, 1), 100_001)

    got = units(product, "EUR/USD", start, end, today=dt.date(2026, 12, 10))

    assert (end, len(got)) == (dt.date(1973, 10, 17), files)


@pytest.mark.parametrize(
    "unit",
    [
        tick_unit("EURUSD", dt.date(2022, 1, 31)),
        minute_unit("EURUSD", "ASK", dt.date(2022, 12, 1)),
        hour_unit("BAYGnDEEUR", "BID", 2022, 12),
        day_unit_month("EURUSD", "ASK", 2022, 1),
        day_unit_year("EURUSD", "BID", 1999),
    ],
    ids=lambda u: u.key,
)
def test_a_key_gives_back_its_unit(unit: Unit) -> None:
    assert unit_of(unit.key) == unit


@pytest.mark.parametrize(
    "key",
    [
        "EURUSD",
        "EURUSD/odd.bi5",
        "EURUSD/2022/00/32_ticks.bi5",
        "EURUSD/2022/12/01_ticks.bi5",
        "EURUSD/2022/0/01_ticks.bi5",
        "EURUSD/2022/00/MID_candles_hour_1.bi5",
        "EURUSD/2022/00/01/BID_candles_min_1.bi5/extra",
        "EURUSD/year/BID_candles_day_1.bi5",
    ],
)
def test_a_key_the_tool_does_not_write_has_no_unit(key: str) -> None:
    assert unit_of(key) is None
