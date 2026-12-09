"""Checkpoint resume continues only the interrupted invocation's provider session.

Regression coverage for #722: resume used to restore every Copilot session
recorded by agent name and then resume the same session for every later agent
with that name — a reused child workflow's ``reviewer``, a loop-back to the
same agent — so later invocations ran on the wrong model with a growing
context. These tests drive the real provider session selection through a
scripted SDK client (``mock_handler`` would bypass it) and count every
``create_session`` / ``resume_session`` call.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from conductor.cli.run import _resume_with_stop_signal, _run_with_stop_signal
from conductor.config.loader import load_workflow
from conductor.engine.checkpoint import CheckpointData, CheckpointManager
from conductor.engine.validator import OutputValidator, ValidationOutcome, ValidatorInterrupted
from conductor.engine.workflow import WorkflowEngine
from conductor.exceptions import ExecutionError, ProviderError
from conductor.gates.human import GateResponse
from conductor.providers.hermes import HermesProvider
from conductor.providers.registry import ProviderRegistry
from conductor.session_resume import ResumeRecord
from tests.test_providers.copilot_session_harness import (
    ScriptedCopilotClient,
    StopWhen,
    load_latest,
    resumed_engine,
    scripted_provider,
)

_REUSABLE = """
workflow:
  name: reusable-review
  entry_point: plan
  runtime:
    provider: copilot
    default_model: gpt-5
  limits:
    max_iterations: 30
agents:
  - name: plan
    prompt: "TASK:plan"
    routes:
      - to: review_fast
  - name: review_fast
    type: workflow
    workflow: ./fast_review.yaml
    routes:
      - to: gate
  - name: gate
    type: human_gate
    prompt: Review again in depth?
    options:
      - label: Deep review
        value: deep
        route: review_deep
      - label: Done
        value: done
        route: $end
  - name: review_deep
    type: workflow
    workflow: ./deep_review.yaml
    routes:
      - to: $end
output:
  finished: "yes"
"""

_CHILD = """
workflow:
  name: {name}
  entry_point: reviewer
  runtime:
    provider: copilot
    default_model: gpt-5
agents:
  - name: reviewer
    model: {model}
    prompt: "TASK:{marker}"
    routes:
      - to: $end
output:
  review: "{{{{ reviewer.output.result }}}}"
"""

_LOOP = """
workflow:
  name: loop-review
  entry_point: work
  runtime:
    provider: copilot
    default_model: gpt-5
  limits:
    max_iterations: 30
agents:
  - name: work
    model: {model}
    prompt: "TASK:work"
    routes:
      - to: gate
  - name: gate
    type: human_gate
    prompt: Again?
    options:
      - label: Again
        value: again
        route: work
      - label: Done
        value: done
        route: $end
output:
  finished: "yes"
"""

_GROUPS = """
workflow:
  name: grouped
  entry_point: seed
  runtime:
    provider: copilot
    default_model: gpt-5
  limits:
    max_iterations: 30
agents:
  - name: seed
    type: set
    values:
      items: '["a", "b"]'
    routes:
      - to: team
  - name: alpha
    prompt: "TASK:alpha"
  - name: beta
    prompt: "TASK:beta"
parallel:
  - name: team
    agents: [alpha, beta]
    failure_mode: fail_fast
    routes:
      - to: fan
for_each:
  - name: fan
    type: for_each
    source: seed.output.items
    as: item
    max_concurrent: 2
    failure_mode: fail_fast
    agent:
      name: worker
      prompt: "TASK:item-{{ item }}"
    routes:
      - to: $end
output:
  finished: "yes"
"""

_MIXED = """
workflow:
  name: mixed
  entry_point: research
  runtime:
    provider: copilot
    default_model: gpt-5
  limits:
    max_iterations: 30
agents:
  - name: research
    provider: hermes
    model: hermes-model
    prompt: "TASK:research"
    routes:
      - to: write
  - name: write
    prompt: "TASK:write"
    routes:
      - to: gate
  - name: gate
    type: human_gate
    prompt: Again?
    options:
      - label: Again
        value: again
        route: research
      - label: Done
        value: done
        route: $end
