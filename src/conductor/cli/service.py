"""Typer subcommand group for ``conductor service``.

``conductor service`` keeps configured monitor workflows running in the
background under a per-user supervisor (launchd, a systemd user unit, or a
Task Scheduler logon task). See ``docs/service.md``.

Every ``conductor.service`` module, ``psutil`` and the CLI integration
adapter is imported inside the command bodies: ``conductor/cli/app.py``
imports this module on every ``conductor`` invocation.
"""

from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer
from rich.table import Table
from rich.text import Text

from conductor.console import make_console, styled

if TYPE_CHECKING:
    from conductor.service.config import ServiceConfig
    from conductor.service.control import ControlResponse
    from conductor.service.platforms import ManagerStatus
    from conductor.service.state import ServiceState
    from conductor.service.supervisor import Inventory

console = make_console(stderr=True)
output_console = make_console()

service_app = typer.Typer(
    name="service",
    help="Keep monitor workflows running in the background (per-user supervisor).",
    no_args_is_help=True,
)

_LOCK_WAIT_SECONDS = 30.0
_STALE_HEARTBEAT_FACTOR = 3.0


def _fail(error: Exception) -> typer.Exit:
    """Print ``error`` (and its suggestion) and return the exit to raise."""
    from conductor.service.config import error_message

    console.print(styled("[bold red]Error:[/bold red] {}", error_message(error)))
    suggestion = getattr(error, "suggestion", None)
    if suggestion:
        console.print(styled("[dim]{}[/dim]", suggestion))
    return typer.Exit(code=1)


def _refuse_unavailable(config: ServiceConfig) -> None:
    """Refuse (exit 1) a configuration with a scheduled monitor this install cannot run.

    Mirrors ``conductor fleet``'s missing-``tui`` message: the error, then a copy-pasteable
    install command on its own, never hard-wrapped, line.
    """
    from conductor.service.config import service_extra_hint, unavailable_monitors

    problems = unavailable_monitors(config)
    if not problems:
        return
    for reason in problems.values():
        console.print(styled("[bold red]Error:[/bold red] {}.", reason))
    console.print(
        styled("Install with: [cyan]{}[/cyan]", service_extra_hint()),
        soft_wrap=True,
    )
    raise typer.Exit(code=1)


def _home() -> Path:
    from conductor.service.config import conductor_home

    return conductor_home()


@service_app.command("install")
def install(
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Replace an existing registration that supervises a different Conductor home.",
        ),
    ] = False,
    no_start: Annotated[
        bool,
        typer.Option(
            "--no-start",
            help=(
                "Register (or refresh) the supervisor persistently disabled and stopped, "
                "without starting it even briefly. Start it later with `conductor service start`."
            ),
        ),
    ] = False,
) -> None:
    """Register and start the per-user supervisor.

    Creates an empty service.yaml in the Conductor home if none exists (an
    existing file is never overwritten), validates it, then registers the
    supervisor with this platform's per-user service manager and starts it.
    With --no-start the registration is written disabled and nothing starts.

    \b
    Examples:
        conductor service install
        conductor service install --no-start
        CONDUCTOR_HOME=~/conductor-work conductor service install
    """
    from conductor.exceptions import ConductorError
    from conductor.service.config import (
        DEFAULT_CONFIG_TEMPLATE,
        config_path,
        load_config,
        service_dir,
    )
    from conductor.service.platforms import build_install_spec, ensure_no_conflict, get_manager
    from conductor.service.state import ensure_private_dir

    home = _home()
    cfg = config_path(home)
    try:
        ensure_private_dir(service_dir(home))
        created = _create_config_if_missing(cfg, DEFAULT_CONFIG_TEMPLATE)
        config = load_config(cfg)
        _refuse_unavailable(config)
        manager = get_manager()
        if not force:
            ensure_no_conflict(manager.status(), home)
        manager.install(build_install_spec(home, service_dir(home) / "logs"), start=not no_start)
    except (ConductorError, OSError) as exc:
        raise _fail(exc) from None

    if created:
        console.print(styled("[green]Created[/green] {}", str(cfg)))
    if no_start:
        console.print(
            styled(
                "[green]Registered[/green] the Conductor service ({}) for {} ({} monitors); "
                "it is disabled and was not started. Start it with `conductor service start`.",
                manager.name,
                str(home),
                len(config.monitors),
            )
        )
    else:
        console.print(
            styled(
                "[green]Installed[/green] and started the Conductor service ({}) for {} "
                "({} monitors).",
                manager.name,
                str(home),
                len(config.monitors),
            )
        )
    console.print(
        styled(
            "[dim]Edit {} to add monitors; check with `conductor service status`. "
            "The install script refreshes this registration when it upgrades Conductor.[/dim]",
            str(cfg),
        )
    )


