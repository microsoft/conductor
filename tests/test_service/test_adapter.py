"""The CLI integration adapter: ownership, identity, launching and stopping."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import psutil
import pytest

from conductor.cli.pid import Liveness
from conductor.exceptions import BackgroundLaunchUnconfirmedError
from conductor.fleet.records import write_run_record
from conductor.service import adapter as adapter_mod
from conductor.service.adapter import (
    CliServiceAdapter,
    console_interpreter,
    read_root_ownership,
)
from conductor.service.state import PendingLaunch
from conductor.service.supervisor import (
    DiscoveryError,
    LiveRun,
    Ownership,
    PendingEvidence,
    ProcessIdentity,
)

from .conftest import iso, load, make_record

NOW = 1_800_000_000.0


def _event(kind: str, data: dict[str, Any]) -> str:
    return json.dumps({"type": kind, "timestamp": 1.0, "data": data})


def _tags(monitor: str = "mon", spec: str = "abc") -> dict[str, str]:
    return {
        "conductor_service": "true",
        "conductor_service_monitor": monitor,
        "conductor_service_spec": spec,
    }


class TestRootOwnership:
    def test_reads_tags_from_the_first_root_event_not_nested_ones(self, tmp_path: Path) -> None:
        log = tmp_path / "run.events.jsonl"
        log.write_text(
            "\n".join(
                [
                    _event("agent_started", {"agent_name": "x"}),
                    _event(
                        "workflow_started",
                        {"metadata": _tags("nested", "n"), "subworkflow_path": ["child"]},
                    ),
                    _event("workflow_started", {"metadata": _tags()}),
                    _event("workflow_started", {"metadata": _tags("later", "l")}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        assert read_root_ownership(str(log)) == Ownership(True, "mon", "abc")

    def test_untagged_run(self, tmp_path: Path) -> None:
        log = tmp_path / "run.events.jsonl"
        log.write_text(_event("workflow_started", {"metadata": {"k": "v"}}) + "\n")
        assert read_root_ownership(str(log)) == Ownership(tagged=False)

    @pytest.mark.parametrize(
        "content",
        [
            "",
            _event("agent_started", {}) + "\n",
            '{"type": "workflow_started", "data": {"meta',
        ],
    )
    def test_partial_logs_are_unknown(self, tmp_path: Path, content: str) -> None:
        log = tmp_path / "run.events.jsonl"
        log.write_text(content, encoding="utf-8")
        assert read_root_ownership(str(log)) is None

    def test_missing_log_is_unknown(self, tmp_path: Path) -> None:
        assert read_root_ownership(str(tmp_path / "absent.jsonl")) is None
        assert read_root_ownership("") is None

    def test_read_error_logs_the_path_and_reason(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        log = tmp_path / "run.events.jsonl"
        with patch("builtins.open", side_effect=PermissionError("access denied")):
            assert read_root_ownership(str(log)) is None
        assert str(log) in caplog.text
        assert "access denied" in caplog.text

    def test_tag_without_monitor_or_spec_is_unknown(self, tmp_path: Path) -> None:
        log = tmp_path / "run.events.jsonl"
        log.write_text(_event("workflow_started", {"metadata": {"conductor_service": "true"}}))
        assert read_root_ownership(str(log)) is None

    def test_confirmed_ownership_is_cached_but_unknown_is_not(self, tmp_path: Path) -> None:
        log = tmp_path / "run.events.jsonl"
        record = make_record("r1")
        record = type(record)(**{**record.to_dict(), "event_log_path": str(log)})
        adapter = CliServiceAdapter(interpreter="python")
        assert adapter.ownership(record) is None
        log.write_text(_event("workflow_started", {"metadata": _tags()}) + "\n")
        assert adapter.ownership(record) == Ownership(True, "mon", "abc")
        log.unlink()
        assert adapter.ownership(record) == Ownership(True, "mon", "abc")


class _FakeProc:
    def __init__(self, created: float) -> None:
        self.created = created

    def create_time(self) -> float:
        return self.created


def _psutil(created: float | Exception, boot: float = NOW - 86400) -> Any:
    def _process(pid: int) -> Any:
        if isinstance(created, Exception):
            raise created
        return _FakeProc(created)

    return patch.multiple(psutil, Process=_process, boot_time=lambda: boot)


class TestIdentity:
    def _identity(
        self,
        *,
        liveness: Liveness = Liveness.ALIVE,
        created: float | Exception = NOW - 1,
        boot: float = NOW - 86400,
        info: dict[str, Any] | None = None,
        started: float = NOW,
    ) -> ProcessIdentity | None:
        record = make_record("r1", pid=4242, started_at=started)
        with (
            patch("conductor.cli.pid.process_liveness", return_value=liveness),
            _psutil(created, boot),
            patch.object(adapter_mod, "probe_dashboard", return_value=info),
        ):
            return CliServiceAdapter(interpreter="python").identity(record)

    def test_dead_pid_is_gone(self) -> None:
        assert self._identity(liveness=Liveness.DEAD) is None

    def test_reused_pid_is_gone(self) -> None:
        assert self._identity(created=NOW + 600) is None

    def test_record_from_before_reboot_is_gone(self) -> None:
        assert self._identity(boot=NOW + 100, created=NOW + 200) is None

    def test_dashboard_confirming_pid_and_run_id(self) -> None:
        assert self._identity(info={"pid": 4242, "run_id": "r1"}) is ProcessIdentity.CONFIRMED

    @pytest.mark.parametrize(
        "info",
        [None, {"pid": 4242, "run_id": "other"}, {"pid": 9, "run_id": "r1"}, {"pid": 4242}],
    )
    def test_unanswered_or_mismatched_dashboard_is_not_death(
        self, info: dict[str, Any] | None
    ) -> None:
        assert self._identity(info=info) is ProcessIdentity.ALIVE

    def test_unverifiable_start_time_is_unknown(self) -> None:
        assert self._identity(created=psutil.AccessDenied(4242)) is ProcessIdentity.UNKNOWN


class TestDiscovery:
    def test_corrupt_record_makes_discovery_fail(self) -> None:
        from conductor.fleet.records import run_records_dir

        (run_records_dir() / "deadbeef.json").write_text("{corrupt", encoding="utf-8")
        with pytest.raises(DiscoveryError, match="malformed"):
            CliServiceAdapter(interpreter="python").discover()

    def test_classifies_live_records(self, tmp_path: Path) -> None:
        log = tmp_path / "run.events.jsonl"
        log.write_text(_event("workflow_started", {"metadata": _tags()}) + "\n")
        record = make_record("abc12345", pid=os.getpid(), started_at=NOW)
        record = type(record)(**{**record.to_dict(), "event_log_path": str(log)})
        write_run_record(record)
        adapter = CliServiceAdapter(interpreter="python")
        with (
            patch.object(adapter, "identity", return_value=ProcessIdentity.CONFIRMED),
            patch.object(adapter, "_at_gate", return_value=True),
        ):
            inventory = adapter.discover()
        assert [(r.run_id, r.ownership, r.at_gate) for r in inventory.runs] == [
            ("abc12345", Ownership(True, "mon", "abc"), True)
        ]

    def test_cached_ownership_does_not_hide_unreadable_gate_evidence(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        log = tmp_path / "run.events.jsonl"
        log.write_text(_event("workflow_started", {"metadata": _tags()}) + "\n")
        record = make_record("r1")
        record = type(record)(**{**record.to_dict(), "event_log_path": str(log)})
        adapter = CliServiceAdapter(interpreter="python")
        assert adapter.ownership(record) == Ownership(True, "mon", "abc")
        with (
            patch("conductor.fleet.records.scan_run_records", return_value=[record]),
            patch.object(adapter, "identity", return_value=ProcessIdentity.CONFIRMED),
            patch("builtins.open", side_effect=PermissionError("access denied")),
        ):
            inventory = adapter.discover()
        assert inventory.runs[0].at_gate is True
        assert inventory.runs[0].ownership == Ownership(True, "mon", "abc")
        assert repr(str(log)) in caplog.text
        assert "access denied" in caplog.text


class TestGateEvidence:
    @pytest.mark.parametrize(
        ("events", "at_gate"),
        [
            (
                [
                    ("gate_presented", {"agent_name": "review", "subworkflow_path": ["a"]}),
                    ("gate_resolved", {"agent_name": "review"}),
                ],
                True,
            ),
            (
                [
                    ("gate_presented", {"agent_name": "review", "subworkflow_path": ["a"]}),
                    ("gate_presented", {"agent_name": "review", "subworkflow_path": ["b"]}),
                    ("gate_resolved", {"agent_name": "review", "subworkflow_path": ["a"]}),
                ],
                True,
            ),
            (
                [
                    (
                        "gate_presented",
                        {"agent_name": "review", "subworkflow_path": ["a", "child"]},
                    ),
                    ("workflow_started", {"subworkflow_path": ["b"]}),
                    ("workflow_completed", {"subworkflow_path": ["b"]}),
                ],
                True,
            ),
            (
                [
                    ("gate_presented", {"agent_name": "review", "subworkflow_path": ["a"]}),
                    ("gate_resolved", {"agent_name": "review", "subworkflow_path": ["a"]}),
                ],
                False,
            ),
            (
                [
                    ("gate_presented", {"agent_name": "review", "prompt_id": "first"}),
                    ("gate_resolved", {"agent_name": "review", "prompt_id": "other"}),
                ],
                True,
            ),
            (
                [
                    ("gate_presented", {"agent_name": "review", "prompt_id": "first"}),
                    ("questions_completed", {"agent_name": "review"}),
                ],
                False,
            ),
            (
                [
                    (
                        "gate_presented",
                        {
                            "agent_name": "ask",
                            "prompt_id": "question-1",
                            "step_type": "questions",
                            "subworkflow_path": ["a", "child"],
                        },
                    ),
                    (
                        "gate_resolved",
                        {
                            "agent_name": "ask",
                            "selected_option": "__free_text__",
                            "route": "",
                            "additional_input": {"answer": "yes"},
                            "prompt_id": "question-1",
                            "step_type": "questions",
                            "subworkflow_path": ["a", "child"],
                        },
                    ),
                ],
                False,
            ),
            (
                [
                    (
                        "gate_presented",
                        {
                            "agent_name": "ask",
                            "prompt_id": "question-1",
                            "step_type": "questions",
                            "subworkflow_path": ["a", "child"],
                        },
                    ),
                    (
                        "questions_completed",
                        {
                            "agent_name": "ask",
                            "outcome": "completed",
                            "answered_count": 1,
                            "subworkflow_path": ["a", "child"],
                        },
                    ),
                ],
                False,
            ),
            (
                [
                    ("gate_presented", {"agent_name": "review", "subworkflow_path": ["a"]}),
                    ("workflow_started", {}),
                ],
                False,
            ),
        ],
    )
    def test_tracks_gates_by_context(
        self, tmp_path: Path, events: list[tuple[str, dict[str, Any]]], at_gate: bool
    ) -> None:
        log = tmp_path / "run.events.jsonl"
        log.write_text(
            _event("workflow_started", {})
            + "\n"
            + "\n".join(_event(kind, data) for kind, data in events)
            + "\n"
        )
        record = make_record("r1")
        record = type(record)(**{**record.to_dict(), "event_log_path": str(log)})
        assert CliServiceAdapter(interpreter="python")._at_gate(record) is at_gate

    @pytest.mark.parametrize(
        "content",
        [
            b"",
            b"\xff\n",
            b'{"type": "gate_presented", "data": {"agent_name":',
            b'{"type": "gate_presented", "data": {}}\n',
            b'{"type": "workflow_started", "data": {"subworkflow_path": "child"}}\n',
        ],
    )
    def test_incomplete_gate_evidence_blocks_stops(
        self, tmp_path: Path, content: bytes, caplog: pytest.LogCaptureFixture
    ) -> None:
        log = tmp_path / "run.events.jsonl"
        log.write_bytes(content)
        record = make_record("r1")
        record = type(record)(**{**record.to_dict(), "event_log_path": str(log)})
        assert CliServiceAdapter(interpreter="python")._at_gate(record) is True
        assert repr(str(log)) in caplog.text
        assert "Could not read gate state" in caplog.text


class TestPendingEvidence:
    def _pending(self, **kwargs: Any) -> PendingLaunch:
        base = {"run_id": "p1", "port": 45001, "spec": "s", "created_at": NOW}
        return PendingLaunch(**{**base, **kwargs})

    def test_terminal_record_means_completed(self) -> None:
        adapter = CliServiceAdapter(interpreter="python")
        with patch.object(adapter, "terminal", return_value=object()):
            assert adapter.check_pending(self._pending()).evidence is PendingEvidence.COMPLETED

    def test_dashboard_answering_for_the_run_means_unrecorded(self) -> None:
        adapter = CliServiceAdapter(interpreter="python")
        with (
            patch.object(adapter, "terminal", return_value=None),
            patch.object(adapter_mod, "probe_dashboard", return_value={"run_id": "p1", "pid": 7}),
        ):
            check = adapter.check_pending(self._pending())
        assert check.evidence is PendingEvidence.UNRECORDED
        assert check.dashboard_pid == 7

    def test_surviving_processes_keep_it_unknown(self) -> None:
        adapter = CliServiceAdapter(interpreter="python")
        with (
            patch.object(adapter, "terminal", return_value=None),
            patch.object(adapter_mod, "probe_dashboard", return_value=None),
            patch.object(adapter, "_pending_processes", return_value=["PID 9"]),
        ):
            assert adapter.check_pending(self._pending()).evidence is PendingEvidence.UNKNOWN

    def test_failed_scan_is_not_proof_of_absence(self) -> None:
        adapter = CliServiceAdapter(interpreter="python")
        with (
            patch.object(adapter, "terminal", return_value=None),
            patch.object(adapter_mod, "probe_dashboard", return_value=None),
            patch.object(adapter, "_pending_processes", side_effect=psutil.Error("no")),
        ):
            assert adapter.check_pending(self._pending()).evidence is PendingEvidence.UNKNOWN

    def test_no_evidence_at_all_means_absent(self) -> None:
        adapter = CliServiceAdapter(interpreter="python")
        with (
            patch.object(adapter, "terminal", return_value=None),
            patch.object(adapter_mod, "probe_dashboard", return_value=None),
            patch.object(adapter, "_pending_processes", return_value=[]),
        ):
            assert adapter.check_pending(self._pending()).evidence is PendingEvidence.ABSENT

    def test_process_scan_matches_the_pending_port_and_helpers(self) -> None:
        procs = [
            SimpleNamespace(
                info={
                    "pid": 10,
                    "cmdline": ["py", "-m", "conductor", "run", "--web-port", "45001"],
                    "create_time": NOW + 1,
                }
            ),
            SimpleNamespace(
                info={
                    "pid": 11,
                    "cmdline": ["py", "-P", "-m", "conductor.cli.bg_launcher"],
                    "create_time": NOW + 1,
                }
            ),
            SimpleNamespace(
                info={
                    "pid": 12,
                    "cmdline": ["py", "-m", "conductor", "run", "--web-port", "45001"],
                    "create_time": NOW - 100,
                }
            ),
            SimpleNamespace(info={"pid": 13, "cmdline": ["vim"], "create_time": NOW + 1}),
        ]
        adapter = CliServiceAdapter(interpreter="python")
        with patch.object(psutil, "process_iter", return_value=procs):
            found = adapter._pending_processes(self._pending())
        assert found == ["PID 10 (run on port 45001)", "PID 11 (launch helper)"]

    @pytest.mark.parametrize(
        ("cmdline", "created", "evidence"),
        [
            (None, NOW + 1, PendingEvidence.UNKNOWN),
            ([], NOW + 1, PendingEvidence.UNKNOWN),
            (None, None, PendingEvidence.UNKNOWN),
            (
                ["py", "-m", "conductor", "run", "--web-port", "45001"],
                None,
                PendingEvidence.UNKNOWN,
            ),
            (None, NOW - 100, PendingEvidence.ABSENT),
            (["vim"], None, PendingEvidence.ABSENT),
        ],
    )
    def test_real_classifier_requires_positive_process_exclusion(
        self, cmdline: list[str] | None, created: float | None, evidence: PendingEvidence
    ) -> None:
        proc = SimpleNamespace(info={"pid": 10, "cmdline": cmdline, "create_time": created})
        adapter = CliServiceAdapter(interpreter="python")
        with (
            patch.object(adapter, "terminal", return_value=None),
            patch.object(adapter_mod, "probe_dashboard", return_value=None),
            patch.object(psutil, "process_iter", return_value=[proc]),
        ):
            result = adapter.check_pending(self._pending())
        assert result.evidence is evidence
        if evidence is PendingEvidence.UNKNOWN:
            assert "PID 10" in result.detail

    def test_access_denied_process_keeps_pending_unknown(self) -> None:
        class InaccessibleProcess:
            @property
            def info(self) -> Any:
                raise psutil.AccessDenied(10)

        adapter = CliServiceAdapter(interpreter="python")
        with (
            patch.object(adapter, "terminal", return_value=None),
            patch.object(adapter_mod, "probe_dashboard", return_value=None),
            patch.object(psutil, "process_iter", return_value=[InaccessibleProcess()]),
        ):
            result = adapter.check_pending(self._pending())
        assert result.evidence is PendingEvidence.UNKNOWN
        assert "inaccessible" in result.detail


class TestCompletionHint:
    """The cheap per-run hint that a queued trigger's blocking pass has ended."""

    def _terminal(self, run_id: str) -> None:
        from conductor.fleet.records import TerminalRunRecord, write_terminal_record

        write_terminal_record(
            TerminalRunRecord(
                run_id=run_id,
                workflow_path="/w/wf.yaml",
                workflow_name="wf",
                started_at=iso(NOW),
                ended_at=iso(NOW + 1),
                status="success",
                output={},
                error_type=None,
                error_message=None,
                total_tokens=None,
                total_cost_usd=None,
                unpriced_agent_count=0,
                event_log_path="/tmp/x.events.jsonl",
                bg_stderr_log=None,
                bg_stdout_log=None,
            )
        )

    def _no_heavy_probes(self) -> Any:
        return (
            patch.object(adapter_mod, "probe_dashboard", side_effect=AssertionError("probe")),
            patch(
                "conductor.fleet.records.scan_run_records",
                side_effect=AssertionError("full scan"),
            ),
            patch("conductor.cli.app.stop_records", side_effect=AssertionError("stop")),
        )

    def test_terminal_record_means_ended(self) -> None:
        self._terminal("run0001")
        probe, scan, stop = self._no_heavy_probes()
        with probe, scan, stop:
            assert CliServiceAdapter(interpreter="py").completion_hint("run0001") is True

    def test_live_record_with_a_live_process_means_running(self) -> None:
        write_run_record(make_record("run0002", pid=os.getpid()))
        probe, scan, stop = self._no_heavy_probes()
        with probe, scan, stop:
            assert CliServiceAdapter(interpreter="py").completion_hint("run0002") is False

    def test_live_record_with_a_dead_process_means_ended_without_pruning(self) -> None:
        from conductor.fleet.records import run_records_dir

        write_run_record(make_record("run0003", pid=4242))
        with patch("conductor.cli.pid.is_process_alive", return_value=False):
            assert CliServiceAdapter(interpreter="py").completion_hint("run0003") is True
        assert (run_records_dir() / "run0003.json").exists()

    def test_absent_or_unreadable_evidence_is_inconclusive(self) -> None:
        from conductor.fleet.records import run_records_dir

        adapter = CliServiceAdapter(interpreter="py")
        assert adapter.completion_hint("run0004") is None
        corrupt = run_records_dir() / "run0005.json"
        corrupt.write_text("{corrupt", encoding="utf-8")
        assert adapter.completion_hint("run0005") is None
        assert corrupt.exists()
        with patch("conductor.fleet.records.read_terminal_record", side_effect=OSError("denied")):
            assert adapter.completion_hint("run0004") is None


