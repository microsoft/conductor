"""Deterministic reconciliation of configured monitors against live runs.

One :meth:`Supervisor.reconcile` call takes a complete inventory of live runs
first and changes nothing if that inventory is incomplete. Then, monitor by
monitor, it:

1. resolves a pending launch (adopts it, counts its end, or keeps waiting);
2. counts the end of the last attempt exactly once, applying capped
   exponential backoff to quick exits and recording successful completion;
3. keeps one matching run (preferring the one it launched, else the oldest),
   and stops duplicates and obsolete runs with the strict stop ladder;
4. launches a replacement only when every required stop was confirmed, no
   launch is pending, no live background run has unknown ownership, the
   monitor has not completed, and its backoff has elapsed. The launch intent
   is journaled before spawning.

Ownership comes from the runs' own ``workflow_started`` metadata (tags);
the state store only adds what the runs cannot say themselves. Untagged runs
are never stopped. A run waiting at a human gate, or whose identity cannot
be confirmed, is left alone and blocks its replacement.

All side effects go through an injectable :class:`ServiceAdapter`, clock and
:class:`~conductor.service.state.StateStore`, so this module has no CLI,
fleet or process dependencies of its own.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal, Protocol

from conductor.exceptions import ConductorError
from conductor.service.state import (
    MonitorState,
    PendingLaunch,
    ServiceState,
    ServiceStateError,
    StateStore,
)

if TYPE_CHECKING:
    from conductor.fleet.records import RunRecord
    from conductor.service.config import MonitorConfig, RestartConfig, ServiceConfig

logger = logging.getLogger(__name__)


class DiscoveryError(ConductorError):
    """Run evidence could not be read completely; nothing may be changed."""


class ProcessIdentity(str, Enum):
    """How sure the supervisor is that a record's process is the recorded run.

    Attributes:
        CONFIRMED: The run's dashboard reports both the record's pid and run id.
        ALIVE: The pid is alive and its start time is consistent with the
            record, but the dashboard did not confirm it.
        UNKNOWN: The pid is alive and nothing more could be established.
    """

    CONFIRMED = "confirmed"
    ALIVE = "alive"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Ownership:
    """The service tags read from a run's first root ``workflow_started``."""

    tagged: bool
    monitor: str | None = None
    spec: str | None = None


@dataclass(frozen=True)
class LiveRun:
    """A live run in the inventory.

    Attributes:
        record: Its fleet run record.
        ownership: Its tags, or ``None`` when they could not be read yet.
        identity: How certain its process identity is.
        at_gate: Whether it is waiting at a human gate.
        journaled: Attributed through this supervisor's own journal because
            its tags could not be read yet. Such a run is never stopped.
    """

    record: RunRecord
    ownership: Ownership | None
    identity: ProcessIdentity
    at_gate: bool = False
    journaled: bool = False

    @property
    def run_id(self) -> str:
        """The run id of the record."""
        return self.record.run_id


@dataclass(frozen=True)
class Inventory:
    """Every live run, with ownership and identity classified."""

    runs: list[LiveRun]


@dataclass(frozen=True)
class TerminalInfo:
    """What a terminal record says about an ended run."""

    status: str
    ended_at: float | None


class PendingEvidence(str, Enum):
    """What the supervisor can establish about a pending launch.

    Attributes:
        RECORDED: A live run record with the pending run id exists.
        COMPLETED: A terminal record for the pending run id exists.
        UNRECORDED: Its dashboard answers for the run id, without a record.
        ABSENT: Positive evidence that no process of the launch exists.
        UNKNOWN: Nothing conclusive; keep waiting.
    """

    RECORDED = "recorded"
    COMPLETED = "completed"
    UNRECORDED = "unrecorded"
    ABSENT = "absent"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class PendingCheck:
    """Result of :meth:`ServiceAdapter.check_pending`."""

    evidence: PendingEvidence
    detail: str = ""
    dashboard_pid: int | None = None


