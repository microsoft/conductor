"""Regression tests for ``--auto-stop`` in ``install.sh`` and ``install.ps1`` (issue #711).

``--auto-stop`` (and the interactive "Stop them now?" prompt) must invoke
``conductor stop --all --yes`` before falling back to direct PID termination so
running workflows tear down their process scopes (including in-flight script
steps and MCP children) instead of leaving orphans behind.
"""

from __future__ import annotations

import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
INSTALL_SH = REPO_ROOT / "install.sh"
INSTALL_PS1 = REPO_ROOT / "install.ps1"

SH = None if sys.platform == "win32" else shutil.which("sh")
requires_sh = pytest.mark.skipif(SH is None, reason="POSIX shell required")


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _setup_install_sh_env(
    tmp_path: Path,
    *,
    conductor_script: str,
    ps_script: str,
) -> tuple[dict[str, str], Path]:
    """Create an isolated HOME and fake PATH for running ``install.sh``."""
    home = tmp_path / "home"
    home.mkdir()
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    tools_dir = tmp_path / "uv-tools"
    tools_dir.mkdir()
    log_file = tmp_path / "calls.log"

    # Fake uv: reports tools_dir and succeeds on `tool install`.
    _write_executable(
        fake_bin / "uv",
        f"""#!/bin/sh
if [ "$1" = "tool" ] && [ "$2" = "dir" ]; then
    printf '%s\\n' "{tools_dir}"
    exit 0
fi
if [ "$1" = "tool" ] && [ "$2" = "install" ]; then
    exit 0
fi
exit 0
""",
    )

    _write_executable(fake_bin / "conductor", conductor_script)
    _write_executable(fake_bin / "ps", ps_script)
    # Fake systemctl so service_preflight sees no registered service cleanly.
    _write_executable(
        fake_bin / "systemctl",
        """#!/bin/sh
case "$*" in
    *show*)
        printf 'LoadState=not-found\\nActiveState=inactive\\nUnitFileState=\\n'
        exit 0
        ;;
    *is-enabled*)
        printf 'not-found\\n'
        exit 4
        ;;
esac
exit 0
""",
    )

    env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "HOME": str(home),
        "CONDUCTOR_HOME": str(home / ".conductor"),
        "LOG_FILE": str(log_file),
        "STATE_DIR": str(tmp_path),
    }
    return env, log_file


