"""The built-in scale table, scale lookup, and the bucket's instrument list and history starts."""

from __future__ import annotations

import datetime as dt
import struct

import pytest

from fx_tick_fetch.decode import scale_digits
from fx_tick_fetch.errors import DecodeError, FetchError
from fx_tick_fetch.instruments import (
    history_start,
    known_scales,
    list_instruments,
    parse_history_start,
    scale_of,
)
from fx_tick_fetch.layout import folder

from .fakes import FakeRemote, one_candle

MIN, HOUR, DAY = 60_000, 3_600_000, 86_400_000


def at(y: int, m: int, d: int, h: int = 0, mi: int = 0, s: int = 0, us: int = 0) -> dt.datetime:
    return dt.datetime(y, m, d, h, mi, s, us, tzinfo=dt.UTC)


def ms(when: dt.datetime) -> int:
    return round(when.timestamp() * 1000)


def blob(*pairs: tuple[int, int]) -> bytes:
    return b"".join(struct.pack(">qq", *p) for p in pairs)


#: what docs/data-format.md describes for USD/JPY: minute, day, hour, ticks
USDJPY_START = blob(
    (MIN, ms(at(2003, 5, 4, 21, 1))),
    (DAY, ms(at(1986, 2, 10))),
    (HOUR, ms(at(2003, 5, 4, 22))),
    (0, ms(at(2003, 5, 4, 21, 0, 0, 626_000))),
)


# --------------------------------------------------------- the built-in table


def test_the_table_is_not_empty_and_keyed_by_folder() -> None:
    table = known_scales()

    assert len(table) >= 10
    assert "_about" not in table


def test_every_scale_is_a_positive_power_of_ten() -> None:
    bad = {k: v["scale"] for k, v in known_scales().items() if not isinstance(v["scale"], int)}

    assert bad == {}
    for key, entry in known_scales().items():
        assert scale_digits(entry["scale"]) >= 1, key
        assert entry["scale"] > 0, key


def test_every_entry_has_exactly_a_name_and_a_scale() -> None:
    assert {tuple(sorted(v)) for v in known_scales().values()} == {("name", "scale")}


def test_every_name_matches_its_folder() -> None:
    mismatched = {k: v["name"] for k, v in known_scales().items() if folder(v["name"]) != k}

    assert mismatched == {}


def test_every_key_is_already_a_normal_folder_and_names_are_unique() -> None:
    table = known_scales()

    assert all(folder(k) == k for k in table)
    assert len({v["name"] for v in table.values()}) == len(table)


@pytest.mark.parametrize(
    ("key", "name", "scale"),
    [
        ("USDJPY", "USD/JPY", 1000),
        ("EURUSD", "EUR/USD", 100_000),
        ("XAUUSD", "XAU/USD", 1000),
        ("DEUIDXEUR", "DEU.IDX/EUR", 1000),
    ],
)
def test_the_instruments_docs_data_format_names(key: str, name: str, scale: int) -> None:
    assert known_scales()[key] == {"name": name, "scale": scale}


def test_the_table_is_loaded_once() -> None:
    assert known_scales() is known_scales()


# ---------------------------------------------------------------- scale_of


@pytest.mark.parametrize(
    ("name", "scale"),
    [
        ("USD/JPY", 1000),
        ("usdjpy", 1000),
        ("EUR/USD", 100_000),
        (" eur/usd ", 100_000),
        ("DEU.IDX/EUR", 1000),
        ("deuidxeur", 1000),
    ],
)
def test_scale_of_reads_the_table_by_any_spelling(name: str, scale: int) -> None:
    assert scale_of(name) == scale


def test_scale_of_returns_an_int() -> None:
    assert type(scale_of("USDJPY")) is int


@pytest.mark.parametrize("override", [1, 10, 100, 1000, 100_000, 10**9])
def test_an_override_works_for_an_instrument_the_table_lacks(override: int) -> None:
    assert scale_of("NOT/KNOWN", override) == override


def test_an_override_wins_over_the_table() -> None:
    assert scale_of("USD/JPY", 100) == 100
    assert scale_of("USD/JPY", 1000) == 1000


@pytest.mark.parametrize("name", ["NOT/KNOWN", "ZZZZZZ", "USD/XXX"])
def test_an_unknown_instrument_without_an_override_says_to_pass_scale(name: str) -> None:
    with pytest.raises(FetchError, match=r"no price scale for .*--scale N"):
        scale_of(name)


