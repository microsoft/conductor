"""Unit tests for the HermesProvider implementation."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import MagicMock, Mock, patch

import pytest

from conductor.config.schema import AgentDef, OutputField, ReasoningConfig
from conductor.exceptions import ProviderError, ValidationError
from conductor.providers.hermes import _MAX_SCHEMA_DEPTH, HermesProvider, _build_prompt_schema


def _make_agent(
    name: str = "test_agent",
    model: str | None = None,
    output: dict[str, OutputField] | None = None,
    max_agent_iterations: int | None = None,
    max_session_seconds: float | None = None,
    tools: list[str] | None = None,
    system_prompt: str | None = None,
    reasoning: ReasoningConfig | None = None,
) -> AgentDef:
    return AgentDef(
        name=name,
        model=model,
        output=output,
        max_agent_iterations=max_agent_iterations,
        max_session_seconds=max_session_seconds,
        tools=tools,
        system_prompt=system_prompt,
        reasoning=reasoning,
    )


def _make_result(
    final_response: str = "hello",
    completed: bool = True,
    failed: bool = False,
    partial: bool = False,
    error: str | None = None,
    model: str | None = "anthropic/claude-sonnet-4",
    input_tokens: int | None = 10,
    output_tokens: int | None = 20,
    total_tokens: int | None = 30,
    api_calls: int | None = 1,
) -> dict[str, Any]:
    return {
        "final_response": final_response,
        "completed": completed,
        "failed": failed,
        "partial": partial,
        "error": error,
        "messages": [],
        "api_calls": api_calls,
        "model": model,
        "provider": "anthropic",
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
    }


class TestHermesProviderInit:
    @patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", False)
    def test_raises_when_sdk_not_installed(self) -> None:
        with pytest.raises(ProviderError, match="hermes-agent"):
            HermesProvider()

    @patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True)
    @patch("conductor.providers.hermes.AIAgent", MagicMock())
    def test_init_defaults(self) -> None:
        p = HermesProvider()
        assert p._default_model is None
        assert p._default_max_agent_iterations is None
        assert p._default_max_session_seconds is None

    @patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True)
    @patch("conductor.providers.hermes.AIAgent", MagicMock())
    def test_init_custom(self) -> None:
        p = HermesProvider(model="openai/gpt-4o", max_agent_iterations=25)
        assert p._default_model == "openai/gpt-4o"
        assert p._default_max_agent_iterations == 25


class TestHermesValidateConnection:
    @patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", False)
    def test_returns_false_when_sdk_missing(self) -> None:
        p = object.__new__(HermesProvider)
        result = asyncio.run(p.validate_connection())
        assert result is False

    @patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True)
    @patch("conductor.providers.hermes.AIAgent", MagicMock())
    def test_returns_true_when_sdk_available(self) -> None:
        p = object.__new__(HermesProvider)
        result = asyncio.run(p.validate_connection())
        assert result is True


class TestHermesExecute:
    async def test_managed_workspace_refused_before_sdk(self, tmp_path: Path) -> None:
        # Requirement: managed context is refused before model resolution or SDK construction.
        from conductor.execution.local_process_scope import LocalProcessScopeController
        from conductor.execution.types import ManagedWorkspaceContext

        controller = LocalProcessScopeController(str(tmp_path), "unsupported-hermes")
        context = ManagedWorkspaceContext(str(tmp_path), "unsupported-hermes", controller)
        provider = object.__new__(HermesProvider)
        try:
            with (
                patch("conductor.providers.hermes.AIAgent") as sdk,
                pytest.raises(ProviderError) as error,
            ):
                await provider.execute(_make_agent(), {}, "hello", managed_workspace=context)
            assert error.value.is_retryable is False
            assert error.value.provider_name == "hermes"
            assert provider.CAPABILITIES is not None
            assert not provider.CAPABILITIES.managed_local_workspace
            sdk.assert_not_called()
            assert controller.proofs == ()
        finally:
            assert (await controller.close()).status == "released"

    @pytest.fixture()
    def provider(self) -> HermesProvider:
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            return HermesProvider(model="anthropic/claude-sonnet-4", max_agent_iterations=10)

    def _run(self, coro: Any) -> Any:
        return asyncio.run(coro)

    @pytest.mark.parametrize("explicit_none", [False, True])
    def test_plain_text_no_schema(self, provider: HermesProvider, explicit_none: bool) -> None:
        # Requirement: explicit None keeps the legacy SDK payload and output.
        agent = _make_agent()
        result_dict = _make_result(final_response="world")

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = result_dict
            mock_cls.return_value = mock_instance

            if explicit_none:
                output = self._run(provider.execute(agent, {}, "say hello", managed_workspace=None))
            else:
                output = self._run(provider.execute(agent, {}, "say hello"))
            mock_cls.assert_called_once_with(
                quiet_mode=True, model="anthropic/claude-sonnet-4", max_iterations=10
            )

        assert output.content == {"text": "world"}
        assert output.raw_response["final_response"] == "world"

    def test_json_schema_appends_instruction(self, provider: HermesProvider) -> None:
        schema = {"answer": OutputField(type="string")}
        agent = _make_agent(output=schema)
        result_dict = _make_result(final_response='{"answer": "pong"}')

        captured_prompts: list[str] = []

        def fake_run_conv(prompt: str, **kwargs: Any) -> dict[str, Any]:
            captured_prompts.append(prompt)
            return result_dict

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.side_effect = fake_run_conv
            mock_cls.return_value = mock_instance

            output = self._run(provider.execute(agent, {}, "answer this"))

        assert "MUST respond with a JSON object matching this schema" in captured_prompts[0]
        assert output.content == {"answer": "pong"}

    def test_json_schema_validation_error(self, provider: HermesProvider) -> None:
        schema = {"answer": OutputField(type="string")}
        agent = _make_agent(output=schema)
        # Missing required field 'answer' — recovery loop exhausted
        result_dict = _make_result(final_response='{"wrong": "field"}')

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = result_dict
            mock_cls.return_value = mock_instance

            # Exhausted recovery re-raises the original ValidationError so the
            # offending field survives instead of being flattened into a
            # generic parse error.
            with pytest.raises(ValidationError, match="Missing required output field: answer"):
                self._run(provider.execute(agent, {}, "answer this"))

    def test_json_syntax_error_still_raises_provider_error(self, provider: HermesProvider) -> None:
        """A genuine syntax failure keeps the ProviderError contract."""
        schema = {"answer": OutputField(type="string")}
        agent = _make_agent(output=schema)
        result_dict = _make_result(final_response="not json at all {{{")

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = result_dict
            mock_cls.return_value = mock_instance

            with pytest.raises(ProviderError, match="Failed to parse structured output"):
                self._run(provider.execute(agent, {}, "answer this"))

    def test_passes_model_to_aiagent(self, provider: HermesProvider) -> None:
        agent = _make_agent(model="openai/gpt-4o")

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            self._run(provider.execute(agent, {}, "hello"))

        _, kwargs = mock_cls.call_args
        assert kwargs["model"] == "openai/gpt-4o"

    def test_uses_provider_default_model_when_agent_has_none(
        self, provider: HermesProvider
    ) -> None:
        agent = _make_agent(model=None)

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            self._run(provider.execute(agent, {}, "hello"))

        _, kwargs = mock_cls.call_args
        assert kwargs["model"] == "anthropic/claude-sonnet-4"

    def test_omits_model_when_neither_set(self) -> None:
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            provider_no_model = HermesProvider()

        agent = _make_agent(model=None)

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            self._run(provider_no_model.execute(agent, {}, "hello"))

        _, kwargs = mock_cls.call_args
        assert "model" not in kwargs

    def test_passes_max_iterations(self, provider: HermesProvider) -> None:
        agent = _make_agent(max_agent_iterations=42)

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            self._run(provider.execute(agent, {}, "hello"))

        _, kwargs = mock_cls.call_args
        assert kwargs["max_iterations"] == 42

    def test_quiet_mode_always_set(self, provider: HermesProvider) -> None:
        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            self._run(provider.execute(agent, {}, "hello"))

        _, kwargs = mock_cls.call_args
        assert kwargs["quiet_mode"] is True

    def test_skip_flags_omitted_by_default(self, provider: HermesProvider) -> None:
        """When skip_memory/skip_context_files are not configured, they are omitted
        from agent_kwargs so the hermes-agent library defaults apply (False)."""
        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            self._run(provider.execute(agent, {}, "hello"))

        _, kwargs = mock_cls.call_args
        assert "skip_context_files" not in kwargs
        assert "skip_memory" not in kwargs

    def test_skip_memory_true_forwarded(self) -> None:
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            provider = HermesProvider(skip_memory=True)

        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            asyncio.run(provider.execute(agent, {}, "hello"))

        _, kwargs = mock_cls.call_args
        assert kwargs["skip_memory"] is True

    def test_skip_context_files_true_forwarded(self) -> None:
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            provider = HermesProvider(skip_context_files=True)

        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            asyncio.run(provider.execute(agent, {}, "hello"))

        _, kwargs = mock_cls.call_args
        assert kwargs["skip_context_files"] is True

    def test_skip_flags_false_forwarded(self) -> None:
        """Explicit False is forwarded (though it matches library default)."""
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            provider = HermesProvider(skip_memory=False, skip_context_files=False)

        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            asyncio.run(provider.execute(agent, {}, "hello"))

        _, kwargs = mock_cls.call_args
        assert kwargs["skip_memory"] is False
        assert kwargs["skip_context_files"] is False

    def test_token_counts_populated(self, provider: HermesProvider) -> None:
        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result(
                input_tokens=100, output_tokens=50, total_tokens=150
            )
            mock_cls.return_value = mock_instance

            output = self._run(provider.execute(agent, {}, "hello"))

        assert output.input_tokens == 100
        assert output.output_tokens == 50
        assert output.tokens_used == 150

    def test_cached_prompt_tokens_are_included_in_input_tokens(
        self, provider: HermesProvider
    ) -> None:
        """Hermes' ``input_tokens`` excludes cache; conductor's must include it."""
        result = _make_result(input_tokens=100, output_tokens=50, total_tokens=1150, api_calls=1)
        result.update(prompt_tokens=1100, cache_read_tokens=900, cache_write_tokens=100)
        with patch("conductor.providers.hermes.AIAgent", create=True) as mock_agent:
            mock_agent.return_value.run_conversation.return_value = result
            output = self._run(provider.execute(_make_agent(), {}, "p"))

        assert output.input_tokens == 1100
        assert output.cache_read_tokens == 900
        assert output.cache_write_tokens == 100
        assert output.last_call_input_tokens == 1100
        assert output.tokens_used == 1150

    def test_last_call_input_tokens_populated_for_single_call_run(
        self, provider: HermesProvider
    ) -> None:
        """A single-call run's aggregate *is* one call's prompt (issue #412)."""
        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result(
                input_tokens=100, api_calls=1
            )
            mock_cls.return_value = mock_instance

            output = self._run(provider.execute(agent, {}, "hello"))

        assert output.last_call_input_tokens == 100

    def test_last_call_input_tokens_none_for_multi_call_run(self, provider: HermesProvider) -> None:
        """A multi-call run's aggregate does not describe any single call."""
        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result(
                input_tokens=100, api_calls=3
            )
            mock_cls.return_value = mock_instance

            output = self._run(provider.execute(agent, {}, "hello"))

        assert output.last_call_input_tokens is None

    def test_last_call_input_tokens_none_after_parse_recovery(
        self, provider: HermesProvider
    ) -> None:
        """A recovery call spins up a fresh AIAgent whose usage never reaches
        `result`, so the prompt size of the actual last call is unknown."""
        schema = {"answer": OutputField(type="string")}
        agent = _make_agent(output=schema)

        call_count = {"n": 0}

        def fake_run_conv(prompt: str, **kwargs: Any) -> dict[str, Any]:
            call_count["n"] += 1
            if call_count["n"] == 1:
                return _make_result(final_response='{"wrong": "field"}', api_calls=1)
            return _make_result(final_response='{"answer": "pong"}', api_calls=1)

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.side_effect = fake_run_conv
            mock_cls.return_value = mock_instance

            output = self._run(provider.execute(agent, {}, "answer this"))

        assert output.content == {"answer": "pong"}
        assert output.last_call_input_tokens is None

    def test_parse_recovery_accumulates_token_usage(self, provider: HermesProvider) -> None:
        """Token usage from parse-recovery calls is added to the initial run's usage."""
        schema = {"answer": OutputField(type="string")}
        agent = _make_agent(output=schema)

        call_count = {"n": 0}

        def fake_run_conv(prompt: str, **kwargs: Any) -> dict[str, Any]:
            call_count["n"] += 1
            if call_count["n"] == 1:
                res = _make_result(
                    final_response='{"wrong": "field"}',
                    input_tokens=100,
                    output_tokens=20,
                    total_tokens=170,
                    api_calls=1,
                )
                res.update(cache_read_tokens=40, cache_write_tokens=10)
                return res
            res = _make_result(
                final_response='{"answer": "pong"}',
                input_tokens=150,
                output_tokens=30,
                total_tokens=265,
                api_calls=1,
            )
            res.update(cache_read_tokens=80, cache_write_tokens=5)
            return res

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.side_effect = fake_run_conv
            mock_cls.return_value = mock_instance

            output = self._run(provider.execute(agent, {}, "answer this"))

        assert output.content == {"answer": "pong"}
        assert output.input_tokens == 385
        assert output.output_tokens == 50
        assert output.cache_read_tokens == 120
        assert output.cache_write_tokens == 15
        assert output.tokens_used == 435
        assert output.last_call_input_tokens is None

    def test_parse_recovery_accumulates_usage_across_multiple_attempts(
        self, provider: HermesProvider
    ) -> None:
        """Multiple recovery attempts all contribute to the reported token totals."""
        schema = {"answer": OutputField(type="string")}
        agent = _make_agent(output=schema)

        responses = [
            _make_result(
                final_response="not json",
                input_tokens=100,
                output_tokens=10,
                total_tokens=110,
            ),
            _make_result(
                final_response='{"wrong": "field"}',
                input_tokens=120,
                output_tokens=15,
                total_tokens=135,
            ),
            _make_result(
                final_response='{"answer": "ok"}',
                input_tokens=140,
                output_tokens=20,
                total_tokens=160,
            ),
        ]

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.side_effect = responses
            mock_cls.return_value = mock_instance

            output = self._run(provider.execute(agent, {}, "answer this"))

        assert output.content == {"answer": "ok"}
        assert output.input_tokens == 360
        assert output.output_tokens == 45
        assert output.tokens_used == 405

    def test_parse_recovery_preserves_usage_when_recovery_omits_tokens(
        self, provider: HermesProvider
    ) -> None:
        """Missing token fields on a recovery result do not clobber initial usage."""
        schema = {"answer": OutputField(type="string")}
        agent = _make_agent(output=schema)

        responses = [
            _make_result(
                final_response="not json",
                input_tokens=100,
                output_tokens=20,
                total_tokens=120,
            ),
            {"final_response": '{"answer": "ok"}', "messages": []},
        ]

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.side_effect = responses
            mock_cls.return_value = mock_instance

            output = self._run(provider.execute(agent, {}, "answer this"))

        assert output.content == {"answer": "ok"}
        assert output.input_tokens == 100
        assert output.output_tokens == 20
        assert output.tokens_used == 120

    def test_session_metadata_in_raw_response(self, provider: HermesProvider) -> None:
        agent = _make_agent()
        result_dict = _make_result(final_response="hi", model="openai/gpt-4o")

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = result_dict
            mock_cls.return_value = mock_instance

            output = self._run(provider.execute(agent, {}, "hello"))

        assert output.raw_response["model"] == "openai/gpt-4o"
        assert "messages" in output.raw_response
        assert "api_calls" in output.raw_response

    def test_raises_provider_error_on_failed_result(self, provider: HermesProvider) -> None:
        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result(
                failed=True, final_response=None, error="quota exhausted"
            )
            mock_cls.return_value = mock_instance

            with pytest.raises(ProviderError, match="quota exhausted"):
                self._run(provider.execute(agent, {}, "hello"))

    def test_raises_provider_error_on_none_final_response(self, provider: HermesProvider) -> None:
        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result(
                final_response=None, completed=False, error="truncated"
            )
            mock_cls.return_value = mock_instance

            with pytest.raises(ProviderError, match="no final response"):
                self._run(provider.execute(agent, {}, "hello"))

    def test_raises_provider_error_on_sdk_exception(self, provider: HermesProvider) -> None:
        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.side_effect = RuntimeError("network error")
            mock_cls.return_value = mock_instance

            with pytest.raises(ProviderError, match="network error"):
                self._run(provider.execute(agent, {}, "hello"))

    def test_event_callback_fires(self, provider: HermesProvider) -> None:
        agent = _make_agent()
        events: list[tuple[str, dict]] = []

        def cb(event: str, data: dict) -> None:
            events.append((event, data))

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result(final_response="hi")
            mock_cls.return_value = mock_instance

            self._run(provider.execute(agent, {}, "hello", event_callback=cb))

        # agent_turn_start fires before the executor call
        event_types = [e[0] for e in events]
        assert "agent_turn_start" in event_types
        turn_start = next(d for t, d in events if t == "agent_turn_start")
        assert turn_start == {"turn": "awaiting_model"}

        # Streaming callbacks are wired into AIAgent constructor
        _, kwargs = mock_cls.call_args
        assert "stream_delta_callback" in kwargs
        assert "reasoning_callback" in kwargs

    def test_streaming_callback_emits_events(self, provider: HermesProvider) -> None:
        """Verify that stream_delta_callback and reasoning_callback emit events."""
        agent = _make_agent()
        events: list[tuple[str, dict]] = []

        def cb(event: str, data: dict) -> None:
            events.append((event, data))

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result(final_response="hi")
            mock_cls.return_value = mock_instance

            self._run(provider.execute(agent, {}, "hello", event_callback=cb))

            # Simulate what hermes does: invoke the callbacks
            _, kwargs = mock_cls.call_args
            kwargs["stream_delta_callback"]("hello ")
            kwargs["stream_delta_callback"]("world")
            kwargs["reasoning_callback"]("thinking...")

        msg_events = [(t, d) for t, d in events if t == "agent_message"]
        assert len(msg_events) == 2
        assert msg_events[0][1] == {"content": "hello "}
        assert msg_events[1][1] == {"content": "world"}

        reason_events = [(t, d) for t, d in events if t == "agent_reasoning"]
        assert len(reason_events) == 1
        assert reason_events[0][1] == {"content": "thinking..."}

    def test_interrupt_signal_raises_provider_error(self, provider: HermesProvider) -> None:
        # A pre-set interrupt must win while the SDK conversation cannot complete.
        agent = _make_agent()
        release_conversation = Event()

        def finish_after_release(
            _prompt: str,
            *,
            system_message: str | None,
            conversation_history: list[dict[str, Any]] | None,
        ) -> dict[str, Any]:
            assert release_conversation.wait(timeout=10)
            return _make_result()

        async def run_with_pre_set_interrupt() -> None:
            interrupt = asyncio.Event()
            interrupt.set()  # already set before execute — wins the race immediately

            try:
                with patch("conductor.providers.hermes.AIAgent") as mock_cls:
                    mock_cls.return_value.run_conversation.side_effect = finish_after_release
                    async with asyncio.timeout(5):
                        with pytest.raises(ProviderError, match="interrupted"):
                            await provider.execute(agent, {}, "hello", interrupt_signal=interrupt)
            finally:
                release_conversation.set()

        asyncio.run(run_with_pre_set_interrupt())


class TestHermesContinuation:
    """Continuation state carries the completed run's messages into the next turn."""

    @pytest.fixture()
    def provider(self) -> HermesProvider:
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            return HermesProvider(model="anthropic/claude-sonnet-4", max_agent_iterations=10)

    def _run(self, coro: Any) -> Any:
        return asyncio.run(coro)

    def test_completed_run_exposes_messages_as_continuation_state(
        self, provider: HermesProvider
    ) -> None:
        # Requirement: a completed run's message list is resumable as
        # continuation state.
        history = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": '{"answer": "pong"}'},
        ]
        result_dict = _make_result(final_response='{"answer": "pong"}')
        result_dict["messages"] = history
        agent = _make_agent(output={"answer": OutputField(type="string")})

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = result_dict
            mock_cls.return_value = mock_instance

            output = self._run(provider.execute(agent, {}, "answer this"))

        assert output.continuation_state is history

    def test_continuation_state_is_forwarded_as_conversation_history(
        self, provider: HermesProvider
    ) -> None:
        # Requirement: continuation_state handed to execute() reaches
        # run_conversation as conversation_history, with rendered_prompt as
        # the sole new user turn — the inbound half of the contract.
        history = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": "draft"},
        ]
        result_dict = _make_result(final_response="revised")
        captured: dict[str, Any] = {}

        def fake_run_conv(prompt: str, **kwargs: Any) -> dict[str, Any]:
            captured["prompt"] = prompt
            captured.update(kwargs)
            return result_dict

        agent = _make_agent()
        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.side_effect = fake_run_conv
            mock_cls.return_value = mock_instance

            self._run(
                provider.execute(agent, {}, "validation feedback", continuation_state=history)
            )

        assert captured["conversation_history"] is history
        assert captured["prompt"] == "validation feedback"

    def test_parse_recovery_run_leaves_continuation_state_unset(
        self, provider: HermesProvider
    ) -> None:
        # Requirement: an output recovered by a fresh correction conversation
        # is not resumable from the original run's messages — those end in
        # the unrecovered answer, not the one the validator graded.
        schema = {"answer": OutputField(type="string")}
        agent = _make_agent(output=schema)
        responses = iter(
            [
                _make_result(final_response='{"wrong": "field"}'),
                _make_result(final_response='{"answer": "fixed"}'),
            ]
        )

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.side_effect = lambda *a, **k: next(responses)
            mock_cls.return_value = mock_instance

            output = self._run(provider.execute(agent, {}, "answer this"))

        assert output.content == {"answer": "fixed"}
        assert output.continuation_state is None

    def test_partial_run_leaves_continuation_state_unset(self, provider: HermesProvider) -> None:
        # Requirement: a partial (interrupted) run has no completed
        # conversation to resume.
        result_dict = _make_result(final_response="partial text", partial=True)
        result_dict["messages"] = [{"role": "user", "content": "task"}]
        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = result_dict
            mock_cls.return_value = mock_instance

            output = self._run(provider.execute(agent, {}, "say hello"))

        assert output.partial is True
        assert output.continuation_state is None


