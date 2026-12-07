"""Tests for event emission from WorkflowEngine.

Tests verify that the WorkflowEngine emits the correct events at the correct
execution points when an event_emitter is provided. All 21 event types are
covered (20 from design doc + script_failed).
"""

from __future__ import annotations

import asyncio
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

from conductor.config.schema import (
    AgentDef,
    ContextConfig,
    ForEachDef,
    GateOption,
    HumanGateStepDef,
    LimitsConfig,
    OutputField,
    ParallelGroup,
    ProviderSettings,
    ReasoningConfig,
    RouteDef,
    RuntimeConfig,
    ScriptStepDef,
    SetStepDef,
    WorkflowConfig,
    WorkflowDef,
)
from conductor.engine.workflow import AgentRealm, WorkflowEngine
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.exceptions import ConductorError, MaxIterationsError, TemplateError
from conductor.providers.base import AgentOutput
from conductor.providers.copilot import CopilotProvider


class EventCollector:
    """Helper to collect events emitted by a WorkflowEventEmitter."""

    def __init__(self) -> None:
        self.events: list[WorkflowEvent] = []

    def __call__(self, event: WorkflowEvent) -> None:
        self.events.append(event)

    def types(self) -> list[str]:
        """Return list of event types in order."""
        return [e.type for e in self.events]

    def of_type(self, event_type: str) -> list[WorkflowEvent]:
        """Return all events of a specific type."""
        return [e for e in self.events if e.type == event_type]

    def first(self, event_type: str) -> WorkflowEvent:
        """Return the first event of a specific type."""
        matches = self.of_type(event_type)
        assert matches, f"No event of type '{event_type}' found"
        return matches[0]


def _make_emitter_and_collector() -> tuple[WorkflowEventEmitter, EventCollector]:
    """Create an emitter and collector pair."""
    emitter = WorkflowEventEmitter()
    collector = EventCollector()
    emitter.subscribe(collector)
    return emitter, collector


class TestNoEmitter:
    """Tests that passing event_emitter=None (default) works with zero overhead."""

    @pytest.mark.asyncio
    async def test_existing_workflow_no_emitter(self) -> None:
        """Existing tests pass unchanged when event_emitter is not provided."""
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="simple",
                entry_point="agent1",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="agent1",
                    model="gpt-4",
                    prompt="Answer: {{ workflow.input.q }}",
                    output={"answer": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"answer": "{{ agent1.output.answer }}"},
        )
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"answer": "ok"})
        engine = WorkflowEngine(config, provider)
        result = await engine.run({"q": "test"})
        assert result["answer"] == "ok"

    @pytest.mark.asyncio
    async def test_emitter_none_explicit(self) -> None:
        """Passing event_emitter=None explicitly works."""
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="simple",
                entry_point="agent1",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="agent1",
                    model="gpt-4",
                    prompt="Answer: {{ workflow.input.q }}",
                    output={"answer": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"answer": "{{ agent1.output.answer }}"},
        )
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"answer": "ok"})
        engine = WorkflowEngine(config, provider, event_emitter=None)
        result = await engine.run({"q": "test"})
        assert result["answer"] == "ok"


class TestWorkflowStartedEvent:
    """Tests for the workflow_started event."""

    @pytest.mark.asyncio
    async def test_workflow_started_emitted(self) -> None:
        """workflow_started event is emitted before the execution loop."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="test-workflow",
                entry_point="agent1",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="agent1",
                    model="gpt-4",
                    prompt="Do something",
                    output={"result": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ agent1.output.result }}"},
        )
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"result": "done"})
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        await engine.run({})

        event = collector.first("workflow_started")
        assert event.data["name"] == "test-workflow"
        assert event.data["entry_point"] == "agent1"
        assert len(event.data["agents"]) == 1
        assert event.data["agents"][0]["name"] == "agent1"
        assert event.data["agents"][0]["type"] == "agent"
        assert event.timestamp > 0

    @pytest.mark.asyncio
    async def test_workflow_started_includes_routes(self) -> None:
        """workflow_started includes route information."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="routed",
                entry_point="a",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="a",
                    model="gpt-4",
                    prompt="step a",
                    output={"x": OutputField(type="string")},
                    routes=[RouteDef(to="b")],
                ),
                AgentDef(
                    name="b",
                    model="gpt-4",
                    prompt="step b",
                    output={"y": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"y": "{{ b.output.y }}"},
        )
        provider = CopilotProvider(
            mock_handler=lambda a, p, c: {"x": "1"} if a.name == "a" else {"y": "2"}
        )
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        await engine.run({})

        event = collector.first("workflow_started")
        routes = event.data["routes"]
        assert any(r["from"] == "a" and r["to"] == "b" for r in routes)
        assert any(r["from"] == "b" and r["to"] == "$end" for r in routes)

    @pytest.mark.asyncio
    async def test_workflow_started_includes_reasoning_effort(self) -> None:
        """workflow_started includes per-agent reasoning_effort.

        - Agent with explicit reasoning.effort wins.
        - Agent without explicit reasoning falls back to
          runtime.default_reasoning_effort.
        - When neither is set, the field is None.
        """
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="reasoning-test",
                entry_point="explicit",
                runtime=RuntimeConfig(provider="copilot", default_reasoning_effort="medium"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="explicit",
                    model="gpt-4",
                    prompt="explicit override",
                    reasoning=ReasoningConfig(effort="high"),
                    output={"x": OutputField(type="string")},
                    routes=[RouteDef(to="default")],
                ),
                AgentDef(
                    name="default",
                    model="gpt-4",
                    prompt="uses workflow default",
                    output={"y": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"y": "{{ default.output.y }}"},
        )
        provider = CopilotProvider(
            mock_handler=lambda a, p, c: {"x": "1"} if a.name == "explicit" else {"y": "2"}
        )
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        await engine.run({})

        event = collector.first("workflow_started")
        agents = {a["name"]: a for a in event.data["agents"]}
        assert agents["explicit"]["reasoning_effort"] == "high"
        assert agents["default"]["reasoning_effort"] == "medium"

    @pytest.mark.asyncio
    async def test_workflow_started_reasoning_effort_unset_is_none(self) -> None:
        """When neither agent nor workflow default sets effort, field is None."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="no-reasoning",
                entry_point="agent1",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="agent1",
                    model="gpt-4",
                    prompt="no reasoning anywhere",
                    output={"result": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ agent1.output.result }}"},
        )
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"result": "done"})
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        await engine.run({})

        event = collector.first("workflow_started")
        assert event.data["agents"][0]["reasoning_effort"] is None

    @pytest.mark.asyncio
    async def test_workflow_started_includes_context_tier(self) -> None:
        """workflow_started includes per-agent context_tier.

        - Agent with explicit context_tier wins.
        - Agent without explicit context_tier falls back to
          runtime.default_context_tier.
        """
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="context-tier-test",
                entry_point="explicit",
                runtime=RuntimeConfig(provider="copilot", default_context_tier="default"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="explicit",
                    model="gpt-4",
                    prompt="explicit override",
                    context_tier="long_context",
                    output={"x": OutputField(type="string")},
                    routes=[RouteDef(to="default")],
                ),
                AgentDef(
                    name="default",
                    model="gpt-4",
                    prompt="uses workflow default",
                    output={"y": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"y": "{{ default.output.y }}"},
        )
        provider = CopilotProvider(
            mock_handler=lambda a, p, c: {"x": "1"} if a.name == "explicit" else {"y": "2"}
        )
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        await engine.run({})

        event = collector.first("workflow_started")
        agents = {a["name"]: a for a in event.data["agents"]}
        assert agents["explicit"]["context_tier"] == "long_context"
        assert agents["default"]["context_tier"] == "default"

    @pytest.mark.asyncio
    async def test_workflow_started_context_tier_unset_is_none(self) -> None:
        """When neither agent nor workflow default sets context_tier, field is None."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="no-context-tier",
                entry_point="agent1",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="agent1",
                    model="gpt-4",
                    prompt="no context tier anywhere",
                    output={"result": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ agent1.output.result }}"},
        )
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"result": "done"})
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        await engine.run({})

        event = collector.first("workflow_started")
        assert event.data["agents"][0]["context_tier"] is None