class TestLaunch:
    def _monitor(self, tmp_path: Path, extra: str = ""):
        return load(
            tmp_path,
            "monitors:\n  mon:\n    workflow: ./wf.yaml\n    inputs: {flag: 'true', n: 3}\n"
            "    metadata: {team: core}\n    env: {SECRET_NAME: s3cr3t}\n    provider: copilot\n"
            + extra,
        ).monitors["mon"]

    def test_forwards_a_typed_tagged_reparented_launch(self, tmp_path: Path) -> None:
        monitor = self._monitor(tmp_path)
        launch = SimpleNamespace(
            url="http://127.0.0.1:45001", still_running=True, run_record_written=True
        )
        before = dict(os.environ)
        with patch("conductor.cli.bg_runner.launch_background", return_value=launch) as mock:
            outcome = CliServiceAdapter(interpreter="/py/python", windowless=False).launch(
                monitor, "run0001", 45001
            )
        assert outcome.kind == "launched"
        kwargs = mock.call_args.kwargs
        assert kwargs["workflow_path"] == tmp_path / "wf.yaml"
        assert kwargs["inputs"] == {"flag": "true", "n": 3}
        assert kwargs["metadata"] == {
            "team": "core",
            "conductor_service": "true",
            "conductor_service_monitor": "mon",
            "conductor_service_spec": monitor.spec.spec_hash,
        }
        assert kwargs["run_id"] == "run0001" and kwargs["web_port"] == 45001
        assert kwargs["reparent"] is True
        assert kwargs["env_overrides"] == {"SECRET_NAME": "s3cr3t"}
        assert kwargs["interpreter"] == "/py/python"
        assert kwargs["cwd"] == tmp_path
        assert kwargs["provider_override"] == "copilot"
        assert kwargs["skip_gates"] is False
        assert dict(os.environ) == before

    def test_unconfirmed_launch_keeps_its_evidence(self, tmp_path: Path) -> None:
        error = BackgroundLaunchUnconfirmedError(
            run_id="run0001",
            web_port=45001,
            reason="survived",
            log_pattern="x",
            surviving_pids=(5, 6),
            child_pid=7,
            helper_pid=8,
            helper_reaped=False,
        )
        with patch("conductor.cli.bg_runner.launch_background", side_effect=error):
            outcome = CliServiceAdapter(interpreter="py").launch(
                self._monitor(tmp_path), "run0001", 45001
            )
        assert outcome.kind == "unconfirmed"
        assert outcome.candidate_pids == (5, 6, 7)
        assert outcome.helper_pid == 8

    def test_confirmed_failure(self, tmp_path: Path) -> None:
        with patch(
            "conductor.cli.bg_runner.launch_background", side_effect=RuntimeError("exited 2")
        ):
            outcome = CliServiceAdapter(interpreter="py").launch(self._monitor(tmp_path), "r", 1)
        assert (outcome.kind, outcome.error) == ("failed", "exited 2")

    def test_registry_resolution_failure_spawns_nothing(self, tmp_path: Path) -> None:
        monitor = load(tmp_path, "monitors:\n  mon:\n    workflow: wf@nowhere\n").monitors["mon"]
        with patch("conductor.cli.bg_runner.launch_background") as mock:
            outcome = CliServiceAdapter(interpreter="py").launch(monitor, "r", 1)
        assert outcome.kind == "failed"
        mock.assert_not_called()

    def test_registry_reference_is_resolved_at_launch(self, tmp_path: Path) -> None:
        monitor = load(tmp_path, "monitors:\n  mon:\n    workflow: wf@team\n").monitors["mon"]
        launch = SimpleNamespace(url="u", still_running=True, run_record_written=True)
        with (
            patch("conductor.registry.resolver.resolve_ref", return_value="ref") as resolve,
            patch("conductor.registry.cache.resolve_and_fetch", return_value=Path("/c/wf.yaml")),
            patch("conductor.cli.bg_runner.launch_background", return_value=launch) as mock,
        ):
            CliServiceAdapter(interpreter="py").launch(monitor, "r", 1)
        resolve.assert_called_once_with("wf@team")
        assert mock.call_args.kwargs["workflow_path"] == Path("/c/wf.yaml")


