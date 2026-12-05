"""Windows installer recovery and native command failure regressions."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import venv
from pathlib import Path

import pytest

from . import test_install_script_service as harness

pytestmark = harness.requires_pwsh


@pytest.fixture()
def world(tmp_path: Path) -> harness.PsWorld:
    return harness.PsWorld(tmp_path)


def alter_harness(monkeypatch: pytest.MonkeyPatch, old: str, new: str) -> None:
    assert old in harness.PS_SERVICE_HARNESS
    monkeypatch.setattr(harness, "PS_SERVICE_HARNESS", harness.PS_SERVICE_HARNESS.replace(old, new))


@pytest.mark.parametrize("enabled", [False, True])
def test_unconfirmed_shutdown_never_restores_or_reenables(
    world: harness.PsWorld, enabled: bool
) -> None:
    interpreter = world.seed_env()
    result = world.run(
        task_xml=world.xml(interpreter, world.conductor_home, enabled=enabled),
        instances=1,
        fail=("schtasks /End Conductor Service",),
    )

    assert result.returncode == 1, result.out
    assert sum(op.startswith("schtasks /End") for op in result.ops) == 2
    assert not result.has("uv tool install")
    assert not result.has("schtasks /Create")
    assert not result.has("schtasks /Change /TN Conductor Service /ENABLE")
    assert result.instances == 1
    assert "state is unknown" in result.out
    assert len(world.recovery_dirs()) == 1


def test_unknown_instance_inventory_keeps_snapshot(world: harness.PsWorld) -> None:
    interpreter = world.seed_env()
    result = world.run(
        task_xml=world.xml(interpreter, world.conductor_home, enabled=False),
        fail=("instances",),
    )

    assert result.returncode == 1, result.out
    assert sum(op.startswith("schtasks /End") for op in result.ops) == 2
    assert not result.has("schtasks /Create")
    assert "state is unknown" in result.out
    assert len(world.recovery_dirs()) == 1


@pytest.mark.parametrize("inventory", ["zero", "running", "unknown"])
def test_absent_registration_requires_confirmed_zero_instances(
    world: harness.PsWorld, monkeypatch: pytest.MonkeyPatch, inventory: str
) -> None:
    instances = 1 if inventory == "running" else 0
    fail_inventory = "$global:Fake.Fail += 'instances'\n" if inventory == "unknown" else ""
    alter_harness(
        monkeypatch,
        "return @{ ExitCode = 1; Output = 'Error: /Run failed' }",
        "$global:TaskXml = $null\n"
        f"        $global:Instances = {instances}\n"
        f"        {fail_inventory}"
        "        return @{ ExitCode = 1; Output = 'Error: /Run failed' }",
    )
    interpreter = world.seed_env()
    result = world.run(
        task_xml=world.xml(interpreter, world.conductor_home, enabled=True),
        fail=("refresh-after-write",),
    )

    assert result.returncode == 1, result.out
    refresh_index = result.index("refresh")
    assert "com instances" in result.ops[refresh_index + 1 :]
    assert result.has("schtasks /Create") is (inventory == "zero")
    assert result.has("schtasks /Change /TN Conductor Service /ENABLE") is (inventory == "zero")
    assert result.has("schtasks /Run") is (inventory == "zero")
    if inventory == "zero":
        assert result.enabled == "true"
        assert world.recovery_dirs() == []
    else:
        assert "state is unknown" in result.out
        assert len(world.recovery_dirs()) == 1


def test_failed_refresh_cannot_restore_over_running_new_definition(
    world: harness.PsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    alter_harness(
        monkeypatch,
        "return @{ ExitCode = 1; Output = 'Error: /Run failed' }",
        "$global:Fake.Fail += 'schtasks /End Conductor Service'\n"
        "        return @{ ExitCode = 1; Output = 'Error: /Run failed' }",
    )
    interpreter = world.seed_env(world.root / "old")
    result = world.run(
        task_xml=world.xml(interpreter, world.conductor_home, enabled=True),
        fail=("refresh-after-write",),
    )

    assert result.returncode == 1, result.out
    assert result.command == str(world.new_interpreter)
    assert result.instances == 1
    assert not result.has("schtasks /Create")
    assert not result.has("schtasks /Change /TN Conductor Service /ENABLE")
    assert "state is unknown" in result.out
    assert len(world.recovery_dirs()) == 1


@pytest.mark.parametrize("enabled", [False, True])
def test_failed_same_path_refresh_restores_all_saved_xml(
    world: harness.PsWorld, enabled: bool
) -> None:
    interpreter = world.seed_env()
    xml = world.xml(interpreter, world.conductor_home, enabled=enabled)
    xml = xml.replace("<ExecutionTimeLimit>PT0S", "<ExecutionTimeLimit>PT37M")
    assert "PT37M" in xml
    result = world.run(task_xml=xml, fail=("refresh-after-write",))

    assert result.returncode == 1, result.out
    assert result.has("schtasks /Create")
    assert "<ExecutionTimeLimit>PT37M</ExecutionTimeLimit>" in result.xml
    assert result.enabled == str(enabled).lower()
    assert world.recovery_dirs() == []


@pytest.mark.parametrize("moved", [False, True], ids=["unchanged", "moved"])
@pytest.mark.parametrize("supported", [False, True], ids=["unsupported", "supported"])
def test_actual_colored_help_respects_disabled_registration_capability(
    world: harness.PsWorld,
    monkeypatch: pytest.MonkeyPatch,
    moved: bool,
    supported: bool,
) -> None:
    env = {
        **os.environ,
        "HOME": str(world.profile),
        "USERPROFILE": str(world.profile),
        "CONDUCTOR_HOME": str(world.conductor_home),
        "CONDUCTOR_NO_UPDATE_CHECK": "1",
        "GITHUB_ACTIONS": "true",
        "FORCE_COLOR": "1",
        "PYTHONUTF8": "1",
        "TMPDIR": str(world.root),
        "TMP": str(world.root),
        "TEMP": str(world.root),
    }
    env.pop("NO_COLOR", None)
    # Windows legacy-console rendering suppresses ANSI even with FORCE_COLOR.
    colored_cli = (
        "from rich.console import Console\n"
        "original = Console.__init__\n"
        "def ansi_console(self, *args, **kwargs):\n"
        "    kwargs.update(force_terminal=True, color_system='truecolor', legacy_windows=False)\n"
        "    original(self, *args, **kwargs)\n"
        "Console.__init__ = ansi_console\n"
        "import runpy\n"
        "runpy.run_module('conductor', run_name='__main__')\n"
    )
    help_result = subprocess.run(
        [sys.executable, "-c", colored_cli, "service", "install", "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        env=env,
    )
    assert help_result.returncode == 0, help_result.stderr
    ansi = r"\x1b\[[0-?]*[ -/]*[@-~]"
    output = help_result.stdout
    assert re.search(ansi, output)
    assert "--no-start" in re.sub(ansi, "", output)
    if not supported:
        colored_option = f"(?:{ansi})*".join(re.escape(char) for char in "--no-start")
        output = re.sub(colored_option, "--unsupported", output)
        assert "--no-start" not in re.sub(ansi, "", output)
    encoded = base64.b64encode(output.encode("utf-8")).decode("ascii")
    alter_harness(
        monkeypatch,
        "return @{ ExitCode = 0; Output = $help }",
        "return @{ ExitCode = 0; Output = [System.Text.Encoding]::UTF8.GetString("
        f"[Convert]::FromBase64String('{encoded}')) }}",
    )
    interpreter = world.seed_env(world.root / "old" if moved else None)
    result = world.run(
        task_xml=world.xml(interpreter, world.conductor_home, enabled=False),
        no_start=supported,
    )

    assert result.returncode == (1 if moved and not supported else 0), result.out
    assert result.has("refresh") is supported
    if supported:
        assert result.ops[result.index("refresh") - 1].endswith("--no-start")
        assert result.command == str(world.new_interpreter)
    else:
        assert result.command == str(interpreter)
        assert ("lacks 'conductor service install --no-start'" in result.out) is moved
    assert result.enabled == "false" and result.instances == 0
    assert not result.has("schtasks /Run")
    assert not result.has("schtasks /Change /TN Conductor Service /ENABLE")


@pytest.mark.parametrize("disable_fails", [False, True])
def test_failed_recovery_start_compensates_and_reports_verified_state(
    world: harness.PsWorld, monkeypatch: pytest.MonkeyPatch, disable_fails: bool
) -> None:
    if disable_fails:
        alter_harness(
            monkeypatch,
            'return @{ ExitCode = 1; Output = "ERROR: $verb failed" }',
            "if ($verb -eq '/Run') { $global:Fake.Fail += 'schtasks /Change /DISABLE' }\n"
            '        return @{ ExitCode = 1; Output = "ERROR: $verb failed" }',
        )
    interpreter = world.seed_env()
    result = world.run(
        task_xml=world.xml(interpreter, world.conductor_home, enabled=True),
        uv=("fail",),
        fail=("schtasks /Run Conductor Service",),
    )

    assert result.returncode == 1, result.out
    run_index = result.index("schtasks /Run")
    assert result.ops[run_index + 1].endswith("/DISABLE")
    assert result.enabled == ("true" if disable_fails else "false")
    assert ("state is unknown" if disable_fails else "left disabled and stopped") in result.out
    assert len(world.recovery_dirs()) == 1


def test_successful_disable_command_must_actually_disable(
    world: harness.PsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    alter_harness(
        monkeypatch,
        "Set-FakeEnabled $enable",
        "if ($enable) { Set-FakeEnabled $enable }",
    )
    interpreter = world.seed_env()
    result = world.run(
        task_xml=world.xml(interpreter, world.conductor_home, enabled=True),
    )

    assert result.returncode == 1, result.out
    assert not result.has("uv tool install")
    assert not result.has("schtasks /Change /TN Conductor Service /ENABLE")
    assert "still enabled after /DISABLE" in result.out
    assert "state is unknown" in result.out
    assert len(world.recovery_dirs()) == 1


def run_helpers(tmp_path: Path, body: str) -> subprocess.CompletedProcess[str]:
    script = tmp_path / "native-helpers.ps1"
    source = str(harness.INSTALL_PS1).replace("'", "''")
    script.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "$tokens = $null; $errors = $null\n"
        "$ast = [System.Management.Automation.Language.Parser]::ParseFile("
        f"'{source}', [ref]$tokens, [ref]$errors)\n"
        "if ($errors.Count) { throw ($errors | Out-String) }\n"
        "$ast.FindAll({ param($n) $n -is "
        "[System.Management.Automation.Language.FunctionDefinitionAst] }, $false) | "
        "ForEach-Object { Invoke-Expression $_.Extent.Text }\n" + body,
        encoding="utf-8",
    )
    assert harness.PWSH is not None
    return subprocess.run(
        [harness.PWSH, "-NoProfile", "-NonInteractive", "-File", str(script)],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "CONDUCTOR_HOME": str(tmp_path / "home"),
            "TMPDIR": str(tmp_path),
            "TMP": str(tmp_path),
            "TEMP": str(tmp_path),
        },
    )


def test_absent_task_inventory_includes_hidden_instances_and_matches_exact_path(
    tmp_path: Path,
) -> None:
    result = run_helpers(
        tmp_path,
        r"""
