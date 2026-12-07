"""The service supervisor process: foreground loop, ``--once``, reload and shutdown.

Started by the platform service manager as::

    <python> -P -m conductor.service.daemon --home <absolute conductor home>

``--home`` is explicit because a service manager starts the daemon with a
minimal environment; ``CONDUCTOR_HOME`` is set from it once, at entry, before
anything reads it. On Windows the interpreter is ``pythonw.exe``, which has
no standard streams, so usable streams and file logging are set up before
the CLI integration adapter is imported.

Each iteration re-reads the configuration (an invalid or missing file keeps
the last valid configuration and is reported), reconciles the monitors that
are due, writes a heartbeat and sleeps until the next monitor or retry is
due. A signal ends the loop between monitors. Shutting down never stops
monitor runs: they keep running and the next supervisor adopts them.

Two kinds of deadline wake the loop: each monitor's health-check interval, and
the deadlines its state names (a scheduled occurrence, a retry, queued work
or a pass timeout). An overdue deadline falls back to the health-check interval
only after reconciliation has evaluated it and left it blocked. Newly overdue
deadlines remain eligible immediately.

A scheduled monitor's first evaluation after this process starts, or after a
sleep that overshot its request (the machine was suspended), is *resumed*:
occurrences that came due meanwhile count as missed. Time spent reconciling
(launching another monitor, say) is never mistaken for a suspension.
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import logging.handlers
import os
import signal
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from conductor.service.config import ServiceConfig
    from conductor.service.supervisor import ReconcileReport, ServiceAdapter

logger = logging.getLogger("conductor.service")

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CONFIG = 2
EXIT_LOCKED = 3

HEARTBEAT_INTERVAL_SECONDS = 15.0
"""Longest sleep between iterations, so status and reloads stay current."""
MIN_SLEEP_SECONDS = 0.5
SUSPENSION_TOLERANCE_SECONDS = 30.0
"""A sleep overshooting its request by more than this means the machine was suspended."""

LOG_DIR_NAME = "logs"
LOG_FILE_NAME = "supervisor.log"
_LOG_MAX_BYTES = 1_000_000
_LOG_BACKUPS = 3


def _ensure_streams() -> None:
    """Give a windowless interpreter usable ``sys.stdout``/``sys.stderr``."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115