class TestAgentEvents:
    """Tests for agent_started, agent_completed, and agent_failed events."""

    @pytest.mark.asyncio
    async def test_agent_started_and_completed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """agent_started and agent_completed events are emitted for each agent."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="test",
                entry_point="a",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="a",
                    model="gpt-4",
                    prompt="do a",
                    output={"val": OutputField(type="string")},
                    routes=[RouteDef(to="b")],
                ),
                AgentDef(
                    name="b",
                    model="gpt-4",
                    provider="openai",
                    prompt="do b",
                    output={"val": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ b.output.val }}"},
        )
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"val": a.name})
        # Native-span reporting is gated on an active telemetry run: with no
        # OTLP endpoint configured every provider reports inactive, so the
        # differentiation below requires latching an active run.
        monkeypatch.setattr("conductor.telemetry.guards.is_telemetry_active", lambda: True)
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        await engine.run({})

        # Check agent_started events
        started = collector.of_type("agent_started")
        assert len(started) == 2
        assert started[0].data["agent_name"] == "a"
        assert started[0].data["agent_type"] == "agent"
        assert started[0].data["iteration"] == 1
        # Then: the lifecycle payload identifies the resolved provider.
        assert started[0].data["provider"] == "copilot"
        assert started[0].data["native_otel_spans_active"] is False
        assert started[1].data["agent_name"] == "b"
        assert started[1].data["provider"] == "openai"
        assert started[1].data["native_otel_spans_active"] is True

        # Check agent_completed events
        completed = collector.of_type("agent_completed")
        assert len(completed) == 2
        assert completed[0].data["agent_name"] == "a"
        assert completed[0].data["elapsed"] > 0
        assert completed[0].data["output"] == {"val": "a"}
        assert completed[0].data["output_keys"] == ["val"]
        assert completed[1].data["agent_name"] == "b"

    @pytest.mark.asyncio
    async def test_agent_started_uses_provider_matched_runtime_settings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Given provider overrides, when their start events are emitted,
        # then each event evaluates native OTEL state for its emitted provider.
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="provider-settings-gate",
                entry_point="copilot_grpc",
                runtime=RuntimeConfig(provider="openai"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="copilot_grpc",
                    model="gpt-4",
                    provider="copilot",
                    prompt="copilot override",
                    output={"value": OutputField(type="string")},
                    routes=[RouteDef(to="openai_default")],
                ),
                AgentDef(
                    name="openai_default",
                    model="gpt-4",
                    prompt="openai default",
                    output={"value": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"value": "{{ openai_default.output.value }}"},
        )
        provider = CopilotProvider(mock_handler=lambda _a, _p, _c: {"value": "done"})
        monkeypatch.setattr(
            "conductor.engine.workflow.guards.current_otlp_protocol",
            lambda: "grpc",
        )
        monkeypatch.setattr("conductor.telemetry.guards.is_telemetry_active", lambda: True)
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        await engine.run({})

        started = {
            event.data["agent_name"]: event.data for event in collector.of_type("agent_started")
        }
        assert started["copilot_grpc"]["provider"] == "copilot"
        assert started["copilot_grpc"]["native_otel_spans_active"] is False
        assert started["openai_default"]["provider"] == "openai"
        assert started["openai_default"]["native_otel_spans_active"] is True

    @pytest.mark.asyncio
    async def test_copilot_override_passes_mismatched_structured_runtime_settings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Given structured settings for Claude, when a Copilot override starts,
        # then the setting does not alter its native OTEL state.
        emitter, collector = _make_emitter_and_collector()
        runtime = RuntimeConfig(provider=ProviderSettings(name="claude"))
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="copilot-override",
                entry_point="copilot_agent",
                runtime=runtime,
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="copilot_agent",
                    model="gpt-4",
                    provider="copilot",
                    prompt="copilot override",
                    output={"value": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"value": "{{ copilot_agent.output.value }}"},
        )
        provider = CopilotProvider(mock_handler=lambda _a, _p, _c: {"value": "done"})
        calls: list[tuple[str, ProviderSettings | None, str | None]] = []

        def capture_native_otel_state(
            provider_name: str,
            provider_settings: ProviderSettings | None,
            *,
            telemetry_protocol: str | None,
        ) -> bool:
            calls.append((provider_name, provider_settings, telemetry_protocol))
            return provider_name == "copilot"

        monkeypatch.setattr(
            "conductor.engine.workflow.native_otel_spans_active",
            capture_native_otel_state,
        )
        monkeypatch.setattr(
            "conductor.engine.workflow.guards.current_otlp_protocol",
            lambda: "http/protobuf",
        )
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        await engine.run({})

        event = collector.first("agent_started")
        assert event.data["provider"] == "copilot"
        assert event.data["native_otel_spans_active"] is True
        # Settings naming a different provider are not forwarded at all —
        # the engine resolves None rather than handing Copilot Claude's
        # structured settings for the function to discard.
        assert calls == [("copilot", None, "http/protobuf")]

    @pytest.mark.asyncio
    async def test_agent_failed_on_error(self) -> None:
        """A provider failure emits exactly one agent_failed before workflow_failed."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="fail-test",
                entry_point="bad",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="bad",
                    model="gpt-4",
                    prompt="fail",
                    output={"x": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"x": "{{ bad.output.x }}"},
        )

        def failing_handler(a, p, c):
            raise RuntimeError("Agent exploded")

        provider = CopilotProvider(mock_handler=failing_handler)
        engine = WorkflowEngine(config, provider, event_emitter=emitter)

        with pytest.raises(ConductorError) as exc_info:
            await engine.run({})

        _assert_agent_then_workflow_failed(collector, "bad", exc_info.value)
        assert not collector.of_type("agent_completed")


