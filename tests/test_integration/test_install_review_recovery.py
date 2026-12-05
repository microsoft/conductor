from __future__ import annotations

import importlib.util
import shutil
import subprocess
import textwrap
import venv
from pathlib import Path

import pytest

from .test_install_script_service import KINDS, REPO_ROOT, STARTING, World, requires_sh


@pytest.fixture(params=KINDS)
def world(request: pytest.FixtureRequest, tmp_path: Path) -> World:
    return World(tmp_path, request.param).setup()


@requires_sh
@pytest.mark.parametrize("moved", [False, True])
def test_recovery_shutdown_failure_keeps_definition_and_snapshot(world: World, moved: bool) -> None:
    original = world.seed(interpreter=world.root / "old-env" / "bin" / "python" if moved else None)
    cli = world.root / "templates" / "conductor"
    cli.write_text(
        cli.read_text().replace(
            'print("Installed the Conductor service")',
            '(FAKE_STATE / "refresh-failed").touch()\nsys.exit(1)',
        )
    )
    manager = world.bin / ("launchctl" if world.kind == "launchd" else "systemctl")
    manager.write_text(
        manager.read_text().replace(
            'if should_fail("',
            'if (verb == "disable" and (FAKE_STATE / "refresh-failed").exists()) or should_fail("',
            1,
        )
    )

    result = world.run()

    assert result.returncode == 1, result.out
    assert "Could not confirm shutdown" in result.out
    assert "enabled/running state is unresolved" in result.out
    assert world.running
    replacement = world.definition.read_bytes()
    assert (replacement != original) == moved
    [snapshot] = world.recovery_dirs()
    assert (snapshot / "definition").read_bytes() == original
    disable = "launchctl disable" if world.kind == "launchd" else "systemctl --user disable"
    last_stop = max(i for i, op in enumerate(result.ops) if op.startswith(disable))
    assert not any(op.startswith(STARTING) for op in result.ops[last_stop + 1 :])
    assert not any(
        op.startswith("systemctl --user daemon-reload") for op in result.ops[last_stop + 1 :]
    )


@requires_sh
@pytest.mark.parametrize("force", [False, True])
def test_missing_definition_requires_native_absence(world: World, force: bool) -> None:
    world.seed()
    world.definition.unlink()
    failure = "launchctl:print" if world.kind == "launchd" else "systemctl:show"

    result = world.run(*(["--force"] if force else []), FAKE_FAIL=failure)

    assert result.returncode == 1, result.out
    assert "indeterminate" in result.out
    assert not any(op.startswith("uv ") for op in result.ops)


@requires_sh
@pytest.mark.parametrize("force", [False, True])
def test_missing_definition_rejects_orphaned_registration(world: World, force: bool) -> None:
    world.seed()
    world.definition.unlink()

    result = world.run(*(["--force"] if force else []))

    assert result.returncode == 1, result.out
    assert not any(op.startswith("uv ") for op in result.ops)


@requires_sh
@pytest.mark.parametrize("missing", ["pydantic", "ruamel"])
def test_recovery_rejects_genuinely_missing_startup_dependencies(
    world: World, missing: str
) -> None:
    env_dir = world.root / "dependency-free"
    python = env_dir / "bin" / "python"
    payload = world.seed(interpreter=python)
    venv.EnvBuilder(with_pip=False, clear=True, symlinks=True).create(env_dir)
    site = next((env_dir / "lib").glob("python*/site-packages"))
    (site / "conductor.pth").write_text(str(REPO_ROOT / "src"))
    if missing == "ruamel":
        for name in (
            "pydantic",
            "pydantic_core",
            "typing_extensions",
            "annotated_types",
            "typing_inspection",
        ):
            spec = importlib.util.find_spec(name)
            assert spec is not None and spec.origin is not None
            origin = Path(spec.origin)
            if spec.submodule_search_locations is not None:
                shutil.copytree(origin.parent, site / name)
            else:
                shutil.copyfile(origin, site / origin.name)
    probe = subprocess.run(
        [
            str(python),
            "-P",
            "-c",
            f"import conductor.service.daemon; import {missing}",
        ],
        capture_output=True,
        text=True,
    )
    assert probe.returncode != 0
    assert f"No module named '{missing}'" in probe.stderr
    result = world.run(FAKE_UV_INSTALL="other")

    assert result.returncode == 1, result.out
    assert "startup dependencies" in result.out
    assert not world.enabled and not world.running
    assert not any(op.startswith(STARTING) for op in result.after("uv tool install end"))
    [snapshot] = world.recovery_dirs()
    assert (snapshot / "definition").read_bytes() == payload


