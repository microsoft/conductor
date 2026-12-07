"""Engine behavior of ``on_failure`` routing for sequential agents (issue #698).

A classified, terminal agent failure routes to the agent's ``on_failure``
handler instead of failing the workflow. Unclassified failures, configuration
errors, deadlines and agents without ``on_failure`` keep their existing fatal
behavior.
"""

from __future__ import annotations

import asyncio
import textwrap
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from conductor.config.schema import (
    AgentDef,
    ContextConfig,
    GateOption,
    HumanGateStepDef,
    LimitsConfig,
    OnFailureDef,
    OutputField,
    ParallelGroup,
    RetryPolicy,
    RouteDef,
    RuntimeConfig,
    SetStepDef,
    WorkflowConfig,
    WorkflowDef,
    WorkflowStepDef,
)
from conductor.engine.workflow import WorkflowEngine
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.exceptions import (
    AgentTimeoutError,
    ConfigurationError,
    InterruptError,
    MaxIterationsError,
    ProviderError,
)
from conductor.gates.interrupt import InterruptAction, InterruptResult
from conductor.providers.base import AgentOutput, AgentProvider
from conductor.providers.copilot import CopilotProvider, RetryConfig


class _Collector:
    def __init__(self) -> None:
        self.events: list[WorkflowEvent] = []

    def __call__(self, event: WorkflowEvent) -> None:
        self.events.append(event)

    def of_type(self, event_type: str) -> list[WorkflowEvent]:
        return [e for e in self.events if e.type == event_type]

    def types(self) -> list[str]:
        return [e.type for e in self.events]


def _emitter() -> tuple[WorkflowEventEmitter, _Collector]:
    emitter = WorkflowEventEmitter()
    collector = _Collector()
    emitter.subscribe(collector)
    return emitter, collector


def _config(
    *,
    analyzer_retry: RetryPolicy | None = None,
    on_failure: str | None = "fallback",
    mode: str = "accumulate",
    analyzer_routes: list[RouteDef] | None = None,
    fallback_routes: list[RouteDef] | None = None,
    fallback_input: list[str] | None = None,
    max_iterations: int = 10,
    output: dict[str, str] | None = None,
    analyzer_timeout: float | None = None,
) -> WorkflowConfig:
    return WorkflowConfig(
        workflow=WorkflowDef(
            name="failure-routing",
            entry_point="analyzer",
            runtime=RuntimeConfig(provider="copilot"),
            context=ContextConfig(mode=mode),
            limits=LimitsConfig(max_iterations=max_iterations),
        ),
        agents=[
            AgentDef(
                name="analyzer",
                model="gpt-4",
                prompt="Analyze {{ workflow.input.topic }}",
                output={"summary": OutputField(type="string")},
                retry=analyzer_retry,
                timeout_seconds=analyzer_timeout,
                on_failure=OnFailureDef(to=on_failure) if on_failure else None,
                # Evaluating this route without an output would raise; a
                # handled failure must never evaluate success routes.
                routes=analyzer_routes
                or [RouteDef(to="$end", when="{{ analyzer.output.summary != '' }}")],
            ),
            AgentDef(
                name="fallback",
                model="gpt-4",
                input=fallback_input or [],
                prompt=(
                    "Recover. {% if analyzer is defined and analyzer.error is defined %}"
                    "kind={{ analyzer.error.kind }} message={{ analyzer.error.message }}"
                    "{% endif %}"
                ),
                output={"summary": OutputField(type="string")},
                routes=fallback_routes or [RouteDef(to="$end")],
            ),
        ],
        output=output
        or {
            "summary": (
                "{{ fallback.output.summary if fallback is defined and fallback.output is defined "
                "else analyzer.output.summary }}"
            )
        },
    )


Behavior = Callable[[AgentDef, dict[str, Any]], Awaitable[AgentOutput]]


class _FakeProvider(AgentProvider, abstract=True):
    """Minimal provider whose ``execute`` delegates to a test behavior."""

    def __init__(self, behavior: Behavior) -> None:
        super().__init__()
        self._behavior = behavior

    async def execute(self, agent: AgentDef, *args: Any, **kwargs: Any) -> AgentOutput:
        return await self._behavior(agent, kwargs)

    async def validate_connection(self) -> bool:
        return True

    async def close(self) -> None:
        return None


