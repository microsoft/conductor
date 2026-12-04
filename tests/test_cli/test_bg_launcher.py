"""Tests for ``conductor.cli.bg_launcher``: the short-lived helper that runs a
background launch outside a long-lived launcher's process ancestry (issue
#668).

Three layers:

- In-process wire round trips (``encode_request`` -> ``handle_request`` ->
  ``interpret_response``) with ``_spawn_bg_child`` patched, covering every
  ``BackgroundLaunch`` field, Unicode/spaced paths, typed-input argv and
  resume run IDs.
- ``launch_via_helper`` against small fake helper scripts, covering the
  helper-exit-before-success invariant, inherited stderr, crashes,
  malformed output, mismatched IDs and the watchdog -- none of which may
  retry or delete a run record.
- A few tests that run the real helper module against tiny fake
  "workflow" processes, so the real readiness gate decides the outcome.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import textwrap
import time
from asyncio import CancelledError
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import psutil
import pytest

from conductor.cli import bg_launcher, bg_runner
from conductor.cli.bg_runner import BackgroundLaunch
from conductor.exceptions import BackgroundLaunchUnconfirmedError
from conductor.fleet.records import RunRecord, read_run_record, write_run_record

_RUN_ID = "a1b2c3d4"
_PORT = 9668


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate run records and capture logs, including for real helper subprocesses."""
    conductor_home = tmp_path / "conductor_home"
    conductor_home.mkdir()
    isolated_tmp = tmp_path / "tmp"
    isolated_tmp.mkdir()
    monkeypatch.setenv("CONDUCTOR_HOME", str(conductor_home))
    for name in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(isolated_tmp))
    for key in (
        "CONDUCTOR_RUN_ID",
        "CONDUCTOR_BG_STDERR_LOG",
        "CONDUCTOR_BG_STDOUT_LOG",
        "CONDUCTOR_WEB_BG",
        "CONDUCTOR_WEB_PORT",
        "CONDUCTOR_WEB_BG_START_TIMEOUT",
    ):
        monkeypatch.delenv(key, raising=False)
    return isolated_tmp


def _launch(
    tmp_path: Path,
    *,
    run_id: str = _RUN_ID,
    port: int = _PORT,
    workflow_started: bool = True,
    still_running: bool = True,
    run_record_written: bool = True,
) -> BackgroundLaunch:
    log_dir = tmp_path / "logs dir ✓"
    return BackgroundLaunch(
        url=f"http://127.0.0.1:{port}",
        stderr_log=log_dir / f"conductor-wörk-{run_id}.bg.stderr.log",
        stdout_log=log_dir / f"conductor-wörk-{run_id}.bg.stdout.log",
        run_id=run_id,
        workflow_started=workflow_started,
        still_running=still_running,
        run_record_written=run_record_written,
    )


def _success_bytes(launch: BackgroundLaunch) -> bytes:
    return bg_launcher._encode_success(launch)


def _write_live_record(run_id: str = _RUN_ID, port: int = _PORT) -> None:
    write_run_record(
        RunRecord(
            run_id=run_id,
            pid=os.getpid(),
            workflow_path="wf.yaml",
            workflow_name="wf",
            started_at="2026-01-01T00:00:00+00:00",
            event_log_path="",
            port=port,
            mode="bg",
            checkpoint_dir=None,
        )
    )


# ---------------------------------------------------------------------------
# Wire round trips
# ---------------------------------------------------------------------------


class TestRoundTrip:
    @pytest.mark.parametrize(
        ("workflow_started", "still_running", "run_record_written"),
        [(True, True, True), (False, True, False), (True, False, True), (False, False, False)],
    )
    def test_request_and_result_survive_the_wire(
        self,
        tmp_path: Path,
        workflow_started: bool,
        still_running: bool,
        run_record_written: bool,
    ) -> None:
        cmd = [
            sys.executable,
            "-P",
            "-m",
            "conductor",
            "run",
            str(tmp_path / "work flows ✓" / "wörk flow.yaml"),
            "--input-json",
            'topic="naïve café ✓"',
            "--input-json",
            'items=[1, true, null, {"k": "v w"}]',
            "--metadata",
            "conductor_mcp_tool=review_pr",
            # A lone surrogate, as os.fsdecode yields for undecodable path bytes.
            "--log-file",
            "/tmp/bad-\udcff-name.log",
        ]
        pid_ref = tmp_path / "work flows ✓" / "wörk flow.yaml"
        cwd = tmp_path / "launch dir ü"
        expected = _launch(
            tmp_path,
            run_id="custom-run_ID-42",
            workflow_started=workflow_started,
            still_running=still_running,
            run_record_written=run_record_written,
        )
        captured: dict[str, Any] = {}

        def _fake_spawn(**kwargs: Any) -> BackgroundLaunch:
            captured.update(kwargs)
            return expected

        request = bg_launcher.encode_request(
            cmd=cmd, web_port=_PORT, pid_workflow_ref=pid_ref, run_id="custom-run_ID-42", cwd=cwd
        )
        request.decode("ascii")  # pure ASCII, whatever the pipe encoding
        with patch.object(bg_runner, "_spawn_bg_child", side_effect=_fake_spawn):
            exit_code, response = bg_launcher.handle_request(request)

        assert captured == {
            "cmd": cmd,
            "web_port": _PORT,
            "pid_workflow_ref": pid_ref,
            "forced_run_id": "custom-run_ID-42",
            "cwd": cwd,
            "reparent": False,
        }
        assert exit_code == 0
        launch = bg_launcher.interpret_response(
            response, exit_code, run_id="custom-run_ID-42", web_port=_PORT
        )
        assert launch == expected

    def test_inherited_cwd_round_trips_as_none(self, tmp_path: Path) -> None:
        captured: dict[str, Any] = {}

        def _fake_spawn(**kwargs: Any) -> BackgroundLaunch:
            captured.update(kwargs)
            return _launch(tmp_path)

        request = bg_launcher.encode_request(
            cmd=["x"], web_port=_PORT, pid_workflow_ref=Path("wf.yaml"), run_id=_RUN_ID, cwd=None
        )
        with patch.object(bg_runner, "_spawn_bg_child", side_effect=_fake_spawn):
            bg_launcher.handle_request(request)
        assert captured["cwd"] is None

    def test_launch_error_round_trips_as_the_existing_diagnostic(self) -> None:
        message = "Background process exited immediately with code 2. See child stderr log: /x"
        request = bg_launcher.encode_request(
            cmd=["x"], web_port=_PORT, pid_workflow_ref=Path("wf.yaml"), run_id=_RUN_ID, cwd=None
        )
        with patch.object(bg_runner, "_spawn_bg_child", side_effect=RuntimeError(message)):
            exit_code, response = bg_launcher.handle_request(request)

        assert exit_code == 1
        with pytest.raises(RuntimeError) as excinfo:
            bg_launcher.interpret_response(response, exit_code, run_id=_RUN_ID, web_port=_PORT)
        assert str(excinfo.value) == message
        assert not isinstance(excinfo.value, BackgroundLaunchUnconfirmedError)

    def test_unexpected_helper_exception_propagates_without_a_response(self) -> None:
        request = bg_launcher.encode_request(
            cmd=["x"], web_port=_PORT, pid_workflow_ref=Path("wf.yaml"), run_id=_RUN_ID, cwd=None
        )
        with (
            patch.object(bg_runner, "_spawn_bg_child", side_effect=KeyError("boom")),
            pytest.raises(KeyError),
        ):
            bg_launcher.handle_request(request)

    @pytest.mark.parametrize(
        "raw",
        [
            b"",
            b"not json",
            b"[]",
            b'{"version": 99}',
            b'{"version": 2, "cmd": [], "web_port": 1, "pid_workflow_ref": "a", "run_id": "b"}',
            b'{"version": 2, "cmd": ["x"], "web_port": true, "pid_workflow_ref": "a",'
            b' "run_id": "b", "cwd": null}',
            "caf\u00e9".encode(),
        ],
    )
    def test_invalid_request_is_rejected_without_spawning(self, raw: bytes) -> None:
        with patch.object(bg_runner, "_spawn_bg_child") as mock_spawn:
            exit_code, response = bg_launcher.handle_request(raw)
        mock_spawn.assert_not_called()
        assert exit_code == 1
        assert json.loads(response)["ok"] is False


