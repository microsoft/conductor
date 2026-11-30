"""Regression coverage for Docker env-file cleanup diagnostics."""

from __future__ import annotations

import errno
import logging
from contextlib import nullcontext
from pathlib import Path

import pytest

from conductor.execution.docker import DockerRunnerBackend


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("error_number", [errno.EACCES, None])
def test_env_file_cleanup_failure_warns_without_exposing_payload(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    strict: bool,
    error_number: int | None,
) -> None:
    # Requirement: failed cleanup identifies the file without exposing credentials;
    # only strict cleanup propagates the original error.
    payload_name = "PRIVATE_PAYLOAD_NAME"
    payload_value = "private-payload-value"
    exception_filename = "private-exception-filename"
    failure = OSError(error_number, payload_value, exception_filename)

    def fail_unlink(_path: Path) -> None:
        raise failure

    monkeypatch.setattr("conductor.execution.docker._unlink_with_retry", fail_unlink)
    expectation = pytest.raises(OSError) if strict else nullcontext()
    with (
        expectation as raised,
        DockerRunnerBackend._container_env_file(
            {payload_name: payload_value}, strict=strict
        ) as path,
    ):
        assert Path(path).is_file()

    if raised is not None:
        assert raised.value is failure
    assert Path(path).is_file()
    (record,) = caplog.records
    assert record.levelno == logging.WARNING
    assert record.exc_info is None
    assert "credential_file_cleanup_failed" in record.message
    assert repr(path) in record.message
    expected_errno = error_number if error_number is not None else "unknown"
    assert f"errno={expected_errno}" in record.message
    assert "remove" in record.message.lower() and "credentials" in record.message.lower()
    for private in (payload_name, payload_value, exception_filename):
        assert private not in caplog.text
