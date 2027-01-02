"""Integration tests for interrupt handling in WorkflowEngine.

Tests cover:
- Between-agent interrupt check triggers on event
- All four interrupt actions: continue, skip, stop, cancel
- Guidance injection from continue action
- Skip-to-agent overrides routing
- Stop raises InterruptError with checkpoint saved
- Cancel resumes execution normally
- Interrupt queuing during parallel/for-each group execution
- Backward compatibility when interrupt_event is None
- Ctrl+C (KeyboardInterrupt) is unaffected by interrupt handling
"""

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from conductor.config.schema import (
    AgentDef,
    ContextConfig,
    CostConfig,
    LimitsConfig,
    OutputField,
    ParallelGroup,
    PricingOverride,
    RouteDef,
    RuntimeConfig,
    WorkflowConfig,
    WorkflowDef,
)
from conductor.engine.workflow import WebPauseOutcome, WorkflowEngine
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.exceptions import BudgetExceededError, InterruptError
from conductor.gates.interrupt import InterruptAction, InterruptResult
from conductor.providers.copilot import CopilotProvider


@pytest.fixture
def two_agent_config() -> WorkflowConfig:
    """Workflow with two sequential agents: planner -> executor."""
    return WorkflowConfig(
        workflow=WorkflowDef(
            name="two-agent",
            entry_point="planner",
            runtime=RuntimeConfig(provider="copilot"),
            context=ContextConfig(mode="accumulate"),
            limits=LimitsConfig(max_iterations=10),
        ),
        agents=[
            AgentDef(
                name="planner",
                model="gpt-4",
                prompt="Plan: {{ workflow.input.goal }}",
                output={"plan": OutputField(type="string")},
                routes=[RouteDef(to="executor")],
            ),
            AgentDef(
                name="executor",
                model="gpt-4",
                prompt="Execute: {{ planner.output.plan }}",
                output={"result": OutputField(type="string")},
                routes=[RouteDef(to="$end")],
            ),
        ],
        output={"result": "{{ executor.output.result }}"},
    )


@pytest.fixture
def three_agent_config() -> WorkflowConfig:
    """Workflow with three sequential agents: a -> b -> c."""
    return WorkflowConfig(
        workflow=WorkflowDef(
            name="three-agent",
            entry_point="agent_a",
            runtime=RuntimeConfig(provider="copilot"),
            context=ContextConfig(mode="accumulate"),
            limits=LimitsConfig(max_iterations=10),
        ),
        agents=[
            AgentDef(
                name="agent_a",
                model="gpt-4",
                prompt="Agent A: {{ workflow.input.question }}",
                output={"answer_a": OutputField(type="string")},
                routes=[RouteDef(to="agent_b")],
            ),
            AgentDef(
                name="agent_b",
                model="gpt-4",
                prompt="Agent B: {{ agent_a.output.answer_a }}",
                output={"answer_b": OutputField(type="string")},
                routes=[RouteDef(to="agent_c")],
            ),
            AgentDef(
                name="agent_c",
                model="gpt-4",
                prompt="Agent C: {{ workflow.input.question }}",
                output={"answer_c": OutputField(type="string")},
                routes=[RouteDef(to="$end")],
            ),
        ],
        output={"answer": "{{ agent_c.output.answer_c }}"},
    )


@pytest.fixture
def parallel_workflow_config() -> WorkflowConfig:
    """Workflow with a parallel group followed by a finalizer agent."""
    return WorkflowConfig(
        workflow=WorkflowDef(
            name="parallel-workflow",
            entry_point="researchers",
            runtime=RuntimeConfig(provider="copilot"),
            context=ContextConfig(mode="accumulate"),
            limits=LimitsConfig(max_iterations=10),
        ),
        agents=[
            AgentDef(
                name="researcher_a",
                model="gpt-4",
                prompt="Research A",
                output={"finding": OutputField(type="string")},
            ),
            AgentDef(
                name="researcher_b",
                model="gpt-4",
                prompt="Research B",
                output={"finding": OutputField(type="string")},
            ),
            AgentDef(
                name="finalizer",
                model="gpt-4",
                prompt="Finalize: {{ researchers.outputs }}",
                output={"summary": OutputField(type="string")},
                routes=[RouteDef(to="$end")],
            ),
        ],
        parallel=[
            ParallelGroup(
                name="researchers",
                agents=["researcher_a", "researcher_b"],
                routes=[RouteDef(to="finalizer")],
            ),
        ],
        output={"summary": "{{ finalizer.output.summary }}"},
    )


