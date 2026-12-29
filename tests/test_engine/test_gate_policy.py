"""Gate policies (``wait``/``skip``/``fail``) at every human decision point.

Workflows are written as YAML under ``tmp_path`` and run on a mock provider; no
test waits on stdin or a dashboard. Under ``fail`` the engine must raise
:class:`HumanGatePolicyError` carrying the rendered prompt, emit a terminal
``workflow_failed``, and never present a prompt; nested groups must not absorb it.
"""

from __future__ import annotations

import asyncio
import textwrap
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from conductor.config.loader import load_config
from conductor.engine.workflow import RunContext, WorkflowEngine
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.exceptions import (
    ConfigurationError,
    ExecutionError,
    HumanGatePolicyError,
    MaxIterationsError,
    find_gate_policy_error,
)
from conductor.providers.copilot import CopilotProvider

GATE = """\
workflow:
  name: gated
  entry_point: approve
  input:
    release:
      type: string
agents:
  - name: approve
    type: human_gate
    prompt: "Ship {{ workflow.input.release }}?"
    options:
      - label: Ship it
        value: ship
        route: $end
      - label: Hold
        value: hold
        route: $end
output:
  decision: "{{ approve.output.selected }}"
"""

QUESTIONS = """\
workflow:
  name: asking
  entry_point: ask
agents:
  - name: ask
    type: questions
    prompt: "About the rollout"
    questions:
      - text: "Which region first?"
      - text: "Any freeze window?"
    routes:
      - to: $end
output:
  outcome: "{{ ask.output.outcome }}"
"""

LOOP = """\
workflow:
  name: looping
  entry_point: looper
  limits:
    max_iterations: 2
agents:
  - name: looper
    prompt: loop
    routes:
      - to: looper
output:
  done: "yes"
"""


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return path


class _Collector(WorkflowEventEmitter):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[WorkflowEvent] = []

    def emit(self, event: WorkflowEvent) -> None:
        self.events.append(event)
        super().emit(event)

    def types(self) -> list[str]:
        return [e.type for e in self.events]


def _engine(
    path: Path,
    *,
    gates: str | None = None,
    skip_gates: bool = False,
    handler: Any = None,
    collector: _Collector | None = None,
    **kwargs: Any,
) -> WorkflowEngine:
    provider = CopilotProvider(mock_handler=handler or (lambda a, p, c: {"result": "ok"}))
    return WorkflowEngine(
        load_config(path),
        provider,
        skip_gates=skip_gates,
        gates=gates,
        workflow_path=path,
        event_emitter=collector,
        **kwargs,
    )