# ---------------------------------------------------------------------------
# interpret_response: anything untrustworthy is unconfirmed
# ---------------------------------------------------------------------------


class TestInterpretResponse:
    def _assert_unconfirmed(
        self, stdout: bytes, returncode: int
    ) -> BackgroundLaunchUnconfirmedError:
        with pytest.raises(BackgroundLaunchUnconfirmedError) as excinfo:
            bg_launcher.interpret_response(stdout, returncode, run_id=_RUN_ID, web_port=_PORT)
        err = excinfo.value
        assert err.run_id == _RUN_ID
        assert err.web_port == _PORT
        text = str(err)
        assert "may still be running" in text
        assert "conductor status" in text
        assert f"conductor stop --run-id {_RUN_ID}" in text
        assert f"conductor stop --port {_PORT}" in text
        assert _RUN_ID in err.log_pattern
        assert err.log_pattern in text
        return err

    def test_crash_without_output(self) -> None:
        err = self._assert_unconfirmed(b"", 1)
        assert "no launch result" in err.reason

    def test_negative_signal_exit_without_output(self) -> None:
        self._assert_unconfirmed(b"", -9)

    def test_malformed_output(self) -> None:
        err = self._assert_unconfirmed(b"Traceback (most recent call last):\n", 1)
        assert "malformed" in err.reason

    def test_truncated_success(self, tmp_path: Path) -> None:
        full = _success_bytes(_launch(tmp_path))
        self._assert_unconfirmed(full[: len(full) // 2], 0)

    def test_success_with_nonzero_exit(self, tmp_path: Path) -> None:
        self._assert_unconfirmed(_success_bytes(_launch(tmp_path)), 3)

    def test_failure_with_zero_exit(self) -> None:
        self._assert_unconfirmed(bg_launcher._encode_failure("nope"), 0)

    def test_version_mismatch(self, tmp_path: Path) -> None:
        payload = json.loads(_success_bytes(_launch(tmp_path)))
        payload["version"] = bg_launcher.PROTOCOL_VERSION + 1
        self._assert_unconfirmed(json.dumps(payload).encode(), 0)

    def test_mismatched_run_id(self, tmp_path: Path) -> None:
        err = self._assert_unconfirmed(_success_bytes(_launch(tmp_path, run_id="ffffffff")), 0)
        assert "did not match" in err.reason

    def test_mismatched_port(self, tmp_path: Path) -> None:
        self._assert_unconfirmed(_success_bytes(_launch(tmp_path, port=_PORT + 1)), 0)

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda launch: launch.pop("still_running"),
            lambda launch: launch.update(extra=1),
            lambda launch: launch.update(workflow_started="false"),
            lambda launch: launch.update(run_record_written=0),
            lambda launch: launch.update(stderr_log=None),
            lambda launch: launch.update(stdout_log="/tmp/no-run-id-here.log"),
        ],
    )
    def test_malformed_launch_fields(self, tmp_path: Path, mutate: Any) -> None:
        payload = json.loads(_success_bytes(_launch(tmp_path)))
        mutate(payload["launch"])
        self._assert_unconfirmed(json.dumps(payload).encode(), 0)

    def test_unconfirmed_is_still_a_runtime_error(self) -> None:
        with pytest.raises(RuntimeError):
            bg_launcher.interpret_response(b"", 1, run_id=_RUN_ID, web_port=_PORT)


# ---------------------------------------------------------------------------
# launch_via_helper against fake helper scripts
# ---------------------------------------------------------------------------


_FAKE_HELPER_PRELUDE = """\
import json, os, sys, time
from pathlib import Path

state = Path(sys.argv[1])
with open(state / "invocations", "a", encoding="utf-8") as fh:
    fh.write(f"{os.getpid()}\\n")
request = json.loads(sys.stdin.buffer.read())
run_id = request["run_id"]
port = request["web_port"]
launch = {
    "url": f"http://127.0.0.1:{port}",
    "stderr_log": str(state / f"conductor-x-{run_id}.bg.stderr.log"),
    "stdout_log": str(state / f"conductor-x-{run_id}.bg.stdout.log"),
    "run_id": run_id,
    "workflow_started": False,
    "still_running": True,
    "run_record_written": False,
}

def respond(payload):
    sys.stdout.buffer.write(json.dumps(payload).encode() + b"\\n")
    sys.stdout.buffer.flush()
"""


def _install_fake_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> tuple[Path, Path]:
    state = tmp_path / "helper-state"
    state.mkdir()
    script = tmp_path / "fake_helper.py"
    script.write_text(_FAKE_HELPER_PRELUDE + textwrap.dedent(body), encoding="utf-8")
    monkeypatch.setattr(
        bg_launcher, "helper_argv", lambda: [sys.executable, str(script), str(state)]
    )
    return script, state


def _invocations(state: Path) -> list[int]:
    path = state / "invocations"
    if not path.exists():
        return []
    return [int(line) for line in path.read_text(encoding="utf-8").split()]


def _via_helper(tmp_path: Path) -> BackgroundLaunch:
    return bg_launcher.launch_via_helper(
        cmd=[sys.executable, "-c", "pass"],
        web_port=_PORT,
        pid_workflow_ref=tmp_path / "wf.yaml",
        run_id=_RUN_ID,
        cwd=None,
    )


_TREE_WRAPPER = """\
import os, subprocess, sys
from pathlib import Path

state = Path(sys.argv[2])
tmp = state / "wrapper-pid.tmp"
tmp.write_text(str(os.getpid()), encoding="utf-8")
os.replace(tmp, state / "wrapper-pid")
sys.exit(subprocess.call([sys.executable, sys.argv[1], sys.argv[2]]))
"""

_TREE_HELPER = """\
import os, subprocess, sys, time
from pathlib import Path

state = Path(sys.argv[1])
with open(state / "invocations", "a", encoding="utf-8") as fh:
    fh.write(f"{os.getpid()}\\n")
if sys.platform == "win32":
    detach = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
else:
    detach = {"start_new_session": True}
subprocess.Popen(
    [sys.executable, str(state / "child.py"), str(state)],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    close_fds=True,
    **detach,
)
time.sleep(120)
"""