def _create_config_if_missing(path: Path, template: str) -> bool:
    """Create ``path`` from ``template`` unless it exists; never overwrite."""
    import os

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(template)
    return True


@service_app.command("validate")
def validate(
    path: Annotated[
        Path | None,
        typer.Argument(help="Configuration file to check (default: the Conductor home's)."),
    ] = None,
) -> None:
    """Check a service configuration without launching anything.

    Offline: registry workflow references are not fetched and no workflow is
    started.
    """
    from conductor.service.config import (
        ServiceConfigError,
        config_path,
        config_warnings,
        load_config,
    )

    target = path or config_path(_home())
    try:
        config = load_config(target)
    except ServiceConfigError as exc:
        raise _fail(exc) from None
    _refuse_unavailable(config)

    table = Table(title=styled("Monitors in {}", str(target)))
    for column in (
        "Monitor",
        "Enabled",
        "Workflow",
        "Working directory",
        "Schedule",
        "Restart",
        "Spec",
    ):
        table.add_column(column)
    for monitor in config.monitors.values():
        table.add_row(
            monitor.name,
            "yes" if monitor.enabled else "no",
            monitor.spec.workflow,
            monitor.spec.cwd,
            _describe_schedule(monitor),
            monitor.restart.policy,
            monitor.spec.spec_hash,
        )
    output_console.print(table)
    for warning in config_warnings(config):
        console.print(styled("[yellow]Warning:[/yellow] {}", warning))
    console.print(styled("[green]Valid[/green] ({} monitors)", len(config.monitors)))


def _describe_schedule(monitor: Any) -> str:
    """One-cell description of a monitor's mode for ``validate``."""
    scheduled = monitor.scheduled
    if scheduled is None:
        return "long-lived"
    parts = [
        scheduled.schedule.describe(),
        f"overlap {scheduled.overlap}",
        f"missed {scheduled.missed}",
        f"gates {monitor.spec.gates}",
    ]
    if scheduled.pass_timeout is not None:
        parts.append(f"timeout {_fmt_seconds(scheduled.pass_timeout)}")
    return ", ".join(parts)


@service_app.command("status")
def status(
    json_output: Annotated[
        bool, typer.Option("--json", help="Print machine-readable JSON to stdout.")
    ] = False,
) -> None:
    """Show the supervisor and every monitor (read-only; never prunes records).

    Reports the service manager's state separately from the supervisor's
    heartbeat, then each monitor's run, uptime, dashboard URL, failures,
    backoff, pending launches and configuration errors. Scheduled monitors
    also show their next occurrence, queued work, last success and outcome,
    skipped occurrences, pass timeout and any degradation.
    """
    payload = _collect_status(_home())
    if json_output:
        output_console.print_json(json.dumps(payload), ensure_ascii=True)
        return
    _render_status(payload)


