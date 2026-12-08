"""Regression tests for ``--auto-stop`` in ``install.sh`` and ``install.ps1`` (issue #711).

``--auto-stop`` (and the interactive "Stop them now?" prompt) tries
``conductor stop --all --yes`` before falling back to direct PID termination.
These tests cover command sequencing and process selection, not the teardown of
child processes.
"""

from __future__ import annotations

import json
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_integration._service_fakes import write_fakes

REPO_ROOT = Path(__file__).resolve().parents[2]
INSTALL_SH = REPO_ROOT / "install.sh"
INSTALL_PS1 = REPO_ROOT / "install.ps1"

SH = None if sys.platform == "win32" else shutil.which("sh")
requires_sh = pytest.mark.skipif(SH is None, reason="POSIX shell required")
PWSH = shutil.which("pwsh")
if sys.platform == "win32":
    PWSH = PWSH or shutil.which("powershell.exe")
requires_pwsh = pytest.mark.skipif(PWSH is None, reason="PowerShell required")


@pytest.fixture(params=["Linux", "Darwin"])
def uname(request: pytest.FixtureRequest) -> str:
    return request.param


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _setup_install_sh_env(
    tmp_path: Path,
    *,
    conductor_script: str,
    ps_script: str,
    uname: str,
) -> tuple[dict[str, str], Path]:
    """Create an isolated HOME and fake PATH for running ``install.sh``."""
    home = tmp_path / "home"
    home.mkdir()
    fake_bin = tmp_path / "fake_bin"
    # uname, launchctl, systemctl and sleep come from the shared service fakes.
    write_fakes(fake_bin, tmp_path / "templates")
    temp_dir = tmp_path / "tmp-install"
    temp_dir.mkdir()
    fake_state = tmp_path / "fake-state"
    fake_state.mkdir()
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
    env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "HOME": str(home),
        "CONDUCTOR_HOME": str(home / ".conductor"),
        "LOG_FILE": str(log_file),
        "FAKE_STATE": str(fake_state),
        "FAKE_UNAME": uname,
        "TMPDIR": str(temp_dir),
        "TEMP": str(temp_dir),
        "TMP": str(temp_dir),
    }
    for tool in ("uname", "launchctl", "systemctl"):
        assert shutil.which(tool, path=env["PATH"]) == str(fake_bin / tool)
    return env, log_file


@requires_sh
def test_install_sh_auto_stop_uses_conductor_stop_before_kill(tmp_path: Path, uname: str) -> None:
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
            uname=uname,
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
def test_install_sh_auto_stop_falls_back_to_stop_all_without_yes(
    tmp_path: Path, uname: str
) -> None:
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
    echo "No such option: --yes" >&2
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
            uname=uname,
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
def test_install_sh_auto_stop_falls_back_to_kill_for_remaining_processes(
    tmp_path: Path, uname: str
) -> None:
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
            uname=uname,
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


@requires_sh
@pytest.mark.parametrize("status", [1, 2])
def test_install_sh_auto_stop_failed_stop_reports_and_kills_survivor(
    tmp_path: Path, uname: str, status: int
) -> None:
    """A failed stop is not retried without ``--yes``, cannot prompt, and is reported."""
    sleeper = subprocess.Popen(["sleep", "60"])
    try:
        conductor_script = f"""#!/bin/sh
printf 'conductor %s\\n' "$*" >> "$LOG_FILE"
if [ "$1" = "stop" ]; then
    if read -r answer; then printf 'stdin %s\\n' "$answer" >> "$LOG_FILE"; fi
    echo "foreground workflow survived shutdown" >&2
    exit {status}
fi
exit 0
"""
        ps_script = f"""#!/bin/sh
if [ "$1" = "-o" ]; then
    printf '0\\n'
    exit 0
fi
printf '  %d conductor run workflow.yaml\\n' "{sleeper.pid}"
"""
        env, log_file = _setup_install_sh_env(
            tmp_path, conductor_script=conductor_script, ps_script=ps_script, uname=uname
        )
        wheel = tmp_path / "conductor_cli-0.1.52-py3-none-any.whl"
        wheel.write_bytes(b"")

        result = subprocess.run(
            [SH, str(INSTALL_SH), "--auto-stop", "--source", str(wheel)],
            env=env,
            input="y\n",
            capture_output=True,
            text=True,
            timeout=30,
        )
        output = result.stdout + result.stderr
        assert result.returncode == 0, output

        calls = log_file.read_text(encoding="utf-8").splitlines()
        assert [c for c in calls if c.startswith(("conductor stop", "stdin"))] == [
            "conductor stop --all --yes"
        ]
        assert f"exited with status {status}" in output
        assert "foreground workflow survived shutdown" in output
        assert sleeper.wait(timeout=5) is not None
    finally:
        if sleeper.poll() is None:
            sleeper.terminate()
            sleeper.wait(timeout=5)


