"""Shared fixtures for ``conductor service`` tests.

Every test here runs with an isolated ``HOME``/``USERPROFILE`` (the global
conftest already isolates ``CONDUCTOR_HOME``, temp and run records), and the
real service-manager command runner is replaced with one that fails the test:
the default suite must never touch launchd, systemd or Task Scheduler.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from conductor.fleet.records import RunRecord
from conductor.service.config import MonitorConfig, ServiceConfig, parse_config
from conductor.service.state import PendingLaunch
from conductor.service.supervisor import (
    DiscoveryError,
    Inventory,
    LaunchOutcome,
    LiveRun,
    Occurrence,
    Ownership,
    PendingCheck,
    PendingEvidence,
    ProcessIdentity,
    StopResult,
    TerminalInfo,
)


@pytest.fixture(autouse=True)
def _isolate_user_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "user-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    return home


@pytest.fixture(autouse=True)
def _no_real_service_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    def _refuse(args: Sequence[str]) -> Any:
        raise AssertionError(f"test tried to run a real service-manager command: {list(args)}")

    monkeypatch.setattr("conductor.service.platforms.run_command", _refuse)


class FakeClock:
    """A settable wall clock."""

    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def iso(ts: float) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(ts, UTC).isoformat()


def make_record(
    run_id: str,
    *,
    pid: int = 4242,
    port: int | None = 41000,
    started_at: float = 1_800_000_000.0,
    mode: str = "bg",
) -> RunRecord:
    return RunRecord(
        run_id=run_id,
        pid=pid,
        workflow_path="/w/wf.yaml",
        workflow_name="wf",
        started_at=iso(started_at),
        event_log_path=f"/tmp/conductor-wf-{run_id}.events.jsonl",
        port=port,
        mode=mode,  # type: ignore[arg-type]
        checkpoint_dir=None,
    )


def write_config(directory: Path, text: str) -> Path:
    path = directory / "service.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def load(directory: Path, text: str) -> ServiceConfig:
    path = write_config(directory, text)
    return parse_config(text, path)


@dataclass
class FakeAdapter:
    """An in-memory :class:`~conductor.service.supervisor.ServiceAdapter`."""

    runs: dict[str, LiveRun] = field(default_factory=dict)
    terminals: dict[str, TerminalInfo] = field(default_factory=dict)
    terminal_errors: set[str] = field(default_factory=set)
    discover_error: str | None = None
    pending_checks: dict[str, PendingCheck] = field(default_factory=dict)
    launch_outcomes: list[LaunchOutcome] = field(default_factory=list)
    stop_refusals: dict[str, str] = field(default_factory=dict)
    launches: list[tuple[str, str, int]] = field(default_factory=list)
    occurrences: list[Occurrence | None] = field(default_factory=list)
    stops: list[str] = field(default_factory=list)
    timeout_stops: list[str] = field(default_factory=list)
    timeout_stop_refusals: dict[str, str] = field(default_factory=dict)
    register_launched: bool = True
    clock: Any = None
    _counter: int = 0
    pid_counter: int = 5000
    completion_hints: dict[str, bool | None] = field(default_factory=dict)
    """Per-run override of :meth:`completion_hint`; by default "ended" once not live."""
    hint_calls: list[str] = field(default_factory=list)
    discover_calls: int = 0

    def discover(self, known_run_ids: Iterable[str] = ()) -> Inventory:
        self.discover_calls += 1
        if self.discover_error:
            raise DiscoveryError(self.discover_error)
        return Inventory(runs=list(self.runs.values()))

    def terminal(self, run_id: str) -> TerminalInfo | None:
        if run_id in self.terminal_errors:
            raise DiscoveryError(f"terminal record for {run_id} is corrupt")
        return self.terminals.get(run_id)

    def check_pending(self, pending: PendingLaunch) -> PendingCheck:
        return self.pending_checks.get(pending.run_id, PendingCheck(PendingEvidence.UNKNOWN))

    def allocate(self) -> tuple[str, int]:
        self._counter += 1
        return f"run{self._counter:04d}", 40000 + self._counter

    def launch(
        self,
        monitor: MonitorConfig,
        run_id: str,
        port: int,
        occurrence: Occurrence | None = None,
    ) -> LaunchOutcome:
        self.launches.append((monitor.name, run_id, port))
        self.occurrences.append(occurrence)
        outcome = (
            self.launch_outcomes.pop(0)
            if self.launch_outcomes
            else LaunchOutcome(kind="launched", url=f"http://127.0.0.1:{port}")
        )
        if (
            outcome.kind == "launched"
            and outcome.still_running
            and outcome.run_record_written
            and self.register_launched
        ):
            started = self.clock() if self.clock else 1_800_000_000.0
            self.add_run(
                run_id, monitor.name, monitor.spec.spec_hash, port=port, started_at=started
            )
        return outcome

    def stop(self, runs: list[LiveRun]) -> list[StopResult]:
        results = []
        for run in runs:
            self.stops.append(run.run_id)
            if run.run_id in self.stop_refusals:
                results.append(StopResult(run.run_id, False, self.stop_refusals[run.run_id]))
            else:
                self.runs.pop(run.run_id, None)
                results.append(StopResult(run.run_id, True, "stopped"))
        return results

    def completion_hint(self, run_id: str) -> bool | None:
        self.hint_calls.append(run_id)
        if run_id in self.completion_hints:
            return self.completion_hints[run_id]
        return run_id not in self.runs

    def stop_timed_out(self, run: LiveRun) -> StopResult:
        self.timeout_stops.append(run.run_id)
        if run.run_id in self.timeout_stop_refusals:
            return StopResult(run.run_id, False, self.timeout_stop_refusals[run.run_id])
        self.runs.pop(run.run_id, None)
        return StopResult(run.run_id, True, "stopped")

    # helpers ------------------------------------------------------------

    def add_run(
        self,
        run_id: str,
        monitor: str | None,
        spec: str | None,
        *,
        port: int | None = 41000,
        started_at: float = 1_800_000_000.0,
        identity: ProcessIdentity = ProcessIdentity.CONFIRMED,
        at_gate: bool = False,
        ownership: Ownership | None | str = "auto",
        mode: str = "bg",
    ) -> LiveRun:
        self.pid_counter += 1
        if ownership == "auto":
            ownership = (
                Ownership(tagged=True, monitor=monitor, spec=spec)
                if monitor is not None
                else Ownership(tagged=False)
            )
        run = LiveRun(
            make_record(run_id, pid=self.pid_counter, port=port, started_at=started_at, mode=mode),
            ownership,  # type: ignore[arg-type]
            identity,
            at_gate,
        )
        self.runs[run_id] = run
        return run

    def end(
        self,
        run_id: str,
        status: str | None,
        ended_at: float | None = None,
        error: str | None = None,
    ) -> None:
        self.runs.pop(run_id, None)
        if status is not None:
            self.terminals[run_id] = TerminalInfo(status=status, ended_at=ended_at, error=error)