def configure_logging(home: Path, *, console_level: int | None) -> Path:
    """Send service logs to a bounded rotating file (and optionally stderr).

    Returns:
        The log file path.
    """
    from conductor.service.config import service_dir
    from conductor.service.state import ensure_private_dir

    log_dir = service_dir(home) / LOG_DIR_NAME
    ensure_private_dir(log_dir)
    log_path = log_dir / LOG_FILE_NAME
    root = logging.getLogger("conductor")
    root.setLevel(logging.INFO)
    for handler in [h for h in root.handlers if getattr(h, "_conductor_service", False)]:
        root.removeHandler(handler)
        handler.close()
    fmt = logging.Formatter("%(asctime)s %(process)d %(levelname)s %(name)s: %(message)s")
    file_handler = logging.handlers.RotatingFileHandler(
        log_path, maxBytes=_LOG_MAX_BYTES, backupCount=_LOG_BACKUPS, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    file_handler._conductor_service = True  # type: ignore[attr-defined]
    root.addHandler(file_handler)
    if console_level is not None and sys.stderr is not None:
        console = logging.StreamHandler(sys.stderr)
        console.setLevel(console_level)
        console.setFormatter(logging.Formatter("conductor service: %(levelname)s: %(message)s"))
        console._conductor_service = True  # type: ignore[attr-defined]
        root.addHandler(console)
    return log_path


def _iso(ts: float | None) -> str | None:
    return None if ts is None else datetime.fromtimestamp(ts, UTC).isoformat()


class _Daemon:
    """One supervisor process's loop state."""

    def __init__(
        self,
        home: Path,
        *,
        adapter: ServiceAdapter,
        clock: Callable[[], float],
        stop_event: threading.Event,
    ) -> None:
        from conductor.service.config import config_path, service_dir
        from conductor.service.state import HEARTBEAT_FILE_NAME, STATE_FILE_NAME, StateStore
        from conductor.service.supervisor import Supervisor

        self.home = home
        self.config_file = config_path(home)
        self.heartbeat_path = service_dir(home) / HEARTBEAT_FILE_NAME
        self.store = StateStore(service_dir(home) / STATE_FILE_NAME)
        self.supervisor = Supervisor(adapter, self.store, clock=clock)
        self.clock = clock
        self.stop_event = stop_event
        self.config: ServiceConfig | None = None
        self.config_error: str | None = None
        self.next_due: dict[str, float] = {}
        """When each monitor is next due: the earlier of its health check and deadlines."""
        self.next_check: dict[str, float] = {}
        self.deadlines: dict[str, float] = {}
        self.blocked_deadlines: dict[str, set[float]] = {}
        self.monitor_reports: dict[str, dict[str, Any]] = {}
        self.resumed: set[str] = set()
        """Monitors whose next evaluation follows a restart or suspension."""
        self.started_at = clock()
        self.last_action_at: float | None = None
        self.last_report: ReconcileReport | None = None

    def load_initial(self) -> bool:
        from conductor.service.config import ServiceConfigError, error_message, load_config

        try:
            self.config = load_config(self.config_file)
        except ServiceConfigError as exc:
            self.config_error = error_message(exc)
            logger.error("Not starting: %s", exc)
            return False
        self.resumed = set(self.config.monitors)
        self._log_unavailable(self.config)
        return True

    def _log_unavailable(self, config: ServiceConfig) -> None:
        """Say loudly, once per (re)load, which monitors cannot run in this environment."""
        from conductor.service.config import unavailable_message, unavailable_monitors

        for reason in unavailable_monitors(config).values():
            logger.error("%s", unavailable_message(reason))

    def note_sleep(self, requested: float, started: float, ended: float) -> None:
        """Record how a sleep went; an overshoot marks every monitor as resumed."""
        if ended - started > requested + SUSPENSION_TOLERANCE_SECONDS:
            logger.info(
                "Slept %.0fs instead of %.0fs; treating the gap as a suspension",
                ended - started,
                requested,
            )
            if self.config is not None:
                self.resumed = set(self.config.monitors)

    def reload(self) -> None:
        """Adopt an edited configuration only if it is valid."""
        from conductor.service.config import (
            ServiceConfigError,
            error_message,
            parse_config,
            read_config_text,
        )

        assert self.config is not None
        try:
            text = read_config_text(self.config_file)
            import hashlib

            if hashlib.sha256(text.encode("utf-8")).hexdigest() == self.config.digest:
                if self.config_error:
                    logger.info("Configuration error resolved")
                self.config_error = None
                return
            config = parse_config(text, self.config_file)
        except ServiceConfigError as exc:
            if error_message(exc) != self.config_error:
                logger.error("Keeping the last valid configuration: %s", error_message(exc))
            self.config_error = error_message(exc)
            return
        added = set(config.monitors) - set(self.config.monitors)
        changed = {
            name
            for name, monitor in config.monitors.items()
            if name in self.config.monitors and self.config.monitors[name] != monitor
        }
        removed = set(self.config.monitors) - set(config.monitors)
        for name in added | changed | removed:
            self.next_due.pop(name, None)
            self.next_check.pop(name, None)
            self.deadlines.pop(name, None)
            self.blocked_deadlines.pop(name, None)
            self.monitor_reports.pop(name, None)
        self.resumed -= removed
        self.config = config
        self._log_unavailable(config)
        self.config_error = None
        logger.info("Reloaded configuration (%d monitors)", len(config.monitors))

    def iterate(self) -> ReconcileReport:
        from conductor.service.supervisor import report_to_dict

        assert self.config is not None
        now = self.clock()
        due = {n for n in self.config.monitors if self.next_due.get(n, 0.0) <= now}
        prior_deadlines = self._load_deadlines()
        report = self.supervisor.reconcile(
            self.config,
            due=due,
            should_stop=self.stop_event.is_set,
            resumed=self.resumed & due,
        )
        reconciled = set(report.monitors) if not report.error else set()
        self.resumed -= {name for name in reconciled if report.monitors[name].schedule_processed}
        for name in due:
            self.next_check[name] = now + self.config.monitors[name].check_interval
        for name in reconciled & due:
            self.blocked_deadlines[name] = {
                deadline for deadline in prior_deadlines.get(name, []) if deadline <= now
            }
        self.monitor_reports.update(report_to_dict(report)["monitors"])
        self._refresh_deadlines(self.clock())
        self.last_report = report
        if report.acted:
            self.last_action_at = now
        if report.error:
            logger.error("%s", report.error)
        for name, mreport in report.monitors.items():
            for action in mreport.actions:
                logger.info("%s: %s", name, action)
            for problem in mreport.problems:
                logger.warning("%s: %s", name, problem)
        logger.debug("Reconciled: %s", report_to_dict(report))
        return report

    def _load_deadlines(self) -> dict[str, list[float]]:
        from conductor.service.state import ServiceStateError

        try:
            state = self.store.load()
        except ServiceStateError:
            return {}
        return {name: state_deadlines(ms) for name, ms in state.monitors.items()}

    def _refresh_deadlines(self, now: float) -> None:
        """Keep newly overdue deadlines eligible until they have been evaluated."""
        assert self.config is not None
        self.deadlines = {}
        for name, deadlines in self._load_deadlines().items():
            if name not in self.config.monitors:
                continue
            blocked = self.blocked_deadlines.get(name, set())
            eligible = [d for d in deadlines if d > now or d not in blocked]
            if eligible:
                self.deadlines[name] = min(eligible)
        self.next_check = {n: t for n, t in self.next_check.items() if n in self.config.monitors}
        self.next_due = {}
        for name in set(self.next_check) | set(self.deadlines):
            self.next_due[name] = min(
                self.next_check.get(name, float("inf")), self.deadlines.get(name, float("inf"))
            )

    def sleep_seconds(self) -> float:
        now = self.clock()
        wake = now + HEARTBEAT_INTERVAL_SECONDS
        if self.next_due:
            wake = min(wake, min(self.next_due.values()))
        return max(MIN_SLEEP_SECONDS, wake - now)

    def write_heartbeat(self, *, stopping: bool = False) -> None:
        from conductor.service.state import write_heartbeat
        from conductor.service.supervisor import report_to_dict

        now = self.clock()
        payload: dict[str, Any] = {
            "pid": os.getpid(),
            "home": str(self.home),
            "config_path": str(self.config_file),
            "started_at": _iso(self.started_at),
            "updated_at": _iso(now),
            "updated_at_epoch": now,
            "heartbeat_interval": HEARTBEAT_INTERVAL_SECONDS,
            "last_action_at": _iso(self.last_action_at),
            "config_error": self.config_error,
            "stopping": stopping,
            "last_report": report_to_dict(self.last_report) if self.last_report else None,
            "monitor_reports": self.monitor_reports,
        }
        try:
            write_heartbeat(self.heartbeat_path, payload)
        except (OSError, ValueError) as exc:
            logger.warning("Could not write heartbeat %s: %s", self.heartbeat_path, exc)


def state_deadlines(ms: Any) -> list[float]:
    """Instants at which a monitor's state needs another look.

    The retry deadline, plus, for a scheduled monitor, its next occurrence and the active
    pass's timeout (until the timeout stop has been decided).
    """
    deadlines: list[float] = []
    if ms.retry_at is not None:
        deadlines.append(ms.retry_at)
    st = ms.schedule
    if st is not None:
        if st.next_due is not None:
            deadlines.append(st.next_due)
        active = st.active
        if active is not None and active.deadline is not None:
            deadlines.append(active.deadline)
    return deadlines


def run_service(
    home: Path,
    *,
    once: bool = False,
    adapter: ServiceAdapter | None = None,
    clock: Callable[[], float] = time.time,
    stop_event: threading.Event | None = None,
    install_signal_handlers: bool = True,
) -> int:
    """Run the supervisor until stopped (or once).

    Args:
        home: Absolute Conductor home whose configuration and state to use.
        once: Reconcile every monitor once, then exit.
        adapter: Side-effect adapter; the real CLI adapter by default.
        clock: Wall clock, injectable for tests.
        stop_event: Set to end the loop; created when omitted.
        install_signal_handlers: Route SIGTERM/SIGINT to ``stop_event``.

    Returns:
        :data:`EXIT_OK`, :data:`EXIT_CONFIG` for an invalid initial
        configuration, :data:`EXIT_LOCKED` when another supervisor holds the
        lock, or :data:`EXIT_ERROR` for a failed ``--once`` pass.
    """
    from conductor.service.config import service_dir
    from conductor.service.lock import LOCK_FILE_NAME, ServiceLock
    from conductor.service.state import ensure_private_dir

    home = home.resolve()
    os.environ["CONDUCTOR_HOME"] = str(home)
    stop_event = stop_event or threading.Event()
    try:
        ensure_private_dir(service_dir(home))
    except OSError as exc:
        logger.error("Cannot create %s: %s", service_dir(home), exc)
        return EXIT_ERROR
    lock = ServiceLock(service_dir(home) / LOCK_FILE_NAME)
    try:
        if not lock.acquire():
            logger.error("Another supervisor is already running for %s", home)
            return EXIT_LOCKED
    except OSError as exc:
        logger.error("Cannot take the supervisor lock %s: %s", lock.path, exc)
        return EXIT_ERROR

    restore = _install_signals(stop_event) if install_signal_handlers else None
    try:
        if adapter is None:
            from conductor.service.adapter import CliServiceAdapter

            adapter = CliServiceAdapter(clock=clock)
        daemon = _Daemon(home, adapter=adapter, clock=clock, stop_event=stop_event)
        if not daemon.load_initial() or daemon.config is None:
            daemon.write_heartbeat(stopping=True)
            return EXIT_CONFIG
        logger.info(
            "Supervisor started (pid %d, %d monitors)", os.getpid(), len(daemon.config.monitors)
        )
        while True:
            report = daemon.iterate()
            # A one-shot pass leaves no supervisor behind, so say so.
            daemon.write_heartbeat(stopping=once)
            if once:
                return EXIT_ERROR if report.error or _has_problems(report) else EXIT_OK
            requested = daemon.sleep_seconds()
            slept_from = clock()
            if stop_event.wait(requested):
                break
            daemon.note_sleep(requested, slept_from, clock())
            daemon.reload()
        logger.info("Supervisor stopping; monitor runs are left running")
        daemon.write_heartbeat(stopping=True)
        return EXIT_OK
    finally:
        if restore is not None:
            restore()
        lock.release()


def _has_problems(report: ReconcileReport) -> bool:
    return any(m.status == "error" for m in report.monitors.values())


def _install_signals(stop_event: threading.Event) -> Callable[[], None] | None:
    if threading.current_thread() is not threading.main_thread():
        return None
    names = ["SIGTERM", "SIGINT", "SIGHUP", "SIGBREAK"]
    previous: dict[int, Any] = {}

    def _handler(signum: int, _frame: Any) -> None:
        logger.info("Received signal %d; finishing the current step", signum)
        stop_event.set()

    for name in names:
        signum = getattr(signal, name, None)
        if signum is None:
            continue
        with contextlib.suppress(OSError, ValueError):
            previous[signum] = signal.signal(signum, _handler)

    def restore() -> None:
        for signum, handler in previous.items():
            with contextlib.suppress(OSError, ValueError, TypeError):
                signal.signal(signum, handler)

    return restore


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``python -m conductor.service.daemon``."""
    _ensure_streams()
    parser = argparse.ArgumentParser(prog="conductor-service")
    parser.add_argument("--home", required=True, help="Absolute Conductor home directory.")
    parser.add_argument("--once", action="store_true", help="Reconcile once and exit.")
    args = parser.parse_args(argv)
    home = Path(os.path.abspath(Path(args.home).expanduser()))
    os.environ["CONDUCTOR_HOME"] = str(home)
    try:
        configure_logging(home, console_level=logging.WARNING)
    except OSError as exc:
        print(f"conductor service: cannot open log file: {exc}", file=sys.stderr)
        return EXIT_ERROR
    return run_service(home, once=args.once)


if __name__ == "__main__":
    sys.exit(main())