def _collect_status(home: Path) -> dict[str, Any]:
    from conductor.service.config import (
        ServiceConfigError,
        config_path,
        config_warnings,
        error_message,
        load_config,
        service_dir,
    )
    from conductor.service.state import (
        HEARTBEAT_FILE_NAME,
        STATE_FILE_NAME,
        ServiceState,
        ServiceStateError,
        StateStore,
        read_heartbeat,
    )

    now = time.time()
    payload: dict[str, Any] = {"home": str(home), "config_path": str(config_path(home))}
    problems: list[str] = []

    payload["manager"] = _manager_status(problems)

    heartbeat: dict[str, Any] | None = None
    try:
        heartbeat = read_heartbeat(service_dir(home) / HEARTBEAT_FILE_NAME)
    except ServiceStateError as exc:
        problems.append(f"heartbeat unreadable: {exc}")
    payload["supervisor"] = _heartbeat_summary(heartbeat, now)

    config: ServiceConfig | None = None
    try:
        config = load_config(config_path(home))
        payload["config_error"] = None
        problems.extend(config_warnings(config))
        from conductor.service.config import unavailable_message, unavailable_monitors

        problems.extend(unavailable_message(r) for r in unavailable_monitors(config).values())
    except ServiceConfigError as exc:
        payload["config_error"] = error_message(exc)
    if heartbeat and heartbeat.get("config_error") and not payload["config_error"]:
        payload["config_error"] = heartbeat.get("config_error")

    state = ServiceState()
    try:
        state = StateStore(service_dir(home) / STATE_FILE_NAME).load()
    except ServiceStateError as exc:
        problems.append(f"state unreadable: {exc}")

    inventory: Inventory | None = None
    try:
        from conductor.service.adapter import CliServiceAdapter

        inventory = CliServiceAdapter().discover()
        payload["discovery_error"] = None
    except Exception as exc:  # noqa: BLE001 - status reports, never crashes
        payload["discovery_error"] = str(exc)

    payload["monitors"], payload["unknown_runs"] = _monitor_rows(config, state, inventory, now)
    supervisor = payload["supervisor"]
    recent_report = supervisor["heartbeat"] == "fresh" or (
        heartbeat is not None
        and supervisor["heartbeat"] == "stopped"
        and supervisor["age_seconds"]
        <= heartbeat.get("heartbeat_interval", 15.0) * _STALE_HEARTBEAT_FACTOR
    )
    if heartbeat and recent_report:
        reports = heartbeat.get("monitor_reports", {})
        if isinstance(reports, dict):
            for row in payload["monitors"]:
                report = reports.get(row["name"])
                if not isinstance(report, dict) or report.get("status") != "error":
                    continue
                diagnostics = report.get("problems")
                if not isinstance(diagnostics, list):
                    continue
                message = "; ".join(p for p in diagnostics if isinstance(p, str))
                row["status"] = "error"
                row["last_error"] = message or row["last_error"]
                if row.get("scheduled") is not None:
                    row["health"] = row["scheduled"]["health"] = "failing"
                    row["scheduled"]["last_error"] = row["last_error"]
    payload["problems"] = problems
    return payload


def _manager_status(problems: list[str]) -> dict[str, Any]:
    from conductor.exceptions import ConductorError
    from conductor.service.platforms import get_manager

    try:
        status: ManagerStatus = get_manager().status()
    except ConductorError as exc:
        problems.append(f"service manager: {exc}")
        return {"manager": None, "installed": None, "enabled": None, "running": None}
    return {
        "manager": status.manager,
        "installed": status.installed,
        "enabled": status.enabled,
        "running": status.running,
        "definition": str(status.definition) if status.definition else None,
        "registered_home": str(status.registered_home) if status.registered_home else None,
        "detail": status.detail,
    }


def _heartbeat_summary(heartbeat: dict[str, Any] | None, now: float) -> dict[str, Any]:
    if not heartbeat:
        return {"heartbeat": "missing"}
    updated = heartbeat.get("updated_at_epoch")
    interval = heartbeat.get("heartbeat_interval", 15.0)
    report = heartbeat.get("last_report")
    try:
        valid_numbers = (
            not isinstance(updated, bool)
            and isinstance(updated, int | float)
            and math.isfinite(updated)
            and not isinstance(interval, bool)
            and isinstance(interval, int | float)
            and math.isfinite(interval)
            and interval > 0
        )
    except OverflowError:
        valid_numbers = False
    if not valid_numbers or (report is not None and not isinstance(report, dict)):
        return {"heartbeat": "unknown", "last_error": "malformed heartbeat fields"}
    assert isinstance(updated, int | float)
    age = now - updated
    if heartbeat.get("stopping"):
        freshness = "stopped"
    elif age is None:
        freshness = "unknown"
    elif age <= interval * _STALE_HEARTBEAT_FACTOR:
        freshness = "fresh"
    else:
        freshness = "stale"
    report = report or {}
    return {
        "heartbeat": freshness,
        "age_seconds": None if age is None else round(age, 1),
        "pid": heartbeat.get("pid"),
        "started_at": heartbeat.get("started_at"),
        "updated_at": heartbeat.get("updated_at"),
        "last_action_at": heartbeat.get("last_action_at"),
        "last_error": report.get("error"),
    }


