"""Unit tests for pydantic-ai context compaction capability assembly.

These tests exercise the gating, tier-fallback, fail-open, and hysteresis
behavior of :mod:`conductor.providers._pydantic_ai.compaction` without
reaching a real LLM backend.  They use Pydantic AI's ``TestModel`` to drive
deterministic agent runs.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from unittest.mock import patch

import pytest
from pydantic_ai import Agent, RunContext
from pydantic_ai.capabilities import CompactionModelRequest, CompactionRequest
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.messages import (
    CompactionPart,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestContext, ModelRequestParameters
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RequestUsage, RunUsage, UsageLimits
from pydantic_ai_harness import compaction as sdk

from conductor.config.schema import AgentDef, ToolOutputConfig
from conductor.providers._pydantic_ai.agent_builder import build_agent
from conductor.providers._pydantic_ai.compaction import (
    CompactionConfig,
    _density_text_token_bound,
    _TieredCompaction,
    build_tiered_compaction,
)
from conductor.providers._pydantic_ai.compaction_window import resolve_compaction_plan


@pytest.fixture(autouse=True)
def _ensure_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide a dummy Anthropic API key so AnthropicModel construction succeeds."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")


def _make_config(
    *,
    trigger_tokens: int,
    target_tokens: int,
    window_tokens: int = 200_000,
    output_limit_tokens: int = 64_000,
    agent_name: str = "test-agent",
    model_name: str = "claude-3-5-sonnet-latest",
    event_callback: Any = None,
) -> CompactionConfig:
    """Build a CompactionConfig for tests with minimal boilerplate."""
    return CompactionConfig(
        window_tokens=window_tokens,
        window_source="test",
        output_limit_tokens=output_limit_tokens,
        output_limit_source="test",
        trigger_tokens=trigger_tokens,
        target_tokens=target_tokens,
        event_callback=event_callback,
        agent_name=agent_name,
        model_name=model_name,
    )


def _build_test_agent(
    *,
    output_type: type | None = None,
    custom_output_text: str | None = None,
    custom_output_args: dict[str, Any] | None = None,
    compaction: Any = None,
) -> Agent[Any, Any]:
    """Build a Pydantic AI agent backed by TestModel.

    Using TestModel avoids network calls. The agent is built with the default
    anthropic backend settings but with the test model passed directly, so
    ``build_agent`` does not need to resolve a real API key or model.
    """
    model = TestModel(
        custom_output_text=custom_output_text,
        custom_output_args=custom_output_args,
    )
    capabilities: list[Any] = []
    if compaction is not None:
        capabilities.append(build_tiered_compaction(compaction))
    return Agent(
        model=model,
        output_type=output_type or str,
        system_prompt="",
        name="test-agent",
        capabilities=capabilities,
    )


def _build_agent_fn_for_test(
    *,
    output_type: type | None = None,
    custom_output_text: str | None = None,
    custom_output_args: dict[str, Any] | None = None,
) -> Any:
    """Return a build_agent_fn closure that returns a TestModel-backed agent."""

    def build_agent_fn(
        toolsets: list[Any], *, max_parse_recovery_attempts: int, compaction: Any = None
    ) -> Any:
        return _build_test_agent(
            output_type=output_type,
            custom_output_text=custom_output_text,
            custom_output_args=custom_output_args,
            compaction=compaction,
        )

    return build_agent_fn


def _streaming_function_model(
    function: Callable[[list[ModelMessage], AgentInfo], Awaitable[ModelResponse]],
) -> FunctionModel:
    """Use the same model for streamed conversation calls and non-streamed summaries."""

    async def stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
        response = await function(messages, info)
        for part in response.parts:
            if isinstance(part, TextPart):
                yield part.content
            else:
                assert isinstance(part, ToolCallPart)
                yield {
                    0: DeltaToolCall(
                        name=part.tool_name,
                        json_args=part.args_as_json_str(),
                        tool_call_id=part.tool_call_id,
                    )
                }

    return FunctionModel(function=function, stream_function=stream)


def _history() -> list[ModelMessage]:
    """Leave a removable prefix before the protected twenty-message tail."""
    return [
        ModelRequest(parts=[UserPromptPart("original task")]),
        ModelResponse(parts=[TextPart("old " * 8_000)]),
        ModelRequest(parts=[UserPromptPart("earlier")]),
        ModelResponse(parts=[TextPart("ok")]),
        *[
            message
            for i in range(10)
            for message in (
                ModelRequest(parts=[UserPromptPart(f"turn {i}")]),
                ModelResponse(parts=[TextPart("ok")]),
            )
        ],
    ]


def _summaries(messages: list[ModelMessage]) -> list[str | None]:
    return [p.content for m in messages for p in m.parts if isinstance(p, CompactionPart)]


async def _compact(
    capability: _TieredCompaction, messages: list[ModelMessage], ctx: RunContext[None] | None = None
) -> list[ModelMessage]:
    """Drive the public hooks without running the conversation model."""
    model = TestModel(custom_output_text="summary")
    ctx = ctx or RunContext(deps=None, model=model, usage=RunUsage(), messages=messages)
    params = ModelRequestParameters()
    context = ModelRequestContext(
        model=model, model_settings=None, messages=messages, model_request_parameters=params
    )
    with patch.object(ctx, "request_compaction") as requested:
        prepared = await capability.prepare_model_request(ctx, context)
    assert prepared is context
    if not requested.called:
        return prepared.messages
    requested.assert_called_once_with(reason="threshold")
    request = CompactionRequest(
        reason="threshold",
        messages=prepared.messages,
        conversation_request=CompactionModelRequest(model=model, settings=None, parameters=params),
    )
    result = await capability.compact_history(ctx, request)
    return result.messages if result else prepared.messages


class TestThresholdGating:
    async def test_below_trigger_skips_compaction(self) -> None:
        # A small request must pass through without requesting a rewrite.
        capability = build_tiered_compaction(_make_config(trigger_tokens=10_000, target_tokens=500))
        messages: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart("hello")])]
        with patch.object(capability, "compact_history") as compact:
            assert await _compact(capability, messages) is messages
        compact.assert_not_called()

    async def test_above_trigger_invokes_inner(self) -> None:
        # Crossing the threshold requests one rewrite, keeping the task and last 20 messages.
        capability = build_tiered_compaction(_make_config(trigger_tokens=1_000, target_tokens=500))
        messages = _history()
        result = await _compact(capability, messages)
        assert _summaries(result) == ["summary"]
        assert result[1:] == [messages[0], *messages[-20:]]

    async def test_gate_measures_once_per_estimator(self) -> None:
        # Equality at the reserve trigger is safe; measure both scales with request parameters.
        cfg = _make_config(trigger_tokens=100, target_tokens=50)
        messages = _history()
        with patch.object(sdk, "estimate_context_tokens", return_value=100) as estimate:
            with patch.object(RunContext, "request_compaction") as requested:
                ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage())
                request = ModelRequestContext(
                    model=TestModel(),
                    model_settings=None,
                    messages=messages,
                    model_request_parameters=ModelRequestParameters(),
                )
                await build_tiered_compaction(cfg).prepare_model_request(ctx, request)
            requested.assert_not_called()
        assert estimate.call_count == 2
        for call in estimate.call_args_list:
            assert call.kwargs["model_request_parameters"] is request.model_request_parameters


class TestKnownWindowSafety:
    """Requirement: known context windows are hard pre-request boundaries."""

    @pytest.mark.asyncio
    async def test_token_dense_suffix_compacts_before_known_window_overflow(self) -> None:
        # Requirement: provider usage plus token-dense suffix growth must compact
        # before the next request can exceed the known context window — under the
        # thresholds the production resolver actually produces.
        events: list[tuple[str, dict[str, Any]]] = []
        plan = resolve_compaction_plan(window=200_000, output_limit=64_000, tool_buffer=15_000)
        assert plan.enabled and plan.trigger_tokens is not None and plan.target_tokens is not None
        cfg = _make_config(
            trigger_tokens=plan.trigger_tokens,
            target_tokens=plan.target_tokens,
            event_callback=lambda t, d: events.append((t, d)),
        )
        capability = build_tiered_compaction(cfg)
        # CJK text tokenizes near one token per character, so the primary
        # ~4-chars-per-token heuristic undercounts the suffix by ~4x: the primary
        # estimate stays below the trigger while the real request is past the
        # known window.
        messages: list[Any] = [
            ModelResponse(
                parts=[TextPart(content="compaction complete")],
                usage=RequestUsage(input_tokens=74_499, output_tokens=0),
            )
        ]
        for index in range(30):
            messages.append(
                ModelRequest(parts=[UserPromptPart(content=f"turn-{index}-" + "日本" * 2_098)])
            )
        primary_before = sdk.estimate_context_tokens(messages, lambda text: len(text) // 4)
        density_before = sdk.estimate_context_tokens(messages, _density_text_token_bound)
        # The scenario must isolate the window guard: primary below the trigger,
        # density-calibrated estimate at or above the window.
        assert primary_before <= plan.trigger_tokens < density_before
        assert density_before >= cfg.window_tokens

        result = await _compact(capability, messages)
        assert len(result) < len(messages)
        density_after = sdk.estimate_context_tokens(result, _density_text_token_bound)
        assert density_after < cfg.window_tokens, (
            "compaction must bring the density-calibrated estimate back under the known window"
        )

        start = [d for t, d in events if t == "agent_compaction_start"]
        complete = [d for t, d in events if t == "agent_compaction_complete"]
        assert len(start) == 1 and len(complete) == 1
        assert start[0]["trigger_reason"] == "window_guard"
        assert start[0]["density_tokens"] == density_before
        # tokens_before stays on the primary token scale — the density value is
        # a gate input, never token telemetry.
        assert start[0]["tokens_before"] == primary_before
        # A healthy summary or a deliberate trim is not a failed tier.
        assert complete[0]["degraded_tiers"] == []
        assert complete[0]["degraded_estimators"] == []
        assert complete[0]["still_over_window"] is False

    @pytest.mark.parametrize("payload", ["日本" * 100_001, "x" * 80_000], ids=["dense", "ascii"])
    async def test_estimator_failure_skips_only_this_request(
        self, payload: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        # An unavailable primary estimate must never authorize a density-only rewrite.
        events: list[tuple[str, dict[str, Any]]] = []
        cfg = _make_config(
            trigger_tokens=121_000,
            target_tokens=110_000,
            event_callback=lambda t, d: events.append((t, d)),
        )
        capability = build_tiered_compaction(cfg)
        messages: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart(payload)])]
        with patch.object(sdk, "estimate_context_tokens", side_effect=RuntimeError("primary lost")):
            assert await _compact(capability, messages) is messages
        assert "primary lost" in caplog.text
        assert [t for t, _ in events] == ["agent_compaction_skipped"]
        assert events[0][1]["reason"] == "estimate_unavailable"
        await _compact(capability, [ModelRequest(parts=[UserPromptPart("日本" * 100_001)])])
        assert events[1][1]["trigger_reason"] == "window_guard"
        assert events[2][1]["still_over_window"] is True

    @pytest.mark.asyncio
    async def test_ordinary_prose_below_trigger_is_not_compacted(self) -> None:
        # Requirement: ordinary prose well below the trigger must neither compact
        # nor emit compaction events — the density-calibrated guard fires only on
        # genuinely token-dense content, never on a history that is merely large.
        events: list[tuple[str, dict[str, Any]]] = []
        plan = resolve_compaction_plan(window=200_000, output_limit=64_000, tool_buffer=15_000)
        assert plan.enabled and plan.trigger_tokens is not None and plan.target_tokens is not None
        cfg = _make_config(
            trigger_tokens=plan.trigger_tokens,
            target_tokens=plan.target_tokens,
            event_callback=lambda t, d: events.append((t, d)),
        )
        capability = build_tiered_compaction(cfg)
        prose = "The quick brown fox jumps over the lazy dog and then writes a "
        messages: list[ModelMessage] = [
            ModelRequest(parts=[UserPromptPart(content=(prose * 70)[:4_000])]) for _ in range(50)
        ]  # 200,000 characters ~= 50,000 real tokens
        assert await _compact(capability, messages) is messages
        assert not events

    @pytest.mark.asyncio
    async def test_window_guard_fires_at_exact_window_boundary(self) -> None:
        # Requirement: the guard comparison is inclusive — a density estimate
        # exactly equal to the known window must trip it.
        events: list[tuple[str, dict[str, Any]]] = []
        cfg = _make_config(
            trigger_tokens=121_000,
            target_tokens=110_000,
            event_callback=lambda t, d: events.append((t, d)),
        )
        capability = build_tiered_compaction(cfg)
        exact: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart("日本" * 100_000)])]
        result = await _compact(capability, exact)

        start = [d for t, d in events if t == "agent_compaction_start"]
        assert len(start) == 1
        assert start[0]["trigger_reason"] == "window_guard"
        assert start[0]["density_tokens"] == 200_000
        assert result == exact

        events.clear()
        below: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart("日" * 199_999)])]
        assert await _compact(capability, below) is below
        assert not events


class TestDensityTextTokenBound:
    """Requirement: the density bound escalates only for genuinely dense text."""

    def test_cjk_text_counts_one_token_per_character(self) -> None:
        # CJK tokenizes near one token per character, which the ~4-chars-per-token
        # heuristic undercounts by ~4x — the case the window guard exists for.
        assert _density_text_token_bound("日本語" * 1_000) == 3_000

    def test_whitespace_poor_ascii_counts_two_chars_per_token(self) -> None:
        # base64/hex/minified blobs tokenize near 1.5-2 characters per token.
        assert _density_text_token_bound("a" * 10_000) == 5_001

    def test_ordinary_prose_matches_primary_heuristic(self) -> None:
        # Ordinary text must not be escalated: the bound stays the chars/4
        # heuristic so the guard never fires on a history that is merely large.
        prose = "The quick brown fox jumps over the lazy dog and then writes a "
        assert _density_text_token_bound(prose * 70) == len(prose * 70) // 4

    def test_empty_text_is_zero(self) -> None:
        assert _density_text_token_bound("") == 0

    @pytest.mark.asyncio
    async def test_density_estimate_counts_cjk_characters_not_heuristic(self) -> None:
        # The harness-anchored density estimate must apply the density bound to
        # message text, not the ~4-chars heuristic.
        events: list[tuple[str, dict[str, Any]]] = []
        cfg = _make_config(
            trigger_tokens=2_000,
            target_tokens=500,
            window_tokens=3_000,
            event_callback=lambda t, d: events.append((t, d)),
        )
        messages: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart("日本語" * 1_000)])]
        await _compact(build_tiered_compaction(cfg), messages)
        assert events[0][1]["density_tokens"] == 3_000
        assert events[0][1]["tokens_before"] == 750


class TestEstimatorFailureBranches:
    async def test_shared_estimator_failure_emits_skipped_event_without_latch(self) -> None:
        # Both public estimates can lose the same text collector. Retry on the next request.
        events: list[tuple[str, dict[str, Any]]] = []
        cfg = _make_config(
            trigger_tokens=1_000,
            target_tokens=500,
            event_callback=lambda t, d: events.append((t, d)),
        )
        capability = build_tiered_compaction(cfg)
        messages = _history()
        error = RuntimeError("collector unavailable")
        with (
            patch.object(sdk, "estimate_context_tokens", side_effect=error),
            patch.object(sdk, "estimate_token_count", side_effect=error),
        ):
            assert await _compact(capability, messages) is messages
        assert [t for t, _ in events] == ["agent_compaction_skipped"]
        assert events[0][1]["reason"] == "estimate_unavailable"
        assert _summaries(await _compact(capability, messages)) == ["summary"]
        assert events[-1][1]["degraded_estimators"] == []

    async def test_density_failure_compacts_on_primary_and_reports_degradation(self) -> None:
        # Losing density alone leaves the primary gate armed, without latching degradation.
        events: list[tuple[str, dict[str, Any]]] = []
        cfg = _make_config(
            trigger_tokens=1_000,
            target_tokens=500,
            event_callback=lambda t, d: events.append((t, d)),
        )
        capability = build_tiered_compaction(cfg)
        messages = _history()
        with patch.object(
            sdk, "estimate_context_tokens", side_effect=[8_100, RuntimeError("dense")]
        ):
            result = await _compact(capability, messages)
        assert len(result) < len(messages)
        assert events[0][1]["tokens_before"] == 8_100
        complete = [d for t, d in events if t == "agent_compaction_complete"]
        assert len(complete) == 1
        assert complete[0]["errored"] is False
        assert complete[0]["degraded_estimators"] == ["density"]
        events.clear()
        assert _summaries(await _compact(capability, messages)) == ["summary"]
        assert events[-1][1]["degraded_estimators"] == []


class TestTierFallback:
    async def test_clear_failure_still_reaches_summarizer(self) -> None:
        # A failed cleanup must leave the original prefix available to the next tier.
        events: list[tuple[str, dict[str, Any]]] = []
        cfg = _make_config(
            trigger_tokens=1_000,
            target_tokens=500,
            event_callback=lambda t, d: events.append((t, d)),
        )
        with patch.object(
            sdk.ClearToolResults, "compact_history", side_effect=RuntimeError("boom")
        ):
            result = await _compact(build_tiered_compaction(cfg), _history())
        assert _summaries(result) == ["summary"]
        assert events[-1][1]["degraded_tiers"] == ["clear_tool_results"]

    async def test_summarizer_failure_still_reaches_sliding_window(self) -> None:
        # A raised handler error must leave the full task and exactly the protected tail.
        cfg = _make_config(trigger_tokens=1_000, target_tokens=500)
        messages = _history()
        with patch.object(
            sdk.SummarizingCompaction, "compact_history", side_effect=RuntimeError("boom")
        ) as summary:
            result = await _compact(build_tiered_compaction(cfg), messages)
        summary.assert_awaited_once()
        assert result[1:] == [messages[0], *messages[-20:]]
        assert len(result) < len(messages)


class TestSummarizerUsageLimits:
    """Requirement: the summarizer's nested run lives under the parent run's limits."""

    async def test_summarizer_runs_after_fifty_parent_requests(self) -> None:
        # The nested run inherits the 200-request limit rather than stopping at 50.
        cfg = _make_config(trigger_tokens=1_000, target_tokens=500)
        agent = Agent(
            TestModel(custom_output_text="done"),
            deps_type=type(None),
            capabilities=[build_tiered_compaction(cfg)],
        )
        run = await agent.run(
            "continue",
            message_history=_history(),
            usage=RunUsage(requests=50),
            usage_limits=UsageLimits(request_limit=200),
        )
        assert run.usage.requests == 52  # One summary and one conversation request.
        assert _summaries(run.all_messages()) == ["done"]
        assert len(run.all_messages()) < len(_history()) + 2

    @pytest.mark.parametrize("spent", [198, 200])
    async def test_summarizer_refused_when_parent_budget_is_exhausted(self, spent: int) -> None:
        # Reserve the pending turn and follow-up. Declining is not a failed summary.
        events: list[tuple[str, dict[str, Any]]] = []
        cfg = _make_config(
            trigger_tokens=1_000,
            target_tokens=500,
            event_callback=lambda t, d: events.append((t, d)),
        )
        ctx = RunContext(
            deps=None,
            model=TestModel(),
            usage=RunUsage(requests=spent),
            usage_limits=UsageLimits(request_limit=200),
        )
        messages = _history()
        result = await _compact(build_tiered_compaction(cfg), messages, ctx)
        assert ctx.usage.requests == spent
        assert result[1:] == [messages[0], *messages[-20:]]
        assert events[-1][1]["degraded_tiers"] == []
        assert events[-1][1]["errored"] is False

    async def test_second_summarization_receives_previous_summary_once(self) -> None:
        # Incremental summaries replace their predecessor and use it as a single anchor.
        recorded_prompts: list[str] = []
        summaries = ["ANCHOR-SUMMARY-ALPHA cycle one decisions", "BRAVO-SUMMARY updated state"]

        def lookup() -> str:
            return "unused"

        async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if info.function_tools:
                return ModelResponse(parts=[TextPart("done")])
            prompt = messages[-1].parts[-1]
            assert isinstance(prompt, UserPromptPart) and isinstance(prompt.content, str)
            recorded_prompts.append(prompt.content)
            return ModelResponse(parts=[TextPart(summaries[len(recorded_prompts) - 1])])

        cfg = _make_config(trigger_tokens=1_000, target_tokens=500)
        agent = Agent(
            FunctionModel(respond),
            deps_type=type(None),
            tools=[lookup],
            capabilities=[build_tiered_compaction(cfg)],
        )
        first = await agent.run("continue", message_history=_history())
        assert first.usage.requests == 2
        assert _summaries(first.all_messages()) == [summaries[0]]
        assert "<previous-summary>" not in recorded_prompts[0]

        history = first.all_messages()
        for i in range(10):
            history.append(ModelRequest(parts=[UserPromptPart(f"cycle two turn {i} " + "x" * 800)]))
        history.extend(_history()[-20:])
        second = await agent.run("continue", message_history=history)
        assert second.usage.requests == 2
        assert len(recorded_prompts) == 2
        second_prompt = recorded_prompts[1]
        assert second_prompt.count(summaries[0]) == 1
        assert f"<previous-summary>\n{summaries[0]}\n</previous-summary>" in second_prompt
        assert "cycle two turn 0" in second_prompt
        assert "cycle two turn 9" in second_prompt
        assert _summaries(second.all_messages()) == [summaries[1]]


class TestFailOpen:
    async def test_outer_failure_returns_request_context(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Unexpected strategy failures must be logged and preserve the original history.
        capability = build_tiered_compaction(_make_config(trigger_tokens=100, target_tokens=50))
        messages = _history()
        with patch.object(capability, "_choose", side_effect=RuntimeError("strategy bug")):
            assert await _compact(capability, messages) is messages
        assert "strategy bug" in caplog.text


class TestToolCallPairing:
    async def test_clear_tool_results_keeps_recent_pairs(self) -> None:
        # Clear old results only; retain all pair IDs and the last three results verbatim.
        cfg = _make_config(trigger_tokens=1_000, target_tokens=500)
        messages: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart("task")])]
        calls = [ToolCallPart(f"tool_{i}", {"i": i}) for i in range(5)]
        for i, call in enumerate(calls):
            text = "old " * 2_000 if i < 2 else f"result {i}"
            messages.extend(
                [
                    ModelResponse(parts=[call]),
                    ModelRequest(parts=[ToolReturnPart(call.tool_name, text, call.tool_call_id)]),
                ]
            )
        result = await _compact(build_tiered_compaction(cfg), messages)
        parts = [p for m in result for p in m.parts]
        assert [p for p in parts if isinstance(p, ToolCallPart)] == calls
        returns = [p for p in parts if isinstance(p, ToolReturnPart)]
        assert [p.tool_call_id for p in returns] == [c.tool_call_id for c in calls]
        assert [p.tool_name for p in returns] == [c.tool_name for c in calls]
        assert all(p.content != "old " * 2_000 for p in returns[:2])
        assert [p.content for p in returns[2:]] == ["result 2", "result 3", "result 4"]


class TestHysteresis:
    async def test_no_immediate_re_compaction(self) -> None:
        # A successful rewrite below target must not retrigger on the next request.
        events: list[str] = []
        cfg = _make_config(
            trigger_tokens=1_000, target_tokens=500, event_callback=lambda t, d: events.append(t)
        )
        capability = build_tiered_compaction(cfg)
        result = await _compact(capability, _history())
        assert _summaries(result) == ["summary"]
        assert await _compact(capability, result) is result
        assert events == ["agent_compaction_start", "agent_compaction_complete"]


class TestBuildAgentWiring:
    """Requirement: build_agent accepts compaction and attaches capabilities."""

    def test_build_agent_attaches_capability(self) -> None:
        """When ``compaction`` is passed, ``build_agent`` should construct an
        Agent whose root capability contains the compaction handler."""
        agent_def = AgentDef(
            name="wired",
            prompt="hello",
            timeout_seconds=None,
            max_session_seconds=None,
            max_agent_iterations=None,
        )
        cfg = _make_config(trigger_tokens=10, target_tokens=5)
        capability_class = type(build_tiered_compaction(cfg))

        pydantic_agent = build_agent(
            agent=agent_def,
            system_prompt="system",
            rendered_prompt="user",
            backend="anthropic",
            compaction=cfg,
        )

        root = pydantic_agent.root_capability
        assert any(isinstance(c, capability_class) for c in root.capabilities)

    def test_build_agent_tiered_compaction_construction_failure_fails_open(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """If ``build_tiered_compaction`` raises during ``build_agent``, the agent
        must still be constructed and run without compaction, and an errored
        ``agent_compaction_complete`` event must be emitted."""
        events: list[tuple[str, dict[str, Any]]] = []

        def callback(event_type: str, data: dict[str, Any]) -> None:
            events.append((event_type, data))

        cfg = _make_config(trigger_tokens=10, target_tokens=5, event_callback=callback)
        agent_def = AgentDef(
            name="fails-open",
            prompt="hi",
            timeout_seconds=None,
            max_session_seconds=None,
            max_agent_iterations=None,
        )

        with (
            caplog.at_level("WARNING", logger="conductor.providers._pydantic_ai.agent_builder"),
            patch(
                "conductor.providers._pydantic_ai.agent_builder.build_tiered_compaction",
                side_effect=RuntimeError("constructor exploded"),
            ) as mock_build,
        ):
            pydantic_agent = build_agent(
                agent=agent_def,
                system_prompt="system",
                rendered_prompt="user",
                backend="anthropic",
                compaction=cfg,
            )
            mock_build.assert_called_once_with(cfg)

        assert pydantic_agent.root_capability is not None
        capability_class = type(
            build_tiered_compaction(_make_config(trigger_tokens=1, target_tokens=1))
        )
        assert not any(
            isinstance(c, capability_class) for c in pydantic_agent.root_capability.capabilities
        )

        complete_events = [e for e in events if e[0] == "agent_compaction_complete"]
        assert len(complete_events) == 1
        payload = complete_events[0][1]
        assert payload["errored"] is True
        assert payload["error_type"] == "RuntimeError"
        assert payload["message"] == "constructor exploded"

        assert any(
            "Failed to build tiered compaction capability for agent fails-open" in record.message
            for record in caplog.records
        )

    def test_build_agent_without_compaction_has_no_capabilities(self) -> None:
        """When ``compaction`` is omitted, the Agent should have no extra
        capabilities attached beyond the defaults added by pydantic-ai."""
        agent_def = AgentDef(
            name="plain",
            prompt="hello",
            timeout_seconds=None,
            max_session_seconds=None,
            max_agent_iterations=None,
        )
        cfg = _make_config(trigger_tokens=10, target_tokens=5)
        capability_class = type(build_tiered_compaction(cfg))

        pydantic_agent = build_agent(
            agent=agent_def,
            system_prompt="system",
            rendered_prompt="user",
            backend="anthropic",
        )

        assert not any(
            isinstance(c, capability_class) for c in pydantic_agent.root_capability.capabilities
        )


class TestRunnerCallbackClosure:
    """Requirement: runner passes intercepting_callback into build_agent_fn."""

    @pytest.mark.asyncio
    async def test_callback_reaches_compaction_config(self) -> None:
        """``run_agent_pipeline`` must pass the per-execute callback through to
        ``build_agent_fn`` so the compaction handler can close over it."""
        from conductor.providers._pydantic_ai.retry import RetryConfig
        from conductor.providers._pydantic_ai.runner import run_agent_pipeline

        captured: dict[str, Any] = {}

        def fake_event_callback(event_type: str, data: dict[str, Any]) -> None:
            pass

        def fake_build_agent_fn(
            toolsets: list[Any], *, max_parse_recovery_attempts: int, compaction: Any = None
        ) -> Any:
            captured["compaction"] = compaction
            captured["event_callback"] = compaction.event_callback if compaction else None
            return Agent(TestModel(), output_type=str)

        agent_def = AgentDef(
            name="callback-test",
            prompt="hello",
            timeout_seconds=None,
            max_session_seconds=None,
            max_agent_iterations=None,
        )
        retry_cfg = RetryConfig(
            max_attempts=1,
            base_delay=0.0,
            max_delay=0.0,
            jitter=False,
            backoff="exponential",
            retry_on=None,
            max_parse_recovery_attempts=0,
        )

        cfg = _make_config(trigger_tokens=10, target_tokens=5, event_callback=fake_event_callback)
        _ = await run_agent_pipeline(
            agent=agent_def,
            rendered_prompt="hi",
            mcp_manager=None,
            tools=None,
            tool_output_config=ToolOutputConfig(),
            retry_config=retry_cfg,
            interrupt_signal=None,
            event_callback=fake_event_callback,
            max_agent_iterations=3,
            max_session_seconds=None,
            default_model="claude-3-5-sonnet-latest",
            retry_history=[],
            build_agent_fn=fake_build_agent_fn,
            compaction=cfg,
        )

        assert captured["compaction"] is cfg
        assert captured["event_callback"] is fake_event_callback


class TestEventEmission:
    """Requirement: compaction lifecycle events flow through the callback."""

    @pytest.mark.asyncio
    async def test_emits_start_and_complete_when_compacting(self) -> None:
        """A request above the trigger must emit ``agent_compaction_start`` and
        a success-shaped ``agent_compaction_complete`` with the exact payload keys."""
        events: list[tuple[str, dict[str, Any]]] = []

        def callback(event_type: str, data: dict[str, Any]) -> None:
            events.append((event_type, data))

        cfg = _make_config(
            trigger_tokens=1_000,
            target_tokens=500,
            event_callback=callback,
            window_tokens=200_000,
            output_limit_tokens=32_000,
        )
        capability = build_tiered_compaction(cfg)

        messages = _history()
        result = await _compact(capability, messages)
        assert len(result) < len(messages)
        types = [e[0] for e in events]
        assert "agent_compaction_start" in types
        assert "agent_compaction_complete" in types

        start = events[types.index("agent_compaction_start")][1]
        expected_start_keys = {
            "agent_name",
            "strategy",
            "model",
            "context_window",
            "context_window_source",
            "output_limit",
            "output_limit_source",
            "trigger_tokens",
            "target_tokens",
            "messages_before",
            "tokens_before",
            "trigger_reason",
            "density_tokens",
        }
        assert set(start.keys()) == expected_start_keys
        assert start["agent_name"] == cfg.agent_name
        assert start["strategy"] == "tiered"
        assert start["model"] == cfg.model_name
        assert start["context_window"] == cfg.window_tokens
        assert start["context_window_source"] == cfg.window_source
        assert start["output_limit"] == cfg.output_limit_tokens
        assert start["output_limit_source"] == cfg.output_limit_source
        assert start["trigger_tokens"] == cfg.trigger_tokens
        assert start["target_tokens"] == cfg.target_tokens
        assert start["messages_before"] == len(messages)
        assert start["tokens_before"] > cfg.trigger_tokens
        assert start["trigger_reason"] == "trigger"
        assert isinstance(start["density_tokens"], int)
        assert start["density_tokens"] < cfg.window_tokens

        complete = events[types.index("agent_compaction_complete")][1]
        expected_complete_keys = {
            "agent_name",
            "strategy",
            "model",
            "context_window",
            "context_window_source",
            "messages_before",
            "messages_after",
            "tokens_before",
            "tokens_after",
            "tokens_saved",
            "elapsed",
            "errored",
            "degraded_tiers",
            "still_over_trigger",
            "degraded_estimators",
            "still_over_window",
        }
        assert set(complete.keys()) == expected_complete_keys
        assert complete["errored"] is False
        assert complete["degraded_tiers"] == []
        assert complete["messages_after"] == len(result)
        assert complete["degraded_estimators"] == []
        assert complete["still_over_window"] is False
        assert complete["agent_name"] == cfg.agent_name
        assert complete["strategy"] == "tiered"
        assert complete["model"] == cfg.model_name
        assert complete["context_window"] == cfg.window_tokens
        assert complete["context_window_source"] == cfg.window_source
        assert complete["tokens_before"] >= complete["tokens_after"]
        assert complete["tokens_saved"] == max(
            0, complete["tokens_before"] - complete["tokens_after"]
        )

    @pytest.mark.asyncio
    async def test_start_emitted_before_inner_strategy_runs(self) -> None:
        """Requirement: ``agent_compaction_start`` is emitted before the inner
        compaction strategy runs, and the complete event carries the real
        elapsed time of the strategy call (not a hardcoded zero)."""
        events: list[tuple[str, dict[str, Any]]] = []

        def callback(event_type: str, data: dict[str, Any]) -> None:
            events.append((event_type, data))

        cfg = _make_config(trigger_tokens=1_000, target_tokens=500, event_callback=callback)
        capability = build_tiered_compaction(cfg)

        async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            events.append(("summary", {}))
            return ModelResponse(parts=[TextPart("summary")])

        agent = Agent(FunctionModel(respond), deps_type=type(None), capabilities=[capability])
        await agent.run("continue", message_history=_history())

        types = [e[0] for e in events]
        start_index = types.index("agent_compaction_start")
        complete_index = types.index("agent_compaction_complete")
        assert start_index < complete_index
        assert start_index < types.index("summary") < complete_index
        complete = events[complete_index][1]
        assert complete["elapsed"] > 0

    @pytest.mark.asyncio
    async def test_no_events_when_below_trigger(self) -> None:
        """A request below the trigger must not emit any compaction lifecycle
        events because compaction never runs."""
        events: list[tuple[str, dict[str, Any]]] = []

        def callback(event_type: str, data: dict[str, Any]) -> None:
            events.append((event_type, data))

        cfg = _make_config(trigger_tokens=10_000, target_tokens=5_000, event_callback=callback)
        capability = build_tiered_compaction(cfg)

        messages: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart("hi")])]
        assert await _compact(capability, messages) is messages
        assert not events

    @pytest.mark.asyncio
    async def test_outer_failure_emits_errored_complete_and_latches(self) -> None:
        """An outer failure emits an errored complete event and disables further
        compaction attempts for this execution."""
        events: list[tuple[str, dict[str, Any]]] = []

        def callback(event_type: str, data: dict[str, Any]) -> None:
            events.append((event_type, data))

        cfg = _make_config(
            trigger_tokens=10,
            target_tokens=5,
            event_callback=callback,
            window_tokens=128_000,
            output_limit_tokens=64_000,
        )
        capability = build_tiered_compaction(cfg)

        messages = _history()
        with patch.object(capability, "_choose", side_effect=RuntimeError("boom")) as choose:
            assert await _compact(capability, messages) is messages
            assert await _compact(capability, messages) is messages
        choose.assert_awaited_once()

        complete = [e[1] for e in events if e[0] == "agent_compaction_complete"]
        assert len(complete) == 1, "expected exactly one errored complete event"
        errored = complete[0]
        expected_errored_keys = {
            "agent_name",
            "strategy",
            "model",
            "errored",
            "error_type",
            "message",
            "context_window",
            "context_window_source",
        }
        assert set(errored.keys()) == expected_errored_keys
        assert errored["errored"] is True
        assert errored["error_type"] == "RuntimeError"
        assert errored["agent_name"] == cfg.agent_name
        assert errored["strategy"] == "tiered"
        assert errored["model"] == cfg.model_name
        assert errored["context_window"] == cfg.window_tokens
        assert errored["context_window_source"] == cfg.window_source
        assert errored["message"] == "boom"

    @pytest.mark.asyncio
    async def test_non_final_tier_failure_emits_success_complete_no_latch(self) -> None:
        """When a non-final tier fails but the sliding-window tier still
        compacts the history, the complete event is success-shaped and the
        disable latch is NOT engaged."""
        events: list[tuple[str, dict[str, Any]]] = []

        def callback(event_type: str, data: dict[str, Any]) -> None:
            events.append((event_type, data))

        cfg = _make_config(trigger_tokens=1_000, target_tokens=500, event_callback=callback)
        capability = build_tiered_compaction(cfg)

        async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if not info.function_tools:
                raise UnexpectedModelBehavior("summary unavailable")
            return ModelResponse(parts=[TextPart("done")])

        def lookup() -> str:
            return "unused"

        agent = Agent(
            FunctionModel(respond), deps_type=type(None), tools=[lookup], capabilities=[capability]
        )
        run = await agent.run("continue", message_history=_history())
        assert run.output == "done"
        assert len(run.all_messages()) < len(_history())
        complete = [e[1] for e in events if e[0] == "agent_compaction_complete"]
        assert len(complete) == 1
        assert complete[0]["errored"] is False
        assert "error_type" not in complete[0]
        # A recovered tier failure is named in the event payload.
        assert complete[0]["degraded_tiers"] == ["summarizing"]

        # A subsequent request above the trigger should still compact (latch off).
        events.clear()
        assert _summaries(await _compact(capability, _history())) == ["summary"]
        assert events[-1][1]["degraded_tiers"] == []

    @pytest.mark.asyncio
    async def test_telemetry_failure_keeps_compacted_result_without_latch(self) -> None:
        # When the after-estimate raises, the
        # compacted result is still returned, no errored event is emitted, the
        # latch stays off, and a subsequent above-trigger request compacts.
        events: list[tuple[str, dict[str, Any]]] = []

        def callback(event_type: str, data: dict[str, Any]) -> None:
            events.append((event_type, data))

        cfg = _make_config(trigger_tokens=1_000, target_tokens=500, event_callback=callback)
        capability = build_tiered_compaction(cfg)

        # Fail only the post-rewrite measurement, after the strategy has chosen a result.
        choose = capability._choose
        with patch.object(sdk, "estimate_token_count", wraps=sdk.estimate_token_count) as count:

            async def fail_after_choice(*args: Any) -> Any:
                result = await choose(*args)
                count.side_effect = RuntimeError("telemetry exploded")
                return result

            with patch.object(capability, "_choose", side_effect=fail_after_choice):
                result = await _compact(capability, _history())
            assert count.call_count > 0
        assert _summaries(result) == ["summary"]
        assert not any(d.get("errored") for _, d in events)
        events.clear()
        assert _summaries(await _compact(capability, _history())) == ["summary"]
        assert events[-1][0] == "agent_compaction_complete"

    @pytest.mark.asyncio
    async def test_tokens_saved_positive_with_surviving_usage_anchor(self) -> None:
        # With a usage-carrying ModelResponse in the
        # retained tail, tokens_saved on the complete event is positive
        # (the anchored estimator's overestimate is compensated).
        events: list[tuple[str, dict[str, Any]]] = []

        def callback(event_type: str, data: dict[str, Any]) -> None:
            events.append((event_type, data))

        cfg = _make_config(trigger_tokens=100, target_tokens=50, event_callback=callback)
        capability = build_tiered_compaction(cfg)

        old_large = ModelRequest(parts=[UserPromptPart(content="z" * 400_000)])
        # The anchor's usage reports the full pre-compaction request size, so
        # the before-estimate is anchored above the trigger while the tier
        # escalation can genuinely reclaim the old large message.
        anchor_response = ModelResponse(
            parts=[TextPart(content="ok")],
            usage=RequestUsage(input_tokens=100_500, output_tokens=10),
        )
        filler = [ModelRequest(parts=[UserPromptPart(content=f"turn {i:03d}")]) for i in range(30)]
        recent_request = ModelRequest(parts=[UserPromptPart(content="latest")])
        messages: list[ModelMessage] = [
            ModelRequest(parts=[UserPromptPart("task")]),
            old_large,
            *filler,
            anchor_response,
            recent_request,
        ]
        result = await _compact(capability, messages)
        assert len(result) < len(messages)
        assert anchor_response in result
        complete = [e[1] for e in events if e[0] == "agent_compaction_complete"]
        assert len(complete) == 1
        assert complete[0]["errored"] is False
        assert complete[0]["tokens_saved"] > 0
        assert complete[0]["tokens_after"] < complete[0]["tokens_before"]

    @pytest.mark.asyncio
    async def test_still_over_trigger_flagged_when_compaction_cannot_reach(self) -> None:
        # When all applicable tiers fail and the estimate stays
        # above the trigger, the complete event flags still_over_trigger.
        events: list[tuple[str, dict[str, Any]]] = []

        def callback(event_type: str, data: dict[str, Any]) -> None:
            events.append((event_type, data))

        cfg = _make_config(trigger_tokens=100, target_tokens=50, event_callback=callback)
        capability = build_tiered_compaction(cfg)

        # Without a safe cutoff, summarizing could lose the task and must not run.
        messages = _history()
        error = RuntimeError("tier boom")
        with (
            patch.object(sdk.ClearToolResults, "compact_history", side_effect=error),
            patch.object(sdk.SlidingWindowCompaction, "compact_history", side_effect=error),
            patch.object(sdk.SummarizingCompaction, "compact_history") as summary,
        ):
            assert await _compact(capability, messages) is messages
        complete = [e[1] for e in events if e[0] == "agent_compaction_complete"]
        assert len(complete) == 1
        assert complete[0]["errored"] is False
        assert complete[0]["still_over_trigger"] is True
        summary.assert_not_called()
        assert complete[0]["degraded_tiers"] == ["clear_tool_results", "sliding_window"]

    @pytest.mark.asyncio
    async def test_concurrent_stacks_share_no_state(self) -> None:
        # Two concurrently built stacks share neither the
        # disable latch nor the event callback.
        events_a: list[str] = []
        events_b: list[str] = []
        stack_a, stack_b = [
            build_tiered_compaction(
                _make_config(
                    trigger_tokens=1_000,
                    target_tokens=500,
                    agent_name=name,
                    event_callback=lambda t, d, log=log: log.append(d["agent_name"]),
                )
            )
            for name, log in (("a", events_a), ("b", events_b))
        ]
        messages = _history()
        with patch.object(stack_a, "_choose", side_effect=RuntimeError("boom")):
            assert await _compact(stack_a, messages) is messages
        assert await _compact(stack_a, messages) is messages
        assert _summaries(await _compact(stack_b, messages)) == ["summary"]
        assert events_a == ["a", "a"]
        assert events_b == ["b", "b"]


class TestProviderIntegration:
    """Requirement: claude/openai execute() resolves compaction and emits config."""

    @pytest.mark.asyncio
    async def test_claude_execute_emits_compaction_config(self) -> None:
        """ClaudeProvider.execute() must emit exactly one ``agent_compaction_config``
        event per execution with the full payload."""
        from conductor.providers.claude import ClaudeProvider

        events: list[tuple[str, dict[str, Any]]] = []

        def callback(event_type: str, data: dict[str, Any]) -> None:
            events.append((event_type, data))

        provider = ClaudeProvider(api_key="test-key")
        with (
            patch.object(provider, "_get_mcp_manager_for_cwd", return_value=None),
            patch(
                "conductor.providers._pydantic_ai.agent_builder.build_agent",
                return_value=Agent(TestModel(custom_output_text="hello"), output_type=str),
            ) as mock_build_agent,
            patch(
                "conductor.providers._pydantic_ai.compaction_window.resolve_compaction_window",
                return_value=MockResolution(tokens=128_000, source="fallback"),
            ),
            patch(
                "conductor.providers._pydantic_ai.compaction_window.resolve_output_limit",
                return_value=MockResolution(tokens=64_000, source="default"),
            ),
        ):
            agent = AgentDef(
                name="cfg-test",
                prompt="hi",
                model="test",
                timeout_seconds=None,
                max_session_seconds=None,
                max_agent_iterations=None,
            )
            output = await provider.execute(agent, {}, "hi", event_callback=callback)

        assert output.content == {"result": "hello"}
        config_events = [e for e in events if e[0] == "agent_compaction_config"]
        assert len(config_events) == 1
        payload = config_events[0][1]
        expected_keys = {
            "agent_name",
            "model",
            "context_window",
            "context_window_source",
            "output_limit",
            "output_limit_source",
            "enabled",
            "disabled_reason",
            "trigger_tokens",
            "target_tokens",
            "tool_buffer",
            "effective_tool_buffer",
        }
        assert set(payload.keys()) == expected_keys
        assert payload["agent_name"] == "cfg-test"
        assert payload["enabled"] is True
        assert payload["disabled_reason"] is None
        assert payload["context_window"] == 128_000
        assert payload["output_limit"] == 64_000
        assert mock_build_agent.call_args.kwargs["compaction"] is not None

    @pytest.mark.asyncio
    async def test_openai_execute_emits_compaction_config(self) -> None:
        """OpenAIProvider.execute() must emit exactly one ``agent_compaction_config``
        event per execution with the full payload."""
        from conductor.providers.openai import OpenAIProvider

        events: list[tuple[str, dict[str, Any]]] = []

        def callback(event_type: str, data: dict[str, Any]) -> None:
            events.append((event_type, data))

        provider = OpenAIProvider(api_key="test-key")
        with (
            patch.object(provider, "_get_mcp_manager_for_cwd", return_value=None),
            patch(
                "conductor.providers._pydantic_ai.agent_builder.build_agent",
                return_value=Agent(TestModel(custom_output_text="hello"), output_type=str),
            ) as mock_build_agent,
            patch(
                "conductor.providers._pydantic_ai.compaction_window.resolve_compaction_window",
                return_value=MockResolution(tokens=128_000, source="fallback"),
            ),
            patch(
                "conductor.providers._pydantic_ai.compaction_window.resolve_output_limit",
                return_value=MockResolution(tokens=64_000, source="default"),
            ),
        ):
            agent = AgentDef(
                name="cfg-test",
                prompt="hi",
                model="test",
                timeout_seconds=None,
                max_session_seconds=None,
                max_agent_iterations=None,
            )
            output = await provider.execute(agent, {}, "hi", event_callback=callback)

        assert output.content == {"result": "hello"}
        config_events = [e for e in events if e[0] == "agent_compaction_config"]
        assert len(config_events) == 1
        payload = config_events[0][1]
        expected_keys = {
            "agent_name",
            "model",
            "context_window",
            "context_window_source",
            "output_limit",
            "output_limit_source",
            "enabled",
            "disabled_reason",
            "trigger_tokens",
            "target_tokens",
            "tool_buffer",
            "effective_tool_buffer",
        }
        assert set(payload.keys()) == expected_keys
        assert payload["agent_name"] == "cfg-test"
        assert payload["enabled"] is True
        assert payload["disabled_reason"] is None
        assert payload["context_window"] == 128_000
        assert payload["output_limit"] == 64_000
        assert mock_build_agent.call_args.kwargs["compaction"] is not None


class MockResolution:
    """Tiny stand-in for WindowResolution / OutputLimitResolution."""

    def __init__(self, tokens: int, source: str) -> None:
        self.tokens = tokens
        self.source = source


class TestMultiTurnCompaction:
    """Requirement: a long TestModel run crosses the trigger and compacts."""

    async def test_continuation_replaces_the_previous_summary(self) -> None:
        # A continuation can merge the summary and task. Only the latest decision
        # must survive and become the next incremental summarization input.

        prompts: list[str] = []
        decisions = ["decision-1 " + "old " * 3_200, "decision-2", "decision-3"]
        cfg = _make_config(trigger_tokens=8_000, target_tokens=5_000)

        def lookup() -> str:
            return "unused"

        async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if info.function_tools:
                return ModelResponse(parts=[TextPart("done")])
            prompt = messages[-1].parts[-1]
            assert isinstance(prompt, UserPromptPart) and isinstance(prompt.content, str)
            prompts.append(prompt.content)
            return ModelResponse(parts=[TextPart(decisions[len(prompts) - 1])])

        history: list[ModelMessage] = [
            ModelRequest(parts=[SystemPromptPart("rules"), UserPromptPart("original task")])
        ]
        # On the second pass only a replacement fits, not both summaries.
        for decision, old_size in zip(decisions, (8_000, 3_600, 8_000), strict=True):
            for i in range(15):
                response = ModelResponse(parts=[TextPart("old " * old_size if i == 0 else "ok")])
                if i == 14:
                    response.usage = RequestUsage(input_tokens=9_500)
                history.extend([ModelRequest(parts=[UserPromptPart(f"turn {i}")]), response])
            agent = Agent(
                FunctionModel(respond),
                deps_type=type(None),
                tools=[lookup],
                capabilities=[build_tiered_compaction(cfg)],
            )
            run = await agent.run("continue", message_history=history)
            history = run.all_messages()
            parts = [p for m in history for p in m.parts]
            systems = [p.content for p in parts if isinstance(p, SystemPromptPart)]
            assert systems.count("rules") == 1
            assert (
                sum(isinstance(p, UserPromptPart) and p.content == "original task" for p in parts)
                == 1
            )
            assert systems == ["rules"]
            assert _summaries(history) == [decision.strip()]
        assert len(prompts) == 3
        assert prompts[2].count("decision-2") == 1
        assert "decision-1" not in prompts[2]

    @pytest.mark.parametrize(
        ("scenario", "window", "estimator_failure"),
        [
            ("cleanup", 10_000, False),
            ("summary", 10_000, False),
            ("summary", 12_000, False),
            ("cleanup", 10_000, True),
            ("summary", 10_000, True),
            ("compressed", 10_000, False),
            ("compressed", 12_000, False),
            ("dense-prefix", 10_000, False),
            ("unmeasured", 10_000, False),
            ("parallel", 10_000, False),
        ],
    )
    async def test_next_step_uses_compacted_history(
        self, scenario: str, window: int, estimator_failure: bool
    ) -> None:
        # A retained usage anchor must not force another tier after sufficient cleanup
        # or summarization. The next tool step and continuation must see the same rewrite.

        requests: list[list[ModelMessage]] = []
        large_tool_result = scenario == "cleanup"
        events: list[tuple[str, dict[str, Any]]] = []
        cfg = _make_config(
            window_tokens=window,
            trigger_tokens=8_000,
            target_tokens=5_000,
            output_limit_tokens=1_000,
            event_callback=lambda t, d: events.append((t, d)),
        )

        def lookup() -> str:
            return "next result"

        async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if not info.function_tools:
                return ModelResponse(parts=[TextPart("saved decision")])
            requests.append(list(messages))
            response = ModelResponse(
                parts=[ToolCallPart("lookup", {}) if len(requests) == 1 else TextPart("done")]
            )
            if estimator_failure and len(requests) == 1:
                response.usage = RequestUsage(input_tokens=9_500)
            if scenario == "unmeasured":
                response.usage = RequestUsage(unmeasured_requests=1)
            return response

        history: list[ModelMessage] = [
            ModelRequest(parts=[SystemPromptPart("rules"), UserPromptPart("original task")])
        ]
        large = "old " * (4_000 if scenario == "dense-prefix" else 8_000)
        for i in range(14):
            call = ToolCallPart("lookup", {})
            response = ModelResponse(
                parts=[TextPart(large), call] if i == 0 and not large_tool_result else [call]
            )
            result = large if i == 0 and large_tool_result else "small"
            if i == 0 and scenario == "dense-prefix":
                # The reported prefix already includes this result. Crediting its removal
                # at the dense suffix rate would stop after cleanup and lose the summary.
                result = "日" * 6_000
            if i == 10 and scenario == "compressed":
                # The raw retained text exceeds target, but the measured prefix
                # minus the discarded text leaves enough room for the summary.
                response = ModelResponse(parts=[TextPart("kept " * 4_100), call])
            history.extend(
                [
                    response,
                    ModelRequest(parts=[ToolReturnPart("lookup", result, call.tool_call_id)]),
                ]
            )

        # Only the last three parallel results are protected. Counting the first
        # two twice would skip the summary required by the retained dense text.
        outputs = ["new " * 600]
        if scenario == "parallel":
            outputs = ["drop " * 5_600, "b", "c", "d", "日" * 2_000]
        calls = [ToolCallPart("lookup", {}) for _ in outputs]
        history.append(
            ModelResponse(parts=calls, usage=RequestUsage(input_tokens=9_500, output_tokens=20))
        )
        history.append(
            ModelRequest(
                parts=[
                    ToolReturnPart("lookup", text, c.tool_call_id)
                    for c, text in zip(calls, outputs, strict=True)
                ]
            )
        )

        agent = Agent(
            FunctionModel(respond),
            deps_type=type(None),
            tools=[lookup],
            capabilities=[build_tiered_compaction(cfg)],
        )
        if estimator_failure:
            # #745: skip only the failed step. The next tool result must trigger a fresh
            # measurement and commit the rewrite to both the request and continuation.
            estimate = sdk.estimate_context_tokens

            prepared: list[ModelMessage] = []

            def fail_first(messages: list[ModelMessage], *args: Any, **kwargs: Any) -> int:
                if not requests:
                    prepared.extend(messages)
                    raise RuntimeError("text collection failed")
                return estimate(messages, *args, **kwargs)

            with patch.object(sdk, "estimate_context_tokens", side_effect=fail_first):
                run = await agent.run(None, message_history=history)
            assert [t for t, _ in events] == [
                "agent_compaction_skipped",
                "agent_compaction_start",
                "agent_compaction_complete",
            ]
            assert events[0][1]["reason"] == "estimate_unavailable"
            assert requests[0] == prepared
            assert [m.parts for m in prepared] == [m.parts for m in history]
        else:
            run = await agent.run(None, message_history=history)

        assert run.usage.requests == (2 if large_tool_result else 3)
        assert len(requests) == 2
        if scenario == "unmeasured":
            # A new capability using all_messages() must ignore stale usage
            # without changing the last measured response's billing counters.
            resumed = Agent(
                FunctionModel(respond),
                deps_type=type(None),
                tools=[lookup],
                capabilities=[build_tiered_compaction(cfg)],
            )
            await resumed.run("continue", message_history=run.all_messages())
            assert len(requests) == 3
            assert [
                m.usage.input_tokens
                for m in requests[-1]
                if isinstance(m, ModelResponse) and m.usage.input_tokens
            ] == [9_500]
        for messages in [*requests[int(estimator_failure) :], run.all_messages()]:
            parts = [part for message in messages for part in message.parts]
            assert sum(isinstance(p, SystemPromptPart) and p.content == "rules" for p in parts) == 1
            assert any(
                isinstance(p, UserPromptPart) and p.content == "original task" for p in parts
            )
            assert not any(
                isinstance(p, (TextPart, ToolReturnPart)) and p.content == large for p in parts
            )
            if not large_tool_result:
                assert _summaries(messages) == ["saved decision"]
            if scenario == "parallel":
                results = [p.content for p in parts if isinstance(p, ToolReturnPart)]
                assert "日" * 2_000 in results
                assert "drop " * 5_600 not in results
        complete = [d for t, d in events if t == "agent_compaction_complete"]
        assert [d["still_over_window"] for d in complete] == [False]
        assert complete[0]["degraded_estimators"] == []

    async def test_preserved_task_alone_is_not_summarized(self) -> None:
        # With only the retained task before the protected tail, a summary cannot
        # remove any history and must not consume another request slot.
        ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage())
        cfg = _make_config(trigger_tokens=100, target_tokens=50)
        messages: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart("keep " * 500)])]
        messages.extend(ModelRequest(parts=[UserPromptPart(f"turn {i}")]) for i in range(20))
        assert await _compact(build_tiered_compaction(cfg), messages, ctx) is messages
        assert ctx.usage.requests == 0

    @pytest.mark.parametrize("large_task", [True, False], ids=["large-task", "large-results"])
    async def test_reserve_pressure_preserves_tool_budget(self, large_task: bool) -> None:
        # The retained task or recent results exceed the target. After the tail
        # fills up, discarded summaries must not displace any of the 15 requests.

        cfg = _make_config(
            window_tokens=20_000,
            trigger_tokens=11_000,
            target_tokens=10_000,
            output_limit_tokens=4_000,
        )
        steps = 0

        def lookup() -> str:
            nonlocal steps
            steps += 1
            return "small" if large_task else "data " * 3_200

        async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if not info.function_tools:
                return ModelResponse(parts=[TextPart("summary")])
            return ModelResponse(
                parts=[ToolCallPart("lookup", {}) if steps < 14 else TextPart("done")],
                usage=RequestUsage(input_tokens=12_500, output_tokens=20),
            )

        agent = Agent(
            FunctionModel(respond),
            deps_type=type(None),
            tools=[lookup],
            capabilities=[build_tiered_compaction(cfg)],
        )
        task = "task " * 9_600 if large_task else "task"
        result = await agent.run(task, usage_limits=UsageLimits(request_limit=15))
        assert result.output == "done"
        assert result.usage.requests == 15

    async def test_guard_does_not_pay_for_a_summary_that_cannot_fit(self) -> None:
        # A dense result in the protected tail can exceed the target by itself.
        # Keep the task and tool pair, but do not spend a request on a doomed summary.
        ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage())
        cfg = _make_config(window_tokens=10_000, trigger_tokens=8_000, target_tokens=5_000)
        task = ModelRequest(parts=[UserPromptPart("original task")])
        call = ToolCallPart("lookup", {})
        response = ModelResponse(parts=[call], usage=RequestUsage(input_tokens=4_000))
        latest = ModelRequest(parts=[ToolReturnPart("lookup", "日" * 6_000, call.tool_call_id)])
        history: list[ModelMessage] = [
            task,
            *[ModelRequest(parts=[UserPromptPart("old " * 120)]) for _ in range(30)],
        ]
        result = await _compact(build_tiered_compaction(cfg), [*history, response, latest], ctx)
        assert ctx.usage.requests == 0
        assert task in result
        assert result[-2:] == [response, latest]
        assert len(result) < len(history)

    @pytest.mark.asyncio
    async def test_multi_turn_run_compacts_and_completes(self) -> None:
        """A large prompt makes the first request exceed the trigger; the run
        still completes with a valid result."""
        from conductor.providers._pydantic_ai.retry import RetryConfig
        from conductor.providers._pydantic_ai.runner import run_agent_pipeline

        events: list[tuple[str, dict[str, Any]]] = []

        def callback(event_type: str, data: dict[str, Any]) -> None:
            events.append((event_type, data))

        agent_def = AgentDef(
            name="multi",
            prompt="go",
            model="test",
            timeout_seconds=None,
            max_session_seconds=None,
            max_agent_iterations=None,
        )
        retry_cfg = RetryConfig(
            max_attempts=1,
            base_delay=0.0,
            max_delay=0.0,
            jitter=False,
            backoff="exponential",
            retry_on=None,
            max_parse_recovery_attempts=0,
        )
        cfg = _make_config(
            trigger_tokens=8_000,
            target_tokens=4_000,
            event_callback=callback,
        )
        large_prompt = "x" * 40_000

        output = await run_agent_pipeline(
            agent=agent_def,
            rendered_prompt=large_prompt,
            mcp_manager=None,
            tools=None,
            tool_output_config=ToolOutputConfig(),
            retry_config=retry_cfg,
            interrupt_signal=None,
            event_callback=callback,
            max_agent_iterations=10,
            max_session_seconds=None,
            default_model="test",
            retry_history=[],
            build_agent_fn=_build_agent_fn_for_test(custom_output_text="done"),
            compaction=cfg,
        )

        assert output.content == {"result": "done"}
        assert any(e[0] == "agent_compaction_start" for e in events)
        assert any(e[0] == "agent_compaction_complete" for e in events)

    @pytest.mark.asyncio
    async def test_interrupt_after_compaction(self) -> None:
        """Setting the interrupt signal after compaction must still yield a
        partial result without crashing."""
        import asyncio

        from conductor.providers._pydantic_ai.retry import RetryConfig
        from conductor.providers._pydantic_ai.runner import run_agent_pipeline

        agent_def = AgentDef(
            name="interrupt",
            prompt="go",
            model="test",
            timeout_seconds=None,
            max_session_seconds=None,
            max_agent_iterations=None,
        )
        interrupt = asyncio.Event()
        interrupt.set()

        retry_cfg = RetryConfig(
            max_attempts=1,
            base_delay=0.0,
            max_delay=0.0,
            jitter=False,
            backoff="exponential",
            retry_on=None,
            max_parse_recovery_attempts=0,
        )
        cfg = _make_config(
            trigger_tokens=10,
            target_tokens=5,
        )

        output = await run_agent_pipeline(
            agent=agent_def,
            rendered_prompt="go",
            mcp_manager=None,
            tools=None,
            tool_output_config=ToolOutputConfig(),
            retry_config=retry_cfg,
            interrupt_signal=interrupt,
            event_callback=None,
            max_agent_iterations=10,
            max_session_seconds=None,
            default_model="test",
            retry_history=[],
            build_agent_fn=_build_agent_fn_for_test(custom_output_text="partial"),
            compaction=cfg,
        )

        assert output.partial is True

    @pytest.mark.asyncio
    async def test_parse_recovery_after_compaction(self) -> None:
        """A malformed first response with history above the trigger must still
        reach parse recovery and eventually produce valid structured output.

        ``FunctionModel`` returns an invalid response first, then a valid one,
        exercising the recovery path inside the runner without real API calls.
        """
        from pydantic import BaseModel

        from conductor.config.schema import OutputField
        from conductor.providers._pydantic_ai.retry import RetryConfig
        from conductor.providers._pydantic_ai.runner import run_agent_pipeline

        class AnswerModel(BaseModel):
            answer: str

        agent_def = AgentDef(
            name="recovery",
            prompt="answer",
            model="test",
            timeout_seconds=None,
            max_session_seconds=None,
            max_agent_iterations=None,
            output={"answer": OutputField(type="string")},
        )
        retry_cfg = RetryConfig(
            max_attempts=1,
            base_delay=0.0,
            max_delay=0.0,
            jitter=False,
            backoff="exponential",
            retry_on=None,
            max_parse_recovery_attempts=2,
        )
        cfg = _make_config(trigger_tokens=10, target_tokens=5)
        large_prompt = "x" * 40_000

        call_count: list[int] = [0]

        async def _model_func(messages: list[Any], info: Any) -> Any:
            from pydantic_ai.messages import ModelResponse, TextPart

            call_count[0] += 1
            if call_count[0] == 1:
                # First response is not valid JSON for AnswerModel, forcing parse
                # recovery to append a correction prompt and call the model again.
                return ModelResponse(parts=[TextPart(content="not json")])
            return ModelResponse(parts=[TextPart(content='{"answer": "Paris"}')])

        def build_agent_fn(
            toolsets: list[Any], *, max_parse_recovery_attempts: int, compaction: Any = None
        ) -> Any:
            capabilities: list[Any] = []
            if compaction is not None:
                capabilities.append(build_tiered_compaction(compaction))
            return Agent(
                model=_streaming_function_model(_model_func),
                output_type=AnswerModel,
                system_prompt="",
                name="test-agent",
                capabilities=capabilities,
            )

        output = await run_agent_pipeline(
            agent=agent_def,
            rendered_prompt=large_prompt,
            mcp_manager=None,
            tools=None,
            tool_output_config=ToolOutputConfig(),
            retry_config=retry_cfg,
            interrupt_signal=None,
            event_callback=None,
            max_agent_iterations=5,
            max_session_seconds=None,
            default_model="test",
            retry_history=[],
            build_agent_fn=build_agent_fn,
            compaction=cfg,
        )

        assert output.content == {"answer": "Paris"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("oversized", [False, True])
    async def test_usage_limits_interaction(self, oversized: bool) -> None:
        """A compaction summary consumes one request-limit slot.

        A run whose normal agentic loop needs two model requests (tool call,
        then answer) uses three requests when compaction fires once, because the
        summarization tier performs an internal model call that shares the same
        usage budget.
        """
        from conductor.providers._pydantic_ai.retry import RetryConfig
        from conductor.providers._pydantic_ai.runner import run_agent_pipeline

        agent_def = AgentDef(
            name="limits",
            prompt="go",
            model="test",
            timeout_seconds=None,
            max_session_seconds=None,
            max_agent_iterations=None,
        )
        retry_cfg = RetryConfig(
            max_attempts=1,
            base_delay=0.0,
            max_delay=0.0,
            jitter=False,
            backoff="exponential",
            retry_on=None,
            max_parse_recovery_attempts=0,
        )
        cfg = _make_config(trigger_tokens=1_000, target_tokens=500)
        steps = 0

        def lookup() -> str:
            nonlocal steps
            steps += 1
            return "ok"

        async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if not info.function_tools:
                # Even a summary that exceeds the target must be billed exactly once.
                return ModelResponse(
                    parts=[TextPart("summary " * 500 if oversized else "summary")],
                    usage=RequestUsage(input_tokens=8100, output_tokens=1000 if oversized else 2),
                )
            return ModelResponse(
                parts=[ToolCallPart("lookup", {}) if not steps else TextPart("done")]
            )

        def build_agent_fn(
            toolsets: list[Any], *, max_parse_recovery_attempts: int, compaction: CompactionConfig
        ) -> Agent[None, str]:
            return Agent(
                _streaming_function_model(respond),
                tools=[lookup],
                deps_type=type(None),
                capabilities=[build_tiered_compaction(compaction)],
            )

        output = await run_agent_pipeline(
            agent=agent_def,
            rendered_prompt="continue",
            message_history=_history(),
            mcp_manager=None,
            tools=None,
            tool_output_config=ToolOutputConfig(),
            retry_config=retry_cfg,
            interrupt_signal=None,
            event_callback=None,
            max_agent_iterations=10,
            max_session_seconds=None,
            default_model="test",
            retry_history=[],
            build_agent_fn=build_agent_fn,
            compaction=cfg,
        )

        assert output.content == {"result": "done"}
        assert steps == 1
        history = output.raw_response.all_messages()
        if oversized:
            assert [p.kind for m in history for p in m.parts if isinstance(p, CompactionPart)] == [
                "truncation"
            ]
        else:
            assert _summaries(history) == ["summary"]
        # FunctionModel estimates streamed usage itself. Only the two conversation
        # responses appear in history; the summary is billed separately.
        tool, answer = [m.usage for m in history if isinstance(m, ModelResponse)][-2:]
        assert output.input_tokens == tool.input_tokens + answer.input_tokens + 8100
        summary_tokens = 1000 if oversized else 2
        assert output.output_tokens == tool.output_tokens + answer.output_tokens + summary_tokens
        assert output.last_call_input_tokens == answer.input_tokens
        assert output.raw_response.usage.requests == 3, (
            "compaction summary must consume one request"
        )
