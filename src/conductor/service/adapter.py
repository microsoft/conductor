"""The supervisor's integration boundary with the CLI, fleet records and processes.

Everything the reconciliation loop does to the outside world happens here:

- **Discovery** reads live run records with the strict, non-pruning scan, so
  an unreadable or corrupt record makes the whole inventory unavailable
  instead of silently missing.
- **Ownership** is read from the *first root* ``workflow_started`` event of
  each run's event log (nested sub-workflow events carry a
  ``subworkflow_path`` and are skipped). A confirmed answer is cached.
- **Identity** separates "the pid is alive" from "the pid is this run":
  ``psutil`` start times reject pre-reboot records and reused pids, and the
  run's own dashboard confirms run id and pid. A dashboard that does not
  answer, or answers differently, never proves the original process died.
- **Launching** reuses :func:`conductor.cli.bg_runner.launch_background`
  (typed ``--input-json`` inputs, readiness gate, capture logs, detachment)
  with ``reparent=True``, a preallocated run id and port, per-run environment
  overrides and a console-capable interpreter. Workflows are not parsed here;
  the child validates them on its own execution path.
- **Stopping** goes through :func:`conductor.cli.app.stop_records` in strict
  identity mode. A run at a human gate is never stopped, except by
  :meth:`CliServiceAdapter.stop_timed_out` for a scheduled pass past its
  ``pass_timeout``, which still requires a confirmed identity and death.
- **Scheduled passes** are stamped with their occurrence
  (``conductor_service_due_at``/``conductor_service_missed``) and launched with
  an explicit gate policy and ``--exit-on-completion``, so an open dashboard
  never keeps a finished pass alive.

CLI and fleet modules are imported inside functions: importing
``conductor.cli`` pulls in the whole Typer application.
"""

from __future__ import annotations

import io
import json
import logging
import os
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from conductor.service.metadata import (
    DUE_AT_METADATA_KEY,
    MISSED_METADATA_KEY,
    MONITOR_METADATA_KEY,
    SERVICE_METADATA_KEY,
    SPEC_METADATA_KEY,
    decode_service_tags,
    format_due_at,
)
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
    parse_iso_epoch,
)

if TYPE_CHECKING:
    from conductor.fleet.records import RunRecord
    from conductor.service.config import MonitorConfig
    from conductor.service.state import PendingLaunch

logger = logging.getLogger(__name__)

_DASHBOARD_TIMEOUT_SECONDS = 2.0
# A record's ``started_at`` is written by the run after its process started;
# a process created noticeably *after* it cannot be that run (pid reuse).
_START_TIME_SLACK_SECONDS = 5.0
# A pending launch's process cannot have been created before its intent.
_PENDING_START_SLACK_SECONDS = 2.0


class _Unknown:
    """Sentinel for "ownership could not be read yet" (never cached)."""


_UNKNOWN = _Unknown()


def console_interpreter(executable: str | None = None) -> str:
    """Return a console-capable Python for launched runs and launch helpers.

    A windowless Windows supervisor runs under ``pythonw.exe``, whose
    children would have no usable standard streams; the sibling
    ``python.exe`` of the same environment is used instead.
    """
    exe = executable or sys.executable
    path = Path(exe)
    if path.name.lower() == "pythonw.exe":
        candidate = path.with_name("python.exe")
        if candidate.is_file():
            return str(candidate)
    return exe


def read_root_ownership(event_log_path: str) -> Ownership | None:
    """Read the service tags from the first root ``workflow_started`` event.

    Returns:
        The tags, an untagged :class:`Ownership` for an ordinary run, or
        ``None`` when the log or its first root event cannot be read yet
        (missing log, partial log, malformed tags). ``None`` is uncertainty,
        never "untagged".
    """
    if not event_log_path:
        logger.warning(
            "Could not read ownership from event log %r: no path recorded", event_log_path
        )
        return None
    from conductor.fleet.summary import stream_event_log

    try:
        for event in stream_event_log(
            Path(event_log_path), keep_types=frozenset({"workflow_started"})
        ):
            if event.get("type") != "workflow_started":
                continue
            data = event.get("data")
            if not isinstance(data, dict) or data.get("subworkflow_path"):
                continue
            ownership = _ownership_from_metadata(data.get("metadata"))
            if ownership is None:
                logger.warning(
                    "Could not read ownership from event log %s: incomplete service tags",
                    event_log_path,
                )
            return ownership
    except OSError as exc:
        logger.warning("Could not read ownership from event log %s: %s", event_log_path, exc)
        return None
    logger.warning(
        "Could not read ownership from event log %s: no readable root workflow_started event",
        event_log_path,
    )
    return None


