"""Engine-level tests for human gate and questions timeouts (issue #700).

Every test drives the real ``WorkflowEngine`` (never ``conductor validate``),
so run-time enforcement is what is exercised. Time is an injected wall clock
advanced explicitly; the resolver's bounded polls re-read it, so no test
sleeps for the configured duration.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from conductor.config.schema import (
    GateOption,
    HumanGateStepDef,
    InputDef,
    LimitsConfig,
    QuestionDef,
    QuestionsStepDef,
    RouteDef,
    SetStepDef,
    WorkflowConfig,
    WorkflowDef,
)
from conductor.engine.checkpoint import CheckpointManager
from conductor.engine.context import WorkflowContext
from conductor.engine.limits import LimitEnforcer
from conductor.engine.workflow import RunContext, WorkflowEngine
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.exceptions import CheckpointError, ExecutionError
from conductor.providers.copilot import CopilotProvider

START = 1_700_000_000.0


class _Clock:
    def __init__(self, now: float = START) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _dashboard(on_register=None) -> MagicMock:
    """Stub dashboard recording registrations; ``on_register(reg, dash)`` reacts."""
    dash = MagicMock()
    dash.registrations = []
    dash.outcomes = []

    def _register(registration):
        dash.registrations.append(registration)
        if on_register is not None:
            on_register(registration, dash)

    dash.register_gate.side_effect = _register
    return dash


def _answer(value: str, additional_input: Any = None, *, delay: float = 0.0):
    def _react(registration, dash):
        def _submit():
            dash.outcomes.append(
                registration.submit(
                    {
                        "agent_name": registration.agent_name,
                        "selected_value": value,
                        "additional_input": additional_input,
                        "prompt_id": registration.prompt_id,
                    }
                )
            )

        asyncio.get_running_loop().call_later(delay, _submit)

    return _react


def _expire(clock: _Clock, *, by: float = 10**6):
    """Advance the wall clock (not monotonic time) once the prompt is open."""

    def _react(registration, dash):
        def _jump():
            clock.now += by

        asyncio.get_running_loop().call_later(0.01, _jump)

    return _react


def _gate_config(
    *,
    after: Any = "5m",
    choose: str = "changes",
    additional_input: dict[str, str] | None = None,
    inputs: dict[str, InputDef] | None = None,
    loop: bool = False,
) -> WorkflowConfig:
    if additional_input is None and choose == "changes":
        additional_input = {"feedback": "Timed out after {{ workflow.input.who }}"}
    return WorkflowConfig(
        workflow=WorkflowDef(
            name="timed-gate",
            entry_point="review",
            input=inputs
            or {
                "who": InputDef(type="string", default="nobody"),
                "t": InputDef(type="string", default="5m"),
            },
            limits=LimitsConfig(max_iterations=20),
        ),
        agents=[
            HumanGateStepDef(
                name="review",
                prompt="Approve the change?",
                options=[
                    GateOption(label="Approve", value="approve", route="done"),
                    GateOption(
                        label="Request changes",
                        value="changes",
                        route="again" if loop else "done",
                        prompt_for="feedback",
                    ),
                ],
                timeout={  # type: ignore[arg-type]
                    "after": after,
                    "choose": choose,
                    **({"additional_input": additional_input} if additional_input else {}),
                },
            ),
            SetStepDef(name="again", value="looped", routes=[RouteDef(to="review")]),
            SetStepDef(
                name="done", value="{{ review.output.selected }}", routes=[RouteDef(to="$end")]
            ),
        ],
        output={
            "selected": "{{ review.output.selected }}",
            "resolved_by": "{{ review.output.resolved_by | default('none') }}",
        },
    )


def _questions_config(
    questions: list[QuestionDef] | None = None,
    *,
    choose: str = "recommended",
    after: Any = "10m",
    source: str | None = None,
) -> WorkflowConfig:
    agents: list[Any] = []
    if source is not None:
        agents.append(
            SetStepDef(
                name="producer",
                values={"items": '[{"text": "Dynamic?"}]'},
                routes=[RouteDef(to="ask")],
            )
        )
    agents.append(
        QuestionsStepDef(
            name="ask",
            questions=None if source else questions,
            source=source,
            timeout={"after": after, "choose": choose},  # type: ignore[arg-type]
            routes=[RouteDef(to="$end")],
        )
    )
    return WorkflowConfig(
        workflow=WorkflowDef(
            name="timed-questions",
            entry_point="producer" if source else "ask",
            limits=LimitsConfig(max_iterations=20),
        ),
        agents=agents,
        output={"outcome": "{{ ask.output.outcome }}"},
    )


def _engine(
    config: WorkflowConfig,
    *,
    dashboard: Any = None,
    clock: _Clock | None = None,
    skip_gates: bool = False,
    workflow_path: Path | None = None,
    bg: bool = True,
) -> tuple[WorkflowEngine, list[WorkflowEvent]]:
    emitter = WorkflowEventEmitter()
    events: list[WorkflowEvent] = []
    emitter.subscribe(events.append)
    engine = WorkflowEngine(
        config,
        CopilotProvider(mock_handler=lambda *a: {}),
        skip_gates=skip_gates,
        web_dashboard=dashboard,
        run_context=RunContext(bg_mode=bg),
        event_emitter=emitter,
        workflow_path=workflow_path,
    )
    engine._gate_clock = clock or _Clock()
    engine._gate_poll_interval = 0.01
    return engine, events


def _of(events: list[WorkflowEvent], kind: str) -> list[dict[str, Any]]:
    return [e.data for e in events if e.type == kind]


class TestHumanGateTimeout:
    async def test_timeout_selects_the_fallback_with_rendered_text(self) -> None:
        clock = _Clock()
        engine, events = _engine(_gate_config(), dashboard=_dashboard(_expire(clock)), clock=clock)

        result = await engine.run({"who": "alice"})

        assert result == {"selected": "changes", "resolved_by": "timeout"}
        output = engine.context.agent_outputs["review"]
        assert output["additional_input"] == {"feedback": "Timed out after alice"}
        presented = _of(events, "gate_presented")[0]
        assert presented["deadline"] == START + 300
        assert presented["timeout"]["choose"] == "changes"
        assert presented["timeout"]["choose_label"] == "Request changes"
        assert presented["prompt_id"].startswith("review:")
        [timed_out] = _of(events, "gate_timed_out")
        assert timed_out["activation_id"] == presented["activation_id"]
        assert timed_out["selected_option"] == "changes"
        [resolved] = _of(events, "gate_resolved")
        assert resolved["resolved_by"] == "timeout"
        assert resolved["prompt_id"] == presented["prompt_id"]
        assert engine._gate_activation is None

    async def test_human_answer_before_deadline_wins(self) -> None:
        clock = _Clock()
        dash = _dashboard(_answer("approve"))
        engine, events = _engine(_gate_config(), dashboard=dash, clock=clock)

        result = await engine.run({})

        assert result == {"selected": "approve", "resolved_by": "human"}
        assert _of(events, "gate_timed_out") == []
        assert _of(events, "gate_resolved")[0]["resolved_by"] == "web"
        assert dash.outcomes[0].accepted

    async def test_answer_after_deadline_is_refused_and_timeout_wins(self) -> None:
        clock = _Clock()

        def _late(registration, dash):
            clock.now += 301
            dash.outcomes.append(
                registration.submit(
                    {
                        "agent_name": "review",
                        "selected_value": "approve",
                        "prompt_id": registration.prompt_id,
                    }
                )
            )

        dash = _dashboard(_late)
        engine, _ = _engine(_gate_config(), dashboard=dash, clock=clock)

        result = await engine.run({})

        assert result["selected"] == "changes"
        assert (dash.outcomes[0].accepted, dash.outcomes[0].status) == (False, 409)

    async def test_feedback_required_for_a_complete_timed_submission(self) -> None:
        clock = _Clock()

        def _incomplete_then_expire(registration, dash):
            dash.outcomes.append(
                registration.submit(
                    {
                        "agent_name": "review",
                        "selected_value": "changes",
                        "prompt_id": registration.prompt_id,
                    }
                )
            )
            clock.now += 10**6

        dash = _dashboard(_incomplete_then_expire)
        engine, _ = _engine(_gate_config(), dashboard=dash, clock=clock)

        result = await engine.run({})

        assert (dash.outcomes[0].accepted, dash.outcomes[0].status) == (False, 422)
        assert result["resolved_by"] == "timeout"

    async def test_invalid_option_from_dashboard_is_refused_not_fatal(self) -> None:
        clock = _Clock()

        def _bogus_then_valid(registration, dash):
            dash.outcomes.append(
                registration.submit(
                    {
                        "agent_name": "review",
                        "selected_value": "merge",
                        "prompt_id": registration.prompt_id,
                    }
                )
            )
            dash.outcomes.append(
                registration.submit(
                    {
                        "agent_name": "review",
                        "selected_value": "approve",
                        "prompt_id": registration.prompt_id,
                    }
                )
            )

        dash = _dashboard(_bogus_then_valid)
        engine, _ = _engine(_gate_config(), dashboard=dash, clock=clock)

        result = await engine.run({})

        assert dash.outcomes[0].status == 422
        assert result["selected"] == "approve"

    async def test_templated_after_renders_from_inputs(self) -> None:
        clock = _Clock()
        engine, events = _engine(
            _gate_config(after="{{ workflow.input.t }}"),
            dashboard=_dashboard(_expire(clock)),
            clock=clock,
        )

        await engine.run({"t": "90s"})

        assert _of(events, "gate_presented")[0]["deadline"] == START + 90

    @pytest.mark.parametrize("value", ["", "0"])
    async def test_empty_or_zero_disables_the_timeout(self, value: str) -> None:
        dash = _dashboard(_answer("approve", delay=0.05))
        engine, events = _engine(_gate_config(after="{{ workflow.input.t }}"), dashboard=dash)

        result = await engine.run({"t": value})

        assert result == {"selected": "approve", "resolved_by": "none"}
        assert "deadline" not in _of(events, "gate_presented")[0]
        assert dash.registrations[0].timed is False

    @pytest.mark.parametrize("value", ["soon", "-5s", "1e9x"])
    async def test_malformed_rendered_after_fails_before_waiting(self, value: str) -> None:
        dash = _dashboard()
        engine, events = _engine(_gate_config(after="{{ workflow.input.t }}"), dashboard=dash)

        with pytest.raises(ExecutionError, match="invalid timeout"):
            await engine.run({"t": value})

        assert _of(events, "gate_presented") == []
        assert dash.registrations == []

    async def test_skip_gates_short_circuits_web_only_waiting(self) -> None:
        dash = _dashboard()
        engine, events = _engine(
            _gate_config(after="{{ workflow.input.t }}"), dashboard=dash, skip_gates=True
        )

        # A malformed timeout is never rendered under --skip-gates.
        result = await engine.run({"t": "not-a-duration"})

        assert result == {"selected": "approve", "resolved_by": "none"}
        assert dash.registrations == []
        assert _of(events, "gate_resolved")[0]["resolved_by"] == "skip_gates"

    async def test_loop_back_gets_a_new_activation_and_prompt(self) -> None:
        clock = _Clock()
        answers = iter(["changes", "approve"])

        def _react(registration, dash):
            value = next(answers)
            registration.submit(
                {
                    "agent_name": "review",
                    "selected_value": value,
                    "additional_input": {"feedback": "x"} if value == "changes" else None,
                    "prompt_id": registration.prompt_id,
                }
            )

        engine, events = _engine(_gate_config(loop=True), dashboard=_dashboard(_react), clock=clock)

        await engine.run({})

        presented = _of(events, "gate_presented")
        assert len(presented) == 2
        assert presented[0]["activation_id"] != presented[1]["activation_id"]
        assert presented[0]["prompt_id"] != presented[1]["prompt_id"]

    async def test_cancellation_preserves_the_pending_deadline(self, tmp_path: Path) -> None:
        wf = tmp_path / "wf.yaml"
        wf.write_text("workflow: {}\n", encoding="utf-8")
        engine, _ = _engine(_gate_config(), dashboard=_dashboard(), workflow_path=wf)

        task = asyncio.create_task(engine.run({}))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        state = engine._active_gate_state()
        assert state is not None
        assert state["deadline"] == START + 300
        assert state["selected"] is None

    async def test_cancellation_after_acceptance_keeps_the_human_winner(self) -> None:
        clock = _Clock()
        resumed = asyncio.Event()
        engine, _ = _engine(_gate_config(), dashboard=_dashboard(_answer("approve")), clock=clock)

        async def _block_resume() -> None:
            resumed.set()
            await asyncio.Event().wait()

        engine._resume_listener = _block_resume  # type: ignore[method-assign]
        task = asyncio.create_task(engine.run({}))
        await asyncio.wait_for(resumed.wait(), 2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        state = engine._active_gate_state()
        assert state is not None
        assert state["selected"]["selected_value"] == "approve"
        assert state["selected"]["resolved_by"] == "web"


class TestCheckpointAndResume:
    async def _checkpoint_while_waiting(
        self, tmp_path: Path, config: WorkflowConfig, clock: _Clock
    ):
        wf = tmp_path / "wf.yaml"
        wf.write_text("workflow: {}\n", encoding="utf-8")
        engine, _ = _engine(config, dashboard=_dashboard(), clock=clock, workflow_path=wf)
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
            task = asyncio.create_task(engine.run({}))
            await asyncio.sleep(0.1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            path = engine._write_checkpoint(None, "failure")
        assert path is not None
        return CheckpointManager.load_checkpoint(path), wf

    def _resume_engine(self, config, cp, wf, *, dashboard, clock):
        engine, events = _engine(config, dashboard=dashboard, clock=clock, workflow_path=wf)
        engine.set_context(WorkflowContext.from_dict(cp.context))
        engine.set_limits(
            LimitEnforcer.from_dict(
                cp.limits, timeout_seconds=None, budget_usd=None, budget_mode="audit"
            )
        )
        return engine, events

    async def test_checkpoint_carries_the_activation(self, tmp_path: Path) -> None:
        clock = _Clock()
        cp, _ = await self._checkpoint_while_waiting(tmp_path, _gate_config(), clock)

        assert cp.current_agent == "review"
        assert cp.active_gate is not None
        assert cp.active_gate["deadline"] == START + 300
        assert cp.active_gate["fallback_choose"] == "changes"
        assert cp.active_gate["fallback_input"] == {"feedback": "Timed out after nobody"}

    async def test_unexpired_resume_keeps_the_deadline_with_a_fresh_prompt(
        self, tmp_path: Path
    ) -> None:
        clock = _Clock()
        config = _gate_config()
        cp, wf = await self._checkpoint_while_waiting(tmp_path, config, clock)
        clock.now += 60
        dash = _dashboard(_answer("approve"))
        engine, events = self._resume_engine(config, cp, wf, dashboard=dash, clock=clock)

        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
            result = await engine.resume(cp.current_agent, checkpoint=cp)

        assert result["selected"] == "approve"
        presented = _of(events, "gate_presented")[0]
        assert presented["deadline"] == START + 300
        assert presented["activation_id"] == cp.active_gate["activation_id"]

    async def test_expired_resume_times_out_immediately(self, tmp_path: Path) -> None:
        clock = _Clock()
        config = _gate_config()
        cp, wf = await self._checkpoint_while_waiting(tmp_path, config, clock)
        clock.now += 10_000  # the process was down past the deadline
        engine, events = self._resume_engine(config, cp, wf, dashboard=_dashboard(), clock=clock)

        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
            result = await asyncio.wait_for(engine.resume(cp.current_agent, checkpoint=cp), 5)

        assert result == {"selected": "changes", "resolved_by": "timeout"}
        assert len(_of(events, "gate_timed_out")) == 1

    async def test_saved_winner_finishes_the_activation(self, tmp_path: Path) -> None:
        clock = _Clock()
        config = _gate_config()
        cp, wf = await self._checkpoint_while_waiting(tmp_path, config, clock)
        cp.active_gate["selected"] = {
            "resolved_by": "web",
            "selected_value": "approve",
            "selected_label": "Approve",
            "selected_input": {},
            "selected_target": None,
            "accepted_at": START + 10,
        }
        clock.now += 10_000
        dash = _dashboard()
        engine, events = self._resume_engine(config, cp, wf, dashboard=dash, clock=clock)

        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
            result = await asyncio.wait_for(engine.resume(cp.current_agent, checkpoint=cp), 5)

        assert result == {"selected": "approve", "resolved_by": "human"}
        assert _of(events, "gate_timed_out") == []

    @pytest.mark.parametrize(
        "corrupt",
        [
            {"deadline": "soon"},
            {"deadline": float("inf")},
            {"step_kind": "dialog"},
            {"step_name": "elsewhere"},
            {"fallback_choose": "merge"},
            {"fallback_input": {"feedback": 3}},
            {"selected": {"resolved_by": "psychic"}},
        ],
    )
    async def test_malformed_state_fails_visibly(self, tmp_path: Path, corrupt) -> None:
        clock = _Clock()
        config = _gate_config()
        cp, wf = await self._checkpoint_while_waiting(tmp_path, config, clock)
        cp.active_gate.update(corrupt)
        engine, _ = self._resume_engine(config, cp, wf, dashboard=_dashboard(), clock=clock)

        with pytest.raises(CheckpointError, match="active_gate"):
            await engine.resume(cp.current_agent, checkpoint=cp)

    async def test_legacy_checkpoint_without_state_starts_a_new_activation(
        self, tmp_path: Path
    ) -> None:
        clock = _Clock()
        config = _gate_config()
        cp, wf = await self._checkpoint_while_waiting(tmp_path, config, clock)
        cp.active_gate = None
        clock.now += 60
        engine, events = self._resume_engine(
            config, cp, wf, dashboard=_dashboard(_answer("approve")), clock=clock
        )

        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
            await engine.resume(cp.current_agent, checkpoint=cp)

        assert _of(events, "gate_presented")[0]["deadline"] == START + 60 + 300

    async def test_checkpoint_at_another_step_does_not_carry_the_gate(self) -> None:
        clock = _Clock()
        engine, _ = _engine(_gate_config(), dashboard=_dashboard(), clock=clock)
        task = asyncio.create_task(engine.run({}))
        await asyncio.sleep(0.1)
        engine._current_agent_name = "done"
        try:
            with patch(
                "conductor.engine.workflow.CheckpointManager.save_checkpoint", return_value=None
            ) as save:
                engine.workflow_path = Path("wf.yaml")
                engine._write_checkpoint(None, "failure")
            assert save.call_args.kwargs["active_gate"] is None
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


class TestQuestionsTimeout:
    @staticmethod
    def _questions() -> list[QuestionDef]:
        return [
            QuestionDef(id="a", text="A?", choices=["x", "y"], default="y"),
            QuestionDef(id="b", text="B?", default="later"),
            QuestionDef(id="c", text="C?", default=""),
        ]

    async def test_recommended_keeps_partial_answers_and_marks_defaults(self) -> None:
        clock = _Clock()
        prompts: list[Any] = []

        def _react(registration, dash):
            prompts.append(registration)
            if len(prompts) == 1:
                registration.submit(
                    {
                        "agent_name": "ask",
                        "selected_value": "x",
                        "prompt_id": registration.prompt_id,
                    }
                )
            elif len(prompts) == 2:
                registration.submit(
                    {
                        "agent_name": "ask",
                        "selected_value": "__skip__",
                        "prompt_id": registration.prompt_id,
                    }
                )
            else:
                asyncio.get_running_loop().call_later(
                    0.01, lambda: setattr(clock, "now", clock.now + 10**6)
                )

        engine, events = _engine(
            _questions_config(self._questions()), dashboard=_dashboard(_react), clock=clock
        )

        await engine.run({})

        output = engine.context.agent_outputs["ask"]
        items = {item["id"]: item for item in output["items"]}
        assert items["a"] == {
            "id": "a",
            "question": "A?",
            "answer": "x",
            "source": "choice",
            "skipped": False,
        }
        assert items["b"]["source"] == "default" and "timed_out" not in items["b"]
        assert items["c"]["timed_out"] is True and items["c"]["answer"] == ""
        assert output["outcome"] == "completed"
        assert output["resolved_by"] == "timeout"
        assert output["timed_out"] is True
        # One deadline across every presentation; fresh tokens each time.
        presented = _of(events, "gate_presented")
        assert len({p["deadline"] for p in presented}) == 1
        assert len({p["activation_id"] for p in presented}) == 1
        assert len({p["prompt_id"] for p in presented}) == len(presented)
        assert len(_of(events, "gate_timed_out")) == 1
        completed = _of(events, "questions_completed")[0]
        assert completed["resolved_by"] == "timeout"

    async def test_skip_all_skips_the_rest(self) -> None:
        clock = _Clock()
        questions = [QuestionDef(id="a", text="A?"), QuestionDef(id="b", text="B?")]
        engine, _ = _engine(
            _questions_config(questions, choose="skip_all"),
            dashboard=_dashboard(_expire(clock)),
            clock=clock,
        )

        result = await engine.run({})

        output = engine.context.agent_outputs["ask"]
        assert result["outcome"] == "skipped_remaining"
        assert output["skipped_count"] == 2
        assert all(item["timed_out"] for item in output["items"])

    async def test_human_finish_is_not_marked(self) -> None:
        answers = iter(["y", "__skip__", "__skip__", "__finish__"])

        def _react(registration, dash):
            registration.submit(
                {
                    "agent_name": "ask",
                    "selected_value": next(answers),
                    "prompt_id": registration.prompt_id,
                }
            )

        engine, _ = _engine(_questions_config(self._questions()), dashboard=_dashboard(_react))

        await engine.run({})

        output = engine.context.agent_outputs["ask"]
        assert output["resolved_by"] == "human"
        assert output["timed_out"] is False
        assert all("timed_out" not in item for item in output["items"])

    @pytest.mark.parametrize("choose", ["recommended", "skip_all"])
    async def test_expiry_at_review_keeps_answers(self, choose) -> None:
        clock = _Clock()
        answers = iter(["x", "__skip__", "__skip__"])

        def _react(registration, dash):
            value = next(answers, None)
            if value is None:
                clock.now += 10**6
                return
            registration.submit(
                {"agent_name": "ask", "selected_value": value, "prompt_id": registration.prompt_id}
            )

        engine, _ = _engine(
            _questions_config(self._questions(), choose=choose),
            dashboard=_dashboard(_react),
            clock=clock,
        )

        await engine.run({})

        output = engine.context.agent_outputs["ask"]
        assert output["answers"] == {"a": "x", "b": "later", "c": ""}
        assert output["outcome"] == "completed"
        assert not any(item.get("timed_out") for item in output["items"])
        assert output["resolved_by"] == "timeout"

    async def test_copied_unknown_policy_fails_before_waiting(self) -> None:
        config = _questions_config(self._questions())
        agent = config.agents[0]
        assert isinstance(agent, QuestionsStepDef)
        assert agent.timeout is not None
        copied = agent.model_copy(
            update={"timeout": agent.timeout.model_copy(update={"choose": "first"})}
        )
        config = config.model_copy(update={"agents": [copied, *config.agents[1:]]})
        dash = _dashboard()
        engine, events = _engine(config, dashboard=dash)

        with pytest.raises(ExecutionError, match="Unknown.*'first'"):
            await engine.run({})

        assert dash.registrations == []
        assert _of(events, "questions_presented") == []

    async def test_missing_default_fails_before_waiting(self) -> None:
        questions = [QuestionDef(id="a", text="A? (Recommended: yes)", choices=["yes", "no"])]
        dash = _dashboard()
        engine, events = _engine(_questions_config(questions), dashboard=dash)

        with pytest.raises(ExecutionError, match="'a'"):
            await engine.run({})

        assert dash.registrations == []
        assert _of(events, "questions_presented") == []

    async def test_dynamic_source_is_checked_at_run_time(self) -> None:
        dash = _dashboard()
        engine, _ = _engine(_questions_config(source="producer.output.items"), dashboard=dash)

        with pytest.raises(ExecutionError, match="default"):
            await engine.run({})

    async def test_skip_all_with_required_question_fails_before_waiting(self) -> None:
        questions = [QuestionDef(id="a", text="A?", required=True)]
        engine, _ = _engine(_questions_config(questions, choose="skip_all"), dashboard=_dashboard())

        with pytest.raises(ExecutionError, match="required"):
            await engine.run({})

    async def test_skip_gates_does_not_render_the_timeout(self) -> None:
        questions = [QuestionDef(id="a", text="A?")]
        engine, events = _engine(
            _questions_config(questions, after="garbage-{{ 1 }}"),
            dashboard=_dashboard(),
            skip_gates=True,
        )

        result = await engine.run({})

        assert result["outcome"] == "skipped_remaining"
        assert "deadline" not in _of(events, "questions_presented")[0]


class TestWorkflowLimitPrecedence:
    async def test_workflow_timeout_still_applies_after_a_gate_timeout(self) -> None:
        from conductor.exceptions import TimeoutError as ConductorTimeoutError

        clock = _Clock()
        config = _questions_config([QuestionDef(id="a", text="A?", default="d")])
        config.workflow.limits.timeout_seconds = 1
        engine, _ = _engine(config, dashboard=_dashboard(_expire(clock)), clock=clock)

        def _expired_limit(registration, dash):
            engine.limits.start_time -= 10
            clock.now += 10**6

        engine._web_dashboard = _dashboard(_expired_limit)

        with pytest.raises(ConductorTimeoutError):
            await engine.run({})
