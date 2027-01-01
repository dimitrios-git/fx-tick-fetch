"""The local store: every file exactly as the bucket has it, plus a record of decisions.

::

    <root>/<KEY>         the file as downloaded, read-only
    <root>/index.csv     key,size,etag,fetched: one line per decision (size -1: not in the bucket)
    <root>/requests.log  every request made, with the bytes it moved
    <root>/.gitignore    "*": the store never ends up in a commit
    <root>/.lock         held by a run that writes

The format is version 1 and stays backward compatible: ``docs/store.md``.
"""

from __future__ import annotations

import contextlib
import csv
import datetime as dt
import errno
import hashlib
import os
import re
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import IO

from .errors import FetchError, StoreError
from .layout import check_key, is_key

__all__ = ["Store", "default_root", "home_expanded"]

#: the folder of the store that holds the versions `verify --refetch` replaced. No
#: instrument's folder has a dot in its name, so it is never taken for one
REPLACED = ".replaced"
#: a size in index.csv: -1 for "absent", or plain ASCII digits
_SIZE = re.compile(r"-1|[0-9]{1,18}")
#: the time in index.csv, in the form _stamp writes. Only the form is looked at, and only in
#: a line of more than four fields: it tells a line a later version wrote with more fields
#: from two lines run together
_STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


def default_root() -> Path:
    """$FX_TICK_FETCH_DIR, or ./fx-tick-data. A variable that is set but empty (an unset
    shell variable in a script) is refused: ``Path("")`` is the current directory, and the
    store would put its files, and a ``*`` .gitignore, there. A ``~`` at its start is the
    home folder, as in a shell: a quoted value, a crontab or a service file leaves it as
    typed, and the store was made in a folder named ``~``."""
    got = os.environ.get("FX_TICK_FETCH_DIR")
    if got is None:
        return Path("fx-tick-data")
    if not got.strip():
        raise FetchError(
            "FX_TICK_FETCH_DIR is set but empty: unset it, or give the folder for the store"
        )

    return home_expanded(got, "FX_TICK_FETCH_DIR")


def home_expanded(typed: str, what: str) -> Path:
    """The path ``typed`` for ``what``, with a ``~`` or ``~user`` at its start replaced by
    that home folder. A shell does this only at the start of a word of its own: not after the
    ``=`` of ``--dir=~/x``, and not inside quotes. Only the first character counts: ``./~``
    is a folder named ``~``."""
    if not typed.startswith("~"):
        return Path(typed)
    full = os.path.expanduser(typed)
    if full.startswith("~"):  # left as it was: no such user, or no home folder to be found
        raise FetchError(
            f"{what}: {typed!r} starts with a home folder that cannot be found: write the "
            "path out (./~ is a folder named ~ here)"
        )

    return Path(full)


def _stamp() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_writable(path: Path) -> None:
    """Before a file of the store's is deleted or replaced: Windows refuses either while it
    is read-only. A link is left as it is: the mode that would change is that of the file it
    points to, which is not the store's, and a link is deleted or replaced whatever that is."""
    with contextlib.suppress(OSError):
        if not path.is_symlink():
            os.chmod(path, 0o644)


def _lock_file(fd: int) -> None:
    if sys.platform == "win32":
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _held_elsewhere(e: OSError) -> bool:
    """True if a failed lock means 'another run holds it', not a filesystem that cannot lock."""
    if isinstance(e, BlockingIOError):
        return True

    return sys.platform == "win32" and e.errno in (errno.EACCES, errno.EDEADLK)


def _unlock_file(fd: int) -> None:
    if sys.platform == "win32":
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