def _copilot(handler: Callable[..., dict[str, Any]]) -> CopilotProvider:
    # No real delay between retries.
    return CopilotProvider(
        mock_handler=handler, retry_config=RetryConfig(max_attempts=3, base_delay=0, jitter=0)
    )


def _api_error(message: str = "HTTP 503 upstream unavailable") -> ProviderError:
    return ProviderError(message, status_code=503, failure_kind="provider_error")


class TestHandledFailure:
    @pytest.mark.asyncio
    async def test_exhausted_provider_failure_routes_to_handler(self) -> None:
        # Given an analyzer whose provider keeps failing with a classified API error,
        # when its retries are exhausted, then the fallback runs with the error.
        emitter, collector = _emitter()
        prompts: dict[str, str] = {}

        def handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            prompts[agent.name] = prompt
            if agent.name == "analyzer":
                raise _api_error()
            return {"summary": "from fallback"}

        provider = _copilot(handler)
        config = _config(analyzer_retry=RetryPolicy(max_attempts=2, delay_seconds=0))
        engine = WorkflowEngine(config, provider, event_emitter=emitter)

        result = await engine.run({"topic": "x"})

        assert result == {"summary": "from fallback"}
        attempts = [h for h in provider._retry_history if h["agent_name"] == "analyzer"]
        assert len(attempts) == 2
        assert "kind=provider_error" in prompts["fallback"]
        assert "HTTP 503 upstream unavailable" in prompts["fallback"]

        failed = collector.of_type("agent_failed")
        assert len(failed) == 1
        assert failed[0].data["agent_name"] == "analyzer"
        assert failed[0].data["handled"] is True
        assert failed[0].data["error_kind"] == "provider_error"
        assert failed[0].data["on_failure"] == "fallback"
        assert failed[0].data["error_type"] == "ProviderError"
        assert "elapsed" in failed[0].data

        completed = [e.data["agent_name"] for e in collector.of_type("agent_completed")]
        assert completed == ["fallback"]
        routes = [
            (e.data["from_agent"], e.data["to_agent"], e.data.get("on_failure"))
            for e in collector.of_type("route_taken")
        ]
        assert routes[0] == ("analyzer", "fallback", True)
        assert not collector.of_type("workflow_failed")
        assert collector.of_type("workflow_completed")

        assert engine.context.agent_errors["analyzer"]["kind"] == "provider_error"
        assert "analyzer" not in engine.context.agent_outputs
        assert engine.limits.get_agent_execution_count("analyzer") == 1
        assert "analyzer" not in engine._in_flight_attempts

    @pytest.mark.asyncio
    async def test_retry_success_does_not_run_handler(self) -> None:
        calls: list[str] = []

        def handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            calls.append(agent.name)
            if agent.name == "analyzer" and calls.count("analyzer") == 1:
                raise ProviderError("HTTP 503", status_code=503, failure_kind="provider_error")
            return {"summary": "ok"}

        config = _config(analyzer_retry=RetryPolicy(max_attempts=2, delay_seconds=0))
        engine = WorkflowEngine(config, _copilot(handler))

        assert await engine.run({"topic": "x"}) == {"summary": "ok"}
        assert calls == ["analyzer", "analyzer"]
        assert engine.context.agent_errors == {}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "retry",
        [
            RetryPolicy(max_attempts=1),
            # A declined retry (retry_on excludes the category) still routes.
            RetryPolicy(max_attempts=3, delay_seconds=0, retry_on=["timeout"]),
        ],
    )
    async def test_disabled_or_declined_retry_routes(self, retry: RetryPolicy) -> None:
        calls: list[str] = []

        def handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            calls.append(agent.name)
            if agent.name == "analyzer":
                raise _api_error()
            return {"summary": "fb"}

        engine = WorkflowEngine(_config(analyzer_retry=retry), _copilot(handler))
        assert await engine.run({"topic": "x"}) == {"summary": "fb"}
        assert calls == ["analyzer", "fallback"]

    @pytest.mark.asyncio
    async def test_schema_failure_routes_as_schema_error(self) -> None:
        def handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            if agent.name == "analyzer":
                return {"summary": 7}  # wrong type: the executor backstop rejects it
            return {"summary": "fb"}

        engine = WorkflowEngine(_config(), _copilot(handler))
        assert await engine.run({"topic": "x"}) == {"summary": "fb"}
        assert engine.context.agent_errors["analyzer"]["kind"] == "schema_error"

    @pytest.mark.asyncio
    async def test_parse_failure_routes_as_parse_error(self) -> None:
        async def garbage(agent: AgentDef, kwargs: dict[str, Any]) -> AgentOutput:
            if agent.name == "analyzer":
                return AgentOutput(content=None, raw_response="this is not JSON")  # type: ignore[arg-type]
            return AgentOutput(content={"summary": "fb"}, raw_response="")

        engine = WorkflowEngine(_config(), _FakeProvider(garbage))
        assert await engine.run({"topic": "x"}) == {"summary": "fb"}
        assert engine.context.agent_errors["analyzer"]["kind"] == "parse_error"

    @pytest.mark.asyncio
    async def test_end_target_builds_final_output(self) -> None:
        def handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            raise _api_error()

        config = _config(
            on_failure="$end",
            output={"status": "{{ 'failed: ' ~ analyzer.error.kind }}"},
        )
        emitter, collector = _emitter()
        engine = WorkflowEngine(config, _copilot(handler), event_emitter=emitter)
        assert await engine.run({"topic": "x"}) == {"status": "failed: provider_error"}
        assert collector.of_type("route_taken")[-1].data["to_agent"] == "$end"
        assert collector.of_type("workflow_completed")

    @pytest.mark.asyncio
    async def test_message_is_bounded(self) -> None:
        def handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            if agent.name == "analyzer":
                raise ProviderError("x" * 10_000, is_retryable=False, failure_kind="timeout")
            return {"summary": "fb"}

        engine = WorkflowEngine(_config(), _copilot(handler))
        await engine.run({"topic": "x"})
        message = engine.context.agent_errors["analyzer"]["message"]
        assert len(message) < 2100
        assert message.endswith("(truncated)")


