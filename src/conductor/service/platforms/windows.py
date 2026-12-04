"""Windows: a current-user Task Scheduler task started at interactive logon.

The task runs the same environment's ``pythonw.exe`` (no console window),
with least privilege and the interactive token, so no password is stored and
no ``PATH`` is captured: the task inherits the user's logon environment.
``RestartOnFailure`` brings back a supervisor that exits with an error,
``IgnoreNew`` prevents a second instance, the execution time limit is
disabled, and battery settings never stop it. ``schtasks /Change /DISABLE``
persists ``stop`` across logons.
"""

from __future__ import annotations

import contextlib
import getpass
import os
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from conductor.service.platforms import (
    WINDOWS_TASK_NAME,
    CommandResult,
    InstallSpec,
    ManagerStatus,
    Runner,
    ServiceManagerError,
    check,
    home_from_args,
)

TASK_NAMESPACE = "http://schemas.microsoft.com/windows/2004/02/mit/task"
_NS = {"t": TASK_NAMESPACE}


def current_user() -> str:
    """``DOMAIN\\user`` for the logon trigger and principal."""
    user = os.environ.get("USERNAME") or getpass.getuser()
    domain = os.environ.get("USERDOMAIN")
    return f"{domain}\\{user}" if domain else user


def _sub(parent: ET.Element, tag: str, text: str | None = None) -> ET.Element:
    child = ET.SubElement(parent, f"{{{TASK_NAMESPACE}}}{tag}")
    if text is not None:
        child.text = text
    return child


