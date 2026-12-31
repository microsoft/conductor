"""A tool-bearing Apple primary may only be repeated by explicit decision."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from conductor.config.schema import WorkflowConfig
from conductor.config.validator import validate_workflow_config
from conductor.engine.checkpoint import CheckpointManager
from conductor.engine.workflow import WorkflowEngine
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.exceptions import (
    CheckpointError,
    ConfigurationError,
    InterruptError,
    ValidationError,
)
from conductor.providers.apple import AppleProvider
from conductor.providers.base import AgentOutput


def _workflow(kind: str = "single", **options: Any) -> WorkflowConfig:
    worker = {"name": "worker", "prompt": "Update the item.", **options}
    end = [{"to": "$end"}]
    config: dict[str, Any] = {
        "workflow": {
            "name": "apple-replay",
            "entry_point": "worker" if kind == "single" else "group",
            "runtime": {
                "provider": "apple",
                "mcp_servers": {"local": {"command": "example", "tools": ["update"]}},
            },
            "input": {"items": {"type": "array", "default": ["one"]}},
        },
        "tools": ["local__update"],
        "agents": [],
        "output": {"done": "ok"},
    }
    if kind == "parallel":
        config["agents"] = [worker, {"name": "other", "prompt": "Read.", "tools": []}]
        config["parallel"] = [{"name": "group", "agents": ["worker", "other"], "routes": end}]
    elif kind == "for_each":
        config["for_each"] = [
            {
                "name": "group",
                "type": "for_each",
                "source": "workflow.input.items",
                "as": "item",
                "agent": worker,
                "routes": end,
            }
        ]
    else:
        config["agents"] = [{**worker, "routes": end}]
    return WorkflowConfig.model_validate(config)


@pytest.fixture
def execute(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock()
    monkeypatch.setattr(AppleProvider, "execute", mock)
    monkeypatch.setattr(AppleProvider, "get_max_prompt_tokens", AsyncMock(return_value=None))
    return mock


def _output(**values: Any) -> AgentOutput:
    return AgentOutput(content=values, raw_response="", model="system")


def _provider() -> AppleProvider:
    return AppleProvider(mcp_servers={"local": {"command": "example", "tools": ["update"]}})


@pytest.mark.parametrize("kind", ["single", "parallel", "for_each"])
@pytest.mark.parametrize("retries", [{}, {"max_retries": 1}])
async def test_replaying_validator_rejected_before_dispatch(
    kind: str, retries: dict[str, int], execute: AsyncMock
) -> None:
    config = _workflow(kind, validator={"criteria": "OK?", **retries})
    with pytest.raises(ConfigurationError, match="validator.max_retries: 0"):
        validate_workflow_config(config)
    with pytest.raises(ValidationError, match="validator.max_retries: 0"):
        await WorkflowEngine(config, _provider()).run({})
    execute.assert_not_called()


@pytest.mark.parametrize("fail_open", [False, True])
async def test_report_only_grader_never_repeats_or_inherits_tools(
    execute: AsyncMock, fail_open: bool
) -> None:
    config = _workflow(validator={"criteria": "OK?", "max_retries": 0})
    validate_workflow_config(config)
    grade = (
        RuntimeError("grader unavailable") if fail_open else _output(passed=False, issues=["no"])
    )
    execute.side_effect = [_output(result="updated"), grade]
    await WorkflowEngine(config, _provider()).run({})
    primary, grader = execute.await_args_list
    assert primary.kwargs["tools"] == ["local__update"]
    assert grader.kwargs["tools"] == [] and grader.kwargs["agent"].tools == []
    assert grader.kwargs["suppress_mcp_servers"] is True


async def test_tool_free_validator_can_still_correct(execute: AsyncMock) -> None:
    config = _workflow(tools=[], validator={"criteria": "OK?"})
    validate_workflow_config(config)
    execute.side_effect = [_output(result="a"), _output(passed=False, issues=["no"]), _output()]
    await WorkflowEngine(config, _provider()).run({})
    _, _, correction = execute.await_args_list
    assert correction.kwargs["tools"] == []
    assert "Validation feedback" in correction.kwargs["rendered_prompt"]


@pytest.mark.parametrize("kind", ["single", "parallel", "for_each"])
@pytest.mark.parametrize("pause", ["unavailable", "disconnect", "no-listener"])
async def test_unknown_tool_outcome_does_not_auto_resume(
    kind: str, pause: str, execute: AsyncMock
) -> None:
    config = _workflow(kind)
    dashboard = SimpleNamespace(
        has_connections=lambda: pause == "disconnect",
        disconnect_event=asyncio.Event(),
        resume_event=asyncio.Event(),
        kill_event=asyncio.Event(),
    )
    calls = 0
    emitter = WorkflowEventEmitter()
    signal = asyncio.Event()

    def disconnect(event: WorkflowEvent) -> None:
        if event.type == "agent_paused":
            asyncio.get_running_loop().call_soon(dashboard.disconnect_event.set)

    emitter.subscribe(disconnect)

    async def respond(**kwargs: Any) -> AgentOutput:
        nonlocal calls
        if kwargs["tools"]:
            assert kwargs["interrupt_signal"] is signal
            calls += 1
            if calls == 1:
                signal.set()
                return AgentOutput(content={"unknown": True}, raw_response="", partial=True)
        return _output(result="done")

    execute.side_effect = respond
    engine = WorkflowEngine(
        config,
        _provider(),
        interrupt_event=signal,
        web_dashboard=None if pause == "no-listener" else dashboard,  # type: ignore[arg-type]
        event_emitter=emitter,
        skip_gates=True,
    )
    with pytest.raises(InterruptError):
        await asyncio.wait_for(engine.run({}), timeout=3)
    assert calls == 1


@pytest.mark.parametrize("restart", ["fail", "rerun"])
async def test_failure_checkpoint_obeys_explicit_restart_policy(
    restart: str, tmp_path: Path, execute: AsyncMock
) -> None:
    config = _workflow(restart={"mode": restart})
    path = tmp_path / "workflow.yaml"
    path.write_text(config.model_dump_json(by_alias=True), encoding="utf-8")
    execute.side_effect = [RuntimeError("reply lost"), _output(result="retried")]
    with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
        engine = WorkflowEngine(config, _provider(), workflow_path=path)
        with pytest.raises(RuntimeError, match="reply lost"):
            await engine.run({})
        assert execute.await_count == 1 and engine._last_checkpoint_path is not None
        cp = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
        assert not cp.provider_resume_sessions and not cp.copilot_session_ids
        resumed = WorkflowEngine(config, _provider(), workflow_path=path)
        if restart == "fail":
            with pytest.raises(CheckpointError, match="restart.mode: fail"):
                await resumed.resume(cp.current_agent, checkpoint=cp)
            assert execute.await_count == 1
        else:
            await resumed.resume(cp.current_agent, checkpoint=cp)
            assert execute.await_count == 2
