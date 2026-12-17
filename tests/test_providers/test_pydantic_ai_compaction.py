"""Unit tests for pydantic-ai context compaction capability assembly.

These tests exercise the gating, tier-fallback, fail-open, and hysteresis
behavior of :mod:`conductor.providers._pydantic_ai.compaction` without
reaching a real LLM backend.  They use Pydantic AI's ``TestModel`` to drive
deterministic agent runs.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RequestUsage

from conductor.config.schema import AgentDef
from conductor.providers._pydantic_ai.agent_builder import build_agent
from conductor.providers._pydantic_ai.compaction import (
    CompactionConfig,
    _density_text_token_bound,
    _estimate_context_tokens,
    _estimate_context_tokens_density,
    _FailOpenCompactionWrapper,
    _TierWrapper,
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
    function: Any,
) -> Any:
    """Wrap a synchronous/async model function for both request and stream paths.

    Pydantic AI's ``Agent.run`` may call ``request_stream`` depending on build
    options, so a ``FunctionModel`` needs a ``stream_function`` that yields the
    same content as deltas.
    """
    from collections.abc import AsyncIterator

    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import DeltaToolCall, FunctionModel

    async def _stream_function(messages: list[Any], info: Any) -> AsyncIterator[Any]:  # type: ignore[return-type]
        if asyncio.iscoroutinefunction(function):
            response = await function(messages, info)
        else:
            response = function(messages, info)
        if isinstance(response, ModelResponse):
            for part in response.parts:
                if isinstance(part, TextPart):
                    yield part.content
                elif isinstance(part, ToolCallPart):
                    yield DeltaToolCall(
                        name=part.tool_name,
                        json_args=part.args_as_json_str(),
                        tool_call_id=part.tool_call_id,
                    )
                else:
                    yield part
        else:
            yield response

    return FunctionModel(function=function, stream_function=_stream_function)


def _build_agent_fn_with_tool_call(
    *,
    output_type: type | None = None,
    summarizer_keep_messages: int | None = None,
) -> Any:
    """Return a build_agent_fn closure that returns a FunctionModel-backed agent.

    The model returns a tool call on its first request and a text answer on the
    second. This lets tests exercise multi-request runs and usage-limit
    accounting without calling a real API.

    Args:
        output_type: Optional output type for the agent.
        summarizer_keep_messages: When set, overrides the default
            ``keep_messages=20`` on the summarizing compaction tier so
            summarization fires even on a short message history.
    """
    from pydantic_ai.tools import Tool

    def noop_tool() -> str:
        return "ok"

    call_count: list[int] = [0]

    async def _model_func(messages: list[Any], info: Any) -> Any:
        from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

        call_count[0] += 1
        has_tools = bool(getattr(info, "function_tools", None))
        if call_count[0] == 1 and has_tools:
            return ModelResponse(parts=[ToolCallPart(tool_name="noop_tool", args={})])
        return ModelResponse(parts=[TextPart(content="done")])

    def build_agent_fn(
        toolsets: list[Any], *, max_parse_recovery_attempts: int, compaction: Any = None
    ) -> Any:
        capabilities: list[Any] = []
        if compaction is not None:
            if summarizer_keep_messages is not None:
                # Rebuild the tiered stack with a low keep_messages so the
                # summarizer fires on the short test history.
                capabilities.append(
                    _build_tiered_compaction_with_keep(compaction, summarizer_keep_messages)
                )
            else:
                capabilities.append(build_tiered_compaction(compaction))
        agent = Agent(
            model=_streaming_function_model(_model_func),
            output_type=output_type or str,
            system_prompt="",
            name="test-agent",
            tools=[Tool(noop_tool)],
            capabilities=capabilities,
        )
        return agent

    return build_agent_fn


def _build_tiered_compaction_with_keep(config: Any, keep_messages: int) -> Any:
    """Build the tiered compaction stack with a custom summarizer keep_messages."""
    from pydantic_ai_harness.compaction import (  # type: ignore[import-not-found]
        ClearToolResults,
        SlidingWindowCompaction,
        SummarizingCompaction,
        TieredCompaction,
    )

    clear_tier = _TierWrapper(
        ClearToolResults(max_messages=1, keep_pairs=3),
        tier_name="clear_tool_results",
    )
    summarize_tier = _TierWrapper(
        SummarizingCompaction(max_messages=1, keep_messages=keep_messages, model=None),
        tier_name="summarizing",
    )
    slide_tier = _TierWrapper(
        SlidingWindowCompaction(max_messages=1, keep_messages=20),
        tier_name="sliding_window",
    )

    tiered = TieredCompaction(
        tiers=[clear_tier, summarize_tier, slide_tier],
        target_tokens=config.target_tokens,
        tokenizer=None,
    )

    return _FailOpenCompactionWrapper(
        tiered,
        config=config,
        tier_wrappers=[clear_tier, summarize_tier, slide_tier],
    )


def _request_context_with_messages(messages: Any) -> Any:
    """Build a minimal ModelRequestContext around ``messages``."""
    from pydantic_ai.models import ModelRequestContext, ModelRequestParameters

    return ModelRequestContext(
        model=None,  # type: ignore[arg-type]
        model_settings=None,
        messages=messages,
        model_request_parameters=ModelRequestParameters(),
    )


def _make_run_context() -> Any:
    """Return a minimal RunContext usable by harness compaction tiers."""
    from pydantic_ai._run_context import RunContext
    from pydantic_ai.models.test import TestModel
    from pydantic_ai.usage import RunUsage

    return RunContext(
        deps=None,
        model=TestModel(),
        usage=RunUsage(),
        messages=[],
    )


class TestThresholdGating:
    """Requirement: the wrapper gate compacts only above the trigger."""

    @pytest.mark.asyncio
    async def test_below_trigger_skips_compaction(self) -> None:
        # Requirement: a below-trigger estimate returns the request context
        # unchanged and never delegates to the inner strategy.
        inner = AsyncMock()
        cfg = _make_config(trigger_tokens=10_000, target_tokens=5_000)
        capability = _FailOpenCompactionWrapper(inner, config=cfg)

        request_context = _request_context_with_messages(
            [ModelRequest(parts=[UserPromptPart(content="hello")])]
        )
        result = await capability.before_model_request(_make_run_context(), request_context)  # type: ignore[arg-type]

        assert result is request_context
        assert len(result.messages) == 1
        inner.before_model_request.assert_not_called()

    @pytest.mark.asyncio
    async def test_above_trigger_invokes_inner(self) -> None:
        # Requirement: an above-trigger estimate delegates to the inner
        # compaction strategy exactly once.
        inner = AsyncMock()
        compacted_messages = [ModelRequest(parts=[UserPromptPart(content="compacted")])]
        compacted_context = _request_context_with_messages(compacted_messages)
        inner.before_model_request = AsyncMock(return_value=compacted_context)

        cfg = _make_config(trigger_tokens=10, target_tokens=5)
        capability = _FailOpenCompactionWrapper(inner, config=cfg)

        request_context = _request_context_with_messages(
            [ModelRequest(parts=[UserPromptPart(content="x" * 50_000)])]
        )
        result = await capability.before_model_request(_make_run_context(), request_context)  # type: ignore[arg-type]

        inner.before_model_request.assert_called_once()
        assert result.messages == compacted_messages

    @pytest.mark.asyncio
    async def test_gate_measures_once_via_wrapper_estimate(self) -> None:
        # Requirement: the gate decision is driven by the wrapper's own
        # token estimate — patching it below the trigger must skip the inner
        # strategy (a removed gate fails this test).
        cfg = _make_config(trigger_tokens=10, target_tokens=5)
        capability = build_tiered_compaction(cfg)

        request_context = _request_context_with_messages(
            [ModelRequest(parts=[UserPromptPart(content="x" * 50_000)])]
        )
        with patch(
            "conductor.providers._pydantic_ai.compaction._estimate_context_tokens",
            new=AsyncMock(return_value=5),
        ):
            result = await capability.before_model_request(_make_run_context(), request_context)  # type: ignore[arg-type]

        assert result is request_context
        assert len(result.messages) == 1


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
        request_context = _request_context_with_messages(messages)

        from pydantic_ai.models import ModelRequestParameters

        primary_before = await _estimate_context_tokens(messages, ModelRequestParameters())
        density_before = await _estimate_context_tokens_density(messages, ModelRequestParameters())
        # The scenario must isolate the window guard: primary below the trigger,
        # density-calibrated estimate at or above the window.
        assert primary_before <= plan.trigger_tokens < density_before
        assert density_before >= cfg.window_tokens

        result = await capability.before_model_request(_make_run_context(), request_context)

        assert len(result.messages) < len(messages)
        density_after = await _estimate_context_tokens_density(
            list(result.messages), ModelRequestParameters()
        )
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
        # The summarizing tier has no model in this harness, so it degrades and
        # the sliding-window fallback produces the compacted history.
        assert complete[0]["degraded_tiers"] == ["summarizing"]
        assert complete[0]["degraded_estimators"] == []
        assert complete[0]["still_over_window"] is False

    @pytest.mark.asyncio
    async def test_estimator_failure_uses_safe_fallback_before_large_request(self) -> None:
        # Requirement: a failed primary estimate must not bypass compaction when an
        # independent density-calibrated estimate shows the request can exceed the
        # known window.
        events: list[tuple[str, dict[str, Any]]] = []
        inner = AsyncMock()
        compacted = _request_context_with_messages(
            [ModelRequest(parts=[UserPromptPart(content="compacted")])]
        )
        inner.before_model_request = AsyncMock(return_value=compacted)
        capability = _FailOpenCompactionWrapper(
            inner,
            config=_make_config(
                trigger_tokens=121_000,
                target_tokens=110_000,
                event_callback=lambda t, d: events.append((t, d)),
            ),
        )
        # A single token-dense message: the independent fallback measures ~1 token
        # per CJK character and trips the window guard without the primary estimate.
        request_context = _request_context_with_messages(
            [ModelRequest(parts=[UserPromptPart(content="日本" * 100_001)])]
        )

        with patch(
            "conductor.providers._pydantic_ai.compaction._estimate_context_tokens",
            new=AsyncMock(side_effect=RuntimeError("estimator exploded")),
        ):
            result = await capability.before_model_request(_make_run_context(), request_context)

        inner.before_model_request.assert_called_once()
        assert result is compacted
        start = [d for t, d in events if t == "agent_compaction_start"]
        complete = [d for t, d in events if t == "agent_compaction_complete"]
        assert len(start) == 1 and len(complete) == 1
        assert start[0]["trigger_reason"] == "window_guard"
        assert start[0]["tokens_before"] == 200_002
        assert complete[0]["degraded_estimators"] == ["primary"]

    @pytest.mark.asyncio
    async def test_shared_harness_failure_still_compacts_via_independent_fallback(self) -> None:
        # Requirement: a failure inside the shared harness estimator must not take
        # the fallback down with it — the independent estimate walks the messages
        # directly, so a real estimator bug still compacts before a large request.
        inner = AsyncMock()
        compacted = _request_context_with_messages(
            [ModelRequest(parts=[UserPromptPart(content="compacted")])]
        )
        inner.before_model_request = AsyncMock(return_value=compacted)
        capability = _FailOpenCompactionWrapper(
            inner,
            config=_make_config(trigger_tokens=121_000, target_tokens=110_000),
        )
        request_context = _request_context_with_messages(
            [ModelRequest(parts=[UserPromptPart(content="日本" * 100_001)])]
        )

        with patch(
            "pydantic_ai_harness.compaction.estimate_context_tokens",
            side_effect=RuntimeError("harness estimator bug"),
        ):
            result = await capability.before_model_request(_make_run_context(), request_context)

        inner.before_model_request.assert_called_once()
        assert result is compacted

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
        messages = [
            ModelRequest(parts=[UserPromptPart(content=(prose * 70)[:4_000])]) for _ in range(50)
        ]  # 200,000 characters ~= 50,000 real tokens
        request_context = _request_context_with_messages(messages)

        result = await capability.before_model_request(_make_run_context(), request_context)

        assert len(result.messages) == len(messages)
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
        exact = _request_context_with_messages(
            [ModelRequest(parts=[UserPromptPart(content="日本" * 100_000)])]
        )  # density estimate == window_tokens exactly

        result = await capability.before_model_request(_make_run_context(), exact)

        start = [d for t, d in events if t == "agent_compaction_start"]
        assert len(start) == 1
        assert start[0]["trigger_reason"] == "window_guard"
        assert start[0]["density_tokens"] == 200_000
        assert len(result.messages) <= 1

        events.clear()
        below = _request_context_with_messages(
            [ModelRequest(parts=[UserPromptPart(content="日" * 199_999)])]
        )
        result_below = await capability.before_model_request(_make_run_context(), below)
        assert len(result_below.messages) == 1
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
        from pydantic_ai.models import ModelRequestParameters

        messages = [ModelRequest(parts=[UserPromptPart(content="日本語" * 1_000)])]
        assert await _estimate_context_tokens_density(messages, ModelRequestParameters()) == 3_000


class TestEstimatorFailureBranches:
    """Requirement: estimator degradations are visible and never latch."""

    @pytest.mark.asyncio
    async def test_double_estimator_failure_emits_skipped_event_without_latch(self) -> None:
        # Requirement: when both the primary and the fallback measurement fail,
        # the request context is returned unchanged with an
        # agent_compaction_skipped event and the disable latch stays off.
        events: list[tuple[str, dict[str, Any]]] = []
        cfg = _make_config(
            trigger_tokens=10,
            target_tokens=5,
            event_callback=lambda t, d: events.append((t, d)),
        )
        capability = build_tiered_compaction(cfg)
        request_context = _request_context_with_messages(
            [ModelRequest(parts=[UserPromptPart(content="x" * 80_000)])]
        )
        with (
            patch(
                "conductor.providers._pydantic_ai.compaction._estimate_context_tokens",
                new=AsyncMock(side_effect=RuntimeError("primary exploded")),
            ),
            patch(
                "conductor.providers._pydantic_ai.compaction._estimate_context_tokens_independent",
                new=AsyncMock(side_effect=RuntimeError("fallback exploded")),
            ),
        ):
            result = await capability.before_model_request(_make_run_context(), request_context)

        assert result is request_context
        assert capability._disabled is False  # type: ignore[attr-defined]
        assert [t for t, _ in events] == ["agent_compaction_skipped"]
        assert events[0][1]["reason"] == "estimate_unavailable"

    @pytest.mark.asyncio
    async def test_density_failure_compacts_on_primary_and_reports_degradation(self) -> None:
        # Requirement: when the density-calibrated measurement fails but the
        # primary succeeds, compaction proceeds on the primary alone, the
        # complete event names the lost measurement in degraded_estimators,
        # and the latch stays off.
        events: list[tuple[str, dict[str, Any]]] = []
        cfg = _make_config(
            trigger_tokens=10,
            target_tokens=5,
            event_callback=lambda t, d: events.append((t, d)),
        )
        capability = build_tiered_compaction(cfg)
        messages: list[Any] = []
        for i in range(40):
            messages.append(ModelRequest(parts=[UserPromptPart(content=f"old {i:03d}")]))
        messages.append(ModelRequest(parts=[UserPromptPart(content="x" * 80_000)]))
        request_context = _request_context_with_messages(messages)
        with patch(
            "conductor.providers._pydantic_ai.compaction._estimate_context_tokens_density",
            new=AsyncMock(side_effect=RuntimeError("density exploded")),
        ):
            result = await capability.before_model_request(_make_run_context(), request_context)

        assert len(result.messages) < len(messages)
        complete = [d for t, d in events if t == "agent_compaction_complete"]
        assert len(complete) == 1
        assert complete[0]["errored"] is False
        assert complete[0]["degraded_estimators"] == ["density"]
        assert capability._disabled is False  # type: ignore[attr-defined]


class TestTierFallback:
    """Requirement: a failing non-final tier still yields to the final tier."""

    @pytest.mark.asyncio
    async def test_tier_wrapper_catches_and_continues(self) -> None:
        """``_TierWrapper.compact`` must catch an exception from its inner
        tier and return the original messages so the next tier can run."""
        failing_inner = AsyncMock()
        failing_inner.compact = AsyncMock(side_effect=RuntimeError("summarizer failed"))
        wrapper = _TierWrapper(failing_inner, tier_name="failing")

        messages = [ModelRequest(parts=[UserPromptPart(content="keep")])]
        result = await wrapper.compact(messages, _make_run_context())  # type: ignore[arg-type]

        assert result is messages
        failing_inner.compact.assert_called_once()

    @pytest.mark.asyncio
    async def test_summarizer_failure_still_reaches_sliding_window(self) -> None:
        """When the summarizing tier raises, the deterministic sliding-window
        tier must still run and shorten the history below target."""
        cfg = _make_config(trigger_tokens=10, target_tokens=5)
        capability = build_tiered_compaction(cfg)

        summarizer = capability._inner.tiers[1]  # type: ignore[attr-defined]
        original_compact = summarizer._inner.compact
        summarizer._inner.compact = AsyncMock(side_effect=RuntimeError("boom"))

        messages: list[Any] = []
        for i in range(50):
            messages.append(ModelRequest(parts=[UserPromptPart(content=f"old {i:03d}")]))
        messages.append(ModelRequest(parts=[UserPromptPart(content="x" * 80_000)]))
        request_context = _request_context_with_messages(messages)

        sliding = capability._inner.tiers[2]  # type: ignore[attr-defined]
        original_sliding_compact = sliding._inner.compact
        sliding_calls: list[list[Any]] = []

        async def _capture_and_call(msgs: list[Any], ctx: Any) -> list[Any]:
            sliding_calls.append(list(msgs))
            return await original_sliding_compact(msgs, ctx)

        sliding._inner.compact = _capture_and_call

        try:
            result = await capability.before_model_request(_make_run_context(), request_context)  # type: ignore[arg-type]
        finally:
            summarizer._inner.compact = original_compact
            sliding._inner.compact = original_sliding_compact

        assert sliding_calls, "sliding-window tier was never reached"
        assert len(result.messages) <= 22
        assert len(result.messages) < len(messages)


class TestSummarizerUsageLimits:
    """Requirement: the summarizer's nested run lives under the parent run's limits."""

    @pytest.mark.asyncio
    async def test_summarizer_runs_after_fifty_parent_requests(self) -> None:
        # Requirement: a summarizer invoked after 50 parent requests must
        # inherit the parent's request limit instead of applying Pydantic AI's
        # default of 50. pydantic-ai-harness 0.24.0 passed no usage_limits to
        # the nested run, so the default limit was checked against the shared
        # usage and the summarizing tier always degraded on long runs.
        from pydantic_ai._run_context import RunContext
        from pydantic_ai.models import ModelRequestContext, ModelRequestParameters
        from pydantic_ai.usage import RunUsage, UsageLimits

        cfg = _make_config(trigger_tokens=10, target_tokens=5)
        capability = build_tiered_compaction(cfg)
        summarize_wrapper = capability._tier_wrappers[1]

        model = TestModel(custom_output_text="compacted summary")
        usage = RunUsage(requests=50)
        ctx = RunContext(
            deps=None,
            model=model,
            usage=usage,
            usage_limits=UsageLimits(request_limit=200),
            messages=[],
        )
        messages: list[Any] = []
        for i in range(50):
            messages.append(ModelRequest(parts=[UserPromptPart(content=f"old {i:03d}")]))
        messages.append(ModelRequest(parts=[UserPromptPart(content="x" * 80_000)]))
        request_context = ModelRequestContext(
            model=model,
            model_settings=None,
            messages=messages,
            model_request_parameters=ModelRequestParameters(),
        )

        result = await capability.before_model_request(ctx, request_context)  # type: ignore[arg-type]

        assert summarize_wrapper.failed is False, (
            "summarizing tier must not degrade while the parent run still has budget"
        )
        assert usage.requests == 51, "the summary call must consume one shared request slot"
        assert len(result.messages) < len(messages)

    @pytest.mark.asyncio
    async def test_summarizer_refused_when_parent_budget_is_exhausted(self) -> None:
        # Requirement: with usage already at the parent's request limit, the
        # summarizer must be refused by that same inherited limit and degrade
        # to the sliding-window fallback — the fix inherits the parent's
        # budget, it does not grant the summarizer an uncapped one.
        from pydantic_ai._run_context import RunContext
        from pydantic_ai.models import ModelRequestContext, ModelRequestParameters
        from pydantic_ai.usage import RunUsage, UsageLimits

        cfg = _make_config(trigger_tokens=10, target_tokens=5)
        capability = build_tiered_compaction(cfg)
        summarize_wrapper = capability._tier_wrappers[1]

        model = TestModel(custom_output_text="compacted summary")
        usage = RunUsage(requests=200)
        ctx = RunContext(
            deps=None,
            model=model,
            usage=usage,
            usage_limits=UsageLimits(request_limit=200),
            messages=[],
        )
        messages: list[Any] = []
        for i in range(50):
            messages.append(ModelRequest(parts=[UserPromptPart(content=f"old {i:03d}")]))
        messages.append(ModelRequest(parts=[UserPromptPart(content="x" * 80_000)]))
        request_context = ModelRequestContext(
            model=model,
            model_settings=None,
            messages=messages,
            model_request_parameters=ModelRequestParameters(),
        )

        result = await capability.before_model_request(ctx, request_context)  # type: ignore[arg-type]

        assert summarize_wrapper.failed is True, (
            "summarizing tier must degrade once the parent run's own limit is reached"
        )
        assert usage.requests == 200, "a refused summary must not consume a request slot"
        assert len(result.messages) < len(messages), (
            "the sliding-window fallback must still compact the history"
        )

    @pytest.mark.asyncio
    async def test_second_summarization_receives_previous_summary_once(self) -> None:
        # Requirement: a second compaction must carry the first compaction's
        # summary into the next summarization prompt exactly once — inside a
        # `<previous-summary>` anchor block — alongside the turns summarized in
        # that cycle. The `_RunLimitsInheritingSummarizingCompaction` override
        # owns that prompt construction while the harness workaround lives, and
        # anchored incremental summarization is the harness default
        # (`incremental=True`), so this drives two full cycles through the
        # assembled `build_tiered_compaction` stack with a recording
        # FunctionModel. target_tokens is sized so the summarizing tier alone
        # brings the history under target: the sliding-window tier never runs,
        # and therefore cannot discard the summary before cycle two reads it.
        from pydantic_ai._run_context import RunContext
        from pydantic_ai.models import ModelRequestContext, ModelRequestParameters
        from pydantic_ai.models.function import FunctionModel
        from pydantic_ai.usage import RunUsage, UsageLimits

        recorded_prompts: list[str] = []
        summaries = [
            "ANCHOR-SUMMARY-ALPHA cycle one decisions",
            "BRAVO-SUMMARY cycle two updated state",
        ]

        def _model_function(messages: list[Any], info: Any) -> ModelResponse:
            recorded_prompts.append(str(messages[-1].parts[-1].content))
            return ModelResponse(parts=[TextPart(content=summaries[len(recorded_prompts) - 1])])

        model = FunctionModel(function=_model_function)

        def _request_context(messages: list[Any]) -> ModelRequestContext:
            return ModelRequestContext(
                model=model,
                model_settings=None,
                messages=messages,
                model_request_parameters=ModelRequestParameters(),
            )

        cfg = _make_config(trigger_tokens=100, target_tokens=150)
        capability = build_tiered_compaction(cfg)
        summarize_wrapper = capability._tier_wrappers[1]

        usage = RunUsage(requests=10)
        ctx = RunContext(
            deps=None,
            model=model,
            usage=usage,
            usage_limits=UsageLimits(request_limit=200),
            messages=[],
        )

        # Cycle one: a small first turn, ten large turns that fall inside the
        # summarized prefix, and a small 20-message tail the tier keeps.
        cycle1: list[Any] = [ModelRequest(parts=[UserPromptPart(content="the original task")])]
        for i in range(10):
            cycle1.append(
                ModelRequest(parts=[UserPromptPart(content=f"cycle one turn {i} " + "x" * 400)])
            )
        for i in range(20):
            cycle1.append(ModelRequest(parts=[UserPromptPart(content=f"tail {i:02d}")]))

        result1 = await capability.before_model_request(ctx, _request_context(cycle1))  # type: ignore[arg-type]

        assert summarize_wrapper.failed is False
        assert usage.requests == 11, "the first summary must consume one shared request slot"
        assert len(recorded_prompts) == 1
        assert "<previous-summary>" not in recorded_prompts[0], (
            "the first cycle has no earlier summary to anchor on"
        )
        summary_texts = [
            part.content
            for message in result1.messages
            for part in message.parts
            if isinstance(part, SystemPromptPart)
        ]
        assert summary_texts == [
            "Summary of previous conversation:\n\nANCHOR-SUMMARY-ALPHA cycle one decisions"
        ], "the first summary must survive the tier chain into the compacted history"

        # Cycle two: ten more large turns plus a fresh small tail, so the new
        # turns land inside the summarized prefix next to the anchor summary.
        cycle2 = list(result1.messages)
        for i in range(10):
            cycle2.append(
                ModelRequest(parts=[UserPromptPart(content=f"cycle two turn {i} " + "y" * 400)])
            )
        for i in range(20):
            cycle2.append(ModelRequest(parts=[UserPromptPart(content=f"more {i:02d}")]))

        result2 = await capability.before_model_request(ctx, _request_context(cycle2))  # type: ignore[arg-type]

        assert summarize_wrapper.failed is False
        assert usage.requests == 12, "the second summary must consume one more shared slot"
        assert len(recorded_prompts) == 2
        second_prompt = recorded_prompts[1]
        assert second_prompt.count(summaries[0]) == 1, (
            "the previous summary must reach the second prompt exactly once, "
            "not duplicated into the formatted messages as well"
        )
        assert f"<previous-summary>\n{summaries[0]}\n</previous-summary>" in second_prompt, (
            "the previous summary must arrive inside the anchor block"
        )
        assert "cycle two turn 0" in second_prompt, (
            "the turns summarized in the second cycle must be in its prompt"
        )
        assert "cycle two turn 9" in second_prompt
        summary_texts = [
            part.content
            for message in result2.messages
            for part in message.parts
            if isinstance(part, SystemPromptPart)
        ]
        assert summary_texts == [
            "Summary of previous conversation:\n\nBRAVO-SUMMARY cycle two updated state"
        ], "the second summary must replace the first in the compacted history"


class TestFailOpen:
    """Requirement: an unexpected outer compaction error returns original context."""

    @pytest.mark.asyncio
    async def test_outer_failure_returns_request_context(self) -> None:
        """If the inner gate raises unexpectedly, the fail-open wrapper must
        log a warning and return the original request context unchanged."""
        cfg = _make_config(trigger_tokens=10, target_tokens=5)
        capability = build_tiered_compaction(cfg)

        gate = capability._inner  # type: ignore[attr-defined]
        original = gate.before_model_request
        gate.before_model_request = AsyncMock(side_effect=RuntimeError("estimator bug"))

        messages = [ModelRequest(parts=[UserPromptPart(content="keep")])]
        request_context = _request_context_with_messages(messages)

        try:
            result = await capability.before_model_request(_make_run_context(), request_context)  # type: ignore[arg-type]
        finally:
            gate.before_model_request = original

        assert result is request_context
        assert len(result.messages) == len(messages)


class TestToolCallPairing:
    """Requirement: ClearToolResults preserves tool-call/return pairing."""

    @pytest.mark.asyncio
    async def test_clear_tool_results_keeps_recent_pairs(self) -> None:
        """After compaction, the most recent tool-call/return pairs must
        remain paired; unpaired calls must not be produced."""
        cfg = _make_config(trigger_tokens=10, target_tokens=5)
        capability = build_tiered_compaction(cfg)

        messages: list[Any] = []
        for i in range(5):
            messages.append(
                ModelResponse(
                    parts=[ToolCallPart(tool_name=f"tool_{i}", args={"i": i})],
                    usage=RequestUsage(input_tokens=10, output_tokens=5),
                )
            )
            messages.append(
                ModelRequest(parts=[ToolReturnPart(tool_name=f"tool_{i}", content=f"result {i}")])
            )
        messages.append(ModelRequest(parts=[UserPromptPart(content="x" * 80_000)]))

        request_context = _request_context_with_messages(messages)
        result = await capability.before_model_request(_make_run_context(), request_context)  # type: ignore[arg-type]

        calls: list[str] = []
        returns: list[str] = []
        for msg in result.messages:
            if isinstance(msg, ModelResponse):
                for part in msg.parts:
                    if isinstance(part, ToolCallPart):
                        calls.append(part.tool_name)
            elif isinstance(msg, ModelRequest):
                for part in msg.parts:
                    if isinstance(part, ToolReturnPart):
                        returns.append(part.tool_name)

        assert set(returns).issubset(set(calls))
        for call, ret in zip(calls, returns, strict=False):
            assert call == ret


class TestHysteresis:
    """Requirement: after compaction, the next request should not compact again."""

    @pytest.mark.asyncio
    async def test_no_immediate_re_compaction(self) -> None:
        # Requirement: once compaction shortens the history below target, the
        # next gate evaluation on the compacted history stays below the trigger.
        cfg = _make_config(trigger_tokens=100, target_tokens=50)
        capability = build_tiered_compaction(cfg)

        inner = AsyncMock()
        compacted_messages = [ModelRequest(parts=[UserPromptPart(content="small")])]
        compacted_context = _request_context_with_messages(compacted_messages)
        inner.before_model_request = AsyncMock(return_value=compacted_context)

        capability._inner = inner  # type: ignore[attr-defined]

        big_messages = [ModelRequest(parts=[UserPromptPart(content="x" * 80_000)])]
        request_context = _request_context_with_messages(big_messages)

        ctx = _make_run_context()
        result1 = await capability.before_model_request(ctx, request_context)
        assert inner.before_model_request.call_count == 1

        result2 = await capability.before_model_request(ctx, result1)
        assert inner.before_model_request.call_count == 1
        assert result2 is result1


class TestBuildAgentWiring:
    """Requirement: build_agent accepts compaction and attaches capabilities."""

    def test_build_agent_attaches_capability(self) -> None:
        """When ``compaction`` is passed, ``build_agent`` should construct an
        Agent whose root capability contains the wrapper."""
        agent_def = AgentDef(
            name="wired",
            prompt="hello",
            timeout_seconds=None,
            max_session_seconds=None,
            max_agent_iterations=None,
        )
        cfg = _make_config(trigger_tokens=10, target_tokens=5)
        wrapper_class = type(build_tiered_compaction(cfg))

        pydantic_agent = build_agent(
            agent=agent_def,
            system_prompt="system",
            rendered_prompt="user",
            backend="anthropic",
            compaction=cfg,
        )

        root = pydantic_agent.root_capability
        assert any(isinstance(c, wrapper_class) for c in root.capabilities)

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
        agent_def = AgentDef(name="fails-open", prompt="hi")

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
        wrapper_class = type(
            build_tiered_compaction(_make_config(trigger_tokens=1, target_tokens=1))
        )
        assert not any(
            isinstance(c, wrapper_class) for c in pydantic_agent.root_capability.capabilities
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
        wrapper_class = type(build_tiered_compaction(cfg))

        pydantic_agent = build_agent(
            agent=agent_def,
            system_prompt="system",
            rendered_prompt="user",
            backend="anthropic",
        )

        assert not any(
            isinstance(c, wrapper_class) for c in pydantic_agent.root_capability.capabilities
        )


class TestRunnerCallbackClosure:
    """Requirement: runner passes intercepting_callback into build_agent_fn."""

    @pytest.mark.asyncio
    async def test_callback_reaches_compaction_config(self) -> None:
        """``run_agent_pipeline`` must pass the per-execute callback through to
        ``build_agent_fn`` so the compaction wrapper can close over it."""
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
            tool_output_config=None,  # type: ignore[arg-type]
            retry_config=retry_cfg,
            interrupt_signal=None,
            event_callback=fake_event_callback,
            max_agent_iterations=3,
            max_session_seconds=None,
            default_model="claude-3-5-sonnet-latest",
            retry_history=[],
            build_agent_fn=fake_build_agent_fn,  # type: ignore[arg-type]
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
            trigger_tokens=10,
            target_tokens=5,
            event_callback=callback,
            window_tokens=200_000,
            output_limit_tokens=32_000,
        )
        capability = build_tiered_compaction(cfg)

        messages: list[Any] = []
        for i in range(30):
            messages.append(ModelRequest(parts=[UserPromptPart(content=f"old {i:03d}")]))
        messages.append(ModelRequest(parts=[UserPromptPart(content="x" * 80_000)]))
        request_context = _request_context_with_messages(messages)

        result = await capability.before_model_request(_make_run_context(), request_context)  # type: ignore[arg-type]

        assert len(result.messages) < len(messages)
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
        # The summarizing tier has no model outside a real run, so it degrades
        # and the sliding-window fallback produces the compacted history.
        assert complete["degraded_tiers"] == ["summarizing"]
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

        cfg = _make_config(trigger_tokens=10, target_tokens=5, event_callback=callback)
        capability = build_tiered_compaction(cfg)

        call_order: list[str] = []
        gate = capability._inner  # type: ignore[attr-defined]
        original = gate.before_model_request

        async def _slow_inner(ctx: Any, request_context: Any) -> Any:
            call_order.append("inner")
            assert any(e[0] == "agent_compaction_start" for e in events), (
                "agent_compaction_start must be emitted before the inner strategy runs"
            )
            await asyncio.sleep(0.01)
            return await original(ctx, request_context)

        gate.before_model_request = _slow_inner

        try:
            await capability.before_model_request(  # type: ignore[arg-type]
                _make_run_context(),
                _request_context_with_messages(
                    [ModelRequest(parts=[UserPromptPart(content="x" * 80_000)])]
                ),
            )
        finally:
            gate.before_model_request = original

        types = [e[0] for e in events]
        start_index = types.index("agent_compaction_start")
        complete_index = types.index("agent_compaction_complete")
        assert start_index < complete_index
        assert call_order == ["inner"]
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

        request_context = _request_context_with_messages(
            [ModelRequest(parts=[UserPromptPart(content="hi")])]
        )
        result = await capability.before_model_request(_make_run_context(), request_context)  # type: ignore[arg-type]

        assert result is request_context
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

        gate = capability._inner  # type: ignore[attr-defined]
        original = gate.before_model_request
        mock_before = AsyncMock(side_effect=RuntimeError("boom"))
        gate.before_model_request = mock_before

        try:
            result1 = await capability.before_model_request(
                _make_run_context(),
                _request_context_with_messages(
                    [ModelRequest(parts=[UserPromptPart(content="x" * 80_000)])]
                ),  # type: ignore[arg-type]
            )
            result2 = await capability.before_model_request(
                _make_run_context(),
                _request_context_with_messages(
                    [ModelRequest(parts=[UserPromptPart(content="y" * 80_000)])]
                ),  # type: ignore[arg-type]
            )
        finally:
            gate.before_model_request = original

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
        assert result1 is not None
        assert result2 is not None
        assert mock_before.call_count == 1, "latch should short-circuit second call"

    @pytest.mark.asyncio
    async def test_non_final_tier_failure_emits_success_complete_no_latch(self) -> None:
        """When a non-final tier fails but the sliding-window tier still
        compacts the history, the complete event is success-shaped and the
        disable latch is NOT engaged."""
        events: list[tuple[str, dict[str, Any]]] = []

        def callback(event_type: str, data: dict[str, Any]) -> None:
            events.append((event_type, data))

        cfg = _make_config(trigger_tokens=10, target_tokens=5, event_callback=callback)
        capability = build_tiered_compaction(cfg)

        summarizer = capability._inner.tiers[1]  # type: ignore[attr-defined]
        original_compact = summarizer._inner.compact
        summarizer._inner.compact = AsyncMock(side_effect=RuntimeError("summarizer boom"))

        messages: list[Any] = []
        for i in range(40):
            messages.append(ModelRequest(parts=[UserPromptPart(content=f"old {i:03d}")]))
        messages.append(ModelRequest(parts=[UserPromptPart(content="x" * 80_000)]))
        request_context = _request_context_with_messages(messages)

        try:
            result = await capability.before_model_request(_make_run_context(), request_context)  # type: ignore[arg-type]
        finally:
            summarizer._inner.compact = original_compact

        assert len(result.messages) < len(messages)
        complete = [e[1] for e in events if e[0] == "agent_compaction_complete"]
        assert len(complete) == 1
        assert complete[0]["errored"] is False
        assert "error_type" not in complete[0]
        # A recovered tier failure is named in the event payload.
        assert complete[0]["degraded_tiers"] == ["summarizing"]

        # A subsequent request above the trigger should still compact (latch off).
        events.clear()
        messages2: list[Any] = []
        for i in range(40):
            messages2.append(ModelRequest(parts=[UserPromptPart(content=f"old {i:03d}")]))
        messages2.append(ModelRequest(parts=[UserPromptPart(content="y" * 80_000)]))
        request_context2 = _request_context_with_messages(messages2)
        result2 = await capability.before_model_request(_make_run_context(), request_context2)  # type: ignore[arg-type]
        assert len(result2.messages) < len(messages2)
        assert any(e[0] == "agent_compaction_complete" for e in events)

    @pytest.mark.asyncio
    async def test_gate_measurement_failure_uses_fallback_without_latch(self) -> None:
        # Requirement: a failed primary estimate uses the density-calibrated
        # fallback without disabling compaction for later requests.
        events: list[tuple[str, dict[str, Any]]] = []

        def callback(event_type: str, data: dict[str, Any]) -> None:
            events.append((event_type, data))

        cfg = _make_config(trigger_tokens=10, target_tokens=5, event_callback=callback)
        capability = build_tiered_compaction(cfg)

        request_context = _request_context_with_messages(
            [ModelRequest(parts=[UserPromptPart(content="x" * 80_000)])]
        )
        with patch(
            "conductor.providers._pydantic_ai.compaction._estimate_context_tokens",
            new=AsyncMock(side_effect=RuntimeError("estimator exploded")),
        ):
            result = await capability.before_model_request(_make_run_context(), request_context)  # type: ignore[arg-type]

        assert result is request_context
        assert capability._disabled is False  # type: ignore[attr-defined]
        assert [event_type for event_type, _ in events] == [
            "agent_compaction_start",
            "agent_compaction_complete",
        ]
        start = events[0][1]
        complete = events[1][1]
        # The whitespace-poor payload measures ~2 chars/token under the density
        # bound, which drives the trigger when the primary estimate is lost.
        assert start["tokens_before"] == 40_001
        assert start["density_tokens"] == 40_001
        assert start["trigger_reason"] == "trigger"
        assert complete["degraded_estimators"] == ["primary"]

    @pytest.mark.asyncio
    async def test_telemetry_failure_keeps_compacted_result_without_latch(self) -> None:
        # When the after-estimate raises, the
        # compacted result is still returned, no errored event is emitted, the
        # latch stays off, and a subsequent above-trigger request compacts.
        events: list[tuple[str, dict[str, Any]]] = []

        def callback(event_type: str, data: dict[str, Any]) -> None:
            events.append((event_type, data))

        cfg = _make_config(trigger_tokens=10, target_tokens=5, event_callback=callback)
        capability = build_tiered_compaction(cfg)

        messages: list[Any] = []
        for i in range(40):
            messages.append(ModelRequest(parts=[UserPromptPart(content=f"old {i:03d}")]))
        messages.append(ModelRequest(parts=[UserPromptPart(content="x" * 80_000)]))
        request_context = _request_context_with_messages(messages)

        with patch(
            "conductor.providers._pydantic_ai.compaction._estimate_after_compaction_tokens",
            side_effect=RuntimeError("telemetry exploded"),
        ):
            result = await capability.before_model_request(_make_run_context(), request_context)  # type: ignore[arg-type]

        assert len(result.messages) < len(messages)
        complete = [e[1] for e in events if e[0] == "agent_compaction_complete"]
        assert not any(e.get("errored") for e in complete)
        assert capability._disabled is False  # type: ignore[attr-defined]

        # A subsequent above-trigger request still compacts.
        events.clear()
        messages2: list[Any] = []
        for i in range(40):
            messages2.append(ModelRequest(parts=[UserPromptPart(content=f"old {i:03d}")]))
        messages2.append(ModelRequest(parts=[UserPromptPart(content="y" * 80_000)]))
        request_context2 = _request_context_with_messages(messages2)
        result2 = await capability.before_model_request(_make_run_context(), request_context2)  # type: ignore[arg-type]
        assert len(result2.messages) < len(messages2)
        assert any(e[0] == "agent_compaction_complete" for e in events)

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
        request_context = _request_context_with_messages(
            [old_large, anchor_response, *filler, recent_request]
        )

        result = await capability.before_model_request(_make_run_context(), request_context)  # type: ignore[arg-type]

        assert len(result.messages) < len(filler) + 3
        complete = [e[1] for e in events if e[0] == "agent_compaction_complete"]
        assert len(complete) == 1
        assert complete[0]["errored"] is False
        assert complete[0]["tokens_saved"] > 0
        assert complete[0]["tokens_after"] < complete[0]["tokens_before"]

    @pytest.mark.asyncio
    async def test_still_over_trigger_flagged_when_compaction_cannot_reach(self) -> None:
        # When every tier is degraded and the estimate stays
        # above the trigger, the complete event flags still_over_trigger.
        events: list[tuple[str, dict[str, Any]]] = []

        def callback(event_type: str, data: dict[str, Any]) -> None:
            events.append((event_type, data))

        cfg = _make_config(trigger_tokens=100, target_tokens=50, event_callback=callback)
        capability = build_tiered_compaction(cfg)

        # Force every tier to fail so the history is returned unchanged.
        for tier in capability._inner.tiers:  # type: ignore[attr-defined]
            tier._inner.compact = AsyncMock(side_effect=RuntimeError("tier boom"))

        request_context = _request_context_with_messages(
            [ModelRequest(parts=[UserPromptPart(content="x" * 80_000)])]
        )
        result = await capability.before_model_request(_make_run_context(), request_context)  # type: ignore[arg-type]

        assert len(result.messages) == 1
        complete = [e[1] for e in events if e[0] == "agent_compaction_complete"]
        assert len(complete) == 1
        assert complete[0]["errored"] is False
        assert complete[0]["still_over_trigger"] is True
        assert set(complete[0]["degraded_tiers"]) == {
            "clear_tool_results",
            "summarizing",
            "sliding_window",
        }

    @pytest.mark.asyncio
    async def test_concurrent_stacks_share_no_state(self) -> None:
        # Two concurrently built stacks share neither the
        # disable latch nor the event callback.
        cfg_a = _make_config(
            trigger_tokens=10,
            target_tokens=5,
            agent_name="a",
            event_callback=lambda event_type, data: None,
        )
        cfg_b = _make_config(
            trigger_tokens=10,
            target_tokens=5,
            agent_name="b",
            event_callback=lambda event_type, data: None,
        )
        stack_a = build_tiered_compaction(cfg_a)
        stack_b = build_tiered_compaction(cfg_b)

        stack_a._disabled = True  # type: ignore[attr-defined]

        assert stack_b._disabled is False  # type: ignore[attr-defined]
        assert stack_a._config.event_callback is not stack_b._config.event_callback  # type: ignore[attr-defined]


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
        from pydantic_ai.models.function import AgentInfo, FunctionModel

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
                FunctionModel(respond), tools=[lookup], capabilities=[build_tiered_compaction(cfg)]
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
            assert len(systems) == 2
            assert any(s.endswith(decision.strip()) for s in systems)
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
            ("unmeasured", 10_000, False),
            ("parallel", 10_000, False),
        ],
    )
    async def test_next_step_uses_compacted_history(
        self, scenario: str, window: int, estimator_failure: bool
    ) -> None:
        # A retained usage anchor must not force another tier after sufficient cleanup
        # or summarization. The next tool step and continuation must see the same rewrite.
        from pydantic_ai.models.function import AgentInfo, FunctionModel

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
            if scenario == "unmeasured":
                response.usage = RequestUsage(unmeasured_requests=1)
            return response

        history: list[ModelMessage] = [
            ModelRequest(parts=[SystemPromptPart("rules"), UserPromptPart("original task")])
        ]
        large = "old " * 8_000
        for i in range(14):
            call = ToolCallPart("lookup", {})
            response = ModelResponse(
                parts=[TextPart(large), call] if i == 0 and not large_tool_result else [call]
            )
            result = large if i == 0 and large_tool_result else "small"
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
            FunctionModel(respond), tools=[lookup], capabilities=[build_tiered_compaction(cfg)]
        )
        if estimator_failure:
            # A broken harness text collector must not break fallback remeasurement.
            with patch(
                "pydantic_ai_harness.compaction._shared._collect_message_text",
                side_effect=RuntimeError("text collection failed"),
            ):
                run = await agent.run(None, message_history=history)
        else:
            run = await agent.run(None, message_history=history)

        assert run.usage.requests == (2 if large_tool_result else 3)
        assert len(requests) == 2
        if scenario == "unmeasured":
            # A new capability using all_messages() must keep the correction
            # without changing the last measured response's billing counters.
            resumed = Agent(
                FunctionModel(respond), tools=[lookup], capabilities=[build_tiered_compaction(cfg)]
            )
            await resumed.run("continue", message_history=run.all_messages())
            assert len(requests) == 3
            assert [
                m.usage.input_tokens
                for m in requests[-1]
                if isinstance(m, ModelResponse) and m.usage.input_tokens
            ] == [9_500]
        for messages in [*requests, run.all_messages()]:
            parts = [part for message in messages for part in message.parts]
            assert sum(isinstance(p, SystemPromptPart) and p.content == "rules" for p in parts) == 1
            assert any(
                isinstance(p, UserPromptPart) and p.content == "original task" for p in parts
            )
            assert not any(
                isinstance(p, (TextPart, ToolReturnPart)) and p.content == large for p in parts
            )
            if not large_tool_result:
                assert any(
                    isinstance(p, SystemPromptPart) and "saved decision" in p.content for p in parts
                )
            if scenario == "parallel":
                results = [p.content for p in parts if isinstance(p, ToolReturnPart)]
                assert "日" * 2_000 in results
                assert "drop " * 5_600 not in results
        complete = [d for t, d in events if t == "agent_compaction_complete"]
        assert [d["still_over_window"] for d in complete] == [False]
        assert complete[0]["degraded_estimators"] == (["primary"] if estimator_failure else [])

    async def test_preserved_task_alone_is_not_summarized(self) -> None:
        # With only the retained task before the protected tail, a summary cannot
        # remove any history and must not consume another request slot.
        ctx = _make_run_context()
        cfg = _make_config(trigger_tokens=100, target_tokens=50)
        messages = [ModelRequest(parts=[UserPromptPart("keep " * 500)])]
        messages.extend(ModelRequest(parts=[UserPromptPart(f"turn {i}")]) for i in range(20))
        request = _request_context_with_messages(messages)
        request.model = ctx.model
        await build_tiered_compaction(cfg).before_model_request(ctx, request)
        assert ctx.usage.requests == 0

    @pytest.mark.parametrize("large_task", [True, False], ids=["large-task", "large-results"])
    async def test_reserve_pressure_preserves_tool_budget(self, large_task: bool) -> None:
        # The retained task or recent results exceed the target. After the tail
        # fills up, discarded summaries must not displace any of the 15 requests.
        from pydantic_ai.models.function import AgentInfo, FunctionModel
        from pydantic_ai.usage import UsageLimits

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
            FunctionModel(respond), tools=[lookup], capabilities=[build_tiered_compaction(cfg)]
        )
        task = "task " * 9_600 if large_task else "task"
        result = await agent.run(task, usage_limits=UsageLimits(request_limit=15))
        assert result.output == "done"
        assert result.usage.requests == 15

    async def test_guard_does_not_pay_for_a_summary_that_cannot_fit(self) -> None:
        # A dense result in the protected tail can exceed the target by itself.
        # Keep the task and tool pair, but do not spend a request on a doomed summary.
        ctx = _make_run_context()
        cfg = _make_config(window_tokens=10_000, trigger_tokens=8_000, target_tokens=5_000)
        task = ModelRequest(parts=[UserPromptPart("original task")])
        call = ToolCallPart("lookup", {})
        response = ModelResponse(parts=[call], usage=RequestUsage(input_tokens=4_000))
        latest = ModelRequest(parts=[ToolReturnPart("lookup", "日" * 6_000, call.tool_call_id)])
        history = [task, *[ModelRequest(parts=[UserPromptPart("old " * 120)]) for _ in range(30)]]
        request = _request_context_with_messages([*history, response, latest])
        request.model = ctx.model
        result = await build_tiered_compaction(cfg).before_model_request(ctx, request)
        assert ctx.usage.requests == 0
        assert result.messages[0] == task
        assert result.messages[-2:] == [response, latest]
        assert len(result.messages) < len(history)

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
            tool_output_config=None,  # type: ignore[arg-type]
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
            tool_output_config=None,  # type: ignore[arg-type]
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
            tool_output_config=None,  # type: ignore[arg-type]
            retry_config=retry_cfg,
            interrupt_signal=None,
            event_callback=None,
            max_agent_iterations=5,
            max_session_seconds=None,
            default_model="test",
            retry_history=[],
            build_agent_fn=build_agent_fn,  # type: ignore[arg-type]
            compaction=cfg,
        )

        assert output.content == {"answer": "Paris"}

    @pytest.mark.asyncio
    async def test_usage_limits_interaction(self) -> None:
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
        cfg = _make_config(trigger_tokens=10, target_tokens=5)
        large_prompt = "x" * 40_000

        output = await run_agent_pipeline(
            agent=agent_def,
            rendered_prompt=large_prompt,
            mcp_manager=None,
            tools=None,
            tool_output_config=None,  # type: ignore[arg-type]
            retry_config=retry_cfg,
            interrupt_signal=None,
            event_callback=None,
            max_agent_iterations=10,
            max_session_seconds=None,
            default_model="test",
            retry_history=[],
            build_agent_fn=_build_agent_fn_with_tool_call(summarizer_keep_messages=1),
            compaction=cfg,
        )

        assert output.content == {"result": "done"}
        assert output.raw_response.usage.requests == 3, (
            "compaction summary must consume one request"
        )


import asyncio  # noqa: E402
