"""Engine coverage for ``type: decision`` steps (issue #682).

Drives the real :class:`WorkflowEngine` loop with a scripted decision provider
(a :class:`CopilotProvider` whose decision RPC is replaced) — no Copilot
process, credentials or network.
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

from conductor.config import load_config, load_config_string
from conductor.engine.checkpoint import CheckpointManager
from conductor.engine.context import WorkflowContext
from conductor.engine.limits import LimitEnforcer
from conductor.engine.workflow import WorkflowEngine
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.exceptions import (
    BudgetExceededError,
    ConfigurationError,
    ExecutionError,
    InterruptError,
    ProviderError,
    TemplateError,
)
from conductor.exceptions import (
    TimeoutError as ConductorTimeoutError,
)
from conductor.gates.interrupt import InterruptAction, InterruptResult
from conductor.providers.base import AgentOutput, AgentProvider
from conductor.providers.copilot import CopilotProvider
from conductor.providers.copilot_decisions import (
    DecisionOutcome,
    PreparedDecision,
    decision_failure,
)
from conductor.providers.registry import ProviderRegistry

USAGE = {
    "input_tokens": 1_000_000,
    "output_tokens": 1_000_000,
    "cached_input_tokens": None,
    "cache_write_tokens": None,
    "reasoning_tokens": None,
}

Script = Callable[[PreparedDecision], DecisionOutcome | Awaitable[DecisionOutcome]]


def answered(request: PreparedDecision, probability: float = 0.9) -> DecisionOutcome:
    """Answer every boolean question with ``probability``."""
    return DecisionOutcome(
        ok=True,
        error_kind=None,
        model="dm-1",
        answers={
            q.name: {"kind": "boolean", "probability": probability} for q in request.questions
        },
        usage=dict(USAGE),
    )


class DecisionFake(CopilotProvider, abstract=True):
    """Copilot provider whose decision RPC is scripted; agents use the mock handler."""

    def __init__(self, script: Script | None = None, **kwargs: Any) -> None:
        kwargs.setdefault("mock_handler", lambda agent, prompt, ctx: {"result": agent.name})
        super().__init__(**kwargs)
        self.script = script or answered
        self.requests: list[PreparedDecision] = []
        self.agent_prompts: list[str] = []

    async def ask_decisions(self, request: PreparedDecision) -> DecisionOutcome:
        self.requests.append(request)
        result = self.script(request)
        if asyncio.iscoroutine(result):
            result = await result
        return result  # type: ignore[return-value]


class OtherProvider(AgentProvider, abstract=True):
    """A non-Copilot provider used by fallback agents."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def execute(self, agent: Any, context: Any, rendered_prompt: str, **_: Any) -> Any:
        self.calls.append(agent.name)
        return AgentOutput(
            content={"result": f"{agent.name} via other"},
            raw_response="",
            model="other-model",
            input_tokens=1,
            output_tokens=1,
        )

    async def validate_connection(self) -> bool:
        return True

    async def close(self) -> None:
        return None


def _config(body: str):
    return load_config_string(textwrap.dedent(body))


def _collect(emitter: WorkflowEventEmitter) -> list[WorkflowEvent]:
    events: list[WorkflowEvent] = []
    emitter.subscribe(events.append)
    return events


def _registry_with(
    config: Any, providers: dict[str, AgentProvider]
) -> tuple[ProviderRegistry, Any]:
    registry = ProviderRegistry(config)

    async def create(**kwargs: Any) -> AgentProvider:
        return providers[kwargs["provider_type"]]

    patcher = patch("conductor.providers.registry.create_provider", side_effect=create)
    return registry, patcher


TRIAGE = """
workflow:
  name: triage
  entry_point: triage
  runtime:
    provider: copilot
  input:
    ticket: {type: string}
agents:
  - name: triage
    type: decision
    context: "Ticket: {{ workflow.input.ticket }}"
    questions:
      urgent:
        kind: boolean
        instructions: Is this urgent?
    routes:
      - to: page
        when: "{{ output.ok and output.urgent.probability >= 0.7 }}"
      - to: fallback
        when: "{{ not output.ok }}"
      - to: queue
  - name: page
    type: set
    value: paged
    routes: [{to: $end}]
  - name: queue
    type: set
    value: queued
    routes: [{to: $end}]
  - name: fallback
    provider: claude
    model: other-model
    prompt: "Classify {{ workflow.input.ticket }} ({{ triage.output.error_kind }})"
    routes: [{to: $end}]
output:
  page: "{{ page.output if page is defined else '' }}"
  queue: "{{ queue.output if queue is defined else '' }}"
  fallback: "{{ fallback.output.result if fallback is defined else '' }}"
  kind: "{{ triage.output.error_kind }}"
"""


