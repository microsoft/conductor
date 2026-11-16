"""Tests for per-agent timeout_seconds feature (issue #82).

Tests cover:
- Schema validation: timeout_seconds accepted/rejected per agent type
- Engine: _execute_with_agent_timeout helper behavior
- Integration: agent timeout in main loop, parallel groups, for-each groups
- Event emission: agent_timeout event
- Interaction with workflow-level timeout
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

import pytest

from conductor.config.schema import (
    AgentDef,
    ContextConfig,
    ForEachDef,
    HumanGateStepDef,
    LimitsConfig,
    OutputField,
    ParallelGroup,
    RestartConfig,
    RouteDef,
    RuntimeConfig,
    ScriptStepDef,
    TimeoutRouteDef,
    ValidatorConfig,
    WorkflowConfig,
    WorkflowDef,
    WorkflowStepDef,
    WorkspaceConfig,
)
from conductor.engine.checkpoint import CheckpointManager
from conductor.engine.context import WorkflowContext
from conductor.engine.limits import LimitEnforcer
from conductor.engine.workflow import WorkflowEngine
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.exceptions import (
    AgentTimeoutError,
    ConfigurationError,
    ExecutionError,
)
from conductor.exceptions import TimeoutError as ConductorTimeoutError
from conductor.execution.types import ManagedWorkspaceContext
from conductor.providers.base import AgentOutput, AgentProvider
from conductor.providers.capabilities import ProviderCapabilities
from conductor.providers.copilot import CopilotProvider
from conductor.providers.openai import OpenAIProvider

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class EventCollector:
    """Collects events emitted by a WorkflowEventEmitter."""

    def __init__(self) -> None:
        self.events: list[WorkflowEvent] = []

    def __call__(self, event: WorkflowEvent) -> None:
        self.events.append(event)

    def types(self) -> list[str]:
        return [e.type for e in self.events]

    def of_type(self, event_type: str) -> list[WorkflowEvent]:
        return [e for e in self.events if e.type == event_type]


def _make_emitter_and_collector() -> tuple[WorkflowEventEmitter, EventCollector]:
    emitter = WorkflowEventEmitter()
    collector = EventCollector()
    emitter.subscribe(collector)
    return emitter, collector


# ---------------------------------------------------------------------------
# Schema validation tests
# ---------------------------------------------------------------------------


class TestAgentTimeoutSchema:
    """Validate timeout_seconds field acceptance/rejection per agent type."""

    def test_regular_agent_accepts_timeout_seconds(self) -> None:
        """Provider-backed agents accept timeout_seconds."""
        agent = AgentDef(
            name="fast",
            model="gpt-4",
            prompt="Do something",
            timeout_seconds=30.0,
            routes=[RouteDef(to="$end")],
        )
        assert agent.timeout_seconds == 30.0

    def test_regular_agent_without_timeout_seconds(self) -> None:
        """timeout_seconds defaults to None."""
        agent = AgentDef(
            name="fast",
            model="gpt-4",
            prompt="Do something",
            routes=[RouteDef(to="$end")],
        )
        assert agent.timeout_seconds is None

    def test_timeout_seconds_must_be_positive(self) -> None:
        """timeout_seconds must be >= 1.0."""
        with pytest.raises(Exception, match="greater than or equal to 1"):
            AgentDef(
                name="bad",
                model="gpt-4",
                prompt="Do something",
                timeout_seconds=0.5,
                routes=[RouteDef(to="$end")],
            )

    def test_script_agent_rejects_timeout_seconds(self) -> None:
        """Script agents must use 'timeout', not 'timeout_seconds'."""
        with pytest.raises(ValueError) as exc_info:
            ScriptStepDef.model_validate(
                {
                    "name": "script1",
                    "command": "echo hello",
                    "timeout_seconds": 30.0,
                    "routes": [{"to": "$end"}],
                }
            )
        assert any(
            e["loc"] == ("timeout_seconds",) and e["type"] == "extra_forbidden"
            for e in exc_info.value.errors()
        )

    def test_human_gate_rejects_timeout_seconds(self) -> None:
        """Human gate agents cannot have timeout_seconds."""
        with pytest.raises(ValueError) as exc_info:
            HumanGateStepDef.model_validate(
                {
                    "name": "gate1",
                    "prompt": "Choose",
                    "options": [{"label": "Yes", "value": "yes", "route": "$end"}],
                    "timeout_seconds": 30.0,
                    "routes": [{"to": "$end"}],
                }
            )
        assert any(
            e["loc"] == ("timeout_seconds",) and e["type"] == "extra_forbidden"
            for e in exc_info.value.errors()
        )

    def test_workflow_agent_rejects_timeout_seconds(self) -> None:
        """Workflow agents cannot have timeout_seconds."""
        with pytest.raises(ValueError) as exc_info:
            WorkflowStepDef.model_validate(
                {
                    "name": "sub1",
                    "workflow": "./sub.yaml",
                    "timeout_seconds": 30.0,
                    "routes": [{"to": "$end"}],
                }
            )
        assert any(
            e["loc"] == ("timeout_seconds",) and e["type"] == "extra_forbidden"
            for e in exc_info.value.errors()
        )


# ---------------------------------------------------------------------------
# Engine helper tests
# ---------------------------------------------------------------------------


class TestExecuteWithAgentTimeout:
    """Unit tests for WorkflowEngine._execute_with_agent_timeout."""

    def _make_engine(
        self,
        timeout_seconds: float | None = None,
        workflow_timeout: int | None = None,
        emitter: WorkflowEventEmitter | None = None,
    ) -> tuple[WorkflowEngine, AgentDef]:
        """Create a minimal engine and agent for timeout testing."""
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="timeout-test",
                entry_point="agent1",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10, timeout_seconds=workflow_timeout),
            ),
            agents=[
                AgentDef(
                    name="agent1",
                    model="gpt-4",
                    prompt="Test",
                    timeout_seconds=timeout_seconds,
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ agent1.output.result }}"},
        )
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"result": "ok"})
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        engine.limits.start()
        return engine, config.agents[0]

    @pytest.mark.asyncio
    async def test_no_timeout_passes_through(self) -> None:
        """When timeout_seconds is None, coroutine runs without wrapping."""
        engine, agent = self._make_engine(timeout_seconds=None)

        async def fast_coro():
            return "result"

        result = await engine._execute_with_agent_timeout(agent, fast_coro())
        assert result == "result"

    @pytest.mark.asyncio
    async def test_fast_agent_completes_within_timeout(self) -> None:
        """Agent that completes within timeout succeeds."""
        engine, agent = self._make_engine(timeout_seconds=5.0)

        async def fast_coro():
            await asyncio.sleep(0.01)
            return "done"

        result = await engine._execute_with_agent_timeout(agent, fast_coro())
        assert result == "done"

    @pytest.mark.asyncio
    async def test_slow_agent_raises_agent_timeout_error(self) -> None:
        """Agent that exceeds timeout_seconds raises AgentTimeoutError."""
        engine, agent = self._make_engine(timeout_seconds=1.0)

        async def slow_coro():
            await asyncio.sleep(10)
            return "never"

        with pytest.raises(AgentTimeoutError) as exc_info:
            await engine._execute_with_agent_timeout(agent, slow_coro())

        assert exc_info.value.agent_name == "agent1"
        assert exc_info.value.timeout_seconds == 1.0
        assert exc_info.value.elapsed_seconds > 0

    @pytest.mark.asyncio
    async def test_timeout_emits_agent_timeout_event(self) -> None:
        """agent_timeout event is emitted when agent times out."""
        emitter, collector = _make_emitter_and_collector()
        engine, agent = self._make_engine(timeout_seconds=1.0, emitter=emitter)

        async def slow_coro():
            await asyncio.sleep(10)

        with pytest.raises(AgentTimeoutError):
            await engine._execute_with_agent_timeout(agent, slow_coro())

        timeout_events = collector.of_type("agent_timeout")
        assert len(timeout_events) == 1
        assert timeout_events[0].data["agent_name"] == "agent1"
        assert timeout_events[0].data["timeout_seconds"] == 1.0
        assert timeout_events[0].data["elapsed"] > 0

    @pytest.mark.asyncio
    async def test_workflow_timeout_stricter_skips_agent_wrapper(self) -> None:
        """When workflow remaining timeout <= agent timeout, skip agent wrapper.

        This prevents mislabeling a workflow timeout as an agent timeout.
        """
        engine, agent = self._make_engine(timeout_seconds=60.0, workflow_timeout=1)
        # Workflow started with 1s timeout. Remaining is ~1s which is < 60s.
        # The helper should skip the agent timeout wrapper.

        async def fast_coro():
            return "ok"

        # Should complete without wrapping (no agent timeout applied)
        result = await engine._execute_with_agent_timeout(agent, fast_coro())
        assert result == "ok"

    @pytest.mark.asyncio
    async def test_agent_timeout_stricter_applies_agent_wrapper(self) -> None:
        """When agent timeout is stricter than workflow, agent wrapper is used."""
        engine, agent = self._make_engine(timeout_seconds=1.0, workflow_timeout=3600)

        async def slow_coro():
            await asyncio.sleep(10)

        with pytest.raises(AgentTimeoutError):
            await engine._execute_with_agent_timeout(agent, slow_coro())


# ---------------------------------------------------------------------------
# Integration tests: full workflow execution with timeout
# ---------------------------------------------------------------------------


class TestAgentTimeoutIntegration:
    """End-to-end tests for agent timeout in workflow execution."""

    @pytest.mark.asyncio
    async def test_agent_timeout_in_main_loop(self) -> None:
        """Agent with timeout_seconds that exceeds its limit raises AgentTimeoutError."""
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="timeout-workflow",
                entry_point="slow_agent",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="slow_agent",
                    model="gpt-4",
                    prompt="Think deeply",
                    timeout_seconds=1.0,
                    output={"result": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ slow_agent.output.result }}"},
        )

        # Make the provider's execute slow by patching it
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"result": "ok"})
        engine = WorkflowEngine(config, provider)

        # Patch the executor's execute to add async delay
        original_execute = engine.executor.execute

        async def slow_execute(*args, **kwargs):
            await asyncio.sleep(10)
            return await original_execute(*args, **kwargs)

        with (
            patch.object(engine.executor, "execute", side_effect=slow_execute),
            pytest.raises(AgentTimeoutError) as exc_info,
        ):
            await engine.run({"question": "test"})

        assert exc_info.value.agent_name == "slow_agent"

    @pytest.mark.asyncio
    async def test_agent_timeout_emits_event_in_workflow(self) -> None:
        """agent_timeout event is emitted during workflow execution."""
        emitter, collector = _make_emitter_and_collector()

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="timeout-workflow",
                entry_point="slow_agent",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="slow_agent",
                    model="gpt-4",
                    prompt="Think deeply",
                    timeout_seconds=1.0,
                    output={"result": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ slow_agent.output.result }}"},
        )

        provider = CopilotProvider(mock_handler=lambda a, p, c: {"result": "ok"})
        engine = WorkflowEngine(config, provider, event_emitter=emitter)

        original_execute = engine.executor.execute

        async def slow_execute(*args, **kwargs):
            await asyncio.sleep(10)
            return await original_execute(*args, **kwargs)

        with (
            patch.object(engine.executor, "execute", side_effect=slow_execute),
            pytest.raises(AgentTimeoutError),
        ):
            await engine.run({"question": "test"})

        assert "agent_timeout" in collector.types()
        timeout_event = collector.of_type("agent_timeout")[0]
        assert timeout_event.data["agent_name"] == "slow_agent"
        assert timeout_event.data["timeout_seconds"] == 1.0

    @pytest.mark.asyncio
    async def test_agent_without_timeout_completes_normally(self) -> None:
        """Agent without timeout_seconds executes without wrapping."""
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="normal-workflow",
                entry_point="agent1",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="agent1",
                    model="gpt-4",
                    prompt="Answer: {{ workflow.input.question }}",
                    output={"answer": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"answer": "{{ agent1.output.answer }}"},
        )

        provider = CopilotProvider(mock_handler=lambda a, p, c: {"answer": "42"})
        engine = WorkflowEngine(config, provider)
        result = await engine.run({"question": "test"})
        assert result["answer"] == 42


# ---------------------------------------------------------------------------
# Parallel group timeout tests
# ---------------------------------------------------------------------------


class TestAgentTimeoutParallel:
    """Agent timeout behavior in parallel groups."""

    @pytest.mark.asyncio
    async def test_timeout_in_parallel_group_fail_fast(self) -> None:
        """Timed-out agent in fail_fast parallel group fails the group."""
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parallel-timeout",
                entry_point="group1",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="fast_agent",
                    model="gpt-4",
                    prompt="Quick task",
                    output={"result": OutputField(type="string")},
                ),
                AgentDef(
                    name="slow_agent",
                    model="gpt-4",
                    prompt="Slow task",
                    timeout_seconds=1.0,
                    output={"result": OutputField(type="string")},
                ),
            ],
            parallel=[
                ParallelGroup(
                    name="group1",
                    agents=["fast_agent", "slow_agent"],
                    failure_mode="fail_fast",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "done"},
        )

        def mock_handler(agent, prompt, context):
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider)

        # Patch only slow_agent's execution to be slow
        original_get_executor = engine._get_executor_for_agent

        async def patched_get_executor(agent, realm=None):
            assert realm is None  # Requirement: local timeout tests keep using the local provider.
            executor = await original_get_executor(agent, realm)
            if agent.name == "slow_agent":
                original_exec = executor.execute

                async def slow_exec(*args, **kwargs):
                    await asyncio.sleep(10)
                    return await original_exec(*args, **kwargs)

                executor.execute = slow_exec
            return executor

        with (
            patch.object(engine, "_get_executor_for_agent", side_effect=patched_get_executor),
            pytest.raises(Exception) as exc_info,
        ):
            await engine.run({})

        # The error should be related to the timeout (either AgentTimeoutError
        # or wrapped in an ExecutionError by the parallel group handler)
        error_str = str(exc_info.value)
        assert "timeout" in error_str.lower() or "slow_agent" in error_str

    @pytest.mark.asyncio
    async def test_timeout_in_parallel_group_continue_on_error(self) -> None:
        """Timed-out agent in continue_on_error parallel group allows others to succeed."""
        emitter, collector = _make_emitter_and_collector()

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parallel-timeout-continue",
                entry_point="group1",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="fast_agent",
                    model="gpt-4",
                    prompt="Quick task",
                    output={"result": OutputField(type="string")},
                ),
                AgentDef(
                    name="slow_agent",
                    model="gpt-4",
                    prompt="Slow task",
                    timeout_seconds=1.0,
                    output={"result": OutputField(type="string")},
                ),
            ],
            parallel=[
                ParallelGroup(
                    name="group1",
                    agents=["fast_agent", "slow_agent"],
                    failure_mode="continue_on_error",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "done"},
        )

        def mock_handler(agent, prompt, context):
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider, event_emitter=emitter)

        original_get_executor = engine._get_executor_for_agent

        async def patched_get_executor(agent, realm=None):
            assert realm is None  # Requirement: local timeout tests keep using the local provider.
            executor = await original_get_executor(agent, realm)
            if agent.name == "slow_agent":
                original_exec = executor.execute

                async def slow_exec(*args, **kwargs):
                    await asyncio.sleep(10)
                    return await original_exec(*args, **kwargs)

                executor.execute = slow_exec
            return executor

        with patch.object(engine, "_get_executor_for_agent", side_effect=patched_get_executor):
            result = await engine.run({})

        # Workflow should complete (continue_on_error)
        assert result is not None
        # agent_timeout should have been emitted
        assert "agent_timeout" in collector.types()


# ---------------------------------------------------------------------------
# Exception tests
# ---------------------------------------------------------------------------


class TestAgentTimeoutError:
    """Tests for AgentTimeoutError exception."""

    def test_agent_timeout_error_attributes(self) -> None:
        """AgentTimeoutError has correct attributes."""
        err = AgentTimeoutError(
            agent_name="slow_agent",
            elapsed_seconds=15.3,
            timeout_seconds=10.0,
        )
        assert err.agent_name == "slow_agent"
        assert err.elapsed_seconds == 15.3
        assert err.timeout_seconds == 10.0
        assert err.current_agent == "slow_agent"
        assert "slow_agent" in str(err)
        assert "10" in str(err)

    def test_agent_timeout_error_is_timeout_error(self) -> None:
        """AgentTimeoutError inherits from conductor.exceptions.TimeoutError."""
        err = AgentTimeoutError(
            agent_name="test",
            elapsed_seconds=5.0,
            timeout_seconds=3.0,
        )
        assert isinstance(err, ConductorTimeoutError)

    def test_agent_timeout_error_suggestion(self) -> None:
        """AgentTimeoutError has a helpful suggestion."""
        err = AgentTimeoutError(
            agent_name="researcher",
            elapsed_seconds=120.5,
            timeout_seconds=120.0,
        )
        assert "timeout_seconds" in err.suggestion
        assert "researcher" in err.suggestion


def _timeout_routing_config() -> WorkflowConfig:
    return WorkflowConfig(
        workflow=WorkflowDef(
            name="timeout-routing",
            entry_point="slow",
            runtime=RuntimeConfig(provider="copilot"),
            context=ContextConfig(mode="explicit"),
            limits=LimitsConfig(max_iterations=10),
        ),
        agents=[
            AgentDef(
                name="slow",
                prompt="Collect evidence",
                timeout_seconds=1,
                on_timeout=TimeoutRouteDef(to="next"),
                output={"result": OutputField(type="string")},
                routes=[RouteDef(to="next")],
            ),
            AgentDef(
                name="next",
                input=["slow.output?"],
                prompt="Review failures: {{ context.step_failures | default([]) | json }}",
                output={"result": OutputField(type="string")},
                routes=[RouteDef(to="$end")],
            ),
        ],
        output={"result": "{{ next.output.result }}"},
    )


class TestTimeoutRoutingSchema:
    def test_requires_explicit_agent_timeout(self) -> None:
        with pytest.raises(ValueError, match="requires timeout_seconds"):
            AgentDef(name="invalid", on_timeout=TimeoutRouteDef(to="next"))

    @pytest.mark.parametrize(
        "route",
        [{"to": ""}, {"to": " "}, {"to": "next", "when": "true"}, {"to": "next", "output": {}}],
    )
    def test_rejects_empty_or_conditional_timeout_routes(self, route: dict[str, Any]) -> None:
        with pytest.raises(ValueError):
            TimeoutRouteDef.model_validate(route)

    @pytest.mark.parametrize("target", ["missing", "$end"])
    def test_rejects_unknown_or_implicit_terminal_target(self, target: str) -> None:
        config = _timeout_routing_config()
        invalid = config.agents[0].model_copy(update={"on_timeout": TimeoutRouteDef(to=target)})
        with pytest.raises(ValueError, match="on_timeout must name an existing step"):
            WorkflowConfig.model_validate(
                config.model_copy(update={"agents": [invalid, config.agents[1]]})
            )

    @pytest.mark.parametrize("placement", ["parallel", "for_each"])
    def test_rejects_group_members(self, placement: str) -> None:
        config = _timeout_routing_config()
        if placement == "parallel":
            changes = {"parallel": [ParallelGroup(name="group", agents=["slow", "next"])]}
        else:
            changes = {
                "for_each": [
                    ForEachDef.model_validate(
                        {
                            "name": "group",
                            "type": "for_each",
                            "source": "workflow.input.items",
                            "as": "item",
                            "agent": config.agents[0],
                        }
                    )
                ]
            }
        with pytest.raises(ValueError, match="on_timeout"):
            WorkflowConfig.model_validate(config.model_copy(update=changes))

    def test_engine_rechecks_programmatic_config(self) -> None:
        config = _timeout_routing_config()
        invalid = config.agents[0].model_copy(update={"on_timeout": TimeoutRouteDef(to="missing")})
        config = config.model_copy(update={"agents": [invalid, config.agents[1]]})
        with pytest.raises(ConfigurationError, match="on_timeout"):
            WorkflowEngine(config, CopilotProvider(mock_handler=lambda a, p, c: {}))

    def test_rejects_subworkflow_routing(self) -> None:
        with pytest.raises(ConfigurationError, match="root workflows"):
            WorkflowEngine(
                _timeout_routing_config(),
                CopilotProvider(mock_handler=lambda a, p, c: {}),
                _subworkflow_depth=1,
            )

    def test_static_validation_rejects_subworkflow_routing(self) -> None:
        from conductor.config.validator import validate_workflow_config

        with pytest.raises(ConfigurationError, match="root workflows"):
            validate_workflow_config(_timeout_routing_config(), _subworkflow_depth=1)

    def test_timeout_edge_is_visible_to_static_analysis(self) -> None:
        from conductor.config.validator import _build_routing_graph

        config = _timeout_routing_config()
        config.agents[0].routes = [RouteDef(to="$end")]
        assert ("next", True) in _build_routing_graph(config)["slow"]


class TestTimeoutRouting:
    def _engine(
        self,
        tmp_path: Path,
        config: WorkflowConfig | None = None,
        *,
        provider: AgentProvider | None = None,
    ) -> WorkflowEngine:
        config = config or _timeout_routing_config()
        path = tmp_path / "workflow.yaml"
        path.write_text(json.dumps(config.model_dump(mode="json")), encoding="utf-8")
        return WorkflowEngine(
            config,
            provider or CopilotProvider(mock_handler=lambda a, p, c: {"result": "reviewed"}),
            workflow_path=path,
            skip_gates=True,
        )

    @pytest.mark.asyncio
    async def test_timeout_drains_cleanup_and_checkpoints_before_next_step(
        self, tmp_path: Path
    ) -> None:
        engine = self._engine(tmp_path)
        emitter, collector = _make_emitter_and_collector()
        engine._event_emitter = emitter
        original_execute = engine.executor.execute
        cleaned = False

        async def execute(agent, context, **kwargs):
            nonlocal cleaned
            if agent.name == "slow":
                try:
                    await asyncio.sleep(10)
                finally:
                    await asyncio.sleep(0)
                    cleaned = True
            assert cleaned
            assert "slow" not in context
            assert context["context"]["step_failures"][0]["status"] == "timed_out"
            assert engine._last_checkpoint_path is not None
            return await original_execute(agent, context, **kwargs)

        with patch.object(engine.executor, "execute", side_effect=execute):
            assert await engine.run({}) == {"result": "reviewed"}

        assert engine.context.execution_history == ["slow", "next"]
        assert engine.limits.current_iteration == 2
        assert engine._last_checkpoint_path is not None
        checkpoint = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
        assert checkpoint.current_agent == "next"
        assert checkpoint.failure["agent"] == "slow"
        assert checkpoint.failure["error_type"] == "AgentTimeoutError"
        assert checkpoint.context["step_failures"][0]["next_agent"] == "next"
        assert "slow" not in checkpoint.context["agent_outputs"]
        assert [e.data["agent_name"] for e in collector.of_type("agent_completed")] == ["next"]
        assert collector.of_type("route_taken")[0].data["reason"] == "timeout"

        resumed = self._engine(tmp_path)
        resumed.context = WorkflowContext.from_dict(checkpoint.context)
        resumed.limits = LimitEnforcer.from_dict(
            checkpoint.limits, timeout_seconds=None, budget_usd=None, budget_mode="audit"
        )
        assert await resumed.resume(checkpoint.current_agent) == {"result": "reviewed"}
        assert resumed.context.execution_history == ["slow", "next"]
        assert resumed.context.step_failures == engine.context.step_failures

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "outcome",
        ["cancelled", "late_result", "runtime_error", "timeout_error", "validator_timeout"],
    )
    async def test_managed_timeout_joins_cleanup_before_checkpoint_and_realm_dispatch(
        self, tmp_path: Path, outcome: str
    ) -> None:
        config = _timeout_routing_config()
        config.workflow.runtime.provider = "openai"
        config.workflow.workspace = WorkspaceConfig(persistence="durable")
        config.agents[1].restart = RestartConfig(mode="fail")
        if outcome == "validator_timeout":
            config.agents[0].validator = ValidatorConfig(criteria="Require complete evidence")
        cleaned = asyncio.Event()
        primary_calls = 0
        calls: list[str] = []

        class ManagedProvider(AgentProvider, abstract=True):
            CAPABILITIES: ClassVar[ProviderCapabilities | None] = OpenAIProvider.CAPABILITIES

            def __init__(self) -> None:
                self.resuming = False

            async def execute(self, agent, context, rendered_prompt, **kwargs) -> AgentOutput:
                nonlocal primary_calls
                assert isinstance(kwargs.get("managed_workspace"), ManagedWorkspaceContext)
                calls.append(agent.name)
                if agent.output and "passed" in agent.output:
                    return AgentOutput(
                        content={"passed": False, "issues": ["incomplete"]}, raw_response=""
                    )
                if agent.name == "slow":
                    primary_calls += 1
                    if outcome == "validator_timeout" and primary_calls == 1:
                        return AgentOutput(content={"result": "available"}, raw_response="")
                    try:
                        await asyncio.sleep(10)
                    except asyncio.CancelledError:
                        await asyncio.sleep(0)
                        cleaned.set()
                        if outcome == "runtime_error":
                            raise RuntimeError("managed cleanup failed") from None
                        if outcome == "timeout_error":
                            raise TimeoutError("managed cleanup failed") from None
                        if outcome == "late_result":
                            return AgentOutput(content={"result": "late"}, raw_response="")
                        raise
                assert cleaned.is_set()
                if self.resuming:
                    assert context["context"]["step_failures"][0]["status"] == "timed_out"
                    return AgentOutput(content={"result": "reviewed"}, raw_response="")
                assert engine._last_checkpoint_path is not None
                checkpoint = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
                assert checkpoint.current_agent == "next"
                assert checkpoint.failure["agent"] == "slow"
                assert checkpoint.workspace is not None
                assert checkpoint.workspace["executed_backends"] == ["local"]
                assert checkpoint.resume_contract is not None
                assert checkpoint.interrupted_step is None
                assert engine._in_flight_attempts.get("slow") is None
                assert not engine._execution_session.sealed
                return AgentOutput(content={"result": "reviewed"}, raw_response="")

            async def validate_connection(self) -> bool:
                return True

            async def close(self) -> None:
                return None

        engine = self._engine(tmp_path, config, provider=ManagedProvider())
        if outcome in ("runtime_error", "timeout_error"):
            with pytest.raises(
                (RuntimeError, TimeoutError, ConductorTimeoutError), match="cleanup"
            ):
                await engine.run({})
            assert calls == ["slow"]
            assert engine.context.step_failures == []
        else:
            assert await engine.run({}) == {"result": "reviewed"}
            assert cleaned.is_set()
            assert engine.context.execution_history == ["slow", "next"]
            assert engine.limits.current_iteration == 2
            assert set(engine.context.agent_outputs) == {"next"}
            if outcome == "validator_timeout":
                assert engine.context.step_failures[0]["available_output"] == {
                    "result": "available"
                }
            assert not engine._execution_session._resource_tasks
            if outcome == "cancelled":
                assert engine._last_checkpoint_path is not None
                checkpoint = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
                provider = ManagedProvider()
                provider.resuming = True
                resumed = self._engine(tmp_path, config, provider=provider)
                resumed._run_id = checkpoint.run_id
                resumed.set_context(WorkflowContext.from_dict(checkpoint.context))
                resumed.set_limits(
                    LimitEnforcer.from_dict(
                        checkpoint.limits,
                        timeout_seconds=None,
                        budget_usd=None,
                        budget_mode="audit",
                    )
                )
                assert await resumed.resume("next", checkpoint=checkpoint) == {"result": "reviewed"}
                assert resumed.context.step_failures == engine.context.step_failures
                assert resumed.context.execution_history == ["slow", "next"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rerun_error", [None, RuntimeError, TimeoutError])
    async def test_validator_rerun_cannot_hide_opted_in_timeout_or_failure(
        self, tmp_path: Path, rerun_error: type[Exception] | None
    ) -> None:
        config = _timeout_routing_config()
        config.agents[0].validator = ValidatorConfig(criteria="Require complete evidence")

        def handler(agent, prompt, context):
            if agent.output and "passed" in agent.output:
                return {"passed": False, "issues": ["incomplete evidence"]}
            return {"result": "reviewed"}

        engine = self._engine(tmp_path, config, provider=CopilotProvider(mock_handler=handler))
        original_execute = engine.executor.execute
        primary_calls = 0

        async def execute(agent, context, **kwargs):
            nonlocal primary_calls
            if agent.name == "slow":
                primary_calls += 1
                if primary_calls == 2:
                    if rerun_error is not None:
                        raise rerun_error("re-run failed")
                    await asyncio.sleep(10)
            return await original_execute(agent, context, **kwargs)

        with patch.object(engine.executor, "execute", side_effect=execute):
            if rerun_error is not None:
                with pytest.raises((rerun_error, ConductorTimeoutError)):
                    await engine.run({})
                assert engine.context.execution_history == []
            else:
                assert await engine.run({}) == {"result": "reviewed"}
                assert "slow" not in engine.context.agent_outputs
                assert engine.context.step_failures[0]["available_output"] == {"result": "reviewed"}
                assert engine.context.execution_history == ["slow", "next"]
        assert primary_calls == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cleanup_error", [RuntimeError, TimeoutError])
    async def test_cleanup_failure_does_not_route(
        self, tmp_path: Path, cleanup_error: type[Exception]
    ) -> None:
        engine = self._engine(tmp_path)

        async def execute(*args, **kwargs):
            try:
                await asyncio.sleep(10)
            finally:
                raise cleanup_error("cleanup failed")

        with (
            patch.object(engine.executor, "execute", side_effect=execute) as mock_execute,
            pytest.raises((cleanup_error, ConductorTimeoutError), match="cleanup failed"),
        ):
            await engine.run({})
        assert mock_execute.call_count == 1
        assert engine.context.step_failures == []

    @pytest.mark.asyncio
    async def test_provider_timeout_is_not_agent_deadline(self, tmp_path: Path) -> None:
        engine = self._engine(tmp_path)
        with (
            patch.object(
                engine.executor, "execute", side_effect=TimeoutError("provider timeout")
            ) as execute,
            pytest.raises((TimeoutError, ConductorTimeoutError)),
        ):
            await engine.run({})
        assert execute.call_count == 1
        assert engine.context.step_failures == []

    @pytest.mark.asyncio
    async def test_checkpoint_failure_stops_before_downstream(self, tmp_path: Path) -> None:
        engine = self._engine(tmp_path)

        async def execute(*args, **kwargs):
            await asyncio.sleep(10)

        with (
            patch.object(engine.executor, "execute", side_effect=execute) as mock_execute,
            patch.object(CheckpointManager, "save_checkpoint", return_value=None),
            pytest.raises(ExecutionError, match="required checkpoint could not be saved"),
        ):
            await engine.run({})
        assert mock_execute.call_count == 1
        assert engine.context.step_failures[0]["status"] == "timed_out"

    @pytest.mark.asyncio
    async def test_consecutive_timeouts_preserve_history_and_late_results_are_not_outputs(
        self, tmp_path: Path
    ) -> None:
        config = _timeout_routing_config()
        config.agents[1] = config.agents[1].model_copy(
            update={"timeout_seconds": 1, "on_timeout": TimeoutRouteDef(to="finish")}
        )
        config.agents.append(
            AgentDef(name="finish", prompt="Report unresolved work", routes=[RouteDef(to="$end")])
        )
        config.output = {"result": "{{ finish.output.result }}"}
        engine = self._engine(tmp_path, config)
        original_execute = engine.executor.execute

        async def execute(agent, context, **kwargs):
            if agent.name != "finish":
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    # Even a provider that returns on cancellation cannot publish a late pass.
                    return await original_execute(agent, context, **kwargs)
            return await original_execute(agent, context, **kwargs)

        with patch.object(engine.executor, "execute", side_effect=execute):
            assert await engine.run({}) == {"result": "reviewed"}
        assert [f["agent_name"] for f in engine.context.step_failures] == ["slow", "next"]
        assert set(engine.context.agent_outputs) == {"finish"}
        assert engine.limits.current_iteration == 3
        assert engine._last_checkpoint_path is not None
        checkpoint = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
        assert checkpoint.current_agent == "finish"
        assert len(checkpoint.context["step_failures"]) == 2

    @pytest.mark.asyncio
    async def test_workflow_deadline_never_routes(self, tmp_path: Path) -> None:
        config = _timeout_routing_config()
        config.workflow.limits.timeout_seconds = 1
        config.agents[0].timeout_seconds = 2
        engine = self._engine(tmp_path, config)

        async def execute(*args, **kwargs):
            await asyncio.sleep(10)

        with (
            patch.object(engine.executor, "execute", side_effect=execute) as mock_execute,
            pytest.raises(ConductorTimeoutError),
        ):
            await engine.run({})
        assert mock_execute.call_count == 1
        assert engine.context.step_failures == []

    @pytest.mark.asyncio
    async def test_caller_cancellation_never_routes(self, tmp_path: Path) -> None:
        engine = self._engine(tmp_path)
        started = asyncio.Event()
        cleaned = asyncio.Event()

        async def execute(*args, **kwargs):
            started.set()
            try:
                await asyncio.sleep(10)
            finally:
                cleaned.set()

        with patch.object(engine.executor, "execute", side_effect=execute) as mock_execute:
            task = asyncio.create_task(engine.run({}))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert cleaned.is_set()
        assert mock_execute.call_count == 1
        assert engine.context.step_failures == []

    @pytest.mark.parametrize("mode", ["accumulate", "last_only", "explicit"])
    def test_stale_output_is_retained_only_as_previous_evidence(self, mode: str) -> None:
        context = WorkflowContext()
        context.store("slow", {"result": "old result"})
        context.record_step_failure("slow", {"status": "timed_out"})
        built = context.build_for_agent("next", ["slow.output?"], mode)
        assert "slow" not in built
        assert built["context"]["step_failures"][0]["previous_output"] == {"result": "old result"}
        restored = WorkflowContext.from_dict(context.to_dict())
        assert restored.step_failures == context.step_failures
        assert restored.execution_history == ["slow", "slow"]
        assert WorkflowContext.from_dict({}).step_failures == []


# ---------------------------------------------------------------------------
# For-each group timeout tests
# ---------------------------------------------------------------------------


class TestAgentTimeoutForEach:
    """Agent timeout behavior in for-each groups."""

    @pytest.mark.asyncio
    async def test_timeout_in_for_each_continue_on_error(self) -> None:
        """Timed-out agent in continue_on_error for-each group allows others to succeed."""
        emitter, collector = _make_emitter_and_collector()

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="for-each-timeout",
                entry_point="finder",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=50),
            ),
            agents=[
                AgentDef(
                    name="finder",
                    model="gpt-4",
                    prompt="Find items",
                    output={"items": OutputField(type="array")},
                    routes=[RouteDef(to="processors")],
                ),
            ],
            for_each=[
                ForEachDef.model_validate(
                    {
                        "name": "processors",
                        "type": "for_each",
                        "source": "finder.output.items",
                        "as": "item",
                        "max_concurrent": 2,
                        "failure_mode": "continue_on_error",
                        "agent": {
                            "name": "processor",
                            "model": "gpt-4",
                            "prompt": "Process: {{ item }}",
                            "timeout_seconds": 1.0,
                            "output": {"result": {"type": "string"}},
                        },
                        "routes": [{"to": "$end"}],
                    }
                ),
            ],
            output={"result": "done"},
        )

        call_count = 0

        def mock_handler(agent, prompt, context):
            nonlocal call_count
            if agent.name == "finder":
                return {"items": ["item1", "item2", "item3"]}
            return {"result": "processed"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider, event_emitter=emitter)

        original_get_executor = engine._get_executor_for_agent

        async def patched_get_executor(agent, realm=None):
            assert realm is None  # Requirement: local timeout tests keep using the local provider.
            executor = await original_get_executor(agent, realm)
            # for_each qualifies the per-iteration name ("processor[0]") before
            # resolving the executor, so match the base agent name by prefix.
            if agent.name.startswith("processor"):
                original_exec = executor.execute

                async def slow_exec(*args, **kwargs):
                    nonlocal call_count
                    call_count += 1
                    # Make every other item slow
                    if call_count % 2 == 0:
                        await asyncio.sleep(10)
                    return await original_exec(*args, **kwargs)

                executor.execute = slow_exec
            return executor

        with patch.object(engine, "_get_executor_for_agent", side_effect=patched_get_executor):
            result = await engine.run({})

        # Workflow should complete (continue_on_error)
        assert result is not None
        # At least one agent_timeout should have been emitted
        assert "agent_timeout" in collector.types()

    @pytest.mark.asyncio
    async def test_timeout_in_for_each_fail_fast(self) -> None:
        """Timed-out agent in fail_fast for-each group fails the group."""
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="for-each-timeout-fail",
                entry_point="finder",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=50),
            ),
            agents=[
                AgentDef(
                    name="finder",
                    model="gpt-4",
                    prompt="Find items",
                    output={"items": OutputField(type="array")},
                    routes=[RouteDef(to="processors")],
                ),
            ],
            for_each=[
                ForEachDef.model_validate(
                    {
                        "name": "processors",
                        "type": "for_each",
                        "source": "finder.output.items",
                        "as": "item",
                        "max_concurrent": 1,
                        "failure_mode": "fail_fast",
                        "agent": {
                            "name": "processor",
                            "model": "gpt-4",
                            "prompt": "Process: {{ item }}",
                            "timeout_seconds": 1.0,
                            "output": {"result": {"type": "string"}},
                        },
                        "routes": [{"to": "$end"}],
                    }
                ),
            ],
            output={"result": "done"},
        )

        def mock_handler(agent, prompt, context):
            if agent.name == "finder":
                return {"items": ["item1"]}
            return {"result": "processed"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider)

        original_get_executor = engine._get_executor_for_agent

        async def patched_get_executor(agent, realm=None):
            assert realm is None  # Requirement: local timeout tests keep using the local provider.
            executor = await original_get_executor(agent, realm)
            # for_each qualifies the per-iteration name ("processor[0]") before
            # resolving the executor, so match the base agent name by prefix.
            if agent.name.startswith("processor"):
                original_exec = executor.execute

                async def slow_exec(*args, **kwargs):
                    await asyncio.sleep(10)
                    return await original_exec(*args, **kwargs)

                executor.execute = slow_exec
            return executor

        with (
            patch.object(engine, "_get_executor_for_agent", side_effect=patched_get_executor),
            pytest.raises(Exception) as exc_info,
        ):
            await engine.run({})

        error_str = str(exc_info.value)
        assert "timeout" in error_str.lower() or "processor" in error_str
