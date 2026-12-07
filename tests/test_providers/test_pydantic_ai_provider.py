"""Hermetic tests for ClaudeProvider after Pydantic AI rewrite.

Tests verify that ClaudeProvider.execute() and execute_dialog_turn() use the
new Pydantic AI pipeline end-to-end without network calls. They mock the
Pydantic AI model and the MCP manager resolution.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from pydantic import BaseModel
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RequestUsage

from conductor.config.schema import AgentDef, OutputField, RetryPolicy
from conductor.exceptions import ValidationError
from conductor.providers.claude import ClaudeProvider


@pytest.fixture(autouse=True)
def _ensure_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide a dummy API key so ClaudeProvider construction succeeds."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")


@pytest.fixture
def provider() -> ClaudeProvider:
    """Return a fresh ClaudeProvider instance using a dummy API key."""
    return ClaudeProvider(api_key="test-key")


@pytest.fixture
def no_mcp_manager(provider: ClaudeProvider) -> Any:
    """Disable MCP manager resolution so execute() does not spawn tools."""
    with patch.object(provider, "_get_mcp_manager_for_cwd", return_value=None) as mock:
        yield mock


def _build_text_agent(text: str) -> Agent[Any, str]:
    """Build a Pydantic AI text agent backed by TestModel."""
    return Agent(model=TestModel(custom_output_text=text), output_type=str)


def _build_structured_agent(model_cls: type[BaseModel], data: dict[str, Any]) -> Agent[Any, Any]:
    """Build a Pydantic AI structured-output agent backed by TestModel."""
    return Agent(
        model=TestModel(custom_output_args=data),
        output_type=model_cls,
    )


class TestExecuteHappyPath:
    """Tests for the normal execute() completion path."""

    async def test_execute_returns_text_agent_output(
        self, provider: ClaudeProvider, no_mcp_manager: Any
    ) -> None:
        """execute() returns text output from a TestModel-backed agent."""
        agent = AgentDef(name="greeter", model="test", prompt="say hi")
        with patch(
            "conductor.providers._pydantic_ai.agent_builder.build_agent",
            return_value=_build_text_agent("hello"),
        ):
            output = await provider.execute(agent, {}, "say hi")

        assert output.content == {"result": "hello"}
        assert output.partial is False
        assert output.model == "test"
        assert output.tokens_used is not None
        assert output.input_tokens is not None
        assert output.output_tokens is not None
        # Requirement: completed Pydantic AI runs expose resumable message history.
        assert output.continuation_state is not None

    async def test_execute_continuation_state_reaches_the_pydantic_run(
        self, provider: ClaudeProvider, no_mcp_manager: Any
    ) -> None:
        # Requirement: continuation_state handed to execute() is forwarded as
        # message_history into the Pydantic AI run — the inbound half of the
        # continuation contract, with user_prompt as the sole new turn.
        agent = AgentDef(name="greeter", model="test", prompt="say hi")
        with patch(
            "conductor.providers._pydantic_ai.agent_builder.build_agent",
            return_value=_build_text_agent("first"),
        ):
            first = await provider.execute(agent, {}, "say hi")
        history = first.continuation_state

        from conductor.providers._pydantic_ai import interrupt as interrupt_mod

        real_run_with_interrupt = interrupt_mod.run_with_interrupt
        captured: dict[str, Any] = {}

        async def spy_run_with_interrupt(*args: Any, **kwargs: Any) -> Any:
            captured.update(kwargs)
            return await real_run_with_interrupt(*args, **kwargs)

        with (
            patch(
                "conductor.providers._pydantic_ai.agent_builder.build_agent",
                return_value=_build_text_agent("corrected"),
            ),
            patch.object(interrupt_mod, "run_with_interrupt", new=spy_run_with_interrupt),
        ):
            second = await provider.execute(
                agent, {}, "validation feedback", continuation_state=history
            )

        assert captured["message_history"] is history
        assert captured["user_prompt"] == "validation feedback"
        continued = second.continuation_state
        assert continued[: len(history)] == history


class TestExecuteStructuredOutput:
    """Tests for the structured-output execute() path."""

    async def test_execute_returns_validated_structured_output(
        self, provider: ClaudeProvider, no_mcp_manager: Any
    ) -> None:
        """execute() returns validated structured output from a Pydantic model."""

        class AnswerModel(BaseModel):
            answer: str

        agent = AgentDef(
            name="greeter",
            model="test",
            prompt="say hi",
            output={"answer": OutputField(type="string")},
        )
        with patch(
            "conductor.providers._pydantic_ai.agent_builder.build_agent",
            return_value=_build_structured_agent(AnswerModel, {"answer": "hello"}),
        ):
            output = await provider.execute(agent, {}, "say hi")

        assert output.content == {"answer": "hello"}
        assert output.partial is False


class TestExecuteInterrupt:
    """Tests for the interrupt-aware execute() path."""

    async def test_execute_with_interrupt_returns_partial_output(
        self, provider: ClaudeProvider, no_mcp_manager: Any
    ) -> None:
        """execute() returns a partial AgentOutput when interrupt fires before the run."""
        agent = AgentDef(name="interrupted", model="test", prompt="do work")
        signal = asyncio.Event()
        signal.set()

        with patch(
            "conductor.providers._pydantic_ai.agent_builder.build_agent",
            return_value=_build_text_agent("partial"),
        ):
            output = await provider.execute(agent, {}, "do work", interrupt_signal=signal)

        assert output.partial is True
        assert output.content == {"result": "partial"}

    async def test_execute_with_interrupt_reports_partial_token_usage(
        self, provider: ClaudeProvider, no_mcp_manager: Any
    ) -> None:
        """Interrupted runs map the model's input/output usage onto AgentOutput."""

        def respond(messages: list[Any], info: AgentInfo) -> ModelResponse:
            return ModelResponse(
                parts=[TextPart("partial")],
                usage=RequestUsage(input_tokens=11, output_tokens=7),
            )

        agent = AgentDef(name="interrupted", model="test", prompt="do work")
        signal = asyncio.Event()
        signal.set()

        with patch(
            "conductor.providers._pydantic_ai.agent_builder.build_agent",
            return_value=Agent(model=FunctionModel(respond), output_type=str),
        ):
            output = await provider.execute(agent, {}, "do work", interrupt_signal=signal)

        assert output.partial is True
        assert output.input_tokens == 11
        assert output.output_tokens == 7
        assert output.tokens_used == 18

    async def test_execute_with_interrupt_reports_partial_cache_usage(
        self, provider: ClaudeProvider, no_mcp_manager: Any
    ) -> None:
        """Interrupted runs keep the cache breakdown used for cost estimates."""

        def respond(messages: list[Any], info: AgentInfo) -> ModelResponse:
            return ModelResponse(
                parts=[TextPart("partial")],
                usage=RequestUsage(
                    input_tokens=100,
                    output_tokens=7,
                    cache_read_tokens=60,
                    cache_write_tokens=30,
                ),
            )

        agent = AgentDef(name="interrupted", model="test", prompt="do work")
        signal = asyncio.Event()
        signal.set()

        with patch(
            "conductor.providers._pydantic_ai.agent_builder.build_agent",
            return_value=Agent(model=FunctionModel(respond), output_type=str),
        ):
            output = await provider.execute(agent, {}, "do work", interrupt_signal=signal)

        assert output.partial is True
        assert output.cache_read_tokens == 60
        assert output.cache_write_tokens == 30