class TestSequential:
    @pytest.mark.parametrize(
        ("probability", "expected"), [(0.9, "page"), (0.7, "page"), (0.2, "queue")]
    )
    async def test_threshold_routing(self, probability: float, expected: str) -> None:
        provider = DecisionFake(lambda r: answered(r, probability))
        engine = WorkflowEngine(_config(TRIAGE), provider)
        result = await engine.run({"ticket": "checkout down"})
        assert result[expected]
        assert provider.requests[0].context == "Ticket: checkout down"
        assert provider.requests[0].model is None
        stored = engine.context.agent_outputs["triage"]
        assert stored["ok"] is True
        assert stored["urgent"] == {"kind": "boolean", "probability": probability}

    @pytest.mark.parametrize("kind", ["notEnabled", "unsupported", "noModel", "timeout"])
    async def test_operational_failure_routes_to_other_provider_fallback(self, kind: str) -> None:
        config = _config(TRIAGE)
        decisions = DecisionFake(lambda r: decision_failure(r, kind))
        other = OtherProvider()
        registry, patcher = _registry_with(config, {"copilot": decisions, "claude": other})
        with patcher:
            engine = WorkflowEngine(config, registry=registry)
            result = await engine.run({"ticket": "t"})
        assert result["fallback"] == "fallback via other"
        assert result["kind"] == kind
        assert other.calls == ["fallback"]
        stored = engine.context.agent_outputs["triage"]
        assert stored["ok"] is False and stored["error"]
        assert stored["usage"] is None and "urgent" not in stored

    async def test_partial_refusal_routes_to_fallback_and_keeps_answers(self) -> None:
        config = _config(
            TRIAGE.replace(
                "    routes:\n      - to: page",
                "      spam: {kind: boolean, instructions: Spam?}\n    routes:\n      - to: page",
                1,
            )
        )

        def refuse_spam(request: PreparedDecision) -> DecisionOutcome:
            answers = {
                "urgent": {"kind": "boolean", "probability": 0.95},
                "spam": {"kind": "refused"},
            }
            return decision_failure(
                request, "refused", model="dm-1", usage=dict(USAGE), answers=answers
            )

        decisions = DecisionFake(refuse_spam)
        other = OtherProvider()
        registry, patcher = _registry_with(config, {"copilot": decisions, "claude": other})
        with patcher:
            engine = WorkflowEngine(config, registry=registry)
            result = await engine.run({"ticket": "t"})
        assert result["fallback"] and not result["page"]
        stored = engine.context.agent_outputs["triage"]
        assert stored["urgent"]["probability"] == 0.95
        assert stored["spam"] == {"kind": "refused"}
        # The refused response's usage is still recorded, once.
        rows = [
            row for row in engine.usage_tracker.get_summary().agents if row.agent_name == "triage"
        ]
        assert len(rows) == 1 and rows[0].input_tokens == 1_000_000

    async def test_lifecycle_events_ok_false_completes_normally(self) -> None:
        emitter = WorkflowEventEmitter()
        events = _collect(emitter)
        provider = DecisionFake(lambda r: decision_failure(r, "notEnabled"))
        config = _config(TRIAGE.replace("provider: claude\n    model: other-model\n    ", "", 1))
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        await engine.run({"ticket": "t"})

        started = [
            e for e in events if e.type == "agent_started" and e.data["agent_name"] == "triage"
        ]
        completed = [
            e for e in events if e.type == "agent_completed" and e.data["agent_name"] == "triage"
        ]
        assert started[0].data["agent_type"] == "decision"
        assert started[0].data["provider"] == "copilot"
        assert started[0].data["context_window_max"] is None
        assert completed[0].data["agent_type"] == "decision"
        assert completed[0].data["ok"] is False
        assert completed[0].data["error_kind"] == "notEnabled"
        assert completed[0].data["output"]["ok"] is False
        assert completed[0].data["cost_usd"] is None
        assert not [e for e in events if e.type == "agent_failed"]
        assert [e for e in events if e.type == "workflow_completed"]

    async def test_template_error_fails_step_not_routable(self) -> None:
        emitter = WorkflowEventEmitter()
        events = _collect(emitter)
        provider = DecisionFake()
        config = _config(TRIAGE.replace('{{ workflow.input.ticket }}"', '{{ missing.field }}"', 1))
        engine = WorkflowEngine(config, provider, event_emitter=emitter)
        with pytest.raises(TemplateError):
            await engine.run({"ticket": "t"})
        assert provider.requests == []
        failed = [e for e in events if e.type == "agent_failed"]
        assert failed and failed[0].data["agent_type"] == "decision"

    async def test_provider_acquisition_failure_is_routable(self) -> None:
        config = _config(TRIAGE)
        other = OtherProvider()
        registry = ProviderRegistry(config)

        async def create(**kwargs: Any) -> AgentProvider:
            if kwargs["provider_type"] == "copilot":
                raise ProviderError("Copilot CLI is not installed")
            return other

        with patch("conductor.providers.registry.create_provider", side_effect=create):
            engine = WorkflowEngine(config, registry=registry)
            result = await engine.run({"ticket": "t"})
        assert result["kind"] == "unavailable"
        assert "not installed" in engine.context.agent_outputs["triage"]["error"]
        assert result["fallback"]