def _no_prompt(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("a human prompt was presented")


class TestPolicyNormalization:
    def test_skip_gates_conflicts_with_fail(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigurationError, match="conflicts"):
            _engine(_write(tmp_path, "g.yaml", GATE), gates="fail", skip_gates=True)

    def test_skip_gates_alone_is_skip(self, tmp_path: Path) -> None:
        engine = _engine(_write(tmp_path, "g.yaml", GATE), skip_gates=True)
        assert engine.gate_policy == "skip" and engine.skip_gates is True

    def test_default_is_wait(self, tmp_path: Path) -> None:
        assert _engine(_write(tmp_path, "g.yaml", GATE)).gate_policy == "wait"


class TestHumanGate:
    @pytest.mark.parametrize("timed", [False, True])
    @pytest.mark.asyncio
    async def test_fail_raises_with_the_rendered_prompt_and_never_waits(
        self, tmp_path: Path, timed: bool
    ) -> None:
        collector = _Collector()
        source = (
            GATE.replace(
                "    type: human_gate\n",
                "    type: human_gate\n    timeout: {after: 5m, choose: hold}\n",
            )
            if timed
            else GATE
        )
        engine = _engine(_write(tmp_path, "g.yaml", source), gates="fail", collector=collector)
        with (
            patch.object(engine, "_open_human_gate_activation", side_effect=_no_prompt),
            patch.object(engine.gate_handler, "prompt", side_effect=_no_prompt),
            pytest.raises(HumanGatePolicyError) as info,
        ):
            await engine.run({"release": "v2.0"})
        assert info.value.gate_name == "approve"
        assert info.value.prompt == "Ship v2.0?"
        assert "Ship v2.0?" in str(info.value)
        assert "gate_presented" not in collector.types()
        failed = [e for e in collector.events if e.type == "workflow_failed"]
        assert failed and failed[-1].data["error_type"] == "HumanGatePolicyError"
        assert "Ship v2.0?" in failed[-1].data["message"]

    @pytest.mark.parametrize("timed", [False, True])
    @pytest.mark.asyncio
    async def test_skip_takes_the_first_option(self, tmp_path: Path, timed: bool) -> None:
        source = (
            GATE.replace(
                "    type: human_gate\n",
                "    type: human_gate\n    timeout: {after: 5m, choose: hold}\n",
            )
            if timed
            else GATE
        )
        engine = _engine(_write(tmp_path, "g.yaml", source), gates="skip")
        result = await engine.run({"release": "v2.0"})
        assert result["decision"] == "ship"

    @pytest.mark.asyncio
    async def test_skip_resolves_before_the_background_web_wait(self, tmp_path: Path) -> None:
        dashboard = AsyncMock()
        dashboard.wait_for_gate_response = AsyncMock(side_effect=_no_prompt)
        engine = _engine(
            _write(tmp_path, "g.yaml", GATE),
            gates="skip",
            web_dashboard=dashboard,
            run_context=RunContext(bg_mode=True),
        )
        result = await engine.run({"release": "v2.0"})
        assert result["decision"] == "ship"
        dashboard.wait_for_gate_response.assert_not_called()

    @pytest.mark.asyncio
    async def test_fail_never_reaches_the_background_web_wait(self, tmp_path: Path) -> None:
        dashboard = AsyncMock()
        dashboard.wait_for_gate_response = AsyncMock(side_effect=_no_prompt)
        engine = _engine(
            _write(tmp_path, "g.yaml", GATE),
            gates="fail",
            web_dashboard=dashboard,
            run_context=RunContext(bg_mode=True),
        )
        with pytest.raises(HumanGatePolicyError):
            await asyncio.wait_for(engine.run({"release": "v2.0"}), timeout=10)
        dashboard.wait_for_gate_response.assert_not_called()

    @pytest.mark.asyncio
    async def test_wait_presents_the_gate(self, tmp_path: Path) -> None:
        from conductor.gates.human import GateResponse

        engine = _engine(_write(tmp_path, "g.yaml", GATE), gates="wait")
        with patch.object(
            engine.gate_handler,
            "prompt",
            new_callable=AsyncMock,
            return_value=GateResponse(value="hold", label="Hold"),
        ) as prompt:
            result = await engine.run({"release": "v2.0"})
        assert result["decision"] == "hold"
        prompt.assert_awaited_once()


class TestQuestions:
    @pytest.mark.parametrize("timed", [False, True])
    @pytest.mark.asyncio
    async def test_fail_raises_with_every_question(self, tmp_path: Path, timed: bool) -> None:
        collector = _Collector()
        source = (
            QUESTIONS.replace(
                "    type: questions\n",
                "    type: questions\n    timeout: {after: 5m, choose: skip_all}\n",
            )
            if timed
            else QUESTIONS
        )
        engine = _engine(_write(tmp_path, "q.yaml", source), gates="fail", collector=collector)
        with (
            patch.object(engine, "_open_questions_activation", side_effect=_no_prompt),
            pytest.raises(HumanGatePolicyError) as info,
        ):
            await engine.run({})
        assert "About the rollout" in info.value.prompt
        assert "Which region first?" in info.value.prompt
        assert "Any freeze window?" in info.value.prompt
        assert "questions_presented" not in collector.types()

    @pytest.mark.parametrize("timed", [False, True])
    @pytest.mark.asyncio
    async def test_skip_records_honest_skips(self, tmp_path: Path, timed: bool) -> None:
        source = (
            QUESTIONS.replace(
                "    type: questions\n",
                "    type: questions\n    timeout: {after: 5m, choose: skip_all}\n",
            )
            if timed
            else QUESTIONS
        )
        engine = _engine(_write(tmp_path, "q.yaml", source), gates="skip")
        result = await engine.run({})
        assert result["outcome"] == "skipped_remaining"


class TestIterationLimit:
    @pytest.mark.asyncio
    async def test_fail_raises_instead_of_asking_for_more(self, tmp_path: Path) -> None:
        collector = _Collector()
        engine = _engine(_write(tmp_path, "l.yaml", LOOP), gates="fail", collector=collector)
        with (
            patch.object(
                engine.max_iterations_handler, "handle_limit_reached", side_effect=_no_prompt
            ),
            pytest.raises(HumanGatePolicyError) as info,
        ):
            await engine.run({})
        assert info.value.gate_name == "max_iterations"
        assert "2/2" in info.value.prompt
        resolved = [e for e in collector.events if e.type == "iteration_limit_resolved"]
        assert resolved and resolved[-1].data.get("aborted") is True

    @pytest.mark.asyncio
    async def test_skip_still_stops(self, tmp_path: Path) -> None:
        engine = _engine(_write(tmp_path, "l.yaml", LOOP), gates="skip")
        with pytest.raises(MaxIterationsError):
            await engine.run({})


DIALOG = """\
workflow:
  name: chatty
  entry_point: advisor
  runtime:
    provider: copilot
agents:
  - name: advisor
    model: gpt-4
    prompt: advise
    output:
      answer:
        type: string
    dialog:
      trigger_prompt: "Trigger if uncertain"
    routes:
      - to: $end
output:
  answer: "{{ advisor.output.answer }}"
"""


class TestDialog:
    def _engine(self, tmp_path: Path, gates: str) -> WorkflowEngine:
        engine = _engine(
            _write(tmp_path, "d.yaml", DIALOG),
            gates=gates,
            handler=lambda a, p, c: {"answer": "unsure"},
        )
        engine.executor.provider.execute_dialog_turn = AsyncMock(  # type: ignore[union-attr]
            return_value='{"trigger": true, "reason": "unsure", "question": "Which region?"}'
        )
        return engine

    @pytest.mark.asyncio
    async def test_fail_is_not_swallowed_by_dialog_fail_open(self, tmp_path: Path) -> None:
        engine = self._engine(tmp_path, "fail")
        with (
            patch.object(engine._dialog_handler, "handle_dialog", side_effect=_no_prompt),
            pytest.raises(HumanGatePolicyError) as info,
        ):
            await engine.run({})
        assert info.value.gate_name == "advisor"
        assert info.value.prompt == "Which region?"

    @pytest.mark.asyncio
    async def test_skip_declines_the_dialog(self, tmp_path: Path) -> None:
        engine = self._engine(tmp_path, "skip")
        result = await engine.run({})
        assert result["answer"] == "unsure"


CHILD = """\
workflow:
  name: child
  entry_point: check
  input:
    item:
      type: string
agents:
  - name: check
    prompt: "check {{ workflow.input.item }}"
    output:
      risky:
        type: boolean
    routes:
      - to: approve
        when: "{{ output.risky }}"
      - to: $end
  - name: approve
    type: human_gate
    prompt: "Approve {{ workflow.input.item }}?"
    options:
      - label: Yes
        value: yes
        route: $end
output:
  item: "{{ workflow.input.item }}"
"""

PARENT = """\
workflow:
  name: parent
  entry_point: finder
  runtime:
    provider: copilot
  limits:
    max_iterations: 20
for_each:
  - name: fanout
    type: for_each
    source: finder.output.items
    as: item
    failure_mode: FAILURE_MODE
    agent:
      name: runner
      type: workflow
      workflow: ./child.yaml
      input_mapping:
        item: "{{ item }}"
    routes:
      - to: $end
agents:
  - name: finder
    prompt: find
    output:
      items:
        type: array
    routes:
      - to: fanout
output:
  done: "yes"
"""


def _child_handler(agent: Any, prompt: str, context: Any) -> dict[str, Any]:
    if agent.name == "finder":
        return {"items": ["a", "b", "c"]}
    return {"risky": "check b" in prompt}


class TestNestedPropagation:
    @pytest.mark.parametrize("mode", ["continue_on_error", "all_or_nothing", "fail_fast"])
    async def test_parallel_success_does_not_absorb_a_child_policy_refusal(
        self, tmp_path: Path, mode: str
    ) -> None:
        child = _engine(_write(tmp_path, "child.yaml", GATE), gates="fail")
        parent = _write(
            tmp_path,
            "parallel.yaml",
            f"""\
            workflow:
              name: parallel-parent
              entry_point: fanout
            parallel:
              - name: fanout
                agents: [successful, runner]
                failure_mode: {mode}
                routes:
                  - to: downstream
            agents:
              - name: successful
                type: set
                value: done
              - name: runner
                prompt: invoke child
              - name: downstream
                prompt: must not run
                routes:
                  - to: $end
            output:
              done: yes
            """,
        )
        collector = _Collector()
        engine = _engine(parent, gates="fail", collector=collector)

        async def run_child(*args: Any, **kwargs: Any) -> Any:
            try:
                await child.run({"release": "v2.0"})
            except HumanGatePolicyError as exc:
                raise ExecutionError("child failed") from exc
            raise AssertionError("child did not refuse its gate")

        with (
            patch.object(engine.executor.provider, "execute", side_effect=run_child) as execute,
            patch.object(child.gate_handler, "prompt", side_effect=_no_prompt),
            pytest.raises(HumanGatePolicyError) as info,
        ):
            await engine.run({})

        assert info.value.gate_name == "approve"
        assert info.value.prompt == "Ship v2.0?"
        execute.assert_awaited_once()
        assert any(
            event.type == "parallel_agent_completed" and event.data["agent_name"] == "successful"
            for event in collector.events
        )
        assert not any(event.data.get("agent_name") == "downstream" for event in collector.events)
        failed = [event for event in collector.events if event.type == "workflow_failed"]
        assert failed[-1].data["error_type"] == "HumanGatePolicyError"
        assert "Ship v2.0?" in failed[-1].data["message"]
        assert "workflow_completed" not in collector.types()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "mode", ["continue_on_error", "collect_errors", "all_or_nothing", "fail_fast"]
    )
    async def test_a_nested_gate_failure_fails_the_run(self, tmp_path: Path, mode: str) -> None:
        _write(tmp_path, "child.yaml", CHILD)
        parent = _write(tmp_path, "parent.yaml", PARENT.replace("FAILURE_MODE", mode))
        collector = _Collector()
        engine = _engine(parent, gates="fail", handler=_child_handler, collector=collector)
        with pytest.raises(HumanGatePolicyError) as info:
            await engine.run({})
        assert info.value.prompt == "Approve b?"
        root_failed = [
            e
            for e in collector.events
            if e.type == "workflow_failed" and not e.data.get("subworkflow_path")
        ]
        assert root_failed and root_failed[-1].data["error_type"] == "HumanGatePolicyError"

    @pytest.mark.asyncio
    async def test_skip_lets_the_nested_gate_pass(self, tmp_path: Path) -> None:
        _write(tmp_path, "child.yaml", CHILD)
        parent = _write(
            tmp_path, "parent.yaml", PARENT.replace("FAILURE_MODE", "continue_on_error")
        )
        engine = _engine(parent, gates="skip", handler=_child_handler)
        assert (await engine.run({}))["done"] == "yes"

    def test_find_walks_the_cause_chain(self) -> None:
        policy = HumanGatePolicyError("refused", gate_name="g", prompt="p")
        try:
            try:
                raise policy
            except HumanGatePolicyError as exc:
                raise ExecutionError("wrapped") from exc
        except ExecutionError as wrapped:
            assert find_gate_policy_error(wrapped) is policy
        assert find_gate_policy_error(ExecutionError("plain")) is None
        assert find_gate_policy_error(None) is None