def test_the_unknown_instrument_error_names_the_folder() -> None:
    with pytest.raises(FetchError, match="no price scale for NOTKNOWN:"):
        scale_of("not/known")


@pytest.mark.parametrize("override", [0, -1, -1000, 5, 250, 1001])
def test_a_bad_override_is_refused_even_for_a_known_instrument(override: int) -> None:
    with pytest.raises(FetchError, match="price scale must be"):
        scale_of("USD/JPY", override)


@pytest.mark.parametrize("name", ["", "USD JPY", "a b"])
def test_a_garbage_name_without_an_override_is_refused(name: str) -> None:
    with pytest.raises(FetchError, match="is not an instrument name"):
        scale_of(name)


# ------------------------------------------------------ parse_history_start


def test_parse_the_blob_the_docs_describe() -> None:
    assert parse_history_start(USDJPY_START) == {
        "1m": at(2003, 5, 4, 21, 1),
        "1d": at(1986, 2, 10),
        "1h": at(2003, 5, 4, 22),
        "ticks": at(2003, 5, 4, 21, 0, 0, 626_000),
    }


def test_the_example_blob_is_64_bytes_like_the_real_one() -> None:
    assert len(USDJPY_START) == 64


def test_parsed_times_are_utc_aware() -> None:
    for when in parse_history_start(USDJPY_START).values():
        assert when.tzinfo is dt.UTC


def test_the_order_of_the_pairs_does_not_matter() -> None:
    pairs = [(MIN, ms(at(2010, 1, 1))), (HOUR, ms(at(2011, 1, 1))), (DAY, ms(at(2012, 1, 1)))]

    assert parse_history_start(blob(*pairs)) == parse_history_start(blob(*reversed(pairs)))


def test_each_period_maps_to_its_product() -> None:
    first = ms(at(2020, 1, 1))

    assert parse_history_start(blob((0, first))) == {"ticks": at(2020, 1, 1)}
    assert parse_history_start(blob((MIN, first))) == {"1m": at(2020, 1, 1)}
    assert parse_history_start(blob((HOUR, first))) == {"1h": at(2020, 1, 1)}
    assert parse_history_start(blob((DAY, first))) == {"1d": at(2020, 1, 1)}


def test_millisecond_precision_survives() -> None:
    got = parse_history_start(blob((0, ms(at(2003, 5, 4, 21, 0, 0, 626_000)))))

    assert got["ticks"].microsecond == 626_000


def test_an_empty_blob_is_no_starts() -> None:
    assert parse_history_start(b"") == {}


@pytest.mark.parametrize("size", [1, 15, 17, 63, 65, 100])
def test_a_blob_that_is_not_whole_pairs_is_refused(size: int) -> None:
    with pytest.raises(DecodeError, match=f"HistoryStart is {size} bytes"):
        parse_history_start(b"\x00" * size)


@pytest.mark.parametrize("period", [1, 1000, 300_000, 7 * DAY, -MIN, 2**40])
def test_an_unknown_period_is_ignored(period: int) -> None:
    data = blob((period, ms(at(2020, 1, 1))), (DAY, ms(at(2019, 1, 1))))

    assert parse_history_start(data) == {"1d": at(2019, 1, 1)}


@pytest.mark.parametrize("first", [0, -1, -ms(at(2000, 1, 1)), 4_102_444_800_000, 2**62])
def test_a_first_time_that_is_zero_negative_or_after_2100_is_ignored(first: int) -> None:
    assert parse_history_start(blob((DAY, first))) == {}


def test_the_last_millisecond_before_2100_is_kept() -> None:
    assert parse_history_start(blob((DAY, 4_102_444_799_999))) == {
        "1d": dt.datetime.fromtimestamp(4_102_444_799.999, dt.UTC)
    }


def test_a_repeated_period_keeps_the_last_pair() -> None:
    data = blob((DAY, ms(at(2000, 1, 1))), (DAY, ms(at(2001, 1, 1))))

    assert parse_history_start(data) == {"1d": at(2001, 1, 1)}


