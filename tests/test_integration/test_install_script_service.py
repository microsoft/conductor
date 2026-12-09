"""``conductor service`` across an install-script upgrade (issue #694).

The installers own the supervisor's lifecycle: inspect the native
registration, persistently disable and stop it, upgrade, re-register it
through the new executable, and restore it natively if anything fails. These
tests execute the real ``install.sh`` (and the real ``install.ps1``
functions) against fake service managers that record every operation, so
they assert on the actual sequence rather than on the script's text.

Nothing here can reach the developer's real launchd, systemd or Task
Scheduler: ``install.sh`` runs with a scrubbed environment whose ``PATH``
starts with the fakes (checked before every run), an isolated ``HOME``, and
a fake ``uname``; the PowerShell harness replaces the native boundary
functions before calling ``Invoke-ConductorInstall``.
"""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from conductor.service.platforms import InstallSpec
from conductor.service.platforms.launchd import render_plist
from conductor.service.platforms.systemd import parse_exec_start, render_unit
from conductor.service.platforms.windows import render_task_xml

from ._service_fakes import write_env_python, write_fakes, write_windows_task_boundary

REPO_ROOT = Path(__file__).resolve().parents[2]
INSTALL_SH = REPO_ROOT / "install.sh"
INSTALL_PS1 = REPO_ROOT / "install.ps1"

SH = None if sys.platform == "win32" else shutil.which("sh")
requires_sh = pytest.mark.skipif(SH is None, reason="POSIX shell required")

PWSH = shutil.which("pwsh")
if sys.platform == "win32":
    PWSH = PWSH or shutil.which("powershell.exe")
requires_pwsh = pytest.mark.skipif(PWSH is None, reason="native PowerShell required")

LABEL = "com.github.microsoft.conductor.service"
UNIT = "conductor-service.service"
KINDS = ["launchd", "systemd"]

# Manager operations that change state. Inspection (print, is-enabled, ...)
# is deliberately excluded.
MUTATING = (
    "launchctl disable",
    "launchctl enable",
    "launchctl bootout",
    "launchctl bootstrap",
    "launchctl kickstart",
    "systemctl --user disable",
    "systemctl --user enable",
    "systemctl --user restart",
    "systemctl --user daemon-reload",
)
STARTING = (
    "launchctl enable",
    "launchctl bootstrap",
    "launchctl kickstart",
    "systemctl --user enable",
    "systemctl --user restart",
)


@pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
@pytest.mark.parametrize("failure", ["", "/Create", "/Run"], ids=["ok", "register", "start"])
def test_windows_task_boundary_drives_the_real_manager(
    tmp_path: Path, enabled: bool, failure: str
) -> None:
    hooks = tmp_path / "hooks"
    write_windows_task_boundary(hooks)
    state = tmp_path / "task-state"
    state.mkdir()
    home = tmp_path / "home"
    interpreter = tmp_path / "pythonw.exe"
    spec = InstallSpec(str(interpreter), home, None, home / "logs")
    (state / "task.xml").write_text(render_task_xml(spec, "me"), encoding="utf-8")
    (state / "instances").write_text("1", encoding="utf-8")
    code = (
        "from pathlib import Path; "
        "from conductor.service.platforms import InstallSpec, run_command; "
        "from conductor.service.platforms.windows import TaskSchedulerManager; "
        f"spec = InstallSpec({str(interpreter)!r}, Path({str(home)!r}), None, "
        f"Path({str(home / 'logs')!r})); "
        f"TaskSchedulerManager(runner=run_command, user='me').install(spec, start={enabled!r})"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join((str(hooks), str(REPO_ROOT / "src"))),
            "FAKE_TASK_STATE": str(state),
            "FAKE_TASK_FAIL": failure,
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    fails = bool(failure and (enabled or failure != "/Run"))
    assert (proc.returncode != 0) == fails, proc.stdout + proc.stderr
    ops = (state / "ops.log").read_text(encoding="utf-8").splitlines()
    assert any(op.startswith("cli /Create ") for op in ops), ops
    assert "cli instances" in ops, ops
    if not enabled:
        assert not any(op.startswith("cli /Run ") for op in ops), ops
    if fails:
        assert "Injected scheduler failure" in proc.stderr
    else:
        assert (state / "instances").read_text() == str(int(enabled))


@pytest.mark.parametrize(
    "code",
    [
        "subprocess.run(['schtasks', '/Delete'], check=True)",
        "subprocess.run(['powershell.exe', '-Command', 'bad'])",
        "subprocess.Popen(['schtasks', '/Query'])",
    ],
    ids=["unknown-scheduler-operation", "unknown-com-script", "unguarded-spawn"],
)
def test_windows_task_boundary_refuses_unknown_operations(tmp_path: Path, code: str) -> None:
    hooks = tmp_path / "hooks"
    write_windows_task_boundary(hooks)
    state = tmp_path / "task-state"
    state.mkdir()
    proc = subprocess.run(
        [sys.executable, "-c", "import subprocess; " + code],
        env={**os.environ, "PYTHONPATH": str(hooks), "FAKE_TASK_STATE": str(state)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode != 0
    assert not (state / "task.xml").exists()
    assert not (state / "instances").exists()


@pytest.mark.parametrize("query", [False, True], ids=["instances", "xml"])
def test_windows_task_boundary_keeps_successful_native_output_clean(
    tmp_path: Path, query: bool
) -> None:
    hooks = tmp_path / "hooks"
    write_windows_task_boundary(hooks)
    state = tmp_path / "task-state"
    state.mkdir()
    xml = '<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task" />'
    (state / "task.xml").write_text(xml, encoding="utf-8")
    (state / "instances").write_text("1", encoding="utf-8")
    args = ["/Query", "/TN", "Conductor Service", "/XML", "ONE"] if query else ["instances"]
    proc = subprocess.run(
        [sys.executable, str(hooks / "task_boundary.py"), *args],
        env={**os.environ, "FAKE_TASK_STATE": str(state)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stderr == ""
    assert proc.stdout.strip() == (xml if query else "1")


def test_windows_task_boundary_allows_stdlib_popen_subclasses(tmp_path: Path) -> None:
    hooks = tmp_path / "hooks"
    write_windows_task_boundary(hooks)
    state = tmp_path / "task-state"
    state.mkdir()
    code = (
        "import subprocess\n"
        "class Child(subprocess.Popen):\n"
        "    pass\n"
        "try:\n"
        "    Child(['unexpected'])\n"
        "except RuntimeError as exc:\n"
        "    assert 'Unexpected process creation' in str(exc)\n"
        "else:\n"
        "    raise AssertionError('process creation was not blocked')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "PYTHONPATH": str(hooks), "FAKE_TASK_STATE": str(state)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not (state / "task.xml").exists()
    assert not (state / "instances").exists()


@dataclass
class Run:
    returncode: int
    out: str
    ops: list[str]

    def index(self, prefix: str) -> int:
        for i, op in enumerate(self.ops):
            if op.startswith(prefix):
                return i
        raise AssertionError(f"{prefix!r} never happened:\n" + "\n".join(self.ops))

    def has(self, prefix: str) -> bool:
        return any(op.startswith(prefix) for op in self.ops)

    def after(self, prefix: str) -> list[str]:
        return self.ops[self.index(prefix) + 1 :]


@dataclass
class World:
    """One sandboxed user account with a fake service manager."""

    root: Path
    kind: str
    env_extra: dict[str, str] = field(default_factory=dict)

    @property
    def home(self) -> Path:
        return self.root / "user home"

    @property
    def bin(self) -> Path:
        return self.root / "bin"

    @property
    def state(self) -> Path:
        return self.root / "state"

    @property
    def tools(self) -> Path:
        return self.root / "tools"

    @property
    def tmp(self) -> Path:
        return self.root / "tmp"

    @property
    def env_dir(self) -> Path:
        return self.tools / "conductor-cli"

    @property
    def new_interpreter(self) -> Path:
        return self.env_dir / "bin" / "python"

    @property
    def conductor_home(self) -> Path:
        return self.home / ".conductor"

    @property
    def definition(self) -> Path:
        if self.kind == "launchd":
            return self.home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
        return self.home / ".config" / "systemd" / "user" / UNIT

    @property
    def fake_path(self) -> str:
        return f"{self.bin}:/usr/bin:/bin"

    def setup(self) -> World:
        for d in (self.home, self.state, self.tools, self.tmp):
            d.mkdir(parents=True, exist_ok=True)
        write_fakes(self.bin, self.root / "templates")
        (self.state / "ops.log").write_text("", encoding="utf-8")
        return self

    def seed(
        self,
        *,
        enabled: bool = True,
        running: bool | None = None,
        interpreter: Path | None = None,
        home: Path | None = None,
        path_env: str | None = "<fake>",
    ) -> bytes:
        """Register a supervisor exactly as ``conductor service install`` would."""
        interpreter = interpreter or self.new_interpreter
        write_env_python(interpreter.parent.parent)
        home = home or self.conductor_home
        spec = InstallSpec(
            interpreter=str(interpreter),
            home=home,
            path_env=self.fake_path if path_env == "<fake>" else path_env,
            log_dir=home / "service" / "logs",
        )
        self.definition.parent.mkdir(parents=True, exist_ok=True)
        payload = render_plist(spec) if self.kind == "launchd" else render_unit(spec).encode()
        self.definition.write_bytes(payload)
        running = enabled if running is None else running
        if self.kind == "launchd":
            marker = self.state / "launchd"
            marker.mkdir(exist_ok=True)
            if running:
                (marker / "loaded").touch()
            if not enabled:
                (marker / "disabled").touch()
        else:
            marker = self.state / "systemd"
            marker.mkdir(exist_ok=True)
            if enabled:
                (marker / "enabled").touch()
            if running:
                (marker / "active").touch()
        return payload

    # -- observed state -------------------------------------------------

    @property
    def enabled(self) -> bool:
        if self.kind == "launchd":
            return not (self.state / "launchd" / "disabled").exists()
        return (self.state / "systemd" / "enabled").exists()

    @property
    def running(self) -> bool:
        if self.kind == "launchd":
            return (self.state / "launchd" / "loaded").exists()
        return (self.state / "systemd" / "active").exists()

    def registered_argv(self) -> list[str]:
        if self.kind == "launchd":
            return plistlib.loads(self.definition.read_bytes())["ProgramArguments"]
        argv = parse_exec_start(self.definition.read_text(encoding="utf-8"))
        assert argv is not None
        return argv

    def registered_path(self) -> str | None:
        if self.kind == "launchd":
            data = plistlib.loads(self.definition.read_bytes())
            return data.get("EnvironmentVariables", {}).get("PATH")
        for line in self.definition.read_text(encoding="utf-8").splitlines():
            if line.startswith('Environment="PATH='):
                return line[len('Environment="PATH=') : -1].replace("%%", "%")
        return None

    def recovery_dirs(self) -> list[Path]:
        return sorted(self.tmp.glob("conductor-service-recovery.*"))

    # -- running ----------------------------------------------------------

    def env(self, **extra: str) -> dict[str, str]:
        env = {
            "PATH": self.fake_path,
            "HOME": str(self.home),
            "TMPDIR": str(self.tmp),
            "FAKE_STATE": str(self.state),
            "FAKE_TOOLS": str(self.tools),
            "FAKE_TEMPLATES": str(self.root / "templates"),
            "FAKE_BIN": str(self.bin),
            "FAKE_UNAME": "Darwin" if self.kind == "launchd" else "Linux",
            "FAKE_PARSER_PYTHON": sys.executable,
            "FAKE_REPO_SRC": str(REPO_ROOT / "src"),
        }
        env.update(self.env_extra)
        env.update(extra)
        return env

    def assert_isolated(self, env: dict[str, str]) -> None:
        """Every manager the installer can reach must be one of the fakes."""
        for tool in ("launchctl", "systemctl", "uname", "uv", "ps"):
            found = shutil.which(tool, path=env["PATH"])
            assert found == str(self.bin / tool), f"{tool} resolves to {found}, not the fake"

    def ops(self) -> list[str]:
        return (self.state / "ops.log").read_text(encoding="utf-8").splitlines()

    def run(self, *args: str, source: bool = True, **extra: str) -> Run:
        env = self.env(**extra)
        self.assert_isolated(env)
        argv = [SH or "sh", str(INSTALL_SH), "--skip-path-update"]
        if source:
            argv += ["--source", str(self.root / "src")]
        proc = subprocess.run(
            [*argv, *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            stdin=subprocess.DEVNULL,
        )
        return Run(proc.returncode, proc.stdout + proc.stderr, self.ops())


@pytest.fixture(params=KINDS)
def world(request: pytest.FixtureRequest, tmp_path: Path) -> World:
    return World(tmp_path, request.param).setup()


def _fake_release(world: World, *, installed: str, latest: str, checksum_ok: bool = True) -> None:
    """Fake ``curl`` (GitHub API + constraints) and an installed ``conductor``."""
    constraints = "httpx==0.28.1\n"
    import hashlib

    digest = hashlib.sha256(constraints.encode()).hexdigest() if checksum_ok else "0" * 64
    (world.root / "constraints.txt").write_text(constraints, encoding="utf-8")
    (world.root / "constraints.txt.sha256").write_text(f"{digest}  constraints.txt\n")
    curl = world.bin / "curl"
    curl.write_text(
        "#!/bin/sh\n"
        'out=""; url=""\n'
        'while [ $# -gt 0 ]; do case "$1" in\n'
        '  -o) out="$2"; shift 2 ;; -*) shift ;; *) url="$1"; shift ;;\n'
        "esac; done\n"
        'case "$url" in\n'
        f'  *constraints.txt.sha256) cp "{world.root}/constraints.txt.sha256" "$out" ;;\n'
        f'  *constraints.txt) cp "{world.root}/constraints.txt" "$out" ;;\n'
        f'  *) printf \'{{"tag_name": "v{latest}"}}\' ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    curl.chmod(0o755)
    conductor = world.bin / "conductor"
    conductor.write_text(f"#!/bin/sh\nprintf 'Conductor v{installed}\\n'\n", encoding="utf-8")
    conductor.chmod(0o755)


# ---------------------------------------------------------------------------
# install.sh: discovery and refusal
# ---------------------------------------------------------------------------


@requires_sh
class TestDiscovery:
    def test_a_fresh_install_reports_absence_and_touches_no_manager(self, world: World) -> None:
        result = world.run()

        assert result.returncode == 0, result.out
        assert "No Conductor service registration found" in result.out
        assert not any(op.startswith(MUTATING) for op in result.ops), result.ops
        assert result.has("uv tool install start")

    def test_missing_definition_with_an_unreachable_manager_is_indeterminate(
        self, tmp_path: Path
    ) -> None:
        world = World(tmp_path, "systemd").setup()

        result = world.run(FAKE_NO_USER_MANAGER="1")

        assert result.returncode == 1, result.out
        assert "indeterminate" in result.out
        assert result.has("systemctl --user show")
        assert not result.has("uv tool install")
        assert not any(op.startswith(MUTATING) for op in result.ops), result.ops

    def test_a_broken_existing_package_does_not_prevent_inspection(self, world: World) -> None:
        """The old environment is never executed: its interpreter can be gone."""
        payload = world.seed(interpreter=world.root / "deleted-env" / "bin" / "python")
        shutil.rmtree(world.root / "deleted-env")
        broken = world.env_dir / "bin" / "conductor"
        broken.parent.mkdir(parents=True)
        broken.write_text("#!/bin/sh\nexit 99\n")
        broken.chmod(0o755)

        result = world.run()

        assert result.returncode == 0, result.out
        assert "Found the Conductor service" in result.out
        assert world.registered_argv()[0] == str(world.new_interpreter)
        assert world.definition.read_bytes() != payload

    @pytest.mark.parametrize("force", [False, True], ids=["plain", "force"])
    def test_a_foreign_home_is_refused_before_anything_changes(
        self, world: World, force: bool
    ) -> None:
        other = world.root / "other home"
        payload = world.seed(home=other)

        result = world.run(*(["--force"] if force else []))

        assert result.returncode == 1, result.out
        assert str(other) in result.out
        assert "CONDUCTOR_HOME=" in result.out
        assert "--force does not bypass" in result.out
        assert not any(op.startswith(MUTATING) for op in result.ops), result.ops
        assert not result.has("uv tool install")
        assert world.definition.read_bytes() == payload
        assert world.enabled and world.running

    @pytest.mark.parametrize(
        "raw",
        ["{root}/custom home ü", "~/custom home ü"],
        ids=["absolute", "tilde"],
    )
    def test_a_matching_custom_home_is_upgraded(self, world: World, raw: str) -> None:
        base = world.home if raw.startswith("~") else world.root
        custom = base / "custom home ü"
        world.seed(home=custom, interpreter=world.root / "old-env" / "bin" / "python")

        result = world.run(CONDUCTOR_HOME=raw.format(root=world.root))

        assert result.returncode == 0, result.out
        refresh = [op for op in result.ops if op.startswith("conductor service install")]
        assert refresh and f"CONDUCTOR_HOME={custom} " in refresh[0]
        argv = world.registered_argv()
        assert argv[0] == str(world.new_interpreter) and argv[-1] == str(custom)
        assert world.enabled and world.running

    @pytest.mark.parametrize(
        "case", ["garbage", "not-the-daemon", "no-home", "unknown-enablement", "unreadable"]
    )
    def test_indeterminate_registrations_are_not_modified(self, world: World, case: str) -> None:
        extra: dict[str, str] = {}
        payload = world.seed()
        if case == "garbage":
            payload = b"\xff\x00 not a definition"
            world.definition.write_bytes(payload)
        elif case in ("not-the-daemon", "no-home"):
            argv = (
                ["/usr/bin/python3", "-m", "http.server"]
                if case == "not-the-daemon"
                else [str(world.new_interpreter), "-P", "-m", "conductor.service.daemon"]
            )
            if world.kind == "launchd":
                payload = plistlib.dumps({"Label": LABEL, "ProgramArguments": argv})
            else:
                exec_start = " ".join(f'"{a}"' for a in argv)
                payload = f"[Service]\nExecStart={exec_start}\n".encode()
            world.definition.write_bytes(payload)
        elif case == "unknown-enablement":
            extra = (
                {"FAKE_UNKNOWN_ENABLEMENT": "1"}
                if world.kind == "launchd"
                else {"FAKE_NO_USER_MANAGER": "1"}
            )
        elif case == "unreadable":
            if os.geteuid() == 0:
                pytest.skip("root can read anything")
            world.definition.chmod(0)

        try:
            result = world.run("--force", **extra)
        finally:
            world.definition.chmod(0o644)

        assert result.returncode == 1, result.out
        assert "indeterminate" in result.out
        assert "--force does not bypass" in result.out
        assert not any(op.startswith(MUTATING) for op in result.ops), result.ops
        assert not result.has("uv tool install")
        assert world.definition.read_bytes() == payload

    def test_a_loaded_launchd_job_without_its_plist_is_indeterminate(self, tmp_path: Path) -> None:
        world = World(tmp_path, "launchd").setup()
        (world.state / "launchd").mkdir()
        (world.state / "launchd" / "loaded").touch()

        result = world.run()

        assert result.returncode == 1, result.out
        assert "home it supervises is unknown" in result.out
        assert not any(op.startswith(MUTATING) for op in result.ops)

    def test_an_uninspectable_launchd_domain_is_indeterminate(self, tmp_path: Path) -> None:
        world = World(tmp_path, "launchd").setup()
        payload = world.seed()

        result = world.run(FAKE_FAIL="launchctl:print")

        assert result.returncode == 1, result.out
        assert "could not report whether" in result.out
        assert not any(op.startswith(MUTATING) for op in result.ops)
        assert world.definition.read_bytes() == payload

    def test_an_up_to_date_install_never_touches_the_service(self, world: World) -> None:
        world.seed()
        _fake_release(world, installed="1.2.3", latest="1.2.3")

        result = world.run(source=False)

        assert result.returncode == 0, result.out
        assert "already installed and up to date" in result.out
        assert not result.has("launchctl") and not result.has("systemctl")
        assert world.enabled and world.running


# ---------------------------------------------------------------------------
# install.sh: the successful lifecycle
# ---------------------------------------------------------------------------


@requires_sh
class TestUpgrade:
    @pytest.mark.parametrize(
        ("enabled", "running"),
        [(True, False), (False, True)],
        ids=["enabled-idle", "disabled-live"],
    )
    def test_restart_intent_comes_from_enablement_not_liveness(
        self, world: World, enabled: bool, running: bool
    ) -> None:
        world.seed(enabled=enabled, running=running)

        result = world.run()

        assert result.returncode == 0, result.out
        assert world.enabled is enabled
        assert world.running is enabled
        refresh = result.ops[result.index("conductor service install")]
        assert ("--no-start" in refresh) is not enabled
        assert any(op.startswith(STARTING) for op in result.after("uv tool install end")) is enabled

    def test_an_enabled_service_is_stopped_upgraded_and_restarted(self, world: World) -> None:
        old = world.root / "old-env" / "bin" / "python"
        world.seed(interpreter=old)

        result = world.run()

        assert result.returncode == 0, result.out
        stop = "launchctl disable" if world.kind == "launchd" else "systemctl --user disable --now"
        assert result.index(stop) < result.index("uv tool install start")
        assert result.index("uv tool install end") < result.index("conductor service install")
        refresh = result.ops[result.index("conductor service install")]
        assert "--no-start" not in refresh
        assert f"PATH={world.fake_path}" in refresh
        assert world.registered_argv()[0] == str(world.new_interpreter)
        assert world.registered_path() == world.fake_path
        assert world.enabled and world.running
        for message in (
            "Found the Conductor service",
            "Stopped and disabled the Conductor service",
            "Restarted the Conductor service",
        ):
            assert message in result.out
        assert "Restoring" not in result.out
        assert world.recovery_dirs() == []

    def test_the_registration_without_a_captured_path_is_refreshed_without_one(
        self, world: World
    ) -> None:
        world.seed(path_env=None)

        result = world.run()

        assert result.returncode == 0, result.out
        refresh = result.ops[result.index("conductor service install")]
        assert refresh.endswith("PATH=<unset>")
        assert world.registered_path() is None

    def test_a_stopped_service_is_refreshed_but_never_started(self, world: World) -> None:
        old = world.root / "old-env" / "bin" / "python"
        world.seed(enabled=False, interpreter=old)

        result = world.run()

        assert result.returncode == 0, result.out
        refresh = result.ops[result.index("conductor service install")]
        assert "--no-start" in refresh
        after = result.after("uv tool install end")
        assert not any(op.startswith(STARTING) for op in after), after
        assert world.registered_argv()[0] == str(world.new_interpreter)
        assert not world.enabled and not world.running
        assert "remains stopped and disabled" in result.out

    def test_an_older_target_keeps_an_equivalent_disabled_registration(self, world: World) -> None:
        payload = world.seed(enabled=False)

        result = world.run(FAKE_NEW_NO_START="0")

        assert result.returncode == 0, result.out
        assert "no interpreter refresh is needed" in result.out
        assert not result.has("conductor service install")
        assert world.definition.read_bytes() == payload
        after = result.after("uv tool install end")
        assert not any(op.startswith(STARTING) for op in after), after
        assert not world.enabled and not world.running

    def test_an_older_target_with_a_moved_interpreter_fails_without_starting(
        self, world: World
    ) -> None:
        payload = world.seed(enabled=False, interpreter=world.root / "old-env" / "bin" / "python")

        result = world.run(FAKE_NEW_NO_START="0")

        assert result.returncode == 1, result.out
        assert "lacks 'conductor service install --no-start'" in result.out
        assert not result.has("conductor service install")
        assert not any(op.startswith(STARTING) for op in result.ops), result.ops
        assert world.definition.read_bytes() == payload
        assert not world.enabled and not world.running

    def test_an_older_target_still_restarts_an_enabled_service(self, world: World) -> None:
        world.seed()

        result = world.run(FAKE_NEW_NO_START="0")

        assert result.returncode == 0, result.out
        assert "--no-start" not in result.ops[result.index("conductor service install")]
        assert world.enabled and world.running


# ---------------------------------------------------------------------------
# install.sh: recovery
# ---------------------------------------------------------------------------


def _assert_recovered_once(result: Run, world: World, payload: bytes) -> None:
    assert result.out.count("Restoring the Conductor service registration") == 1, result.out
    assert world.definition.read_bytes() == payload
    assert world.enabled and world.running
    assert "Re-enabled and restarted the Conductor service" in result.out
    assert world.recovery_dirs() == []


@requires_sh
class TestRecovery:
    @pytest.mark.parametrize("mode", ["network", "other"])
    def test_a_failed_install_restores_the_enabled_service(self, world: World, mode: str) -> None:
        payload = world.seed()

        result = world.run(FAKE_UV_INSTALL=mode)

        assert result.returncode == 1, result.out
        assert "uv tool install failed" in result.out
        enable = "launchctl enable" if world.kind == "launchd" else "systemctl --user enable"
        assert result.index("uv tool install end") < len(result.ops) - 1
        assert any(op.startswith(enable) for op in result.after("uv tool install end"))
        _assert_recovered_once(result, world, payload)

    def test_a_failed_install_leaves_a_stopped_service_stopped(self, world: World) -> None:
        payload = world.seed(enabled=False)

        result = world.run(FAKE_UV_INSTALL="network")

        assert result.returncode == 1, result.out
        assert "remains disabled" in result.out
        assert not any(op.startswith(STARTING) for op in result.ops), result.ops
        assert world.definition.read_bytes() == payload
        assert not world.enabled and not world.running

    def test_a_process_check_refusal_restores_the_service(self, world: World) -> None:
        payload = world.seed()

        result = world.run(FAKE_PS_CONDUCTOR="1")

        assert result.returncode == 1, result.out
        assert "Other Conductor processes are running" in result.out
        assert not result.has("uv tool install")
        _assert_recovered_once(result, world, payload)

    def test_a_partial_stop_failure_restores_the_service(self, world: World) -> None:
        payload = world.seed()
        token = "launchctl:bootout!once" if world.kind == "launchd" else "systemctl:disable!once"

        result = world.run(FAKE_FAIL=token)

        assert result.returncode == 1, result.out
        assert "Could not confirm the Conductor service stopped" in result.out
        assert not result.has("uv tool install")
        _assert_recovered_once(result, world, payload)

    @pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
    def test_an_accepted_stop_with_a_live_supervisor_never_starts_uv(
        self, world: World, enabled: bool
    ) -> None:
        payload = world.seed(enabled=enabled, running=True)
        if world.kind == "launchd":
            result = world.run(FAKE_BOOTOUT_STUCK="1")
        else:
            result = world.run(FAKE_STOP_STUCK="1")

        assert result.returncode == 1, result.out
        assert "Could not confirm the Conductor service stopped" in result.out
        assert not result.has("uv tool install")
        assert world.definition.read_bytes() == payload
        assert world.running

    def test_a_constraints_failure_restores_the_service(self, world: World) -> None:
        payload = world.seed()
        _fake_release(world, installed="1.0.0", latest="2.0.0", checksum_ok=False)

        result = world.run(source=False)

        assert result.returncode == 1, result.out
        assert "Checksum verification failed" in result.out
        assert not result.has("uv tool install")
        _assert_recovered_once(result, world, payload)

    def test_a_failed_verification_restores_the_service(self, world: World) -> None:
        payload = world.seed()

        result = world.run(FAKE_FAIL="conductor:version")

        assert result.returncode == 1, result.out
        assert "does not run" in result.out
        assert not result.has("conductor service install")
        _assert_recovered_once(result, world, payload)

    def test_a_failed_refresh_restores_the_saved_definition(self, world: World) -> None:
        payload = world.seed(interpreter=world.root / "old-env" / "bin" / "python")
        token = "launchctl:bootstrap!once" if world.kind == "launchd" else "systemctl:restart"

        result = world.run(FAKE_FAIL=token)

        assert result.returncode == 1, result.out
        assert "could not be re-registered" in result.out
        assert "Restored the saved service definition" in result.out
        _assert_recovered_once(result, world, payload)
        assert world.registered_argv()[0] == str(world.root / "old-env" / "bin" / "python")

    def test_an_enabled_service_with_a_target_lacking_service_support(self, world: World) -> None:
        payload = world.seed()

        result = world.run(FAKE_NEW_SERVICE="0")

        assert result.returncode == 1, result.out
        assert "has no 'conductor service install' command" in result.out
        # The registration points at the replaced environment, which cannot
        # run the daemon any more: recovery must not start a restart loop.
        assert "missing or cannot import" in result.out
        assert "Service recovery could not complete" in result.out
        assert world.definition.read_bytes() == payload
        assert not world.enabled and not world.running
        [kept] = world.recovery_dirs()
        assert (kept / "definition").read_bytes() == payload

    def test_a_destroyed_environment_is_not_restarted(self, world: World) -> None:
        payload = world.seed()

        result = world.run(FAKE_UV_INSTALL="break")

        assert result.returncode == 1, result.out
        assert "missing or cannot import" in result.out
        assert "Service recovery could not complete" in result.out
        assert "Recovery artifacts were kept in" in result.out
        assert not world.enabled and not world.running
        recovery = result.after("uv tool install end")
        assert not any(op.startswith(STARTING) for op in recovery), recovery
        [kept] = world.recovery_dirs()
        assert (kept / "definition").read_bytes() == payload
        assert "enabled=1" in (kept / "registration.txt").read_text()

    @pytest.mark.parametrize(
        ("signal_name", "status"),
        [("SIGTERM", 143), ("SIGHUP", 129), ("SIGINT", 130)],
        ids=["TERM", "HUP", "INT"],
    )
    def test_an_interrupt_waits_for_uv_and_recovers_once(
        self, world: World, signal_name: str, status: int
    ) -> None:
        payload = world.seed()
        env = world.env(FAKE_UV_INSTALL="slow", FAKE_UV_DELAY="2")
        world.assert_isolated(env)
        proc = subprocess.Popen(
            [SH or "sh", str(INSTALL_SH), "--skip-path-update", "--source", "x"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
        )
        deadline = time.monotonic() + 30
        while "uv tool install start" not in "\n".join(world.ops()):
            assert time.monotonic() < deadline, "uv never started"
            time.sleep(0.05)
        proc.send_signal(getattr(signal, signal_name))
        out, _ = proc.communicate(timeout=60)
        result = Run(proc.returncode, out, world.ops())

        assert result.returncode == status, result.out
        enable = "launchctl enable" if world.kind == "launchd" else "systemctl --user enable"
        assert result.index("uv tool install end") < result.index(enable)
        _assert_recovered_once(result, world, payload)


# ---------------------------------------------------------------------------
# install.sh: native definition parsing
# ---------------------------------------------------------------------------


@pytest.fixture()
def sh_helpers(tmp_path: Path) -> Path:
    """``install.sh`` without its trailing ``main`` call, so it can be sourced."""
    lines = INSTALL_SH.read_text(encoding="utf-8").splitlines()
    assert lines[-1].strip() == "main"
    stub = tmp_path / "install_sourceable.sh"
    stub.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")
    return stub


TRICKY_HOMES = [
    "plain",
    "my home %1 $X",
    'odd "home" %h $HOME \\ x',
    "it's ünïcødé ホーム",
    "--home",
]


@requires_sh
class TestDefinitionParsing:
    """The shell side reads definitions the Python renderers write, byte for byte."""

    @pytest.mark.parametrize("kind", KINDS)
    @pytest.mark.parametrize("home_name", TRICKY_HOMES)
    def test_rendered_definitions_round_trip(
        self, sh_helpers: Path, tmp_path: Path, kind: str, home_name: str
    ) -> None:
        home = tmp_path / home_name
        spec = InstallSpec(
            interpreter=str(tmp_path / "env ü" / "bin" / "python"),
            home=home,
            path_env='/a b/%p:/q"uote:/ü\\x:$PATH',
            log_dir=home / "logs",
        )
        definition = tmp_path / "definition"
        definition.write_bytes(
            render_plist(spec) if kind == "launchd" else render_unit(spec).encode()
        )
        out = tmp_path / "out"

        proc = subprocess.run(
            [
                SH or "sh",
                "-c",
                f'. "{sh_helpers}"\n'
                f'tmpdir="{tmp_path}"; SVC_KIND={kind}; SVC_PY="{sys.executable}"\n'
                f'service_parse_definition "{definition}" "{out}"',
            ],
            env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "CONDUCTOR_HOME": str(home)},
            capture_output=True,
            timeout=60,
        )

        assert proc.returncode == 0, proc.stderr.decode()
        assert (out / "interpreter").read_text(encoding="utf-8") == spec.interpreter
        assert (out / "home").read_text(encoding="utf-8") == str(home)
        assert (out / "path").read_text(encoding="utf-8") == spec.path_env
        assert (out / "match").read_text() == "1"

    @pytest.mark.parametrize("kind", KINDS)
    def test_an_unrelated_command_is_rejected(
        self, sh_helpers: Path, tmp_path: Path, kind: str
    ) -> None:
        argv = ["/bin/sh", "-c", "touch /tmp/pwned", "--home", str(tmp_path)]
        definition = tmp_path / "definition"
        if kind == "launchd":
            definition.write_bytes(plistlib.dumps({"ProgramArguments": argv}))
        else:
            definition.write_text("ExecStart=" + " ".join(f'"{a}"' for a in argv) + "\n")

        proc = subprocess.run(
            [
                SH or "sh",
                "-c",
                f'. "{sh_helpers}"\ntmpdir="{tmp_path}"; SVC_KIND={kind}; '
                f'SVC_PY="{sys.executable}"\n'
                f'service_parse_definition "{definition}" "{tmp_path / "out"}"',
            ],
            env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
            capture_output=True,
            text=True,
            timeout=60,
        )

        assert proc.returncode == 3
        assert "does not run the Conductor service daemon" in proc.stderr


# ---------------------------------------------------------------------------
# install.ps1: the same lifecycle against a fake Task Scheduler
# ---------------------------------------------------------------------------

# Loads every function in install.ps1 with PowerShell's own parser, replaces
# the native boundaries (Task Scheduler, uv, process discovery, the new
# conductor.exe) with recorded fakes, then calls the real orchestration.
PS_SERVICE_HARNESS = r"""
$ErrorActionPreference = 'Stop'
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    '__SCRIPT__', [ref]$tokens, [ref]$errors)
if ($errors.Count -gt 0) { Write-Error ($errors | Out-String); exit 1 }
$fns = $ast.FindAll({ param($n)
    $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $false)
foreach ($f in $fns) { Invoke-Expression $f.Extent.Text }

$global:Fake = Get-Content -LiteralPath '__CONFIG__' -Raw | ConvertFrom-Json
$global:Ops = New-Object System.Collections.Generic.List[string]
$global:TaskXml = $global:Fake.TaskXml
$global:Instances = [int]$global:Fake.Instances
$global:UvAttempt = 0
$env:USERPROFILE = $global:Fake.UserProfile
if ($global:Fake.ConductorHome) { $env:CONDUCTOR_HOME = $global:Fake.ConductorHome }
else { Remove-Item Env:CONDUCTOR_HOME -ErrorAction SilentlyContinue }

function Test-FakeFail { param([string]$Token) return @($global:Fake.Fail) -contains $Token }
function Set-FakeEnabled {
    param([bool]$Enabled)
    $global:TaskXml = $global:TaskXml -replace '<Enabled>(true|false)</Enabled>(\s*<Hidden>)',
        ('<Enabled>' + $Enabled.ToString().ToLowerInvariant() + '</Enabled>$2')
}
function Start-Sleep { param($Seconds, $Milliseconds) }
function uv { }
function Get-UvToolsDir { return $global:Fake.Tools }
function Get-RunningConductorProcesses {
    if ($global:Fake.RunningProcess) {
        return @([pscustomobject]@{
            ProcessId = 4242; Name = 'conductor.exe'; Path = 'C:\x\conductor.exe' })
    }
    return @()
}
function Test-ServiceTaskMissing { $global:Ops.Add('com missing?'); return $false }
function Get-ServiceTaskInstanceCount {
    $global:Ops.Add('com instances')
    if (Test-FakeFail 'instances') { throw 'COM unavailable' }
    return $global:Instances
}
function Invoke-Schtasks {
    param([string[]]$Arguments)
    $verb = $Arguments[0]
    $global:Ops.Add("schtasks " + ($Arguments -join ' '))
    if ($verb -eq '/Query') {
        if (Test-FakeFail 'query') { return @{ ExitCode = 1; Output = 'ERROR: Access is denied.' } }
        if (-not $global:TaskXml) {
            return @{ ExitCode = 1; Output = 'ERROR: The system cannot find the file specified.' }
        }
        return @{ ExitCode = 0; Output = $global:TaskXml }
    }
    if (Test-FakeFail ("schtasks " + $verb + " " + $Arguments[-1])) {
        return @{ ExitCode = 1; Output = "ERROR: $verb failed" }
    }
    switch ($verb) {
        '/Change' {
            $enable = $Arguments[-1] -eq '/ENABLE'
            Set-FakeEnabled $enable
        }
        '/End' { if (-not (Test-FakeFail 'stuck')) { $global:Instances = 0 } }
        '/Run' { $global:Instances = 1 }
        '/Create' {
            $global:TaskXml = [System.IO.File]::ReadAllText($Arguments[4])
            $created = [regex]::Match($global:TaskXml, '<Command>(.*)</Command>')
            $global:Ops.Add("created " + $created.Groups[1].Value)
        }
    }
    return @{ ExitCode = 0; Output = 'SUCCESS' }
}
function Invoke-UvInstall {
    param([string]$InstallSource, [string]$ConstraintsFile, [string]$LogDir)
    $global:Ops.Add("UV_PYTHON=$env:UV_PYTHON")
    $global:UvAttempt++
    $global:Ops.Add("uv tool install $($global:UvAttempt)")
    $mode = @($global:Fake.Uv)[[Math]::Min($global:UvAttempt, @($global:Fake.Uv).Count) - 1]
    if ($mode.StartsWith('out:')) {
        $text = $global:Fake.UvFailures.($mode.Substring(4))
        return @{ ExitCode = 2; Stdout = ''; Stderr = [string]$text }
    }
    $envDir = Join-Path $global:Fake.Tools 'conductor-cli'
    if ($mode -eq 'lock') {
        $lock = 'error: failed to remove directory: used by another process'
        return @{ ExitCode = 2; Stdout = ''; Stderr = $lock }
    }
    if ($mode -eq 'partial') {
        New-Item -ItemType Directory -Path $envDir -Force | Out-Null
        return @{ ExitCode = 2; Stdout = ''; Stderr = 'error: Failed to build' }
    }
    if ($mode -eq 'fail') {
        return @{ ExitCode = 2; Stdout = ''; Stderr = 'error: Failed to build' }
    }
    $scripts = Join-Path $envDir 'Scripts'
    New-Item -ItemType Directory -Path $scripts -Force | Out-Null
    foreach ($exe in @('conductor.exe', 'python.exe', 'pythonw.exe')) {
        Set-Content -LiteralPath (Join-Path $scripts $exe) -Value 'fake'
    }
    Set-Content -LiteralPath (Join-Path $envDir 'NEW') -Value 'new'
    return @{ ExitCode = 0; Stdout = ''; Stderr = '' }
}
function Invoke-NativeCapture {
    param([string]$FilePath, [string[]]$Arguments)
    $line = [System.IO.Path]::GetFileName($FilePath) + ' ' + ($Arguments -join ' ')
    $global:Ops.Add($line)
    $name = [System.IO.Path]::GetFileName($FilePath)
    if ($name -eq 'python.exe') {
        $envDir = Split-Path -Parent (Split-Path -Parent $FilePath)
        $usable = (Test-Path -LiteralPath (Join-Path $envDir 'NEW')) -or
            (Test-Path -LiteralPath (Join-Path $envDir 'OLD'))
        if ($usable -and -not (Test-FakeFail 'env')) { return @{ ExitCode = 0; Output = '' } }
        return @{ ExitCode = 1; Output = 'ModuleNotFoundError' }
    }
    if ($Arguments[0] -eq '--version') {
        if (Test-FakeFail 'version') { return @{ ExitCode = 1; Output = 'boom' } }
        return @{ ExitCode = 0; Output = 'Conductor v9.9.9' }
    }
    if ($Arguments -contains '--help') {
        if (-not $global:Fake.NewService) {
            return @{ ExitCode = 2; Output = "No such command 'service'." }
        }
        $help = '  --force'
        if ($global:Fake.NoStart) { $help += "`n  --no-start" }
        return @{ ExitCode = 0; Output = $help }
    }
    $global:Ops.Add("refresh CONDUCTOR_HOME=$env:CONDUCTOR_HOME")
    if (Test-FakeFail 'refresh') { return @{ ExitCode = 1; Output = 'Error: refresh failed' } }
    $start = -not ($Arguments -contains '--no-start')
    if ($start) { $global:TaskXml = $global:Fake.NewXmlEnabled; $global:Instances = 1 }
    else { $global:TaskXml = $global:Fake.NewXmlDisabled }
    if (Test-FakeFail 'refresh-after-write') {
        return @{ ExitCode = 1; Output = 'Error: /Run failed' }
    }
    return @{ ExitCode = 0; Output = 'Installed the Conductor service' }
}

__OVERRIDES__

try {
    Invoke-ConductorInstall -Source 'fake-source' -SkipPathUpdate -Force:([bool]$global:Fake.Force)
} finally {
    $enabledPattern = '<Enabled>(true|false)</Enabled>\s*<Hidden>'
    $enabled = [regex]::Match([string]$global:TaskXml, $enabledPattern).Groups[1].Value
    $command = [regex]::Match([string]$global:TaskXml, '<Command>(.*)</Command>').Groups[1].Value
    @{
        Ops = @($global:Ops)
        Enabled = $enabled
        Command = $command
        Instances = $global:Instances
        Xml = [string]$global:TaskXml
    } | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath '__RESULT__' -Encoding UTF8
}
"""


@dataclass
class PsRun:
    returncode: int
    out: str
    ops: list[str]
    enabled: str
    command: str
    instances: int
    xml: str

    def index(self, prefix: str) -> int:
        for i, op in enumerate(self.ops):
            if op.startswith(prefix):
                return i
        raise AssertionError(f"{prefix!r} never happened:\n" + "\n".join(self.ops))

    def has(self, prefix: str) -> bool:
        return any(op.startswith(prefix) for op in self.ops)


class PsWorld:
    """A sandboxed Windows user, as far as install.ps1 can tell."""

    def __init__(self, root: Path, *, shell: str | None = None, overrides: str = "") -> None:
        self.root = root
        self.shell = shell or PWSH
        self.overrides = overrides
        self.profile = root / "profile"
        self.tools = root / "tools"
        self.profile.mkdir()
        self.tools.mkdir()

    @property
    def env_dir(self) -> Path:
        return self.tools / "conductor-cli"

    @property
    def new_interpreter(self) -> Path:
        return self.env_dir / "Scripts" / "pythonw.exe"

    @property
    def conductor_home(self) -> Path:
        return self.profile / ".conductor"

    def seed_env(self, env_dir: Path | None = None) -> Path:
        env_dir = env_dir or self.env_dir
        scripts = env_dir / "Scripts"
        scripts.mkdir(parents=True, exist_ok=True)
        for exe in ("python.exe", "pythonw.exe", "conductor.exe"):
            (scripts / exe).write_text("fake")
        (env_dir / "OLD").write_text("old")
        return scripts / "pythonw.exe"

    def xml(self, interpreter: Path, home: Path, *, enabled: bool) -> str:
        spec = InstallSpec(
            interpreter=str(interpreter),
            home=home,
            path_env=None,
            log_dir=home / "service" / "logs",
        )
        return render_task_xml(spec, "DOMAIN\\me", enabled=enabled)

    def run(
        self,
        *,
        task_xml: str | None,
        instances: int = 0,
        uv: tuple[str, ...] = ("ok",),
        uv_failures: dict[str, str] | None = None,
        fail: tuple[str, ...] = (),
        no_start: bool = True,
        new_service: bool = True,
        force: bool = False,
        running_process: bool = False,
        conductor_home: Path | None = None,
    ) -> PsRun:
        assert self.shell is not None
        home = conductor_home or self.conductor_home
        config = {
            "TaskXml": task_xml,
            "Instances": instances,
            "Uv": list(uv),
            "UvFailures": uv_failures or {},
            "Fail": list(fail),
            "NoStart": no_start,
            "NewService": new_service,
            "Force": force,
            "RunningProcess": running_process,
            "Tools": str(self.tools),
            "UserProfile": str(self.profile),
            "ConductorHome": str(conductor_home) if conductor_home else None,
            "NewXmlEnabled": self.xml(self.new_interpreter, home, enabled=True),
            "NewXmlDisabled": self.xml(self.new_interpreter, home, enabled=False),
        }
        config_path = self.root / "config.json"
        config_path.write_text(json.dumps(config), encoding="ascii")
        result_path = self.root / "result.json"
        result_path.unlink(missing_ok=True)
        script = (
            PS_SERVICE_HARNESS.replace("__SCRIPT__", str(INSTALL_PS1).replace("'", "''"))
            .replace("__CONFIG__", str(config_path).replace("'", "''"))
            .replace("__RESULT__", str(result_path).replace("'", "''"))
            .replace("__OVERRIDES__", self.overrides)
        )
        harness = self.root / "harness.ps1"
        tmp = str(self.root)
        harness.write_text(script, encoding="utf-8-sig")
        proc = subprocess.run(
            [self.shell, "-NoProfile", "-NonInteractive", "-File", str(harness)],
            capture_output=True,
            text=True,
            timeout=180,
            env={**os.environ, "TMP": str(self.root), "TEMP": str(self.root), "TMPDIR": tmp},
            stdin=subprocess.DEVNULL,
        )
        assert result_path.exists(), f"harness did not finish:\n{proc.stdout}\n{proc.stderr}"
        data = json.loads(result_path.read_text(encoding="utf-8-sig"))
        return PsRun(
            proc.returncode,
            proc.stdout + proc.stderr,
            list(data["Ops"] or []),
            data["Enabled"],
            data["Command"],
            int(data["Instances"]),
            data["Xml"] or "",
        )

    def recovery_dirs(self) -> list[Path]:
        return sorted(self.root.glob("conductor-service-recovery-*"))


@pytest.fixture()
def ps_world(tmp_path: Path) -> PsWorld:
    return PsWorld(tmp_path)


@requires_pwsh
class TestInstallPs1Service:
    def test_a_fresh_install_reports_absence(self, ps_world: PsWorld) -> None:
        result = ps_world.run(task_xml=None)

        assert result.returncode == 0, result.out
        assert "No Conductor service registration found" in result.out
        assert not any(op.startswith(("schtasks /Change", "schtasks /End")) for op in result.ops)

    def test_an_enabled_task_is_stopped_upgraded_and_restarted(self, ps_world: PsWorld) -> None:
        old = ps_world.seed_env(ps_world.root / "old-env")
        result = ps_world.run(
            task_xml=ps_world.xml(old, ps_world.conductor_home, enabled=True), instances=1
        )

        assert result.returncode == 0, result.out
        assert result.index("schtasks /Change /TN Conductor Service /DISABLE") < result.index(
            "uv tool install"
        )
        assert result.index("schtasks /End") < result.index("uv tool install")
        assert result.index("com instances") < result.index("uv tool install")
        refresh = result.ops[result.index("refresh")]
        assert refresh == f"refresh CONDUCTOR_HOME={ps_world.conductor_home}"
        assert "--no-start" not in result.ops[result.index("refresh") - 1]
        assert result.enabled == "true" and result.instances == 1
        assert result.command == str(ps_world.new_interpreter)
        assert "Restarted the Conductor service" in result.out
        assert ps_world.recovery_dirs() == []

    def test_a_stopped_task_is_refreshed_but_never_started(self, ps_world: PsWorld) -> None:
        old = ps_world.seed_env(ps_world.root / "old-env")
        result = ps_world.run(task_xml=ps_world.xml(old, ps_world.conductor_home, enabled=False))

        assert result.returncode == 0, result.out
        assert result.ops[result.index("refresh") - 1].endswith("--no-start")
        assert not result.has("schtasks /Run")
        assert not result.has("schtasks /Change /TN Conductor Service /ENABLE")
        assert result.enabled == "false" and result.instances == 0
        assert result.command == str(ps_world.new_interpreter)

    def test_an_older_target_keeps_a_same_path_disabled_task(self, ps_world: PsWorld) -> None:
        ps_world.seed_env()
        xml = ps_world.xml(ps_world.new_interpreter, ps_world.conductor_home, enabled=False)

        result = ps_world.run(task_xml=xml, no_start=False)

        assert result.returncode == 0, result.out
        assert "no interpreter refresh is needed" in result.out
        assert not result.has("refresh")
        assert result.enabled == "false" and result.instances == 0

    def test_an_older_target_with_a_moved_interpreter_fails_without_starting(
        self, ps_world: PsWorld
    ) -> None:
        old = ps_world.seed_env(ps_world.root / "old-env")
        result = ps_world.run(
            task_xml=ps_world.xml(old, ps_world.conductor_home, enabled=False), no_start=False
        )

        assert result.returncode == 1, result.out
        assert "lacks 'conductor service install --no-start'" in result.out
        assert not result.has("schtasks /Run")
        assert result.enabled == "false" and result.command == str(old)

    @pytest.mark.parametrize("force", [False, True], ids=["plain", "force"])
    def test_a_foreign_home_is_refused(self, ps_world: PsWorld, force: bool) -> None:
        ps_world.seed_env()
        other = ps_world.root / "other home"
        result = ps_world.run(
            task_xml=ps_world.xml(ps_world.new_interpreter, other, enabled=True),
            instances=1,
            force=force,
        )

        assert result.returncode == 1, result.out
        assert str(other) in result.out and "$env:CONDUCTOR_HOME" in result.out
        assert "-Force does not bypass" in result.out
        assert not result.has("schtasks /Change") and not result.has("uv tool install")

    def test_a_matching_custom_home_is_upgraded(self, ps_world: PsWorld) -> None:
        ps_world.seed_env()
        custom = ps_world.root / "Custom Home ü"
        xml = ps_world.xml(ps_world.new_interpreter, custom, enabled=True)

        result = ps_world.run(task_xml=xml, instances=1, conductor_home=custom)

        assert result.returncode == 0, result.out
        assert f"refresh CONDUCTOR_HOME={custom}" in result.ops

    @pytest.mark.parametrize("case", ["unparseable", "unknown-enablement", "query-error"])
    def test_indeterminate_tasks_are_not_modified(self, ps_world: PsWorld, case: str) -> None:
        ps_world.seed_env()
        xml = ps_world.xml(ps_world.new_interpreter, ps_world.conductor_home, enabled=True)
        fail: tuple[str, ...] = ()
        if case == "unparseable":
            xml = "<Task><broken"
        elif case == "unknown-enablement":
            xml = xml.replace("<Enabled>true</Enabled><Hidden>", "<Enabled>maybe</Enabled><Hidden>")
        else:
            fail = ("query",)

        result = ps_world.run(task_xml=xml, instances=1, fail=fail, force=True)

        assert result.returncode == 1, result.out
        assert "indeterminate" in result.out
        assert not result.has("schtasks /Change") and not result.has("uv tool install")

    def test_a_failed_install_restores_the_enabled_task_once(self, ps_world: PsWorld) -> None:
        ps_world.seed_env()
        xml = ps_world.xml(ps_world.new_interpreter, ps_world.conductor_home, enabled=True)

        result = ps_world.run(task_xml=xml, instances=1, uv=("fail",))

        assert result.returncode == 1, result.out
        assert result.out.count("Restoring the Conductor service registration") == 1
        assert result.index("uv tool install") < result.index(
            "schtasks /Change /TN Conductor Service /ENABLE"
        )
        assert result.enabled == "true" and result.instances == 1
        assert ps_world.recovery_dirs() == []

    def test_a_process_check_refusal_restores_the_task(self, ps_world: PsWorld) -> None:
        ps_world.seed_env()
        xml = ps_world.xml(ps_world.new_interpreter, ps_world.conductor_home, enabled=True)

        result = ps_world.run(task_xml=xml, instances=1, running_process=True)

        assert result.returncode == 1, result.out
        assert "Other Conductor processes are running" in result.out
        assert not result.has("uv tool install")
        assert result.enabled == "true" and result.instances == 1

    def test_an_unconfirmed_stop_keeps_the_task_disabled(self, ps_world: PsWorld) -> None:
        ps_world.seed_env()
        xml = ps_world.xml(ps_world.new_interpreter, ps_world.conductor_home, enabled=True)

        result = ps_world.run(task_xml=xml, instances=1, fail=("schtasks /End Conductor Service",))

        assert result.returncode == 1, result.out
        assert "Could not stop the Conductor service" in result.out
        assert not result.has("uv tool install")
        assert result.out.count("Restoring the Conductor service registration") == 1
        assert result.enabled == "false"
        assert not result.has("schtasks /Change /TN Conductor Service /ENABLE")
        assert not result.has("schtasks /Run")
        assert ps_world.recovery_dirs()

    def test_a_failed_refresh_restores_the_saved_definition(self, ps_world: PsWorld) -> None:
        old = ps_world.seed_env(ps_world.root / "old-env")
        xml = ps_world.xml(old, ps_world.conductor_home, enabled=True)

        result = ps_world.run(task_xml=xml, instances=1, fail=("refresh-after-write",))

        assert result.returncode == 1, result.out
        assert f"created {old}" in result.ops
        assert result.command == str(old)
        assert result.enabled == "true" and result.instances == 1

    def test_a_failed_verification_restores_the_task(self, ps_world: PsWorld) -> None:
        ps_world.seed_env()
        xml = ps_world.xml(ps_world.new_interpreter, ps_world.conductor_home, enabled=True)

        result = ps_world.run(task_xml=xml, instances=1, fail=("version",))

        assert result.returncode == 1, result.out
        assert "does not run" in result.out
        assert result.enabled == "true" and result.instances == 1

    def test_a_broken_environment_is_not_restarted(self, ps_world: PsWorld) -> None:
        ps_world.seed_env()
        xml = ps_world.xml(ps_world.new_interpreter, ps_world.conductor_home, enabled=True)

        result = ps_world.run(task_xml=xml, instances=1, uv=("fail",), fail=("env",))

        assert result.returncode == 1, result.out
        assert "missing or cannot import" in result.out
        assert "Service recovery could not complete" in result.out
        assert result.enabled == "false" and result.instances == 0
        [kept] = ps_world.recovery_dirs()
        assert (kept / "task.xml").exists()

    def test_rename_fallback_with_a_successful_refresh_deletes_the_old_dir(
        self, ps_world: PsWorld
    ) -> None:
        ps_world.seed_env()
        xml = ps_world.xml(ps_world.new_interpreter, ps_world.conductor_home, enabled=True)

        result = ps_world.run(task_xml=xml, instances=1, uv=("lock", "ok"))

        assert result.returncode == 0, result.out
        assert "Moved existing install to" in result.out
        assert result.index("refresh") < len(result.ops)
        assert "Cleaned up old install dir" in result.out
        assert not list(ps_world.tools.glob("conductor-cli.old-*"))
        assert result.enabled == "true"

    def test_rename_fallback_failure_moves_the_old_install_back(self, ps_world: PsWorld) -> None:
        ps_world.seed_env()
        xml = ps_world.xml(ps_world.new_interpreter, ps_world.conductor_home, enabled=True)

        result = ps_world.run(task_xml=xml, instances=1, uv=("lock", "fail"))

        assert result.returncode == 1, result.out
        assert "Moved the previous install back" in result.out
        assert (ps_world.env_dir / "OLD").exists()
        assert not list(ps_world.tools.glob("conductor-cli.old-*"))
        assert result.enabled == "true" and result.instances == 1

    def test_rename_fallback_never_deletes_the_only_recoverable_install(
        self, ps_world: PsWorld
    ) -> None:
        ps_world.seed_env()
        xml = ps_world.xml(ps_world.new_interpreter, ps_world.conductor_home, enabled=True)

        result = ps_world.run(task_xml=xml, instances=1, uv=("lock", "partial"))

        assert result.returncode == 1, result.out
        [aside] = ps_world.tools.glob("conductor-cli.old-*")
        assert (aside / "OLD").exists()
        assert "it was not moved back" in result.out
        # The registration's environment is now the partial directory.
        assert result.enabled == "false"

    def test_rename_fallback_keeps_the_old_install_when_refresh_fails(
        self, ps_world: PsWorld
    ) -> None:
        ps_world.seed_env()
        xml = ps_world.xml(ps_world.new_interpreter, ps_world.conductor_home, enabled=True)

        result = ps_world.run(task_xml=xml, instances=1, uv=("lock", "ok"), fail=("refresh",))

        assert result.returncode == 1, result.out
        [aside] = ps_world.tools.glob("conductor-cli.old-*")
        assert (aside / "OLD").exists()
        assert "Cleaned up old install dir" not in result.out
        assert result.enabled == "true" and result.instances == 1

    @pytest.mark.parametrize(
        "args",
        [["-P", "--home", "C:\\a b\\", 'q"uote', "", "x\\\\y"], ["--home=C:\\h é", "-P"]],
    )
    def test_command_lines_split_like_python(self, ps_world: PsWorld, args: list[str]) -> None:
        from conductor.service.platforms.windows import split_windows_cmdline

        line = subprocess.list2cmdline(args)
        assert PWSH is not None
        snippet = (
            "$ErrorActionPreference = 'Stop'; $t=$null; $e=$null; "
            "$ast = [System.Management.Automation.Language.Parser]::ParseFile("
            f"'{str(INSTALL_PS1).replace(chr(39), chr(39) * 2)}', [ref]$t, [ref]$e); "
            "$ast.FindAll({ param($n) "
            "$n -is [System.Management.Automation.Language.FunctionDefinitionAst] "
            "-and $n.Name -eq 'Split-WindowsCommandLine' }, $false) | "
            "ForEach-Object { Invoke-Expression $_.Extent.Text }; "
            f"$r = Split-WindowsCommandLine '{line.replace(chr(39), chr(39) * 2)}'; "
            "ConvertTo-Json -InputObject @($r) -Compress"
        )
        proc = subprocess.run(
            [PWSH, "-NoProfile", "-NonInteractive", "-Command", snippet],
            capture_output=True,
            timeout=60,
        )
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout.decode("utf-8")) == split_windows_cmdline(line) == args


# ---------------------------------------------------------------------------
# install.ps1 with its real native-command plumbing
# ---------------------------------------------------------------------------
#
# The harness above replaces Invoke-NativeCapture. This one keeps it, and
# Invoke-Schtasks, and puts executable fakes for schtasks, conductor.exe and
# python.exe where the script looks for them, so exit codes really flow
# through `$LASTEXITCODE` from inside Invoke-ConductorInstall.

_NATIVE_SCHTASKS = r"""
import os, re, shutil, sys
from pathlib import Path
state = Path(os.environ["FAKE_TASK_STATE"])
args = sys.argv[1:]
with open(state / "ops.log", "a", encoding="utf-8") as log:
    log.write("schtasks " + " ".join(args) + "\n")
xml = state / "task.xml"
verb = args[0]
if verb == "/Query":
    if not xml.exists():
        print("ERROR: The system cannot find the file specified.", file=sys.stderr)
        sys.exit(1)
    sys.stdout.write(xml.read_text(encoding="utf-8"))
    sys.exit(0)
if verb == "/Change":
    value = "true" if args[-1] == "/ENABLE" else "false"
    text = re.sub(r"<Enabled>(true|false)</Enabled>(\s*<Hidden>)",
                  "<Enabled>" + value + r"</Enabled>\2", xml.read_text(encoding="utf-8"))
    xml.write_text(text, encoding="utf-8")
elif verb == "/End":
    (state / "instances").write_text("0")
elif verb == "/Run":
    (state / "instances").write_text("1")
elif verb == "/Create":
    xml.write_text(Path(args[4]).read_text(encoding="utf-16"), encoding="utf-8")
print("SUCCESS: done")
"""

_NATIVE_CONDUCTOR = r"""
import os, sys
from pathlib import Path
args = sys.argv[1:]
state = Path(os.environ["FAKE_TASK_STATE"])
env_dir = Path(os.path.abspath(sys.argv[0])).parent.parent
if args == ["--version"]:
    print("Conductor v9.9.9")
    sys.exit(0)
if args[:2] == ["service", "install"] and "--help" in args:
    print("  --force\n  --no-start")
    sys.exit(0)
if args[:2] == ["service", "install"]:
    if os.environ.get("FAKE_REFRESH_FAILS") == "1":
        print("Error: refresh failed", file=sys.stderr)
        sys.exit(1)
    sys.path.insert(0, os.environ["FAKE_REPO_SRC"])
    from conductor.service.platforms import InstallSpec
    from conductor.service.platforms.windows import render_task_xml
    home = Path(os.environ["CONDUCTOR_HOME"])
    start = "--no-start" not in args
    spec = InstallSpec(str(env_dir / "Scripts" / "pythonw.exe"), home, None, home / "logs")
    (state / "task.xml").write_text(render_task_xml(spec, "me", enabled=start), encoding="utf-8")
    (state / "instances").write_text("1" if start else "0")
    sys.exit(0)
sys.exit(2)
"""

_NATIVE_PYTHON = r"""
import sys
from pathlib import Path
env_dir = Path(sys.argv[0]).resolve().parent.parent
sys.exit(1 if (env_dir / "BROKEN").exists() else 0)
"""

_NATIVE_HARNESS = r"""
$ErrorActionPreference = 'Stop'
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    '__SCRIPT__', [ref]$tokens, [ref]$errors)
if ($errors.Count -gt 0) { Write-Error ($errors | Out-String); exit 1 }
$ast.FindAll({ param($n)
    $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $false) |
    ForEach-Object { Invoke-Expression $_.Extent.Text }
$env:USERPROFILE = '__PROFILE__'
Remove-Item Env:CONDUCTOR_HOME -ErrorAction SilentlyContinue
function uv { }
function Start-Sleep { param($Seconds, $Milliseconds) }
function Get-UvToolsDir { return '__TOOLS__' }
function Get-RunningConductorProcesses { return @() }
function Test-ServiceTaskMissing { return $false }
function Get-ServiceTaskInstanceCount {
    return [int](Get-Content -LiteralPath (Join-Path $env:FAKE_TASK_STATE 'instances'))
}
function Invoke-UvInstall {
    param([string]$InstallSource, [string]$ConstraintsFile, [string]$LogDir)
    if ($env:FAKE_UV_FAILS -eq '1') { return @{ ExitCode = 2; Stdout = ''; Stderr = 'boom' } }
    $scripts = Join-Path (Join-Path '__TOOLS__' 'conductor-cli') 'Scripts'
    foreach ($name in @('conductor.exe', 'python.exe', 'pythonw.exe')) {
        Copy-Item -LiteralPath (Join-Path '__TEMPLATES__' $name) -Destination $scripts -Force
    }
    return @{ ExitCode = 0; Stdout = ''; Stderr = '' }
}
Invoke-ConductorInstall -Source 'fake-source' -SkipPathUpdate
"""


@pytest.mark.skipif(
    PWSH is None or sys.platform == "win32",
    reason="executable script fakes need pwsh on a POSIX host",
)
class TestInstallPs1NativePlumbing:
    def _run(self, tmp_path: Path, **env: str) -> tuple[int, str, str, str]:
        assert PWSH is not None
        state, tools, templates, bin_dir = (
            tmp_path / "state",
            tmp_path / "tools",
            tmp_path / "templates",
            tmp_path / "bin",
        )
        profile = tmp_path / "profile"
        for d in (state, templates, bin_dir, profile):
            d.mkdir()
        scripts = tools / "conductor-cli" / "Scripts"
        scripts.mkdir(parents=True)

        def script(path: Path, body: str) -> None:
            path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
            path.chmod(0o755)

        script(bin_dir / "schtasks", _NATIVE_SCHTASKS)
        for name, body in (
            ("conductor.exe", _NATIVE_CONDUCTOR),
            ("python.exe", _NATIVE_PYTHON),
            ("pythonw.exe", _NATIVE_PYTHON),
        ):
            script(templates / name, body)
            shutil.copy(templates / name, scripts / name)
        if env.pop("BROKEN", None):
            (tools / "conductor-cli" / "BROKEN").touch()
        home = profile / ".conductor"
        spec = InstallSpec(str(scripts / "pythonw.exe"), home, None, home / "logs")
        (state / "task.xml").write_text(render_task_xml(spec, "me"), encoding="utf-8")
        (state / "instances").write_text("1")
        harness = tmp_path / "harness.ps1"
        harness.write_text(
            _NATIVE_HARNESS.replace("__SCRIPT__", str(INSTALL_PS1).replace("'", "''"))
            .replace("__PROFILE__", str(profile).replace("'", "''"))
            .replace("__TOOLS__", str(tools).replace("'", "''"))
            .replace("__TEMPLATES__", str(templates).replace("'", "''")),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [PWSH, "-NoProfile", "-NonInteractive", "-File", str(harness)],
            capture_output=True,
            text=True,
            timeout=180,
            stdin=subprocess.DEVNULL,
            env={
                **os.environ,
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "FAKE_TASK_STATE": str(state),
                "FAKE_REPO_SRC": str(REPO_ROOT / "src"),
                "TMPDIR": str(tmp_path),
                **env,
            },
        )
        xml = (state / "task.xml").read_text(encoding="utf-8")
        enabled = "<Enabled>true</Enabled><Hidden>" in xml
        return (
            proc.returncode,
            proc.stdout + proc.stderr,
            "enabled" if enabled else "disabled",
            (state / "instances").read_text(),
        )

    def test_real_exit_codes_drive_a_successful_refresh(self, tmp_path: Path) -> None:
        code, out, enabled, instances = self._run(tmp_path)

        assert code == 0, out
        assert "Found the Conductor service (Task Scheduler, enabled)" in out
        assert "Restarted the Conductor service" in out
        assert (enabled, instances) == ("enabled", "1")

    def test_a_failed_refresh_is_detected_and_recovered(self, tmp_path: Path) -> None:
        code, out, enabled, instances = self._run(tmp_path, FAKE_REFRESH_FAILS="1")

        assert code == 1, out
        assert "exited with 1" in out
        assert "Re-enabled and restarted the Conductor service" in out
        assert (enabled, instances) == ("enabled", "1")

    def test_a_broken_environment_is_detected_after_a_failed_install(self, tmp_path: Path) -> None:
        code, out, enabled, instances = self._run(tmp_path, FAKE_UV_FAILS="1", BROKEN="1")

        assert code == 1, out
        assert "missing or cannot import" in out
        assert (enabled, instances) == ("disabled", "0")

    def test_a_working_environment_is_restarted_after_a_failed_install(
        self, tmp_path: Path
    ) -> None:
        code, out, enabled, instances = self._run(tmp_path, FAKE_UV_FAILS="1")

        assert code == 1, out
        assert "Re-enabled and restarted the Conductor service" in out
        assert (enabled, instances) == ("enabled", "1")
