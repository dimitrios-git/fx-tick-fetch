"""BotoRemote against botocore's Stubber: no network, no credentials, no real bucket."""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import socket
import ssl
import threading
import time
import types
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, NoReturn

import boto3
import pytest
from botocore.awsrequest import AWSResponse
from botocore.configloader import raw_config_parse
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConfigNotFound,
    ConfigParseError,
    ConnectionClosedError,
    ConnectTimeoutError,
    CredentialRetrievalError,
    EndpointConnectionError,
    HTTPClientError,
    InvalidConfigError,
    NoCredentialsError,
    PartialCredentialsError,
    ProfileNotFound,
    ReadTimeoutError,
    SSOTokenLoadError,
    TokenRetrievalError,
    UnauthorizedSSOTokenError,
)
from botocore.httpsession import URLLib3Session
from botocore.parsers import ResponseParserError
from botocore.response import StreamingBody
from botocore.stub import Stubber
from urllib3.exceptions import ProtocolError as Urllib3ProtocolError
from urllib3.exceptions import SSLError as Urllib3SSLError

from fx_tick_fetch.errors import (
    CredentialsError,
    FetchError,
    NetworkError,
    NotFoundError,
    RemoteError,
    TooLong,
)
from fx_tick_fetch.remote import (
    BUCKET,
    REGION,
    ROOT,
    BotoRemote,
    check_prefix,
    open_remote,
    without_credentials,
)
from fx_tick_fetch.store import Store

KEY = "EURUSD/2020/00/06_ticks.bi5"
PREFIX = "EURUSD/2020/00/"
Logged = list[tuple[str, str, int]]


class Harness:
    """A BotoRemote over a stubbed client, with the log it was given."""

    def __init__(self) -> None:
        self.client: Any = boto3.client(
            "s3", region_name="eu-west-1", aws_access_key_id="x", aws_secret_access_key="x"
        )
        self.stubber: Any = Stubber(self.client)
        self.log: Logged = []
        self.remote = BotoRemote(lambda op, key, n: self.log.append((op, key, n)), self.client)

    def done(self) -> None:
        self.stubber.assert_no_pending_responses()


@pytest.fixture
def h() -> Harness:
    return Harness()


def _listing(*keys: tuple[str, int, str], truncated_with: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "Contents": [{"Key": k, "Size": size, "ETag": etag} for k, size, etag in keys],
        "IsTruncated": truncated_with is not None,
    }
    if truncated_with is not None:
        out["NextContinuationToken"] = truncated_with

    return out


def _params(prefix: str, **extra: Any) -> dict[str, Any]:
    return {
        "Bucket": BUCKET,
        "Prefix": prefix,
        "MaxKeys": 1000,
        "RequestPayer": "requester",
        **extra,
    }


def _body(data: bytes) -> dict[str, Any]:
    return {"Body": StreamingBody(io.BytesIO(data), len(data)), "ContentLength": len(data)}


def _get_params(key: str = KEY) -> dict[str, Any]:
    return {"Bucket": BUCKET, "Key": key, "RequestPayer": "requester"}


# ---- construction --------------------------------------------------------------------------


def test_default_client_is_eu_west_1_with_timeouts_and_retries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    logged: Logged = []

    remote = open_remote(lambda op, key, n: logged.append((op, key, n)))

    assert isinstance(remote, BotoRemote)
    assert remote.s3.meta.region_name == REGION == "eu-west-1"
    assert remote.s3.meta.config.connect_timeout == 10
    assert remote.s3.meta.config.read_timeout == 60
    assert remote.s3.meta.config.retries["mode"] == "standard"
    # botocore counts retries: 5 of them is 6 attempts in all
    assert remote.s3.meta.config.retries["total_max_attempts"] == 6
    assert remote.s3.meta.config.max_pool_connections == 16
    remote._log("GET", "k", 1)
    assert logged == [("GET", "k", 1)]


def test_no_log_callback_is_fine(h: Harness) -> None:
    quiet = BotoRemote(client=h.client)
    h.stubber.add_response("list_objects_v2", _listing(), _params(PREFIX))

    with h.stubber:
        assert quiet.list_prefix(PREFIX) == {}


# ---- list_prefix ---------------------------------------------------------------------------


def test_list_prefix_returns_size_and_etag_without_quotes(h: Harness) -> None:
    h.stubber.add_response(
        "list_objects_v2",
        _listing((KEY, 10, '"abc123"'), (PREFIX + "07_ticks.bi5", 0, "def456")),
        _params(PREFIX),
    )

    with h.stubber:
        got = h.remote.list_prefix(PREFIX)

    assert got == {KEY: (10, "abc123"), PREFIX + "07_ticks.bi5": (0, "def456")}
    assert h.log == [("LIST", PREFIX, 0)]
    h.done()


def test_list_prefix_of_nothing_is_empty(h: Harness) -> None:
    h.stubber.add_response("list_objects_v2", {"IsTruncated": False}, _params(PREFIX))

    with h.stubber:
        assert h.remote.list_prefix(PREFIX) == {}

    assert h.log == [("LIST", PREFIX, 0)]


def test_list_prefix_follows_continuation_tokens(h: Harness) -> None:
    k1, k2, k3 = (f"{PREFIX}0{i}_ticks.bi5" for i in (6, 7, 8))
    h.stubber.add_response(
        "list_objects_v2", _listing((k1, 1, '"a"'), truncated_with="t1"), _params(PREFIX)
    )
    h.stubber.add_response(
        "list_objects_v2",
        _listing((k2, 2, '"b"'), truncated_with="t2"),
        _params(PREFIX, ContinuationToken="t1"),
    )
    h.stubber.add_response(
        "list_objects_v2",
        _listing((k3, 3, '"c"')),
        _params(PREFIX, ContinuationToken="t2"),
    )

    with h.stubber:
        got = h.remote.list_prefix(PREFIX)

    assert got == {k1: (1, "a"), k2: (2, "b"), k3: (3, "c")}
    assert h.log == [("LIST", PREFIX, 0)] * 3  # every page is a request, so every page is logged
    h.done()


def test_list_prefix_of_the_root_sends_an_empty_prefix(h: Harness) -> None:
    h.stubber.add_response("list_objects_v2", _listing(("metadata/x.bi5", 4, '"e"')), _params(""))

    with h.stubber:
        assert h.remote.list_prefix("") == {"metadata/x.bi5": (4, "e")}


def test_every_call_is_requester_pays(h: Harness) -> None:
    h.stubber.add_response("list_objects_v2", {"CommonPrefixes": []}, _ping_params())
    h.stubber.add_response("list_objects_v2", _listing(), _params(PREFIX))
    h.stubber.add_response(
        "list_objects_v2", {"CommonPrefixes": []}, _params("EURUSD/", Delimiter="/")
    )
    h.stubber.add_response("get_object", _body(b"abc"), _get_params())
    seen: list[str] = []
    h.client.meta.events.register(
        "provide-client-params.s3.*", lambda params, **_: seen.append(params["RequestPayer"])
    )

    with h.stubber:
        h.remote.ping()
        h.remote.list_prefix(PREFIX)
        h.remote.list_dirs("EURUSD/")
        h.remote.get(KEY)

    assert seen == ["requester"] * 4
    h.done()


# ---- list_dirs -----------------------------------------------------------------------------


def test_list_dirs_strips_the_prefix_and_the_slash(h: Harness) -> None:
    h.stubber.add_response(
        "list_objects_v2",
        {"CommonPrefixes": [{"Prefix": "EURUSD/2019/"}, {"Prefix": "EURUSD/2020/"}]},
        _params("EURUSD/", Delimiter="/"),
    )

    with h.stubber:
        assert h.remote.list_dirs("EURUSD/") == ["2019", "2020"]

    assert h.log == [("LIST", "EURUSD/", 0)]


def test_list_dirs_of_the_root(h: Harness) -> None:
    h.stubber.add_response(
        "list_objects_v2",
        {"CommonPrefixes": [{"Prefix": "AUDUSD/"}, {"Prefix": "metadata/"}]},
        _params("", Delimiter="/"),
    )

    with h.stubber:
        assert h.remote.list_dirs("") == ["AUDUSD", "metadata"]


def test_list_dirs_follows_continuation_tokens(h: Harness) -> None:
    h.stubber.add_response(
        "list_objects_v2",
        {
            "CommonPrefixes": [{"Prefix": "A/2019/"}],
            "IsTruncated": True,
            "NextContinuationToken": "t1",
        },
        _params("A/", Delimiter="/"),
    )
    h.stubber.add_response(
        "list_objects_v2",
        {"CommonPrefixes": [{"Prefix": "A/2020/"}]},
        _params("A/", Delimiter="/", ContinuationToken="t1"),
    )

    with h.stubber:
        assert h.remote.list_dirs("A/") == ["2019", "2020"]

    assert h.log == [("LIST", "A/", 0)] * 2
    h.done()


