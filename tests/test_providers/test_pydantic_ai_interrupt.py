"""Unit tests for interrupt-aware Pydantic AI agent execution.

These tests verify that ``run_with_interrupt`` mirrors the interrupt semantics
of ``ClaudeProvider``:

- An interrupt set before the run starts takes the partial path immediately.
- An interrupt set between tool/model iterations stops the loop and returns a
  partial result without schema validation.
- A run without interrupts completes normally.
- A hard abort (cancellation of the in-flight API call) returns a cancelled
  outcome.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import patch

import pytest
from pydantic_ai import Agent, AgentRetries, UsageLimits
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.output import ToolOutput
from pydantic_ai.tools import Tool
from pydantic_ai.usage import RequestUsage

from conductor.config.schema import OutputField
from conductor.exceptions import ProviderError
from conductor.providers._pydantic_ai.converters import output_schema_to_pydantic_model
from conductor.providers._pydantic_ai.interrupt import (
    RunOutcome,
    _make_interrupt_message,
    run_with_interrupt,
)
from conductor.providers._pydantic_ai.retry import RetryConfig, execute_with_retry


@pytest.mark.parametrize(
    ("recover", "output_budget", "expected_requests", "with_tool"),
    [(True, 1, 2, False), (False, 1, 2, False), (False, 0, 1, False), (True, 1, 3, True)],
)
async def test_text_to_final_result_recovery_budget(
    recover: bool, output_budget: int, expected_requests: int, with_tool: bool
) -> None:
    """Unusable text is never success and each dispatched correction is reported once."""
    turns: list[str] = []
    effects: list[str] = []
    events: list[tuple[str, dict[str, Any]]] = []

    def record_effect() -> str:
        effects.append("called")
        return "recorded"

    async def stream(
        messages: list[Any], info: Any
    ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
        if with_tool and not turns:
            turns.append("record_effect")
            yield {0: DeltaToolCall(name="record_effect", json_args="{}")}
        elif recover and "plain text" in turns:
            turns.append("final_result")
            yield {0: DeltaToolCall(name="final_result", json_args='{"answer":"ok"}')}
        else:
            turns.append("plain text")
            yield "not a structured result"

    output = output_schema_to_pydantic_model("TextRecovery", {"answer": OutputField(type="string")})
    assert output is not None
    agent = Agent(
        FunctionModel(stream_function=stream),
        output_type=ToolOutput(output, name="final_result"),
        retries=AgentRetries(tools=0, output=output_budget),
        tools=[record_effect] if with_tool else [],
    )

    async def run() -> RunOutcome:
        return await run_with_interrupt(
            agent,
            "format this",
            interrupt_signal=asyncio.Event(),
            has_output_schema=True,
            event_callback=lambda name, data: events.append((name, data)),
            max_parse_recovery_attempts=output_budget,
        )

    with patch("conductor.providers._pydantic_ai.retry.asyncio.sleep") as fake_sleep:
        if recover:
            result = await execute_with_retry(
                run,
                retry_config=RetryConfig(max_attempts=1),
                agent_name="text-recovery",
                event_callback=None,
            )
            assert result.result is not None
            observed = result.result.output.model_dump()
            assert observed == {"answer": "ok"}
        else:
            with pytest.raises(ProviderError) as exc_info:
                await execute_with_retry(
                    run,
                    retry_config=RetryConfig(max_attempts=1),
                    agent_name="text-recovery",
                    event_callback=None,
                )
            assert exc_info.value.failure_kind == "parse_error"
            observed = str(exc_info.value)
        fake_sleep.assert_not_awaited()

    recovery = [data for name, data in events if name == "agent_parse_recovery"]
    assert len(turns) == expected_requests
    assert effects == (["called"] if with_tool else [])
    assert len(recovery) == output_budget
    if recovery:
        assert recovery == [
            {"attempt": 1, "max_attempts": 1, "reason": "syntax", "error": recovery[0]["error"]}
        ]
        assert recovery[0]["error"]
    print(
        {
            "requests": len(turns),
            "turns": turns,
            "tool_side_effects": len(effects),
            "result": observed,
            "recovery": recovery,
        }
    )


@pytest.fixture(autouse=True)
def _ensure_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide a dummy API key so AnthropicModel construction succeeds."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")


def _make_text_agent() -> Agent[Any, Any]:
    """Build a text-output Pydantic AI agent using the scripted TestModel."""
    return Agent(TestModel(), output_type=str, retries=0)


def _make_structured_agent() -> Agent[Any, Any]:
    """Build a structured-output Pydantic AI agent using a text-answering model.

    ``FunctionModel`` is used instead of ``TestModel(custom_output_args=...)``
    because the interrupt partial path overrides ``output_type=str`` per call,
    and TestModel's ``custom_output_args`` mode requires the output tool to be
    present on the request.
    """

    async def _answer_with_partial(messages: list[Any], info: Any) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content='{"answer": "partial"}')])

    output_schema = {"answer": OutputField(type="string")}
    dynamic_model = output_schema_to_pydantic_model("FormatterOutput", output_schema)
    assert dynamic_model is not None
    return Agent(
        FunctionModel(_answer_with_partial),
        output_type=ToolOutput(dynamic_model),
        retries=0,
    )


def test_structured_interrupt_asks_for_plain_text_partial() -> None:
    # Requirement: structured interrupt recovery asks for a plain-text partial
    # result because the partial run replaces tools and the output schema.
    message = _make_interrupt_message(has_output_schema=True)

    assert "partial result" in message.content
    assert "do not call any tools" in message.content


class TestInterruptBeforeRun:
    """Requirement: an already-set interrupt takes the partial path immediately."""

    @pytest.mark.asyncio
    async def test_interrupt_set_before_run_returns_partial_text(self) -> None:
        """When the interrupt signal is set before ``run_with_interrupt`` starts,
        the helper must not run the original task and instead perform a single
        partial request, returning ``is_partial=True`` with best-effort text."""
        signal = asyncio.Event()
        signal.set()

        outcome = await run_with_interrupt(
            _make_text_agent(),
            "say hello",
            interrupt_signal=signal,
            event_callback=None,
            has_output_schema=False,
        )

        assert outcome.is_partial is True
        assert outcome.partial_output is not None
        assert outcome.result is None
        assert outcome.is_cancelled is False

    @pytest.mark.asyncio
    async def test_interrupt_before_run_skips_structured_validation(self) -> None:
        """A pre-run interrupt on a structured-output agent must return
        ``is_partial=True`` without enforcing the output schema, so a plain text
        partial result does not raise validation errors."""
        signal = asyncio.Event()
        signal.set()

        outcome = await run_with_interrupt(
            _make_structured_agent(),
            "format this",
            interrupt_signal=signal,
            event_callback=None,
            has_output_schema=True,
        )

        assert outcome.is_partial is True
        assert outcome.result is None

    @pytest.mark.asyncio
    async def test_last_call_input_tokens_populated_on_partial_path(self) -> None:
        """Issue #412: the context-window figure is populated on the partial
        (interrupted) path too, from the one-shot partial request's usage."""
        signal = asyncio.Event()
        signal.set()

        outcome = await run_with_interrupt(
            _make_text_agent(),
            "say hello",
            interrupt_signal=signal,
            event_callback=None,
            has_output_schema=False,
        )

        assert outcome.is_partial is True
        assert outcome.last_call_input_tokens is not None
        assert outcome.last_call_input_tokens > 0

    @pytest.mark.asyncio
    async def test_interrupt_before_run_with_history_uses_history_not_new_prompt(self) -> None:
        # Requirement: a pre-run interrupt on a continued run asks for a
        # partial result based on the *prior conversation*; the new user
        # prompt (validator feedback) never reaches the model. The engine
        # discards partial re-runs, so this fails safe — pinned here as a
        # decision rather than an accident.
        seen: list[list[Any]] = []

        async def _spy(messages: list[Any], info: Any) -> ModelResponse:
            seen.append(messages)
            return ModelResponse(parts=[TextPart(content="some text")])

        agent = Agent(FunctionModel(_spy), output_type=str, retries=0)
        first = await run_with_interrupt(
            agent,
            "original request",
            interrupt_signal=None,
            event_callback=None,
            has_output_schema=False,
        )
        assert first.result is not None
        history = first.result.all_messages()

        signal = asyncio.Event()
        signal.set()
        outcome = await run_with_interrupt(
            agent,
            "validation feedback",
            interrupt_signal=signal,
            event_callback=None,
            has_output_schema=False,
            message_history=history,
        )

        assert outcome.is_partial is True
        blob = "\n".join(str(m) for m in seen[-1])
        assert "original request" in blob
        assert "validation feedback" not in blob