class TestInterruptBetweenAgents:
    """Tests for between-agent interrupt handling."""

    @pytest.mark.asyncio
    async def test_no_interrupt_when_event_is_none(self, two_agent_config: WorkflowConfig) -> None:
        """Engine runs normally when interrupt_event is None (backward compat)."""
        responses = {
            "planner": {"plan": "the plan"},
            "executor": {"result": "done"},
        }

        provider = CopilotProvider(mock_handler=lambda a, p, c: responses[a.name])
        engine = WorkflowEngine(two_agent_config, provider, interrupt_event=None)

        result = await engine.run({"goal": "test"})
        assert result["result"] == "done"

    @pytest.mark.asyncio
    async def test_no_interrupt_when_event_not_set(self, two_agent_config: WorkflowConfig) -> None:
        """Engine runs normally when interrupt_event exists but is not set."""
        responses = {
            "planner": {"plan": "the plan"},
            "executor": {"result": "done"},
        }

        event = asyncio.Event()
        provider = CopilotProvider(mock_handler=lambda a, p, c: responses[a.name])
        engine = WorkflowEngine(two_agent_config, provider, interrupt_event=event)

        result = await engine.run({"goal": "test"})
        assert result["result"] == "done"

    @pytest.mark.asyncio
    async def test_cancel_action_resumes_normally(self, two_agent_config: WorkflowConfig) -> None:
        """Cancel action lets execution continue normally."""
        responses = {
            "planner": {"plan": "the plan"},
            "executor": {"result": "done"},
        }
        call_count = 0

        def mock_handler(agent, prompt, context):
            nonlocal call_count
            call_count += 1
            return responses[agent.name]

        event = asyncio.Event()
        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(two_agent_config, provider, interrupt_event=event)

        # Set the event so it triggers after the first agent
        def set_event_after_first(agent, prompt, context):
            nonlocal call_count
            call_count += 1
            result = responses[agent.name]
            if agent.name == "planner":
                event.set()
            return result

        provider._mock_handler = set_event_after_first

        cancel_result = InterruptResult(action=InterruptAction.CANCEL)
        with patch.object(
            engine._interrupt_handler, "handle_interrupt", return_value=cancel_result
        ):
            result = await engine.run({"goal": "test"})

        assert result["result"] == "done"
        assert call_count == 2

    @pytest.mark.asyncio
    async def test_continue_with_guidance_injects_guidance(
        self, three_agent_config: WorkflowConfig
    ) -> None:
        """Continue action adds guidance that appears in subsequent agent prompts."""
        received_prompts: dict[str, str] = {}

        def mock_handler(agent, prompt, context):
            received_prompts[agent.name] = prompt
            return {
                "answer_a": "answer from a",
                "answer_b": "answer from b",
                "answer_c": "final answer",
            }.get(list(agent.output.keys())[0], {})
            # Return single-key dicts matching output schema
            key = list(agent.output.keys())[0]
            return {key: f"answer from {agent.name}"}

        def mock_handler_proper(agent, prompt, context):
            received_prompts[agent.name] = prompt
            key = list(agent.output.keys())[0]
            return {key: f"answer from {agent.name}"}

        event = asyncio.Event()
        provider = CopilotProvider(mock_handler=mock_handler_proper)
        engine = WorkflowEngine(three_agent_config, provider, interrupt_event=event)

        # Trigger interrupt after agent_a
        original_execute = engine.executor.execute

        async def mock_execute(
            agent,
            context,
            guidance_section=None,
            interrupt_signal=None,
            event_callback=None,
        ):
            result = await original_execute(agent, context, guidance_section=guidance_section)
            if agent.name == "agent_a":
                event.set()
            return result

        engine.executor.execute = mock_execute

        guidance_result = InterruptResult(
            action=InterruptAction.CONTINUE,
            guidance="Focus on Python 3 only",
        )
        with patch.object(
            engine._interrupt_handler, "handle_interrupt", return_value=guidance_result
        ):
            await engine.run({"question": "test"})

        # Guidance should be accumulated in context
        assert "Focus on Python 3 only" in engine.context.user_guidance
        # agent_b's prompt should contain the guidance
        assert "[User Guidance]" in received_prompts["agent_b"]
        assert "Focus on Python 3 only" in received_prompts["agent_b"]

    @pytest.mark.asyncio
    async def test_skip_to_agent_overrides_routing(
        self, three_agent_config: WorkflowConfig
    ) -> None:
        """Skip action routes to the specified agent, bypassing normal routing."""
        executed_agents: list[str] = []

        def mock_handler(agent, prompt, context):
            executed_agents.append(agent.name)
            key = list(agent.output.keys())[0]
            return {key: f"answer from {agent.name}"}

        event = asyncio.Event()
        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(three_agent_config, provider, interrupt_event=event)

        # Trigger interrupt after agent_a, skip to agent_c
        original_execute = engine.executor.execute

        async def mock_execute(
            agent,
            context,
            guidance_section=None,
            interrupt_signal=None,
            event_callback=None,
        ):
            result = await original_execute(agent, context, guidance_section=guidance_section)
            if agent.name == "agent_a":
                event.set()
            return result

        engine.executor.execute = mock_execute

        skip_result = InterruptResult(
            action=InterruptAction.SKIP,
            skip_target="agent_c",
        )
        with patch.object(engine._interrupt_handler, "handle_interrupt", return_value=skip_result):
            result = await engine.run({"question": "test"})

        # agent_b should be skipped
        assert executed_agents == ["agent_a", "agent_c"]
        assert result["answer"] == "answer from agent_c"

    @pytest.mark.asyncio
    async def test_stop_raises_interrupt_error(self, two_agent_config: WorkflowConfig) -> None:
        """Stop action raises InterruptError."""
        event = asyncio.Event()

        def mock_handler(agent, prompt, context):
            if agent.name == "planner":
                event.set()
            return {"plan": "the plan", "result": "done"}.get(list(agent.output.keys())[0], {})

        def mock_handler_proper(agent, prompt, context):
            if agent.name == "planner":
                event.set()
            key = list(agent.output.keys())[0]
            return {key: f"result from {agent.name}"}

        provider = CopilotProvider(mock_handler=mock_handler_proper)
        engine = WorkflowEngine(two_agent_config, provider, interrupt_event=event)

        stop_result = InterruptResult(action=InterruptAction.STOP)
        with (
            patch.object(engine._interrupt_handler, "handle_interrupt", return_value=stop_result),
            pytest.raises(InterruptError, match="Workflow stopped by user interrupt"),
        ):
            await engine.run({"goal": "test"})

    @pytest.mark.asyncio
    async def test_stop_saves_checkpoint(self, two_agent_config: WorkflowConfig) -> None:
        """Stop action triggers checkpoint save via ConductorError handler."""
        # Requirement: stopping between agents invokes the failure checkpoint writer.
        event = asyncio.Event()

        def mock_handler(agent, prompt, context):
            if agent.name == "planner":
                event.set()
            key = list(agent.output.keys())[0]
            return {key: f"result from {agent.name}"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(
            two_agent_config,
            provider,
            interrupt_event=event,
            workflow_path=Path(two_agent_config.workflow.name),
        )

        stop_result = InterruptResult(action=InterruptAction.STOP)
        with (
            patch.object(engine._interrupt_handler, "handle_interrupt", return_value=stop_result),
            patch.object(engine, "_save_checkpoint_on_failure") as mock_checkpoint,
            pytest.raises(InterruptError),
        ):
            await engine.run({"goal": "test"})

        # InterruptError is a subclass of ConductorError, so checkpoint should be saved
        mock_checkpoint.assert_called_once()
        saved_error = mock_checkpoint.call_args[0][0]
        assert isinstance(saved_error, InterruptError)

    @pytest.mark.asyncio
    async def test_stop_emits_stopped_by_user_flag(self, two_agent_config: WorkflowConfig) -> None:
        """The in-loop Stop (InterruptError) path flags ``workflow_failed`` with
        ``stopped_by_user`` so the dashboard renders the calm "Workflow Stopped"
        banner rather than a crash banner (issue #245)."""
        event = asyncio.Event()

        def mock_handler(agent, prompt, context):
            if agent.name == "planner":
                event.set()
            key = list(agent.output.keys())[0]
            return {key: f"result from {agent.name}"}

        emitter = WorkflowEventEmitter()
        events: list[WorkflowEvent] = []
        emitter.subscribe(events.append)

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(
            two_agent_config,
            provider,
            interrupt_event=event,
            event_emitter=emitter,
        )

        stop_result = InterruptResult(action=InterruptAction.STOP)
        with (
            patch.object(engine._interrupt_handler, "handle_interrupt", return_value=stop_result),
            pytest.raises(InterruptError),
        ):
            await engine.run({"goal": "test"})

        failed = [e for e in events if e.type == "workflow_failed"]
        assert len(failed) == 1
        assert failed[0].data["stopped_by_user"] is True
        assert failed[0].data["error_type"] == "InterruptError"

    @pytest.mark.asyncio
    async def test_keyboard_interrupt_still_works(self, two_agent_config: WorkflowConfig) -> None:
        """Ctrl+C (KeyboardInterrupt) is distinct from InterruptError."""
        event = asyncio.Event()

        def mock_handler(agent, prompt, context):
            if agent.name == "executor":
                raise KeyboardInterrupt()
            return {"plan": "the plan"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(two_agent_config, provider, interrupt_event=event)

        with pytest.raises(KeyboardInterrupt):
            await engine.run({"goal": "test"})

    @pytest.mark.asyncio
    async def test_interrupt_handler_receives_correct_args(
        self, three_agent_config: WorkflowConfig
    ) -> None:
        """Verify the handler receives current agent, iteration, preview, etc."""
        event = asyncio.Event()

        def mock_handler(agent, prompt, context):
            if agent.name == "agent_a":
                event.set()
            key = list(agent.output.keys())[0]
            return {key: f"result from {agent.name}"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(three_agent_config, provider, interrupt_event=event)

        cancel_result = InterruptResult(action=InterruptAction.CANCEL)
        with patch.object(
            engine._interrupt_handler,
            "handle_interrupt",
            return_value=cancel_result,
        ) as mock_handle:
            await engine.run({"question": "test"})

        mock_handle.assert_called_once()
        call_kwargs = mock_handle.call_args[1] if mock_handle.call_args[1] else {}
        call_args = mock_handle.call_args[0] if mock_handle.call_args[0] else ()

        # Positional or keyword - get all the args
        if call_args:
            current_agent = call_args[0]
            iteration = call_args[1]
            last_output_preview = call_args[2]
            available_agents = call_args[3]
            accumulated_guidance = call_args[4]
        else:
            current_agent = call_kwargs["current_agent"]
            iteration = call_kwargs["iteration"]
            last_output_preview = call_kwargs["last_output_preview"]
            available_agents = call_kwargs["available_agents"]
            accumulated_guidance = call_kwargs["accumulated_guidance"]

        # The interrupt fires after agent_a, so next agent is agent_b
        assert current_agent == "agent_b"
        assert iteration == 1  # One agent has completed
        assert last_output_preview is not None
        assert "result from agent_a" in last_output_preview
        # Available agents should be all top-level agents
        assert available_agents == ["agent_a", "agent_b", "agent_c"]
        assert accumulated_guidance == []

    @pytest.mark.asyncio
    async def test_multiple_interrupts_accumulate_guidance(
        self, three_agent_config: WorkflowConfig
    ) -> None:
        """Multiple interrupt-and-continue cycles accumulate guidance."""
        event = asyncio.Event()
        interrupt_count = 0

        def mock_handler(agent, prompt, context):
            nonlocal interrupt_count
            event.set()
            interrupt_count += 1
            key = list(agent.output.keys())[0]
            return {key: f"result from {agent.name}"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(three_agent_config, provider, interrupt_event=event)

        guidance_results = iter(
            [
                InterruptResult(action=InterruptAction.CONTINUE, guidance="Guidance 1"),
                InterruptResult(action=InterruptAction.CONTINUE, guidance="Guidance 2"),
                InterruptResult(action=InterruptAction.CANCEL),
            ]
        )

        with patch.object(
            engine._interrupt_handler,
            "handle_interrupt",
            side_effect=lambda *a, **kw: next(guidance_results),
        ):
            await engine.run({"question": "test"})

        assert engine.context.user_guidance == ["Guidance 1", "Guidance 2"]

    @pytest.mark.asyncio
    async def test_skip_gates_auto_cancels_interrupt(
        self, two_agent_config: WorkflowConfig
    ) -> None:
        """When skip_gates=True, interrupt handler auto-cancels."""
        event = asyncio.Event()

        def mock_handler(agent, prompt, context):
            if agent.name == "planner":
                event.set()
            key = list(agent.output.keys())[0]
            return {key: f"result from {agent.name}"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(two_agent_config, provider, interrupt_event=event, skip_gates=True)

        # skip_gates=True should auto-cancel - the interrupt handler returns CANCEL
        result = await engine.run({"goal": "test"})
        assert result["result"] == "result from executor"


class TestInterruptDuringParallelGroup:
    """Tests for interrupt queuing during parallel/for-each groups."""

    @pytest.mark.asyncio
    async def test_interrupt_during_parallel_deferred(
        self, parallel_workflow_config: WorkflowConfig
    ) -> None:
        """Interrupt fired during parallel group is handled after group completes."""
        event = asyncio.Event()
        handler_called = False

        def mock_handler(agent, prompt, context):
            if agent.name == "researcher_a":
                # Set interrupt during parallel execution
                event.set()
            key = list(agent.output.keys())[0]
            return {key: f"finding from {agent.name}"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(parallel_workflow_config, provider, interrupt_event=event)

        async def mock_handle_interrupt(*args, **kwargs):
            nonlocal handler_called
            handler_called = True
            return InterruptResult(action=InterruptAction.CANCEL)

        with patch.object(
            engine._interrupt_handler,
            "handle_interrupt",
            side_effect=mock_handle_interrupt,
        ):
            result = await engine.run({"goal": "test"})

        # The interrupt handler should be called after the parallel group completes
        assert handler_called
        # Both parallel agents should have executed
        assert "researchers" in engine.context.agent_outputs
        # Finalizer should have run because we cancelled the interrupt
        assert result["summary"] == "finding from finalizer"

    @pytest.mark.asyncio
    async def test_interrupt_during_parallel_stop_before_next(
        self, parallel_workflow_config: WorkflowConfig
    ) -> None:
        """Interrupt with stop during parallel group stops before next agent."""
        event = asyncio.Event()

        def mock_handler(agent, prompt, context):
            if agent.name == "researcher_a":
                event.set()
            key = list(agent.output.keys())[0]
            return {key: f"finding from {agent.name}"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(parallel_workflow_config, provider, interrupt_event=event)

        stop_result = InterruptResult(action=InterruptAction.STOP)
        with (
            patch.object(engine._interrupt_handler, "handle_interrupt", return_value=stop_result),
            pytest.raises(InterruptError),
        ):
            await engine.run({"goal": "test"})

        # Parallel group should have completed, but finalizer should not have run
        assert "researchers" in engine.context.agent_outputs
        assert "finalizer" not in engine.context.agent_outputs


class TestCheckInterruptMethod:
    """Tests for the _check_interrupt helper method."""

    @pytest.mark.asyncio
    async def test_returns_none_when_no_event(self, two_agent_config: WorkflowConfig) -> None:
        """Returns None when interrupt_event is None."""
        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        engine = WorkflowEngine(two_agent_config, provider, interrupt_event=None)

        result = await engine._check_interrupt("some_agent")
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_not_set(self, two_agent_config: WorkflowConfig) -> None:
        """Returns None when interrupt_event exists but is not set."""
        event = asyncio.Event()
        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        engine = WorkflowEngine(two_agent_config, provider, interrupt_event=event)

        result = await engine._check_interrupt("some_agent")
        assert result is None

    @pytest.mark.asyncio
    async def test_clears_event_on_interrupt(self, two_agent_config: WorkflowConfig) -> None:
        """Event is cleared when interrupt is handled."""
        event = asyncio.Event()
        event.set()
        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        engine = WorkflowEngine(two_agent_config, provider, interrupt_event=event)

        cancel_result = InterruptResult(action=InterruptAction.CANCEL)
        with patch.object(
            engine._interrupt_handler, "handle_interrupt", return_value=cancel_result
        ):
            await engine._check_interrupt("some_agent")

        assert not event.is_set()

    @pytest.mark.asyncio
    async def test_builds_output_preview_from_context(
        self, two_agent_config: WorkflowConfig
    ) -> None:
        """Output preview is built from the latest agent output in context."""
        event = asyncio.Event()
        event.set()
        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        engine = WorkflowEngine(two_agent_config, provider, interrupt_event=event)

        # Store some output in context
        engine.context.store("planner", {"plan": "my detailed plan"})

        cancel_result = InterruptResult(action=InterruptAction.CANCEL)
        with patch.object(
            engine._interrupt_handler,
            "handle_interrupt",
            return_value=cancel_result,
        ) as mock_handle:
            await engine._check_interrupt("executor")

        call_kwargs = mock_handle.call_args
        preview = call_kwargs[1].get("last_output_preview") or call_kwargs[0][2]
        assert "my detailed plan" in preview

    @pytest.mark.asyncio
    async def test_no_output_preview_when_context_empty(
        self, two_agent_config: WorkflowConfig
    ) -> None:
        """Output preview is None when no agents have executed yet."""
        event = asyncio.Event()
        event.set()
        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        engine = WorkflowEngine(two_agent_config, provider, interrupt_event=event)

        cancel_result = InterruptResult(action=InterruptAction.CANCEL)
        with patch.object(
            engine._interrupt_handler,
            "handle_interrupt",
            return_value=cancel_result,
        ) as mock_handle:
            await engine._check_interrupt("planner")

        call_kwargs = mock_handle.call_args
        # handle_interrupt uses keyword arguments
        preview = call_kwargs[1].get(
            "last_output_preview",
            call_kwargs[0][2] if len(call_kwargs[0]) > 2 else None,
        )
        assert preview is None

    @pytest.mark.asyncio
    async def test_output_preview_serializes_non_ascii_unescaped(
        self, two_agent_config: WorkflowConfig
    ) -> None:
        # Requirement: the interrupt preview shown to the user must render
        # non-ASCII agent output as real text, not \uXXXX escapes (issue #356,
        # PR #359 review).
        event = asyncio.Event()
        event.set()
        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        engine = WorkflowEngine(two_agent_config, provider, interrupt_event=event)

        engine.context.store("planner", {"plan": "план 你好"})

        cancel_result = InterruptResult(action=InterruptAction.CANCEL)
        with patch.object(
            engine._interrupt_handler,
            "handle_interrupt",
            return_value=cancel_result,
        ) as mock_handle:
            await engine._check_interrupt("executor")

        call_kwargs = mock_handle.call_args
        preview = call_kwargs[1].get("last_output_preview") or call_kwargs[0][2]
        assert "план 你好" in preview
        assert "\\u4f60" not in preview
        assert "\\u043f" not in preview


class TestGetTopLevelAgentNames:
    """Tests for _get_top_level_agent_names helper."""

    @pytest.mark.asyncio
    async def test_returns_all_top_level_agents(self, three_agent_config: WorkflowConfig) -> None:
        """Returns all agents defined in config.agents."""
        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        engine = WorkflowEngine(three_agent_config, provider)

        names = engine._get_top_level_agent_names()
        assert names == ["agent_a", "agent_b", "agent_c"]

    @pytest.mark.asyncio
    async def test_includes_agents_used_in_parallel_groups(
        self, parallel_workflow_config: WorkflowConfig
    ) -> None:
        """Agents used in parallel groups are still listed as top-level agents.

        They are defined in config.agents even though they are referenced
        by parallel groups. The interrupt handler shows all top-level agents.
        """
        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        engine = WorkflowEngine(parallel_workflow_config, provider)

        names = engine._get_top_level_agent_names()
        assert "researcher_a" in names
        assert "researcher_b" in names
        assert "finalizer" in names


class TestHandleInterruptResult:
    """Tests for _handle_interrupt_result helper."""

    @pytest.mark.asyncio
    async def test_continue_adds_guidance(self, two_agent_config: WorkflowConfig) -> None:
        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        engine = WorkflowEngine(two_agent_config, provider)

        result = InterruptResult(action=InterruptAction.CONTINUE, guidance="Be concise")
        next_agent = await engine._handle_interrupt_result(result, "executor")

        assert next_agent == "executor"
        assert "Be concise" in engine.context.user_guidance

    @pytest.mark.asyncio
    async def test_continue_without_guidance(self, two_agent_config: WorkflowConfig) -> None:
        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        engine = WorkflowEngine(two_agent_config, provider)

        result = InterruptResult(action=InterruptAction.CONTINUE, guidance=None)
        next_agent = await engine._handle_interrupt_result(result, "executor")

        assert next_agent == "executor"
        assert engine.context.user_guidance == []

    @pytest.mark.asyncio
    async def test_skip_returns_target(self, two_agent_config: WorkflowConfig) -> None:
        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        engine = WorkflowEngine(two_agent_config, provider)

        result = InterruptResult(action=InterruptAction.SKIP, skip_target="executor")
        next_agent = await engine._handle_interrupt_result(result, "planner")

        assert next_agent == "executor"

    @pytest.mark.asyncio
    async def test_stop_raises_interrupt_error(self, two_agent_config: WorkflowConfig) -> None:
        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        engine = WorkflowEngine(two_agent_config, provider)

        result = InterruptResult(action=InterruptAction.STOP)
        with pytest.raises(InterruptError) as exc_info:
            await engine._handle_interrupt_result(result, "planner")

        assert exc_info.value.agent_name == "planner"

    @pytest.mark.asyncio
    async def test_cancel_returns_same_agent(self, two_agent_config: WorkflowConfig) -> None:
        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        engine = WorkflowEngine(two_agent_config, provider)

        result = InterruptResult(action=InterruptAction.CANCEL)
        next_agent = await engine._handle_interrupt_result(result, "executor")

        assert next_agent == "executor"


class TestPartialOutputHandling:
    """Tests for mid-agent interrupt partial output handling in the engine."""

    async def test_soft_stop_during_provider_retry_reaches_pause_and_checkpoint(
        self, tmp_path: Path
    ) -> None:
        # A soft stop during backoff enters the normal pause path and saves the stopped step.
        from pydantic_ai import Agent
        from pydantic_ai.exceptions import ModelHTTPError
        from pydantic_ai.models.test import TestModel

        from conductor.engine.checkpoint import CheckpointManager
        from conductor.providers.claude import ClaudeProvider

        config = WorkflowConfig.model_validate(
            {
                "workflow": {
                    "name": "retry-stop",
                    "entry_point": "answer",
                    "runtime": {"provider": "claude"},
                },
                "agents": [
                    {
                        "name": "answer",
                        "prompt": "Answer",
                        "output": {"answer": {"type": "string"}},
                        "retry": {"max_attempts": 2},
                        "validator": {"criteria": "Check the answer"},
                        "routes": [{"to": "$end"}],
                    }
                ],
            }
        )
        workflow_path = tmp_path / "workflow.yaml"
        workflow_path.write_text(
            "workflow: {name: retry-stop, entry_point: answer}\n", encoding="utf-8"
        )
        interrupt = asyncio.Event()
        emitter = WorkflowEventEmitter()
        events: list[WorkflowEvent] = []

        def listen(event: WorkflowEvent) -> None:
            events.append(event)
            if event.type == "agent_retry":
                asyncio.get_running_loop().call_soon(interrupt.set)

        emitter.subscribe(listen)
        provider = ClaudeProvider(api_key="test-key", resolve_environment=False)
        engine = WorkflowEngine(
            config,
            provider,
            interrupt_event=interrupt,
            event_emitter=emitter,
            workflow_path=workflow_path,
        )
        with (
            patch.object(provider, "get_max_prompt_tokens", return_value=None),
            patch.object(provider, "get_max_output_tokens", return_value=None),
            patch(
                "conductor.providers._pydantic_ai.agent_builder.build_agent",
                return_value=Agent(TestModel()),
            ),
            patch(
                "conductor.providers._pydantic_ai.interrupt.run_with_interrupt",
                side_effect=ModelHTTPError(429, "test-model", {"retry_after": 3600}),
            ) as attempt,
            patch.object(
                engine._interrupt_handler,
                "handle_interrupt",
                return_value=InterruptResult(action=InterruptAction.STOP),
            ) as pause,
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
            pytest.raises(InterruptError),
        ):
            async with asyncio.timeout(3):
                await engine.run({})

        attempt.assert_awaited_once()
        pause.assert_awaited_once()
        assert not interrupt.is_set()
        assert any(e.type == "workflow_failed" and e.data.get("stopped_by_user") for e in events)
        assert engine._last_checkpoint_path is not None
        checkpoint = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
        assert checkpoint.current_agent == "answer"
        assert checkpoint.failure is not None
        assert checkpoint.failure["error_type"] == "InterruptError"
        assert "answer" not in checkpoint.context["agent_outputs"]
        assert not {"agent_validator_start", "route_taken"}.intersection(e.type for e in events)

    @pytest.mark.asyncio
    async def test_partial_output_triggers_interrupt_handler(
        self, two_agent_config: WorkflowConfig
    ) -> None:
        """When provider returns partial output, interrupt handler is invoked."""
        from conductor.providers.base import AgentOutput

        handler_called = False

        def mock_handler(agent, prompt, context):
            key = list(agent.output.keys())[0]
            return {key: f"result from {agent.name}"}

        event = asyncio.Event()
        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(two_agent_config, provider, interrupt_event=event)

        # Replace executor.execute to return partial output on first call
        original_execute = engine.executor.execute
        execute_calls = 0

        async def mock_execute(
            agent,
            context,
            guidance_section=None,
            interrupt_signal=None,
            event_callback=None,
        ):
            nonlocal execute_calls
            execute_calls += 1
            result = await original_execute(agent, context, guidance_section=guidance_section)
            if agent.name == "planner" and execute_calls == 1:
                result = AgentOutput(
                    content={"plan": "partial plan"},
                    raw_response="partial",
                    partial=True,
                )
            return result

        engine.executor.execute = mock_execute

        cancel_result = InterruptResult(action=InterruptAction.CANCEL)

        async def mock_handle_interrupt(*args, **kwargs):
            nonlocal handler_called
            handler_called = True
            return cancel_result

        with patch.object(
            engine._interrupt_handler,
            "handle_interrupt",
            side_effect=mock_handle_interrupt,
        ):
            result = await engine.run({"goal": "test"})

        assert handler_called
        assert result["result"] == "result from executor"

    @pytest.mark.asyncio
    async def test_partial_output_continue_with_guidance_re_executes(
        self, two_agent_config: WorkflowConfig
    ) -> None:
        """When user provides guidance after partial output, agent is re-executed."""
        from conductor.providers.base import AgentOutput

        event = asyncio.Event()
        provider = CopilotProvider(
            mock_handler=lambda a, p, c: {list(a.output.keys())[0]: f"result from {a.name}"}
        )
        engine = WorkflowEngine(two_agent_config, provider, interrupt_event=event)

        original_execute = engine.executor.execute
        execute_calls: list[tuple] = []

        async def mock_execute(
            agent,
            context,
            guidance_section=None,
            interrupt_signal=None,
            event_callback=None,
        ):
            execute_calls.append((agent.name, guidance_section))
            result = await original_execute(agent, context, guidance_section=guidance_section)
            if (
                agent.name == "planner"
                and len([c for c in execute_calls if c[0] == "planner"]) == 1
            ):
                return AgentOutput(
                    content={"plan": "partial plan"},
                    raw_response="partial",
                    partial=True,
                )
            return result

        engine.executor.execute = mock_execute

        guidance_result = InterruptResult(
            action=InterruptAction.CONTINUE,
            guidance="Be more specific",
        )
        with patch.object(
            engine._interrupt_handler,
            "handle_interrupt",
            return_value=guidance_result,
        ):
            await engine.run({"goal": "test"})

        # Guidance should be accumulated
        assert "Be more specific" in engine.context.user_guidance
        # Planner should have been called twice (first partial, then re-execute)
        planner_calls = [c for c in execute_calls if c[0] == "planner"]
        assert len(planner_calls) == 2

    @pytest.mark.asyncio
    async def test_partial_output_stop_raises_interrupt_error(
        self, two_agent_config: WorkflowConfig
    ) -> None:
        """When user selects stop after partial output, InterruptError is raised."""
        from conductor.providers.base import AgentOutput

        event = asyncio.Event()
        provider = CopilotProvider(
            mock_handler=lambda a, p, c: {list(a.output.keys())[0]: f"result from {a.name}"}
        )
        engine = WorkflowEngine(two_agent_config, provider, interrupt_event=event)

        original_execute = engine.executor.execute

        async def mock_execute(
            agent,
            context,
            guidance_section=None,
            interrupt_signal=None,
            event_callback=None,
        ):
            result = await original_execute(agent, context, guidance_section=guidance_section)
            if agent.name == "planner":
                return AgentOutput(
                    content={"plan": "partial"},
                    raw_response="partial",
                    partial=True,
                )
            return result

        engine.executor.execute = mock_execute

        stop_result = InterruptResult(action=InterruptAction.STOP)
        with (
            patch.object(
                engine._interrupt_handler,
                "handle_interrupt",
                return_value=stop_result,
            ),
            pytest.raises(InterruptError),
        ):
            await engine.run({"goal": "test"})

    @pytest.mark.asyncio
    async def test_mock_providers_work_after_abc_change(self) -> None:
        """Verify all mock providers still instantiate and run after ABC signature change."""
        from conductor.providers.base import AgentOutput, AgentProvider

        class TestMockProvider(AgentProvider, abstract=True):
            async def execute(
                self,
                agent: AgentDef,
                context: dict,
                rendered_prompt: str,
                tools: list[str] | None = None,
                interrupt_signal: asyncio.Event | None = None,
                event_callback=None,
                skill_directories: list[str] | None = None,
                custom_agents: list[dict[str, Any]] | None = None,
                extra_mcp_servers: dict[str, Any] | None = None,
                continuation_state: Any = None,
            ) -> AgentOutput:
                return AgentOutput(content={"result": "mock"}, raw_response="mock")

            async def validate_connection(self) -> bool:
                return True

            async def close(self) -> None:
                pass

        provider = TestMockProvider()
        agent = AgentDef(name="test", model="gpt-4", prompt="test")
        result = await provider.execute(agent, {}, "prompt")
        assert result.content == {"result": "mock"}
        assert result.partial is False

        # With interrupt_signal
        event = asyncio.Event()
        result2 = await provider.execute(agent, {}, "prompt", interrupt_signal=event)
        assert result2.content == {"result": "mock"}


class TestCheckInterruptSubworkflow:
    """Tests for _check_interrupt behavior at subworkflow depth > 0.

    At root depth, a between-agent interrupt in web mode is silently
    consumed (the partial-output handler does the real pausing). In
    subworkflows the interrupt MUST propagate so the child engine
    unwinds back to the parent — otherwise Stop is a no-op while a
    sub-workflow runs.
    """

    @pytest.mark.asyncio
    async def test_check_interrupt_raises_in_subworkflow(
        self, two_agent_config: WorkflowConfig
    ) -> None:
        """Sub-engine raises InterruptError when interrupt is set in web mode."""
        from types import SimpleNamespace

        event = asyncio.Event()
        event.set()

        # Truthy stand-in: _check_interrupt only checks ``is not None``.
        web_dashboard = SimpleNamespace()

        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        engine = WorkflowEngine(
            two_agent_config,
            provider,
            interrupt_event=event,
            web_dashboard=web_dashboard,  # type: ignore[arg-type]
            _subworkflow_depth=1,
        )

        with pytest.raises(InterruptError) as exc_info:
            await engine._check_interrupt("inner_agent")

        assert exc_info.value.agent_name == "inner_agent"
        # Event should have been cleared even though we raised.
        assert not event.is_set()

    @pytest.mark.asyncio
    async def test_check_interrupt_consumed_silently_at_root(
        self, two_agent_config: WorkflowConfig
    ) -> None:
        """Root-depth web mode consumes the flag silently (regression guard)."""
        from types import SimpleNamespace

        event = asyncio.Event()
        event.set()
        web_dashboard = SimpleNamespace()

        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        engine = WorkflowEngine(
            two_agent_config,
            provider,
            interrupt_event=event,
            web_dashboard=web_dashboard,  # type: ignore[arg-type]
            _subworkflow_depth=0,
        )

        # Returns None (no interrupt result) and clears the flag without raising.
        result = await engine._check_interrupt("planner")
        assert result is None
        assert not event.is_set()


class TestHandleWebPauseSubworkflow:
    """Tests for _handle_web_pause behavior at subworkflow depth > 0.

    A second Stop click while a sub-workflow agent is paused must be
    able to abort the workflow without requiring the user to first
    Resume and wait for the next between-agent check.
    """

    def _make_dashboard(self) -> object:
        """Build a minimal stand-in for WebDashboard's pause-time surface."""
        from types import SimpleNamespace

        return SimpleNamespace(
            has_connections=lambda: True,
            resume_event=asyncio.Event(),
            kill_event=asyncio.Event(),
            disconnect_event=asyncio.Event(),
        )

    @pytest.mark.asyncio
    async def test_handle_web_pause_stop_event_in_subworkflow(
        self, two_agent_config: WorkflowConfig
    ) -> None:
        """Sub-engine pause unblocks on interrupt_event with InterruptError."""
        from conductor.providers.base import AgentOutput

        interrupt_event = asyncio.Event()
        web_dashboard = self._make_dashboard()

        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        engine = WorkflowEngine(
            two_agent_config,
            provider,
            interrupt_event=interrupt_event,
            web_dashboard=web_dashboard,  # type: ignore[arg-type]
            _subworkflow_depth=1,
        )

        partial = AgentOutput(content={"plan": "partial"}, raw_response="x", partial=True)

        async def trigger_stop() -> None:
            # Give _handle_web_pause a moment to set up its wait tasks
            # before we set the interrupt event.
            await asyncio.sleep(0.05)
            interrupt_event.set()

        with pytest.raises(InterruptError) as exc_info:
            await asyncio.gather(
                engine._handle_web_pause("planner", partial),
                trigger_stop(),
            )
        assert exc_info.value.agent_name == "planner"
        # interrupt_event should be cleared after consumption so subsequent
        # checks don't trip on a stale flag.
        assert not interrupt_event.is_set()

    @pytest.mark.asyncio
    async def test_handle_web_pause_root_ignores_interrupt_event(
        self, two_agent_config: WorkflowConfig
    ) -> None:
        """Root-depth pause does NOT subscribe to interrupt_event.

        At root, Stop-while-paused is intentionally not honored — only
        Kill works. This documents the asymmetry with subworkflow
        behavior; see workflow.py:_handle_web_pause.
        """
        from conductor.providers.base import AgentOutput

        interrupt_event = asyncio.Event()
        web_dashboard = self._make_dashboard()

        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        engine = WorkflowEngine(
            two_agent_config,
            provider,
            interrupt_event=interrupt_event,
            web_dashboard=web_dashboard,  # type: ignore[arg-type]
            _subworkflow_depth=0,
        )

        partial = AgentOutput(content={"plan": "partial"}, raw_response="x", partial=True)

        async def signal_then_resume() -> None:
            await asyncio.sleep(0.05)
            # Setting the interrupt event should NOT unpause the root engine.
            interrupt_event.set()
            await asyncio.sleep(0.05)
            # Resume is the only way out at root depth.
            web_dashboard.resume_event.set()

        result, _ = await asyncio.gather(
            engine._handle_web_pause("planner", partial),
            signal_then_resume(),
        )
        # Resume returned handled=True; no InterruptError raised.
        assert result.handled is True


class TestHandleWebPauseReasons:
    """Pins for ``WebPauseOutcome.reason`` and the ``agent_resumed`` contract.

    Callers whose interrupted work has unknown external side effects (an
    in-flight ``type: mcp`` tool call) re-execute only on an explicit resume
    decision, so the outcome must distinguish Resume/guidance from a
    disconnect — and a disconnect must NOT emit ``agent_resumed`` (the LLM
    caller emits it only when it actually auto-resumes).
    """

    def _make_dashboard(self) -> object:
        from types import SimpleNamespace

        return SimpleNamespace(
            has_connections=lambda: True,
            resume_event=asyncio.Event(),
            kill_event=asyncio.Event(),
            disconnect_event=asyncio.Event(),
        )

    def _make_engine(self, config: WorkflowConfig, dashboard: object) -> WorkflowEngine:
        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        engine = WorkflowEngine(
            config,
            provider,
            interrupt_event=asyncio.Event(),
            web_dashboard=dashboard,  # type: ignore[arg-type]
        )
        emitter = WorkflowEventEmitter()
        received: list[WorkflowEvent] = []
        emitter.subscribe(received.append)
        engine._event_emitter = emitter
        engine._received_for_test = received  # type: ignore[attr-defined]
        return engine

    @pytest.mark.asyncio
    async def test_disconnect_reason_and_no_agent_resumed(
        self, two_agent_config: WorkflowConfig
    ) -> None:
        # Requirement: a mid-pause disconnect resolves the wait with
        # reason="disconnect" and emits NO agent_resumed — disconnecting is
        # not a resume decision, and reporting one would be a lie on the
        # mcp parking path.
        from conductor.providers.base import AgentOutput

        dashboard = self._make_dashboard()
        engine = self._make_engine(two_agent_config, dashboard)
        partial = AgentOutput(content={"plan": "partial"}, raw_response="x", partial=True)

        async def disconnect() -> None:
            await asyncio.sleep(0.05)
            dashboard.disconnect_event.set()  # type: ignore[attr-defined]

        outcome, _ = await asyncio.gather(
            engine._handle_web_pause("planner", partial), disconnect()
        )

        assert outcome.handled is True
        assert outcome.reason == "disconnect"
        assert outcome.guidance == []
        resumed = [e for e in engine._received_for_test if e.type == "agent_resumed"]
        assert resumed == []

    @pytest.mark.asyncio
    async def test_resume_reason_emits_agent_resumed(
        self, two_agent_config: WorkflowConfig
    ) -> None:
        # Requirement: an explicit Resume click keeps reason="resume" and
        # still emits agent_resumed — the explicit-decision path both
        # callers re-execute on.
        from conductor.providers.base import AgentOutput

        dashboard = self._make_dashboard()
        engine = self._make_engine(two_agent_config, dashboard)
        partial = AgentOutput(content={"plan": "partial"}, raw_response="x", partial=True)

        async def resume() -> None:
            await asyncio.sleep(0.05)
            dashboard.resume_event.set()  # type: ignore[attr-defined]

        outcome, _ = await asyncio.gather(engine._handle_web_pause("planner", partial), resume())

        assert outcome.handled is True
        assert outcome.reason == "resume"
        resumed = [e for e in engine._received_for_test if e.type == "agent_resumed"]
        assert len(resumed) == 1
        assert resumed[0].data["with_guidance"] is False

    @pytest.mark.asyncio
    async def test_resume_wins_over_simultaneous_disconnect(
        self, two_agent_config: WorkflowConfig
    ) -> None:
        # Requirement: when a Resume click and the last client's disconnect
        # complete in the SAME wait batch, the explicit decision wins —
        # reason="resume" and exactly one agent_resumed. Parking a run the
        # user explicitly resumed would discard their decision.
        from conductor.providers.base import AgentOutput

        dashboard = self._make_dashboard()
        engine = self._make_engine(two_agent_config, dashboard)
        partial = AgentOutput(content={"plan": "partial"}, raw_response="x", partial=True)

        async def resume_and_disconnect() -> None:
            await asyncio.sleep(0.05)
            dashboard.resume_event.set()  # type: ignore[attr-defined]
            dashboard.disconnect_event.set()  # type: ignore[attr-defined]

        outcome, _ = await asyncio.gather(
            engine._handle_web_pause("planner", partial), resume_and_disconnect()
        )

        assert outcome.handled is True
        assert outcome.reason == "resume"
        resumed = [e for e in engine._received_for_test if e.type == "agent_resumed"]
        assert len(resumed) == 1
        assert resumed[0].data["with_guidance"] is False

    @pytest.mark.asyncio
    async def test_no_dashboard_is_unavailable(self, two_agent_config: WorkflowConfig) -> None:
        # Requirement: without a dashboard the outcome is reason=
        # "unavailable" (handled=False) so the caller falls through to the
        # CLI interactive handler — an explicit decision by definition.
        from conductor.providers.base import AgentOutput

        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        engine = WorkflowEngine(two_agent_config, provider, interrupt_event=asyncio.Event())
        partial = AgentOutput(content={"plan": "partial"}, raw_response="x", partial=True)

        outcome = await engine._handle_web_pause("planner", partial)

        assert outcome.handled is False
        assert outcome.reason == "unavailable"


class TestInterruptedAttemptUsage:
    """An interrupted attempt was billed, so it counts even if its output is dropped."""

    def _engine(
        self,
        config: WorkflowConfig,
        first: dict[str, Any],
        *,
        input_tokens: int | None = 1000,
        dashboard: object | None = None,
    ) -> WorkflowEngine:
        """Build an engine whose first planner attempt is interrupted after ``input_tokens``."""
        from conductor.providers.base import AgentOutput

        attempts = 0

        async def execute(*, agent: AgentDef, **kwargs: Any) -> AgentOutput:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return AgentOutput(
                    content=first,
                    raw_response="",
                    model="gpt-4",
                    input_tokens=input_tokens,
                    output_tokens=input_tokens and 100,
                    partial=True,
                )
            return AgentOutput(
                content={next(iter(agent.output or {})): "done"},
                raw_response="",
                model="gpt-4",
                input_tokens=7,
                output_tokens=1,
            )

        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        provider.execute = execute  # type: ignore[method-assign]
        return WorkflowEngine(
            config,
            provider,
            interrupt_event=asyncio.Event(),
            web_dashboard=dashboard,  # type: ignore[arg-type]
        )

    def _rows(self, engine: WorkflowEngine) -> list[tuple[str, int, int]]:
        rows = engine.usage_tracker.get_summary().agents
        return [(r.agent_name, r.input_tokens, r.output_tokens) for r in rows]

    @pytest.mark.parametrize(
        ("first", "decision", "expected"),
        [
            pytest.param(
                {"plan": "partial"},
                InterruptResult(action=InterruptAction.CONTINUE, guidance="Be specific"),
                [("planner", 1000, 100), ("planner", 7, 1), ("executor", 7, 1)],
                id="guidance",
            ),
            pytest.param(
                {"plan": "partial"},
                InterruptResult(action=InterruptAction.CANCEL),
                [("planner", 1000, 100), ("executor", 7, 1)],
                id="partial-kept",
            ),
            pytest.param(
                {},
                InterruptResult(action=InterruptAction.CONTINUE, guidance="Be specific"),
                [("planner", 1000, 100), ("planner", 7, 1), ("executor", 7, 1)],
                id="no-partial-text",
            ),
        ],
    )
    async def test_terminal_decision(
        self,
        two_agent_config: WorkflowConfig,
        first: dict[str, Any],
        decision: InterruptResult,
        expected: list[tuple[str, int, int]],
    ) -> None:
        engine = self._engine(two_agent_config, first)
        with patch.object(engine._interrupt_handler, "handle_interrupt", return_value=decision):
            await engine.run({"goal": "test"})
        assert self._rows(engine) == expected

    async def test_terminal_stop(self, two_agent_config: WorkflowConfig) -> None:
        engine = self._engine(two_agent_config, {"plan": "partial"})
        stop = InterruptResult(action=InterruptAction.STOP)
        with (
            patch.object(engine._interrupt_handler, "handle_interrupt", return_value=stop),
            pytest.raises(InterruptError),
        ):
            await engine.run({"goal": "test"})
        assert self._rows(engine) == [("planner", 1000, 100)]

    def _dashboard_engine(
        self, config: WorkflowConfig, first: dict[str, Any], *, connected: bool
    ) -> WorkflowEngine:
        """Build an engine whose dashboard, when connected, answers a pause with Resume."""
        from types import SimpleNamespace

        dashboard = SimpleNamespace(
            has_connections=lambda: connected,
            resume_event=asyncio.Event(),
            kill_event=asyncio.Event(),
            disconnect_event=asyncio.Event(),
        )
        engine = self._engine(config, first, dashboard=dashboard)
        emitter = WorkflowEventEmitter()
        emitter.subscribe(
            lambda event: (
                asyncio.get_running_loop().call_soon(dashboard.resume_event.set)
                if event.type == "agent_paused"
                else None
            )
        )
        engine._event_emitter = emitter
        return engine

    @pytest.mark.parametrize("connected", [True, False])
    async def test_dashboard_resume(
        self, two_agent_config: WorkflowConfig, connected: bool
    ) -> None:
        engine = self._dashboard_engine(two_agent_config, {"plan": "partial"}, connected=connected)
        await engine.run({"goal": "test"})
        assert self._rows(engine) == [
            ("planner", 1000, 100),
            ("planner", 7, 1),
            ("executor", 7, 1),
        ]

    @pytest.mark.parametrize("mode", ["enforce", "audit"])
    @pytest.mark.parametrize("path", ["guidance", "no-partial-text", "resume", "disconnected"])
    async def test_budget_is_checked_before_the_replacement_starts(
        self, two_agent_config: WorkflowConfig, path: str, mode: str
    ) -> None:
        """The interrupted attempt costs $0.70 of a $0.50 budget."""
        two_agent_config.workflow.limits.budget_usd = 0.50
        two_agent_config.workflow.limits.budget_mode = mode  # type: ignore[assignment]
        two_agent_config.workflow.cost = CostConfig(
            pricing={"gpt-4": PricingOverride(input_per_mtok=200.0, output_per_mtok=5000.0)}
        )
        first = {} if path == "no-partial-text" else {"plan": "partial"}
        if path in ("resume", "disconnected"):
            engine = self._dashboard_engine(two_agent_config, first, connected=path == "resume")
        else:
            engine = self._engine(two_agent_config, first)
            engine._event_emitter = WorkflowEventEmitter()
        events: list[WorkflowEvent] = []
        assert engine._event_emitter is not None
        engine._event_emitter.subscribe(events.append)
        decision = InterruptResult(action=InterruptAction.CONTINUE, guidance="Be specific")

        with patch.object(engine._interrupt_handler, "handle_interrupt", return_value=decision):
            if mode == "enforce":
                with pytest.raises(BudgetExceededError) as stop:
                    await engine.run({"goal": "test"})
                assert stop.value.spent_usd == pytest.approx(0.70)
                assert stop.value.current_agent == "planner"
                assert self._rows(engine) == [("planner", 1000, 100)]
            else:
                await engine.run({"goal": "test"})
                assert self._rows(engine) == [
                    ("planner", 1000, 100),
                    ("planner", 7, 1),
                    ("executor", 7, 1),
                ]

        exceeded = [e.data["spent_usd"] for e in events if e.type == "budget_exceeded"]
        assert exceeded == [pytest.approx(0.70)]
        if path == "guidance":
            # A resumed run still has the guidance the user typed before the stop.
            assert engine.context.user_guidance == ["Be specific"]

    @pytest.mark.parametrize(
        ("input_tokens", "planner_seconds"),
        # Without usage the first attempt has no row, so the next row keeps its second.
        [(1000, [1.0, 2.0]), (None, [3.0])],
    )
    @pytest.mark.parametrize("path", ["guidance", "dashboard-follow-up"])
    async def test_no_second_is_lost_or_counted_twice(
        self,
        two_agent_config: WorkflowConfig,
        monkeypatch: pytest.MonkeyPatch,
        path: str,
        input_tokens: int | None,
        planner_seconds: list[float],
    ) -> None:
        dashboard = path == "dashboard-follow-up"
        engine = self._engine(
            two_agent_config,
            {"plan": "partial"},
            input_tokens=input_tokens,
            dashboard=object() if dashboard else None,
        )
        now = 100.0
        seconds = iter([1.0, 2.0, 4.0])
        provider = engine.provider
        assert provider is not None
        execute = provider.execute

        async def timed(**kwargs: Any) -> Any:
            nonlocal now
            now += next(seconds)
            return await execute(**kwargs)

        monkeypatch.setattr(provider, "execute", timed)
        monkeypatch.setattr("conductor.engine.workflow._time.time", lambda: now)
        if dashboard:

            async def pause(*args: Any, **kwargs: Any) -> WebPauseOutcome:
                return WebPauseOutcome(handled=True, guidance=["Be specific"])

            async def follow_up(agent: AgentDef, *args: Any) -> Any:
                return await timed(agent=agent)

            monkeypatch.setattr(engine, "_handle_web_pause", pause)
            monkeypatch.setattr(engine, "_send_guidance_followup", follow_up)
        emitter, completed = WorkflowEventEmitter(), []
        emitter.subscribe(
            lambda e: completed.append(e.data["elapsed"]) if e.type == "agent_completed" else None
        )
        engine._event_emitter = emitter
        decision = InterruptResult(action=InterruptAction.CONTINUE, guidance="Be specific")
        with patch.object(engine._interrupt_handler, "handle_interrupt", return_value=decision):
            await engine.run({"goal": "test"})

        usage = engine.usage_tracker.get_summary()
        assert [(r.agent_name, r.elapsed_seconds) for r in usage.agents] == [
            *(("planner", seconds) for seconds in planner_seconds),
            ("executor", 4.0),
        ]
        assert usage.total_elapsed_seconds == 7.0
        assert completed == [3.0, 4.0]  # the event still covers the whole step

    async def test_kept_partial_answer_keeps_its_time(
        self, two_agent_config: WorkflowConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine = self._engine(two_agent_config, {"plan": "partial"})
        assert engine.provider is not None
        execute = engine.provider.execute
        calls: list[str] = []

        async def timed(*, agent: AgentDef, **kwargs: Any) -> Any:
            calls.append(agent.name)
            return await execute(agent=agent, **kwargs)

        monkeypatch.setattr(engine.provider, "execute", timed)
        monkeypatch.setattr("conductor.engine.workflow._time.time", lambda: 100.0 + len(calls))
        keep = InterruptResult(action=InterruptAction.CANCEL)
        with patch.object(engine._interrupt_handler, "handle_interrupt", return_value=keep):
            await engine.run({"goal": "test"})
        rows = engine.usage_tracker.get_summary().agents
        assert [(r.agent_name, r.elapsed_seconds) for r in rows] == [
            ("planner", 1.0),
            ("executor", 1.0),
        ]

    async def test_guidance_times_a_remote_validation_cycle_from_its_own_start(
        self, two_agent_config: WorkflowConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine = self._engine(two_agent_config, {"plan": "partial"})
        assert engine.executor is not None
        planner = two_agent_config.agents[0]
        partial = await engine.executor.execute(planner, {"workflow": {"input": {"goal": "g"}}})
        rerun = AsyncMock(return_value=(partial, True))
        monkeypatch.setattr(engine, "_validation_cycle_backend", lambda *args: object())
        monkeypatch.setattr(engine, "_execute_primary_agent", rerun)
        monkeypatch.setattr("conductor.engine.workflow._time.time", lambda: 103.0)
        decision = InterruptResult(action=InterruptAction.CONTINUE, guidance="Be specific")
        with patch.object(engine._interrupt_handler, "handle_interrupt", return_value=decision):
            await engine._handle_partial_output(planner, partial, {}, None, engine.executor, 100.0)
        assert rerun.await_args is not None
        assert rerun.await_args.kwargs["started_at"] == 103.0

    async def test_attempt_without_usage_adds_no_row(
        self, two_agent_config: WorkflowConfig
    ) -> None:
        engine = self._engine(two_agent_config, {}, input_tokens=None)
        decision = InterruptResult(action=InterruptAction.CONTINUE, guidance="Be specific")
        with patch.object(engine._interrupt_handler, "handle_interrupt", return_value=decision):
            await engine.run({"goal": "test"})
        assert self._rows(engine) == [("planner", 7, 1), ("executor", 7, 1)]
