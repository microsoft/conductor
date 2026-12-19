"""Unit tests for building a Pydantic AI Agent from a Conductor AgentDef.

Tests verify that build_agent() maps Conductor agent configuration to Pydantic
AI constructs with parity to the existing Claude provider: model resolution,
system prompt wiring, structured output via ToolOutput, sampling settings,
extended-thinking budgets, and Anthropic API constraint coercion.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from importlib.metadata import version
from typing import Any
from unittest.mock import patch

import httpx2
import pytest
from anthropic import AsyncAnthropic, BadRequestError
from packaging.version import Version
from pydantic import BaseModel
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError, UnexpectedModelBehavior
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.output import ToolOutput

from conductor.config.schema import AgentDef, OutputField, ReasoningConfig
from conductor.exceptions import ProviderError, ValidationError
from conductor.providers._pydantic_ai import agent_builder
from conductor.providers._pydantic_ai.agent_builder import (
    DEFAULT_ANTHROPIC_MODEL,
    DEFAULT_OPENAI_MODEL,
    build_agent,
)
from conductor.providers._pydantic_ai.interrupt import run_with_interrupt
from conductor.providers._pydantic_ai.retry import RetryConfig, execute_with_retry
from conductor.providers.claude import ClaudeProvider


@pytest.fixture(autouse=True)
def _ensure_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide dummy API keys so model construction succeeds for both backends."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")


def _extract_output_model(agent: Agent[Any, Any]) -> type[BaseModel] | None:
    """Return the wrapped Pydantic model when structured output is configured."""
    if isinstance(agent.output_type, ToolOutput):
        return agent.output_type.output  # type: ignore[return-value]
    return None


def _extract_output_tool_schema(agent: Agent[Any, Any]) -> dict[str, Any] | None:
    """Return the sanitized parameters_json_schema for the output tool."""
    if not isinstance(agent.output_type, ToolOutput):
        return None
    toolset = agent._output_schema.toolset
    if toolset is None or not toolset._tool_defs:
        return None
    return toolset._tool_defs[0].parameters_json_schema


def _assert_no_keys(node: Any, *keys: str) -> None:
    """Recursively assert that none of the given JSON Schema keys appear."""
    if isinstance(node, dict):
        for key in keys:
            assert key not in node, f"forbidden key {key!r} found in schema: {node}"
        for value in node.values():
            _assert_no_keys(value, *keys)
    elif isinstance(node, list):
        for item in node:
            _assert_no_keys(item, *keys)


def _extract_model_name(agent: Agent[Any, Any]) -> str:
    """Return the underlying model name from a built agent."""
    assert isinstance(agent.model, AnthropicModel | OpenAIChatModel)
    return agent.model.model_name


class TestModelMapping:
    """Tests for resolving the Anthropic model identifier."""

    def test_agent_model_is_used_when_present(self) -> None:
        """agent.model must be forwarded to AnthropicModel.model_name."""
        agent_def = AgentDef(name="mapper", model="claude-3-7-sonnet-latest")

        pydantic_agent = build_agent(agent_def, system_prompt="", rendered_prompt="")

        assert _extract_model_name(pydantic_agent) == "claude-3-7-sonnet-latest"

    def test_default_model_falls_back_when_agent_model_missing(self) -> None:
        """The default_model parameter must be used when agent.model is None."""
        agent_def = AgentDef(name="mapper")

        pydantic_agent = build_agent(
            agent_def,
            system_prompt="",
            rendered_prompt="",
            default_model="claude-opus-4-20250514",
        )

        assert _extract_model_name(pydantic_agent) == "claude-opus-4-20250514"

    def test_default_constant_used_when_no_model_anywhere(self) -> None:
        """The module-level default must be used when no model is supplied."""
        agent_def = AgentDef(name="mapper")

        pydantic_agent = build_agent(agent_def, system_prompt="", rendered_prompt="")

        assert _extract_model_name(pydantic_agent) == DEFAULT_ANTHROPIC_MODEL

    def test_default_model_is_not_the_retired_claude_3_5_sonnet(self) -> None:
        """Both Anthropic code paths must not default to a model Anthropic retired."""
        from conductor.providers.claude import ClaudeProvider

        provider = ClaudeProvider(api_key="test-key")

        assert DEFAULT_ANTHROPIC_MODEL != "claude-3-5-sonnet-latest"
        assert provider._default_model == DEFAULT_ANTHROPIC_MODEL

    def test_default_model_sends_compatible_request_for_structured_output(self) -> None:
        """The default model must not get a forced tool_choice that newer models reject.

        Structured output goes through a ToolOutput tool; the emitted request must
        not use extended thinking with a forced ``tool_choice`` and must name the
        default model, so schema-bearing agents without a model keep working.
        """
        import asyncio

        captured: list[dict[str, Any]] = []
        agent_def = AgentDef(name="mapper", output={"answer": OutputField(type="string")})
        pydantic_agent = build_agent(agent_def, system_prompt="", rendered_prompt="hi")

        with pydantic_agent.override(
            model=_mock_anthropic_model(DEFAULT_ANTHROPIC_MODEL, captured)
        ):
            asyncio.run(pydantic_agent.run("hi"))

        body = captured[0]
        assert body["model"] == DEFAULT_ANTHROPIC_MODEL
        assert "thinking" not in body
        assert body["tool_choice"] == {"type": "any"}


class TestOpenAIModelMapping:
    """Tests for resolving the OpenAI model identifier."""

    def test_openai_agent_model_is_used_when_present(self) -> None:
        """agent.model must be forwarded to OpenAIChatModel.model_name."""
        agent_def = AgentDef(name="mapper", model="gpt-5")

        pydantic_agent = build_agent(
            agent_def, system_prompt="", rendered_prompt="", backend="openai"
        )

        assert _extract_model_name(pydantic_agent) == "gpt-5"
        assert isinstance(pydantic_agent.model, OpenAIChatModel)

    def test_openai_default_model_falls_back_when_agent_model_missing(self) -> None:
        """The default_model parameter must be used when agent.model is None."""
        agent_def = AgentDef(name="mapper")

        pydantic_agent = build_agent(
            agent_def,
            system_prompt="",
            rendered_prompt="",
            backend="openai",
            default_model="gpt-5",
        )

        assert _extract_model_name(pydantic_agent) == "gpt-5"

    def test_openai_default_constant_used_when_no_model_anywhere(self) -> None:
        """The module-level default must be used when no model is supplied."""
        agent_def = AgentDef(name="mapper")

        pydantic_agent = build_agent(
            agent_def, system_prompt="", rendered_prompt="", backend="openai"
        )

        assert _extract_model_name(pydantic_agent) == DEFAULT_OPENAI_MODEL
        assert isinstance(pydantic_agent.model, OpenAIChatModel)


class TestOpenAIBackend:
    """Tests specific to the openai backend branch."""

    def test_openai_output_schema_becomes_tool_output(self) -> None:
        """OpenAI backend must wrap a non-empty output schema in ToolOutput."""
        agent_def = AgentDef(
            name="formatter",
            output={"answer": OutputField(type="string")},
        )

        pydantic_agent = build_agent(
            agent_def, system_prompt="", rendered_prompt="", backend="openai"
        )

        assert isinstance(pydantic_agent.model, OpenAIChatModel)
        assert isinstance(pydantic_agent.output_type, ToolOutput)

    def test_openai_sampling_settings(self) -> None:
        """OpenAI model settings must carry temperature, max_tokens and timeout."""
        agent_def = AgentDef(name="sampler")

        pydantic_agent = build_agent(
            agent_def,
            system_prompt="",
            rendered_prompt="",
            backend="openai",
            default_temperature=0.7,
            default_max_tokens=4096,
            timeout=120.0,
        )

        assert isinstance(pydantic_agent.model, OpenAIChatModel)
        assert pydantic_agent.model_settings.get("temperature") == 0.7
        assert pydantic_agent.model_settings.get("max_tokens") == 4096
        assert pydantic_agent.model_settings.get("timeout") == 120.0

    @pytest.mark.parametrize(
        ("effort",),
        [("low",), ("medium",), ("high",)],
    )
    def test_openai_reasoning_effort_maps_to_openai_reasoning_effort(self, effort: str) -> None:
        """Each supported reasoning effort level must be forwarded as openai_reasoning_effort."""
        agent_def = AgentDef(
            name="reasoner",
            model="gpt-5-mini",
            reasoning=ReasoningConfig(effort=effort),  # type: ignore[arg-type]
        )

        with patch(
            "conductor.providers._pydantic_ai.agent_builder._openai_model_supports_reasoning",
            return_value=True,
        ):
            pydantic_agent = build_agent(
                agent_def, system_prompt="", rendered_prompt="", backend="openai"
            )

        assert pydantic_agent.model_settings.get("openai_reasoning_effort") == effort

    def test_openai_reasoning_effort_rejected_on_non_reasoning_model(self) -> None:
        """Requirement: reasoning effort on a non-reasoning model raises ValidationError.

        The shared helper reports False for the model, so build_agent must fail fast.
        """
        agent_def = AgentDef(
            name="reasoner",
            model="gpt-4o",
            reasoning=ReasoningConfig(effort="low"),
        )

        with (
            patch(
                "conductor.providers._pydantic_ai.agent_builder._openai_model_supports_reasoning",
                return_value=False,
            ),
            pytest.raises(ValidationError, match="does not support reasoning.effort"),
        ):
            build_agent(agent_def, system_prompt="", rendered_prompt="", backend="openai")

    def test_openai_reasoning_effort_accepted_on_reasoning_model(self) -> None:
        """Requirement: reasoning effort on a reasoning-capable model succeeds."""
        agent_def = AgentDef(
            name="reasoner",
            model="o3-mini",
            reasoning=ReasoningConfig(effort="high"),
        )

        with patch(
            "conductor.providers._pydantic_ai.agent_builder._openai_model_supports_reasoning",
            return_value=True,
        ):
            pydantic_agent = build_agent(
                agent_def, system_prompt="", rendered_prompt="", backend="openai"
            )

        assert pydantic_agent.model_settings.get("openai_reasoning_effort") == "high"

    def test_openai_reasoning_validated_against_default_model_when_agent_model_unset(self) -> None:
        """Requirement: the reasoning-support check must use the workflow's default_model
        when agent.model is unset, not the hardcoded library default."""
        agent_def = AgentDef(
            name="reasoner",
            reasoning=ReasoningConfig(effort="low"),
        )

        with patch(
            "conductor.providers._pydantic_ai.agent_builder._openai_model_supports_reasoning",
            return_value=True,
        ):
            pydantic_agent = build_agent(
                agent_def,
                system_prompt="",
                rendered_prompt="",
                backend="openai",
                default_model="o3-mini",
            )

        assert pydantic_agent.model_settings.get("openai_reasoning_effort") == "low"

    def test_openai_custom_base_url_without_key_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Custom base_url without an explicit api_key must raise ValidationError."""
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        agent_def = AgentDef(name="custom_endpoint")

        with pytest.raises(ValidationError):
            build_agent(
                agent_def,
                system_prompt="",
                rendered_prompt="",
                backend="openai",
                base_url="http://localhost:11434/v1",
            )

    def test_openai_explicit_api_key_allows_custom_base_url(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Custom base_url is allowed when api_key is passed explicitly."""
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        agent_def = AgentDef(name="custom_endpoint")

        pydantic_agent = build_agent(
            agent_def,
            system_prompt="",
            rendered_prompt="",
            backend="openai",
            api_key="explicit-key",
            base_url="http://localhost:11434/v1",
        )

        assert isinstance(pydantic_agent.model, OpenAIChatModel)
        assert str(pydantic_agent.model.client.base_url).rstrip("/") == "http://localhost:11434/v1"

    def test_openai_missing_api_key_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Building an openai agent without OPENAI_API_KEY or api_key must raise."""
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        agent_def = AgentDef(name="unauthenticated")

        with pytest.raises(ValidationError):
            build_agent(agent_def, system_prompt="", rendered_prompt="", backend="openai")

    def test_openai_http_client_is_forwarded(self) -> None:
        """A provided httpx2.AsyncClient must be forwarded to the OpenAI client."""
        agent_def = AgentDef(name="shared_client")
        shared = httpx2.AsyncClient()

        pydantic_agent = build_agent(
            agent_def,
            system_prompt="",
            rendered_prompt="",
            backend="openai",
            api_key="explicit-key",
            http_client=shared,
        )

        assert isinstance(pydantic_agent.model, OpenAIChatModel)
        assert pydantic_agent.model.client._client._transport is shared._transport


class TestSystemPromptMapping:
    """Tests for mapping the rendered system prompt."""

    def test_system_prompt_is_set(self) -> None:
        """The rendered Conductor system_prompt must be passed as the Pydantic AI
        system_prompt parameter (Anthropic system role)."""
        agent_def = AgentDef(name="speaker", system_prompt="Original template")

        pydantic_agent = build_agent(
            agent_def,
            system_prompt="Rendered instructions",
            rendered_prompt="User task",
        )

        assert pydantic_agent._system_prompts == ("Rendered instructions",)


class TestOutputMapping:
    """Tests for mapping the agent output schema to structured output."""

    def test_output_schema_becomes_tool_output(self) -> None:
        """A non-empty output schema must be wrapped in ToolOutput."""
        agent_def = AgentDef(
            name="formatter",
            output={"answer": OutputField(type="string")},
        )

        pydantic_agent = build_agent(agent_def, system_prompt="", rendered_prompt="")

        assert isinstance(pydantic_agent.output_type, ToolOutput)
        output_model = _extract_output_model(pydantic_agent)
        assert output_model is not None
        instance = output_model(answer="42")
        assert instance.answer == "42"

    # Requirement: structured-output agents receive an explicit completion contract.
    def test_output_tool_requires_final_result_call(self) -> None:
        agent_def = AgentDef(
            name="formatter",
            output={"answer": OutputField(type="string")},
        )

        pydantic_agent = build_agent(agent_def, system_prompt="", rendered_prompt="")

        toolset = pydantic_agent._output_schema.toolset
        assert toolset is not None
        output_tool = toolset._tool_defs[0]
        assert output_tool.name == "final_result"
        assert output_tool.description is not None
        assert "must call" in output_tool.description.lower()
        assert "plain text" in output_tool.description.lower()

    def test_empty_output_schema_falls_back_to_text(self) -> None:
        """An empty or missing output schema must produce text output (str)."""
        agent_def = AgentDef(name="chatter")

        pydantic_agent = build_agent(agent_def, system_prompt="", rendered_prompt="")

        assert pydantic_agent.output_type is str


class TestSamplingSettings:
    """Tests for temperature and max_tokens mapping."""

    def test_temperature_and_max_tokens_in_model_settings(self) -> None:
        """Runtime defaults for temperature and max_tokens must appear in the
        agent model_settings."""
        agent_def = AgentDef(name="sampler")

        pydantic_agent = build_agent(
            agent_def,
            system_prompt="",
            rendered_prompt="",
            default_temperature=0.7,
            default_max_tokens=4096,
        )

        assert pydantic_agent.model_settings["temperature"] == 0.7
        assert pydantic_agent.model_settings["max_tokens"] == 4096


class TestReasoningMapping:
    """Tests for mapping reasoning effort to Anthropic extended thinking."""

    @pytest.mark.parametrize(
        ("effort", "expected_budget"),
        [
            ("low", 2048),
            ("medium", 8192),
            ("high", 16384),
            ("xhigh", 32768),
            ("max", 59904),
        ],
    )
    def test_reasoning_effort_maps_to_budget(self, effort: str, expected_budget: int) -> None:
        """Each reasoning effort level must map to the correct Anthropic
        budget_tokens value in anthropic_thinking."""
        agent_def = AgentDef(
            name="thinker",
            model="claude-3-7-sonnet-latest",
            reasoning=ReasoningConfig(effort=effort),  # type: ignore[arg-type]
        )

        pydantic_agent = build_agent(agent_def, system_prompt="", rendered_prompt="")

        thinking = pydantic_agent.model_settings["anthropic_thinking"]
        assert thinking == {"type": "enabled", "budget_tokens": expected_budget}

    def test_reasoning_coerces_temperature_and_bumps_max_tokens(self) -> None:
        """When reasoning is enabled on a thinking model, temperature must be
        coerced to 1.0 and max_tokens must be bumped above the budget."""
        agent_def = AgentDef(
            name="thinker",
            model="claude-3-7-sonnet-latest",
            reasoning=ReasoningConfig(effort="low"),
        )

        pydantic_agent = build_agent(
            agent_def,
            system_prompt="",
            rendered_prompt="",
            default_temperature=0.5,
            default_max_tokens=1024,
        )

        assert pydantic_agent.model_settings["temperature"] == 1.0
        assert pydantic_agent.model_settings["max_tokens"] == 6144
        thinking = pydantic_agent.model_settings["anthropic_thinking"]
        assert thinking == {"type": "enabled", "budget_tokens": 2048}

    def test_reasoning_on_non_thinking_model_raises(self) -> None:
        """Requesting reasoning on a non-thinking model must raise a clear
        ValidationError matching the current Claude provider behavior."""
        agent_def = AgentDef(
            name="thinker",
            model="claude-3-5-sonnet-latest",
            reasoning=ReasoningConfig(effort="low"),
        )

        with pytest.raises(ValidationError):
            build_agent(agent_def, system_prompt="", rendered_prompt="")

    def test_reasoning_validated_against_default_model_when_agent_model_unset(self) -> None:
        """Requirement: the thinking-support check must use the workflow's
        default_model when agent.model is unset, not the hardcoded library
        default, so a thinking-capable default model is accepted."""
        agent_def = AgentDef(
            name="thinker",
            reasoning=ReasoningConfig(effort="low"),
        )

        pydantic_agent = build_agent(
            agent_def,
            system_prompt="",
            rendered_prompt="",
            default_model="claude-3-7-sonnet-latest",
        )

        thinking = pydantic_agent.model_settings["anthropic_thinking"]
        assert thinking == {"type": "enabled", "budget_tokens": 2048}

    def test_reasoning_rejected_against_non_thinking_default_model(self) -> None:
        """Requirement: a non-thinking default_model must also be honored, so a
        workflow whose default model lacks thinking support gets a
        ValidationError instead of silently validating against the library
        default."""
        agent_def = AgentDef(
            name="thinker",
            reasoning=ReasoningConfig(effort="low"),
        )

        with pytest.raises(ValidationError):
            build_agent(
                agent_def,
                system_prompt="",
                rendered_prompt="",
                default_model="claude-3-haiku-20240307",
            )


class TestRetries:
    """Tests for Pydantic AI retry budget configuration."""

    def test_tool_retries_zero_output_retries_enabled(self) -> None:
        """Pydantic AI tool retries must be disabled so Conductor-level retry is
        the only retry mechanism, but output retries must be enabled so
        structured-output agents can recover from plain-text responses."""
        agent_def = AgentDef(name="single-shot")

        pydantic_agent = build_agent(agent_def, system_prompt="", rendered_prompt="")

        # pydantic-ai exposes retries via _max_output_retries / _max_tool_retries
        assert pydantic_agent._max_tool_retries == 0
        assert pydantic_agent._max_output_retries == 2

    def test_custom_output_retries_preserve_zero_tool_retries(self) -> None:
        """A custom recovery budget must not enable Pydantic AI tool retries."""
        agent_def = AgentDef(name="custom-recovery")

        pydantic_agent = build_agent(
            agent_def,
            system_prompt="",
            rendered_prompt="",
            max_parse_recovery_attempts=4,
        )

        assert pydantic_agent._max_tool_retries == 0
        assert pydantic_agent._max_output_retries == 4


class TestArrayItemConstraintOutputRetry:
    """Requirement: array-item constraint violations trigger pydantic-ai output retries."""

    async def test_nested_array_length_retries_before_returning(self) -> None:
        # Both violations must be corrected in-session, not truncated or rejected after return.
        replies = iter([["a"], ["a", "b", "c", "d"], ["c", "d"]])

        async def respond(_messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            return ModelResponse(
                parts=[ToolCallPart(info.output_tools[0].name, {"rows": [next(replies)]})]
            )

        row = OutputField(type="array", minItems=2, maxItems=3, items=OutputField(type="string"))
        agent = AgentDef.model_validate(
            {"name": "formatter", "output": {"rows": {"type": "array", "items": row}}}
        )
        result = await build_agent(agent, "", "go", max_parse_recovery_attempts=2).run(
            "go", model=FunctionModel(respond)
        )

        assert isinstance(result.output, BaseModel)
        assert result.output.model_dump() == {"rows": [["c", "d"]]}

    @pytest.mark.asyncio
    async def test_array_item_constraint_violation_triggers_output_retry(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When the model first returns a tool call with an array item that
        violates an enum/pattern constraint, pydantic-ai's output retry must
        recover and return valid structured output after exactly one retry."""
        calls: list[int] = []

        async def _fake_model(
            messages: list[Any],
            info: Any,
        ) -> ModelResponse:
            calls.append(len(calls))
            output_tool_name = info.output_tools[0].name
            if len(calls) == 1:
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name=output_tool_name,
                            args={"values": ["bad"]},
                        )
                    ]
                )
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name=output_tool_name,
                        args={"values": ["ok"]},
                    )
                ]
            )

        monkeypatch.setattr(
            "conductor.providers._pydantic_ai.agent_builder._resolve_anthropic_model",
            lambda *_args, **_kwargs: FunctionModel(_fake_model),
        )

        agent_def = AgentDef(
            name="formatter",
            output={
                "values": OutputField(
                    type="array",
                    items=OutputField(
                        type="string",
                        enum=["ok"],
                        pattern="^o.*$",
                        minLength=2,
                        maxLength=2,
                    ),
                )
            },
        )
        pydantic_agent = build_agent(agent_def, system_prompt="sys", rendered_prompt="go")

        result = await pydantic_agent.run("go")

        assert len(calls) == 2
        assert result.output.values == ["ok"]


class TestOutputRecovery:
    """Regression tests for structured-output recovery from plain-text responses."""

    @pytest.mark.asyncio
    async def test_plain_text_response_recovered_via_output_retry(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When the model first answers with plain text instead of calling the
        structured-output tool, pydantic-ai's output retry must recover and
        return parsed structured output."""
        calls: list[int] = []

        async def _fake_model(
            messages: list[Any],
            info: Any,
        ) -> ModelResponse:
            calls.append(len(calls))
            output_tool_name = info.output_tools[0].name
            if len(calls) == 1:
                return ModelResponse(parts=[TextPart(content='{"passed": true}')])
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name=output_tool_name,
                        args={"passed": True, "issues": "no issues"},
                    )
                ]
            )

        monkeypatch.setattr(
            "conductor.providers._pydantic_ai.agent_builder._resolve_anthropic_model",
            lambda *_args, **_kwargs: FunctionModel(_fake_model),
        )

        agent_def = AgentDef(
            name="validator",
            output={
                "passed": OutputField(type="boolean"),
                "issues": OutputField(type="string"),
            },
        )
        pydantic_agent = build_agent(agent_def, system_prompt="sys", rendered_prompt="go")

        result = await pydantic_agent.run("go")

        assert len(calls) == 2
        assert result.output.passed is True
        assert result.output.issues == "no issues"

    @pytest.mark.asyncio
    async def test_zero_output_retries_raises_on_plain_text(self) -> None:
        """With output retries disabled, a plain-text answer to a tool-output
        schema must raise ``UnexpectedModelBehavior`` immediately."""

        async def _fake_model(
            messages: list[Any],
            info: Any,
        ) -> ModelResponse:
            return ModelResponse(parts=[TextPart(content='{"passed": true}')])

        agent_def = AgentDef(
            name="validator",
            output={
                "passed": OutputField(type="boolean"),
                "issues": OutputField(type="string"),
            },
        )
        output_type = build_agent(agent_def, system_prompt="", rendered_prompt="").output_type

        agent = Agent(
            model=FunctionModel(_fake_model),
            output_type=output_type,
            retries={"tools": 0, "output": 0},
        )

        with pytest.raises(UnexpectedModelBehavior):
            await agent.run("go")


