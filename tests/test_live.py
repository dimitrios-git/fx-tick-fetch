"""Tests against the REAL bucket. They cost money (well under one cent: about 19 MB, about
100 GET and 80 LIST requests in December 2026) and need your AWS credentials, so they never
run by default and never in CI. Two locks, both needed:

    FX_TICK_FETCH_LIVE=1 uv run pytest -m live

The marker is deselected by the project's pytest settings; the variable guards a run that
does not read those settings (this file ships in the source distribution).
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import os
from pathlib import Path

import pytest

from fx_tick_fetch import cli
from fx_tick_fetch.fetch import MAX_JOBS
from fx_tick_fetch.instruments import known_scales
from fx_tick_fetch.store import Store

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("FX_TICK_FETCH_LIVE") != "1",
        reason="live tests cost money: set FX_TICK_FETCH_LIVE=1 to run them",
    ),
]


def run(capsys: pytest.CaptureFixture[str], store_dir: Path, *argv: str) -> tuple[int, str, str]:
    capsys.readouterr()
    code = cli.main(["--dir", str(store_dir), *argv])
    out, err = capsys.readouterr()

    return code, out, err


@pytest.fixture
def store_dir(tmp_path: Path) -> Path:
    return tmp_path / "live-store"


def rows(text: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(text)))


def test_ping(capsys: pytest.CaptureFixture[str], store_dir: Path) -> None:
    code, out, _ = run(capsys, store_dir, "ping")

    assert code == 0
    assert out.startswith("ok:")


# (instrument, a weekday far enough back to be settled in that instrument's era)
MATRIX = [
    ("USDJPY", "2003-06-10"),
    ("USDJPY", "2012-03-13"),
    ("USDJPY", "2020-03-17"),
    ("USDJPY", "2025-07-02"),
    ("EURUSD", "2012-03-13"),
    ("EURUSD", "2025-07-02"),
    ("XAUUSD", "2020-03-17"),
    ("XAUUSD", "2025-07-02"),
    ("DEUIDXEUR", "2025-07-02"),
]


@pytest.mark.parametrize(("instrument", "day"), MATRIX)
def test_every_product_decodes_for_an_instrument_and_an_era(
    capsys: pytest.CaptureFixture[str], store_dir: Path, instrument: str, day: str
) -> None:
    month_start = day[:8] + "01"
    for argv in (
        ("ticks", instrument, day, day),
        ("candles", instrument, day, day, "--timeframe", "1m", "--side", "BID"),
    ):
        code, _, err = run(capsys, store_dir, *argv)
        assert code == 0, err
    for argv in (("candles", instrument, month_start, day, "--timeframe", "1d", "--side", "BID"),):
        code, _, err = run(capsys, store_dir, *argv)
        assert code == 0, err

    for kind, tf in (("ticks", "1m"), ("candles", "1m"), ("candles", "1d")):
        code, out, err = run(
            capsys, store_dir, "export", kind, instrument, day, day, "--timeframe", tf
        )
        assert code == 0, err
        got = rows(out)
        assert got, f"{kind} {tf}: no rows for {instrument} {day}"
        prices = [float(r["bid"] if kind == "ticks" else r["close"]) for r in got]
        assert all(p > 0 for p in prices)


def test_hourly_candles_of_a_finished_month_decode(
    capsys: pytest.CaptureFixture[str], store_dir: Path
) -> None:
    code, _, err = run(
        capsys, store_dir, "candles", "USDJPY", "2025-07-01", "2025-07-31",
        "--timeframe", "1h", "--side", "BID",
    )  # fmt: skip
    assert code == 0, err
    code, out, _ = run(
        capsys, store_dir, "export", "candles", "USDJPY", "2025-07-02", "2025-07-02",
        "--timeframe", "1h",
    )  # fmt: skip

    got = rows(out)
    assert code == 0
    assert len(got) == 24
    run(capsys, store_dir, "ticks", "USDJPY", "2025-07-02", "2025-07-02")
    _, ticks, _ = run(capsys, store_dir, "export", "ticks", "USDJPY", "2025-07-02", "2025-07-02")
    assert float(got[0]["open"]) == float(rows(ticks)[0]["bid"])  # the day's first tick


def test_a_daily_bar_equals_the_ticks_of_its_utc_day(
    capsys: pytest.CaptureFixture[str], store_dir: Path
) -> None:
    day = "2025-07-02"
    run(capsys, store_dir, "ticks", "USDJPY", day, day)
    run(capsys, store_dir, "candles", "USDJPY", day, day, "--timeframe", "1d", "--side", "BID")
    _, ticks, _ = run(capsys, store_dir, "export", "ticks", "USDJPY", day, day)
    _, bars, _ = run(
        capsys, store_dir, "export", "candles", "USDJPY", day, day, "--timeframe", "1d"
    )

    bids = [float(r["bid"]) for r in rows(ticks)]
    bar = rows(bars)[0]
    assert float(bar["open"]) == bids[0]
    assert float(bar["close"]) == bids[-1]
    assert float(bar["high"]) == max(bids)
    assert float(bar["low"]) == min(bids)


def test_parallel_and_serial_downloads_are_byte_identical(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    serial, parallel = tmp_path / "serial", tmp_path / "parallel"
    args = ("ticks", "USDJPY", "2012-03-05", "2012-03-16")

    assert run(capsys, serial, *args, "--jobs", "1")[0] == 0
    assert run(capsys, parallel, *args, "--jobs", str(MAX_JOBS))[0] == 0

    a, b = Store(serial, create=False), Store(parallel, create=False)
    assert a.held() == b.held()
    assert len(a.held()) == 11  # ten weekdays and the Sunday evening between them
    for key in a.held():
        assert a.read(key) == b.read(key)
    code, out, _ = run(capsys, parallel, "verify", "--all")
    assert code == 0, out


def test_one_tick_file_per_year_decodes(
    capsys: pytest.CaptureFixture[str], store_dir: Path
) -> None:
    """Dukascopy warns that old files may count from the start of the hour. One file a year,
    2003 to 2025: the decoder refuses times that run backwards or leave the day."""
    for year in range(2003, 2026):
        day = dt.date(year, 6, 10)
        while day.weekday() >= 5:
            day += dt.timedelta(days=1)
        code, _, err = run(capsys, store_dir, "ticks", "USDJPY", str(day), str(day))
        assert code == 0, err
        code, out, err = run(capsys, store_dir, "export", "ticks", "USDJPY", str(day), str(day))
        assert code == 0, f"{day}: {err}"
        assert len(rows(out)) > 1000, day


def test_a_second_run_makes_no_request(capsys: pytest.CaptureFixture[str], store_dir: Path) -> None:
    args = ("ticks", "USDJPY", "2025-07-02", "2025-07-02")
    run(capsys, store_dir, *args)
    before = Store(store_dir, create=False).request_totals()
    code, out, _ = run(capsys, store_dir, *args)

    assert code == 0
    assert "1 file: 1 already held" in out
    assert Store(store_dir, create=False).request_totals() == before


def test_a_misspelled_instrument_is_reported_not_recorded_as_absent(
    capsys: pytest.CaptureFixture[str], store_dir: Path
) -> None:
    code, _, err = run(capsys, store_dir, "ticks", "EURUSDX", "2025-07-02", "2025-07-02")

    assert code == 2
    assert "no instrument folder EURUSDX" in err
    assert Store(store_dir, create=False).absent() == []


def test_old_daily_candles_with_open_or_close_outside_low_to_high_are_exported(
    capsys: pytest.CaptureFixture[str], store_dir: Path
) -> None:
    """Gold's daily candles of 1999 are dated before its ticks start, and some have a close
    below the low. They are exported as the bucket has them, and counted."""
    args = ("XAUUSD", "1999-06-01", "1999-12-31", "--timeframe", "1d")
    code, _, err = run(capsys, store_dir, "candles", *args, "--side", "BID")
    assert code == 0, err

    code, out, err = run(capsys, store_dir, "export", "candles", *args, "--drop-flat")

    assert code == 0, err
    assert len(rows(out)) > 100
    assert "open or close outside low..high" in err


def test_a_folder_with_lowercase_letters_in_its_name_is_found(
    capsys: pytest.CaptureFixture[str], store_dir: Path
) -> None:
    """The bucket's folder names are case-sensitive: this one is not BAYGNDEEUR."""
    code, out, err = run(capsys, store_dir, "info", "BAYGn.DE/EUR")

    assert code == 0, err
    assert out.startswith("BAYGnDEEUR")

    code, _, err = run(capsys, store_dir, "info", "baygndeeur")

    assert code == 2
    assert "no instrument folder BAYGNDEEUR" in err