class TestMessageHistoryContinuation:
    """Requirement: a follow-up run continues the completed message history."""

    @pytest.mark.asyncio
    async def test_message_history_is_followed_by_new_user_turn(self) -> None:
        # Requirement: validator feedback must be a new user turn after the first run.
        agent = _make_text_agent()
        first = await run_with_interrupt(
            agent,
            "original request",
            interrupt_signal=None,
            event_callback=None,
            has_output_schema=False,
        )
        assert first.result is not None
        history = first.result.all_messages()

        second = await run_with_interrupt(
            agent,
            "validation feedback",
            interrupt_signal=None,
            event_callback=None,
            has_output_schema=False,
            message_history=history,
        )

        assert second.result is not None
        messages = second.result.all_messages()
        assert messages[: len(history)] == history
        final_request = messages[-2]
        assert isinstance(final_request.parts[0], UserPromptPart)
        assert final_request.parts[0].content == "validation feedback"

    @pytest.mark.asyncio
    async def test_structured_output_history_is_continued(self) -> None:
        # Requirement: validator retries only apply to schema-output agents,
        # whose completed history ends in the output tool's
        # ToolCallPart/ToolReturnPart pair — the continuation case production
        # actually hits.
        output_schema = {"answer": OutputField(type="string")}
        dynamic_model = output_schema_to_pydantic_model("FormatterOutput", output_schema)
        assert dynamic_model is not None
        agent = Agent(
            TestModel(custom_output_args={"answer": "first"}),
            output_type=ToolOutput(dynamic_model),
            retries=0,
        )
        first = await run_with_interrupt(
            agent,
            "format this",
            interrupt_signal=None,
            event_callback=None,
            has_output_schema=True,
        )
        assert first.result is not None
        history = first.result.all_messages()

        second = await run_with_interrupt(
            agent,
            "validation feedback",
            interrupt_signal=None,
            event_callback=None,
            has_output_schema=True,
            message_history=history,
        )

        assert second.result is not None
        messages = second.result.all_messages()
        assert messages[: len(history)] == history
        assert len(messages) > len(history)
        new_turn = messages[len(history)]
        assert isinstance(new_turn.parts[0], UserPromptPart)
        assert new_turn.parts[0].content == "validation feedback"