class TestFatalFailuresUnchanged:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [
            ProviderError("opaque SDK failure", is_retryable=False),
            ProviderError("connection timeout", is_retryable=False),
            RuntimeError("boom"),
        ],
    )
    async def test_unclassified_failure_stays_fatal(self, error: Exception) -> None:
        emitter, collector = _emitter()

        def handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            raise error

        provider = CopilotProvider(
            mock_handler=handler, retry_config=RetryConfig(max_attempts=1, base_delay=0)
        )
        engine = WorkflowEngine(_config(), provider, event_emitter=emitter)
        with pytest.raises((ProviderError, RuntimeError)):
            await engine.run({"topic": "x"})

        failed = collector.of_type("agent_failed")
        assert len(failed) == 1
        assert "handled" not in failed[0].data
        assert collector.of_type("workflow_failed")
        assert not [
            e for e in collector.of_type("agent_started") if e.data["agent_name"] == "fallback"
        ]

    @pytest.mark.asyncio
    async def test_classified_failure_without_on_failure_is_unchanged(self) -> None:
        emitter, collector = _emitter()

        def handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            raise ProviderError("HTTP 400", status_code=400, failure_kind="provider_error")

        engine = WorkflowEngine(_config(on_failure=None), _copilot(handler), event_emitter=emitter)
        with pytest.raises(ProviderError):
            await engine.run({"topic": "x"})
        failed = collector.of_type("agent_failed")
        assert len(failed) == 1
        assert set(failed[0].data) == {"agent_name", "elapsed", "error_type", "message"}
        assert collector.of_type("workflow_failed")

    @pytest.mark.asyncio
    async def test_configuration_refusal_stays_fatal(self) -> None:
        # A deterministic local refusal carries no failure classification.
        async def refuse(agent: AgentDef, kwargs: dict[str, Any]) -> AgentOutput:
            raise ProviderError("model not allowed", is_retryable=False)

        engine = WorkflowEngine(_config(), _FakeProvider(refuse))
        with pytest.raises(ProviderError, match="model not allowed"):
            await engine.run({"topic": "x"})
        assert engine.context.agent_errors == {}

    @pytest.mark.asyncio
    async def test_agent_deadline_stays_fatal(self) -> None:
        async def slow(agent: AgentDef, kwargs: dict[str, Any]) -> AgentOutput:
            await asyncio.sleep(5)
            return AgentOutput(content={"summary": "late"}, raw_response="")

        engine = WorkflowEngine(_config(analyzer_timeout=1.0), _FakeProvider(slow))
        with pytest.raises(AgentTimeoutError):
            await engine.run({"topic": "x"})

    @pytest.mark.asyncio
    async def test_sealed_session_keeps_failure_fatal(self) -> None:
        def handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            raise _api_error()

        engine = WorkflowEngine(_config(), _copilot(handler))
        error = _api_error()
        agent = engine.config.agents[0]
        assert isinstance(agent, AgentDef)
        assert engine._routable_failure_kind(agent, error) == "provider_error"
        engine._execution_session.sealed = True
        assert engine._routable_failure_kind(agent, error) is None