def _assert_agent_then_workflow_failed(
    collector: EventCollector, agent_name: str, exc: BaseException
) -> None:
    """Assert one agent_failed for ``agent_name`` precedes one workflow_failed."""
    agent_failed = collector.of_type("agent_failed")
    workflow_failed = collector.of_type("workflow_failed")
    assert len(agent_failed) == 1
    assert len(workflow_failed) == 1
    types = collector.types()
    assert types.index("agent_failed") < types.index("workflow_failed")
    assert types[-1] != "agent_failed"

    agent_data = agent_failed[0].data
    assert agent_data["agent_name"] == agent_name
    assert agent_data["error_type"] == type(exc).__name__
    assert agent_data["message"] == str(exc)
    assert agent_data["elapsed"] >= 0

    workflow_data = workflow_failed[0].data
    assert workflow_data["agent_name"] == agent_name
    assert workflow_data["error_type"] == type(exc).__name__
    assert workflow_data["message"] == str(exc)


_MISSING_SUMMARY = "{{ workflow.input.payload.summary }}"


def _template_failure_config(field: str) -> WorkflowConfig:
    """Single-agent config whose ``field`` references a missing dictionary key."""
    agent_fields: dict[str, str] = {"model": "gpt-4", "prompt": "summarize"}
    agent_fields[field] = _MISSING_SUMMARY
    return WorkflowConfig(
        workflow=WorkflowDef(
            name="template-fail",
            entry_point="summarizer",
            runtime=RuntimeConfig(provider="copilot"),
            context=ContextConfig(mode="accumulate"),
            limits=LimitsConfig(max_iterations=10),
        ),
        agents=[
            AgentDef(
                name="summarizer",
                output={"x": OutputField(type="string")},
                routes=[RouteDef(to="$end")],
                **agent_fields,
            ),
        ],
        output={"x": "{{ summarizer.output.x }}"},
    )