def test_list_dirs_with_none_is_empty(h: Harness) -> None:
    h.stubber.add_response("list_objects_v2", {}, _params("TYPO/", Delimiter="/"))

    with h.stubber:
        assert h.remote.list_dirs("TYPO/") == []


# ---- ping ----------------------------------------------------------------------------------


def _ping_params() -> dict[str, Any]:
    return {"Bucket": BUCKET, "Delimiter": "/", "MaxKeys": 1, "RequestPayer": "requester"}


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ({"CommonPrefixes": [{"Prefix": "AUDUSD/"}]}, True),
        ({"CommonPrefixes": []}, False),
        ({}, False),
    ],
)
def test_ping_says_whether_the_bucket_shows_a_folder(
    h: Harness, response: dict[str, Any], expected: bool
) -> None:
    h.stubber.add_response("list_objects_v2", response, _ping_params())

    with h.stubber:
        assert h.remote.ping() is expected

    assert h.log == [("LIST", "(ping)", 0)]
    h.done()


# ---- get -----------------------------------------------------------------------------------


def test_get_without_a_limit_reads_everything(h: Harness) -> None:
    h.stubber.add_response("get_object", _body(b"x" * 5000), _get_params())

    with h.stubber:
        assert h.remote.get(KEY) == b"x" * 5000

    assert h.log == [("GET", KEY, 5000)]
    h.done()


@pytest.mark.parametrize("limit", [5, 6, 1000])
def test_get_within_the_limit_returns_the_bytes(h: Harness, limit: int) -> None:
    h.stubber.add_response("get_object", _body(b"abcde"), _get_params())

    with h.stubber:
        assert h.remote.get(KEY, max_bytes=limit) == b"abcde"

    assert h.log == [("GET", KEY, 5)]


def test_get_of_an_empty_object(h: Harness) -> None:
    h.stubber.add_response("get_object", _body(b""), _get_params())

    with h.stubber:
        assert h.remote.get(KEY, max_bytes=0) == b""

    assert h.log == [("GET", KEY, 0)]


def test_get_with_more_bytes_than_the_limit_is_refused_but_logged(h: Harness) -> None:
    h.stubber.add_response("get_object", _body(b"abcdefghij"), _get_params())

    with h.stubber, pytest.raises(TooLong, match="more than the 4 bytes expected") as raised:
        h.remote.get(KEY, max_bytes=4)

    assert isinstance(raised.value, RemoteError)
    assert raised.value.exit_code == 4
    assert KEY in str(raised.value)
    # it read one byte past the limit, and that request was billed: so it is on the log
    assert h.log == [("GET", KEY, 5)]


class _Raw(io.BytesIO):
    """The stream under a body: it remembers that it was closed, and can still be asked how
    far it was read."""

    closed_by_the_tool = False

    def close(self) -> None:
        self.closed_by_the_tool = True


def test_get_reads_only_one_byte_past_the_limit_and_drops_the_rest(h: Harness) -> None:
    raw = _Raw(b"x" * 100)
    h.stubber.add_response("get_object", {"Body": StreamingBody(raw, 100)}, _get_params())

    with h.stubber, pytest.raises(RemoteError):
        h.remote.get(KEY, max_bytes=10)

    assert raw.tell() == 11  # the rest was never pulled
    assert raw.closed_by_the_tool  # and the connection is not kept with an answer half read


def test_get_closes_the_body_it_has_read(h: Harness) -> None:
    raw = _Raw(b"abc")
    h.stubber.add_response("get_object", {"Body": StreamingBody(raw, 3)}, _get_params())

    with h.stubber:
        assert h.remote.get(KEY) == b"abc"

    assert raw.closed_by_the_tool


class _Breaking(_Raw):
    def read(self, *args: Any) -> bytes:
        raise Urllib3SSLError("decryption failed or bad record mac")


class _Reset(_Raw):
    """What urllib3 raises for a connection that is reset, or closed early, under a body."""

    def read(self, *args: Any) -> bytes:
        if self.tell() < 2:
            return super().read(2)
        raise Urllib3ProtocolError("Connection broken", ConnectionResetError(104, "reset by peer"))


@pytest.mark.parametrize("limit", [None, 10], ids=["no-limit", "limit"])
def test_a_connection_that_breaks_under_a_file_is_a_network_error(
    h: Harness, limit: int | None
) -> None:
    """The usual way a download breaks. botocore wraps it in an error of its own, which was
    a plain "failed request" with botocore's text: nothing said "try again"."""
    raw = _Reset(b"abcdef")
    h.stubber.add_response("get_object", {"Body": StreamingBody(raw, 6)}, _get_params())

    with h.stubber, pytest.raises(NetworkError) as raised:
        h.remote.get(KEY, max_bytes=limit)

    assert str(raised.value) == (
        f"GET {KEY}: the connection broke while the file was read; try again"
    )
    assert raw.closed_by_the_tool
    assert h.log == [("ERROR", KEY, 0)]


@pytest.mark.parametrize("limit", [None, 96, 32], ids=["no-limit", "limit", "limit-reached"])
def test_a_file_that_stops_before_its_announced_length_is_not_data(
    h: Harness, limit: int | None
) -> None:
    """With a limit the body was read once, and one read of a body that ended early comes
    back short without an error: it was returned as the file, and logged as a good GET."""
    raw = _Raw(b"x" * 32)  # AWS announced 96 bytes; the connection closed after 32
    h.stubber.add_response("get_object", {"Body": StreamingBody(raw, 96)}, _get_params())

    with h.stubber, pytest.raises(NetworkError, match="broke while the file was read"):
        h.remote.get(KEY, max_bytes=limit)

    assert h.log == [("ERROR", KEY, 0)]


class _InPieces(_Raw):
    def read(self, size: int | None = -1) -> bytes:
        return super().read(min(7, size if size is not None and size >= 0 else 7))


@pytest.mark.parametrize("limit", [20, 21, 500])
def test_a_body_that_comes_in_pieces_is_read_to_its_end(h: Harness, limit: int) -> None:
    raw = _InPieces(b"0123456789" * 2)
    h.stubber.add_response("get_object", {"Body": StreamingBody(raw, 20)}, _get_params())

    with h.stubber:
        assert h.remote.get(KEY, max_bytes=limit) == b"0123456789" * 2

    assert h.log == [("GET", KEY, 20)]


def test_a_tls_failure_while_the_body_is_read_is_a_network_error(h: Harness) -> None:
    """botocore wraps a timeout and a broken connection in errors of its own, not this one:
    it reached the user as a traceback."""
    raw = _Breaking(b"abc")
    h.stubber.add_response("get_object", {"Body": StreamingBody(raw, 3)}, _get_params())

    with h.stubber, pytest.raises(NetworkError, match="the connection failed") as raised:
        h.remote.get(KEY)

    assert str(raised.value) == (
        f"GET {KEY}: the connection failed (SSLError: decryption failed or bad record mac); "
        f"try again"
    )
    assert raised.value.exit_code == 4
    assert raw.closed_by_the_tool
    assert h.log == [("ERROR", KEY, 0)]


@pytest.mark.parametrize("key", ["../x", "/abs", "a//b", "", "A/../B", "a b"])
def test_get_refuses_a_bad_key_before_any_request(h: Harness, key: str) -> None:
    with h.stubber, pytest.raises(FetchError, match="not a bucket key") as raised:
        h.remote.get(key)

    assert raised.value.exit_code == 2
    assert h.log == []
    h.done()


@pytest.mark.parametrize("prefix", ["..", "../x", "/abs", "A//B", "a b", "A/../B", "/"])
def test_listings_refuse_a_bad_prefix_before_any_request(h: Harness, prefix: str) -> None:
    with h.stubber:
        with pytest.raises(FetchError, match="not a bucket key"):
            h.remote.list_prefix(prefix)
        with pytest.raises(FetchError, match="not a bucket key"):
            h.remote.list_dirs(prefix)

    assert h.log == []
    h.done()


# ---- check_prefix --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "prefix",
    ["", "EURUSD", "EURUSD/", "EURUSD/2020/00/", KEY, "metadata/cachechange/2020/", "A-B_C.d/"],
)
def test_check_prefix_accepts_key_paths_and_the_root(prefix: str) -> None:
    assert check_prefix(prefix) == prefix