class TestRetryHistory:
    """Tests for retry-history capture."""

    async def test_execute_records_retry_history(
        self, provider: ClaudeProvider, no_mcp_manager: Any
    ) -> None:
        """execute() records agent_retry events in get_retry_history()."""

        def event_callback(event_type: str, data: dict[str, Any]) -> None:
            if event_type == "agent_retry":
                pass

        agent = AgentDef(name="retry_agent", model="test", prompt="work")
        with patch(
            "conductor.providers._pydantic_ai.agent_builder.build_agent",
            return_value=_build_text_agent("hello"),
        ):
            await provider.execute(
                agent,
                {},
                "work",
                event_callback=event_callback,
            )

        # No retry happened in the happy path, so history should be empty.
        assert provider.get_retry_history() == []


class TestProviderConstructionForwarding:
    """Tests that ClaudeProvider forwards construction settings to build_agent."""

    async def test_execute_forwards_auth_token_and_timeout(self) -> None:
        """execute() passes auth_token and timeout to build_agent."""
        provider = ClaudeProvider(auth_token="bearer-token", timeout=120.0)
        agent = AgentDef(name="forwarded", model="test", prompt="work")
        captured_kwargs: dict[str, Any] = {}

        def spy_build_agent(*args: Any, **kwargs: Any) -> Agent[Any, Any]:
            captured_kwargs.update(kwargs)
            return _build_text_agent("hello")

        with (
            patch(
                "conductor.providers._pydantic_ai.agent_builder.build_agent",
                side_effect=spy_build_agent,
            ),
            patch.object(provider, "_get_mcp_manager_for_cwd", return_value=None),
        ):
            await provider.execute(agent, {}, "work")

        assert captured_kwargs.get("auth_token") == "bearer-token"
        assert captured_kwargs.get("timeout") == 120.0

    async def test_execute_forwards_parse_recovery_attempts(self) -> None:
        # Requirement: per-agent parse recovery config controls Pydantic AI output retries.
        provider = ClaudeProvider(api_key="test-key")
        agent = AgentDef(
            name="custom-recovery",
            model="test",
            prompt="work",
            retry=RetryPolicy(max_parse_recovery_attempts=4),
        )
        captured_kwargs: dict[str, Any] = {}

        def spy_build_agent(*args: Any, **kwargs: Any) -> Agent[Any, Any]:
            captured_kwargs.update(kwargs)
            return _build_text_agent("hello")

        with (
            patch(
                "conductor.providers._pydantic_ai.agent_builder.build_agent",
                side_effect=spy_build_agent,
            ),
            patch.object(provider, "_get_mcp_manager_for_cwd", return_value=None),
        ):
            await provider.execute(agent, {}, "work")

        assert captured_kwargs.get("max_parse_recovery_attempts") == 4

    async def test_dialog_turn_forwards_auth_token_and_timeout(self) -> None:
        """execute_dialog_turn() passes auth_token and timeout to _resolve_anthropic_model."""
        provider = ClaudeProvider(auth_token="bearer-token", timeout=120.0)

        async def fake_run(*args: Any, **kwargs: Any) -> Any:
            class FakeResult:
                output = "dialog reply"

            return FakeResult()

        with (
            patch(
                "conductor.providers._pydantic_ai.agent_builder._resolve_anthropic_model"
            ) as mock_resolve_model,
            patch("pydantic_ai.Agent") as mock_agent_cls,
        ):
            mock_agent = mock_agent_cls.return_value
            mock_agent.run = fake_run
            await provider.execute_dialog_turn(
                "system prompt",
                "user message",
                history=[],
            )

        kwargs = mock_resolve_model.call_args.kwargs
        assert kwargs.get("auth_token") == "bearer-token"
        assert kwargs.get("timeout") == 120.0