class TestEligibility:
    async def test_non_copilot_root_rejected_via_registry_without_instantiation(self) -> None:
        config = _config(TRIAGE.replace("provider: copilot", "provider: claude", 1))
        registry = ProviderRegistry(config)
        with patch(
            "conductor.providers.registry.create_provider",
            side_effect=AssertionError("must not instantiate"),
        ):
            engine = WorkflowEngine(config, registry=registry)
            with pytest.raises(ConfigurationError, match="root provider to be Copilot"):
                await engine.run({"ticket": "t"})

    async def test_non_copilot_direct_provider_rejected(self) -> None:
        engine = WorkflowEngine(_config(TRIAGE), OtherProvider())
        with pytest.raises(ConfigurationError, match="cannot run decision models"):
            await engine.run({"ticket": "t"})

    async def test_cli_override_of_root_is_effective(self) -> None:
        # The CLI --provider override replaces runtime.provider before the
        # registry is built; the registry root is what decisions check.
        config = _config(TRIAGE)
        config.workflow.runtime.provider = config.workflow.runtime.provider.model_copy(
            update={"name": "openai"}
        )
        registry = ProviderRegistry(config)
        engine = WorkflowEngine(config, registry=registry)
        with pytest.raises(ConfigurationError, match="'openai'"):
            await engine.run({"ticket": "t"})

    async def test_byok_root_rejected_before_dispatch(self) -> None:
        config = _config(
            TRIAGE.replace(
                "provider: copilot",
                "provider:\n      name: copilot\n      base_url: http://localhost:1/v1",
                1,
            )
        )
        registry = ProviderRegistry(config)
        with patch(
            "conductor.providers.registry.create_provider",
            side_effect=AssertionError("must not instantiate"),
        ):
            engine = WorkflowEngine(config, registry=registry)
            with pytest.raises(ConfigurationError, match="BYOK"):
                await engine.run({"ticket": "t"})

    async def test_resume_enforces_eligibility(self) -> None:
        config = _config(TRIAGE.replace("provider: copilot", "provider: claude", 1))
        engine = WorkflowEngine(config, registry=ProviderRegistry(config))
        engine.context.set_workflow_inputs({"ticket": "t"})
        with pytest.raises(ConfigurationError, match="root provider to be Copilot"):
            await engine.resume("triage")

    async def test_subworkflow_inherits_copilot_root(self, tmp_path: Path) -> None:
        (tmp_path / "child.yaml").write_text(
            textwrap.dedent(
                """
                workflow:
                  name: child
                  entry_point: classify
                  runtime: {provider: claude}
                agents:
                  - name: classify
                    type: decision
                    context: child text
                    questions:
                      urgent: {kind: boolean, instructions: "Urgent?"}
                    routes: [{to: $end}]
                output:
                  ok: "{{ classify.output.ok }}"
                """
            )
        )
        parent = tmp_path / "parent.yaml"
        parent.write_text(
            textwrap.dedent(
                """
                workflow:
                  name: parent
                  entry_point: sub
                  runtime: {provider: copilot}
                agents:
                  - name: sub
                    type: workflow
                    workflow: ./child.yaml
                    routes: [{to: $end}]
                output:
                  ok: "{{ sub.output.ok }}"
                """
            )
        )
        config = load_config(parent)
        decisions = DecisionFake()
        registry, patcher = _registry_with(config, {"copilot": decisions})
        with patcher:
            engine = WorkflowEngine(config, registry=registry, workflow_path=parent)
            result = await engine.run({})
        assert result["ok"] in (True, "True")
        assert [r.context for r in decisions.requests] == ["child text"]


