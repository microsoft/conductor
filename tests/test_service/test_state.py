"""Persistence of the supervisor's operational state and heartbeat."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from conductor.service import state as state_mod
from conductor.service.state import (
    MonitorState,
    PendingLaunch,
    ServiceState,
    ServiceStateError,
    StateStore,
    read_heartbeat,
    write_heartbeat,
)
from conductor.service.supervisor import ServiceAdapter, Supervisor

from .conftest import load


def _sample() -> ServiceState:
    return ServiceState(
        monitors={
            "mon": MonitorState(
                spec="abc",
                failures=2,
                retry_at=123.5,
                last_run_id="run1",
                last_started_at=100.0,
                last_counted_run_id="run0",
                completed_spec=None,
                pending=PendingLaunch(
                    run_id="run2",
                    port=41000,
                    spec="abc",
                    created_at=120.0,
                    stage="unconfirmed",
                    candidate_pids=[11, 12],
                    helper_pid=10,
                    reason="timed out",
                ),
                last_error="boom",
                last_exit="failed",
                last_ended_at=110.0,
            )
        }
    )


class TestStateStore:
    def test_round_trip_preserves_pending_intent_and_accounting(self, tmp_path: Path) -> None:
        store = StateStore(tmp_path / "svc" / "state.json")
        store.save(_sample())
        assert StateStore(store.path).load() == _sample()

    def test_absent_file_is_empty_state(self, tmp_path: Path) -> None:
        assert StateStore(tmp_path / "state.json").load() == ServiceState()

    @pytest.mark.parametrize(
        "payload",
        [
            "{not json",
            "[]",
            json.dumps({"version": True, "monitors": {}}),
            json.dumps({"version": 1.0, "monitors": {}}),
            json.dumps({"version": 1}),
            json.dumps({"version": 1, "monitors": {}, "unknown": 1}),
            json.dumps({"version": 1, "monitors": {"m": {"unknown": 1}}}),
            json.dumps({"version": 99, "monitors": {}}),
            json.dumps({"version": 1, "monitors": {"m": {"failures": -1}}}),
            json.dumps({"version": 1, "monitors": {"m": {"last_run_id": "../x"}}}),
            json.dumps({"version": 1, "monitors": {"m": {"pending": {"run_id": "r1"}}}}),
            json.dumps(
                {
                    "version": 1,
                    "monitors": {
                        "m": {
                            "pending": {
                                "run_id": "r1",
                                "port": 1,
                                "spec": "s",
                                "created_at": 1,
                                "stage": "weird",
                            }
                        }
                    },
                }
            ),
        ],
    )
    def test_corrupt_or_unknown_state_is_an_error(self, tmp_path: Path, payload: str) -> None:
        path = tmp_path / "state.json"
        path.write_text(payload, encoding="utf-8")
        with pytest.raises(ServiceStateError):
            StateStore(path).load()

    @pytest.mark.parametrize(
        "timestamp",
        ["retry_at", "last_started_at", "last_ended_at", "pending.created_at"],
    )
    @pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), 10**400])
    def test_invalid_timestamp_blocks_reconciliation_before_adapter_calls(
        self, tmp_path: Path, timestamp: str, value: float | int
    ) -> None:
        payload = _sample().to_dict()
        monitor = payload["monitors"]["mon"]
        if timestamp == "pending.created_at":
            monitor["pending"]["created_at"] = value
        else:
            monitor[timestamp] = value
        with pytest.raises(ValueError, match="must be finite"):
            state_mod.state_from_dict(payload)

        path = tmp_path / "state.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        store = StateStore(path)
        with pytest.raises(ServiceStateError, match="must be finite"):
            store.load()

        adapter = Mock(spec=ServiceAdapter)
        config = load(tmp_path, "monitors:\n  mon:\n    workflow: ./wf.yaml\n")
        report = Supervisor(adapter, store).reconcile(config)
        assert report.error is not None
        assert "must be finite" in report.error
        assert adapter.mock_calls == []
        assert json.loads(path.read_text())["version"] == 1

    def test_omitted_optional_monitor_and_pending_fields_use_defaults(self) -> None:
        pending = {"run_id": "run1", "port": 1234, "spec": "abc", "created_at": 1}
        parsed = state_mod.state_from_dict(
            {"version": 1, "monitors": {"empty": {}, "launch": {"pending": pending}}}
        )
        assert parsed.monitors["empty"] == MonitorState()
        assert parsed.monitors["launch"].pending == PendingLaunch(**pending)

    def test_unknown_pending_fields_are_rejected(self) -> None:
        payload = _sample().to_dict()
        payload["monitors"]["mon"]["pending"]["unknown"] = True
        with pytest.raises(ValueError, match="unrecognized fields"):
            state_mod.state_from_dict(payload)

    def test_write_is_atomic_and_leaves_no_temp_files(self, tmp_path: Path) -> None:
        store = StateStore(tmp_path / "svc" / "state.json")
        store.save(_sample())
        store.save(ServiceState())
        assert sorted(p.name for p in store.path.parent.iterdir()) == ["state.json"]
        assert StateStore(store.path).load() == ServiceState()

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
    def test_state_is_owner_only(self, tmp_path: Path) -> None:
        store = StateStore(tmp_path / "svc" / "state.json")
        store.save(_sample())
        assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
        assert stat.S_IMODE(store.path.parent.stat().st_mode) == 0o700

    def test_failed_write_raises_and_keeps_the_previous_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = StateStore(tmp_path / "svc" / "state.json")
        store.save(_sample())

        def _boom(src: str, dst: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(state_mod.os, "replace", _boom)
        with pytest.raises(ServiceStateError, match="disk full"):
            store.save(ServiceState())
        monkeypatch.undo()
        assert store.load() == _sample()
        assert sorted(p.name for p in store.path.parent.iterdir()) == ["state.json"]

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
    def test_directory_permission_failure_surfaces_without_replacing_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = StateStore(tmp_path / "svc" / "state.json")
        store.save(_sample())

        def denied(path: object, mode: int) -> None:
            raise PermissionError("cannot tighten directory permissions")

        monkeypatch.setattr(state_mod.os, "chmod", denied)
        with pytest.raises(ServiceStateError, match="cannot tighten directory permissions"):
            store.save(ServiceState())
        assert store.load() == _sample()
        assert sorted(p.name for p in store.path.parent.iterdir()) == ["state.json"]

    def test_state_holds_identifiers_not_inputs_or_environment(self, tmp_path: Path) -> None:
        store = StateStore(tmp_path / "state.json")
        store.save(_sample())
        keys = set(json.loads(store.path.read_text())["monitors"]["mon"])
        assert not {"inputs", "env", "environment", "metadata"} & keys


class TestWindowsSharingViolation:
    def test_replace_is_retried_then_succeeds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_replace = os.replace
        calls = {"n": 0}

        def _flaky(src: str, dst: object) -> None:
            calls["n"] += 1
            if calls["n"] < 3:
                raise PermissionError("sharing violation")
            real_replace(src, dst)  # type: ignore[arg-type]

        monkeypatch.setattr(state_mod.sys, "platform", "win32")
        monkeypatch.setattr(state_mod.os, "replace", _flaky)
        monkeypatch.setattr(state_mod.time, "sleep", lambda _s: None)
        monkeypatch.setattr(state_mod.os, "chmod", lambda *_a: None)
        StateStore(tmp_path / "state.json").save(_sample())
        assert calls["n"] == 3

    def test_persistent_violation_is_bounded_and_surfaces(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = {"n": 0}

        def _locked(src: str, dst: object) -> None:
            calls["n"] += 1
            raise PermissionError("sharing violation")

        monkeypatch.setattr(state_mod.sys, "platform", "win32")
        monkeypatch.setattr(state_mod.os, "replace", _locked)
        monkeypatch.setattr(state_mod.time, "sleep", lambda _s: None)
        with pytest.raises(ServiceStateError):
            StateStore(tmp_path / "state.json").save(_sample())
        assert calls["n"] == state_mod._SHARING_VIOLATION_RETRIES


class TestHeartbeat:
    def test_round_trip(self, tmp_path: Path) -> None:
        path = tmp_path / "svc" / "heartbeat.json"
        write_heartbeat(path, {"pid": 1, "updated_at_epoch": 2.0})
        assert read_heartbeat(path) == {"pid": 1, "updated_at_epoch": 2.0}

    def test_absent_and_corrupt(self, tmp_path: Path) -> None:
        path = tmp_path / "heartbeat.json"
        assert read_heartbeat(path) is None
        path.write_text("[1]", encoding="utf-8")
        with pytest.raises(ServiceStateError):
            read_heartbeat(path)