class TestInterruptMidRun:
    """Requirement: an interrupt between tool/model iterations returns partial output."""

    @pytest.mark.asyncio
    async def test_interrupt_between_iterations_returns_partial(self) -> None:
        """When the interrupt signal is set after a tool call but before the next
        model request, the helper must stop the loop and ask the model for a
        partial result.  The returned outcome must be marked partial and must not
        validate the output against a schema."""
        signal = asyncio.Event()

        def set_interrupt_signal() -> str:
            signal.set()
            return "interrupted"

        async def _call_tool_then_answer(messages: list[Any], info: Any) -> ModelResponse:
            # First turn: invoke the tool that sets the interrupt signal. The
            # partial run after it overrides output_type=str, so this function
            # only needs to answer with text.
            if len(messages) == 1:
                from pydantic_ai.messages import ToolCallPart

                return ModelResponse(
                    parts=[ToolCallPart(tool_name="set_interrupt_signal", args={})]
                )
            return ModelResponse(parts=[TextPart(content='{"answer": "partial"}')])

        output_schema = {"answer": OutputField(type="string")}
        dynamic_model = output_schema_to_pydantic_model("MultiTurnOutput", output_schema)
        assert dynamic_model is not None
        agent = Agent(
            FunctionModel(_call_tool_then_answer),
            tools=[Tool(set_interrupt_signal)],
            output_type=ToolOutput(dynamic_model),
            retries=0,
        )

        outcome = await run_with_interrupt(
            agent,
            "format this",
            interrupt_signal=signal,
            event_callback=None,
            has_output_schema=True,
        )

        assert outcome.is_partial is True
        assert outcome.result is None
        assert outcome.is_cancelled is False

    async def test_partial_output_includes_usage_from_completed_calls(self) -> None:
        from pydantic_ai.messages import ToolCallPart

        signal = asyncio.Event()
        completed_tools = 0

        async def work() -> str:
            nonlocal completed_tools
            completed_tools += 1
            if completed_tools == 2:
                signal.set()
            return "finished"

        def respond(messages: list[Any], info: Any) -> ModelResponse:
            call = completed_tools + 1
            return ModelResponse(
                parts=[ToolCallPart(tool_name="work", args={})] if call < 3 else [TextPart("done")],
                usage=RequestUsage(
                    input_tokens=100 * call,
                    output_tokens=10 * call,
                    cache_read_tokens=20 * call,
                    cache_write_tokens=5 * call,
                ),
            )

        outcome = await run_with_interrupt(
            Agent(FunctionModel(respond), tools=[work], output_type=str),
            "do the work",
            interrupt_signal=signal,
            event_callback=None,
            has_output_schema=False,
        )

        assert outcome.is_partial is True
        assert outcome.partial_output == "done"
        assert outcome.total_usage == {
            "requests": 3,
            "input_tokens": 600,
            "output_tokens": 60,
            "total_tokens": 660,
            "cache_read_tokens": 120,
            "cache_write_tokens": 30,
        }
        assert outcome.last_call_input_tokens == 300


