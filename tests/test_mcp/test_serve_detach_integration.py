"""Real end-to-end regression test for issue #668: a workflow launched through
`conductor mcp serve` must survive the MCP host tearing down its own process
tree.

A test-owned *host* subprocess opens a real stdio MCP session to a real
`conductor mcp serve`, invokes a provider-free `type: script` workflow, and
then holds the session open. Once the run handle is back and the script has
started, the test snapshots every descendant of the host with `psutil`,
terminates them all, and terminates the host. That ancestry walk is what a
host doing tree teardown does; `killpg` is not used because the old
implementation already survived it (the workflow ran in its own session).

The workflow must have been outside that snapshot, must still be alive after
teardown, and must then complete on a test-controlled release with a
successful script exit code, a completion marker and a successful terminal
record. A `workflow_completed` event alone is not accepted: the original bug
can still produce one after the script step was killed by `SIGTERM`.

POSIX only: Windows has no reparenting to observe here, and the existing
real-MCP launch tests already exercise the helper there.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import psutil
import pytest

from conductor.cli.pid import is_process_alive, terminate_process
from conductor.fleet.records import read_run_record, read_terminal_record

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX process-tree teardown regression (issue #668)"
)

_HANDLE_TIMEOUT_SECONDS = 90.0
"""Server startup, MCP handshake, helper handoff and the launch gate."""

_SCRIPT_START_TIMEOUT_SECONDS = 60.0
_TEARDOWN_TIMEOUT_SECONDS = 10.0
_COMPLETION_TIMEOUT_SECONDS = 60.0
_TERMINAL_RECORD_TIMEOUT_SECONDS = 90.0
"""The detached child writes its terminal record after the dashboard's 30s
auto-shutdown grace period (`web/server.py::_BG_GRACE_SECONDS`)."""

_RELEASE_WAIT_SECONDS = 150
"""How long the probe script waits for the release marker before giving up."""

_HOST_HOLD_SECONDS = 300
"""Upper bound on how long the host keeps its session open if never torn down."""

_POLL_INTERVAL_SECONDS = 0.2


def _isolated_env(*, home: Path, conductor_home: Path, tmp_dir: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["CONDUCTOR_HOME"] = str(conductor_home)
    for name in ("TMPDIR", "TEMP", "TMP"):
        env[name] = str(tmp_dir)
    env["CONDUCTOR_NO_UPDATE_CHECK"] = "1"
    for key in (
        "CONDUCTOR_RUN_ID",
        "CONDUCTOR_BG_STDERR_LOG",
        "CONDUCTOR_BG_STDOUT_LOG",
        "CONDUCTOR_WEB_BG",
        "CONDUCTOR_WEB_PORT",
        "CONDUCTOR_WEB_BG_START_TIMEOUT",
    ):
        env.pop(key, None)
    return env


_PROBE_SCRIPT = """\
import os
import sys
import time
from pathlib import Path

pid_file, release, done = (Path(arg) for arg in sys.argv[1:4])
tmp = pid_file.with_name(pid_file.name + ".tmp")
tmp.write_text(str(os.getpid()), encoding="utf-8")
os.replace(tmp, pid_file)
deadline = time.monotonic() + {release_wait}
while not release.exists():
    if time.monotonic() > deadline:
        sys.exit(7)
    time.sleep(0.1)
done.write_text("done", encoding="utf-8")
print("released")
"""


_HOST_SCRIPT = """\
import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