def render_task_xml(spec: InstallSpec, user: str) -> str:
    """Render the Task Scheduler definition for ``spec``."""
    ET.register_namespace("", TASK_NAMESPACE)
    task = ET.Element(f"{{{TASK_NAMESPACE}}}Task", {"version": "1.2"})
    info = _sub(task, "RegistrationInfo")
    _sub(info, "Description", "Conductor monitor supervisor (conductor service)")

    triggers = _sub(task, "Triggers")
    logon = _sub(triggers, "LogonTrigger")
    _sub(logon, "Enabled", "true")
    _sub(logon, "UserId", user)

    principals = _sub(task, "Principals")
    principal = _sub(principals, "Principal")
    principal.set("id", "Author")
    _sub(principal, "UserId", user)
    _sub(principal, "LogonType", "InteractiveToken")
    _sub(principal, "RunLevel", "LeastPrivilege")

    settings = _sub(task, "Settings")
    _sub(settings, "MultipleInstancesPolicy", "IgnoreNew")
    _sub(settings, "DisallowStartIfOnBatteries", "false")
    _sub(settings, "StopIfGoingOnBatteries", "false")
    _sub(settings, "AllowHardTerminate", "true")
    _sub(settings, "StartWhenAvailable", "true")
    _sub(settings, "RunOnlyIfNetworkAvailable", "false")
    idle = _sub(settings, "IdleSettings")
    _sub(idle, "StopOnIdleEnd", "false")
    _sub(idle, "RestartOnIdle", "false")
    _sub(settings, "AllowStartOnDemand", "true")
    _sub(settings, "Enabled", "true")
    _sub(settings, "Hidden", "false")
    _sub(settings, "RunOnlyIfIdle", "false")
    _sub(settings, "WakeToRun", "false")
    _sub(settings, "ExecutionTimeLimit", "PT0S")
    _sub(settings, "Priority", "7")
    restart = _sub(settings, "RestartOnFailure")
    _sub(restart, "Interval", "PT1M")
    _sub(restart, "Count", "999")

    actions = _sub(task, "Actions")
    actions.set("Context", "Author")
    exec_ = _sub(actions, "Exec")
    _sub(exec_, "Command", spec.interpreter)
    _sub(exec_, "Arguments", subprocess.list2cmdline(spec.daemon_args()))
    _sub(exec_, "WorkingDirectory", str(spec.home))

    body = ET.tostring(task, encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-16"?>\n' + body


def split_windows_cmdline(arguments: str) -> list[str]:
    """Split a command line with the ``CommandLineToArgvW`` rules ``list2cmdline`` targets."""
    args: list[str] = []
    current: list[str] = []
    in_quotes = False
    has_arg = False
    i = 0
    while i < len(arguments):
        ch = arguments[i]
        if ch == "\\":
            j = i
            while j < len(arguments) and arguments[j] == "\\":
                j += 1
            count = j - i
            if j < len(arguments) and arguments[j] == '"':
                current.append("\\" * (count // 2))
                if count % 2:
                    current.append('"')
                    j += 1
                i = j
            else:
                current.append("\\" * count)
                i = j
            has_arg = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            has_arg = True
        elif ch in " \t" and not in_quotes:
            if has_arg:
                args.append("".join(current))
                current = []
                has_arg = False
        else:
            current.append(ch)
            has_arg = True
        i += 1
    if has_arg:
        args.append("".join(current))
    return args


def parse_task_xml(text: str) -> tuple[bool | None, Path | None]:
    """Return ``(enabled, registered_home)`` from a task definition."""
    try:
        root = ET.fromstring(text.lstrip("\ufeff").split("?>", 1)[-1])
    except ET.ParseError:
        return None, None
    enabled_el = root.find("t:Settings/t:Enabled", _NS)
    enabled = None if enabled_el is None else (enabled_el.text or "").strip().lower() == "true"
    args_el = root.find("t:Actions/t:Exec/t:Arguments", _NS)
    home = (
        home_from_args(split_windows_cmdline(args_el.text or "")) if args_el is not None else None
    )
    return enabled, home


class TaskSchedulerManager:
    """Registers the supervisor as a current-user scheduled task."""

    name = "Task Scheduler"

    def __init__(
        self,
        *,
        runner: Runner,
        task_name: str = WINDOWS_TASK_NAME,
        user: str | None = None,
    ) -> None:
        self.runner = runner
        self.task_name = task_name
        self.user = user or current_user()

    def _schtasks(self, *args: str) -> CommandResult:
        return self.runner(["schtasks", *args])

    def _query_xml(self) -> str | None:
        result = self._schtasks("/Query", "/TN", self.task_name, "/XML", "ONE")
        if result.returncode != 0:
            return None
        return result.stdout

    def status(self) -> ManagerStatus:
        """Report the task's registration and enablement (running state is unknown)."""
        xml_text = self._query_xml()
        if xml_text is None:
            return ManagerStatus(
                manager=self.name,
                installed=False,
                enabled=None,
                running=False,
                definition=None,
                registered_home=None,
            )
        enabled, home = parse_task_xml(xml_text)
        return ManagerStatus(
            manager=self.name,
            installed=True,
            enabled=enabled,
            running=None,
            definition=None,
            registered_home=home,
            detail=f"task {self.task_name!r}",
        )

    def install(self, spec: InstallSpec) -> None:
        """Register (or replace) the task, then start it."""
        spec.log_dir.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix="conductor-service-", suffix=".xml")
        try:
            with os.fdopen(fd, "w", encoding="utf-16") as handle:
                handle.write(render_task_xml(spec, self.user))
            check(
                self._schtasks("/Create", "/TN", self.task_name, "/XML", name, "/F"),
                "register the scheduled task",
            )
        finally:
            with contextlib.suppress(OSError):
                os.unlink(name)
        check(self._schtasks("/Run", "/TN", self.task_name), "start the scheduled task")

    def start(self) -> None:
        """Persistently enable and run the task."""
        if self._query_xml() is None:
            raise ServiceManagerError(
                "The Conductor service is not installed.",
                suggestion="Run `conductor service install`.",
            )
        check(self._schtasks("/Change", "/TN", self.task_name, "/ENABLE"), "enable the task")
        check(self._schtasks("/Run", "/TN", self.task_name), "start the scheduled task")

    def stop(self) -> None:
        """Persistently disable the task and end the running supervisor."""
        check(self._schtasks("/Change", "/TN", self.task_name, "/DISABLE"), "disable the task")
        # Not running is fine; the task is disabled either way.
        self._schtasks("/End", "/TN", self.task_name)

    def uninstall(self) -> None:
        """End and delete the task."""
        self._schtasks("/End", "/TN", self.task_name)
        check(self._schtasks("/Delete", "/TN", self.task_name, "/F"), "delete the task")