class TestContextModes:
    BODY = """
    workflow:
      name: modes
      entry_point: read
      context: {{mode: {mode}}}
      input:
        ticket: {{type: string}}
    agents:
      - name: read
        type: set
        values:
          title: "Title {{{{ workflow.input.ticket }}}}"
        routes: [{{to: triage}}]
      - name: triage
        type: decision
        {input}
        context: "{{{{ read.output.title }}}} / {{{{ workflow.input.ticket }}}}"
        questions:
          urgent: {{kind: boolean, instructions: "Urgent?"}}
        routes: [{{to: $end}}]
    """

    @pytest.mark.parametrize(
        ("mode", "input_decl"),
        [("accumulate", ""), ("last_only", ""), ("explicit", "input: [read.output.title]")],
    )
    async def test_modes_render_declared_context(self, mode: str, input_decl: str) -> None:
        provider = DecisionFake()
        config = _config(self.BODY.format(mode=mode, input=input_decl))
        engine = WorkflowEngine(config, provider)
        await engine.run({"ticket": "T1"})
        assert provider.requests[0].context == "Title T1 / T1"

    async def test_explicit_mode_undeclared_output_raises(self) -> None:
        provider = DecisionFake()
        config = _config(self.BODY.format(mode="explicit", input=""))
        engine = WorkflowEngine(config, provider)
        with pytest.raises(TemplateError):
            await engine.run({"ticket": "T1"})
        assert provider.requests == []


PARALLEL = """
workflow:
  name: par
  entry_point: pg
  input:
    ticket: {type: string}
agents:
  - name: tag
    type: set
    value: tagged
  - name: judge
    type: decision
    context: "{{ workflow.input.ticket }}"
    questions:
      urgent: {kind: boolean, instructions: "Urgent?"}
parallel:
  - name: pg
    agents: [tag, judge]
    failure_mode: fail_fast
    routes: [{to: $end}]
output:
  ok: "{{ pg.outputs.judge.ok }}"
  kind: "{{ pg.outputs.judge.error_kind }}"
"""


class TestParallel:
    async def test_decision_member(self) -> None:
        emitter = WorkflowEventEmitter()
        events = _collect(emitter)
        provider = DecisionFake()
        engine = WorkflowEngine(_config(PARALLEL), provider, event_emitter=emitter)
        await engine.run({"ticket": "t"})
        outputs = engine.context.agent_outputs["pg"]["outputs"]
        assert outputs["tag"] == "tagged"
        assert outputs["judge"]["urgent"]["probability"] == 0.9
        started = [e for e in events if e.type == "parallel_agent_started"]
        completed = [
            e
            for e in events
            if e.type == "parallel_agent_completed" and e.data["agent_name"] == "judge"
        ]
        assert started[0].data["agent_type"] == "decision"
        assert completed[0].data["agent_type"] == "decision"
        assert completed[0].data["model"] == "dm-1"
        assert completed[0].data["tokens"] == 2_000_000

    async def test_ok_false_member_is_not_a_group_failure(self) -> None:
        provider = DecisionFake(lambda r: decision_failure(r, "rateLimited"))
        engine = WorkflowEngine(_config(PARALLEL), provider)
        result = await engine.run({"ticket": "t"})
        assert result["kind"] == "rateLimited"
        assert engine.context.agent_outputs["pg"]["errors"] == {}

    async def test_template_error_is_a_member_failure(self) -> None:
        provider = DecisionFake()
        config = _config(PARALLEL.replace("{{ workflow.input.ticket }}", "{{ nope }}", 1))
        engine = WorkflowEngine(config, provider)
        with pytest.raises((ExecutionError, TemplateError)):
            await engine.run({"ticket": "t"})


FOR_EACH = """
workflow:
  name: batch
  entry_point: classify
  input:
    tickets: {{type: array}}
agents: []
for_each:
  - name: classify
    type: for_each
    source: workflow.input.tickets
    as: ticket
    max_concurrent: 2
    failure_mode: {failure_mode}
    {key_by}
    agent:
      name: judge
      type: decision
      context: "{{{{ ticket | tojson }}}}"
      questions:
        spam: {{kind: boolean, instructions: "Spam?"}}
    routes: [{{to: $end}}]
"""