class TestHandlers:
    @pytest.mark.asyncio
    async def test_set_step_handler_degrades_gracefully(self) -> None:
        def handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            raise _api_error()

        config = _config()
        degraded = SetStepDef(
            name="fallback",
            value="{{ 'degraded-' ~ analyzer.error.kind }}",
            routes=[RouteDef(to="$end")],
        )
        config = config.model_copy(update={"agents": [config.agents[0], degraded]})
        config = config.model_copy(update={"output": {"summary": "{{ fallback.output }}"}})
        engine = WorkflowEngine(config, _copilot(handler))
        assert await engine.run({"topic": "x"}) == {"summary": "degraded-provider_error"}

    @pytest.mark.asyncio
    async def test_human_gate_handler(self) -> None:
        def handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            raise _api_error()

        config = _config(output={"choice": "{{ fallback.output.selected }}"})
        gate = HumanGateStepDef(
            name="fallback",
            type="human_gate",
            prompt="Analyzer failed: {{ analyzer.error.message }}",
            options=[GateOption(label="Stop", value="stop", route="$end")],
        )
        config = config.model_copy(update={"agents": [config.agents[0], gate]})
        engine = WorkflowEngine(config, _copilot(handler), skip_gates=True)
        assert await engine.run({"topic": "x"}) == {"choice": "stop"}

    @pytest.mark.asyncio
    async def test_handler_failure_is_fatal(self) -> None:
        emitter, collector = _emitter()

        def handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            if agent.name == "analyzer":
                raise _api_error()
            raise ProviderError("fallback broke too", is_retryable=False)

        engine = WorkflowEngine(_config(), _copilot(handler), event_emitter=emitter)
        with pytest.raises(ProviderError, match="fallback broke too"):
            await engine.run({"topic": "x"})
        failed = collector.of_type("agent_failed")
        assert [e.data["agent_name"] for e in failed] == ["analyzer", "fallback"]
        assert failed[0].data["handled"] is True
        assert "handled" not in failed[1].data
        assert len(collector.of_type("workflow_failed")) == 1