class Store:
    """The store. Safe to share between the threads of one run; ``exclusive()`` keeps two runs
    from writing at once. With ``create=False`` the constructor creates nothing on disk."""

    def __init__(self, root: Path | str | None = None, create: bool = True):
        self.root = Path(root if root is not None else default_root())
        self.index_file = self.root / "index.csv"
        self.log_file = self.root / "requests.log"
        self.index: dict[str, tuple[int, str, str]] = {}
        #: index lines that could not be read (a torn write); their files are fetched again
        self.damaged_rows = 0
        self._mutex = threading.RLock()
        if self.root.exists() and not self.root.is_dir():
            raise StoreError(f"{self.root} is not a folder: the store needs one")
        if create:
            try:
                self.root.mkdir(parents=True, exist_ok=True)
                ignore = self.root / ".gitignore"
                if not ignore.exists():
                    ignore.write_bytes(b"*\n")  # bytes: text mode would write \r\n on Windows
            except OSError as e:
                raise StoreError(f"cannot use {self.root} as the store: {e.strerror or e}") from e
        self._load()

    def _reload(self) -> None:
        with self._mutex:
            self.index.clear()
            self.damaged_rows = 0
            self._load()

    def _load(self) -> None:
        if not self.index_file.exists():
            return
        with self.index_file.open(newline="", errors="replace") as f:
            # one line at a time: read as a whole, a stray quote in one damaged line would
            # open a quoted field that swallows every line after it
            for line in f:
                try:
                    r = next(csv.reader([line]), [])
                except csv.Error:  # a line the csv module itself refuses: damaged, like a torn one
                    self.damaged_rows += 1
                    continue
                if not r or r[0] == "key":
                    continue
                # a size is -1 or plain digits (no file is 10**18 bytes); a key is one this
                # tool could have written: a line with anything else in it is damaged, and so
                # is one of fewer than four fields. A later version may add fields after the
                # fourth: such a line is read by its first four when the fourth is a time as
                # this tool writes it (anything else there is two lines run together)
                if (
                    len(r) < 4
                    or (len(r) > 4 and not _STAMP.fullmatch(r[3]))
                    or not _SIZE.fullmatch(r[1])
                    or not is_key(r[0])
                ):
                    self.damaged_rows += 1
                    if is_key(r[0]):
                        # what an earlier line said about this file no longer stands (it
                        # may say "absent" of a file this line recorded): it is undecided,
                        # and the next run that wants it asks the bucket again
                        self.index.pop(r[0], None)
                    if len(r) == 1 and r[0]:
                        # cut short inside its key (what is left of a key often reads as
                        # one): the line may have recorded any file whose key starts like
                        # this, so "absent" no longer stands for those either
                        for k in [k for k, v in self.index.items() if v[0] == -1]:
                            if k.startswith(r[0]):
                                del self.index[k]
                    continue
                self.index[r[0]] = (int(r[1]), r[2], r[3])

    # ---- who may write ---------------------------------------------------------------

    @contextlib.contextmanager
    def exclusive(self) -> Iterator[None]:
        """Hold the store for writing. A second run waiting on the same store fails at once."""
        self.root.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.root / ".lock", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            _lock_file(fd)
        except OSError as e:
            os.close(fd)
            if not _held_elsewhere(e):
                raise StoreError(f"cannot lock {self.root}: {e.strerror or e}") from e
            raise StoreError(
                f"another fx-tick-fetch is using {self.root}: wait for it, or use --dir"
            ) from None
        try:
            # the index was read when the Store was built, perhaps while the run that held the
            # lock was still writing: what that run recorded must not be fetched (and paid
            # for) again
            self._reload()
            # an index that cannot be appended to is found out now, before a request is paid
            # for whose answer could not be recorded (a new one is made in this folder, where
            # the lock file has just been)
            if self.index_file.exists():
                try:
                    with self.index_file.open("ab"):
                        pass
                except OSError as e:
                    why = e.strerror or e
                    raise StoreError(f"cannot write {self.index_file}: {why}") from e
            yield
        finally:
            with contextlib.suppress(OSError):
                _unlock_file(fd)
            os.close(fd)

    # ---- reading ---------------------------------------------------------------------

    def path(self, key: str) -> Path:
        return self.root / check_key(key)

    def state(self, key: str) -> str | None:
        """'have', 'absent' (the bucket had no such file when it was asked), 'damaged' (the
        index says we have it but the file is missing or its size is wrong) or None (never
        decided)."""
        with self._mutex:
            got = self.index.get(key)
        if got is None:
            return None
        if got[0] < 0:
            return "absent"
        try:
            return "have" if self.path(key).stat().st_size == got[0] else "damaged"
        except OSError:
            return "damaged"

    def read(self, key: str) -> bytes | None:
        if self.state(key) != "have":
            return None
        try:
            return self.path(key).read_bytes()
        except OSError as e:
            raise StoreError(f"cannot read {self.path(key)}: {e.strerror or e}") from e

    def held(self) -> list[str]:
        """Keys the index says are held, sorted."""
        with self._mutex:
            return sorted(k for k, (s, _, _) in self.index.items() if s >= 0)

    def absent(self) -> list[str]:
        with self._mutex:
            return sorted(k for k, (s, _, _) in self.index.items() if s < 0)

    def request_totals(self) -> tuple[int, int, int, int]:
        """(GET, LIST, ERROR requests, bytes downloaded) from requests.log."""
        gets = lists = errors = moved = 0
        if self.log_file.exists():
            for line in self.log_file.read_text(errors="replace").splitlines():
                p = line.split()
                if len(p) != 4 or not (p[3].isascii() and p[3].isdecimal()) or len(p[3]) > 18:
                    continue
                gets += p[1] == "GET"
                lists += p[1] == "LIST"
                errors += p[1] == "ERROR"
                moved += int(p[3]) if p[1] == "GET" else 0

        return gets, lists, errors, moved

    # ---- writing ---------------------------------------------------------------------

    def log(self, op: str, key: str, nbytes: int = 0) -> None:
        """Record a request. ``op`` is GET, LIST, or ERROR (a request that failed; AWS may
        still bill it)."""
        with self._mutex, self.log_file.open("a+b") as raw:
            # a run killed mid-write can leave a line without its newline: never glue onto it
            if raw.tell() or self.log_file.stat().st_size:
                raw.seek(-1, os.SEEK_END)
                if raw.read(1) != b"\n":
                    raw.write(b"\n")
            raw.write(f"{_stamp()} {op} {key} {nbytes}\n".encode())

    def _append_index(self, row: list[str | int]) -> None:
        new = not self.index_file.exists() or self.index_file.stat().st_size == 0
        with self.index_file.open("a+b") as raw:
            # a run killed mid-write can leave a line without its newline: never glue onto it
            if not new:
                raw.seek(-1, os.SEEK_END)
                if raw.read(1) not in (b"\n", b"\r"):
                    raw.write(b"\r\n")
            text = _TextAppender(raw)
            w = csv.writer(text)
            if new:
                w.writerow(["key", "size", "etag", "fetched"])
            w.writerow(row)
            raw.flush()
            os.fsync(raw.fileno())

    def _record(self, key: str, size: int, etag: str) -> None:
        stamp = _stamp()
        with self._mutex:
            self._append_index([key, size, etag, stamp])
            self.index[key] = (size, etag, stamp)

    def store(self, key: str, data: bytes, etag: str) -> None:
        """Write atomically and read-only: a half-written file is never one we 'have'."""
        self._write(self.path(key), data)
        self._record(key, len(data), etag)

    def keep(self, key: str) -> Path:
        """Copy a held file to ``.replaced/`` before it is fetched again, and return where the
        copy is. It is named by its content, so the same version is kept once."""
        try:
            data = self.path(key).read_bytes()
        except OSError as e:
            raise StoreError(f"cannot read {self.path(key)}: {e.strerror or e}") from e
        digest = hashlib.md5(data, usedforsecurity=False).hexdigest()[:12]
        copy = self.root / REPLACED / f"{check_key(key)}.{digest}"
        self._write(copy, data)

        return copy

    def _write(self, target: Path, data: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".part")
        # a read-only leftover of a failed run: Windows refuses to delete it until it is writable
        _make_writable(tmp)
        tmp.unlink(missing_ok=True)
        try:
            with tmp.open("wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            # read-only is a guard, not a condition: a file system that refuses chmod (FAT,
            # some network shares) must not cost the download that has just been paid for
            with contextlib.suppress(OSError):
                os.chmod(tmp, 0o444)
            if target.exists():  # a damaged file being replaced; Windows cannot replace read-only
                _make_writable(target)
            os.replace(tmp, target)
        except BaseException:
            # a full disk, an interrupt: leave no half-written .part behind
            _make_writable(tmp)
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            raise

    def store_absent(self, key: str) -> None:
        self._record(check_key(key), -1, "")


class _TextAppender:
    """Lets csv.writer write text into a binary file."""

    def __init__(self, raw: IO[bytes]):
        self.raw = raw

    def write(self, s: str) -> int:
        self.raw.write(s.encode())

        return len(s)