@requires_sh
def test_install_sh_auto_stop_uses_conductor_stop_before_kill(tmp_path: Path) -> None:
    """``install.sh --auto-stop`` runs ``conductor stop --all --yes`` first."""
    running_flag = tmp_path / "workflow_running"
    running_flag.write_text("1", encoding="utf-8")

    # Spawn a harmless sleeper so if install.sh falls back to `kill`, we can
    # observe whether it was signalled directly.
    sleeper = subprocess.Popen(["sleep", "60"])
    try:
        conductor_script = f"""#!/bin/sh
printf 'conductor %s\\n' "$*" >> "$LOG_FILE"
if [ "$1" = "--version" ]; then
    printf 'conductor 0.1.51\\n'
    exit 0
fi
if [ "$1" = "stop" ] && [ "$2" = "--all" ] && [ "$3" = "--yes" ]; then
    rm -f "{running_flag}"
    exit 0
fi
exit 1
"""
        ps_script = f"""#!/bin/sh
if [ "$1" = "-o" ]; then
    printf '0\\n'
    exit 0
fi
if [ -f "{running_flag}" ]; then
    printf '  %d conductor run workflow.yaml --web-bg\\n' "{sleeper.pid}"
fi
"""
        env, log_file = _setup_install_sh_env(
            tmp_path,
            conductor_script=conductor_script,
            ps_script=ps_script,
        )

        # Pass --source with a dummy path so install.sh skips GitHub API calls.
        wheel = tmp_path / "conductor_cli-0.1.52-py3-none-any.whl"
        wheel.write_bytes(b"")

        result = subprocess.run(
            [SH, str(INSTALL_SH), "--auto-stop", "--source", str(wheel)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stdout + "\n" + result.stderr

        calls = log_file.read_text(encoding="utf-8").splitlines()
        assert "conductor stop --all --yes" in calls, (
            f"Expected 'conductor stop --all --yes' to be invoked; got: {calls}"
        )
        # Because `conductor stop --all --yes` cleared the running workflow,
        # the fallback `kill` must not have been sent to the sleeper PID.
        assert sleeper.poll() is None, (
            "Fallback `kill` should not signal a PID already stopped by `conductor stop`"
        )
    finally:
        sleeper.terminate()
        sleeper.wait(timeout=5)


@requires_sh
def test_install_sh_auto_stop_falls_back_to_stop_all_without_yes(tmp_path: Path) -> None:
    """Older ``conductor`` without ``--yes`` falls back to ``conductor stop --all``."""
    running_flag = tmp_path / "workflow_running"
    running_flag.write_text("1", encoding="utf-8")

    sleeper = subprocess.Popen(["sleep", "60"])
    try:
        conductor_script = f"""#!/bin/sh
printf 'conductor %s\\n' "$*" >> "$LOG_FILE"
if [ "$1" = "--version" ]; then
    printf 'conductor 0.1.40\\n'
    exit 0
fi
if [ "$1" = "stop" ] && [ "$2" = "--all" ] && [ "$3" = "--yes" ]; then
    exit 2
fi
if [ "$1" = "stop" ] && [ "$2" = "--all" ] && [ -z "$3" ]; then
    rm -f "{running_flag}"
    exit 0
fi
exit 1
"""
        ps_script = f"""#!/bin/sh
if [ "$1" = "-o" ]; then
    printf '0\\n'
    exit 0
fi
if [ -f "{running_flag}" ]; then
    printf '  %d conductor run workflow.yaml --web-bg\\n' "{sleeper.pid}"
fi
"""
        env, log_file = _setup_install_sh_env(
            tmp_path,
            conductor_script=conductor_script,
            ps_script=ps_script,
        )
        wheel = tmp_path / "conductor_cli-0.1.52-py3-none-any.whl"
        wheel.write_bytes(b"")

        result = subprocess.run(
            [SH, str(INSTALL_SH), "--auto-stop", "--source", str(wheel)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stdout + "\n" + result.stderr

        calls = log_file.read_text(encoding="utf-8").splitlines()
        assert "conductor stop --all --yes" in calls
        assert "conductor stop --all" in calls
        assert sleeper.poll() is None
    finally:
        sleeper.terminate()
        sleeper.wait(timeout=5)


@requires_sh
def test_install_sh_auto_stop_falls_back_to_kill_for_remaining_processes(tmp_path: Path) -> None:
    """Processes that survive ``conductor stop`` (e.g. non-workflow commands) still get killed."""
    sleeper = subprocess.Popen(["sleep", "60"])
    try:
        conductor_script = """#!/bin/sh
printf 'conductor %s\\n' "$*" >> "$LOG_FILE"
if [ "$1" = "--version" ]; then
    printf 'conductor 0.1.51\\n'
    exit 0
fi
if [ "$1" = "stop" ]; then
    exit 0
fi
exit 1
"""
        # Non-workflow conductor process still shows up after `conductor stop`.
        ps_script = f"""#!/bin/sh
if [ "$1" = "-o" ]; then
    printf '0\\n'
    exit 0
fi
if kill -0 "{sleeper.pid}" 2>/dev/null; then
    printf '  %d conductor fleet\\n' "{sleeper.pid}"
fi
"""
        env, log_file = _setup_install_sh_env(
            tmp_path,
            conductor_script=conductor_script,
            ps_script=ps_script,
        )
        wheel = tmp_path / "conductor_cli-0.1.52-py3-none-any.whl"
        wheel.write_bytes(b"")

        result = subprocess.run(
            [SH, str(INSTALL_SH), "--auto-stop", "--source", str(wheel)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stdout + "\n" + result.stderr

        calls = log_file.read_text(encoding="utf-8").splitlines()
        assert "conductor stop --all --yes" in calls
        assert sleeper.wait(timeout=5) is not None, (
            "Expected remaining non-workflow conductor process to be stopped via fallback kill"
        )
    finally:
        if sleeper.poll() is None:
            sleeper.terminate()
            sleeper.wait(timeout=5)


def test_install_ps1_auto_stop_uses_conductor_stop_before_stop_process() -> None:
    """``install.ps1`` delegates ``-AutoStop`` to ``Stop-RunningConductorProcesses``."""
    text = INSTALL_PS1.read_text(encoding="utf-8")
    assert "function Stop-RunningConductorProcesses" in text
    assert re.search(
        r"Invoke-NativeCapture\s+-FilePath\s+\$exe\s+-Arguments\s+@\('stop',\s*'--all',\s*'--yes'\)",
        text,
    ), "Expected Stop-RunningConductorProcesses to invoke `conductor stop --all --yes`"
    assert re.search(
        r"if\s*\(\$shouldStop\)\s*\{\s*Stop-RunningConductorProcesses\s+-Running\s+\$running\s*\}",
        text,
    ), "Expected $shouldStop block to delegate to Stop-RunningConductorProcesses"
