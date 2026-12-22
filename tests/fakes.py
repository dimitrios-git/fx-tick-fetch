"""A fake bucket and builders for synthetic files. No network, no credentials, no real data."""

from __future__ import annotations

import hashlib
import lzma
import struct
from collections.abc import Iterable, Mapping
from pathlib import Path

from fx_tick_fetch.errors import NotFoundError, RemoteError, TooLong

CANDLE = struct.Struct(">IIIIIf")
TICK = struct.Struct(">IIIff")


def delete(path: Path) -> None:
    """Delete a held file behind the store's back. Held files are read-only, and Windows
    refuses to delete a read-only file ("Access is denied"): make it writable first."""
    path.chmod(0o644)
    path.unlink()


def candles_file(rows: Iterable[tuple[int, int, int, int, int, float]]) -> bytes:
    """rows: (seconds, open, close, low, high, volume), prices already as integers."""
    return lzma.compress(b"".join(CANDLE.pack(*r) for r in rows), format=lzma.FORMAT_ALONE)


def ticks_file(rows: Iterable[tuple[int, int, int, float, float]]) -> bytes:
    """rows: (ms, ask, bid, ask volume, bid volume), prices already as integers."""
    return lzma.compress(b"".join(TICK.pack(*r) for r in rows), format=lzma.FORMAT_ALONE)


def one_candle() -> bytes:
    """The smallest valid candle file: one record at second 0."""
    return candles_file([(0, 1000, 1010, 990, 1020, 1.0)])


def one_tick() -> bytes:
    return ticks_file([(8508, 160722, 160658, 0.5, 0.25)])


class FakeRemote:
    """What ``fx_tick_fetch.remote.Remote`` offers, over a dict. Counts what it was asked, like
    a bill. ``etags`` overrides the MD5 ETag of a key (use a value with '-' for multipart)."""

    def __init__(self, objects: Mapping[str, bytes], etags: Mapping[str, str] | None = None):
        self.objects = dict(objects)
        self.etags = dict(etags or {})
        self.lists = 0
        self.dir_lists = 0
        self.gets = 0
        self.requested: list[str] = []
        #: keys whose GET raises a RemoteError
        self.fail_on: set[str] = set()
        #: make every GET return its bytes with the last one changed
        self.lie_about_bytes = False
        #: make every GET return one byte more than the listing said
        self.too_long = False

    def etag(self, key: str) -> str:
        return (
            self.etags.get(key) or hashlib.md5(self.objects[key], usedforsecurity=False).hexdigest()
        )

    def ping(self) -> bool:
        return True

    def list_prefix(self, prefix: str) -> dict[str, tuple[int, str]]:
        self.lists += 1

        return {
            k: (len(v), self.etag(k))
            for k, v in sorted(self.objects.items())
            if k.startswith(prefix)
        }

    def list_dirs(self, prefix: str) -> list[str]:
        self.dir_lists += 1
        out = set()
        for k in self.objects:
            if k.startswith(prefix) and "/" in k[len(prefix) :]:
                out.add(k[len(prefix) :].split("/")[0])

        return sorted(out)

    def get(self, key: str, max_bytes: int | None = None) -> bytes:
        self.gets += 1
        self.requested.append(key)
        if key in self.fail_on:
            raise RemoteError(f"injected failure for {key}")
        if key not in self.objects:
            raise NotFoundError(f"the bucket has no {key}")  # as the real client says it
        data = self.objects[key]
        if self.lie_about_bytes:
            data = data[:-1] + bytes([data[-1] ^ 0xFF])
        if self.too_long:
            data += b"\x00"
        if max_bytes is not None and len(data) > max_bytes:  # as the real client says it
            raise TooLong(f"{key}: more than the {max_bytes:,} bytes expected; not kept")

        return data
