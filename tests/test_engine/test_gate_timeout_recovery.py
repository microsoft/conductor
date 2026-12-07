"""Recovery regressions for timed gate presentations and pending answers."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from conductor.config.schema import (
    CheckpointConfig,
    HumanGateStepDef,
    QuestionDef,
    QuestionsStepDef,
    RouteDef,
    SetStepDef,
    WorkflowConfig,
)
from conductor.engine.checkpoint import CheckpointManager
from conductor.engine.workflow import _CheckpointSnapshot
from conductor.exceptions import CheckpointError
from tests.test_engine.test_gate_timeout import (
    START,
    _Clock,
    _dashboard,
    _engine,
    _gate_config,
    _of,
    _questions_config,
)
from tests.test_engine.test_gate_timeout import (
    TestCheckpointAndResume as _RecoveryHelpers,
)


@pytest.mark.parametrize("back_before_checkpoint", [False, True])
async def test_resumed_questions_reject_all_previous_presentation_tokens(
    tmp_path: Path, back_before_checkpoint: bool
) -> None:
    config = _questions_config(
        [
            QuestionDef(id="a", text="A?", choices=["x"], default="x"),
            QuestionDef(id="b", text="B?", choices=["x"], default="x"),
        ]
    )
    clock = _Clock()
    waiting = asyncio.Event()
    old_tokens: list[str] = []

    def first_pass(registration: Any, dash: Any) -> None:
        old_tokens.append(registration.prompt_id)
        if len(old_tokens) == (3 if back_before_checkpoint else 2):
            waiting.set()
            return
        registration.submit(
            {
                "selected_value": "x" if len(old_tokens) == 1 else "__back__",
                "prompt_id": registration.prompt_id,
            }
        )

    workflow_path = tmp_path / "workflow.yaml"
    workflow_path.write_text("workflow: {}\n", encoding="utf-8")
    engine, _ = _engine(
        config, dashboard=_dashboard(first_pass), clock=clock, workflow_path=workflow_path
    )
    with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
        task = asyncio.create_task(engine.run({}))
        await asyncio.wait_for(waiting.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        path = engine._write_checkpoint(None, "failure")
    assert path is not None
    checkpoint = CheckpointManager.load_checkpoint(path)
    assert checkpoint.active_gate is not None
    clock.now += 30
    values = iter(["x", "x", "__finish__"] if back_before_checkpoint else ["x", "__finish__"])
    stale_outcomes = []

    def second_pass(registration: Any, dash: Any) -> None:
        if not stale_outcomes:
            stale_outcomes.extend(
                registration.submit({"selected_value": "x", "prompt_id": token})
                for token in old_tokens
            )
        registration.submit({"selected_value": next(values), "prompt_id": registration.prompt_id})

    resumed, events = _RecoveryHelpers()._resume_engine(
        config,
        checkpoint,
        workflow_path,
        dashboard=_dashboard(second_pass),
        clock=clock,
    )
    with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
        await asyncio.wait_for(resumed.resume("ask", checkpoint=checkpoint), 2)

    assert all(not outcome.accepted and outcome.status == 409 for outcome in stale_outcomes)
    presented = _of(events, "gate_presented")
    assert not set(old_tokens).intersection(prompt["prompt_id"] for prompt in presented)
    assert {prompt["deadline"] for prompt in presented} == {START + 600}
    assert {prompt["activation_id"] for prompt in presented} == {
        checkpoint.active_gate["activation_id"]
    }
    assert resumed.context.agent_outputs["ask"]["answers"] == {"a": "x", "b": "x"}


async def test_loop_top_checkpoint_preserves_unconsumed_activation_on_double_resume(
    tmp_path: Path,
) -> None:
    config = _questions_config([QuestionDef(id="a", text="A?", default="yes")])
    config.agents.insert(0, SetStepDef(name="start", value="ready", routes=[RouteDef(to="ask")]))
    config.workflow.entry_point = "start"
    config.workflow.runtime.checkpoint = CheckpointConfig(every_agent=True)
    clock = _Clock()
    helpers = _RecoveryHelpers()
    checkpoint, workflow_path = await helpers._checkpoint_while_waiting(tmp_path, config, clock)
    assert checkpoint.active_gate is not None
    clock.now += 60
    resumed, events = helpers._resume_engine(
        config, checkpoint, workflow_path, dashboard=_dashboard(), clock=clock
    )

    def stop_after_loop_top() -> None:
        raise asyncio.CancelledError

    with (
        patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
        patch.object(resumed, "_drain_pending_guidance", side_effect=stop_after_loop_top),
        pytest.raises(asyncio.CancelledError),
    ):
        await resumed.resume("ask", checkpoint=checkpoint)

    [saved] = _of(events, "checkpoint_saved")
    second_checkpoint = CheckpointManager.load_checkpoint(Path(saved["path"]))
    assert second_checkpoint.active_gate == checkpoint.active_gate
    clock.now = START + 601
    resumed_again, final_events = helpers._resume_engine(
        config, second_checkpoint, workflow_path, dashboard=_dashboard(), clock=clock
    )
    with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
        await asyncio.wait_for(resumed_again.resume("ask", checkpoint=second_checkpoint), 2)

    [presented] = _of(final_events, "gate_presented")
    assert presented["activation_id"] == checkpoint.active_gate["activation_id"]
    assert presented["deadline"] == checkpoint.active_gate["deadline"]
    assert resumed_again.context.agent_outputs["ask"]["resolved_by"] == "timeout"


@pytest.mark.parametrize("boundary", ["different_step", "continuation"])
async def test_unconsumed_activation_does_not_cross_step_or_generation(
    tmp_path: Path, boundary: str
) -> None:
    config = _gate_config()
    helpers = _RecoveryHelpers()
    checkpoint, workflow_path = await helpers._checkpoint_while_waiting(tmp_path, config, _Clock())
    engine, _ = helpers._resume_engine(
        config, checkpoint, workflow_path, dashboard=_dashboard(), clock=_Clock()
    )
    engine._restored_gate_state = checkpoint.active_gate
    engine._current_agent_name = "done" if boundary == "different_step" else "review"
    snapshot = (
        _CheckpointSnapshot(engine.context, engine.limits, "review", None)
        if boundary == "continuation"
        else None
    )

    with patch.object(CheckpointManager, "save_checkpoint", return_value=None) as save:
        engine._write_checkpoint(
            None, "continuation" if snapshot is not None else "periodic", snapshot=snapshot
        )

    assert save.call_args.kwargs["active_gate"] is None


async def _checkpoint_pending_answer(
    tmp_path: Path,
    config: WorkflowConfig,
    *,
    value: str = "x",
    additional_input: dict[str, str] | None = None,
):
    accepted = asyncio.Event()

    def answer(registration: Any, dash: Any) -> None:
        registration.submit(
            {
                "selected_value": value,
                "additional_input": additional_input,
                "prompt_id": registration.prompt_id,
            }
        )

    workflow_path = tmp_path / "workflow.yaml"
    workflow_path.write_text("workflow: {}\n", encoding="utf-8")
    engine, _ = _engine(config, dashboard=_dashboard(answer), workflow_path=workflow_path)

    async def hold_before_commit() -> None:
        accepted.set()
        await asyncio.Event().wait()

    with (
        patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
        patch.object(engine, "_resume_listener", side_effect=hold_before_commit),
    ):
        task = asyncio.create_task(engine.run({}))
        await asyncio.wait_for(accepted.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        path = engine._write_checkpoint(None, "failure")
    assert path is not None
    checkpoint = CheckpointManager.load_checkpoint(path)
    assert checkpoint.active_gate is not None
    assert checkpoint.active_gate["selected"] is not None
    return checkpoint, workflow_path


async def test_pending_question_winner_keeps_identity_and_replays_after_deadline(
    tmp_path: Path,
) -> None:
    config = _questions_config([QuestionDef(id="a", text="A?", choices=["x"], default="x")])
    step = config.agents[0]
    assert isinstance(step, QuestionsStepDef)
    step.allow_back = False
    checkpoint, workflow_path = await _checkpoint_pending_answer(tmp_path, config)
    assert checkpoint.active_gate["selected"]["selected_question"]
    resumed, events = _RecoveryHelpers()._resume_engine(
        config, checkpoint, workflow_path, dashboard=_dashboard(), clock=_Clock(START + 1000)
    )
    with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
        await asyncio.wait_for(resumed.resume("ask", checkpoint=checkpoint), 2)

    assert resumed.context.agent_outputs["ask"]["answers"] == {"a": "x"}
    assert _of(events, "gate_timed_out") == []


async def test_pending_question_timeout_uses_saved_policy_with_current_defaults(
    tmp_path: Path,
) -> None:
    config = _questions_config([QuestionDef(id="a", text="A?", default="old")])
    helpers = _RecoveryHelpers()
    checkpoint, workflow_path = await helpers._checkpoint_while_waiting(tmp_path, config, _Clock())
    checkpoint.active_gate["selected"] = {
        "resolved_by": "timeout",
        "selected_value": "",
        "selected_label": "",
        "selected_input": {},
        "selected_target": "a",
        "accepted_at": START + 600,
    }
    step = config.agents[0]
    assert isinstance(step, QuestionsStepDef)
    assert step.questions is not None
    step.questions[0].default = "new"
    assert step.timeout is not None
    step.timeout.choose = "skip_all"
    resumed, _ = helpers._resume_engine(
        config, checkpoint, workflow_path, dashboard=_dashboard(), clock=_Clock(START + 1000)
    )
    with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
        await asyncio.wait_for(resumed.resume("ask", checkpoint=checkpoint), 2)

    output = resumed.context.agent_outputs["ask"]
    assert output["answers"] == {"a": "new"}
    assert output["outcome"] == "completed"
    assert output["items"][0]["timed_out"] is True


@pytest.mark.parametrize("edit", ["text", "choices", "free_text", "required", "navigation"])
async def test_pending_question_rejects_changed_question_contract(
    tmp_path: Path, edit: str
) -> None:
    config = _questions_config([QuestionDef(id="a", text="A?", choices=["x", "y"], default="y")])
    checkpoint, workflow_path = await _checkpoint_pending_answer(tmp_path, config)
    step = config.agents[0]
    assert isinstance(step, QuestionsStepDef)
    assert step.questions is not None
    question = step.questions[0]
    if edit == "text":
        question.text = "A different question?"
    elif edit == "choices":
        question.choices = ["y"]
    elif edit == "free_text":
        question.allow_free_text = False
    elif edit == "required":
        question.required = True
    else:
        step.allow_skip = False
    dash = _dashboard()
    resumed, events = _RecoveryHelpers()._resume_engine(
        config, checkpoint, workflow_path, dashboard=dash, clock=_Clock()
    )

    with (
        patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
        pytest.raises(CheckpointError, match="incompatible"),
    ):
        await asyncio.wait_for(resumed.resume("ask", checkpoint=checkpoint), 2)

    assert dash.registrations == []
    assert _of(events, "gate_presented") == []


@pytest.mark.parametrize("invalid", ["finish", "missing_input", "empty_required_input"])
async def test_pending_question_rejects_invalid_selection(tmp_path: Path, invalid: str) -> None:
    config = _questions_config([QuestionDef(id="a", text="A?", default="yes", required=True)])
    checkpoint, workflow_path = await _checkpoint_pending_answer(
        tmp_path, config, value="__free_text__", additional_input={"answer": "yes"}
    )
    selected = checkpoint.active_gate["selected"]
    if invalid == "finish":
        selected["selected_value"] = "__finish__"
        selected["selected_input"] = {}
    elif invalid == "missing_input":
        selected["selected_input"] = {}
    else:
        selected["selected_input"] = {"answer": " \n "}
    resumed, _ = _RecoveryHelpers()._resume_engine(
        config, checkpoint, workflow_path, dashboard=_dashboard(), clock=_Clock()
    )

    with (
        patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
        pytest.raises(CheckpointError, match="incompatible"),
    ):
        await asyncio.wait_for(resumed.resume("ask", checkpoint=checkpoint), 2)


@pytest.mark.parametrize("pending", [False, True])
async def test_restored_gate_rejects_changed_option_input_field(
    tmp_path: Path, pending: bool
) -> None:
    config = _gate_config(choose="approve" if pending else "changes")
    helpers = _RecoveryHelpers()
    if pending:
        checkpoint, workflow_path = await _checkpoint_pending_answer(
            tmp_path, config, value="changes", additional_input={"feedback": "Please revise"}
        )
    else:
        checkpoint, workflow_path = await helpers._checkpoint_while_waiting(
            tmp_path, config, _Clock()
        )
    gate = config.agents[0]
    assert isinstance(gate, HumanGateStepDef)
    assert gate.options is not None
    gate.options[1].prompt_for = "reason"
    if not pending:
        assert gate.timeout is not None
        gate.timeout.additional_input = {"reason": "No response"}
    dash = _dashboard()
    resumed, events = helpers._resume_engine(
        config, checkpoint, workflow_path, dashboard=dash, clock=_Clock()
    )

    with pytest.raises(CheckpointError, match="selected_input" if pending else "fallback_input"):
        await resumed.resume("review", checkpoint=checkpoint)

    assert dash.registrations == []
    assert _of(events, "gate_presented") == []


@pytest.mark.parametrize(
    "corruption",
    [
        {"step_kind": []},
        {"step_kind": {}},
        {"selected": {"resolved_by": []}},
        {"selected": {"resolved_by": {}}},
        {
            "selected": {
                "resolved_by": "web",
                "selected_value": "approve",
                "selected_label": "Approve",
                "selected_input": {},
                "selected_target": None,
                "accepted_at": START + 300,
            }
        },
        {
            "selected": {
                "resolved_by": "timeout",
                "selected_value": "",
                "selected_label": "",
                "selected_input": {},
                "selected_target": None,
                "accepted_at": START + 299,
            }
        },
        {
            "selected": {
                "resolved_by": "timeout",
                "selected_value": "",
                "selected_label": "",
                "selected_input": {},
                "selected_target": None,
                "accepted_at": START + 301,
            }
        },
    ],
)
async def test_restored_gate_rejects_invalid_discriminators_and_acceptance_time(
    tmp_path: Path, corruption: dict[str, Any]
) -> None:
    config = _gate_config()
    helpers = _RecoveryHelpers()
    checkpoint, workflow_path = await helpers._checkpoint_while_waiting(tmp_path, config, _Clock())
    checkpoint.active_gate.update(corruption)
    resumed, _ = helpers._resume_engine(
        config, checkpoint, workflow_path, dashboard=_dashboard(), clock=_Clock()
    )

    with pytest.raises(CheckpointError, match="active_gate"):
        await resumed.resume("review", checkpoint=checkpoint)