_TREE_CHILD = """\
import os, sys, time
from pathlib import Path

state = Path(sys.argv[1])
tmp = state / "child-pid.tmp"
tmp.write_text(str(os.getpid()), encoding="utf-8")
os.replace(tmp, state / "child-pid")
deadline = time.monotonic() + 60
while not (state / "release").exists():
    if time.monotonic() >= deadline:
        sys.exit(1)
    time.sleep(0.05)
(state / "completed").write_text("done", encoding="utf-8")
"""

_READINESS_SECONDS = 60.0
"""Cold Windows CI can take many seconds to start three interpreters."""


def _install_tree_scripts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, wrapped: bool
) -> Path:
    """Install a hanging helper that spawns a detached child, optionally under a wrapper.

    The helper spawns its child before reading the request, so the watchdog
    can be gated on the whole tree being ready (see ``_gate_watchdog_on_readiness``).
    """
    state = tmp_path / "helper-state"
    state.mkdir()
    helper = tmp_path / "tree_helper.py"
    helper.write_text(_TREE_HELPER, encoding="utf-8")
    (state / "child.py").write_text(_TREE_CHILD, encoding="utf-8")
    if wrapped:
        wrapper = tmp_path / "tree_wrapper.py"
        wrapper.write_text(_TREE_WRAPPER, encoding="utf-8")
        argv = [sys.executable, str(wrapper), str(helper), str(state)]
    else:
        argv = [sys.executable, str(helper), str(state)]
    monkeypatch.setattr(bg_launcher, "helper_argv", lambda: argv)
    return state