@dataclass(frozen=True)
class LaunchOutcome:
    """Result of :meth:`ServiceAdapter.launch`.

    Attributes:
        kind: ``launched``; ``failed`` (confirmed: nothing is running); or
            ``unconfirmed`` (the workflow may be running).
        url: Dashboard URL for a launched run.
        still_running: Whether a launched run was still alive afterwards.
        run_record_written: Whether a launched run's record was confirmed.
        error: Diagnostic for ``failed`` and ``unconfirmed``.
        candidate_pids: Pids that may belong to an unconfirmed launch.
        helper_pid: The launch helper's pid, when known.
    """

    kind: Literal["launched", "failed", "unconfirmed"]
    url: str | None = None
    still_running: bool = True
    run_record_written: bool = True
    error: str | None = None
    candidate_pids: tuple[int, ...] = ()
    helper_pid: int | None = None


@dataclass(frozen=True)
class StopResult:
    """Result of :meth:`ServiceAdapter.stop` for one run."""

    run_id: str
    stopped: bool
    outcome: str


class ServiceAdapter(Protocol):
    """Every side effect the supervisor needs."""

    def discover(self, known_run_ids: Iterable[str] = ()) -> Inventory:
        """Return the complete live inventory or raise :class:`DiscoveryError`."""
        ...

    def terminal(self, run_id: str) -> TerminalInfo | None:
        """Return the run's terminal record, ``None`` if absent; raise on bad evidence."""
        ...

    def check_pending(self, pending: PendingLaunch) -> PendingCheck:
        """Classify the evidence for a pending launch (live records already checked)."""
        ...

    def allocate(self) -> tuple[str, int]:
        """Return a fresh run id and a free dashboard port."""
        ...

    def launch(self, monitor: MonitorConfig, run_id: str, port: int) -> LaunchOutcome:
        """Launch ``monitor`` under the preallocated identity."""
        ...

    def stop(self, runs: list[LiveRun]) -> list[StopResult]:
        """Return one result per requested run, with strict identity checks.

        ``stopped=True`` requires confirmed termination, not a sent signal.
        """
        ...


@dataclass
class MonitorReport:
    """What one reconciliation found and did for one monitor."""

    name: str
    status: str = "idle"
    run_id: str | None = None
    url: str | None = None
    actions: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


@dataclass
class ReconcileReport:
    """Outcome of one :meth:`Supervisor.reconcile` call."""

    started_at: float
    error: str | None = None
    unknown_runs: list[str] = field(default_factory=list)
    monitors: dict[str, MonitorReport] = field(default_factory=dict)
    interrupted: bool = False

    @property
    def acted(self) -> bool:
        """Whether anything was launched or stopped."""
        return any(m.actions for m in self.monitors.values())


def attribute_runs(
    inventory: Inventory, state: ServiceState
) -> tuple[dict[str, list[LiveRun]], list[LiveRun]]:
    """Group tagged runs by monitor; collect background runs of unknown ownership.

    A run whose tags cannot be read yet but whose id this supervisor
    journaled is attributed to that monitor (marked ``journaled``), so its
    own just-launched run never blocks it. Untagged runs belong to nobody.
    """
    journaled: dict[str, tuple[str, str | None]] = {}
    for name, ms in state.monitors.items():
        if ms.last_run_id:
            journaled[ms.last_run_id] = (name, ms.spec)
        if ms.pending is not None:
            journaled[ms.pending.run_id] = (name, ms.pending.spec)

    owned: dict[str, list[LiveRun]] = {}
    unknown: list[LiveRun] = []
    for run in inventory.runs:
        ownership = run.ownership
        if ownership is None and run.run_id in journaled:
            name, spec = journaled[run.run_id]
            ownership = Ownership(tagged=True, monitor=name, spec=spec)
            run = LiveRun(run.record, ownership, run.identity, run.at_gate, journaled=True)
        if ownership is None:
            if run.record.mode == "bg":
                unknown.append(run)
            continue
        if ownership.tagged and ownership.monitor:
            owned.setdefault(ownership.monitor, []).append(run)
    return owned, unknown