class TestPartialRunOverrides:
    """Requirement: the partial run must disable tools and the output schema."""

    @pytest.mark.asyncio
    async def test_partial_run_blocks_tool_calls_and_returns_text(self) -> None:
        """On the partial-result call the model must not be able to invoke
        tools registered on the agent: a tool call attempt must fail instead
        of producing a side effect, and a text answer must come back as the
        partial output. This exercises real pydantic-ai semantics (the
        ``toolsets=`` run kwarg is additive and cannot clear construction-time
        toolsets), not just the kwargs we pass."""
        from pydantic_ai.messages import ToolCallPart

        side_effects: list[str] = []

        def dangerous_tool() -> str:
            side_effects.append("called")
            return "done"

        async def _try_tool_then_answer(messages: list[Any], info: Any) -> ModelResponse:
            tool_attempted = any(
                getattr(p, "part_kind", "") == "tool-call" and p.tool_name == "dangerous_tool"
                for m in messages
                for p in getattr(m, "parts", [])
            )
            tool_returned = any(
                getattr(p, "part_kind", "") == "tool-return"
                for m in messages
                for p in getattr(m, "parts", [])
            )
            if tool_returned or tool_attempted:
                return ModelResponse(parts=[TextPart(content="final partial text")])
            return ModelResponse(parts=[ToolCallPart(tool_name="dangerous_tool", args={})])

        output_schema = {"answer": OutputField(type="string")}
        dynamic_model = output_schema_to_pydantic_model("PartialOutput", output_schema)
        assert dynamic_model is not None
        agent = Agent(
            FunctionModel(_try_tool_then_answer),
            tools=[Tool(dangerous_tool)],
            output_type=ToolOutput(dynamic_model),
            # A small retry budget lets the model recover from the rejected
            # tool call and answer with text, exercising the real override
            # semantics instead of surfacing UnexpectedModelBehavior.
            retries=2,
        )

        signal = asyncio.Event()
        signal.set()

        outcome = await run_with_interrupt(
            agent,
            "format this",
            interrupt_signal=signal,
            event_callback=None,
            has_output_schema=True,
        )

        assert side_effects == []
        assert outcome.is_partial is True
        assert isinstance(outcome.partial_output, str)