class TestHermesSystemPrompt:
    def test_system_prompt_forwarded(self) -> None:
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            provider = HermesProvider()

        agent = _make_agent(system_prompt="You are a helpful assistant.")
        captured: list[dict] = []

        def fake_run_conv(prompt: str, **kwargs: Any) -> dict[str, Any]:
            captured.append(kwargs)
            return _make_result()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.side_effect = fake_run_conv
            mock_cls.return_value = mock_instance

            asyncio.run(provider.execute(agent, {}, "hello"))

        assert captured[0].get("system_message") == "You are a helpful assistant."

    def test_system_prompt_none_when_not_set(self) -> None:
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            provider = HermesProvider()

        agent = _make_agent(system_prompt=None)
        captured: list[dict] = []

        def fake_run_conv(prompt: str, **kwargs: Any) -> dict[str, Any]:
            captured.append(kwargs)
            return _make_result()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.side_effect = fake_run_conv
            mock_cls.return_value = mock_instance

            asyncio.run(provider.execute(agent, {}, "hello"))

        assert captured[0].get("system_message") is None


class TestHermesToolsMapping:
    def test_tools_none_uses_hermes_defaults(self) -> None:
        """tools=None (omitted) does not set enabled_toolsets — hermes uses its defaults."""
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            provider = HermesProvider()

        agent = _make_agent(tools=None)

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            asyncio.run(provider.execute(agent, {}, "hello"))

        _, kwargs = mock_cls.call_args
        assert "enabled_toolsets" not in kwargs

    def test_tools_empty_disables_all(self) -> None:
        """tools=[] explicitly disables all hermes toolsets."""
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            provider = HermesProvider()

        agent = _make_agent(tools=[])

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            asyncio.run(provider.execute(agent, {}, "hello", tools=[]))

        _, kwargs = mock_cls.call_args
        assert kwargs["enabled_toolsets"] == []

    def test_tools_nonempty_raises_provider_error(self) -> None:
        """Non-empty tools: list raises ProviderError (vocabulary mismatch)."""
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            provider = HermesProvider()

        agent = _make_agent(tools=["web_search", "read_file"])

        with pytest.raises(ProviderError, match="does not support per-agent workflow tool"):
            asyncio.run(provider.execute(agent, {}, "hello", tools=["web_search", "read_file"]))

    def test_hermes_toolsets_forwarded_as_enabled_toolsets(self) -> None:
        """Provider-level hermes_toolsets is forwarded when tools=None."""
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            provider = HermesProvider(hermes_toolsets=["filesystem", "web"])

        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            asyncio.run(provider.execute(agent, {}, "hello"))

        _, kwargs = mock_cls.call_args
        assert kwargs["enabled_toolsets"] == ["filesystem", "web"]

    def test_hermes_toolsets_empty_disables_all(self) -> None:
        """Provider-level hermes_toolsets=[] disables all toolsets."""
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            provider = HermesProvider(hermes_toolsets=[])

        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            asyncio.run(provider.execute(agent, {}, "hello"))

        _, kwargs = mock_cls.call_args
        assert kwargs["enabled_toolsets"] == []