class TestForEach:
    async def test_ordered_results_one_request_per_item(self) -> None:
        in_flight = 0
        peak = 0
        first_started = asyncio.Event()
        second_finished = asyncio.Event()
        completion_order: list[int] = []

        async def script(request: PreparedDecision) -> DecisionOutcome:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            n = request.context["n"]
            if n == 0:
                first_started.set()
                await second_finished.wait()
            elif n == 1:
                await first_started.wait()
                second_finished.set()
            completion_order.append(n)
            in_flight -= 1
            return answered(request, 0.1 * n)

        provider = DecisionFake(script)
        config = _config(FOR_EACH.format(failure_mode="fail_fast", key_by=""))
        engine = WorkflowEngine(config, provider)
        tickets = [{"n": i} for i in range(5)]
        await asyncio.wait_for(engine.run({"tickets": tickets}), timeout=2)

        outputs = engine.context.agent_outputs["classify"]["outputs"]
        assert [o["spam"]["probability"] for o in outputs] == pytest.approx(
            [0.0, 0.1, 0.2, 0.3, 0.4]
        )
        assert len(provider.requests) == 5
        assert all(r.context_kind == "json" for r in provider.requests)
        assert all(len(r.questions) == 1 for r in provider.requests)
        assert peak == 2
        assert completion_order.index(1) < completion_order.index(0)
        labels = sorted(row.agent_name for row in engine.usage_tracker.get_summary().agents)
        assert labels == [f"classify[{i}]" for i in range(5)]

    async def test_keyed_results(self) -> None:
        provider = DecisionFake()
        config = _config(FOR_EACH.format(failure_mode="fail_fast", key_by="key_by: id"))
        engine = WorkflowEngine(config, provider)
        await engine.run({"tickets": [{"id": "a"}, {"id": "b"}]})
        outputs = engine.context.agent_outputs["classify"]["outputs"]
        assert set(outputs) == {"a", "b"}
        assert outputs["a"]["ok"] is True

    async def test_empty_batch(self) -> None:
        provider = DecisionFake()
        config = _config(FOR_EACH.format(failure_mode="fail_fast", key_by=""))
        engine = WorkflowEngine(config, provider)
        await engine.run({"tickets": []})
        assert engine.context.agent_outputs["classify"]["outputs"] == []
        assert provider.requests == []

    async def test_ok_false_items_are_results_not_errors(self) -> None:
        def script(request: PreparedDecision) -> DecisionOutcome:
            if request.context["n"] == 1:
                return decision_failure(request, "timeout")
            return answered(request)

        provider = DecisionFake(script)
        config = _config(FOR_EACH.format(failure_mode="all_or_nothing", key_by=""))
        engine = WorkflowEngine(config, provider)
        await engine.run({"tickets": [{"n": 0}, {"n": 1}, {"n": 2}]})
        group = engine.context.agent_outputs["classify"]
        assert group["errors"] == {}
        assert [o["ok"] for o in group["outputs"]] == [True, False, True]

    async def test_item_template_error_respects_failure_mode(self) -> None:
        provider = DecisionFake()
        body = FOR_EACH.replace("{{{{ ticket | tojson }}}}", "{{{{ ticket.text }}}}")
        config = _config(body.format(failure_mode="continue_on_error", key_by=""))
        engine = WorkflowEngine(config, provider)
        await engine.run({"tickets": [{"text": "ok"}, {"other": 1}]})
        group = engine.context.agent_outputs["classify"]
        assert len(group["outputs"]) == 1
        assert list(group["errors"]) == ["1"]

        config = _config(body.format(failure_mode="fail_fast", key_by=""))
        engine = WorkflowEngine(config, DecisionFake())
        with pytest.raises((ExecutionError, TemplateError)):
            await engine.run({"tickets": [{"other": 1}]})

    async def test_direct_engine_guard_accepts_inline_decision(self) -> None:
        # The upfront inline-type guard admits decisions even before items run.
        provider = DecisionFake()
        config = _config(FOR_EACH.format(failure_mode="fail_fast", key_by=""))
        engine = WorkflowEngine(config, provider)
        await engine.run({"tickets": [{"n": 0}]})
        assert len(provider.requests) == 1


