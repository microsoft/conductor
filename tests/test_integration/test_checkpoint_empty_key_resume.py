"""Checkpoint recovery for interrupted for-each items with empty string keys."""

from __future__ import annotations

from pathlib import Path

import pytest

from conductor.cli.run import _run_with_stop_signal
from conductor.config.loader import load_workflow
from conductor.engine.checkpoint import CheckpointManager
from conductor.engine.workflow import WorkflowEngine
from conductor.exceptions import ExecutionError
from tests.test_providers.copilot_session_harness import (
    ScriptedCopilotClient,
    StopWhen,
    load_latest,
    resumed_engine,
    scripted_provider,
)

_WORKFLOW = """
workflow:
  name: empty-key
  entry_point: seed
  runtime:
    provider: copilot
    default_model: gpt-5
agents:
  - name: seed
    type: set
    values:
      items: '[{"id": "done", "name": "done"}, {"id": "", "name": "pending"}]'
    routes:
      - to: fan
for_each:
  - name: fan
    type: for_each
    source: seed.output.items
    as: item
    key_by: id
    max_concurrent: 1
    agent:
      name: worker
      prompt: "TASK:{{ item.name }}"
    routes:
      - to: $end
output:
  finished: "yes"
"""


async def test_interrupted_empty_key_item_resumes_its_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoints = tmp_path / "checkpoints"
    checkpoints.mkdir()
    monkeypatch.setattr(CheckpointManager, "get_checkpoints_dir", lambda: checkpoints)
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(_WORKFLOW, encoding="utf-8")
    client = ScriptedCopilotClient()
    client.hang_once.add("pending")
    engine = WorkflowEngine(
        load_workflow(workflow),
        scripted_provider(client, monkeypatch),
        workflow_path=workflow,
    )

    with pytest.raises(ExecutionError, match="stopped by user"):
        await _run_with_stop_signal(engine, {}, StopWhen(client.hung))
    checkpoint = load_latest(engine)

    assert checkpoint.current_agent == "fan"
    (record,) = checkpoint.provider_resume_sessions
    assert record["identity"]["item_key"] == ""
    assert record["identity"]["item_index"] == 1
    pending_session = record["session"]

    resumed = resumed_engine(workflow, checkpoint, provider=scripted_provider(client, monkeypatch))
    await resumed.resume(checkpoint.current_agent, checkpoint=checkpoint)

    assert [sid for sid, _ in client.resumes] == [pending_session]
    assert [sid for marker, sid in client.answered if marker == "pending"] == [pending_session]
    done_sessions = [sid for marker, sid in client.answered if marker == "done"]
    assert len(done_sessions) == 2
    assert done_sessions[0] != done_sessions[1]
