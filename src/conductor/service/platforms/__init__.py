"""Per-user service registration: launchd, systemd user units, Task Scheduler.

Every manager registers the same thing: run ``<python> -P -m
conductor.service.daemon --home <home>`` for the current user, restart it if
it exits, start it at login, and leave the workflows it launched running when
it is stopped. Nothing here registers a system daemon or asks for elevation.

``stop`` and ``start`` persist through the manager's own *disabled* state,
so a stopped supervisor stays stopped across logins and reboots until
``start``. An existing registration that targets a different Conductor home
is reported as a conflict, never silently overwritten.

All manager commands run without a shell, with a bounded timeout.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from conductor.exceptions import ConductorError
from conductor.filesystem import exists_strict, is_file_strict

SERVICE_LABEL = "com.github.microsoft.conductor.service"
"""launchd label."""
SYSTEMD_UNIT = "conductor-service.service"
WINDOWS_TASK_NAME = "Conductor Service"

COMMAND_TIMEOUT_SECONDS = 30.0
RESTART_DELAY_SECONDS = 30


class ServiceManagerError(ConductorError):
    """A service-manager operation failed or is unsupported here."""


@dataclass(frozen=True)
class CommandResult:
    """Outcome of one manager command."""

    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[Sequence[str]], CommandResult]


def run_command(args: Sequence[str]) -> CommandResult:
    """Run a manager command without a shell, bounded by a timeout."""
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            list(args),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=COMMAND_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ServiceManagerError(f"{args[0]} is not available: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ServiceManagerError(
            f"`{' '.join(args)}` did not finish within {COMMAND_TIMEOUT_SECONDS:g}s"
        ) from exc
    except OSError as exc:
        raise ServiceManagerError(f"`{' '.join(args)}` could not be run: {exc}") from exc
    return CommandResult(tuple(args), proc.returncode, proc.stdout or "", proc.stderr or "")


def check(result: CommandResult, what: str) -> CommandResult:
    """Raise :class:`ServiceManagerError` unless ``result`` succeeded."""
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise ServiceManagerError(
            f"Could not {what}: `{' '.join(result.args)}` exited with "
            f"{result.returncode}" + (f": {detail}" if detail else "")
        )
    return result


@contextmanager
def definition_io(what: str, path: Path, *, suggestion: str | None = None) -> Iterator[None]:
    """Report definition filesystem failures with operation and path context."""
    try:
        yield
    except (OSError, UnicodeError, ValueError) as exc:
        raise ServiceManagerError(f"Could not {what} {path}: {exc}", suggestion=suggestion) from exc


def definition_exists(path: Path) -> bool:
    """Inspect a definition without treating permission failures as absence."""
    with definition_io("inspect", path):
        return exists_strict(path)


@dataclass(frozen=True)
class InstallSpec:
    """What a registration runs.

    Attributes:
        interpreter: Absolute Python that runs the daemon (``pythonw.exe`` on
            Windows).
        home: Absolute Conductor home passed as ``--home``.
        path_env: ``PATH`` captured at install time (POSIX only). No other
            variable is captured, so shell-exported credentials are never
            copied into a service definition.
        log_dir: Directory for the manager's own stdout/stderr capture.
    """

    interpreter: str
    home: Path
    path_env: str | None
    log_dir: Path

    def daemon_args(self) -> list[str]:
        """Arguments after the interpreter."""
        return ["-P", "-m", "conductor.service.daemon", "--home", str(self.home)]

    def argv(self) -> list[str]:
        """The complete daemon command line."""
        return [self.interpreter, *self.daemon_args()]


@dataclass(frozen=True)
class ManagerStatus:
    """What the service manager reports.

    ``enabled``/``running`` are ``None`` when the manager cannot say.
    """

    manager: str
    installed: bool
    enabled: bool | None
    running: bool | None
    definition: Path | None
    registered_home: Path | None
    detail: str = ""


class ServiceManager(Protocol):
    """One platform's per-user service manager."""

    name: str

    def status(self) -> ManagerStatus:
        """Report registration, enablement and running state."""
        ...

    def install(self, spec: InstallSpec, *, start: bool = True) -> None:
        """Write the definition, enable it and start it.

        With ``start=False`` the registration is left persistently disabled
        and stopped instead: nothing is started, not even transiently.
        """
        ...

    def start(self) -> None:
        """Persistently enable and start the registered supervisor."""
        ...

    def stop(self) -> None:
        """Persistently disable and stop the supervisor; runs keep going."""
        ...

    def uninstall(self) -> None:
        """Stop, disable and remove the registration."""
        ...