class TestAccounting:
    @pytest.mark.parametrize("refused", [False, True])
    @pytest.mark.parametrize("mode", ["enforce", "audit"])
    async def test_decision_usage_obeys_budget(self, refused: bool, mode: str) -> None:
        config = _config(
            TRIAGE.replace(
                "  runtime:",
                f"  limits: {{budget_usd: 1.0, budget_mode: {mode}}}\n"
                "  cost:\n"
                "    pricing:\n"
                "      dm-1: {input_per_mtok: 1.0, output_per_mtok: 2.0}\n"
                "  runtime:",
                1,
            ).replace("      - to: fallback", "      - to: page", 1)
        )

        def script(request: PreparedDecision) -> DecisionOutcome:
            if refused:
                return decision_failure(
                    request,
                    "refused",
                    model="dm-1",
                    usage=dict(USAGE),
                    answers={"urgent": {"kind": "refused"}},
                )
            return answered(request)

        emitter = WorkflowEventEmitter()
        events = _collect(emitter)
        engine = WorkflowEngine(config, DecisionFake(script), event_emitter=emitter)
        if mode == "enforce":
            with pytest.raises(BudgetExceededError) as raised:
                await engine.run({"ticket": "t"})
            assert raised.value.spent_usd == pytest.approx(3.0)
            assert "page" not in engine.context.agent_outputs
            assert not [event for event in events if event.type == "route_taken"]
        else:
            result = await engine.run({"ticket": "t"})
            assert result["page"] == "paged"
        assert engine.context.agent_outputs["triage"]["ok"] is not refused
        summary = engine.usage_tracker.get_summary()
        assert summary.total_cost_usd == pytest.approx(3.0)
        assert summary.execution_count == 1
        exceeded = [event for event in events if event.type == "budget_exceeded"]
        assert len(exceeded) == 1
        assert exceeded[0].data["spent_usd"] == pytest.approx(3.0)
        assert exceeded[0].data["budget_mode"] == mode

    async def test_usage_recorded_once_and_priced_by_override(self) -> None:
        config = _config(
            TRIAGE.replace(
                "  input:\n    ticket: {type: string}\n",
                "  input:\n    ticket: {type: string}\n"
                "  cost:\n    pricing:\n      dm-1: {input_per_mtok: 1.0, output_per_mtok: 2.0}\n",
                1,
            )
        )
        emitter = WorkflowEventEmitter()
        events = _collect(emitter)
        engine = WorkflowEngine(config, DecisionFake(), event_emitter=emitter)
        await engine.run({"ticket": "t"})
        summary = engine.usage_tracker.get_summary()
        rows = [row for row in summary.agents if row.agent_name == "triage"]
        assert len(rows) == 1
        assert rows[0].cost_usd == pytest.approx(3.0)
        completed = next(
            e for e in events if e.type == "agent_completed" and e.data["agent_name"] == "triage"
        )
        assert completed.data["cost_usd"] == pytest.approx(3.0)
        assert completed.data["input_tokens"] == 1_000_000

    async def test_unpriced_usage_stays_unpriced(self) -> None:
        engine = WorkflowEngine(_config(TRIAGE), DecisionFake())
        await engine.run({"ticket": "t"})
        summary = engine.usage_tracker.get_summary()
        assert summary.has_unpriced
        assert [row.agent_name for row in summary.unpriced_agents] == ["triage"]

    async def test_no_reported_usage_records_nothing(self) -> None:
        def no_usage(request: PreparedDecision) -> DecisionOutcome:
            outcome = answered(request)
            outcome.usage = None
            return outcome

        engine = WorkflowEngine(_config(TRIAGE), DecisionFake(no_usage))
        await engine.run({"ticket": "t"})
        assert [
            r for r in engine.usage_tracker.get_summary().agents if r.agent_name == "triage"
        ] == []
        assert engine.context.agent_outputs["triage"]["usage"] is None

    async def test_no_context_window_lookup(self) -> None:
        provider = DecisionFake()
        lookup = AsyncMock(return_value=100_000)
        provider.get_max_prompt_tokens = lookup  # type: ignore[method-assign]
        config = _config(
            TRIAGE.replace("    type: decision", "    type: decision\n    model: dm-1", 1)
        )
        engine = WorkflowEngine(config, provider)
        await engine.run({"ticket": "t"})
        assert provider.requests[0].model == "dm-1"
        lookup.assert_not_awaited()