@requires_sh
def test_install_sh_auto_stop_without_executable_kills_initial_processes(
    tmp_path: Path, uname: str
) -> None:
    """With no ``conductor`` to run, the initially detected processes are killed."""
    sleeper = subprocess.Popen(["sleep", "60"])
    try:
        # Listed only once, so a rescan would find nothing to kill.
        ps_script = f"""#!/bin/sh
if [ "$1" = "-o" ]; then
    printf '0\\n'
    exit 0
fi
if [ ! -f "{tmp_path}/scanned" ]; then
    : > "{tmp_path}/scanned"
    printf '  %d conductor run workflow.yaml\\n' "{sleeper.pid}"
fi
"""
        env, _ = _setup_install_sh_env(
            tmp_path, conductor_script="", ps_script=ps_script, uname=uname
        )
        (tmp_path / "fake_bin" / "conductor").unlink()
        wheel = tmp_path / "conductor_cli-0.1.52-py3-none-any.whl"
        wheel.write_bytes(b"")

        result = subprocess.run(
            [SH, str(INSTALL_SH), "--auto-stop", "--source", str(wheel)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        output = result.stdout + result.stderr
        assert "No conductor executable found" in output
        assert sleeper.wait(timeout=5) is not None
        assert "Stopped PID" in output
    finally:
        if sleeper.poll() is None:
            sleeper.terminate()
            sleeper.wait(timeout=5)


def _ps1_function(name: str) -> str:
    text = INSTALL_PS1.read_text(encoding="utf-8")
    match = re.search(rf"^function {name} \{{.*?^\}}", text, re.MULTILINE | re.DOTALL)
    assert match, f"{name} not found in install.ps1"
    return match.group(0)


def _run_ps1(tmp_path: Path, script: str) -> str:
    path = tmp_path / "harness.ps1"
    path.write_text(script, encoding="utf-8")
    result = subprocess.run(
        [str(PWSH), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(path)],
        input="y\n",
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@requires_pwsh
@pytest.mark.parametrize(
    ("results", "has_exe", "expected_calls"),
    [
        ([(0, "")], True, ["stop --all --yes", "scan", "kill 222"]),
        (
            [(2, "No such option: --yes"), (0, "")],
            True,
            ["stop --all --yes", "stop --all", "scan", "kill 222"],
        ),
        ([(2, "workflow survived")], True, ["stop --all --yes", "scan", "kill 222"]),
        (
            [(2, "No such option: --yes"), (1, "denied")],
            True,
            ["stop --all --yes", "stop --all", "scan", "kill 222"],
        ),
        ([], False, ["kill 111"]),
    ],
)
def test_install_ps1_auto_stop_sequence(
    tmp_path: Path,
    results: list[tuple[int, str]],
    has_exe: bool,
    expected_calls: list[str],
) -> None:
    """``Stop-RunningConductorProcesses`` call order and fallback targets."""
    exe = tmp_path / "conductor.exe"
    exe.write_bytes(b"")
    exe_literal = f"'{exe}'" if has_exe else "$null"
    queue = "".join(
        f"$script:results.Enqueue(@{{ ExitCode = {code}; Output = '{out}' }})\n"
        for code, out in results
    )
    script = f"""
$ErrorActionPreference = 'Stop'
$script:calls = @()
$script:results = New-Object System.Collections.Queue
{queue}
function Write-Info {{ param($Msg) }}
function Write-Ok {{ param($Msg) }}
function Write-Warn {{ param($Msg) Write-Output "WARN $Msg" }}
function Get-FreshConductorExe {{ return {exe_literal} }}
function Get-Command {{ }}
function Start-Sleep {{ }}
function Invoke-NativeCapture {{
    param($FilePath, $Arguments, [switch]$CloseStdin)
    if (-not $CloseStdin) {{ throw 'stdin left open' }}
    $script:calls += ($Arguments -join ' ')
    return $script:results.Dequeue()
}}
function Get-RunningConductorProcesses {{
    $script:calls += 'scan'
    return [pscustomobject]@{{ ProcessId = 222 }}
}}
function Stop-Process {{ param($Id, [switch]$Force, $ErrorAction) $script:calls += "kill $Id" }}
{_ps1_function("Stop-RunningConductorProcesses")}
Stop-RunningConductorProcesses -Running @([pscustomobject]@{{ ProcessId = 111 }})
Write-Output ('CALLS ' + (ConvertTo-Json -Compress -InputObject @($script:calls)))
"""
    output = _run_ps1(tmp_path, script)
    calls_line = next(line for line in output.splitlines() if line.startswith("CALLS "))
    assert json.loads(calls_line[len("CALLS ") :]) == expected_calls
    if not has_exe:
        assert "No conductor executable found" in output
    elif results[-1][0] != 0:
        assert f"exited with status {results[-1][0]}" in output
        assert results[-1][1] in output
    else:
        assert "WARN" not in output


@requires_pwsh
def test_install_ps1_close_stdin_hides_terminal_input(tmp_path: Path) -> None:
    """``Invoke-NativeCapture -CloseStdin`` does not pass our stdin to the child."""
    script = f"""
{_ps1_function("Invoke-NativeCapture")}
$res = Invoke-NativeCapture -FilePath '{sys.executable}' -CloseStdin -Arguments @(
    '-c', 'import sys; print(len(sys.stdin.read().strip()))')
Write-Output "READ $($res.Output)"
"""
    assert "READ 0" in _run_ps1(tmp_path, script)


def test_install_ps1_should_stop_delegates_to_stop_helper() -> None:
    """The ``$shouldStop`` block calls ``Stop-RunningConductorProcesses``."""
    assert re.search(
        r"if\s*\(\$shouldStop\)\s*\{\s*Stop-RunningConductorProcesses\s+-Running\s+\$running\s*\}",
        INSTALL_PS1.read_text(encoding="utf-8"),
    )