class TestConstraintOutputRetry:
    """Tests that structured-output constraint violations trigger pydantic-ai output retries."""

    @pytest.mark.asyncio
    async def test_constraint_violation_triggers_output_retry(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When the model first returns a tool call that violates an output
        constraint, pydantic-ai's output retry must recover and return valid
        structured output after exactly one retry."""
        calls: list[int] = []

        async def _fake_model(
            messages: list[Any],
            info: Any,
        ) -> ModelResponse:
            calls.append(len(calls))
            output_tool_name = info.output_tools[0].name
            if len(calls) == 1:
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name=output_tool_name,
                            args={"value": "bad"},
                        )
                    ]
                )
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name=output_tool_name,
                        args={"value": "abc"},
                    )
                ]
            )

        monkeypatch.setattr(
            "conductor.providers._pydantic_ai.agent_builder._resolve_anthropic_model",
            lambda *_args, **_kwargs: FunctionModel(_fake_model),
        )

        agent_def = AgentDef(
            name="formatter",
            output={
                "value": OutputField(
                    type="string",
                    enum=["abc"],
                    pattern=r"^a",
                    minLength=3,
                    maxLength=3,
                )
            },
        )
        pydantic_agent = build_agent(agent_def, system_prompt="sys", rendered_prompt="go")

        result = await pydantic_agent.run("go")

        assert len(calls) == 2
        assert result.output.value == "abc"
        # Inspect the message history to confirm one output retry took place.
        messages = result.all_messages()
        model_responses = [m for m in messages if isinstance(m, ModelResponse)]
        assert len(model_responses) == 2


class TestApiKey:
    """Tests for API key and auth token resolution."""

    def test_missing_api_key_and_auth_token_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Building an agent without an API key or auth token must raise ValidationError."""
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
        agent_def = AgentDef(name="unauthenticated")

        with pytest.raises(ValidationError):
            build_agent(agent_def, system_prompt="", rendered_prompt="")

    def test_explicit_api_key_used(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An explicit api_key argument must be used even when the env var is absent."""
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
        agent_def = AgentDef(name="authenticated")

        pydantic_agent = build_agent(
            agent_def,
            system_prompt="",
            rendered_prompt="",
            api_key="explicit-key",
        )

        assert isinstance(pydantic_agent.model, AnthropicModel)

    def test_auth_token_only_no_api_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An auth_token alone must satisfy authentication with no API key set."""
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
        agent_def = AgentDef(name="bearer_authenticated")

        pydantic_agent = build_agent(
            agent_def,
            system_prompt="",
            rendered_prompt="",
            auth_token="bearer-token",
        )

        assert isinstance(pydantic_agent.model, AnthropicModel)


class TestClientConstruction:
    """Tests that Anthropic SDK client construction matches Conductor semantics."""

    def test_transport_retries_are_disabled(self) -> None:
        """The Anthropic client is built with max_retries=0; only Conductor's
        retry layer must retry."""
        agent_def = AgentDef(name="no_double_retry")

        pydantic_agent = build_agent(
            agent_def,
            system_prompt="",
            rendered_prompt="",
            api_key="explicit-key",
        )

        assert isinstance(pydantic_agent.model, AnthropicModel)
        # The AnthropicProvider was created from an explicit AsyncAnthropic client
        # built with max_retries=0.
        assert pydantic_agent.model.client.max_retries == 0

    def test_timeout_is_forwarded(self) -> None:
        """The provided timeout must reach the Anthropic SDK client."""
        agent_def = AgentDef(name="timeout_agent")

        pydantic_agent = build_agent(
            agent_def,
            system_prompt="",
            rendered_prompt="",
            api_key="explicit-key",
            timeout=120.0,
        )

        assert isinstance(pydantic_agent.model, AnthropicModel)
        assert pydantic_agent.model.client.timeout == 120.0

    @pytest.mark.parametrize(
        ("api_key", "auth_token", "resolve_environment", "expected", "absent"),
        [
            (
                "test-key",
                None,
                True,
                {"x-api-key": "test-key"},
                ("authorization",),
            ),
            (
                None,
                "test-token",
                True,
                {"authorization": "Bearer test-token"},
                ("x-api-key",),
            ),
            (
                "test-key",
                "test-token",
                True,
                {"x-api-key": "test-key", "authorization": "Bearer test-token"},
                (),
            ),
            (
                "test-key",
                None,
                False,
                {"x-api-key": "test-key"},
                ("authorization",),
            ),
            (
                None,
                "test-token",
                False,
                {"x-api-key": "", "authorization": "Bearer test-token"},
                (),
            ),
        ],
        ids=[
            "api-key",
            "bearer",
            "dual",
            "isolated-api-key-empty-bearer-suppression",
            "isolated-bearer-empty-api-key-suppression",
        ],
    )
    async def test_credentials_reach_real_sdk_request(
        self,
        monkeypatch: pytest.MonkeyPatch,
        api_key: str | None,
        auth_token: str | None,
        resolve_environment: bool,
        expected: dict[str, str],
        absent: tuple[str, ...],
    ) -> None:
        # Requirement: real SDK requests preserve credential headers without leaking ambient values.
        from anthropic import AsyncAnthropic

        monkeypatch.setenv("ANTHROPIC_API_KEY", "ambient-key")
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "ambient-token")
        captured: list[dict[str, Any]] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            captured.append({"url": str(request.url), "headers": dict(request.headers)})
            return httpx2.Response(
                200,
                json={
                    "id": "msg_credentials",
                    "type": "message",
                    "role": "assistant",
                    "model": DEFAULT_ANTHROPIC_MODEL,
                    "content": [{"type": "text", "text": "ok"}],
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                },
            )

        real_client = AsyncAnthropic

        def make_client(**kwargs: Any) -> AsyncAnthropic:
            kwargs["http_client"] = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
            return real_client(**kwargs)

        agent_def = AgentDef(name="credential_wire")
        with patch(
            "conductor.providers._pydantic_ai.agent_builder.AsyncAnthropic",
            side_effect=make_client,
        ):
            pydantic_agent = build_agent(
                agent_def,
                system_prompt="",
                rendered_prompt="",
                api_key=api_key,
                auth_token=auth_token,
                base_url="https://proxy.test",
                resolve_environment=resolve_environment,
            )

        assert isinstance(pydantic_agent.model, AnthropicModel)
        client = pydantic_agent.model.client
        try:
            message = await client.messages.create(
                model=DEFAULT_ANTHROPIC_MODEL,
                max_tokens=8,
                messages=[{"role": "user", "content": "Return ok"}],
            )
        finally:
            await client.close()

        assert message.content[0].model_dump()["text"] == "ok"
        assert captured[0]["url"] == "https://proxy.test/v1/messages"
        headers = captured[0]["headers"]
        for name, value in expected.items():
            assert headers[name] == value
        for name in absent:
            assert name not in headers
        assert "ambient-key" not in headers.values()
        assert "ambient-token" not in headers.values()

    def test_both_credentials_warns(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Setting both credentials must log a both-headers-sent warning."""
        # Requirement: when both credentials are effectively set, Conductor
        # warns instead of silently shipping both auth headers (parity with
        # the Copilot provider's api_key/bearer_token warning).
        monkeypatch.delenv("ANTHROPIC_API_KEY")
        monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
        agent_def = AgentDef(name="both_agent")

        with caplog.at_level("WARNING"):
            pydantic_agent = build_agent(
                agent_def,
                system_prompt="",
                rendered_prompt="",
                api_key="sk-explicit",
                auth_token="bearer-token",
            )

        assert isinstance(pydantic_agent.model, AnthropicModel)
        assert any("Both api_key and auth_token" in r.message for r in caplog.records)


class TestToolSchemaSanitization:
    """Regression tests for the JSON schema attached to the Pydantic AI output tool."""

    def test_nullable_ranged_number_advertises_null_and_strips_internal_keys(self) -> None:
        """A nullable number with minimum/maximum must be advertised to the model
        as a type list that includes ``null``, must keep the ``minimum``/``maximum``
        keywords, and must never expose pydantic-internal ``ge``/``le``/``default``
        keys."""
        agent_def = AgentDef(
            name="ratio",
            output={
                "ratio": OutputField(
                    type="number",
                    minimum=0,
                    maximum=10,
                    nullable=True,
                )
            },
        )

        pydantic_agent = build_agent(
            agent_def,
            system_prompt="sys",
            rendered_prompt="p",
            default_model="claude-sonnet-5",
            api_key="sk-test-dummy",
        )

        schema = _extract_output_tool_schema(pydantic_agent)
        assert schema is not None
        ratio_schema = schema["properties"]["ratio"]
        assert "type" in ratio_schema
        assert isinstance(ratio_schema["type"], list)
        assert "null" in ratio_schema["type"]
        assert ratio_schema["minimum"] == 0
        assert ratio_schema["maximum"] == 10
        _assert_no_keys(schema, "ge", "le", "default")

    def test_ranged_number_never_exposes_ge_le(self) -> None:
        """A non-nullable ranged number must advertise ``minimum``/``maximum``
        while keeping the raw ``ge``/``le`` keys out of the tool schema."""
        agent_def = AgentDef(
            name="score",
            output={
                "score": OutputField(
                    type="number",
                    minimum=0,
                    maximum=10,
                )
            },
        )

        pydantic_agent = build_agent(
            agent_def,
            system_prompt="sys",
            rendered_prompt="p",
            default_model="claude-sonnet-5",
            api_key="sk-test-dummy",
        )

        schema = _extract_output_tool_schema(pydantic_agent)
        assert schema is not None
        score_schema = schema["properties"]["score"]
        # NumberType is ``int | float``, so the non-nullable schema keeps pydantic's
        # ``anyOf: [integer, number]`` shape rather than a single ``type``.
        assert "anyOf" in score_schema
        assert score_schema["minimum"] == 0
        assert score_schema["maximum"] == 10
        _assert_no_keys(schema, "ge", "le", "default")


class _AnthropicMessagesStub:
    """A finite, in-memory Messages endpoint with optional forcing support."""

    def __init__(self) -> None:
        self.allow_forcing = False
        self.replies: list[TextPart | ToolCallPart] = []
        self.requests: list[dict[str, Any]] = []

    def respond(self, request: httpx2.Request) -> httpx2.Response:
        assert request.method == "POST"
        assert (request.url.scheme, request.url.host, request.url.path) == (
            "https",
            "proxy.test",
            "/v1/messages",
        )
        assert request.url.query in {b"", b"beta=true"}
        assert request.headers["x-api-key"] == "test-key"
        assert "authorization" not in request.headers
        body = json.loads(request.content)
        self.requests.append(body)
        if not self.allow_forcing and body["tool_choice"]["type"] in {"any", "tool"}:
            return httpx2.Response(
                400,
                json={
                    "type": "error",
                    "error": {"type": "invalid_request_error", "message": "Forced tool choice"},
                },
            )

        assert self.replies, "Unexpected extra model request"
        reply = self.replies.pop(0)
        if isinstance(reply, ToolCallPart):
            block = {
                "type": "tool_use",
                "id": reply.tool_call_id,
                "name": reply.tool_name,
                "input": {},
            }
            delta = {"type": "input_json_delta", "partial_json": reply.args_as_json_str()}
            content = {**block, "input": json.loads(reply.args_as_json_str())}
            stop_reason = "tool_use"
        else:
            block = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": reply.content}
            content = {**block, "text": reply.content}
            stop_reason = "end_turn"

        message = {
            "id": f"msg_{len(self.requests)}",
            "type": "message",
            "role": "assistant",
            "model": body["model"],
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        if not body.get("stream"):
            return httpx2.Response(
                200, json={**message, "content": [content], "stop_reason": stop_reason}
            )
        events = [
            {"type": "message_start", "message": message},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                "usage": {"output_tokens": 1},
            },
            {"type": "message_stop"},
        ]
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text="".join(
                f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
            ),
        )

    def assert_output_requests(self, model: str, choices: Sequence[str]) -> None:
        assert [body["tool_choice"] for body in self.requests] == [
            {"type": choice} for choice in choices
        ]
        for body in self.requests:
            assert body["model"] == model
            assert "final_result" in {tool["name"] for tool in body["tools"]}
            assert "format" not in body.get("output_config", {})


@pytest.fixture
async def anthropic_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[_AnthropicMessagesStub]:
    stub = _AnthropicMessagesStub()
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(stub.respond)) as http_client:

        def sdk_client(**kwargs: Any) -> AsyncAnthropic:
            return AsyncAnthropic(http_client=http_client, **kwargs)

        monkeypatch.setattr(agent_builder, "AsyncAnthropic", sdk_client)
        yield stub


class TestAnthropicStructuredOutputWire:
    """Real agent, SDK and output validation behind a strict Messages fake."""

    @pytest.mark.parametrize(
        "model",
        [
            "claude-opus-5-5",
            "claude-sonnet-5-5",
            "claude-fable-5-1",
            "claude-mythos-5-1",
            *(
                ["claude-fable-5-2", "claude-mythos-5-2"]
                if Version(version("pydantic-ai-slim")) >= Version("2.80.0")
                else []
            ),
        ],
    )
    async def test_models_that_reject_forcing_still_validate_output(
        self, model: str, anthropic_messages: _AnthropicMessagesStub
    ) -> None:
        """A strict custom endpoint accepts auto with ToolOutput, not NativeOutput."""
        anthropic_messages.replies = [ToolCallPart("final_result", {"answer": "ok"}, "toolu_final")]
        agent = build_agent(
            AgentDef(name="answer", model=model, output={"answer": OutputField(type="string")}),
            system_prompt="",
            rendered_prompt="hi",
            api_key="test-key",
            base_url="https://proxy.test",
        )

        outcome = await run_with_interrupt(
            agent, "hi", interrupt_signal=None, event_callback=None, has_output_schema=True
        )

        assert outcome.result is not None
        assert outcome.result.output.model_dump() == {"answer": "ok"}
        anthropic_messages.assert_output_requests(model, ["auto"])

    @pytest.mark.parametrize("allow_forcing", [True, False], ids=["control", "strict-400"])
    async def test_forcing_profile_and_strict_400(
        self, allow_forcing: bool, anthropic_messages: _AnthropicMessagesStub
    ) -> None:
        """Sonnet 4.6 still forces output, and a proxy rejection is never retried."""
        model = "claude-sonnet-4-6"
        anthropic_messages.allow_forcing = allow_forcing
        anthropic_messages.replies = [ToolCallPart("final_result", {"answer": "ok"}, "toolu_final")]
        agent = build_agent(
            AgentDef(name="answer", model=model, output={"answer": OutputField(type="string")}),
            system_prompt="",
            rendered_prompt="hi",
            api_key="test-key",
            base_url="https://proxy.test",
        )

        async def run() -> BaseModel:
            outcome = await run_with_interrupt(
                agent, "hi", interrupt_signal=None, event_callback=None, has_output_schema=True
            )
            assert outcome.result is not None
            output = outcome.result.output
            assert isinstance(output, BaseModel)
            return output

        if allow_forcing:
            assert (await run()).model_dump() == {"answer": "ok"}
        else:
            with pytest.raises(ProviderError) as error:
                await execute_with_retry(
                    run,
                    retry_config=RetryConfig(max_attempts=2, base_delay=0, jitter=0),
                    event_callback=None,
                    agent_name="answer",
                )
            assert error.value.is_retryable is False
            cause = error.value.__cause__
            assert isinstance(cause, ModelHTTPError)
            assert cause.status_code == 400
            assert isinstance(cause.__cause__, BadRequestError)

        anthropic_messages.assert_output_requests(model, ["any"])

    @pytest.mark.parametrize(
        ("budget", "recovers"),
        [
            pytest.param(1, True, id="text-recovers"),
            pytest.param(0, False, id="text-no-budget"),
            pytest.param(1, False, id="text-exhausted"),
        ],
    )
    async def test_text_fallback_obeys_output_recovery_budget(
        self,
        budget: int,
        recovers: bool,
        anthropic_messages: _AnthropicMessagesStub,
    ) -> None:
        """Text never counts as structured success; one correction stays on auto."""
        model = "claude-sonnet-5-5"
        anthropic_messages.replies = [TextPart("unfinished") for _ in range(budget + 1)]
        if recovers:
            anthropic_messages.replies[1] = ToolCallPart(
                "final_result", {"answer": "ok"}, "toolu_final"
            )
        agent = build_agent(
            AgentDef(name="answer", model=model, output={"answer": OutputField(type="string")}),
            system_prompt="",
            rendered_prompt="hi",
            api_key="test-key",
            base_url="https://proxy.test",
            max_parse_recovery_attempts=budget,
        )
        recovery_events: list[dict[str, Any]] = []

        def record(event: str, payload: dict[str, Any]) -> None:
            if event == "agent_parse_recovery":
                recovery_events.append(payload)

        async def run() -> BaseModel:
            outcome = await run_with_interrupt(
                agent,
                "hi",
                interrupt_signal=None,
                event_callback=record,
                has_output_schema=True,
                max_parse_recovery_attempts=budget,
            )
            assert outcome.result is not None
            output = outcome.result.output
            assert isinstance(output, BaseModel)
            return output

        if recovers:
            assert (await run()).model_dump() == {"answer": "ok"}
        else:
            with pytest.raises(UnexpectedModelBehavior, match="output retries"):
                await run()

        anthropic_messages.assert_output_requests(model, ["auto"] * (budget + 1))
        assert len(recovery_events) == budget
        if budget:
            assert recovery_events[0]["attempt"] == 1
            assert recovery_events[0]["max_attempts"] == budget
            assert recovery_events[0]["reason"] == "syntax"
            assert recovery_events[0]["error"]

    async def test_lookup_result_survives_invalid_output_without_second_lookup(
        self, anthropic_messages: _AnthropicMessagesStub
    ) -> None:
        """A schema retry does not repeat lookup, and its wire history links the tool ID."""
        model = "claude-opus-5-5"
        calls: list[str] = []

        def lookup(key: str) -> str:
            calls.append(key)
            return "42"

        anthropic_messages.replies = [
            ToolCallPart("lookup", {"key": "item"}, "toolu_lookup"),
            ToolCallPart("final_result", {"ratio": -1}, "toolu_invalid"),
            ToolCallPart("final_result", {"ratio": 4}, "toolu_valid"),
        ]
        agent = build_agent(
            AgentDef(
                name="answer",
                model=model,
                output={"ratio": OutputField(type="number", minimum=0, maximum=10, nullable=True)},
            ),
            system_prompt="",
            rendered_prompt="hi",
            api_key="test-key",
            base_url="https://proxy.test",
            max_parse_recovery_attempts=1,
            tools=[lookup],
        )

        outcome = await run_with_interrupt(
            agent,
            "hi",
            interrupt_signal=None,
            event_callback=None,
            has_output_schema=True,
            max_parse_recovery_attempts=1,
        )

        assert outcome.result is not None
        assert outcome.result.output.model_dump() == {"ratio": 4}
        assert calls == ["item"]
        anthropic_messages.assert_output_requests(model, ["auto", "auto", "auto"])
        first, second, third = anthropic_messages.requests
        assert {tool["name"] for tool in first["tools"]} == {"lookup", "final_result"}
        schema = next(
            tool["input_schema"] for tool in first["tools"] if tool["name"] == "final_result"
        )
        ratio = schema["properties"]["ratio"]
        assert ratio["minimum"] == 0
        assert ratio["maximum"] == 10
        _assert_no_keys(schema, "ge", "le", "default")
        assert second["messages"][-2]["content"] == [
            {"type": "tool_use", "id": "toolu_lookup", "name": "lookup", "input": {"key": "item"}}
        ]
        lookup_result = second["messages"][-1]["content"][0]
        assert lookup_result["type"] == "tool_result"
        assert lookup_result["tool_use_id"] == "toolu_lookup"
        assert "42" in json.dumps(lookup_result["content"])
        correction = third["messages"][-1]["content"][0]
        assert correction["type"] == "tool_result"
        assert correction["tool_use_id"] == "toolu_invalid"
        assert correction["is_error"] is True


def _mock_anthropic_model(model_name: str, captured: list[dict[str, Any]]) -> AnthropicModel:
    """Return an ``AnthropicModel`` that records request bodies and answers offline."""
    import json

    from anthropic import AsyncAnthropic
    from pydantic_ai.providers.anthropic import AnthropicProvider

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        captured.append(body)
        if body.get("tools"):
            block = {"type": "tool_use", "id": "toolu_1", "name": "final_result", "input": {}}
            delta = {"type": "input_json_delta", "partial_json": '{"answer": "ok"}'}
        else:
            block = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": "ok"}
        message = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": model_name,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        if not body.get("stream"):
            content_block: dict[str, Any] = (
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "final_result",
                    "input": {"answer": "ok"},
                }
                if body.get("tools")
                else {"type": "text", "text": "ok"}
            )
            return httpx2.Response(
                200,
                json={
                    **message,
                    "content": [content_block],
                    "stop_reason": "end_turn",
                },
            )
        events: list[dict[str, Any]] = [
            {"type": "message_start", "message": message},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 1},
            },
            {"type": "message_stop"},
        ]
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text="".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events),
        )

    client = AsyncAnthropic(
        api_key="test-key",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )
    return AnthropicModel(model_name, provider=AnthropicProvider(anthropic_client=client))


_ADAPTIVE_CASES = [
    ("claude-opus-4-7", {"type": "adaptive"}),
    ("claude-opus-4-8", {"type": "adaptive"}),
    ("claude-opus-5-5", None),
    ("claude-sonnet-5-5", None),
    ("claude-haiku-5-5", None),
    ("claude-fable-5-2", None),
]


class TestAnthropicAdaptiveThinking:
    """Opus 4.7+ and Claude 5 take an effort level instead of ``budget_tokens``."""

    @pytest.mark.parametrize(("model_name", "thinking"), _ADAPTIVE_CASES)
    def test_agent_request_sends_effort(
        self,
        model_name: str,
        thinking: dict[str, str] | None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import asyncio
        import logging

        captured: list[dict[str, Any]] = []
        agent_def = AgentDef(
            name="a",
            model=model_name,
            reasoning=ReasoningConfig(effort="xhigh"),
            output={"answer": OutputField(type="string")},
        )
        with caplog.at_level(logging.WARNING):
            pydantic_agent = build_agent(
                agent_def, system_prompt="", rendered_prompt="hi", default_temperature=0.3
            )

        with pydantic_agent.override(model=_mock_anthropic_model(model_name, captured)):
            result = asyncio.run(pydantic_agent.run("hi"))

        assert result.output.model_dump() == {"answer": "ok"}
        assert captured[0]["output_config"]["effort"] == "xhigh"
        assert captured[0].get("thinking") == thinking
        assert "temperature" not in captured[0]
        warning_messages = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert any("a" in msg and model_name in msg and "0.3" in msg for msg in warning_messages)

    @pytest.mark.parametrize(("model_name", "thinking"), _ADAPTIVE_CASES)
    def test_agent_request_uses_runtime_defaults(
        self, model_name: str, thinking: dict[str, str] | None
    ) -> None:
        import asyncio

        captured: list[dict[str, Any]] = []
        agent_def = AgentDef(
            name="a",
            output={"answer": OutputField(type="string")},
        )
        pydantic_agent = build_agent(
            agent_def,
            system_prompt="",
            rendered_prompt="hi",
            default_model=model_name,
            default_reasoning_effort="high",
        )

        with pydantic_agent.override(model=_mock_anthropic_model(model_name, captured)):
            result = asyncio.run(pydantic_agent.run("hi"))

        assert result.output.model_dump() == {"answer": "ok"}
        assert captured[0]["output_config"]["effort"] == "high"
        assert captured[0].get("thinking") == thinking

    @pytest.mark.parametrize(("model_name", "thinking"), _ADAPTIVE_CASES)
    def test_agent_per_agent_effort_overrides_runtime_default(
        self, model_name: str, thinking: dict[str, str] | None
    ) -> None:
        import asyncio

        captured: list[dict[str, Any]] = []
        agent_def = AgentDef(
            name="a",
            reasoning=ReasoningConfig(effort="low"),
            output={"answer": OutputField(type="string")},
        )
        pydantic_agent = build_agent(
            agent_def,
            system_prompt="",
            rendered_prompt="hi",
            default_model=model_name,
            default_reasoning_effort="max",
        )

        with pydantic_agent.override(model=_mock_anthropic_model(model_name, captured)):
            result = asyncio.run(pydantic_agent.run("hi"))

        assert result.output.model_dump() == {"answer": "ok"}
        assert captured[0]["output_config"]["effort"] == "low"
        assert captured[0].get("thinking") == thinking

    @pytest.mark.parametrize(("model_name", "thinking"), _ADAPTIVE_CASES)
    def test_dialog_turn_request_sends_effort(
        self, model_name: str, thinking: dict[str, str] | None
    ) -> None:
        import asyncio

        captured: list[dict[str, Any]] = []
        provider = ClaudeProvider(api_key="test-key", default_reasoning_effort="max")

        with patch(
            "conductor.providers._pydantic_ai.agent_builder._resolve_anthropic_model",
            return_value=_mock_anthropic_model(model_name, captured),
        ):
            asyncio.run(provider.execute_dialog_turn("sys", "hi", model=model_name))

        assert captured[0]["output_config"]["effort"] == "max"
        assert captured[0].get("thinking") == thinking
        assert captured[0]["max_tokens"] == 64_000

    def test_budget_models_keep_budget_tokens(self) -> None:
        import asyncio

        captured: list[dict[str, Any]] = []
        provider = ClaudeProvider(api_key="test-key", default_reasoning_effort="max")

        with patch(
            "conductor.providers._pydantic_ai.agent_builder._resolve_anthropic_model",
            return_value=_mock_anthropic_model("claude-opus-4-6", captured),
        ):
            asyncio.run(provider.execute_dialog_turn("sys", "hi", model="claude-opus-4-6"))

        assert captured[0]["thinking"] == {"type": "enabled", "budget_tokens": 59_904}
        assert "output_config" not in captured[0]


class TestOpenAIReasoningProbeRealProfile:
    """Requirement (#715): the probe reads pydantic-ai's real dict-shaped profile."""

    def test_tri_state_results(self) -> None:
        from conductor.providers._pydantic_ai.agent_builder import (
            _openai_model_supports_reasoning as probe,
        )

        assert probe("o3-mini") is True
        assert probe("gpt-4o") is False
        assert probe("gpt-3.5-turbo") is False
        assert probe("gpt-6") is None
        assert probe("qwen3:8b") is None
        assert probe("gpt-4o", "http://localhost:11434/v1") is None
        assert probe("gpt-4o", "https://api.openai.com/v1") is False

    def test_reasoning_effort_rejected_on_gpt4o_default_endpoint(self) -> None:
        agent_def = AgentDef(
            name="reasoner", model="gpt-4o", reasoning=ReasoningConfig(effort="low")
        )
        with pytest.raises(ValidationError, match="does not support reasoning.effort"):
            build_agent(agent_def, system_prompt="", rendered_prompt="", backend="openai")

    def test_reasoning_effort_allowed_with_custom_base_url(self) -> None:
        agent_def = AgentDef(
            name="reasoner", model="llama3", reasoning=ReasoningConfig(effort="low")
        )
        agent = build_agent(
            agent_def,
            system_prompt="",
            rendered_prompt="",
            backend="openai",
            api_key="k",
            base_url="http://localhost:11434/v1",
        )
        assert agent.model_settings.get("openai_reasoning_effort") == "low"