def _monitor_rows(
    config: ServiceConfig | None,
    state: ServiceState,
    inventory: Inventory | None,
    now: float,
) -> tuple[list[dict[str, Any]], list[str]]:
    from conductor.service.state import MonitorState
    from conductor.service.supervisor import (
        Inventory,
        attribute_runs,
        describe_retry,
        parse_iso_epoch,
        schedule_summary,
    )

    owned, unknown = attribute_runs(inventory or Inventory(runs=[]), state)
    names = list(config.monitors) if config else []
    names += sorted((set(owned) | set(state.monitors)) - set(names))
    rows: list[dict[str, Any]] = []
    for name in names:
        monitor = config.monitors.get(name) if config else None
        ms = state.monitors.get(name)
        runs = owned.get(name, [])
        spec = monitor.spec.spec_hash if monitor else None
        row: dict[str, Any] = {
            "name": name,
            "configured": monitor is not None,
            "description": monitor.description if monitor else None,
            "enabled": monitor.enabled if monitor else None,
            "status": "unknown" if inventory is None else "not running",
            "runs": [],
            "failures": ms.failures if ms else 0,
            "retry": describe_retry(ms, now) if ms else None,
            "pending": None,
            "last_error": ms.last_error if ms else None,
            "last_exit": ms.last_exit if ms else None,
            "paused": bool(ms and ms.paused),
            "paused_at": _stamp(ms.paused_at) if ms else None,
            "retry_at": _stamp(ms.retry_at) if ms and ms.retry_at and ms.retry_at > now else None,
        }
        for run in sorted(runs, key=lambda r: r.run_id):
            started = parse_iso_epoch(run.record.started_at)
            row["runs"].append(
                {
                    "run_id": run.run_id,
                    "pid": run.record.pid,
                    "url": (f"http://127.0.0.1:{run.record.port}" if run.record.port else None),
                    "uptime_seconds": None if started is None else round(now - started),
                    "current_spec": spec is not None
                    and run.ownership is not None
                    and run.ownership.spec == spec,
                    "identity": run.identity.value,
                    "at_gate": run.at_gate,
                }
            )
        if ms and ms.pending:
            row["pending"] = {
                "run_id": ms.pending.run_id,
                "port": ms.pending.port,
                "stage": ms.pending.stage,
                "reason": ms.pending.reason,
            }
        if monitor is not None and monitor.unavailable is not None:
            from conductor.service.config import unavailable_message

            row["unavailable"] = unavailable_message(monitor.unavailable)
            row["health"] = "unavailable"
        elif monitor is not None and monitor.scheduled is not None:
            summary = schedule_summary(
                ms or MonitorState(), monitor.scheduled.schedule.describe(), now
            )
            if ms is None or ms.schedule is None:
                # Not evaluated by a supervisor yet: it starts at its next occurrence.
                summary["next_due"] = None
            row["scheduled"] = summary
            row["health"] = summary["health"]
        if inventory is not None:
            row["status"] = _monitor_status(row, monitor, ms, spec, runs)
        elif monitor is not None and monitor.enabled:
            active = (row.get("scheduled") or {}).get("active") or {}
            if active.get("stop_problem"):
                row["status"] = "stop-unconfirmed"
            elif row["paused"]:
                row["status"] = "paused"
        rows.append(row)
    unknown_ids = sorted(run.run_id or f"pid {run.record.pid}" for run in unknown)
    return rows, unknown_ids


def _stamp(value: float | None) -> str | None:
    from conductor.service.metadata import format_due_at

    return None if value is None else format_due_at(value)


