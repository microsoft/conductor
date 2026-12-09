"""The supervisor process loop: configuration, scheduling, heartbeat, shutdown."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from conductor.service import daemon as daemon_mod
from conductor.service.config import config_path, service_dir
from conductor.service.daemon import (
    EXIT_CONFIG,
    EXIT_ERROR,
    EXIT_LOCKED,
    EXIT_OK,
    _Daemon,
    run_service,
)
from conductor.service.lock import LOCK_FILE_NAME, ServiceLock
from conductor.service.state import HEARTBEAT_FILE_NAME, read_heartbeat
from conductor.service.supervisor import LaunchOutcome

from .conftest import FakeAdapter, FakeClock

VALID = "monitors:\n  mon:\n    workflow: ./wf.yaml\n    check_interval: 30s\n"


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "chome"
    path.mkdir()
    return path


def _write(home: Path, text: str) -> None:
    config_path(home).write_text(text, encoding="utf-8")


class TestOnce:
    def test_run_service_resolves_home_before_discovery(
        self, home: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import os

        _write(home, VALID)
        monkeypatch.chdir(home.parent)
        monkeypatch.setenv("CONDUCTOR_HOME", "another-home")
        adapter = FakeAdapter(clock=clock)
        discover = adapter.discover
        seen: list[str] = []

        def _discover(known_run_ids=()):  # type: ignore[no-untyped-def]
            seen.append(os.environ["CONDUCTOR_HOME"])
            return discover(known_run_ids)

        monkeypatch.setattr(adapter, "discover", _discover)
        code = run_service(
            Path(home.name),
            once=True,
            adapter=adapter,
            clock=clock,
            install_signal_handlers=False,
        )
        assert code == EXIT_OK
        assert seen == [str(home.resolve())]

    def test_adapter_exception_is_reported_as_an_error(
        self, home: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write(home, VALID)
        adapter = FakeAdapter(clock=clock)

        def _allocate() -> tuple[str, int]:
            raise RuntimeError("allocation failed")

        monkeypatch.setattr(adapter, "allocate", _allocate)
        code = run_service(
            home, once=True, adapter=adapter, clock=clock, install_signal_handlers=False
        )
        assert code == EXIT_ERROR
        heartbeat = read_heartbeat(service_dir(home) / HEARTBEAT_FILE_NAME)
        assert heartbeat is not None
        assert heartbeat["last_report"]["monitors"]["mon"]["status"] == "error"

    def test_reconciles_once_and_marks_the_heartbeat_stopped(
        self, home: Path, clock: FakeClock
    ) -> None:
        _write(home, VALID)
        adapter = FakeAdapter(clock=clock)
        code = run_service(
            home, once=True, adapter=adapter, clock=clock, install_signal_handlers=False
        )
        assert code == EXIT_OK
        assert len(adapter.launches) == 1
        heartbeat = read_heartbeat(service_dir(home) / HEARTBEAT_FILE_NAME)
        assert heartbeat is not None and heartbeat["stopping"] is True
        assert heartbeat["last_report"]["monitors"]["mon"]["status"] == "running"

    def test_once_respects_backoff(self, home: Path, clock: FakeClock) -> None:
        from conductor.service.supervisor import LaunchOutcome

        _write(home, VALID)
        adapter = FakeAdapter(clock=clock)
        adapter.launch_outcomes.append(LaunchOutcome(kind="failed", error="boom"))
        run_service(home, once=True, adapter=adapter, clock=clock, install_signal_handlers=False)
        run_service(home, once=True, adapter=adapter, clock=clock, install_signal_handlers=False)
        assert len(adapter.launches) == 1

    def test_invalid_initial_configuration_fails_without_touching_runs(
        self, home: Path, clock: FakeClock
    ) -> None:
        _write(home, "monitors:\n  mon:\n    bogus: 1\n")
        adapter = FakeAdapter(clock=clock)
        adapter.add_run("live", "mon", "old-spec")
        code = run_service(
            home, once=True, adapter=adapter, clock=clock, install_signal_handlers=False
        )
        assert code == EXIT_CONFIG
        assert adapter.stops == [] and adapter.launches == []
        heartbeat = read_heartbeat(service_dir(home) / HEARTBEAT_FILE_NAME)
        assert heartbeat is not None and "unknown field" in heartbeat["config_error"]

    def test_missing_configuration_is_not_an_empty_monitor_list(
        self, home: Path, clock: FakeClock
    ) -> None:
        adapter = FakeAdapter(clock=clock)
        adapter.add_run("live", "mon", "spec")
        code = run_service(
            home, once=True, adapter=adapter, clock=clock, install_signal_handlers=False
        )
        assert code == EXIT_CONFIG
        assert adapter.stops == []

    def test_lock_contention(self, home: Path, clock: FakeClock) -> None:
        _write(home, VALID)
        held = ServiceLock(service_dir(home) / LOCK_FILE_NAME)
        assert held.acquire()
        try:
            code = run_service(
                home,
                once=True,
                adapter=FakeAdapter(clock=clock),
                clock=clock,
                install_signal_handlers=False,
            )
        finally:
            held.release()
        assert code == EXIT_LOCKED


class TestReload:
    def _daemon(self, home: Path, clock: FakeClock, adapter: FakeAdapter) -> _Daemon:
        daemon = _Daemon(home, adapter=adapter, clock=clock, stop_event=threading.Event())
        assert daemon.load_initial()
        return daemon

    def test_invalid_edit_keeps_the_last_valid_configuration(
        self, home: Path, clock: FakeClock
    ) -> None:
        _write(home, VALID)
        daemon = self._daemon(home, clock, FakeAdapter(clock=clock))
        before = daemon.config
        _write(home, "monitors: [broken\n")
        daemon.reload()
        assert daemon.config is before
        assert daemon.config_error is not None
        _write(home, VALID + "  two:\n    workflow: ./two.yaml\n")
        daemon.reload()
        assert daemon.config_error is None
        assert daemon.config is not None and set(daemon.config.monitors) == {"mon", "two"}

    def test_removed_file_keeps_the_last_valid_configuration(
        self, home: Path, clock: FakeClock
    ) -> None:
        _write(home, VALID)
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        daemon.iterate()
        config_path(home).unlink()
        daemon.reload()
        assert daemon.config is not None and "mon" in daemon.config.monitors
        assert "does not exist" in (daemon.config_error or "")
        daemon.iterate()
        assert adapter.stops == []

    def test_edited_monitor_becomes_due_immediately(self, home: Path, clock: FakeClock) -> None:
        _write(home, VALID)
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        daemon.iterate()
        _write(home, VALID.replace("./wf.yaml", "./other.yaml"))
        daemon.reload()
        daemon.iterate()
        assert adapter.stops == ["run0001"]
        assert len(adapter.launches) == 2

    def test_removed_monitor_deadline_does_not_keep_the_daemon_awake(
        self, home: Path, clock: FakeClock
    ) -> None:
        _write(home, VALID)
        daemon = self._daemon(home, clock, FakeAdapter(clock=clock))
        daemon.iterate()
        clock.advance(31)
        _write(home, "monitors: {}\n")
        daemon.reload()
        daemon.iterate()
        assert daemon.next_due == {}
        assert daemon.sleep_seconds() == daemon_mod.HEARTBEAT_INTERVAL_SECONDS


class TestScheduling:
    def test_successful_retry_restores_the_check_interval(
        self, home: Path, clock: FakeClock
    ) -> None:
        _write(home, VALID)
        adapter = FakeAdapter(clock=clock)
        adapter.launch_outcomes.append(LaunchOutcome(kind="failed", error="boom"))
        daemon = _Daemon(home, adapter=adapter, clock=clock, stop_event=threading.Event())
        assert daemon.load_initial()
        daemon.iterate()
        retry_at = daemon.store.load().monitors["mon"].retry_at
        assert retry_at is not None
        clock.now = retry_at
        daemon.iterate()
        ms = daemon.store.load().monitors["mon"]
        assert ms.retry_at is None and ms.failures == 1
        assert daemon.next_due["mon"] == clock.now + 30
        assert daemon.sleep_seconds() == daemon_mod.HEARTBEAT_INTERVAL_SECONDS

    @pytest.mark.parametrize("policy", ["never", "on-failure"])
    def test_quick_completion_does_not_schedule_retries(
        self, home: Path, clock: FakeClock, policy: str
    ) -> None:
        _write(home, VALID + f"    restart: {{policy: {policy}}}\n")
        adapter = FakeAdapter(clock=clock)
        adapter.launch_outcomes.append(LaunchOutcome(kind="launched", still_running=False))
        daemon = _Daemon(home, adapter=adapter, clock=clock, stop_event=threading.Event())
        assert daemon.load_initial()
        daemon.iterate()
        adapter.end("run0001", "success", ended_at=clock.now)
        clock.advance(30)
        report = daemon.iterate()
        assert report.monitors["mon"].status == "completed"
        assert daemon.store.load().monitors["mon"].retry_at is None
        assert daemon.next_due["mon"] == clock.now + 30
        assert daemon.sleep_seconds() == daemon_mod.HEARTBEAT_INTERVAL_SECONDS

    def test_monitors_run_on_their_own_interval(self, home: Path, clock: FakeClock) -> None:
        _write(home, VALID)
        adapter = FakeAdapter(clock=clock)
        daemon = _Daemon(home, adapter=adapter, clock=clock, stop_event=threading.Event())
        assert daemon.load_initial()
        daemon.iterate()
        adapter.end("run0001", None)
        clock.advance(10)
        daemon.iterate()
        assert len(adapter.launches) == 1  # not due yet: the end is not even noticed
        assert daemon.sleep_seconds() == pytest.approx(15.0)
        clock.advance(20)
        daemon.iterate()
        # Due: the quick exit is counted and backoff applies.
        assert len(adapter.launches) == 1
        assert daemon.next_due["mon"] <= clock.now + 10

    def test_sleep_is_bounded(self, home: Path, clock: FakeClock) -> None:
        _write(home, VALID)
        daemon = _Daemon(
            home, adapter=FakeAdapter(clock=clock), clock=clock, stop_event=threading.Event()
        )
        assert daemon.load_initial()
        daemon.next_due = {"mon": clock.now - 100}
        assert daemon.sleep_seconds() == daemon_mod.MIN_SLEEP_SECONDS
        daemon.next_due = {"mon": clock.now + 10_000}
        assert daemon.sleep_seconds() == daemon_mod.HEARTBEAT_INTERVAL_SECONDS


SCHEDULED = (
    "monitors:\n  mon:\n    workflow: ./wf.yaml\n    check_interval: 5m\n    schedule: 10m\n"
)


class TestScheduledDeadlines:
    def _daemon(self, home: Path, clock: FakeClock, adapter: FakeAdapter) -> _Daemon:
        daemon = _Daemon(home, adapter=adapter, clock=clock, stop_event=threading.Event())
        assert daemon.load_initial()
        return daemon

    def test_wakes_for_the_next_occurrence_not_the_health_check(
        self, home: Path, clock: FakeClock
    ) -> None:
        _write(home, SCHEDULED.replace("schedule: 10m", "schedule: 2m"))
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        t0 = clock.now
        daemon.iterate()
        assert daemon.next_due["mon"] == t0 + 120
        assert daemon.deadlines["mon"] == t0 + 120
        assert daemon.next_check["mon"] == t0 + 300
        clock.now = t0 + 120
        daemon.iterate()
        assert len(adapter.launches) == 1

    def test_pass_timeout_is_a_wake_up_deadline(self, home: Path, clock: FakeClock) -> None:
        _write(home, SCHEDULED + "    pass_timeout: 30s\n")
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        t0 = clock.now
        daemon.iterate()
        clock.now = t0 + 600
        daemon.iterate()
        assert daemon.next_due["mon"] == t0 + 630
        clock.now = t0 + 630
        daemon.iterate()
        assert adapter.timeout_stops == ["run0001"]

    def test_overdue_deadlines_do_not_spin(self, home: Path, clock: FakeClock) -> None:
        _write(home, SCHEDULED)
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        t0 = clock.now
        daemon.iterate()
        clock.now = t0 + 600
        # Work is due but blocked by a background run of unknown ownership.
        adapter.add_run("stranger", None, None, ownership=None)
        daemon.iterate()
        assert adapter.launches == []
        assert daemon.next_due["mon"] > clock.now
        assert daemon.sleep_seconds() == daemon_mod.HEARTBEAT_INTERVAL_SECONDS

    @pytest.mark.parametrize("kind", ["occurrence", "retry", "timeout"])
    def test_deadlines_crossed_during_reconciliation_remain_immediately_due(
        self, home: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, kind: str
    ) -> None:
        config = VALID if kind == "retry" else SCHEDULED.replace("10m", "30s")
        if kind == "timeout":
            config += "    pass_timeout: 30s\n"
        _write(home, config)
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        if kind == "retry":
            adapter.launch_outcomes.append(LaunchOutcome(kind="failed", error="boom"))
        elif kind == "timeout":
            daemon.iterate()
            clock.advance(30)
        reconcile = daemon.supervisor.reconcile

        def slow_reconcile(*args, **kwargs):
            report = reconcile(*args, **kwargs)
            clock.advance(40)
            return report

        monkeypatch.setattr(daemon.supervisor, "reconcile", slow_reconcile)
        daemon.iterate()
        assert daemon.next_due["mon"] <= clock.now
        assert daemon.sleep_seconds() == daemon_mod.MIN_SLEEP_SECONDS
        monkeypatch.setattr(daemon.supervisor, "reconcile", reconcile)
        daemon.iterate()
        if kind == "timeout":
            assert adapter.timeout_stops == ["run0001"]
        else:
            assert len(adapter.launches) == (2 if kind == "retry" else 1)

    def test_blocked_retry_stays_suppressed_between_health_checks(
        self, home: Path, clock: FakeClock
    ) -> None:
        _write(home, VALID)
        adapter = FakeAdapter(clock=clock)
        adapter.launch_outcomes.append(LaunchOutcome(kind="failed", error="boom"))
        daemon = self._daemon(home, clock, adapter)
        daemon.iterate()
        retry_at = daemon.store.load().monitors["mon"].retry_at
        assert retry_at is not None
        clock.now = retry_at
        adapter.add_run("stranger", None, None, ownership=None)
        daemon.iterate()
        assert len(adapter.launches) == 1
        assert daemon.next_due["mon"] > clock.now
        clock.advance(1)
        daemon.iterate()
        assert daemon.next_due["mon"] > clock.now
        assert daemon.sleep_seconds() == daemon_mod.HEARTBEAT_INTERVAL_SECONDS

    def test_unconfirmed_timeout_does_not_spin_between_health_checks(
        self, home: Path, clock: FakeClock
    ) -> None:
        _write(home, SCHEDULED + "    pass_timeout: 30s\n")
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        daemon.iterate()
        clock.advance(600)
        daemon.iterate()
        adapter.timeout_stop_refusals["run0001"] = "alive"
        clock.advance(30)
        report = daemon.iterate()
        assert report.monitors["mon"].status == "stop-unconfirmed"
        assert daemon.next_due["mon"] > clock.now
        clock.advance(1)
        daemon.iterate()
        assert adapter.timeout_stops == ["run0001"]
        assert daemon.sleep_seconds() == daemon_mod.HEARTBEAT_INTERVAL_SECONDS

    def test_not_due_monitor_crossing_its_deadline_during_another_launch(
        self, home: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write(home, SCHEDULED.replace("10m", "30s"))
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        daemon.iterate()
        _write(
            home,
            SCHEDULED.replace("10m", "30s") + "  other:\n    workflow: ./other.yaml\n",
        )
        daemon.reload()
        launch = adapter.launch

        def slow_launch(*args, **kwargs):
            outcome = launch(*args, **kwargs)
            clock.advance(40)
            return outcome

        monkeypatch.setattr(adapter, "launch", slow_launch)
        report = daemon.iterate()
        assert "mon" not in report.monitors
        assert daemon.next_due["mon"] <= clock.now
        assert daemon.sleep_seconds() == daemon_mod.MIN_SLEEP_SECONDS

    def test_first_evaluation_after_start_is_resumed(self, home: Path, clock: FakeClock) -> None:
        _write(home, SCHEDULED)
        adapter = FakeAdapter(clock=clock)
        first = self._daemon(home, clock, adapter)
        t0 = clock.now
        first.iterate()
        assert first.resumed == set()
        # The supervisor is down for an hour, then a new process starts.
        clock.now = t0 + 3600 + 120
        second = self._daemon(home, clock, adapter)
        assert second.resumed == {"mon"}
        second.iterate()
        assert adapter.occurrences[0] is not None and adapter.occurrences[0].missed
        assert second.resumed == set()

    def test_restart_keeps_missed_skip_after_transient_terminal_error(
        self, home: Path, clock: FakeClock
    ) -> None:
        _write(home, SCHEDULED + "    missed: skip\n")
        adapter = FakeAdapter(clock=clock)
        first = self._daemon(home, clock, adapter)
        t0 = clock.now
        first.iterate()
        clock.advance(600)
        first.iterate()
        adapter.end("run0001", "success", ended_at=clock.now + 10)
        adapter.terminal_errors.add("run0001")
        clock.now = t0 + 1900
        second = self._daemon(home, clock, adapter)
        report = second.iterate()
        assert report.monitors["mon"].status == "error"
        assert second.resumed == {"mon"}
        adapter.terminal_errors.clear()
        clock.now = second.next_check["mon"]
        second.iterate()
        st = second.store.load().monitors["mon"].schedule
        assert st is not None and st.last_skip is not None
        assert st.last_skip.reason == "missed"
        assert len(adapter.launches) == 1
        assert second.resumed == set()

    def test_restart_markers_clear_independently_for_successfully_processed_monitors(
        self, home: Path, clock: FakeClock
    ) -> None:
        _write(
            home,
            SCHEDULED + "  other:\n    workflow: ./other.yaml\n    schedule: 10m\n",
        )
        adapter = FakeAdapter(clock=clock)
        first = self._daemon(home, clock, adapter)
        first.iterate()
        clock.advance(600)
        first.iterate()
        adapter.end("run0001", "success", ended_at=clock.now + 10)
        adapter.terminal_errors.add("run0001")
        clock.advance(1300)
        second = self._daemon(home, clock, adapter)
        report = second.iterate()
        assert report.monitors["mon"].status == "error"
        assert report.monitors["other"].schedule_processed
        assert second.resumed == {"mon"}

    def test_heartbeat_retains_monitor_errors_until_that_monitor_recovers(
        self, home: Path, clock: FakeClock
    ) -> None:
        _write(home, SCHEDULED)
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        daemon.iterate()
        clock.advance(600)
        daemon.iterate()
        adapter.end("run0001", "success", ended_at=clock.now + 10)
        adapter.terminal_errors.add("run0001")
        clock.advance(300)
        daemon.iterate()
        clock.advance(1)
        report = daemon.iterate()
        assert report.monitors == {}
        daemon.write_heartbeat()
        heartbeat = read_heartbeat(daemon.heartbeat_path)
        assert heartbeat is not None
        assert heartbeat["monitor_reports"]["mon"]["status"] == "error"
        assert "corrupt" in heartbeat["monitor_reports"]["mon"]["problems"][0]
        adapter.terminal_errors.clear()
        clock.now = daemon.next_check["mon"]
        daemon.iterate()
        daemon.write_heartbeat()
        heartbeat = read_heartbeat(daemon.heartbeat_path)
        assert heartbeat is not None
        assert heartbeat["monitor_reports"]["mon"]["status"] != "error"
        assert heartbeat["monitor_reports"]["mon"]["problems"] == []

    def test_suspension_is_detected_from_an_overshooting_sleep(
        self, home: Path, clock: FakeClock
    ) -> None:
        _write(home, SCHEDULED)
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        t0 = clock.now
        daemon.iterate()
        daemon.note_sleep(15.0, t0, t0 + 20.0)
        assert daemon.resumed == set()
        daemon.note_sleep(15.0, t0, t0 + 3700.0)
        assert daemon.resumed == {"mon"}
        clock.now = t0 + 3700
        daemon.iterate()
        assert adapter.occurrences[0] is not None and adapter.occurrences[0].missed

    def test_a_busy_iteration_is_not_a_suspension(self, home: Path, clock: FakeClock) -> None:
        _write(home, SCHEDULED + "    missed: skip\n")
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        t0 = clock.now
        daemon.iterate()
        # Reconciling took minutes (another monitor's launch), but every sleep was normal.
        daemon.note_sleep(15.0, t0, t0 + 15.2)
        clock.now = t0 + 600 + 240
        daemon.iterate()
        assert len(adapter.launches) == 1
        assert adapter.occurrences[0] is not None and not adapter.occurrences[0].missed

    def test_unrelated_reloads_keep_the_cadence(self, home: Path, clock: FakeClock) -> None:
        _write(home, SCHEDULED)
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        t0 = clock.now
        daemon.iterate()
        clock.now = t0 + 300
        _write(home, SCHEDULED + "    inputs: {repo: a/b}\n    metadata: {team: x}\n")
        daemon.reload()
        daemon.iterate()
        st = daemon.store.load().monitors["mon"].schedule
        assert st is not None and st.anchor == t0 and st.next_due == t0 + 600

    def test_invalid_reload_preserves_the_schedule(self, home: Path, clock: FakeClock) -> None:
        _write(home, SCHEDULED)
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        t0 = clock.now
        daemon.iterate()
        _write(home, SCHEDULED.replace("10m", "'0 0 30 2 *'"))
        daemon.reload()
        assert daemon.config_error is not None
        clock.now = t0 + 600
        daemon.iterate()
        assert len(adapter.launches) == 1


class TestShutdown:
    def test_stop_during_reconciliation_ends_the_loop_without_stopping_runs(
        self, home: Path, clock: FakeClock
    ) -> None:
        _write(home, VALID + "  two:\n    workflow: ./two.yaml\n")
        adapter = FakeAdapter(clock=clock)
        stop_event = threading.Event()
        original = adapter.launch

        def _launch(monitor, run_id, port):  # type: ignore[no-untyped-def]
            stop_event.set()  # a signal arrives mid-pass
            return original(monitor, run_id, port)

        adapter.launch = _launch  # type: ignore[method-assign]
        code = run_service(
            home,
            adapter=adapter,
            clock=clock,
            stop_event=stop_event,
            install_signal_handlers=False,
        )
        assert code == EXIT_OK
        assert [launch[0] for launch in adapter.launches] == ["mon"]
        assert adapter.stops == []
        heartbeat = read_heartbeat(service_dir(home) / HEARTBEAT_FILE_NAME)
        assert heartbeat is not None and heartbeat["stopping"] is True
        assert ServiceLock(service_dir(home) / LOCK_FILE_NAME).acquire()


def test_module_entry_sets_conductor_home_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "custom-home"
    seen: dict[str, object] = {}

    def _fake_run(path: Path, *, once: bool) -> int:
        import os

        seen["home"] = path
        seen["env"] = os.environ["CONDUCTOR_HOME"]
        seen["once"] = once
        return 0

    monkeypatch.setattr(daemon_mod, "run_service", _fake_run)
    monkeypatch.setattr(daemon_mod, "configure_logging", lambda *a, **k: tmp_path / "x.log")
    assert daemon_mod.main(["--home", str(home), "--once"]) == 0
    assert seen == {"home": home, "env": str(home), "once": True}


def test_windowless_streams_are_made_usable(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    daemon_mod._ensure_streams()
    assert sys.stdout is not None and sys.stderr is not None
    sys.stdout.write("ok")
    sys.stdout.close()
    sys.stderr.close()


# ---------------------------------------------------------------------------
# Per-monitor control requests
# ---------------------------------------------------------------------------


class _TickingEvent(threading.Event):
    """A stop event whose waits advance the fake clock instead of sleeping."""

    def __init__(self, clock: FakeClock) -> None:
        super().__init__()
        self.clock = clock
        self.waits: list[float] = []

    def wait(self, timeout: float | None = None) -> bool:
        self.waits.append(timeout or 0.0)
        self.clock.advance(timeout or 0.0)
        return self.is_set()


QUEUED = (
    "monitors:\n  mon:\n    workflow: ./wf.yaml\n    check_interval: 1h\n"
    "    schedule: 1h\n    overlap: queue\n"
)


class TestControlRequests:
    def _daemon(self, home: Path, clock: FakeClock, adapter: FakeAdapter) -> _Daemon:
        from conductor.service.control import ControlEndpoint

        daemon = _Daemon(home, adapter=adapter, clock=clock, stop_event=_TickingEvent(clock))
        assert daemon.load_initial()
        daemon.control = ControlEndpoint(service_dir(home), clock=clock)
        daemon.control.publish()
        return daemon

    def _enqueue(self, daemon: _Daemon, action: str, monitor: str = "mon") -> str:
        import uuid

        from conductor.service.control import ControlRequest
        from conductor.service.state import atomic_write_json

        assert daemon.control is not None
        now = daemon.clock()
        request = ControlRequest(
            id=uuid.uuid4().hex,
            session=daemon.control.session,
            action=action,
            monitor=monitor,
            created_at=now,
            admission_deadline=now + 30,
        )
        atomic_write_json(daemon.control.requests / f"{request.id}.json", request.to_dict())
        return request.id

    def _reply(self, daemon: _Daemon, request_id: str):  # noqa: ANN202
        import json as _json

        from conductor.service.control import result_from_dict

        assert daemon.control is not None
        path = daemon.control.replies / f"{request_id}.json"
        return result_from_dict(_json.loads(path.read_text()), request_id)

    def test_a_request_ends_the_wait_promptly_without_scanning_runs(
        self, home: Path, clock: FakeClock
    ) -> None:
        _write(home, SCHEDULED)
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        daemon.iterate()
        scans = adapter.discover_calls
        self._enqueue(daemon, "pause")
        assert daemon.wait() == "control"
        stop_event = daemon.stop_event
        assert isinstance(stop_event, _TickingEvent)
        assert stop_event.waits == [daemon_mod.CONTROL_POLL_SECONDS]
        assert adapter.discover_calls == scans

    def test_idle_polling_is_lightweight_and_bounded(self, home: Path, clock: FakeClock) -> None:
        _write(home, SCHEDULED)
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        daemon.iterate()
        scans = adapter.discover_calls
        requested = daemon.sleep_seconds()
        assert daemon.wait() == "due"
        stop_event = daemon.stop_event
        assert isinstance(stop_event, _TickingEvent)
        assert max(stop_event.waits) <= daemon_mod.CONTROL_POLL_SECONDS
        assert sum(stop_event.waits) == pytest.approx(requested)
        assert adapter.discover_calls == scans and adapter.hint_calls == []

    def test_stop_during_the_wait(self, home: Path, clock: FakeClock) -> None:
        _write(home, SCHEDULED)
        daemon = self._daemon(home, clock, FakeAdapter(clock=clock))
        daemon.iterate()
        daemon.stop_event.set()
        assert daemon.wait() == "stop"

    def test_polls_still_detect_a_suspension(self, home: Path, clock: FakeClock) -> None:
        _write(home, SCHEDULED)
        daemon = self._daemon(home, clock, FakeAdapter(clock=clock))
        daemon.iterate()
        stop_event = daemon.stop_event
        assert isinstance(stop_event, _TickingEvent)
        original = stop_event.wait

        def _suspended(timeout: float | None = None) -> bool:
            result = original(timeout)
            clock.advance(3600)  # the machine slept through this poll
            return result

        stop_event.wait = _suspended  # type: ignore[method-assign]
        assert daemon.wait() == "due"
        assert daemon.resumed == {"mon"}

    def test_busy_serving_is_not_a_suspension(self, home: Path, clock: FakeClock) -> None:
        _write(home, SCHEDULED)
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        daemon.iterate()
        launch = adapter.launch

        def _slow(*args, **kwargs):  # type: ignore[no-untyped-def]
            clock.advance(600)
            return launch(*args, **kwargs)

        adapter.launch = _slow  # type: ignore[method-assign]
        self._enqueue(daemon, "trigger")
        daemon.serve_controls()
        assert daemon.wait() in ("due", "control")
        assert daemon.resumed == set()

    def test_batches_are_bounded_so_scheduling_gets_a_turn(
        self, home: Path, clock: FakeClock
    ) -> None:
        _write(home, SCHEDULED)
        daemon = self._daemon(home, clock, FakeAdapter(clock=clock))
        daemon.iterate()
        ids = [self._enqueue(daemon, "pause") for _ in range(daemon_mod.CONTROL_BATCH + 3)]
        assert daemon.serve_controls() == daemon_mod.CONTROL_BATCH
        assert daemon.control is not None and daemon.control.has_requests()
        assert daemon.anything_due()  # the pause makes the monitor due before more requests
        daemon.iterate()
        assert daemon.serve_controls() == 3
        outcomes = [self._reply(daemon, i).outcome for i in ids]
        assert outcomes[0] == "paused" and set(outcomes[1:]) == {"already_paused"}

    def test_trigger_shares_the_iteration_bookkeeping(self, home: Path, clock: FakeClock) -> None:
        _write(home, SCHEDULED)
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        t0 = clock.now
        assert daemon.resumed == {"mon"}
        clock.advance(5)
        request_id = self._enqueue(daemon, "trigger")
        assert daemon.serve_controls() == 1
        result = self._reply(daemon, request_id)
        assert result.ok and result.outcome == "launched" and result.run_id == "run0001"
        assert daemon.resumed == set()
        assert daemon.next_check["mon"] == t0 + 5 + 300
        assert daemon.monitor_reports["mon"]["status"] == "running"
        heartbeat = read_heartbeat(daemon.heartbeat_path)
        assert heartbeat is not None
        assert heartbeat["monitor_reports"]["mon"]["run_id"] == "run0001"
        assert adapter.discover_calls == 1

    @pytest.mark.parametrize("failure", ["rename", "reply"])
    def test_later_claim_failure_does_not_discard_an_accepted_trigger(
        self, home: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, failure: str
    ) -> None:
        import os

        from conductor.service import control as ctl

        _write(home, SCHEDULED)
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        daemon.iterate()
        first = self._enqueue(daemon, "trigger")
        second = self._enqueue(daemon, "pause")
        assert daemon.control is not None
        endpoint = daemon.control
        for offset, request_id in enumerate((first, second)):
            os.utime(endpoint.requests / f"{request_id}.json", (1_000 + offset, 1_000 + offset))
        if failure == "reply":
            (endpoint.requests / f"{second}.json").write_text("{broken")
        rename = os.rename
        write_reply = endpoint._write_reply
        replies: list[str] = []

        def _rename(src: Path, dst: Path) -> None:
            if failure == "rename" and Path(src).name == f"{second}.json":
                raise OSError("claim failed")
            rename(src, dst)

        def _write_reply(request_id: str, result: ctl.ControlResult) -> None:
            if failure == "reply" and request_id == second:
                raise OSError("reply failed")
            write_reply(request_id, result)
            replies.append(request_id)

        monkeypatch.setattr(ctl.os, "rename", _rename)
        monkeypatch.setattr(endpoint, "_write_reply", _write_reply)
        assert daemon.serve_controls() == 1
        assert self._reply(daemon, first).outcome == "launched"
        assert len(adapter.launches) == 1
        assert not (endpoint.claimed / f"{first}.json").exists()
        assert daemon.serve_controls() == 0
        assert replies == [first]
        assert len(adapter.launches) == 1

    def test_overflowing_request_timestamp_does_not_stop_control_service(
        self, home: Path, clock: FakeClock
    ) -> None:
        import json

        _write(home, SCHEDULED)
        daemon = self._daemon(home, clock, FakeAdapter(clock=clock))
        invalid = self._enqueue(daemon, "pause")
        valid = self._enqueue(daemon, "pause")
        assert daemon.control is not None
        path = daemon.control.requests / f"{invalid}.json"
        payload = json.loads(path.read_text())
        payload["created_at"] = 10**400
        path.write_text(json.dumps(payload))
        assert daemon.serve_controls() == 1
        assert self._reply(daemon, invalid).code == "invalid_request"
        assert self._reply(daemon, valid).outcome == "paused"

    def test_invalid_reload_refuses_triggers_but_not_pauses(
        self, home: Path, clock: FakeClock
    ) -> None:
        _write(home, SCHEDULED)
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        daemon.iterate()
        _write(home, "monitors: [broken\n")
        daemon.reload()
        trigger = self._enqueue(daemon, "trigger")
        daemon.serve_controls()
        pause = self._enqueue(daemon, "pause")
        daemon.serve_controls()
        assert self._reply(daemon, trigger).code == "config_invalid"
        assert self._reply(daemon, pause).outcome == "paused"
        assert adapter.launches == []

    def test_requests_waiting_at_shutdown_are_refused(self, home: Path, clock: FakeClock) -> None:
        _write(home, SCHEDULED)
        daemon = self._daemon(home, clock, FakeAdapter(clock=clock))
        request_id = self._enqueue(daemon, "trigger")
        daemon.stop_event.set()
        assert daemon.serve_controls() == 1
        assert self._reply(daemon, request_id).code == "shutting_down"

    def test_completion_hint_wakes_a_queued_trigger_despite_a_long_check_interval(
        self, home: Path, clock: FakeClock
    ) -> None:
        _write(home, QUEUED)
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        daemon.iterate()
        first = self._enqueue(daemon, "trigger")
        daemon.serve_controls()
        assert self._reply(daemon, first).outcome == "launched"
        second = self._enqueue(daemon, "trigger")
        daemon.serve_controls()
        assert self._reply(daemon, second).outcome == "queued"
        assert daemon.manual_waits == {"mon": "run0001"}
        scans = adapter.discover_calls
        # Still running: the hint is asked about once a second, never a full scan.
        for _ in range(4):
            clock.advance(daemon_mod.HINT_INTERVAL_SECONDS)
            assert not daemon.check_completion_hints()
        assert adapter.hint_calls == ["run0001"] * 4
        assert adapter.discover_calls == scans
        adapter.end("run0001", "success", ended_at=clock.now)
        assert daemon.wait() == "hint"
        stop_event = daemon.stop_event
        assert isinstance(stop_event, _TickingEvent)
        assert sum(stop_event.waits) <= daemon_mod.HINT_INTERVAL_SECONDS + 0.5
        daemon.iterate()
        assert [r for _, r, _ in adapter.launches] == ["run0001", "run0002"]
        assert daemon.manual_waits == {}

    def test_inconclusive_hints_back_off(self, home: Path, clock: FakeClock) -> None:
        _write(home, QUEUED)
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        daemon.iterate()
        self._enqueue(daemon, "trigger")
        daemon.serve_controls()
        self._enqueue(daemon, "trigger")
        daemon.serve_controls()
        adapter.completion_hints["run0001"] = None
        for _ in range(60):
            clock.advance(1)
            daemon.check_completion_hints()
        assert 3 <= len(adapter.hint_calls) <= 7

    def test_an_unconfirmed_ended_hint_backs_off_instead_of_scanning_every_second(
        self, home: Path, clock: FakeClock
    ) -> None:
        _write(home, QUEUED)
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        daemon.iterate()
        self._enqueue(daemon, "trigger")
        daemon.serve_controls()
        self._enqueue(daemon, "trigger")
        daemon.serve_controls()
        adapter.completion_hints["run0001"] = True  # but the run is still live
        scans = adapter.discover_calls
        for _ in range(60):
            clock.advance(1)
            if daemon.check_completion_hints():
                daemon.iterate()
        assert len(adapter.launches) == 1
        assert adapter.discover_calls - scans <= 7

    def test_pause_suppresses_held_deadlines_and_resume_reconsiders_at_once(
        self, home: Path, clock: FakeClock
    ) -> None:
        _write(home, SCHEDULED.replace("schedule: 10m", "schedule: 10m\n    overlap: queue"))
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        t0 = clock.now
        daemon.iterate()
        clock.now = t0 + 600
        daemon.iterate()
        self._enqueue(daemon, "pause")
        daemon.serve_controls()
        daemon.iterate()
        adapter.end("run0001", "failed", ended_at=clock.now)
        clock.now = t0 + 900
        daemon.iterate()
        ms = daemon.store.load().monitors["mon"]
        assert ms.retry_at is not None and ms.schedule is not None and ms.schedule.work
        held_retry = ms.retry_at
        # Paused: neither the held retry nor schedule ticks wake the loop.
        assert "mon" not in daemon.deadlines
        clock.now = t0 + 3000
        daemon.iterate()
        assert daemon.sleep_seconds() == daemon_mod.HEARTBEAT_INTERVAL_SECONDS
        assert len(adapter.launches) == 1
        # Resume: reconsidered at once, the elapsed retry runs, its value untouched.
        self._enqueue(daemon, "resume")
        daemon.serve_controls()
        assert daemon.store.load().monitors["mon"].retry_at == held_retry
        assert daemon.sleep_seconds() == 0.0 and daemon.anything_due()
        daemon.iterate()
        assert len(adapter.launches) == 2

    def test_resume_honors_a_future_backoff(self, home: Path, clock: FakeClock) -> None:
        _write(home, SCHEDULED + "    restart: {backoff_initial: 10m, backoff_max: 1h}\n")
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        t0 = clock.now
        daemon.iterate()
        clock.now = t0 + 600
        daemon.iterate()
        self._enqueue(daemon, "pause")
        daemon.serve_controls()
        adapter.end("run0001", "failed", ended_at=t0 + 601)
        daemon.iterate()
        retry_at = daemon.store.load().monitors["mon"].retry_at
        assert retry_at == t0 + 1201
        clock.now = t0 + 700
        self._enqueue(daemon, "resume")
        daemon.serve_controls()
        daemon.iterate()
        assert len(adapter.launches) == 1
        assert retry_at in daemon._load_deadlines()["mon"]
        clock.now = t0 + 1200  # the next occurrence coalesces but cannot bypass backoff
        daemon.iterate()
        assert len(adapter.launches) == 1
        clock.now = retry_at
        daemon.iterate()
        assert len(adapter.launches) == 2

    def test_an_elapsed_blocked_deadline_does_not_delay_a_resumed_monitor(
        self, home: Path, clock: FakeClock
    ) -> None:
        _write(home, SCHEDULED)
        adapter = FakeAdapter(clock=clock)
        daemon = self._daemon(home, clock, adapter)
        t0 = clock.now
        daemon.iterate()
        adapter.add_run("stranger", None, None, ownership=None)
        clock.now = t0 + 600
        daemon.iterate()  # due work is blocked, so its deadline is suppressed
        assert daemon.blocked_deadlines["mon"]
        self._enqueue(daemon, "pause")
        daemon.serve_controls()
        adapter.runs.pop("stranger")
        self._enqueue(daemon, "resume")
        daemon.serve_controls()
        assert "mon" not in daemon.blocked_deadlines
        daemon.iterate()
        assert len(adapter.launches) == 1

    def test_removed_monitor_is_never_forced_due(self, home: Path, clock: FakeClock) -> None:
        _write(home, SCHEDULED)
        daemon = self._daemon(home, clock, FakeAdapter(clock=clock))
        daemon.iterate()
        self._enqueue(daemon, "pause")
        daemon.serve_controls()
        _write(home, "monitors: {}\n")
        daemon.reload()
        daemon.iterate()
        assert daemon.forced_due == set()
        assert daemon.sleep_seconds() == daemon_mod.HEARTBEAT_INTERVAL_SECONDS


class TestControlEndpointLifecycle:
    def test_once_honors_pauses_and_publishes_no_endpoint(
        self, home: Path, clock: FakeClock
    ) -> None:
        from conductor.service.control import descriptor_path
        from conductor.service.state import MonitorState, ServiceState, StateStore

        _write(home, VALID)
        StateStore(service_dir(home) / "state.json").save(
            ServiceState(monitors={"mon": MonitorState(paused_at=clock.now - 10)})
        )
        adapter = FakeAdapter(clock=clock)
        code = run_service(
            home, once=True, adapter=adapter, clock=clock, install_signal_handlers=False
        )
        assert code == EXIT_OK
        assert adapter.launches == []
        assert not descriptor_path(service_dir(home)).exists()
        heartbeat = read_heartbeat(service_dir(home) / HEARTBEAT_FILE_NAME)
        assert heartbeat is not None
        assert heartbeat["last_report"]["monitors"]["mon"]["status"] == "paused"

    def test_endpoint_is_published_while_running_and_retired_on_shutdown(
        self, home: Path, clock: FakeClock
    ) -> None:
        from conductor.service.control import descriptor_path, read_descriptor

        _write(home, VALID)
        adapter = FakeAdapter(clock=clock)
        stop_event = threading.Event()
        seen = {}
        original = adapter.launch

        def _launch(monitor, run_id, port):  # type: ignore[no-untyped-def]
            seen["descriptor"] = read_descriptor(service_dir(home))
            stop_event.set()
            return original(monitor, run_id, port)

        adapter.launch = _launch  # type: ignore[method-assign]
        code = run_service(
            home, adapter=adapter, clock=clock, stop_event=stop_event, install_signal_handlers=False
        )
        assert code == EXIT_OK
        assert seen["descriptor"] is not None
        assert not descriptor_path(service_dir(home)).exists()

    def test_invalid_initial_configuration_publishes_nothing(
        self, home: Path, clock: FakeClock
    ) -> None:
        from conductor.service.control import control_dir, descriptor_path

        _write(home, "monitors: [broken\n")
        code = run_service(
            home,
            adapter=FakeAdapter(clock=clock),
            clock=clock,
            stop_event=threading.Event(),
            install_signal_handlers=False,
        )
        assert code == EXIT_CONFIG
        assert not descriptor_path(service_dir(home)).exists()
        assert not control_dir(service_dir(home)).exists()

    def test_lock_contention_publishes_nothing(self, home: Path, clock: FakeClock) -> None:
        from conductor.service.control import descriptor_path

        _write(home, VALID)
        held = ServiceLock(service_dir(home) / LOCK_FILE_NAME)
        assert held.acquire()
        try:
            code = run_service(
                home,
                adapter=FakeAdapter(clock=clock),
                clock=clock,
                stop_event=threading.Event(),
                install_signal_handlers=False,
            )
        finally:
            held.release()
        assert code == EXIT_LOCKED
        assert not descriptor_path(service_dir(home)).exists()

    def test_state_deadlines_of_a_paused_monitor_keep_only_the_timeout(self) -> None:
        from conductor.service.state import ActivePass, MonitorState, ScheduleState, WorkItem

        ms = MonitorState(
            retry_at=50.0,
            paused_at=1.0,
            schedule=ScheduleState(
                key="k",
                anchor=0.0,
                cursor=0.0,
                next_due=60.0,
                work=WorkItem(due_at=0.0, queued_at=0.0, retry=True),
                active=ActivePass(run_id="r1", due_at=0.0, started_at=0.0, deadline=90.0),
            ),
        )
        assert daemon_mod.state_deadlines(ms) == [90.0]
        ms.paused_at = None
        assert sorted(daemon_mod.state_deadlines(ms)) == [50.0, 60.0, 90.0]
