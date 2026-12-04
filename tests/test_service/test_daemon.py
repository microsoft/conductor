"""The supervisor process loop: configuration, scheduling, heartbeat, shutdown."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from conductor.service import daemon as daemon_mod
from conductor.service.config import config_path, service_dir
from conductor.service.daemon import (
    EXIT_CONFIG,
    EXIT_LOCKED,
    EXIT_OK,
    _Daemon,
    run_service,
)
from conductor.service.lock import LOCK_FILE_NAME, ServiceLock
from conductor.service.state import HEARTBEAT_FILE_NAME, read_heartbeat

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


class TestScheduling:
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
