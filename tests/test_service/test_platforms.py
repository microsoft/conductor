"""Service-manager registrations, with every OS command mocked."""

from __future__ import annotations

import plistlib
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from pathlib import Path

import pytest

from conductor.service import platforms
from conductor.service.platforms import (
    CommandResult,
    InstallSpec,
    ManagerStatus,
    ServiceManagerError,
    daemon_interpreter,
    ensure_no_conflict,
    get_manager,
)
from conductor.service.platforms.launchd import LaunchdManager, render_plist
from conductor.service.platforms.systemd import SystemdManager, parse_exec_start, render_unit
from conductor.service.platforms.windows import (
    TaskSchedulerManager,
    parse_task_xml,
    render_task_xml,
    split_windows_cmdline,
)


class FakeRunner:
    """Records commands and answers from a table of ``(prefix, result)``."""

    def __init__(self, answers: dict[tuple[str, ...], tuple[int, str]] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.answers = answers or {}

    def __call__(self, args: Sequence[str]) -> CommandResult:
        self.calls.append(list(args))
        for prefix, (code, out) in self.answers.items():
            if tuple(args[: len(prefix)]) == prefix:
                return CommandResult(tuple(args), code, out, "")
        return CommandResult(tuple(args), 0, "", "")


def _spec(tmp_path: Path, home: str = "my home %1 $X") -> InstallSpec:
    return InstallSpec(
        interpreter=str(tmp_path / "venv" / "bin" / "python"),
        home=tmp_path / home,
        path_env="/usr/local/bin:/usr/bin",
        log_dir=tmp_path / "logs",
    )


class TestInstallSpec:
    def test_daemon_command_carries_the_absolute_home(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        assert spec.argv() == [
            spec.interpreter,
            "-P",
            "-m",
            "conductor.service.daemon",
            "--home",
            str(spec.home),
        ]

    def test_build_spec_captures_only_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(platforms.sys, "platform", "linux")
        monkeypatch.setenv("PATH", "/a:/b")
        monkeypatch.setenv("GITHUB_TOKEN", "secret")
        spec = platforms.build_install_spec(tmp_path / "home", tmp_path / "logs")
        assert spec.path_env == "/a:/b"
        assert "secret" not in repr(spec)

    def test_windows_captures_no_path_and_uses_pythonw(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        exe = tmp_path / "python.exe"
        exe.write_text("")
        (tmp_path / "pythonw.exe").write_text("")
        assert daemon_interpreter(str(exe), "win32") == str(tmp_path / "pythonw.exe")
        assert daemon_interpreter(str(exe), "linux") == str(exe)
        monkeypatch.setattr(platforms.sys, "platform", "win32")
        monkeypatch.setattr(platforms.sys, "executable", str(exe))
        spec = platforms.build_install_spec(tmp_path / "home", tmp_path / "logs")
        assert spec.path_env is None
        assert spec.interpreter.endswith("pythonw.exe")

    def test_unsupported_platform(self) -> None:
        with pytest.raises(ServiceManagerError, match="does not support"):
            get_manager("sunos5", runner=FakeRunner())

    def test_conflicting_home_is_refused(self, tmp_path: Path) -> None:
        status = ManagerStatus("m", True, True, True, None, tmp_path / "other")
        with pytest.raises(ServiceManagerError, match="supervises"):
            ensure_no_conflict(status, tmp_path / "mine")
        ensure_no_conflict(status, tmp_path / "other")
        ensure_no_conflict(ManagerStatus("m", False, None, None, None, None), tmp_path / "mine")


class TestLaunchd:
    def _manager(self, tmp_path: Path, runner: FakeRunner) -> LaunchdManager:
        return LaunchdManager(runner=runner, uid=501, agents_dir=tmp_path / "LaunchAgents")

    def test_plist_contents(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path)
        data = plistlib.loads(render_plist(spec))
        assert data["ProgramArguments"] == spec.argv()
        assert data["RunAtLoad"] is True and data["KeepAlive"] is True
        assert data["AbandonProcessGroup"] is True
        assert data["EnvironmentVariables"] == {"PATH": "/usr/local/bin:/usr/bin"}
        assert data["ThrottleInterval"] > 0

    def test_install_writes_then_enables_and_bootstraps(self, tmp_path: Path) -> None:
        runner = FakeRunner({("launchctl", "print"): (113, "")})
        manager = self._manager(tmp_path, runner)
        manager.install(_spec(tmp_path))
        assert manager.plist_path.exists()
        assert runner.calls[1:] == [
            ["launchctl", "enable", "gui/501/com.github.microsoft.conductor.service"],
            ["launchctl", "bootstrap", "gui/501", str(manager.plist_path)],
        ]

    def test_reinstall_unloads_the_previous_definition_first(self, tmp_path: Path) -> None:
        runner = FakeRunner({("launchctl", "print"): (0, "state = running\n")})
        manager = self._manager(tmp_path, runner)
        manager.install(_spec(tmp_path))
        assert runner.calls[1][:2] == ["launchctl", "bootout"]

    def test_stop_persists_disable_before_unloading(self, tmp_path: Path) -> None:
        runner = FakeRunner({("launchctl", "print"): (0, "\tstate = running\n")})
        self._manager(tmp_path, runner).stop()
        assert [c[1] for c in runner.calls] == ["disable", "print", "bootout"]

    def test_start_requires_installation(self, tmp_path: Path) -> None:
        with pytest.raises(ServiceManagerError, match="not installed"):
            self._manager(tmp_path, FakeRunner()).start()

    def test_start_enables_loads_and_kickstarts(self, tmp_path: Path) -> None:
        runner = FakeRunner({("launchctl", "print"): (113, "")})
        manager = self._manager(tmp_path, runner)
        manager.plist_path.parent.mkdir(parents=True)
        manager.plist_path.write_bytes(render_plist(_spec(tmp_path)))
        manager.start()
        assert [c[1] for c in runner.calls] == ["enable", "print", "bootstrap", "kickstart"]

    def test_status_reads_home_enablement_and_state(self, tmp_path: Path) -> None:
        runner = FakeRunner(
            {
                ("launchctl", "print-disabled"): (
                    0,
                    "disabled services = {\n"
                    '\t"com.github.microsoft.conductor.service" => disabled\n}\n',
                ),
                ("launchctl", "print"): (0, "\tstate = running\n"),
            }
        )
        manager = self._manager(tmp_path, runner)
        spec = _spec(tmp_path)
        manager.plist_path.parent.mkdir(parents=True)
        manager.plist_path.write_bytes(render_plist(spec))
        status = manager.status()
        assert status.installed and status.running is True
        assert status.enabled is False
        assert status.registered_home == spec.home

    def test_uninstall_removes_the_definition(self, tmp_path: Path) -> None:
        runner = FakeRunner({("launchctl", "print"): (113, "")})
        manager = self._manager(tmp_path, runner)
        manager.install(_spec(tmp_path))
        runner.calls.clear()
        manager.uninstall()
        assert not manager.plist_path.exists()
        assert runner.calls[0][1] == "disable"

    def test_failed_command_is_reported(self, tmp_path: Path) -> None:
        runner = FakeRunner(
            {("launchctl", "print"): (113, ""), ("launchctl", "bootstrap"): (5, "I/O error")}
        )
        with pytest.raises(ServiceManagerError, match="I/O error"):
            self._manager(tmp_path, runner).install(_spec(tmp_path))


class TestSystemd:
    def _manager(self, tmp_path: Path, runner: FakeRunner) -> SystemdManager:
        return SystemdManager(runner=runner, unit_dir=tmp_path / "units")

    def test_unit_settings(self, tmp_path: Path) -> None:
        unit = render_unit(_spec(tmp_path))
        assert "KillMode=process" in unit
        assert "Restart=always" in unit
        assert "StartLimitIntervalSec=0" in unit
        assert "WantedBy=default.target" in unit
        assert 'Environment="PATH=/usr/local/bin:/usr/bin"' in unit
        assert "Environment=" not in unit.replace('Environment="PATH=', "")

    def test_exec_start_escaping_round_trips(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path, home='odd "home" %h $HOME \\ x')
        assert parse_exec_start(render_unit(spec)) == spec.argv()
        assert "%%h" in render_unit(spec) and "$$HOME" in render_unit(spec)

    def test_newline_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ServiceManagerError):
            render_unit(_spec(tmp_path, home="a\nb"))

    def test_install_order(self, tmp_path: Path) -> None:
        runner = FakeRunner()
        manager = self._manager(tmp_path, runner)
        manager.install(_spec(tmp_path))
        assert manager.unit_path.exists()
        assert [c[2:] for c in runner.calls] == [
            ["show-environment"],
            ["daemon-reload"],
            ["enable", "conductor-service.service"],
            ["restart", "conductor-service.service"],
        ]

    def test_missing_user_manager_is_explained(self, tmp_path: Path) -> None:
        runner = FakeRunner(
            {("systemctl", "--user", "show-environment"): (1, "Failed to connect to bus")}
        )
        with pytest.raises(ServiceManagerError) as excinfo:
            self._manager(tmp_path, runner).install(_spec(tmp_path))
        assert "user manager" in str(excinfo.value)
        assert "enable-linger" in (excinfo.value.suggestion or "")
        assert not (tmp_path / "units").exists()

    def test_stop_and_start_persist(self, tmp_path: Path) -> None:
        runner = FakeRunner()
        manager = self._manager(tmp_path, runner)
        manager.unit_dir.mkdir(parents=True)
        manager.unit_path.write_text(render_unit(_spec(tmp_path)))
        manager.stop()
        manager.start()
        assert [c[2:] for c in runner.calls if c[2] != "show-environment"] == [
            ["disable", "--now", "conductor-service.service"],
            ["enable", "--now", "conductor-service.service"],
        ]

    def test_status(self, tmp_path: Path) -> None:
        runner = FakeRunner(
            {
                ("systemctl", "--user", "is-enabled"): (1, "disabled\n"),
                ("systemctl", "--user", "is-active"): (3, "inactive\n"),
            }
        )
        manager = self._manager(tmp_path, runner)
        spec = _spec(tmp_path)
        manager.unit_dir.mkdir(parents=True)
        manager.unit_path.write_text(render_unit(spec))
        status = manager.status()
        assert (status.installed, status.enabled, status.running) == (True, False, False)
        assert status.registered_home == spec.home

    def test_uninstall(self, tmp_path: Path) -> None:
        runner = FakeRunner()
        manager = self._manager(tmp_path, runner)
        manager.unit_dir.mkdir(parents=True)
        manager.unit_path.write_text(render_unit(_spec(tmp_path)))
        manager.uninstall()
        assert not manager.unit_path.exists()
        assert runner.calls[-1][2:] == ["daemon-reload"]


class TestTaskScheduler:
    def _xml(self, tmp_path: Path) -> ET.Element:
        spec = _spec(tmp_path, home="C:\\Users\\me\\.conductor dir")
        text = render_task_xml(spec, "DOMAIN\\me")
        assert text.startswith('<?xml version="1.0" encoding="UTF-16"?>')
        return ET.fromstring(text.split("?>", 1)[1])

    def test_task_settings(self, tmp_path: Path) -> None:
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        root = self._xml(tmp_path)

        def text(path: str) -> str | None:
            el = root.find(path, ns)
            return None if el is None else el.text

        assert text("t:Triggers/t:LogonTrigger/t:UserId") == "DOMAIN\\me"
        assert text("t:Principals/t:Principal/t:LogonType") == "InteractiveToken"
        assert text("t:Principals/t:Principal/t:RunLevel") == "LeastPrivilege"
        assert text("t:Settings/t:MultipleInstancesPolicy") == "IgnoreNew"
        assert text("t:Settings/t:ExecutionTimeLimit") == "PT0S"
        assert text("t:Settings/t:DisallowStartIfOnBatteries") == "false"
        assert text("t:Settings/t:StopIfGoingOnBatteries") == "false"
        assert text("t:Settings/t:RestartOnFailure/t:Count") == "999"
        assert root.find("t:Principals/t:Principal/t:Password", ns) is None
        assert "PATH" not in ET.tostring(root, encoding="unicode")

    def test_definition_round_trips_home(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path, home="C:\\Users\\me\\.conductor dir")
        enabled, home = parse_task_xml(render_task_xml(spec, "me"))
        assert enabled is True
        assert home == spec.home

    def test_cmdline_split_matches_list2cmdline(self) -> None:
        args = ["-P", "--home", "C:\\a b\\", 'q"uote', "", "x\\\\y"]
        assert split_windows_cmdline(subprocess.list2cmdline(args)) == args

    def test_lifecycle_commands(self, tmp_path: Path) -> None:
        runner = FakeRunner({("schtasks", "/Query"): (0, render_task_xml(_spec(tmp_path), "me"))})
        manager = TaskSchedulerManager(runner=runner, user="me")
        manager.install(_spec(tmp_path))
        manager.stop()
        manager.start()
        manager.uninstall()
        verbs = [(c[1], c[-1]) for c in runner.calls if c[1] != "/Query"]
        assert verbs == [
            ("/Create", "/F"),
            ("/Run", "Conductor Service"),
            ("/Change", "/DISABLE"),
            ("/End", "Conductor Service"),
            ("/Change", "/ENABLE"),
            ("/Run", "Conductor Service"),
            ("/End", "Conductor Service"),
            ("/Delete", "/F"),
        ]

    def test_status_when_missing(self) -> None:
        runner = FakeRunner({("schtasks", "/Query"): (1, "")})
        status = TaskSchedulerManager(runner=runner, user="me").status()
        assert status.installed is False


def test_manager_commands_never_reach_the_os_by_default() -> None:
    """The package conftest replaces the real runner for every service test."""
    with pytest.raises(AssertionError, match="real service-manager command"):
        platforms.run_command(["systemctl", "--user", "status"])
