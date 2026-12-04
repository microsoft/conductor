"""Linux: a systemd *user* unit (``systemctl --user``).

``KillMode=process`` means stopping the unit signals only the supervisor, not
the workflows it launched. ``Restart=always`` with a delay and no start-rate
limit keeps a persistent supervisor coming back (an invalid configuration
makes it exit until fixed). ``systemctl --user disable --now`` persists the
stop across logins.

A user manager stops at logout unless lingering is enabled for the user
(``loginctl enable-linger``); this module never enables it, and reports a
missing user manager instead of falling back to a system unit.
"""

from __future__ import annotations

import contextlib
import os
import shlex
from pathlib import Path

from conductor.service.platforms import (
    RESTART_DELAY_SECONDS,
    SYSTEMD_UNIT,
    CommandResult,
    InstallSpec,
    ManagerStatus,
    Runner,
    ServiceManagerError,
    check,
    home_from_args,
)


def _escape_value(value: str) -> str:
    if "\n" in value or "\r" in value or "\0" in value:
        raise ServiceManagerError(f"Cannot write {value!r} into a systemd unit")
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")


def _escape_path(value: str) -> str:
    """Escape a path setting, which takes the rest of the line verbatim (no quotes)."""
    if "\n" in value or "\r" in value or "\0" in value:
        raise ServiceManagerError(f"Cannot write {value!r} into a systemd unit")
    return value.replace("%", "%%")


def quote_exec_arg(arg: str) -> str:
    """Quote one ``ExecStart=`` argument (no specifier or variable expansion)."""
    return '"' + _escape_value(arg).replace("$", "$$") + '"'


def render_unit(spec: InstallSpec) -> str:
    """Render the user unit for ``spec``."""
    exec_start = " ".join(quote_exec_arg(arg) for arg in spec.argv())
    lines = [
        "[Unit]",
        "Description=Conductor monitor supervisor",
        "StartLimitIntervalSec=0",
        "",
        "[Service]",
        "Type=simple",
        f"ExecStart={exec_start}",
        f"WorkingDirectory={_escape_path(str(spec.home))}",
    ]
    if spec.path_env:
        lines.append(f'Environment="PATH={_escape_value(spec.path_env)}"')
    lines += [
        "Restart=always",
        f"RestartSec={RESTART_DELAY_SECONDS}",
        "KillMode=process",
        "TimeoutStopSec=30",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def parse_exec_start(unit_text: str) -> list[str] | None:
    """Recover the argv of a unit written by :func:`render_unit`."""
    for line in unit_text.splitlines():
        if line.startswith("ExecStart="):
            raw = line[len("ExecStart=") :]
            try:
                parts = shlex.split(raw, posix=True)
            except ValueError:
                return None
            return [p.replace("%%", "%").replace("$$", "$") for p in parts]
    return None


def _user_unit_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else Path.home() / ".config"
    return root / "systemd" / "user"


class SystemdManager:
    """Registers the supervisor as a systemd user unit."""

    name = "systemd --user"

    def __init__(
        self, *, runner: Runner, unit_dir: Path | None = None, unit: str = SYSTEMD_UNIT
    ) -> None:
        self.runner = runner
        self.unit_dir = unit_dir or _user_unit_dir()
        self.unit = unit

    @property
    def unit_path(self) -> Path:
        """Where the unit file lives."""
        return self.unit_dir / self.unit

    def _ctl(self, *args: str) -> CommandResult:
        return self.runner(["systemctl", "--user", *args])

    def _require_user_manager(self) -> None:
        result = self._ctl("show-environment")
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            raise ServiceManagerError(
                "The systemd user manager is not available" + (f": {detail}" if detail else "."),
                suggestion=(
                    "Run from a login session with a user manager (`systemctl --user`). "
                    "To keep monitors running after logout, enable lingering yourself with "
                    "`loginctl enable-linger`; see docs/service.md."
                ),
            )

    def _registered_home(self) -> Path | None:
        try:
            text = self.unit_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ServiceManagerError(f"Could not read {self.unit_path}: {exc}") from exc
        args = parse_exec_start(text)
        return home_from_args(args) if args else None

    def status(self) -> ManagerStatus:
        """Report the unit's registration and state."""
        installed = self.unit_path.exists()
        enabled: bool | None = None
        running: bool | None = None
        detail = ""
        if installed:
            is_enabled = self._ctl("is-enabled", self.unit)
            is_active = self._ctl("is-active", self.unit)
            state = is_enabled.stdout.strip()
            active = is_active.stdout.strip()
            if state:
                enabled = state in ("enabled", "enabled-runtime", "linked", "linked-runtime")
            if active:
                running = active in ("active", "activating", "reloading")
            detail = f"{state or 'unknown'}, {active or 'unknown'}"
        return ManagerStatus(
            manager=self.name,
            installed=installed,
            enabled=enabled,
            running=running,
            definition=self.unit_path if installed else None,
            registered_home=self._registered_home() if installed else None,
            detail=detail,
        )

    def install(self, spec: InstallSpec) -> None:
        """Write the unit, reload the user manager, then enable and start it."""
        self._require_user_manager()
        self.unit_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.unit_path.with_suffix(".service.tmp")
        tmp.write_text(render_unit(spec), encoding="utf-8")
        os.replace(tmp, self.unit_path)
        check(self._ctl("daemon-reload"), "reload the systemd user manager")
        check(self._ctl("enable", self.unit), "enable the service")
        check(self._ctl("restart", self.unit), "start the service")

    def start(self) -> None:
        """Persistently enable and start the unit."""
        if not self.unit_path.exists():
            raise ServiceManagerError(
                "The Conductor service is not installed.",
                suggestion="Run `conductor service install`.",
            )
        self._require_user_manager()
        check(self._ctl("enable", "--now", self.unit), "start the service")

    def stop(self) -> None:
        """Persistently disable and stop the unit; launched runs keep going."""
        self._require_user_manager()
        check(self._ctl("disable", "--now", self.unit), "stop the service")

    def uninstall(self) -> None:
        """Disable, stop and remove the unit."""
        self._require_user_manager()
        if self.unit_path.exists():
            check(self._ctl("disable", "--now", self.unit), "stop the service")
        with contextlib.suppress(FileNotFoundError):
            self.unit_path.unlink()
        check(self._ctl("daemon-reload"), "reload the systemd user manager")