def _monitor_status(
    row: dict[str, Any], monitor: Any, ms: Any, spec: str | None, runs: list
) -> str:
    if monitor is not None and monitor.enabled and monitor.unavailable is not None:
        return "error"
    if row["paused"] and monitor is not None and monitor.enabled:
        active = (row.get("scheduled") or {}).get("active") or {}
        # A timed-out pass that could not be stopped is a problem a pause does not hide.
        return "stop-unconfirmed" if active.get("stop_problem") else "paused"
    scheduled = row.get("scheduled")
    if scheduled is not None and monitor is not None and monitor.enabled:
        return _scheduled_status(row, scheduled, runs)
    if row["pending"]:
        return f"pending ({row['pending']['stage']})"
    if runs:
        if len(runs) > 1:
            return f"running ({len(runs)} runs)"
        return "running" if row["runs"][0]["current_spec"] else "running (outdated)"
    if monitor is None:
        return "removed"
    if not monitor.enabled:
        return "disabled"
    if ms is not None and spec is not None and ms.completed_spec == spec:
        return "completed"
    if row["retry"]:
        return "backoff"
    return "not running"


def _scheduled_status(row: dict[str, Any], scheduled: dict[str, Any], runs: list) -> str:
    """Status of an enabled scheduled monitor (see ``docs/service.md``)."""
    active = scheduled.get("active") or {}
    if active.get("stop_problem"):
        return "stop-unconfirmed"
    if scheduled.get("health") == "degraded":
        return "degraded"
    if row["pending"]:
        return f"pending ({row['pending']['stage']})"
    if runs:
        if len(runs) > 1:
            return f"running ({len(runs)} runs)"
        return "running" if row["runs"][0]["current_spec"] else "running (outdated)"
    if row["retry"]:
        return "backoff"
    if scheduled.get("queued"):
        return "queued"
    return "idle"


def _scheduled_notes(scheduled: dict[str, Any]) -> list[str]:
    """Human notes for a scheduled monitor's status row."""
    notes: list[str] = []
    paused = bool(scheduled.get("paused"))
    if scheduled.get("degraded_reason"):
        notes.append(f"degraded: {scheduled['degraded_reason']}")
    active = scheduled.get("active")
    if active:
        if active.get("deadline"):
            notes.append(f"timeout at {active['deadline']}")
        if active.get("missed"):
            notes.append(f"recovering missed occurrence {active.get('due_at')}")
    queued = scheduled.get("queued")
    if queued:
        kind = (
            "triggered pass"
            if queued.get("manual")
            else "retry"
            if queued.get("retry")
            else "missed"
            if queued.get("missed")
            else "pass"
        )
        held = "held " if paused else "queued "
        notes.append(f"{held}{kind} for {queued.get('due_at')}")
    if scheduled.get("next_due"):
        notes.append(f"next {scheduled['next_due']}")
    if scheduled.get("last_success_at"):
        notes.append(f"last success {scheduled['last_success_at']}")
    if scheduled.get("last_outcome") and scheduled.get("last_outcome") != "success":
        notes.append(f"last outcome {scheduled['last_outcome']}")
    skip = scheduled.get("last_skip")
    if skip:
        count = scheduled.get("skipped", 0)
        notes.append(f"skipped {count} (last {skip.get('due_at')}, {skip.get('reason')})")
    return notes


def _fmt_seconds(seconds: Any) -> str:
    if not isinstance(seconds, int | float):
        return "-"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