class TestCancellationAndTimeouts:
    @pytest.mark.parametrize("phase", ["acquisition", "inference"])
    @pytest.mark.parametrize("target", ["$end", "page"])
    @pytest.mark.parametrize("web", [False, True])
    async def test_interrupt_drains_decision_before_pause_and_routing(
        self, phase: str, target: str, web: bool
    ) -> None:
        started = asyncio.Event()
        drained = asyncio.Event()
        paused = asyncio.Event()
        resume = asyncio.Event()
        interrupt = asyncio.Event()
        config = _config(TRIAGE.replace("- to: page", f"- to: {target}", 1))
        provider = DecisionFake()
        registry = ProviderRegistry(config)
        attempts = 0

        async def block_once() -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    await asyncio.sleep(0)
                    drained.set()

        async def create(**_kwargs: Any) -> AgentProvider:
            if phase == "acquisition":
                await block_once()
            return provider

        async def infer(request: PreparedDecision) -> DecisionOutcome:
            if phase == "inference":
                await block_once()
            return answered(request)

        async def handle_interrupt(**_kwargs: Any) -> InterruptResult:
            paused.set()
            await resume.wait()
            return InterruptResult(action=InterruptAction.CONTINUE)

        provider.script = infer
        dashboard: Any = (
            SimpleNamespace(
                has_connections=lambda: True,
                resume_event=resume,
                kill_event=asyncio.Event(),
                disconnect_event=asyncio.Event(),
            )
            if web
            else None
        )
        emitter = WorkflowEventEmitter()
        events = _collect(emitter)

        def on_event(event: WorkflowEvent) -> None:
            if event.type == "agent_paused":
                paused.set()

        emitter.subscribe(on_event)
        engine = WorkflowEngine(
            config,
            registry=registry,
            interrupt_event=interrupt,
            web_dashboard=dashboard,
            event_emitter=emitter,
        )
        with (
            patch("conductor.providers.registry.create_provider", side_effect=create),
            patch.object(
                engine._interrupt_handler,
                "handle_interrupt",
                new=AsyncMock(side_effect=handle_interrupt),
            ),
        ):
            task = asyncio.create_task(engine.run({"ticket": "t"}))
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                interrupt.set()
                await asyncio.wait_for(paused.wait(), timeout=2)
                assert drained.is_set()
                assert not task.done()
                assert engine.context.agent_outputs == {}
                assert not [
                    event
                    for event in events
                    if event.type
                    in {"agent_completed", "agent_failed", "route_taken", "workflow_completed"}
                ]

                resume.set()
                await asyncio.wait_for(task, timeout=2)
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        assert attempts == 2
        assert engine.context.agent_outputs["triage"]["ok"] is True
        assert ("page" in engine.context.agent_outputs) == (target == "page")
        completed = [
            event
            for event in events
            if event.type == "agent_completed" and event.data["agent_name"] == "triage"
        ]
        assert len(completed) == 1
        assert not interrupt.is_set()

    @pytest.mark.parametrize("target", ["$end", "page"])
    async def test_interrupt_wins_when_inference_also_completes(self, target: str) -> None:
        interrupt = asyncio.Event()

        def finish(request: PreparedDecision) -> DecisionOutcome:
            interrupt.set()
            return answered(request)

        emitter = WorkflowEventEmitter()
        events = _collect(emitter)
        config = _config(TRIAGE.replace("- to: page", f"- to: {target}", 1))
        engine = WorkflowEngine(
            config,
            DecisionFake(finish),
            interrupt_event=interrupt,
            event_emitter=emitter,
        )
        handler = AsyncMock(return_value=InterruptResult(action=InterruptAction.STOP))
        with (
            patch.object(engine._interrupt_handler, "handle_interrupt", new=handler),
            pytest.raises(InterruptError),
        ):
            await engine.run({"ticket": "t"})
        handler.assert_awaited_once()
        assert handler.call_args.kwargs["current_agent"] == "triage"
        assert engine.context.agent_outputs == {}
        assert not [
            event
            for event in events
            if event.type
            in {"agent_completed", "agent_failed", "route_taken", "workflow_completed"}
        ]

    async def test_workflow_timeout_is_not_a_routable_decision_timeout(self) -> None:
        async def hang(_request: PreparedDecision) -> DecisionOutcome:
            await asyncio.sleep(3600)
            raise AssertionError("unreachable")

        config = _config(
            TRIAGE.replace("  runtime:", "  limits: {timeout_seconds: 1}\n  runtime:", 1)
        )
        engine = WorkflowEngine(config, DecisionFake(hang))
        with pytest.raises(ConductorTimeoutError):
            await engine.run({"ticket": "t"})
        assert "triage" not in engine.context.agent_outputs

    @pytest.mark.parametrize("interruptible", [False, True])
    async def test_task_cancellation_propagates(self, interruptible: bool) -> None:
        started = asyncio.Event()
        drained = asyncio.Event()

        async def hang(_request: PreparedDecision) -> DecisionOutcome:
            started.set()
            try:
                await asyncio.sleep(3600)
            finally:
                await asyncio.sleep(0)
                drained.set()
            raise AssertionError("unreachable")

        engine = WorkflowEngine(
            _config(TRIAGE),
            DecisionFake(hang),
            interrupt_event=asyncio.Event() if interruptible else None,
        )
        task = asyncio.ensure_future(engine.run({"ticket": "t"}))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert drained.is_set()


