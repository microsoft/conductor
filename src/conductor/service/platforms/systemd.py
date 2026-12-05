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
import logging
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
    definition_exists,
    definition_io,
    home_from_args,
)

logger = logging.getLogger(__name__)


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
            except ValueError as exc:
                raise ServiceManagerError(f"Could not parse systemd ExecStart: {exc}") from exc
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
        except (OSError, UnicodeError) as exc:
            raise ServiceManagerError(f"Could not read {self.unit_path}: {exc}") from exc
        try:
            args = parse_exec_start(text)
        except ServiceManagerError as exc:
            raise ServiceManagerError(f"Could not parse {self.unit_path}: {exc}") from exc
        return home_from_args(args) if args else None

    def status(self) -> ManagerStatus:
        """Report the unit's registration and state."""
        installed = definition_exists(self.unit_path)
        enabled: bool | None = None
        running: bool | None = None
        detail = ""
        if installed:
            is_enabled = self._ctl("is-enabled", self.unit)
            is_active = self._ctl("is-active", self.unit)
            state = is_enabled.stdout.strip()
            active = is_active.stdout.strip()
            enabled_states = ("enabled", "enabled-runtime", "linked", "linked-runtime")
            disabled_states = (
                "disabled",
                "static",
                "indirect",
                "masked",
                "masked-runtime",
                "generated",
                "transient",
                "alias",
                "not-found",
            )
            enabled_codes = (1, 4) if state == "not-found" else (0, 1)
            if is_enabled.returncode not in enabled_codes or state not in (
                *enabled_states,
                *disabled_states,
            ):
                check(is_enabled, "inspect service enablement")
                raise ServiceManagerError(f"Unknown systemd enablement state: {state!r}")
            missing = state == "not-found" and active == "unknown" and is_active.returncode == 4
            if not missing and (
                is_active.returncode not in (0, 3)
                or active
                not in (
                    "active",
                    "activating",
                    "reloading",
                    "inactive",
                    "failed",
                    "deactivating",
                )
            ):
                check(is_active, "inspect service activity")
                raise ServiceManagerError(f"Unknown systemd activity state: {active!r}")
            enabled = state in enabled_states
            running = active in ("active", "activating", "reloading", "deactivating")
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

    def install(self, spec: InstallSpec, *, start: bool = True) -> None:
        """Write the unit, reload the user manager, then enable and start it.

        With ``start=False`` the reloaded unit is persistently disabled and
        stopped instead of enabled and restarted.
        """
        self._require_user_manager()
        tmp = self.unit_path.with_suffix(".service.tmp")
        try:
            with definition_io("write", self.unit_path):
                payload = render_unit(spec)
                self.unit_dir.mkdir(parents=True, exist_ok=True)
                tmp.write_text(payload, encoding="utf-8")
                os.replace(tmp, self.unit_path)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not remove staged service definition %s: %s", tmp, exc)
        check(self._ctl("daemon-reload"), "reload the systemd user manager")
        if not start:
            check(self._ctl("disable", "--now", self.unit), "disable the service")
            return
        check(self._ctl("enable", self.unit), "enable the service")
        check(self._ctl("restart", self.unit), "start the service")

    def start(self) -> None:
        """Persistently enable and start the unit."""
        if not definition_exists(self.unit_path):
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
        if definition_exists(self.unit_path):
            check(self._ctl("disable", "--now", self.unit), "stop the service")
        with (
            definition_io(
                "remove the definition (service removal is incomplete) at",
                self.unit_path,
                suggestion="Restore access and rerun `conductor service uninstall`.",
            ),
            contextlib.suppress(FileNotFoundError),
        ):
            self.unit_path.unlink()
        check(
            self._ctl("daemon-reload"),
            "reload the systemd user manager (service definition has already been removed)",
        )