def build_install_spec(home: Path, log_dir: Path) -> InstallSpec:
    """Describe a registration for this interpreter and ``home``."""
    interpreter = daemon_interpreter()
    path_env = None if sys.platform == "win32" else os.environ.get("PATH")
    return InstallSpec(
        interpreter=interpreter,
        home=Path(os.path.abspath(home)),
        path_env=path_env,
        log_dir=Path(os.path.abspath(log_dir)),
    )


def daemon_interpreter(executable: str | None = None, platform: str | None = None) -> str:
    """Return the absolute interpreter the service should run.

    Windows uses the same environment's ``pythonw.exe`` so the logon task
    never shows a console window.
    """
    exe = Path(os.path.abspath(executable or sys.executable))
    if (platform or sys.platform) == "win32" and exe.name.lower() == "python.exe":
        candidate = exe.with_name("pythonw.exe")
        with definition_io("inspect the windowless service interpreter", candidate):
            if is_file_strict(candidate):
                return str(candidate)
    return str(exe)


def home_from_args(args: Sequence[str]) -> Path | None:
    """Extract ``--home`` from a registered daemon command line."""
    items = list(args)
    if not all(isinstance(item, str) for item in items):
        return None
    for index, item in enumerate(items):
        if item == "--home" and index + 1 < len(items):
            return Path(items[index + 1]) if items[index + 1].strip() else None
        if item.startswith("--home="):
            value = item.split("=", 1)[1]
            return Path(value) if value.strip() else None
    return None


def same_home(a: Path | None, b: Path) -> bool:
    """Compare homes the way the filesystem would (case-insensitively on Windows)."""
    if a is None:
        return False
    left, right = os.path.normpath(str(a)), os.path.normpath(str(b))
    if sys.platform == "win32":
        return left.lower() == right.lower()
    return left == right


def ensure_no_conflict(status: ManagerStatus, home: Path) -> None:
    """Refuse to touch a registration that supervises a different home."""
    if status.installed and status.registered_home is None:
        raise ServiceManagerError(
            "The installed Conductor service's home could not be determined.",
            suggestion=(
                "Inspect the installed service definition before changing it, or pass "
                "--force to explicitly replace or manage this registration."
            ),
        )
    if status.installed and not same_home(status.registered_home, home):
        raise ServiceManagerError(
            f"The installed Conductor service supervises {status.registered_home}, not {home}.",
            suggestion=(
                "Uninstall it with CONDUCTOR_HOME set to that directory, or pass --force "
                "to replace it."
            ),
        )


def get_manager(platform: str | None = None, runner: Runner | None = None) -> ServiceManager:
    """Return the service manager for ``platform`` (default: this one).

    Raises:
        ServiceManagerError: On an unsupported platform.
    """
    plat = platform or sys.platform
    run = runner or run_command
    if plat == "darwin":
        from conductor.service.platforms.launchd import LaunchdManager

        return LaunchdManager(runner=run)
    if plat.startswith("linux"):
        from conductor.service.platforms.systemd import SystemdManager

        return SystemdManager(runner=run)
    if plat == "win32":
        from conductor.service.platforms.windows import TaskSchedulerManager

        return TaskSchedulerManager(runner=run)
    raise ServiceManagerError(
        f"conductor service does not support {plat}.",
        suggestion="Run `conductor service run` under your own process supervisor instead.",
    )