output:
  finished: "yes"
"""


@pytest.fixture(autouse=True)
def checkpoints_dir(tmp_path: Path) -> Any:
    directory = tmp_path / "checkpoints"
    directory.mkdir()
    with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=directory):
        yield directory


def _write(tmp_path: Path, text: str, name: str = "workflow.yaml") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _reusable(tmp_path: Path) -> Path:
    _write(
        tmp_path,
        _CHILD.format(name="fast-review", model="gpt-5-mini", marker="fast"),
        "fast_review.yaml",
    )
    _write(
        tmp_path,
        _CHILD.format(name="deep-review", model="claude-sonnet-4.5", marker="deep"),
        "deep_review.yaml",
    )
    return _write(tmp_path, _REUSABLE)


def _answer_gate(engine: WorkflowEngine, answers: list[str]) -> None:
    async def prompt(gate_prompt: Any) -> GateResponse:
        value = answers.pop(0)
        return GateResponse(value=value, label=value)

    engine.gate_handler.prompt = prompt  # type: ignore[method-assign]


def _block_gate(engine: WorkflowEngine, reached: asyncio.Event) -> None:
    async def prompt(gate_prompt: Any) -> GateResponse:
        reached.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    engine.gate_handler.prompt = prompt  # type: ignore[method-assign]


async def _stop_run(engine: WorkflowEngine, stop: asyncio.Event) -> CheckpointData:
    with pytest.raises(ExecutionError, match="stopped by user"):
        await _run_with_stop_signal(engine, {}, StopWhen(stop))
    return load_latest(engine)


async def _stop_resume(
    engine: WorkflowEngine, checkpoint: CheckpointData, stop: asyncio.Event
) -> CheckpointData:
    with pytest.raises(ExecutionError, match="stopped by user"):
        await _resume_with_stop_signal(
            engine, checkpoint.current_agent, StopWhen(stop), checkpoint=checkpoint
        )
    return load_latest(engine)


def _answered_sessions(client: ScriptedCopilotClient, marker: str) -> list[str]:
    return [sid for answered, sid in client.answered if answered == marker]


class TestReusableChildAndGate:
    async def test_uninterrupted_run_creates_one_session_per_invocation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workflow = _reusable(tmp_path)
        client = ScriptedCopilotClient()
        engine = WorkflowEngine(
            load_workflow(workflow),
            scripted_provider(client, monkeypatch),
            workflow_path=workflow,
        )
        _answer_gate(engine, ["deep"])

        await engine.run({})

        assert client.resumes == []
        assert client.created_models() == ["gpt-5", "gpt-5-mini", "claude-sonnet-4.5"]

    async def test_stop_at_gate_resumes_no_session_and_later_child_runs_fresh(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        workflow = _reusable(tmp_path)
        client = ScriptedCopilotClient()
        engine = WorkflowEngine(
            load_workflow(workflow),
            scripted_provider(client, monkeypatch),
            workflow_path=workflow,
        )
        reached = asyncio.Event()
        _block_gate(engine, reached)

        checkpoint = await _stop_run(engine, reached)

        assert checkpoint.current_agent == "gate"
        # Every provider call before the gate completed: nothing is recoverable,
        # and no historical per-agent-name session is exported either.
        assert checkpoint.provider_resume_sessions == []
        assert checkpoint.copilot_session_ids == {}
        raw = json.loads(checkpoint.file_path.read_text(encoding="utf-8"))
        assert "provider_resume_sessions" not in raw

        resumed = resumed_engine(
            workflow, checkpoint, provider=scripted_provider(client, monkeypatch)
        )
        _answer_gate(resumed, ["deep"])
        with caplog.at_level(logging.WARNING):
            await resumed.resume(checkpoint.current_agent, checkpoint=checkpoint)

        assert client.resumes == []
        # The second child's same-named reviewer gets its own model and an
        # empty conversation instead of the first reviewer's session.
        assert client.created_models()[-1] == "claude-sonnet-4.5"
        (deep_sid,) = _answered_sessions(client, "deep")
        assert deep_sid not in _answered_sessions(client, "fast")
        assert len(client.sessions[deep_sid].prompts) == 1
        assert "not the configured model" not in caplog.text

    async def test_kill_inside_a_child_restarts_the_child_fresh(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workflow = _reusable(tmp_path)
        client = ScriptedCopilotClient()
        client.hang_once.add("fast")
        engine = WorkflowEngine(
            load_workflow(workflow),
            scripted_provider(client, monkeypatch),
            workflow_path=workflow,
        )

        checkpoint = await _stop_run(engine, client.hung)

        assert checkpoint.current_agent == "review_fast"
        # Nested invocations are never eligible: the child restarts from its
        # entry point, so pretending to restore its reviewer would be wrong.
        assert checkpoint.provider_resume_sessions == []

        resumed = resumed_engine(
            workflow, checkpoint, provider=scripted_provider(client, monkeypatch)
        )
        _answer_gate(resumed, ["deep"])
        await resumed.resume(checkpoint.current_agent, checkpoint=checkpoint)

        assert client.resumes == []
        fast_sessions = _answered_sessions(client, "fast")
        assert len(fast_sessions) == 1
        assert fast_sessions[0] != "sid-2"  # not the session the kill interrupted
        assert client.created_models()[-2:] == ["gpt-5-mini", "claude-sonnet-4.5"]


class TestRootInvocationRecovery:
    async def _interrupt_work(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str = "gpt-5"
    ) -> tuple[Path, ScriptedCopilotClient, CheckpointData]:
        workflow = _write(tmp_path, _LOOP.format(model=model))
        client = ScriptedCopilotClient()
        client.hang_once.add("work")
        engine = WorkflowEngine(
            load_workflow(workflow),
            scripted_provider(client, monkeypatch),
            workflow_path=workflow,
        )
        checkpoint = await _stop_run(engine, client.hung)
        return workflow, client, checkpoint

    async def test_mid_agent_kill_resumes_once_then_loop_backs_run_fresh(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workflow, client, checkpoint = await self._interrupt_work(tmp_path, monkeypatch)

        assert checkpoint.current_agent == "work"
        (record,) = checkpoint.provider_resume_sessions
        assert record["provider"] == "copilot"
        assert record["session"] == "sid-1"
        assert record["identity"]["step"] == "work"
        assert record["identity"]["iteration"] == 0

        resumed = resumed_engine(
            workflow, checkpoint, provider=scripted_provider(client, monkeypatch)
        )
        _answer_gate(resumed, ["again", "again", "done"])
        await resumed.resume(checkpoint.current_agent, checkpoint=checkpoint)

        ((resumed_sid, options),) = client.resumes
        assert resumed_sid == "sid-1"
        # The resumed session is re-sent the full current options.
        assert options["model"] == "gpt-5"
        assert options["events"] == {"streaming": True}
        # Each loop-back to the same agent is a new invocation with a new session.
        assert _answered_sessions(client, "work") == ["sid-1", "sid-2", "sid-3"]
        assert len(client.creates) == 3

    async def test_second_interruption_after_resume_is_recoverable_again(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workflow, client, checkpoint = await self._interrupt_work(tmp_path, monkeypatch)

        client.hang_once.add("work")
        client.hung.clear()
        resumed = resumed_engine(
            workflow, checkpoint, provider=scripted_provider(client, monkeypatch)
        )
        second = await _stop_resume(resumed, checkpoint, client.hung)

        (record,) = second.provider_resume_sessions
        assert record["session"] == "sid-1"

        final = resumed_engine(workflow, second, provider=scripted_provider(client, monkeypatch))
        _answer_gate(final, ["done"])
        await final.resume(second.current_agent, checkpoint=second)

        assert [sid for sid, _ in client.resumes] == ["sid-1", "sid-1"]
        assert _answered_sessions(client, "work") == ["sid-1"]

    async def test_changed_model_starts_fresh_with_a_warning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        workflow, client, checkpoint = await self._interrupt_work(tmp_path, monkeypatch)
        _write(tmp_path, _LOOP.format(model="claude-sonnet-4.5"))

        resumed = resumed_engine(
            workflow, checkpoint, provider=scripted_provider(client, monkeypatch)
        )
        _answer_gate(resumed, ["done"])
        with caplog.at_level(logging.WARNING, logger="conductor.providers.copilot"):
            await resumed.resume(checkpoint.current_agent, checkpoint=checkpoint)

        assert client.resumes == []
        assert client.created_models()[-1] == "claude-sonnet-4.5"
        assert "Skipping resume of Copilot session sid-1" in caplog.text
        assert "model changed from 'gpt-5' to 'claude-sonnet-4.5'" in caplog.text

    async def test_failed_resume_consumes_the_candidate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workflow, client, checkpoint = await self._interrupt_work(tmp_path, monkeypatch)
        client.resume_error = RuntimeError("session gone")

        resumed = resumed_engine(
            workflow, checkpoint, provider=scripted_provider(client, monkeypatch)
        )
        _answer_gate(resumed, ["again", "done"])
        await resumed.resume(checkpoint.current_agent, checkpoint=checkpoint)

        # One attempt, then fresh sessions — the loop-back never retries it.
        assert [sid for sid, _ in client.resumes] == ["sid-1"]
        assert _answered_sessions(client, "work") == ["sid-2", "sid-3"]


class TestGroupSlots:
    async def test_restart_retires_accepted_session_before_replacement_is_tracked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workflow = _write(tmp_path, _GROUPS)
        provider = scripted_provider(ScriptedCopilotClient(), monkeypatch)
        engine = WorkflowEngine(load_workflow(workflow), provider, workflow_path=workflow)
        engine._current_agent_name = "team"
        identity = engine._recovery_identity("team", member="alpha")
        assert identity is not None
        provider._recovery.track(ResumeRecord("copilot", identity, "accepted-partial-session"))
        engine._settle_invocation(identity)

        engine._restart_settled_invocation(identity)
        engine._save_checkpoint_on_failure(RuntimeError("replacement has not created a session"))

        assert load_latest(engine).provider_resume_sessions == []
        assert provider.get_resume_records()[0].session == "accepted-partial-session"

        replacement = ResumeRecord("copilot", identity, "replacement-session")
        provider._recovery.track(replacement)
        engine._save_checkpoint_on_failure(RuntimeError("replacement interrupted"))

        assert load_latest(engine).provider_resume_sessions == [replacement.to_dict()]

    @pytest.mark.parametrize(
        ("group_name", "member", "marker", "validator_member", "item_index"),
        [
            ("team", "alpha", "alpha", "beta", None),
            ("fan", "worker", "item-a", "worker[1]", 0),
        ],
        ids=["parallel", "for-each"],
    )
    async def test_validator_restart_keeps_replacement_member_recoverable(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        group_name: str,
        member: str,
        marker: str,
        validator_member: str,
        item_index: int | None,
    ) -> None:
        text = _GROUPS.replace(
            '    prompt: "TASK:beta"',
            '    prompt: "TASK:beta"\n    validator:\n      criteria: Check the result',
        ).replace(
            '      prompt: "TASK:item-{{ item }}"',
            '      prompt: "TASK:item-{{ item }}"\n'
            "      validator:\n        criteria: Check the result",
        )
        workflow = _write(tmp_path, text)
        client = ScriptedCopilotClient()
        engine = WorkflowEngine(
            load_workflow(workflow),
            scripted_provider(client, monkeypatch),
            workflow_path=workflow,
        )
        settled = asyncio.Event()
        original_settle = engine._settle_invocation
        interrupted_iteration: int | None = None
        restarts = 0

        def settle(identity: Any) -> None:
            original_settle(identity)
            if (
                identity is not None
                and identity.step == group_name
                and identity.member == member
                and identity.item_index == item_index
            ):
                settled.set()

        async def validate(self: Any, agent: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal interrupted_iteration
            if agent.name == validator_member and restarts == 0:
                await asyncio.wait_for(settled.wait(), timeout=5)
                interrupted_iteration = engine.context.current_iteration
                raise ValidatorInterrupted
            return ValidationOutcome(passed=True)

        async def restart(step_name: str) -> str:
            nonlocal restarts
            assert step_name == group_name
            assert engine.context.current_iteration == interrupted_iteration
            restarts += 1
            client.hang_once.add(marker)
            return step_name

        monkeypatch.setattr(engine, "_settle_invocation", settle)
        monkeypatch.setattr(engine, "_resume_interrupted_step", restart)
        monkeypatch.setattr(OutputValidator, "validate", validate)

        checkpoint = await asyncio.wait_for(_stop_run(engine, client.hung), timeout=10)

        assert restarts == 1
        assert checkpoint.current_agent == group_name
        assert checkpoint.context["current_iteration"] == interrupted_iteration
        (record,) = checkpoint.provider_resume_sessions
        identity = record["identity"]
        assert (identity["step"], identity["member"], identity["item_index"]) == (
            group_name,
            member,
            item_index,
        )
        assert identity["iteration"] == interrupted_iteration
        (completed_sid,) = _answered_sessions(client, marker)
        assert record["session"] != completed_sid
        assert record["session"] in client.sessions
        assert client.sessions[record["session"]].prompts

    async def test_parallel_member_slots_recover_independently(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workflow = _write(tmp_path, _GROUPS)
        client = ScriptedCopilotClient()
        client.hang_once.add("beta")
        engine = WorkflowEngine(
            load_workflow(workflow),
            scripted_provider(client, monkeypatch),
            workflow_path=workflow,
        )

        checkpoint = await _stop_run(engine, client.hung)

        assert checkpoint.current_agent == "team"
        (record,) = checkpoint.provider_resume_sessions
        assert record["identity"]["step"] == "team"
        assert record["identity"]["member"] == "beta"
        beta_sid = record["session"]

        resumed = resumed_engine(
            workflow, checkpoint, provider=scripted_provider(client, monkeypatch)
        )
        await resumed.resume(checkpoint.current_agent, checkpoint=checkpoint)

        assert [sid for sid, _ in client.resumes] == [beta_sid]
        alpha_runs = _answered_sessions(client, "alpha")
        # The completed member is replayed with a new session.
        assert len(alpha_runs) == 2 and alpha_runs[0] != alpha_runs[1]
        assert _answered_sessions(client, "beta") == [beta_sid]

    async def test_for_each_item_slots_recover_independently(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workflow = _write(tmp_path, _GROUPS)
        client = ScriptedCopilotClient()
        client.hang_once.add("item-b")
        engine = WorkflowEngine(
            load_workflow(workflow),
            scripted_provider(client, monkeypatch),
            workflow_path=workflow,
        )

        checkpoint = await _stop_run(engine, client.hung)

        assert checkpoint.current_agent == "fan"
        (record,) = checkpoint.provider_resume_sessions
        identity = record["identity"]
        assert (identity["step"], identity["member"]) == ("fan", "worker")
        assert (identity["item_key"], identity["item_index"]) == ("1", 1)
        item_b_sid = record["session"]

        resumed = resumed_engine(
            workflow, checkpoint, provider=scripted_provider(client, monkeypatch)
        )
        await resumed.resume(checkpoint.current_agent, checkpoint=checkpoint)

        assert [sid for sid, _ in client.resumes] == [item_b_sid]
        item_a_runs = _answered_sessions(client, "item-a")
        assert len(item_a_runs) == 2 and item_a_runs[0] != item_a_runs[1]
        assert _answered_sessions(client, "item-b") == [item_b_sid]


class _FakeHermesAgent:
    """Stand-in for ``run_agent.AIAgent`` that records each conversation."""

    runs: list[dict[str, Any]]
    script: list[Callable[[list[dict[str, Any]] | None], dict[str, Any]]]

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    def run_conversation(
        self,
        prompt: str,
        system_message: str | None = None,
        conversation_history: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        type(self).runs.append(
            {"prompt": prompt, "history": conversation_history, "model": self.kwargs.get("model")}
        )
        if type(self).script:
            return type(self).script.pop(0)(conversation_history)
        return _hermes_result(prompt)

    def interrupt(self) -> None:
        return None


def _hermes_result(prompt: str, *, failed: bool = False) -> dict[str, Any]:
    return {
        "final_response": None if failed else "researched",
        "failed": failed,
        "error": "upstream failure" if failed else None,
        "completed": not failed,
        "partial": False,
        "messages": [{"role": "user", "content": prompt}, {"role": "assistant", "content": "x"}],
        "api_calls": 1,
        "model": "hermes-model",
        "input_tokens": 1,
        "output_tokens": 1,
        "total_tokens": 2,
    }


class TestMixedProviders:
    @pytest.fixture
    def providers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> Callable[[ScriptedCopilotClient], Callable[..., Any]]:
        monkeypatch.setattr("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True)
        monkeypatch.setattr("conductor.providers.hermes.AIAgent", _FakeHermesAgent)
        _FakeHermesAgent.runs = []
        _FakeHermesAgent.script = []

        def factory(client: ScriptedCopilotClient) -> Callable[..., Any]:
            async def create_provider(*, provider_type: str, **_: Any) -> Any:
                if provider_type == "copilot":
                    return scripted_provider(client, monkeypatch)
                hermes = HermesProvider()
                hermes._session_dir = tmp_path / "hermes-sessions"
                return hermes

            return create_provider

        return factory

    def _engine(self, workflow: Path, create: Callable[..., Any], checkpoint=None) -> Any:
        config = load_workflow(workflow)
        registry = ProviderRegistry(config)
        patcher = patch("conductor.providers.registry.create_provider", create)
        if checkpoint is None:
            engine = WorkflowEngine(config, registry=registry, workflow_path=workflow)
        else:
            engine = resumed_engine(workflow, checkpoint, registry=registry)
        return engine, registry, patcher

    async def test_completed_hermes_call_is_not_resumed_and_copilot_resumes_lazily(
        self, tmp_path: Path, providers: Any
    ) -> None:
        workflow = _write(tmp_path, _MIXED)
        client = ScriptedCopilotClient()
        client.hang_once.add("write")
        engine, _, patcher = self._engine(workflow, providers(client))
        with patcher:
            checkpoint = await _stop_run(engine, client.hung)

        assert checkpoint.current_agent == "write"
        assert [r["provider"] for r in checkpoint.provider_resume_sessions] == ["copilot"]

        resumed, registry, patcher = self._engine(workflow, providers(client), checkpoint)
        _answer_gate(resumed, ["again", "done"])
        with patcher:
            # Restored before any provider exists: held by the registry.
            await asyncio.sleep(0)
            await resumed.resume(checkpoint.current_agent, checkpoint=checkpoint)

        assert registry.pending_resume_records() == []
        assert [sid for sid, _ in client.resumes] == ["sid-1"]
        # The loop-back to the Hermes agent never sees the completed
        # conversation from before the checkpoint.
        assert [run["history"] for run in _FakeHermesAgent.runs] == [None, None]

    async def test_failed_hermes_call_resumes_its_captured_history_once(
        self, tmp_path: Path, providers: Any
    ) -> None:
        workflow = _write(tmp_path, _MIXED)
        client = ScriptedCopilotClient()
        _FakeHermesAgent.script = [lambda history: _hermes_result("TASK:research", failed=True)]
        engine, _, patcher = self._engine(workflow, providers(client))
        with patcher, pytest.raises(ProviderError, match="upstream failure"):
            await engine.run({})
        checkpoint = load_latest(engine)

        (record,) = checkpoint.provider_resume_sessions
        assert record["provider"] == "hermes"
        snapshot = Path(record["session"])
        assert snapshot.is_file()

        resumed, _, patcher = self._engine(workflow, providers(client), checkpoint)
        _answer_gate(resumed, ["again", "done"])
        with patcher:
            await resumed.resume(checkpoint.current_agent, checkpoint=checkpoint)

        histories = [run["history"] for run in _FakeHermesAgent.runs]
        assert histories[0] is None
        assert histories[1] == json.loads(snapshot.read_text(encoding="utf-8"))
        assert histories[2] is None  # the loop-back is a new invocation
        assert client.resumes == []