def _render_status(payload: dict[str, Any]) -> None:
    manager = payload["manager"]
    supervisor = payload["supervisor"]
    if manager.get("installed") is None:
        manager_line = Text("unavailable")
    elif not manager["installed"]:
        manager_line = Text("not installed")
    else:
        enabled = {True: "enabled", False: "disabled", None: "enablement unknown"}
        running = {True: "running", False: "not running", None: "running state unknown"}
        manager_line = styled(
            "{}: {}, {}",
            manager["manager"],
            enabled[manager["enabled"]],
            running[manager["running"]],
        )
    output_console.print(styled("[bold]Service manager:[/bold] {}", manager_line))
    heartbeat = supervisor["heartbeat"]
    if heartbeat in ("missing", "unknown"):
        output_console.print(styled("[bold]Supervisor:[/bold] no heartbeat ({})", heartbeat))
    else:
        output_console.print(
            styled(
                "[bold]Supervisor:[/bold] heartbeat {} ({} ago, PID {}); last action {}",
                heartbeat,
                _fmt_seconds(supervisor.get("age_seconds")),
                supervisor.get("pid"),
                supervisor.get("last_action_at") or "none",
            )
        )
    output_console.print(styled("[bold]Configuration:[/bold] {}", payload["config_path"]))
    if payload.get("config_error"):
        output_console.print(
            styled("[bold red]Configuration error:[/bold red] {}", payload["config_error"])
        )
    if supervisor.get("last_error"):
        output_console.print(styled("[bold red]Last pass:[/bold red] {}", supervisor["last_error"]))
    if payload.get("discovery_error"):
        output_console.print(
            styled("[bold red]Run discovery incomplete:[/bold red] {}", payload["discovery_error"])
        )
    for problem in payload.get("problems", []):
        output_console.print(styled("[yellow]Warning:[/yellow] {}", problem))

    table = Table()
    for column in ("Monitor", "Status", "Run", "Uptime", "Dashboard", "Failures", "Note"):
        table.add_column(column)
    for row in payload["monitors"]:
        run = row["runs"][0] if row["runs"] else {}
        notes = []
        if row.get("paused"):
            notes.append(f"paused since {row.get('paused_at')}; nothing new is launched")
            if row.get("retry_at"):
                notes.append(f"backoff held until {row['retry_at']}")
        elif row["retry"]:
            notes.append(row["retry"])
        if row["pending"]:
            notes.append(
                f"run {row['pending']['run_id']} port {row['pending']['port']}: "
                f"{row['pending']['reason'] or 'awaiting evidence'}"
            )
        if row.get("unavailable"):
            notes.append(row["unavailable"])
        if run.get("at_gate"):
            notes.append("waiting at a human gate")
        if row.get("scheduled"):
            notes.extend(_scheduled_notes(row["scheduled"]))
        if row["last_error"]:
            notes.append(row["last_error"])
        table.add_row(
            row["name"],
            row["status"],
            run.get("run_id") or "-",
            _fmt_seconds(run.get("uptime_seconds")),
            run.get("url") or "-",
            str(row["failures"]),
            "; ".join(notes) or "-",
        )
    if payload["monitors"]:
        output_console.print(table)
    else:
        output_console.print(Text("No monitors configured."))
    if payload["unknown_runs"]:
        output_console.print(
            styled(
                "[yellow]Background runs with unknown ownership (block new launches):[/yellow] {}",
                ", ".join(payload["unknown_runs"]),
            )
        )


_MonitorArg = Annotated[str, typer.Argument(help="Name of the monitor in service.yaml.")]
_JsonOpt = Annotated[
    bool, typer.Option("--json", help="Print one machine-readable JSON object to stdout.")
]


@service_app.command("trigger")
def trigger(monitor: _MonitorArg, json_output: _JsonOpt = False) -> None:
    """Run one pass of a scheduled monitor now, through the running supervisor.

    The pass uses the monitor's launch specification and metadata and is
    journaled like a scheduled pass; the cadence is not changed. It skips
    restart backoff once. While a pass runs, `overlap: skip` refuses the
    trigger (exit 1) and `overlap: queue` queues one follow-up pass.
    Continuous, disabled and paused monitors are refused. Needs a running
    supervisor (`conductor service start` or `conductor service run`).

    \b
    Examples:
        conductor service trigger digest
        conductor service trigger digest --json
    """
    _run_control("trigger", monitor, json_output)


@service_app.command("pause")
def pause(monitor: _MonitorArg, json_output: _JsonOpt = False) -> None:
    """Stop launching a monitor until it is resumed (survives restarts).

    A running pass or run keeps running and is still tracked, and its
    pass_timeout still applies. A queued pass or retry and its backoff
    deadline are kept; schedule occurrences that come due while paused are
    discarded. Pausing a paused monitor succeeds without change. Needs a
    running supervisor.
    """
    _run_control("pause", monitor, json_output)


@service_app.command("resume")
def resume(monitor: _MonitorArg, json_output: _JsonOpt = False) -> None:
    """Let a paused monitor launch again.

    Does not start a pass by itself: a pass still owed from before the
    pause runs once its backoff (if any) has elapsed, except a queued manual
    pass keeps its one-time backoff bypass. With nothing owed, the monitor
    waits for its next occurrence. A continuous monitor resumes its restart
    policy. Resuming a monitor that is not paused succeeds without change.
    Needs a running supervisor.
    """
    _run_control("resume", monitor, json_output)


