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
from conductor.engine.guidance import GuidanceChannel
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


def _dashboard(*, connected: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        has_connections=lambda: connected,
        disconnect_event=asyncio.Event(),
        resume_event=asyncio.Event(),
        kill_event=asyncio.Event(),
    )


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
@pytest.mark.parametrize("pause", ["unavailable", "disconnect", "no-listener", "kill"])
async def test_unknown_tool_outcome_does_not_auto_resume(
    kind: str, pause: str, execute: AsyncMock
) -> None:
    config = _workflow(kind)
    dashboard = _dashboard(connected=pause in ("disconnect", "kill"))
    calls = 0
    emitter = WorkflowEventEmitter()
    signal = asyncio.Event()

    def stop(event: WorkflowEvent) -> None:
        if event.type == "agent_paused":
            if pause == "kill":
                engine.submit_guidance("Retry now")
                dashboard.kill_event.set()
            else:
                asyncio.get_running_loop().call_soon(dashboard.disconnect_event.set)

    emitter.subscribe(stop)

    async def respond(**kwargs: Any) -> AgentOutput:
        nonlocal calls
        if kwargs["tools"]:
            assert kwargs["interrupt_signal"] is signal
            calls += 1
            if calls == 1:
                engine.submit_guidance("Be concise")
                dashboard.resume_event.set()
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


@pytest.mark.parametrize("action", ["resume", "guidance", "tool-free"])
async def test_retry_preserves_queued_guidance(action: str, execute: AsyncMock) -> None:
    dashboard = _dashboard()
    emitter = WorkflowEventEmitter()
    signal = asyncio.Event()
    config = _workflow()
    if action == "tool-free":
        # An unrelated tool-bearing agent must not change ordinary pause semantics.
        worker = config.agents[0]
        config.agents.append(worker.model_copy(update={"name": "unrelated"}))
        config.agents[0] = worker.model_copy(update={"tools": []})
    engine = WorkflowEngine(
        config,
        _provider(),
        interrupt_event=signal,
        web_dashboard=dashboard,  # type: ignore[arg-type]
        event_emitter=emitter,
    )

    def decide(event: WorkflowEvent) -> None:
        if event.type == "agent_paused":
            if action == "resume":
                dashboard.resume_event.set()
            elif action == "guidance":
                engine.submit_guidance("Check first")

    async def respond(**kwargs: Any) -> AgentOutput:
        if execute.await_count == 1:
            engine.submit_guidance("Be concise")
            signal.set()
            return AgentOutput(content={}, raw_response="", partial=True)
        return _output(result="done")

    emitter.subscribe(decide)
    execute.side_effect = respond
    await asyncio.wait_for(engine.run({}), timeout=3)
    expected = ["Be concise"] + (["Check first"] if action == "guidance" else [])
    assert engine.context.user_guidance == expected
    assert execute.await_count == 2
    assert all(text in execute.await_args_list[1].kwargs["rendered_prompt"] for text in expected)


async def test_shared_guidance_authorizes_only_one_apple_retry() -> None:
    channel = GuidanceChannel()
    emitter = WorkflowEventEmitter()
    paused = 0

    def decide(event: WorkflowEvent) -> None:
        nonlocal paused
        if event.type == "agent_paused":
            paused += 1
            if paused == 2:
                channel.submit("Check first")

    emitter.subscribe(decide)
    dashboard = _dashboard()
    engines = [
        WorkflowEngine(
            _workflow(),
            _provider(),
            web_dashboard=dashboard,  # type: ignore[arg-type]
            event_emitter=emitter,
            _guidance_channel=channel,
        )
        for _ in range(2)
    ]
    for engine in engines:
        engine._enforce_apple_policy()
    results = await asyncio.wait_for(
        asyncio.gather(
            *(engine._resume_interrupted_step("worker") for engine in engines),
            return_exceptions=True,
        ),
        timeout=3,
    )
    assert results.count("worker") == 1
    assert sum(isinstance(result, InterruptError) for result in results) == 1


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