class TestScheduledLaunch:
    def _monitor(self, tmp_path: Path, extra: str = ""):
        return load(
            tmp_path,
            "monitors:\n  mon:\n    workflow: ./wf.yaml\n    schedule: 15m\n" + extra,
        ).monitors["mon"]

    def _launch(self) -> SimpleNamespace:
        return SimpleNamespace(url="u", still_running=True, run_record_written=True)

    def test_stamps_the_occurrence_and_forwards_policies(self, tmp_path: Path) -> None:
        from conductor.service.metadata import parse_due_at
        from conductor.service.supervisor import Occurrence

        monitor = self._monitor(tmp_path)
        with patch(
            "conductor.cli.bg_runner.launch_background", return_value=self._launch()
        ) as mock:
            CliServiceAdapter(interpreter="py").launch(
                monitor, "run0001", 45001, Occurrence(due_at=NOW, missed=True)
            )
        kwargs = mock.call_args.kwargs
        metadata = kwargs["metadata"]
        assert metadata["conductor_service_missed"] == "true"
        assert parse_due_at(metadata["conductor_service_due_at"]) == NOW
        assert all(isinstance(v, str) for v in metadata.values())
        assert kwargs["gates"] == "fail"
        assert kwargs["exit_on_completion"] is True
        assert kwargs["skip_gates"] is False

    def test_skip_policy_is_forwarded(self, tmp_path: Path) -> None:
        from conductor.service.supervisor import Occurrence

        monitor = self._monitor(tmp_path, "    gates: skip\n")
        with patch(
            "conductor.cli.bg_runner.launch_background", return_value=self._launch()
        ) as mock:
            CliServiceAdapter(interpreter="py").launch(monitor, "r", 1, Occurrence(due_at=NOW))
        assert mock.call_args.kwargs["gates"] == "skip"
        assert mock.call_args.kwargs["skip_gates"] is True
        assert mock.call_args.kwargs["metadata"]["conductor_service_missed"] == "false"

    def test_long_lived_launch_is_unchanged(self, tmp_path: Path) -> None:
        monitor = load(tmp_path, "monitors:\n  mon:\n    workflow: ./wf.yaml\n").monitors["mon"]
        with patch(
            "conductor.cli.bg_runner.launch_background", return_value=self._launch()
        ) as mock:
            CliServiceAdapter(interpreter="py").launch(monitor, "r", 1)
        kwargs = mock.call_args.kwargs
        assert "gates" not in kwargs and "exit_on_completion" not in kwargs
        assert not any(k.startswith("conductor_service_due") for k in kwargs["metadata"])

    def test_each_pass_resolves_the_registry_reference_afresh(self, tmp_path: Path) -> None:
        from conductor.service.supervisor import Occurrence

        monitor = load(
            tmp_path, "monitors:\n  mon:\n    workflow: wf@team\n    schedule: 15m\n"
        ).monitors["mon"]
        with (
            patch("conductor.registry.resolver.resolve_ref", return_value="ref") as resolve,
            patch(
                "conductor.registry.cache.resolve_and_fetch",
                side_effect=[Path("/c/v1/wf.yaml"), Path("/c/v2/wf.yaml")],
            ),
            patch("conductor.cli.bg_runner.launch_background", return_value=self._launch()) as mock,
        ):
            adapter = CliServiceAdapter(interpreter="py")
            adapter.launch(monitor, "r1", 1, Occurrence(due_at=NOW))
            adapter.launch(monitor, "r2", 2, Occurrence(due_at=NOW + 900))
        assert resolve.call_count == 2
        paths = [c.kwargs["workflow_path"] for c in mock.call_args_list]
        assert paths == [Path("/c/v1/wf.yaml"), Path("/c/v2/wf.yaml")]

    def test_quick_failure_reports_the_terminal_error(self, tmp_path: Path) -> None:
        from conductor.fleet.records import TerminalRunRecord, write_terminal_record
        from conductor.service.supervisor import Occurrence

        write_terminal_record(
            TerminalRunRecord(
                run_id="run0001",
                workflow_path="/w/wf.yaml",
                workflow_name="wf",
                started_at=iso(NOW),
                ended_at=iso(NOW + 1),
                status="failed",
                output={},
                error_type="HumanGatePolicyError",
                error_message="Human gate 'approve' needs a human decision",
                total_tokens=None,
                total_cost_usd=None,
                unpriced_agent_count=0,
                event_log_path="/tmp/x.events.jsonl",
                bg_stderr_log=None,
                bg_stdout_log=None,
            )
        )
        with patch(
            "conductor.cli.bg_runner.launch_background",
            side_effect=RuntimeError("process exited with code 1"),
        ):
            outcome = CliServiceAdapter(interpreter="py").launch(
                self._monitor(tmp_path), "run0001", 1, Occurrence(due_at=NOW)
            )
        assert outcome.kind == "failed"
        assert outcome.error == "process exited with code 1"
        assert outcome.terminal is not None
        assert outcome.terminal.status == "failed"
        assert outcome.terminal.error == (
            "HumanGatePolicyError: Human gate 'approve' needs a human decision"
        )

    def test_unconfirmed_survivor_is_not_read_as_completed(self, tmp_path: Path) -> None:
        from conductor.service.supervisor import Occurrence

        error = BackgroundLaunchUnconfirmedError(
            run_id="run0001",
            web_port=1,
            reason="survived",
            log_pattern="x",
            surviving_pids=(5,),
            child_pid=7,
            helper_pid=None,
            helper_reaped=True,
        )
        with (
            patch("conductor.cli.bg_runner.launch_background", side_effect=error),
            patch.object(CliServiceAdapter, "terminal") as terminal,
        ):
            outcome = CliServiceAdapter(interpreter="py").launch(
                self._monitor(tmp_path), "run0001", 1, Occurrence(due_at=NOW)
            )
        assert outcome.kind == "unconfirmed"
        terminal.assert_not_called()

    def test_unreadable_terminal_keeps_a_failed_launch_unconfirmed(self, tmp_path: Path) -> None:
        with (
            patch(
                "conductor.cli.bg_runner.launch_background",
                side_effect=RuntimeError("readiness failed"),
            ),
            patch.object(
                CliServiceAdapter, "terminal", side_effect=DiscoveryError("permission denied")
            ),
        ):
            outcome = CliServiceAdapter(interpreter="py").launch(self._monitor(tmp_path), "r", 1)
        assert outcome.kind == "unconfirmed"
        assert outcome.error is not None
        assert "terminal evidence unreadable: permission denied" in outcome.error


