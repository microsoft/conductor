"""Unit tests for Pydantic AI -> Conductor usage mapping.

These tests verify that ``RunUsage`` from pydantic-ai is translated into the
``AgentOutput`` token fields (input, output, cache read/write, model, total) in
a way that Conductor's usage tracker can price correctly.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from pydantic_ai.messages import ModelRequest, ModelResponse, RequestUsage, TextPart, UserPromptPart
from pydantic_ai.usage import RunUsage

from conductor.providers._pydantic_ai.usage import (
    build_agent_output,
    last_request_input_tokens,
    run_usage_to_agent_output_fields,
)
from conductor.providers.base import AgentOutput


def test_anthropic_wire_split_reaches_direct_provider_usage() -> None:
    """The direct Claude provider's Pydantic SDK exposes the 1-hour subset."""
    from anthropic.types.beta import BetaCacheCreation, BetaMessage, BetaUsage
    from pydantic_ai.models.anthropic import map_usage

    message = BetaMessage(
        id="fake",
        type="message",
        role="assistant",
        model="claude-sonnet-5",
        content=[],
        stop_reason="end_turn",
        stop_sequence=None,
        usage=BetaUsage(
            input_tokens=60,
            output_tokens=10,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=40,
            cache_creation=BetaCacheCreation(
                ephemeral_5m_input_tokens=15, ephemeral_1h_input_tokens=25
            ),
        ),
    )
    usage = RunUsage()
    usage.incr(map_usage(message, "anthropic", "https://api.anthropic.com", "claude-sonnet-5"))
    output = build_agent_output({}, None, usage=usage, model="claude-sonnet-5")
    assert output.input_tokens == 100
    assert output.cache_write_tokens == 40
    assert output.cache_write_1h_tokens == 25


def test_detail_only_1h_split_is_supported_without_a_first_class_field() -> None:
    usage = RunUsage(
        input_tokens=100, cache_write_tokens=40, details={"ephemeral_1h_input_tokens": 25}
    )
    assert run_usage_to_agent_output_fields(usage)["cache_write_1h_tokens"] == 25


def test_detail_only_5m_split_cannot_identify_an_aggregate_remainder() -> None:
    usage = RunUsage(
        input_tokens=100, cache_write_tokens=40, details={"ephemeral_5m_input_tokens": 15}
    )
    assert "cache_write_1h_tokens" not in run_usage_to_agent_output_fields(usage)
    usage = RunUsage(
        input_tokens=100, cache_write_tokens=40, details={"ephemeral_5m_input_tokens": 40}
    )
    assert run_usage_to_agent_output_fields(usage)["cache_write_1h_tokens"] == 0


def test_explicit_aggregate_one_hour_split_is_preserved() -> None:
    usage = RunUsage(input_tokens=100)
    usage.incr(RunUsage(cache_write_tokens=15, details={"ephemeral_5m_input_tokens": 15}))
    usage.incr(RunUsage(cache_write_tokens=25, cache_write_1h_tokens=25))
    assert run_usage_to_agent_output_fields(usage)["cache_write_1h_tokens"] == 25


def test_incr_mixed_ttl_stays_unknown_and_explicit_zero_needs_full_split() -> None:
    usage = RunUsage()
    usage.incr(RunUsage(cache_write_tokens=40, details={"ephemeral_5m_input_tokens": 40}))
    usage.incr(RunUsage(cache_write_tokens=60))
    assert usage.cache_write_tokens == 100
    assert "cache_write_1h_tokens" not in run_usage_to_agent_output_fields(usage)
    usage = RunUsage()
    usage.incr(RunUsage(cache_write_tokens=40, details={"ephemeral_1h_input_tokens": 0}))
    usage.incr(RunUsage(cache_write_tokens=60))
    assert "cache_write_1h_tokens" not in run_usage_to_agent_output_fields(usage)
    usage = RunUsage()
    usage.incr(
        RunUsage(
            cache_write_tokens=40,
            details={"ephemeral_5m_input_tokens": 40, "ephemeral_1h_input_tokens": 0},
        )
    )
    assert run_usage_to_agent_output_fields(usage)["cache_write_1h_tokens"] == 0


