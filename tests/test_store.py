"""The local store: file formats (version 1), atomic writes, torn files, locking, threads."""

from __future__ import annotations

import csv
import errno
import io
import os
import re
import stat
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from fx_tick_fetch import store as store_mod
from fx_tick_fetch.errors import FetchError, StoreError
from fx_tick_fetch.store import Store, default_root

from .fakes import delete

KEY = "EURUSD/2020/00/06_ticks.bi5"
KEY2 = "EURUSD/2020/00/07_ticks.bi5"
KEY3 = "EURUSD/2020/00/08_ticks.bi5"
STAMP = "2026-12-10T08:30:00Z"
HEADER = b"key,size,etag,fetched\r\n"

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")


@pytest.fixture
def fixed_stamp(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr("fx_tick_fetch.store._stamp", lambda: STAMP)

    return STAMP


def _make_unreadable(path: Path) -> None:
    """Replace a stored file with one of the wrong size, as a disk fault or an editor might."""
    path.chmod(0o644)
    path.write_bytes(b"x")
    path.chmod(0o444)


# ---- the on-disk formats: version 1, never to change ---------------------------------------


def test_new_store_creates_root_and_gitignore(tmp_path: Path) -> None:
    root = tmp_path / "a" / "b" / "store"
    Store(root)

    assert (root / ".gitignore").read_bytes() == b"*\n"
    assert not (root / "index.csv").exists()
    assert not (root / "requests.log").exists()


def test_existing_gitignore_is_left_alone(tmp_path: Path) -> None:
    root = tmp_path / "store"
    root.mkdir()
    (root / ".gitignore").write_text("mine\n")

    Store(root)

    assert (root / ".gitignore").read_text() == "mine\n"


def test_root_may_be_a_string(tmp_path: Path) -> None:
    s = Store(str(tmp_path / "s"))

    assert s.root == tmp_path / "s"
    assert s.index_file == tmp_path / "s" / "index.csv"
    assert s.log_file == tmp_path / "s" / "requests.log"


def test_index_format_is_exactly_version_1(store: Store, fixed_stamp: str) -> None:
    store.store(KEY, b"abc", "e1")
    store.store_absent(KEY2)

    assert store.index_file.read_bytes() == (
        HEADER + f"{KEY},3,e1,{fixed_stamp}\r\n".encode() + f"{KEY2},-1,,{fixed_stamp}\r\n".encode()
    )


def test_log_line_format_is_exactly_version_1(store: Store, fixed_stamp: str) -> None:
    store.log("GET", KEY, 123)
    store.log("LIST", "EURUSD/2020/00/")
    store.log("ERROR", "(ping)")

    assert (
        store.log_file.read_bytes()
        == (
            f"{fixed_stamp} GET {KEY} 123\n"
            f"{fixed_stamp} LIST EURUSD/2020/00/ 0\n"
            f"{fixed_stamp} ERROR (ping) 0\n"
        ).encode()
    )


def test_real_stamp_is_utc_iso_to_the_second(store: Store) -> None:
    store.store(KEY, b"abc", "e1")
    store.log("GET", KEY, 3)

    stamp = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"
    assert re.fullmatch(stamp, store.index[KEY][2])
    assert re.fullmatch(f"{stamp} GET {re.escape(KEY)} 3", store.log_file.read_text().strip())


def test_a_version_1_index_written_by_hand_loads(tmp_path: Path) -> None:
    root = tmp_path / "old"
    root.mkdir()
    (root / "index.csv").write_bytes(
        HEADER + b"A/2020/00/01_ticks.bi5,10,abc123,2026-01-02T03:04:05Z\r\n"
        b"A/2020/00/02_ticks.bi5,-1,,2026-01-02T03:04:06Z\r\n"
        b"A/2020/00/03_ticks.bi5,0,d41d8cd98f00b204e9800998ecf8427e,2026-01-02T03:04:07Z\n"
    )

    s = Store(root)

    assert s.index == {
        "A/2020/00/01_ticks.bi5": (10, "abc123", "2026-01-02T03:04:05Z"),
        "A/2020/00/02_ticks.bi5": (-1, "", "2026-01-02T03:04:06Z"),
        "A/2020/00/03_ticks.bi5": (0, "d41d8cd98f00b204e9800998ecf8427e", "2026-01-02T03:04:07Z"),
    }
    assert s.damaged_rows == 0
    assert s.held() == ["A/2020/00/01_ticks.bi5", "A/2020/00/03_ticks.bi5"]
    assert s.absent() == ["A/2020/00/02_ticks.bi5"]


def test_the_later_row_for_a_key_wins(store: Store) -> None:
    store.store_absent(KEY)
    store.store(KEY, b"abcd", "e2")

    reopened = Store(store.root)

    assert reopened.index[KEY][:2] == (4, "e2")
    assert reopened.held() == [KEY]
    assert reopened.absent() == []


def test_empty_index_file_gets_its_header_on_first_append(store: Store) -> None:
    store.index_file.write_bytes(b"")

    store.store_absent(KEY)

    assert store.index_file.read_bytes().startswith(HEADER)
    assert Store(store.root).absent() == [KEY]


def test_header_is_written_once(store: Store) -> None:
    store.store(KEY, b"a", "e")
    store.store(KEY2, b"b", "e")

    assert store.index_file.read_bytes().count(HEADER) == 1


# ---- persistence, state(), read(), held(), absent() ----------------------------------------


def test_state_of_a_key_never_decided_is_none(store: Store) -> None:
    assert store.state(KEY) is None
    assert store.read(KEY) is None
    assert store.held() == []
    assert store.absent() == []


def test_stored_file_is_had_and_readable(store: Store) -> None:
    store.store(KEY, b"abc", "e1")

    assert store.state(KEY) == "have"
    assert store.read(KEY) == b"abc"
    assert store.path(KEY).read_bytes() == b"abc"
    assert store.index[KEY][:2] == (3, "e1")


def test_empty_file_is_had_not_absent(store: Store) -> None:
    store.store(KEY, b"", "d41d8cd98f00b204e9800998ecf8427e")

    assert store.state(KEY) == "have"
    assert store.read(KEY) == b""
    assert store.held() == [KEY]


def test_absent_key_has_no_file_and_reads_none(store: Store) -> None:
    store.store_absent(KEY)

    assert store.state(KEY) == "absent"
    assert store.read(KEY) is None
    assert store.index[KEY][:2] == (-1, "")
    assert not store.path(KEY).exists()


def test_deleted_file_is_damaged(store: Store) -> None:
    store.store(KEY, b"abc", "e1")
    delete(store.path(KEY))

    assert store.state(KEY) == "damaged"
    assert store.read(KEY) is None


@pytest.mark.parametrize("content", [b"", b"ab", b"abcd", b"x" * 1000])
def test_file_of_the_wrong_size_is_damaged(store: Store, content: bytes) -> None:
    store.store(KEY, b"abc", "e1")
    store.path(KEY).chmod(0o644)
    store.path(KEY).write_bytes(content)

    assert store.state(KEY) == "damaged"
    assert store.read(KEY) is None


def test_a_directory_where_the_file_should_be_is_damaged(store: Store) -> None:
    store.store(KEY, b"abc", "e1")
    delete(store.path(KEY))
    store.path(KEY).mkdir()

    assert store.state(KEY) == "damaged"


def test_state_survives_a_new_store_object(tmp_path: Path) -> None:
    root = tmp_path / "s"
    first = Store(root)
    first.store(KEY, b"abc", "e1")
    first.store_absent(KEY2)

    second = Store(root)

    assert second.state(KEY) == "have"
    assert second.state(KEY2) == "absent"
    assert second.state(KEY3) is None
    assert second.read(KEY) == b"abc"
    assert second.index == first.index
    assert second.damaged_rows == 0


def test_held_and_absent_are_sorted(store: Store) -> None:
    for key in (KEY3, KEY, KEY2):
        store.store(key, b"x", "e")
    store.store_absent("EURUSD/2020/00/05_ticks.bi5")
    store.store_absent("EURUSD/2019/11/31_ticks.bi5")

    assert store.held() == [KEY, KEY2, KEY3]
    assert store.absent() == ["EURUSD/2019/11/31_ticks.bi5", "EURUSD/2020/00/05_ticks.bi5"]


def test_damaged_file_still_counts_as_held(store: Store) -> None:
    """held() reports what the index says; state() says whether the file agrees."""
    store.store(KEY, b"abc", "e1")
    delete(store.path(KEY))

    assert store.held() == [KEY]


# ---- writing: atomic, read-only, re-storing ------------------------------------------------


@posix_only
def test_stored_file_is_read_only(store: Store) -> None:
    store.store(KEY, b"abc", "e1")

    assert stat.S_IMODE(store.path(KEY).stat().st_mode) == 0o444


def test_store_leaves_no_part_file_behind(store: Store) -> None:
    store.store(KEY, b"abc", "e1")

    assert sorted(p.name for p in store.path(KEY).parent.iterdir()) == ["06_ticks.bi5"]


def test_leftover_part_file_is_never_a_file_we_have(store: Store) -> None:
    target = store.path(KEY)
    target.parent.mkdir(parents=True)
    target.with_name(target.name + ".part").write_bytes(b"half a fi")

    assert store.state(KEY) is None
    assert store.read(KEY) is None
    assert store.held() == []
    assert not target.exists()


@posix_only
def test_storing_over_a_leftover_part_file_replaces_it(store: Store) -> None:
    target = store.path(KEY)
    target.parent.mkdir(parents=True)
    part = target.with_name(target.name + ".part")
    part.write_bytes(b"half")
    part.chmod(0o444)

    store.store(KEY, b"abc", "e1")

    assert store.read(KEY) == b"abc"
    assert not part.exists()


def test_a_crash_before_the_rename_leaves_no_file_and_no_row(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    def crash(src: Any, dst: Any) -> None:
        raise OSError("disk fell off")

    monkeypatch.setattr("fx_tick_fetch.store.os.replace", crash)
    with pytest.raises(OSError, match="disk fell off"):
        store.store(KEY, b"abc", "e1")
    monkeypatch.undo()

    assert not store.path(KEY).exists()
    assert store.state(KEY) is None
    assert not store.index_file.exists()
    assert Store(store.root).held() == []

    store.store(KEY, b"abc", "e1")  # the next run recovers over the leftover .part

    assert store.state(KEY) == "have"


@posix_only
def test_restoring_over_a_damaged_read_only_file(store: Store) -> None:
    store.store(KEY, b"abc", "e1")
    _make_unreadable(store.path(KEY))
    assert store.state(KEY) == "damaged"

    store.store(KEY, b"abc", "e1")

    assert store.state(KEY) == "have"
    assert store.read(KEY) == b"abc"
    assert stat.S_IMODE(store.path(KEY).stat().st_mode) == 0o444


def test_restoring_with_different_bytes_updates_the_row(store: Store) -> None:
    store.store(KEY, b"abc", "e1")
    store.store(KEY, b"abcdef", "e2")

    assert store.read(KEY) == b"abcdef"
    assert Store(store.root).index[KEY][:2] == (6, "e2")


def test_store_creates_nested_directories(store: Store) -> None:
    store.store("A/2020/00/06/BID_candles_min_1.bi5", b"abc", "e")

    assert (store.root / "A" / "2020" / "00" / "06" / "BID_candles_min_1.bi5").is_file()


@pytest.mark.parametrize(
    "key", ["../x", "a/../b", "/abs", "a//b", "a b", "", "a/b/", "a\\b", "a\nb", "a,b"]
)
def test_bad_keys_are_refused(store: Store, key: str) -> None:
    with pytest.raises(FetchError, match="not a bucket key"):
        store.path(key)
    with pytest.raises(FetchError):
        store.store(key, b"x", "e")
    with pytest.raises(FetchError):
        store.store_absent(key)

    assert store.index == {}
    assert not store.index_file.exists()
    assert sorted(p.name for p in store.root.iterdir()) == [".gitignore"]


@pytest.mark.parametrize("key", [".", "./", "a/./b", "./a", "a/.", "a\n"])
def test_a_key_that_is_the_store_root_or_a_dot_segment_is_refused(store: Store, key: str) -> None:
    with pytest.raises(FetchError):
        store.path(key)


# ---- a torn index --------------------------------------------------------------------------

GOOD = f"{KEY},3,e1,{STAMP}\r\n".encode()


@pytest.mark.parametrize(
    ("tail", "damaged"),
    [
        pytest.param(b"EURUSD/2020/00/07_ticks.bi5,3,e", 1, id="cut-in-etag"),
        pytest.param(b"EURUSD/2020/00/07_ticks.bi5,3", 1, id="cut-after-size"),
        pytest.param(b"EURUSD/2020/00/07_ticks.bi5,", 1, id="cut-after-comma"),
        pytest.param(b"EURUSD/2020/00/0", 1, id="cut-in-key"),
        pytest.param(b"x,notanumber,e,s\r\n", 1, id="size-not-a-number"),
        pytest.param(b"x,1,2,3,4\r\n", 1, id="five-fields-the-fourth-no-time"),
        pytest.param(b"junk\r\n", 1, id="one-field"),
        pytest.param(b",,,\r\n", 1, id="empty-fields"),
        pytest.param(b"x,1.5,e,s\r\n", 1, id="float-size"),
        pytest.param(b"\xff\xfe\x00junk\r\n", 1, id="binary-junk"),
        pytest.param(b"\r\n\r\n", 0, id="blank-lines-are-not-damage"),
        pytest.param(b"", 0, id="nothing"),
    ],
)
def test_torn_index_loads_and_counts_damaged_rows(
    tmp_path: Path, tail: bytes, damaged: int
) -> None:
    root = tmp_path / "s"
    root.mkdir()
    (root / "index.csv").write_bytes(HEADER + GOOD + tail)

    s = Store(root)

    assert s.damaged_rows == damaged
    assert s.index == {KEY: (3, "e1", STAMP)}


@pytest.mark.parametrize(
    "earlier",
    [f"{KEY},-1,,{STAMP}", f"{KEY},3,e1,{STAMP}"],
    ids=["said-absent", "said-held"],
)
@pytest.mark.parametrize("cut", [f"{KEY},3", f"{KEY},3,e2,more,{STAMP}"], ids=["torn", "longer"])
def test_a_damaged_line_takes_back_what_earlier_lines_said_of_its_file(
    tmp_path: Path, earlier: str, cut: str
) -> None:
    """An earlier line said "absent", the later line that recorded the file was cut short:
    the file stayed "known absent" and no run asked for it again, though `stats` and the
    documents say it is fetched again."""
    other = "EURUSD/2020/00/07_ticks.bi5"
    root = tmp_path / "s"
    root.mkdir()
    lines = [earlier, f"{other},-1,,{STAMP}", cut]
    (root / "index.csv").write_bytes(HEADER + "".join(f"{x}\r\n" for x in lines).encode())

    s = Store(root)

    assert s.damaged_rows == 1
    assert s.state(KEY) is None  # never decided: the next run asks for it
    assert s.index == {other: (-1, "", STAMP)}  # and nobody else's line is touched


# ---- fields a later version may add ----------------------------------------------------------


def _index(tmp_path: Path, *lines: str, header: bytes = HEADER) -> Store:
    root = tmp_path / "s"
    root.mkdir()
    (root / "index.csv").write_bytes(header + "".join(f"{x}\r\n" for x in lines).encode())
    return Store(root)


def test_fields_after_the_fourth_are_ignored_when_the_fourth_is_a_time(tmp_path: Path) -> None:
    """A later version may add columns after ``fetched``: this one reads the four it knows.
    Skipped as damaged, such a line cost the file it recorded (it was fetched again) and
    what an earlier line had said of that file."""
    s = _index(
        tmp_path,
        f"{KEY},3,e1,{STAMP},x",
        f"{KEY2},-1,,{STAMP},,",
        f'{KEY3},5,e3,{STAMP},"one, quoted",7',
        header=b"key,size,etag,fetched,more,and-more\r\n",
    )

    assert s.damaged_rows == 0
    assert s.index == {KEY: (3, "e1", STAMP), KEY2: (-1, "", STAMP), KEY3: (5, "e3", STAMP)}
    assert s.state(KEY2) == "absent"
    assert s.absent() == [KEY2]


@pytest.mark.parametrize(
    "earlier", [f"{KEY},-1,,{STAMP}", f"{KEY},3,e1,{STAMP}"], ids=["said-absent", "said-held"]
)
def test_a_longer_line_is_the_last_word_on_its_file_like_any_other(
    tmp_path: Path, earlier: str
) -> None:
    s = _index(tmp_path, earlier, f"{KEY},4,e2,{STAMP},more")

    assert s.damaged_rows == 0
    assert s.index == {KEY: (4, "e2", STAMP)}


@pytest.mark.parametrize("fourth", ["", "whatever", "2026-12-1", "10/12/2026 08:30"])
def test_a_line_of_four_fields_is_not_asked_for_the_form_of_its_time(
    tmp_path: Path, fourth: str
) -> None:
    """Only a longer line is. A line of four fields is read as it always was, whatever its
    fourth says: one cut short inside its time by a crash, one another program wrote in a
    form of its own. Asked for the form, each would cost its file a second download."""
    s = _index(tmp_path, f"{KEY},3,e1,{fourth}", f"{KEY2},-1,,{fourth}")

    assert s.damaged_rows == 0
    assert s.index == {KEY: (3, "e1", fourth), KEY2: (-1, "", fourth)}


def test_a_line_of_four_fields_after_a_longer_one_is_the_last_word(tmp_path: Path) -> None:
    s = _index(tmp_path, f"{KEY},4,e2,{STAMP},more", f"{KEY},-1,,{STAMP}")

    assert s.damaged_rows == 0
    assert s.state(KEY) == "absent"


def test_a_file_a_longer_line_records_is_held(tmp_path: Path) -> None:
    """And this version goes on writing its four fields after it; both kinds are read."""
    s = _index(tmp_path, f"{KEY},3,e1,{STAMP},more")
    s.path(KEY).parent.mkdir(parents=True)
    s.path(KEY).write_bytes(b"abc")

    assert s.state(KEY) == "have"
    assert s.held() == [KEY]

    s.store_absent(KEY2)
    again = Store(s.root)

    assert again.damaged_rows == 0
    assert again.state(KEY) == "have"
    assert again.state(KEY2) == "absent"
    assert s.index_file.read_bytes().startswith(HEADER + f"{KEY},3,e1,{STAMP},more\r\n".encode())


@pytest.mark.parametrize(
    "fourth",
    [
        "",
        "more",
        "3",
        "2026-12-10",
        "2026-12-10 08:30:00Z",
        "2026-12-10T08:30:00",
        "2026-12-10T08:30:00+00:00",
        "2026-12-10T08:30:00.5Z",
        "2026-12-10T08:30:00z",
        "2026-12-10t08:30:00Z",
        "2026-12-10T08:30:0Z",
        "2026-12-10T08:3:00Z",
        "2026-12-10T8:30:00Z",
        "2026-12-1T08:30:00Z",
        "2026-1-10T08:30:00Z",
        "2026-12-10T08:30:000Z",
        "26-12-10T08:30:00Z",
        " 2026-12-10T08:30:00Z",
        "2026-12-10T08:30:00Z ",
        "\u0662\u0660\u0662\u0666-12-10T08:30:00Z",
        f"{STAMP}{KEY2}",
    ],
)
def test_a_longer_line_is_damaged_unless_its_fourth_field_is_a_time_as_the_tool_writes_it(
    tmp_path: Path, fourth: str
) -> None:
    s = _index(tmp_path, f"{KEY},3,e1,{STAMP}", f"{KEY},4,e2,{fourth},more")

    assert s.damaged_rows == 1
    assert s.state(KEY) is None  # as with any damaged line: what the earlier one said is off
    assert s.index == {}


@pytest.mark.parametrize(
    "glued",
    [
        f"{KEY},3{KEY2},4,e2,{STAMP}",
        f"{KEY},3,e{KEY2},4,e2,{STAMP}",
        f"{KEY},3,e1,{KEY2},4,e2,{STAMP}",
        f"{KEY},3,e1,2026-12-1{KEY2},4,e2,{STAMP}",
        f"{KEY},3,e1,{STAMP}{KEY2},4,e2,{STAMP}",
    ],
    ids=["in-the-size", "in-the-etag", "after-the-etag", "in-the-time", "after-the-time"],
)
def test_two_lines_run_together_are_not_read_as_one_longer_line(tmp_path: Path, glued: str) -> None:
    """What the time in the fourth field is looked at for: a line cut short with the next
    one on its end has more than four fields too, and its first four record no file."""
    s = _index(tmp_path, glued)

    assert s.damaged_rows == 1
    assert s.index == {}


def test_a_longer_line_cut_short_after_its_time_still_records_its_file(tmp_path: Path) -> None:
    """The four fields this version reads are whole; what follows them is not its to judge."""
    root = tmp_path / "s"
    root.mkdir()
    (root / "index.csv").write_bytes(HEADER + f"{KEY},3,e1,{STAMP},mo".encode())

    s = Store(root)

    assert s.damaged_rows == 0
    assert s.index == {KEY: (3, "e1", STAMP)}


@pytest.mark.parametrize("cut", [KEY[:-1], KEY[:16], KEY[:1]], ids=["one-short", "in-the-day", "E"])
def test_a_line_cut_short_inside_its_key_takes_back_absent_from_what_it_may_have_recorded(
    tmp_path: Path, cut: str
) -> None:
    """The line that recorded the file ended inside its key: no key to take anything back
    from, so the earlier "absent" stood, for good. Any file whose key starts like the
    fragment may have been the one: for those, "absent" is undecided again. What is held
    keeps its line (a file on disk is checked against it), and so does everybody else."""
    held = "EURUSD/2020/00/05_ticks.bi5"
    other = "USDJPY/2020/00/07_ticks.bi5"
    root = tmp_path / "s"
    root.mkdir()
    lines = [f"{KEY},-1,,{STAMP}", f"{held},3,e1,{STAMP}", f"{other},-1,,{STAMP}", cut]
    (root / "index.csv").write_bytes(HEADER + "\r\n".join(lines).encode())

    s = Store(root)

    assert s.damaged_rows == 1
    assert s.state(KEY) is None  # the next run asks the bucket for it
    assert s.index == {held: (3, "e1", STAMP), other: (-1, "", STAMP)}


def test_what_is_recorded_after_a_line_cut_short_inside_its_key_stands(tmp_path: Path) -> None:
    """The cut line stays in the file: it takes back what came before it, at every reading,
    and nothing that a later run has found out since."""
    root = tmp_path / "s"
    root.mkdir()
    lines = [f"{KEY},-1,,{STAMP}", KEY[:16], f"{KEY},-1,,{STAMP}"]
    (root / "index.csv").write_bytes(HEADER + "".join(f"{x}\r\n" for x in lines).encode())

    s = Store(root)

    assert s.damaged_rows == 1
    assert s.state(KEY) == "absent"


def test_a_damaged_line_without_a_readable_key_takes_nothing_back(tmp_path: Path) -> None:
    root = tmp_path / "s"
    root.mkdir()
    (root / "index.csv").write_bytes(HEADER + GOOD + b"EURUSD/2020/00/06_ticks.bi5 ,3\r\n")

    s = Store(root)

    assert s.damaged_rows == 1
    assert s.index == {KEY: (3, "e1", STAMP)}


@pytest.mark.parametrize(
    ("bad", "damaged"),
    [
        # a quote inside a field is a character of it: the line is whole, its ETag is not
        pytest.param(b'EURUSD/2020/00/07_ticks.bi5,3,e"1,' + STAMP.encode(), 0, id="in-a-field"),
        pytest.param(b'"EURUSD/2020/00/07_ticks.bi5,3,e1,' + STAMP.encode(), 1, id="first"),
        pytest.param(b'EURUSD/2020/00/07_ticks.bi5,3,"e1,' + STAMP.encode(), 1, id="opens-etag"),
    ],
)
def test_a_stray_quote_damages_its_own_line_only(tmp_path: Path, bad: bytes, damaged: int) -> None:
    """Read as one CSV stream, a quote opens a field that runs on over the line ends: every
    later line was lost, also the ones later runs appended, and their files were fetched
    again on every run."""
    root = tmp_path / "s"
    root.mkdir()
    later = f"{KEY3},-1,,{STAMP}\r\n".encode()
    (root / "index.csv").write_bytes(HEADER + GOOD + bad + b"\r\n" + later)

    s = Store(root)

    assert s.damaged_rows == damaged
    assert (KEY2 in s.index) == (not damaged)
    assert s.index[KEY] == (3, "e1", STAMP)
    assert s.state(KEY3) == "absent"  # the line after the quote is still read

    s.store_absent(KEY2)

    assert Store(root).state(KEY2) == "absent"  # and so is a line a later run appends


def test_torn_index_with_no_trailing_newline_does_not_glue_the_next_row(tmp_path: Path) -> None:
    root = tmp_path / "s"
    root.mkdir()
    torn = b"EURUSD/2020/00/07_ticks.bi5,3,e"  # a run killed mid-write
    (root / "index.csv").write_bytes(HEADER + GOOD + torn)
    s = Store(root)
    assert s.damaged_rows == 1

    s.store_absent(KEY3)

    raw = (root / "index.csv").read_bytes()
    assert raw.startswith(HEADER + GOOD + torn + b"\r\n" + KEY3.encode())
    assert raw.endswith(b"\r\n")
    again = Store(root)
    assert again.damaged_rows == 1  # only the torn line; the new row is whole
    assert again.state(KEY3) == "absent"
    assert again.index[KEY][:2] == (3, "e1")
    assert KEY2 not in again.index


def test_complete_index_gets_no_blank_line_before_the_next_row(store: Store) -> None:
    store.store(KEY, b"abc", "e1")
    store.store_absent(KEY2)

    lines = store.index_file.read_bytes().split(b"\r\n")

    assert len(lines) == 4  # header, two rows, and the empty string after the last CRLF
    assert lines[-1] == b""
    assert all(lines[:-1])


def test_index_ending_in_a_bare_newline_is_not_given_an_extra_one(tmp_path: Path) -> None:
    root = tmp_path / "s"
    root.mkdir()
    (root / "index.csv").write_bytes(HEADER + f"{KEY},3,e1,{STAMP}\n".encode())
    s = Store(root)

    s.store_absent(KEY2)

    assert b"\n\r\n" not in (root / "index.csv").read_bytes()
    assert Store(root).state(KEY2) == "absent"


def test_header_row_in_the_middle_is_skipped(tmp_path: Path) -> None:
    root = tmp_path / "s"
    root.mkdir()
    (root / "index.csv").write_bytes(HEADER + GOOD + HEADER)

    s = Store(root)

    assert s.damaged_rows == 0
    assert list(s.index) == [KEY]


# ---- create=False --------------------------------------------------------------------------


def test_create_false_creates_nothing_on_disk(tmp_path: Path) -> None:
    root = tmp_path / "does" / "not" / "exist"

    s = Store(root, create=False)

    assert not (tmp_path / "does").exists()
    assert s.index == {}
    assert s.damaged_rows == 0
    assert s.state(KEY) is None
    assert s.held() == []
    assert s.absent() == []
    assert s.request_totals() == (0, 0, 0, 0)


def test_create_false_on_an_existing_root_adds_no_gitignore(tmp_path: Path) -> None:
    (tmp_path / "s").mkdir()

    Store(tmp_path / "s", create=False)

    assert list((tmp_path / "s").iterdir()) == []


def test_create_false_still_reads_an_existing_store(store: Store) -> None:
    store.store(KEY, b"abc", "e1")

    ro = Store(store.root, create=False)

    assert ro.read(KEY) == b"abc"


# ---- exclusive() ---------------------------------------------------------------------------


def test_exclusive_refuses_a_second_holder(store: Store) -> None:
    other = Store(store.root)  # a second open file description, as a second process would have

    with (
        store.exclusive(),
        pytest.raises(StoreError, match="another fx-tick-fetch") as refused,
        other.exclusive(),
    ):
        pytest.fail("the second holder must not get in")

    assert refused.value.exit_code == 6
    assert str(store.root) in str(refused.value)


def test_exclusive_is_not_reentrant(store: Store) -> None:
    with store.exclusive(), pytest.raises(StoreError), store.exclusive():
        pytest.fail("the same store must not nest")


def test_exclusive_is_released_on_exit(store: Store) -> None:
    other = Store(store.root)

    with store.exclusive():
        pass
    with other.exclusive():
        pass
    with store.exclusive():
        pass


def test_exclusive_is_released_when_the_body_raises(store: Store) -> None:
    other = Store(store.root)

    with pytest.raises(RuntimeError, match="boom"), store.exclusive():
        raise RuntimeError("boom")

    with other.exclusive():
        pass


@pytest.mark.skipif(not Path("/proc/self/fd").exists(), reason="needs /proc")
def test_refused_attempts_do_not_leak_file_descriptors(store: Store) -> None:
    other = Store(store.root)

    with store.exclusive():
        before = len(os.listdir("/proc/self/fd"))
        for _ in range(20):
            with pytest.raises(StoreError), other.exclusive():
                pass
        after = len(os.listdir("/proc/self/fd"))

    assert after == before


def test_exclusive_creates_the_root_if_it_is_missing(tmp_path: Path) -> None:
    s = Store(tmp_path / "late", create=False)

    with s.exclusive():
        assert (tmp_path / "late" / ".lock").exists()


def test_exclusive_does_not_block_reading_or_writing_the_store(store: Store) -> None:
    with store.exclusive():
        store.store(KEY, b"abc", "e1")
        store.log("GET", KEY, 3)

    assert Store(store.root).state(KEY) == "have"


def test_windows_locking_calls_msvcrt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The win32 branches, run here against a stand-in for msvcrt."""
    calls: list[tuple[int, int]] = []

    class FakeMsvcrt:
        LK_NBLCK = 2
        LK_UNLCK = 0

        @staticmethod
        def locking(fd: int, mode: int, nbytes: int) -> None:
            assert nbytes == 1
            calls.append((fd, mode))

    fd = os.open(tmp_path / "lock", os.O_RDWR | os.O_CREAT)
    try:
        with monkeypatch.context() as m:
            m.setattr("sys.platform", "win32")
            m.setattr("fx_tick_fetch.store.msvcrt", FakeMsvcrt, raising=False)
            store_mod._lock_file(fd)
            store_mod._unlock_file(fd)
    finally:
        os.close(fd)

    assert calls == [(fd, FakeMsvcrt.LK_NBLCK), (fd, FakeMsvcrt.LK_UNLCK)]


# ---- threads -------------------------------------------------------------------------------


def test_many_threads_storing_and_logging_on_one_store(store: Store) -> None:
    threads, per_thread = 6, 15
    keys = [
        f"EURUSD/2020/{t:02d}/{i:02d}_ticks.bi5" for t in range(threads) for i in range(per_thread)
    ]

    def work(t: int) -> None:
        for i in range(per_thread):
            key = f"EURUSD/2020/{t:02d}/{i:02d}_ticks.bi5"
            store.store(key, bytes([t, i]) * 3, f"e{t}-{i}")
            store.log("GET", key, 6)

    with ThreadPoolExecutor(max_workers=threads) as pool:
        for fut in [pool.submit(work, t) for t in range(threads)]:
            fut.result()

    assert sorted(store.index) == sorted(keys)
    with store.index_file.open(newline="") as f:
        rows = list(csv.reader(f))
    assert rows[0] == ["key", "size", "etag", "fetched"]
    assert all(len(r) == 4 for r in rows)
    assert sorted(r[0] for r in rows[1:]) == sorted(keys)  # every row once, none glued
    assert store.index_file.read_bytes().count(b"\r\n") == len(keys) + 1

    log_lines = store.log_file.read_text().splitlines()
    assert len(log_lines) == len(keys)
    assert all(re.fullmatch(r"\S+ GET \S+ 6", line) for line in log_lines)

    again = Store(store.root)
    assert again.damaged_rows == 0
    assert again.index == store.index
    for t in range(threads):
        for i in range(per_thread):
            assert again.read(f"EURUSD/2020/{t:02d}/{i:02d}_ticks.bi5") == bytes([t, i]) * 3
    assert again.request_totals() == (len(keys), 0, 0, 6 * len(keys))


def test_concurrent_readers_and_writers_see_consistent_state(store: Store) -> None:
    keys = [f"EURUSD/2020/00/{d:02d}_ticks.bi5" for d in range(1, 21)]
    seen: list[str | None] = []

    def writer() -> None:
        for k in keys:
            store.store(k, b"abc", "e")

    def reader() -> None:
        for k in keys * 3:
            seen.append(store.state(k))
            store.held()
            store.absent()

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(writer), pool.submit(reader), pool.submit(reader)]
        for fut in futs:
            fut.result()

    assert set(seen) <= {None, "have"}  # never 'damaged' while a store() is in flight
    assert store.held() == sorted(keys)


# ---- request_totals() ----------------------------------------------------------------------


def test_request_totals_counts_each_operation(store: Store) -> None:
    store.log("GET", KEY, 100)
    store.log("GET", KEY2, 50)
    store.log("LIST", "EURUSD/2020/00/")
    store.log("LIST", "EURUSD/2020/01/")
    store.log("LIST", "EURUSD/2020/02/")
    store.log("ERROR", KEY3)

    assert store.request_totals() == (2, 3, 1, 150)


def test_request_totals_without_a_log_is_zero(store: Store) -> None:
    assert store.request_totals() == (0, 0, 0, 0)


@pytest.mark.parametrize(
    "junk",
    [
        "",
        "garbage",
        "two words",
        "a b c",
        "a b c d e",
        f"{STAMP} GET {KEY} notanumber",
        f"{STAMP} GET {KEY} -5",
        f"{STAMP} GET {KEY} 1.5",
        f"{STAMP} GET {KEY}",
        f"{STAMP} GET {KEY} 5 extra",
        f"{STAMP} GET {KEY} 12ab",
        f"{STAMP} GE",
    ],
)
def test_request_totals_ignores_junk_lines(store: Store, junk: str) -> None:
    store.log_file.write_text(f"{STAMP} GET {KEY} 10\n{junk}\n{STAMP} LIST p 0\n")

    assert store.request_totals() == (1, 1, 0, 10)


def test_request_totals_ignores_undecodable_bytes(store: Store) -> None:
    store.log_file.write_bytes(
        f"{STAMP} GET {KEY} 10\n".encode() + b"\xff\xfe\xfd\n" + f"{STAMP} ERROR k 0\n".encode()
    )

    assert store.request_totals() == (1, 0, 1, 10)


def test_request_totals_from_a_log_written_by_hand(tmp_path: Path) -> None:
    root = tmp_path / "s"
    root.mkdir()
    (root / "requests.log").write_text(
        "2026-12-01T10:00:00Z LIST EURUSD/2020/00/ 0\n"
        "2026-12-01T10:00:01Z GET EURUSD/2020/00/06_ticks.bi5 1234\n"
        "2026-12-01T10:00:02Z ERROR EURUSD/2020/00/07_ticks.bi5 0\n"
    )

    assert Store(root).request_totals() == (1, 1, 1, 1234)


def test_request_totals_ignores_a_line_with_unicode_digits_that_int_rejects(store: Store) -> None:
    store.log_file.write_text(f"{STAMP} GET {KEY} ²\n", encoding="utf-8")

    assert store.request_totals() == (0, 0, 0, 0)


@pytest.mark.parametrize(
    "size",
    ["\u0663", "1\u0663", "\uff15", "\u0967\u0968", "5\u00b2"],
    ids=["arabic-indic", "ascii-then-arabic-indic", "full-width", "devanagari", "superscript"],
)
def test_request_totals_ignores_a_size_in_digits_of_another_script_that_int_takes(
    store: Store, size: str
) -> None:
    """A superscript two is refused by `int()` itself; an Arabic-Indic three is not: it is
    a decimal digit, `int()` reads it as 3, and only the look at ASCII keeps such a line,
    which the tool never writes, out of the totals."""
    store.log_file.write_text(
        f"{STAMP} GET {KEY} 7\n{STAMP} GET {KEY2} {size}\n{STAMP} LIST x/ {size}\n",
        encoding="utf-8",
    )

    assert store.request_totals() == (1, 0, 0, 7)


# ---- default_root() ------------------------------------------------------------------------


def test_default_root_honours_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("FX_TICK_FETCH_DIR", str(tmp_path / "from-env"))

    assert default_root() == tmp_path / "from-env"


def test_default_root_without_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FX_TICK_FETCH_DIR", raising=False)

    assert default_root() == Path("fx-tick-data")


def test_store_without_a_root_uses_the_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("FX_TICK_FETCH_DIR", str(tmp_path / "env-store"))

    s = Store()

    assert s.root == tmp_path / "env-store"
    assert (s.root / ".gitignore").read_bytes() == b"*\n"


def test_explicit_root_beats_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("FX_TICK_FETCH_DIR", str(tmp_path / "env-store"))

    assert Store(tmp_path / "explicit").root == tmp_path / "explicit"
    assert not (tmp_path / "env-store").exists()


# ---- the helper csv writer -----------------------------------------------------------------


def test_text_appender_writes_encoded_text_and_reports_the_length() -> None:
    raw = io.BytesIO()
    appender = store_mod._TextAppender(raw)

    assert appender.write("aé\r\n") == 4  # characters, as csv expects of a text file
    assert raw.getvalue() == "aé\r\n".encode()


def test_log_does_not_glue_onto_a_torn_line(tmp_path: Path) -> None:
    store = Store(tmp_path / "s")
    store.log("GET", "A/x", 5)
    with store.log_file.open("a") as f:
        f.write("2026-01-01T00:00:00Z GET B/y")  # a write cut short: no newline
    store.log("GET", "C/z", 7)

    lines = store.log_file.read_text().splitlines()
    assert lines[1] == "2026-01-01T00:00:00Z GET B/y"
    assert lines[2].endswith(" GET C/z 7")
    assert store.request_totals() == (2, 0, 0, 12)


def test_request_totals_counts_bytes_only_for_downloads(tmp_path: Path) -> None:
    store = Store(tmp_path / "s")
    store.log_file.write_text("t FOO k 7\nt GET k 3\n")

    assert store.request_totals() == (1, 0, 0, 3)


def test_default_root_refuses_an_empty_environment_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Path("") is the current directory: the store, and a `*` .gitignore, would land there
    for empty in ("", "   "):
        monkeypatch.setenv("FX_TICK_FETCH_DIR", empty)

        with pytest.raises(FetchError, match="FX_TICK_FETCH_DIR is set but empty") as e:
            default_root()

        assert e.value.exit_code == 2


def test_a_store_without_a_root_does_not_become_the_current_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FX_TICK_FETCH_DIR", "")

    with pytest.raises(FetchError):
        Store()

    assert list(tmp_path.iterdir()) == []


# ---- exclusive(): the index after the wait, and other lock failures ------------------------


def test_exclusive_reloads_the_index_a_run_that_held_the_lock_wrote(tmp_path: Path) -> None:
    waiting = Store(tmp_path / "s")  # built (index read: empty) while another run holds the lock
    other = Store(tmp_path / "s")
    other.store(KEY, b"abc", "e1")
    other.store_absent(KEY2)
    assert waiting.state(KEY) is None

    with waiting.exclusive():
        assert waiting.state(KEY) == "have"
        assert waiting.state(KEY2) == "absent"
        assert waiting.held() == [KEY]


def test_exclusive_reload_does_not_double_count_damaged_rows(tmp_path: Path) -> None:
    root = tmp_path / "s"
    root.mkdir()
    (root / "index.csv").write_bytes(HEADER + b"garbage\r\n")
    store = Store(root)
    assert store.damaged_rows == 1

    with store.exclusive():
        assert store.damaged_rows == 1


@pytest.mark.parametrize("code", [errno.ENOLCK, errno.EOPNOTSUPP])
def test_a_lock_that_fails_for_another_reason_is_not_reported_as_another_run(
    store: Store, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    def cannot(fd: int) -> None:
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(store_mod, "_lock_file", cannot)

    with pytest.raises(StoreError) as e, store.exclusive():
        pytest.fail("no lock, no body")

    assert "another fx-tick-fetch" not in str(e.value)
    assert f"cannot lock {store.root}: {os.strerror(code)}" in str(e.value)
    assert e.value.exit_code == 6
    assert isinstance(e.value.__cause__, OSError)


@pytest.mark.parametrize("code", [errno.EACCES, errno.EDEADLK])
def test_on_windows_a_refused_lock_means_another_run(
    store: Store, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    def refused(fd: int) -> None:
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(store_mod, "_lock_file", refused)
    monkeypatch.setattr("fx_tick_fetch.store.sys.platform", "win32")

    with pytest.raises(StoreError, match="another fx-tick-fetch"), store.exclusive():
        pytest.fail("no lock, no body")


# ---- a read-only leftover .part ------------------------------------------------------------


def test_a_read_only_part_file_that_the_platform_will_not_delete_is_removable(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows refuses to delete a read-only file: stand in for that, on any platform."""
    target = store.path(KEY)
    target.parent.mkdir(parents=True)
    part = target.with_name(target.name + ".part")
    part.write_bytes(b"half")
    part.chmod(0o444)
    real_unlink = Path.unlink

    def windows_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.exists() and not os.access(self, os.W_OK):
            raise PermissionError(errno.EACCES, "Access is denied", str(self))
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", windows_unlink)

    store.store(KEY, b"abc", "e1")

    assert store.read(KEY) == b"abc"
    assert not part.exists()


# ---- failures that must stay tidy ---------------------------------------------------------


def test_a_write_that_fails_leaves_no_part_file(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full disk: the half-written file goes, and the key is not one the store holds."""

    def full(fd: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", full)

    with pytest.raises(OSError, match="No space left"):
        store.store("EURUSD/2022/05/01_ticks.bi5", b"data", "etag")

    monkeypatch.undo()
    assert [p.name for p in (store.root / "EURUSD/2022/05").iterdir()] == []
    assert store.state("EURUSD/2022/05/01_ticks.bi5") is None


def test_a_held_file_that_cannot_be_read_is_a_store_error(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.store("EURUSD/2022/05/01_ticks.bi5", b"data", "etag")

    def denied(self: Path) -> bytes:
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(Path, "read_bytes", denied)

    with pytest.raises(StoreError, match=r"cannot read .*01_ticks\.bi5: Permission denied"):
        store.read("EURUSD/2022/05/01_ticks.bi5")


def test_an_index_line_the_csv_module_refuses_is_a_damaged_row(tmp_path: Path) -> None:
    """A field longer than the csv module allows raises csv.Error: one bad line, not a crash,
    and the lines after it still count."""
    root = tmp_path / "store"
    root.mkdir()
    huge = "x" * (csv.field_size_limit() + 1)
    (root / "index.csv").write_text(
        "key,size,etag,fetched\r\n"
        "A/2022/05/01_ticks.bi5,-1,,2022-06-10T00:00:00Z\r\n"
        f"{huge},1,e,2022-06-10T00:00:00Z\r\n"
        "A/2022/05/02_ticks.bi5,-1,,2022-06-10T00:00:00Z\r\n"
    )

    store = Store(root)

    assert store.damaged_rows == 1
    assert store.absent() == ["A/2022/05/01_ticks.bi5", "A/2022/05/02_ticks.bi5"]


def test_a_root_that_is_a_file_is_a_store_error_even_when_nothing_is_created(
    tmp_path: Path,
) -> None:
    afile = tmp_path / "afile"
    afile.write_text("x")

    for create in (True, False):
        with pytest.raises(StoreError, match="afile is not a folder"):
            Store(afile, create=create)


def test_a_root_that_cannot_be_created_is_a_store_error(tmp_path: Path) -> None:
    afile = tmp_path / "afile"
    afile.write_text("x")

    with pytest.raises(StoreError, match=r"cannot use .* as the store"):
        Store(afile / "below")


def test_an_index_that_cannot_be_written_stops_the_run_before_it_starts(store: Store) -> None:
    """Found out when the lock is taken: not after the downloads it could not record."""
    store.store(KEY, b"abc", "e1")
    store.index_file.chmod(0o444)
    try:
        if os.access(store.index_file, os.W_OK):
            pytest.skip("this user can write a read-only file (root)")
        with pytest.raises(StoreError, match=r"cannot write .*index\.csv"), store.exclusive():
            pytest.fail("the lock was given")  # pragma: no cover
    finally:
        store.index_file.chmod(0o644)

    with store.exclusive():  # and the lock was let go
        pass


def test_a_file_system_that_refuses_chmod_still_keeps_the_download(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAT, some network shares: read-only is a guard, not a condition for keeping a file
    that has just been paid for."""

    def refuse(*args: object, **kwargs: object) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "chmod", refuse)
    store.store(KEY, b"abc", "e1")
    monkeypatch.undo()

    assert store.state(KEY) == "have"
    assert store.read(KEY) == b"abc"
    assert list(store.root.rglob("*.part")) == []


@pytest.mark.parametrize(
    "key",
    [
        "EURUSD/2020/00/0\ufffd_ticks.bi5",  # one byte of a key lost, read back as U+FFFD
        "EURUSD/2020/00/07 ticks.bi5",
        "../outside",
        "/absolute",
        "EURUSD//07_ticks.bi5",
        "EURUSD/./07_ticks.bi5",
    ],
)
def test_a_line_whose_key_this_tool_would_never_write_is_damaged(tmp_path: Path, key: str) -> None:
    """Taken as a held file, such a key ended every `verify` with "not a bucket key", exit 2,
    before one file was checked."""
    root = tmp_path / "s"
    root.mkdir()
    lines = HEADER + GOOD + f"{key},3,e2,{STAMP}\r\n".encode() + f"{KEY3},-1,,{STAMP}\r\n".encode()
    (root / "index.csv").write_bytes(lines)

    s = Store(root)

    assert s.damaged_rows == 1
    assert s.held() == [KEY]
    assert s.absent() == [KEY3]


@pytest.mark.parametrize("size", ["1_0", " 5", "5 ", "+5", "-2", "-0", "٣", "²", "0x10", ""])
def test_a_size_that_is_not_plain_digits_is_a_damaged_line(tmp_path: Path, size: str) -> None:
    """`int()` takes underscores, spaces, a sign and digits of other scripts."""
    root = tmp_path / "s"
    root.mkdir()
    (root / "index.csv").write_bytes(HEADER + GOOD + f"{KEY2},{size},e2,{STAMP}\r\n".encode())

    s = Store(root)

    assert s.damaged_rows == 1
    assert s.state(KEY2) is None


@pytest.mark.parametrize(("size", "state"), [("0", "damaged"), ("-1", "absent")])
def test_the_two_plain_sizes_at_the_edge_are_read(tmp_path: Path, size: str, state: str) -> None:
    root = tmp_path / "s"
    root.mkdir()
    (root / "index.csv").write_bytes(HEADER + GOOD + f"{KEY2},{size},e2,{STAMP}\r\n".encode())

    s = Store(root)

    assert s.damaged_rows == 0
    assert s.state(KEY2) == state  # "damaged": held by the index, no such file on disk


def test_a_size_of_eighteen_digits_is_read_and_one_of_nineteen_is_a_damaged_line(
    tmp_path: Path,
) -> None:
    """The edge of "no file is 10**18 bytes": the longest size that is read has 18 digits.
    The line with 400 digits below says nothing of where the edge lies."""
    for name in "abc":
        (tmp_path / name).mkdir()
    read = _index(tmp_path / "a", f"{KEY},3,e1,{STAMP}", f"{KEY2},{'9' * 18},e2,{STAMP}")
    refused = _index(tmp_path / "b", f"{KEY},3,e1,{STAMP}", f"{KEY2},{'9' * 19},e2,{STAMP}")
    ten_to_18 = _index(tmp_path / "c", f"{KEY},3,e1,{STAMP}", f"{KEY2},1{'0' * 18},e2,{STAMP}")

    assert read.damaged_rows == 0
    assert read.index[KEY2] == (999_999_999_999_999_999, "e2", STAMP)
    assert read.state(KEY2) == "damaged"  # held by the index, and no such file on disk
    assert (refused.damaged_rows, refused.state(KEY2)) == (1, None)
    assert KEY2 not in refused.index
    assert (ten_to_18.damaged_rows, ten_to_18.state(KEY2)) == (1, None)


def test_a_log_line_with_eighteen_digits_is_added_up_and_one_with_nineteen_is_not(
    store: Store,
) -> None:
    store.log_file.write_text(f"{STAMP} GET {KEY} {'9' * 18}\n{STAMP} GET {KEY2} {'9' * 19}\n")

    assert store.request_totals() == (1, 0, 0, 999_999_999_999_999_999)


def test_an_absurdly_long_number_is_a_damaged_line_not_a_crash(store: Store) -> None:
    store.store(KEY, b"abc", "e1")
    with store.index_file.open("a", newline="") as f:
        f.write(f"{KEY2},{'9' * 400},e,t\r\n")
    with store.log_file.open("a") as f:
        f.write(f"2026-12-10T08:30:00Z GET {KEY2} {'9' * 5000}\n")
        f.write(f"2026-12-10T08:30:00Z GET {KEY} 3\n")

    again = Store(store.root)

    assert again.damaged_rows == 1
    assert again.state(KEY2) is None
    assert again.request_totals() == (1, 0, 0, 3)


# ---- a link where a data file or its .part belongs -----------------------------------------


def _outside_file(tmp_path: Path) -> Path:
    """A file of the user's that is not the store's, readable by its owner alone."""
    outside = tmp_path / "outside" / "private.txt"
    outside.parent.mkdir()
    outside.write_bytes(b"not the store's")
    outside.chmod(0o600)

    return outside


def _link(at: Path, to: Path) -> None:
    at.parent.mkdir(parents=True, exist_ok=True)
    try:
        at.symlink_to(to)
    except (OSError, NotImplementedError):  # Windows without the right to make links
        pytest.skip("links cannot be made here")


@posix_only
@pytest.mark.parametrize("place", ["data-file", "part-file"])
def test_a_link_at_a_files_place_is_replaced_and_its_target_keeps_its_mode(
    store: Store, tmp_path: Path, place: str
) -> None:
    """chmod follows links: a link at a data file's place, or at its .part, left the file it
    points to readable by everybody (0600 became 0644), a file the tool never writes."""
    outside = _outside_file(tmp_path)
    target = store.path(KEY)
    at = target if place == "data-file" else target.with_name(target.name + ".part")
    _link(at, outside)

    store.store(KEY, b"abc", "e1")

    assert stat.S_IMODE(outside.stat().st_mode) == 0o600
    assert outside.read_bytes() == b"not the store's"
    assert not target.is_symlink()
    assert store.read(KEY) == b"abc"
    assert stat.S_IMODE(target.stat().st_mode) == 0o444
    assert sorted(p.name for p in target.parent.iterdir()) == ["06_ticks.bi5"]


@posix_only
def test_a_link_put_at_the_part_file_during_a_failed_write_keeps_its_targets_mode(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clean-up after a failure made the .part writable before deleting it, whatever
    stood there by then."""
    outside = _outside_file(tmp_path)
    part = store.path(KEY).with_name("06_ticks.bi5.part")

    def swapped_then_failed(fd: int) -> None:
        part.unlink()
        part.symlink_to(outside)
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr("fx_tick_fetch.store.os.fsync", swapped_then_failed)

    with pytest.raises(OSError, match="Input/output error"):
        store.store(KEY, b"abc", "e1")

    assert stat.S_IMODE(outside.stat().st_mode) == 0o600
    assert outside.read_bytes() == b"not the store's"
    assert not part.is_symlink()
    assert not part.exists()


@posix_only
def test_a_read_only_leftover_and_a_read_only_damaged_file_are_still_made_writable(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the three chmod calls are for (Windows deletes and replaces no read-only file)
    still happens for a file that is no link: each is seen to be made 0644."""
    made: list[tuple[str, int]] = []
    real = os.chmod

    def noting(path: Any, mode: int, **kwargs: Any) -> None:
        made.append((Path(path).name, mode))
        real(path, mode, **kwargs)

    store.store(KEY, b"old", "e0")
    part = store.path(KEY).with_name("06_ticks.bi5.part")
    part.write_bytes(b"half")
    part.chmod(0o444)
    monkeypatch.setattr("fx_tick_fetch.store.os.chmod", noting)

    store.store(KEY, b"abc", "e1")

    assert made == [
        ("06_ticks.bi5.part", 0o644),
        ("06_ticks.bi5.part", 0o444),
        ("06_ticks.bi5", 0o644),
    ]


# ---- a tilde in FX_TICK_FETCH_DIR ----------------------------------------------------------


def test_default_root_takes_a_tilde_at_the_start_as_the_home_folder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    monkeypatch.setenv("FX_TICK_FETCH_DIR", "~/fx-data")
    assert default_root() == tmp_path / "fx-data"

    monkeypatch.setenv("FX_TICK_FETCH_DIR", "~")
    assert default_root() == tmp_path

    monkeypatch.setenv("FX_TICK_FETCH_DIR", "./~/fx-data")  # a folder named ~: left alone
    assert str(default_root()) == str(Path("~") / "fx-data")

    monkeypatch.setenv("FX_TICK_FETCH_DIR", "data/~/x")
    assert default_root() == Path("data") / "~" / "x"


def test_default_root_refuses_a_home_folder_that_cannot_be_found(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Windows has no list of users to ask. Python takes another user's home folder to be the
    folder beside the current user's when that one is named after its user, and gives up when
    it is not: so the test gives the profile folder another name. Elsewhere the two variables
    change nothing: a user nobody knows has no home folder."""
    monkeypatch.setenv("USERNAME", "the-user-of-this-test")
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("FX_TICK_FETCH_DIR", "~no-such-user-of-this-test/fx-data")

    with pytest.raises(FetchError, match="starts with a home folder that cannot be found") as e:
        default_root()

    assert str(e.value).startswith("FX_TICK_FETCH_DIR: '~no-such-user-of-this-test/fx-data' ")
