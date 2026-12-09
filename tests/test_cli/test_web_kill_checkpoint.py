"""Integration test for issue #245: a dashboard Kill that cancels the engine
mid-step must still write a checkpoint and emit a terminal event.

Drives the real :class:`WorkflowEngine` through the CLI stop helper
(:func:`_run_with_stop_signal`) with a long ``type: wait`` entry step so the
engine is genuinely mid-step (a cancellable ``asyncio.sleep``) when the stop
fires — the exact path that previously lost progress with no checkpoint.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from shutil import copyfile
from unittest import mock
from unittest.mock import patch

import pytest

from conductor.cli.run import _resume_with_stop_signal, _run_with_stop_signal
from conductor.config.schema import (
    ContextConfig,
    LimitsConfig,
    RouteDef,
    RuntimeConfig,
    WaitStepDef,
    WorkflowConfig,
    WorkflowDef,
)
from conductor.engine.checkpoint import CheckpointManager
from conductor.engine.workflow import WorkflowEngine
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.exceptions import ExecutionError
from conductor.execution.docker import DockerRunnerBackend
from conductor.execution.types import RunOutcome
from conductor.executor.wait import WaitOutput
from conductor.providers.copilot import CopilotProvider
from tests.test_execution.test_workspace_retention import (
    bundle,
    commands,
    install_docker_processes,
    lifecycle_engine,
    restore,
)


@pytest.fixture
def docker_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[DockerRunnerBackend, str, Path, Path]:
    # A local fixture, not pytest_plugins: loading a test module as a plugin fails
    # when pytest has already collected that module.
    return install_docker_processes(tmp_path, monkeypatch)


class _StopAfter:
    """Minimal dashboard stand-in whose ``wait_for_stop`` fires after a delay."""

    def __init__(self, delay: float) -> None:
        self._delay = delay

    async def wait_for_stop(self) -> None:
        await asyncio.sleep(self._delay)


def _wait_workflow() -> WorkflowConfig:
    return WorkflowConfig(
        workflow=WorkflowDef(
            name="kill-checkpoint",
            entry_point="pause",
            runtime=RuntimeConfig(provider="copilot"),
            context=ContextConfig(mode="accumulate"),
            limits=LimitsConfig(max_iterations=10),
        ),
        agents=[
            WaitStepDef(
                name="pause",
                duration="30s",
                routes=[RouteDef(to="$end")],
            ),
        ],
        output={},
    )


@pytest.mark.asyncio
async def test_kill_mid_step_writes_checkpoint(tmp_path: Path) -> None:
    wf_path = tmp_path / "workflow.yaml"
    config = _wait_workflow()
    wf_path.write_text(config.model_dump_json(by_alias=True), encoding="utf-8")

    emitter = WorkflowEventEmitter()
    events: list[WorkflowEvent] = []
    emitter.subscribe(events.append)

    engine = WorkflowEngine(
        config,
        CopilotProvider(mock_handler=lambda a, p, c: {}),
        workflow_path=wf_path,
        event_emitter=emitter,
    )

    dashboard = _StopAfter(delay=0.05)

    with (
        patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
        pytest.raises(ExecutionError, match="stopped by user"),
    ):
        await _run_with_stop_signal(engine, {}, dashboard)

    # A best-effort checkpoint was written for the cancelled run.
    assert engine._last_checkpoint_path is not None
    assert engine._last_checkpoint_path.exists()

    # And the dashboard-facing terminal events were emitted.
    failed = [e for e in events if e.type == "workflow_failed"]
    assert len(failed) == 1
    assert failed[0].data["stopped_by_user"] is True
    assert any(e.type == "checkpoint_saved" for e in events)

    # The checkpoint resumes from the in-flight wait step.
    cp = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
    assert cp.current_agent == "pause"


@pytest.mark.asyncio
async def test_retained_cancel_finalizes_before_failed_checkpoint_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Requirement: a failed stop checkpoint warns after retaining, regardless of a stale path.
    wf_path = tmp_path / "workflow.yaml"
    config = _wait_workflow()
    wf_path.write_text(config.model_dump_json(by_alias=True), encoding="utf-8")
    engine = WorkflowEngine(
        config,
        CopilotProvider(mock_handler=lambda a, p, c: {}),
        workflow_path=wf_path,
    )
    engine._run_id = "retain-on-cancel"
    engine._last_checkpoint_path = tmp_path / "stale.json"
    started = asyncio.Event()
    order: list[str] = []

    async def pause(*_args: object) -> None:
        started.set()
        await asyncio.Future()

    async def finalize(_outcome: str, *, retain: bool = False) -> None:
        assert retain is True
        order.append("finalize")

    def failed_write(_error: BaseException) -> None:
        order.append("checkpoint")
        return None

    class StopOnStart:
        async def wait_for_stop(self) -> None:
            await started.wait()

    with (
        patch.object(engine, "_workspace_persistence", return_value="on-failure"),
        patch.object(engine, "_execute_wait", side_effect=pause),
        patch.object(engine._execution_session, "finalize_leases", side_effect=finalize),
        patch.object(engine, "_save_checkpoint_on_failure", side_effect=failed_write),
        patch("conductor.engine.workflow.acquire_workspace_claim") as claim,
        pytest.raises(ExecutionError, match="stopped by user"),
    ):
        await _run_with_stop_signal(engine, {}, StopOnStart())

    assert order == ["finalize", "checkpoint"]
    assert "retain-on-cancel" in caplog.text
    assert "docker volume rm conductor-ws-retain-on-cancel" in caplog.text
    claim.return_value.release.assert_called_once()


@pytest.mark.asyncio
async def test_dashboard_cancel_keeps_fake_docker_volume_on_failed_checkpoint(
    docker_processes: tuple[DockerRunnerBackend, str, Path, Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Requirement: stop retains Docker before reporting a failed current checkpoint write.
    _backend, _binary, store, log = docker_processes
    engine = lifecycle_engine(tmp_path, entry="pause")
    engine._last_checkpoint_path = tmp_path / "stale-checkpoint.json"
    started = asyncio.Event()
    volume = store / "volumes" / "conductor-ws-retention-engine"
    order: list[str] = []

    async def paused(*_args: object) -> None:
        started.set()
        await asyncio.Future()

    class StopWhenPaused:
        async def wait_for_stop(self) -> None:
            await started.wait()

    original_finalize = engine._execution_session.finalize_leases
    original_stop = engine.handle_dashboard_stop

    async def finalize(outcome: RunOutcome, *, retain: bool = False) -> None:
        assert retain is True
        order.append("finalize")
        await original_finalize(outcome, retain=retain)

    def stopped(message: str) -> None:
        assert order == ["finalize"]
        assert volume.exists()
        order.append("stop")
        original_stop(message)

    with (
        patch(
            "conductor.engine.workflow.prepare_run_bundle",
            new_callable=mock.AsyncMock,
            return_value=bundle(tmp_path),
        ),
        patch.object(engine, "_execute_wait", side_effect=paused),
        patch.object(engine._execution_session, "finalize_leases", side_effect=finalize),
        patch.object(engine, "handle_dashboard_stop", side_effect=stopped),
        patch.object(CheckpointManager, "save_checkpoint", return_value=None),
        pytest.raises(ExecutionError, match="stopped by user"),
    ):
        await _run_with_stop_signal(engine, {}, StopWhenPaused())
    assert order == ["finalize", "stop"]
    assert volume.exists()
    assert not any(argv[:2] == ["volume", "rm"] for argv in commands(log))
    assert "retention-engine" in caplog.text
    assert "docker volume rm conductor-ws-retention-engine" in caplog.text


@pytest.mark.asyncio
async def test_initial_and_resumed_dashboard_stop_preserve_workspace_identity(
    docker_processes: tuple[DockerRunnerBackend, str, Path, Path], tmp_path: Path
) -> None:
    # Requirement: both stop generations checkpoint retained identities after lease finalization.
    _backend, _binary, store, log = docker_processes
    engine = lifecycle_engine(tmp_path, last="pause")
    run_bundle = replace(bundle(tmp_path), source_roots=((str(tmp_path), "main"),))
    workflow_path = tmp_path / "workflow.yaml"
    copyfile(workflow_path, Path(run_bundle.store_path) / "tree" / "main" / workflow_path.name)
    volume = store / "volumes" / "conductor-ws-retention-engine"
    started = asyncio.Event()

    async def paused(*_args: object) -> None:
        assert engine._dashboard_stop_workspace is None
        started.set()
        await asyncio.Future()

    class StopWhenPaused:
        async def wait_for_stop(self) -> None:
            await started.wait()

    with (
        patch(
            "conductor.engine.workflow.prepare_run_bundle",
            new_callable=mock.AsyncMock,
            return_value=run_bundle,
        ),
        patch.object(engine, "_execute_wait", side_effect=paused),
        patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
    ):
        with pytest.raises(ExecutionError, match="stopped by user"):
            await _run_with_stop_signal(engine, {}, StopWhenPaused())
        assert engine._last_checkpoint_path is not None
        first = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
        assert first.current_agent == "pause"
        assert first.workspace is not None
        identity = first.workspace["identities"]["docker"]
        assert first.workspace["executed_backends"] == ["docker"]
        assert volume.exists()
        assert engine._dashboard_stop_workspace is None

        started = asyncio.Event()
        restore(engine, first)
        with pytest.raises(ExecutionError, match="stopped by user"):
            await _resume_with_stop_signal(engine, first.current_agent, StopWhenPaused(), first)
        assert engine._last_checkpoint_path is not None
        second = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
        assert second.workspace is not None
        assert second.workspace["identities"]["docker"] == identity
        assert second.workspace["executed_backends"] == ["docker"]
        assert volume.exists()
        assert engine._dashboard_stop_workspace is None

    restore(engine, second)
    with (
        patch(
            "conductor.engine.workflow.prepare_run_bundle",
            new_callable=mock.AsyncMock,
            return_value=run_bundle,
        ),
        patch.object(engine, "_execute_wait", return_value=WaitOutput(0, 0, None, False)),
    ):
        await engine.resume(second.current_agent, checkpoint=second)
    assert not volume.exists()
    assert sum(argv[:2] == ["volume", "rm"] for argv in commands(log)) == 1


def _timed_gate_workflow() -> WorkflowConfig:
    from conductor.config.schema import GateOption, HumanGateStepDef

    return WorkflowConfig(
        workflow=WorkflowDef(
            name="kill-timed-gate",
            entry_point="review",
            runtime=RuntimeConfig(provider="copilot"),
            limits=LimitsConfig(max_iterations=10),
        ),
        agents=[
            HumanGateStepDef(
                name="review",
                prompt="Approve?",
                options=[
                    GateOption(label="Approve", value="approve", route="$end"),
                    GateOption(label="Reject", value="reject", route="$end"),
                ],
                timeout={"after": "1h", "choose": "reject"},  # type: ignore[arg-type]
            )
        ],
        output={},
    )


def _timed_engine(tmp_path: Path, dashboard: mock.MagicMock) -> WorkflowEngine:
    from conductor.engine.workflow import RunContext

    wf_path = tmp_path / "workflow.yaml"
    wf_path.write_text("workflow: {}\n", encoding="utf-8")
    engine = WorkflowEngine(
        _timed_gate_workflow(),
        CopilotProvider(mock_handler=lambda a, p, c: {}),
        workflow_path=wf_path,
        web_dashboard=dashboard,
        run_context=RunContext(bg_mode=True),
    )
    engine._gate_clock = lambda: 1_700_000_000.0
    return engine


@pytest.mark.asyncio
async def test_stop_while_gate_waits_keeps_the_pending_deadline(tmp_path: Path) -> None:
    engine = _timed_engine(tmp_path, mock.MagicMock())

    with (
        patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
        pytest.raises(ExecutionError, match="stopped by user"),
    ):
        await _run_with_stop_signal(engine, {}, _StopAfter(delay=0.1))

    assert engine._last_checkpoint_path is not None
    cp = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
    assert cp.current_agent == "review"
    assert cp.active_gate is not None
    assert cp.active_gate["deadline"] == 1_700_000_000.0 + 3600
    assert cp.active_gate["selected"] is None


@pytest.mark.asyncio
async def test_stop_during_cleanup_keeps_the_accepted_answer(tmp_path: Path) -> None:
    dashboard = mock.MagicMock()

    def _answer(registration):
        registration.submit(
            {
                "agent_name": "review",
                "selected_value": "approve",
                "prompt_id": registration.prompt_id,
            }
        )

    dashboard.register_gate.side_effect = _answer
    engine = _timed_engine(tmp_path, dashboard)

    async def _stuck_resume() -> None:
        # Cleanup after acceptance is where a stop can land before commit.
        await asyncio.Event().wait()

    engine._resume_listener = _stuck_resume  # type: ignore[method-assign]

    with (
        patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
        pytest.raises(ExecutionError, match="stopped by user"),
    ):
        await _run_with_stop_signal(engine, {}, _StopAfter(delay=0.1))

    assert engine._last_checkpoint_path is not None
    cp = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
    assert cp.active_gate is not None
    assert cp.active_gate["selected"]["selected_value"] == "approve"
    assert cp.active_gate["selected"]["resolved_by"] == "web"


_PROVIDER_WORKFLOW = """
workflow:
  name: kill-provider-step
  entry_point: draft
  runtime:
    provider: copilot
    default_model: gpt-5
  limits:
    max_iterations: 10