class TestHermesProviderParams:
    def test_max_tokens_forwarded(self) -> None:
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            provider = HermesProvider(max_tokens=1024)

        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            asyncio.run(provider.execute(agent, {}, "hello"))

        _, kwargs = mock_cls.call_args
        assert kwargs["max_tokens"] == 1024

    def test_omitted_max_tokens_is_not_forwarded(self) -> None:
        """Requirement: Hermes keeps its own cap when the workflow omits max_tokens."""
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            provider = HermesProvider()

        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            asyncio.run(provider.execute(agent, {}, "hello"))

        _, kwargs = mock_cls.call_args
        assert "max_tokens" not in kwargs

    def test_temperature_forwarded(self) -> None:
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            provider = HermesProvider(temperature=0.5)

        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            asyncio.run(provider.execute(agent, {}, "hello"))

        _, kwargs = mock_cls.call_args
        assert kwargs["request_overrides"] == {"temperature": 0.5}

    def test_base_url_forwarded(self) -> None:
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            provider = HermesProvider(base_url="https://openrouter.ai/api/v1")

        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            asyncio.run(provider.execute(agent, {}, "hello"))

        _, kwargs = mock_cls.call_args
        assert kwargs["base_url"] == "https://openrouter.ai/api/v1"

    def test_api_key_forwarded(self) -> None:
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            provider = HermesProvider(api_key="sk-test-key")

        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            asyncio.run(provider.execute(agent, {}, "hello"))

        _, kwargs = mock_cls.call_args
        assert kwargs["api_key"] == "sk-test-key"

    def test_error_message_includes_model(self) -> None:
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            provider = HermesProvider(model="anthropic/claude-sonnet-4")

        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result(
                failed=True, final_response=None, error="quota exhausted"
            )
            mock_cls.return_value = mock_instance

            with pytest.raises(ProviderError, match="anthropic/claude-sonnet-4"):
                asyncio.run(provider.execute(agent, {}, "hello"))

    def test_missing_params_not_forwarded(self) -> None:
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            provider = HermesProvider()

        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            asyncio.run(provider.execute(agent, {}, "hello"))

        _, kwargs = mock_cls.call_args
        assert "max_tokens" not in kwargs
        assert "temperature" not in kwargs
        assert "base_url" not in kwargs
        assert "api_key" not in kwargs
        assert "skip_memory" not in kwargs
        assert "skip_context_files" not in kwargs


