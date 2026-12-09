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

A *scheduled* monitor is reconciled by :meth:`Supervisor._reconcile_scheduled`
instead: each occurrence of its schedule becomes (at most) one coalesced work
item, consumed by launching a fresh single pass in the same journal write as
the launch intent. Failed passes retry after backoff; a pass still running
when the next occurrence comes due either skips or queues it, and three such
blocked occurrences in a row mark the monitor degraded. A pass that outlives
its ``pass_timeout`` is stopped, with the decision journaled first so the
timeout counts exactly once.

Per-monitor control (:meth:`Supervisor.control`, driven by the daemon) adds:

- *pause*: a persisted ``paused_at`` that inhibits launches and schedule production
  only. Pending launches, adoption, end accounting and pass timeouts continue, and the
  one owed pass and its absolute ``retry_at`` are kept. Schedule ticks that come due
  while paused are consumed without becoming work, skips or degradation; resuming
  advances the cursor through the resume instant (never the interval anchor).
- *trigger*: a manual pass of a scheduled monitor, decided inside
  :meth:`Supervisor._reconcile_scheduled` after pending launches and ended passes are
  settled and only when no safety blocker applies. It becomes the one owed work item
  (``manual``), coalescing with any already owed, and bypasses restart backoff once.
  While a pass runs it is refused under ``overlap: skip`` and queued under ``queue``.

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
from conductor.service import control as ctl
from conductor.service.control import ControlResult
from conductor.service.schedule import ScheduleError
from conductor.service.state import (
    ActivePass,
    MonitorState,
    PendingLaunch,
    ScheduleState,
    ServiceState,
    ServiceStateError,
    SkipRecord,
    StateStore,
    WorkItem,
)

if TYPE_CHECKING:
    from conductor.fleet.records import RunRecord
    from conductor.service.config import (
        MonitorConfig,
        RestartConfig,
        ScheduleConfig,
        ServiceConfig,
    )

logger = logging.getLogger(__name__)

DEGRADED_AFTER_BLOCKED = 3
"""Consecutive occurrences blocked by a still-running pass that mark a monitor degraded."""

MISSED_GRACE_SECONDS = 60.0
"""After a restart or suspension, an occurrence older than this counts as missed."""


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
    """What a terminal record says about an ended run.

    Attributes:
        status: ``success``, ``failed`` or another recorded status.
        ended_at: Epoch seconds the run ended, when recorded.
        error: ``ErrorType: message`` of a failed run, when recorded.
    """

    status: str
    ended_at: float | None
    error: str | None = None


