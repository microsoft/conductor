"""macOS: a per-user LaunchAgent in the ``gui/<uid>`` domain.

``KeepAlive`` restarts the supervisor whenever it exits, ``RunAtLoad`` starts
it at login, and ``AbandonProcessGroup`` stops launchd from killing the
workflows it launched when the supervisor stops. ``launchctl disable`` is
persistent across logins and reboots, which is what ``stop`` relies on.
"""

from __future__ import annotations

import contextlib
import logging
import os
import plistlib
import re
from pathlib import Path
from typing import Any
from xml.parsers.expat import ExpatError

from conductor.service.platforms import (
    RESTART_DELAY_SECONDS,
    SERVICE_LABEL,
    InstallSpec,
    ManagerStatus,
    Runner,
    ServiceManagerError,
    check,
    definition_exists,
    definition_io,
    home_from_args,
)

_DISABLED_LINE = re.compile(r'^\s*"(?P<label>[^"]+)"\s*=>\s*(?P<value>\S+)\s*$')
logger = logging.getLogger(__name__)


def render_plist(spec: InstallSpec, label: str = SERVICE_LABEL) -> bytes:
    """Serialize the LaunchAgent property list for ``spec``."""
    payload: dict[str, Any] = {
        "Label": label,
        "ProgramArguments": spec.argv(),
        "RunAtLoad": True,
        "KeepAlive": True,
        "AbandonProcessGroup": True,
        "ThrottleInterval": RESTART_DELAY_SECONDS,
        "WorkingDirectory": str(spec.home),
        "StandardOutPath": str(spec.log_dir / "launchd.stdout.log"),
        "StandardErrorPath": str(spec.log_dir / "launchd.stderr.log"),
    }
    if spec.path_env:
        payload["EnvironmentVariables"] = {"PATH": spec.path_env}
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


class LaunchdManager:
    """Registers the supervisor as a LaunchAgent."""

    name = "launchd"

    def __init__(
        self,
        *,
        runner: Runner,
        uid: int | None = None,
        agents_dir: Path | None = None,
        label: str = SERVICE_LABEL,
    ) -> None:
        self.runner = runner
        getuid = getattr(os, "getuid", None)
        self.uid = uid if uid is not None else (getuid() if getuid else 0)
        self.agents_dir = agents_dir or Path.home() / "Library" / "LaunchAgents"
        self.label = label

    @property
    def plist_path(self) -> Path:
        """Where the LaunchAgent definition lives."""
        return self.agents_dir / f"{self.label}.plist"

    @property
    def domain(self) -> str:
        """The per-user launchd domain."""
        return f"gui/{self.uid}"

    @property
    def target(self) -> str:
        """The service target within the domain."""
        return f"{self.domain}/{self.label}"

    def _launchctl(self, *args: str) -> Any:
        return self.runner(["launchctl", *args])

    def _registered_home(self) -> Path | None:
        try:
            with self.plist_path.open("rb") as handle:
                data = plistlib.load(handle)
        except FileNotFoundError:
            return None
        except (
            OSError,
            plistlib.InvalidFileException,
            ValueError,
            UnicodeError,
            ExpatError,
        ) as exc:
            raise ServiceManagerError(f"Could not read {self.plist_path}: {exc}") from exc
        args = data.get("ProgramArguments") if isinstance(data, dict) else None
        return home_from_args(args) if isinstance(args, list) else None

    def _loaded(self) -> tuple[bool, bool | None]:
        result = self._launchctl("print", self.target)
        if result.returncode != 0:
            if result.returncode == 113:
                return False, False
            check(result, "inspect the loaded service")
        running = re.search(r"^\s*state = running\s*$", result.stdout, re.MULTILINE) is not None
        return True, running

    def _enabled(self) -> bool | None:
        result = self._launchctl("print-disabled", self.domain)
        check(result, "inspect service enablement")
        for line in result.stdout.splitlines():
            match = _DISABLED_LINE.match(line)
            if match and match.group("label") == self.label:
                value = match.group("value")
                if value not in ("enabled", "disabled", "true", "false"):
                    raise ServiceManagerError(f"Unknown launchd enablement state: {value!r}")
                return value in ("enabled", "false")
        return True

    def status(self) -> ManagerStatus:
        """Report the LaunchAgent's registration and state."""
        installed = definition_exists(self.plist_path)
        loaded, running = self._loaded()
        return ManagerStatus(
            manager=self.name,
            installed=installed or loaded,
            enabled=self._enabled() if installed or loaded else None,
            running=running,
            definition=self.plist_path if installed else None,
            registered_home=self._registered_home() if installed else None,
            detail="loaded" if loaded else "not loaded",
        )

    def install(self, spec: InstallSpec, *, start: bool = True) -> None:
        """Write the plist, then enable and bootstrap it (``RunAtLoad`` starts it).

        With ``start=False`` the job is persistently disabled and unloaded
        instead, and the new plist is written without loading it.
        """
        loaded, _ = self._loaded()
        tmp = self.plist_path.with_suffix(".plist.tmp")
        try:
            with definition_io("stage the replacement for", self.plist_path):
                payload = render_plist(spec, self.label)
                self.agents_dir.mkdir(parents=True, exist_ok=True)
                spec.log_dir.mkdir(parents=True, exist_ok=True)
                tmp.write_bytes(payload)
                os.chmod(tmp, 0o644)
            if not start:
                check(self._launchctl("disable", self.target), "disable the service")
            if loaded:
                check(self._launchctl("bootout", self.target), "unload the previous service")
            with definition_io(
                "replace the definition (previous service may be unloaded) at",
                self.plist_path,
                suggestion="Restore access and rerun `conductor service install`.",
            ):
                os.replace(tmp, self.plist_path)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not remove staged service definition %s: %s", tmp, exc)
        if not start:
            return
        check(self._launchctl("enable", self.target), "enable the service")
        check(
            self._launchctl("bootstrap", self.domain, str(self.plist_path)),
            "load the service",
        )

    def start(self) -> None:
        """Clear the persistent disable, load if needed, and start."""
        if not definition_exists(self.plist_path):
            raise ServiceManagerError(
                "The Conductor service is not installed.",
                suggestion="Run `conductor service install`.",
            )
        check(self._launchctl("enable", self.target), "enable the service")
        loaded, _ = self._loaded()
        if not loaded:
            check(
                self._launchctl("bootstrap", self.domain, str(self.plist_path)),
                "load the service",
            )
        check(self._launchctl("kickstart", self.target), "start the service")

    def stop(self) -> None:
        """Persistently disable, then unload; launched runs keep going."""
        check(self._launchctl("disable", self.target), "disable the service")
        loaded, _ = self._loaded()
        if loaded:
            check(self._launchctl("bootout", self.target), "stop the service")

    def uninstall(self) -> None:
        """Disable and unload, remove the plist, then clear the disable override."""
        self.stop()
        with (
            definition_io(
                "remove the definition (service is disabled and unloaded) at",
                self.plist_path,
                suggestion="Restore access and rerun `conductor service uninstall`.",
            ),
            contextlib.suppress(FileNotFoundError),
        ):
            self.plist_path.unlink()
        check(
            self._launchctl("enable", self.target),
            "clear the disable override (service definition has already been removed)",
        )