$scheduler = [pscustomobject]@{}
$scheduler | Add-Member ScriptMethod Connect {}
$scheduler | Add-Member ScriptMethod GetRunningTasks {
    param($flags)
    if ($flags -ne 1) { throw 'Hidden tasks must be included' }
    @(
        [pscustomobject]@{ Path = '\Conductor Service' }
        [pscustomobject]@{ Path = '\conductor service' }
        [pscustomobject]@{ Path = '\Other\Conductor Service' }
        [pscustomobject]@{ Path = '\Conductor Service Other' }
    )
}
function New-Object { param($ComObject) return $scheduler }
Get-ServiceTaskInstanceCount -IncludeUnregistered
""",
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "2"


@pytest.mark.parametrize("failure", ["missing", "invalid-executable", "no-native-status"])
def test_native_launch_failure_does_not_reuse_success(tmp_path: Path, failure: str) -> None:
    exe = str(Path(sys.executable)).replace("'", "''")
    target = tmp_path / "broken.exe"
    if failure == "invalid-executable":
        target.write_bytes(b"not an executable")
        target.chmod(0o755)
    if failure == "no-native-status":
        failed_command = "function FakeCommand { 'not native' }\n$target = 'FakeCommand'\n"
    else:
        failed_command = f"$target = '{str(target).replace(chr(39), chr(39) * 2)}'\n"
    result = run_helpers(
        tmp_path,
        f"$ok = Invoke-NativeCapture '{exe}' @('-c', "
        '\'import sys; print("stdout"); print("stderr", file=sys.stderr)\')\n'
        + failed_command
        + "$failed = Invoke-NativeCapture $target @()\n"
        + "@{ Ok = $ok; Failed = $failed } | ConvertTo-Json -Compress\n",
    )

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["Ok"]["ExitCode"] == 0
    assert "stdout" in data["Ok"]["Output"] and "stderr" in data["Ok"]["Output"]
    assert data["Failed"]["ExitCode"] != 0
    assert data["Failed"]["Output"]


@pytest.mark.parametrize("missing", ["pydantic", "ruamel.yaml"])
def test_startup_probe_rejects_genuinely_missing_lazy_dependencies(
    tmp_path: Path, missing: str
) -> None:
    env = tmp_path / "isolated-python"
    venv.EnvBuilder(with_pip=False, symlinks=sys.platform != "win32").create(env)
    python = env / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    site = next(env.glob("Lib/site-packages"), None)
    if site is None:
        site = next(env.glob("lib/python*/site-packages"))
    (site / "conductor.pth").write_text(str(harness.REPO_ROOT / "src"), encoding="utf-8")
    if missing == "ruamel.yaml":
        for module in (
            "pydantic",
            "pydantic_core",
            "typing_extensions",
            "typing_inspection",
            "annotated_types",
        ):
            spec = importlib.util.find_spec(module)
            assert spec is not None and spec.origin is not None
            source = Path(spec.origin)
            if spec.submodule_search_locations:
                shutil.copytree(source.parent, site / module)
            else:
                shutil.copy2(source, site / source.name)
    baseline = subprocess.run(
        [
            str(python),
            "-P",
            "-c",
            "import conductor.service.daemon"
            + (
                ", conductor.service.adapter, conductor.service.lock"
                if missing == "ruamel.yaml"
                else ""
            ),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert baseline.returncode == 0, baseline.stderr
    absent = subprocess.run(
        [str(python), "-P", "-c", f"import {missing}"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert absent.returncode != 0 and "ModuleNotFoundError" in absent.stderr
    result = run_helpers(
        tmp_path,
        f"Test-ServiceEnvironment '{str(python).replace(chr(39), chr(39) * 2)}'\n",
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False"


def test_startup_probe_accepts_complete_environment(tmp_path: Path) -> None:
    result = run_helpers(
        tmp_path,
        f"Test-ServiceEnvironment '{sys.executable.replace(chr(39), chr(39) * 2)}'\n",
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "True"