@dataclass(frozen=True)
class Occurrence:
    """The scheduled occurrence a pass is launched for.

    Attributes:
        due_at: Epoch seconds the occurrence came due.
        missed: Whether the pass recovers an occurrence missed while the supervisor was away.
    """

    due_at: float
    missed: bool = False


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
        terminal: For ``failed``, the run's own terminal record when the workflow started
            and ended before the launcher could confirm it (its real outcome).
    """

    kind: Literal["launched", "failed", "unconfirmed"]
    url: str | None = None
    still_running: bool = True
    run_record_written: bool = True
    error: str | None = None
    candidate_pids: tuple[int, ...] = ()
    helper_pid: int | None = None
    terminal: TerminalInfo | None = None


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

    def launch(
        self,
        monitor: MonitorConfig,
        run_id: str,
        port: int,
        occurrence: Occurrence | None = None,
    ) -> LaunchOutcome:
        """Launch ``monitor`` under the preallocated identity.

        ``occurrence`` is given for a scheduled pass and stamped on the run.
        """
        ...

    def stop(self, runs: list[LiveRun]) -> list[StopResult]:
        """Return one result per requested run, with strict identity checks.

        ``stopped=True`` requires confirmed termination, not a sent signal.
        """
        ...

    def stop_timed_out(self, run: LiveRun) -> StopResult:
        """Stop a pass that exceeded its ``pass_timeout``, even at a human gate.

        Keeps every strict identity and confirmed-termination requirement of :meth:`stop`.
        """
        ...

    def completion_hint(self, run_id: str) -> bool | None:
        """Cheaply guess whether ``run_id`` has ended, without a full inventory.

        ``True`` (looks ended), ``False`` (looks alive) or ``None`` (inconclusive). Only a
        reason to reconcile sooner; never permission to launch or stop.
        """
        ...


@dataclass
class MonitorReport:
    """What one reconciliation found and did for one monitor.

    Attributes:
        scheduled: Schedule and pass details of a scheduled monitor (see
            :func:`schedule_summary`), else ``None``.
        health: ``healthy``, ``failing`` (the last pass failed) or ``degraded``.
    """

    name: str
    status: str = "idle"
    run_id: str | None = None
    url: str | None = None
    actions: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    scheduled: dict[str, Any] | None = None
    health: str | None = None
    schedule_processed: bool = False
    paused: bool = False


@dataclass
class ReconcileReport:
    """Outcome of one :meth:`Supervisor.reconcile` call."""

    started_at: float
    error: str | None = None
    unknown_runs: list[str] = field(default_factory=list)
    monitors: dict[str, MonitorReport] = field(default_factory=dict)
    interrupted: bool = False
    failure_kind: Literal["state", "discovery"] | None = None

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


@dataclass
class TriggerIntent:
    """A ``conductor service trigger`` request threaded through one reconciliation.

    Attributes:
        monitor: The scheduled monitor to run a pass of.
        result: The decision, once one was reached.
        run_id: The run id journaled for the manual pass, once its intent was written.
        outcome: What the launcher reported for it.
    """

    monitor: str
    result: ControlResult | None = None
    run_id: str | None = None
    outcome: LaunchOutcome | None = None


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
        resumed: set[str] | None = None,
        trigger: TriggerIntent | None = None,
    ) -> ReconcileReport:
        """Run one reconciliation pass.

        The caller must hold the service's exclusive supervisor lock.

        Args:
            config: The current valid configuration.
            due: Monitors whose check interval has elapsed; ``None`` means all.
                Disabled and removed monitors are always handled.
            should_stop: Polled between monitors; ``True`` ends the pass early.
            resumed: Scheduled monitors evaluated for the first time after a supervisor
                restart or a system suspension: occurrences that came due meanwhile (beyond
                :data:`MISSED_GRACE_SECONDS`) are missed. Ordinary lateness never is.
            trigger: A manual pass request for one scheduled monitor (see :meth:`control`).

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
            report.failure_kind = "state"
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
            report.failure_kind = "discovery"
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
            own_trigger = trigger if trigger is not None and trigger.monitor == name else None
            monitor = config.monitors.get(name)
            desired = monitor.spec.spec_hash if monitor is not None and monitor.enabled else None
            if desired is not None and due is not None and name not in due:
                continue
            ms = state.monitors.setdefault(name, MonitorState())
            mreport = report.monitors.setdefault(name, MonitorReport(name=name))
            # A fresh clock per monitor: launching an earlier one can take a while.
            now = self.clock()
            if desired is not None and monitor is not None and monitor.unavailable is not None:
                # Its schedule cannot be evaluated here (the `service` extra is missing):
                # report it loudly every pass and change nothing, so no run of it is
                # stopped or launched, and its state survives until the extra is installed.
                from conductor.service.config import unavailable_message

                mreport.status = "error"
                mreport.problems.append(unavailable_message(monitor.unavailable))
                mreport.health = "unavailable"
                continue
            try:
                if desired is not None and monitor is not None and monitor.scheduled is not None:
                    self._reconcile_scheduled(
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
                        resumed=resumed is not None and name in resumed,
                        trigger=own_trigger,
                    )
                else:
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
                report.failure_kind = "state"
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
            report.failure_kind = "state"
        return report

    # -- per-monitor control -------------------------------------------

    def control(
        self,
        config: ServiceConfig,
        action: str,
        name: str,
        *,
        config_error: str | None = None,
        should_stop: Callable[[], bool] = lambda: False,
        resumed: bool = False,
    ) -> tuple[ControlResult, ReconcileReport | None]:
        """Apply one ``trigger``, ``pause`` or ``resume`` request.

        The caller must hold the service's exclusive supervisor lock. Pause and resume only
        load and save operational state (no run discovery is needed); a trigger runs an
        ordinary reconciliation of ``name`` with the request threaded into the launch
        decision, so it obeys every safety rule a scheduled launch does.

        Args:
            config: The current valid configuration.
            action: ``trigger``, ``pause`` or ``resume``.
            name: The monitor.
            config_error: Why the latest configuration edit was rejected, if it was; a
                trigger is then refused rather than launching the older specification.
            should_stop: Polled between monitors during a trigger's reconciliation.
            resumed: Whether ``name``'s next evaluation follows a restart or suspension.

        Returns:
            The result, and the trigger's reconciliation report (``None`` otherwise).
        """
        monitor = config.monitors.get(name)
        if monitor is None:
            return ControlResult.refused(
                ctl.UNKNOWN_MONITOR, f"no monitor named {name!r} is configured"
            ), None
        if action in ("pause", "resume"):
            return self._set_paused(monitor, action == "pause"), None
        if action != "trigger":
            return ControlResult.refused(ctl.INVALID_REQUEST, f"unknown action {action!r}"), None
        if config_error:
            return ControlResult.refused(
                ctl.CONFIG_INVALID,
                f"the edited service configuration is invalid, so nothing was launched: "
                f"{config_error}",
            ), None
        if not monitor.enabled:
            return ControlResult.refused(ctl.DISABLED, f"{name} is disabled"), None
        if monitor.unavailable is not None:
            from conductor.service.config import unavailable_message

            return ControlResult.refused(
                ctl.UNAVAILABLE, unavailable_message(monitor.unavailable)
            ), None
        if monitor.scheduled is None:
            return ControlResult.refused(
                ctl.NOT_SCHEDULED,
                f"{name} is a continuous monitor; only scheduled monitors can be triggered",
            ), None
        intent = TriggerIntent(monitor=name)
        report = self.reconcile(
            config,
            due={name},
            should_stop=should_stop,
            resumed={name} if resumed else set(),
            trigger=intent,
        )
        return self._trigger_result(intent, report), report

    def _trigger_result(self, intent: TriggerIntent, report: ReconcileReport) -> ControlResult:
        """Describe what a trigger's reconciliation did, never claiming more than is known."""
        mreport = report.monitors.get(intent.monitor)
        if intent.run_id is not None:
            run_id = intent.run_id
            outcome = intent.outcome
            note = f" ({report.error})" if report.error else ""
            if outcome is None:
                return ControlResult(
                    ok=False,
                    outcome="unknown",
                    code=ctl.LAUNCH_UNCONFIRMED,
                    message=f"launch {run_id} was journaled but its outcome is unknown{note}",
                    run_id=run_id,
                )
            if outcome.kind == "launched":
                detail = f"launched run {run_id}"
                if not outcome.run_record_written and outcome.still_running:
                    detail += " (its run record is not confirmed yet)"
                elif not outcome.still_running:
                    detail += " (it has already ended)"
                return ControlResult(
                    ok=True, outcome="launched", message=detail + note, run_id=run_id
                )
            if outcome.kind == "failed":
                terminal = outcome.terminal
                if terminal is not None and terminal.status == "success":
                    return ControlResult(
                        ok=True,
                        outcome="launched",
                        message=f"run {run_id} ran and succeeded during launch{note}",
                        run_id=run_id,
                    )
                error = (terminal.error if terminal is not None else None) or outcome.error
                retry = self._describe_held_retry(intent.monitor)
                return ControlResult(
                    ok=False,
                    outcome="failed",
                    code=ctl.LAUNCH_FAILED,
                    message=f"launch {run_id} failed: {error or 'no detail'}{retry}{note}",
                    run_id=run_id,
                )
            return ControlResult(
                ok=False,
                outcome="unknown",
                code=ctl.LAUNCH_UNCONFIRMED,
                message=f"launch {run_id} is unconfirmed: {outcome.error or 'no detail'}{note}",
                run_id=run_id,
            )
        if intent.result is not None:
            if intent.result.ok and report.error:
                return ControlResult.refused(
                    ctl.STATE_ERROR, f"the request could not be recorded: {report.error}"
                )
            return intent.result
        if report.error:
            code = (
                ctl.DISCOVERY_INCOMPLETE if report.failure_kind == "discovery" else ctl.STATE_ERROR
            )
            return ControlResult.refused(code, report.error)
        if mreport is not None and mreport.problems:
            return ControlResult.refused(ctl.BLOCKED, "; ".join(mreport.problems))
        if report.interrupted:
            return ControlResult.refused(ctl.SHUTTING_DOWN, "the supervisor is shutting down")
        return ControlResult.refused(ctl.INTERNAL_ERROR, "the trigger was not evaluated")

    def _describe_held_retry(self, name: str) -> str:
        try:
            ms = self.store.load().monitors.get(name)
        except ServiceStateError:
            return ""
        if ms is None or ms.schedule is None or ms.schedule.work is None:
            return ""
        if ms.retry_at is not None:
            from conductor.service.metadata import format_due_at

            return f"; a retry is queued for {format_due_at(ms.retry_at)}"
        return "; a retry is queued"

    def _set_paused(self, monitor: MonitorConfig, pause: bool) -> ControlResult:
        """Persist a pause or resume of ``monitor``; idempotent."""
        name = monitor.name
        now = self.clock()
        try:
            state = self.store.load()
        except ServiceStateError as exc:
            return ControlResult.refused(ctl.STATE_ERROR, f"service state is unreadable: {exc}")
        ms = state.monitors.get(name)
        if pause:
            if ms is not None and ms.paused:
                return ControlResult(
                    ok=True, outcome="already_paused", message=f"{name} is already paused"
                )
            ms = state.monitors.setdefault(name, MonitorState())
            ms.paused_at = now
            message = f"paused {name}; running passes continue and nothing new is launched"
            outcome = "paused"
        else:
            if ms is None or not ms.paused:
                return ControlResult(ok=True, outcome="not_paused", message=f"{name} is not paused")
            try:
                self._unpause(ms, monitor, now)
            except ScheduleError as exc:
                return ControlResult.refused(
                    ctl.BLOCKED,
                    f"could not account for {name}'s schedule, so it remains paused: {exc}",
                )
            message = f"resumed {name}" + _describe_resume(ms, monitor, now)
            outcome = "resumed"
        try:
            self.store.save(state)
        except ServiceStateError as exc:
            return ControlResult.refused(
                ctl.STATE_ERROR, f"could not save service state, so nothing changed: {exc}"
            )
        return ControlResult(ok=True, outcome=outcome, message=message)

    def _unpause(self, ms: MonitorState, monitor: MonitorConfig, now: float) -> None:
        """Account for pre-pause ticks without discovery, retaining owed work and backoff."""
        st = ms.schedule
        if st is not None:
            sc = monitor.scheduled
            if sc is not None and monitor.unavailable is None and st.key == sc.key:
                held_work = st.work
                self._advance_schedule(
                    st,
                    sc,
                    now,
                    resumed=False,
                    busy=st.active is not None or ms.pending is not None,
                    paused_at=ms.paused_at,
                )
                if held_work is not None:
                    st.work = held_work
            else:
                st.cursor = max(st.cursor, now)
        ms.paused_at = None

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
        mreport.paused = ms.paused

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
        self._drop_schedule(ms)

        matching = [r for r in runs if desired is not None and _spec_of(r) == desired]
        obsolete = [r for r in runs if desired is None or _spec_of(r) != desired]
        keeper = _choose_keeper(matching, ms.last_run_id)
        duplicates = [r for r in matching if r is not keeper]
        blocked = self._stop_runs(name, obsolete, duplicates, ms, mreport)
        # A stop above may have ended the last scheduled pass.
        self._drop_schedule(ms)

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
        if ms.paused:
            # Launches only: the run's end was counted above and backoff is kept.
            mreport.status = "paused"
            return
        if ms.retry_at is not None and now < ms.retry_at:
            mreport.status = "backoff"
            return
        self._launch(monitor, desired, ms, now, state, mreport)

    @staticmethod
    def _drop_schedule(ms: MonitorState) -> None:
        """Forget the schedule of a monitor that is no longer scheduled.

        Queued work is dropped at once (it must never be launched as a long-lived run);
        the rest goes once no pass of it is active, so that pass is still counted once.
        A later schedule starts afresh at its next occurrence.
        """
        st = ms.schedule
        if st is None:
            return
        st.work = None
        if st.active is None:
            ms.schedule = None

    # -- scheduled monitors --------------------------------------------

    def _reconcile_scheduled(
        self,
        name: str,
        monitor: MonitorConfig,
        desired: str,
        ms: MonitorState,
        runs: list[LiveRun],
        live_ids: set[str],
        unknown_present: bool,
        now: float,
        state: ServiceState,
        mreport: MonitorReport,
        *,
        resumed: bool,
        trigger: TriggerIntent | None = None,
    ) -> None:
        """Reconcile one scheduled single-pass monitor.

        Order matters: settle the pending launch and count the last pass's end first (so a
        just-finished pass does not block the occurrence that is due now), then enforce
        the pass timeout, then turn due occurrences into work, then decide a manual
        trigger, then launch. A pause inhibits only the last two.
        """
        sc = monitor.scheduled
        assert sc is not None
        restart = monitor.restart
        ms.completed_spec = None
        mreport.paused = ms.paused
        st = self._schedule_state(ms, sc, now)

        pending_unresolved = ms.pending is not None and not self._resolve_pending(
            ms, live_ids, restart, now, mreport
        )
        if not pending_unresolved and not self._count_last_attempt(
            ms, live_ids, restart, now, mreport
        ):
            mreport.status = "error"
            self._summarize(ms, st, sc, now, mreport)
            return
        if (
            st.active is not None
            and ms.pending is None
            and st.active.run_id not in live_ids
            and st.active.run_id == ms.last_counted_run_id
        ):
            st.active = None
            st.blocked_streak = 0

        active_run = next(
            (r for r in runs if st.active is not None and r.run_id == st.active.run_id), None
        )
        timeout_blocker = None
        if (
            active_run is not None
            and st.active is not None
            and st.active.deadline is not None
            and now >= st.active.deadline
        ):
            if self._enforce_timeout(ms, st, active_run, restart, now, state, mreport):
                runs = [r for r in runs if r is not active_run]
                active_run = None
            else:
                timeout_blocker = active_run

        matching = [r for r in runs if _spec_of(r) == desired and r is not timeout_blocker]
        obsolete = [r for r in runs if _spec_of(r) != desired and r is not timeout_blocker]
        preferred = st.active.run_id if st.active is not None else ms.last_run_id
        keeper = _choose_keeper(matching, preferred)
        duplicates = [r for r in matching if r is not keeper]
        blocked = self._stop_runs(name, obsolete, duplicates, ms, mreport)
        blocked = blocked or timeout_blocker is not None

        if keeper is not None and (st.active is None or st.active.run_id == keeper.run_id):
            self._adopt(ms, keeper, desired, restart, now)
            if st.active is None:
                started = parse_iso_epoch(keeper.record.started_at) or now
                st.active = ActivePass(
                    run_id=keeper.run_id,
                    due_at=started,
                    started_at=started,
                    deadline=(started + sc.pass_timeout if sc.pass_timeout is not None else None),
                )
            if st.active.deadline is not None and now >= st.active.deadline:
                problems_before = len(mreport.problems)
                if self._enforce_timeout(ms, st, keeper, restart, now, state, mreport):
                    keeper = None
                else:
                    blocked = (
                        blocked
                        or bool(st.active.stop_problem)
                        or (len(mreport.problems) > problems_before)
                    )

        if not pending_unresolved and st.active is None:
            self._transition_spec(ms, desired)
        self._advance_schedule(
            st,
            sc,
            now,
            resumed=resumed,
            busy=keeper is not None or pending_unresolved or st.active is not None,
            paused_at=ms.paused_at,
        )
        mreport.schedule_processed = True

        if keeper is None and timeout_blocker is not None and _spec_of(timeout_blocker) == desired:
            keeper = timeout_blocker
        admitted = False
        if trigger is not None:
            admitted = self._admit_trigger(
                trigger,
                ms,
                st,
                sc,
                keeper,
                pending_unresolved=pending_unresolved,
                blocked=blocked,
                unknown_present=unknown_present,
                now=now,
                mreport=mreport,
            )
        if keeper is not None:
            mreport.status = "running"
            mreport.run_id = keeper.run_id
            if keeper.record.port is not None:
                mreport.url = f"http://127.0.0.1:{keeper.record.port}"
        elif pending_unresolved:
            mreport.status = "pending"
        elif blocked:
            mreport.status = "blocked"
            mreport.problems.append("waiting for obsolete or duplicate runs to stop")
        elif ms.paused:
            # Owed work and its absolute retry deadline are held, not dropped.
            mreport.status = "paused"
        elif st.work is None and not admitted:
            mreport.status = "backoff" if ms.retry_at is not None and now < ms.retry_at else "idle"
        elif unknown_present:
            mreport.status = "blocked"
            mreport.problems.append(
                "a background run's ownership is not known yet, so nothing was launched"
            )
        elif (
            ms.retry_at is not None
            and now < ms.retry_at
            and not admitted
            and st.work is not None
            and not st.work.manual
        ):
            mreport.status = "backoff"
        else:
            self._transition_spec(ms, desired)
            self._launch(
                monitor,
                desired,
                ms,
                now,
                state,
                mreport,
                trigger=trigger if admitted else None,
            )
        self._summarize(ms, st, sc, now, mreport)

    def _schedule_state(self, ms: MonitorState, sc: ScheduleConfig, now: float) -> ScheduleState:
        """Return the schedule state, starting or re-anchoring it when the cadence is new.

        A new cadence starts at its next occurrence and invents no missed work; an in-flight
        pass, queued work and backoff survive a cadence-only edit.
        """
        st = ms.schedule
        if st is None:
            st = ScheduleState(key=sc.key, anchor=now, cursor=now)
            ms.schedule = st
        elif st.key != sc.key:
            st.key = sc.key
            st.anchor = now
            st.cursor = now
            st.next_due = None
        return st

    def _advance_schedule(
        self,
        st: ScheduleState,
        sc: ScheduleConfig,
        now: float,
        *,
        resumed: bool,
        busy: bool,
        paused_at: float | None = None,
    ) -> None:
        """Turn the occurrences due since the cursor into (at most) one work item.

        Never replays a backlog: only the latest due occurrence is considered. Occurrences
        at or before the cursor are consumed, so a clock moving backwards replays nothing.
        A tick never replaces owed manual work. While paused, only occurrences that came due
        before the pause count; later ones are consumed without work, skips or degradation.
        """
        schedule = sc.schedule
        upto = now if paused_at is None else min(now, paused_at)
        latest = schedule.latest_in(st.cursor, upto, anchor=st.anchor) if upto > st.cursor else None
        if latest is not None:
            missed = resumed and now - latest > MISSED_GRACE_SECONDS
            blocked_count = (
                schedule.count_in(st.cursor, upto, anchor=st.anchor, limit=DEGRADED_AFTER_BLOCKED)
                if busy and not missed
                else 1
            )
            st.cursor = latest
            if missed and sc.missed == "skip":
                st.skipped += 1
                st.last_skip = SkipRecord(due_at=latest, at=now, reason="missed")
            elif busy:
                st.blocked_streak += max(blocked_count, 1)
                if sc.overlap == "skip":
                    st.skipped += max(blocked_count, 1)
                    st.last_skip = SkipRecord(due_at=latest, at=now, reason="overlap")
                else:
                    self._owe(st, WorkItem(due_at=latest, queued_at=now, missed=missed))
            else:
                self._owe(st, WorkItem(due_at=latest, queued_at=now, missed=missed))
        if paused_at is not None and now > st.cursor:
            st.cursor = now
        try:
            st.next_due = schedule.next_after(max(st.cursor, now), anchor=st.anchor)
        except ScheduleError:
            st.next_due = None

    @staticmethod
    def _owe(st: ScheduleState, work: WorkItem) -> None:
        """Coalesce a newly due occurrence into the owed work; manual work is kept as is."""
        if st.work is not None and st.work.manual:
            return
        st.work = work

    def _admit_trigger(
        self,
        trigger: TriggerIntent,
        ms: MonitorState,
        st: ScheduleState,
        sc: ScheduleConfig,
        keeper: LiveRun | None,
        *,
        pending_unresolved: bool,
        blocked: bool,
        unknown_present: bool,
        now: float,
        mreport: MonitorReport,
    ) -> bool:
        """Decide a manual trigger; return ``True`` when its pass should launch now.

        Safety blockers refuse it without touching owed work. A running pass refuses it
        under ``overlap: skip`` and queues one coalesced follow-up under ``queue``.
        """
        if ms.paused:
            trigger.result = ControlResult.refused(
                ctl.PAUSED, f"{trigger.monitor} is paused; resume it first"
            )
            return False
        if pending_unresolved:
            pending = ms.pending.run_id if ms.pending is not None else "a launch"
            trigger.result = ControlResult.refused(
                ctl.BLOCKED,
                f"launch {pending} is not resolved yet, so nothing was launched",
                run_id=ms.pending.run_id if ms.pending is not None else None,
            )
            return False
        if blocked:
            problems = "; ".join(mreport.problems) or "runs could not be stopped"
            trigger.result = ControlResult.refused(
                ctl.BLOCKED, f"waiting for runs to stop, so nothing was launched: {problems}"
            )
            return False
        if unknown_present:
            trigger.result = ControlResult.refused(
                ctl.BLOCKED,
                "a background run's ownership is not known yet, so nothing was launched",
            )
            return False
        active_id = keeper.run_id if keeper is not None else st.active.run_id if st.active else None
        if active_id is not None:
            if sc.overlap == "skip":
                trigger.result = ControlResult.refused(
                    ctl.ALREADY_RUNNING,
                    f"pass {active_id} is still running (overlap: skip)",
                    run_id=active_id,
                )
                return False
            if st.work is not None and st.work.manual:
                message = f"a triggered pass is already queued to run after pass {active_id}"
            else:
                st.work = WorkItem(due_at=now, queued_at=now, manual=True)
                message = f"queued one pass to run after pass {active_id} ends"
            mreport.actions.append(message)
            trigger.result = ControlResult(
                ok=True, outcome="queued", message=message, run_id=active_id
            )
            return False
        return True

    def _enforce_timeout(
        self,
        ms: MonitorState,
        st: ScheduleState,
        run: LiveRun,
        restart: RestartConfig | None,
        now: float,
        state: ServiceState,
        mreport: MonitorReport,
    ) -> bool:
        """Stop a pass past its deadline; return ``True`` once it is confirmed gone.

        A pass that has already written its terminal record is finishing on its own and is
        left alone. The timeout decision is journaled before stopping, so a crash mid-stop
        still counts the pass as timed out, once. An unidentifiable or unconfirmed stop
        blocks replacement and is reported, never retried unsafely.
        """
        active = st.active
        assert active is not None
        try:
            terminal = self.adapter.terminal(run.run_id)
        except DiscoveryError as exc:
            mreport.problems.append(f"cannot tell whether pass {run.run_id} finished: {exc}")
            return False
        if terminal is not None:
            return False
        if active.timeout_requested_at is None:
            active.timeout_requested_at = now
            self._persist(state)
            mreport.actions.append(f"pass {run.run_id} exceeded its pass_timeout")
        if run.journaled or run.identity is not ProcessIdentity.CONFIRMED:
            active.stop_problem = (
                f"timed-out pass {run.run_id} could not be identified ({run.identity.value}) "
                "and was not stopped"
            )
            mreport.problems.append(active.stop_problem)
            ms.last_error = active.stop_problem
            return False
        result = self.adapter.stop_timed_out(run)
        if not result.stopped:
            active.stop_problem = (
                f"stopping timed-out pass {run.run_id} was not confirmed ({result.outcome})"
            )
            mreport.problems.append(active.stop_problem)
            ms.last_error = active.stop_problem
            return False
        mreport.actions.append(f"stopped timed-out pass {run.run_id}")
        self._record_end(
            ms, restart, "timeout", active.started_at, now, run_id=run.run_id, error=None
        )
        ms.last_counted_run_id = run.run_id
        return True

    def _summarize(
        self,
        ms: MonitorState,
        st: ScheduleState,
        sc: ScheduleConfig,
        now: float,
        mreport: MonitorReport,
    ) -> None:
        mreport.scheduled = schedule_summary(ms, sc.schedule.describe(), now)
        active = st.active
        if active is not None and active.stop_problem:
            mreport.status = "stop-unconfirmed"
        elif st.blocked_streak >= DEGRADED_AFTER_BLOCKED and mreport.status in (
            "running",
            "pending",
            "idle",
        ):
            mreport.status = "degraded"
        elif mreport.status == "idle" and st.work is not None:
            mreport.status = "queued"
        mreport.health = mreport.scheduled["health"]
        if mreport.scheduled.get("degraded_reason"):
            mreport.problems.append(mreport.scheduled["degraded_reason"])

    # -- pending launches ----------------------------------------------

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
            self._record_end(
                ms,
                restart,
                "unknown",
                pending.created_at,
                now,
                run_id=pending.run_id,
                error=f"launch {pending.run_id} left no run: {check.detail}",
            )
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
                and ms.schedule is None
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
        error = terminal.error if terminal is not None else None
        if terminal is None:
            error = f"run {run_id} ended without a terminal record"
        counted = self._record_end(
            ms, restart, status, ms.last_started_at, ended_at, run_id=run_id, error=error
        )
        ms.last_counted_run_id = run_id
        mreport.actions.append(f"run {run_id} ended ({counted})")
        return True

    def _record_end(
        self,
        ms: MonitorState,
        restart: RestartConfig | None,
        status: str,
        started_at: float | None,
        ended_at: float,
        *,
        run_id: str | None = None,
        error: str | None = None,
    ) -> str:
        """Account for an ended attempt; return the status it was counted as."""
        if ms.schedule is not None:
            return self._record_scheduled_end(
                ms, ms.schedule, restart, status, ended_at, run_id, error
            )
        ms.last_exit = status
        ms.last_ended_at = ended_at
        ms.retry_at = None
        if restart is None:
            return status
        if restart.policy == "never" or (restart.policy == "on-failure" and status == "success"):
            ms.completed_spec = ms.spec
            if status == "launch-failed":
                ms.failures += 1
            return status
        ran_for = ended_at - started_at if started_at is not None else 0.0
        if status != "launch-failed" and ran_for >= restart.healthy_after:
            ms.failures = 0
            ms.retry_at = None
            return status
        ms.failures += 1
        ms.retry_at = ended_at + restart.backoff(ms.failures)
        return status

    def _record_scheduled_end(
        self,
        ms: MonitorState,
        st: ScheduleState,
        restart: RestartConfig | None,
        status: str,
        ended_at: float,
        run_id: str | None,
        error: str | None,
    ) -> str:
        """Count a scheduled pass's end exactly once and decide its retry.

        Success resets the failure count; ``healthy_after`` and uptime never do. A failure
        under ``always`` or ``on-failure`` retries after backoff, as the work item already
        queued (newer scheduled work) or else as a retry of the failed occurrence; ``never``
        only records it.
        """
        active = st.active
        if active is None or (run_id is not None and active.run_id != run_id):
            # Not a pass of this schedule (an adopted long-lived run being replaced).
            ms.last_exit = status
            ms.last_ended_at = ended_at
            return status
        if active.timeout_requested_at is not None and status != "success":
            status = "timeout"
            error = f"pass {active.run_id} exceeded its pass_timeout and was stopped"
        st.active = None
        st.blocked_streak = 0
        ms.last_exit = status
        ms.last_ended_at = ended_at
        if status == "success":
            ms.failures = 0
            ms.retry_at = None
            ms.last_error = None
            st.last_success_at = ended_at
            return status
        ms.failures += 1
        ms.last_error = error or f"pass {active.run_id} ended: {status}"
        if restart is None or restart.policy == "never":
            ms.retry_at = None
            return status
        ms.retry_at = ended_at + restart.backoff(ms.failures)
        if st.work is None:
            st.work = WorkItem(
                due_at=active.due_at, queued_at=ended_at, missed=active.missed, retry=True
            )
        return status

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
                st = ms.schedule
                if st is not None and st.active is not None and st.active.run_id == result.run_id:
                    st.active = None
                    st.blocked_streak = 0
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
        if ms.schedule is None:
            # A scheduled monitor's backoff belongs to its queued retry, not to
            # whichever pass happens to be running.
            ms.retry_at = None
        if ms.last_run_id != keeper.run_id:
            ms.last_run_id = keeper.run_id
            ms.last_started_at = parse_iso_epoch(keeper.record.started_at) or now
        if (
            restart is not None
            and ms.schedule is None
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
        *,
        trigger: TriggerIntent | None = None,
    ) -> None:
        run_id, port = self.adapter.allocate()
        if trigger is not None:
            assert ms.schedule is not None
            ms.schedule.work = WorkItem(due_at=now, queued_at=now, manual=True)
        ms.pending = PendingLaunch(run_id=run_id, port=port, spec=desired, created_at=now)
        self._transition_spec(ms, desired)
        ms.retry_at = None
        occurrence: Occurrence | None = None
        st = ms.schedule if monitor.scheduled is not None else None
        if st is not None and st.work is not None:
            # Consume the work item in the same journal write as the launch intent: a
            # crash can neither lose the occurrence nor launch it twice.
            work = st.work
            occurrence = Occurrence(due_at=work.due_at, missed=work.missed)
            ms.pending.due_at = work.due_at
            ms.pending.missed = work.missed
            timeout = monitor.scheduled.pass_timeout if monitor.scheduled is not None else None
            st.active = ActivePass(
                run_id=run_id,
                due_at=work.due_at,
                started_at=now,
                missed=work.missed,
                deadline=now + timeout if timeout is not None else None,
            )
            st.work = None
        self._persist(state)
        if trigger is not None:
            trigger.run_id = run_id

        outcome = (
            self.adapter.launch(monitor, run_id, port, occurrence)
            if occurrence is not None
            else self.adapter.launch(monitor, run_id, port)
        )
        if trigger is not None:
            trigger.outcome = outcome
        mreport.run_id = run_id
        if outcome.kind == "launched":
            ms.last_run_id = run_id
            ms.last_started_at = now
            if st is None:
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
            if outcome.terminal is not None:
                terminal = outcome.terminal
                counted = self._record_end(
                    ms,
                    monitor.restart,
                    terminal.status,
                    now,
                    terminal.ended_at or now,
                    run_id=run_id,
                    error=terminal.error or outcome.error,
                )
                if terminal.status != "success" and (terminal.error or outcome.error):
                    ms.last_error = terminal.error or outcome.error
                mreport.status = "backoff" if ms.retry_at else "idle"
                mreport.problems.append(
                    f"run {run_id} ended during launch ({counted}): "
                    f"{terminal.error or outcome.error}"
                )
            else:
                self._record_end(
                    ms,
                    monitor.restart,
                    "launch-failed",
                    now,
                    now,
                    run_id=run_id,
                    error=outcome.error,
                )
                ms.last_error = outcome.error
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