class TestAgentFailureLifecycle:
    """agent_failed closes the lifecycle opened by agent_started (issue #680)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("field", ["prompt", "system_prompt", "model"])
    async def test_template_error_emits_agent_failed(self, field: str) -> None:
        # Given an agent whose template references a missing key,
        # when rendering fails before the provider call,
        # then agent_failed precedes workflow_failed and the error is preserved.
        emitter, collector = _make_emitter_and_collector()
        provider_calls: list[str] = []

        def handler(agent, prompt, context):
            provider_calls.append(agent.name)
            return {"x": "unreachable"}

        provider = CopilotProvider(mock_handler=handler)
        engine = WorkflowEngine(_template_failure_config(field), provider, event_emitter=emitter)

        with pytest.raises(TemplateError) as exc_info:
            await engine.run({"payload": {}})

        exc = exc_info.value
        assert type(exc) is TemplateError
        assert exc.template_string == _MISSING_SUMMARY
        assert exc.suggestion
        assert exc.__cause__ is not None
        assert "summary" in str(exc)
        assert provider_calls == []

        _assert_agent_then_workflow_failed(collector, "summarizer", exc)
        assert [e.data["agent_name"] for e in collector.of_type("agent_started")] == ["summarizer"]
        assert not collector.of_type("agent_completed")

    @pytest.mark.asyncio
    async def test_template_error_without_emitter_propagates(self) -> None:
        # Given no emitter, when rendering fails, then TemplateError propagates.
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"x": "unreachable"})
        engine = WorkflowEngine(_template_failure_config("prompt"), provider)

        with pytest.raises(TemplateError) as exc_info:
            await engine.run({"payload": {}})

        assert exc_info.value.template_string == _MISSING_SUMMARY

    @pytest.mark.asyncio
    async def test_script_then_agent_template_error(self) -> None:
        # Given a successful script routing to an agent with a broken template,
        # when the agent renders, then only that agent receives agent_failed.
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="script-then-agent",
                entry_point="fetch",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                ScriptStepDef(
                    name="fetch",
                    command=sys.executable,
                    args=["-c", "import json; print(json.dumps({'payload': {}}))"],
                    routes=[RouteDef(to="summarizer")],
                ),
                AgentDef(
                    name="summarizer",
                    model="gpt-4",
                    prompt="Summarize: {{ fetch.output.payload.summary }}",
                    output={"x": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"x": "{{ summarizer.output.x }}"},
        )
        provider_calls: list[str] = []

        def handler(agent, prompt, context):
            provider_calls.append(agent.name)
            return {"x": "unreachable"}

        engine = WorkflowEngine(
            config, CopilotProvider(mock_handler=handler), event_emitter=emitter
        )

        with pytest.raises(TemplateError) as exc_info:
            await engine.run({})

        assert provider_calls == []
        assert collector.first("script_completed").data["agent_name"] == "fetch"
        assert not collector.of_type("script_failed")
        route = collector.first("route_taken")
        assert route.data["from_agent"] == "fetch"
        assert route.data["to_agent"] == "summarizer"
        _assert_agent_then_workflow_failed(collector, "summarizer", exc_info.value)
        types = collector.types()
        assert types.index("script_completed") < types.index("agent_failed")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("routes", "output_template", "message_match"),
        [
            pytest.param(
                [
                    RouteDef(to="$end", when="{{ workflow.input.payload.summary == 'x' }}"),
                    RouteDef(to="$end"),
                ],
                "{{ a.output.x }}",
                "condition",
                id="route-condition",
            ),
            pytest.param(
                [RouteDef(to="$end")],
                _MISSING_SUMMARY,
                "summary",
                id="final-output",
            ),
        ],
    )
    async def test_template_error_after_completion_not_agent_failed(
        self, routes: list[RouteDef], output_template: str, message_match: str
    ) -> None:
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="post-completion-fail",
                entry_point="a",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="a",
                    model="gpt-4",
                    prompt="go",
                    output={"x": OutputField(type="string")},
                    routes=routes,
                ),
            ],
            output={"x": output_template},
        )
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"x": "done"})
        engine = WorkflowEngine(config, provider, event_emitter=emitter)

        with pytest.raises(TemplateError, match=message_match):
            await engine.run({"payload": {}})

        assert [e.data["agent_name"] for e in collector.of_type("agent_completed")] == ["a"]
        assert not collector.of_type("agent_failed")
        failed = collector.of_type("workflow_failed")
        assert len(failed) == 1
        assert failed[0].data["error_type"] == "TemplateError"

    @pytest.mark.asyncio
    async def test_iteration_limit_before_next_start_not_agent_failed(self) -> None:
        # Given an exhausted iteration budget, when the next agent would
        # start, then no agent_failed is fabricated for it.
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="limit-fail",
                entry_point="a",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=1),
            ),
            agents=[
                AgentDef(
                    name="a",
                    model="gpt-4",
                    prompt="go",
                    output={"x": OutputField(type="string")},
                    routes=[RouteDef(to="b")],
                ),
                AgentDef(
                    name="b",
                    model="gpt-4",
                    prompt="go",
                    output={"x": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"x": "{{ b.output.x }}"},
        )
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"x": "done"})
        engine = WorkflowEngine(config, provider, event_emitter=emitter, skip_gates=True)

        with pytest.raises(MaxIterationsError):
            await engine.run({})

        assert [e.data["agent_name"] for e in collector.of_type("agent_started")] == ["a"]
        assert [e.data["agent_name"] for e in collector.of_type("agent_completed")] == ["a"]
        assert not collector.of_type("agent_failed")
        assert collector.first("workflow_failed").data["error_type"] == "MaxIterationsError"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "dispatch_method", ["_execute_primary_agent", "_get_executor_for_agent"]
    )
    async def test_unexpected_dispatch_exception_propagates_unchanged(
        self, monkeypatch: pytest.MonkeyPatch, dispatch_method: str
    ) -> None:
        # Given a non-Conductor exception during primary dispatch, when it
        # escapes, then agent_failed is emitted and the same object propagates.
        emitter, collector = _make_emitter_and_collector()
        provider_call = MagicMock(return_value={"x": "unreachable"})
        engine = WorkflowEngine(
            _template_failure_config("prompt"),
            CopilotProvider(mock_handler=provider_call),
            event_emitter=emitter,
        )
        boom = RuntimeError("dispatch exploded")
        monkeypatch.setattr(engine, dispatch_method, AsyncMock(side_effect=boom))

        with pytest.raises(RuntimeError) as exc_info:
            await engine.run({"payload": {}})

        assert exc_info.value is boom
        _assert_agent_then_workflow_failed(collector, "summarizer", boom)
        lifecycle_types = {"agent_started", "agent_failed", "workflow_failed", "agent_completed"}
        assert [event.type for event in collector.events if event.type in lifecycle_types] == [
            "agent_started",
            "agent_failed",
            "workflow_failed",
        ]
        provider_call.assert_not_called()

    @pytest.mark.asyncio
    async def test_unexpected_dispatch_exception_without_emitter(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Given no emitter, when dispatch raises, then the same object propagates.
        engine = WorkflowEngine(
            _template_failure_config("prompt"),
            CopilotProvider(mock_handler=lambda a, p, c: {"x": "unreachable"}),
        )
        boom = RuntimeError("dispatch exploded")
        monkeypatch.setattr(engine, "_execute_primary_agent", AsyncMock(side_effect=boom))

        with pytest.raises(RuntimeError) as exc_info:
            await engine.run({"payload": {}})

        assert exc_info.value is boom

    @pytest.mark.asyncio
    async def test_cancellation_bypasses_agent_failed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Given cancellation during primary dispatch, when it propagates,
        # then it is not reported as an agent failure.
        emitter, collector = _make_emitter_and_collector()
        engine = WorkflowEngine(
            _template_failure_config("prompt"),
            CopilotProvider(mock_handler=lambda a, p, c: {"x": "unreachable"}),
            event_emitter=emitter,
        )
        monkeypatch.setattr(
            engine,
            "_execute_primary_agent",
            AsyncMock(side_effect=asyncio.CancelledError()),
        )

        with pytest.raises(asyncio.CancelledError):
            await engine.run({"payload": {}})

        assert collector.first("agent_started").data["agent_name"] == "summarizer"
        assert not collector.of_type("agent_failed")
        assert not collector.of_type("workflow_failed")


class TestRouteEvents:
    """Tests for route_taken events."""

    @pytest.mark.asyncio
    async def test_route_taken_emitted(self) -> None:
        """route_taken event is emitted at routing decision points."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="routed",
                entry_point="a",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="a",
                    model="gpt-4",
                    prompt="step a",
                    output={"x": OutputField(type="string")},
                    routes=[RouteDef(to="b")],
                ),
                AgentDef(
                    name="b",
                    model="gpt-4",
                    prompt="step b",
                    output={"y": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"y": "{{ b.output.y }}"},
        )
        provider = CopilotProvider(
            mock_handler=lambda a, p, c: {"x": "1"} if a.name == "a" else {"y": "2"}
        )
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        await engine.run({})

        routes = collector.of_type("route_taken")
        assert len(routes) == 2
        assert routes[0].data["from_agent"] == "a"
        assert routes[0].data["to_agent"] == "b"
        assert routes[1].data["from_agent"] == "b"
        assert routes[1].data["to_agent"] == "$end"