async def main() -> None:
    config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    handle_path = Path(config["handle_path"])
    params = StdioServerParameters(
        command=sys.executable,
        args=config["server_args"],
        env=dict(os.environ),
        cwd=config["server_cwd"],
    )
    async with (
        stdio_client(params) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        result = await session.call_tool(config["tool"], {"_wait_seconds": 0})
        payload = {
            "is_error": bool(result.is_error),
            "structured": result.structured_content,
            "text": [getattr(item, "text", "") for item in result.content],
        }
        tmp = handle_path.with_name(handle_path.name + ".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, handle_path)
        # Hold the session open until torn down by the test.
        await asyncio.sleep(config["hold_seconds"])


asyncio.run(main())
"""


def _write_workflow(
    workflow_dir: Path, probe: Path, pid_file: Path, release: Path, done: Path
) -> None:
    workflow_dir.mkdir(parents=True, exist_ok=True)
    args = json.dumps([str(probe), str(pid_file), str(release), str(done)])
    (workflow_dir / "detach-probe.yaml").write_text(
        textwrap.dedent(
            f"""\
            workflow:
              name: detach-probe
              description: Provider-free script workflow for the issue 668 regression.
              entry_point: probe
              limits:
                max_iterations: 3
                timeout_seconds: 240
            agents:
              - name: probe
                type: script
                command: {json.dumps(sys.executable)}
                args: {args}
                routes:
                  - to: $end
            """
        ),
        encoding="utf-8",
    )


def _wait_for(predicate: Any, *, timeout: float, what: str, diagnostics: Any = None) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            extra = f"\n{diagnostics()}" if diagnostics is not None else ""
            pytest.fail(f"Timed out after {timeout:.0f}s waiting for {what}{extra}")
        time.sleep(_POLL_INTERVAL_SECONDS)


def _read_int(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _events(event_log: Path) -> list[dict[str, Any]]:
    events = []
    for line in event_log.read_text(encoding="utf-8").splitlines():
        with contextlib.suppress(json.JSONDecodeError):
            events.append(json.loads(line))
    return events


def _terminate_tree_snapshot(procs: list[psutil.Process]) -> None:
    for proc in procs:
        with contextlib.suppress(psutil.Error):
            proc.terminate()
    _, alive = psutil.wait_procs(procs, timeout=_TEARDOWN_TIMEOUT_SECONDS)
    for proc in alive:
        with contextlib.suppress(psutil.Error):
            proc.kill()
    psutil.wait_procs(alive, timeout=_TEARDOWN_TIMEOUT_SECONDS)


def _stop_host(host: subprocess.Popen[bytes]) -> None:
    if host.poll() is not None:
        return
    with contextlib.suppress(psutil.Error):
        _terminate_tree_snapshot(psutil.Process(host.pid).children(recursive=True))
    host.terminate()
    try:
        host.wait(timeout=_TEARDOWN_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        host.kill()
        host.wait(timeout=_TEARDOWN_TIMEOUT_SECONDS)


def _kill_if_alive(pid: int | None) -> None:
    if pid is not None and is_process_alive(pid):
        terminate_process(pid, timeout=5.0)


class TestMcpLaunchedRunSurvivesHostTreeTeardown:
    def test_workflow_survives_descendant_teardown_and_completes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        conductor_home = tmp_path / "conductor_home"
        isolated_tmp = tmp_path / "isolated_tmp"
        server_cwd = tmp_path / "server-cwd"
        launch_dir = tmp_path / "launch-dir"
        workflow_dir = tmp_path / "workflows"
        markers = tmp_path / "markers"
        for directory in (home, conductor_home, isolated_tmp, server_cwd, launch_dir, markers):
            directory.mkdir(parents=True, exist_ok=True)

        probe = tmp_path / "probe.py"
        probe.write_text(_PROBE_SCRIPT.format(release_wait=_RELEASE_WAIT_SECONDS), encoding="utf-8")
        pid_file = markers / "script.pid"
        release = markers / "release"
        done = markers / "done"
        _write_workflow(workflow_dir, probe, pid_file, release, done)

        handle_path = markers / "handle.json"
        host_script = tmp_path / "host.py"
        host_script.write_text(_HOST_SCRIPT, encoding="utf-8")
        host_config = tmp_path / "host.json"
        host_config.write_text(
            json.dumps(
                {
                    "handle_path": str(handle_path),
                    "server_args": [
                        "-m",
                        "conductor",
                        "mcp",
                        "serve",
                        "--workflow-dir",
                        str(workflow_dir),
                        "--launch-dir",
                        str(launch_dir),
                    ],
                    "server_cwd": str(server_cwd),
                    "tool": "detach_probe",
                    "hold_seconds": _HOST_HOLD_SECONDS,
                }
            ),
            encoding="utf-8",
        )

        env = _isolated_env(home=home, conductor_home=conductor_home, tmp_dir=isolated_tmp)
        # In-process record reads resolve CONDUCTOR_HOME from this process.
        monkeypatch.setenv("CONDUCTOR_HOME", str(conductor_home))
        host_log = tmp_path / "host.log"

        workflow_pid: int | None = None
        script_pid: int | None = None
        with open(host_log, "wb") as host_out:
            host = subprocess.Popen(  # noqa: S603 - test-owned interpreter and script
                [sys.executable, str(host_script), str(host_config)],
                stdin=subprocess.DEVNULL,
                stdout=host_out,
                stderr=subprocess.STDOUT,
                env=env,
                cwd=str(server_cwd),
            )

        def _host_diagnostics() -> str:
            status = host.poll()
            return f"host exit={status}\n{host_log.read_text(encoding='utf-8', errors='replace')}"

        try:
            handle = _wait_for(
                lambda: handle_path.exists()
                and json.loads(handle_path.read_text(encoding="utf-8")),
                timeout=_HANDLE_TIMEOUT_SECONDS,
                what="the MCP run handle",
                diagnostics=_host_diagnostics,
            )
            assert handle["is_error"] is False, handle
            run_id = str(handle["structured"]["run_id"])

            script_pid = _wait_for(
                lambda: _read_int(pid_file),
                timeout=_SCRIPT_START_TIMEOUT_SECONDS,
                what="the probe script to start",
                diagnostics=_host_diagnostics,
            )
            record = read_run_record(run_id)
            assert record is not None
            workflow_pid = record.pid

            # Tear down the host's whole process tree by ancestry, as a host would.
            descendants = psutil.Process(host.pid).children(recursive=True)
            descendant_pids = {proc.pid for proc in descendants}
            assert descendant_pids, "expected the host to own at least the MCP server"
            _terminate_tree_snapshot(descendants)
            host.terminate()
            host.wait(timeout=_TEARDOWN_TIMEOUT_SECONDS)

            assert workflow_pid not in descendant_pids
            assert script_pid is not None
            assert script_pid not in descendant_pids
            assert is_process_alive(workflow_pid)
            assert is_process_alive(script_pid)

            release.write_text("go", encoding="utf-8")
            _wait_for(
                done.exists,
                timeout=_COMPLETION_TIMEOUT_SECONDS,
                what="the probe script's completion marker",
            )
            terminal = _wait_for(
                lambda: read_terminal_record(run_id),
                timeout=_TERMINAL_RECORD_TIMEOUT_SECONDS,
                what="the run's terminal record",
            )
            assert terminal.status == "success", terminal

            event_log = Path(terminal.event_log_path)
            script_events = [
                event
                for event in _events(event_log)
                if event.get("type") == "script_completed"
                and event.get("data", {}).get("agent_name") == "probe"
            ]
            assert len(script_events) == 1, script_events
            assert script_events[0]["data"]["exit_code"] == 0
        finally:
            with contextlib.suppress(OSError):
                release.write_text("go", encoding="utf-8")
            _stop_host(host)
            _kill_if_alive(workflow_pid)
            _kill_if_alive(script_pid)
