"""An on-device run must not fall back to its YAML cloud default on resume."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from typer.testing import CliRunner

from conductor.cli import bg_runner
from conductor.cli.app import app
from conductor.config.loader import load_workflow
from conductor.engine.checkpoint import CheckpointManager
from conductor.engine.workflow import WorkflowEngine
from conductor.exceptions import CheckpointError, ProviderError
from conductor.providers.apple import AppleProvider
from conductor.providers.base import AgentOutput
from conductor.providers.registry import ProviderRegistry
from conductor.web.server import WebDashboard

runner = CliRunner()


@pytest.fixture
def interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, AsyncMock, MagicMock]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("CONDUCTOR_NO_UPDATE_CHECK", "1")
    for key in (
        "CONDUCTOR_WEB_BG",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    ):
        monkeypatch.delenv(key, raising=False)
    workflow = tmp_path / "default.yaml"
    workflow.write_text("""
workflow: {name: local, entry_point: work}
agents:
  - {name: work, prompt: hello, routes: [{to: $end}]}
output: {answer: "{{ work.output.result }}"}
""")
    cloud = MagicMock(side_effect=AssertionError("Unexpected Copilot initialization"))
    monkeypatch.setattr("conductor.providers.factory.CopilotProvider", cloud)
    apple = AsyncMock(
        side_effect=[
            ProviderError("Interrupted local inference", is_retryable=False),
            AgentOutput(content={"result": "local answer"}, raw_response=None, model="system"),
        ]
    )
    monkeypatch.setattr(AppleProvider, "execute", apple)
    result = runner.invoke(app, ["run", str(workflow), "--provider", "apple", "--no-interactive"])
    assert result.exit_code == 1 and "Interrupted local inference" in result.output, result.output
    apple.assert_awaited_once()
    checkpoint = CheckpointManager.find_latest_checkpoint(workflow)
    assert checkpoint is not None
    return workflow, checkpoint, apple, cloud


@pytest.mark.parametrize("background", [False, True])
def test_resume_retains_apple_override(
    interrupted: tuple[Path, Path, AsyncMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
    background: bool,
) -> None:
    workflow, checkpoint, apple, cloud = interrupted
    args = ["resume", "--from", str(checkpoint), "--no-interactive"]
    if background:
        # Replay the launcher's actual child argv without spawning a process or binding a port.
        with patch.object(bg_runner, "_spawn_bg_child", return_value=MagicMock()) as spawn:
            parent = runner.invoke(app, ["resume", str(workflow), "--web-bg", "--web-port", "9401"])
        assert parent.exit_code == 0, parent.output
        args = spawn.call_args.kwargs["cmd"][4:]
        monkeypatch.setenv("CONDUCTOR_WEB_BG", "1")
        monkeypatch.setenv("CONDUCTOR_WEB_PORT", "9401")
    with (
        patch.object(WebDashboard, "start"),
        patch.object(WebDashboard, "wait_for_clients_disconnect"),
    ):
        result = runner.invoke(app, args)
    cloud.assert_not_called()
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"answer": "local answer"}
    assert apple.await_count == 2
    assert not checkpoint.exists()


def test_resume_rejects_conflicting_provider_before_setup(
    interrupted: tuple[Path, Path, AsyncMock, MagicMock],
) -> None:
    _, checkpoint, apple, cloud = interrupted
    args = ["resume", "--from", str(checkpoint), "--no-interactive", "--provider"]
    with patch("conductor.cli.run._build_mcp_servers") as setup:
        result = runner.invoke(app, [*args, "copilot"])
    assert result.exit_code == 1 and "requires 'apple'" in result.output, result.output
    setup.assert_not_called()
    cloud.assert_not_called()
    apple.assert_awaited_once()
    assert checkpoint.exists()
    result = runner.invoke(app, [*args, "apple"])
    assert result.exit_code == 0, result.output
    assert apple.await_count == 2


def test_damaged_provider_pin_is_not_treated_as_legacy(
    interrupted: tuple[Path, Path, AsyncMock, MagicMock],
) -> None:
    _, checkpoint, _, cloud = interrupted
    data = json.loads(checkpoint.read_text())
    data["required_default_provider"] = None
    checkpoint.write_text(json.dumps(data))
    result = runner.invoke(app, ["resume", "--from", str(checkpoint)])
    assert result.exit_code == 1 and "required_default_provider" in result.output, result.output
    cloud.assert_not_called()


async def test_engine_resume_refuses_a_registry_built_from_unmodified_yaml(
    interrupted: tuple[Path, Path, AsyncMock, MagicMock],
) -> None:
    workflow, checkpoint, _, cloud = interrupted
    cp = CheckpointManager.load_checkpoint(checkpoint)
    config = load_workflow(str(workflow))
    async with ProviderRegistry(config) as registry:
        engine = WorkflowEngine(config, workflow_path=workflow, registry=registry)
        with pytest.raises(CheckpointError, match="requires 'apple'"):
            await engine.resume(cp.current_agent, checkpoint=cp)
    cloud.assert_not_called()