@requires_sh
@pytest.mark.parametrize("moved", [False, True])
@pytest.mark.parametrize("supported", [False, True])
def test_actual_forced_color_help_detection(world: World, moved: bool, supported: bool) -> None:
    world.seed(
        enabled=False,
        interpreter=world.root / "old-env" / "bin" / "python" if moved else None,
    )
    cli = world.root / "templates" / "conductor"
    cli.write_text(
        cli.read_text().replace(
            'print("Usage: conductor service install [OPTIONS]")',
            textwrap.indent(
                f"sys.path.insert(0, {str(REPO_ROOT / 'src')!r})\n"
                "from typer.testing import CliRunner\n"
                "from conductor.cli.app import app\n"
                "help_result = CliRunner().invoke(\n"
                '    app, ["service", "install", "--help"], color=True)\n'
                "assert help_result.exit_code == 0, help_result.output\n"
                "help_text = help_result.output\n"
                'assert "\\x1b[" in help_text\n'
                "if not no_start_supported:\n"
                "    import re\n"
                '    help_text = re.sub(r"\\x1b\\[[0-?]*[ -/]*[@-~]", "", help_text)\n'
                '    help_text = help_text.replace("--no-start", "--unsupported")\n'
                "print(help_text)\nsys.exit(0)",
                "    ",
            ).lstrip(),
        )
    )

    result = world.run(
        GITHUB_ACTIONS="true",
        FORCE_COLOR="1",
        FAKE_NEW_NO_START="1" if supported else "0",
    )

    assert result.returncode == (1 if moved and not supported else 0), result.out
    assert result.has("conductor service install --no-start") == supported
    assert not world.enabled and not world.running


@requires_sh
@pytest.mark.parametrize("compensation_fails", [False, True])
def test_recovery_start_failure_compensates_enablement(
    world: World, compensation_fails: bool
) -> None:
    world.seed()
    manager = world.bin / ("launchctl" if world.kind == "launchd" else "systemctl")
    if world.kind == "systemd":
        manager.write_text(
            manager.read_text().replace(
                'if should_fail("systemctl:" + verb):',
                'if should_fail("systemctl:" + verb):\n'
                '    if verb == "enable":\n'
                '        (state / "enabled").touch()\n'
                '        (state / "start-failed").touch()',
            )
        )
    else:
        manager.write_text(
            manager.read_text().replace(
                'if should_fail("launchctl:" + verb):',
                'if should_fail("launchctl:" + verb):\n'
                '    if verb == "bootstrap":\n'
                '        (state / "start-failed").touch()',
            )
        )
    if compensation_fails:
        manager.write_text(
            manager.read_text().replace(
                'if should_fail("',
                'if (verb == "disable" and (state / "start-failed").exists()) or should_fail("',
                1,
            )
        )
    token = "launchctl:bootstrap" if world.kind == "launchd" else "systemctl:enable"
    result = world.run(FAKE_UV_INSTALL="other", FAKE_FAIL=token)
    assert result.returncode == 1, result.out
    assert world.enabled == compensation_fails
    assert not world.running
    assert ("enabled/running state is unresolved" in result.out) == compensation_fails
    assert world.recovery_dirs()
