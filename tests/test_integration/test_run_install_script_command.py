"""Fast, unmarked unit tests for ``run_install_script()``'s command construction.

Unlike :mod:`tests.test_integration.test_install_scripts`, which drives the
real install scripts end-to-end behind the ``install_scripts`` pytest marker
(auto-skipped by default — see issue #331), these tests mock
``subprocess.run`` so they run in microseconds as part of the default
``make test`` / plain ``pytest`` suite.

The specific thing under test is ``run_install_script()``'s
``auto_stop``-to-flag mapping: whether ``--auto-stop`` / ``-AutoStop`` is
appended to the command line. This is the exact behavior issue #331's fix
depends on (``auto_stop`` now defaults to ``False`` so no call site
accidentally drives the install scripts' host-wide, process-killing
``--auto-stop`` path). Without a fast, always-run test for it, a future
change to :func:`run_install_script` could silently flip the default back
without anything catching it outside the (skipped-by-default) E2E suite.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from .install_scripts_helpers import Sandbox, run_install_script


@pytest.fixture
def fake_sandbox(tmp_path: Path) -> Sandbox:
    """A ``Sandbox`` backed by non-existent paths — fine since we never touch disk."""
    return Sandbox(
        root=tmp_path,
        tool_dir=tmp_path / "uv-tools",
        bin_dir=tmp_path / "uv-bin",
        cache_dir=tmp_path / "uv-cache",
    )


def _captured_call(
    fake_sandbox: Sandbox,
    *,
    auto_stop: bool = False,
    force: bool = False,
    extra_env: dict | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Run ``run_install_script`` with ``subprocess.run`` mocked; return (cmd, env)."""
    fake_proc = MagicMock(returncode=0, stdout="", stderr="")
    with patch(
        "tests.test_integration.install_scripts_helpers.subprocess.run",
        return_value=fake_proc,
    ) as mock_run:
        run_install_script(
            fake_sandbox,
            source="fake-wheel.whl",
            auto_stop=auto_stop,
            force=force,
            extra_env=extra_env,
        )
    args, kwargs = mock_run.call_args
    return args[0], kwargs["env"]


def _captured_cmd(
    fake_sandbox: Sandbox, *, auto_stop: bool = False, force: bool = False
) -> list[str]:
    """The command ``run_install_script`` builds."""
    return _captured_call(fake_sandbox, auto_stop=auto_stop, force=force)[0]


def test_auto_stop_flag_omitted_by_default(fake_sandbox: Sandbox) -> None:
    """Regression guard for issue #331: no flag means no host-wide process kill."""
    cmd = _captured_cmd(fake_sandbox)
    assert "--auto-stop" not in cmd
    assert "-AutoStop" not in cmd


def test_auto_stop_flag_included_when_explicitly_requested(fake_sandbox: Sandbox) -> None:
    """Tests that need the kill-and-continue behavior can still opt in explicitly."""
    cmd = _captured_cmd(fake_sandbox, auto_stop=True)
    assert "--auto-stop" in cmd or "-AutoStop" in cmd


def test_force_flag_omitted_by_default(fake_sandbox: Sandbox) -> None:
    cmd = _captured_cmd(fake_sandbox)
    assert "--force" not in cmd
    assert "-Force" not in cmd


def test_force_flag_included_when_explicitly_requested(fake_sandbox: Sandbox) -> None:
    cmd = _captured_cmd(fake_sandbox, force=True)
    assert "--force" in cmd or "-Force" in cmd


def test_the_user_account_is_isolated_from_real_service_registrations(
    fake_sandbox: Sandbox,
) -> None:
    """Issue #694: the installers stop and re-register the per-*user*
    supervisor. UV_TOOL_DIR and CONDUCTOR_HOME alone would leave the
    developer's real launchd/systemd registration in reach, so the account's
    home, config directory and service managers are all sandboxed."""
    _, env = _captured_call(fake_sandbox)

    assert env["HOME"] == str(fake_sandbox.home)
    assert env["XDG_CONFIG_HOME"] == str(fake_sandbox.home / ".config")
    assert env["CONDUCTOR_HOME"] == str(fake_sandbox.conductor_home)
    assert env["PATH"].split(os.pathsep)[0] == str(fake_sandbox.service_bin)
    for shim in ("launchctl", "systemctl", "schtasks.cmd"):
        assert (fake_sandbox.service_bin / shim).is_file()


def test_a_caller_supplied_path_still_puts_the_service_shims_first(
    fake_sandbox: Sandbox,
) -> None:
    """The uv shim tests replace PATH wholesale; the service shims must survive."""
    _, env = _captured_call(fake_sandbox, extra_env={"PATH": "/uv-shim" + os.pathsep + "/usr/bin"})

    parts = env["PATH"].split(os.pathsep)
    assert parts[:2] == [str(fake_sandbox.service_bin), "/uv-shim"]


def test_isolation_keeps_the_path_update_and_auto_stop_guards(fake_sandbox: Sandbox) -> None:
    cmd, env = _captured_call(fake_sandbox, force=True)

    assert env["CONDUCTOR_INSTALL_SKIP_PATH_UPDATE"] == "1"
    assert "--auto-stop" not in cmd and "-AutoStop" not in cmd
    assert "--force" in cmd or "-Force" in cmd


def test_the_installed_shims_refuse_to_report_a_real_registration(
    fake_sandbox: Sandbox, tmp_path: Path
) -> None:
    """The sandbox launchctl answers for an empty domain, and records calls."""
    if sys.platform == "win32":
        pytest.skip("POSIX shim")
    _captured_call(fake_sandbox)
    env = fake_sandbox.env()
    proc = subprocess.run(
        [str(fake_sandbox.service_bin / "launchctl"), "print", "gui/1/x"],
        env=env,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 113
    assert fake_sandbox.service_ops() == ["launchctl print gui/1/x"]