def _ownership_from_metadata(metadata: Any) -> Ownership | None:
    tags = decode_service_tags(metadata)
    if tags is None:
        # Claims service ownership but cannot say which monitor or spec.
        return None
    if not tags.tagged:
        return Ownership(tagged=False)
    return Ownership(tagged=True, monitor=tags.monitor, spec=tags.spec)


def probe_dashboard(port: int | None) -> dict[str, Any] | None:
    """``GET /api/info`` on ``port`` once; ``None`` when it does not answer usefully."""
    if port is None:
        return None
    import httpx

    try:
        resp = httpx.get(f"http://127.0.0.1:{port}/api/info", timeout=_DASHBOARD_TIMEOUT_SECONDS)
        resp.raise_for_status()
        info = resp.json()
    except Exception as exc:  # noqa: BLE001 - any failure means "no answer"
        logger.debug("Dashboard probe on port %s failed: %s", port, exc)
        return None
    return info if isinstance(info, dict) else None


@dataclass(frozen=True)
class _ProcessFacts:
    alive: bool
    consistent: bool | None
    """``True``/``False`` when psutil could compare start times, else ``None``."""


def _process_facts(pid: int, started_at: float | None) -> _ProcessFacts:
    """Classify ``pid`` against a record's start time using ``psutil``."""
    import psutil

    try:
        proc = psutil.Process(pid)
        created = proc.create_time()
        boot = psutil.boot_time()
    except psutil.NoSuchProcess:
        return _ProcessFacts(alive=False, consistent=False)
    except (psutil.AccessDenied, OSError):
        return _ProcessFacts(alive=True, consistent=None)
    if started_at is None:
        return _ProcessFacts(alive=True, consistent=None)
    if started_at < boot - 1.0:
        # The record predates the last boot: its process cannot still exist.
        return _ProcessFacts(alive=True, consistent=False)
    if created > started_at + _START_TIME_SLACK_SECONDS:
        return _ProcessFacts(alive=True, consistent=False)
    return _ProcessFacts(alive=True, consistent=True)


