"""End-to-end integration test for dialog mode.

Exercises the real `WorkflowEngine` path: agent executes → evaluator triggers →
dialog handler runs the conversation → agent re-executes with the dialog
transcript injected into its guidance section. Pure-mock all I/O so there's no
SDK or network dependency.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from conductor.config.schema import (
    AgentDef,
    ContextConfig,
    CostConfig,
    DialogConfig,
    LimitsConfig,
    OutputField,
    PricingOverride,
    RouteDef,
    RuntimeConfig,
    ValidatorConfig,
    WorkflowConfig,
    WorkflowDef,
)
from conductor.engine.workflow import WorkflowEngine
from conductor.exceptions import BudgetExceededError
from conductor.gates.dialog import DialogMessage, DialogResult
from conductor.providers.base import AgentOutput
from conductor.providers.copilot import CopilotProvider


@pytest.mark.asyncio
async def test_dialog_triggers_then_re_executes_with_transcript() -> None:
    """Full integration: dialog triggers → user converses → agent re-runs with transcript.

    Asserts that:
    - the agent runs twice (initial output + post-dialog re-execution)
    - the second run's rendered prompt contains the dialog transcript
    """
    captured_prompts: list[str] = []
    handler_call_count = 0

    def mock_handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
        nonlocal handler_call_count
        handler_call_count += 1
        captured_prompts.append(prompt)
        if handler_call_count == 1:
            return {"answer": "I'm uncertain about the constraints."}
        return {"answer": "After our chat, the answer is X."}

    provider = CopilotProvider(mock_handler=mock_handler)

    # Mock the provider's dialog-turn API used by both the evaluator and
    # the dialog handler. The order of calls is:
    #   1. evaluator.evaluate() -> returns trigger=true JSON
    #   2. dialog handler turn 1 -> returns agent reply with terminal READY marker
    dialog_turn_responses = [
        '{"trigger": true, "reason": "uncertain", "question": "What did you mean by X?"}',
        "Got it, ready to proceed. [READY_TO_CONTINUE]",
    ]
    provider.execute_dialog_turn = AsyncMock(side_effect=dialog_turn_responses)  # type: ignore[method-assign]

    config = WorkflowConfig(
        workflow=WorkflowDef(
            name="dialog-integration",
            entry_point="advisor",
            runtime=RuntimeConfig(provider="copilot"),
            context=ContextConfig(mode="accumulate"),
            limits=LimitsConfig(max_iterations=5),
        ),
        agents=[
            AgentDef(
                name="advisor",
                model="gpt-4",
                prompt="Advise on: {{ workflow.input.topic }}",
                output={"answer": OutputField(type="string")},
                dialog=DialogConfig(trigger_prompt="Trigger if the agent is uncertain"),
                routes=[RouteDef(to="$end")],
            ),
        ],
        output={"answer": "{{ advisor.output.answer }}"},
    )

    engine = WorkflowEngine(config, provider)

    # Engage in CLI mode: patch the dialog handler's interactive prompts.
    with (
        patch.object(
            engine._dialog_handler,
            "_ask_engagement",
            new_callable=AsyncMock,
            return_value="engage",
        ),
        patch.object(
            engine._dialog_handler,
            "_get_user_input",
            new_callable=AsyncMock,
            # First: user's content message; second: 'yes' to approve agent's continue proposal.
            side_effect=["please clarify the constraints", "yes"],
        ),
    ):
        result = await engine.run({"topic": "production rollout"})

    # The agent must have been called twice (initial + re-execute after dialog)
    assert handler_call_count == 2, (
        f"Expected agent to run twice, got {handler_call_count}. "
        "Dialog re-execution did not happen."
    )

    # Workflow output reflects the post-dialog answer
    assert result["answer"] == "After our chat, the answer is X."

    # The re-execution prompt MUST contain the dialog transcript markers
    re_execution_prompt = captured_prompts[1]
    assert "--- DIALOG WITH USER ---" in re_execution_prompt
    assert "--- END DIALOG ---" in re_execution_prompt
    assert "please clarify the constraints" in re_execution_prompt


@pytest.mark.parametrize(
    ("dialog", "rerun_fails", "expected"),
    [
        pytest.param(
            DialogResult(
                dialog_id="d", messages=[DialogMessage(role="user", content="Use the EU region")]
            ),
            False,
            [("advisor", 1000, 100), ("advisor", 2000, 200)],
            id="re-executed",
        ),
        pytest.param(
            DialogResult(
                dialog_id="d", messages=[DialogMessage(role="user", content="Use the EU region")]
            ),
            True,
            [("advisor", 1000, 100)],
            id="re-execution-fails",
        ),
        pytest.param(
            DialogResult(dialog_id="d", user_declined=True),
            False,
            [("advisor", 1000, 100)],
            id="declined",
        ),
    ],
)
async def test_dialog_counts_usage_of_every_attempt_once(
    monkeypatch: pytest.MonkeyPatch,
    dialog: DialogResult,
    rerun_fails: bool,
    expected: list[tuple[str, int, int]],
) -> None:
    """The answer a dialog replaces was still billed, so its usage stays in the summary."""
    engine, _ = _dialog_engine(monkeypatch, rerun_fails=rerun_fails)

    with patch.object(engine._dialog_handler, "handle_dialog", AsyncMock(return_value=dialog)):
        await engine.run({})

    usage = engine.usage_tracker.get_summary()
    rows = [(r.agent_name, r.input_tokens, r.output_tokens) for r in usage.agents]
    assert rows == expected
    # Attempt n takes n seconds, and no second counts twice.
    assert usage.total_elapsed_seconds == (1.0 if dialog.user_declined else 3.0)


async def test_answer_without_usage_leaves_its_time_in_the_next_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An answer without token counts has no row, so the row that is left covers both."""
    engine, _ = _dialog_engine(monkeypatch, tokens=0)
    dialog = DialogResult(
        dialog_id="d", messages=[DialogMessage(role="user", content="Use the EU region")]
    )

    with patch.object(engine._dialog_handler, "handle_dialog", AsyncMock(return_value=dialog)):
        await engine.run({})

    rows = engine.usage_tracker.get_summary().agents
    assert [(r.agent_name, r.elapsed_seconds) for r in rows] == [("advisor", 3.0)]


