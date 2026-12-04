from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from conductor.config import load_config
from conductor.engine.checkpoint import CheckpointManager
from conductor.engine.workflow import WorkflowEngine
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.exceptions import TemplateError
from tests.test_providers.test_copilot_decisions import (
    BOOL_ANSWER,
    USAGE,
    FakeTransport,
    _answers,
    _provider,
)


@pytest.mark.parametrize("counter", ["inputTokens", "outputTokens", "cachedInputTokens"])
async def test_negative_usage_cannot_reduce_cost_or_enter_checkpoint(
    counter: str, tmp_path: Path
) -> None:
    path = tmp_path / "workflow.yaml"
    path.write_text(
        """
workflow:
  name: decision-accounting
  entry_point: triage
  runtime:
    provider: copilot
  cost:
    pricing:
      dm-small: {input_per_mtok: 1.0, output_per_mtok: 2.0, cache_read_per_mtok: 0.1}
agents:
  - name: triage
    type: decision
    context: A ticket
    questions:
      urgent: {kind: boolean, instructions: Urgent?}
    routes: [{to: stop}]
  - name: stop
    type: set
    value: "{{ missing.value }}"
    routes: [{to: $end}]
"""
    )
    transport = FakeTransport()
    transport.handlers["decisions.ask"] = lambda _: _answers(
        BOOL_ANSWER, usage={**USAGE, counter: -1_000_000}
    )
    provider, _ = _provider(transport)
    emitter = WorkflowEventEmitter()
    events: list[WorkflowEvent] = []
    emitter.subscribe(events.append)
    engine = WorkflowEngine(load_config(path), provider, workflow_path=path, event_emitter=emitter)

    with (
        patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
        pytest.raises(TemplateError),
    ):
        await engine.run({})

    stored = engine.context.agent_outputs["triage"]
    assert stored["error_kind"] == "upstreamProtocol"
    assert stored["usage"] is None
    summary = engine.usage_tracker.get_summary()
    assert summary.agents == []
    assert summary.total_cost_usd in (None, 0)
    completed = next(event for event in events if event.type == "agent_completed")
    assert completed.data["cost_usd"] is None
    assert completed.data.get("input_tokens") is None
    assert engine._last_checkpoint_path is not None
    checkpoint = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
    assert checkpoint.context["agent_outputs"]["triage"] == stored
    assert checkpoint.current_agent == "stop"