class TestExecuteDialogTurn:
    """Tests for the dialog-turn path."""

    async def test_execute_dialog_turn_returns_text(self, provider: ClaudeProvider) -> None:
        """execute_dialog_turn() returns the Pydantic AI text response."""

        async def fake_run(*args: Any, **kwargs: Any) -> Any:
            class FakeResult:
                output = "dialog reply"

            return FakeResult()

        with (
            patch("conductor.providers._pydantic_ai.agent_builder._resolve_anthropic_model"),
            patch("pydantic_ai.Agent") as mock_agent_cls,
        ):
            mock_agent = mock_agent_cls.return_value
            mock_agent.run = fake_run
            result = await provider.execute_dialog_turn(
                "system prompt",
                "user message",
                history=[{"role": "user", "content": "previous"}],
                model="test",
            )

        assert result == "dialog reply"


class TestExecuteDialogTurnReasoning:
    """Tests for reasoning effort validation in dialog turns."""

    async def test_dialog_turn_rejects_non_thinking_model_with_reasoning(
        self, provider: ClaudeProvider, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """execute_dialog_turn() raises ValidationError for reasoning on non-thinking models."""
        monkeypatch.setattr(provider, "_default_reasoning_effort", "medium")

        with pytest.raises(ValidationError):
            await provider.execute_dialog_turn(
                "system",
                "user",
                model="claude-3-5-sonnet-latest",
            )


class TestMCPToolFilter:
    """Tests for MCP tool filtering semantics."""

    async def test_empty_resolved_filter_does_not_exclude_mcp_tools(
        self, provider: ClaudeProvider
    ) -> None:
        # Requirement: issue #37 — an empty resolved filter grants all tools when unspecified.
        mock_mcp = MagicMock()
        mock_mcp.get_all_tools.return_value = [
            {
                "name": "filesystem__read_file",
                "description": "Read a file from the filesystem",
                "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
                "server": "filesystem",
                "original_name": "read_file",
            }
        ]

        provider._mcp_managers = {os.getcwd(): mock_mcp}
        captured_toolsets: list[Any] = []

        def spy_build_agent(*args: Any, **kwargs: Any) -> Any:
            captured_toolsets.extend(kwargs.get("toolsets", []))
            return _build_text_agent("hello")

        agent = AgentDef(name="reader", model="test", prompt="Read the file")

        with patch(
            "conductor.providers._pydantic_ai.agent_builder.build_agent",
            side_effect=spy_build_agent,
        ):
            await provider.execute(
                agent=agent,
                context={},
                rendered_prompt="Read the file",
                tools=[],
            )

        assert len(captured_toolsets) == 1
        tools = await captured_toolsets[0].get_tools(None)
        assert "filesystem__read_file" in tools

    async def test_explicit_empty_agent_tools_exclude_mcp_tools(
        self, provider: ClaudeProvider
    ) -> None:
        # Requirement: a synthetic validator's explicit tools=[] disables workflow MCP tools.
        mock_mcp = MagicMock()
        mock_mcp.get_all_tools.return_value = [
            {
                "name": "filesystem__read_file",
                "description": "Read a file from the filesystem",
                "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
                "server": "filesystem",
                "original_name": "read_file",
            }
        ]

        provider._mcp_managers = {os.getcwd(): mock_mcp}

        captured_toolsets: list[Any] = []

        def spy_build_agent(*args: Any, **kwargs: Any) -> Any:
            captured_toolsets.extend(kwargs.get("toolsets", []))
            return _build_text_agent("hello")

        agent = AgentDef(name="validator", model="test", prompt="Validate", tools=[])

        with patch(
            "conductor.providers._pydantic_ai.agent_builder.build_agent",
            side_effect=spy_build_agent,
        ):
            await provider.execute(
                agent=agent,
                context={},
                rendered_prompt="Validate",
                tools=[],
            )

        assert len(captured_toolsets) == 1
        mcp_toolset = captured_toolsets[0]

        tools = await mcp_toolset.get_tools(None)
        assert tools == {}