async def test_budget_stops_a_dialog_before_the_answer_is_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first answer costs $0.70 of a $0.50 budget, so no second call starts."""
    limits = LimitsConfig(budget_usd=0.50, budget_mode="enforce")
    engine, attempts = _dialog_engine(monkeypatch, limits=limits)
    dialog = DialogResult(
        dialog_id="d", messages=[DialogMessage(role="user", content="Use the EU region")]
    )

    with (
        patch.object(engine._dialog_handler, "handle_dialog", AsyncMock(return_value=dialog)),
        pytest.raises(BudgetExceededError) as stop,
    ):
        await engine.run({})

    assert attempts == [1]
    assert stop.value.spent_usd == pytest.approx(0.70)
    # The stop is not handled as a failed dialog, which would carry on with the first answer.
    assert "advisor" not in engine.context.agent_outputs
    rows = engine.usage_tracker.get_summary().agents
    assert [(r.agent_name, r.input_tokens, r.elapsed_seconds) for r in rows] == [
        ("advisor", 1000, 1.0)
    ]


async def test_validator_row_times_only_the_attempt_it_rejects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The validator rejects attempt 2, so its row must not repeat the second of attempt 1."""
    engine, attempts = _dialog_engine(monkeypatch, validator=ValidatorConfig(criteria="check"))
    dialog = DialogResult(
        dialog_id="d", messages=[DialogMessage(role="user", content="Use the EU region")]
    )

    with patch.object(engine._dialog_handler, "handle_dialog", AsyncMock(return_value=dialog)):
        await engine.run({})

    assert attempts == [1, 2, 3]
    rejected = [
        (r.input_tokens, r.elapsed_seconds)
        for r in engine.usage_tracker.get_summary().agents
        if r.agent_name == "advisor (validator)" and r.input_tokens
    ]
    assert rejected == [(2000, 2.0)]


def _dialog_engine(
    monkeypatch: pytest.MonkeyPatch,
    *,
    rerun_fails: bool = False,
    tokens: int = 1000,
    validator: ValidatorConfig | None = None,
    limits: LimitsConfig | None = None,
) -> tuple[WorkflowEngine, list[int]]:
    """Build an engine whose attempt ``n`` takes ``n`` seconds and triggers a dialog."""
    started: list[int] = []
    monkeypatch.setattr("conductor.engine.workflow._time.time", lambda: 100.0 + sum(started))

    async def execute(*, agent: AgentDef, **kwargs: Any) -> AgentOutput:
        if "passed" in (agent.output or {}):
            return AgentOutput(
                content={"passed": False, "issues": ["Name it"]}, raw_response="", model="judge"
            )
        attempts = len(started) + 1
        started.append(attempts)
        if attempts == 2 and rerun_fails:
            raise RuntimeError("provider unavailable")
        return AgentOutput(
            content={"answer": f"v{attempts}"},
            raw_response="",
            model="gpt-4",
            input_tokens=tokens * attempts,
            output_tokens=tokens // 10 * attempts,
        )

    provider = CopilotProvider(mock_handler=lambda a, p, c: {})
    provider.execute = execute  # type: ignore[method-assign]
    provider.execute_dialog_turn = AsyncMock(  # type: ignore[method-assign]
        return_value='{"trigger": true, "reason": "unsure", "question": "Which region?"}'
    )
    config = WorkflowConfig(
        workflow=WorkflowDef(
            name="dialog-usage",
            entry_point="advisor",
            runtime=RuntimeConfig(provider="copilot"),
            limits=limits or LimitsConfig(),
            cost=CostConfig(
                pricing={"gpt-4": PricingOverride(input_per_mtok=200.0, output_per_mtok=5000.0)}
            ),
        ),
        agents=[
            AgentDef(
                name="advisor",
                model="gpt-4",
                prompt="Advise",
                output={"answer": OutputField(type="string")},
                dialog=DialogConfig(trigger_prompt="Trigger if the agent is uncertain"),
                validator=validator,
                routes=[RouteDef(to="$end")],
            ),
        ],
        output={"answer": "{{ advisor.output.answer }}"},
    )
    return WorkflowEngine(config, provider), started