def schedule_summary(ms: MonitorState, describe: str | None, now: float) -> dict[str, Any]:
    """JSON-compatible schedule and pass details of a scheduled monitor, for status.

    Epoch values are kept alongside timezone-qualified local ISO renderings.
    """
    from conductor.service.metadata import format_due_at

    def stamp(value: float | None) -> str | None:
        return None if value is None else format_due_at(value)

    st = ms.schedule
    summary: dict[str, Any] = {
        "schedule": describe,
        "next_due_at": None,
        "next_due": None,
        "queued": None,
        "active": None,
        "last_success_at": None,
        "last_outcome": ms.last_exit,
        "last_error": ms.last_error,
        "failures": ms.failures,
        "retry_at": stamp(ms.retry_at) if ms.retry_at and ms.retry_at > now else None,
        "blocked_occurrences": 0,
        "skipped": 0,
        "last_skip": None,
        "degraded_reason": None,
        "health": "failing" if ms.failures else "healthy",
        "paused": ms.paused,
        "paused_at": stamp(ms.paused_at),
    }
    if st is None:
        return summary
    if not ms.paused:
        # A paused monitor has no next occurrence: its ticks are discarded until resumed.
        summary["next_due_at"] = st.next_due
        summary["next_due"] = stamp(st.next_due)
    if st.work is not None:
        summary["queued"] = {
            "due_at": stamp(st.work.due_at),
            "missed": st.work.missed,
            "retry": st.work.retry,
            "manual": st.work.manual,
        }
    if st.active is not None:
        summary["active"] = {
            "run_id": st.active.run_id,
            "due_at": stamp(st.active.due_at),
            "missed": st.active.missed,
            "started_at": stamp(st.active.started_at),
            "deadline": stamp(st.active.deadline),
            "timed_out": st.active.timeout_requested_at is not None,
            "stop_problem": st.active.stop_problem,
        }
    summary["last_success_at"] = stamp(st.last_success_at)
    summary["blocked_occurrences"] = st.blocked_streak
    summary["skipped"] = st.skipped
    if st.last_skip is not None:
        summary["last_skip"] = {
            "due_at": stamp(st.last_skip.due_at),
            "at": stamp(st.last_skip.at),
            "reason": st.last_skip.reason,
        }
    if st.active is not None and st.active.stop_problem:
        summary["degraded_reason"] = st.active.stop_problem
    elif st.blocked_streak >= DEGRADED_AFTER_BLOCKED:
        blocker = st.active.run_id if st.active is not None else "the previous pass"
        summary["degraded_reason"] = (
            f"{st.blocked_streak} consecutive occurrences came due while pass {blocker} "
            "was still running"
        )
    if summary["degraded_reason"]:
        summary["health"] = "degraded"
    return summary


def _describe_resume(ms: MonitorState, monitor: MonitorConfig, now: float) -> str:
    """What happens next after a resume, for the command's reply."""
    from conductor.service.metadata import format_due_at

    st = ms.schedule
    if st is not None and st.work is not None and st.work.manual:
        return "; the triggered pass retains its one-time backoff bypass and may run now"
    held = st is not None and st.work is not None
    if held and ms.retry_at is not None and ms.retry_at > now:
        return f"; the owed pass waits for its backoff until {format_due_at(ms.retry_at)}"
    if held:
        return "; the owed pass may run now"
    if monitor.scheduled is None:
        if ms.retry_at is not None and ms.retry_at > now:
            return f"; restarts wait for backoff until {format_due_at(ms.retry_at)}"
        return ""
    if st is not None and st.next_due is not None:
        return f"; next occurrence {format_due_at(st.next_due)}"
    return ""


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
                **({"scheduled": m.scheduled} if m.scheduled else {}),
                **({"health": m.health} if m.health else {}),
                **({"paused": True} if m.paused else {}),
            }
            for name, m in report.monitors.items()
        },
    }
