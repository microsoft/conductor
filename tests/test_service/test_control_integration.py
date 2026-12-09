"""Real-process regression tests for ``conductor service trigger``, ``pause`` and ``resume``.

A real ``conductor service run`` supervisor serves the commands, which run as real CLI
processes, and supervises a provider-free ``type: script`` workflow. Every path is
under ``tmp_path``, no service manager is involved, and every test-owned process is torn
down. Portable: nothing here needs POSIX signals (the supervisor is stopped with
``Popen.terminate``; only the clean-shutdown assertion is POSIX-specific).
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
import textwrap
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from conductor.cli.pid import is_process_alive, terminate_process

from .test_integration import _env, _live_records, _read_json, _wait_for

_TIMEOUT = 90.0
_CLI_TIMEOUT = 300.0

_PASS_SCRIPT = """\
import json, os, sys, time
from pathlib import Path

with open(sys.argv[1], "a", encoding="utf-8") as log:
    log.write(json.dumps({
        "pid": os.getpid(),
        "cwd": os.getcwd(),
        "env": os.environ.get("SERVICE_PROBE_VALUE"),
        "flag": sys.argv[3],
    }) + "\\n")
# A pass runs until the test releases it, however slow the commands around it are.
release, deadline = Path(sys.argv[2]), time.monotonic() + 240
while not release.exists():
    if time.monotonic() > deadline:
        sys.exit(7)
    time.sleep(0.1)