class _PersistFailed(Exception):
    """Journaling failed; no further mutation is safe in this pass."""


def parse_iso_epoch(value: str | None) -> float | None:
    """Parse an ISO 8601 timestamp to epoch seconds (naive means local time)."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


class Supervisor:
    """Reconciles a :class:`ServiceConfig` against the live runs."""

    def __init__(
        self,
        adapter: ServiceAdapter,
        store: StateStore,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.adapter = adapter
        self.store = store
        self.clock = clock

    def reconcile(
        self,
        config: ServiceConfig,
        *,
        due: set[str] | None = None,
        should_stop: Callable[[], bool] = lambda: False,
    ) -> ReconcileReport:
        """Run one reconciliation pass.

        The caller must hold the service's exclusive supervisor lock.

        Args:
            config: The current valid configuration.
            due: Monitors whose check interval has elapsed; ``None`` means all.
                Disabled and removed monitors are always handled.
            should_stop: Polled between monitors; ``True`` ends the pass early.

        Returns:
            A :class:`ReconcileReport`. ``error`` is set, and nothing was
            changed, when the state or the inventory could not be read.
        """
        now = self.clock()
        report = ReconcileReport(started_at=now)
        try:
            state = self.store.load()
        except ServiceStateError as exc:
            report.error = f"Service state is unreadable, so nothing was changed: {exc}"
            return report

        known = {
            run_id
            for ms in state.monitors.values()
            for run_id in (ms.last_run_id, ms.pending.run_id if ms.pending else None)
            if run_id
        }
        try:
            inventory = self.adapter.discover(known)
        except DiscoveryError as exc:
            report.error = f"Run discovery is incomplete, so nothing was changed: {exc}"
            return report

        owned, unknown = attribute_runs(inventory, state)
        report.unknown_runs = sorted(run.run_id or f"pid {run.record.pid}" for run in unknown)
        live_ids = {run.run_id for run in inventory.runs if run.run_id}

        names = list(config.monitors)
        names += sorted((set(owned) | set(state.monitors)) - set(config.monitors))
        for name in names:
            if should_stop():
                report.interrupted = True
                break
            monitor = config.monitors.get(name)
            desired = monitor.spec.spec_hash if monitor is not None and monitor.enabled else None
            if desired is not None and due is not None and name not in due:
                continue
            ms = state.monitors.setdefault(name, MonitorState())
            mreport = report.monitors.setdefault(name, MonitorReport(name=name))
            try:
                self._reconcile_monitor(
                    name,
                    monitor,
                    desired,
                    ms,
                    owned.get(name, []),
                    live_ids,
                    bool(unknown),
                    now,
                    state,
                    mreport,
                )
            except _PersistFailed as exc:
                report.error = str(exc)
                return report
            except Exception as exc:
                logger.exception("Reconciling monitor %s failed", name)
                mreport.status = "error"
                mreport.problems.append(f"{type(exc).__name__}: {exc}")
                ms.last_error = f"{type(exc).__name__}: {exc}"
            if monitor is None and _forgettable(ms, mreport):
                state.monitors.pop(name, None)

        try:
            self.store.save(state)
        except ServiceStateError as exc:
            report.error = f"Could not save service state: {exc}"
        return report

    # ------------------------------------------------------------------

    def _persist(self, state: ServiceState) -> None:
        try:
            self.store.save(state)
        except ServiceStateError as exc:
            raise _PersistFailed(
                f"Could not journal service state, so no further changes were made: {exc}"
            ) from exc

    def _reconcile_monitor(
        self,
        name: str,
        monitor: MonitorConfig | None,
        desired: str | None,
        ms: MonitorState,
        runs: list[LiveRun],
        live_ids: set[str],
        unknown_present: bool,
        now: float,
        state: ServiceState,
        mreport: MonitorReport,
    ) -> None:
        restart = monitor.restart if monitor is not None else None

        pending_unresolved = ms.pending is not None and not self._resolve_pending(
            ms, live_ids, restart, now, mreport
        )
        if not pending_unresolved and not self._count_last_attempt(
            ms, live_ids, restart, now, mreport
        ):
            mreport.status = "error"
            return
        if ms.completed_spec != desired:
            ms.completed_spec = None
        if desired is None:
            # Disabling or removing a monitor re-arms it for a later enable.
            ms.completed_spec = None
            ms.failures = 0
            ms.retry_at = None

        matching = [r for r in runs if desired is not None and _spec_of(r) == desired]
        obsolete = [r for r in runs if desired is None or _spec_of(r) != desired]
        keeper = _choose_keeper(matching, ms.last_run_id)
        duplicates = [r for r in matching if r is not keeper]
        blocked = self._stop_runs(name, obsolete, duplicates, ms, mreport)

        if keeper is not None:
            self._adopt(ms, keeper, desired, restart, now)
            mreport.status = "running"
            mreport.run_id = keeper.run_id
            if keeper.record.port is not None:
                mreport.url = f"http://127.0.0.1:{keeper.record.port}"
            return

        if desired is None or monitor is None:
            mreport.status = "stopping" if blocked else "disabled"
            return
        if pending_unresolved:
            mreport.status = "pending"
            return
        if blocked:
            mreport.status = "blocked"
            mreport.problems.append("waiting for obsolete or duplicate runs to stop")
            return
        if unknown_present:
            mreport.status = "blocked"
            mreport.problems.append(
                "a background run's ownership is not known yet, so nothing was launched"
            )
            return

        self._transition_spec(ms, desired)
        if ms.completed_spec == desired:
            mreport.status = "completed"
            return
        if ms.retry_at is not None and now < ms.retry_at:
            mreport.status = "backoff"
            return
        self._launch(monitor, desired, ms, now, state, mreport)

    def _resolve_pending(
        self,
        ms: MonitorState,
        live_ids: set[str],
        restart: RestartConfig | None,
        now: float,
        mreport: MonitorReport,
    ) -> bool:
        """Try to settle ``ms.pending``; return ``True`` when it was settled."""
        pending = ms.pending
        assert pending is not None
        recorded = pending.run_id in live_ids
        check = None if recorded else self.adapter.check_pending(pending)
        if recorded or (
            check is not None
            and check.evidence in (PendingEvidence.COMPLETED, PendingEvidence.ABSENT)
        ):
            ms.pending = None
            ms.last_run_id = pending.run_id
            ms.last_started_at = pending.created_at
            self._transition_spec(ms, pending.spec)
            ms.retry_at = None
        if recorded:
            mreport.actions.append(f"adopted pending launch {pending.run_id}")
            return True
        assert check is not None
        if check.evidence is PendingEvidence.COMPLETED:
            return True
        if check.evidence is PendingEvidence.ABSENT:
            self._record_end(ms, restart, "unknown", pending.created_at, now)
            ms.last_counted_run_id = pending.run_id
            mreport.actions.append(f"released pending launch {pending.run_id}: {check.detail}")
            return True
        if check.evidence is PendingEvidence.UNRECORDED:
            pending.stage = "unrecorded"
            if check.dashboard_pid and check.dashboard_pid not in pending.candidate_pids:
                pending.candidate_pids.append(check.dashboard_pid)
            mreport.run_id = pending.run_id
            mreport.url = f"http://127.0.0.1:{pending.port}"
            mreport.problems.append(
                f"run {pending.run_id} is running without a run record; "
                "it cannot be adopted or replaced until it ends"
            )
            return False
        mreport.run_id = pending.run_id
        mreport.problems.append(
            f"launch {pending.run_id} (port {pending.port}) is unconfirmed: "
            f"{check.detail or pending.reason or 'no evidence yet'}"
        )
        return False

    def _count_last_attempt(
        self,
        ms: MonitorState,
        live_ids: set[str],
        restart: RestartConfig | None,
        now: float,
        mreport: MonitorReport,
    ) -> bool:
        """Count the end of the last attempt once; ``False`` if evidence is unreadable."""
        run_id = ms.last_run_id
        if not run_id or run_id == ms.last_counted_run_id:
            return True
        if run_id in live_ids:
            if (
                restart is not None
                and ms.failures
                and ms.last_started_at is not None
                and now - ms.last_started_at >= restart.healthy_after
            ):
                ms.failures = 0
                ms.retry_at = None
            return True
        try:
            terminal = self.adapter.terminal(run_id)
        except DiscoveryError as exc:
            mreport.problems.append(f"cannot tell how run {run_id} ended: {exc}")
            return False
        status = terminal.status if terminal is not None else "unknown"
        ended_at = terminal.ended_at if terminal is not None and terminal.ended_at else now
        self._record_end(ms, restart, status, ms.last_started_at, ended_at)
        ms.last_counted_run_id = run_id
        mreport.actions.append(f"run {run_id} ended ({status})")
        return True

    def _record_end(
        self,
        ms: MonitorState,
        restart: RestartConfig | None,
        status: str,
        started_at: float | None,
        ended_at: float,
    ) -> None:
        ms.last_exit = status
        ms.last_ended_at = ended_at
        ms.retry_at = None
        if restart is None:
            return
        if restart.policy == "never" or (restart.policy == "on-failure" and status == "success"):
            ms.completed_spec = ms.spec
            if status == "launch-failed":
                ms.failures += 1
            return
        ran_for = ended_at - started_at if started_at is not None else 0.0
        if status != "launch-failed" and ran_for >= restart.healthy_after:
            ms.failures = 0
            ms.retry_at = None
            return
        ms.failures += 1
        ms.retry_at = ended_at + restart.backoff(ms.failures)

    def _stop_runs(
        self,
        name: str,
        obsolete: list[LiveRun],
        duplicates: list[LiveRun],
        ms: MonitorState,
        mreport: MonitorReport,
    ) -> bool:
        """Stop obsolete and duplicate runs; return ``True`` if any remains."""
        targets: list[LiveRun] = []
        blocked = False
        for run, why in [(r, "obsolete") for r in obsolete] + [
            (r, "duplicate") for r in duplicates
        ]:
            if run.journaled:
                blocked = True
                mreport.problems.append(
                    f"{why} run {run.run_id} has no readable ownership tags yet and was not stopped"
                )
            elif run.at_gate:
                blocked = True
                mreport.problems.append(
                    f"{why} run {run.run_id} is waiting at a human gate and was left running"
                )
            elif run.identity is not ProcessIdentity.CONFIRMED:
                blocked = True
                mreport.problems.append(
                    f"{why} run {run.run_id} could not be identified ({run.identity.value}) "
                    "and was not stopped"
                )
            else:
                targets.append(run)
        if not targets:
            return blocked
        for result in self.adapter.stop(targets):
            if result.stopped:
                mreport.actions.append(f"stopped run {result.run_id}")
                if result.run_id == ms.last_run_id:
                    # A deliberate stop is not a failure of the monitor.
                    ms.last_counted_run_id = result.run_id
            else:
                blocked = True
                problem = f"stopping run {result.run_id} was not confirmed ({result.outcome})"
                mreport.problems.append(problem)
                ms.last_error = problem
        return blocked

    def _adopt(
        self,
        ms: MonitorState,
        keeper: LiveRun,
        desired: str | None,
        restart: RestartConfig | None,
        now: float,
    ) -> None:
        self._transition_spec(ms, desired)
        ms.retry_at = None
        if ms.last_run_id != keeper.run_id:
            ms.last_run_id = keeper.run_id
            ms.last_started_at = parse_iso_epoch(keeper.record.started_at) or now
        if (
            restart is not None
            and ms.failures
            and ms.last_started_at is not None
            and now - ms.last_started_at >= restart.healthy_after
        ):
            ms.failures = 0
            ms.retry_at = None

    def _transition_spec(self, ms: MonitorState, spec: str | None) -> None:
        if ms.spec != spec:
            ms.completed_spec = None
            ms.failures = 0
            ms.retry_at = None
            ms.spec = spec

    def _launch(
        self,
        monitor: MonitorConfig,
        desired: str,
        ms: MonitorState,
        now: float,
        state: ServiceState,
        mreport: MonitorReport,
    ) -> None:
        run_id, port = self.adapter.allocate()
        ms.pending = PendingLaunch(run_id=run_id, port=port, spec=desired, created_at=now)
        self._transition_spec(ms, desired)
        ms.retry_at = None
        self._persist(state)

        outcome = self.adapter.launch(monitor, run_id, port)
        mreport.run_id = run_id
        if outcome.kind == "launched":
            ms.last_run_id = run_id
            ms.last_started_at = now
            ms.last_error = None
            if outcome.still_running and not outcome.run_record_written:
                ms.pending.stage = "unrecorded"
                mreport.status = "pending"
                mreport.problems.append(
                    f"run {run_id} started but its run record was not confirmed"
                )
            else:
                ms.pending = None
                mreport.status = "running" if outcome.still_running else "ended"
            mreport.url = outcome.url
            mreport.actions.append(f"launched run {run_id}")
        elif outcome.kind == "failed":
            ms.pending = None
            ms.last_run_id = run_id
            ms.last_counted_run_id = run_id
            ms.last_started_at = now
            ms.last_error = outcome.error
            self._record_end(ms, monitor.restart, "launch-failed", now, now)
            mreport.status = "backoff"
            mreport.problems.append(f"launch failed: {outcome.error}")
        else:
            ms.pending.stage = "unconfirmed"
            ms.pending.candidate_pids = sorted(set(outcome.candidate_pids))
            ms.pending.helper_pid = outcome.helper_pid
            ms.pending.reason = outcome.error
            ms.last_error = outcome.error
            mreport.status = "pending"
            mreport.problems.append(f"launch {run_id} is unconfirmed: {outcome.error}")
        self._persist(state)


def _spec_of(run: LiveRun) -> str | None:
    return run.ownership.spec if run.ownership is not None else None


def _choose_keeper(matching: list[LiveRun], preferred: str | None) -> LiveRun | None:
    """Deterministically pick the run to keep: the journaled one, else the oldest."""
    if not matching:
        return None
    for run in matching:
        if preferred and run.run_id == preferred:
            return run

    def key(run: LiveRun) -> tuple[float, str]:
        started = parse_iso_epoch(run.record.started_at)
        return (started if started is not None else float("inf"), run.run_id)

    return min(matching, key=key)


def _forgettable(ms: MonitorState, mreport: MonitorReport) -> bool:
    """A removed monitor's state can go once every run of it is confirmed gone."""
    return ms.pending is None and mreport.status == "disabled"


def describe_retry(ms: MonitorState, now: float) -> str | None:
    """Human description of a pending backoff, for status output."""
    if ms.retry_at is None or ms.retry_at <= now:
        return None
    return f"retry in {int(ms.retry_at - now) + 1}s"


def report_to_dict(report: ReconcileReport) -> dict[str, Any]:
    """JSON-compatible summary of a reconciliation for the heartbeat."""
    return {
        "started_at": report.started_at,
        "error": report.error,
        "unknown_runs": report.unknown_runs,
        "interrupted": report.interrupted,
        "monitors": {
            name: {
                "status": m.status,
                "run_id": m.run_id,
                "url": m.url,
                "actions": m.actions,
                "problems": m.problems,
            }
            for name, m in report.monitors.items()
        },
    }