class TestWorkflowCompletedEvent:
    """Tests for workflow_completed event."""

    @pytest.mark.asyncio
    async def test_workflow_completed_emitted(self) -> None:
        """workflow_completed is emitted when workflow reaches $end."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="complete-test",
                entry_point="agent1",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="agent1",
                    model="gpt-4",
                    prompt="go",
                    output={"answer": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"answer": "{{ agent1.output.answer }}"},
        )
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"answer": "done"})
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        await engine.run({})

        event = collector.first("workflow_completed")
        assert event.data["elapsed"] > 0
        assert event.data["output"]["answer"] == "done"


class TestWorkflowFailedEvent:
    """Tests for workflow_failed event."""

    @pytest.mark.asyncio
    async def test_workflow_failed_emitted(self) -> None:
        """workflow_failed is emitted when workflow raises an exception."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="fail-test",
                entry_point="agent1",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="agent1",
                    model="gpt-4",
                    prompt="fail",
                    output={"x": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"x": "{{ agent1.output.x }}"},
        )

        def failing(a, p, c):
            raise RuntimeError("boom")

        provider = CopilotProvider(mock_handler=failing)
        engine = WorkflowEngine(config, provider, event_emitter=emitter)

        with pytest.raises(ConductorError):
            await engine.run({})

        event = collector.first("workflow_failed")
        assert "error_type" in event.data
        assert event.data["message"]
        assert event.data["agent_name"] == "agent1"

    @pytest.mark.asyncio
    async def test_workflow_failed_error_type_is_class_name(self) -> None:
        """workflow_failed.error_type is the exception class name."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="fail-test",
                entry_point="agent1",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=1),
            ),
            agents=[
                AgentDef(
                    name="agent1",
                    model="gpt-4",
                    prompt="go",
                    output={"x": OutputField(type="string")},
                    routes=[RouteDef(to="agent1")],  # Loop to self
                ),
            ],
            output={"x": "{{ agent1.output.x }}"},
        )
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"x": "loop"})
        engine = WorkflowEngine(config, provider, event_emitter=emitter, skip_gates=True)

        with pytest.raises(MaxIterationsError):
            await engine.run({})

        event = collector.first("workflow_failed")
        assert event.data["error_type"] == "MaxIterationsError"


class TestEventSequence:
    """Tests for correct event ordering in a simple workflow."""

    @pytest.mark.asyncio
    async def test_event_ordering(self) -> None:
        """Events are emitted in correct order for a single-agent workflow."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="order-test",
                entry_point="agent1",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="agent1",
                    model="gpt-4",
                    prompt="go",
                    output={"x": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"x": "{{ agent1.output.x }}"},
        )
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"x": "done"})
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        await engine.run({})

        types = collector.types()
        assert types == [
            "workflow_started",
            "agent_started",
            "agent_prompt_rendered",
            "agent_completed",
            "route_taken",
            "workflow_completed",
            # Drawn when the run ends, so it trails workflow_completed. The
            # mock handler bypasses the SDK, so the pricing hook is asked and
            # returns None for every model -- which is exactly the condition
            # the verdict reports. It cannot be suppressed for mock runs
            # without making test and production behaviour diverge, since a
            # real SDK that prices nothing (issue #386) looks identical here.
            "pricing_hook_silent",
        ]


class TestScriptEvents:
    """Tests for script_started, script_completed, and script_failed events."""

    @pytest.mark.asyncio
    async def test_script_started_and_completed(self) -> None:
        """script_started and script_completed events emitted for script steps."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="script-test",
                entry_point="run_echo",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                ScriptStepDef(
                    name="run_echo",
                    command=sys.executable,
                    args=["-c", "print('hello')"],
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ run_echo.output.stdout }}"},
        )
        mock_provider = MagicMock()
        engine = WorkflowEngine(config, mock_provider, event_emitter=emitter)
        await engine.run({})

        started = collector.first("script_started")
        assert started.data["agent_name"] == "run_echo"

        completed = collector.first("script_completed")
        assert completed.data["agent_name"] == "run_echo"
        assert completed.data["elapsed"] > 0
        assert "stdout" in completed.data
        assert "exit_code" in completed.data

        # Given a provider-free script, when its generic start event is emitted,
        # then it must not be marked as a native-OTEL LLM span.
        agent_started = collector.first("agent_started")
        assert "native_otel_spans_active" not in agent_started.data

    @pytest.mark.asyncio
    async def test_script_failed_emitted(self) -> None:
        """script_failed event emitted when a script raises an exception."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="script-fail",
                entry_point="bad_script",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                ScriptStepDef(
                    name="bad_script",
                    command="nonexistent_command_xyz_12345",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ bad_script.output.stdout }}"},
        )
        mock_provider = MagicMock()
        engine = WorkflowEngine(config, mock_provider, event_emitter=emitter)

        with pytest.raises(ConductorError):
            await engine.run({})

        # script_failed should be emitted before workflow_failed
        types = collector.types()
        assert "script_failed" in types
        assert "workflow_failed" in types
        assert types.index("script_failed") < types.index("workflow_failed")

        failed = collector.first("script_failed")
        assert failed.data["agent_name"] == "bad_script"
        assert failed.data["elapsed"] >= 0
        assert failed.data["error_type"]
        assert failed.data["message"]