"""


class _Harness:
    """A Conductor home with one scheduled monitor and a foreground supervisor."""

    def __init__(self, tmp_path: Path, *, monitor: str, released: bool = False) -> None:
        self.tmp_path = tmp_path
        self.home = tmp_path / "home"
        self.conductor_home = tmp_path / "conductor_home"
        self.tmp_dir = tmp_path / "tmp"
        self.work = tmp_path / "work dir"
        for directory in (self.home, self.conductor_home, self.tmp_dir, self.work):
            directory.mkdir(parents=True)
        script = tmp_path / "pass.py"
        script.write_text(_PASS_SCRIPT, encoding="utf-8")
        self.passes = tmp_path / "passes.log"
        self.release_marker = tmp_path / "release"
        if released:
            self.release()
        args = json.dumps(
            [
                str(script),
                str(self.passes),
                str(self.release_marker),
                "{{ workflow.input.flag }}",
            ]
        )
        (tmp_path / "monitor.yaml").write_text(
            textwrap.dedent(
                f"""\
                workflow:
                  name: control-probe
                  entry_point: probe
                  input:
                    flag:
                      type: string
                  limits:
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
        self.config = self.conductor_home / "service.yaml"
        self.config.write_text(
            textwrap.dedent(monitor)
            .replace("WORKFLOW", json.dumps(str(tmp_path / "monitor.yaml")))
            .replace("WORKDIR", json.dumps(str(self.work))),
            encoding="utf-8",
        )
        self.env = _env(self.home, self.conductor_home, self.tmp_dir)
        self.log = tmp_path / "supervisor.log"
        self.supervisor: subprocess.Popen[bytes] | None = None
        self.pids: set[int] = set()

    def release(self) -> None:
        self.release_marker.write_text("go", encoding="utf-8")

    @property
    def descriptor(self) -> Path:
        return self.conductor_home / "service" / "control.json"

    def start(self) -> None:
        with open(self.log, "wb") as out:
            self.supervisor = subprocess.Popen(  # noqa: S603 - test-owned interpreter
                [sys.executable, "-m", "conductor", "service", "run"],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                env=self.env,
                cwd=str(self.tmp_path),
            )
        _wait_for(
            lambda: self.descriptor.exists(),
            timeout=_TIMEOUT,
            what="the supervisor's control endpoint",
            diagnostics=self.diagnostics,
        )

    def stop(self) -> None:
        if self.supervisor is not None and self.supervisor.poll() is None:
            self.supervisor.terminate()
            try:
                self.supervisor.wait(timeout=60)
            except subprocess.TimeoutExpired:
                self.supervisor.kill()
                self.supervisor.wait(timeout=30)

    def diagnostics(self) -> str:
        return self.log.read_text(encoding="utf-8", errors="replace") if self.log.exists() else ""

    def cli(self, *args: str) -> tuple[int, dict[str, Any]]:
        result = subprocess.run(  # noqa: S603 - test-owned interpreter
            [sys.executable, "-m", "conductor", "service", *args, "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=self.env,
            cwd=str(self.tmp_path),
            timeout=_CLI_TIMEOUT,
        )
        try:
            payload = json.loads(result.stdout)
        except ValueError:
            pytest.fail(f"no JSON from {args}: {result.stdout}{result.stderr}{self.diagnostics()}")
        return result.returncode, payload

    def state(self) -> dict[str, Any]:
        data = _read_json(self.conductor_home / "service" / "state.json") or {}
        return data.get("monitors", {}).get("mon", {})

    def terminal(self, run_id: str) -> dict[str, Any] | None:
        return _read_json(self.conductor_home / "runs" / "terminal" / f"{run_id}.json")

    def wait_for_end(self, run_id: str) -> dict[str, Any]:
        return _wait_for(
            lambda: self.terminal(run_id),
            timeout=_TIMEOUT,
            what=f"run {run_id} to end",
            diagnostics=self.diagnostics,
        )

    def pass_lines(self) -> list[dict[str, Any]]:
        if not self.passes.exists():
            return []
        return [json.loads(line) for line in self.passes.read_text().splitlines() if line]

    def cleanup(self) -> None:
        self.release()
        self.stop()
        self.pids.update(int(r["pid"]) for r in _live_records(self.conductor_home))
        self.pids.update(int(p["pid"]) for p in self.pass_lines())
        for pid in self.pids:
            if is_process_alive(pid):
                with contextlib.suppress(Exception):
                    terminate_process(pid, timeout=5.0)


def _due_at(record: dict[str, Any]) -> float:
    return datetime.fromisoformat(record["service"]["conductor_service_due_at"]).timestamp()


class TestControlCommands:
    def test_trigger_uses_the_launch_spec_and_queues_one_follow_up(self, tmp_path: Path) -> None:
        harness = _Harness(
            tmp_path,
            monitor="""\
            monitors:
              mon:
                workflow: WORKFLOW
                cwd: WORKDIR
                schedule: 1h
                overlap: queue
                inputs:
                  flag: "on"
                env:
                  SERVICE_PROBE_VALUE: from-service
            """,
        )
        config_before = harness.config.read_bytes()
        try:
            code, payload = harness.cli("trigger", "mon")
            assert code == 1 and payload["code"] == "not_running", payload
            assert payload["executed"] is False

            harness.start()
            code, payload = harness.cli("trigger", "mon")
            assert code == 0 and payload["outcome"] == "launched", payload
            first = payload["run_id"]
            accepted = time.time()
            code, queued = harness.cli("trigger", "mon")
            assert code == 0 and queued["outcome"] == "queued", queued
            assert queued["run_id"] == first
            code, again = harness.cli("trigger", "mon")
            assert code == 0 and again["outcome"] == "queued", again
            assert len(harness.pass_lines()) <= 1

            harness.release()
            record = harness.wait_for_end(first)
            assert record["status"] == "success"
            service = record["service"]
            assert service["conductor_service_monitor"] == "mon"
            assert service["conductor_service_missed"] == "false"
            assert abs(_due_at(record) - accepted) < 60

            second = _wait_for(
                lambda: harness.state().get("last_run_id") not in (None, first)
                and harness.state()["last_run_id"],
                timeout=_TIMEOUT,
                what="the queued follow-up pass",
                diagnostics=harness.diagnostics,
            )
            assert harness.wait_for_end(second)["status"] == "success"
            time.sleep(3.0)
            lines = harness.pass_lines()
            assert len(lines) == 2, lines
            for line in lines:
                assert line["env"] == "from-service" and line["flag"] == "on"
                assert Path(line["cwd"]).resolve() == harness.work.resolve()
            assert harness.config.read_bytes() == config_before
        finally:
            harness.cleanup()
        if sys.platform != "win32":
            # A clean (SIGTERM) shutdown retires the endpoint.
            assert not harness.descriptor.exists()
            code, payload = harness.cli("pause", "mon")
            assert code == 1 and payload["code"] == "not_running"

    def test_pause_holds_owed_work_without_stopping_the_active_run(self, tmp_path: Path) -> None:
        harness = _Harness(
            tmp_path,
            monitor="""\
            monitors:
              mon:
                workflow: WORKFLOW
                schedule: 1h
                overlap: queue
                inputs:
                  flag: "x"
            """,
        )
        try:
            harness.start()
            code, payload = harness.cli("trigger", "mon")
            assert code == 0 and payload["outcome"] == "launched", payload
            first = payload["run_id"]
            code, queued = harness.cli("trigger", "mon")
            assert code == 0 and queued["outcome"] == "queued", queued
            code, paused = harness.cli("pause", "mon")
            assert code == 0 and paused["outcome"] == "paused", paused
            code, refused = harness.cli("trigger", "mon")
            assert code == 1 and refused["code"] == "paused", refused

            # The active pass is not stopped by the pause: it runs to success.
            time.sleep(2.0)
            assert harness.terminal(first) is None
            harness.release()
            assert harness.wait_for_end(first)["status"] == "success"
            time.sleep(4.0)
            state = harness.state()
            assert state["last_run_id"] == first and state["paused_at"]
            assert state["schedule"]["work"]["manual"] is True
            assert len(harness.pass_lines()) == 1

            code, resumed = harness.cli("resume", "mon")
            assert code == 0 and resumed["outcome"] == "resumed", resumed
            second = _wait_for(
                lambda: harness.state().get("last_run_id") not in (None, first)
                and harness.state()["last_run_id"],
                timeout=_TIMEOUT,
                what="the held pass to run after resume",
                diagnostics=harness.diagnostics,
            )
            assert harness.wait_for_end(second)["status"] == "success"
            time.sleep(3.0)
            assert len(harness.pass_lines()) == 2
            code, again = harness.cli("resume", "mon")
            assert code == 0 and again["outcome"] == "not_paused"
        finally:
            harness.cleanup()

    def test_paused_window_ticks_are_not_caught_up(self, tmp_path: Path) -> None:
        harness = _Harness(
            tmp_path,
            released=True,
            monitor="""\
            monitors:
              mon:
                workflow: WORKFLOW
                schedule: 3s
                check_interval: 1s
                inputs:
                  flag: "y"
            """,
        )
        try:
            harness.start()
            code, paused = harness.cli("pause", "mon")
            assert code == 0 and paused["outcome"] == "paused", paused
            paused_at = harness.state()["paused_at"]
            time.sleep(8.0)  # several occurrences come due while paused
            code, resumed = harness.cli("resume", "mon")
            assert code == 0 and resumed["outcome"] == "resumed", resumed
            resume_cursor = harness.state()["schedule"]["cursor"]
            assert resume_cursor >= paused_at + 8.0

            def _passes() -> list[dict[str, Any]]:
                directory = harness.conductor_home / "runs" / "terminal"
                found = [_read_json(p) for p in directory.glob("*.json")]
                return [r for r in found if isinstance(r, dict) and r.get("service")]

            _wait_for(
                lambda: any(_due_at(r) >= resume_cursor - 1.0 for r in _passes()),
                timeout=_TIMEOUT,
                what="the first pass after resume",
                diagnostics=harness.diagnostics,
            )
            for record in _passes():
                due = _due_at(record)
                # Seconds precision: allow one second either side of the window.
                assert due <= paused_at + 1.0 or due >= resume_cursor - 1.0, (
                    due,
                    paused_at,
                    resume_cursor,
                )
                assert record["service"]["conductor_service_missed"] == "false"
        finally:
            harness.cleanup()