class TestHermesHome:
    def test_tilde_expanded_before_sdk_call(self) -> None:
        """hermes_home with ~ is expanded to an absolute path."""
        import sys

        mock_hermes_constants = MagicMock()
        mock_hermes_constants.set_hermes_home_override.return_value = "token"

        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            provider = HermesProvider(hermes_home="~/.hermes/profiles/chloe")

        agent = _make_agent()

        with (
            patch("conductor.providers.hermes.AIAgent") as mock_cls,
            patch.dict(sys.modules, {"hermes_constants": mock_hermes_constants}),
        ):
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            asyncio.run(provider.execute(agent, {}, "hello"))

        called_path = mock_hermes_constants.set_hermes_home_override.call_args[0][0]
        assert "~" not in called_path
        assert called_path.endswith(os.path.join(".hermes", "profiles", "chloe"))


class TestHermesClose:
    @patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True)
    @patch("conductor.providers.hermes.AIAgent", MagicMock())
    def test_close_is_noop(self) -> None:
        p = HermesProvider()
        asyncio.run(p.close())  # should not raise


class TestHermesReasoningEffort:
    """#299: HermesProvider.execute() re-checks the resolved reasoning.effort
    against CAPABILITIES.reasoning_effort at runtime, closing the gap where
    only the opt-in `conductor validate` static cross-check guarded against
    an unsupported level (and that check is skipped for templated effort)."""

    @pytest.fixture()
    def provider(self) -> HermesProvider:
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            return HermesProvider(model="anthropic/claude-sonnet-4")

    def test_supported_effort_forwarded(self, provider: HermesProvider) -> None:
        agent = _make_agent(reasoning=ReasoningConfig(effort="high"))

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            asyncio.run(provider.execute(agent, {}, "hello"))

        _, kwargs = mock_cls.call_args
        assert kwargs["reasoning_config"] == {"effort": "high"}

    def test_max_effort_rejected_at_execute_time(self, provider: HermesProvider) -> None:
        """A literal `effort: max` is rejected by execute() itself, not just
        by the opt-in `conductor validate` command."""
        agent = _make_agent(reasoning=ReasoningConfig(effort="max"))

        with pytest.raises(ValidationError, match="supports only"):
            asyncio.run(provider.execute(agent, {}, "hello"))

    def test_max_effort_via_runtime_default_rejected(self) -> None:
        """`runtime.default_reasoning_effort: max` is rejected the same way
        as a per-agent override."""
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            provider = HermesProvider(
                model="anthropic/claude-sonnet-4", default_reasoning_effort="max"
            )
        agent = _make_agent()

        with pytest.raises(ValidationError, match="supports only"):
            asyncio.run(provider.execute(agent, {}, "hello"))

    def test_max_effort_from_rendered_template_rejected(self, provider: HermesProvider) -> None:
        """A Jinja-templated `reasoning.effort` that only resolves to `max`
        after rendering is still caught here — the static validator's
        membership check is skipped for templates, so this runtime re-check
        is the only guard for this case."""
        # By the time `execute()` runs, AgentExecutor has already rendered
        # the template to a concrete literal (mirrors resolve_reasoning_effort's
        # own documented invariant in providers/reasoning.py).
        agent = _make_agent(reasoning=ReasoningConfig(effort="max"))

        with pytest.raises(ValidationError, match="supports only"):
            asyncio.run(provider.execute(agent, {}, "hello"))

    def test_no_effort_set_omits_reasoning_config(self, provider: HermesProvider) -> None:
        agent = _make_agent()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_instance = Mock()
            mock_instance.run_conversation.return_value = _make_result()
            mock_cls.return_value = mock_instance

            asyncio.run(provider.execute(agent, {}, "hello"))

        _, kwargs = mock_cls.call_args
        assert "reasoning_config" not in kwargs

    def test_real_capabilities_tuple_excludes_max(self) -> None:
        """Guard against an accidental future widening of the real
        CAPABILITIES declaration (as opposed to a test mock)."""
        assert "max" not in HermesProvider.CAPABILITIES.reasoning_effort