class TestTimeoutStop:
    def test_stops_a_confirmed_pass_even_at_a_gate(self) -> None:
        record = make_record("r1")
        run = LiveRun(record, Ownership(True, "m", "s"), ProcessIdentity.CONFIRMED, at_gate=True)
        outcome = SimpleNamespace(stopped=[record], failed=[])
        with (
            patch("conductor.cli.app.stop_records", return_value=outcome) as stop,
            patch.object(CliServiceAdapter, "_at_gate", return_value=True) as gate,
        ):
            result = CliServiceAdapter(interpreter="py").stop_timed_out(run)
        assert (result.run_id, result.stopped) == ("r1", True)
        assert stop.call_args.kwargs == {"strict_identity": True}
        gate.assert_not_called()

    @pytest.mark.parametrize("identity", [ProcessIdentity.ALIVE, ProcessIdentity.UNKNOWN])
    def test_refuses_an_unconfirmed_identity(self, identity: ProcessIdentity) -> None:
        run = LiveRun(make_record("r1"), Ownership(True, "m", "s"), identity, at_gate=True)
        with patch("conductor.cli.app.stop_records") as stop:
            result = CliServiceAdapter(interpreter="py").stop_timed_out(run)
        assert result.stopped is False
        stop.assert_not_called()

    def test_reports_an_unconfirmed_death(self) -> None:
        record = make_record("r1")
        run = LiveRun(record, Ownership(True, "m", "s"), ProcessIdentity.CONFIRMED)
        outcome = SimpleNamespace(stopped=[], failed=[(record, "still alive")])
        with patch("conductor.cli.app.stop_records", return_value=outcome):
            result = CliServiceAdapter(interpreter="py").stop_timed_out(run)
        assert (result.stopped, result.outcome) == (False, "still alive")


