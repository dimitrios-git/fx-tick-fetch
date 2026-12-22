"""The errors this tool raises on purpose, and the exit code each one ends the program with."""

from __future__ import annotations

__all__ = [
    "CapExceeded",
    "CredentialsError",
    "DecodeError",
    "FetchError",
    "NetworkError",
    "NotFoundError",
    "RemoteError",
    "StoreError",
    "TooLong",
]


class FetchError(Exception):
    """Anything the tool expected could go wrong. The message is meant to be read by a person."""

    exit_code = 2


class CapExceeded(FetchError):
    """The files asked for are more than ``--max-mb``. Nothing was downloaded."""

    exit_code = 3


class RemoteError(FetchError):
    """The bucket, AWS or the network said no, or did not answer."""

    exit_code = 4


class CredentialsError(RemoteError):
    """AWS credentials are missing, wrong, expired, or not allowed to read the bucket."""


class NetworkError(RemoteError):
    """No connection, or a timeout."""


class NotFoundError(RemoteError):
    """The bucket has no such key."""


class TooLong(RemoteError):
    """A file had more bytes than the caller allowed for. What arrived was not kept."""


class DecodeError(FetchError):
    """A file does not look like what its name says. Nothing wrong is ever guessed at."""

    exit_code = 5


class StoreError(FetchError):
    """The local store cannot be used (locked by another run, unwritable, damaged)."""

    exit_code = 6