agents:
  - name: draft
    prompt: "TASK:draft"
    routes:
      - to: review
  - name: review
    prompt: "TASK:review"
    routes:
      - to: gate
  - name: gate
    type: human_gate
    prompt: Ship it?
    options:
      - label: Ship
        value: ship
        route: $end
output:
  finished: "yes"
"""


@pytest.mark.asyncio
async def test_kill_mid_provider_call_keeps_its_session_recoverable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement (#722): cancellation unwinds the provider call before the
    # dashboard stop saves the checkpoint; the interrupted invocation's
    # session must survive that teardown, and only that one is exported.
    from conductor.config.loader import load_workflow
    from tests.test_providers.copilot_session_harness import (
        ScriptedCopilotClient,
        StopWhen,
        load_latest,
        scripted_provider,
    )

    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(_PROVIDER_WORKFLOW, encoding="utf-8")
    client = ScriptedCopilotClient()
    client.hang_once.add("review")
    engine = WorkflowEngine(
        load_workflow(workflow), scripted_provider(client, monkeypatch), workflow_path=workflow
    )

    with (
        patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
        pytest.raises(ExecutionError, match="stopped by user"),
    ):
        await _run_with_stop_signal(engine, {}, StopWhen(client.hung))

    checkpoint = load_latest(engine)
    assert checkpoint.current_agent == "review"
    (record,) = checkpoint.provider_resume_sessions
    assert record["identity"]["step"] == "review"
    assert record["session"] == "sid-2"
    assert checkpoint.copilot_session_ids == {}


@pytest.mark.asyncio
async def test_kill_at_a_gate_exports_no_earlier_agent_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conductor.config.loader import load_workflow
    from tests.test_providers.copilot_session_harness import (
        ScriptedCopilotClient,
        StopWhen,
        load_latest,
        scripted_provider,
    )

    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(_PROVIDER_WORKFLOW, encoding="utf-8")
    client = ScriptedCopilotClient()
    engine = WorkflowEngine(
        load_workflow(workflow), scripted_provider(client, monkeypatch), workflow_path=workflow
    )
    reached = asyncio.Event()

    async def blocked_gate(_prompt: object) -> None:
        reached.set()
        await asyncio.Event().wait()

    engine.gate_handler.prompt = blocked_gate  # type: ignore[method-assign,assignment]

    with (
        patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
        pytest.raises(ExecutionError, match="stopped by user"),
    ):
        await _run_with_stop_signal(engine, {}, StopWhen(reached))

    checkpoint = load_latest(engine)
    assert checkpoint.current_agent == "gate"
    assert checkpoint.provider_resume_sessions == []
    assert checkpoint.copilot_session_ids == {}