_CONTROL_DONE = {
    "launched": "[green]Triggered[/green] {}: {}.",
    "queued": "[green]Queued[/green] {}: {}.",
    "paused": "[green]Paused[/green] {}: {}.",
    "already_paused": "[dim]Unchanged[/dim] {}: {}.",
    "resumed": "[green]Resumed[/green] {}: {}.",
    "not_paused": "[dim]Unchanged[/dim] {}: {}.",
}

_CONTROL_HINTS = {
    "not_running": (
        "Start it with `conductor service start` (or `conductor service run` in the "
        "foreground); see `conductor service status`."
    ),
    "stale_endpoint": "Start it with `conductor service start`; see `conductor service status`.",
    "unsupported": (
        "Restart the supervisor so it runs this Conductor version: `conductor service stop` "
        "then `conductor service start`."
    ),
    "admission_timeout": (
        "The request was withdrawn before admission; the requested action was not executed. "
        "Try again once the supervisor is less busy."
    ),
    "supervisor_stopped": (
        "The requested action was not executed; check `conductor service status`."
    ),
    "indeterminate": (
        "A timeout does not cancel a claimed request: it may have executed or may still execute; "
        "a run may have started. Check `conductor service status` (and `conductor list`) "
        "for evidence, but current status alone never establishes retry safety."
    ),
    "interrupted": (
        "The request may have executed or may still execute; a run may have started. "
        "Check `conductor service status` for evidence, but current status alone never "
        "establishes retry safety."
    ),
    "launch_unconfirmed": (
        "The supervisor keeps waiting for evidence and will not launch another pass until "
        "this one is resolved; see `conductor service status`."
    ),
    "paused": "Resume it with `conductor service resume`.",
    "config_invalid": "Fix it (see `conductor service validate`) and try again.",
}


def _run_control(action: str, monitor: str, json_output: bool) -> None:
    from conductor.service.config import service_dir
    from conductor.service.control import submit

    response = submit(service_dir(_home()), action, monitor)
    if json_output:
        output_console.print_json(json.dumps(response.to_dict()), ensure_ascii=True)
    else:
        _render_control(response)
    if not response.ok:
        raise typer.Exit(code=1)


def _render_control(response: ControlResponse) -> None:
    result = response.result
    if result.ok:
        template = _CONTROL_DONE.get(result.outcome, "[green]Done[/green] {}: {}.")
        console.print(styled(template, response.monitor, result.message or result.outcome))
        return
    label = "Outcome unknown" if result.executed is None else "Error"
    console.print(
        styled(
            "[bold red]{}:[/bold red] {} {}: {}",
            label,
            response.action,
            response.monitor,
            result.message or result.code or "failed",
        )
    )
    hint = _CONTROL_HINTS.get(result.code or "")
    if hint:
        console.print(styled("[dim]{}[/dim]", hint))


@service_app.command("stop")
def stop() -> None:
    """Stop and disable the supervisor; monitor runs keep running.

    The stop persists across logins and reboots until `conductor service
    start`. To stop the runs as well use `conductor service uninstall
    --stop-runs`, or `conductor stop` for individual runs.
    """
    from conductor.exceptions import ConductorError
    from conductor.service.platforms import get_manager

    try:
        get_manager().stop()
    except ConductorError as exc:
        raise _fail(exc) from None
    console.print(
        Text.from_markup(
            "[green]Stopped[/green] the Conductor service. Monitor runs were left running."
        )
    )


@service_app.command("start")
def start() -> None:
    """Enable and start the installed supervisor."""
    from conductor.exceptions import ConductorError
    from conductor.service.platforms import get_manager

    try:
        get_manager().start()
    except ConductorError as exc:
        raise _fail(exc) from None
    console.print(Text.from_markup("[green]Started[/green] the Conductor service."))