def _wait_until(predicate: Any, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return bool(predicate())


def _read_pid(path: Path) -> int:
    return int(path.read_text(encoding="utf-8"))


def _gate_watchdog_on_readiness(
    monkeypatch: pytest.MonkeyPatch, state: Path, markers: tuple[str, ...]
) -> dict[str, psutil.Process]:
    """Start the 2-second watchdog only once every test process is running.

    ``launch_via_helper`` asks for the timeout after spawning the helper, so
    the startup allowance is the readiness wait, not the watchdog itself.
    The returned mapping is filled with identity-checked process handles.
    """
    tracked: dict[str, psutil.Process] = {}

    def _timeout() -> float:
        ready = _wait_until(
            lambda: _invocations(state) and all((state / m).exists() for m in markers),
            _READINESS_SECONDS,
        )
        assert ready, f"test processes were not ready within {_READINESS_SECONDS:.0f}s"
        tracked["helper"] = psutil.Process(_invocations(state)[0])
        tracked["child"] = psutil.Process(_read_pid(state / "child-pid"))
        if "wrapper-pid" in markers:
            tracked["wrapper"] = psutil.Process(_read_pid(state / "wrapper-pid"))
        return 2.0

    monkeypatch.setattr(bg_launcher, "handoff_timeout", _timeout)
    return tracked


def _assert_exited(processes: list[psutil.Process], timeout: float = 15.0) -> None:
    """Assert every process exits within *timeout*, tolerating asynchronous exit."""
    _, alive = psutil.wait_procs(processes, timeout=timeout)
    assert not alive, f"still running: {alive}"


def _cleanup_test_processes(
    state: Path, started_at: float, tracked: dict[str, psutil.Process]
) -> None:
    """Kill any process this test started, never one that merely reuses its PID."""
    processes = list(tracked.values())
    pids = list(_invocations(state))
    for name in ("wrapper-pid", "child-pid"):
        with contextlib.suppress(OSError, ValueError):
            pids.append(_read_pid(state / name))
    for pid in pids:
        if any(p.pid == pid for p in processes):
            continue
        with contextlib.suppress(psutil.Error):
            process = psutil.Process(pid)
            if process.create_time() >= started_at - 5:
                processes.append(process)
    for process in processes:
        with contextlib.suppress(psutil.Error):
            try:
                process.wait(timeout=3)
            except psutil.TimeoutExpired:
                if process.status() != psutil.STATUS_ZOMBIE:
                    process.kill()
                    process.wait(timeout=3)


class TestLaunchViaFakeHelper:
    def test_success_is_not_returned_until_the_helper_exits(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, state = _install_fake_helper(
            tmp_path,
            monkeypatch,
            """
            respond({"version": 2, "ok": True, "launch": launch})
            sys.stdout.close()
            time.sleep(1.5)
            (state / "exiting").write_text("1")
            """,
        )
        start = time.monotonic()
        launch = _via_helper(tmp_path)
        elapsed = time.monotonic() - start

        assert elapsed >= 1.5
        assert (state / "exiting").exists()
        assert launch.run_id == _RUN_ID
        assert launch.workflow_started is False
        assert launch.still_running is True
        assert launch.run_record_written is False
        assert _invocations(state) and len(_invocations(state)) == 1

    def test_helper_stderr_stays_visible(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        _install_fake_helper(
            tmp_path,
            monkeypatch,
            """
            sys.stderr.write("warning: parent shell forbids Windows job breakaway\\n")
            sys.stderr.flush()
            respond({"version": 2, "ok": True, "launch": launch})
            """,
        )
        _via_helper(tmp_path)
        captured = capfd.readouterr()
        assert "forbids Windows job breakaway" in captured.err
        assert "run_record_written" not in captured.out

    def test_reported_launch_error_is_raised_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, state = _install_fake_helper(
            tmp_path,
            monkeypatch,
            """
            respond({"version": 2, "ok": False, "error": "Dashboard did not start within 15s"})
            sys.exit(1)
            """,
        )
        with pytest.raises(RuntimeError, match="Dashboard did not start") as excinfo:
            _via_helper(tmp_path)
        assert not isinstance(excinfo.value, BackgroundLaunchUnconfirmedError)
        assert len(_invocations(state)) == 1

    @pytest.mark.parametrize(
        "body",
        [
            "sys.exit(3)",
            "raise RuntimeError('crashed before responding')",
            'sys.stdout.write(\'{"version": 2, "ok": tr\'); sys.exit(0)',
            "respond({'version': 2, 'ok': True, 'launch': launch}); sys.exit(4)",
            "launch['run_id'] = 'ffffffff'; respond({'version': 2, 'ok': True, 'launch': launch})",
        ],
        ids=["exit-code", "crash", "truncated", "nonzero-after-success", "mismatched-id"],
    )
    def test_untrustworthy_helper_is_unconfirmed_without_retry_or_cleanup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
    ) -> None:
        _, state = _install_fake_helper(tmp_path, monkeypatch, body)
        _write_live_record()

        with pytest.raises(BackgroundLaunchUnconfirmedError) as excinfo:
            _via_helper(tmp_path)

        assert excinfo.value.run_id == _RUN_ID
        assert excinfo.value.web_port == _PORT
        assert len(_invocations(state)) == 1
        assert read_run_record(_RUN_ID) is not None

    def test_watchdog_kills_and_reaps_a_hung_helper(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The helper always exits; on Windows its pending workflow dies with it,
        while POSIX leaves the workflow (in its own session) running."""
        state = _install_tree_scripts(tmp_path, monkeypatch, wrapped=False)
        tracked = _gate_watchdog_on_readiness(monkeypatch, state, ("child-pid",))
        _write_live_record()
        started_at = time.time()

        try:
            start = time.monotonic()
            with pytest.raises(BackgroundLaunchUnconfirmedError, match="did not finish within 2"):
                _via_helper(tmp_path)
            assert time.monotonic() - start < 120

            assert len(_invocations(state)) == 1
            _assert_exited([tracked["helper"]])
            assert read_run_record(_RUN_ID) is not None

            child = tracked["child"]
            if sys.platform == "win32":
                _assert_exited([child])
                (state / "release").write_text("go")
                assert not (state / "completed").exists()
            else:
                assert child.is_running()
                assert child.status() != psutil.STATUS_ZOMBIE
                assert not (state / "completed").exists()

                (state / "release").write_text("go")
                _wait_until(lambda: (state / "completed").exists(), 10)
                assert (state / "completed").read_text() == "done"
        finally:
            (state / "release").write_text("go")
            _cleanup_test_processes(state, started_at, tracked)

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows helper-tree cleanup")
    def test_windows_watchdog_kills_a_trampoline_chain_and_its_detached_child(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Explicit wrapper -> helper -> detached child chain, independent of
        whether this environment's ``sys.executable`` is a venv trampoline."""
        state = _install_tree_scripts(tmp_path, monkeypatch, wrapped=True)
        tracked = _gate_watchdog_on_readiness(monkeypatch, state, ("wrapper-pid", "child-pid"))
        _write_live_record()
        started_at = time.time()

        try:
            with pytest.raises(BackgroundLaunchUnconfirmedError) as excinfo:
                _via_helper(tmp_path)

            assert "did not finish within 2" in excinfo.value.reason
            assert "process tree kill" in excinfo.value.reason
            assert len(_invocations(state)) == 1
            assert tracked["wrapper"].pid != tracked["helper"].pid
            _assert_exited([tracked["wrapper"], tracked["helper"], tracked["child"]])
            (state / "release").write_text("go")
            assert not (state / "completed").exists()
            assert read_run_record(_RUN_ID) is not None
        finally:
            (state / "release").write_text("go")
            _cleanup_test_processes(state, started_at, tracked)

    def test_helper_that_cannot_start_is_a_plain_launch_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            bg_launcher, "helper_argv", lambda: [str(tmp_path / "missing-interpreter")]
        )
        with pytest.raises(RuntimeError, match="Failed to start background launch helper") as ei:
            _via_helper(tmp_path)
        assert not isinstance(ei.value, BackgroundLaunchUnconfirmedError)


_TASKKILL_ARGV = ["taskkill", "/PID", "1234", "/T", "/F"]
_PLATFORMS = pytest.mark.parametrize("platform", ["linux", "win32"])


def _on_platform(platform: str) -> Any:
    """Patch ``sys.platform`` (this package's convention) to pick a cleanup policy."""
    return patch.object(bg_launcher.sys, "platform", platform)


def _assert_cleanup_policy(tree_kill: Mock, platform: str) -> None:
    if platform == "win32":
        tree_kill.assert_called_once()
        assert tree_kill.call_args.args[0] == _TASKKILL_ARGV
    else:
        tree_kill.assert_not_called()


class TestHelperCleanup:
    @pytest.fixture(autouse=True)
    def tree_kill(self) -> Any:
        """Never run a real ``taskkill`` against the fabricated PID 1234."""
        with patch.object(
            bg_launcher.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(_TASKKILL_ARGV, 0),
        ) as run:
            yield run

    @_PLATFORMS
    def test_failed_kill_is_reported_even_when_reaping_succeeds(
        self, platform: str, tree_kill: Mock, caplog: pytest.LogCaptureFixture
    ) -> None:
        helper = Mock(pid=1234)
        helper.kill.side_effect = PermissionError("kill denied")

        with _on_platform(platform):
            outcome = bg_launcher._kill_and_reap(helper, run_id=_RUN_ID)

        assert outcome.confirmed
        assert "kill failed: PermissionError: kill denied" in outcome.diagnostic
        assert "1234" in caplog.text
        assert _RUN_ID in caplog.text
        helper.communicate.assert_called_once_with(timeout=bg_launcher._REAP_AFTER_KILL_SECONDS)
        _assert_cleanup_policy(tree_kill, platform)

    @_PLATFORMS
    def test_failed_pipe_draining_still_attempts_bounded_wait(
        self, platform: str, tree_kill: Mock, caplog: pytest.LogCaptureFixture
    ) -> None:
        helper = Mock(pid=1234)
        helper.communicate.side_effect = OSError("pipe broken")

        with _on_platform(platform):
            outcome = bg_launcher._kill_and_reap(helper, run_id=_RUN_ID)

        assert outcome.confirmed
        helper.wait.assert_called_once_with(timeout=bg_launcher._REAP_AFTER_KILL_SECONDS)
        assert "pipe draining failed: OSError: pipe broken" in outcome.diagnostic
        assert "1234" in caplog.text
        assert _RUN_ID in caplog.text
        _assert_cleanup_policy(tree_kill, platform)

    @_PLATFORMS
    @pytest.mark.parametrize("already_exited", [False, True])
    def test_only_confirmed_already_exited_races_are_ignored(
        self, platform: str, already_exited: bool, caplog: pytest.LogCaptureFixture
    ) -> None:
        helper = Mock(pid=1234)
        helper.kill.side_effect = ProcessLookupError("already gone")
        if not already_exited:
            helper.communicate.side_effect = subprocess.TimeoutExpired("helper", 10)
            helper.wait.side_effect = subprocess.TimeoutExpired("helper", 10)

        with _on_platform(platform):
            outcome = bg_launcher._kill_and_reap(helper, run_id=_RUN_ID)

        assert outcome.confirmed is already_exited
        if already_exited:
            assert "failed" not in outcome.diagnostic
            assert not caplog.records
        else:
            assert "cleanup UNRESOLVED" in outcome.diagnostic
            assert "kill failed: ProcessLookupError" in outcome.diagnostic
            assert "reaping failed: TimeoutExpired" in outcome.diagnostic
            assert "1234" in caplog.text
            assert _RUN_ID in caplog.text

    def test_posix_kills_only_the_helper(
        self, tree_kill: Mock, caplog: pytest.LogCaptureFixture
    ) -> None:
        helper = Mock(pid=1234)

        with _on_platform("linux"):
            outcome = bg_launcher._kill_and_reap(helper, run_id=_RUN_ID)

        tree_kill.assert_not_called()
        helper.kill.assert_called_once_with()
        assert outcome.confirmed
        assert outcome.diagnostic == (
            f"Launch helper PID 1234 (run_id={_RUN_ID}): exit and reaping confirmed"
        )
        assert not caplog.records

    def test_windows_kills_the_tree_before_the_direct_handle(
        self, tree_kill: Mock, caplog: pytest.LogCaptureFixture
    ) -> None:
        order: list[str] = []
        helper = Mock(pid=1234)
        tree_kill.side_effect = lambda *a, **k: (
            order.append("taskkill") or subprocess.CompletedProcess(_TASKKILL_ARGV, 0)
        )
        helper.kill.side_effect = lambda: order.append("kill")
        helper.communicate.side_effect = lambda **k: order.append("communicate") or (b"", None)

        with _on_platform("win32"):
            outcome = bg_launcher._kill_and_reap(helper, run_id=_RUN_ID)

        assert order == ["taskkill", "kill", "communicate"]
        tree_kill.assert_called_once_with(
            _TASKKILL_ARGV,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=bg_launcher._WINDOWS_TREE_KILL_TIMEOUT_SECONDS,
            check=False,
        )
        assert bg_launcher._WINDOWS_TREE_KILL_TIMEOUT_SECONDS == 5.0
        assert outcome.confirmed
        assert "exit and reaping confirmed; process tree kill succeeded" in outcome.diagnostic
        assert not caplog.records

    @pytest.mark.parametrize(
        ("output", "expected"),
        [
            (b"ERROR: Access denied for PID 5678.\r\n", "ERROR: Access denied for PID 5678."),
            (b"ERROR: \xff PID 5678", "ERROR: \ufffd PID 5678"),
            (b"x" * 2048, "x" * 1024 + " [truncated]"),
        ],
        ids=["access-denied", "non-utf8", "truncated"],
    )
    def test_windows_tree_kill_includes_bounded_failure_output(
        self, tree_kill: Mock, output: bytes, expected: str
    ) -> None:
        tree_kill.return_value = subprocess.CompletedProcess(_TASKKILL_ARGV, 1, stdout=output)
        helper = Mock(pid=1234)

        with _on_platform("win32"):
            outcome = bg_launcher._kill_and_reap(helper, run_id=_RUN_ID)

        assert outcome.diagnostic.endswith(f"tree kill exited with code 1: {expected}")
        helper.kill.assert_called_once_with()
        helper.communicate.assert_called_once_with(timeout=bg_launcher._REAP_AFTER_KILL_SECONDS)
        assert tree_kill.call_args.kwargs["timeout"] == 5.0

    @pytest.mark.parametrize(
        ("tree_result", "expected"),
        [
            (subprocess.CompletedProcess(_TASKKILL_ARGV, 128), "tree kill exited with code 128"),
            (subprocess.TimeoutExpired(_TASKKILL_ARGV, 5), "tree kill timed out after 5 seconds"),
            (
                FileNotFoundError(2, "taskkill not found"),
                "tree kill failed: FileNotFoundError",
            ),
            (PermissionError(13, "Access is denied"), "tree kill failed: PermissionError"),
        ],
        ids=["nonzero", "timeout", "missing-command", "access-denied"],
    )
    def test_windows_tree_kill_failure_is_reported_and_cleanup_continues(
        self,
        tree_kill: Mock,
        tree_result: Any,
        expected: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        if isinstance(tree_result, BaseException):
            tree_kill.side_effect = tree_result
        else:
            tree_kill.return_value = tree_result
        helper = Mock(pid=1234)

        with _on_platform("win32"):
            outcome = bg_launcher._kill_and_reap(helper, run_id=_RUN_ID)

        helper.kill.assert_called_once_with()
        helper.communicate.assert_called_once_with(timeout=bg_launcher._REAP_AFTER_KILL_SECONDS)
        # Reaping the direct helper does not stand in for whole-tree success.
        assert outcome.confirmed
        assert "exit and reaping confirmed; process tree kill UNRESOLVED" in outcome.diagnostic
        assert expected in outcome.diagnostic
        assert "UNRESOLVED" in caplog.text
        assert "1234" in caplog.text
        assert _RUN_ID in caplog.text

    def test_windows_tree_kill_failure_still_reaches_bounded_wait(
        self, tree_kill: Mock, caplog: pytest.LogCaptureFixture
    ) -> None:
        tree_kill.side_effect = subprocess.TimeoutExpired(_TASKKILL_ARGV, 5)
        helper = Mock(pid=1234)
        helper.kill.side_effect = PermissionError("kill denied")
        helper.communicate.side_effect = OSError("pipe broken")
        helper.wait.side_effect = subprocess.TimeoutExpired("helper", 10)

        with _on_platform("win32"):
            outcome = bg_launcher._kill_and_reap(helper, run_id=_RUN_ID)

        assert not outcome.confirmed
        helper.wait.assert_called_once_with(timeout=bg_launcher._REAP_AFTER_KILL_SECONDS)
        for part in (
            "cleanup UNRESOLVED; process tree kill UNRESOLVED",
            "kill failed: PermissionError",
            "tree kill timed out",
            "pipe draining failed: OSError",
            "reaping failed: TimeoutExpired",
        ):
            assert part in outcome.diagnostic
        assert "cleanup UNRESOLVED" in caplog.text

    def test_windows_tree_kill_success_does_not_confirm_an_unreaped_helper(
        self, tree_kill: Mock
    ) -> None:
        helper = Mock(pid=1234)
        helper.communicate.side_effect = subprocess.TimeoutExpired("helper", 10)
        helper.wait.side_effect = subprocess.TimeoutExpired("helper", 10)

        with _on_platform("win32"):
            outcome = bg_launcher._kill_and_reap(helper, run_id=_RUN_ID)

        tree_kill.assert_called_once()
        assert not outcome.confirmed
        assert "cleanup UNRESOLVED; process tree kill succeeded" in outcome.diagnostic

    @_PLATFORMS
    def test_watchdog_reports_failed_kill_and_reap_timeout(
        self, platform: str, tree_kill: Mock, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        helper = Mock(pid=1234)
        helper.kill.side_effect = PermissionError("kill denied")
        helper.communicate.side_effect = subprocess.TimeoutExpired("helper", 2)
        helper.wait.side_effect = subprocess.TimeoutExpired("helper", 10)
        _write_live_record()

        with (
            _on_platform(platform),
            patch.object(bg_launcher.subprocess, "Popen", return_value=helper) as spawn,
            pytest.raises(BackgroundLaunchUnconfirmedError) as excinfo,
        ):
            _via_helper(tmp_path)

        reason = excinfo.value.reason
        assert "did not finish within 2" in reason
        assert "1234" in reason
        assert _RUN_ID in reason
        assert "cleanup UNRESOLVED" in reason
        assert "kill failed: PermissionError: kill denied" in reason
        assert "reaping failed: TimeoutExpired" in reason
        assert "cleanup UNRESOLVED" in caplog.text
        helper.wait.assert_called_once_with(timeout=bg_launcher._REAP_AFTER_KILL_SECONDS)
        spawn.assert_called_once()
        assert read_run_record(_RUN_ID) is not None
        _assert_cleanup_policy(tree_kill, platform)

    @_PLATFORMS
    @pytest.mark.parametrize("error_type", [BrokenPipeError, OSError, ValueError])
    @pytest.mark.parametrize("cleanup_confirmed", [False, True])
    def test_communication_errors_are_unconfirmed_with_cause_and_cleanup(
        self,
        platform: str,
        tree_kill: Mock,
        tmp_path: Path,
        error_type: type[Exception],
        cleanup_confirmed: bool,
    ) -> None:
        error = error_type("communication failed")
        helper = Mock(pid=1234)
        helper.communicate.side_effect = [error, OSError("drain failed")]
        if not cleanup_confirmed:
            helper.wait.side_effect = subprocess.TimeoutExpired("helper", 10)
        _write_live_record()

        with (
            _on_platform(platform),
            patch.object(bg_launcher.subprocess, "Popen", return_value=helper) as spawn,
            pytest.raises(BackgroundLaunchUnconfirmedError) as excinfo,
        ):
            _via_helper(tmp_path)

        assert excinfo.value.__cause__ is error
        assert excinfo.value.run_id == _RUN_ID
        assert excinfo.value.web_port == _PORT
        assert "communication failed" in excinfo.value.reason
        assert "1234" in excinfo.value.reason
        expected = "exit and reaping confirmed" if cleanup_confirmed else "cleanup UNRESOLVED"
        assert expected in excinfo.value.reason
        helper.kill.assert_called_once()
        helper.wait.assert_called_once_with(timeout=bg_launcher._REAP_AFTER_KILL_SECONDS)
        spawn.assert_called_once()
        assert read_run_record(_RUN_ID) is not None
        _assert_cleanup_policy(tree_kill, platform)

    @_PLATFORMS
    @pytest.mark.parametrize("error", [KeyboardInterrupt(), SystemExit(7), CancelledError()])
    def test_base_exceptions_preserve_identity_and_emit_recovery_diagnostics(
        self,
        platform: str,
        tree_kill: Mock,
        tmp_path: Path,
        error: BaseException,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        helper = Mock(pid=1234)
        helper.communicate.side_effect = [error, (b"", None)]

        with (
            _on_platform(platform),
            patch.object(bg_launcher.subprocess, "Popen", return_value=helper),
            pytest.raises(type(error)) as excinfo,
        ):
            _via_helper(tmp_path)

        assert excinfo.value is error
        helper.kill.assert_called_once()
        assert "1234" in caplog.text
        assert _RUN_ID in caplog.text
        assert "exit and reaping confirmed" in caplog.text
        assert "may still be running" in caplog.text
        assert f"conductor stop --run-id {_RUN_ID}" in caplog.text
        _assert_cleanup_policy(tree_kill, platform)
        if platform == "win32":
            assert "process tree kill succeeded" in caplog.text

    @pytest.mark.parametrize("caller", ["watchdog", "communication-error", "interruption"])
    @pytest.mark.parametrize("interrupt_again", [False, True])
    def test_tree_cleanup_interruption_defers_to_cleanup_and_recovery_logging(
        self,
        tree_kill: Mock,
        tmp_path: Path,
        caller: str,
        interrupt_again: bool,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        failure: BaseException = {
            "watchdog": subprocess.TimeoutExpired("helper", 2),
            "communication-error": BrokenPipeError("pipe"),
            "interruption": KeyboardInterrupt("handoff"),
        }[caller]
        cleanup_interruption = KeyboardInterrupt("tree cleanup")
        tree_kill.side_effect = cleanup_interruption
        helper = Mock(pid=1234)
        helper.communicate.side_effect = [
            failure,
            KeyboardInterrupt("drain") if interrupt_again else (b"", None),
        ]
        if interrupt_again:
            helper.kill.side_effect = KeyboardInterrupt("direct kill")
            helper.wait.side_effect = KeyboardInterrupt("wait")

        with (
            _on_platform("win32"),
            patch.object(bg_launcher.subprocess, "Popen", return_value=helper),
            pytest.raises(KeyboardInterrupt) as excinfo,
        ):
            _via_helper(tmp_path)

        expected = failure if caller == "interruption" else cleanup_interruption
        assert excinfo.value is expected
        if caller != "interruption":
            assert excinfo.value.__cause__ is failure
        helper.kill.assert_called_once_with()
        assert helper.communicate.call_count == 2
        assert helper.communicate.call_args.kwargs == {
            "timeout": bg_launcher._REAP_AFTER_KILL_SECONDS
        }
        if interrupt_again:
            helper.wait.assert_called_once_with(timeout=bg_launcher._REAP_AFTER_KILL_SECONDS)
        assert "process tree kill UNRESOLVED" in caplog.text
        assert "tree kill interrupted: KeyboardInterrupt: tree cleanup" in caplog.text
        assert "1234" in caplog.text
        assert _RUN_ID in caplog.text
        assert "may still be running" in caplog.text
        assert f"conductor stop --run-id {_RUN_ID}" in caplog.text

    @pytest.mark.parametrize("caller", ["watchdog", "communication-error", "interruption"])
    def test_every_failure_path_kills_the_windows_tree_first(
        self, tree_kill: Mock, tmp_path: Path, caller: str
    ) -> None:
        order: list[str] = []
        tree_kill.side_effect = lambda *a, **k: (
            order.append("taskkill") or subprocess.CompletedProcess(_TASKKILL_ARGV, 0)
        )
        helper = Mock(pid=1234)
        helper.kill.side_effect = lambda: order.append("kill")
        failure: BaseException = {
            "watchdog": subprocess.TimeoutExpired("helper", 2),
            "communication-error": BrokenPipeError("pipe"),
            "interruption": KeyboardInterrupt(),
        }[caller]
        helper.communicate.side_effect = [failure, (b"", None)]

        with (
            _on_platform("win32"),
            patch.object(bg_launcher.subprocess, "Popen", return_value=helper),
            pytest.raises((BackgroundLaunchUnconfirmedError, KeyboardInterrupt)),
        ):
            _via_helper(tmp_path)

        assert order == ["taskkill", "kill"]
        tree_kill.assert_called_once()
        assert tree_kill.call_args.args[0] == _TASKKILL_ARGV


class TestHandoffTimeout:
    def test_exceeds_every_readiness_budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CONDUCTOR_WEB_BG_START_TIMEOUT", "45")
        timeout = bg_launcher.handoff_timeout()
        assert timeout is not None
        # dashboard (15) + run record (15 + 1s re-probe) + start probe (45)
        assert timeout > 15 + 16 + 45 + 20

    def test_default_start_timeout(self) -> None:
        timeout = bg_launcher.handoff_timeout()
        assert timeout is not None
        assert timeout > 15 + 16 + bg_runner._START_TIMEOUT_DEFAULT

    @pytest.mark.parametrize("value", ["inf", "nan"])
    def test_nonfinite_start_timeout_disables_the_watchdog(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        monkeypatch.setenv("CONDUCTOR_WEB_BG_START_TIMEOUT", value)
        assert bg_launcher.handoff_timeout() is None

    def test_watchdog_tracks_shared_readiness_budgets(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        before = bg_launcher.handoff_timeout()
        assert before is not None
        monkeypatch.setattr(
            bg_runner, "_DASHBOARD_WAIT_SECONDS", bg_runner._DASHBOARD_WAIT_SECONDS + 1
        )
        monkeypatch.setattr(
            bg_runner, "_RUN_RECORD_WAIT_SECONDS", bg_runner._RUN_RECORD_WAIT_SECONDS + 2
        )
        monkeypatch.setattr(
            bg_runner, "_RUN_RECORD_REPROBE_SECONDS", bg_runner._RUN_RECORD_REPROBE_SECONDS + 3
        )
        assert bg_launcher.handoff_timeout() == before + 6


class TestHelperArgv:
    def test_runs_this_interpreter_in_safe_path_mode(self) -> None:
        assert bg_launcher.helper_argv() == [
            sys.executable,
            "-P",
            "-m",
            "conductor.cli.bg_launcher",
        ]


class TestHelperEnvironment:
    @pytest.mark.parametrize("inherited", [None, "0", "1"])
    def test_helper_gets_an_inherited_copy_with_utf8_forced(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inherited: str | None
    ) -> None:
        if inherited is None:
            monkeypatch.delenv("PYTHONUTF8", raising=False)
        else:
            monkeypatch.setenv("PYTHONUTF8", inherited)
        monkeypatch.setenv("CONDUCTOR_TEST_INHERITED", "kept ✓")
        before = dict(os.environ)
        helper = Mock(pid=1234, returncode=0)
        helper.communicate.return_value = (_success_bytes(_launch(tmp_path)), None)

        with patch.object(bg_launcher.subprocess, "Popen", return_value=helper) as spawn:
            launch = _via_helper(tmp_path)

        assert launch.run_id == _RUN_ID
        spawn.assert_called_once()
        assert spawn.call_args.args == (bg_launcher.helper_argv(),)
        kwargs = spawn.call_args.kwargs
        assert kwargs["stdin"] is subprocess.PIPE
        assert kwargs["stdout"] is subprocess.PIPE
        assert kwargs["stderr"] is None
        assert kwargs["close_fds"] is True
        assert "cwd" not in kwargs
        assert "shell" not in kwargs
        env = kwargs["env"]
        assert env is not os.environ
        assert env["PYTHONUTF8"] == "1"
        assert env["CONDUCTOR_TEST_INHERITED"] == "kept ✓"
        assert {k: v for k, v in env.items() if k != "PYTHONUTF8"} == {
            k: v for k, v in before.items() if k != "PYTHONUTF8"
        }
        assert dict(os.environ) == before

    def test_real_helper_process_runs_in_utf8_mode(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.delenv("PYTHONIOENCODING", raising=False)
        monkeypatch.setenv("PYTHONUTF8", "0")
        _, state = _install_fake_helper(
            tmp_path,
            monkeypatch,
            """
            (state / "utf8-mode").write_text(str(sys.flags.utf8_mode), encoding="utf-8")
            sys.stderr.write("helper warning for naïve café ✓\\n")
            sys.stderr.flush()
            respond({"version": 2, "ok": True, "launch": launch})
            """,
        )
        _via_helper(tmp_path)

        assert (state / "utf8-mode").read_text(encoding="utf-8") == "1"
        assert "helper warning for naïve café ✓" in capfd.readouterr().err
        assert os.environ["PYTHONUTF8"] == "0"


# ---------------------------------------------------------------------------
# The real helper module
# ---------------------------------------------------------------------------


def _real_launch(
    tmp_path: Path, cmd: list[str], *, cwd: Path | None = None, run_id: str = _RUN_ID
) -> BackgroundLaunch:
    return bg_launcher.launch_via_helper(
        cmd=cmd,
        web_port=bg_runner._find_free_port(),
        pid_workflow_ref=tmp_path / "wörk flow ✓.yaml",
        run_id=run_id,
        cwd=cwd,
    )


class TestRealHelper:
    def test_clean_early_exit_reports_not_running(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The child's redirected stdout must encode this cwd without help.
        monkeypatch.delenv("PYTHONIOENCODING", raising=False)
        cwd = tmp_path / "launch dir ü ✓"
        cwd.mkdir()
        launch = _real_launch(
            tmp_path,
            [sys.executable, "-c", "import os, sys; sys.stdout.write(os.getcwd())"],
            cwd=cwd,
        )

        assert launch.run_id == _RUN_ID
        assert launch.still_running is False
        assert launch.workflow_started is True
        assert launch.stdout_log.exists()
        assert _RUN_ID in launch.stdout_log.name
        assert Path(launch.stdout_log.read_text(encoding="utf-8")).resolve() == cwd.resolve()

    def test_nonzero_early_exit_is_the_existing_launch_error(self, tmp_path: Path) -> None:
        with pytest.raises(RuntimeError, match="exited immediately with code 3") as excinfo:
            _real_launch(
                tmp_path,
                [sys.executable, "-c", "import sys; sys.stderr.write('boom-668'); sys.exit(3)"],
            )
        assert not isinstance(excinfo.value, BackgroundLaunchUnconfirmedError)
        assert "boom-668" in str(excinfo.value)

    def test_unicode_stdio_reaches_the_capture_logs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _isolated_env: Path
    ) -> None:
        monkeypatch.delenv("PYTHONIOENCODING", raising=False)
        monkeypatch.setenv("PYTHONUTF8", "0")
        script = (
            "import sys; "
            "print('out naïve café ✓ ' + str(sys.flags.utf8_mode)); "
            "sys.stderr.write('boom-674 naïve café ✓\\n'); "
            "sys.exit(3)"
        )
        with pytest.raises(RuntimeError, match="exited immediately with code 3") as excinfo:
            _real_launch(tmp_path, [sys.executable, "-c", script])

        assert not isinstance(excinfo.value, BackgroundLaunchUnconfirmedError)
        assert "boom-674 naïve café ✓" in str(excinfo.value)
        # The helper subprocess resolves the isolated TMPDIR afresh.
        stdout_logs = list((_isolated_env / "conductor").glob(f"*{_RUN_ID}.bg.stdout.log"))
        assert len(stdout_logs) == 1
        assert stdout_logs[0].read_text(encoding="utf-8") == "out naïve café ✓ 1\n"

    def test_live_workflow_does_not_hold_the_response_pipe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A workflow that outlives the handoff must not keep the helper's
        stdout open: if it did, the launcher would block until the watchdog
        instead of returning as soon as the helper exits."""
        monkeypatch.setenv("CONDUCTOR_WEB_BG_START_TIMEOUT", "0")
        monkeypatch.setattr(bg_launcher, "handoff_timeout", lambda: 45.0)
        release = tmp_path / "release"
        script = tmp_path / "fake_workflow.py"
        script.write_text(
            textwrap.dedent(
                """\
                import os, socket, sys, time
                from datetime import UTC, datetime
                from pathlib import Path
                from conductor.fleet.records import RunRecord, write_run_record

                port = int(os.environ["CONDUCTOR_WEB_PORT"])
                server = socket.create_server(("127.0.0.1", port))
                write_run_record(RunRecord(
                    run_id=os.environ["CONDUCTOR_RUN_ID"],
                    pid=os.getpid(),
                    workflow_path="wf.yaml",
                    workflow_name="wf",
                    started_at=datetime.now(UTC).isoformat(),
                    event_log_path="",
                    port=port,
                    mode="bg",
                    checkpoint_dir=None,
                ))
                print("fake-workflow-stdout", flush=True)
                print("fake-workflow-stderr", file=sys.stderr, flush=True)
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline and not Path(sys.argv[1]).exists():
                    time.sleep(0.1)
                """
            ),
            encoding="utf-8",
        )

        from conductor.cli.pid import is_process_alive, terminate_process

        workflow_pid: int | None = None
        try:
            start = time.monotonic()
            launch = _real_launch(tmp_path, [sys.executable, str(script), str(release)])
            elapsed = time.monotonic() - start

            record = read_run_record(_RUN_ID)
            assert record is not None
            workflow_pid = record.pid
            assert elapsed < 30
            assert launch.still_running is True
            assert launch.run_record_written is True
            assert is_process_alive(workflow_pid)
            assert "fake-workflow-stdout" in launch.stdout_log.read_text(encoding="utf-8")
            assert "fake-workflow-stderr" in launch.stderr_log.read_text(encoding="utf-8")
        finally:
            release.write_text("go")
            if workflow_pid is not None:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and is_process_alive(workflow_pid):
                    time.sleep(0.1)
                if is_process_alive(workflow_pid):
                    terminate_process(workflow_pid, timeout=5.0)


# ---------------------------------------------------------------------------
# Issue #678: protocol v2 (child environment, windowless, structured unconfirmed)
# ---------------------------------------------------------------------------


class TestProtocolV2:
    def test_env_and_windowless_round_trip_to_the_spawn(self, tmp_path: Path) -> None:
        captured: dict[str, Any] = {}

        def _fake_spawn(**kwargs: Any) -> BackgroundLaunch:
            captured.update(kwargs)
            return _launch(tmp_path)

        request = bg_launcher.encode_request(
            cmd=["x"],
            web_port=_PORT,
            pid_workflow_ref=Path("wf.yaml"),
            run_id=_RUN_ID,
            cwd=None,
            env_overrides={"SECRET_NAME": "välue"},
            windowless=True,
        )
        request.decode("ascii")
        with patch.object(bg_runner, "_spawn_bg_child", side_effect=_fake_spawn):
            exit_code, _ = bg_launcher.handle_request(request)
        assert exit_code == 0
        assert captured["env_overrides"] == {"SECRET_NAME": "välue"}
        assert captured["windowless"] is True

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("env", {"A=B": "x"}),
            ("env", {"": "x"}),
            ("env", {"A": 1}),
            ("env", ["A"]),
            ("windowless", "yes"),
        ],
    )
    def test_invalid_v2_fields_are_rejected(self, field: str, value: Any) -> None:
        payload = json.loads(
            bg_launcher.encode_request(
                cmd=["x"], web_port=_PORT, pid_workflow_ref=Path("w"), run_id=_RUN_ID, cwd=None
            )
        )
        payload[field] = value
        with patch.object(bg_runner, "_spawn_bg_child") as mock_spawn:
            exit_code, response = bg_launcher.handle_request(json.dumps(payload).encode())
        mock_spawn.assert_not_called()
        assert exit_code == 1 and json.loads(response)["ok"] is False

    def test_surviving_child_round_trips_as_structured_unconfirmed(self) -> None:
        error = BackgroundLaunchUnconfirmedError(
            run_id=_RUN_ID,
            web_port=_PORT,
            reason="Dashboard did not start; WARNING: could not confirm termination of PID(s) 77",
            log_pattern="x",
            surviving_pids=(77,),
            child_pid=77,
        )
        request = bg_launcher.encode_request(
            cmd=["x"], web_port=_PORT, pid_workflow_ref=Path("w"), run_id=_RUN_ID, cwd=None
        )
        with patch.object(bg_runner, "_spawn_bg_child", side_effect=error):
            exit_code, response = bg_launcher.handle_request(request)
        assert exit_code == bg_launcher._EXIT_UNCONFIRMED
        with pytest.raises(BackgroundLaunchUnconfirmedError) as excinfo:
            bg_launcher.interpret_response(
                response, exit_code, run_id=_RUN_ID, web_port=_PORT, helper_pid=555
            )
        got = excinfo.value
        assert got.surviving_pids == (77,) and got.child_pid == 77
        assert got.helper_pid == 555 and got.helper_reaped is True
        assert "could not confirm termination" in got.reason

    @pytest.mark.parametrize(
        "unconfirmed",
        [
            {"run_id": "ffffffff", "web_port": _PORT, "reason": "r", "surviving_pids": []},
            {"run_id": _RUN_ID, "web_port": _PORT, "reason": "r", "surviving_pids": [0]},
            {"run_id": _RUN_ID, "web_port": _PORT, "reason": 1, "surviving_pids": []},
            "nope",
        ],
    )
    def test_malformed_unconfirmed_is_still_unconfirmed(self, unconfirmed: Any) -> None:
        raw = json.dumps(
            {"version": bg_launcher.PROTOCOL_VERSION, "ok": False, "unconfirmed": unconfirmed}
        ).encode()
        with pytest.raises(BackgroundLaunchUnconfirmedError) as excinfo:
            bg_launcher.interpret_response(
                raw, bg_launcher._EXIT_UNCONFIRMED, run_id=_RUN_ID, web_port=_PORT
            )
        assert excinfo.value.surviving_pids == ()

    def test_helper_argv_uses_the_selected_interpreter(self) -> None:
        assert bg_launcher.helper_argv("/opt/py/python.exe")[:2] == ["/opt/py/python.exe", "-P"]
        assert bg_launcher.helper_argv()[0] == sys.executable


class TestHelperSpawnOptions:
    def _run(self, tmp_path: Path, **kwargs: Any) -> tuple[list[Any], dict[str, Any]]:
        captured: dict[str, Any] = {}

        class _FakeHelper:
            pid = 4321
            returncode = 0

            def communicate(self, request: bytes, timeout: Any = None) -> tuple[bytes, bytes]:
                captured["request"] = json.loads(request)
                return _success_bytes(_launch(tmp_path)), b"conductor: WARNING: breakaway denied\n"

        def _popen(args: list[Any], **popen_kwargs: Any) -> _FakeHelper:
            captured["args"] = args
            captured.update(popen_kwargs)
            return _FakeHelper()

        with patch.object(bg_launcher.subprocess, "Popen", side_effect=_popen):
            bg_launcher.launch_via_helper(
                cmd=["x"],
                web_port=_PORT,
                pid_workflow_ref=tmp_path / "wf.yaml",
                run_id=_RUN_ID,
                cwd=None,
                **kwargs,
            )
        return captured["args"], captured

    def test_default_inherits_stderr_and_adds_nothing(self, tmp_path: Path) -> None:
        args, captured = self._run(tmp_path)
        assert args[0] == sys.executable
        assert captured["stderr"] is None
        assert captured["creationflags"] == 0
        assert captured["request"]["env"] == {} and captured["request"]["windowless"] is False
        assert captured["env"].get("SERVICE_SECRET") is None

    def test_windowless_launch_captures_and_logs_helper_stderr(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(bg_launcher.sys, "platform", "win32")
        with caplog.at_level("WARNING", logger="conductor.cli.bg_launcher"):
            args, captured = self._run(
                tmp_path,
                interpreter="C:\\py\\python.exe",
                windowless=True,
                env_overrides={"SERVICE_SECRET": "s"},
            )
        assert args[0] == "C:\\py\\python.exe"
        assert captured["stderr"] is subprocess.PIPE
        assert captured["creationflags"] == bg_runner._CREATE_NO_WINDOW
        assert captured["request"]["env"] == {"SERVICE_SECRET": "s"}
        assert "SERVICE_SECRET" not in captured["env"]
        assert "breakaway denied" in caplog.text

    def test_pythonw_without_stderr_still_has_a_usable_stderr(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(bg_launcher.sys, "stderr", None)
        _, captured = self._run(tmp_path)
        assert captured["stderr"] is subprocess.PIPE
