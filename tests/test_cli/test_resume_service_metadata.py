"""Service ownership survives real run/checkpoint/resume cycles."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from conductor.cli import run as run_module
from conductor.engine.checkpoint import CheckpointManager
from conductor.exceptions import HumanGatePolicyError
from conductor.fleet.records import (
    read_terminal_records,
    remove_terminal_record,
)
from conductor.providers.copilot import CopilotProvider
from conductor.redaction import REDACTED_MARKER, RunRedactor

SERVICE_METADATA = {
    "conductor_service": "true",
    "conductor_service_monitor": "nightly",
    "conductor_service_spec": "abc123",
    "conductor_service_due_at": "2026-12-07T02:00:00-05:00",
    "conductor_service_missed": "true",
}

WORKFLOW = """\
workflow:
  name: service-resume
  entry_point: approve
agents:
  - name: approve
    type: human_gate
    prompt: "Approve?"
    options:
      - label: Approved
        value: yes
        route: $end
output:
  result: "{{ approve.output.selected }}"
"""


@pytest.fixture(autouse=True)
def isolate_launcher(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "CONDUCTOR_WEB_BG",
        "CONDUCTOR_WEB_PORT",
        "CONDUCTOR_RUN_ID",
        "CONDUCTOR_BG_STDERR_LOG",
        "CONDUCTOR_BG_STDOUT_LOG",
        "CONDUCTOR_SELF_RUN_ID",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    ("source", "redact"),
    [("checkpoint", False), ("terminal", False), ("log", False), ("checkpoint", True)],
)
async def test_service_metadata_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, redact: bool
) -> None:
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(WORKFLOW, encoding="utf-8")
    provider = CopilotProvider(mock_handler=lambda *_: {})
    with (
        patch("conductor.providers.registry.create_provider", return_value=provider),
        pytest.raises(HumanGatePolicyError),
    ):
        await run_module.run_workflow_async(
            workflow,
            {},
            metadata={**SERVICE_METADATA, "launch_only": "omit", "count": 3},
            gates="fail",
            no_interactive=True,
            exit_on_completion=True,
        )

    [original] = read_terminal_records()
    checkpoint_path = CheckpointManager.find_latest_checkpoint(workflow)
    assert checkpoint_path is not None
    checkpoint = CheckpointManager.load_checkpoint(checkpoint_path)
    assert checkpoint.service_metadata == SERVICE_METADATA
    assert checkpoint.run_id == original.run_id
    original_log = Path(checkpoint.event_log_path)
    assert original_log.is_file()
    if source != "checkpoint":
        payload = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        payload.pop("service_metadata")
        checkpoint_path.write_text(json.dumps(payload), encoding="utf-8")
        assert CheckpointManager.load_checkpoint(checkpoint_path).service_metadata == {}
    if source != "terminal":
        assert remove_terminal_record(original.run_id)
    if source != "log":
        original_log.unlink()
        assert not original_log.exists()
    else:
        nested = {
            "type": "workflow_started",
            "data": {
                "subworkflow_path": "child",
                "metadata": {"conductor_service_monitor": "wrong"},
            },
        }
        later = {
            "type": "workflow_started",
            "data": {"metadata": {**SERVICE_METADATA, "conductor_service_monitor": "wrong"}},
        }
        original_log.write_text(
            json.dumps(nested)
            + "\n"
            + original_log.read_text(encoding="utf-8")
            + json.dumps(later)
            + "\n",
            encoding="utf-8",
        )

    expected = dict(SERVICE_METADATA)
    if redact:
        prepare_secrets = run_module._prepare_run_secrets

        def prepare_with_secret(*args: Any, **kwargs: Any) -> Any:
            cache, redactor, uses = prepare_secrets(*args, **kwargs)
            redactor.register(["nightly"])
            return cache, redactor, uses

        monkeypatch.setattr(run_module, "_prepare_run_secrets", prepare_with_secret)
        expected["conductor_service_monitor"] = REDACTED_MARKER

    with patch(
        "conductor.providers.registry.create_provider",
        return_value=CopilotProvider(mock_handler=lambda *_: {}),
    ):
        await run_module.resume_workflow_async(
            checkpoint_path=checkpoint_path,
            gates="skip",
            no_interactive=True,
            exit_on_completion=True,
        )

    [resumed] = read_terminal_records()
    assert resumed.run_id == original.run_id
    assert resumed.status == "success"
    assert resumed.service == expected
    events = [
        json.loads(line)
        for line in Path(resumed.event_log_path).read_text(encoding="utf-8").splitlines()
    ]
    started = [event for event in events if event["type"] == "workflow_started"]
    assert started[-1]["data"]["metadata"] == expected
    assert not checkpoint_path.exists()


async def test_checkpoint_service_metadata_preserves_keys_during_redaction(tmp_path: Path) -> None:
    from conductor.engine.context import WorkflowContext
    from conductor.engine.limits import LimitEnforcer

    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(WORKFLOW, encoding="utf-8")
    redactor = RunRedactor()
    redactor.register(["service_metadata", "conductor_service", "nightly"])
    metadata = {**SERVICE_METADATA, "ordinary": "omit", "conductor_service_object": {"nested": 1}}
    checkpoint_path = CheckpointManager.save_checkpoint(
        workflow_path=workflow,
        context=WorkflowContext(workflow_inputs={}),
        limits=LimitEnforcer(max_iterations=10),
        current_agent="approve",
        error=RuntimeError("stop"),
        inputs={},
        service_metadata=metadata,
        redactor=redactor,
    )
    assert checkpoint_path is not None
    assert CheckpointManager.load_checkpoint(checkpoint_path).service_metadata == {
        **SERVICE_METADATA,
        "conductor_service_monitor": REDACTED_MARKER,
    }
    assert metadata["conductor_service_monitor"] == "nightly"