@service_app.command("uninstall")
def uninstall(
    stop_runs: Annotated[
        bool,
        typer.Option(
            "--stop-runs",
            help="Also stop every run the service launched (after the supervisor has exited).",
        ),
    ] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Remove a registration even if it supervises a different Conductor home.",
        ),
    ] = False,
) -> None:
    """Stop and remove the supervisor registration.

    Monitor runs keep running unless --stop-runs is given. The configuration
    file and the service's logs and state are kept.
    """
    from conductor.exceptions import ConductorError
    from conductor.service.config import config_path, service_dir
    from conductor.service.lock import LOCK_FILE_NAME, ServiceLock
    from conductor.service.platforms import ensure_no_conflict, get_manager

    home = _home()
    try:
        manager = get_manager()
        current = manager.status()
        if not force:
            ensure_no_conflict(current, home)
        if current.installed:
            manager.uninstall()
            console.print(Text.from_markup("[green]Removed[/green] the Conductor service."))
        else:
            console.print(Text.from_markup("[dim]The Conductor service was not installed.[/dim]"))
    except (ConductorError, OSError) as exc:
        raise _fail(exc) from None

    lock = ServiceLock(service_dir(home) / LOCK_FILE_NAME)
    try:
        acquired = lock.acquire(timeout=_LOCK_WAIT_SECONDS)
    except OSError as exc:
        raise _fail(exc) from None
    try:
        if not acquired:
            console.print(
                Text.from_markup(
                    "[bold red]Error:[/bold red] a supervisor is still running for this "
                    "Conductor home, so no runs were stopped."
                )
            )
            raise typer.Exit(code=1)
        if stop_runs:
            _stop_service_runs()
    finally:
        lock.release()
    console.print(
        styled("[dim]Kept {} and {}.[/dim]", str(config_path(home)), str(service_dir(home)))
    )


def _stop_service_runs() -> None:
    from conductor.service.adapter import CliServiceAdapter
    from conductor.service.supervisor import DiscoveryError, ProcessIdentity

    adapter = CliServiceAdapter()
    try:
        inventory = adapter.discover()
    except DiscoveryError as exc:
        raise _fail(exc) from None
    tagged = [r for r in inventory.runs if r.ownership is not None and r.ownership.tagged]
    targets = [r for r in tagged if r.identity is ProcessIdentity.CONFIRMED]
    refused = [r for r in tagged if r.identity is not ProcessIdentity.CONFIRMED]
    results = adapter.stop(targets) if targets else []
    failed = [r for r in results if not r.stopped]
    for result in results:
        if result.stopped:
            console.print(styled("[green]Stopped[/green] run {}", result.run_id))
        else:
            console.print(
                styled(
                    "[bold red]Could not stop[/bold red] run {} ({})", result.run_id, result.outcome
                )
            )
    for run in refused:
        console.print(
            styled(
                "[bold red]Not stopped:[/bold red] run {} (PID {}) could not be identified; "
                "use `conductor stop --run-id {}`.",
                run.run_id,
                run.record.pid,
                run.run_id,
            )
        )
    unknown = [r for r in inventory.runs if r.ownership is None and r.record.mode == "bg"]
    for run in unknown:
        console.print(
            styled(
                "[yellow]Warning:[/yellow] run {} has unknown ownership and was not stopped.",
                run.run_id,
            )
        )
    if not tagged:
        console.print(Text.from_markup("[dim]No service runs were running.[/dim]"))
    if failed or refused:
        raise typer.Exit(code=1)


@service_app.command("run")
def run(
    once: Annotated[
        bool,
        typer.Option("--once", help="Reconcile every monitor once, then exit."),
    ] = False,
) -> None:
    """Run the supervisor in the foreground (what the service manager runs).

    Takes the same lock as the installed supervisor, so it refuses to run
    while that one is running. --once respects backoff and pending launches.
    """
    import logging
    import os

    from conductor.service.daemon import EXIT_CONFIG, EXIT_LOCKED, configure_logging, run_service

    home = _home()
    os.environ["CONDUCTOR_HOME"] = str(home)
    try:
        configure_logging(home, console_level=logging.INFO)
    except OSError as exc:
        raise _fail(exc) from None
    code = run_service(home, once=once)
    if code == EXIT_LOCKED:
        console.print(
            Text.from_markup(
                "[bold red]Error:[/bold red] another supervisor is running for this Conductor "
                "home. Use `conductor service stop` first."
            )
        )
    elif code == EXIT_CONFIG:
        console.print(
            Text.from_markup(
                "[bold red]Error:[/bold red] the service configuration is invalid; see "
                "`conductor service validate`."
            )
        )
    if code:
        raise typer.Exit(code=code)