@pytest.mark.parametrize(
    "prefix", ["..", "../", "A/../B", "/abs", "/", "a b", "A//B", "a\\b", "A/..", "A?"]
)
def test_check_prefix_refuses_the_rest(prefix: str) -> None:
    with pytest.raises(FetchError, match="not a bucket key"):
        check_prefix(prefix)


# ---- error translation: ClientError --------------------------------------------------------

Operation = Callable[[BotoRemote], object]

# (api method the stub answers, the call that makes it, what the log must show)
OPERATIONS: dict[str, tuple[str, Operation, tuple[str, str, int]]] = {
    "ping": ("list_objects_v2", lambda r: r.ping(), ("ERROR", "(ping)", 0)),
    "list_prefix": (
        "list_objects_v2",
        lambda r: r.list_prefix(PREFIX),
        ("ERROR", PREFIX, 0),
    ),
    "list_dirs": ("list_objects_v2", lambda r: r.list_dirs("EURUSD/"), ("ERROR", "EURUSD/", 0)),
    "get": ("get_object", lambda r: r.get(KEY, max_bytes=10), ("ERROR", KEY, 0)),
}
ALL_OPS = pytest.mark.parametrize("op", list(OPERATIONS))


@ALL_OPS
@pytest.mark.parametrize("code", ["NoSuchKey", "404", "NotFound"])
def test_missing_key_codes_become_not_found(h: Harness, op: str, code: str) -> None:
    method, call, error_line = OPERATIONS[op]
    h.stubber.add_client_error(method, service_error_code=code, service_message="gone")

    with h.stubber, pytest.raises(NotFoundError, match="the bucket has no ") as raised:
        call(h.remote)

    assert type(raised.value) is NotFoundError
    assert raised.value.exit_code == 4
    assert h.log == [error_line]
    assert error_line[1] in str(raised.value)


@pytest.mark.parametrize(
    "code",
    [
        "AccessDenied",
        "InvalidAccessKeyId",
        "SignatureDoesNotMatch",
        "ExpiredToken",
        "InvalidToken",
        "AuthorizationHeaderMalformed",
        "UnrecognizedClientException",
    ],
)
def test_credential_codes_become_credentials_errors(h: Harness, code: str) -> None:
    h.stubber.add_client_error(
        "get_object", service_error_code=code, service_message="not for you", http_status_code=403
    )

    with h.stubber, pytest.raises(CredentialsError) as raised:
        h.remote.get(KEY)

    assert type(raised.value) is CredentialsError
    assert raised.value.exit_code == 4
    more = ""
    if code == "AccessDenied":
        more = (
            ". The identity needs s3:ListBucket on the bucket cfg-public-proper-wallaby and "
            "s3:GetObject on its files"
        )
    elif code in ("InvalidAccessKeyId", "SignatureDoesNotMatch"):
        more = (
            ". Check the access key ID and the secret access key where they are set: "
            "in a credentials or config file, quotes around a value count as part of it"
        )
    assert f"AWS refused the request ({code}) for GET {KEY}: not for you{more}" == str(raised.value)
    assert h.log == [("ERROR", KEY, 0)]


@pytest.mark.parametrize(
    ("code", "said"),
    [
        (
            "InvalidAccessKeyId",
            "The AWS Access Key Id you provided does not exist in our records.",
        ),
        (
            "SignatureDoesNotMatch",
            "The request signature we calculated does not match the signature you provided. "
            "Check your key and signing method.",
        ),
    ],
)
def test_a_key_aws_does_not_know_points_at_where_it_is_set(
    h: Harness, code: str, said: str
) -> None:
    """A value typed in quotes in ~/.aws/credentials is sent with its quotes: AWS's own
    sentence does not say so, and ``ping`` is where a first run meets it."""
    h.stubber.add_client_error(
        "list_objects_v2", service_error_code=code, service_message=said, http_status_code=403
    )

    with h.stubber, pytest.raises(CredentialsError) as raised:
        h.remote.ping()

    assert raised.value.exit_code == 4
    assert str(raised.value) == (
        f"AWS refused the request ({code}) for LIST (ping): {said.rstrip('.')}. "
        "Check the access key ID and the secret access key where they are set: "
        "in a credentials or config file, quotes around a value count as part of it"
    )
    assert h.log == [("ERROR", "(ping)", 0)]


@pytest.mark.parametrize("quote", ['"', "'"])
def test_quotes_in_a_credentials_file_are_part_of_the_value(tmp_path: Path, quote: str) -> None:
    """What the hint above says of the AWS client's reader, held to: if a later botocore
    strips the quotes, the sentence is no longer true and this test says so."""
    path = tmp_path / "credentials"
    path.write_text(
        f"[default]\naws_access_key_id = {quote}made-up-id{quote}\n"
        f"aws_secret_access_key = {quote}made-up-secret{quote}\n",
        encoding="utf-8",
    )

    read = raw_config_parse(str(path))["default"]

    assert read["aws_access_key_id"] == f"{quote}made-up-id{quote}"
    assert read["aws_secret_access_key"] == f"{quote}made-up-secret{quote}"


@pytest.mark.parametrize(
    ("code", "shown"),
    [("SlowDown", "SlowDown"), ("InternalError", "InternalError"), ("", "HTTP status 503")],
)
def test_other_codes_become_remote_errors_with_the_code_in_the_message(
    h: Harness, code: str, shown: str
) -> None:
    h.stubber.add_client_error(
        "list_objects_v2",
        service_error_code=code,
        service_message="try later",
        http_status_code=503,
    )

    with h.stubber, pytest.raises(RemoteError) as raised:
        h.remote.list_prefix(PREFIX)

    assert type(raised.value) is RemoteError
    assert raised.value.exit_code == 4
    assert str(raised.value) == f"LIST {PREFIX}: AWS answered {shown}: try later"
    assert h.log == [("ERROR", PREFIX, 0)]


def test_a_failure_on_the_second_page_logs_one_list_then_the_error(h: Harness) -> None:
    h.stubber.add_response(
        "list_objects_v2", _listing((KEY, 1, '"a"'), truncated_with="t1"), _params(PREFIX)
    )
    h.stubber.add_client_error(
        "list_objects_v2",
        service_error_code="SlowDown",
        expected_params=_params(PREFIX, ContinuationToken="t1"),
    )

    with h.stubber, pytest.raises(RemoteError, match="SlowDown"):
        h.remote.list_prefix(PREFIX)

    assert h.log == [("LIST", PREFIX, 0), ("ERROR", PREFIX, 0)]


def test_translated_errors_do_not_chain_the_boto_exception(h: Harness) -> None:
    h.stubber.add_client_error("get_object", service_error_code="AccessDenied")

    with h.stubber, pytest.raises(CredentialsError) as raised:
        h.remote.get(KEY)

    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__


# ---- error translation: exceptions that are not ClientError --------------------------------


class RaisingClient:
    """What a Stubber cannot do: raise an exception that is not a ClientError."""

    def __init__(self, exc: BaseException) -> None:
        self.exc = exc
        self.calls = 0

    def list_objects_v2(self, **kwargs: Any) -> NoReturn:
        self.calls += 1
        raise self.exc

    def get_object(self, **kwargs: Any) -> NoReturn:
        self.calls += 1
        raise self.exc


def _raising(exc: Exception) -> tuple[BotoRemote, Logged]:
    log: Logged = []

    return BotoRemote(lambda op, key, n: log.append((op, key, n)), RaisingClient(exc)), log


@ALL_OPS
@pytest.mark.parametrize(
    "exc",
    [
        NoCredentialsError(),
        PartialCredentialsError(provider="env", cred_var="AWS_SECRET_ACCESS_KEY"),
    ],
    ids=["none", "partial"],
)
def test_missing_credentials_become_a_credentials_error(op: str, exc: Exception) -> None:
    remote, log = _raising(exc)
    _, call, _ = OPERATIONS[op]

    with pytest.raises(CredentialsError, match="no usable AWS credentials") as raised:
        call(remote)

    assert type(raised.value) is CredentialsError
    assert raised.value.exit_code == 4
    assert "requester-pays" in str(raised.value)
    assert log == []  # nothing was sent, so there is no request to log


