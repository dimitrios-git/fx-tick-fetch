"""Shared fixtures."""

from __future__ import annotations

import contextlib
import os
import signal
from collections.abc import Iterator
from pathlib import Path

import pytest

from fx_tick_fetch import export
from fx_tick_fetch.store import Store


@pytest.fixture(autouse=True)
def _no_aws_setup_of_the_developer(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No test but a live one sees the AWS setup of whoever runs it: an exported
    AWS_PROFILE made boto look for that profile, and a config file could answer."""
    if request.node.get_closest_marker("live"):
        return
    for name in [n for n in os.environ if n.startswith("AWS_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-aws-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-aws-credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


@pytest.fixture(autouse=True)
def _a_temporary_folder_that_gives_its_files_no_list(request: pytest.FixtureRequest) -> None:
    """pytest makes its temporary folders wherever TMPDIR or --basetemp says, and a folder
    there may hand a default access-control list down to them. A file made in such a folder
    does not get its mode from the umask, which the tests of modes go by. A test that wants
    such a list sets it itself."""
    if "tmp_path" in request.fixturenames:
        with contextlib.suppress(OSError, AttributeError):  # none there; not Linux
            os.removexattr(request.getfixturevalue("tmp_path"), "system.posix_acl_default")


@pytest.fixture(autouse=True)
def _outside_a_user_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test depends on where the suite runs. In a rootless container, for a user whose
    own group is the number Linux shows there for every group it has no number for, an
    export over a file shared with that group cuts the group's bits, and the tests that
    look at those bits failed. A test of that rule says itself what /proc holds."""
    monkeypatch.setattr(export, "_GID_MAP", "")  # no such file: a group is taken as shown


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "store")


@pytest.fixture
def ctrl_c_is_pythons() -> Iterator[None]:
    """Python's own handler for Ctrl-C while the test runs, whatever the suite was started
    with. As a background job of a script, and with some runners, the signal is ignored from
    the start: the tests that send a real one were skipped there, and nothing said that the
    tool's handler had never been installed."""
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before if before is not None else signal.SIG_DFL)