class TestStop:
    def test_delegates_to_the_strict_stop_ladder(self) -> None:
        record = make_record("r1")
        run = LiveRun(record, Ownership(True, "m", "s"), ProcessIdentity.CONFIRMED)
        outcome = SimpleNamespace(stopped=[record], failed=[])
        with (
            patch("conductor.cli.app.stop_records", return_value=outcome) as mock,
            patch.object(CliServiceAdapter, "_at_gate", return_value=False),
        ):
            results = CliServiceAdapter(interpreter="py").stop([run])
        assert mock.call_args.kwargs == {"strict_identity": True}
        assert [(r.run_id, r.stopped) for r in results] == [("r1", True)]

    def test_reports_unconfirmed_stops(self) -> None:
        record = make_record("r1")
        run = LiveRun(record, Ownership(True, "m", "s"), ProcessIdentity.CONFIRMED)
        outcome = SimpleNamespace(stopped=[], failed=[(record, "unconfirmed")])
        with (
            patch("conductor.cli.app.stop_records", return_value=outcome),
            patch.object(CliServiceAdapter, "_at_gate", return_value=False),
        ):
            results = CliServiceAdapter(interpreter="py").stop([run])
        assert [(r.run_id, r.stopped, r.outcome) for r in results] == [("r1", False, "unconfirmed")]

    @pytest.mark.parametrize("change", ["nested-gate", "unreadable"])
    def test_rechecks_gate_evidence_before_stopping(self, tmp_path: Path, change: str) -> None:
        log = tmp_path / "run.events.jsonl"
        log.write_text(_event("workflow_started", {"metadata": _tags()}) + "\n")
        record = make_record("r1")
        record = type(record)(**{**record.to_dict(), "event_log_path": str(log)})
        adapter = CliServiceAdapter(interpreter="python")
        with (
            patch("conductor.fleet.records.scan_run_records", return_value=[record]),
            patch.object(adapter, "identity", return_value=ProcessIdentity.CONFIRMED),
        ):
            inventory = adapter.discover()
        assert inventory.runs[0].at_gate is False
        if change == "nested-gate":
            with log.open("a") as stream:
                stream.write(
                    _event(
                        "gate_presented",
                        {"agent_name": "review", "subworkflow_path": ["child"]},
                    )
                    + "\n"
                )
        else:
            log.unlink()
        with patch("conductor.cli.app.stop_records") as stop:
            results = adapter.stop(inventory.runs)
        stop.assert_not_called()
        assert [(result.run_id, result.stopped) for result in results] == [("r1", False)]
        assert "gate" in results[0].outcome

    def test_rechecks_each_run_after_the_previous_stop(self, tmp_path: Path) -> None:
        runs = []
        logs = []
        for run_id in ["r1", "r2"]:
            log = tmp_path / f"{run_id}.events.jsonl"
            log.write_text(_event("workflow_started", {}) + "\n")
            record = make_record(run_id)
            record = type(record)(**{**record.to_dict(), "event_log_path": str(log)})
            logs.append(log)
            runs.append(LiveRun(record, Ownership(True, "m", "s"), ProcessIdentity.CONFIRMED))

        def stop_first(records: list[Any], *args: Any, **kwargs: Any) -> Any:
            with logs[1].open("a") as stream:
                stream.write(_event("gate_presented", {"agent_name": "review"}) + "\n")
            return SimpleNamespace(stopped=records, failed=[])

        with patch("conductor.cli.app.stop_records", side_effect=stop_first) as stop:
            results = CliServiceAdapter(interpreter="python").stop(runs)
        stop.assert_called_once()
        assert [(result.run_id, result.stopped) for result in results] == [
            ("r1", True),
            ("r2", False),
        ]


class TestInterpreter:
    def test_pythonw_maps_to_its_console_sibling(self, tmp_path: Path) -> None:
        (tmp_path / "python.exe").write_text("")
        assert console_interpreter(str(tmp_path / "pythonw.exe")) == str(tmp_path / "python.exe")

    def test_other_interpreters_are_kept(self, tmp_path: Path) -> None:
        assert console_interpreter("/usr/bin/python3") == "/usr/bin/python3"


def test_iso_helper_round_trips() -> None:
    from conductor.service.supervisor import parse_iso_epoch

    assert parse_iso_epoch(iso(NOW)) == NOW