@ALL_OPS
@pytest.mark.parametrize(
    "exc",
    [
        SSOTokenLoadError(error_msg="Token for my-sso does not exist"),
        UnauthorizedSSOTokenError(),
        TokenRetrievalError(provider="sso", error_msg="Token has expired and refresh failed"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_credentials_that_cannot_be_loaded_are_no_request(op: str, exc: Exception) -> None:
    """A single sign-on session that is not logged in fails before anything is sent: it is
    not a failed request, and the message says what to do."""
    remote, log = _raising(exc)
    _, call, _ = OPERATIONS[op]

    with pytest.raises(CredentialsError, match="the AWS credentials could not be loaded") as raised:
        call(remote)

    assert type(raised.value) is CredentialsError
    # said once: by the AWS client where its own text does, by this tool where it does not
    assert str(raised.value).count("aws sso login") == 1
    assert ".." not in str(raised.value)
    assert log == []


def test_the_sign_on_hint_follows_a_finished_sentence() -> None:
    remote, _ = _raising(SSOTokenLoadError(error_msg="Token for my-sso does not exist"))

    with pytest.raises(CredentialsError) as raised:
        remote.ping()

    assert str(raised.value) == (
        "the AWS credentials could not be loaded: Error loading SSO Token: Token for my-sso "
        "does not exist. If the profile signs in through IAM Identity Center, run "
        "`aws sso login` for it first"
    )


@ALL_OPS
def test_a_credential_process_that_failed_is_not_told_to_sign_on(op: str) -> None:
    exc = CredentialRetrievalError(provider="custom-process", error_msg="exit status 1")
    remote, log = _raising(exc)
    _, call, _ = OPERATIONS[op]

    with pytest.raises(CredentialsError, match="the AWS credentials could not be loaded") as raised:
        call(remote)

    assert type(raised.value) is CredentialsError
    assert "custom-process: exit status 1" in str(raised.value)
    assert "sso" not in str(raised.value).lower()
    assert log == []


@ALL_OPS
@pytest.mark.parametrize(
    "exc",
    [
        EndpointConnectionError(endpoint_url="https://s3.example"),
        ConnectTimeoutError(endpoint_url="https://s3.example"),
        ReadTimeoutError(endpoint_url="https://s3.example"),
        ConnectionClosedError(endpoint_url="https://s3.example"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_connection_trouble_becomes_a_network_error(op: str, exc: Exception) -> None:
    remote, log = _raising(exc)
    _, call, error_line = OPERATIONS[op]

    with pytest.raises(NetworkError, match="no answer from AWS") as raised:
        call(remote)

    assert type(raised.value) is NetworkError
    assert raised.value.exit_code == 4
    assert type(exc).__name__ in str(raised.value)
    assert error_line[1] in str(raised.value)
    assert log == [error_line]


@ALL_OPS
def test_any_other_botocore_error_becomes_a_remote_error(op: str) -> None:
    remote, log = _raising(BotoCoreError())
    _, call, error_line = OPERATIONS[op]

    with pytest.raises(RemoteError, match="unspecified error") as raised:
        call(remote)

    assert type(raised.value) is RemoteError
    assert raised.value.exit_code == 4
    assert log == [error_line]


def test_an_unrelated_exception_passes_through_untranslated_but_logged() -> None:
    remote, log = _raising(ValueError("a bug of ours"))

    with pytest.raises(ValueError, match="a bug of ours"):
        remote.get(KEY)

    assert log == [("ERROR", KEY, 0)]


@ALL_OPS
@pytest.mark.parametrize(
    "exc",
    [
        Urllib3SSLError("bad record mac"),
        ssl.SSLError(1, "bad record mac"),
        ConnectionResetError(errno.ECONNRESET, "reset by peer"),
        TimeoutError("timed out"),
        socket.gaierror(-2, "Name or service not known"),
    ],
    ids=["urllib3-ssl", "ssl", "reset", "timeout", "name-lookup"],
)
def test_a_transport_error_botocore_does_not_wrap_is_a_network_error(
    op: str, exc: Exception
) -> None:
    remote, log = _raising(exc)
    _, call, logged = OPERATIONS[op]

    with pytest.raises(NetworkError, match=r"the connection failed \(.*\); try again") as raised:
        call(remote)

    assert type(raised.value) is NetworkError
    assert type(exc).__name__ in str(raised.value)
    assert log == [logged]


def test_another_system_error_inside_the_client_is_a_failed_request_not_the_stores() -> None:
    """It used to pass through, and the top level then called it a failure of the store."""
    remote, log = _raising(FileNotFoundError(errno.ENOENT, "No such file", "/var/run/token"))

    with pytest.raises(RemoteError, match="the request failed") as raised:
        remote.ping()

    assert type(raised.value) is RemoteError
    assert raised.value.exit_code == 4
    assert "FileNotFoundError" in str(raised.value)
    assert "/var/run/token" in str(raised.value)
    assert "connection" not in str(raised.value)
    assert log == [("ERROR", "(ping)", 0)]


def _raised_inside(*modules: str) -> Callable[[Exception], RaisingClient]:
    """A client whose calls fail with a traceback that runs through functions of the named
    modules, the last one raising: what an error from deep inside the AWS client looks like."""

    def client(exc: Exception) -> RaisingClient:
        *outer, last = modules
        call = types.FunctionType(_raises.__code__, {"__name__": last, "exc": exc})
        for module in reversed(outer):
            call = types.FunctionType(_calls_inner.__code__, {"__name__": module, "inner": call})
        made = RaisingClient(exc)
        made.list_objects_v2 = made.get_object = call  # type: ignore[method-assign]

        return made

    return client


def _raises(*args: Any, **kwargs: Any) -> NoReturn:
    raise exc  # type: ignore[name-defined]  # noqa: F821


def _calls_inner(*args: Any, **kwargs: Any) -> NoReturn:
    inner(*args, **kwargs)  # type: ignore[name-defined]  # noqa: F821
    raise AssertionError


def _remote_over(client: Any) -> tuple[BotoRemote, Logged]:
    log: Logged = []

    return BotoRemote(lambda op, key, n: log.append((op, key, n)), client), log


def test_an_error_of_no_known_kind_from_inside_the_aws_client_is_a_failed_request() -> None:
    """A bare KeyError out of the AWS client reached the user as a traceback with exit code
    1, the code of `verify` and `gaps` for "found something"."""
    client = _raised_inside("botocore.client", "botocore.utils")(KeyError("3ece1471"))
    remote, log = _remote_over(client)

    with pytest.raises(RemoteError) as raised:
        remote.list_prefix(PREFIX)

    assert str(raised.value) == f"LIST {PREFIX}: the AWS client failed (KeyError: '3ece1471')"
    assert raised.value.exit_code == 4
    assert log == [("ERROR", PREFIX, 0)]


@pytest.mark.parametrize(
    "exc",
    [
        KeyError("3ece1471"),
        FileNotFoundError(errno.ENOENT, "No such file or directory", "/var/run/token"),
        ConnectionResetError(errno.ECONNRESET, "reset by peer"),
        BotoCoreError(),
    ],
    ids=lambda e: type(e).__name__,
)
def test_whatever_fails_while_the_request_is_signed_is_a_credentials_error(
    exc: Exception,
) -> None:
    """The AWS client loads and renews credentials when it signs a request. What fails there
    (a token file it cannot read, a role's service that does not answer) fails before
    anything is asked of the bucket: no failed request for the log."""
    client = _raised_inside("botocore.client", "botocore.signers", "botocore.credentials")(exc)
    remote, log = _remote_over(client)

    with pytest.raises(CredentialsError, match="the AWS credentials could not be loaded") as raised:
        remote.get(KEY)

    assert type(exc).__name__ in str(raised.value)
    assert "GET" not in str(raised.value)
    assert log == []


def _no_aws_setup(monkeypatch: pytest.MonkeyPatch, home: Path, config: str = "") -> None:
    """The real AWS client, with nothing of this machine's: a home, a config file and an
    environment of the test's own. Nothing these tests do reaches a network."""
    for name in [n for n in os.environ if n.startswith("AWS_")]:
        monkeypatch.delenv(name)
    (home / "config").write_text(config, encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(home / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(home / "none"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)


def test_a_missing_web_identity_token_file_is_a_credentials_error_with_the_real_boto(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _no_aws_setup(monkeypatch, tmp_path)
    monkeypatch.setenv("AWS_ROLE_ARN", "arn:aws:iam::123456789012:role/reader")
    monkeypatch.setenv("AWS_WEB_IDENTITY_TOKEN_FILE", str(tmp_path / "no-such-token"))
    log: Logged = []
    remote = BotoRemote(lambda op, key, n: log.append((op, key, n)))

    with pytest.raises(CredentialsError, match="the AWS credentials could not be loaded") as raised:
        remote.list_prefix(PREFIX)

    assert "no-such-token" in str(raised.value)
    assert raised.value.exit_code == 4
    assert log == []  # it used to be an ERROR line: a failed request to the bucket


def test_a_damaged_sign_on_token_file_is_a_credentials_error_with_the_real_boto(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """It was a traceback ending in a bare KeyError."""
    _no_aws_setup(
        monkeypatch,
        tmp_path,
        "[default]\nsso_session = my\nsso_account_id = 123456789012\nsso_role_name = Reader\n"
        "[sso-session my]\nsso_start_url = https://example.invalid/start\nsso_region = eu-west-1\n",
    )
    cache = tmp_path / ".aws" / "sso" / "cache"
    cache.mkdir(parents=True)
    name = hashlib.sha1(b"my", usedforsecurity=False).hexdigest()
    (cache / f"{name}.json").write_text("{not json", encoding="utf-8")
    log: Logged = []
    remote = BotoRemote(lambda op, key, n: log.append((op, key, n)))

    with pytest.raises(CredentialsError, match="the AWS credentials could not be loaded") as raised:
        remote.ping()

    assert raised.value.exit_code == 4
    assert log == []


# ---- whether a failed call asked the bucket anything: the AWS client is asked -------------


class _Answer:
    """The body of an answer from the stand-in for the AWS client's HTTP layer."""

    def __init__(self, body: bytes) -> None:
        self.body = body

    def stream(self, amt: int = 1024, decode_content: bool | None = None) -> Iterator[bytes]:
        yield self.body


_INTERNAL_ERROR = (
    b'<?xml version="1.0" encoding="UTF-8"?><Error><Code>InternalError</Code>'
    b"<Message>We encountered an internal error. Please try again.</Message></Error>"
)


def _offline(monkeypatch: pytest.MonkeyPatch, home: Path, config: str = "") -> list[str]:
    """The real AWS client with keys of the test's own and its HTTP layer replaced: every
    attempt it sends is noted and answered with an error. Nothing leaves the process."""
    _no_aws_setup(monkeypatch, home, config)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    monkeypatch.setattr(time, "sleep", lambda seconds: None)  # the client's wait before a retry
    sent: list[str] = []

    def send(self: Any, request: Any) -> AWSResponse:
        sent.append(request.url)
        headers = {"Content-Type": "application/xml", "Content-Length": str(len(_INTERNAL_ERROR))}

        return AWSResponse(request.url, 500, headers, _Answer(_INTERNAL_ERROR))

    monkeypatch.setattr(URLLib3Session, "send", send)

    return sent


def test_a_call_whose_retry_could_not_be_signed_was_still_a_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The first attempt reached the bucket and was answered with an error; before the retry
    could be signed, the credentials ran out. The call was judged by where its last error
    came from: "nothing was sent", no line in requests.log, for a request AWS counts."""
    sent = _offline(monkeypatch, tmp_path)
    log: Logged = []
    remote = BotoRemote(lambda op, key, n: log.append((op, key, n)))

    def expired_by_now(**kwargs: Any) -> None:
        if sent:
            raise CredentialRetrievalError(provider="custom-process", error_msg="token expired")

    remote.s3.meta.events.register("before-sign.s3", expired_by_now)

    with pytest.raises(CredentialsError, match="token expired"):
        remote.list_prefix(PREFIX)

    assert len(sent) == 1
    assert log == [("ERROR", PREFIX, 0)]


def test_a_call_that_could_not_be_signed_at_all_was_no_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sent = _offline(monkeypatch, tmp_path)
    log: Logged = []
    remote = BotoRemote(lambda op, key, n: log.append((op, key, n)))

    def expired(**kwargs: Any) -> None:
        raise CredentialRetrievalError(provider="custom-process", error_msg="token expired")

    remote.s3.meta.events.register("before-sign.s3", expired)

    with pytest.raises(CredentialsError, match="token expired"):
        remote.get(KEY)

    assert (sent, log) == ([], [])


def test_a_call_the_bucket_answered_with_an_error_every_time_is_one_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sent = _offline(monkeypatch, tmp_path)
    log: Logged = []
    remote = BotoRemote(lambda op, key, n: log.append((op, key, n)))

    with pytest.raises(RemoteError, match="InternalError"):
        remote.get(KEY)
    first = len(sent)
    with pytest.raises(RemoteError, match="InternalError"):
        remote.list_prefix(PREFIX)

    assert first > 1  # the client tried again, and each attempt left
    assert log == [("ERROR", KEY, 0), ("ERROR", PREFIX, 0)]


def test_a_setup_the_client_refuses_before_it_signs_is_no_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The client works out the address before it signs anything: a setup it refuses there
    was logged as a failed request to the bucket, one line for every call."""
    config = "[default]\nuse_fips_endpoint = true\ns3 =\n    use_accelerate_endpoint = true\n"
    sent = _offline(monkeypatch, tmp_path, config)
    log: Logged = []
    remote = BotoRemote(lambda op, key, n: log.append((op, key, n)))

    with pytest.raises(FetchError, match="Accelerate cannot be used with FIPS") as raised:
        remote.list_prefix(PREFIX)

    assert raised.value.exit_code == 4
    assert (sent, log) == ([], [])


def test_each_thread_counts_what_its_own_call_sent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Downloads run side by side on one client: what another thread's call sent says
    nothing about this one."""
    _offline(monkeypatch, tmp_path)
    remote = BotoRemote()
    remote._sending()
    seen: list[bool] = []

    thread = threading.Thread(target=lambda: seen.append(remote._was_sent(NoCredentialsError())))
    thread.start()
    thread.join()

    assert seen == [False]
    assert remote._was_sent(NoCredentialsError())


@pytest.mark.parametrize(
    ("printed", "said"),
    [
        (
            "",
            "custom-process (that is the profile's credential_process; it failed and printed "
            "nothing)",
        ),
        (
            "exit status 1",
            "custom-process: exit status 1 (that is the profile's credential_process)",
        ),
    ],
    ids=["nothing", "something"],
)
def test_a_credential_helper_that_failed_is_named_as_what_it_is(printed: str, said: str) -> None:
    """The AWS client calls it "custom-process" and ends with what the helper printed: with
    nothing printed the message read "from custom-process:. Check AWS_PROFILE"."""
    exc = CredentialRetrievalError(provider="custom-process", error_msg=printed)
    remote, log = _raising(exc)

    with pytest.raises(CredentialsError) as raised:
        remote.ping()

    assert str(raised.value) == (
        f"the AWS credentials could not be loaded: Error when retrieving credentials from {said}"
    )
    assert log == []


@ALL_OPS
@pytest.mark.parametrize(
    ("operation", "code", "message"),
    [
        (
            "AssumeRole",
            "AccessDenied",
            "User: arn:aws:iam::123456789012:user/alice is not authorized to perform: "
            "sts:AssumeRole on resource: arn:aws:iam::123456789012:role/reader",
        ),
        ("GetRoleCredentials", "ForbiddenException", "No access"),
    ],
    ids=["role", "sign-on-portal"],
)
def test_a_refusal_by_another_aws_service_is_not_the_buckets(
    op: str, operation: str, code: str, message: str
) -> None:
    """The AWS client asks for a role's credentials inside the first call to the bucket. A
    refusal there was reported as a refused LIST, with the hint about the bucket's
    permissions, and logged as a failed request to the bucket."""
    exc = ClientError({"Error": {"Code": code, "Message": message}}, operation)
    remote, log = _raising(exc)
    _, call, _ = OPERATIONS[op]

    with pytest.raises(CredentialsError) as raised:
        call(remote)

    assert str(raised.value) == (
        f"the AWS credentials could not be loaded: AWS answered {operation} with {code}: {message}"
    )
    assert "s3:" not in str(raised.value)
    assert log == []


def _later_credential_errors() -> list[Exception]:
    import botocore.exceptions as x

    made: list[Exception] = [
        x.RefreshWithMFAUnsupportedError(),
        x.MetadataRetrievalError(error_msg="no answer from the metadata service"),
    ]
    if expired := getattr(x, "LoginRefreshRequired", None):  # not in the lowest botocore
        made.append(expired())

    return made


@ALL_OPS
@pytest.mark.parametrize("exc", _later_credential_errors(), ids=lambda e: type(e).__name__)
def test_more_ways_credentials_fail_before_a_request_leaves(op: str, exc: Exception) -> None:
    remote, log = _raising(exc)
    _, call, _ = OPERATIONS[op]

    with pytest.raises(CredentialsError, match="the AWS credentials could not be loaded"):
        call(remote)

    assert log == []


def test_an_answer_that_is_not_one_of_s3s_is_a_remote_error() -> None:
    """A proxy's page in place of S3's answer: botocore's parser error is not one of its
    BotoCoreErrors, and reached the user as a traceback."""
    remote, log = _raising(ResponseParserError("Unable to parse response, invalid XML"))

    with pytest.raises(RemoteError, match="could not be read as one of AWS's") as raised:
        remote.list_prefix(PREFIX)

    assert type(raised.value) is RemoteError
    assert log == [("ERROR", PREFIX, 0)]


def test_the_no_credentials_message_points_to_the_aws_guide() -> None:
    remote, _ = _raising(NoCredentialsError())

    with pytest.raises(CredentialsError) as raised:
        remote.ping()

    assert "https://docs.aws.amazon.com/boto3/latest/guide/credentials.html" in str(raised.value)


# ---- no credential in a message ------------------------------------------------------------

#: invented: nobody's key, secret or token, and none of them quite in the shape AWS gives
#: it. The key ID has AWS's length and letters and not its beginning, the secret has a
#: hyphen that no secret of AWS's has: a key ID that begins as AWS's do, beside forty
#: characters of a secret, is what a secret scanner of a public repository takes for a
#: real pair
KEY_ID = "EXAMPLEKEYID23456789"
SECRET = "fakeSECRETfake0123456789-FAKEsecretFAKE+/"
TOKEN = "FAKEtokenFAKEtoken0123456789//FAKEtokenFAKEtoken+0123456789=="
CREDENTIALS = {
    "AWS_ACCESS_KEY_ID": KEY_ID,
    "AWS_SECRET_ACCESS_KEY": SECRET,
    "AWS_SESSION_TOKEN": TOKEN,
}
#: where a line ending can sit in a value the environment holds
BROKEN = {
    "cr": lambda value: f"{value}\r",
    "lf": lambda value: f"{value}\n",
    "crlf": lambda value: f"{value}\r\n",
    "middle": lambda value: f"{value[:9]}\n{value[9:]}",
}


def _pieces(value: str) -> set[str]:
    """Every form of a value that must be in no output: as set, without the white space
    around it, the pieces a line ending cuts it into, and each as Python quotes it."""
    forms = {value, value.strip(), *value.split()}

    return {f for f in forms | {repr(f)[1:-1] for f in forms} if f}


def assert_no_credential(text: str, environment: dict[str, str]) -> None:
    for name, value in environment.items():
        for piece in _pieces(value):
            assert piece not in text, f"{name} is in: {text!r}"
    assert "Signature=" not in text
    assert "AWS4-HMAC-SHA256" not in text


def _with_credentials(monkeypatch: pytest.MonkeyPatch, **changed: str) -> dict[str, str]:
    environment = {**CREDENTIALS, **changed}
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    return environment


def _no_connection(*args: Any, **kwargs: Any) -> NoReturn:
    raise AssertionError("a test opened a connection")


@pytest.mark.parametrize("where", sorted(BROKEN))
@pytest.mark.parametrize("name", ["AWS_SESSION_TOKEN", "AWS_ACCESS_KEY_ID"])
def test_a_line_ending_on_a_credential_is_said_without_the_credential(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, where: str
) -> None:
    """The real AWS client and Python's own HTTP client, which refuses the header before
    anything is sent. The client's text for it quotes the header whole: the session token,
    or the key ID and the request's signature. It was shown as it was."""
    _no_aws_setup(monkeypatch, tmp_path)
    environment = _with_credentials(monkeypatch, **{name: BROKEN[where](CREDENTIALS[name])})
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:9")
    monkeypatch.setattr("urllib3.util.connection.create_connection", _no_connection)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)  # the client's wait before a retry
    log: Logged = []
    remote = BotoRemote(lambda op, key, n: log.append((op, key, n)))

    with pytest.raises(CredentialsError, match="the request could not be sent") as raised:
        remote.list_prefix(PREFIX)

    said = str(raised.value)
    assert said.startswith(f"LIST {PREFIX}: the request could not be sent, because an AWS ")
    assert "AWS_ACCESS_KEY_ID and AWS_SESSION_TOKEN" in said
    assert raised.value.exit_code == 4
    assert_no_credential(said, environment)
    assert "Invalid header" not in said
    assert_no_credential(repr(log), environment)


def test_a_line_ending_on_the_secret_key_alone_is_no_refused_header(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The secret key signs and is in no header: the request goes out (here it is stopped at
    the connection), and nothing of the three values is in what the tool says."""
    _no_aws_setup(monkeypatch, tmp_path)
    environment = _with_credentials(monkeypatch, AWS_SECRET_ACCESS_KEY=f"{SECRET}\r")
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:9")
    monkeypatch.setattr("urllib3.util.connection.create_connection", _no_connection)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    remote = BotoRemote()

    with pytest.raises(RemoteError) as raised:
        remote.ping()

    assert "could not be sent" not in str(raised.value)
    assert "AssertionError" in str(raised.value)  # the stand-in for a connection, by its type
    assert "a test opened a connection" not in str(raised.value)
    assert_no_credential(str(raised.value), environment)


@ALL_OPS
def test_what_the_http_layer_of_the_client_says_is_never_shown(op: str) -> None:
    """Its text carries the error below it word for word, and that can quote a header."""
    header = f"AWS4-HMAC-SHA256 Credential={KEY_ID}/20261222/eu-west-1/s3/aws4_request"
    remote, log = _raising(HTTPClientError(error=RuntimeError(f"cannot send {header!r}")))
    _, call, error_line = OPERATIONS[op]

    with pytest.raises(RemoteError, match=r"the AWS client failed on the request") as raised:
        call(remote)

    assert type(raised.value) is RemoteError
    assert raised.value.exit_code == 4
    assert "(RuntimeError)" in str(raised.value)
    assert "left out" in str(raised.value)
    assert KEY_ID not in str(raised.value)
    assert "cannot send" not in str(raised.value)
    assert log == [error_line]


def test_an_http_layer_error_without_an_error_below_it_names_its_own_type() -> None:
    remote, _ = _raising(HTTPClientError(error="a text, not an exception"))

    with pytest.raises(RemoteError, match=r"\(HTTPClientError\)") as raised:
        remote.ping()

    assert "a text, not an exception" not in str(raised.value)


def test_a_refused_header_is_told_by_the_error_below_not_by_the_clients_text() -> None:
    """Only Python's own refusal of a header value is called a credential's fault: another
    ValueError below the HTTP layer, or the same words further on, is not."""
    for inner in (ValueError("Invalid URL"), RuntimeError("Invalid header value b'x'")):
        remote, _ = _raising(HTTPClientError(error=inner))

        with pytest.raises(RemoteError, match="the AWS client failed on the request") as raised:
            remote.ping()

        assert type(raised.value) is RemoteError

    remote, _ = _raising(HTTPClientError(error=ValueError("an Invalid header value b'x'")))
    with pytest.raises(RemoteError, match="the AWS client failed on the request") as raised:
        remote.ping()
    assert type(raised.value) is RemoteError


#: an error of the AWS client's that no branch names, with words of its own
_Telling: Any = type("_Telling", (BotoCoreError,), {"fmt": "the client says: {said}"})


def _telling_errors(said: str) -> dict[str, Exception]:
    """One error for each way the AWS client's own words reach a message of this tool's."""
    answer = {"Error": {"Code": "InvalidAccessKeyId", "Message": f"no such key: {said}"}}
    other = {"Error": {"Code": "SlowDown", "Message": f"slow down, {said}"}}

    return {
        "any-botocore-error": _Telling(said=said),
        "refused": ClientError(answer, "ListObjectsV2"),
        "another-answer": ClientError(other, "ListObjectsV2"),
        "transport": ConnectionResetError(errno.ECONNRESET, f"reset by {said}"),
        "system": FileNotFoundError(errno.ENOENT, "No such file", f"/run/{said}"),
        "unreadable-answer": ResponseParserError(f"Unable to parse response: {said}"),
        "login": CredentialRetrievalError(provider="custom-process", error_msg=said),
        "config": ConfigParseError(path=f"/somewhere/{said}/config"),
    }


@pytest.mark.parametrize("kind", sorted(_telling_errors("")))
@pytest.mark.parametrize("name", sorted(CREDENTIALS))
def test_a_credential_in_the_clients_own_words_is_taken_out(
    monkeypatch: pytest.MonkeyPatch, name: str, kind: str
) -> None:
    environment = _with_credentials(monkeypatch)
    remote, _ = _raising(_telling_errors(f"<{CREDENTIALS[name]}>")[kind])

    with pytest.raises(RemoteError) as raised:
        remote.list_prefix(PREFIX)

    assert f"<(the value of {name})>" in str(raised.value)
    assert_no_credential(str(raised.value), environment)
    assert raised.value.exit_code == 4


def test_a_message_without_a_credential_is_the_same_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_credentials(monkeypatch)
    remote, _ = _raising(_Telling(said="nothing of the kind"))

    with pytest.raises(RemoteError) as raised:
        remote.ping()

    assert str(raised.value) == "LIST (ping): the client says: nothing of the kind"


@pytest.mark.parametrize(
    ("value", "text", "expected"),
    [
        (f"  {TOKEN}\t\r\n", f"a {TOKEN} b", "a (the value of AWS_SESSION_TOKEN) b"),
        (f"{TOKEN}\r", f"b'{TOKEN}\\r'", "b'(the value of AWS_SESSION_TOKEN)'"),
        (
            f"{TOKEN[:9]}\n{TOKEN[9:]}",
            f"b'{TOKEN[:9]}\\n{TOKEN[9:]}' and {TOKEN[9:]}",
            "b'(the value of AWS_SESSION_TOKEN)' and (the value of AWS_SESSION_TOKEN)",
        ),
        (
            f" {TOKEN[:20]} {TOKEN[20:]}\n",
            f"<{TOKEN[:20]} {TOKEN[20:]}>",
            "<(the value of AWS_SESSION_TOKEN)>",
        ),
        ("12345678", "a 12345678 b", "a (the value of AWS_SESSION_TOKEN) b"),
        ("1234567", "a 1234567 b", "a 1234567 b"),  # too short for a credential of AWS's
        ("x", "the text of six", "the text of six"),
        ("", "nothing is set", "nothing is set"),
    ],
    ids=[
        "white-space",
        "as-python-quotes-it",
        "cut-in-two",
        "a-space-inside",
        "eight",
        "seven",
        "one",
        "empty",
    ],
)
def test_without_credentials(
    monkeypatch: pytest.MonkeyPatch, value: str, text: str, expected: str
) -> None:
    monkeypatch.setenv("AWS_SESSION_TOKEN", value)

    assert without_credentials(text) == expected


def test_the_longer_of_two_values_is_taken_out_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """A key ID that is the start of the token (nobody's, but possible) must not leave the
    rest of the token standing."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", TOKEN[:20])
    monkeypatch.setenv("AWS_SESSION_TOKEN", TOKEN)

    assert without_credentials(f"<{TOKEN}>") == "<(the value of AWS_SESSION_TOKEN)>"


def test_a_credential_in_an_error_while_the_client_is_built_is_taken_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = _with_credentials(monkeypatch)

    def refuse(*args: Any, **kwargs: Any) -> NoReturn:
        raise ValueError(f"Invalid endpoint: https://{KEY_ID}:{SECRET}@example.invalid")

    monkeypatch.setattr(boto3, "client", refuse)

    with pytest.raises(RemoteError, match="the AWS client cannot be set up") as raised:
        BotoRemote()

    assert_no_credential(str(raised.value), environment)
    assert "(the value of AWS_SECRET_ACCESS_KEY)" in str(raised.value)


# ---- the root listing in requests.log ------------------------------------------------------


def test_a_root_listing_is_logged_with_a_placeholder_key(h: Harness) -> None:
    h.stubber.add_response("list_objects_v2", {"CommonPrefixes": []}, _params("", Delimiter="/"))
    h.stubber.add_response("list_objects_v2", _listing(), _params(""))

    with h.stubber:
        h.remote.list_dirs("")
        h.remote.list_prefix("")

    assert ROOT == "(root)"
    assert h.log == [("LIST", "(root)", 0)] * 2  # the key field of a log line is never empty


@pytest.mark.parametrize("call", [lambda r: r.list_dirs(""), lambda r: r.list_prefix("")])
def test_a_failed_root_listing_is_logged_with_the_placeholder_key(
    call: Operation,
) -> None:
    remote, log = _raising(EndpointConnectionError(endpoint_url="https://s3.example"))

    with pytest.raises(NetworkError):
        call(remote)

    assert log == [("ERROR", "(root)", 0)]


def test_stats_counts_root_listings_and_their_failures(h: Harness, tmp_path: Path) -> None:
    store = Store(tmp_path / "store")
    remote = BotoRemote(store.log, h.client)
    h.stubber.add_response("list_objects_v2", {"CommonPrefixes": []}, _params("", Delimiter="/"))
    h.stubber.add_client_error("list_objects_v2", service_error_code="SlowDown")

    with h.stubber:
        remote.list_dirs("")
        with pytest.raises(RemoteError):
            remote.list_dirs("")

    assert store.request_totals() == (0, 1, 1, 0)
    for line in store.log_file.read_text().splitlines():
        assert len(line.split()) == 4  # the documented format: time, op, key, bytes


# ---- a bad AWS setup is a clean error, not a traceback -------------------------------------

BAD_SETUPS = [
    ProfileNotFound(profile="nonexistent"),
    ConfigNotFound(path="/nowhere/config"),
    ConfigParseError(path="/nowhere/config"),
    InvalidConfigError(error_msg="bad"),
]


@pytest.mark.parametrize(
    "exc",
    [*BAD_SETUPS, BotoCoreError(), FileNotFoundError(2, "No such file", "/nonexistent")],
    ids=lambda e: type(e).__name__,
)
def test_a_boto_error_while_building_the_client_is_a_credentials_error(
    monkeypatch: pytest.MonkeyPatch, exc: Exception
) -> None:
    def broken(*args: Any, **kwargs: Any) -> NoReturn:
        raise exc

    monkeypatch.setattr(boto3, "client", broken)

    with pytest.raises(CredentialsError, match="AWS_PROFILE") as raised:
        BotoRemote()

    assert raised.value.exit_code == 4


def test_a_value_error_while_building_the_client_is_a_remote_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*args: Any, **kwargs: Any) -> NoReturn:
        raise ValueError("Invalid endpoint: nope")

    monkeypatch.setattr(boto3, "client", broken)

    with pytest.raises(RemoteError, match="AWS_ENDPOINT_URL") as raised:
        BotoRemote()

    assert type(raised.value) is RemoteError
    assert raised.value.exit_code == 4


def test_a_credential_process_that_prints_no_json_is_not_about_the_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every ValueError while the client was built was called a bad AWS_ENDPOINT_URL."""

    def broken(*args: Any, **kwargs: Any) -> NoReturn:
        json.loads("hello")
        raise AssertionError

    monkeypatch.setattr(boto3, "client", broken)

    with pytest.raises(CredentialsError, match="credential_process") as raised:
        BotoRemote()

    assert "AWS_ENDPOINT_URL" not in str(raised.value)
    assert "AWS_PROFILE" in str(raised.value)


def test_another_value_error_while_building_the_client_names_no_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*args: Any, **kwargs: Any) -> NoReturn:
        raise ValueError("Unknown something.")

    monkeypatch.setattr(boto3, "client", broken)

    with pytest.raises(RemoteError) as raised:
        BotoRemote()

    assert str(raised.value) == "the AWS client cannot be set up: Unknown something"


@pytest.mark.parametrize(
    "said",
    [
        'The source_profile "gone" referenced in the profile "default" does not exist.',
        "vault is sealed\n",
    ],
    ids=["full-stop", "line-break"],
)
def test_the_setup_message_goes_on_after_one_full_stop(
    monkeypatch: pytest.MonkeyPatch, said: str
) -> None:
    def broken(*args: Any, **kwargs: Any) -> NoReturn:
        raise InvalidConfigError(error_msg=said)

    monkeypatch.setattr(boto3, "client", broken)

    with pytest.raises(CredentialsError) as raised:
        BotoRemote()

    assert f"{said.rstrip('.' + chr(10))}. Check AWS_PROFILE" in str(raised.value)


def test_a_missing_aws_profile_is_a_credentials_error_with_the_real_boto(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_PROFILE", "nonexistent")

    with pytest.raises(CredentialsError, match="nonexistent") as raised:
        open_remote()

    assert raised.value.exit_code == 4


@ALL_OPS
@pytest.mark.parametrize("exc", BAD_SETUPS, ids=lambda e: type(e).__name__)
def test_a_bad_aws_setup_found_on_the_first_call_is_a_credentials_error(
    op: str, exc: Exception
) -> None:
    remote, log = _raising(exc)
    _, call, _ = OPERATIONS[op]

    with pytest.raises(CredentialsError, match="AWS_PROFILE") as raised:
        call(remote)

    assert raised.value.exit_code == 4
    assert log == []  # nothing was sent, so there is no request to log


def test_an_unrelated_error_while_building_the_client_passes_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*args: Any, **kwargs: Any) -> NoReturn:
        raise RuntimeError("a bug of ours")

    monkeypatch.setattr(boto3, "client", broken)

    with pytest.raises(RuntimeError, match="a bug of ours"):
        BotoRemote()


# ---- a request log that cannot be written ------------------------------------------------


class _FullDiskLog:
    """A log function that fails as a full disk does, and counts how often it was asked."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, op: str, key: str, nbytes: int) -> None:
        self.calls += 1
        raise OSError(errno.ENOSPC, "No space left on device")


def test_a_log_that_cannot_be_written_does_not_lose_the_download(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    """AWS answered and the bytes are here (and billed): a failed log line must not drop them."""
    log = _FullDiskLog()
    remote = BotoRemote(log, h.client)
    h.stubber.add_response("get_object", _body(b"paid for"), _get_params())

    with h.stubber:
        assert remote.get(KEY) == b"paid for"

    assert log.calls == 1
    assert remote.unlogged == 1
    err = capsys.readouterr().err
    assert "cannot write the request log (No space left on device)" in err
    assert "not all recorded" in err


def test_the_warning_about_the_log_is_given_once(
    h: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    remote = BotoRemote(_FullDiskLog(), h.client)
    for _ in range(3):
        h.stubber.add_response(
            "list_objects_v2", {"CommonPrefixes": []}, _params("", Delimiter="/")
        )

    with h.stubber:
        for _ in range(3):
            remote.list_dirs("")

    assert remote.unlogged == 3
    assert capsys.readouterr().err.count("cannot write the request log") == 1


def test_a_log_that_cannot_be_written_does_not_hide_what_aws_answered(
    capsys: pytest.CaptureFixture[str],
) -> None:
    error = ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "GetObject")
    remote = BotoRemote(_FullDiskLog(), RaisingClient(error))

    with pytest.raises(CredentialsError, match="AccessDenied"):
        remote.get(KEY)

    assert remote.unlogged == 1
    assert "cannot write the request log" in capsys.readouterr().err


def test_a_log_that_works_counts_nothing_unlogged(h: Harness) -> None:
    h.stubber.add_response("list_objects_v2", {"CommonPrefixes": []}, _params("", Delimiter="/"))

    with h.stubber:
        h.remote.list_dirs("")

    assert h.remote.unlogged == 0


# ---- an answer to a listing that S3 never gives --------------------------------------------


class _Answering:
    """A client that answers each listing with the next of the pages it was given, as they
    are: what a server that is not S3 can send, and botocore's Stubber refuses to."""

    def __init__(self, *pages: dict[str, Any]) -> None:
        self.pages = list(pages)
        self.asked: list[dict[str, Any]] = []

    def list_objects_v2(self, **kwargs: Any) -> dict[str, Any]:
        self.asked.append(kwargs)

        return self.pages.pop(0)


def _entry(**changed: Any) -> dict[str, Any]:
    entry = {"Key": KEY, "Size": 10, "ETag": '"abc123"', **changed}

    return {k: v for k, v in entry.items() if v is not ...}


NOT_A_LISTING = "LIST EURUSD/2020/00/: the answer is not a listing as S3 gives it"


@pytest.mark.parametrize(
    ("page", "what"),
    [
        ({"Contents": [_entry(Size=...)]}, "an entry lacks its size"),
        ({"Contents": [_entry(Size=None)]}, "an entry lacks its size"),
        ({"Contents": [_entry(Size="10")]}, "an entry lacks its size"),
        ({"Contents": [_entry(Size=10.0)]}, "an entry lacks its size"),
        ({"Contents": [_entry(Size=True)]}, "an entry lacks its size"),
        ({"Contents": [_entry(Size=-1)]}, "an entry has a size below zero"),
        ({"Contents": [_entry(Size=-2_097_152)]}, "an entry has a size below zero"),
        ({"Contents": [_entry(ETag=...)]}, "an entry lacks its key or its ETag"),
        ({"Contents": [_entry(ETag=None)]}, "an entry lacks its key or its ETag"),
        ({"Contents": [_entry(Key=...)]}, "an entry lacks its key or its ETag"),
        (
            {"Contents": [_entry()], "IsTruncated": True},
            "it says there is more and does not say how to ask for it",
        ),
        (
            {"Contents": [_entry()], "IsTruncated": True, "NextContinuationToken": ""},
            "it says there is more and does not say how to ask for it",
        ),
        (
            {"Contents": [_entry()], "IsTruncated": True, "NextContinuationToken": 7},
            "it says there is more and does not say how to ask for it",
        ),
    ],
    ids=[
        "no-size",
        "size-none",
        "size-text",
        "size-float",
        "size-bool",
        "size-minus-one",
        "size-minus-two-mib",
        "no-etag",
        "etag-none",
        "no-key",
        "truncated-no-token",
        "truncated-empty-token",
        "truncated-token-not-text",
    ],
)
def test_a_listing_answer_that_s3_never_gives_is_a_remote_error(
    page: dict[str, Any], what: str
) -> None:
    """Another server at the address asked (AWS_ENDPOINT_URL), or something in between: the
    missing field was a KeyError, a traceback and exit code 1; the size below zero was
    subtracted from the plan's total and hid a file from the cap; the empty token asked for
    the first page again, for ever."""
    client = _Answering(page)
    remote, log = _remote_over(client)

    with pytest.raises(RemoteError) as raised:
        remote.list_prefix(PREFIX)

    assert str(raised.value) == f"{NOT_A_LISTING} ({what})"
    assert type(raised.value) is RemoteError
    assert raised.value.exit_code == 4
    assert log == [("LIST", PREFIX, 0)]  # the request was made, and answered
    assert len(client.asked) == 1


@pytest.mark.parametrize(
    ("page", "what"),
    [
        ({"CommonPrefixes": [{}]}, "a folder lacks its name"),
        ({"CommonPrefixes": [{"Prefix": None}]}, "a folder lacks its name"),
        (
            {"CommonPrefixes": [{"Prefix": "EURUSD/2020/"}], "IsTruncated": True},
            "it says there is more and does not say how to ask for it",
        ),
    ],
    ids=["no-name", "name-none", "truncated-no-token"],
)
def test_a_folder_listing_that_s3_never_gives_is_a_remote_error(
    page: dict[str, Any], what: str
) -> None:
    client = _Answering(page)
    remote, log = _remote_over(client)

    with pytest.raises(RemoteError) as raised:
        remote.list_dirs("EURUSD/")

    assert str(raised.value) == f"LIST EURUSD/: the answer is not a listing as S3 gives it ({what})"
    assert log == [("LIST", "EURUSD/", 0)]


def test_a_size_of_zero_and_a_large_one_are_sizes() -> None:
    big = 2**63
    other = PREFIX + "07_ticks.bi5"
    remote, _ = _remote_over(
        _Answering({"Contents": [_entry(Size=0), _entry(Key=other, Size=big)]})
    )

    assert remote.list_prefix(PREFIX) == {KEY: (0, "abc123"), other: (big, "abc123")}


# ---- an answer that cannot be read: the client's first sentence, not the answer ----------


def test_an_unreadable_answer_is_not_printed_with_the_message() -> None:
    """botocore's text goes on with the whole answer, as Python writes bytes: with the oldest
    boto3 the metadata allows, the page of a proxy came out behind the tool's sentence,
    however long."""
    page = "<html><head><title>Blocked</title></head><body>" + "x" * 12_000 + "</body></html>"
    said = (
        "Unable to parse response (mismatched tag: line 1, column 66), invalid XML received. "
        f"Further retries may succeed:\n{page.encode()!r}"
    )
    remote, log = _raising(ResponseParserError(said))

    with pytest.raises(RemoteError) as raised:
        remote.list_prefix(PREFIX)

    assert str(raised.value) == (
        f"LIST {PREFIX}: the answer could not be read as one of AWS's (Unable to parse response "
        "(mismatched tag: line 1, column 66), invalid XML received)"
    )
    assert log == [("ERROR", PREFIX, 0)]


def test_a_long_first_line_of_an_unreadable_answer_is_cut() -> None:
    remote, _ = _raising(ResponseParserError("y" * 201))

    with pytest.raises(RemoteError) as raised:
        remote.ping()

    assert str(raised.value) == (
        f"LIST (ping): the answer could not be read as one of AWS's ({'y' * 200}...)"
    )

    remote, _ = _raising(ResponseParserError("y" * 200))
    with pytest.raises(RemoteError) as raised:
        remote.ping()
    assert str(raised.value).endswith(f"({'y' * 200})")