class TestLoopsAndTransitions:
    @pytest.mark.asyncio
    async def test_failure_loop_counts_toward_max_iterations(self) -> None:
        def handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            if agent.name == "analyzer":
                raise _api_error()
            return {"summary": "retry"}

        config = _config(fallback_routes=[RouteDef(to="analyzer")], max_iterations=5)
        engine = WorkflowEngine(config, _copilot(handler), skip_gates=True)
        with pytest.raises(MaxIterationsError):
            await engine.run({"topic": "x"})
        assert engine.limits.get_agent_execution_count("analyzer") >= 2

    @pytest.mark.asyncio
    async def test_success_failure_success_transitions(self) -> None:
        visits: list[str] = []
        prompts: list[str] = []

        def handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            visits.append(agent.name)
            if agent.name == "analyzer":
                if visits.count("analyzer") == 2:
                    raise ProviderError(
                        "HTTP 400", is_retryable=False, failure_kind="provider_error"
                    )
                return {"summary": f"ok{visits.count('analyzer')}"}
            prompts.append(prompt)
            return {"summary": "fb"}

        config = _config(
            analyzer_routes=[
                RouteDef(to="$end", when="{{ analyzer.output.summary == 'ok3' }}"),
                RouteDef(to="fallback"),
            ],
            fallback_routes=[RouteDef(to="analyzer")],
            output={"summary": "{{ analyzer.output.summary }}"},
        )
        engine = WorkflowEngine(config, _copilot(handler))
        result = await engine.run({"topic": "x"})

        assert result == {"summary": "ok3"}
        assert visits == ["analyzer", "fallback", "analyzer", "fallback", "analyzer"]
        # First fallback visit follows a success (no error), second follows the failure.
        assert "kind=" not in prompts[0]
        assert "kind=provider_error message=HTTP 400" in prompts[1]
        # The final success clears the stale error.
        assert engine.context.agent_errors == {}
        assert engine.context.agent_outputs["analyzer"] == {"summary": "ok3"}


class TestRuntimeRefusals:
    @pytest.mark.asyncio
    async def test_model_copied_parallel_member_handler_is_refused(self) -> None:
        provider = _copilot(lambda a, p, c: {"summary": "x"})
        base = _config(on_failure=None)
        member = base.agents[1].model_copy(update={"on_failure": OnFailureDef(to="analyzer")})
        config = base.model_copy(
            update={
                "agents": [base.agents[0], member],
                "parallel": [ParallelGroup(name="group", agents=["analyzer", "fallback"])],
            }
        )
        engine = WorkflowEngine(config, provider)
        with pytest.raises(ConfigurationError, match="parallel group"):
            await engine.run({"topic": "x"})
        assert provider._call_history == []

    @pytest.mark.asyncio
    async def test_model_copied_unknown_target_is_refused(self) -> None:
        provider = _copilot(lambda a, p, c: {"summary": "x"})
        base = _config()
        analyzer = base.agents[0].model_copy(
            update={"on_failure": OnFailureDef.model_construct(to="missing")}
        )
        config = base.model_copy(update={"agents": [analyzer, base.agents[1]]})
        engine = WorkflowEngine(config, provider)
        with pytest.raises(ConfigurationError, match="unknown"):
            await engine.run({"topic": "x"})
        assert provider._call_history == []

    @pytest.mark.asyncio
    async def test_parallel_dispatch_refuses_member_handler(self) -> None:
        base = _config(on_failure=None)
        member = base.agents[1].model_copy(update={"on_failure": OnFailureDef(to="analyzer")})
        config = base.model_copy(
            update={
                "agents": [base.agents[0], member],
                "parallel": [ParallelGroup(name="group", agents=["analyzer", "fallback"])],
            }
        )
        engine = WorkflowEngine(config, _copilot(lambda a, p, c: {"summary": "x"}))
        with pytest.raises(ConfigurationError, match="cannot declare on_failure"):
            await engine._execute_parallel_group(config.parallel[0])


