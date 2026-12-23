"""The Copilot ``session_key`` slot guard reaches what ``conductor validate`` cannot (#665).

A ``type: workflow`` agent cannot carry a ``session_key``, so the static
shared-key check never fires for one, yet a sub-workflow shares its parent's
provider. A concurrent ``for_each`` over a sub-workflow whose inner agent is
keyed would continue one Copilot session from two iterations at once; only the
provider's in-flight guard sees it.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from conductor.config.loader import load_workflow
from conductor.engine.workflow import WorkflowEngine
from tests.test_providers.copilot_session_harness import ScriptedSession, scripted_provider
from tests.test_providers.test_copilot_session_key import MetadataClient

_PARENT_FANOUT = """
workflow:
  name: parent-fanout
  entry_point: seed
  runtime:
    provider: copilot
    default_model: gpt-5
  limits:
    max_iterations: 20
for_each:
  - name: fan
    type: for_each
    source: seed.output.items
    as: item
    max_concurrent: 2
    agent:
      name: runner
      type: workflow
      workflow: ./child.yaml
      input_mapping:
        topic: "{{ item }}"
    routes:
      - to: $end
agents:
  - name: seed
    type: set
    values:
      items: '["alpha", "beta"]'
    routes:
      - to: fan
output:
  count: "{{ fan.outputs | length }}"
"""

_CHILD_KEYED = """
workflow:
  name: child-keyed
  entry_point: work
  runtime:
    provider: copilot
    default_model: gpt-5
  input:
    topic:
      type: string
      required: true
agents:
  - name: work
    session_key: shared
    prompt: "TASK:work {{ workflow.input.topic }}"
    routes:
      - to: $end
output:
  answer: "{{ work.output.result }}"
"""


class _SlowClient(MetadataClient):
    """Holds each answer open long enough for a sibling iteration to start."""

    async def respond(self, session: ScriptedSession, prompt: str) -> None:
        await asyncio.sleep(0.2)
        await super().respond(session, prompt)


@pytest.fixture
def fanout_workflow(tmp_path: Path) -> Path:
    (tmp_path / "child.yaml").write_text(_CHILD_KEYED)
    parent = tmp_path / "parent.yaml"
    parent.write_text(_PARENT_FANOUT)
    return parent


async def _run(workflow: Path, client: MetadataClient, monkeypatch: pytest.MonkeyPatch) -> Any:
    provider = scripted_provider(client, monkeypatch)
    config = load_workflow(workflow)
    engine = WorkflowEngine(config, provider=provider, workflow_path=workflow)
    return await engine.run({})


async def test_overlapping_iterations_are_refused(
    fanout_workflow: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _SlowClient()

    with pytest.raises(Exception) as exc:
        await _run(fanout_workflow, client, monkeypatch)

    assert "still running" in str(exc.value)
    # The refused sibling never reached the SDK.
    assert len(client.creates) + len(client.resumes) == 1


async def test_a_serial_fan_out_continues_one_session(
    fanout_workflow: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard catches overlap, not sharing: run one iteration at a time,
    the same workflow is the supported way to reuse a session."""
    fanout_workflow.write_text(
        fanout_workflow.read_text().replace("max_concurrent: 2", "max_concurrent: 1")
    )
    client = _SlowClient()

    await _run(fanout_workflow, client, monkeypatch)

    assert [sid for sid, _ in client.creates] == ["sid-1"]
    assert [sid for sid, _ in client.resumes] == ["sid-1"]