class CliServiceAdapter:
    """:class:`~conductor.service.supervisor.ServiceAdapter` over the real CLI."""

    def __init__(
        self,
        *,
        interpreter: str | None = None,
        windowless: bool | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.interpreter = interpreter or console_interpreter()
        self.windowless = sys.platform == "win32" if windowless is None else windowless
        self.clock = clock
        self._ownership_cache: dict[tuple[str, int, str, str], Ownership] = {}

    # -- discovery -----------------------------------------------------

    def discover(self, known_run_ids: Iterable[str] = ()) -> Inventory:
        """Return every live run, classified; raise :class:`DiscoveryError` if incomplete."""
        from conductor.fleet.records import RunRecordScanError, scan_run_records

        try:
            records = scan_run_records(strict=True)
        except (RunRecordScanError, OSError) as exc:
            raise DiscoveryError(str(exc)) from exc

        live = {r.run_id for r in records if r.run_id}
        self._ownership_cache = {k: v for k, v in self._ownership_cache.items() if k[0] in live}
        runs: list[LiveRun] = []
        for record in records:
            ownership = self.ownership(record)
            # Only a run the service might act on needs its dashboard asked.
            relevant = ownership is None or ownership.tagged
            identity = self.identity(record, probe=relevant)
            if identity is None:
                continue
            at_gate = False
            if ownership is not None and ownership.tagged:
                at_gate = self._at_gate(record)
            runs.append(LiveRun(record, ownership, identity, at_gate))
        return Inventory(runs=runs)

    def ownership(self, record: RunRecord) -> Ownership | None:
        """Cached :func:`read_root_ownership` for ``record``."""
        key = (record.run_id, record.pid, record.started_at, record.event_log_path)
        cached = self._ownership_cache.get(key)
        if cached is not None:
            return cached
        ownership = read_root_ownership(record.event_log_path)
        if ownership is not None:
            self._ownership_cache[key] = ownership
        return ownership

    def identity(self, record: RunRecord, *, probe: bool = True) -> ProcessIdentity | None:
        """Classify ``record``'s process; ``None`` when it is not the recorded run.

        Args:
            record: The live record to classify.
            probe: Ask the run's dashboard to confirm it (skipped for runs the
                service will never act on).
        """
        from conductor.cli.pid import Liveness, process_liveness

        if process_liveness(record.pid) is Liveness.DEAD:
            return None
        facts = _process_facts(record.pid, parse_iso_epoch(record.started_at))
        if not facts.alive or facts.consistent is False:
            return None
        info = probe_dashboard(record.port) if probe else None
        if (
            info is not None
            and info.get("pid") == record.pid
            and record.run_id
            and info.get("run_id") == record.run_id
        ):
            return ProcessIdentity.CONFIRMED
        return ProcessIdentity.ALIVE if facts.consistent else ProcessIdentity.UNKNOWN

    def _at_gate(self, record: RunRecord) -> bool:
        """Return whether any human gate is open or its evidence is incomplete."""
        gates: set[tuple[tuple[str, ...], str, str | None]] = set()
        root_seen = False
        try:
            with open(record.event_log_path, encoding="utf-8") as log:
                for line_number, line in enumerate(log, 1):
                    if not line.strip():
                        continue
                    event = json.loads(line)
                    if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                        raise ValueError(f"invalid event at line {line_number}")
                    data = event.get("data")
                    if not isinstance(data, dict):
                        raise ValueError(f"invalid event data at line {line_number}")
                    path = data.get("subworkflow_path", [])
                    if not isinstance(path, list) or not all(isinstance(p, str) for p in path):
                        raise ValueError(f"invalid context path at line {line_number}")
                    context = tuple(path)
                    kind = event["type"]
                    if kind in {
                        "workflow_started",
                        "run_continued",
                        "workflow_completed",
                        "workflow_failed",
                    }:
                        if kind == "workflow_started" and not context:
                            root_seen = True
                        gates = {g for g in gates if g[0][: len(context)] != context}
                    elif kind in {"gate_presented", "gate_resolved", "questions_completed"}:
                        name = data.get("agent_name")
                        prompt_id = data.get("prompt_id")
                        if not isinstance(name, str) or not name:
                            raise ValueError(f"invalid gate name at line {line_number}")
                        if prompt_id is not None and not isinstance(prompt_id, str):
                            raise ValueError(f"invalid prompt id at line {line_number}")
                        key = (context, name, prompt_id)
                        if kind == "gate_presented":
                            gates.add(key)
                        elif kind == "gate_resolved":
                            gates.discard(key)
                        else:
                            gates = {g for g in gates if g[:2] != key[:2]}
            if not root_seen:
                raise ValueError("no root workflow_started event")
            return bool(gates)
        except Exception as exc:  # noqa: BLE001 - unreadable evidence must block automatic stops
            logger.warning(
                "Could not read gate state of run %s from %r: %s",
                record.run_id,
                record.event_log_path,
                exc,
            )
            return True

    # -- terminal and pending evidence ---------------------------------

    def terminal(self, run_id: str) -> TerminalInfo | None:
        """Strict terminal lookup."""
        from conductor.fleet.records import RunRecordScanError, read_terminal_record

        try:
            record = read_terminal_record(run_id, strict=True)
        except (RunRecordScanError, OSError, ValueError) as exc:
            raise DiscoveryError(str(exc)) from exc
        if record is None:
            return None
        error = None
        if record.error_type or record.error_message:
            error = ": ".join(p for p in (record.error_type, record.error_message) if p)
        return TerminalInfo(
            status=record.status, ended_at=parse_iso_epoch(record.ended_at), error=error
        )

    def completion_hint(self, run_id: str) -> bool | None:
        """Cheaply guess whether ``run_id`` has ended, for a queued manual pass.

        Reads only this run's terminal and live records (never pruning) and asks the
        conservative listing liveness probe; no dashboard, no full scan. ``True`` means
        "looks ended", ``False`` "looks alive", ``None`` inconclusive. The answer only
        prompts a strict reconciliation, never a launch or stop.
        """
        from conductor.cli.pid import is_process_alive
        from conductor.fleet.records import read_run_record, read_terminal_record

        try:
            if read_terminal_record(run_id) is not None:
                return True
            record = read_run_record(run_id)
        except Exception as exc:  # noqa: BLE001 - a hint failing only means "look later"
            logger.debug("Completion hint for %s failed: %s", run_id, exc)
            return None
        if record is None:
            return None
        try:
            return not is_process_alive(record.pid)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Liveness probe for %s failed: %s", run_id, exc)
            return None

    def check_pending(self, pending: PendingLaunch) -> PendingCheck:
        """Look for any evidence of a pending launch beyond its (absent) live record."""
        try:
            if self.terminal(pending.run_id) is not None:
                return PendingCheck(PendingEvidence.COMPLETED, "terminal record found")
        except DiscoveryError as exc:
            return PendingCheck(PendingEvidence.UNKNOWN, f"terminal evidence unreadable: {exc}")

        info = probe_dashboard(pending.port)
        if info is not None:
            pid = info.get("pid")
            pid = pid if isinstance(pid, int) and not isinstance(pid, bool) else None
            if info.get("run_id") == pending.run_id or (
                pid is not None and pid in pending.candidate_pids
            ):
                return PendingCheck(
                    PendingEvidence.UNRECORDED,
                    f"dashboard on port {pending.port} answers for the run",
                    dashboard_pid=pid,
                )
            if not info.get("run_id"):
                return PendingCheck(
                    PendingEvidence.UNKNOWN,
                    f"a dashboard on port {pending.port} has not reported its run yet",
                )

        try:
            survivors = self._pending_processes(pending)
        except Exception as exc:  # noqa: BLE001 - no scan means no proof of absence
            return PendingCheck(PendingEvidence.UNKNOWN, f"process scan failed: {exc}")
        if survivors:
            return PendingCheck(
                PendingEvidence.UNKNOWN,
                "processes that may belong to the launch are still running: "
                + ", ".join(survivors),
            )
        return PendingCheck(
            PendingEvidence.ABSENT, "no record, dashboard or process of the launch exists"
        )

    def _pending_processes(self, pending: PendingLaunch) -> list[str]:
        """Describe live processes that could belong to ``pending``."""
        import psutil

        floor = pending.created_at - _PENDING_START_SLACK_SECONDS
        found: list[str] = []
        for pid in [*pending.candidate_pids, *([pending.helper_pid] if pending.helper_pid else [])]:
            facts = _process_facts(pid, None)
            if not facts.alive:
                continue
            try:
                if psutil.Process(pid).create_time() >= floor:
                    found.append(f"PID {pid}")
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied:
                found.append(f"PID {pid} (unverifiable)")
        port = str(pending.port)
        me = os.getpid()
        for proc in psutil.process_iter(["pid", "cmdline", "create_time"]):
            try:
                pid = proc.info["pid"]
                cmdline = proc.info.get("cmdline") or []
                created = proc.info.get("create_time")
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied as exc:
                found.append(f"process with inaccessible launch evidence ({exc})")
                continue
            if pid == me or (created is not None and created < floor):
                continue
            if not cmdline:
                found.append(f"PID {pid} (command line unavailable)")
            elif "conductor.cli.bg_launcher" in cmdline:
                found.append(f"PID {pid} (launch helper)")
            elif "conductor" in cmdline and _has_option(cmdline, "--web-port", port):
                found.append(f"PID {pid} (run on port {port})")
        return found

    # -- launching and stopping ----------------------------------------

    def allocate(self) -> tuple[str, int]:
        """A fresh run id and a free localhost port."""
        from conductor.cli.bg_runner import _find_free_port
        from conductor.run_id import new_run_id

        return new_run_id(), _find_free_port()

    def launch(
        self,
        monitor: MonitorConfig,
        run_id: str,
        port: int,
        occurrence: Occurrence | None = None,
    ) -> LaunchOutcome:
        """Launch ``monitor`` as a reparented background run.

        The workflow reference is resolved afresh on every attempt. A scheduled pass is
        stamped with ``occurrence`` and launched with its gate policy and
        ``--exit-on-completion``.
        """
        from conductor.cli.bg_runner import launch_background
        from conductor.exceptions import BackgroundLaunchUnconfirmedError

        spec = monitor.spec
        try:
            workflow_path, oci_identity = _resolve_workflow(spec.workflow, spec.workflow_kind)
        except Exception as exc:  # noqa: BLE001 - nothing was spawned
            return LaunchOutcome(kind="failed", error=f"{type(exc).__name__}: {exc}")

        metadata = {
            **spec.metadata,
            SERVICE_METADATA_KEY: "true",
            MONITOR_METADATA_KEY: monitor.name,
            SPEC_METADATA_KEY: spec.spec_hash,
        }
        scheduled_kwargs: dict[str, Any] = {}
        if spec.scheduled:
            if occurrence is not None:
                metadata[DUE_AT_METADATA_KEY] = format_due_at(occurrence.due_at)
                metadata[MISSED_METADATA_KEY] = "true" if occurrence.missed else "false"
            scheduled_kwargs = {"gates": spec.gates, "exit_on_completion": True}
        try:
            launch = launch_background(
                workflow_path=workflow_path,
                inputs=spec.inputs,
                provider_override=spec.provider,
                skip_gates=spec.skip_gates,
                web_port=port,
                metadata=metadata,
                environment=spec.environment,
                cwd=Path(spec.cwd),
                reparent=True,
                oci_identity=oci_identity,
                env_overrides=spec.env or None,
                interpreter=self.interpreter,
                run_id=run_id,
                windowless=self.windowless,
                **scheduled_kwargs,
            )
        except BackgroundLaunchUnconfirmedError as exc:
            pids = set(exc.surviving_pids)
            if exc.child_pid:
                pids.add(exc.child_pid)
            return LaunchOutcome(
                kind="unconfirmed",
                error=str(exc),
                candidate_pids=tuple(sorted(pids)),
                helper_pid=exc.helper_pid if not exc.helper_reaped else None,
            )
        except (RuntimeError, ValueError, OSError) as exc:
            terminal: TerminalInfo | None = None
            try:
                terminal = self.terminal(run_id)
            except DiscoveryError as read_exc:
                logger.warning("Could not read terminal record of %s: %s", run_id, read_exc)
                return LaunchOutcome(
                    kind="unconfirmed",
                    error=f"{exc}; terminal evidence unreadable: {read_exc}",
                )
            return LaunchOutcome(kind="failed", error=str(exc), terminal=terminal)
        return LaunchOutcome(
            kind="launched",
            url=launch.url,
            still_running=launch.still_running,
            run_record_written=launch.run_record_written,
        )

    def stop_timed_out(self, run: LiveRun) -> StopResult:
        """Stop a scheduled pass past its ``pass_timeout``, even at a human gate.

        The gate exception is the only difference from :meth:`stop`: the identity must be
        confirmed by the run's own dashboard, and only confirmed termination counts.
        """
        from conductor.cli.app import stop_records
        from conductor.console import make_console

        if run.journaled or run.identity is not ProcessIdentity.CONFIRMED:
            return StopResult(run.run_id, False, f"identity not confirmed ({run.identity.value})")
        buffer = io.StringIO()
        con = make_console(file=buffer, width=200)
        outcome = stop_records([run.record], con, strict_identity=True)
        text = buffer.getvalue().strip()
        if text:
            logger.info("Stop ladder (pass timeout): %s", text)
        for record in outcome.stopped:
            if record.run_id == run.run_id:
                return StopResult(run.run_id, True, "stopped")
        for record, why in outcome.failed:
            if record.run_id == run.run_id:
                return StopResult(run.run_id, False, why)
        return StopResult(run.run_id, False, "the stop ladder reported no outcome")

    def stop(self, runs: list[LiveRun]) -> list[StopResult]:
        """Stop ``runs`` through the strict stop ladder."""
        from conductor.cli.app import stop_records
        from conductor.console import make_console

        buffer = io.StringIO()
        con = make_console(file=buffer, width=200)
        results: list[StopResult] = []
        for run in runs:
            if self._at_gate(run.record):
                reason = "human gate active or gate evidence unavailable"
                logger.warning("Refusing automatic stop of run %s: %s", run.run_id, reason)
                results.append(StopResult(run.run_id, False, reason))
                continue
            outcome = stop_records([run.record], con, strict_identity=True)
            results += [StopResult(r.run_id, True, "stopped") for r in outcome.stopped]
            results += [StopResult(r.run_id, False, why) for r, why in outcome.failed]
        text = buffer.getvalue().strip()
        if text:
            logger.info("Stop ladder: %s", text)
        return results


def _has_option(cmdline: list[str], option: str, value: str) -> bool:
    return any(a == option and b == value for a, b in zip(cmdline, cmdline[1:], strict=False))


def _resolve_workflow(workflow: str, kind: str) -> tuple[Path, Any]:
    """Resolve a monitor's workflow reference at launch time."""
    if kind == "file":
        return Path(workflow), None
    if kind == "oci":
        from conductor.bundle.oci_source import (
            OciWorkflowFiles,
            prepare_oci_source,
            resolve_oci_source,
        )

        source = resolve_oci_source(workflow)
        files = OciWorkflowFiles(prepare_oci_source(source, request=workflow))
        return files.entrypoint, files.source.identity
    from conductor.registry.cache import resolve_and_fetch
    from conductor.registry.resolver import resolve_ref

    return resolve_and_fetch(resolve_ref(workflow)), None
