"""``cli.py``, end to end: ``main(argv, make_remote=...)`` over a fake bucket and a temporary
store. Exit codes: 0 fine; 1 verify or gaps found a problem; 2 a FetchError or a bad
argument, or an output that cannot be written; 3 over a cap; 4 the bucket said no; 5 a file
did not decode; 6 the store cannot be used; 70 an error nobody expected; 130 interrupted;
141 the reader of the pipe went away."""

from __future__ import annotations

import contextlib
import datetime as dt
import errno
import hashlib
import io
import lzma
import os
import re
import runpy
import signal
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

import pytest

from fx_tick_fetch import __version__, checks, cli, export, layout
from fx_tick_fetch import fetch as fetch_mod
from fx_tick_fetch.errors import (
    CredentialsError,
    FetchError,
    NetworkError,
    RemoteError,
    StoreError,
)
from fx_tick_fetch.fetch import Abandoned
from fx_tick_fetch.layout import (
    SETTLE_DAYS,
    day_unit_month,
    day_unit_year,
    hour_unit,
    listing_prefix,
    minute_unit,
    tick_unit,
)
from fx_tick_fetch.remote import Remote
from fx_tick_fetch.store import Store

from .fakes import FakeRemote, candles_file, delete, one_candle, one_tick, ticks_file

F = "EURUSD"
JUN_1_2022_MS = 1_654_041_600_000
SETTLE = SETTLE_DAYS
THREE_DAYS = ["EUR/USD", "2022-06-01", "2022-06-03"]
CANDLE_HEADER = "time_ms,open,high,low,close,volume"
TICK_HEADER = "time_ms,ask,bid,ask_volume,bid_volume"


def day(d: int, month: int = 6) -> dt.date:
    return dt.date(2022, month, d)