class TestInterrupts:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("decision", ["resume", "kill"])
    async def test_dashboard_pause_racing_failure_waits_before_handler(self, decision: str) -> None:
        interrupt = asyncio.Event()
        paused = asyncio.Event()
        dashboard = SimpleNamespace(
            has_connections=lambda: True,
            resume_event=asyncio.Event(),
            kill_event=asyncio.Event(),
            disconnect_event=asyncio.Event(),
        )
        emitter, collector = _emitter()
        emitter.subscribe(lambda event: paused.set() if event.type == "agent_paused" else None)
        calls: list[str] = []

        async def racing(agent: AgentDef, kwargs: dict[str, Any]) -> AgentOutput:
            calls.append(agent.name)
            if agent.name == "analyzer":
                interrupt.set()
                raise _api_error()
            assert not interrupt.is_set()
            return AgentOutput(content={"summary": "fb"}, raw_response="")

        engine = WorkflowEngine(
            _config(),
            _FakeProvider(racing),
            interrupt_event=interrupt,
            web_dashboard=dashboard,  # type: ignore[arg-type]
            event_emitter=emitter,
        )
        task = asyncio.create_task(engine.run({"topic": "x"}))
        try:
            await asyncio.wait_for(paused.wait(), timeout=5)
            assert calls == ["analyzer"]
            assert not task.done()
            assert engine._current_agent_name == "fallback"
            assert engine.context.agent_errors["analyzer"]["kind"] == "provider_error"
            assert engine.limits.get_agent_execution_count("analyzer") == 1
            assert "analyzer" not in engine._in_flight_attempts
            assert collector.of_type("agent_paused")[0].data["agent_name"] == "fallback"

            if decision == "resume":
                dashboard.resume_event.set()
                assert await asyncio.wait_for(task, timeout=5) == {"summary": "fb"}
                assert calls == ["analyzer", "fallback"]
                assert len(collector.of_type("agent_resumed")) == 1
            else:
                dashboard.kill_event.set()
                with pytest.raises(InterruptError):
                    await asyncio.wait_for(task, timeout=5)
                assert calls == ["analyzer"]
                assert not collector.of_type("agent_resumed")
                assert engine._current_agent_name == "fallback"
            assert len(collector.of_type("agent_failed")) == 1
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("target", ["fallback", "$end"])
    async def test_dashboard_guidance_followup_failure_routes(self, target: str) -> None:
        interrupt = asyncio.Event()
        paused = asyncio.Event()
        dashboard = SimpleNamespace(
            has_connections=lambda: True,
            resume_event=asyncio.Event(),
            kill_event=asyncio.Event(),
            disconnect_event=asyncio.Event(),
        )
        emitter, collector = _emitter()
        emitter.subscribe(lambda event: paused.set() if event.type == "agent_paused" else None)
        calls: list[str] = []

        async def execute(agent: AgentDef, *args: Any, **kwargs: Any) -> AgentOutput:
            calls.append(agent.name)
            if agent.name == "analyzer":
                interrupt.set()
                return AgentOutput(content={"summary": "half"}, raw_response="", partial=True)
            assert not interrupt.is_set()
            return AgentOutput(content={"summary": "fb"}, raw_response="")

        provider = _copilot(lambda a, p, c: {"summary": "unused"})
        provider._interrupted_session = object()  # type: ignore[assignment]
        config = _config(
            on_failure=target,
            output={"kind": "{{ analyzer.error.kind }}"},
        )
        engine = WorkflowEngine(
            config,
            provider,
            interrupt_event=interrupt,
            web_dashboard=dashboard,  # type: ignore[arg-type]
            event_emitter=emitter,
        )
        with (
            patch.object(provider, "execute", side_effect=execute),
            patch.object(
                provider, "send_followup", new=AsyncMock(side_effect=_api_error())
            ) as send,
        ):
            task = asyncio.create_task(engine.run({"topic": "x"}))
            try:
                await asyncio.wait_for(paused.wait(), timeout=5)
                assert calls == ["analyzer"]
                engine.submit_guidance("be brief")
                assert await asyncio.wait_for(task, timeout=5) == {"kind": "provider_error"}
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        send.assert_awaited_once()
        assert send.call_args.args[1] == "be brief"
        assert calls == (["analyzer", "fallback"] if target == "fallback" else ["analyzer"])
        failed = collector.of_type("agent_failed")
        assert len(failed) == 1
        assert failed[0].data["handled"] is True
        assert failed[0].data["on_failure"] == target
        assert engine.limits.get_agent_execution_count("analyzer") == 1
        assert "analyzer" not in engine._in_flight_attempts
        assert "analyzer" not in engine.context.agent_outputs
        assert not collector.of_type("workflow_failed")
        assert [e.data["agent_name"] for e in collector.of_type("agent_completed")] == (
            ["fallback"] if target == "fallback" else []
        )
        assert len(collector.of_type("guidance_applied")) == 1

    @pytest.mark.asyncio
    async def test_racing_pause_is_handled_before_the_handler_starts(self) -> None:
        interrupt = asyncio.Event()
        seen: dict[str, bool] = {}

        async def racing(agent: AgentDef, kwargs: dict[str, Any]) -> AgentOutput:
            signal = kwargs.get("interrupt_signal")
            seen[agent.name] = bool(signal is not None and signal.is_set())
            if agent.name == "analyzer":
                interrupt.set()  # the user pauses while the call fails
                raise _api_error()
            return AgentOutput(content={"summary": "fb"}, raw_response="")

        engine = WorkflowEngine(_config(), _FakeProvider(racing), interrupt_event=interrupt)
        cont = InterruptResult(action=InterruptAction.CONTINUE)
        with patch.object(
            engine._interrupt_handler, "handle_interrupt", return_value=cont
        ) as handle:
            assert await engine.run({"topic": "x"}) == {"summary": "fb"}
        handle.assert_called_once()
        assert handle.call_args.kwargs["current_agent"] == "fallback"
        assert seen == {"analyzer": False, "fallback": False}

    @pytest.mark.asyncio
    async def test_interactive_reexecution_failure_routes(self) -> None:
        interrupt = asyncio.Event()
        calls: list[str] = []

        async def partial_then_fail(agent: AgentDef, kwargs: dict[str, Any]) -> AgentOutput:
            calls.append(agent.name)
            if agent.name == "analyzer" and calls.count("analyzer") == 1:
                return AgentOutput(content={"summary": "half"}, raw_response="", partial=True)
            if agent.name == "analyzer":
                raise _api_error()
            return AgentOutput(content={"summary": "fb"}, raw_response="")

        engine = WorkflowEngine(
            _config(), _FakeProvider(partial_then_fail), interrupt_event=interrupt
        )
        guidance = InterruptResult(action=InterruptAction.CONTINUE, guidance="be brief")
        with patch.object(engine._interrupt_handler, "handle_interrupt", return_value=guidance):
            assert await engine.run({"topic": "x"}) == {"summary": "fb"}
        assert calls == ["analyzer", "analyzer", "fallback"]
        assert engine.context.agent_errors["analyzer"]["kind"] == "provider_error"


