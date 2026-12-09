"""``conductor service`` command surface (service manager and runs are faked)."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from conductor.cli import service as service_cli
from conductor.cli.app import app
from conductor.fleet.records import run_records_dir
from conductor.service.config import DEFAULT_CONFIG_TEMPLATE, config_path, service_dir
from conductor.service.lock import LOCK_FILE_NAME, ServiceLock
from conductor.service.platforms import InstallSpec, ManagerStatus
from conductor.service.state import (
    MonitorState,
    PendingLaunch,
    ServiceState,
    StateStore,
)
from conductor.service.supervisor import Inventory

runner = CliRunner()
_WIDE = {"COLUMNS": "250"}


class FakeManager:
    name = "fake-manager"

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.installed = False
        self.enabled: bool | None = None
        self.home: Path | None = None
        self.spec: InstallSpec | None = None
        self.started: bool | None = None

    def status(self) -> ManagerStatus:
        self.calls.append("status")
        return ManagerStatus(
            manager=self.name,
            installed=self.installed,
            enabled=self.enabled,
            running=self.enabled,
            definition=None,
            registered_home=self.home,
        )

    def install(self, spec: InstallSpec, *, start: bool = True) -> None:
        self.calls.append("install")
        self.installed, self.enabled, self.home, self.spec = True, start, spec.home, spec
        self.started = start

    def start(self) -> None:
        self.calls.append("start")
        self.enabled = True

    def stop(self) -> None:
        self.calls.append("stop")
        self.enabled = False

    def uninstall(self) -> None:
        self.calls.append("uninstall")
        self.installed = False


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    logger = logging.getLogger("conductor")
    handlers, level = list(logger.handlers), logger.level
    monkeypatch.setenv("HOME", str(tmp_path / "user-home"))
    monkeypatch.setattr(
        "conductor.service.platforms.run_command",
        lambda args: pytest.fail(f"real service-manager command: {args}"),
    )
    yield
    for handler in list(logger.handlers):
        if handler not in handlers and getattr(handler, "_conductor_service", False):
            logger.removeHandler(handler)
            handler.close()
    logger.setLevel(level)


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> FakeManager:
    fake = FakeManager()
    monkeypatch.setattr("conductor.service.platforms.get_manager", lambda *a, **k: fake)
    return fake


@pytest.fixture
def home() -> Path:
    from conductor.service.config import conductor_home

    return conductor_home()


@pytest.fixture
def empty_inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "conductor.service.adapter.CliServiceAdapter.discover",
        lambda self, known=(): Inventory(runs=[]),
    )


class TestInstall:
    def test_creates_configuration_only_when_missing(
        self, manager: FakeManager, home: Path
    ) -> None:
        result = runner.invoke(app, ["service", "install"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert config_path(home).read_text() == DEFAULT_CONFIG_TEMPLATE
        assert manager.calls == ["status", "install"]
        assert manager.spec is not None and manager.spec.home == home

        config_path(home).write_text("monitors: {}\n# mine\n")
        result = runner.invoke(app, ["service", "install"], env=_WIDE)
        assert result.exit_code == 0
        assert config_path(home).read_text() == "monitors: {}\n# mine\n"

    def test_invalid_configuration_refuses_install(self, manager: FakeManager, home: Path) -> None:
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text("monitors:\n  a:\n    bogus: 1\n")
        result = runner.invoke(app, ["service", "install"], env=_WIDE)
        assert result.exit_code == 1
        assert "unknown field" in result.output
        assert "install" not in manager.calls

    def test_conflicting_home_requires_force(self, manager: FakeManager, tmp_path: Path) -> None:
        manager.installed, manager.home = True, tmp_path / "other-home"
        result = runner.invoke(app, ["service", "install"], env=_WIDE)
        assert result.exit_code == 1
        assert "supervises" in result.output
        assert "install" not in manager.calls
        result = runner.invoke(app, ["service", "install", "--force"], env=_WIDE)
        assert result.exit_code == 0
        assert "install" in manager.calls

    def test_unknown_registered_home_requires_explicit_force(self, manager: FakeManager) -> None:
        manager.installed, manager.home = True, None
        result = runner.invoke(app, ["service", "install"], env=_WIDE)
        assert result.exit_code == 1
        assert "home could not be determined" in result.output
        assert "install" not in manager.calls
        result = runner.invoke(app, ["service", "install", "--force"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "install" in manager.calls

    def test_default_install_starts_and_says_so(self, manager: FakeManager) -> None:
        result = runner.invoke(app, ["service", "install"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert manager.started is True
        text = " ".join(result.output.split())
        assert "Installed and started" in text
        assert "install script refreshes this registration" in text
        assert "Stop supervision before upgrading" not in text

    def test_no_start_registers_disabled_without_starting(
        self, manager: FakeManager, home: Path
    ) -> None:
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text("monitors: {}\n# mine\n")
        result = runner.invoke(app, ["service", "install", "--no-start"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert manager.calls == ["status", "install"]
        assert manager.started is False and manager.enabled is False
        assert manager.spec is not None and manager.spec.home == home
        assert config_path(home).read_text() == "monitors: {}\n# mine\n"
        text = " ".join(result.output.split())
        assert "Registered" in text
        assert "disabled and was not started" in text
        assert "Installed and started" not in text

    def test_no_start_keeps_conflict_and_validation_protection(
        self, manager: FakeManager, home: Path, tmp_path: Path
    ) -> None:
        manager.installed, manager.home = True, tmp_path / "other-home"
        result = runner.invoke(app, ["service", "install", "--no-start"], env=_WIDE)
        assert result.exit_code == 1
        assert "supervises" in result.output
        assert "install" not in manager.calls

        manager.installed, manager.home = False, None
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text("monitors:\n  a:\n    bogus: 1\n")
        result = runner.invoke(app, ["service", "install", "--no-start"], env=_WIDE)
        assert result.exit_code == 1
        assert "install" not in manager.calls

    def test_install_output_is_markup_safe(
        self, manager: FakeManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        odd = tmp_path / "[bold]home[/bold]"
        monkeypatch.setenv("CONDUCTOR_HOME", str(odd))
        result = runner.invoke(app, ["service", "install", "--no-start"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "".join(str(odd).split()) in "".join(result.output.split())

    def test_no_start_is_documented_in_help(self) -> None:
        result = runner.invoke(app, ["service", "install", "--help"], env=_WIDE)
        assert result.exit_code == 0
        assert "--no-start" in re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", result.output)


class TestStopStart:
    def test_stop_and_start_use_the_manager(self, manager: FakeManager) -> None:
        manager.installed = True
        assert runner.invoke(app, ["service", "stop"]).exit_code == 0
        assert manager.enabled is False
        result = runner.invoke(app, ["service", "start"])
        assert result.exit_code == 0
        assert manager.calls == ["stop", "start"]

    def test_manager_errors_exit_nonzero(
        self, manager: FakeManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.service.platforms import ServiceManagerError

        def _boom() -> None:
            raise ServiceManagerError("not installed", suggestion="install it")

        monkeypatch.setattr(manager, "start", _boom)
        result = runner.invoke(app, ["service", "start"])
        assert result.exit_code == 1
        assert "not installed" in result.output and "install it" in result.output


class TestUninstall:
    def test_unknown_registered_home_requires_explicit_force(self, manager: FakeManager) -> None:
        manager.installed, manager.home = True, None
        result = runner.invoke(app, ["service", "uninstall"], env=_WIDE)
        assert result.exit_code == 1
        assert "home could not be determined" in result.output
        assert "uninstall" not in manager.calls
        result = runner.invoke(app, ["service", "uninstall", "--force"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "uninstall" in manager.calls

    def test_uninstall_keeps_configuration_and_runs(
        self, manager: FakeManager, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        manager.installed, manager.home = True, home
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text("monitors: {}\n")
        stopped: list[Any] = []
        monkeypatch.setattr(service_cli, "_stop_service_runs", lambda: stopped.append(True))
        result = runner.invoke(app, ["service", "uninstall"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert manager.calls == ["status", "uninstall"]
        assert config_path(home).exists()
        assert stopped == []

    def test_stop_runs_happens_after_the_supervisor_lock_is_taken(
        self, manager: FakeManager, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        manager.installed, manager.home = True, home
        order: list[str] = []
        original_uninstall = manager.uninstall

        def _uninstall() -> None:
            order.append("uninstall")
            original_uninstall()

        def _stop_runs() -> None:
            lock = ServiceLock(service_dir(home) / LOCK_FILE_NAME)
            order.append("locked" if not lock.acquire() else "unlocked")

        monkeypatch.setattr(manager, "uninstall", _uninstall)
        monkeypatch.setattr(service_cli, "_stop_service_runs", _stop_runs)
        result = runner.invoke(app, ["service", "uninstall", "--stop-runs"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert order == ["uninstall", "locked"]

    def test_running_supervisor_prevents_stopping_runs(
        self, manager: FakeManager, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        manager.installed, manager.home = True, home
        monkeypatch.setattr(service_cli, "_LOCK_WAIT_SECONDS", 0.1)
        stopped: list[Any] = []
        monkeypatch.setattr(service_cli, "_stop_service_runs", lambda: stopped.append(True))
        held = ServiceLock(service_dir(home) / LOCK_FILE_NAME)
        assert held.acquire()
        try:
            result = runner.invoke(app, ["service", "uninstall", "--stop-runs"], env=_WIDE)
        finally:
            held.release()
        assert result.exit_code == 1
        assert "still running" in result.output
        assert stopped == []

    def test_stop_runs_only_targets_tagged_confirmed_runs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.service.supervisor import LiveRun, Ownership, ProcessIdentity, StopResult
        from tests.test_service.conftest import make_record

        runs = [
            LiveRun(make_record("tagged"), Ownership(True, "m", "s"), ProcessIdentity.CONFIRMED),
            LiveRun(make_record("unsure"), Ownership(True, "m", "s"), ProcessIdentity.ALIVE),
            LiveRun(make_record("user"), Ownership(False), ProcessIdentity.CONFIRMED),
        ]
        targeted: list[str] = []

        def _stop(self: Any, live: list[LiveRun]) -> list[StopResult]:
            targeted.extend(r.run_id for r in live)
            return [StopResult(r.run_id, True, "stopped") for r in live]

        monkeypatch.setattr(
            "conductor.service.adapter.CliServiceAdapter.discover",
            lambda self, known=(): Inventory(runs=runs),
        )
        monkeypatch.setattr("conductor.service.adapter.CliServiceAdapter.stop", _stop)
        import typer

        with pytest.raises(typer.Exit) as excinfo:
            service_cli._stop_service_runs()
        assert excinfo.value.exit_code == 1  # "unsure" was refused
        assert targeted == ["tagged"]


class TestControlCommands:
    """``trigger``, ``pause`` and ``resume`` hand requests to the running supervisor."""

    def _respond(
        self, monkeypatch: pytest.MonkeyPatch, result: Any, request_id: str | None = "a" * 32
    ) -> list[tuple[Path, str, str]]:
        from conductor.service.control import ControlResponse

        calls: list[tuple[Path, str, str]] = []

        def _submit(sdir: Path, action: str, monitor: str, **_kw: Any) -> ControlResponse:
            calls.append((sdir, action, monitor))
            return ControlResponse(action, monitor, request_id, result)

        monkeypatch.setattr("conductor.service.control.submit", _submit)
        return calls

    @pytest.mark.parametrize("action", ["trigger", "pause", "resume"])
    def test_commands_submit_to_this_homes_supervisor(
        self, action: str, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.service.control import ControlResult

        calls = self._respond(monkeypatch, ControlResult(ok=True, outcome="paused", message="x"))
        result = runner.invoke(app, ["service", action, "mon"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert calls == [(service_dir(home), action, "mon")]

    @pytest.mark.parametrize("action", ["trigger", "pause", "resume"])
    def test_monitor_argument_is_required(self, action: str) -> None:
        result = runner.invoke(app, ["service", action], env=_WIDE)
        assert result.exit_code == 2

    @pytest.mark.parametrize(
        ("outcome", "code", "exit_code"),
        [
            ("launched", None, 0),
            ("queued", None, 0),
            ("paused", None, 0),
            ("already_paused", None, 0),
            ("resumed", None, 0),
            ("not_paused", None, 0),
            ("refused", "already_running", 1),
            ("failed", "launch_failed", 1),
            ("unknown", "launch_unconfirmed", 1),
            ("unknown", "indeterminate", 1),
        ],
    )
    def test_json_output_and_exit_codes(
        self,
        outcome: str,
        code: str | None,
        exit_code: int,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from conductor.service.control import ControlResult

        ok = code is None
        self._respond(
            monkeypatch,
            ControlResult(ok=ok, outcome=outcome, code=code, message="detail", run_id="r1"),
        )
        result = runner.invoke(app, ["service", "trigger", "mon", "--json"], env=_WIDE)
        assert result.exit_code == exit_code, result.output
        payload = json.loads(result.stdout)
        assert payload == {
            "ok": ok,
            "action": "trigger",
            "monitor": "mon",
            "request_id": "a" * 32,
            "outcome": outcome,
            "run_id": "r1",
            "code": code,
            "message": "detail",
            "executed": None if outcome == "unknown" else outcome != "refused",
        }

    def test_human_output_distinguishes_success_refusal_and_unknown(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.service.control import ControlResult

        self._respond(
            monkeypatch,
            ControlResult(ok=True, outcome="launched", message="launched run r1", run_id="r1"),
        )
        result = runner.invoke(app, ["service", "trigger", "mon"], env=_WIDE)
        assert result.exit_code == 0 and "Triggered" in result.output
        assert "launched run r1" in result.output
        self._respond(
            monkeypatch,
            ControlResult.refused("already_running", "pass r1 is still running", run_id="r1"),
        )
        result = runner.invoke(app, ["service", "trigger", "mon"], env=_WIDE)
        assert result.exit_code == 1
        assert "Error:" in result.output and "still running" in result.output
        self._respond(
            monkeypatch,
            ControlResult(ok=False, outcome="unknown", code="indeterminate", message="no reply"),
        )
        result = runner.invoke(app, ["service", "trigger", "mon"], env=_WIDE)
        assert result.exit_code == 1
        assert "Outcome unknown" in result.output and "a run may have started" in result.output

    def test_stopped_supervisor_points_to_service_start(self, home: Path) -> None:
        result = runner.invoke(app, ["service", "trigger", "mon"], env=_WIDE)
        assert result.exit_code == 1
        assert "not running" in result.output
        assert "conductor service start" in result.output
        result = runner.invoke(app, ["service", "pause", "mon", "--json"], env=_WIDE)
        assert result.exit_code == 1
        payload = json.loads(result.stdout)
        assert payload["code"] == "not_running" and payload["request_id"] is None
        assert payload["executed"] is False

    @pytest.mark.parametrize("code", ["indeterminate", "interrupted"])
    def test_unknown_outcome_does_not_imply_a_safe_retry(
        self, code: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.service.control import ControlResult

        self._respond(
            monkeypatch, ControlResult(ok=False, outcome="unknown", code=code, message="no reply")
        )
        result = runner.invoke(app, ["service", "trigger", "mon"], env=_WIDE)
        assert result.exit_code == 1
        output = " ".join(result.output.split())
        assert "may have executed or may still execute" in output
        assert "current status alone never establishes retry safety" in output
        if code == "indeterminate":
            assert "A timeout does not cancel a claimed request" in output

    def test_older_running_supervisor_is_unsupported(self, home: Path) -> None:
        import time

        from conductor.service.state import HEARTBEAT_FILE_NAME, write_heartbeat

        write_heartbeat(
            service_dir(home) / HEARTBEAT_FILE_NAME,
            {"updated_at_epoch": time.time(), "heartbeat_interval": 15.0, "stopping": False},
        )
        result = runner.invoke(app, ["service", "resume", "mon"], env=_WIDE)
        assert result.exit_code == 1
        assert "does not accept control requests" in result.output
        assert "conductor service stop" in result.output

    def test_stale_endpoint_is_reported(self, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from conductor.service.control import ControlEndpoint

        ControlEndpoint(service_dir(home), pid=999_999).publish()
        monkeypatch.setattr("psutil.pid_exists", lambda pid: False)
        result = runner.invoke(app, ["service", "trigger", "mon", "--json"], env=_WIDE)
        assert result.exit_code == 1
        assert json.loads(result.stdout)["code"] == "stale_endpoint"

    def test_commands_never_write_state_or_configuration(self, home: Path) -> None:
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text("monitors:\n  mon:\n    workflow: ./wf.yaml\n")
        before = config_path(home).read_bytes()
        for action in ("trigger", "pause", "resume"):
            runner.invoke(app, ["service", action, "mon"], env=_WIDE)
        assert config_path(home).read_bytes() == before
        assert not (service_dir(home) / "state.json").exists()

    def test_idempotent_pause_against_a_serving_supervisor(
        self, home: Path, manager: FakeManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import threading
        import time

        from conductor.service.config import load_config
        from conductor.service.control import ControlEndpoint
        from conductor.service.state import STATE_FILE_NAME, StateStore
        from conductor.service.supervisor import Supervisor
        from tests.test_service.conftest import FakeAdapter

        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text("monitors:\n  mon:\n    workflow: ./wf.yaml\n")
        config = load_config(config_path(home))
        endpoint = ControlEndpoint(service_dir(home))
        endpoint.publish()
        store = StateStore(service_dir(home) / STATE_FILE_NAME)
        supervisor = Supervisor(FakeAdapter(), store)
        stop = threading.Event()

        def _serve() -> None:
            while not stop.is_set():
                for request in endpoint.claim(8):
                    result, _ = supervisor.control(config, request.action, request.monitor)
                    endpoint.reply(request, result)
                time.sleep(0.01)

        server = threading.Thread(target=_serve)
        server.start()
        try:
            outcomes = []
            for action in ("pause", "pause", "resume", "resume"):
                result = runner.invoke(app, ["service", action, "mon", "--json"], env=_WIDE)
                assert result.exit_code == 0, result.output
                outcomes.append(json.loads(result.stdout)["outcome"])
        finally:
            stop.set()
            server.join(timeout=30)
            endpoint.retire()
        assert outcomes == ["paused", "already_paused", "resumed", "not_paused"]

    def test_help_explains_the_preservation_rules(self) -> None:
        result = runner.invoke(app, ["service", "resume", "--help"], env=_WIDE)
        assert result.exit_code == 0
        assert "backoff" in result.output and "next occurrence" in result.output
        assert "queued manual" in result.output and "one-time backoff bypass" in result.output


class TestPausedStatus:
    SCHEDULED = "monitors:\n  mon:\n    workflow: ./wf.yaml\n    schedule: 15m\n"

    def _state(self, home: Path, ms: MonitorState) -> None:
        StateStore(service_dir(home) / "state.json").save(ServiceState(monitors={"mon": ms}))

    def _status(self, home: Path, config: str, ms: MonitorState) -> tuple[dict[str, Any], str]:
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text(config)
        self._state(home, ms)
        before = (service_dir(home) / "state.json").read_bytes()
        result = runner.invoke(app, ["service", "status", "--json"], env=_WIDE)
        assert result.exit_code == 0, result.output
        human = runner.invoke(app, ["service", "status"], env=_WIDE)
        assert human.exit_code == 0, human.output
        # Status is read-only.
        assert (service_dir(home) / "state.json").read_bytes() == before
        return json.loads(result.stdout)["monitors"][0], human.output

    def test_paused_monitor_keeps_its_live_run_columns(
        self, manager: FakeManager, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import time

        from conductor.service.config import load_config
        from conductor.service.supervisor import LiveRun, Ownership, ProcessIdentity
        from tests.test_service.conftest import make_record

        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text("monitors:\n  mon:\n    workflow: ./wf.yaml\n")
        spec = load_config(config_path(home)).monitors["mon"].spec.spec_hash
        run = LiveRun(
            make_record("live0001", started_at=time.time() - 30),
            Ownership(True, "mon", spec),
            ProcessIdentity.CONFIRMED,
        )
        monkeypatch.setattr(
            "conductor.service.adapter.CliServiceAdapter.discover",
            lambda self, known=(): Inventory(runs=[run]),
        )
        row, output = self._status(
            home,
            "monitors:\n  mon:\n    workflow: ./wf.yaml\n",
            MonitorState(spec=spec, last_run_id="live0001", paused_at=time.time() - 60),
        )
        assert row["status"] == "paused" and row["paused"] is True and row["paused_at"]
        assert row["runs"][0]["run_id"] == "live0001"
        assert "paused" in output and "live0001" in output and "paused since" in output

    @pytest.mark.parametrize("stop_problem", [None, "timed-out pass stop not confirmed"])
    def test_pause_stays_visible_when_discovery_fails(
        self,
        manager: FakeManager,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
        stop_problem: str | None,
    ) -> None:
        import time

        from conductor.service.state import ActivePass, ScheduleState
        from conductor.service.supervisor import DiscoveryError

        def _fail(self: Any, known: Any = ()) -> Inventory:
            raise DiscoveryError("corrupt record")

        monkeypatch.setattr("conductor.service.adapter.CliServiceAdapter.discover", _fail)
        now = time.time()
        ms = MonitorState(
            paused_at=now - 60,
            schedule=ScheduleState(
                key="every 900s",
                anchor=now - 900,
                cursor=now - 10,
                active=ActivePass(
                    run_id="run0001",
                    due_at=now - 900,
                    started_at=now - 900,
                    deadline=now - 300,
                    timeout_requested_at=now - 299 if stop_problem else None,
                    stop_problem=stop_problem,
                ),
            ),
        )
        row, output = self._status(home, self.SCHEDULED, ms)
        expected_status = "stop-unconfirmed" if stop_problem else "paused"
        assert row["status"] == expected_status and row["paused"] is True
        assert expected_status in output
        assert row["scheduled"]["active"]["stop_problem"] == stop_problem
        assert "Run discovery incomplete" in output and "paused since" in output
        result = runner.invoke(app, ["service", "status", "--json"], env=_WIDE)
        assert json.loads(result.stdout)["discovery_error"] == "corrupt record"

    def test_pause_stays_visible_beside_a_reconciliation_error(
        self, manager: FakeManager, home: Path, empty_inventory: None
    ) -> None:
        import time

        from conductor.service.state import HEARTBEAT_FILE_NAME, write_heartbeat

        service_dir(home).mkdir(parents=True, exist_ok=True)
        write_heartbeat(
            service_dir(home) / HEARTBEAT_FILE_NAME,
            {
                "updated_at_epoch": time.time(),
                "heartbeat_interval": 15,
                "monitor_reports": {"mon": {"status": "error", "problems": ["terminal corrupt"]}},
            },
        )
        row, output = self._status(home, self.SCHEDULED, MonitorState(paused_at=time.time() - 60))
        assert row["status"] == "error" and row["paused"] is True
        assert "paused since" in output and "terminal corrupt" in output

    def test_held_work_and_backoff_are_shown_as_held(
        self, manager: FakeManager, home: Path, empty_inventory: None
    ) -> None:
        import time

        from conductor.service.state import ScheduleState, WorkItem

        now = time.time()
        ms = MonitorState(
            failures=2,
            retry_at=now + 600,
            paused_at=now - 60,
            schedule=ScheduleState(
                key="every 900s",
                anchor=now - 3600,
                cursor=now - 10,
                next_due=now + 890,
                work=WorkItem(due_at=now - 900, queued_at=now - 800, retry=True),
            ),
        )
        row, output = self._status(home, self.SCHEDULED, ms)
        assert row["status"] == "paused" and row["retry_at"]
        scheduled = row["scheduled"]
        assert scheduled["paused"] is True and scheduled["next_due"] is None
        assert scheduled["queued"]["retry"] is True and scheduled["retry_at"]
        assert "held retry" in output and "backoff held until" in output
        assert "retry in" not in output and "next 20" not in output

    def test_queued_manual_pass_is_labelled(
        self, manager: FakeManager, home: Path, empty_inventory: None
    ) -> None:
        import time

        from conductor.service.state import ScheduleState, WorkItem

        now = time.time()
        ms = MonitorState(
            schedule=ScheduleState(
                key="every 900s",
                anchor=now - 900,
                cursor=now - 10,
                next_due=now + 890,
                work=WorkItem(due_at=now - 5, queued_at=now - 5, manual=True),
            )
        )
        row, output = self._status(home, self.SCHEDULED, ms)
        assert row["scheduled"]["queued"]["manual"] is True and row["paused"] is False
        assert "queued triggered pass" in output


class TestValidate:
    def test_valid(self, home: Path) -> None:
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text("monitors:\n  mon:\n    workflow: ./wf.yaml\n")
        result = runner.invoke(app, ["service", "validate"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "mon" in result.output and "Valid" in result.output
        assert "does not exist" in result.output  # warning only

    def test_invalid_explicit_path(self, tmp_path: Path) -> None:
        path = tmp_path / "x.yaml"
        path.write_text("monitors:\n  mon:\n    workflow: a\n    check_interval: 0\n")
        result = runner.invoke(app, ["service", "validate", str(path)], env=_WIDE)
        assert result.exit_code == 1
        assert "check_interval" in result.output

    def test_validate_never_launches(self, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text("monitors:\n  mon:\n    workflow: wf@registry\n")
        monkeypatch.setattr(
            "conductor.cli.bg_runner.launch_background",
            lambda **k: pytest.fail("validate launched a workflow"),
        )
        monkeypatch.setattr(
            "conductor.registry.cache.resolve_and_fetch",
            lambda *a, **k: pytest.fail("validate fetched a registry"),
        )
        assert runner.invoke(app, ["service", "validate"], env=_WIDE).exit_code == 0


class TestStatus:
    @pytest.mark.parametrize(
        "fields",
        [
            {"updated_at_epoch": True},
            {"updated_at_epoch": float("nan")},
            {"updated_at_epoch": 10**400},
            {"heartbeat_interval": "15"},
            {"heartbeat_interval": -1},
            {"last_report": ["error"]},
        ],
    )
    def test_malformed_heartbeat_is_reported(
        self,
        fields: dict[str, Any],
        manager: FakeManager,
        home: Path,
        empty_inventory: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        heartbeat = {"updated_at_epoch": 1.0, "heartbeat_interval": 15.0, **fields}
        monkeypatch.setattr("conductor.service.state.read_heartbeat", lambda path: heartbeat)
        result = runner.invoke(app, ["service", "status", "--json"], env=_WIDE)
        assert result.exit_code == 0, result.output
        summary = json.loads(result.stdout)["supervisor"]
        assert summary["heartbeat"] == "unknown"
        assert "malformed" in summary["last_error"]

    def _state(self, home: Path, ms: MonitorState) -> None:
        StateStore(service_dir(home) / "state.json").save(ServiceState(monitors={"mon": ms}))

    def test_status_is_read_only_and_reports_pending(
        self, manager: FakeManager, home: Path, empty_inventory: None
    ) -> None:
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text("monitors:\n  mon:\n    workflow: ./wf.yaml\n")
        self._state(
            home,
            MonitorState(
                pending=PendingLaunch(
                    run_id="pend0001",
                    port=45123,
                    spec="s",
                    created_at=1.0,
                    stage="unconfirmed",
                    reason="helper timed out",
                ),
                failures=2,
            ),
        )
        corrupt = run_records_dir() / "deadbeef.json"
        corrupt.write_text("{corrupt")
        result = runner.invoke(app, ["service", "status"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "pending (unconfirmed)" in result.output
        assert "pend0001" in result.output and "45123" in result.output
        assert "helper timed out" in result.output
        assert "not installed" in result.output
        assert corrupt.exists()

    def test_status_reports_incomplete_discovery_and_config_errors(
        self, manager: FakeManager, home: Path
    ) -> None:
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text("monitors:\n  mon:\n    nope: 1\n")
        (run_records_dir() / "deadbeef.json").write_text("{corrupt")
        result = runner.invoke(app, ["service", "status", "--json"], env=_WIDE)
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert "unknown field" in payload["config_error"]
        assert "malformed" in payload["discovery_error"]
        assert payload["supervisor"]["heartbeat"] == "missing"

    def test_status_reports_backoff_and_manager_state(
        self, manager: FakeManager, home: Path, empty_inventory: None
    ) -> None:
        import time

        manager.installed, manager.enabled = True, False
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text("monitors:\n  mon:\n    workflow: ./wf.yaml\n")
        self._state(home, MonitorState(failures=3, retry_at=time.time() + 120, last_error="exit 2"))
        result = runner.invoke(app, ["service", "status", "--json"], env=_WIDE)
        payload = json.loads(result.stdout)
        row = payload["monitors"][0]
        assert row["status"] == "backoff" and row["failures"] == 3
        assert row["retry"].startswith("retry in")
        assert payload["manager"]["enabled"] is False

    def test_status_json_reports_each_monitor_description(
        self, manager: FakeManager, home: Path, empty_inventory: None
    ) -> None:
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text(
            "monitors:\n  a:\n    workflow: ./wf.yaml\n    description: Merges PRs.\n"
            "  b:\n    workflow: ./wf.yaml\n"
        )
        result = runner.invoke(app, ["service", "status", "--json"], env=_WIDE)
        assert result.exit_code == 0, result.output
        rows = {row["name"]: row for row in json.loads(result.stdout)["monitors"]}
        assert rows["a"]["description"] == "Merges PRs."
        assert rows["b"]["description"] is None


class TestScheduledStatus:
    CONFIG = (
        "monitors:\n  mon:\n    workflow: ./wf.yaml\n    schedule: 15m\n    pass_timeout: 10m\n"
    )

    def _state(self, home: Path, ms: MonitorState) -> None:
        StateStore(service_dir(home) / "state.json").save(ServiceState(monitors={"mon": ms}))

    def _status(self, home: Path, ms: MonitorState | None = None) -> dict[str, Any]:
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text(self.CONFIG)
        if ms is not None:
            self._state(home, ms)
        result = runner.invoke(app, ["service", "status", "--json"], env=_WIDE)
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout)["monitors"][0]

    def test_never_evaluated_schedule_is_idle(
        self, manager: FakeManager, home: Path, empty_inventory: None
    ) -> None:
        row = self._status(home)
        assert row["status"] == "idle"
        assert row["scheduled"]["schedule"] == "every 15m"
        assert row["health"] == "healthy"

    @pytest.mark.parametrize("stopping", [False, True])
    def test_fresh_reconciliation_error_is_visible_until_recovery(
        self, manager: FakeManager, home: Path, empty_inventory: None, stopping: bool
    ) -> None:
        import time

        from conductor.service.state import HEARTBEAT_FILE_NAME, write_heartbeat

        home.mkdir(parents=True, exist_ok=True)
        heartbeat = {
            "updated_at_epoch": time.time(),
            "heartbeat_interval": 15,
            "stopping": stopping,
            "last_report": {"monitors": {}},
            "monitor_reports": {
                "mon": {
                    "status": "error",
                    "problems": ["cannot tell how run run0001 ended: terminal [record] is corrupt"],
                }
            },
        }
        path = service_dir(home) / HEARTBEAT_FILE_NAME
        write_heartbeat(path, heartbeat)
        row = self._status(home)
        assert row["status"] == "error"
        assert row["health"] == row["scheduled"]["health"] == "failing"
        assert "terminal [record] is corrupt" in row["last_error"]
        result = runner.invoke(app, ["service", "status"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "terminal [record] is corrupt" in result.output

        heartbeat["monitor_reports"] = {"mon": {"status": "idle", "problems": []}}
        write_heartbeat(path, heartbeat)
        row = self._status(home)
        assert row["status"] == "idle" and row["health"] == "healthy"
        assert row["last_error"] is None

    @pytest.mark.parametrize("stopping", [False, True])
    def test_stale_monitor_diagnostic_does_not_override_current_status(
        self, manager: FakeManager, home: Path, empty_inventory: None, stopping: bool
    ) -> None:
        import time

        from conductor.service.state import HEARTBEAT_FILE_NAME, write_heartbeat

        home.mkdir(parents=True, exist_ok=True)
        write_heartbeat(
            service_dir(home) / HEARTBEAT_FILE_NAME,
            {
                "updated_at_epoch": time.time() - 300,
                "heartbeat_interval": 15,
                "stopping": stopping,
                "monitor_reports": {"mon": {"status": "error", "problems": ["old error"]}},
            },
        )
        row = self._status(home)
        assert row["status"] == "idle" and row["health"] == "healthy"
        assert row["last_error"] is None

    def test_degraded_skips_and_outcomes_are_reported(
        self, manager: FakeManager, home: Path, empty_inventory: None
    ) -> None:
        import time

        from conductor.service.state import ScheduleState, SkipRecord

        now = time.time()
        ms = MonitorState(
            failures=2,
            last_exit="failed",
            last_error="HumanGatePolicyError: Human gate 'approve' needs a human decision",
            schedule=ScheduleState(
                key="every 900s",
                anchor=now - 3600,
                cursor=now - 60,
                next_due=now + 840,
                last_success_at=now - 7200,
                blocked_streak=3,
                skipped=3,
                last_skip=SkipRecord(due_at=now - 60, at=now - 59, reason="overlap"),
            ),
        )
        row = self._status(home, ms)
        assert row["status"] == "degraded" and row["health"] == "degraded"
        scheduled = row["scheduled"]
        assert "3 consecutive occurrences" in scheduled["degraded_reason"]
        assert scheduled["last_skip"]["reason"] == "overlap"
        assert scheduled["next_due"] and scheduled["last_success_at"]
        assert scheduled["last_outcome"] == "failed"

        result = runner.invoke(app, ["service", "status"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "degraded" in result.output and "skipped 3" in result.output
        assert "needs a human decision" in result.output

    def test_queued_backoff_and_timeout_states(
        self, manager: FakeManager, home: Path, empty_inventory: None
    ) -> None:
        import time

        from conductor.service.state import ActivePass, ScheduleState, WorkItem

        now = time.time()
        base = {"key": "every 900s", "anchor": now - 900, "cursor": now - 10}
        queued = MonitorState(
            schedule=ScheduleState(**base, work=WorkItem(due_at=now - 10, queued_at=now - 10))
        )
        assert self._status(home, queued)["status"] == "queued"
        backoff = MonitorState(
            failures=1,
            retry_at=now + 60,
            schedule=ScheduleState(
                **base, work=WorkItem(due_at=now - 10, queued_at=now, retry=True)
            ),
        )
        row = self._status(home, backoff)
        assert row["status"] == "backoff" and row["scheduled"]["queued"]["retry"] is True
        stuck = MonitorState(
            schedule=ScheduleState(
                **base,
                active=ActivePass(
                    run_id="run0001",
                    due_at=now - 900,
                    started_at=now - 900,
                    deadline=now - 300,
                    timeout_requested_at=now - 299,
                    stop_problem="stopping timed-out pass run0001 was not confirmed (alive)",
                ),
            )
        )
        row = self._status(home, stuck)
        assert row["status"] == "stop-unconfirmed"
        assert row["scheduled"]["active"]["timed_out"] is True
        assert "not confirmed" in row["scheduled"]["degraded_reason"]

    def test_validate_shows_the_schedule(self, home: Path) -> None:
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text(self.CONFIG)
        result = runner.invoke(app, ["service", "validate"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "every 15m" in result.output and "gates fail" in result.output

    def test_validate_and_runtime_reject_the_same_schedule(self, home: Path) -> None:
        from conductor.service.config import ServiceConfigError, load_config

        home.mkdir(parents=True, exist_ok=True)
        bad = "monitors:\n  mon:\n    workflow: ./wf.yaml\n    schedule: '@hourly'\n"
        config_path(home).write_text(bad)
        result = runner.invoke(app, ["service", "validate"], env=_WIDE)
        assert result.exit_code == 1
        with pytest.raises(ServiceConfigError):
            load_config(config_path(home))


class TestWithoutTheServiceExtra:
    SCHEDULED = "monitors:\n  mon:\n    workflow: ./wf.yaml\n    schedule: '0 9 * * *'\n"

    @pytest.fixture(autouse=True, params=[("croniter",), ("tzlocal",), ("croniter", "tzlocal")])
    def _no_extra(self, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
        import sys

        for module in request.param:
            monkeypatch.setitem(sys.modules, module, None)

    def test_validate_refuses_a_scheduled_monitor_with_an_install_hint(self, home: Path) -> None:
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text(self.SCHEDULED)
        result = runner.invoke(app, ["service", "validate"], env=_WIDE)
        assert result.exit_code == 1
        assert "'service' extra" in result.output
        assert "Install with:" in result.output and "service" in result.output.split("Install")[1]

    def test_validate_accepts_an_unscheduled_monitor(self, home: Path) -> None:
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text("monitors:\n  mon:\n    workflow: ./wf.yaml\n")
        result = runner.invoke(app, ["service", "validate"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert "Valid" in result.output

    def test_install_refuses_without_registering(self, manager: FakeManager, home: Path) -> None:
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text(self.SCHEDULED)
        result = runner.invoke(app, ["service", "install"], env=_WIDE)
        assert result.exit_code == 1
        assert "'service' extra" in result.output
        assert "install" not in manager.calls and not manager.installed

    def test_install_accepts_an_unscheduled_monitor(self, manager: FakeManager, home: Path) -> None:
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text("monitors:\n  mon:\n    workflow: ./wf.yaml\n")
        result = runner.invoke(app, ["service", "install", "--no-start"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert manager.installed

    def test_status_reports_the_monitor_as_an_error(
        self, manager: FakeManager, home: Path, empty_inventory: None
    ) -> None:
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text(self.SCHEDULED)
        result = runner.invoke(app, ["service", "status", "--json"], env=_WIDE)
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        row = payload["monitors"][0]
        assert row["status"] == "error" and row["health"] == "unavailable"
        assert "'service' extra" in row["unavailable"]
        assert any("'service' extra" in p for p in payload["problems"])

    def test_supervisor_once_reports_an_error(self, home: Path, empty_inventory: None) -> None:
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text(self.SCHEDULED)
        result = runner.invoke(app, ["service", "run", "--once"], env=_WIDE)
        assert result.exit_code == 1


class TestUnimportableServiceExtra(TestWithoutTheServiceExtra):
    @pytest.fixture(autouse=True, params=["croniter", "tzlocal"])
    def _no_extra(self, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
        import builtins

        from conductor.service.schedule import missing_dependencies

        assert missing_dependencies() == []
        original_import = builtins.__import__

        def guarded_import(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == request.param:
                raise ImportError(f"{name} dependency is unavailable")
            return original_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", guarded_import)


class TestRun:
    def test_relative_home_is_absolute_in_child_with_different_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, empty_inventory: None
    ) -> None:
        import os
        import subprocess
        import sys
        from types import SimpleNamespace

        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("CONDUCTOR_HOME", "relative-home")
        home = tmp_path / "relative-home"
        home.mkdir()
        work = tmp_path / "monitor-work"
        work.mkdir()
        config_path(home).write_text(
            f"monitors:\n  mon:\n    workflow: ./wf.yaml\n    cwd: {work}\n"
        )
        observed: list[str] = []

        def launch(**kwargs: Any) -> Any:
            assert os.environ["CONDUCTOR_HOME"] == str(home)
            child = subprocess.run(  # noqa: S603
                [sys.executable, "-c", "import os; print(os.environ['CONDUCTOR_HOME'])"],
                cwd=kwargs["cwd"],
                capture_output=True,
                text=True,
                check=True,
            )
            observed.append(child.stdout.strip())
            return SimpleNamespace(
                url="http://localhost:1234", still_running=True, run_record_written=True
            )

        monkeypatch.setattr("conductor.cli.bg_runner.launch_background", launch)
        result = runner.invoke(app, ["service", "run", "--once"], env=_WIDE)
        assert result.exit_code == 0, result.output
        assert observed == [str(home)]

    def test_once_reports_lock_contention(self, home: Path) -> None:
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text("monitors: {}\n")
        held = ServiceLock(service_dir(home) / LOCK_FILE_NAME)
        assert held.acquire()
        try:
            result = runner.invoke(app, ["service", "run", "--once"], env=_WIDE)
        finally:
            held.release()
        assert result.exit_code == 3
        assert "another supervisor" in result.output

    def test_once_with_invalid_configuration(self, home: Path) -> None:
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text("monitors: [\n")
        result = runner.invoke(app, ["service", "run", "--once"], env=_WIDE)
        assert result.exit_code == 2
        assert "invalid" in result.output

    def test_once_with_nothing_to_do(self, home: Path, empty_inventory: None) -> None:
        home.mkdir(parents=True, exist_ok=True)
        config_path(home).write_text("monitors: {}\n")
        result = runner.invoke(app, ["service", "run", "--once"], env=_WIDE)
        assert result.exit_code == 0, result.output


def test_service_cli_module_imports_nothing_heavy() -> None:
    import subprocess
    import sys

    script = (
        "import sys\n"
        "import conductor.cli.service\n"
        "assert 'psutil' not in sys.modules\n"
        "assert not any(m.startswith('conductor.service.') for m in sys.modules), "
        "[m for m in sys.modules if m.startswith('conductor.service')]\n"
        "print('OK')\n"
    )
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stdout + result.stderr