#: where the price of each kind of instrument has to lie on a day of July 2025 for its
#: built-in scale to be the right power of ten. Wide on purpose: these are not prices.
PLAUSIBLE = {
    "JPY": (50.0, 500.0),
    "USDSEK": (5.0, 20.0),
    "XAUUSD": (1_000.0, 10_000.0),
    "XAGUSD": (10.0, 100.0),
    "IDX": (1_000.0, 100_000.0),
    "FX": (0.3, 3.0),
}


def test_every_built_in_scale_gives_a_price_of_the_right_size(
    capsys: pytest.CaptureFixture[str], store_dir: Path
) -> None:
    """The scale is not in the files: a wrong power of ten would still decode. For each of
    the built-in instruments, the daily close of 2025-07-02 must be of a plausible size."""
    for name in sorted(known_scales()):
        args = (name, "2025-07-02", "2025-07-02", "--timeframe", "1d")
        code, _, err = run(capsys, store_dir, "candles", *args, "--side", "BID")
        assert code == 0, err
        code, out, err = run(capsys, store_dir, "export", "candles", *args)
        assert code == 0, err
        close = float(rows(out)[0]["close"])
        kind = next(
            (k for k in ("USDSEK", "XAUUSD", "XAGUSD") if name == k),
            "IDX" if "IDX" in name else "JPY" if name.endswith("JPY") else "FX",
        )
        low, high = PLAUSIBLE[kind]
        assert low < close < high, f"{name}: {close} is not between {low} and {high}"