class TestCheckpointAndContinuation:
    async def test_checkpoint_resume_keeps_decision_output(self, tmp_path: Path) -> None:
        body = TRIAGE.replace(
            "  - name: page\n    type: set\n    value: paged",
            "  - name: page\n    prompt: page someone",
            1,
        )
        path = tmp_path / "triage.yaml"
        path.write_text(textwrap.dedent(body))
        config = load_config(path)
        failures = {"page": 0}

        def handler(agent: Any, _prompt: str, _ctx: Any) -> dict[str, Any]:
            failures["page"] += 1
            if failures["page"] == 1:
                raise ProviderError("transient", is_retryable=False)
            return {"result": "paged"}

        provider = DecisionFake(mock_handler=handler)
        engine = WorkflowEngine(config, provider, workflow_path=path)
        with (
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
            pytest.raises(ProviderError),
        ):
            await engine.run({"ticket": "t"})
        checkpoint = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
        assert checkpoint.current_agent == "page"
        assert checkpoint.context["agent_outputs"]["triage"]["urgent"]["probability"] == 0.9

        resumed = WorkflowEngine(config, provider, workflow_path=path)
        resumed.set_context(WorkflowContext.from_dict(checkpoint.context))
        resumed.set_limits(
            LimitEnforcer.from_dict(
                checkpoint.limits, timeout_seconds=None, budget_usd=None, budget_mode="audit"
            )
        )
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
            await resumed.resume(checkpoint.current_agent)
        assert len(provider.requests) == 1
        assert resumed.context.agent_outputs["page"] == {"result": "paged"}

    async def test_continue_as_new_reruns_decision_each_generation(self) -> None:
        config = _config(
            """
            workflow:
              name: loop
              entry_point: check
              limits: {max_generations: 3}
            agents:
              - name: check
                type: decision
                context: "generation {{ workflow.generation }}"
                questions:
                  done: {kind: boolean, instructions: "Done?"}
                routes:
                  - to: $continue
                    when: "{{ workflow.generation < 3 }}"
                  - to: $end
            """
        )
        provider = DecisionFake()
        engine = WorkflowEngine(config, provider)
        await engine.run({})
        assert [r.context for r in provider.requests] == [
            "generation 1",
            "generation 2",
            "generation 3",
        ]
        # Usage accumulates across generations.
        assert engine.usage_tracker.get_summary().execution_count == 3

    async def test_decision_only_continuation_on_external_runtime_rejected(self) -> None:
        config = _config(
            """
            workflow:
              name: loop
              entry_point: check
              runtime:
                provider: {name: copilot, runtime_url: "localhost:4321"}
            agents:
              - name: check
                type: decision
                context: text
                questions:
                  done: {kind: boolean, instructions: "Done?"}
                routes: [{to: $continue}]
            """
        )
        registry = ProviderRegistry(config)
        with patch(
            "conductor.providers.registry.create_provider",
            side_effect=AssertionError("must not instantiate"),
        ):
            engine = WorkflowEngine(config, registry=registry)
            with pytest.raises(ConfigurationError, match="decision step"):
                await engine.run({})


class TestAcquisitionBounds:
    async def test_acquisition_bound_expiry_is_routable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import conductor.engine.workflow as workflow_module

        monkeypatch.setattr(workflow_module, "_DECISION_PROVIDER_ACQUIRE_TIMEOUT_SECONDS", 0.01)
        config = _config(TRIAGE)
        registry = ProviderRegistry(config)

        async def create(**kwargs: Any) -> AgentProvider:
            if kwargs["provider_type"] == "copilot":
                await asyncio.sleep(3600)
            return OtherProvider()

        with patch("conductor.providers.registry.create_provider", side_effect=create):
            engine = WorkflowEngine(config, registry=registry)
            result = await engine.run({"ticket": "t"})
        assert result["kind"] == "unavailable"
        assert "within" in engine.context.agent_outputs["triage"]["error"]
        assert result["fallback"]