class TestHermesBuildPromptSchema:
    """Tests for the Hermes prompt-schema builder wrapper.

    The wrapper delegates to the shared recursive builder in
    conductor.providers._schema and converts SchemaDepthError into ValidationError
    with the exact message and suggestion. These tests pin the shared
    semantics (no description fallback, required inside array-item objects,
    recursive array-of-array items) and the depth boundary.
    """

    def _chain_schema(self, levels: int) -> dict[str, OutputField]:
        """Build a chain of nested objects `levels` deep."""
        schema: dict[str, OutputField] = {"leaf": OutputField(type="string")}
        for _ in range(levels):
            schema = {"nested": OutputField(type="object", properties=schema)}
        return schema

    def test_build_prompt_schema_omits_missing_description(self) -> None:
        """Top-level fields without explicit descriptions must not synthesize a description."""
        schema = {"answer": OutputField(type="string")}
        result = _build_prompt_schema(schema)
        assert result == {"answer": {"type": "string"}}

    def test_build_prompt_schema_array_item_object_has_required(self) -> None:
        """Array<object> item schemas must include the required property names."""
        schema = {
            "items": OutputField(
                type="array",
                items=OutputField(
                    type="object",
                    properties={
                        "key": OutputField(type="string"),
                        "value": OutputField(type="number"),
                    },
                ),
            )
        }
        result = _build_prompt_schema(schema)
        assert result["items"]["items"]["required"] == ["key", "value"]
        assert "properties" in result["items"]["items"]

    def test_build_prompt_schema_array_of_arrays_recurses(self) -> None:
        """Array<array> item schemas must recurse and expose the inner item type."""
        schema = {
            "matrix": OutputField(
                type="array",
                items=OutputField(type="array", items=OutputField(type="number")),
            )
        }
        result = _build_prompt_schema(schema)
        assert result["matrix"]["items"]["type"] == "array"
        assert result["matrix"]["items"]["items"]["type"] == "number"

    def test_build_prompt_schema_exceeds_max_depth(self) -> None:
        """Depths above _MAX_SCHEMA_DEPTH raise ValidationError with the exact
        shared message and suggestion."""
        # A 12-level object chain reaches depth 11, which exceeds the default max depth of 10.
        overly_nested = self._chain_schema(_MAX_SCHEMA_DEPTH + 2)
        with pytest.raises(ValidationError) as exc_info:
            _build_prompt_schema(overly_nested)

        error = exc_info.value
        expected = f"Schema nesting depth exceeds maximum of {_MAX_SCHEMA_DEPTH} levels"
        assert error.args[0] == expected
        assert error.suggestion == "Simplify your output schema to reduce nesting depth"

    def test_nested_array_object_descriptions_preserved(self) -> None:
        """Explicit descriptions must survive at every level of nested array<object> schemas."""
        schema = {
            "outer": OutputField(
                type="array",
                description="Outer array",
                items=OutputField(
                    type="object",
                    description="Object item",
                    properties={
                        "inner": OutputField(
                            type="array",
                            description="Inner array",
                            items=OutputField(
                                type="object",
                                description="Inner object",
                                properties={
                                    "name": OutputField(type="string", description="Name field"),
                                },
                            ),
                        ),
                    },
                ),
            )
        }
        result = _build_prompt_schema(schema)
        assert result["outer"]["description"] == "Outer array"
        assert result["outer"]["items"]["description"] == "Object item"
        assert result["outer"]["items"]["properties"]["inner"]["description"] == "Inner array"
        assert (
            result["outer"]["items"]["properties"]["inner"]["items"]["description"]
            == "Inner object"
        )
        assert (
            result["outer"]["items"]["properties"]["inner"]["items"]["properties"]["name"][
                "description"
            ]
            == "Name field"
        )

    def test_build_prompt_schema_array_item_depth_parity(self) -> None:
        """Shared depth counting: for array<object>, properties inside the item start at depth 2.

        A chain of 8 object levels inside an array<object> item (leaf at depth 10) is
        accepted; a chain of 9 (leaf at depth 11) raises ValidationError.
        """

        def chain_in_array_item(levels: int) -> dict[str, OutputField]:
            return {
                "arr": OutputField(
                    type="array",
                    items=OutputField(
                        type="object",
                        properties=self._chain_schema(levels),
                    ),
                )
            }

        # _chain_schema(8) reaches depth 10 inside the array item: accepted.
        _build_prompt_schema(chain_in_array_item(8))

        # _chain_schema(9) reaches depth 11: one level too deep.
        with pytest.raises(ValidationError, match="exceeds maximum"):
            _build_prompt_schema(chain_in_array_item(9))

    def test_build_prompt_schema_non_object_array_item_at_boundary_accepted(self) -> None:
        """Shared depth counting: every array item, including scalar items, consumes one level.

        An object chain of 9 nested objects ending in scalar array fields has array items
        at depth 10 (accepted); 10 nested objects pushes them to depth 11 (raises). A
        pure chain of 10 nested arrays has its scalar leaf at depth 10 (accepted); 11
        nested arrays raises.
        """
        # 9 nested objects ending in scalar array fields: array items sit at depth 10.
        inner: dict[str, OutputField] = {
            "tags": OutputField(type="array", items=OutputField(type="string")),
        }
        for _ in range(_MAX_SCHEMA_DEPTH - 1):
            inner = {"nested": OutputField(type="object", properties=inner)}
        _build_prompt_schema(inner)

        # 10 nested objects push scalar array items to depth 11: raises.
        too_deep = {"nested": OutputField(type="object", properties=inner)}
        with pytest.raises(ValidationError, match="exceeds maximum"):
            _build_prompt_schema(too_deep)

        # Pure array chain: 10 nested arrays accepted, 11 raises.
        def nested_array_chain(levels: int) -> OutputField:
            leaf: OutputField = OutputField(type="string")
            for _ in range(levels):
                leaf = OutputField(type="array", items=leaf)
            return leaf

        _build_prompt_schema({"matrix": nested_array_chain(_MAX_SCHEMA_DEPTH)})
        with pytest.raises(ValidationError, match="exceeds maximum"):
            _build_prompt_schema({"matrix": nested_array_chain(_MAX_SCHEMA_DEPTH + 1)})