class TestParallelGroupEvents:
    """Tests for parallel group event emission."""

    @pytest.mark.asyncio
    async def test_parallel_lifecycle_events(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """parallel_started, parallel_agent_completed, parallel_completed emitted."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parallel-test",
                entry_point="team",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="r1",
                    model="gpt-4",
                    prompt="research 1",
                    output={"result": OutputField(type="string")},
                ),
                AgentDef(
                    name="r2",
                    model="gpt-4",
                    provider="openai",
                    prompt="research 2",
                    output={"result": OutputField(type="string")},
                ),
            ],
            parallel=[
                ParallelGroup(
                    name="team",
                    agents=["r1", "r2"],
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "done"},
        )
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"result": a.name})
        monkeypatch.setattr("conductor.telemetry.guards.is_telemetry_active", lambda: True)
        monkeypatch.setattr(
            provider,
            "_execute_with_retry",
            AsyncMock(
                return_value=AgentOutput(
                    content={"result": "complete"},
                    raw_response=None,
                    tokens_used=21,
                    input_tokens=13,
                    output_tokens=8,
                    model="gpt-4",
                )
            ),
        )
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        await engine.run({})

        # Check parallel_started
        started = collector.first("parallel_started")
        assert started.data["group_name"] == "team"
        assert started.data["agents"] == ["r1", "r2"]

        # Then: each parallel lifecycle payload identifies its provider.
        agent_started = collector.of_type("parallel_agent_started")
        assert len(agent_started) == 2
        assert {event.data["agent_name"]: event.data["provider"] for event in agent_started} == {
            "r1": "copilot",
            "r2": "openai",
        }
        assert {
            event.data["agent_name"]: event.data["native_otel_spans_active"]
            for event in agent_started
        } == {"r1": False, "r2": True}

        # Check parallel_agent_completed (2 agents)
        agent_completed = collector.of_type("parallel_agent_completed")
        assert len(agent_completed) == 2
        agent_names = {e.data["agent_name"] for e in agent_completed}
        assert agent_names == {"r1", "r2"}
        for e in agent_completed:
            assert e.data["group_name"] == "team"
            assert e.data["elapsed"] > 0
            # Then: completion retains the provider token breakdown.
            assert e.data["input_tokens"] == 13
            assert e.data["output_tokens"] == 8

        # Check parallel_completed
        completed = collector.first("parallel_completed")
        assert completed.data["group_name"] == "team"
        assert completed.data["success_count"] == 2
        assert completed.data["failure_count"] == 0

    @pytest.mark.asyncio
    async def test_parallel_agent_failed_event(self) -> None:
        """parallel_agent_failed is emitted when a parallel agent fails."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parallel-fail",
                entry_point="team",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="good",
                    model="gpt-4",
                    prompt="ok",
                    output={"result": OutputField(type="string")},
                ),
                AgentDef(
                    name="bad",
                    model="gpt-4",
                    prompt="fail",
                    output={"result": OutputField(type="string")},
                ),
            ],
            parallel=[
                ParallelGroup(
                    name="team",
                    agents=["good", "bad"],
                    failure_mode="continue_on_error",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "partial"},
        )

        def handler(a, p, c):
            if a.name == "bad":
                raise RuntimeError("bad agent failed")
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=handler)
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        await engine.run({})

        # Check parallel_agent_failed
        failed = collector.of_type("parallel_agent_failed")
        assert len(failed) == 1
        assert failed[0].data["agent_name"] == "bad"
        assert failed[0].data["group_name"] == "team"
        assert failed[0].data["error_type"] == "ProviderError"
        assert "bad agent failed" in failed[0].data["message"]

        # Check parallel_completed with failure count
        completed = collector.first("parallel_completed")
        assert completed.data["success_count"] == 1
        assert completed.data["failure_count"] == 1

    @pytest.mark.asyncio
    async def test_parallel_agent_failed_includes_available_token_breakdown(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parallel-token-fail",
                entry_point="team",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="good",
                    model="gpt-4",
                    prompt="complete",
                    output={"result": OutputField(type="string")},
                ),
                AgentDef(
                    name="bad",
                    model="gpt-4",
                    prompt="fail after output",
                    output={"result": OutputField(type="string")},
                ),
            ],
            parallel=[
                ParallelGroup(
                    name="team",
                    agents=["good", "bad"],
                    failure_mode="continue_on_error",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "partial"},
        )
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"result": "complete"})
        monkeypatch.setattr(
            provider,
            "_execute_with_retry",
            AsyncMock(
                return_value=AgentOutput(
                    content={"result": "complete"},
                    raw_response=None,
                    tokens_used=10,
                    input_tokens=6,
                    output_tokens=4,
                    model="gpt-4",
                )
            ),
        )
        engine = WorkflowEngine(config, provider, event_emitter=emitter)

        async def fail_usage_for_bad(
            agent: AgentDef, model: str | None, realm: AgentRealm | None = None
        ) -> None:
            # Requirement: the local failure-path test must not move pricing to a remote realm.
            assert realm is None
            if agent.name == "bad":
                raise RuntimeError("pricing failed")

        monkeypatch.setattr(engine, "_ensure_pricing_resolved", fail_usage_for_bad)
        await engine.run({})

        failed = collector.first("parallel_agent_failed")
        assert failed.data["agent_name"] == "bad"
        # Then: an error after output retains the received token data.
        assert failed.data["input_tokens"] == 6
        assert failed.data["output_tokens"] == 4

    @pytest.mark.asyncio
    async def test_parallel_set_completion_reports_zero_token_breakdown(self) -> None:
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parallel-set-tokens",
                entry_point="team",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                SetStepDef(name="left", value="left"),
                SetStepDef(name="right", value="right"),
            ],
            parallel=[
                ParallelGroup(
                    name="team",
                    agents=["left", "right"],
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "done"},
        )
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"result": "unused"})
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        await engine.run({})

        completed = collector.of_type("parallel_agent_completed")
        assert len(completed) == 2
        # Then: provider-free set steps report zero model tokens.
        assert all(event.data["input_tokens"] == 0 for event in completed)
        assert all(event.data["output_tokens"] == 0 for event in completed)


