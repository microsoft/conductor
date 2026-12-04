"""Real-process regression tests for ``conductor service``.

A provider-free ``type: script`` workflow is supervised by a real
``conductor service run`` child process. The tests check that typed inputs,
per-monitor environment overrides and the working directory reach the
workflow; that a supervisor crash leaves the run alive; and that the next
supervisor adopts it instead of launching a duplicate.

Every path is under ``tmp_path`` (home, Conductor home, temp directory), no
service manager is involved, and every test-owned process is torn down.
POSIX only: the crash is a ``SIGKILL`` of the supervisor.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest

from conductor.cli.pid import is_process_alive, terminate_process

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX supervisor crash/adoption regression"
)

_LAUNCH_TIMEOUT_SECONDS = 90.0
_ONCE_TIMEOUT_SECONDS = 120.0
_RELEASE_WAIT_SECONDS = 150

_PROBE = """\
import json, os, sys, time
from pathlib import Path

marker, release = Path(sys.argv[1]), Path(sys.argv[2])
payload = {
    "flag": sys.argv[3],
    "count": sys.argv[4],
    "env": os.environ.get("SERVICE_PROBE_VALUE"),
    "home_override": os.environ.get("CONDUCTOR_HOME"),
    "cwd": os.getcwd(),
    "pid": os.getpid(),
}
tmp = marker.with_name(marker.name + ".tmp")
tmp.write_text(json.dumps(payload), encoding="utf-8")
os.replace(tmp, marker)
deadline = time.monotonic() + {release_wait}
while not release.exists():
    if time.monotonic() > deadline:
        sys.exit(7)
    time.sleep(0.1)
"""


def _env(home: Path, conductor_home: Path, tmp_dir: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "CONDUCTOR_HOME": str(conductor_home),
            "TMPDIR": str(tmp_dir),
            "TEMP": str(tmp_dir),
            "TMP": str(tmp_dir),
            "CONDUCTOR_NO_UPDATE_CHECK": "1",
        }
    )
    for key in (
        "CONDUCTOR_RUN_ID",
        "CONDUCTOR_SELF_RUN_ID",
        "CONDUCTOR_BG_STDERR_LOG",
        "CONDUCTOR_BG_STDOUT_LOG",
        "CONDUCTOR_WEB_BG",
        "CONDUCTOR_WEB_PORT",
        "SERVICE_PROBE_VALUE",
    ):
        env.pop(key, None)
    return env


def _wait_for(predicate: Any, *, timeout: float, what: str, diagnostics: Any = None) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            extra = f"\n{diagnostics()}" if diagnostics is not None else ""
            pytest.fail(f"Timed out after {timeout:.0f}s waiting for {what}{extra}")
        time.sleep(0.2)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _live_records(conductor_home: Path) -> list[dict[str, Any]]:
    runs = conductor_home / "runs"
    records = []
    for path in sorted(runs.glob("*.json")) if runs.is_dir() else []:
        data = _read_json(path)
        if isinstance(data, dict) and is_process_alive(int(data.get("pid", 0) or 0)):
            records.append(data)
    return records


class TestSupervisorCrashAdoption:
    def test_typed_launch_survives_a_crash_and_is_adopted_once(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        conductor_home = tmp_path / "conductor_home"
        tmp_dir = tmp_path / "tmp"
        work = tmp_path / "work dir"
        markers = tmp_path / "markers"
        for directory in (home, conductor_home, tmp_dir, work, markers):
            directory.mkdir(parents=True)

        probe = tmp_path / "probe.py"
        probe.write_text(_PROBE.replace("{release_wait}", str(_RELEASE_WAIT_SECONDS)))
        marker = markers / "probe.json"
        release = markers / "release"
        args = json.dumps(
            [
                str(probe),
                str(marker),
                str(release),
                "{{ workflow.input.flag }}",
                "{{ workflow.input.count }}",
            ]
        )
        (tmp_path / "monitor.yaml").write_text(
            textwrap.dedent(
                f"""\
                workflow:
                  name: monitor-probe
                  entry_point: probe
                  input:
                    flag:
                      type: string
                    count:
                      type: number
                  limits:
                    max_iterations: 3
                    timeout_seconds: 300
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
        (conductor_home / "service.yaml").write_text(
            textwrap.dedent(
                f"""\
                monitors:
                  probe:
                    workflow: {json.dumps(str(tmp_path / "monitor.yaml"))}
                    cwd: {json.dumps(str(work))}
                    inputs:
                      flag: "true"
                      count: 3
                    env:
                      SERVICE_PROBE_VALUE: "from-service"
                """
            ),
            encoding="utf-8",
        )

        env = _env(home, conductor_home, tmp_dir)
        supervisor_log = tmp_path / "supervisor.log"
        workflow_pids: list[int] = []
        supervisor: subprocess.Popen[bytes] | None = None
        try:
            with open(supervisor_log, "wb") as out:
                supervisor = subprocess.Popen(  # noqa: S603 - test-owned interpreter
                    [sys.executable, "-m", "conductor", "service", "run"],
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    env=env,
                    cwd=str(tmp_path),
                )

            def _diagnostics() -> str:
                return supervisor_log.read_text(encoding="utf-8", errors="replace")

            payload = _wait_for(
                lambda: _read_json(marker),
                timeout=_LAUNCH_TIMEOUT_SECONDS,
                what="the supervised workflow to start",
                diagnostics=_diagnostics,
            )
            assert payload["flag"] == "true"
            assert payload["count"] == "3"
            assert payload["env"] == "from-service"
            assert payload["home_override"] == str(conductor_home)
            assert os.path.realpath(payload["cwd"]) == os.path.realpath(work)

            records = _wait_for(
                lambda: _live_records(conductor_home),
                timeout=_LAUNCH_TIMEOUT_SECONDS,
                what="the run record",
                diagnostics=_diagnostics,
            )
            assert len(records) == 1
            run_id = records[0]["run_id"]
            workflow_pids.append(int(records[0]["pid"]))

            # Crash the supervisor: the run is outside its process tree.
            supervisor.send_signal(signal.SIGKILL)
            supervisor.wait(timeout=30)
            assert is_process_alive(workflow_pids[0])

            # Let the run's own metadata become readable, then reconcile once.
            once = subprocess.run(  # noqa: S603 - test-owned interpreter
                [sys.executable, "-m", "conductor", "service", "run", "--once"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=env,
                cwd=str(tmp_path),
                timeout=_ONCE_TIMEOUT_SECONDS,
            )
            assert once.returncode == 0, once.stdout + once.stderr
            assert "launched" not in once.stderr, once.stderr
            live = _live_records(conductor_home)
            assert [r["run_id"] for r in live] == [run_id]
            state = _read_json(conductor_home / "service" / "state.json")
            assert state["monitors"]["probe"]["last_run_id"] == run_id
            assert state["monitors"]["probe"]["pending"] is None
        finally:
            release.write_text("go", encoding="utf-8")
            if supervisor is not None and supervisor.poll() is None:
                supervisor.kill()
                supervisor.wait(timeout=30)
            for record in _live_records(conductor_home):
                workflow_pids.append(int(record["pid"]))
            # The released script ends promptly; the dashboard would linger for
            # its grace period, so the test-owned workflow is terminated.
            time.sleep(1.0)
            for pid in workflow_pids:
                if is_process_alive(pid):
                    with contextlib.suppress(Exception):
                        terminate_process(pid, timeout=5.0)