class TestNormalCompletion:
    """Requirement: absence of an interrupt yields a normal completed run."""

    @pytest.mark.asyncio
    async def test_no_interrupt_returns_full_result(self) -> None:
        """Without an interrupt signal, ``run_with_interrupt`` must return a
        normal ``RunOutcome`` with ``result`` populated and ``is_partial=False``."""
        signal = asyncio.Event()

        outcome = await run_with_interrupt(
            _make_text_agent(),
            "say hello",
            interrupt_signal=signal,
            event_callback=None,
            has_output_schema=False,
        )

        assert outcome.is_partial is False
        assert outcome.is_cancelled is False
        assert outcome.result is not None
        assert outcome.partial_output is None

    @pytest.mark.asyncio
    async def test_last_call_input_tokens_populated_on_normal_completion(self) -> None:
        """Issue #412: the context-window figure is populated from the final
        model response's per-request usage on a normal (non-partial) run."""
        signal = asyncio.Event()

        outcome = await run_with_interrupt(
            _make_text_agent(),
            "say hello",
            interrupt_signal=signal,
            event_callback=None,
            has_output_schema=False,
        )

        assert outcome.last_call_input_tokens is not None
        assert outcome.last_call_input_tokens > 0

    @pytest.mark.asyncio
    async def test_tool_execution_emits_one_start_event(self) -> None:
        # Requirement: each tool execution emits exactly one lifecycle start event.
        agent = Agent(
            TestModel(call_tools=["echo"]),
            tools=[Tool(lambda value: value, name="echo")],
            retries=0,
        )
        recorded: list[tuple[str, dict[str, Any]]] = []

        await run_with_interrupt(
            agent,
            "echo a value",
            interrupt_signal=None,
            event_callback=lambda event_type, data: recorded.append((event_type, data)),
            has_output_schema=False,
        )

        starts = [data for event_type, data in recorded if event_type == "agent_tool_start"]
        assert len(starts) == 1
        assert starts[0]["tool_name"] == "echo"

    @pytest.mark.asyncio
    async def test_iter_emits_awaiting_model_before_each_request(self) -> None:
        # Requirement: every iter-path model request exposes the awaiting-model boundary.
        agent = Agent(
            TestModel(call_tools=["echo"]),
            tools=[Tool(lambda value: value, name="echo")],
            retries=0,
        )
        recorded: list[tuple[str, dict[str, Any]]] = []

        outcome = await run_with_interrupt(
            agent,
            "echo a value",
            interrupt_signal=asyncio.Event(),
            event_callback=lambda event_type, data: recorded.append((event_type, data)),
            has_output_schema=False,
        )

        awaiting = [
            data
            for event_type, data in recorded
            if event_type == "agent_turn_start" and data["turn"] == "awaiting_model"
        ]
        assert len(awaiting) == 2
        assert outcome.result is not None
        usage = outcome.result.usage
        assert outcome.total_usage == {
            "requests": usage.requests,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "total_tokens": usage.total_tokens,
            "cache_read_tokens": None,
            "cache_write_tokens": None,
        }
        assert outcome.total_usage["input_tokens"] is not None
        assert outcome.total_usage["output_tokens"] is not None

    @pytest.mark.asyncio
    async def test_noninteractive_emits_awaiting_model_before_each_request(self) -> None:
        # Requirement: every non-interactive model request exposes the awaiting-model boundary.
        agent = Agent(
            TestModel(call_tools=["echo"]),
            tools=[Tool(lambda value: value, name="echo")],
            retries=0,
        )
        recorded: list[tuple[str, dict[str, Any]]] = []

        outcome = await run_with_interrupt(
            agent,
            "echo a value",
            interrupt_signal=None,
            event_callback=lambda event_type, data: recorded.append((event_type, data)),
            has_output_schema=False,
        )

        awaiting = [
            data
            for event_type, data in recorded
            if event_type == "agent_turn_start" and data["turn"] == "awaiting_model"
        ]
        assert len(awaiting) == 2
        assert outcome.result is not None
        assert outcome.result.usage.requests == 2

    @pytest.mark.asyncio
    async def test_iter_output_validation_retry_emits_parse_recovery(self) -> None:
        # Requirement: Agent.iter output correction attempts are visible to subscribers.
        output_model = output_schema_to_pydantic_model(
            "RecoveryOutput", {"answer": OutputField(type="string")}
        )
        assert output_model is not None
        agent = Agent(
            TestModel(custom_output_args={"answer": 42}),
            output_type=ToolOutput(output_model),
            retries=AgentRetries(tools=0, output=1),
        )
        recorded: list[tuple[str, dict[str, Any]]] = []

        with pytest.raises(UnexpectedModelBehavior):
            await run_with_interrupt(
                agent,
                "format this",
                interrupt_signal=asyncio.Event(),
                event_callback=lambda event_type, data: recorded.append((event_type, data)),
                has_output_schema=True,
                max_parse_recovery_attempts=1,
            )

        recovery_events = [
            data for event_type, data in recorded if event_type == "agent_parse_recovery"
        ]
        assert recovery_events == [
            {
                "attempt": 1,
                "max_attempts": 1,
                "reason": "schema",
                "error": recovery_events[0]["error"],
            }
        ]
        assert recovery_events[0]["error"]

    @pytest.mark.asyncio
    async def test_noninteractive_output_validation_retry_emits_parse_recovery(self) -> None:
        # Requirement: non-interactive output correction attempts are visible to subscribers.
        output_model = output_schema_to_pydantic_model(
            "RunRecoveryOutput", {"answer": OutputField(type="string")}
        )
        assert output_model is not None
        agent = Agent(
            TestModel(custom_output_args={"answer": 42}),
            output_type=ToolOutput(output_model),
            retries=AgentRetries(tools=0, output=1),
        )
        recorded: list[tuple[str, dict[str, Any]]] = []

        with pytest.raises(UnexpectedModelBehavior):
            await run_with_interrupt(
                agent,
                "format this",
                interrupt_signal=None,
                event_callback=lambda event_type, data: recorded.append((event_type, data)),
                has_output_schema=True,
                max_parse_recovery_attempts=1,
            )

        recovery_events = [
            data for event_type, data in recorded if event_type == "agent_parse_recovery"
        ]
        assert len(recovery_events) == 1
        assert recovery_events[0]["attempt"] == 1
        assert recovery_events[0]["max_attempts"] == 1
        assert recovery_events[0]["reason"] == "schema"
        assert recovery_events[0]["error"]