def test_interrupt_aggregation_preserves_known_split_and_unknown_remainder() -> None:
    from conductor.providers._pydantic_ai.interrupt import _usage_from_result

    prior = RunUsage(
        input_tokens=100, cache_write_tokens=40, details={"ephemeral_1h_input_tokens": 25}
    )
    result = SimpleNamespace(usage=RunUsage(input_tokens=60, cache_write_tokens=60))
    fields = _usage_from_result(result, prior_usage=prior)  # type: ignore[arg-type]
    assert fields is not None and fields["cache_write_1h_tokens"] == 25
    assert fields["cache_write_tokens"] == 100
    prior = RunUsage(cache_write_tokens=40, details={"ephemeral_5m_input_tokens": 40})
    fields = _usage_from_result(result, prior_usage=prior)  # type: ignore[arg-type]
    assert fields is not None and "cache_write_1h_tokens" not in fields
    result = SimpleNamespace(usage=RunUsage(cache_write_tokens=60, cache_write_1h_tokens=0))
    fields = _usage_from_result(result, prior_usage=RunUsage(cache_write_tokens=40))  # type: ignore[arg-type]
    assert fields is not None and "cache_write_1h_tokens" not in fields


class TestRunUsageMapping:
    """Requirement: ``RunUsage`` fields map to ``AgentOutput`` token fields."""

    def test_full_usage_mapping(self) -> None:
        """All first-class token fields are preserved, including cache fields."""
        usage = RunUsage(
            requests=2,
            tool_calls=1,
            input_tokens=100,
            output_tokens=40,
            cache_read_tokens=30,
            cache_write_tokens=20,
        )
        fields = run_usage_to_agent_output_fields(usage, model="claude-3-5-sonnet")

        assert fields == {
            "model": "claude-3-5-sonnet",
            "tokens_used": 140,
            "input_tokens": 100,
            "output_tokens": 40,
            "cache_read_tokens": 30,
            "cache_write_tokens": 20,
        }

    def test_model_passthrough(self) -> None:
        """The model name is forwarded unchanged to the output fields."""
        usage = RunUsage(input_tokens=10, output_tokens=5)
        fields = run_usage_to_agent_output_fields(usage, model="custom-model-v1")

        assert fields["model"] == "custom-model-v1"

    def test_zero_usage_returns_none(self) -> None:
        """A zero-value usage object is treated as unavailable (no tokens)."""
        usage = RunUsage()
        fields = run_usage_to_agent_output_fields(usage, model="claude-3-5-sonnet")

        assert fields["tokens_used"] is None
        assert fields["input_tokens"] is None
        assert fields["output_tokens"] is None
        assert fields["cache_read_tokens"] is None
        assert fields["cache_write_tokens"] is None

    def test_none_usage_returns_none(self) -> None:
        """When no usage is supplied, all token fields are ``None``."""
        fields = run_usage_to_agent_output_fields(None, model="claude-3-5-sonnet")

        assert fields["model"] == "claude-3-5-sonnet"
        assert fields["tokens_used"] is None
        assert fields["input_tokens"] is None
        assert fields["output_tokens"] is None
        assert fields["cache_read_tokens"] is None
        assert fields["cache_write_tokens"] is None


class TestCacheDetailsFallback:
    """Requirement: Anthropic detail keys map to cache fields when top-level fields are zero."""

    def test_anthropic_cache_read_details(self) -> None:
        """``cache_read_input_tokens`` in ``details`` becomes ``cache_read_tokens``."""
        usage = RunUsage(
            input_tokens=200,
            output_tokens=50,
            details={"cache_read_input_tokens": 25},
        )
        fields = run_usage_to_agent_output_fields(usage)

        assert fields["cache_read_tokens"] == 25
        assert fields["cache_write_tokens"] is None

    def test_anthropic_cache_write_details(self) -> None:
        """``cache_creation_input_tokens`` in ``details`` becomes ``cache_write_tokens``."""
        usage = RunUsage(
            input_tokens=200,
            output_tokens=50,
            details={"cache_creation_input_tokens": 15},
        )
        fields = run_usage_to_agent_output_fields(usage)

        assert fields["cache_read_tokens"] is None
        assert fields["cache_write_tokens"] == 15

    def test_first_class_fields_take_precedence_over_details(self) -> None:
        """Non-zero top-level cache fields win over stale or different detail keys."""
        usage = RunUsage(
            input_tokens=200,
            output_tokens=50,
            cache_read_tokens=60,
            cache_write_tokens=40,
            details={
                "cache_read_input_tokens": 25,
                "cache_creation_input_tokens": 15,
                "cache_read_tokens": 5,
                "cache_write_tokens": 3,
            },
        )
        fields = run_usage_to_agent_output_fields(usage)

        assert fields["cache_read_tokens"] == 60
        assert fields["cache_write_tokens"] == 40

    def test_details_legacy_keys(self) -> None:
        """Legacy ``cache_read_tokens`` / ``cache_write_tokens`` detail keys are fallback."""
        usage = RunUsage(
            input_tokens=200,
            output_tokens=50,
            details={
                "cache_read_tokens": 12,
                "cache_write_tokens": 8,
            },
        )
        fields = run_usage_to_agent_output_fields(usage)

        assert fields["cache_read_tokens"] == 12
        assert fields["cache_write_tokens"] == 8


