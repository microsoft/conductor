"""Compaction across runs and near the parent's request limit."""

import logging

import pytest
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelRateLimitError
from pydantic_ai.messages import (
    CompactionPart,
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.profiles import ModelProfile
from pydantic_ai.usage import RequestUsage, RunUsage, UsageLimits

from conductor.providers._pydantic_ai.compaction import build_tiered_compaction
from tests.test_providers.test_pydantic_ai_compaction import _history, _make_config, _summaries


def lookup() -> str:
    return "found"


@pytest.mark.parametrize("reason", ["budget", "rate_limit", "oversized", "no_room"])
async def test_continuation_falls_back_to_last_fitting_summary(reason: str) -> None:
    # A failed replacement must not erase a fitting decision or duplicate the original task.
    seen: list[list[ModelMessage]] = []
    decision = "keep the blue route" + (" with details" * 100 if reason == "no_room" else "")

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if info.function_tools:
            seen.append(list(messages))
            return ModelResponse(parts=[TextPart("done")])
        if not seen:
            return ModelResponse(parts=[TextPart(decision)])
        if reason == "rate_limit":
            raise ModelRateLimitError("test", "slow down")
        return ModelResponse(
            parts=[TextPart("replacement " * 500)],
            usage=RequestUsage(input_tokens=8100, output_tokens=1500),
        )

    def agent(target: int) -> Agent[None, str]:
        cfg = _make_config(trigger_tokens=1_000, target_tokens=target)
        return Agent(
            FunctionModel(respond),
            deps_type=type(None),
            tools=[lookup],
            capabilities=[build_tiered_compaction(cfg)],
        )

    first = await agent(500).run("continue", message_history=_history())
    assert _summaries(first.all_messages()) == [decision]
    history = first.all_messages() + _history()[1:]
    spent = 198 if reason in {"budget", "no_room"} else 0
    result = await agent(100 if reason == "no_room" else 500).run(
        "continue",
        message_history=history,
        usage=RunUsage(requests=spent),
        usage_limits=UsageLimits(request_limit=200),
    )
    assert len(seen) == 2
    for messages in (seen[-1], result.all_messages()):
        parts = [p for m in messages for p in m.parts]
        prompts = [p.content for p in parts if isinstance(p, UserPromptPart)]
        assert prompts.count("original task") == 1
        (active,) = [p for p in parts if isinstance(p, CompactionPart)]
        if reason == "no_room":
            assert active.kind == "truncation"
        else:
            assert active.kind == "summary" and active.content == decision
    if reason == "budget":
        assert result.usage.requests == 199
    if reason == "oversized":
        assert result.usage.requests == 2
        assert result.usage.output_tokens == result.response.usage.output_tokens + 1500


@pytest.mark.parametrize("spent", [196, 197])
@pytest.mark.parametrize("chunked", [False, True])
async def test_summary_reserves_tool_follow_up(spent: int, chunked: bool) -> None:
    # Neither a retry nor another transcript chunk may take the tool follow-up's slot.
    attempts = 0
    turns = 0

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal attempts, turns
        if info.function_tools:
            turns += 1
            part = ToolCallPart("lookup", {}) if turns == 1 else TextPart("done")
        else:
            attempts += 1
            part = TextPart("   " if attempts == 1 and not chunked else "recovered")
        return ModelResponse(parts=[part], usage=RequestUsage(input_tokens=30, output_tokens=2))

    history = _history()
    if chunked:
        history[1] = ModelResponse(parts=[TextPart("old " * 16_000)])
        history[3] = ModelResponse(parts=[TextPart("more " * 9_000)])
    cfg = _make_config(trigger_tokens=1_000, target_tokens=500)
    agent = Agent(
        FunctionModel(respond, profile=ModelProfile(context_window=32_768)),
        deps_type=type(None),
        tools=[lookup],
        capabilities=[build_tiered_compaction(cfg)],
    )
    result = await agent.run(
        "continue",
        message_history=history,
        usage=RunUsage(requests=spent),
        usage_limits=UsageLimits(request_limit=200),
    )
    assert result.output == "done" and turns == 2
    assert attempts == 198 - spent
    assert result.usage.requests == 200
    assert result.usage.output_tokens == (attempts + turns) * 2
    if spent == 197:
        parts = [p for m in result.all_messages() for p in m.parts]
        assert [p.kind for p in parts if isinstance(p, CompactionPart)] == ["truncation"]
    else:
        assert _summaries(result.all_messages()) == ["recovered"]


async def test_nested_summary_error_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    # Harness handles API errors internally. Report the cause once, not on a later refusal.
    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if not info.function_tools:
            raise ModelRateLimitError("test", "slow down")
        return ModelResponse(parts=[TextPart("done")])

    cfg = _make_config(trigger_tokens=1_000, target_tokens=500)
    agent = Agent(
        FunctionModel(respond),
        deps_type=type(None),
        tools=[lookup],
        capabilities=[build_tiered_compaction(cfg)],
    )
    with caplog.at_level(logging.WARNING):
        for limit in (200, 2):
            run = await agent.run(
                "continue",
                message_history=_history(),
                usage_limits=UsageLimits(request_limit=limit),
            )
            assert run.output == "done"
    (warning,) = [r for r in caplog.records if r.name == build_tiered_compaction.__module__]
    assert cfg.agent_name in warning.message and cfg.model_name in warning.message
    assert warning.exc_info and isinstance(warning.exc_info[1], ModelRateLimitError)
    assert warning.exc_info[2] is not None