def test_a_ignored_pair_does_not_hide_a_good_one() -> None:
    data = blob((5, 5), (MIN, 0), (HOUR, ms(at(2015, 6, 1))))

    assert parse_history_start(data) == {"1h": at(2015, 6, 1)}


# --------------------------------------------------------- history_start


def test_history_start_reads_the_instruments_metadata_key() -> None:
    remote = FakeRemote({"USDJPY/metadata/HistoryStart.bi5": USDJPY_START})

    assert history_start(remote, "USD/JPY") == parse_history_start(USDJPY_START)
    assert remote.requested == ["USDJPY/metadata/HistoryStart.bi5"]
    assert remote.gets == 1
    assert remote.lists == 0


@pytest.mark.parametrize("name", ["usdjpy", "USD/JPY", "usd/jpy"])
def test_history_start_normalises_the_name(name: str) -> None:
    remote = FakeRemote({"USDJPY/metadata/HistoryStart.bi5": USDJPY_START})

    assert history_start(remote, name)["1d"] == at(1986, 2, 10)


def test_history_start_of_an_index_uses_its_folder() -> None:
    remote = FakeRemote({"DEUIDXEUR/metadata/HistoryStart.bi5": blob((DAY, ms(at(2010, 3, 1))))})

    assert history_start(remote, "DEU.IDX/EUR") == {"1d": at(2010, 3, 1)}


def test_history_start_refuses_a_bad_name_without_asking_the_bucket() -> None:
    remote = FakeRemote({})

    with pytest.raises(FetchError, match="is not an instrument name"):
        history_start(remote, "not a name")
    assert remote.gets == 0


def test_history_start_refuses_a_blob_of_the_wrong_size() -> None:
    remote = FakeRemote({"USDJPY/metadata/HistoryStart.bi5": b"\x00" * 10})

    with pytest.raises(DecodeError, match="not a whole number of pairs"):
        history_start(remote, "USDJPY")


# -------------------------------------------------------- list_instruments


def test_list_instruments_is_the_sorted_top_level_folders_without_metadata() -> None:
    remote = FakeRemote(
        {
            "metadata/Instruments.bi5": b"x",
            "metadata/cachechange/2026/11/01.bi5": b"x",
            "USDJPY/2026/00/01_ticks.bi5": one_candle(),
            "USDJPY/metadata/HistoryStart.bi5": USDJPY_START,
            "EURUSD/2026/BID_candles_day_1.bi5": one_candle(),
            "DEUIDXEUR/2026/11/BID_candles_day_1.bi5": one_candle(),
        }
    )

    assert list_instruments(remote) == ["DEUIDXEUR", "EURUSD", "USDJPY"]
    assert remote.dir_lists == 1
    assert remote.gets == 0


def test_a_folder_named_like_metadata_but_not_equal_is_kept() -> None:
    remote = FakeRemote({"metadata/a.bi5": b"x", "metadata2/a.bi5": b"x", "Metadata/a.bi5": b"x"})

    assert list_instruments(remote) == ["Metadata", "metadata2"]


def test_job_folders_are_not_instruments() -> None:
    """Two top-level folders named job-<uuid> were in the bucket in December 2026."""
    remote = FakeRemote(
        {
            "job-0a1b2c3d-0000-4111-8222-0123456789ab/part.bi5": b"x",
            "job-shop/2026/00/01_ticks.bi5": b"x",
            "JOB-0A1B2C3D-0000-4111-8222-0123456789AB/a.bi5": b"x",
            "BAYGnDEEUR/2026/00/01_ticks.bi5": b"x",
        }
    )

    assert list_instruments(remote) == [
        "BAYGnDEEUR",
        "JOB-0A1B2C3D-0000-4111-8222-0123456789AB",
        "job-shop",
    ]


def test_an_empty_bucket_has_no_instruments() -> None:
    assert list_instruments(FakeRemote({})) == []
    assert list_instruments(FakeRemote({"metadata/Instruments.bi5": b"x"})) == []


def test_a_mixed_case_name_of_a_built_in_instrument_says_why_it_has_no_scale() -> None:
    """'EurUsd' is taken as written (folder names are case-sensitive): say so, name EURUSD."""
    with pytest.raises(FetchError, match=r"mixed case.*EURUSD is in the built-in table"):
        scale_of("Eur/Usd")
    assert scale_of("eur/usd") == scale_of("EURUSD")