class TestHermesCheckpointRecovery:
    """Invocation-scoped, one-shot conversation recovery (#722)."""

    @pytest.fixture()
    def provider(self, tmp_path: Path) -> HermesProvider:
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            provider = HermesProvider(model="anthropic/claude-sonnet-4", max_agent_iterations=10)
        provider._session_dir = tmp_path / "hermes-sessions"
        return provider

    @staticmethod
    def _scope(iteration: int = 0) -> Any:
        from conductor.session_resume import InvocationIdentity

        return InvocationIdentity(workflow="wf", generation=1, step="writer", iteration=iteration)

    @staticmethod
    def _snapshot(tmp_path: Path, messages: list[dict[str, Any]]) -> Path:
        path = tmp_path / "snapshot.json"
        path.write_text(json.dumps(messages), encoding="utf-8")
        return path

    @staticmethod
    def _record(scope: Any, path: Path | str) -> Any:
        from conductor.session_resume import ResumeRecord

        return ResumeRecord(
            "hermes", scope, str(path), {"model": "old-model", "reasoning_effort": None}
        )

    @staticmethod
    async def _execute(
        provider: HermesProvider,
        scope: Any,
        results: list[dict[str, Any]],
        captured: list[dict[str, Any]],
        **kwargs: Any,
    ) -> Any:
        from conductor.session_resume import invocation_scope

        def run_conversation(prompt: str, **call: Any) -> dict[str, Any]:
            captured.append(call)
            return results.pop(0)

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            instance = Mock()
            instance.run_conversation.side_effect = run_conversation
            mock_cls.return_value = instance
            with invocation_scope(scope):
                output = await provider.execute(_make_agent(name="writer"), {}, "go", **kwargs)
            captured[-1]["agent_kwargs"] = mock_cls.call_args.kwargs
        return output

    async def test_restored_history_is_used_once(
        self, provider: HermesProvider, tmp_path: Path
    ) -> None:
        history = [{"role": "user", "content": "earlier"}]
        scope = self._scope()
        provider.restore_resume_records([self._record(scope, self._snapshot(tmp_path, history))])
        captured: list[dict[str, Any]] = []

        await self._execute(provider, scope, [_make_result()], captured)
        await self._execute(provider, scope, [_make_result()], captured)

        assert [call["conversation_history"] for call in captured] == [history, None]
        # The resumed call runs with the current model, not the recorded one.
        assert captured[0]["agent_kwargs"]["model"] == "anthropic/claude-sonnet-4"
        assert provider.get_resume_records() == []

    async def test_a_record_for_another_invocation_is_not_used(
        self, provider: HermesProvider, tmp_path: Path
    ) -> None:
        provider.restore_resume_records(
            [self._record(self._scope(0), self._snapshot(tmp_path, [{"role": "user"}]))]
        )
        captured: list[dict[str, Any]] = []

        await self._execute(provider, self._scope(2), [_make_result()], captured)

        assert captured[0]["conversation_history"] is None
        assert [r.identity for r in provider.get_resume_records()] == [self._scope(0)]

    async def test_continuation_state_wins_and_consumes_the_candidate(
        self, provider: HermesProvider, tmp_path: Path
    ) -> None:
        scope = self._scope()
        provider.restore_resume_records(
            [self._record(scope, self._snapshot(tmp_path, [{"role": "user"}]))]
        )
        newer = [{"role": "user", "content": "newer"}]
        captured: list[dict[str, Any]] = []

        await self._execute(provider, scope, [_make_result()], captured, continuation_state=newer)
        await self._execute(provider, scope, [_make_result()], captured)

        assert [call["conversation_history"] for call in captured] == [newer, None]

    async def test_interrupted_call_without_history_is_not_recoverable(
        self, provider: HermesProvider
    ) -> None:
        captured: list[dict[str, Any]] = []
        with pytest.raises(ProviderError):
            await self._execute(
                provider, self._scope(), [_make_result(failed=True, error="x")], captured
            )

        # The failed run captured no messages, so there is nothing to resume.
        assert provider.get_resume_records() == []

    async def test_failed_call_with_messages_is_recoverable_from_an_immutable_snapshot(
        self, provider: HermesProvider
    ) -> None:
        messages = [{"role": "user", "content": "go"}, {"role": "assistant", "content": "..."}]
        failed = _make_result(failed=True, error="x")
        failed["messages"] = messages
        captured: list[dict[str, Any]] = []
        with pytest.raises(ProviderError):
            await self._execute(provider, self._scope(), [failed], captured)

        (record,) = provider.get_resume_records()
        snapshot = Path(record.session)
        assert json.loads(snapshot.read_text(encoding="utf-8")) == messages
        assert snapshot.name != "writer.json"
        assert record.settings == {
            "model": "anthropic/claude-sonnet-4",
            "reasoning_effort": None,
        }

    @pytest.mark.parametrize("failure", ["failed", "no_response", "exhausted"])
    async def test_parse_recovery_preserves_latest_history_for_resume(
        self, provider: HermesProvider, failure: str
    ) -> None:
        from conductor.config.schema import RetryPolicy
        from conductor.session_resume import invocation_scope

        initial_messages = [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": "not json"},
        ]
        recovery_messages = [
            *initial_messages,
            {"role": "user", "content": "return valid JSON"},
            {"role": "assistant", "content": "still not json"},
        ]
        initial = _make_result(final_response="not json")
        initial["messages"] = initial_messages
        recovery = _make_result(final_response="still not json", failed=failure == "failed")
        recovery["messages"] = recovery_messages
        if failure == "no_response":
            recovery["final_response"] = None
        agent = _make_agent(name="writer", output={"answer": OutputField(type="string")})
        agent.retry = RetryPolicy(max_parse_recovery_attempts=1)
        scope = self._scope()

        with patch("conductor.providers.hermes.AIAgent") as mock_cls:
            mock_cls.return_value.run_conversation.side_effect = [initial, recovery]
            with invocation_scope(scope), pytest.raises(ProviderError):
                await provider.execute(agent, {}, "go")

        records = provider.get_resume_records()
        (record,) = records
        assert json.loads(Path(record.session).read_text(encoding="utf-8")) == recovery_messages
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            restored = HermesProvider(model="anthropic/claude-sonnet-4")
        restored._session_dir = provider._session_dir
        restored.restore_resume_records(records)
        captured: list[dict[str, Any]] = []

        await self._execute(restored, scope, [_make_result()], captured)

        assert captured[0]["conversation_history"] == recovery_messages
        assert restored.get_resume_records() == []

    async def test_snapshots_are_never_overwritten_by_later_runs(
        self, provider: HermesProvider
    ) -> None:
        def failed(content: str) -> dict[str, Any]:
            result = _make_result(failed=True, error="x")
            result["messages"] = [{"role": "user", "content": content}]
            return result

        captured: list[dict[str, Any]] = []
        with pytest.raises(ProviderError):
            await self._execute(provider, self._scope(0), [failed("first")], captured)
        with (
            patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
            patch("conductor.providers.hermes.AIAgent"),
        ):
            other = HermesProvider(model="anthropic/claude-sonnet-4")
        other._session_dir = provider._session_dir
        with pytest.raises(ProviderError):
            await self._execute(other, self._scope(1), [failed("second")], captured)

        (first,) = provider.get_resume_records()
        (second,) = other.get_resume_records()
        assert first.session != second.session
        assert json.loads(Path(first.session).read_text())[0]["content"] == "first"
        assert json.loads(Path(second.session).read_text())[0]["content"] == "second"

    async def test_unreadable_snapshot_starts_fresh_with_a_warning(
        self, provider: HermesProvider, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        broken = tmp_path / "broken.json"
        broken.write_text("{not json", encoding="utf-8")
        scope = self._scope()
        provider.restore_resume_records([self._record(scope, broken)])
        captured: list[dict[str, Any]] = []

        with caplog.at_level("WARNING", logger="conductor.providers.hermes"):
            await self._execute(provider, scope, [_make_result()], captured)

        assert captured[0]["conversation_history"] is None
        assert "Could not load conversation history" in caplog.text

    async def test_resumed_history_stays_recoverable_after_a_second_failure(
        self, provider: HermesProvider, tmp_path: Path
    ) -> None:
        history = [{"role": "user", "content": "earlier"}]
        snapshot = self._snapshot(tmp_path, history)
        scope = self._scope()
        provider.restore_resume_records([self._record(scope, snapshot)])
        captured: list[dict[str, Any]] = []

        with pytest.raises(ProviderError):
            await self._execute(
                provider, scope, [_make_result(failed=True, error="again")], captured
            )

        (record,) = provider.get_resume_records()
        assert record.session == str(snapshot)

    async def test_failed_snapshot_write_publishes_nothing(
        self, provider: HermesProvider, caplog: pytest.LogCaptureFixture
    ) -> None:
        failed = _make_result(failed=True, error="x")
        failed["messages"] = [{"role": "user", "content": "go"}]
        captured: list[dict[str, Any]] = []
        with (
            patch("conductor.providers.hermes.os.replace", side_effect=OSError("disk full")),
            caplog.at_level("WARNING", logger="conductor.providers.hermes"),
            pytest.raises(ProviderError),
        ):
            await self._execute(provider, self._scope(), [failed], captured)

        assert provider.get_resume_records() == []
        assert "Failed to save hermes conversation history" in caplog.text
        assert list(provider._session_dir.iterdir()) == []

    async def test_completed_calls_save_no_snapshot(self, provider: HermesProvider) -> None:
        result = _make_result()
        result["messages"] = [{"role": "user", "content": "go"}]
        captured: list[dict[str, Any]] = []

        await self._execute(provider, self._scope(), [result], captured)

        assert provider.get_resume_records() == []
        assert not provider._session_dir.exists() or not any(provider._session_dir.iterdir())
