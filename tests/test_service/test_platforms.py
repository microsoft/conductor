"""Service-manager registrations, with every OS command mocked."""

from __future__ import annotations

import plistlib
import re
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import replace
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
    home_from_args,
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

    def __init__(
        self, answers: dict[tuple[str, ...], tuple[int, str] | tuple[int, str, str]] | None = None
    ) -> None:
        self.calls: list[list[str]] = []
        self.answers = answers or {}

    def __call__(self, args: Sequence[str]) -> CommandResult:
        self.calls.append(list(args))
        for prefix, answer in self.answers.items():
            if tuple(args[: len(prefix)]) == prefix:
                code, out, *err = answer
                return CommandResult(tuple(args), code, out, err[0] if err else "")
        if args[0] == "powershell.exe":
            return CommandResult(tuple(args), 0, "0", "")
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

    def test_unknown_installed_home_requires_force(self, tmp_path: Path) -> None:
        status = ManagerStatus("m", True, None, None, None, None)
        with pytest.raises(ServiceManagerError, match="home could not be determined") as exc:
            ensure_no_conflict(status, tmp_path)
        assert "--force" in (exc.value.suggestion or "")

    @pytest.mark.parametrize(
        "args",
        [
            ["python", "-m", "conductor.service.daemon"],
            ["--home"],
            ["--home="],
            ["--home", ""],
            ["--home", None],
            [None, "--home", "/home/service"],
        ],
    )
    def test_missing_or_malformed_home_is_unknown(self, args: list[str]) -> None:
        assert home_from_args(args) is None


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

    def test_disabled_install_replaces_a_loaded_job_without_starting_it(
        self, tmp_path: Path
    ) -> None:
        runner = FakeRunner({("launchctl", "print"): (0, "state = running\n")})
        manager = self._manager(tmp_path, runner)
        manager.plist_path.parent.mkdir(parents=True)
        manager.plist_path.write_bytes(render_plist(_spec(tmp_path)))
        spec = replace(_spec(tmp_path), interpreter=str(tmp_path / "new" / "bin" / "python"))

        manager.install(spec, start=False)

        target = "gui/501/com.github.microsoft.conductor.service"
        assert runner.calls == [
            ["launchctl", "print", target],
            ["launchctl", "disable", target],
            ["launchctl", "bootout", target],
        ]
        assert plistlib.loads(manager.plist_path.read_bytes())["ProgramArguments"] == spec.argv()

    def test_disabled_install_of_an_unloaded_job_only_persists_the_disable(
        self, tmp_path: Path
    ) -> None:
        runner = FakeRunner({("launchctl", "print"): (113, "")})
        manager = self._manager(tmp_path, runner)

        manager.install(_spec(tmp_path), start=False)

        assert [c[1] for c in runner.calls] == ["print", "disable"]
        assert manager.plist_path.exists()

    def test_disabled_install_staging_failure_changes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runner = FakeRunner({("launchctl", "print"): (0, "state = running\n")})
        manager = self._manager(tmp_path, runner)

        def fail_write(*args: object) -> None:
            raise PermissionError("cannot stage replacement")

        monkeypatch.setattr(Path, "write_bytes", fail_write)
        with pytest.raises(ServiceManagerError, match="cannot stage replacement"):
            manager.install(_spec(tmp_path), start=False)
        assert [c[1] for c in runner.calls] == ["print"]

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

    @pytest.mark.parametrize("operation", ["print", "print-disabled"])
    def test_inspection_failure_is_not_absence(self, tmp_path: Path, operation: str) -> None:
        runner = FakeRunner({("launchctl", operation): (5, "", "permission denied")})
        manager = self._manager(tmp_path, runner)
        manager.plist_path.parent.mkdir(parents=True)
        manager.plist_path.write_bytes(render_plist(_spec(tmp_path)))
        with pytest.raises(ServiceManagerError, match="permission denied"):
            manager.status()

    def test_loaded_service_without_definition_has_unknown_home(self, tmp_path: Path) -> None:
        manager = self._manager(
            tmp_path, FakeRunner({("launchctl", "print"): (0, "state = running")})
        )
        status = manager.status()
        assert status.installed and status.running
        with pytest.raises(ServiceManagerError, match="home could not be determined"):
            ensure_no_conflict(status, tmp_path)

    @pytest.mark.parametrize("args", [["python", "-m", "conductor.service.daemon"], ["--home="]])
    def test_parsed_registration_without_home_is_protected(
        self, tmp_path: Path, args: list[str]
    ) -> None:
        runner = FakeRunner()
        manager = self._manager(tmp_path, runner)
        manager.plist_path.parent.mkdir(parents=True)
        manager.plist_path.write_bytes(plistlib.dumps({"ProgramArguments": args}))
        status = manager.status()
        assert status.installed and status.registered_home is None
        with pytest.raises(ServiceManagerError, match="home could not be determined") as exc:
            ensure_no_conflict(status, tmp_path)
        assert "--force" in (exc.value.suggestion or "")
        assert all(c[1] in ("print", "print-disabled") for c in runner.calls)

    def test_failed_staging_keeps_previous_service_loaded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runner = FakeRunner()
        manager = self._manager(tmp_path, runner)

        def fail_write(*args: object) -> None:
            raise PermissionError("cannot stage replacement")

        monkeypatch.setattr(Path, "write_bytes", fail_write)
        with pytest.raises(ServiceManagerError, match="cannot stage replacement"):
            manager.install(_spec(tmp_path))
        assert not any(c[1] == "bootout" for c in runner.calls)

    def test_uninstall_reports_failed_final_enable_after_removal(self, tmp_path: Path) -> None:
        runner = FakeRunner(
            {("launchctl", "print"): (113, ""), ("launchctl", "enable"): (5, "", "denied")}
        )
        manager = self._manager(tmp_path, runner)
        manager.plist_path.parent.mkdir(parents=True)
        manager.plist_path.write_bytes(render_plist(_spec(tmp_path)))
        with pytest.raises(ServiceManagerError, match="already been removed.*denied"):
            manager.uninstall()
        assert not manager.plist_path.exists()

    def test_replace_failure_after_unload_suggests_reinstall(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runner = FakeRunner()
        manager = self._manager(tmp_path, runner)

        def fail_replace(source: Path, destination: Path) -> None:
            raise PermissionError("replacement denied")

        monkeypatch.setattr("conductor.service.platforms.launchd.os.replace", fail_replace)
        with pytest.raises(ServiceManagerError, match="may be unloaded.*replacement denied") as exc:
            manager.install(_spec(tmp_path))
        assert "Restore access" in (exc.value.suggestion or "")
        assert "conductor service install" in (exc.value.suggestion or "")
        assert any(c[1] == "bootout" for c in runner.calls)
        assert not any(c[1] in ("enable", "bootstrap") for c in runner.calls)

    def test_invalid_plist_has_path_context(self, tmp_path: Path) -> None:
        manager = self._manager(tmp_path, FakeRunner())
        manager.plist_path.parent.mkdir(parents=True)
        manager.plist_path.write_bytes(b"<?xml version='1.0'?><plist><dict>")
        with pytest.raises(ServiceManagerError, match=re.escape(str(manager.plist_path))):
            manager.status()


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

    def test_disabled_install_reloads_without_enabling_or_starting(self, tmp_path: Path) -> None:
        runner = FakeRunner()
        manager = self._manager(tmp_path, runner)
        manager.unit_dir.mkdir(parents=True)
        manager.unit_path.write_text(render_unit(_spec(tmp_path)))
        spec = replace(_spec(tmp_path), interpreter=str(tmp_path / "new" / "bin" / "python"))

        manager.install(spec, start=False)

        assert [c[2:] for c in runner.calls] == [
            ["show-environment"],
            ["daemon-reload"],
            ["disable", "--now", "conductor-service.service"],
        ]
        unit = manager.unit_path.read_text()
        assert parse_exec_start(unit) == spec.argv()
        assert "KillMode=process" in unit

    def test_disabled_install_still_requires_the_user_manager(self, tmp_path: Path) -> None:
        runner = FakeRunner({("systemctl", "--user", "show-environment"): (1, "no bus")})
        with pytest.raises(ServiceManagerError, match="user manager"):
            self._manager(tmp_path, runner).install(_spec(tmp_path), start=False)
        assert not (tmp_path / "units").exists()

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

    @pytest.mark.parametrize("verb", ["is-enabled", "is-active"])
    def test_inspection_errors_keep_stderr(self, tmp_path: Path, verb: str) -> None:
        answers: dict[tuple[str, ...], tuple[int, str] | tuple[int, str, str]] = {
            ("systemctl", "--user", "is-enabled"): (1, "disabled"),
            ("systemctl", "--user", "is-active"): (3, "inactive"),
        }
        answers[("systemctl", "--user", verb)] = (1, "", "Failed to connect to bus")
        manager = self._manager(tmp_path, FakeRunner(answers))
        manager.unit_dir.mkdir()
        manager.unit_path.write_text(render_unit(_spec(tmp_path)))
        with pytest.raises(ServiceManagerError, match="Failed to connect to bus"):
            manager.status()

    @pytest.mark.parametrize("payload", [b"\xff", b'ExecStart="unterminated\n'])
    def test_invalid_unit_has_path_context(self, tmp_path: Path, payload: bytes) -> None:
        manager = self._manager(
            tmp_path,
            FakeRunner(
                {
                    ("systemctl", "--user", "is-enabled"): (1, "disabled"),
                    ("systemctl", "--user", "is-active"): (3, "inactive"),
                }
            ),
        )
        manager.unit_dir.mkdir()
        manager.unit_path.write_bytes(payload)
        with pytest.raises(ServiceManagerError, match=re.escape(str(manager.unit_path))):
            manager.status()

    def test_manager_can_report_a_definition_not_loaded_yet(self, tmp_path: Path) -> None:
        manager = self._manager(
            tmp_path,
            FakeRunner(
                {
                    ("systemctl", "--user", "is-enabled"): (4, "not-found"),
                    ("systemctl", "--user", "is-active"): (4, "unknown"),
                }
            ),
        )
        manager.unit_dir.mkdir()
        manager.unit_path.write_text(render_unit(_spec(tmp_path)))
        status = manager.status()
        assert status.installed and not status.enabled and not status.running
        assert status.detail == "not-found, unknown"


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

    def test_disabled_definition_is_persisted_disabled(self, tmp_path: Path) -> None:
        spec = _spec(tmp_path, home="C:\\Users\\me\\.conductor dir")
        enabled, home = parse_task_xml(render_task_xml(spec, "me", enabled=False))
        assert enabled is False
        assert home == spec.home
        assert parse_task_xml(render_task_xml(spec, "me"))[0] is True

    def test_disabled_install_ends_the_task_and_never_runs_it(self, tmp_path: Path) -> None:
        created: list[str] = []

        class CapturingRunner(FakeRunner):
            def __call__(self, args: Sequence[str]) -> CommandResult:
                if args[:2] == ["schtasks", "/Create"]:
                    created.append(Path(args[5]).read_text(encoding="utf-16"))
                return super().__call__(args)

        runner = CapturingRunner(
            {("schtasks", "/Query"): (0, render_task_xml(_spec(tmp_path), "me"))}
        )
        spec = replace(_spec(tmp_path), interpreter=str(tmp_path / "new" / "pythonw.exe"))

        TaskSchedulerManager(runner=runner, user="me").install(spec, start=False)

        verbs = [(c[1], c[-1]) for c in runner.calls if c[0] == "schtasks" and c[1] != "/Query"]
        assert verbs == [
            ("/Change", "/DISABLE"),
            ("/End", "Conductor Service"),
            ("/Create", "/F"),
        ]
        [xml] = created
        enabled, _ = parse_task_xml(xml)
        assert enabled is False
        assert spec.interpreter in xml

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
        verbs = [(c[1], c[-1]) for c in runner.calls if c[0] == "schtasks" and c[1] != "/Query"]
        assert verbs == [
            ("/Change", "/DISABLE"),
            ("/End", "Conductor Service"),
            ("/Create", "/F"),
            ("/Run", "Conductor Service"),
            ("/Change", "/DISABLE"),
            ("/End", "Conductor Service"),
            ("/Change", "/ENABLE"),
            ("/Run", "Conductor Service"),
            ("/Change", "/DISABLE"),
            ("/End", "Conductor Service"),
            ("/Delete", "/F"),
        ]

    def test_status_when_missing(self) -> None:
        runner = FakeRunner(
            {("schtasks", "/Query"): (1, "", "ERROR: The system cannot find the file specified.")}
        )
        status = TaskSchedulerManager(runner=runner, user="me").status()
        assert status.installed is False

    @pytest.mark.parametrize("detail", ["Access is denied.", "RPC server is unavailable.", ""])
    def test_query_errors_do_not_report_missing(self, detail: str) -> None:
        runner = FakeRunner({("schtasks", "/Query"): (1, "", detail)})
        with pytest.raises(ServiceManagerError, match="inspect scheduled task"):
            TaskSchedulerManager(runner=runner, user="me").status()

    def test_invalid_task_xml_is_contextual(self) -> None:
        runner = FakeRunner({("schtasks", "/Query"): (0, "<invalid")})
        with pytest.raises(ServiceManagerError, match="Conductor Service.*parse"):
            TaskSchedulerManager(runner=runner, user="me").status()

    @pytest.mark.parametrize("operation", ["stop", "uninstall", "install"])
    def test_unresolved_end_prevents_deletion_or_replacement(
        self, tmp_path: Path, operation: str
    ) -> None:
        runner = FakeRunner(
            {
                ("schtasks", "/Query"): (0, render_task_xml(_spec(tmp_path), "me")),
                ("schtasks", "/End"): (1, "", "Access is denied"),
                ("powershell.exe",): (0, "1"),
            }
        )
        manager = TaskSchedulerManager(runner=runner, user="me")
        with pytest.raises(ServiceManagerError, match="Access is denied"):
            if operation == "install":
                manager.install(_spec(tmp_path))
            else:
                getattr(manager, operation)()
        assert not any(c[1] in ("/Delete", "/Create", "/Run") for c in runner.calls)

    @pytest.mark.parametrize("end_code", [0, 1])
    def test_end_requires_confirmed_stopped_state(self, tmp_path: Path, end_code: int) -> None:
        runner = FakeRunner(
            {
                ("schtasks", "/Query"): (0, render_task_xml(_spec(tmp_path), "me")),
                ("schtasks", "/End"): (end_code, "", "not running"),
                ("powershell.exe",): (0, "0"),
            }
        )
        manager = TaskSchedulerManager(runner=runner, user="me")
        manager.uninstall()
        assert any(c[1] == "/Delete" for c in runner.calls)

    @pytest.mark.parametrize("state", ["-1", "", "unexpected"])
    def test_unknown_state_prevents_deletion(self, tmp_path: Path, state: str) -> None:
        runner = FakeRunner(
            {
                ("schtasks", "/Query"): (0, render_task_xml(_spec(tmp_path), "me")),
                ("powershell.exe",): (0, state),
            }
        )
        with pytest.raises(ServiceManagerError, match="Could not establish"):
            TaskSchedulerManager(runner=runner, user="me").uninstall()
        assert not any(c[1] == "/Delete" for c in runner.calls)

    def test_successful_end_with_running_task_times_out(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("conductor.service.platforms.windows.STOP_TIMEOUT_SECONDS", 0)
        runner = FakeRunner(
            {
                ("schtasks", "/Query"): (0, render_task_xml(_spec(tmp_path), "me")),
                ("powershell.exe",): (0, "1"),
            }
        )
        with pytest.raises(ServiceManagerError, match="may still be running"):
            TaskSchedulerManager(runner=runner, user="me").uninstall()
        assert not any(c[1] == "/Delete" for c in runner.calls)

    def test_stop_state_query_failure_keeps_both_diagnostics(self, tmp_path: Path) -> None:
        runner = FakeRunner(
            {
                ("schtasks", "/Query"): (0, render_task_xml(_spec(tmp_path), "me")),
                ("schtasks", "/End"): (1, "", "End denied"),
                ("powershell.exe",): (1, "", "COM unavailable"),
            }
        )
        with pytest.raises(ServiceManagerError, match="End denied.*COM unavailable"):
            TaskSchedulerManager(runner=runner, user="me").uninstall()
        assert not any(c[1] == "/Delete" for c in runner.calls)

    def test_successful_end_waits_until_no_instances_remain(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("conductor.service.platforms.windows.time.sleep", lambda _: None)
        states = iter(["1", "0"])

        class PendingRunner(FakeRunner):
            def __call__(self, args: Sequence[str]) -> CommandResult:
                result = super().__call__(args)
                if args[0] == "powershell.exe":
                    return CommandResult(tuple(args), 0, next(states), "")
                return result

        runner = PendingRunner(
            {
                ("schtasks", "/Query"): (0, render_task_xml(_spec(tmp_path), "me")),
            }
        )
        TaskSchedulerManager(runner=runner, user="me").uninstall()
        assert len([c for c in runner.calls if c[0] == "powershell.exe"]) == 2
        assert runner.calls[-1][1] == "/Delete"

    def test_staged_xml_cleanup_failure_warns(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from conductor.service.platforms import windows

        def fail_unlink(path: str) -> None:
            raise PermissionError("cleanup denied")

        runner = FakeRunner(
            {
                ("schtasks", "/Query"): (1, "", "The system cannot find the file specified."),
            }
        )
        with monkeypatch.context() as patch:
            patch.setattr(windows.os, "unlink", fail_unlink)
            TaskSchedulerManager(runner=runner, user="me").install(_spec(tmp_path))
        assert "cleanup denied" in caplog.text
        assert any(c[1] == "/Run" for c in runner.calls)
        for path in _spec(tmp_path).log_dir.glob("*.xml"):
            path.unlink()


@pytest.mark.parametrize("kind", ["launchd", "systemd"])
def test_definition_inspection_errors_are_not_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    runner = FakeRunner()
    manager = (
        LaunchdManager(runner=runner, uid=501, agents_dir=tmp_path)
        if kind == "launchd"
        else SystemdManager(runner=runner, unit_dir=tmp_path)
    )
    path = manager.plist_path if isinstance(manager, LaunchdManager) else manager.unit_path
    original_stat = Path.stat

    def fail_stat(self: Path, *, follow_symlinks: bool = True) -> object:
        if self == path:
            raise PermissionError("definition inspection denied")
        return original_stat(self, follow_symlinks=follow_symlinks)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", fail_stat)
        with pytest.raises(ServiceManagerError, match="definition inspection denied"):
            manager.status()
    assert not runner.calls


@pytest.mark.parametrize("kind", ["launchd", "systemd"])
def test_unlink_failure_reports_partial_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    runner = FakeRunner({("launchctl", "print"): (113, "")})
    manager = (
        LaunchdManager(runner=runner, uid=501, agents_dir=tmp_path)
        if kind == "launchd"
        else SystemdManager(runner=runner, unit_dir=tmp_path)
    )
    path = manager.plist_path if isinstance(manager, LaunchdManager) else manager.unit_path
    path.write_text("definition")
    original_unlink = Path.unlink

    def fail_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == path:
            raise PermissionError("unlink denied")
        original_unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_unlink)
        with pytest.raises(
            ServiceManagerError, match="remove the definition.*unlink denied"
        ) as exc:
            manager.uninstall()
        assert "Restore access" in (exc.value.suggestion or "")
        assert "conductor service uninstall" in (exc.value.suggestion or "")
    assert path.exists()


def test_manager_commands_never_reach_the_os_by_default() -> None:
    """The package conftest replaces the real runner for every service test."""
    with pytest.raises(AssertionError, match="real service-manager command"):
        platforms.run_command(["systemctl", "--user", "status"])