def md5(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


def tick_bucket(*days: int, folder: str = F) -> dict[str, bytes]:
    return {tick_unit(folder, day(d)).key: one_tick() for d in days}


@dataclass
class Outcome:
    code: int
    out: str
    err: str


class Runner:
    """Calls ``main`` with the store under ``data_dir`` and the bucket given."""

    def __init__(self, capsys: pytest.CaptureFixture[str], data_dir: Path) -> None:
        self.capsys = capsys
        self.data_dir = data_dir
        #: how often the command asked for the bucket (and so for credentials)
        self.opened = 0

    def __call__(
        self,
        *args: str,
        remote: FakeRemote | None = None,
        make_remote: Callable[[Store], Remote] | None = None,
        data_dir: Path | None = None,
    ) -> Outcome:
        def factory(store: Store) -> Remote:
            self.opened += 1
            if make_remote is not None:
                return make_remote(store)
            assert remote is not None, "this command must not open the bucket"

            return remote

        where = self.data_dir if data_dir is None else data_dir
        code = cli.main(["--dir", str(where), *args], make_remote=factory)
        out, err = self.capsys.readouterr()

        return Outcome(code, out, err)


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path / "data"


@pytest.fixture
def run(capsys: pytest.CaptureFixture[str], data_dir: Path) -> Runner:
    return Runner(capsys, data_dir)


def seeded(data_dir: Path, files: dict[str, bytes]) -> Store:
    """A store already holding ``files``, with their true MD5 as ETag."""
    s = Store(data_dir)
    for key, data in files.items():
        s.store(key, data, md5(data))

    return s


def parse_error(capsys: pytest.CaptureFixture[str], *argv: str) -> str:
    """The stderr of an argument the parser refuses; asserts exit code 2."""
    with pytest.raises(SystemExit) as e:
        cli.main(list(argv), make_remote=lambda store: pytest.fail("no bucket for bad arguments"))
    assert e.value.code == 2

    return capsys.readouterr().err


def raising(error: BaseException) -> Callable[[Store], Remote]:
    def factory(store: Store) -> Remote:
        raise error

    return factory


# ---- --version, no command, the module --------------------------------------------------


def test_version_prints_the_version_and_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as e:
        cli.main(["--version"])

    assert e.value.code == 0
    assert capsys.readouterr().out == f"{__version__}\n"
    assert re.fullmatch(r"\d+\.\d+\.\d+", __version__)


def test_a_command_is_required(capsys: pytest.CaptureFixture[str]) -> None:
    assert "required" in parse_error(capsys)


def test_an_unknown_command_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    assert "invalid choice" in parse_error(capsys, "download")


def test_help_names_the_notice(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as e:
        cli.main(["--help"])

    assert e.value.code == 0
    shown = " ".join(capsys.readouterr().out.split())
    assert "Not affiliated with Dukascopy" in shown
    assert "read their terms of use first" in shown  # what to do, not what the terms cover
    assert "apply" not in cli.NOTICE


def test_python_dash_m_runs_the_cli() -> None:
    done = subprocess.run(
        [sys.executable, "-m", "fx_tick_fetch", "--version"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert done.returncode == 0
    assert done.stdout == f"{__version__}\n"
    assert done.stderr == ""


def test_importing_the_module_does_not_run_the_cli() -> None:
    import importlib

    module = importlib.import_module("fx_tick_fetch.__main__")

    assert module.main is cli.main


def test_running_the_module_as_main_exits_with_the_code_of_main(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["fx-tick-fetch", "--version"])
    monkeypatch.delitem(sys.modules, "fx_tick_fetch.__main__", raising=False)

    with pytest.raises(SystemExit) as e:
        runpy.run_module("fx_tick_fetch.__main__", run_name="__main__")

    assert e.value.code == 0
    assert capsys.readouterr().out == f"{__version__}\n"


def test_the_default_remote_is_the_real_one_logging_into_the_store(
    monkeypatch: pytest.MonkeyPatch, data_dir: Path
) -> None:
    logs: list[object] = []

    def fake_open(log: object = None) -> Remote:
        logs.append(log)

        return FakeRemote({})

    monkeypatch.setattr(cli, "open_remote", fake_open)
    store = Store(data_dir)

    assert cli._open_remote(store) is not None
    assert cli._open_remote(Store(data_dir / "nope", create=False)) is not None
    assert logs[0] == store.log
    assert logs[1] is None


# ---- argument parsing -------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["yesterday", "20220601", "", "2022/06/01", "2022-6-1"])
def test_a_bad_date_is_an_argument_error(capsys: pytest.CaptureFixture[str], bad: str) -> None:
    err = parse_error(capsys, "ticks", "EUR/USD", bad, "2022-06-03")

    assert "is not a day: write it YYYY-MM-DD" in err


@pytest.mark.parametrize("bad", ["2022-13-01", "2022-02-30", "0000-01-01"])
def test_a_day_the_calendar_lacks_is_told_apart_from_a_wrong_form(
    capsys: pytest.CaptureFixture[str], bad: str
) -> None:
    err = parse_error(capsys, "ticks", "EUR/USD", bad, "2022-06-03")

    assert f"'{bad}' is not a day of the calendar" in err
    assert "YYYY-MM-DD" not in err


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf", "-1", "-0.5", "abc", ""])
def test_a_bad_max_mb_is_an_argument_error(capsys: pytest.CaptureFixture[str], bad: str) -> None:
    err = parse_error(capsys, "ticks", *THREE_DAYS, "--max-mb", bad)

    assert "--max-mb" in err


@pytest.mark.parametrize("bad", ["0", "17", "99", "-1", "abc", "1.5"])
def test_a_bad_jobs_is_an_argument_error(capsys: pytest.CaptureFixture[str], bad: str) -> None:
    err = parse_error(capsys, "candles", *THREE_DAYS, "--jobs", bad)

    assert "--jobs" in err


def test_a_negative_sample_is_an_argument_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert "must be 0 or more" in parse_error(capsys, "verify", "--sample", "-1")


def test_a_sample_that_is_not_a_number_is_an_argument_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert "not a whole number" in parse_error(capsys, "verify", "--sample", "many")


def test_a_bad_side_or_timeframe_is_an_argument_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert "invalid choice" in parse_error(capsys, "candles", *THREE_DAYS, "--side", "MID")
    assert "invalid choice" in parse_error(capsys, "candles", *THREE_DAYS, "--timeframe", "5m")
    assert "invalid choice" in parse_error(
        capsys, "export", "candles", *THREE_DAYS, "--side", "both"
    )


def test_a_date_missing_is_an_argument_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert "required" in parse_error(capsys, "ticks", "EUR/USD", "2022-06-01")


@pytest.mark.parametrize("value", ["1", "16"])
def test_jobs_at_the_edges_are_accepted(run: Runner, value: str) -> None:
    out = run("ticks", *THREE_DAYS, "--jobs", value, "--dry-run", remote=FakeRemote(tick_bucket(1)))

    assert out.code == 0


# ---- ping -------------------------------------------------------------------------------


def test_ping_says_the_credentials_work(run: Runner, data_dir: Path) -> None:
    out = run("ping", remote=FakeRemote({}))

    assert out.code == 0
    assert out.out == "ok: the credentials work and the bucket answers\n"
    assert not data_dir.exists()


def test_ping_that_lists_nothing_says_so(run: Runner) -> None:
    class Silent(FakeRemote):
        def ping(self) -> bool:
            return False

    out = run("ping", remote=Silent({}))

    assert (out.code, out.out) == (0, "answered, nothing listed\n")


# ---- instruments ------------------------------------------------------------------------


@pytest.fixture
def instrument_bucket() -> FakeRemote:
    return FakeRemote(
        {
            "metadata/Instruments.bi5": b"",
            **tick_bucket(1),
            **tick_bucket(1, folder="XYZABC"),
            **tick_bucket(1, folder="DEUIDXEUR"),
            **tick_bucket(1, folder="USDJPY"),
        }
    )


def test_instruments_lists_names_with_their_scale(
    run: Runner, instrument_bucket: FakeRemote
) -> None:
    out = run("instruments", remote=instrument_bucket)

    assert out.code == 0
    assert out.out.splitlines() == [
        "DEUIDXEUR\tDEU.IDX/EUR\tscale 1000",
        "EURUSD\tEUR/USD\tscale 100000",
        "USDJPY\tUSD/JPY\tscale 1000",
        "XYZABC",
    ]
    assert out.err == (
        "4 of 4 instruments; 3 have a built-in price scale (the other needs --scale to export)\n"
    )


@pytest.mark.parametrize(
    ("pattern", "said"),
    [
        ("usdjpy", "1 of 4 instruments; 1 has a built-in price scale"),
        ("zzz", "0 of 4 instruments; 0 have a built-in price scale"),
        ("u", "3 of 4 instruments; 3 have a built-in price scale"),
        (
            "xyz",
            "1 of 4 instruments; none has a built-in price scale (export needs --scale)",
        ),
        (
            "",
            "4 of 4 instruments; 3 have a built-in price scale (the other needs --scale to export)",
        ),
    ],
)
def test_the_instruments_summary_counts_in_plain_words(
    run: Runner, instrument_bucket: FakeRemote, pattern: str, said: str
) -> None:
    """ "1 have", and "the rest need --scale" where every name shown had a scale."""
    out = run("instruments", *([pattern] if pattern else []), remote=instrument_bucket)

    assert out.err == said + "\n"


def test_instruments_writes_a_cache_and_does_not_ask_again(
    run: Runner, data_dir: Path, instrument_bucket: FakeRemote
) -> None:
    first = run("instruments", remote=instrument_bucket)
    cache = data_dir / "instruments.txt"
    lines = cache.read_text().splitlines()
    again = run("instruments")  # no bucket allowed: a hit in the cache needs no credentials

    assert lines[0] == f"# the bucket's instrument folders, {dt.datetime.now(dt.UTC).date()}"
    assert lines[1:] == ["DEUIDXEUR", "EURUSD", "USDJPY", "XYZABC"]
    # the same bytes on every system: text mode would end the lines with \r\n on Windows
    assert cache.read_bytes().endswith(b"\nDEUIDXEUR\nEURUSD\nUSDJPY\nXYZABC\n")
    assert instrument_bucket.dir_lists == 1
    assert again.out == first.out
    assert run.opened == 1


def test_instruments_refresh_asks_the_bucket_again(
    run: Runner, data_dir: Path, instrument_bucket: FakeRemote
) -> None:
    run("instruments", remote=instrument_bucket)
    instrument_bucket.objects.update(tick_bucket(1, folder="NEWPAIR"))

    stale = run("instruments")
    fresh = run("instruments", "--refresh", remote=instrument_bucket)

    assert "NEWPAIR" not in stale.out
    assert "NEWPAIR\n" in fresh.out
    assert instrument_bucket.dir_lists == 2
    assert "NEWPAIR" in (data_dir / "instruments.txt").read_text()


@pytest.mark.parametrize(
    ("pattern", "names"),
    [
        ("EUR", ["DEUIDXEUR", "EURUSD"]),
        ("eur", ["DEUIDXEUR", "EURUSD"]),
        ("EUR/USD", ["EURUSD"]),
        ("deu.idx", ["DEUIDXEUR"]),
        ("XYZ", ["XYZABC"]),
        ("NOPE", []),
    ],
)
def test_instruments_pattern_filters_by_substring(
    run: Runner, instrument_bucket: FakeRemote, pattern: str, names: list[str]
) -> None:
    out = run("instruments", pattern, remote=instrument_bucket)

    assert [line.split("\t")[0] for line in out.out.splitlines()] == names
    assert out.err.startswith(f"{len(names)} of 4 instruments")


def test_instruments_ignores_comments_and_blank_lines_of_the_cache(
    run: Runner, data_dir: Path
) -> None:
    data_dir.mkdir()
    (data_dir / "instruments.txt").write_text("# a comment\n\nEURUSD\n\nXYZABC\n")

    out = run("instruments")

    assert [line.split("\t")[0] for line in out.out.splitlines()] == ["EURUSD", "XYZABC"]


def test_instruments_pattern_finds_a_folder_with_lowercase_letters_in_any_case(
    run: Runner, data_dir: Path
) -> None:
    data_dir.mkdir()
    (data_dir / "instruments.txt").write_text("BAYGnDEEUR\nBAYNDEEUR\nEURUSD\n")

    for pattern in ("baygn", "BAYGN", "BAYGn.DE", "bayGN"):
        out = run("instruments", pattern)
        assert out.out.splitlines() == ["BAYGnDEEUR"], pattern


def test_ticks_of_an_instrument_with_lowercase_letters_in_its_folder(
    run: Runner, data_dir: Path
) -> None:
    """Typed as the bucket writes it, the folder keeps its case: on the way to the bucket, in
    the store and in the export."""
    remote = FakeRemote(tick_bucket(1, folder="BAYGnDEEUR"))

    fetched = run("ticks", "BAYGn.DE/EUR", "2022-06-01", "2022-06-01", remote=remote)
    exported = run("export", "ticks", "BAYGnDEEUR", "2022-06-01", "2022-06-01", "--scale", "1000")

    assert fetched.code == 0
    assert (data_dir / "BAYGnDEEUR" / "2022" / "05" / "01_ticks.bi5").is_file()
    assert exported.code == 0
    assert len(exported.out.splitlines()) == 2


def test_an_instrument_typed_in_one_case_is_not_found_under_a_mixed_case_folder(
    run: Runner,
) -> None:
    remote = FakeRemote(tick_bucket(1, folder="BAYGnDEEUR"))

    out = run("ticks", "baygndeeur", "2022-06-01", "2022-06-01", remote=remote)

    assert out.code == 2
    assert "no instrument folder BAYGNDEEUR" in out.err
    assert "case-sensitive" in out.err


# ---- info -------------------------------------------------------------------------------


def history_bytes() -> bytes:
    first = int(dt.datetime(2003, 5, 4, 21, 1, tzinfo=dt.UTC).timestamp()) * 1000
    day_first = int(dt.datetime(1986, 2, 10, tzinfo=dt.UTC).timestamp()) * 1000

    return b"".join(
        struct.pack(">qq", p, t)
        for p, t in ((0, first), (60_000, first), (3_600_000, first), (86_400_000, day_first))
    )


@pytest.fixture
def info_bucket() -> FakeRemote:
    objects = {
        f"{F}/metadata/HistoryStart.bi5": history_bytes(),
        **tick_bucket(1, 2, 3),
        minute_unit(F, "BID", day(3)).key: one_candle(),
        hour_unit(F, "BID", 2022, 5).key: one_candle(),
        day_unit_month(F, "BID", 2022, 5).key: one_candle(),
        day_unit_year(F, "BID", 2021).key: one_candle(),
        # an older month, which must not be the newest
        tick_unit(F, dt.date(2022, 3, 9)).key: one_tick(),
    }

    return FakeRemote(objects)


def test_info_reports_the_start_and_the_newest_files(
    run: Runner, data_dir: Path, info_bucket: FakeRemote
) -> None:
    out = run("info", "EUR/USD", remote=info_bucket)

    assert out.code == 0
    assert out.out.splitlines() == [
        "EURUSD (EUR/USD), price scale 100000",
        "  first ticks           2003-05-04 21:01:00 UTC",
        "  first minute candles  2003-05-04 21:01:00 UTC",
        "  first hourly candles  2003-05-04 21:01:00 UTC",
        "  first daily candles   1986-02-10 00:00:00 UTC",
        "  last tick file          2022-06-03",
        "  last minute file        2022-06-03",
        "  newest hourly file      2022-05",
        "  newest daily month file 2022-05",
    ]
    assert "HistoryStart" in out.err
    assert not data_dir.exists()  # info never writes


def test_info_says_unknown_for_a_period_the_bucket_does_not_give(run: Runner) -> None:
    bucket = FakeRemote({f"{F}/metadata/HistoryStart.bi5": b"", **tick_bucket(1)})

    out = run("info", "EURUSD", remote=bucket)

    assert out.code == 0
    assert "  first ticks           unknown" in out.out
    assert "  newest hourly file      none in the newest 3 months" in out.out
    assert "  last minute file        none found" in out.out


def test_info_on_an_instrument_without_a_scale(run: Runner) -> None:
    bucket = FakeRemote(
        {"XYZABC/metadata/HistoryStart.bi5": b"", **tick_bucket(1, folder="XYZABC")}
    )

    out = run("info", "xyz/abc", remote=bucket)

    assert out.out.splitlines()[0] == "XYZABC: no built-in price scale (export needs --scale)"


def test_info_on_an_instrument_the_bucket_lacks(run: Runner) -> None:
    out = run("info", "NOPE", remote=FakeRemote(tick_bucket(1)))

    assert out.code == 2
    assert "the bucket has no instrument folder NOPE" in out.err
    assert out.out == ""


@pytest.mark.parametrize(
    ("history", "why"),
    [({f"{F}/metadata/HistoryStart.bi5": b"x" * 17}, "not a whole number of pairs"), ({}, "no ")],
)
def test_info_without_a_readable_history_start_still_answers(
    run: Runner, history: dict[str, bytes], why: str
) -> None:
    """The file is undocumented and may be missing: the rest of the answer does not need it."""
    out = run("info", "EURUSD", remote=FakeRemote({**history, **tick_bucket(1)}))

    assert out.code == 0
    assert "  first ticks           unknown" in out.out
    assert "  last tick file          2022-06-01" in out.out
    assert out.err.startswith("note: the first times are unknown (")
    assert why in out.err.splitlines()[0]
    # and it does not go on to say where the first times come from
    assert out.err.splitlines()[1:] == ["hourly and daily files appear once their month is over"]


def test_info_with_a_history_start_far_too_large_still_answers(run: Runner) -> None:
    """The file is read with a limit. Over it, the real client refuses; that ended `info`
    with a message about a listing that was never made."""
    key = f"{F}/metadata/HistoryStart.bi5"
    out = run("info", "EURUSD", remote=FakeRemote({key: b"x" * 5000, **tick_bucket(1)}))

    assert out.code == 0
    assert "  last tick file          2022-06-01" in out.out
    assert out.err.splitlines()[0] == (
        f"note: the first times are unknown ({key}: larger than 4,096 bytes, not the small "
        f"file this tool knows)"
    )


# ---- ticks and candles: fetching --------------------------------------------------------


def test_ticks_downloads_what_the_range_needs(run: Runner, data_dir: Path) -> None:
    bucket = FakeRemote(tick_bucket(1, 2, 3))

    out = run("ticks", *THREE_DAYS, remote=bucket)

    assert out.code == 0
    lines = out.out.splitlines()
    assert lines[0] == (
        "3 files: 0 already held, 0 known to be absent, 3 to download (120 bytes), "
        "0 not in the bucket"
    )
    assert lines[1].startswith("estimated AWS cost: under $0.01 for 120 bytes, ")
    assert "3 GET and 1 LIST request (" in lines[1]
    assert lines[2] == "downloaded 3 files (120 bytes); 0 recorded as not in the bucket"
    assert "3/3 files" in out.err
    assert sorted(bucket.requested) == sorted(tick_bucket(1, 2, 3))
    store = Store(data_dir)
    assert store.held() == sorted(tick_bucket(1, 2, 3))
    assert all(store.read(k) == one_tick() for k in store.held())


def test_a_second_identical_run_downloads_and_asks_for_nothing(run: Runner) -> None:
    bucket = FakeRemote(tick_bucket(1, 2, 3))
    run("ticks", *THREE_DAYS, remote=bucket)
    gets, lists = bucket.gets, bucket.lists

    out = run("ticks", *THREE_DAYS, remote=bucket)

    assert out.code == 0
    assert out.out.splitlines() == [
        "3 files: 3 already held, 0 known to be absent, 0 to download (0.0 MB), "
        "0 not in the bucket",
        "downloaded 0 files (0.0 MB); 0 recorded as not in the bucket",
    ]
    assert (bucket.gets, bucket.lists) == (gets, lists)


def test_a_day_the_bucket_lacks_is_recorded_and_not_asked_for_again(run: Runner) -> None:
    bucket = FakeRemote(tick_bucket(1, 3))
    first = run("ticks", *THREE_DAYS, remote=bucket)
    lists = bucket.lists

    second = run("ticks", *THREE_DAYS, remote=bucket)

    assert "1 not in the bucket" in first.out
    assert "1 recorded as not in the bucket" in first.out
    assert "1 known to be absent" in second.out
    assert bucket.lists == lists


def test_refetch_absent_asks_the_bucket_again(run: Runner) -> None:
    bucket = FakeRemote(tick_bucket(1, 3))
    run("ticks", *THREE_DAYS, remote=bucket)
    bucket.objects.update(tick_bucket(2))

    out = run("ticks", *THREE_DAYS, "--refetch-absent", remote=bucket)

    assert "1 to download" in out.out
    assert "downloaded 1 file (" in out.out
    assert bucket.requested[-1] == tick_unit(F, day(2)).key


def test_dry_run_counts_prices_and_downloads_nothing(run: Runner, data_dir: Path) -> None:
    bucket = FakeRemote(tick_bucket(1, 2))

    out = run("ticks", *THREE_DAYS, "--dry-run", remote=bucket)

    assert out.code == 0
    lines = out.out.splitlines()
    assert lines[0] == (
        "3 files: 0 already held, 0 known to be absent, 2 to download (80 bytes), "
        "1 not in the bucket"
    )
    assert lines[1].startswith("estimated AWS cost: under $0.01 for 80 bytes, ")
    assert "2 GET and 1 LIST request (" in lines[1]
    assert lines[-1].startswith("dry run: nothing was downloaded.")
    assert bucket.gets == 0
    assert bucket.lists == 1
    store = Store(data_dir, create=False)
    assert store.index == {}
    assert not store.index_file.exists()
    assert not store.log_file.exists()
    assert not list(data_dir.rglob("*.bi5"))
    assert "that is over the cap" not in out.out


def test_dry_run_over_the_cap_says_so_but_exits_zero(run: Runner) -> None:
    bucket = FakeRemote(tick_bucket(1, 2, 3))

    out = run("ticks", *THREE_DAYS, "--dry-run", "--max-mb", "0", remote=bucket)

    assert out.code == 0
    assert "that is over the cap of 0.0 MB: a real run would refuse (raise --max-mb)" in out.out
    assert bucket.gets == 0


def test_a_real_run_over_the_cap_exits_three_and_downloads_nothing(
    run: Runner, data_dir: Path
) -> None:
    bucket = FakeRemote(tick_bucket(1, 2, 3))

    out = run("ticks", *THREE_DAYS, "--max-mb", "0", remote=bucket)

    assert out.code == 3
    assert out.err == (
        "fx-tick-fetch: 3 files would be 120 bytes, over the cap of 0.0 MB: nothing was "
        "downloaded (raise --max-mb if you mean it)\n"
    )
    assert bucket.gets == 0
    assert Store(data_dir).held() == []
    assert not list(data_dir.rglob("*.bi5"))


def test_a_cap_big_enough_lets_the_run_through(run: Runner) -> None:
    out = run("ticks", *THREE_DAYS, "--max-mb", "0.001", remote=FakeRemote(tick_bucket(1, 2, 3)))

    assert out.code == 0


MIB = 1024 * 1024


def bucket_of(nbytes: int) -> FakeRemote:
    """Three tick days that are ``nbytes`` together. A fetch decodes nothing, so the first
    file is filler; the bytes are really there, and a real run can download them."""
    small = one_tick()
    files = tick_bucket(2, 3)
    files[tick_unit(F, day(1)).key] = b"\x01" * (nbytes - 2 * len(small))

    return FakeRemote(files)


class _ListsOtherSizes(FakeRemote):
    """A bucket whose listing gives the first day a size of the test's choosing. The cap is
    held against the listing, so a hundred megabytes need not exist to stand on its edge."""

    def __init__(self, first_day_is: int) -> None:
        super().__init__(tick_bucket(1, 2, 3))
        self.first_day_is = first_day_is

    def list_prefix(self, prefix: str) -> dict[str, tuple[int, str]]:
        listed = super().list_prefix(prefix)
        first = tick_unit(F, day(1)).key

        return {k: ((self.first_day_is if k == first else n), e) for k, (n, e) in listed.items()}


def listing_of(nbytes: int) -> _ListsOtherSizes:
    """Three tick days listed as ``nbytes`` together."""
    return _ListsOtherSizes(nbytes - 2 * len(one_tick()))


def test_a_megabyte_of_the_cap_is_1_048_576_bytes_and_a_plan_of_exactly_that_runs(
    run: Runner, data_dir: Path
) -> None:
    """Every test of a real run's cap used `--max-mb 0`, and zero megabytes are zero bytes
    in any unit: the cap could be read as gigabytes, doubled, or dropped for any value but
    zero, and nothing noticed."""
    bucket = bucket_of(MIB)

    out = run("ticks", *THREE_DAYS, "--max-mb", "1", remote=bucket)

    assert out.code == 0
    assert bucket.gets == 3
    assert sum(size for size, _, _ in Store(data_dir).index.values()) == MIB


def test_one_byte_over_a_cap_of_a_megabyte_is_refused_and_nothing_is_downloaded(
    run: Runner, data_dir: Path
) -> None:
    bucket = bucket_of(MIB + 1)

    out = run("ticks", *THREE_DAYS, "--max-mb", "1", remote=bucket)

    assert out.code == 3
    assert out.err == (
        "fx-tick-fetch: 3 files would be 1.0 MB (1,048,577 bytes), over the cap of 1.0 MB: "
        "nothing was downloaded (raise --max-mb if you mean it)\n"
    )
    assert bucket.gets == 0
    assert Store(data_dir).held() == []
    assert not list(data_dir.rglob("*.bi5"))


def test_half_a_megabyte_is_a_cap_too(run: Runner, tmp_path: Path) -> None:
    at, over = bucket_of(MIB // 2), bucket_of(MIB // 2 + 1)

    fits = run("ticks", *THREE_DAYS, "--max-mb", "0.5", remote=at, data_dir=tmp_path / "a")
    too_much = run("ticks", *THREE_DAYS, "--max-mb", "0.5", remote=over, data_dir=tmp_path / "b")

    assert (fits.code, at.gets) == (0, 3)
    assert (too_much.code, over.gets) == (3, 0)
    assert "(524,289 bytes), over the cap of 0.5 MB" in too_much.err


OVER_THE_CAP = "that is over the cap of"


@pytest.mark.parametrize(
    ("option", "cap", "shown"),
    [(["--max-mb", "1"], MIB, "1.0 MB"), ([], 100 * MIB, "100.0 MB")],
    ids=["one-megabyte", "the-default"],
)
def test_a_dry_run_says_over_the_cap_one_byte_past_it_and_not_at_it(
    run: Runner, option: list[str], cap: int, shown: str
) -> None:
    at, over = listing_of(cap), listing_of(cap + 1)

    exactly = run("ticks", *THREE_DAYS, "--dry-run", *option, remote=at)
    one_more = run("ticks", *THREE_DAYS, "--dry-run", *option, remote=over)

    assert (exactly.code, one_more.code) == (0, 0)
    assert OVER_THE_CAP not in exactly.out
    assert f"{OVER_THE_CAP} {shown}: a real run would refuse (raise --max-mb)" in one_more.out
    assert (at.gets, over.gets) == (0, 0)


def test_the_default_cap_is_a_hundred_megabytes_to_the_byte(run: Runner, data_dir: Path) -> None:
    """No `--max-mb` at all: 104,857,600 bytes pass the cap and 104,857,601 do not. The
    listing says the sizes; the first file is not that long, so the run that passes the cap
    stops at its first download, which is how it is seen to have started."""
    at, over = listing_of(100 * MIB), listing_of(100 * MIB + 1)

    started = run("ticks", *THREE_DAYS, "--jobs", "1", remote=at)
    refused = run("ticks", *THREE_DAYS, remote=over)

    assert started.code == 4  # fewer bytes than listed: no megabytes were made for this test
    assert "over the cap" not in started.err
    assert at.gets >= 1
    assert refused.code == 3
    assert refused.err == (
        "fx-tick-fetch: 3 files would be 100.0 MB (104,857,601 bytes), over the cap of "
        "100.0 MB: nothing was downloaded (raise --max-mb if you mean it)\n"
    )
    assert over.gets == 0
    assert tick_unit(F, day(1)).key not in Store(data_dir).held()


def test_a_dry_run_that_listed_and_found_nothing_does_not_say_no_request_was_made(
    run: Runner,
) -> None:
    """The instrument is there, the range's days are not: one listing was made and billed."""
    bucket = FakeRemote(tick_bucket(1))

    out = run("ticks", "EUR/USD", "2022-06-02", "2022-06-03", "--dry-run", remote=bucket)

    assert out.code == 0
    assert bucket.lists == 1
    assert "no request was made" not in out.out
    assert out.out.splitlines()[0] == (
        "2 files: 0 already held, 0 known to be absent, 0 to download (0.0 MB), 2 not in the bucket"
    )
    assert "0 GET and 1 LIST request" in out.out
    assert out.out.splitlines()[-1].startswith("dry run: nothing was downloaded.")


def test_a_dry_run_honours_refetch_absent(run: Runner, data_dir: Path) -> None:
    """A day recorded as not in the bucket, which has it by now: the dry run of the same
    command must show what the real run would do."""
    Store(data_dir).store_absent(tick_unit(F, day(2)).key)
    seeded(data_dir, tick_bucket(1))
    bucket = FakeRemote(tick_bucket(1, 2, 3))

    plain = run("ticks", *THREE_DAYS, "--dry-run", remote=bucket)
    asked_after_plain = bucket.lists
    again = run("ticks", *THREE_DAYS, "--dry-run", "--refetch-absent", remote=bucket)

    assert plain.out.splitlines()[0] == (
        "3 files: 1 already held, 1 known to be absent, 1 to download (40 bytes), "
        "0 not in the bucket"
    )
    assert again.out.splitlines()[0] == (
        "3 files: 1 already held, 0 known to be absent, 2 to download (80 bytes), "
        "0 not in the bucket"
    )
    assert (asked_after_plain, bucket.lists, bucket.gets) == (1, 2, 0)


@pytest.mark.parametrize("jobs", ["1", "2", "16"])
def test_ticks_with_any_number_of_jobs(run: Runner, data_dir: Path, jobs: str) -> None:
    bucket = FakeRemote(tick_bucket(1, 2, 3))

    out = run("ticks", *THREE_DAYS, "--jobs", jobs, remote=bucket)

    assert out.code == 0
    assert len(Store(data_dir).held()) == 3


def test_candles_default_to_minutes_of_both_sides(run: Runner) -> None:
    keys = {minute_unit(F, s, day(d)).key: one_candle() for d in (1, 2, 3) for s in ("BID", "ASK")}
    bucket = FakeRemote(keys)

    out = run("candles", *THREE_DAYS, remote=bucket)

    assert out.code == 0
    assert "6 files" in out.out
    assert sorted(bucket.requested) == sorted(keys)


def test_candles_of_one_side_ask_for_that_side_only(run: Runner) -> None:
    keys = {minute_unit(F, s, day(d)).key: one_candle() for d in (1, 2, 3) for s in ("BID", "ASK")}
    bucket = FakeRemote(keys)

    out = run("candles", *THREE_DAYS, "--side", "ASK", remote=bucket)

    assert out.code == 0
    assert "3 files" in out.out
    assert all("/ASK_" in k for k in bucket.requested)
    assert len(bucket.requested) == 3


def test_hourly_candles_are_one_file_per_month(run: Runner) -> None:
    keys = {hour_unit(F, "BID", 2022, m).key: one_candle() for m in (5, 6)}
    bucket = FakeRemote(keys)

    out = run(
        "candles", "EUR/USD", "2022-05-10", "2022-06-20", "--timeframe", "1h", "--side", "BID",
        remote=bucket,
    )  # fmt: skip

    assert out.code == 0
    assert "2 files" in out.out
    # the two are fetched in parallel: which one asks first is not decided
    assert sorted(bucket.requested) == sorted(keys)
    assert min(bucket.requested).endswith("2022/04/BID_candles_hour_1.bi5")  # May: month 04


def test_daily_candles_of_finished_years_are_year_files(run: Runner) -> None:
    keys = {day_unit_year(F, s, y).key: one_candle() for y in (2021, 2022) for s in ("BID", "ASK")}
    bucket = FakeRemote(keys)

    out = run("candles", "EUR/USD", "2021-03-01", "2022-03-01", "--timeframe", "1d", remote=bucket)

    assert out.code == 0
    assert "4 files" in out.out
    assert sorted(bucket.requested) == sorted(keys)


def test_a_year_without_a_year_file_is_fetched_as_its_month_files(run: Runner) -> None:
    """As in the bucket: an instrument that stopped in July 2017 has the month files of
    January to July 2017 and no year file. Its daily candles were out of reach."""
    year = ("candles", "EUR/USD", "2017-01-01", "2017-12-31", "--timeframe", "1d")
    held = [day_unit_month(F, s, 2017, m).key for m in range(1, 8) for s in ("BID", "ASK")]
    bucket = FakeRemote(dict.fromkeys(held, one_candle()))

    out = run(*year, remote=bucket)

    assert out.code == 0
    assert out.out.splitlines()[:2] == [
        "26 files: 0 already held, 0 known to be absent, 14 to download (532 bytes), "
        "12 not in the bucket",
        "the bucket has no year-level daily file for 2017: the month files of the range "
        "are used instead",
    ]
    assert "downloaded 14 files (532 bytes); 12 recorded as not in the bucket" in out.out
    assert sorted(bucket.requested) == sorted(held)
    assert bucket.lists == 2 + 12  # the two year files, then one listing per month

    again = run(*year, remote=bucket)

    assert "26 files: 14 already held, 12 known to be absent, 0 to download" in again.out
    assert (bucket.lists, bucket.gets) == (14, 14)  # nothing was asked the second time

    gaps = run("gaps", *year)

    assert gaps.code == 0
    assert gaps.out.splitlines()[:2] == [
        "1d BID candles EURUSD 2017-01-01..2017-12-31: 7 held, 5 known absent, 0 not held",
        "  known absent: 2017-08, 2017-09, 2017-10, 2017-11, 2017-12",
    ]

    export = run("export", *year)

    assert export.code == 0
    assert len(export.out.splitlines()) == 1 + 7  # the header, and one bar from each month


def test_a_dry_run_says_the_month_files_stand_in_and_counts_their_listings(run: Runner) -> None:
    june = day_unit_month(F, "BID", 2017, 6).key
    bucket = FakeRemote({june: one_candle()})

    out = run(
        "candles", "EUR/USD", "2017-06-01", "2017-06-30", "--timeframe", "1d", "--side", "BID",
        "--dry-run", remote=bucket,
    )  # fmt: skip

    assert out.code == 0
    assert "2 files: 0 already held, 0 known to be absent, 1 to download" in out.out
    assert "no year-level daily file for 2017" in out.out
    # the year file; nothing there, so the folder; then June
    assert "1 GET and 3 LIST requests" in out.out
    assert (bucket.lists, bucket.dir_lists, bucket.gets) == (2, 1, 0)


def test_in_january_the_year_just_ended_is_fetched_by_month(
    run: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fetched by month on 31 December and still so on 1 January: the year file is not asked
    for until a month after the year."""
    for module in (cli, layout, export, checks):
        monkeypatch.setattr(module, "utc_today", lambda: dt.date(2027, 1, 1))
    june = day_unit_month(F, "BID", 2026, 6).key
    bucket = FakeRemote({june: one_candle()})
    argv = ("EUR/USD", "2026-06-01", "2026-06-30", "--timeframe", "1d", "--side", "BID")

    out = run("candles", *argv, remote=bucket)

    assert out.code == 0
    assert bucket.requested == [june]
    assert run("gaps", "candles", *argv).code == 0


def test_an_instrument_without_a_scale_fetches_and_says_what_export_needs(
    run: Runner, data_dir: Path
) -> None:
    bucket = FakeRemote(tick_bucket(1, 2, 3, folder="XYZABC"))

    out = run("ticks", "XYZ/ABC", "2022-06-01", "2022-06-03", remote=bucket)

    assert out.code == 0
    assert "downloaded 3 files" in out.out
    assert "note: XYZABC has no built-in price scale; `export` needs --scale N" in out.err
    assert len(Store(data_dir).held()) == 3


def test_an_instrument_with_a_scale_prints_no_scale_note(run: Runner) -> None:
    out = run("ticks", *THREE_DAYS, remote=FakeRemote(tick_bucket(1, 2, 3)))

    assert "no built-in price scale" not in out.err


def test_a_misspelled_instrument_is_an_error_not_three_absent_days(
    run: Runner, data_dir: Path
) -> None:
    out = run("ticks", "EUR/USX", "2022-06-01", "2022-06-03", remote=FakeRemote(tick_bucket(1)))

    assert out.code == 2
    assert "the bucket has no instrument folder EURUSX" in out.err
    assert Store(data_dir).absent() == []


def test_a_name_that_is_not_an_instrument_is_an_error(run: Runner) -> None:
    out = run("ticks", "EUR USD", "2022-06-01", "2022-06-03")

    assert out.code == 2
    assert "is not an instrument name" in out.err
    assert run.opened == 0  # no credentials needed to see that


def test_an_end_before_the_start_is_an_error(run: Runner) -> None:
    out = run("ticks", "EUR/USD", "2022-06-03", "2022-06-01")

    assert out.code == 2
    assert "before the start day" in out.err
    assert run.opened == 0


def test_a_day_that_is_not_settled_is_refused_without_allow_recent(run: Runner) -> None:
    today = dt.datetime.now(dt.UTC).date()
    bucket = FakeRemote({tick_unit(F, today).key: one_tick()})

    out = run("ticks", "EUR/USD", str(today), str(today), remote=bucket)

    assert out.code == 2
    assert "is not settled yet" in out.err
    assert "--allow-recent overrides" in out.err
    assert bucket.gets == 0


def test_allow_recent_fetches_a_day_that_is_not_settled(run: Runner, data_dir: Path) -> None:
    today = dt.datetime.now(dt.UTC).date()
    key = tick_unit(F, today).key
    bucket = FakeRemote({key: one_tick()})

    out = run("ticks", "EUR/USD", str(today), str(today), "--allow-recent", remote=bucket)

    assert out.code == 0
    assert "downloaded 1 file (" in out.out
    assert Store(data_dir).held() == [key]


def test_a_recent_day_the_bucket_lacks_is_not_recorded_as_absent(
    run: Runner, data_dir: Path
) -> None:
    today = dt.datetime.now(dt.UTC).date()
    bucket = FakeRemote(tick_bucket(1))  # the instrument exists, today's file does not yet

    out = run("ticks", "EUR/USD", str(today), str(today), "--allow-recent", remote=bucket)

    assert out.code == 0
    assert (
        "1 file not published yet (too new to call absent); it will be asked for again" in out.out
    )
    assert Store(data_dir).absent() == []


def test_a_multipart_etag_is_reported_as_unverified(run: Runner) -> None:
    key = tick_unit(F, day(1)).key
    bucket = FakeRemote({key: one_tick()}, etags={key: "abc-2"})

    out = run("ticks", "EUR/USD", "2022-06-01", "2022-06-01", remote=bucket)

    assert out.code == 0
    assert "1 file with a multipart ETag: size checked, hash not" in out.out


# ---- fetch failures ---------------------------------------------------------------------


@pytest.mark.parametrize("jobs", ["1", "4"])
def test_a_failed_download_is_a_remote_error(run: Runner, data_dir: Path, jobs: str) -> None:
    bucket = FakeRemote(tick_bucket(1, 2, 3))
    bucket.fail_on.add(tick_unit(F, day(2)).key)

    out = run("ticks", *THREE_DAYS, "--jobs", jobs, remote=bucket)

    assert out.code == 4
    assert f"injected failure for {tick_unit(F, day(2)).key}" in out.err
    assert tick_unit(F, day(2)).key not in Store(data_dir).held()


def test_a_download_that_does_not_match_the_listing_is_not_stored(
    run: Runner, data_dir: Path
) -> None:
    # the bytes that arrive hash to something other than the ETag the listing gave
    bucket = FakeRemote(tick_bucket(1, 2, 3), etags=dict.fromkeys(tick_bucket(1, 2, 3), "f" * 32))

    out = run("ticks", *THREE_DAYS, "--jobs", "1", remote=bucket)

    assert out.code == 4
    assert "does not match the bucket's size/ETag; not stored" in out.err
    assert Store(data_dir).held() == []


def test_a_download_longer_than_the_listing_said_is_not_stored(run: Runner, data_dir: Path) -> None:
    bucket = FakeRemote(tick_bucket(1))
    bucket.too_long = True

    out = run("ticks", "EUR/USD", "2022-06-01", "2022-06-01", remote=bucket)

    assert out.code == 4
    assert Store(data_dir).held() == []


@pytest.mark.parametrize(
    "argv",
    [
        ["ping"],
        ["instruments"],
        ["info", "EUR/USD"],
        ["ticks", *THREE_DAYS],
        ["ticks", *THREE_DAYS, "--dry-run"],
        ["candles", *THREE_DAYS],
        ["verify"],
    ],
)
@pytest.mark.parametrize("error", [CredentialsError("no credentials"), NetworkError("no network")])
def test_a_bucket_that_cannot_be_reached_is_exit_four(
    run: Runner, argv: list[str], error: RemoteError
) -> None:
    seeded_ok = run.data_dir  # verify needs something held to be worth asking the bucket
    if argv == ["verify"]:
        seeded(seeded_ok, {tick_unit(F, day(1)).key: one_tick()})

    out = run(*argv, make_remote=raising(error))

    assert out.code == 4
    assert out.err == f"fx-tick-fetch: {error}\n"
    assert out.out == ""


def test_ctrl_c_during_a_fetch_is_exit_130_and_says_what_is_kept(run: Runner) -> None:
    out = run("ticks", *THREE_DAYS, make_remote=raising(KeyboardInterrupt()))

    assert out.code == 130
    assert out.err == "interrupted: what was downloaded is kept, run it again to carry on\n"


@pytest.mark.parametrize(
    "argv", [["ping"], ["ticks", *THREE_DAYS, "--dry-run"], ["verify"], ["info", "EURUSD"]]
)
def test_ctrl_c_in_a_command_that_downloads_nothing_is_a_plain_interrupted(
    run: Runner, data_dir: Path, argv: list[str]
) -> None:
    seeded(data_dir, tick_bucket(1))

    out = run(*argv, make_remote=raising(KeyboardInterrupt()))

    assert out.code == 130
    assert out.err == "interrupted\n"


def test_ctrl_c_during_a_download_keeps_what_was_stored(run: Runner, data_dir: Path) -> None:
    bucket = FakeRemote(tick_bucket(1, 2, 3))
    real_get = bucket.get
    seen: list[str] = []

    def get(key: str, max_bytes: int | None = None) -> bytes:
        seen.append(key)
        if len(seen) == 2:
            raise KeyboardInterrupt
        return real_get(key, max_bytes)

    bucket.get = get  # type: ignore[method-assign]

    out = run("ticks", *THREE_DAYS, "--jobs", "1", remote=bucket)

    assert out.code == 130
    assert Store(data_dir).held() == [tick_unit(F, day(1)).key]


def test_the_first_ctrl_c_says_how_many_downloads_it_waits_for(
    capsys: pytest.CaptureFixture[str],
) -> None:
    ctrl_c = KeyboardInterrupt()

    cli._finishing(0, ctrl_c)
    assert capsys.readouterr().err == ""

    cli._finishing(1, ctrl_c)
    assert capsys.readouterr().err == (
        "interrupted: finishing the 1 download in flight, to keep it (Ctrl-C again drops it)\n"
    )

    cli._finishing(3, ctrl_c)
    assert capsys.readouterr().err == (
        "interrupted: finishing the 3 downloads in flight, to keep them (Ctrl-C again drops them)\n"
    )


def test_a_failed_download_says_how_many_downloads_it_waits_for(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Without a word the tool looked hung, and a Ctrl-C then hid the failure."""
    failed = RemoteError("K: what arrived does not match the bucket's size/ETag; not stored")

    cli._finishing(0, failed)
    assert capsys.readouterr().err == ""

    cli._finishing(2, failed)
    assert capsys.readouterr().err == (
        "a download failed: finishing the 2 downloads in flight, to keep them (Ctrl-C drops them)\n"
    )


def test_a_run_the_store_stopped_is_not_called_a_failed_download(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """index.csv could not be written: "a download failed" was said of downloads that had
    all arrived."""
    cli._finishing(3, OSError(errno.EACCES, "Permission denied"))

    assert capsys.readouterr().err == (
        "the run failed: finishing the 3 downloads in flight, to keep them (Ctrl-C drops them)\n"
    )


def test_downloads_that_ended_in_an_error_while_the_run_stopped_are_said(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """After a failure they are counted besides the one that stopped the run, which is
    reported last: "2 of the downloads in flight failed" was said after "finishing the 1
    download in flight", when three had failed in the same moment."""
    cli._lost(1, RemoteError("K: injected failure"))
    assert capsys.readouterr().err == "1 more download ended in an error: not kept\n"

    cli._lost(1234, RemoteError("K: injected failure"))
    assert capsys.readouterr().err == "1,234 more downloads ended in an error: not kept\n"

    cli._lost(2, KeyboardInterrupt())
    assert capsys.readouterr().err == "2 downloads ended in an error: not kept\n"


class _NobodyReads(io.StringIO):
    def write(self, s: str) -> int:
        raise BrokenPipeError(errno.EPIPE, "Broken pipe")


def test_a_message_nobody_can_read_any_more_does_not_end_the_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`fx-tick-fetch ticks ... 2>&1 | tee log`, then Ctrl-C: tee is gone, the "finishing"
    line cannot be printed, and that broken pipe replaced the interrupt (exit 120)."""
    monkeypatch.setattr(sys, "stderr", _NobodyReads())

    cli._finishing(3, KeyboardInterrupt())
    cli.warn("and a second line")


def test_ctrl_c_after_a_failed_download_shows_the_failure(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def abandoned(*args: object, **kwargs: object) -> None:
        raise Abandoned(RemoteError("K: injected failure"), 3)

    def hard_exit(code: int) -> None:
        raise SystemExit(code)

    monkeypatch.setattr(cli, "execute", abandoned)
    monkeypatch.setattr(os, "_exit", hard_exit)
    bucket = FakeRemote(tick_bucket(1, 2, 3))

    with pytest.raises(SystemExit) as e:
        cli.main(["--dir", str(data_dir), "ticks", *THREE_DAYS], make_remote=lambda store: bucket)

    assert e.value.code == 130
    assert capsys.readouterr().err == (
        "fx-tick-fetch: K: injected failure\n"
        "interrupted: the 3 downloads in flight are dropped. What was stored is kept, run it "
        "again to carry on\n"
    )


def test_a_second_ctrl_c_ends_the_process_at_once_and_inside_the_lock(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Downloads are still in flight then, and could still write: the lock must not be left
    before the process is gone, and the process must not wait for their threads (a third
    Ctrl-C during that wait was a traceback)."""
    left: list[tuple[int, bool]] = []

    def abandoned(*args: object, **kwargs: object) -> None:
        raise Abandoned(None, 1)

    def hard_exit(code: int) -> None:
        try:
            with Store(data_dir).exclusive():
                locked = False
        except StoreError:
            locked = True
        left.append((code, locked))
        raise SystemExit(code)

    monkeypatch.setattr(cli, "execute", abandoned)
    monkeypatch.setattr(os, "_exit", hard_exit)
    bucket = FakeRemote(tick_bucket(1, 2, 3))

    with pytest.raises(SystemExit):
        cli.main(["--dir", str(data_dir), "ticks", *THREE_DAYS], make_remote=lambda store: bucket)

    assert left == [(130, True)]
    assert capsys.readouterr().err == (
        "interrupted again: the download in flight is dropped. What was stored is kept, "
        "run it again to carry on\n"
    )


class _Waiting(FakeRemote):
    """A bucket whose downloads wait until the test lets them go."""

    def __init__(self, objects: dict[str, bytes]) -> None:
        super().__init__(objects)
        self.started = threading.Semaphore(0)
        self.go = threading.Event()

    def get(self, key: str, max_bytes: int | None = None) -> bytes:
        self.started.release()
        assert self.go.wait(30), "the test never let the downloads go"

        return super().get(key, max_bytes)


@pytest.mark.usefixtures("ctrl_c_is_pythons")
def test_two_ctrl_c_signals_end_a_fetch_at_once_and_inside_the_lock(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The whole way, with the signals a terminal sends: the first is told and waited on,
    the second ends the process from the signal's handler, the lock still held."""
    bucket = _Waiting(tick_bucket(1, 2, 3))
    wait, say = fetch_mod._next, cli._finishing
    sent: list[bool] = []
    left: list[tuple[int, bool]] = []

    def next_ended(ended: Any) -> Any:
        if not sent:
            for _ in range(2):
                assert bucket.started.acquire(timeout=30)
            sent.append(True)
            signal.raise_signal(signal.SIGINT)

        return wait(ended)

    def finishing(n: int, cause: BaseException) -> None:
        say(n, cause)
        signal.raise_signal(signal.SIGINT)
        time.sleep(0)  # the handler has run by now

    def hard_exit(code: int) -> None:
        try:
            with Store(data_dir).exclusive():
                locked = False
        except StoreError:
            locked = True
        left.append((code, locked))
        raise SystemExit(code)

    monkeypatch.setattr(fetch_mod, "_next", next_ended)
    monkeypatch.setattr(fetch_mod, "_SAME_PRESS", 0.0)  # every signal is a key press
    monkeypatch.setattr(cli, "_finishing", finishing)
    monkeypatch.setattr(os, "_exit", hard_exit)
    argv = ["--dir", str(data_dir), "ticks", *THREE_DAYS, "--jobs", "2"]

    try:
        with pytest.raises(SystemExit):
            cli.main(argv, make_remote=lambda store: bucket)
    finally:
        bucket.go.set()  # the test's process lives on: its two downloads end before it does
        for _ in range(200):
            if len(Store(data_dir).held()) == 2:
                break
            time.sleep(0.05)

    assert left == [(130, True)]
    assert capsys.readouterr().err == (
        "interrupted: finishing the 2 downloads in flight, to keep them (Ctrl-C again drops "
        "them)\n"
        "interrupted again: the 2 downloads in flight are dropped. What was stored is kept, run "
        "it again to carry on\n"
    )
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def _exits(monkeypatch: pytest.MonkeyPatch) -> None:
    def hard_exit(code: int) -> None:
        raise SystemExit(code)

    monkeypatch.setattr(os, "_exit", hard_exit)


def test_giving_up_with_nothing_in_flight_does_not_say_dropped(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The wait looks up every 50 ms: a Ctrl-C just after the last download in flight was
    stored said "the downloads in flight are dropped" of downloads that were all kept."""
    _exits(monkeypatch)

    with pytest.raises(SystemExit) as e:
        cli._abandon(None, 0)

    assert e.value.code == 130
    assert capsys.readouterr().err == (
        "interrupted again: what was downloaded is kept, run it again to carry on\n"
    )


def test_giving_up_ends_the_process_whatever_happens_to_the_message(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """It runs inside a signal handler, which can arrive in the middle of a write to the same
    stream: that write then refuses a second one. The lines go out another way, and the
    process ends in every case."""

    def refuses(*parts: object) -> None:
        raise RuntimeError("reentrant call inside <_io.BufferedWriter name='<stderr>'>")

    _exits(monkeypatch)
    monkeypatch.setattr(cli, "warn", refuses)

    with pytest.raises(SystemExit) as e:
        cli._abandon(RemoteError("K: injected failure"), 2)

    assert e.value.code == 130
    # without the count: the write that was in the way may have waited for its reader, and
    # the downloads went on being stored meanwhile
    assert capfd.readouterr().err == (
        "fx-tick-fetch: K: injected failure\n"
        "interrupted: downloads still in flight are dropped. What was stored is kept, run it "
        "again to carry on\n"
    )


def test_giving_up_says_once_what_was_said_before_the_stream_failed(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    said: list[object] = []

    def second_refused(*parts: object) -> None:
        if said:
            raise RuntimeError("reentrant call inside <_io.BufferedWriter name='<stderr>'>")
        said.append(parts[0])

    _exits(monkeypatch)
    monkeypatch.setattr(cli, "warn", second_refused)

    with pytest.raises(SystemExit):
        cli._abandon(RemoteError("K: injected failure"), 0)

    assert said == ["fx-tick-fetch: K: injected failure"]
    assert capfd.readouterr().err == (
        "interrupted: what was downloaded is kept, run it again to carry on\n"
    )


class _InterruptedFlush(io.StringIO):
    def flush(self) -> None:
        raise KeyboardInterrupt


def test_leaving_ends_the_process_even_when_an_interrupt_meets_the_flush(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Ctrl-C raised while the streams were flushed got past the exit: the command went on
    to leave the store's lock with downloads in flight."""
    _exits(monkeypatch)
    monkeypatch.setattr(sys, "stderr", _InterruptedFlush())

    with pytest.raises(SystemExit) as e:
        cli._leave(130)

    assert e.value.code == 130


def test_a_ctrl_c_on_top_of_a_failure_still_shows_the_failure(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An interrupt in the moment a run fails takes the failure's place: the only line was
    "interrupted", and nobody saw why the run had already stopped. Also with --jobs 1."""

    def fails_then_interrupted(*args: object, **kwargs: object) -> None:
        try:
            raise RemoteError("GET K: injected failure")
        finally:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli, "execute", fails_then_interrupted)
    bucket = FakeRemote(tick_bucket(1, 2, 3))
    argv = ["--dir", str(data_dir), "ticks", *THREE_DAYS, "--jobs", "1"]

    code = cli.main(argv, make_remote=lambda store: bucket)

    assert code == 130
    assert capsys.readouterr().err == (
        "fx-tick-fetch: GET K: injected failure\n"
        "interrupted: what was downloaded is kept, run it again to carry on\n"
    )


def _fails_and_is_interrupted_later(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> Callable[..., int]:
    """A fetch that fails, with a Ctrl-C that Python does not link to the failure: raised
    after the failure has left the last block that was handling it."""
    real = cli._fetch

    def fetch(*args: Any) -> int:
        monkeypatch.setattr(cli, "execute", _raises(failure))
        with contextlib.suppress(type(failure)):
            return real(*args)
        raise KeyboardInterrupt

    return fetch


def _raises(failure: Exception) -> Callable[..., None]:
    def execute(*args: object, **kwargs: object) -> None:
        raise failure

    return execute


@pytest.mark.parametrize(
    ("failure", "line"),
    [
        (RemoteError("GET K: injected failure"), "GET K: injected failure"),
        (OSError(errno.ENOSPC, "No space left on device"), "[Errno 28] No space left on device"),
    ],
)
def test_a_later_ctrl_c_still_shows_the_failure_that_stopped_the_run(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: Exception,
    line: str,
) -> None:
    """The failure was looked for behind the interrupt, where Python keeps what was being
    handled when it was raised. At the instructions that pass a failure on out of a block
    nothing is being handled, and a full disk is not an error of the tool's own kind: the
    only line was "interrupted"."""
    monkeypatch.setattr(cli, "_fetch", _fails_and_is_interrupted_later(monkeypatch, failure))
    bucket = FakeRemote(tick_bucket(1, 2, 3))
    argv = ["--dir", str(data_dir), "ticks", *THREE_DAYS, "--jobs", "1"]

    code = cli.main(argv, make_remote=lambda store: bucket)

    assert code == 130
    assert capsys.readouterr().err == (
        f"fx-tick-fetch: {line}\n"
        "interrupted: what was downloaded is kept, run it again to carry on\n"
    )


def test_the_failure_is_noted_when_the_wait_for_the_downloads_in_flight_begins(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With several jobs the failure is known long before it is raised: the downloads in
    flight are finished first."""

    def fails_while_others_fly(*args: object, finishing: Any, **kwargs: object) -> None:
        finishing(0, OSError(errno.ENOSPC, "No space left on device"))
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "execute", fails_while_others_fly)
    bucket = FakeRemote(tick_bucket(1, 2, 3))

    code = cli.main(["--dir", str(data_dir), "ticks", *THREE_DAYS], make_remote=lambda s: bucket)

    assert code == 130
    assert capsys.readouterr().err == (
        "fx-tick-fetch: [Errno 28] No space left on device\n"
        "interrupted: what was downloaded is kept, run it again to carry on\n"
    )


def test_the_first_failure_noted_is_the_one_shown(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """What stopped the run comes first; what failed afterwards, while it was being wound
    up, is not the cause."""

    def fails_and_fails_again(*args: object, finishing: Any, **kwargs: object) -> None:
        finishing(0, RemoteError("GET K: the cause"))
        finishing(0, OSError(errno.ENOSPC, "No space left on device"))
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "execute", fails_and_fails_again)
    bucket = FakeRemote(tick_bucket(1, 2, 3))

    code = cli.main(["--dir", str(data_dir), "ticks", *THREE_DAYS], make_remote=lambda s: bucket)

    assert code == 130
    assert capsys.readouterr().err == (
        "fx-tick-fetch: GET K: the cause\n"
        "interrupted: what was downloaded is kept, run it again to carry on\n"
    )


def test_a_run_that_fetches_nothing_shows_no_failure_behind_its_interrupt(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A dry run downloads nothing and keeps nothing: its last line is the short one."""

    def notes_and_is_interrupted(*args: object) -> int:
        cli._STOPPED_BY.append(RemoteError("LIST K: injected failure"))
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_fetch", notes_and_is_interrupted)
    bucket = FakeRemote(tick_bucket(1, 2, 3))
    argv = ["--dir", str(data_dir), "ticks", *THREE_DAYS, "--dry-run"]

    code = cli.main(argv, make_remote=lambda s: bucket)

    assert code == 130
    assert capsys.readouterr().err == "interrupted\n"


def test_one_runs_failure_is_not_shown_for_the_next_runs_interrupt(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A program that calls ``main`` twice; and an interrupt is not a failure to note."""
    bucket = FakeRemote(tick_bucket(1, 2, 3))
    argv = ["--dir", str(data_dir), "ticks", *THREE_DAYS]
    failure = RemoteError("GET K: injected failure")
    real = cli._fetch
    monkeypatch.setattr(cli, "_fetch", _fails_and_is_interrupted_later(monkeypatch, failure))
    cli.main(argv, make_remote=lambda store: bucket)
    assert "injected failure" in capsys.readouterr().err

    def interrupted(*args: object, finishing: Any, **kwargs: object) -> None:
        finishing(2, KeyboardInterrupt())
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_fetch", real)
    monkeypatch.setattr(cli, "execute", interrupted)

    code = cli.main(argv, make_remote=lambda store: bucket)

    assert code == 130
    assert capsys.readouterr().err == (
        "interrupted: finishing the 2 downloads in flight, to keep them (Ctrl-C again drops "
        "them)\n"
        "interrupted: what was downloaded is kept, run it again to carry on\n"
    )


def test_the_failure_behind_an_interrupt_is_found_behind_another_error_too() -> None:
    def chain(*errors: BaseException) -> BaseException:
        """The last one, raised while the one before it was being handled, and so on."""
        try:
            raise errors[0]
        except BaseException as e:
            return e if len(errors) == 1 else chain(*errors[1:])

    failure = RemoteError("GET K: injected failure")

    on_top = chain(failure, OSError("while saying what was kept"), KeyboardInterrupt())
    far = chain(failure, *[OSError(str(i)) for i in range(9)], KeyboardInterrupt())

    assert cli._failure_behind(on_top) is failure
    assert cli._failure_behind(KeyboardInterrupt()) is None
    assert (
        cli._failure_behind(chain(OSError("no failure of the tool's"), KeyboardInterrupt())) is None
    )
    assert cli._failure_behind(far) is None  # nor is a chain followed without end


def test_a_run_the_store_stops_says_what_it_kept(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The line was printed for a failed download only."""
    bucket = FakeRemote(tick_bucket(1, 2, 3))
    first = tick_unit(F, day(1)).key

    def stores_one_then_fails(plan: object, remote: object, store: Store, **kwargs: object) -> None:
        store.store(first, bucket.get(first), bucket.list_prefix(listing_prefix(first))[first][1])
        raise StoreError("cannot write index.csv: Permission denied")

    monkeypatch.setattr(cli, "execute", stores_one_then_fails)

    code = cli.main(["--dir", str(data_dir), "ticks", *THREE_DAYS], make_remote=lambda s: bucket)

    assert code == 6
    assert capsys.readouterr().err == (
        "1 file downloaded in this run: kept, run it again to carry on\n"
        "fx-tick-fetch: cannot write index.csv: Permission denied\n"
    )


# ---- the store: locked, unusable --------------------------------------------------------


def test_a_store_in_use_by_another_run_is_exit_six(run: Runner, data_dir: Path) -> None:
    bucket = FakeRemote(tick_bucket(1, 2, 3))

    with Store(data_dir).exclusive():
        out = run("ticks", *THREE_DAYS, remote=bucket)

    assert out.code == 6
    assert f"another fx-tick-fetch is using {data_dir}" in out.err
    assert bucket.gets == 0
    assert Store(data_dir).held() == []


def test_the_lock_is_released_when_a_run_ends(run: Runner) -> None:
    bucket = FakeRemote(tick_bucket(1, 2, 3))
    run("ticks", *THREE_DAYS, remote=bucket)

    assert run("ticks", *THREE_DAYS, remote=bucket).code == 0


def test_the_lock_is_released_after_a_failed_run(run: Runner) -> None:
    bucket = FakeRemote(tick_bucket(1, 2, 3))
    bucket.fail_on.add(tick_unit(F, day(1)).key)
    assert run("ticks", *THREE_DAYS, "--jobs", "1", remote=bucket).code == 4
    bucket.fail_on.clear()

    assert run("ticks", *THREE_DAYS, remote=bucket).code == 0


def test_a_dry_run_and_the_read_only_commands_work_while_the_store_is_in_use(
    run: Runner, data_dir: Path
) -> None:
    bucket = FakeRemote(tick_bucket(1, 2, 3))
    seeded(data_dir, {tick_unit(F, day(1)).key: one_tick()})

    with Store(data_dir).exclusive():
        assert run("ticks", *THREE_DAYS, "--dry-run", remote=bucket).code == 0
        assert run("stats").code == 0
        assert run("gaps", "ticks", *THREE_DAYS).code == 1
        assert run("export", "ticks", *THREE_DAYS).code == 0
        assert run("verify", "--offline").code == 0


def test_a_store_path_that_is_a_file_is_exit_six(run: Runner, tmp_path: Path) -> None:
    afile = tmp_path / "afile"
    afile.write_text("x")

    out = run("ticks", *THREE_DAYS, remote=FakeRemote(tick_bucket(1)), data_dir=afile)

    assert out.code == 6
    assert out.err.startswith("fx-tick-fetch: ")
    assert "afile" in out.err


# ---- stats ------------------------------------------------------------------------------


def test_stats_on_a_missing_store_creates_nothing(run: Runner, data_dir: Path) -> None:
    out = run("stats")

    assert out.code == 0
    assert out.out == (
        f"store {data_dir}: 0 files, 0.0 MB; 0 files known absent\n"
        "requests so far: 0 GET, 0 LIST, 0 failed; 0.0 MB downloaded\n"
    )
    assert not data_dir.exists()
    assert run.opened == 0


def test_stats_after_a_fetch(run: Runner, data_dir: Path) -> None:
    run("ticks", *THREE_DAYS, remote=FakeRemote(tick_bucket(1, 3)))
    store = Store(data_dir)
    store.log("GET", "a", 1_048_576)
    store.log("LIST", "b", 0)
    store.log("ERROR", "c", 1_048_576)

    out = run("stats")

    assert out.code == 0
    assert out.out == (
        f"store {data_dir}: 2 files, 80 bytes; 1 file known absent\n"
        "requests so far: 1 GET, 1 LIST, 1 failed; 1.0 MB downloaded\n"
    )


@pytest.mark.parametrize(
    ("gone", "said"),
    [
        (
            1,
            "1 file of those is missing or changed on disk (`verify --offline --all` names "
            "it): the next fetch that asks for it downloads it again\n",
        ),
        (
            2,
            "2 files of those are missing or changed on disk (`verify --offline --all` names "
            "them): the next fetch that asks for them downloads them again\n",
        ),
    ],
)
def test_stats_says_when_files_it_counts_are_not_on_disk(
    run: Runner, data_dir: Path, gone: int, said: str
) -> None:
    """Its first line counts what the index records. After docs/commands.md's own "delete it and
    fetch again" it went on counting the file as held, where `gaps` said "not held"."""
    store = seeded(data_dir, tick_bucket(1, 2, 3))
    delete(store.path(tick_unit(F, day(1)).key))
    if gone == 2:
        changed = store.path(tick_unit(F, day(2)).key)
        changed.chmod(0o644)
        changed.write_bytes(b"shorter")

    out = run("stats")

    assert out.code == 0
    assert ": 3 files, " in out.out
    assert out.err == said


def test_stats_warns_about_unreadable_index_lines(run: Runner, data_dir: Path) -> None:
    store = seeded(data_dir, {tick_unit(F, day(1)).key: one_tick()})
    with store.index_file.open("a") as f:
        f.write("torn line\n")

    out = run("stats")

    assert out.code == 0
    assert ": 1 file, " in out.out
    assert out.err == (
        "1 line of index.csv cannot be read (cut short, or not a line this tool writes): a "
        "file recorded there is fetched again by the next run that asks for it. The line "
        "stays, and does no harm\n"
    )


def test_the_store_defaults_to_the_environment_variable(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("FX_TICK_FETCH_DIR", str(tmp_path / "from-env"))

    assert cli.main(["stats"]) == 0

    assert f"store {tmp_path / 'from-env'}:" in capsys.readouterr().out


# ---- export -----------------------------------------------------------------------------


def test_fetch_then_export_to_stdout(run: Runner) -> None:
    run("ticks", *THREE_DAYS, remote=FakeRemote(tick_bucket(1, 2, 3)))
    opened = run.opened

    out = run("export", "ticks", *THREE_DAYS)

    assert out.code == 0
    rows = out.out.splitlines()
    assert rows[0] == TICK_HEADER
    assert rows[1:] == [
        f"{JUN_1_2022_MS + d * 86_400_000 + 8508},1.60722,1.60658,0.5,0.25" for d in (0, 1, 2)
    ]
    assert out.err == "3 rows from 3 files\n"
    assert run.opened == opened  # export never opens the bucket


def test_export_candles_with_the_hour_and_day_timeframes(run: Runner, data_dir: Path) -> None:
    seeded(
        data_dir,
        {
            hour_unit(F, "BID", 2022, 6).key: candles_file([(3600, 1000, 1010, 990, 1020, 2.0)]),
            day_unit_year(F, "ASK", 2022).key: candles_file([(0, 1, 1, 1, 1, 0.0)]),
        },
    )

    hourly = run("export", "candles", "EUR/USD", "2022-06-01", "2022-06-30", "--timeframe", "1h")
    daily = run(
        "export",
        "candles",
        "EUR/USD",
        "2022-01-01",
        "2022-01-01",
        "--timeframe",
        "1d",
        "--side",
        "ASK",
    )

    assert hourly.out.splitlines() == [
        CANDLE_HEADER,
        f"{JUN_1_2022_MS + 3_600_000},0.01000,0.01020,0.00990,0.01010,2",
    ]
    assert daily.out.splitlines() == [
        CANDLE_HEADER,
        "1640995200000,0.00001,0.00001,0.00001,0.00001,0",
    ]


def test_export_drop_flat_and_side(run: Runner, data_dir: Path) -> None:
    seeded(
        data_dir,
        {
            minute_unit(F, "ASK", day(1)).key: candles_file(
                [(0, 5, 5, 5, 5, 0.0), (60, 6, 7, 6, 8, 1.0)]
            )
        },
    )
    args = ("export", "candles", "EUR/USD", "2022-06-01", "2022-06-01", "--side", "ASK")

    plain = run(*args)
    dropped = run(*args, "--drop-flat")

    assert len(plain.out.splitlines()) == 3
    assert dropped.out.splitlines() == [
        CANDLE_HEADER,
        f"{JUN_1_2022_MS + 60_000},0.00006,0.00008,0.00006,0.00007,1",
    ]
    assert dropped.err.startswith("1 row from 1 file")


def test_export_to_a_file_honours_drop_flat_and_side_as_standard_output_does(
    run: Runner, data_dir: Path, tmp_path: Path
) -> None:
    """`--out FILE` is a call of its own in the command: with `--side` or `--drop-flat` left
    out of it the file held the BID candles, or the flat records, with exit code 0."""
    seeded(
        data_dir,
        {
            minute_unit(F, "ASK", day(1)).key: candles_file(
                [(0, 5, 5, 5, 5, 0.0), (60, 6, 7, 6, 8, 1.0)]
            ),
            minute_unit(F, "BID", day(1)).key: candles_file([(120, 1, 2, 1, 3, 4.0)]),
        },
    )
    args = ("export", "candles", "EUR/USD", "2022-06-01", "2022-06-01", "--side", "ASK")
    whole, without_flat = tmp_path / "whole.csv", tmp_path / "without-flat.csv"

    plain = run(*args)
    dropped = run(*args, "--drop-flat")
    to_file = run(*args, "--out", str(whole))
    dropped_to_file = run(*args, "--drop-flat", "--out", str(without_flat))

    assert (to_file.code, dropped_to_file.code) == (0, 0)
    assert (to_file.out, dropped_to_file.out) == ("", "")
    assert whole.read_text() == plain.out
    assert without_flat.read_text() == dropped.out
    assert len(plain.out.splitlines()) == 3
    assert len(dropped.out.splitlines()) == 2
    assert f"{JUN_1_2022_MS + 120_000}" not in plain.out  # the BID file's one candle


def test_export_says_how_many_tick_rows_have_a_volume_below_zero(
    run: Runner, data_dir: Path
) -> None:
    seeded(
        data_dir,
        {tick_unit(F, day(1)).key: ticks_file([(5, 100, 99, 1.0, -0.1), (6, 100, 99, 1.0, 2.0)])},
    )

    got = run("export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01")

    assert got.code == 0
    assert [line.split(",")[3:] for line in got.out.splitlines()[1:]] == [["1", "-0.1"], ["1", "2"]]
    assert (
        "1 of the rows has a volume below zero: that is how the bucket has it (a few files of "
        "early 2008 do), and it is written unchanged"
    ) in got.err
    assert "outside low..high" not in got.err
    assert "below zero" not in run("export", "ticks", "EUR/USD", "2022-06-02", "2022-06-02").err


def test_export_says_how_many_candle_rows_have_a_volume_below_zero(
    run: Runner, data_dir: Path
) -> None:
    seeded(
        data_dir,
        {
            minute_unit(F, "BID", day(1)).key: candles_file(
                [(0, 100, 101, 99, 102, -11.0), (60, 100, 101, 99, 102, 2.0)]
            )
        },
    )

    got = run("export", "candles", "EUR/USD", "2022-06-01", "2022-06-01")

    assert got.code == 0
    assert [line.split(",")[5] for line in got.out.splitlines()[1:]] == ["-11", "2"]
    assert "1 of the rows has a volume below zero" in got.err
    assert "a few files of early 2008 do" in got.err
    assert "it is written unchanged" in got.err
    assert "outside low..high" not in got.err


def test_export_gives_the_count_of_rows_below_zero_with_a_thousands_separator(
    run: Runner, data_dir: Path
) -> None:
    seeded(
        data_dir,
        {tick_unit(F, day(1)).key: ticks_file([(n, 100, 99, -0.5, 1.0) for n in range(1200)])},
    )

    got = run("export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01")

    assert got.code == 0
    assert (
        "1,200 of the rows have a volume below zero: that is how the bucket has them (a few "
        "files of early 2008 do), and they are written unchanged"
    ) in got.err


def test_export_says_how_many_rows_have_open_or_close_outside_low_to_high(
    run: Runner, data_dir: Path
) -> None:
    seeded(
        data_dir,
        {
            day_unit_year(F, "BID", 2003).key: candles_file(
                [(0, 1000, 980, 990, 1020, 1.0), (86_400, 1000, 1010, 990, 1020, 1.0)]
            )
        },
    )

    got = run("export", "candles", "EUR/USD", "2003-01-01", "2003-01-02", "--timeframe", "1d")

    assert got.code == 0
    assert len(got.out.splitlines()) == 3
    assert (
        "1 of the rows has an open or close outside low..high: that is how the bucket has it "
        "(old daily candles do), and it is written unchanged"
    ) in got.err
    assert "below zero" not in got.err


def test_export_says_both_when_rows_are_out_of_range_and_rows_are_below_zero(
    run: Runner, data_dir: Path
) -> None:
    """Each notice has its own count, and neither replaces the other."""
    seeded(
        data_dir,
        {
            day_unit_year(F, "BID", 2003).key: candles_file(
                [
                    (0, 1000, 980, 990, 1020, -3.0),  # close below low, and a volume below zero
                    (86_400, 1030, 1000, 990, 1020, 1.0),  # open above high
                    (2 * 86_400, 1000, 1010, 990, 1020, 1.0),  # in order
                ]
            )
        },
    )

    got = run("export", "candles", "EUR/USD", "2003-01-01", "2003-01-03", "--timeframe", "1d")

    assert got.code == 0
    assert [line.split(",")[5] for line in got.out.splitlines()[1:]] == ["-3", "1", "1"]
    assert got.err.splitlines()[1:] == [
        "2 of the rows have an open or close outside low..high: that is how the bucket has them "
        "(old daily candles do), and they are written unchanged",
        "1 of the rows has a volume below zero: that is how the bucket has it (a few files of "
        "early 2008 do), and it is written unchanged",
    ]


def test_export_of_ordinary_candles_says_nothing_about_low_to_high(
    run: Runner, data_dir: Path
) -> None:
    seeded(data_dir, {minute_unit(F, "BID", day(1)).key: candles_file([(0, 5, 6, 4, 7, 1.0)])})

    got = run("export", "candles", "EUR/USD", "2022-06-01", "2022-06-01")

    assert got.code == 0
    assert "low..high" not in got.err


def test_export_to_a_file_leaves_stdout_empty(run: Runner, data_dir: Path, tmp_path: Path) -> None:
    seeded(data_dir, tick_bucket(1))
    target = tmp_path / "out.csv"

    out = run("export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01", "--out", str(target))

    assert out.code == 0
    assert out.out == ""
    assert out.err.startswith(f"1 row from 1 file written to {target}")
    assert target.read_text().splitlines() == [
        TICK_HEADER,
        f"{JUN_1_2022_MS + 8508},1.60722,1.60658,0.5,0.25",
    ]
    assert not (tmp_path / "out.csv.part").exists()


def test_export_says_which_files_are_missing(run: Runner, data_dir: Path) -> None:
    seeded(data_dir, tick_bucket(1, 3))

    out = run("export", "ticks", *THREE_DAYS)

    assert out.code == 0
    assert "2 rows from 2 files" in out.err
    assert (
        "1 file of ticks the range needs not in the store (fetch it first): 2022-06-02" in out.err
    )


def test_export_after_a_fetch_over_a_weekend_has_nothing_left_to_fetch(run: Runner) -> None:
    """The days the bucket has no file for are recorded absent: export does not ask for them."""
    fetched = run("ticks", *THREE_DAYS, remote=FakeRemote(tick_bucket(1, 3)))
    out = run("export", "ticks", *THREE_DAYS)

    assert "1 recorded as not in the bucket" in fetched.out
    assert out.code == 0
    assert "2 rows from 2 files" in out.err
    assert "fetch them first" not in out.err


def test_export_says_when_a_month_file_ends_with_a_flat_record(run: Runner, data_dir: Path) -> None:
    """The bucket's month files since July 2026 end with a placeholder for the last day."""
    traded = [(d * 86_400, 1000 + d, 1001 + d, 999, 5000, 1.0) for d in range(30)]
    july = candles_file([*traded, (30 * 86_400, 1000, 1000, 1000, 1000, 0.0)])
    seeded(data_dir, {day_unit_month(F, "BID", 2026, 7).key: july})
    span = ("candles", "EUR/USD", "2026-07-01", "2026-07-31", "--timeframe", "1d")

    out = run("export", *span)
    dropped = run("export", *span, "--drop-flat")

    assert out.code == 0
    assert "31 rows from 1 file" in out.err
    assert (
        "1 file ends with a flat record, the last day of 2026-07: the bucket's month files "
        "written since August 2026 end with such a placeholder whether or not the market "
        "traded then. Minute candles have that day: see docs/data-format.md" in out.err
    )
    assert "30 rows from 1 file" in dropped.err
    assert "traded then (--drop-flat left it out). Minute candles" in dropped.err


def test_export_of_an_empty_range_prints_the_header_and_a_notice(
    run: Runner, data_dir: Path
) -> None:
    seeded(data_dir, tick_bucket(1))

    out = run("export", "ticks", "EUR/USD", "2022-07-01", "2022-07-02")

    assert out.code == 0
    assert out.out == TICK_HEADER + "\n"
    assert "0 rows from 0 files" in out.err
    assert "2 files of ticks the range needs not in the store" in out.err
    assert "you gave --scale" not in out.err


def test_export_on_a_missing_store_creates_nothing(
    run: Runner, data_dir: Path, tmp_path: Path
) -> None:
    out = run("export", "ticks", *THREE_DAYS)
    to_file = run("export", "ticks", *THREE_DAYS, "--out", str(tmp_path / "x.csv"))

    assert (out.code, to_file.code) == (0, 0)
    assert out.out == TICK_HEADER + "\n"
    assert "0 rows from 0 files" in out.err
    assert (tmp_path / "x.csv").read_text() == TICK_HEADER + "\n"
    assert not data_dir.exists()
    assert run.opened == 0


def test_export_of_an_instrument_not_in_the_table_needs_a_scale(
    run: Runner, data_dir: Path
) -> None:
    seeded(data_dir, tick_bucket(1, folder="XYZABC"))

    refused = run("export", "ticks", "XYZABC", "2022-06-01", "2022-06-01")
    given = run("export", "ticks", "XYZABC", "2022-06-01", "2022-06-01", "--scale", "1000")

    assert refused.code == 2
    assert "no price scale for XYZABC" in refused.err
    assert "Pass --scale N" in refused.err
    assert refused.out == ""
    assert given.code == 0
    assert given.out.splitlines()[1] == f"{JUN_1_2022_MS + 8508},160.722,160.658,0.5,0.25"
    assert "you gave --scale 1000: nothing in the files can confirm it." in given.err
    assert (
        f"first row, {JUN_1_2022_MS + 8508},160.722,160.658,0.5,0.25, with a price you know"
        in given.err
    )


def test_a_scale_override_also_gets_the_hint_for_a_known_instrument(
    run: Runner, data_dir: Path
) -> None:
    seeded(data_dir, tick_bucket(1))

    out = run("export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01", "--scale", "1000")

    assert out.out.splitlines()[1].split(",")[1] == "160.722"  # the override wins
    assert "you gave --scale 1000" in out.err


@pytest.mark.parametrize("scale", ["5", "0", "-1", "250"])
def test_export_refuses_a_scale_that_is_not_a_power_of_ten(run: Runner, scale: str) -> None:
    out = run("export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01", "--scale", scale)

    assert out.code == 2
    assert "the price scale must be 1, 10, 100, 1000" in out.err
    assert out.out == ""


def test_export_scale_that_is_not_a_number_is_an_argument_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert "invalid int value" in parse_error(
        capsys, "export", "ticks", *THREE_DAYS, "--scale", "1e3"
    )


def test_export_with_an_end_before_the_start(run: Runner) -> None:
    out = run("export", "ticks", "EUR/USD", "2022-06-03", "2022-06-01")

    assert out.code == 2
    assert "before the start day" in out.err


def test_export_of_a_corrupt_file_is_exit_five_and_leaves_no_csv(
    run: Runner, data_dir: Path, tmp_path: Path
) -> None:
    seeded(data_dir, {tick_unit(F, day(1)).key: b"not a tick file"})
    target = tmp_path / "out.csv"

    to_file = run("export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01", "--out", str(target))
    to_stdout = run("export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01")

    assert to_file.code == 5
    # the file is named: an export reads thousands, and `verify` cannot find this one
    assert f"{tick_unit(F, day(1)).key}: not a valid LZMA file" in to_file.err
    assert not target.exists()
    assert not (tmp_path / "out.csv.part").exists()
    assert to_stdout.code == 5


def test_export_of_a_tick_file_with_a_time_that_goes_backwards_is_exit_five(
    run: Runner, data_dir: Path
) -> None:
    seeded(
        data_dir, {tick_unit(F, day(1)).key: ticks_file([(5, 1, 1, 1.0, 1.0), (4, 1, 1, 1.0, 1.0)])}
    )

    out = run("export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01")

    assert out.code == 5
    assert "out of order" in out.err


def test_export_over_an_existing_file_that_fails_keeps_the_old_one(
    run: Runner, data_dir: Path, tmp_path: Path
) -> None:
    seeded(data_dir, {tick_unit(F, day(1)).key: b"corrupt"})
    target = tmp_path / "out.csv"
    target.write_text("precious\n")

    out = run("export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01", "--out", str(target))

    assert out.code == 5
    assert target.read_text() == "precious\n"


def test_export_into_a_directory_that_does_not_exist_is_exit_two(
    run: Runner, data_dir: Path, tmp_path: Path
) -> None:
    seeded(data_dir, tick_bucket(1))
    target = tmp_path / "missing" / "out.csv"

    out = run("export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01", "--out", str(target))

    assert out.code == 2  # a bad --out is the caller's mistake, not the store's failure
    assert out.err.startswith("fx-tick-fetch: cannot write ")
    assert "missing" in out.err
    assert not target.parent.exists()


def test_export_into_a_directory_that_is_read_only_is_exit_two(
    run: Runner, data_dir: Path, tmp_path: Path
) -> None:
    seeded(data_dir, tick_bucket(1))
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        if os.access(locked, os.W_OK):
            pytest.skip("the directory stays writable (running as root?)")
        out = run(
            "export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01", "--out", str(locked / "o.csv")
        )
    finally:
        locked.chmod(0o700)

    assert out.code == 2
    assert "cannot write" in out.err
    assert "Permission denied" in out.err


# ---- a closed pipe ----------------------------------------------------------------------


class ClosedPipe(io.StringIO):
    """A stdout whose reader has gone away (``export | head -1``)."""

    def __init__(self, fd: int) -> None:
        super().__init__()
        self._fd = fd

    def fileno(self) -> int:
        return self._fd

    def write(self, s: str) -> int:
        raise BrokenPipeError(32, "Broken pipe")


def test_a_closed_pipe_ends_quietly_with_141(
    run: Runner, data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(data_dir, tick_bucket(1))
    sink = os.open(os.devnull, os.O_WRONLY)  # stands in for the pipe's descriptor
    monkeypatch.setattr(sys, "stdout", ClosedPipe(sink))
    try:
        code = cli.main(
            ["--dir", str(data_dir), "export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01"]
        )
    finally:
        os.close(sink)
    monkeypatch.undo()

    assert code == 141
    assert capsys.readouterr().err == ""


# ---- verify -----------------------------------------------------------------------------


def hold_days(data_dir: Path, *days: int) -> FakeRemote:
    """Hold tick files of the given June days; return a bucket that has the same."""
    files = {tick_unit(F, day(d)).key: one_tick() for d in days}
    seeded(data_dir, files)

    return FakeRemote(files)


def test_verify_of_an_intact_store_against_the_bucket(run: Runner, data_dir: Path) -> None:
    bucket = hold_days(data_dir, 1, 2, 3)

    out = run("verify", remote=bucket)

    assert out.code == 0
    assert (
        out.out
        == "checked 3 of 3 files held on disk and against the bucket: 3 fine, 0 with a problem\n"
    )
    assert bucket.lists == 1
    assert bucket.gets == 0


# ---- verify --refetch -------------------------------------------------------------------

REVISED = ticks_file([(1, 100, 99, 1.0, 1.0)])


def kept(data_dir: Path) -> dict[str, bytes]:
    """The copies under .replaced, by their path without the content's name."""
    root = data_dir / ".replaced"

    return {
        p.relative_to(root).as_posix().rsplit(".", 1)[0]: p.read_bytes()
        for p in root.rglob("*")
        if p.is_file()
    }


def test_refetch_replaces_a_changed_file_and_keeps_the_old_one(run: Runner, data_dir: Path) -> None:
    bucket = hold_days(data_dir, 1, 2)
    key = tick_unit(F, day(2)).key
    bucket.objects[key] = REVISED

    out = run("verify", "--all", "--refetch", remote=bucket)

    assert out.code == 0
    assert (data_dir / key).read_bytes() == REVISED
    assert kept(data_dir) == {key: one_tick()}
    assert bucket.requested == [key]
    assert (
        "of the 1 file that had changed: 1 with other records, 0 with the same records "
        "packed differently\n" in out.out
    )
    assert "left as" not in out.out
    assert run("verify", "--all", remote=bucket).code == 0


def test_refetch_says_when_only_the_packing_differs(run: Runner, data_dir: Path) -> None:
    bucket = hold_days(data_dir, 1)
    key = tick_unit(F, day(1)).key
    repacked = lzma.compress(lzma.decompress(one_tick()), format=lzma.FORMAT_ALONE, preset=0)
    assert repacked != one_tick()
    bucket.objects[key] = repacked

    out = run("verify", "--refetch", remote=bucket)

    assert out.code == 0
    assert "0 with other records, 1 with the same records packed differently\n" in out.out


def test_refetch_says_when_a_version_cannot_be_unpacked(run: Runner, data_dir: Path) -> None:
    bucket = hold_days(data_dir, 1)
    bucket.objects[tick_unit(F, day(1)).key] = b"not LZMA at all"

    out = run("verify", "--refetch", remote=bucket)

    assert out.code == 0
    assert "differently, 1 that could not be unpacked\n" in out.out


def test_refetch_fetches_damaged_and_missing_files_without_keeping_them(
    run: Runner, data_dir: Path
) -> None:
    bucket = hold_days(data_dir, 1, 2)
    damaged, missing = (tick_unit(F, day(d)).key for d in (1, 2))
    (data_dir / damaged).chmod(0o644)
    (data_dir / damaged).write_bytes(b"rubbish")
    delete(data_dir / missing)

    out = run("verify", "--refetch", remote=bucket)

    assert out.code == 0
    assert (data_dir / damaged).read_bytes() == one_tick()
    assert (data_dir / missing).read_bytes() == one_tick()
    assert kept(data_dir) == {}
    assert bucket.lists == 1  # their month had no sound file, and is listed once
    assert "had changed" not in out.out


def test_refetch_leaves_a_file_the_bucket_no_longer_has(run: Runner, data_dir: Path) -> None:
    bucket = hold_days(data_dir, 1, 2)
    gone, revised = (tick_unit(F, day(d)).key for d in (1, 2))
    del bucket.objects[gone]
    bucket.objects[revised] = REVISED

    out = run("verify", "--refetch", remote=bucket)

    assert out.code == 1
    assert (data_dir / gone).read_bytes() == one_tick()
    assert (data_dir / revised).read_bytes() == REVISED
    assert out.out.splitlines()[-1] == "1 file left as it was"


def test_refetch_with_nothing_the_bucket_has_downloads_nothing(run: Runner, data_dir: Path) -> None:
    bucket = hold_days(data_dir, 1)
    key = tick_unit(F, day(1)).key
    delete(data_dir / key)
    del bucket.objects[key]

    out = run("verify", "--refetch", remote=bucket)

    assert out.code == 1
    assert "nothing to fetch again: the bucket does not list any of them\n" in out.out
    assert bucket.gets == 0


def test_refetch_leaves_a_key_the_tool_does_not_write(run: Runner, data_dir: Path) -> None:
    store = seeded(data_dir, {"EURUSD/odd.bi5": one_tick()})
    delete(store.path("EURUSD/odd.bi5"))
    bucket = FakeRemote({"EURUSD/odd.bi5": one_tick()})

    out = run("verify", "--refetch", remote=bucket)

    assert out.code == 1
    assert bucket.gets == 0


def test_refetch_of_an_intact_store_downloads_nothing(run: Runner, data_dir: Path) -> None:
    bucket = hold_days(data_dir, 1, 2)

    out = run("verify", "--refetch", remote=bucket)

    assert out.code == 0
    assert bucket.gets == 0
    assert not (data_dir / ".replaced").exists()


def test_refetch_over_the_cap_touches_nothing(run: Runner, data_dir: Path) -> None:
    bucket = hold_days(data_dir, 1)
    key = tick_unit(F, day(1)).key
    bucket.objects[key] = REVISED

    out = run("verify", "--refetch", "--max-mb", "0.00001", remote=bucket)

    assert out.code == 3
    assert "nothing was downloaded" in out.err
    assert bucket.gets == 0
    assert (data_dir / key).read_bytes() == one_tick()
    assert not (data_dir / ".replaced").exists()


def test_refetch_that_fails_keeps_the_old_file_and_can_be_run_again(
    run: Runner, data_dir: Path
) -> None:
    bucket = hold_days(data_dir, 1)
    key = tick_unit(F, day(1)).key
    bucket.objects[key] = REVISED
    bucket.fail_on = {key}

    failed = run("verify", "--refetch", remote=bucket)
    held_after_failure = (data_dir / key).read_bytes()
    bucket.fail_on = set()
    again = run("verify", "--refetch", remote=bucket)

    assert (failed.code, held_after_failure) == (4, one_tick())
    assert again.code == 0
    assert kept(data_dir) == {key: one_tick()}


def test_ctrl_c_during_a_refetch_says_how_to_carry_on(run: Runner, data_dir: Path) -> None:
    class Interrupted(FakeRemote):
        def get(self, key: str, max_bytes: int | None = None) -> bytes:
            raise KeyboardInterrupt

    hold_days(data_dir, 1)
    bucket = Interrupted({tick_unit(F, day(1)).key: REVISED})

    out = run("verify", "--refetch", remote=bucket)

    assert out.code == 130
    assert "run it again to carry on" in out.err


def test_refetch_on_a_missing_store_creates_nothing(run: Runner, data_dir: Path) -> None:
    out = run("verify", "--refetch", remote=FakeRemote({}))

    assert out.code == 0
    assert not data_dir.exists()


@pytest.mark.parametrize("option", [["--max-mb", "5"], ["--jobs", "2"]])
def test_verify_without_refetch_refuses_download_options(
    run: Runner, data_dir: Path, option: list[str]
) -> None:
    hold_days(data_dir, 1)

    out = run("verify", *option)

    assert out.code == 2
    assert "go with --refetch" in out.err


def test_refetch_and_offline_exclude_each_other(capsys: pytest.CaptureFixture[str]) -> None:
    assert "not allowed with" in parse_error(capsys, "verify", "--offline", "--refetch")


def test_verify_offline_does_not_open_the_bucket(run: Runner, data_dir: Path) -> None:
    hold_days(data_dir, 1, 2)

    out = run("verify", "--offline")

    assert out.code == 0
    assert out.out == "checked 2 of 2 files held on disk: 2 fine, 0 with a problem\n"
    assert run.opened == 0


def test_verify_sample_and_all(run: Runner, data_dir: Path) -> None:
    bucket = hold_days(data_dir, 1, 2, 3, 4, 5, 6)

    some = run("verify", "--sample", "2", remote=bucket)
    none = run("verify", "--sample", "0", remote=bucket)
    every = run("verify", "--sample", "2", "--all", remote=bucket)

    assert some.out.startswith("checked 2 of 6 files held on disk and against the bucket")
    assert none.out.startswith("checked 0 of 6 files held on disk and against the bucket")
    assert every.out.startswith("checked 6 of 6 files held on disk and against the bucket")
    assert (some.code, none.code, every.code) == (0, 0, 0)


def test_the_default_sample_is_fifty(run: Runner, data_dir: Path) -> None:
    files = {
        tick_unit(F, dt.date(2022, 1, 1) + dt.timedelta(days=i)).key: one_tick() for i in range(60)
    }
    seeded(data_dir, files)

    out = run("verify", "--offline")

    assert out.out.startswith("checked 50 of 60 files held on disk")


def missing_lines(o: Outcome) -> list[str]:
    return sorted(line for line in o.out.splitlines() if "missing on disk" in line)


def test_verify_random_prints_a_seed_that_repeats_the_sample(run: Runner, data_dir: Path) -> None:
    files = {
        tick_unit(F, dt.date(2022, 1, 1) + dt.timedelta(days=i)).key: one_tick() for i in range(30)
    }
    seeded(data_dir, files)
    # make 30 files bad so that the sample's content is visible in the output
    store = Store(data_dir)
    for k in files:
        delete(store.path(k))

    first = run("verify", "--offline", "--sample", "5", "--random")
    seed = re.search(r"random sample, seed (\d+) \(pass --seed \1 to repeat it\)", first.out)
    assert seed is not None
    again = run("verify", "--offline", "--sample", "5", "--seed", seed.group(1))
    assert first.code == 1
    assert len(missing_lines(first)) == 5
    assert missing_lines(first) == missing_lines(again)
    assert "random sample, seed" not in again.out


def test_verify_random_with_a_seed_does_not_invent_another(run: Runner, data_dir: Path) -> None:
    hold_days(data_dir, 1, 2, 3, 4)

    out = run("verify", "--offline", "--sample", "2", "--random", "--seed", "7")

    assert "random sample" not in out.out


def test_verify_all_with_random_checks_everything_and_says_nothing_of_a_seed(
    run: Runner, data_dir: Path
) -> None:
    hold_days(data_dir, 1, 2, 3)

    out = run("verify", "--offline", "--all", "--random")

    assert out.out.startswith("checked 3 of 3")
    assert "random sample" not in out.out


def test_verify_reports_a_file_changed_in_the_bucket(run: Runner, data_dir: Path) -> None:
    bucket = hold_days(data_dir, 1, 2)
    key = tick_unit(F, day(2)).key
    bucket.objects[key] = ticks_file([(1, 1, 1, 1.0, 1.0)])  # revised

    out = run("verify", remote=bucket)

    assert out.code == 1
    assert (
        "checked 2 of 2 files held on disk and against the bucket: 1 fine, 1 with a problem"
        in out.out
    )
    assert f"  changed in the bucket: {key}" in out.out


def test_verify_leaves_out_a_month_file_its_year_file_has_replaced(
    run: Runner, data_dir: Path
) -> None:
    """Daily candles fetched by month during a year, and by year once it is over: nothing
    reads the month files any more, and a fetch of their days brings the year file. One of
    them reported as changed could never be put right, whatever the advice said."""
    june = day_unit_month(F, "BID", 2021, 6).key
    year = day_unit_year(F, "BID", 2021).key
    ticks = tick_unit(F, day(1)).key
    files = {june: one_candle(), year: one_candle(), ticks: one_tick()}
    seeded(data_dir, files)
    bucket = FakeRemote({**files, june: candles_file([(0, 2, 2, 2, 2, 1.0)])})  # June revised

    out = run("verify", "--all", remote=bucket)

    assert out.code == 0
    assert out.out.splitlines() == [
        "checked 2 of 2 files held on disk and against the bucket: 2 fine, 0 with a problem",
        "1 file not checked: month files of daily candles whose year's file is held, which "
        "is the one that is read",
    ]

    delete(Store(data_dir).path(june))  # and deleting it, as the advice once said, is no fault

    assert run("verify", "--all", "--offline").code == 0


def test_stats_does_not_count_a_deleted_month_file_its_year_file_has_replaced(
    run: Runner, data_dir: Path
) -> None:
    """`stats` said the file is "missing or changed on disk", that `verify --offline --all`
    names it and that the next fetch downloads it again. `verify` leaves such a file out
    and a fetch of its days plans the year file: both halves were false, for good."""
    june = day_unit_month(F, "BID", 2021, 6).key
    year = day_unit_year(F, "BID", 2021).key
    ticks = tick_unit(F, day(1)).key
    store = seeded(data_dir, {june: one_candle(), year: one_candle(), ticks: one_tick()})

    delete(store.path(june))
    quiet = run("stats")
    delete(store.path(ticks))
    said = run("stats")

    assert quiet.err == ""
    assert said.err.startswith("1 file of those is missing or changed on disk")


def test_verify_checks_a_month_file_while_its_year_file_is_not_held(
    run: Runner, data_dir: Path
) -> None:
    june = day_unit_month(F, "BID", 2021, 6).key
    seeded(data_dir, {june: one_candle()})
    bucket = FakeRemote({june: candles_file([(0, 2, 2, 2, 2, 1.0)])})

    out = run("verify", "--all", remote=bucket)

    assert out.code == 1
    assert f"  changed in the bucket: {june}" in out.out
    assert "not checked" not in out.out


def test_verify_is_not_ended_by_one_damaged_key_in_the_index(run: Runner, data_dir: Path) -> None:
    bucket = hold_days(data_dir, 1, 2)
    with (data_dir / "index.csv").open("a", newline="", encoding="utf-8") as f:
        f.write("EURUSD/2022/05/0\ufffd_ticks.bi5,3,abc,2026-12-10T08:30:00Z\r\n")

    out = run("verify", "--all", remote=bucket)

    assert out.code == 0
    assert "checked 2 of 2 files held" in out.out


def test_verify_reports_a_file_gone_from_the_bucket(run: Runner, data_dir: Path) -> None:
    bucket = hold_days(data_dir, 1, 2)
    key = tick_unit(F, day(1)).key
    del bucket.objects[key]

    out = run("verify", remote=bucket)

    assert out.code == 1
    assert f"  gone from the bucket: {key}" in out.out


def test_verify_reports_damage_and_missing_files_even_offline(run: Runner, data_dir: Path) -> None:
    hold_days(data_dir, 1, 2, 3)
    store = Store(data_dir)
    damaged, missing = tick_unit(F, day(1)).key, tick_unit(F, day(2)).key
    store.path(damaged).chmod(0o644)
    store.path(damaged).write_bytes(b"x" * 5)
    delete(store.path(missing))

    out = run("verify", "--offline")

    assert out.code == 1
    assert "1 fine, 2 with a problem" in out.out
    assert f"  damaged on disk: {damaged}" in out.out
    assert f"  missing on disk: {missing}" in out.out


def test_verify_counts_files_it_could_not_hash(run: Runner, data_dir: Path) -> None:
    store = Store(data_dir)
    store.store(tick_unit(F, day(1)).key, one_tick(), "abc-2")
    store.store(tick_unit(F, day(2)).key, one_tick(), "")

    out = run("verify", "--offline")

    assert out.code == 0
    assert "2 files could not be hashed (multipart or no ETag recorded)" in out.out


def test_verify_lists_at_most_twenty_of_a_kind(run: Runner, data_dir: Path) -> None:
    files = {
        tick_unit(F, dt.date(2022, 1, 1) + dt.timedelta(days=i)).key: one_tick() for i in range(23)
    }
    seeded(data_dir, files)

    out = run("verify", "--all", remote=FakeRemote({}))

    lines = [line for line in out.out.splitlines() if "gone from the bucket" in line]
    assert out.code == 1
    assert len(lines) == 21
    assert lines[-1] == "  gone from the bucket: ... and 3 more"


def test_verify_on_a_missing_store_creates_nothing(run: Runner, data_dir: Path) -> None:
    out = run("verify", remote=FakeRemote({}))
    offline = run("verify", "--offline")

    assert out.code == 0
    assert (
        out.out
        == "checked 0 of 0 files held on disk and against the bucket: 0 fine, 0 with a problem\n"
    )
    assert offline.out == "checked 0 of 0 files held on disk: 0 fine, 0 with a problem\n"
    assert not data_dir.exists()


# ---- gaps -------------------------------------------------------------------------------


def test_gaps_of_a_complete_range_is_exit_zero(run: Runner, data_dir: Path) -> None:
    seeded(data_dir, tick_bucket(1, 2, 3))

    out = run("gaps", "ticks", *THREE_DAYS)

    assert out.code == 0
    assert out.out == "ticks EURUSD 2022-06-01..2022-06-03: 3 held, 0 known absent, 0 not held\n"


def test_gaps_not_held_is_exit_one_with_the_ranges(run: Runner, data_dir: Path) -> None:
    store = seeded(data_dir, tick_bucket(1, 5))
    store.store_absent(tick_unit(F, day(4)).key)

    out = run("gaps", "ticks", "EUR/USD", "2022-06-01", "2022-06-05")

    assert out.code == 1
    assert out.out.splitlines() == [
        "ticks EURUSD 2022-06-01..2022-06-05: 2 held, 1 known absent, 2 not held",
        "  not held (fetch them): 2022-06-02..2022-06-03",
        "  known absent: 2022-06-04",
        "  a file the bucket lacks is a weekend, a holiday, or a time before the "
        "instrument's data starts or after it ends; this tool applies no market calendar",
    ]


def test_gaps_with_only_absent_files_is_exit_zero(run: Runner, data_dir: Path) -> None:
    store = seeded(data_dir, tick_bucket(1))
    store.store_absent(tick_unit(F, day(2)).key)

    out = run("gaps", "ticks", "EUR/USD", "2022-06-01", "2022-06-02")

    assert out.code == 0
    assert "  known absent: 2022-06-02" in out.out
    assert "not held (fetch them)" not in out.out


def test_gaps_for_candles_take_a_timeframe_and_a_side(run: Runner, data_dir: Path) -> None:
    seeded(
        data_dir,
        {
            minute_unit(F, "ASK", day(1)).key: one_candle(),
            hour_unit(F, "ASK", 2022, 5).key: one_candle(),
        },
    )

    minutes = run("gaps", "candles", "EUR/USD", "2022-06-01", "2022-06-02", "--side", "ASK")
    bid = run("gaps", "candles", "EUR/USD", "2022-06-01", "2022-06-02")
    hours = run(
        "gaps",
        "candles",
        "EUR/USD",
        "2022-05-01",
        "2022-06-30",
        "--timeframe",
        "1h",
        "--side",
        "ASK",
    )

    assert (
        minutes.out.splitlines()[0]
        == "1m ASK candles EURUSD 2022-06-01..2022-06-02: 1 held, 0 known absent, 1 not held"
    )
    assert "  not held (fetch it): 2022-06-02" in minutes.out
    assert bid.out.splitlines()[0].endswith("0 held, 0 known absent, 2 not held")
    assert (
        hours.out.splitlines()[0]
        == "1h ASK candles EURUSD 2022-05-01..2022-06-30: 1 held, 0 known absent, 1 not held"
    )
    assert "  not held (fetch it): 2022-06" in hours.out


def test_gaps_for_ticks_ignores_the_timeframe_default(run: Runner, data_dir: Path) -> None:
    seeded(data_dir, tick_bucket(1))

    out = run("gaps", "ticks", "EUR/USD", "2022-06-01", "2022-06-01")

    assert out.out.startswith("ticks EURUSD")


def test_gaps_for_daily_candles_name_the_year_file(run: Runner) -> None:
    out = run("gaps", "candles", "EUR/USD", "2022-01-01", "2022-12-31", "--timeframe", "1d")

    assert out.code == 1
    assert out.out.splitlines()[:2] == [
        "1d BID candles EURUSD 2022-01-01..2022-12-31: 0 held, 0 known absent, 1 not held",
        "  not held (fetch it): 2022",
    ]


def test_gaps_on_a_missing_store_creates_nothing(run: Runner, data_dir: Path) -> None:
    out = run("gaps", "ticks", *THREE_DAYS)

    assert out.code == 1
    assert "0 held, 0 known absent, 3 not held" in out.out
    assert not data_dir.exists()
    assert run.opened == 0


def test_gaps_with_an_end_before_the_start(run: Runner) -> None:
    out = run("gaps", "ticks", "EUR/USD", "2022-06-03", "2022-06-01")

    assert out.code == 2
    assert "before the start day" in out.err


# ---- the pieces the parser uses ---------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "value"), [("0", 0.0), ("100", 100.0), ("0.5", 0.5), ("1e2", 100.0)]
)
def test_positive_mb_accepts_finite_numbers_of_zero_or_more(text: str, value: float) -> None:
    assert cli.positive_mb(text) == value


@pytest.mark.parametrize(
    ("n", "text"),
    [(0, "0.0 MB"), (1_048_576, "1.0 MB"), (1_572_864, "1.5 MB"), (1_073_741_824, "1,024.0 MB")],
)
def test_mb_formats_bytes(n: int, text: str) -> None:
    assert cli.mb(n) == text


def test_the_day_of_a_key_in_the_listing() -> None:
    assert cli._day_of(None) == "none found"
    assert cli._day_of("EURUSD/2022/00/31_ticks.bi5") == "2022-01-31"
    assert cli._day_of("EURUSD/2022/11/01/BID_candles_min_1.bi5") == "2022-12-01"


def test_progress_is_reported_every_250_files_and_at_the_end(
    capsys: pytest.CaptureFixture[str],
) -> None:
    for done in (1, 249, 250, 251, 500, 1000):
        cli._progress(done, 1000, 1_048_576)

    assert capsys.readouterr().err.splitlines() == [
        "  250/1,000 files, 1.0 MB",
        "  500/1,000 files, 1.0 MB",
        "  1,000/1,000 files, 1.0 MB",
    ]


def test_every_command_has_a_handler() -> None:
    parser = cli.build_parser()
    commands = {
        "ping", "instruments", "info", "stats", "verify", "candles", "ticks", "export", "gaps"
    }  # fmt: skip

    assert set(cli.HANDLERS) == commands
    assert commands >= cli.READ_ONLY
    assert parser.prog == "fx-tick-fetch"


def test_a_fetch_error_of_any_kind_carries_its_exit_code(run: Runner) -> None:
    for error, code in [(FetchError("x"), 2), (StoreError("x"), 6), (RemoteError("x"), 4)]:
        assert run("ping", make_remote=raising(error)).code == code


def test_an_os_error_from_anywhere_is_exit_six(run: Runner) -> None:
    out = run("ping", make_remote=raising(PermissionError(13, "Permission denied")))

    assert out.code == 6
    assert "Permission denied" in out.err


# ---- review findings: the store's folder, the lock, the clean errors ------------------------


def test_an_empty_dir_is_refused_and_creates_nothing(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)

    err = parse_error(capsys, "--dir", "", "ticks", *THREE_DAYS)

    assert "--dir" in err
    assert "must not be empty" in err
    assert list(tmp_path.iterdir()) == []


def test_an_empty_environment_variable_is_exit_two_and_creates_nothing(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FX_TICK_FETCH_DIR", "")

    code = cli.main(["ticks", *THREE_DAYS], make_remote=lambda s: pytest.fail("no bucket"))

    assert code == 2
    assert "FX_TICK_FETCH_DIR is set but empty" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_a_run_that_waited_for_the_lock_does_not_fetch_what_the_other_run_fetched(
    run: Runner, data_dir: Path
) -> None:
    bucket = FakeRemote(tick_bucket(1, 2, 3))
    other = FakeRemote(tick_bucket(1, 2, 3))
    other_out: list[Outcome] = []

    def meanwhile(store: Store) -> Remote:
        # this run has read its index (empty) and is making its client; the other run finishes
        other_out.append(run("ticks", *THREE_DAYS, remote=other))

        return bucket

    out = run("ticks", *THREE_DAYS, make_remote=meanwhile)

    assert other_out[0].code == 0
    assert other.gets == 3
    assert out.code == 0
    assert bucket.gets == 0
    assert "0 to download" in out.out
    assert len(Store(data_dir).index_file.read_text().splitlines()) == 4  # header + 3, no repeats


def test_a_bad_aws_profile_is_exit_four_with_a_message(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    data_dir: Path,
) -> None:
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_PROFILE", "nonexistent")

    code = cli.main(["--dir", str(data_dir), "ping"])

    err = capsys.readouterr().err
    assert code == 4
    assert err.startswith("fx-tick-fetch: ")
    assert "nonexistent" in err
    assert "Traceback" not in err


#: invented: nobody's key, secret or token, and none of them quite in the shape AWS gives
#: it. The key ID has AWS's length and letters and not its beginning, the secret has a
#: hyphen that no secret of AWS's has: a key ID that begins as AWS's do, beside forty
#: characters of a secret, is what a secret scanner of a public repository takes for a
#: real pair
INVENTED = {
    "AWS_ACCESS_KEY_ID": "EXAMPLEKEYID23456789",
    "AWS_SECRET_ACCESS_KEY": "fakeSECRETfake0123456789-FAKEsecretFAKE+/",
    "AWS_SESSION_TOKEN": "FAKEtokenFAKEtoken0123456789//FAKEtokenFAKEtoken+0123456789==",
}


def _no_connection(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("a test opened a connection")


@pytest.mark.parametrize("command", [["ping"], ["ticks", *THREE_DAYS]], ids=["ping", "ticks"])
@pytest.mark.parametrize(
    "broken",
    ["{}\r", "{}\n", "{}\r\n", "FAKEtoken\n{}"],
    ids=["cr", "lf", "crlf", "middle"],
)
@pytest.mark.parametrize("name", ["AWS_SESSION_TOKEN", "AWS_ACCESS_KEY_ID"])
def test_a_credential_with_a_line_ending_is_in_no_output_and_not_in_the_log(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    data_dir: Path,
    name: str,
    broken: str,
    command: list[str],
) -> None:
    """The whole way, with the real AWS client: a value of the environment that ends in a
    line ending (a file with Windows line endings read by a shell) was printed, as the
    session token whole or as the key ID beside the request's signature. Nothing is sent:
    Python's HTTP client refuses the header, and no connection can be opened here."""
    import boto3

    environment = {**INVENTED, name: broken.format(INVENTED[name])}
    for variable, value in environment.items():
        monkeypatch.setenv(variable, value)
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)
    monkeypatch.setattr("urllib3.util.connection.create_connection", _no_connection)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)  # the client's wait before a retry
    Store(data_dir)

    code = cli.main(["--dir", str(data_dir), *command])

    out, err = capsys.readouterr()
    log = (data_dir / "requests.log").read_text()
    assert code == 4
    assert err.startswith("fx-tick-fetch: LIST ")
    assert "the request could not be sent, because an AWS credential holds a character" in err
    assert "AWS_ACCESS_KEY_ID and AWS_SESSION_TOKEN" in err
    assert err.count("\n") == 1
    assert "Traceback" not in err
    for shown in (out, err, log):
        for value in environment.values():
            forms = {value, value.strip(), *value.split()}
            for form in forms | {repr(f)[1:-1] for f in forms}:
                assert form not in shown
        assert "Signature=" not in shown
        assert "AWS4-HMAC-SHA256" not in shown
        assert "Invalid header" not in shown
    assert [line.split()[1:] for line in log.splitlines()] == [["ERROR", line_key(command), "0"]]


def line_key(command: list[str]) -> str:
    """What requests.log calls the first listing of a command."""
    return "(ping)" if command == ["ping"] else "EURUSD/2022/05/"


@pytest.mark.parametrize("bad", ["1e305", "1e13", "1e999", "nan"])
def test_an_absurd_max_mb_is_an_argument_error_not_an_overflow(
    capsys: pytest.CaptureFixture[str], bad: str
) -> None:
    err = parse_error(capsys, "ticks", *THREE_DAYS, "--max-mb", bad)

    assert "--max-mb" in err


def test_the_largest_max_mb_is_accepted_and_is_a_cap_nobody_reaches(run: Runner) -> None:
    out = run("ticks", *THREE_DAYS, "--max-mb", "1e12", remote=FakeRemote(tick_bucket(1, 2, 3)))

    assert out.code == 0


# ---- gaps: reversed dates ---------------------------------------------------------------


@pytest.mark.parametrize("timeframe", ["1m", "1h", "1d"])
@pytest.mark.parametrize(
    ("start", "end"), [("2025-02-01", "2025-01-01"), ("2025-02-01", "2024-01-01")]
)
def test_gaps_with_reversed_dates_is_exit_two_for_every_timeframe(
    run: Runner, timeframe: str, start: str, end: str
) -> None:
    out = run("gaps", "candles", "EUR/USD", start, end, "--timeframe", timeframe)

    assert out.code == 2
    assert "before the start day" in out.err
    assert out.out == ""


# ---- export --out: a path that cannot be written ----------------------------------------


def test_export_to_a_directory_is_exit_two_and_leaves_no_part_file(
    run: Runner, data_dir: Path, tmp_path: Path
) -> None:
    seeded(data_dir, tick_bucket(1))
    target = tmp_path / "outdir"
    target.mkdir()

    out = run("export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01", "--out", str(target))

    assert out.code == 2
    assert f"cannot write {target}" in out.err
    assert sorted(p.name for p in tmp_path.iterdir() if p.name != "data") == ["outdir"]


def test_export_with_an_empty_out_is_an_argument_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    err = parse_error(capsys, "export", "ticks", *THREE_DAYS, "--out", "")

    assert "--out" in err
    assert "must not be empty" in err


@pytest.mark.parametrize("bad", ["/", ".", "./"])
def test_export_to_a_path_without_a_file_name_is_exit_two(
    run: Runner, data_dir: Path, bad: str
) -> None:
    seeded(data_dir, tick_bucket(1))

    out = run("export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01", "--out", bad)

    assert out.code == 2
    assert "cannot write" in out.err
    assert "no file name" in out.err
    assert "Traceback" not in out.err


# ---- standard output that cannot be written ---------------------------------------------


class FullDisk(io.StringIO):
    """A stdout whose flush fails, as when the output is redirected to a full disk."""

    def __init__(self, fd: int) -> None:
        super().__init__()
        self._fd = fd

    def fileno(self) -> int:
        return self._fd

    def flush(self) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")


def test_a_stdout_that_fails_when_flushed_is_exit_two_with_a_message(
    run: Runner, data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(data_dir, tick_bucket(1))
    sink = os.open(os.devnull, os.O_WRONLY)
    monkeypatch.setattr(sys, "stdout", FullDisk(sink))
    try:
        code = cli.main(
            ["--dir", str(data_dir), "export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01"]
        )
    finally:
        os.close(sink)
    monkeypatch.undo()

    err = capsys.readouterr().err
    assert code == 2  # the output could not be written: not a failure of the store
    assert "cannot write the output: No space left on device" in err


def test_a_closed_standard_output_is_not_an_error(
    run: Runner, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With fd 1 closed Python sets sys.stdout to None: the command still succeeds."""
    seeded(data_dir, tick_bucket(1))
    monkeypatch.setattr(sys, "stdout", None)

    assert cli.main(["--dir", str(data_dir), "stats"]) == 0


@pytest.mark.skipif(not Path("/dev/full").exists(), reason="needs /dev/full")
def test_export_to_a_full_disk_ends_with_one_message_and_exit_two(
    data_dir: Path,
) -> None:
    seeded(data_dir, tick_bucket(1))

    with open("/dev/full", "w") as full:
        done = subprocess.run(  # noqa: S603 - our own interpreter and arguments
            [
                sys.executable,
                "-m",
                "fx_tick_fetch",
                "--dir",
                str(data_dir),
                "export",
                "ticks",
                "EUR/USD",
                "2022-06-01",
                "2022-06-01",
            ],
            stdout=full,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
            check=False,
        )

    assert done.returncode == 2
    assert done.stderr.count("cannot write the output: No space left on device") == 1
    assert "Exception ignored" not in done.stderr


def test_another_command_whose_output_cannot_be_written_is_exit_two(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`stats > file` on a full disk: what it printed is flushed at the end, and fails there."""
    seeded(data_dir, tick_bucket(1))
    sink = os.open(os.devnull, os.O_WRONLY)
    monkeypatch.setattr(sys, "stdout", FullDisk(sink))
    try:
        code = cli.main(["--dir", str(data_dir), "stats"])
    finally:
        os.close(sink)
    monkeypatch.undo()

    assert code == 2
    assert capsys.readouterr().err == (
        "fx-tick-fetch: cannot write the output: No space left on device\n"
    )


def test_a_store_that_fails_with_standard_output_closed_is_still_exit_six(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(data_dir, tick_bucket(1))
    (data_dir / "index.csv").unlink()
    (data_dir / "index.csv").mkdir()  # an index that cannot be read
    monkeypatch.setattr(sys, "stdout", None)

    code = cli.main(["--dir", str(data_dir), "stats"])
    monkeypatch.undo()

    assert code == 6
    assert capsys.readouterr().err.startswith("fx-tick-fetch: ")


class PipeClosedAtTheEnd(FullDisk):
    """A stdout whose reader is gone by the time the last rows are flushed."""

    def flush(self) -> None:
        raise BrokenPipeError(errno.EPIPE, "Broken pipe")


def test_a_pipe_that_closes_at_the_last_flush_of_an_export_is_exit_141(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(data_dir, tick_bucket(1))
    sink = os.open(os.devnull, os.O_WRONLY)
    monkeypatch.setattr(sys, "stdout", PipeClosedAtTheEnd(sink))
    try:
        code = cli.main(
            ["--dir", str(data_dir), "export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01"]
        )
    finally:
        os.close(sink)
    monkeypatch.undo()

    assert code == 141
    assert capsys.readouterr().err == ""


def many_ticks(n: int = 2_000) -> bytes:
    """A tick file whose CSV is far longer than Python's 8 KiB output buffer."""
    return ticks_file([(i, 100_000 + i, 100_000, 1.0, 1.0) for i in range(n)])


class FullOnWrite(FullDisk):
    """A stdout that fails as soon as it is written to: a long export onto a full disk."""

    def write(self, text: str) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")

    def flush(self) -> None:  # the failed write left nothing to flush: this succeeds
        return None


def test_a_stdout_that_fails_while_export_writes_is_exit_two_as_well(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Once the failed write has emptied the buffer a second flush succeeds: seen from
    outside the command, this looked like a failure of the store (exit 6)."""
    seeded(data_dir, tick_bucket(1))
    sink = os.open(os.devnull, os.O_WRONLY)
    monkeypatch.setattr(sys, "stdout", FullOnWrite(sink))
    try:
        code = cli.main(
            ["--dir", str(data_dir), "export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01"]
        )
    finally:
        os.close(sink)
    monkeypatch.undo()

    err = capsys.readouterr().err
    assert code == 2
    assert err == "fx-tick-fetch: cannot write the output: No space left on device\n"


def test_export_with_standard_output_closed_writes_nowhere_and_succeeds(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(data_dir, tick_bucket(1))
    monkeypatch.setattr(sys, "stdout", None)

    code = cli.main(
        ["--dir", str(data_dir), "export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01"]
    )
    monkeypatch.undo()

    assert code == 0
    assert capsys.readouterr().err.startswith("1 row from 1 file")


def _export_in_a_child(data_dir: Path, stdout: IO[str], prelude: str = "") -> Any:
    script = (
        f"import sys\n{prelude}\nfrom fx_tick_fetch.cli import main\nsys.exit(main(sys.argv[1:]))\n"
    )

    argv = ["--dir", str(data_dir), "export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01"]

    return subprocess.run(  # noqa: S603 - our own interpreter and arguments
        [sys.executable, "-c", script, *argv],
        stdout=stdout,
        stderr=subprocess.PIPE,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.mark.skipif(not Path("/dev/full").exists(), reason="needs /dev/full")
def test_a_long_export_to_a_full_disk_is_exit_two_too(data_dir: Path) -> None:
    """More CSV than the output buffer holds: the write fails inside the export, not at the
    final flush."""
    seeded(data_dir, {tick_unit(F, day(1)).key: many_ticks()})

    with open("/dev/full", "w") as full:
        done = _export_in_a_child(data_dir, full)

    assert done.returncode == 2
    assert done.stderr == "fx-tick-fetch: cannot write the output: No space left on device\n"


@pytest.mark.skipif(sys.platform == "win32", reason="needs a file size limit (POSIX)")
def test_a_redirect_that_runs_out_of_room_is_exit_two(data_dir: Path, tmp_path: Path) -> None:
    """A real file that fills up: the first failed write is the only one that fails."""
    seeded(data_dir, {tick_unit(F, day(1)).key: many_ticks()})
    limit = "import resource\nresource.setrlimit(resource.RLIMIT_FSIZE, (4096, 4096))"

    with (tmp_path / "out.csv").open("w") as out:
        done = _export_in_a_child(data_dir, out, prelude=limit)

    assert done.returncode == 2
    assert done.stderr == "fx-tick-fetch: cannot write the output: File too large\n"
    assert (tmp_path / "out.csv").stat().st_size <= 4096


# ---- info across the new year -----------------------------------------------------------


def test_info_in_january_looks_back_into_the_year_before(run: Runner) -> None:
    bucket = FakeRemote(
        {
            f"{F}/metadata/HistoryStart.bi5": history_bytes(),
            tick_unit(F, dt.date(2027, 1, 3)).key: one_tick(),
            minute_unit(F, "BID", dt.date(2027, 1, 3)).key: one_candle(),
            hour_unit(F, "BID", 2026, 12).key: one_candle(),
            day_unit_month(F, "BID", 2026, 12).key: one_candle(),
            tick_unit(F, dt.date(2026, 11, 9)).key: one_tick(),
        }
    )

    out = run("info", "EUR/USD", remote=bucket)

    assert out.code == 0
    assert "  last tick file          2027-01-03" in out.out
    assert "  last minute file        2027-01-03" in out.out
    assert "  newest hourly file      2026-12" in out.out
    assert "  newest daily month file 2026-12" in out.out
    assert "none in the newest 3 months" not in out.out


def test_info_still_says_none_when_three_months_hold_no_such_file(run: Runner) -> None:
    bucket = FakeRemote(
        {
            f"{F}/metadata/HistoryStart.bi5": history_bytes(),
            tick_unit(F, dt.date(2027, 1, 3)).key: one_tick(),
            tick_unit(F, dt.date(2026, 12, 9)).key: one_tick(),
            tick_unit(F, dt.date(2026, 11, 9)).key: one_tick(),
            hour_unit(F, "BID", 2026, 8).key: one_candle(),  # a fourth month folder: out of reach
        }
    )

    out = run("info", "EUR/USD", remote=bucket)

    assert "  newest hourly file      none in the newest 3 months" in out.out


# ---- files too new to fetch -------------------------------------------------------------


def _today() -> dt.date:
    return dt.datetime.now(dt.UTC).date()


def _hold_ticks(data_dir: Path, first: dt.date, last: dt.date) -> None:
    d = first
    files = {}
    while d <= last:
        files[tick_unit(F, d).key] = one_tick()
        d += dt.timedelta(days=1)
    seeded(data_dir, files)


def test_gaps_does_not_ask_for_files_that_fetch_refuses_and_exits_zero(
    run: Runner, data_dir: Path
) -> None:
    today = _today()
    _hold_ticks(data_dir, today - dt.timedelta(days=5), today - dt.timedelta(days=3))

    out = run("gaps", "ticks", "EUR/USD", str(today - dt.timedelta(days=5)), str(today))

    assert out.code == 0  # the only gaps are days no fetch would take
    assert "5 held, 0 known absent, 0 not held" not in out.out
    assert "3 held, 0 known absent, 3 not held" in out.out
    assert "not held (fetch them)" not in out.out
    assert (
        f"  not held, too new to fetch (settled {SETTLE_DAYS} days after their last day; "
        f"--allow-recent overrides): {today - dt.timedelta(days=2)}..{today}"
    ) in out.out


def test_gaps_splits_old_gaps_from_too_new_ones(run: Runner, data_dir: Path) -> None:
    today = _today()
    old = today - dt.timedelta(days=10)
    _hold_ticks(data_dir, old - dt.timedelta(days=1), old - dt.timedelta(days=1))

    out = run("gaps", "ticks", "EUR/USD", str(old - dt.timedelta(days=1)), str(today))

    assert out.code == 1
    assert f"  not held (fetch them): {old}..{today - dt.timedelta(days=3)}" in out.out
    assert "too new to fetch" in out.out
    assert f"{today - dt.timedelta(days=2)}..{today}" in out.out


def test_gaps_in_the_future_is_not_a_gap_to_fetch(run: Runner, data_dir: Path) -> None:
    today = _today()

    out = run("gaps", "ticks", "EUR/USD", str(today), str(today + dt.timedelta(days=30)))

    assert out.code == 0
    assert "too new to fetch" in out.out
    assert "(fetch them)" not in out.out


def test_export_says_too_new_files_are_not_fetchable_without_allow_recent(
    run: Runner, data_dir: Path
) -> None:
    today = _today()
    old = today - dt.timedelta(days=10)
    _hold_ticks(data_dir, old, old)

    out = run("export", "ticks", "EUR/USD", str(old), str(today))

    assert out.code == 0
    assert f"{cli.files(3)} of ticks the range needs not in the store and too new" in out.err
    assert "--allow-recent overrides" in out.err
    assert f"{old + dt.timedelta(days=1)}..{today - dt.timedelta(days=3)}" in out.err


@pytest.mark.parametrize(
    ("today", "argv", "hint"),
    [
        (
            dt.date(2026, 12, 10),
            ("candles", "EUR/USD", "2026-11-01", "2026-12-10", "--timeframe", "1h"),
            "The newest month that qualifies today is 2026-11; (running)",
        ),
        (
            dt.date(2026, 12, 2),  # November's file covers up to a day that is 2 days old
            ("candles", "EUR/USD", "2026-11-01", "2026-11-30", "--timeframe", "1h"),
            "The newest month that qualifies today is 2026-10.",
        ),
        (
            dt.date(2026, 12, 3),
            ("candles", "EUR/USD", "2026-11-01", "2026-12-03", "--timeframe", "1d"),
            "The newest month that qualifies today is 2026-11; (running)",
        ),
        (
            # the year just ended is still fetched by month: December's file is the new one
            dt.date(2027, 1, 2),
            ("candles", "EUR/USD", "2025-01-01", "2026-12-31", "--timeframe", "1d"),
            "The newest month that qualifies today is 2026-11.",
        ),
        (
            dt.date(2026, 12, 10),
            ("candles", "EUR/USD", "2026-12-01", "2026-12-10"),
            "The newest day that qualifies today is 2026-12-07.",
        ),
    ],
)
def test_the_not_settled_error_names_the_newest_day_or_month_that_qualifies(
    run: Runner,
    monkeypatch: pytest.MonkeyPatch,
    today: dt.date,
    argv: tuple[str, ...],
    hint: str,
) -> None:
    """A whole month's file is not settled by a settled day in it: the hint must not say so."""
    for module in (cli, layout, export, checks):
        monkeypatch.setattr(module, "utc_today", lambda: today)

    out = run(*argv, remote=FakeRemote({}))

    assert out.code == 2
    assert ("does not exist yet" if "running" in hint else "is not settled yet") in out.err
    assert hint.removesuffix(" (running)") in out.err


def test_the_not_settled_error_names_the_day_the_real_month_and_the_newest_allowed_day(
    run: Runner,
) -> None:
    today = _today()
    start = today - dt.timedelta(days=10)
    bucket = FakeRemote(tick_bucket(1))

    out = run("ticks", "EUR/USD", str(start), str(today), remote=bucket)

    first_recent = today - dt.timedelta(days=SETTLE - 1)
    assert out.code == 2
    assert f"the ticks file for {first_recent} (" in out.err
    assert f"it covers up to {first_recent}" in out.err
    assert f"newest day that qualifies today is {today - dt.timedelta(days=SETTLE)}" in out.err
    assert "the bucket counts months from 00" in out.err
    assert bucket.gets == 0


def test_a_month_that_is_still_running_has_no_hourly_file_and_the_refusal_says_so(
    run: Runner,
) -> None:
    today = _today()
    first = today.replace(day=1)

    out = run(
        "candles", "EUR/USD", str(first), str(today), "--timeframe", "1h", remote=FakeRemote({})
    )

    assert out.code == 2
    assert f"the 1h file for {today:%Y-%m} does not exist yet" in out.err
    assert "once the month is over" in out.err
    assert "--allow-recent" not in out.err  # it could not fetch a file that is not written


# ---- ranges that are far too wide ---------------------------------------------------------


def test_a_range_that_needs_too_many_listings_is_refused_before_any_request(
    run: Runner, data_dir: Path
) -> None:
    """One listing per month and one that asks which years the instrument has: three months
    against a limit of two are refused, and neither a real run nor a dry run has asked the
    bucket anything."""
    bucket = FakeRemote(tick_bucket(1))
    argv = ("ticks", "EUR/USD", "2022-04-01", "2022-06-03", "--max-listings", "2")

    real = run(*argv, remote=bucket)
    dry = run(*argv, "--dry-run", remote=bucket)

    for out in (real, dry):
        assert out.code == 3
        assert "this needs up to 4 listing requests" in out.err
        assert "over the limit of 2: nothing was requested" in out.err
        assert "--max-listings" in out.err
    assert (bucket.lists, bucket.dir_lists, bucket.gets) == (0, 0, 0)
    assert not (data_dir / "index.csv").exists()


def test_the_listing_limit_counts_only_months_not_held_yet(run: Runner, data_dir: Path) -> None:
    bucket = FakeRemote(tick_bucket(1, 2, 3))
    assert run("ticks", *THREE_DAYS, remote=bucket).code == 0

    again = run("ticks", *THREE_DAYS, "--max-listings", "0", remote=bucket)

    assert again.code == 0  # everything is held: no listing is needed at all
    assert bucket.lists == 1


def test_the_default_listing_limit_allows_fifty_years_of_months(run: Runner) -> None:
    bucket = FakeRemote(tick_bucket(1))
    hourly = ("candles", "EUR/USD", "--timeframe", "1h")

    too_wide = run(*hourly, "1970-01-01", "2022-06-03", remote=bucket)  # 630 months
    fits = run(*hourly, "1973-01-01", "2022-06-03", remote=bucket)  # 594 months

    assert too_wide.code == 3
    assert "this needs up to 631 listing requests" in too_wide.err
    assert "over the limit of 600" in too_wide.err
    assert fits.code == 0


@pytest.mark.parametrize(
    "argv",
    [
        ("ticks", "EUR/USD", "0001-01-01", "9999-12-31"),
        ("candles", "EUR/USD", "1000-01-01", "2022-06-03"),
        ("export", "ticks", "EUR/USD", "0001-01-01", "9999-12-31"),
        ("gaps", "candles", "EUR/USD", "1500-01-01", "2022-06-03"),
    ],
)
def test_a_range_of_centuries_of_days_is_refused_at_once(
    run: Runner, argv: tuple[str, ...]
) -> None:
    """A mistyped year must not build millions of file names, nor ask the bucket anything."""
    out = run(*argv, remote=FakeRemote({}))

    assert out.code == 2
    assert "more than one command handles (100,000)" in out.err
    assert "Is a year mistyped?" in out.err


@pytest.mark.parametrize(
    ("argv", "code"),
    [
        (("export", "ticks", "EUR/USD", "9999-12-30", "9999-12-31"), 0),
        (("export", "candles", "EUR/USD", "9999-01-01", "9999-12-31", "--timeframe", "1d"), 0),
        (("export", "candles", "EUR/USD", "9999-12-01", "9999-12-31", "--timeframe", "1h"), 0),
        (("gaps", "ticks", "EUR/USD", "9999-12-30", "9999-12-31"), 0),
        (("ticks", "EUR/USD", "9999-12-30", "9999-12-31"), 2),
        (("candles", "EUR/USD", "9999-12-30", "9999-12-31", "--timeframe", "1d"), 2),
        (("export", "ticks", "EUR/USD", "0001-01-01", "0001-01-02"), 0),
        (("ticks", "EUR/USD", "0001-01-01", "0001-01-02"), 0),
    ],
)
def test_the_first_and_last_days_of_the_calendar_do_not_overflow(
    run: Runner, data_dir: Path, argv: tuple[str, ...], code: int
) -> None:
    seeded(data_dir, tick_bucket(1))

    out = run(*argv, remote=FakeRemote(tick_bucket(1)))

    assert out.code == code, out.err
    assert "Traceback" not in out.err


# ---- export: where the CSV goes -----------------------------------------------------------


def test_export_out_dash_is_standard_output_not_a_file_named_dash(
    run: Runner, data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded(data_dir, tick_bucket(1))
    monkeypatch.chdir(tmp_path)

    out = run("export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01", "--out", "-")

    assert out.code == 0
    assert out.out.splitlines()[0] == TICK_HEADER
    assert len(out.out.splitlines()) == 2
    assert not (tmp_path / "-").exists()
    assert "written to" not in out.err


def test_export_out_dot_slash_dash_is_a_file_named_dash(
    run: Runner, data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`./-` is how a file of that name is given; as a path it reads the same as `-`."""
    seeded(data_dir, tick_bucket(1))
    monkeypatch.chdir(tmp_path)

    out = run("export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01", "--out", "./-")

    assert out.code == 0
    assert out.out == ""
    assert (tmp_path / "-").read_text().splitlines()[0] == TICK_HEADER
    # not "written to -", which is how standard output is given
    assert "1 row from 1 file written to ./-\n" in out.err


def test_an_export_that_is_refused_prints_no_header(run: Runner, data_dir: Path) -> None:
    """A redirect was left with a file of one line, the header."""
    seeded(data_dir, tick_bucket(1))

    out = run("export", "ticks", "EUR/USD", "1000-01-01", "9999-12-31")

    assert out.code == 2
    assert out.out == ""


def test_export_to_a_file_on_a_full_disk_is_exit_two_and_leaves_nothing(
    run: Runner, data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The --out file is not the store: a write to it that fails is exit 2, like every other
    --out that cannot be written, and neither the file nor its .part is left."""
    seeded(data_dir, tick_bucket(1))
    target = tmp_path / "out.csv"

    def full(*args: object, **kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(cli, "export_csv", full)

    out = run("export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01", "--out", str(target))

    assert out.code == 2
    assert f"cannot write {target}: No space left on device" in out.err
    assert sorted(p.name for p in tmp_path.iterdir()) == ["data"]


def test_a_held_file_that_cannot_be_read_is_exit_six_even_with_out(
    run: Runner, data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded(data_dir, tick_bucket(1))

    def denied(self: Path) -> bytes:
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(Path, "read_bytes", denied)

    out = run(
        "export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01", "--out", str(tmp_path / "o.csv")
    )

    assert out.code == 6
    assert "cannot read" in out.err
    assert not (tmp_path / "o.csv").exists()


# ---- nothing a listing says is trusted ----------------------------------------------------


def test_instruments_leaves_out_names_that_are_not_folder_names(
    run: Runner, data_dir: Path
) -> None:
    """The names come from the bucket: one with an escape sequence, a space or a dot in it is
    not printed and not cached."""
    bucket = FakeRemote(
        {
            "EURUSD/2022/05/01_ticks.bi5": b"x",
            "EVIL\x1b[31mRED/2022/05/01_ticks.bi5": b"x",
            "TWO WORDS/2022/05/01_ticks.bi5": b"x",
            "dot.ted/2022/05/01_ticks.bi5": b"x",
        }
    )

    out = run("instruments", remote=bucket)

    assert [line.split("\t")[0] for line in out.out.splitlines()] == ["EURUSD"]
    assert "\x1b" not in out.out + out.err
    cached = (data_dir / "instruments.txt").read_text()
    assert "\x1b" not in cached
    assert [x for x in cached.splitlines() if not x.startswith("#")] == ["EURUSD"]
    assert not (data_dir / "instruments.txt.part").exists()


def test_instruments_does_not_print_what_a_tampered_cache_holds(
    run: Runner, data_dir: Path
) -> None:
    data_dir.mkdir()
    (data_dir / "instruments.txt").write_bytes(
        b"# comment\nEURUSD\n\x1b]0;title\x07\nGBP USD\n\xff\xfe\nBAYGnDEEUR\n"
    )

    out = run("instruments")

    assert [line.split("\t")[0] for line in out.out.splitlines()] == ["EURUSD", "BAYGnDEEUR"]
    assert "\x1b" not in out.out


def test_info_ignores_keys_of_a_shape_it_does_not_know(run: Runner) -> None:
    """A listing with keys that only look like tick or minute files must not crash `info`,
    nor reach its output."""
    bucket = FakeRemote(
        {
            f"{F}/metadata/HistoryStart.bi5": history_bytes(),
            **tick_bucket(1),
            "EURUSD/2022/05/zz_ticks.bi5": b"x",
            "EURUSD/2022/05/\x1b[31m_ticks.bi5": b"x",
            "EURUSD/2022/05/31/EVIL_candles_min_1.bi5": b"x",
            "EURUSD/20x2/05/01_ticks.bi5": b"x",
            "EURUSD/2022/xx/01_ticks.bi5": b"x",
        }
    )

    out = run("info", "EUR/USD", remote=bucket)

    assert out.code == 0
    assert "last tick file          2022-06-01" in out.out
    assert "last minute file        none found" in out.out
    assert "\x1b" not in out.out


def test_a_store_path_that_is_a_file_is_exit_six_for_a_command_that_only_reads(
    run: Runner, tmp_path: Path
) -> None:
    afile = tmp_path / "afile"
    afile.write_text("x")

    for argv in (("stats",), ("export", "ticks", *THREE_DAYS), ("verify", "--offline")):
        out = run(*argv, data_dir=afile)
        assert out.code == 6
        assert "afile is not a folder" in out.err


def test_candles_help_says_what_timeframe_and_side_mean(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["candles", "--help"])

    text = " ".join(capsys.readouterr().out.split())
    assert "minute (1m, the default), hourly (1h) or daily (1d) candles" in text
    assert "the bid candles, the ask candles, or both (the default)" in text
    assert "--max-listings" in text


def test_the_plan_summary_groups_thousands_in_every_count() -> None:
    from fx_tick_fetch.fetch import Plan

    u = layout.tick_unit("EURUSD", dt.date(2022, 6, 1))
    plan = Plan(
        units=[u] * 8618,
        have=[u] * 1000,
        known_absent=[u] * 1200,
        fetch=[(u, 1024 * 1024, "e")] * 5172,
        missing=[u] * 1246,
    )

    assert cli._summary(plan) == (
        "8,618 files: 1,000 already held, 1,200 known to be absent, 5,172 to download "
        "(5,172.0 MB), 1,246 not in the bucket"
    )


def test_dir_after_the_command_says_where_it_goes(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """argparse's 'unrecognized arguments' alone does not say that --dir comes first."""
    err = parse_error(capsys, "stats", "--dir", str(tmp_path / "elsewhere"))

    assert "unrecognized arguments: --dir" in err
    assert "--dir goes before the command: fx-tick-fetch --dir PATH COMMAND" in err
    assert not (tmp_path / "elsewhere").exists()


def test_another_unknown_option_gets_no_dir_hint(capsys: pytest.CaptureFixture[str]) -> None:
    err = parse_error(capsys, "stats", "--nope")

    assert "unrecognized arguments: --nope" in err
    assert "goes before the command" not in err


def test_the_help_of_max_mb_names_its_unit_and_its_default(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        cli.main(["ticks", "--help"])
    text = " ".join(capsys.readouterr().out.split())

    assert "if the files are more megabytes than this (default 100)" in text


@pytest.mark.parametrize("command", ["export", "gaps"])
def test_the_help_of_export_and_gaps_names_the_candle_defaults(
    capsys: pytest.CaptureFixture[str], command: str
) -> None:
    with pytest.raises(SystemExit):
        cli.main([command, "--help"])
    text = " ".join(capsys.readouterr().out.split())

    assert "candles only: minute (1m, the default), hourly (1h) or daily (1d)" in text
    assert "candles only: the bid candles (BID, the default) or the ask candles (ASK)" in text


# ---- the first review round's lower findings --------------------------------------------


def test_with_standard_error_closed_no_message_goes_into_the_csv(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`export ... 2>&- > file.csv`: print() would send a message for a closed standard error
    to standard output."""
    seeded(data_dir, tick_bucket(1))
    monkeypatch.setattr(sys, "stderr", None)

    code = cli.main(
        ["--dir", str(data_dir), "export", "ticks", "EUR/USD", "2022-06-01", "2022-06-02"]
    )
    monkeypatch.undo()

    out = capsys.readouterr().out
    assert code == 0
    assert out.splitlines()[0] == TICK_HEADER
    assert len(out.splitlines()) == 2
    assert "from 1 file" not in out
    assert "not in the store" not in out


def test_a_store_path_the_terminal_cannot_show_does_not_end_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="ascii"))

    code = cli.main(["--dir", str(tmp_path / "d\u00e4ten\u20ac"), "stats"])
    sys.stdout.flush()
    text = raw.getvalue().decode("ascii")
    monkeypatch.undo()

    assert code == 0
    assert "d\\xe4ten\\u20ac: 0 files, 0.0 MB" in text


def test_side_is_taken_in_any_case(run: Runner, data_dir: Path) -> None:
    seeded(data_dir, {minute_unit(F, "ASK", day(1)).key: one_candle()})

    out = run("gaps", "candles", "EUR/USD", "2022-06-01", "2022-06-01", "--side", "ask")
    fetch = cli.build_parser().parse_args(["candles", "EURUSD", "2022-06-01", "2022-06-01"])
    both = cli.build_parser().parse_args(
        ["candles", "EURUSD", "2022-06-01", "2022-06-01", "--side", "BOTH"]
    )

    assert (
        out.out
        == "1m ASK candles EURUSD 2022-06-01..2022-06-01: 1 held, 0 known absent, 0 not held\n"
    )
    assert (fetch.side, both.side) == ("both", "both")


@pytest.mark.parametrize(
    "argv",
    [
        ["stats"],
        ["verify", "--offline"],
        ["gaps", "ticks", *THREE_DAYS],
        ["export", "ticks", *THREE_DAYS],
    ],
)
def test_a_command_that_reads_a_store_says_when_there_is_none(
    run: Runner, data_dir: Path, argv: list[str]
) -> None:
    """A mistyped --dir, or another working directory, must not look like an empty store."""
    out = run(*argv)

    assert out.err.startswith(f"note: there is no store at {data_dir} (the folder is ")
    assert not data_dir.exists()


def test_a_scale_that_differs_from_the_built_in_one_is_said(run: Runner, data_dir: Path) -> None:
    seeded(data_dir, tick_bucket(1))
    span = ("export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01", "--scale")

    wrong = run(*span, "1000")
    same = run(*span, "100000")

    assert (
        "EURUSD has a built-in price scale of 100000: you gave --scale 1000, and the CSV uses "
        "yours" in wrong.err
    )
    assert "nothing in the files can confirm it" not in wrong.err
    # the built-in scale, typed out: the table confirms it, there is nothing to say
    assert same.err == "1 row from 1 file\n"


def test_a_long_listing_is_announced_before_it_starts(run: Runner) -> None:
    bucket = FakeRemote(tick_bucket(1))

    long = run("ticks", "EUR/USD", "2020-01-01", "2021-12-31", "--dry-run", remote=bucket)
    short = run("ticks", *THREE_DAYS, "--dry-run", remote=bucket)

    assert long.err == "asking the bucket for up to 24 listings to size the download ...\n"
    assert short.err == ""


def test_a_dry_run_with_nothing_to_do_says_that_no_request_was_made(
    run: Runner, data_dir: Path
) -> None:
    seeded(data_dir, tick_bucket(1, 2, 3))
    bucket = FakeRemote({})

    out = run("ticks", *THREE_DAYS, "--dry-run", remote=bucket)

    assert out.out.splitlines() == [
        "3 files: 3 already held, 0 known to be absent, 0 to download (0.0 MB), "
        "0 not in the bucket",
        "dry run: nothing to download, and no request was made",
    ]
    assert (bucket.lists, bucket.gets) == (0, 0)


def test_a_changed_file_is_replaced_by_deleting_it_and_fetching_again(
    run: Runner, data_dir: Path
) -> None:
    """What `verify` tells the user to do, done."""
    key = tick_unit(F, day(1)).key
    seeded(data_dir, {key: one_tick()})
    newer = FakeRemote({key: ticks_file([(1, 100, 99, 1.0, 1.0)])})

    found = run("verify", "--all", remote=newer)
    delete(data_dir / key)
    fetched = run("ticks", "EUR/USD", "2022-06-01", "2022-06-01", remote=newer)
    after = run("verify", "--all", remote=newer)

    assert found.code == 1
    assert f"  changed in the bucket: {key}" in found.out
    assert found.out.splitlines()[-1] == (
        "to replace a file that changed or is damaged: run verify again with --refetch"
    )
    assert "downloaded 1 file" in fetched.out
    assert (after.code, "to replace" in after.out) == (0, False)


def test_a_download_that_fails_midway_says_what_was_kept(run: Runner) -> None:
    bucket = FakeRemote(tick_bucket(1, 2, 3))
    bucket.fail_on = {tick_unit(F, day(2)).key}

    out = run("ticks", *THREE_DAYS, "--jobs", "1", remote=bucket)
    bucket.fail_on = {tick_unit(F, day(3)).key}
    again = run("ticks", *THREE_DAYS, "--jobs", "1", remote=bucket)

    assert out.code == 4
    assert out.err.splitlines()[-2:] == [
        "1 file downloaded in this run: kept, run it again to carry on",
        f"fx-tick-fetch: injected failure for {tick_unit(F, day(2)).key}",
    ]
    assert "1 already held" in again.out
    # the second run held one file before it began and downloaded one: it says one, not two
    assert again.err.splitlines()[-2:] == [
        "1 file downloaded in this run: kept, run it again to carry on",
        f"fx-tick-fetch: injected failure for {tick_unit(F, day(3)).key}",
    ]


def test_a_download_that_fails_at_once_has_nothing_kept_to_speak_of(run: Runner) -> None:
    bucket = FakeRemote(tick_bucket(1, 2, 3))
    bucket.fail_on = {tick_unit(F, day(1)).key}

    out = run("ticks", *THREE_DAYS, "--jobs", "1", remote=bucket)

    assert out.code == 4
    assert "kept" not in out.err


def test_instruments_that_cannot_save_the_list_still_prints_it(
    run: Runner, data_dir: Path, instrument_bucket: FakeRemote, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listing was answered and paid for: a full disk must not throw it away."""

    def full(*args: object, **kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "replace", full)
    out = run("instruments", remote=instrument_bucket)
    monkeypatch.undo()

    assert out.code == 0
    assert [line.split("\t")[0] for line in out.out.splitlines()] == [
        "DEUIDXEUR",
        "EURUSD",
        "USDJPY",
        "XYZABC",
    ]
    assert out.err.startswith(
        f"warning: cannot save the list in {data_dir / 'instruments.txt'} (No space left on "
        f"device): it will be asked for again next time\n"
    )
    assert not (data_dir / "instruments.txt").exists()
    assert list(data_dir.glob("*.part")) == []


def test_a_saved_list_with_no_name_in_it_is_asked_for_again(
    run: Runner, data_dir: Path, instrument_bucket: FakeRemote
) -> None:
    """A cache left empty by a power cut must not answer "0 of 0 instruments" for ever."""
    data_dir.mkdir()
    (data_dir / "instruments.txt").write_text("# the bucket's instrument folders, 2026-01-01\n")

    out = run("instruments", remote=instrument_bucket)

    assert "4 of 4 instruments" in out.err
    assert instrument_bucket.dir_lists == 1
    assert "EURUSD" in (data_dir / "instruments.txt").read_text()


# ---- standard error that cannot take a line -------------------------------------------------


class _TakesNothing(io.StringIO):
    """A standard error every write to which fails: a log on a full disk (ENOSPC), the
    terminal of a run left in the background, closed since (EIO)."""

    def __init__(self, code: int) -> None:
        super().__init__()
        self.code = code
        self.tried = 0

    def write(self, s: str) -> int:
        self.tried += 1
        raise OSError(self.code, os.strerror(self.code))


CANNOT_TAKE_A_LINE = pytest.mark.parametrize(
    "code", [errno.ENOSPC, errno.EIO], ids=["full-disk", "terminal-gone"]
)


@CANNOT_TAKE_A_LINE
def test_a_fetch_goes_on_to_its_end_when_standard_error_cannot_take_a_line(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """The progress line could not be written, and that ended the fetch: 250 files of 400
    held, exit code 120, for a run left alone with `2>>log` on a disk that filled up."""
    bucket = FakeRemote(tick_bucket(1, 2, 3))
    deaf = _TakesNothing(code)
    monkeypatch.setattr(sys, "stderr", deaf)

    done = cli.main(["--dir", str(data_dir), "ticks", *THREE_DAYS], make_remote=lambda s: bucket)

    assert done == 0
    assert deaf.tried > 0  # the plan, the cost, the progress: each was tried and dropped
    assert bucket.gets == 3
    assert len(Store(data_dir).index) == 3


@CANNOT_TAKE_A_LINE
def test_a_refusal_keeps_its_exit_code_when_standard_error_cannot_take_a_line(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    seeded(data_dir, tick_bucket(1))
    monkeypatch.setattr(sys, "stderr", _TakesNothing(code))

    reversed_days = ["export", "ticks", "EUR/USD", "2022-06-03", "2022-06-01"]

    assert cli.main(["--dir", str(data_dir), *reversed_days]) == 2


@pytest.mark.skipif(not Path("/dev/full").exists(), reason="needs /dev/full")
def test_an_export_with_standard_error_on_a_full_disk_is_exit_zero_and_whole(
    data_dir: Path, tmp_path: Path
) -> None:
    """The real thing, in a process of its own: the rows were written and the exit code was
    120, Python's for a stream it could not flush at the end."""
    seeded(data_dir, tick_bucket(1))
    out = tmp_path / "out.csv"

    with open("/dev/full", "w") as full:
        done = subprocess.run(  # noqa: S603 - our own interpreter and arguments
            [
                sys.executable,
                "-m",
                "fx_tick_fetch",
                "--dir",
                str(data_dir),
                "export",
                "ticks",
                "EUR/USD",
                "2022-06-01",
                "2022-06-01",
                "--out",
                str(out),
            ],
            stdout=subprocess.PIPE,
            stderr=full,
            text=True,
            timeout=60,
            check=False,
        )

    assert done.returncode == 0
    assert out.read_text().splitlines()[0] == TICK_HEADER
    assert len(out.read_text().splitlines()) == 2


def test_a_standard_error_that_was_closed_does_not_end_the_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed = io.StringIO()
    closed.close()
    monkeypatch.setattr(sys, "stderr", closed)

    cli.warn("a line for nobody")
    cli.warn("and a second")


def test_another_value_error_while_a_line_is_written_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a closed stream is dropped: a ValueError that is not about the stream is a
    defect, and must show."""

    class Odd(io.StringIO):
        def write(self, s: str) -> int:
            raise ValueError("not about the stream")

    monkeypatch.setattr(sys, "stderr", Odd())

    with pytest.raises(ValueError, match="not about the stream"):
        cli.warn("a line")


# ---- an error nobody expected ---------------------------------------------------------------


def _raising(exc: BaseException) -> Callable[..., Any]:
    def raises(*args: object, **kwargs: object) -> Any:
        raise exc

    return raises


@pytest.mark.parametrize(
    ("exc", "said"),
    [
        (ValueError("boom from a patch"), "ValueError: boom from a patch"),
        (TypeError("boom from a patch"), "TypeError: boom from a patch"),
        (RecursionError("too deep"), "RecursionError: too deep"),
        (MemoryError(), "MemoryError"),
        (EOFError(), "EOFError"),
        (AssertionError("an assertion"), "AssertionError: an assertion"),
    ],
    ids=["value", "type", "recursion", "memory", "eof", "assertion"],
)
@pytest.mark.parametrize("command", ["gaps", "verify"])
def test_an_unexpected_error_is_an_internal_error_with_a_code_of_its_own(
    run: Runner,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    exc: Exception,
    said: str,
) -> None:
    """It left through Python: a traceback and exit code 1, which is what `gaps` and
    `verify` answer when they found something. A script that reads the code took a crash for
    a finding."""
    seeded(data_dir, tick_bucket(1))
    monkeypatch.setattr(cli, command, _raising(exc))
    args = ["gaps", "ticks", *THREE_DAYS] if command == "gaps" else ["verify", "--offline"]

    out = run(*args)

    lines = out.err.splitlines()
    assert out.code == 70
    assert out.out == ""
    assert lines[0] == (
        f"fx-tick-fetch: internal error ({said}). This is a defect of the tool, not of your "
        "command: please report it, with the lines below, at "
        "https://github.com/dimitrios-git/fx-tick-fetch/issues"
    )
    assert lines[1] == "Traceback (most recent call last):"
    assert lines[-1] == said
    assert any("in raises" in line for line in lines)


def test_the_code_of_an_internal_error_is_none_of_the_documented_others() -> None:
    documented = {0, 1, 2, 3, 4, 5, 6, 130, 141}

    assert cli.INTERNAL_ERROR == 70
    assert cli.INTERNAL_ERROR not in documented


def test_gaps_that_found_something_is_still_exit_one_without_a_traceback(run: Runner) -> None:
    out = run("gaps", "ticks", *THREE_DAYS)

    assert out.code == 1
    assert "internal error" not in out.err
    assert "Traceback" not in out.err


def test_an_internal_error_shows_no_credential_of_the_environment(
    run: Runner, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lines are for a report, which is public: whatever a library put in its error's
    text, the three values of the environment are not in what the tool prints."""
    seeded(data_dir, tick_bucket(1))
    for name, value in INVENTED.items():
        monkeypatch.setenv(name, value)
    token = INVENTED["AWS_SESSION_TOKEN"]
    monkeypatch.setattr(cli, "gaps", _raising(ValueError(f"Invalid header value b'{token}'")))

    out = run("gaps", "ticks", *THREE_DAYS)

    assert out.code == 70
    assert token not in out.err
    assert out.err.count("(the value of AWS_SESSION_TOKEN)") == 2  # the line and the traceback


# ---- export --out and the store's own files -------------------------------------------------

STORES_OWN = ["index.csv", "requests.log", ".lock", "instruments.txt", ".gitignore"]
EXPORT_A_DAY = ["export", "ticks", "EUR/USD", "2022-06-01", "2022-06-01"]


def _files_of(folder: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(folder.iterdir()) if p.is_file()}


@pytest.mark.parametrize("there", [True, False], ids=["there", "not-there-yet"])
@pytest.mark.parametrize("name", STORES_OWN)
def test_export_refuses_to_write_over_a_file_of_the_stores(
    run: Runner, data_dir: Path, name: str, there: bool
) -> None:
    """`--out fx-tick-data/index.csv` ended with exit 0 and "written to": the store had
    forgotten every file it held, and the next fetch of the range paid for all of it again."""
    seeded(data_dir, tick_bucket(1))
    own = data_dir / name
    if there and not own.exists():
        own.write_text("EURUSD\n", encoding="utf-8")
    if not there and name != "index.csv":
        own.unlink(missing_ok=True)
    before = _files_of(data_dir)

    out = run(*EXPORT_A_DAY, "--out", str(own))

    assert out.code == 2
    assert out.out == ""
    assert (
        out.err
        == f"fx-tick-fetch: --out {own}: that is the store's own {name}: give another name\n"
    )
    assert _files_of(data_dir) == before


def test_export_tells_the_stores_index_by_the_file_not_by_its_spelling(
    run: Runner, data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded(data_dir, tick_bucket(1))
    before = _files_of(data_dir)
    (data_dir / "sub").mkdir()
    monkeypatch.chdir(data_dir)
    spellings = [
        "index.csv",
        "./index.csv",
        "sub/../index.csv",
        str(data_dir / "sub" / ".." / "index.csv"),
    ]
    if hasattr(os, "link"):
        os.link(data_dir / "index.csv", tmp_path / "another-name.csv")
        spellings.append(str(tmp_path / "another-name.csv"))

    for typed in spellings:
        out = run(*EXPORT_A_DAY, "--out", typed)

        assert out.code == 2, typed
        assert out.err == (
            f"fx-tick-fetch: --out {typed}: that is the store's own index.csv: give another name\n"
        )
    assert _files_of(data_dir) == before


def test_export_into_the_store_folder_under_another_name_is_allowed(
    run: Runner, data_dir: Path
) -> None:
    seeded(data_dir, tick_bucket(1))

    out = run(*EXPORT_A_DAY, "--out", str(data_dir / "index.csv.csv"))

    assert out.code == 0
    assert (data_dir / "index.csv.csv").read_text().splitlines()[0] == TICK_HEADER
    assert len(Store(data_dir).index) == 1


def test_export_without_a_store_refuses_the_place_of_its_index(run: Runner, data_dir: Path) -> None:
    """Nothing is there yet: the name is told by where the file would be."""
    data_dir.mkdir()

    out = run(*EXPORT_A_DAY, "--out", str(data_dir / "index.csv"))

    assert out.code == 2
    assert "that is the store's own index.csv" in out.err
    assert not (data_dir / "index.csv").exists()


# ---- a tilde the shell left standing -------------------------------------------------------


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home folder of the test's own, and another folder to stand in."""
    at = tmp_path / "home"
    at.mkdir()
    (tmp_path / "cwd").mkdir()
    monkeypatch.setenv("HOME", str(at))
    monkeypatch.setenv("USERPROFILE", str(at))
    monkeypatch.chdir(tmp_path / "cwd")

    return at


def test_a_tilde_in_dir_is_the_home_folder_also_after_an_equals_sign(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """bash expands `~` at the start of a word only: `--dir=~/fx-data` arrived as typed, the
    store was made in a folder named `~` under the current one, and the messages called it
    `~/fx-data`, which reads as the home folder."""
    bucket = FakeRemote(tick_bucket(1, 2, 3))

    done = cli.main(["--dir=~/fx-data", "ticks", *THREE_DAYS], make_remote=lambda s: bucket)

    assert done == 0
    assert len(Store(home / "fx-data").index) == 3
    assert not Path("~").exists()
    capsys.readouterr()
    assert cli.main(["--dir=~/fx-data", "stats"]) == 0
    assert f"store {home / 'fx-data'}: 3 files" in capsys.readouterr().out


def test_a_tilde_in_the_variable_is_the_home_folder(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FX_TICK_FETCH_DIR", "~/fx-env")
    bucket = FakeRemote(tick_bucket(1, 2, 3))

    assert cli.main(["ticks", *THREE_DAYS], make_remote=lambda s: bucket) == 0

    assert len(Store(home / "fx-env").index) == 3
    assert not Path("~").exists()


def test_a_tilde_in_out_is_the_home_folder(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seeded(home / "fx-data", tick_bucket(1))

    done = cli.main(["--dir", "~/fx-data", *EXPORT_A_DAY, "--out=~/out.csv"])

    assert done == 0
    assert (home / "out.csv").read_text().splitlines()[0] == TICK_HEADER
    assert not Path("~").exists()
    assert "written to ~/out.csv" in capsys.readouterr().err


def test_a_folder_named_tilde_is_still_reachable_by_its_path(home: Path) -> None:
    bucket = FakeRemote(tick_bucket(1, 2, 3))

    assert cli.main(["--dir", "./~/x", "ticks", *THREE_DAYS], make_remote=lambda s: bucket) == 0

    assert len(Store(Path("~") / "x").index) == 3
    assert not (home / "x").exists()


def test_a_home_folder_that_cannot_be_found_is_a_refusal_not_a_traceback(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    nobody = "~no-such-user-of-this-test/x"

    err = parse_error(capsys, f"--dir={nobody}", "stats")
    assert f"argument --dir: {nobody!r} starts with a home folder that cannot be found" in err

    monkeypatch.setenv("FX_TICK_FETCH_DIR", nobody)
    assert cli.main(["stats"]) == 2
    assert capsys.readouterr().err == (
        f"fx-tick-fetch: FX_TICK_FETCH_DIR: {nobody!r} starts with a home folder that cannot "
        "be found: write the path out (./~ is a folder named ~ here)\n"
    )

    monkeypatch.delenv("FX_TICK_FETCH_DIR")
    seeded(home / "s", tick_bucket(1))
    assert cli.main(["--dir", str(home / "s"), *EXPORT_A_DAY, f"--out={nobody}.csv"]) == 2
    assert capsys.readouterr().err == (
        f"fx-tick-fetch: --out: '{nobody}.csv' starts with a home folder that cannot be "
        "found: write the path out (./~ is a folder named ~ here)\n"
    )


# ---- options in full, days in ASCII --------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["ticks", *THREE_DAYS, "--dry"],
        ["ticks", *THREE_DAYS, "--re"],
        ["ticks", *THREE_DAYS, "--allow"],
        ["candles", *THREE_DAYS, "--time", "1h"],
        ["verify", "--off"],
        ["export", "ticks", *THREE_DAYS, "--o", "x.csv"],
        ["--vers"],
        ["--di", "x", "stats"],
    ],
    ids=["dry", "re", "allow", "time", "off", "o", "vers", "di"],
)
def test_a_shortened_option_is_refused(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    argv: list[str],
) -> None:
    """argparse took any unique prefix (`--dry` for `--dry-run`): an interface nobody wrote
    down, which the next option added can break or turn into another option."""
    monkeypatch.chdir(tmp_path)  # were one accepted again, its file would not land in the tree
    short = next(a for a in argv if a.startswith("--"))

    err = parse_error(capsys, *argv)

    if argv[0] != short:  # before the command, argparse complains of what follows instead
        assert short in err.splitlines()[-1]


@pytest.mark.parametrize(
    ("typed", "why"),
    [
        ("\uff12\uff10\uff12\uff15-07-01", "write it YYYY-MM-DD"),  # full-width digits
        ("2025-07-\u0660\u0661", "write it YYYY-MM-DD"),  # Arabic-Indic digits
        ("2025-07-1", "write it YYYY-MM-DD"),
        ("2025-02-30", "not a day of the calendar"),
    ],
    ids=["full-width", "arabic-indic", "one-digit", "no-such-day"],
)
def test_a_day_is_written_in_ascii_digits(
    capsys: pytest.CaptureFixture[str], typed: str, why: str
) -> None:
    err = parse_error(capsys, "ticks", "EUR/USD", typed, "2025-07-02")

    assert why in err


# ---- a listing with a size no file has, and memory that ran out ---------------------------


class _ListsASizeBelowZero(FakeRemote):
    def list_prefix(self, prefix: str) -> dict[str, tuple[int, str]]:
        listed = super().list_prefix(prefix)
        hidden = tick_unit(F, day(2)).key

        return {k: ((-n if k == hidden else n), e) for k, (n, e) in listed.items()}


def test_a_listed_size_below_zero_stops_the_run_before_anything_is_downloaded(
    run: Runner, data_dir: Path
) -> None:
    """One key listed at minus the size of the file beside it made the plan's total zero:
    `--max-mb 0` let the run start and the file was downloaded and kept."""
    bucket = _ListsASizeBelowZero(tick_bucket(1, 2))
    hidden = tick_unit(F, day(2)).key

    for extra in ([], ["--dry-run"]):
        out = run(
            "ticks", "EUR/USD", "2022-06-01", "2022-06-02", "--max-mb", "0", *extra, remote=bucket
        )

        assert out.code == 4
        assert out.err == (
            f"fx-tick-fetch: LIST {listing_prefix(hidden)}: the listing gives {hidden} the size "
            f"{-len(one_tick())}, which no file has: that is not an answer of S3's, and nothing "
            "was downloaded\n"
        )
    assert bucket.gets == 0
    assert len(Store(data_dir).index) == 0


def test_memory_that_ran_out_while_a_file_is_unpacked_is_said_as_that(
    run: Runner, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It was "not a valid LZMA file: its header asks for more than 128 MiB of memory", exit
    code 5, for a sound file: a reader who believed it deleted and fetched it again."""

    class NoMemory:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def decompress(self, *args: object, **kwargs: object) -> bytes:
            raise MemoryError

    seeded(data_dir, tick_bucket(1))
    monkeypatch.setattr(lzma, "LZMADecompressor", NoMemory)

    out = run(*EXPORT_A_DAY)

    assert out.code == 2
    assert out.err == f"fx-tick-fetch: {tick_unit(F, day(1)).key}: not enough memory to unpack it\n"


def test_a_path_that_cannot_be_followed_is_not_called_the_stores_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Links in a circle, say: the export itself then says what is wrong with the name."""

    def lost(self: Path, strict: bool = False) -> Path:
        raise RuntimeError("Symlink loop from 'x'")

    monkeypatch.setattr(Path, "resolve", lost)

    assert cli._same_file(tmp_path / "not-there", tmp_path / "nor-this") is False