class TestBuildAgentOutput:
    """Requirement: ``build_agent_output`` assembles a full ``AgentOutput``."""

    def test_build_agent_output_full(self) -> None:
        """Content, raw response, usage, and model are combined into ``AgentOutput``."""
        usage = RunUsage(
            input_tokens=1000,
            output_tokens=200,
            cache_read_tokens=50,
            cache_write_tokens=10,
        )
        raw_response: dict[str, Any] = {"some": "sdk-response"}
        output = build_agent_output(
            {"answer": "42"},
            raw_response,
            usage=usage,
            model="claude-sonnet-5",
        )

        assert output == AgentOutput(
            content={"answer": "42"},
            raw_response=raw_response,
            model="claude-sonnet-5",
            tokens_used=1200,
            input_tokens=1000,
            output_tokens=200,
            cache_read_tokens=50,
            cache_write_tokens=10,
        )

    def test_build_agent_output_no_usage(self) -> None:
        """When usage is absent, token fields are ``None`` but content/model are set."""
        output = build_agent_output(
            {"answer": "unknown"},
            None,
            usage=None,
            model="fallback-model",
        )

        assert output.content == {"answer": "unknown"}
        assert output.raw_response is None
        assert output.model == "fallback-model"
        assert output.tokens_used is None
        assert output.input_tokens is None
        assert output.output_tokens is None
        assert output.cache_read_tokens is None
        assert output.cache_write_tokens is None

    def test_build_agent_output_forwards_last_call_input_tokens(self) -> None:
        """The context-window figure (issue #412) rides alongside the billing usage."""
        usage = RunUsage(input_tokens=1000, output_tokens=200)
        output = build_agent_output(
            {"answer": "42"},
            None,
            usage=usage,
            model="claude-sonnet-5",
            last_call_input_tokens=600,
        )

        assert output.input_tokens == 1000
        assert output.last_call_input_tokens == 600


class TestLastRequestInputTokens:
    """Requirement: ``last_request_input_tokens`` isolates one call's prompt size (issue #412)."""

    def test_returns_final_response_input_tokens(self) -> None:
        """A multi-request history returns only the final ModelResponse's tokens."""
        messages = [
            ModelRequest(parts=[UserPromptPart(content="first")]),
            ModelResponse(
                parts=[TextPart(content="reply 1")],
                usage=RequestUsage(input_tokens=100),
            ),
            ModelRequest(parts=[UserPromptPart(content="second")]),
            ModelResponse(
                parts=[TextPart(content="reply 2")],
                usage=RequestUsage(input_tokens=250),
            ),
        ]

        assert last_request_input_tokens(messages) == 250

    def test_empty_history_returns_none(self) -> None:
        assert last_request_input_tokens([]) is None
        assert last_request_input_tokens(None) is None

    def test_history_with_no_model_response_returns_none(self) -> None:
        messages = [ModelRequest(parts=[UserPromptPart(content="only a request")])]

        assert last_request_input_tokens(messages) is None

    def test_zero_input_tokens_returns_none(self) -> None:
        """A response with no usage recorded (input_tokens == 0) is unmeasurable."""
        messages = [
            ModelResponse(parts=[TextPart(content="reply")], usage=RequestUsage(input_tokens=0)),
        ]

        assert last_request_input_tokens(messages) is None
