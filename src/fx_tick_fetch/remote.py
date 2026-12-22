"""The bucket, through boto3. Every call is a request the caller pays for.

The bucket is requester-pays: each request is signed with the CALLER's AWS credentials and
billed to the caller. Nothing here writes a credential anywhere.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, Protocol

from .errors import (
    CredentialsError,
    NetworkError,
    NotFoundError,
    RemoteError,
    TooLong,
)
from .layout import check_key

__all__ = ["BUCKET", "REGION", "BotoRemote", "Remote", "open_remote"]

BUCKET = "cfg-public-proper-wallaby"
REGION = "eu-west-1"
#: one connection per parallel download (fetch.MAX_JOBS is 16), so none is thrown away
POOL_SIZE = 16
#: what requests.log shows for the empty prefix (a listing of the bucket's root): the log's
#: key field is never empty, so every line has the four fields the format promises
ROOT = "(root)"

#: the most of the AWS client's own words about an answer it could not read that a message
#: carries: its text ends with the whole answer, whatever its length
SAID_AT_MOST = 200
#: a credential's value in the environment, by the variable that holds it. No text of the AWS
#: client's reaches a message with one of them in it
_CREDENTIAL_VARS = ("AWS_SESSION_TOKEN", "AWS_SECRET_ACCESS_KEY", "AWS_ACCESS_KEY_ID")
#: no value of AWS's is shorter (an access key ID has 16 characters or more), and anything
#: shorter is found inside ordinary words
_SHORTEST_CREDENTIAL = 8

#: (size in bytes, ETag without quotes) of each key a listing returned
Listing = dict[str, tuple[int, str]]
LogFn = Callable[[str, str, int], None]

_CREDENTIAL_CODES = {
    "AccessDenied",
    "InvalidAccessKeyId",
    "SignatureDoesNotMatch",
    "ExpiredToken",
    "InvalidToken",
    "AuthorizationHeaderMalformed",
    "UnrecognizedClientException",
}
#: AWS does not know the access key ID, or the secret does not fit it: most often a value
#: that was typed wrongly where the credentials are set
_KEY_CODES = {"InvalidAccessKeyId", "SignatureDoesNotMatch"}


class Remote(Protocol):
    """What the rest of the tool needs from the bucket."""

    def ping(self) -> bool: ...

    def list_prefix(self, prefix: str) -> Listing:
        """Every key under a prefix (paged), with size and ETag."""
        ...

    def list_dirs(self, prefix: str) -> list[str]:
        """The names of the 'folders' directly under a prefix, without the slash."""
        ...

    def get(self, key: str, max_bytes: int | None = None) -> bytes:
        """One file. With ``max_bytes`` it refuses to read more than that."""
        ...


class BotoRemote:
    def __init__(self, log: LogFn | None = None, client: Any = None):
        self._log = log or (lambda op, key, n: None)
        self._log_lock = threading.Lock()
        #: requests whose line could not be written to the log (a full disk)
        self.unlogged = 0
        #: how often the AWS client has sent something for the call a thread is in
        self._sent = threading.local()
        #: whether the client tells: only the real one, built here, does
        self._counts = False
        if client is not None:
            self.s3 = client
            return
        try:
            import boto3
            from botocore.config import Config
        except ImportError as e:  # pragma: no cover - boto3 is a declared dependency
            raise RemoteError(f"boto3 cannot be imported ({e}): pip install boto3") from None
        try:
            self.s3 = boto3.client(
                "s3",
                region_name=REGION,
                config=Config(
                    retries={"max_attempts": 5, "mode": "standard"},
                    connect_timeout=10,
                    read_timeout=60,
                    max_pool_connections=POOL_SIZE,
                ),
            )
        except Exception as e:
            # a bad AWS_PROFILE, a missing or malformed config file, a bad endpoint setting:
            # boto raises while building the client, before any request exists to translate
            raise _client_error(e) from None
        # every attempt of a call passes here just before it is sent, after it was signed:
        # a call that fails with nothing counted asked the bucket nothing
        self.s3.meta.events.register("before-send.s3", self._sending)
        self._counts = True

    def _sending(self, **kwargs: Any) -> None:
        self._sent.n = getattr(self._sent, "n", 0) + 1

    def _was_sent(self, e: Exception) -> bool:
        """True when the call that failed with ``e`` sent the bucket something: the AWS
        client said so, or the error is the bucket's own answer. A stand-in client says
        nothing, so there the kind of error decides."""
        if not self._counts:
            return not _nothing_sent(e)

        return getattr(self._sent, "n", 0) > 0 or _answered_by_the_bucket(e)

    def _note(self, op: str, key: str, nbytes: int) -> None:
        """Log one request. A log that cannot be written (a full disk) must not lose the
        answer AWS already gave, nor hide the error it returned: say so once, and carry on."""
        try:
            self._log(op, key, nbytes)
        except OSError as e:
            with self._log_lock:
                self.unlogged += 1
                first = self.unlogged == 1
            if first and sys.stderr is not None:
                print(
                    f"warning: cannot write the request log ({e.strerror or e}): this run's "
                    f"requests are not all recorded in it",
                    file=sys.stderr,
                    flush=True,
                )

    @contextmanager
    def _request(self, op: str, key: str) -> Iterator[None]:
        """Run one request; log a failed one as ERROR; turn boto's errors into this tool's."""
        self._sent.n = 0
        try:
            yield
        except Exception as e:
            if self._was_sent(e):
                self._note("ERROR", key, 0)
            raise _translate(e, op, key) from None

    def ping(self) -> bool:
        with self._request("LIST", "(ping)"):
            r = self.s3.list_objects_v2(
                Bucket=BUCKET, Delimiter="/", MaxKeys=1, RequestPayer="requester"
            )
        self._note("LIST", "(ping)", 0)

        return bool(r.get("CommonPrefixes"))

    def list_prefix(self, prefix: str) -> Listing:
        out: Listing = {}
        token = None
        shown = prefix or ROOT

        while True:
            kw: dict[str, Any] = {
                "Bucket": BUCKET,
                "Prefix": check_prefix(prefix),
                "MaxKeys": 1000,
                "RequestPayer": "requester",
            }
            if token:
                kw["ContinuationToken"] = token
            with self._request("LIST", shown):
                r = self.s3.list_objects_v2(**kw)
            self._note("LIST", shown, 0)
            for o in r.get("Contents", []):
                name, size, etag = o.get("Key"), o.get("Size"), o.get("ETag")
                if not isinstance(name, str) or not isinstance(etag, str):
                    raise _not_a_listing(shown, "an entry lacks its key or its ETag")
                out[name] = (_listed_size(shown, size), etag.strip('"'))
            if not r.get("IsTruncated"):
                return out
            token = _next_page(shown, r)

    def list_dirs(self, prefix: str) -> list[str]:
        out: list[str] = []
        token = None
        base = check_prefix(prefix)
        shown = prefix or ROOT

        while True:
            kw: dict[str, Any] = {
                "Bucket": BUCKET,
                "Prefix": base,
                "Delimiter": "/",
                "MaxKeys": 1000,
                "RequestPayer": "requester",
            }
            if token:
                kw["ContinuationToken"] = token
            with self._request("LIST", shown):
                r = self.s3.list_objects_v2(**kw)
            self._note("LIST", shown, 0)
            for p in r.get("CommonPrefixes", []):
                if not isinstance(name := p.get("Prefix"), str):
                    raise _not_a_listing(shown, "a folder lacks its name")
                out.append(name[len(base) :].rstrip("/"))
            if not r.get("IsTruncated"):
                return out
            token = _next_page(shown, r)

    def get(self, key: str, max_bytes: int | None = None) -> bytes:
        check_key(key)
        with self._request("GET", key):
            r = self.s3.get_object(Bucket=BUCKET, Key=key, RequestPayer="requester")
            body = r["Body"]
            try:
                data = body.read() if max_bytes is None else _read_up_to(body, max_bytes + 1)
            finally:
                # also when the read failed or stopped short: the connection is not left
                # holding an answer nobody will read
                with contextlib.suppress(Exception):
                    body.close()
        self._note("GET", key, len(data))
        if max_bytes is not None and len(data) > max_bytes:
            raise TooLong(f"{key}: more than the {max_bytes:,} bytes expected; not kept")

        return data


#: what a message of the AWS client's may end with, before this tool's own sentence goes on
_END = ". \n"


def _read_up_to(body: Any, most: int) -> bytes:
    """Read until the body ends or ``most`` bytes are there. Only a read that returns nothing
    makes the AWS client compare the length with the one AWS announced: a single read of a
    body that stopped early came back short, as if it were the whole file."""
    parts: list[bytes] = []
    left = most
    while left > 0 and (part := body.read(left)):
        parts.append(part)
        left -= len(part)

    return b"".join(parts)


def _not_a_listing(shown: str, what: str) -> RemoteError:
    """An answer to a listing that S3 itself never gives: of another server at the address
    asked (``AWS_ENDPOINT_URL``), or of something between here and AWS."""
    return RemoteError(f"LIST {shown}: the answer is not a listing as S3 gives it ({what})")


def _listed_size(shown: str, size: object) -> int:
    """The size of a listed file. Only a whole number from 0 up is one: the sizes of a
    listing are added up and held against the cap, so one below zero would hide a file."""
    if isinstance(size, bool) or not isinstance(size, int):
        raise _not_a_listing(shown, "an entry lacks its size")
    if size < 0:
        raise _not_a_listing(shown, "an entry has a size below zero")

    return size


def _next_page(shown: str, answer: Any) -> str:
    """What to ask the next page of a listing with, when the answer says there is one."""
    token = answer.get("NextContinuationToken")
    if not isinstance(token, str) or not token:
        raise _not_a_listing(shown, "it says there is more and does not say how to ask for it")

    return token


def check_prefix(prefix: str) -> str:
    """A listing prefix is a key path, or a key path ending in '/', or empty (the root)."""
    if prefix:
        check_key(prefix.rstrip("/"))

    return prefix


def open_remote(log: LogFn | None = None) -> Remote:
    return BotoRemote(log)


def _translate(e: Exception, op: str, key: str) -> Exception:
    """boto's and botocore's exceptions, as this tool's own. Whatever of the AWS client's
    words a message carries, no credential of the environment is in it."""
    made = _translated(e, op, key)

    return made if made is e else _without_credentials(made)


def _without_credentials(made: Exception) -> Exception:
    """The same error, with no credential of the environment in its text."""
    was = str(made)
    text = without_credentials(was)

    return made if text == was else type(made)(text)


def without_credentials(text: str) -> str:
    """``text`` with every credential the environment holds taken out of it: the value
    whole, without the white space around it, in the pieces a line ending cuts it into, and
    as Python writes each of them between quotes (a line ending as ``\\r`` or ``\\n``)."""
    found: list[tuple[str, str]] = []
    for name in _CREDENTIAL_VARS:
        value = os.environ.get(name, "")
        forms = {value, value.strip(), *value.split()}
        forms |= {form.encode("unicode_escape").decode("ascii") for form in forms}
        found += [(form, name) for form in forms if len(form) >= _SHORTEST_CREDENTIAL]
    for form, name in sorted(found, key=lambda pair: (-len(pair[0]), pair)):
        text = text.replace(form, f"(the value of {name})")

    return text


def _translated(e: Exception, op: str, key: str) -> Exception:
    try:
        from botocore.exceptions import (
            BotoCoreError,
            ClientError,
            ConnectionClosedError,
            ConnectTimeoutError,
            EndpointConnectionError,
            HTTPClientError,
            IncompleteReadError,
            NoCredentialsError,
            PartialCredentialsError,
            ReadTimeoutError,
            ResponseStreamingError,
        )
    except ImportError:  # pragma: no cover
        return RemoteError(str(e))

    if isinstance(e, NoCredentialsError | PartialCredentialsError):
        return CredentialsError(
            "no usable AWS credentials found. The bucket is requester-pays, so requests are "
            "signed with your own: set them up as boto3 documents "
            "(https://docs.aws.amazon.com/boto3/latest/guide/credentials.html)"
        )
    if isinstance(e, _config_error_types()):
        return _config_error(e)
    if isinstance(e, _login_error_types()):
        hint = (
            ". If the profile signs in through IAM Identity Center, run `aws sso login` for "
            "it first"
            if isinstance(e, _sso_error_types()) and "aws sso login" not in str(e)
            else ""
        )
        return CredentialsError(f"the AWS credentials could not be loaded: {_said(e)}{hint}")
    if _other_service(e):
        # asked of another AWS service while the credentials were loaded (a role to assume,
        # a sign-on portal): the bucket was asked nothing, and its permissions are not it
        return CredentialsError(
            f"the AWS credentials could not be loaded: AWS answered "
            f"{getattr(e, 'operation_name', 'a request')} with{_answer(e) or ' an error'}"
        )
    if _while_signing(e):
        return CredentialsError(
            f"the AWS credentials could not be loaded ({type(e).__name__}: {str(e).rstrip(_END)})"
        )
    if isinstance(e, ClientError):
        err = e.response.get("Error", {})
        code, msg = str(err.get("Code", "")), str(err.get("Message", ""))
        if code in ("NoSuchKey", "404", "NotFound"):
            return NotFoundError(f"the bucket has no {key}")
        if code in _CREDENTIAL_CODES:
            more = ""
            if code == "AccessDenied":
                more = (
                    f". The identity needs s3:ListBucket on the bucket {BUCKET} and "
                    f"s3:GetObject on its files"
                )
            elif code in _KEY_CODES:
                more = (
                    ". Check the access key ID and the secret access key where they are set: "
                    "in a credentials or config file, quotes around a value count as part of it"
                )
            return CredentialsError(
                f"AWS refused the request ({code}) for {op} {key}: {msg.rstrip('.')}{more}"
            )
        return RemoteError(f"{op} {key}: AWS answered{_answer(e) or ' an error'}")
    if isinstance(
        e, EndpointConnectionError | ConnectTimeoutError | ConnectionClosedError | ReadTimeoutError
    ):
        return NetworkError(f"{op} {key}: no answer from AWS ({type(e).__name__}); try again")
    if isinstance(e, ResponseStreamingError | IncompleteReadError):
        # the usual way a download breaks: botocore wraps a reset or an early end of the body
        return NetworkError(f"{op} {key}: the connection broke while the file was read; try again")
    if isinstance(e, HTTPClientError):
        # whatever else went wrong inside the client's HTTP layer. Its text is never shown:
        # it carries the error of the layer below word for word, and that one can quote a
        # header of the request, which is where a credential and the signature travel
        inner = e.kwargs.get("error")
        if isinstance(inner, ValueError) and str(inner).startswith("Invalid header value"):
            return CredentialsError(
                f"{op} {key}: the request could not be sent, because an AWS credential holds "
                "a character that cannot be sent, most often a line ending at its end. Check "
                "AWS_ACCESS_KEY_ID and AWS_SESSION_TOKEN where they are set (a shell that "
                "reads a file with Windows line endings leaves one on every value), or what "
                "the profile's credential_process prints"
            )
        name = type(inner if isinstance(inner, Exception) else e).__name__
        return RemoteError(
            f"{op} {key}: the AWS client failed on the request ({name}); what it said is "
            "left out, because it can hold the request's headers"
        )
    if isinstance(e, BotoCoreError):
        return RemoteError(f"{op} {key}: {e}")
    if isinstance(e, _transport_error_types()):
        # what botocore does not wrap, such as a TLS failure while a file's body is read
        return NetworkError(
            f"{op} {key}: the connection failed ({type(e).__name__}: {e}); try again"
        )
    if isinstance(e, _unreadable_answer_type()):
        # the client's text goes on, after a line break, with the whole answer it could not
        # read (a proxy's page, say): its own first sentence is enough, and has an end
        said = str(e).split("\n", 1)[0].split(". Further retries may succeed", 1)[0]
        said = said if len(said) <= SAID_AT_MOST else f"{said[:SAID_AT_MOST]}..."
        return RemoteError(f"{op} {key}: the answer could not be read as one of AWS's ({said})")
    if isinstance(e, OSError):
        # raised inside the AWS client: never the store's
        return RemoteError(f"{op} {key}: the request failed ({type(e).__name__}: {e})")
    if _raised_in_the_client(e):
        return RemoteError(f"{op} {key}: the AWS client failed ({type(e).__name__}: {e})")

    return e  # a bug of this tool's own: let it show


def _answer(e: Any) -> str:
    """' CODE: message' of an error answer, or its HTTP status when it has neither (a page
    that is not AWS's)."""
    err = e.response.get("Error", {})
    code, msg = str(err.get("Code", "")), str(err.get("Message", "")).rstrip(_END)
    status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    what = code or (f"HTTP status {status}" if status else "")

    return f" {what}: {msg}" if what and msg else f" {what or msg}" if what or msg else ""


def _modules(e: BaseException) -> Iterator[str]:
    """The modules the exception passed through, outermost first."""
    tb = e.__traceback__
    while tb is not None:
        yield str(tb.tb_frame.f_globals.get("__name__", ""))
        tb = tb.tb_next


def _while_signing(e: BaseException) -> bool:
    """True when it was raised while the AWS client signed the request, which is when it
    loads or renews the credentials: before the request is sent."""
    return "botocore.signers" in _modules(e)


def _raised_in_the_client(e: BaseException) -> bool:
    """True for an exception that comes out of the AWS client's own code, whatever its type
    (a sign-on token file it cannot read is a bare KeyError)."""
    last = [*_modules(e)][-1:]

    return bool(last) and last[0].split(".")[0] in ("botocore", "boto3", "urllib3", "s3transfer")


def _other_service(e: Exception) -> bool:
    """True for an error answer to a call this tool does not make: only the AWS client makes
    it, to get credentials (STS for a role, the sign-on portal)."""
    try:
        from botocore.exceptions import ClientError
    except ImportError:  # pragma: no cover
        return False

    op = getattr(e, "operation_name", None)

    return isinstance(e, ClientError) and op not in (None, "ListObjectsV2", "GetObject")


def _answered_by_the_bucket(e: Exception) -> bool:
    """True for an error answer to one of the two calls this tool makes."""
    try:
        from botocore.exceptions import ClientError
    except ImportError:  # pragma: no cover
        return False

    return isinstance(e, ClientError) and not _other_service(e)


def _transport_error_types() -> tuple[type[Exception], ...]:
    """Errors of the connection itself: Python's own, and the base of every error of
    urllib3, which carries botocore's requests."""
    import socket
    import ssl

    own = (ConnectionError, TimeoutError, ssl.SSLError, socket.gaierror)
    try:
        from urllib3.exceptions import HTTPError
    except ImportError:  # pragma: no cover
        return own

    return (*own, HTTPError)


def _unreadable_answer_type() -> type[Exception]:
    """botocore's error for an answer that is not what S3 sends (a proxy's page, say). It is
    not one of its BotoCoreErrors."""
    try:
        from botocore.parsers import ResponseParserError
    except ImportError:  # pragma: no cover
        return OSError

    return ResponseParserError  # type: ignore[no-any-return]


def _nothing_sent(e: Exception) -> bool:
    """True for a failure before any request left: no credentials, an unusable AWS setup.
    Such a failure is not a request, so the request log does not count it. This judges by
    the kind of error, which cannot tell a first attempt from a retry: the real client is
    asked what it sent instead (``BotoRemote._was_sent``)."""
    try:
        from botocore.exceptions import NoCredentialsError, PartialCredentialsError
    except ImportError:  # pragma: no cover
        return False

    before = (*_config_error_types(), *_login_error_types())

    return (
        isinstance(e, (NoCredentialsError, PartialCredentialsError, *before))
        or _other_service(e)
        or _while_signing(e)
    )


def _config_error_types() -> tuple[type[Exception], ...]:
    """botocore's errors about the user's AWS setup (profile, config file), not the network."""
    from botocore.exceptions import (
        ConfigNotFound,
        ConfigParseError,
        InvalidConfigError,
        ProfileNotFound,
    )

    return (ProfileNotFound, ConfigNotFound, ConfigParseError, InvalidConfigError)


def _login_error_types() -> tuple[type[Exception], ...]:
    """botocore's errors while it loads credentials, before any request to the bucket: a
    single sign-on session that is not logged in, a credential process that failed."""
    import botocore.exceptions as x

    names = (
        "SSOError",
        "TokenRetrievalError",
        "CredentialRetrievalError",
        "LoginError",  # the `aws login` sessions of newer versions
        "RefreshWithMFAUnsupportedError",
        "MetadataRetrievalError",
    )

    return tuple(t for n in names if (t := getattr(x, n, None)) is not None)


def _sso_error_types() -> tuple[type[Exception], ...]:
    """Those of them that a single sign-on login puts right."""
    import botocore.exceptions as x

    names = ("SSOError", "TokenRetrievalError")

    return tuple(t for n in names if (t := getattr(x, n, None)) is not None)


def _said(e: Exception | str) -> str:
    """The AWS client's own words, without the full stop they may end with. Its text about a
    profile's ``credential_process`` calls it "custom-process" and ends with what the helper
    printed, which can be nothing."""
    said = str(e).rstrip(_END)
    if "custom-process" in said:
        nothing = said.endswith(":")
        said = (
            f"{said.rstrip(': ')} (that is the profile's credential_process"
            f"{'; it failed and printed nothing' if nothing else ''})"
        )

    return said


def _config_error(e: Exception | str) -> CredentialsError:
    return CredentialsError(
        f"the AWS setup cannot be used: {_said(e)}. Check AWS_PROFILE, AWS_CONFIG_FILE, "
        f"AWS_SHARED_CREDENTIALS_FILE and ~/.aws/config"
    )


def _client_error(e: Exception) -> Exception:
    """An exception raised while building the boto3 client, as this tool's own."""
    made = _client_error_as_ours(e)

    return made if made is e else _without_credentials(made)


def _client_error_as_ours(e: Exception) -> Exception:
    try:
        from botocore.exceptions import BotoCoreError
    except ImportError:  # pragma: no cover
        return RemoteError(str(e))

    if isinstance(e, BotoCoreError | OSError):  # OSError: a credential_process that is missing
        return _config_error(e)
    if isinstance(e, json.JSONDecodeError):
        return _config_error(
            f"the AWS client was given something that is not JSON ({e}): a "
            f"credential_process of the profile has to print JSON"
        )
    if isinstance(e, ValueError):
        hint = ". Check AWS_ENDPOINT_URL" if str(e).startswith("Invalid endpoint") else ""
        return RemoteError(f"the AWS client cannot be set up: {str(e).rstrip(_END)}{hint}")

    return e