class TestHardAbort:
    """Requirement: a signal during an in-flight model call cancels the run."""

    @pytest.mark.parametrize("expire_deadline", [False, True], ids=["cancel", "timeout"])
    async def test_external_cancellation_wins_during_soft_interrupt_cleanup(
        self, expire_deadline: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A soft interrupt must not swallow a later cancellation of the owner.
        from conductor.providers._pydantic_ai import interrupt as interrupt_module

        started = asyncio.Event()
        cleaning = asyncio.Event()
        block = asyncio.Event()
        signal = asyncio.Event()
        deadline = asyncio.timeout(None)

        execute_node = interrupt_module._execute_node

        async def execute_with_cleanup(agent: Any, run: Any, node: Any, *args: Any) -> Any:
            if not Agent.is_model_request_node(node):
                return await execute_node(agent, run, node, *args)
            started.set()
            try:
                await block.wait()
            finally:
                cleaning.set()
                await block.wait()

        monkeypatch.setattr(interrupt_module, "_execute_node", execute_with_cleanup)

        async def run() -> RunOutcome:
            async with deadline:
                return await run_with_interrupt(
                    _make_text_agent(),
                    "say hello",
                    interrupt_signal=signal,
                    event_callback=None,
                    has_output_schema=False,
                )

        async with asyncio.timeout(3):
            owner = asyncio.create_task(run())
            try:
                await started.wait()
                signal.set()
                await cleaning.wait()
                if expire_deadline:
                    deadline.reschedule(asyncio.get_running_loop().time())
                else:
                    owner.cancel()
                with pytest.raises(TimeoutError if expire_deadline else asyncio.CancelledError):
                    await owner
            finally:
                block.set()
                await asyncio.gather(owner, return_exceptions=True)

    @pytest.mark.asyncio
    async def test_interrupt_during_api_call_is_cancelled(self) -> None:
        """When the interrupt signal fires while a model request is in progress,
        the helper must cancel the in-flight model request task and return
        ``is_cancelled=True``.  This matches ``ClaudeProvider``'s hard-abort
        semantics for mid-API-call interrupts."""
        signal = asyncio.Event()
        started_event = asyncio.Event()

        class _SlowTestModel(TestModel):
            async def request(self, messages, *args, **kwargs):
                started_event.set()
                await asyncio.sleep(1)
                return await super().request(messages, *args, **kwargs)

        async def set_signal_after_model_start() -> None:
            await started_event.wait()
            signal.set()

        agent = Agent(_SlowTestModel(), output_type=str, retries=0)
        signal_task = asyncio.create_task(set_signal_after_model_start())
        try:
            outcome = await run_with_interrupt(
                agent,
                "say hello",
                interrupt_signal=signal,
                event_callback=None,
                has_output_schema=False,
            )
        finally:
            signal_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await signal_task

        assert outcome.is_cancelled is True
        assert outcome.is_partial is False
        assert outcome.result is None
        assert outcome.partial_output is None


class TestUsageLimits:
    """Requirement: usage_limits are forwarded and UsageLimitExceeded maps to a
    non-retryable ProviderError."""

    @pytest.mark.asyncio
    async def test_usage_limit_request_limit_maps_to_provider_error(self) -> None:
        """When pydantic-ai raises UsageLimitExceeded because request_limit=1 is
        exceeded by a two-request tool loop, the helper must raise a non-retryable
        ProviderError matching the legacy ClaudeProvider max-iterations message."""

        async def loop_tool() -> str:
            return "again"

        agent = Agent(
            TestModel(),
            tools=[Tool(loop_tool)],
            output_type=str,
            retries=0,
        )

        with pytest.raises(ProviderError) as exc_info:
            await run_with_interrupt(
                agent,
                "call loop",
                interrupt_signal=asyncio.Event(),
                event_callback=None,
                has_output_schema=False,
                usage_limits=UsageLimits(request_limit=1),
            )

        assert "exceeded maximum iterations (1)" in str(exc_info.value)
        assert exc_info.value.is_retryable is False


class TestMaxSessionSeconds:
    """Requirement: max_session_seconds is enforced at iteration boundaries and
    raises a non-retryable ProviderError."""

    @pytest.mark.asyncio
    async def test_max_session_seconds_expired_raises_provider_error(self) -> None:
        """When a model call takes longer than max_session_seconds, the helper must
        raise a non-retryable ProviderError at the next iteration boundary, matching
        the legacy ClaudeProvider session-timeout behavior."""

        class _SlowTestModel(TestModel):
            async def request(self, messages, *args, **kwargs):
                await asyncio.sleep(0.2)
                return await super().request(messages, *args, **kwargs)

        agent = Agent(_SlowTestModel(), output_type=str, retries=0)

        with pytest.raises(ProviderError) as exc_info:
            await run_with_interrupt(
                agent,
                "say hello",
                interrupt_signal=asyncio.Event(),
                event_callback=None,
                has_output_schema=False,
                max_session_seconds=0.05,
            )

        assert "exceeded maximum session duration" in str(exc_info.value).lower()
        assert exc_info.value.is_retryable is False


class TestLimitsDisabled:
    """Requirement: None limits preserve the existing no-limit interrupt behavior."""

    @pytest.mark.asyncio
    async def test_none_limits_completes_normally(self) -> None:
        """When usage_limits=None and max_session_seconds=None, the helper must
        complete normally without raising limit errors, matching the original
        default behavior."""
        signal = asyncio.Event()

        outcome = await run_with_interrupt(
            _make_text_agent(),
            "say hello",
            interrupt_signal=signal,
            event_callback=None,
            has_output_schema=False,
            usage_limits=None,
            max_session_seconds=None,
        )

        assert outcome.is_partial is False
        assert outcome.is_cancelled is False
        assert outcome.result is not None
        assert outcome.partial_output is None