class TestForEachGroupEvents:
    """Tests for for-each group event emission."""

    @pytest.mark.asyncio
    async def test_for_each_lifecycle_events(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """for_each_started, item_started, item_completed, for_each_completed emitted."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="foreach-test",
                entry_point="finder",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=20),
            ),
            agents=[
                AgentDef(
                    name="finder",
                    model="gpt-4",
                    prompt="find items",
                    output={"items": OutputField(type="array")},
                    routes=[RouteDef(to="process_items")],
                ),
            ],
            for_each=[
                ForEachDef(
                    name="process_items",
                    type="for_each",
                    source="finder.output.items",
                    **{"as": "item"},
                    agent=AgentDef(
                        name="processor",
                        model="gpt-4",
                        provider="openai",
                        prompt="process {{ item }}",
                        output={"result": OutputField(type="string")},
                    ),
                    max_concurrent=5,
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "done"},
        )

        def handler(a, p, c):
            if a.name == "finder":
                return {"items": ["a", "b", "c"]}
            return {"result": "processed"}

        provider = CopilotProvider(mock_handler=handler)
        monkeypatch.setattr("conductor.telemetry.guards.is_telemetry_active", lambda: True)
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        await engine.run({})

        # Check for_each_started
        started = collector.first("for_each_started")
        assert started.data["group_name"] == "process_items"
        assert started.data["item_count"] == 3
        assert started.data["max_concurrent"] == 5
        assert started.data["failure_mode"] == "fail_fast"

        # Check for_each_item_started (3 items)
        item_started = collector.of_type("for_each_item_started")
        assert len(item_started) == 3
        assert {(event.data["item_key"], event.data["index"]) for event in item_started} == {
            ("0", 0),
            ("1", 1),
            ("2", 2),
        }

        # Then: each for-each lifecycle payload identifies its provider.
        agent_started = collector.of_type("for_each_agent_started")
        assert len(agent_started) == 3
        assert {event.data["provider"] for event in agent_started} == {"openai"}
        assert {event.data["native_otel_spans_active"] for event in agent_started} == {True}

        # Check for_each_item_completed (3 items)
        item_completed = collector.of_type("for_each_item_completed")
        assert len(item_completed) == 3
        assert {(event.data["item_key"], event.data["index"]) for event in item_completed} == {
            ("0", 0),
            ("1", 1),
            ("2", 2),
        }
        assert all(event.data["elapsed"] > 0 for event in item_completed)

        # Check for_each_completed
        completed = collector.first("for_each_completed")
        assert completed.data["group_name"] == "process_items"
        assert completed.data["success_count"] == 3
        assert completed.data["failure_count"] == 0

    @pytest.mark.asyncio
    async def test_for_each_item_failed_event(self) -> None:
        """for_each_item_failed is emitted when an item fails."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="foreach-fail",
                entry_point="finder",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=20),
            ),
            agents=[
                AgentDef(
                    name="finder",
                    model="gpt-4",
                    prompt="find items",
                    output={"items": OutputField(type="array")},
                    routes=[RouteDef(to="process_items")],
                ),
            ],
            for_each=[
                ForEachDef(
                    name="process_items",
                    type="for_each",
                    source="finder.output.items",
                    **{"as": "item"},
                    agent=AgentDef(
                        name="processor",
                        model="gpt-4",
                        prompt="process {{ item }}",
                        output={"result": OutputField(type="string")},
                    ),
                    failure_mode="continue_on_error",
                    max_concurrent=5,
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "done"},
        )

        def handler(a, p, c):
            if a.name == "finder":
                return {"items": ["ok_item", "fail_item"]}
            # Use the injected item variable to decide success/failure
            if "fail_item" in p:
                raise RuntimeError("item failed")
            return {"result": "processed"}

        provider = CopilotProvider(mock_handler=handler)
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        await engine.run({})

        # Check for_each_item_failed
        failed = collector.of_type("for_each_item_failed")
        assert len(failed) == 1
        assert failed[0].data["group_name"] == "process_items"
        assert failed[0].data["item_key"] == "1"
        assert failed[0].data["index"] == 1
        assert failed[0].data["error_type"] == "ProviderError"

        # Check for_each_completed with failure count
        completed = collector.first("for_each_completed")
        assert completed.data["success_count"] == 1
        assert completed.data["failure_count"] == 1


class TestTimestamps:
    """Tests that all events have valid timestamps."""

    @pytest.mark.asyncio
    async def test_all_events_have_timestamps(self) -> None:
        """Every emitted event has a positive timestamp."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="ts-test",
                entry_point="agent1",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="agent1",
                    model="gpt-4",
                    prompt="go",
                    output={"x": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"x": "{{ agent1.output.x }}"},
        )
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"x": "done"})
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        await engine.run({})

        for event in collector.events:
            assert event.timestamp > 0, f"Event {event.type} has invalid timestamp"

    @pytest.mark.asyncio
    async def test_timestamps_monotonically_increase(self) -> None:
        """Event timestamps are monotonically non-decreasing."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="ts-test",
                entry_point="agent1",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="agent1",
                    model="gpt-4",
                    prompt="go",
                    output={"x": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"x": "{{ agent1.output.x }}"},
        )
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"x": "done"})
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        await engine.run({})

        for i in range(1, len(collector.events)):
            assert collector.events[i].timestamp >= collector.events[i - 1].timestamp


class TestGateEvents:
    """Tests for gate_presented and gate_resolved events."""

    @pytest.mark.asyncio
    async def test_gate_presented_and_resolved(self) -> None:
        """gate_presented and gate_resolved events emitted for human_gate agents."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="gate-test",
                entry_point="reviewer",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                HumanGateStepDef(
                    name="reviewer",
                    prompt="Do you approve?",
                    options=[
                        GateOption(
                            label="Approve",
                            value="approved",
                            route="finalizer",
                        ),
                        GateOption(
                            label="Reject",
                            value="rejected",
                            route="$end",
                        ),
                    ],
                ),
                AgentDef(
                    name="finalizer",
                    model="gpt-4",
                    prompt="finalize",
                    output={"result": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"result": "{{ finalizer.output.result }}"},
        )
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"result": "finalized"})
        engine = WorkflowEngine(config, provider, event_emitter=emitter, skip_gates=True)
        await engine.run({})

        # Check gate_presented
        presented = collector.first("gate_presented")
        assert presented.data["agent_name"] == "reviewer"
        assert presented.data["options"] == ["approved", "rejected"]
        assert presented.data["prompt"] == "Do you approve?"

        # Check gate_resolved (skip_gates auto-selects first option)
        resolved = collector.first("gate_resolved")
        assert resolved.data["agent_name"] == "reviewer"
        assert resolved.data["selected_option"] == "approved"
        assert resolved.data["route"] == "finalizer"
        assert resolved.data["additional_input"] == {}

    @pytest.mark.asyncio
    async def test_gate_resolved_to_end(self) -> None:
        """gate_resolved emits correctly when gate routes to $end."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="gate-end-test",
                entry_point="gate",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                HumanGateStepDef(
                    name="gate",
                    prompt="Continue?",
                    options=[
                        GateOption(
                            label="Stop",
                            value="stop",
                            route="$end",
                        ),
                        GateOption(
                            label="Continue",
                            value="continue",
                            route="gate",
                        ),
                    ],
                ),
            ],
            output={"status": "stopped"},
        )
        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        engine = WorkflowEngine(config, provider, event_emitter=emitter, skip_gates=True)
        await engine.run({})

        # Gate resolved to $end
        resolved = collector.first("gate_resolved")
        assert resolved.data["route"] == "$end"

        # workflow_completed should follow
        types = collector.types()
        assert "workflow_completed" in types
        assert types.index("gate_resolved") < types.index("workflow_completed")

    @pytest.mark.asyncio
    async def test_gate_event_ordering(self) -> None:
        """gate_presented comes before gate_resolved in event stream."""
        emitter, collector = _make_emitter_and_collector()
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="gate-order-test",
                entry_point="gate",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                HumanGateStepDef(
                    name="gate",
                    prompt="Approve?",
                    options=[
                        GateOption(
                            label="Yes",
                            value="yes",
                            route="$end",
                        ),
                    ],
                ),
            ],
            output={"status": "done"},
        )
        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        engine = WorkflowEngine(config, provider, event_emitter=emitter, skip_gates=True)
        await engine.run({})

        types = collector.types()
        assert "gate_presented" in types
        assert "gate_resolved" in types
        assert types.index("gate_presented") < types.index("gate_resolved")


