"""End-to-end coverage for Copilot ``session_key`` continuity (#665).

``tests/test_providers/test_copilot_session_key.py`` exercises the provider
directly. These tests pin what is invisible from there: the engine drives a
loop-back and a hand-off through one provider instance, and the checkpoint hop
(``_collect_provider_sessions`` → ``copilot_session_ids`` →
``set_resume_session_ids``) carries the keyed map even though Copilot exports
automatic recovery as structured records rather than a session map.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from conductor.config.loader import load_workflow
from conductor.engine.workflow import WorkflowEngine
from conductor.providers.copilot import CopilotProvider
from conductor.providers.registry import ProviderRegistry
from conductor.session_resume import COPILOT_SESSION_KEY_NAMESPACE
from tests.test_providers.copilot_session_harness import scripted_provider
from tests.test_providers.test_copilot_session_key import MetadataClient

_WORKFLOW = """
workflow:
  name: copilot-session-key-loopback
  entry_point: investigate
  runtime:
    provider: copilot
    default_model: gpt-5
  limits:
    max_iterations: 12
agents:
  - name: investigate
    session_key: investigation
    prompt: "TASK:investigate"
    routes:
      - to: verify
  - name: verify
    type: script
    command: sh
    args: ["-c", "n=$(cat {counter} 2>/dev/null || echo 0); n=$((n+1)); \
echo $n > {counter}; [ $n -ge 3 ] && exit 0 || exit 1"]
    routes:
      - to: investigate
        when: "{{{{ verify.output.exit_code != 0 }}}}"
      - to: summarize
  - name: summarize
    session_key: investigation
    prompt: "TASK:summarize"
    routes:
      - to: $end
output:
  summary: "{{{{ summarize.output.result }}}}"
"""


@pytest.fixture
def workflow_file(tmp_path: Path) -> Path:
    counter = tmp_path.joinpath("counter").as_posix()
    path = tmp_path / "loopback.yaml"
    path.write_text(_WORKFLOW.format(counter=counter))
    return path


class TestLoopBackContinuity:
    async def test_loop_back_and_hand_off_share_one_session(
        self, workflow_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``investigate`` runs three times and ``summarize`` inherits the same
        session: one create, three resumes."""
        client = MetadataClient()
        provider = scripted_provider(client, monkeypatch)
        config = load_workflow(workflow_file)

        engine = WorkflowEngine(config, provider=provider, workflow_path=workflow_file)
        await engine.run({})

        assert [sid for sid, _ in client.creates] == ["sid-1"]
        assert [sid for sid, _ in client.resumes] == ["sid-1", "sid-1", "sid-1"]
        assert [marker for marker, _ in client.answered] == [
            "investigate",
            "investigate",
            "investigate",
            "summarize",
        ]


class TestCheckpointWiring:
    async def test_checkpoint_captures_the_keyed_map(
        self,
        workflow_file: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
        config = load_workflow(workflow_file)
        provider = CopilotProvider()
        stored_key = f'{COPILOT_SESSION_KEY_NAMESPACE}["investigation", "/repo", "abc"]'
        provider.set_resume_session_ids({stored_key: "sid-1"})

        engine = WorkflowEngine(config, provider=provider, workflow_path=workflow_file)
        path = engine._write_checkpoint(error=None, trigger="periodic")

        assert path is not None
        saved: dict[str, Any] = json.loads(Path(path).read_text())["copilot_session_ids"]
        assert saved == {stored_key: "sid-1"}

    async def test_agent_name_entries_are_still_not_checkpointed(
        self,
        workflow_file: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Copilot's per-agent-name map is not recovery state (#722)."""
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
        config = load_workflow(workflow_file)
        provider = CopilotProvider()
        provider._session_ids["investigate"] = "sid-9"

        engine = WorkflowEngine(config, provider=provider, workflow_path=workflow_file)
        path = engine._write_checkpoint(error=None, trigger="periodic")

        assert path is not None
        assert json.loads(Path(path).read_text())["copilot_session_ids"] == {}

    async def test_registry_restores_the_map_into_a_new_provider(self, workflow_file: Path) -> None:
        config = load_workflow(workflow_file)
        stored_key = f'{COPILOT_SESSION_KEY_NAMESPACE}["investigation", "/repo", "abc"]'

        async with ProviderRegistry(config, mcp_servers=None) as registry:
            registry.set_resume_session_ids({stored_key: "sid-1"})
            provider = await registry._get_or_create_provider(registry.default_provider_type)

        assert provider.get_session_ids() == {stored_key: "sid-1"}