class TestSubworkflows:
    @pytest.mark.asyncio
    async def test_child_agent_handles_its_own_failure(self, tmp_path: Path) -> None:
        # Given a child workflow whose agent declares on_failure, when it fails,
        # then the child's handler runs and the parent completes normally.
        (tmp_path / "child.yaml").write_text(
            textwrap.dedent(
                """\
                workflow:
                  name: child
                  entry_point: inner
                  runtime:
                    provider: copilot
                  limits:
                    max_iterations: 5
                agents:
                  - name: inner
                    prompt: "Do inner work"
                    output:
                      result: {type: string}
                    on_failure:
                      to: inner_fallback
                    routes:
                      - to: "$end"
                  - name: inner_fallback
                    prompt: "Recover from {{ inner.error.kind }}"
                    output:
                      result: {type: string}
                    routes:
                      - to: "$end"
                output:
                  result: "{{ inner_fallback.output.result }}"
                """
            ),
            encoding="utf-8",
        )
        parent_path = tmp_path / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parent",
                entry_point="call",
                runtime=RuntimeConfig(provider="copilot"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                WorkflowStepDef(name="call", workflow="child.yaml", routes=[RouteDef(to="$end")])
            ],
            output={"result": "{{ call.output.result }}"},
        )
        prompts: list[str] = []

        def handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            if agent.name == "inner":
                raise _api_error()
            prompts.append(prompt)
            return {"result": "recovered"}

        engine = WorkflowEngine(config, _copilot(handler), workflow_path=parent_path)
        assert await engine.run({}) == {"result": "recovered"}
        assert prompts == ["Recover from provider_error"]

    @pytest.mark.asyncio
    async def test_child_failure_without_handler_still_fails_parent(self, tmp_path: Path) -> None:
        (tmp_path / "child.yaml").write_text(
            textwrap.dedent(
                """\
                workflow:
                  name: child
                  entry_point: inner
                  runtime:
                    provider: copilot
                agents:
                  - name: inner
                    prompt: "Do inner work"
                    routes:
                      - to: "$end"
                """
            ),
            encoding="utf-8",
        )
        parent_path = tmp_path / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")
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

        def handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            raise _api_error()

        engine = WorkflowEngine(config, _copilot(handler), workflow_path=parent_path)
        with pytest.raises(ProviderError):
            await engine.run({})