def _failure_routing_config() -> WorkflowConfig:
    from conductor.config.schema import OnFailureDef

    return WorkflowConfig(
        workflow=WorkflowDef(
            name="failure-routing",
            entry_point="analyzer",
            runtime=RuntimeConfig(provider="copilot"),
            limits=LimitsConfig(max_iterations=10),
        ),
        agents=[
            AgentDef(
                name="analyzer",
                model="gpt-4",
                prompt="Analyze",
                output={"summary": OutputField(type="string")},
                on_failure=OnFailureDef(to="fallback"),
                routes=[RouteDef(to="$end")],
            ),
            AgentDef(
                name="fallback",
                model="gpt-4",
                prompt="Recover from {{ analyzer.error.kind }}",
                output={"summary": OutputField(type="string")},
                routes=[RouteDef(to="$end")],
            ),
        ],
        output={"summary": "{{ fallback.output.summary }}"},
    )


class TestHandledFailureEvents:
    """Events and topology for ``on_failure`` routing (issue #698)."""

    @pytest.mark.asyncio
    async def test_one_failed_event_failure_route_and_no_workflow_failure(self) -> None:
        from conductor.exceptions import ProviderError

        emitter, collector = _make_emitter_and_collector()

        def handler(agent, prompt, context):
            if agent.name == "analyzer":
                raise ProviderError("HTTP 502", is_retryable=False, failure_kind="provider_error")
            return {"summary": "fb"}

        engine = WorkflowEngine(
            _failure_routing_config(), CopilotProvider(mock_handler=handler), event_emitter=emitter
        )
        assert await engine.run({}) == {"summary": "fb"}

        lifecycle = [
            (e.type, e.data.get("agent_name") or e.data.get("from_agent"))
            for e in collector.events
            if e.type in {"agent_started", "agent_failed", "agent_completed", "route_taken"}
        ]
        assert lifecycle == [
            ("agent_started", "analyzer"),
            ("agent_failed", "analyzer"),
            ("route_taken", "analyzer"),
            ("agent_started", "fallback"),
            ("agent_completed", "fallback"),
            ("route_taken", "fallback"),
        ]
        failed = collector.first("agent_failed").data
        assert failed["handled"] is True
        assert failed["error_kind"] == "provider_error"
        assert failed["on_failure"] == "fallback"
        assert collector.first("route_taken").data == {
            "from_agent": "analyzer",
            "to_agent": "fallback",
            "on_failure": True,
        }
        assert not collector.of_type("workflow_failed")
        assert collector.of_type("workflow_completed")

    @pytest.mark.asyncio
    async def test_workflow_started_topology_includes_failure_edge(self) -> None:
        engine = WorkflowEngine(_failure_routing_config(), CopilotProvider(mock_handler=None))
        data = await engine.build_workflow_started_data()
        assert {
            "from": "analyzer",
            "to": "fallback",
            "when": "on_failure",
            "on_failure": True,
        } in data["routes"]
        assert {"from": "analyzer", "to": "$end", "when": None} in data["routes"]

    def test_dry_run_plan_includes_failure_route(self) -> None:
        engine = WorkflowEngine(_failure_routing_config(), CopilotProvider(mock_handler=None))
        plan = engine.build_execution_plan()
        steps = {step.agent_name: step for step in plan.steps}
        assert "fallback" in steps  # reachable only through the failure edge
        failure = [r for r in steps["analyzer"].routes if r.get("on_failure")]
        assert failure == [
            {"to": "fallback", "when": "on_failure", "is_conditional": True, "on_failure": True}
        ]

    @pytest.mark.asyncio
    async def test_static_subworkflow_topology_includes_failure_edge(self, tmp_path) -> None:
        (tmp_path / "child.yaml").write_text(
            "workflow:\n"
            "  name: child\n"
            "  entry_point: inner\n"
            "agents:\n"
            "  - name: inner\n"
            "    prompt: work\n"
            "    on_failure: {to: inner_fallback}\n"
            "    routes: [{to: $end}]\n"
            "  - name: inner_fallback\n"
            "    prompt: recover\n"
            "    routes: [{to: $end}]\n",
            encoding="utf-8",
        )
        from conductor.config.schema import WorkflowStepDef

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="call",
                runtime=RuntimeConfig(provider="copilot"),
            ),
            agents=[
                WorkflowStepDef(name="call", workflow="child.yaml", routes=[RouteDef(to="$end")])
            ],
        )
        engine = WorkflowEngine(config, provider=None, workflow_path=tmp_path / "parent.yaml")
        data = await engine.build_workflow_started_data()
        sub = data["agents"][0]["subworkflow"]
        assert sub is not None
        assert {
            "from": "inner",
            "to": "inner_fallback",
            "when": "on_failure",
            "on_failure": True,
        } in sub["routes"]
