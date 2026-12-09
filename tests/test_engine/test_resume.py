"""Integration tests for WorkflowEngine resume functionality.

Tests cover:
- Checkpoint save on ConductorError
- Checkpoint save on generic Exception
- Checkpoint save on KeyboardInterrupt
- Resume continues from the correct agent with full prior context
- Full round-trip: run → fail → checkpoint → resume → success
- Checkpoint cleanup after successful resume
- _current_agent_name tracking during execution
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, NoReturn
from unittest.mock import patch

import pytest

from conductor.config.schema import (
    AgentDef,
    ContextConfig,
    LimitsConfig,
    OutputField,
    RouteDef,
    RuntimeConfig,
    ScriptStepDef,
    WorkflowConfig,
    WorkflowDef,
)
from conductor.engine.checkpoint import CheckpointData, CheckpointManager
from conductor.engine.context import WorkflowContext
from conductor.engine.limits import LimitEnforcer
from conductor.engine.usage import UsageTracker
from conductor.engine.workflow import WorkflowEngine
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.exceptions import CheckpointError, ExecutionError, ProviderError, TemplateError
from conductor.execution.local import LocalRunnerBackend
from conductor.execution.types import CommandSpec, WorkspaceLease
from conductor.providers.copilot import CopilotProvider


async def test_resume_uses_saved_base_and_fresh_run_recaptures_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A failure checkpoint preserves the launch cwd even if cwd changes before saving.
    original = tmp_path / "original base"
    failure = tmp_path / "failure cwd"
    ambient = tmp_path / "resume cwd"
    for folder, marker in ((original, "saved"), (failure, "failure"), (ambient, "fresh")):
        folder.mkdir()
        (folder / "marker").write_text(marker, encoding="utf-8")
    wf = _write_workflow(tmp_path)
    config = WorkflowConfig(
        workflow=WorkflowDef(name="resume-base", entry_point="read"),
        agents=[
            ScriptStepDef(
                name="read",
                command=sys.executable,
                args=["-c", "from pathlib import Path; print(Path('marker').read_text())"],
                routes=[RouteDef(to="$end")],
            )
        ],
        output={"marker": "{{ read.output.stdout | trim }}"},
    )

    def fail_command(
        _spec: CommandSpec,
        _lease: WorkspaceLease | None,
        *,
        diagnostics: Callable[[str], None] | None = None,
        on_dispatch: Callable[[], None] | None = None,
    ) -> NoReturn:
        monkeypatch.chdir(failure)
        raise RuntimeError("unexpected local command failure")

    monkeypatch.chdir(original)
    failed_engine = WorkflowEngine(config, workflow_path=wf)
    with (
        patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
        patch.object(LocalRunnerBackend, "run_command", side_effect=fail_command),
        pytest.raises(RuntimeError, match="unexpected local command failure"),
    ):
        await failed_engine.run({})

    saved = failed_engine._last_checkpoint_path
    assert saved is not None
    checkpoint = CheckpointManager.load_checkpoint(saved)
    assert checkpoint.trigger == "failure"

    monkeypatch.chdir(ambient)
    engine = WorkflowEngine(config, workflow_path=wf)
    assert await engine.resume(checkpoint.current_agent, checkpoint=checkpoint) == {
        "marker": "saved"
    }
    assert await engine.run({}) == {"marker": "fresh"}
    monkeypatch.chdir(failure)
    assert await engine.resume("read") == {"marker": "failure"}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _write_workflow(tmp_path: Path, content: str = "name: test-workflow\n") -> Path:
    """Write a dummy workflow YAML and return its path."""
    wf = tmp_path / "workflow.yaml"
    wf.write_text(content)
    return wf


def _multi_agent_config() -> WorkflowConfig:
    """Create a multi-agent config: planner → researcher → synthesizer."""
    return WorkflowConfig(
        workflow=WorkflowDef(
            name="multi-agent",
            entry_point="planner",
            runtime=RuntimeConfig(provider="copilot"),
            context=ContextConfig(mode="accumulate"),
            limits=LimitsConfig(max_iterations=10),
        ),
        agents=[
            AgentDef(
                name="planner",
                model="gpt-4",
                prompt="Plan: {{ workflow.input.topic }}",
                output={"plan": OutputField(type="string")},
                routes=[RouteDef(to="researcher")],
            ),
            AgentDef(
                name="researcher",
                model="gpt-4",
                prompt="Research: {{ planner.output.plan }}",
                output={"findings": OutputField(type="string")},
                routes=[RouteDef(to="synthesizer")],
            ),
            AgentDef(
                name="synthesizer",
                model="gpt-4",
                prompt="Synthesize: {{ researcher.output.findings }}",
                output={"summary": OutputField(type="string")},
                routes=[RouteDef(to="$end")],
            ),
        ],
        output={
            "summary": "{{ synthesizer.output.summary }}",
        },
    )


def _failure_lifecycle(events: list[WorkflowEvent]) -> list[tuple[str, str]]:
    """Return ordered (type, agent_name) pairs for completion/failure events."""
    tracked = {"agent_completed", "agent_failed", "workflow_failed"}
    return [(e.type, e.data["agent_name"]) for e in events if e.type in tracked]


# ---------------------------------------------------------------------------
# Checkpoint save on failure tests
# ---------------------------------------------------------------------------


class TestCheckpointSaveOnFailure:
    """Verify checkpoint is saved when execution fails."""

    @pytest.mark.asyncio
    async def test_checkpoint_saved_on_provider_error(self, tmp_path: Path) -> None:
        """Checkpoint is saved when a ConductorError occurs."""
        wf_path = _write_workflow(tmp_path)
        config = _multi_agent_config()

        call_count = 0

        def mock_handler(agent, prompt, context):
            nonlocal call_count
            call_count += 1
            if agent.name == "researcher":
                raise ProviderError("Network error")
            return {"plan": "research AI"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider, workflow_path=wf_path)

        with (
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
            pytest.raises(ProviderError, match="Network error"),
        ):
            await engine.run({"topic": "AI"})

        # Checkpoint should have been saved
        assert engine._last_checkpoint_path is not None
        assert engine._last_checkpoint_path.exists()

        # Verify checkpoint content
        cp = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
        assert cp.current_agent == "researcher"
        assert cp.failure["error_type"] == "ProviderError"
        assert cp.context["agent_outputs"]["planner"]["plan"] == "research AI"

    @pytest.mark.asyncio
    async def test_checkpoint_saved_on_generic_exception(self, tmp_path: Path) -> None:
        """Checkpoint is saved when an agent raises and the provider wraps it."""
        wf_path = _write_workflow(tmp_path)
        config = _multi_agent_config()

        def mock_handler(agent, prompt, context):
            if agent.name == "synthesizer":
                raise RuntimeError("Unexpected error")
            if agent.name == "planner":
                return {"plan": "step1"}
            return {"findings": "data"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider, workflow_path=wf_path)

        with (
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
            pytest.raises(ProviderError),
        ):
            await engine.run({"topic": "AI"})

        assert engine._last_checkpoint_path is not None
        cp = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
        assert cp.current_agent == "synthesizer"
        assert "planner" in cp.context["agent_outputs"]
        assert "researcher" in cp.context["agent_outputs"]

    @pytest.mark.asyncio
    async def test_checkpoint_saved_on_keyboard_interrupt(self, tmp_path: Path) -> None:
        """Checkpoint is saved when user presses Ctrl+C."""
        wf_path = _write_workflow(tmp_path)
        config = _multi_agent_config()

        def mock_handler(agent, prompt, context):
            if agent.name == "researcher":
                raise KeyboardInterrupt()
            return {"plan": "the plan"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider, workflow_path=wf_path)

        with (
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
            pytest.raises(KeyboardInterrupt),
        ):
            await engine.run({"topic": "AI"})

        assert engine._last_checkpoint_path is not None
        cp = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
        assert cp.current_agent == "researcher"
        assert cp.context["agent_outputs"]["planner"]["plan"] == "the plan"

    @pytest.mark.asyncio
    async def test_no_checkpoint_without_workflow_path(self, tmp_path: Path) -> None:
        """No checkpoint is saved when workflow_path is not set."""
        config = _multi_agent_config()

        def mock_handler(agent, prompt, context):
            if agent.name == "researcher":
                raise ProviderError("fail")
            return {"plan": "p"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider)  # No workflow_path

        with pytest.raises(ProviderError):
            await engine.run({"topic": "AI"})

        assert engine._last_checkpoint_path is None

    @pytest.mark.asyncio
    async def test_current_agent_name_tracked(self, tmp_path: Path) -> None:
        """_current_agent_name is updated at each loop iteration."""
        config = _multi_agent_config()
        tracked_agents: list[str | None] = []

        original_find_agent = WorkflowEngine._find_agent

        def tracking_find_agent(self_inner, name):
            tracked_agents.append(self_inner._current_agent_name)
            return original_find_agent(self_inner, name)

        def mock_handler(agent, prompt, context):
            if agent.name == "planner":
                return {"plan": "p"}
            if agent.name == "researcher":
                return {"findings": "f"}
            return {"summary": "s"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider)

        with patch.object(WorkflowEngine, "_find_agent", tracking_find_agent):
            await engine.run({"topic": "AI"})

        # Each iteration should have set _current_agent_name before _find_agent
        assert "planner" in tracked_agents
        assert "researcher" in tracked_agents
        assert "synthesizer" in tracked_agents


# ---------------------------------------------------------------------------
# handle_dashboard_stop tests (issue #245)
# ---------------------------------------------------------------------------


class TestHandleDashboardStop:
    """Verify a dashboard-cancelled run still gets a checkpoint + terminal event.

    ``handle_dashboard_stop`` is invoked by the CLI wrapper after a Stop/Kill
    cancels the engine task mid-agent — a path that bypasses the engine's own
    ``workflow_failed`` / checkpoint handling. See issue #245.
    """

    @staticmethod
    def _engine_with_emitter(config, provider, *, workflow_path=None):
        emitter = WorkflowEventEmitter()
        events: list[WorkflowEvent] = []
        emitter.subscribe(events.append)
        engine = WorkflowEngine(
            config, provider, workflow_path=workflow_path, event_emitter=emitter
        )
        return engine, events

    @pytest.mark.asyncio
    async def test_saves_checkpoint_and_emits_stopped_failed(self, tmp_path: Path) -> None:
        """A cancelled run gets a best-effort checkpoint + stopped_by_user event."""
        wf_path = _write_workflow(tmp_path)
        config = _multi_agent_config()
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"plan": "p"})
        engine, events = self._engine_with_emitter(config, provider, workflow_path=wf_path)

        # Simulate a run that was cancelled while 'researcher' was in flight,
        # with the planner output already committed to context.
        engine.context.set_workflow_inputs({"topic": "AI"})
        engine.context.store("planner", {"plan": "research AI"})
        engine._current_agent_name = "researcher"

        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
            path = engine.handle_dashboard_stop("Workflow stopped by user via dashboard")

        assert path is not None
        assert path.exists()
        assert engine._last_checkpoint_path == path

        failed = [e for e in events if e.type == "workflow_failed"]
        assert len(failed) == 1
        assert failed[0].data["stopped_by_user"] is True
        assert failed[0].data["agent_name"] == "researcher"
        assert failed[0].data["error_type"] == "ExecutionError"
        assert failed[0].data["checkpoint_path"] == str(path)

        assert any(e.type == "checkpoint_saved" for e in events)

        cp = CheckpointManager.load_checkpoint(path)
        assert cp.current_agent == "researcher"
        assert cp.context["agent_outputs"]["planner"]["plan"] == "research AI"

    @pytest.mark.asyncio
    async def test_idempotent_when_checkpoint_already_saved(self, tmp_path: Path) -> None:
        """A repeat/direct call once a checkpoint is already recorded is a no-op:
        no duplicate events, same path returned. (In production the CLI wrapper
        only calls this for genuinely cancelled tasks, so this guard is a
        defensive backstop rather than the InterruptError path.)"""
        wf_path = _write_workflow(tmp_path)
        config = _multi_agent_config()
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"plan": "p"})
        engine, events = self._engine_with_emitter(config, provider, workflow_path=wf_path)
        engine.context.set_workflow_inputs({"topic": "AI"})
        engine._current_agent_name = "researcher"

        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
            first = engine.handle_dashboard_stop("Workflow stopped by user via dashboard")
            second = engine.handle_dashboard_stop("Workflow stopped by user via dashboard")

        assert first is not None
        assert second == first
        # Only one terminal event despite two calls.
        assert len([e for e in events if e.type == "workflow_failed"]) == 1
        assert len([e for e in events if e.type == "checkpoint_saved"]) == 1

    @pytest.mark.asyncio
    async def test_surfaces_absence_without_workflow_path(self) -> None:
        """When no checkpoint can be written, the failure event explains why."""
        config = _multi_agent_config()
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"plan": "p"})
        engine, events = self._engine_with_emitter(config, provider)  # no workflow_path
        engine._current_agent_name = "planner"

        path = engine.handle_dashboard_stop("Workflow stopped by user via dashboard")

        assert path is None
        assert engine._last_checkpoint_path is None
        failed = [e for e in events if e.type == "workflow_failed"]
        assert len(failed) == 1
        assert failed[0].data["stopped_by_user"] is True
        assert "checkpoint_path" not in failed[0].data
        assert (
            failed[0].data["checkpoint_unavailable_reason"]
            == "no workflow file is associated with this run"
        )
        assert not any(e.type == "checkpoint_saved" for e in events)

    @pytest.mark.asyncio
    async def test_surfaces_absence_when_checkpoint_write_fails(self, tmp_path: Path) -> None:
        """workflow_path IS set but the checkpoint write fails (save returns
        None): the failure event explains *that* distinct reason (issue #245
        Expected #2)."""
        wf_path = _write_workflow(tmp_path)
        config = _multi_agent_config()
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"plan": "p"})
        engine, events = self._engine_with_emitter(config, provider, workflow_path=wf_path)
        engine._current_agent_name = "researcher"

        # CheckpointManager.save_checkpoint never raises — it returns None when
        # the write fails (e.g. disk full / permissions). Simulate that.
        with patch.object(CheckpointManager, "save_checkpoint", return_value=None):
            path = engine.handle_dashboard_stop("Workflow stopped by user via dashboard")

        assert path is None
        assert engine._last_checkpoint_path is None
        failed = [e for e in events if e.type == "workflow_failed"]
        assert len(failed) == 1
        assert failed[0].data["stopped_by_user"] is True
        assert "checkpoint_path" not in failed[0].data
        assert (
            failed[0].data["checkpoint_unavailable_reason"] == "the checkpoint could not be written"
        )
        assert not any(e.type == "checkpoint_saved" for e in events)


# ---------------------------------------------------------------------------
# Resume tests
# ---------------------------------------------------------------------------


class TestResume:
    """Verify resume continues from the checkpoint agent."""

    @pytest.mark.asyncio
    async def test_resume_from_checkpoint(self) -> None:
        """Resume executes from the specified agent with restored context."""
        config = _multi_agent_config()

        def mock_handler(agent, prompt, context):
            if agent.name == "researcher":
                return {"findings": "resumed findings"}
            if agent.name == "synthesizer":
                return {"summary": "resumed summary"}
            raise AssertionError(f"Unexpected agent: {agent.name}")

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider)

        # Restore context as if planner already ran
        restored_ctx = WorkflowContext()
        restored_ctx.set_workflow_inputs({"topic": "AI"})
        restored_ctx.store("planner", {"plan": "step1, step2"})

        restored_limits = LimitEnforcer.from_dict(
            {"current_iteration": 1, "max_iterations": 10, "execution_history": ["planner"]},
            timeout_seconds=300,
            budget_usd=None,
            budget_mode="audit",
        )

        engine.set_context(restored_ctx)
        engine.set_limits(restored_limits)

        result = await engine.resume("researcher")

        assert result["summary"] == "resumed summary"
        # Context should have all three agents
        assert "planner" in engine.context.agent_outputs
        assert "researcher" in engine.context.agent_outputs
        assert "synthesizer" in engine.context.agent_outputs

    @pytest.mark.asyncio
    async def test_resume_preserves_iteration_count(self) -> None:
        """Resume doesn't reset iteration count."""
        config = _multi_agent_config()

        def mock_handler(agent, prompt, context):
            if agent.name == "researcher":
                return {"findings": "f"}
            return {"summary": "s"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider)

        restored_ctx = WorkflowContext()
        restored_ctx.set_workflow_inputs({"topic": "AI"})
        restored_ctx.store("planner", {"plan": "p"})

        restored_limits = LimitEnforcer.from_dict(
            {"current_iteration": 1, "max_iterations": 10, "execution_history": ["planner"]},
            timeout_seconds=None,
            budget_usd=None,
            budget_mode="audit",
        )

        engine.set_context(restored_ctx)
        engine.set_limits(restored_limits)

        await engine.resume("researcher")

        # Should have incremented from 1 (restored) + 2 (researcher + synthesizer) = 3
        assert engine.limits.current_iteration == 3
        assert engine.limits.execution_history == ["planner", "researcher", "synthesizer"]


# ---------------------------------------------------------------------------
# Full round-trip tests
# ---------------------------------------------------------------------------


class TestFullRoundTrip:
    """Test the complete flow: run → fail → checkpoint → resume → success."""

    @pytest.mark.asyncio
    async def test_round_trip_with_legacy_yaml_without_type(self, tmp_path: Path) -> None:
        # Requirement: a pre-#517 workflow file whose LLM agents declare no
        # ``type`` runs, checkpoints, and — reloaded by the resume path —
        # still parses every agent as a canonical ``AgentDef(type="agent")``.
        from conductor.config.loader import load_config

        wf_path = _write_workflow(
            tmp_path,
            """\
workflow:
  name: legacy-roundtrip
  entry_point: planner
agents:
  - name: planner
    model: gpt-4
    prompt: "Plan: {{ workflow.input.topic }}"
    output:
      plan: { type: string }
    routes:
      - to: researcher
  - name: researcher
    model: gpt-4
    prompt: "Research: {{ planner.output.plan }}"
    output:
      findings: { type: string }
    routes:
      - to: $end
output:
  findings: "{{ researcher.output.findings }}"
""",
        )
        config = load_config(wf_path)
        assert all(type(a) is AgentDef and a.type == "agent" for a in config.agents)

        calls = {"researcher": 0}

        def failing_handler(agent, prompt, context):
            if agent.name == "planner":
                return {"plan": "research AI topics"}
            calls["researcher"] += 1
            if calls["researcher"] == 1:
                raise ProviderError("Temporary network error")
            return {"findings": "comprehensive findings"}

        provider = CopilotProvider(mock_handler=failing_handler)
        engine = WorkflowEngine(config, provider, workflow_path=wf_path)

        with (
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
            pytest.raises(ProviderError, match="Temporary network"),
        ):
            await engine.run({"topic": "AI"})

        checkpoint_path = engine._last_checkpoint_path
        assert checkpoint_path is not None
        cp = CheckpointManager.load_checkpoint(checkpoint_path)

        # The resume CLI path re-parses the workflow file from disk.
        reloaded = load_config(wf_path)
        assert all(type(a) is AgentDef and a.type == "agent" for a in reloaded.agents)

        engine2 = WorkflowEngine(reloaded, provider, workflow_path=wf_path)
        engine2.set_context(WorkflowContext.from_dict(cp.context))
        engine2.set_limits(
            LimitEnforcer.from_dict(
                cp.limits,
                timeout_seconds=config.workflow.limits.timeout_seconds,
                budget_usd=config.workflow.limits.budget_usd,
                budget_mode=config.workflow.limits.budget_mode,
            )
        )

        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
            result = await engine2.resume(cp.current_agent)

        assert result["findings"] == "comprehensive findings"

    @pytest.mark.asyncio
    async def test_round_trip_checkpoint_and_resume(self, tmp_path: Path) -> None:
        """Full round-trip: run fails, checkpoint saved, resume succeeds."""
        wf_path = _write_workflow(tmp_path, "name: multi-agent\n")
        config = _multi_agent_config()

        # First run: planner succeeds, researcher fails
        fail_count = {"researcher": 0}

        def failing_handler(agent, prompt, context):
            if agent.name == "planner":
                return {"plan": "research AI topics"}
            if agent.name == "researcher":
                fail_count["researcher"] += 1
                if fail_count["researcher"] <= 1:
                    raise ProviderError("Temporary network error")
                return {"findings": "comprehensive findings"}
            return {"summary": "final summary of AI"}

        provider = CopilotProvider(mock_handler=failing_handler)
        engine = WorkflowEngine(config, provider, workflow_path=wf_path)

        with (
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
            pytest.raises(ProviderError, match="Temporary network"),
        ):
            await engine.run({"topic": "AI"})

        checkpoint_path = engine._last_checkpoint_path
        assert checkpoint_path is not None

        # Load checkpoint and resume
        cp = CheckpointManager.load_checkpoint(checkpoint_path)
        assert cp.current_agent == "researcher"

        # Create a new engine and restore state
        engine2 = WorkflowEngine(config, provider, workflow_path=wf_path)
        engine2.set_context(WorkflowContext.from_dict(cp.context))
        engine2.set_limits(
            LimitEnforcer.from_dict(
                cp.limits,
                timeout_seconds=config.workflow.limits.timeout_seconds,
                budget_usd=config.workflow.limits.budget_usd,
                budget_mode=config.workflow.limits.budget_mode,
            )
        )

        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
            result = await engine2.resume(cp.current_agent)

        assert result["summary"] == "final summary of AI"

        # Cleanup
        CheckpointManager.cleanup(checkpoint_path)
        assert not checkpoint_path.exists()

    @pytest.mark.asyncio
    async def test_template_error_checkpoint_and_resume_emit_agent_failed(
        self, tmp_path: Path
    ) -> None:
        # Given an agent whose prompt references a missing key, when the run
        # and its resume both fail rendering, then each emits agent_failed
        # before workflow_failed and the checkpoint keeps upstream outputs.
        wf_path = _write_workflow(tmp_path, "name: template-fail\n")
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="template-fail",
                entry_point="planner",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="planner",
                    model="gpt-4",
                    prompt="Plan: {{ workflow.input.topic }}",
                    output={"plan": OutputField(type="string")},
                    routes=[RouteDef(to="summarizer")],
                ),
                AgentDef(
                    name="summarizer",
                    model="gpt-4",
                    prompt="Summarize: {{ workflow.input.payload.summary }}",
                    output={"summary": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"summary": "{{ summarizer.output.summary }}"},
        )
        provider_calls: list[str] = []

        def handler(agent, prompt, context):
            provider_calls.append(agent.name)
            return {"plan": "research AI"}

        provider = CopilotProvider(mock_handler=handler)
        first_events: list[WorkflowEvent] = []
        first_emitter = WorkflowEventEmitter()
        first_emitter.subscribe(first_events.append)
        engine = WorkflowEngine(
            config, provider, workflow_path=wf_path, event_emitter=first_emitter
        )

        with (
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
            pytest.raises(TemplateError) as first_exc,
        ):
            await engine.run({"topic": "AI", "payload": {}})

        assert provider_calls == ["planner"]
        checkpoint_path = engine._last_checkpoint_path
        assert checkpoint_path is not None
        assert checkpoint_path.parent == tmp_path
        cp = CheckpointManager.load_checkpoint(checkpoint_path)
        assert cp.current_agent == "summarizer"
        assert cp.failure["agent"] == "summarizer"
        assert cp.failure["error_type"] == "TemplateError"
        assert cp.failure["message"] == str(first_exc.value).split("\n")[0]
        assert "summary" in cp.failure["message"]
        assert cp.context["agent_outputs"]["planner"] == {"plan": "research AI"}
        assert _failure_lifecycle(first_events) == [
            ("agent_completed", "planner"),
            ("agent_failed", "summarizer"),
            ("workflow_failed", "summarizer"),
        ]

        resume_events: list[WorkflowEvent] = []
        resume_emitter = WorkflowEventEmitter()
        resume_emitter.subscribe(resume_events.append)
        engine2 = WorkflowEngine(
            config, provider, workflow_path=wf_path, event_emitter=resume_emitter
        )
        engine2.set_context(WorkflowContext.from_dict(cp.context))
        engine2.set_limits(
            LimitEnforcer.from_dict(
                cp.limits,
                timeout_seconds=config.workflow.limits.timeout_seconds,
                budget_usd=config.workflow.limits.budget_usd,
                budget_mode=config.workflow.limits.budget_mode,
            )
        )

        with (
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
            pytest.raises(TemplateError) as resume_exc,
        ):
            await engine2.resume(cp.current_agent)

        assert provider_calls == ["planner"]
        assert [e.data["agent_name"] for e in resume_events if e.type == "agent_started"] == [
            "summarizer"
        ]
        assert _failure_lifecycle(resume_events) == [
            ("agent_failed", "summarizer"),
            ("workflow_failed", "summarizer"),
        ]
        failed = [e for e in resume_events if e.type == "agent_failed"][0]
        assert failed.data["error_type"] == "TemplateError"
        assert failed.data["message"] == str(resume_exc.value)
        assert engine2._last_checkpoint_path is not None
        resumed_cp = CheckpointManager.load_checkpoint(engine2._last_checkpoint_path)
        assert resumed_cp.current_agent == "summarizer"
        assert resumed_cp.context["agent_outputs"]["planner"] == {"plan": "research AI"}

    @pytest.mark.asyncio
    async def test_resume_saves_checkpoint_on_second_failure(self, tmp_path: Path) -> None:
        """If resume also fails, a new checkpoint is saved."""
        wf_path = _write_workflow(tmp_path, "name: multi-agent\n")
        config = _multi_agent_config()

        def always_fail_handler(agent, prompt, context):
            if agent.name == "researcher":
                raise ProviderError("Still broken")
            return {"plan": "p"}

        provider = CopilotProvider(mock_handler=always_fail_handler)

        # Set up engine with restored state
        engine = WorkflowEngine(config, provider, workflow_path=wf_path)

        restored_ctx = WorkflowContext()
        restored_ctx.set_workflow_inputs({"topic": "AI"})
        restored_ctx.store("planner", {"plan": "p"})
        engine.set_context(restored_ctx)

        restored_limits = LimitEnforcer.from_dict(
            {"current_iteration": 1, "max_iterations": 10, "execution_history": ["planner"]},
            timeout_seconds=None,
            budget_usd=None,
            budget_mode="audit",
        )
        engine.set_limits(restored_limits)

        with (
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
            pytest.raises(ProviderError, match="Still broken"),
        ):
            await engine.resume("researcher")

        # A new checkpoint should be saved
        assert engine._last_checkpoint_path is not None
        cp = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
        assert cp.current_agent == "researcher"


# ---------------------------------------------------------------------------
# Checkpoint content validation
# ---------------------------------------------------------------------------


class TestCheckpointContent:
    """Verify checkpoint content is correct and complete."""

    @pytest.mark.asyncio
    async def test_checkpoint_has_workflow_inputs(self, tmp_path: Path) -> None:
        """Checkpoint includes workflow inputs."""
        wf_path = _write_workflow(tmp_path)
        config = _multi_agent_config()

        def mock_handler(agent, prompt, context):
            raise ProviderError("fail")

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider, workflow_path=wf_path)

        with (
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
            pytest.raises(ProviderError),
        ):
            await engine.run({"topic": "AI", "depth": "comprehensive"})

        assert engine._last_checkpoint_path is not None
        cp = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
        assert cp.inputs["topic"] == "AI"
        assert cp.inputs["depth"] == "comprehensive"

    @pytest.mark.asyncio
    async def test_checkpoint_has_correct_iteration_state(self, tmp_path: Path) -> None:
        """Checkpoint has correct iteration count and history."""
        wf_path = _write_workflow(tmp_path)
        config = _multi_agent_config()

        def mock_handler(agent, prompt, context):
            if agent.name == "planner":
                return {"plan": "p"}
            if agent.name == "researcher":
                return {"findings": "f"}
            raise ProviderError("fail at synthesizer")

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider, workflow_path=wf_path)

        with (
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
            pytest.raises(ProviderError),
        ):
            await engine.run({"topic": "AI"})

        cp = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
        assert cp.limits["current_iteration"] == 2
        assert cp.limits["execution_history"] == ["planner", "researcher"]
        assert cp.context["current_iteration"] == 2
        assert cp.context["execution_history"] == ["planner", "researcher"]

    @pytest.mark.asyncio
    async def test_checkpoint_workflow_hash(self, tmp_path: Path) -> None:
        """Checkpoint contains correct workflow hash."""
        wf_content = "name: test\nagents: []\n"
        wf_path = _write_workflow(tmp_path, wf_content)
        expected_hash = CheckpointManager.compute_workflow_hash(wf_path)

        config = _multi_agent_config()

        def mock_handler(agent, prompt, context):
            raise ProviderError("fail")

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider, workflow_path=wf_path)

        with (
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
            pytest.raises(ProviderError),
        ):
            await engine.run({"topic": "AI"})

        cp = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
        assert cp.workflow_hash == expected_hash


# ---------------------------------------------------------------------------
# set_context / set_limits tests
# ---------------------------------------------------------------------------


class TestSetContextAndLimits:
    """Verify set_context and set_limits correctly replace engine state."""

    def test_set_context_replaces_context(self) -> None:
        config = _multi_agent_config()
        engine = WorkflowEngine(config)

        new_ctx = WorkflowContext()
        new_ctx.set_workflow_inputs({"x": 1})
        new_ctx.store("agent_a", {"out": "data"})

        engine.set_context(new_ctx)

        assert engine.context is new_ctx
        assert engine.context.workflow_inputs == {"x": 1}
        assert "agent_a" in engine.context.agent_outputs

    def test_set_limits_replaces_limits(self) -> None:
        config = _multi_agent_config()
        engine = WorkflowEngine(config)

        new_limits = LimitEnforcer.from_dict(
            {"current_iteration": 5, "max_iterations": 20, "execution_history": ["a"] * 5},
            timeout_seconds=120,
            budget_usd=None,
            budget_mode="audit",
        )

        engine.set_limits(new_limits)

        assert engine.limits is new_limits
        assert engine.limits.current_iteration == 5
        assert engine.limits.max_iterations == 20
        assert engine.limits.timeout_seconds == 120

    def test_set_context_repopulates_workflow_metadata(self, tmp_path: Path) -> None:
        """Resume must not drop workflow_dir/file/name from the context.

        ``WorkflowContext.from_dict()`` intentionally omits absolute path
        metadata so checkpoint files stay portable. The engine, which knows
        the current ``workflow_path`` and ``config``, must repopulate those
        fields when ``set_context()`` swaps in the restored context.

        Regression test for the resume path: without this, ``{{ workflow.dir }}``
        silently disappears from templates after resume — exactly the
        registry-based script-path scenario this feature exists for.
        """
        wf_path = _write_workflow(tmp_path)
        config = _multi_agent_config()
        engine = WorkflowEngine(config, workflow_path=wf_path)

        # Simulate a context restored from checkpoint: round-trip through
        # to_dict/from_dict, which strips the metadata.
        restored = WorkflowContext.from_dict(engine.context.to_dict())
        assert restored.workflow_dir == ""
        assert restored.workflow_file == ""
        assert restored.workflow_name == ""

        engine.set_context(restored)

        assert engine.context.workflow_dir == str(tmp_path.resolve())
        assert engine.context.workflow_file == str(wf_path.resolve())
        assert engine.context.workflow_name == config.workflow.name

        # End-to-end: the restored context must render workflow metadata
        # in templates via build_for_agent.
        agent_ctx = engine.context.build_for_agent("synthesizer", [], mode="accumulate")
        assert agent_ctx["workflow"]["dir"] == str(tmp_path.resolve())
        assert agent_ctx["workflow"]["file"] == str(wf_path.resolve())
        assert agent_ctx["workflow"]["name"] == config.workflow.name

    def test_set_context_without_workflow_path_still_sets_name(self) -> None:
        """When the engine has no workflow_path, only name is repopulated.

        Path-derived fields stay empty (and are omitted from rendered context
        per ``build_for_agent`` semantics).
        """
        config = _multi_agent_config()
        engine = WorkflowEngine(config)  # no workflow_path

        restored = WorkflowContext()
        engine.set_context(restored)

        assert engine.context.workflow_dir == ""
        assert engine.context.workflow_file == ""
        assert engine.context.workflow_name == config.workflow.name


# ---------------------------------------------------------------------------
# run_id / event_log_path persistence (issue #167)
# ---------------------------------------------------------------------------


class TestRunIdAndEventLogPathPersistence:
    """Verify the engine forwards RunContext.run_id/log_file into checkpoints."""

    @pytest.mark.asyncio
    async def test_checkpoint_persists_run_id_and_event_log_path(self, tmp_path: Path) -> None:
        """When a workflow fails, the saved checkpoint records the run_id and
        log path so resume_workflow_async can replay the original timeline
        into the web dashboard (issue #167)."""
        from conductor.engine.workflow import RunContext

        wf_path = _write_workflow(tmp_path)
        config = _multi_agent_config()

        def mock_handler(agent, prompt, context):
            raise ProviderError("boom")

        provider = CopilotProvider(mock_handler=mock_handler)
        log_file = tmp_path / "conductor-test.events.jsonl"
        log_file.write_text("")  # touch
        engine = WorkflowEngine(
            config,
            provider,
            workflow_path=wf_path,
            run_context=RunContext(run_id="r12345", log_file=str(log_file)),
        )

        with (
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
            pytest.raises(ProviderError),
        ):
            await engine.run({"topic": "AI"})

        cp = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
        assert cp.run_id == "r12345"
        assert cp.event_log_path == str(log_file)

    @pytest.mark.asyncio
    async def test_checkpoint_defaults_run_id_empty_when_unset(self, tmp_path: Path) -> None:
        """Without a RunContext, fields default to empty strings (parity with old
        checkpoints)."""
        wf_path = _write_workflow(tmp_path)
        config = _multi_agent_config()

        def mock_handler(agent, prompt, context):
            raise ProviderError("boom")

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider, workflow_path=wf_path)

        with (
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
            pytest.raises(ProviderError),
        ):
            await engine.run({"topic": "AI"})

        cp = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
        assert cp.run_id == ""
        assert cp.event_log_path == ""


# ---------------------------------------------------------------------------
# build_workflow_started_data + suppress_workflow_started_emit (issue #167)
# ---------------------------------------------------------------------------


class TestBuildAndSuppressWorkflowStarted:
    """Verify the CLI resume path can seed the dashboard with topology."""

    @pytest.mark.asyncio
    async def test_build_workflow_started_data_shape(self) -> None:
        """The build helper returns a dict matching the engine's emit shape."""
        config = _multi_agent_config()
        engine = WorkflowEngine(config)

        data = await engine.build_workflow_started_data()

        assert data["name"] == "multi-agent"
        assert data["entry_point"] == "planner"
        agent_names = [a["name"] for a in data["agents"]]
        assert agent_names == ["planner", "researcher", "synthesizer"]
        # Routes are flattened from agent.routes + human_gate + parallel + for_each
        assert any(r["from"] == "planner" and r["to"] == "researcher" for r in data["routes"])
        # Carries metadata, system, run_id, log_file fields
        assert "metadata" in data
        assert "system" in data
        assert "run_id" in data
        assert "log_file" in data

    @pytest.mark.asyncio
    async def test_suppress_workflow_started_emit_skips_emit(self, tmp_path: Path) -> None:
        """When suppressed, engine.resume() does not emit ``workflow_started``."""
        wf_path = _write_workflow(tmp_path)
        config = _multi_agent_config()

        def mock_handler(agent, prompt, context):
            return {"plan": "p", "findings": "f", "summary": "s"}[
                {"planner": "plan", "researcher": "findings", "synthesizer": "summary"}[agent.name]
            ]

        # ``mock_handler`` returns a string; need to wrap as dict to match
        # the AgentDef output schema. Simpler: build per-agent stub outputs.
        def stub_handler(agent, prompt, context):
            if agent.name == "planner":
                return {"plan": "p"}
            if agent.name == "researcher":
                return {"findings": "f"}
            return {"summary": "s"}

        emitter = WorkflowEventEmitter()
        captured_types: list[str] = []

        def capture(event: WorkflowEvent) -> None:
            captured_types.append(event.type)

        emitter.subscribe(capture)

        provider = CopilotProvider(mock_handler=stub_handler)
        engine = WorkflowEngine(config, provider, workflow_path=wf_path, event_emitter=emitter)

        # Sanity: without suppression, engine.run() emits workflow_started.
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
            await engine.run({"topic": "AI"})

        assert "workflow_started" in captured_types
        assert "workflow_completed" in captured_types

        # Reset and try resume with suppression.
        captured_types.clear()
        engine2 = WorkflowEngine(config, provider, workflow_path=wf_path, event_emitter=emitter)
        engine2.set_context(WorkflowContext())
        engine2.set_limits(
            LimitEnforcer.from_dict(
                {"current_iteration": 0, "max_iterations": 10, "execution_history": []},
                timeout_seconds=120,
                budget_usd=None,
                budget_mode="audit",
            )
        )
        engine2.context.set_workflow_inputs({"topic": "AI"})
        engine2.suppress_workflow_started_emit()
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
            await engine2.resume("planner")

        # No workflow_started should have been emitted on resume.
        assert "workflow_started" not in captured_types
        # But workflow_completed IS still emitted (only the start is suppressed).
        assert "workflow_completed" in captured_types

    def test_clear_web_dashboard_detaches_from_engine_and_dialog(self) -> None:
        """`clear_web_dashboard` drops the dashboard from engine + DialogHandler.

        Regression coverage for the ``resume_workflow_async`` post-fix:
        the engine captures the dashboard at construction time, so if
        ``dashboard.start()`` later fails, simply setting the CLI's local
        ``dashboard = None`` leaves dangling references inside the engine
        that would block on never-arriving WebSocket gate input.
        """
        from unittest.mock import MagicMock

        config = _multi_agent_config()
        fake_dashboard = MagicMock()
        engine = WorkflowEngine(config, web_dashboard=fake_dashboard)

        assert engine._web_dashboard is fake_dashboard
        assert engine._dialog_handler.web_dashboard is fake_dashboard

        engine.clear_web_dashboard()

        assert engine._web_dashboard is None
        assert engine._dialog_handler.web_dashboard is None


class TestResumeLaterGeneration:
    """Failure in a later generation resumes that generation (#669)."""

    @pytest.mark.asyncio
    async def test_failure_checkpoint_records_generation_and_resumes(self, tmp_path) -> None:
        import sys as _sys

        from conductor.config import load_config
        from conductor.engine.checkpoint import CheckpointManager
        from conductor.engine.context import WorkflowContext
        from conductor.engine.limits import LimitEnforcer
        from conductor.engine.workflow import RunContext, WorkflowEngine

        flag = tmp_path / "fail-once"
        flag.write_text("x")
        path = tmp_path / "wf.yaml"
        path.write_text(
            "workflow:\n  name: later\n  entry_point: s\n"
            "  input:\n    note: {type: string, required: false, default: orig}\n"
            "  limits: {max_generations: 3}\n"
            "agents:\n  - name: s\n    type: script\n"
            f"    command: {_sys.executable!r}\n"
            "    args: ['-c', 'print(1)']\n"
            "    routes:\n"
            "      - to: $continue\n        when: '{{ workflow.generation < 3 }}'\n"
            "        with: {note: 'gen{{ workflow.generation }}'}\n"
            "      - to: $end\n"
        )
        engine = WorkflowEngine(
            load_config(path), workflow_path=path, run_context=RunContext(run_id="later001")
        )
        original = engine._execute_script

        async def failing(agent, ctx):
            if engine.context.generation == 2 and flag.exists():
                flag.unlink()
                raise RuntimeError("transient")
            return await original(agent, ctx)

        engine._execute_script = failing  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="transient"):
            await engine.run({})
        cp_path = engine._last_checkpoint_path
        assert cp_path is not None
        cp = CheckpointManager.load_checkpoint(cp_path)
        assert cp.trigger == "failure"
        assert cp.generation == 2
        assert cp.context["workflow_inputs"]["note"] == "gen1"
        assert cp.accounting is not None

        resumed = WorkflowEngine(
            load_config(path), workflow_path=path, run_context=RunContext(run_id="later001")
        )
        resumed.set_context(WorkflowContext.from_dict(cp.context))
        resumed.set_limits(
            LimitEnforcer.from_dict(
                cp.limits, timeout_seconds=None, budget_usd=None, budget_mode="audit"
            )
        )
        await resumed.resume(cp.current_agent, checkpoint=cp)
        assert resumed.context.generation == 3
        assert resumed.context.workflow_inputs["note"] == "gen2"
        assert resumed.context.original_inputs == {"note": "orig"}


class TestRestoreAccounting:
    def test_absent_accounting_keeps_legacy_defaults(self) -> None:
        engine = WorkflowEngine(_multi_agent_config())
        tracker = engine.usage_tracker
        engine.restore_accounting(None)
        assert engine.usage_tracker is tracker
        assert engine.limits.accounting_state() == {"budget_last_emitted_usd": None}

    @pytest.mark.parametrize(
        ("section", "value"),
        [
            ("usage", {}),
            ("usage", {"agents": []}),
            ("limits", {"budget_last_emitted_usd": float("nan")}),
            ("limits", {"budget_last_emitted_usd": float("inf")}),
            ("limits", {"budget_last_emitted_usd": -1}),
            ("limits", None),
            ("limits", []),
            ("limits", [1]),
            ("limits", "bad"),
            ("limits", 1),
            ("limits", {}),
        ],
    )
    def test_malformed_accounting_rejected_before_installing(self, section, value) -> None:
        engine = WorkflowEngine(_multi_agent_config())
        tracker = engine.usage_tracker
        engine.limits.restore_accounting_state({"budget_last_emitted_usd": 2.0})
        accounting = {
            "version": 1,
            "usage": UsageTracker().to_dict(),
            "limits": {"budget_last_emitted_usd": 3.0},
        }
        accounting[section] = value
        with pytest.raises(CheckpointError, match="accounting block is malformed"):
            engine.restore_accounting(accounting)
        assert engine.usage_tracker is tracker
        assert engine.limits.accounting_state() == {"budget_last_emitted_usd": 2.0}
        assert engine._accounting_restored is False


class TestHandledFailureResume:
    """A handled source failure survives a handler failure and resume (issue #698)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("context_mode", ["accumulate", "explicit"])
    async def test_handler_failure_checkpoints_handler_with_source_error(
        self, tmp_path: Path, context_mode: Literal["accumulate", "explicit"]
    ) -> None:
        from conductor.config.schema import OnFailureDef

        wf_path = _write_workflow(tmp_path, "name: failure-resume\n")
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="failure-resume",
                entry_point="analyzer",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode=context_mode),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(
                    name="analyzer",
                    model="gpt-4",
                    prompt="Analyze",
                    output={"summary": OutputField(type="string")},
                    on_failure=OnFailureDef(to="fallback"),
                    routes=[RouteDef(to="$end")],
                ),
                AgentDef(
                    name="fallback",
                    model="gpt-4",
                    prompt="Recover from {{ analyzer.error.kind }}: {{ analyzer.error.message }}",
                    input=["analyzer.error.kind", "analyzer.error.message"],
                    output={"summary": OutputField(type="string")},
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"summary": "{{ fallback.output.summary }}"},
        )
        calls: list[str] = []
        prompts: list[str] = []
        fallback_ok = {"value": False}

        def handler(agent, prompt, context):
            calls.append(agent.name)
            if agent.name == "analyzer":
                raise ProviderError(
                    "HTTP 503 from model", is_retryable=False, failure_kind="provider_error"
                )
            prompts.append(prompt)
            if not fallback_ok["value"]:
                raise ProviderError("fallback unavailable", is_retryable=False)
            return {"summary": "recovered"}

        provider = CopilotProvider(mock_handler=handler)
        engine = WorkflowEngine(config, provider, workflow_path=wf_path)
        with (
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
            pytest.raises(ProviderError, match="fallback unavailable"),
        ):
            await engine.run({})

        assert engine._last_checkpoint_path is not None
        cp = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
        assert cp.current_agent == "fallback"
        assert cp.context["agent_errors"] == {
            "analyzer": {"kind": "provider_error", "message": "HTTP 503 from model"}
        }
        assert "analyzer" not in cp.context["agent_outputs"]

        fallback_ok["value"] = True
        calls.clear()
        engine2 = WorkflowEngine(config, provider, workflow_path=wf_path)
        engine2.set_context(WorkflowContext.from_dict(cp.context))
        engine2.set_limits(
            LimitEnforcer.from_dict(
                cp.limits,
                timeout_seconds=config.workflow.limits.timeout_seconds,
                budget_usd=config.workflow.limits.budget_usd,
                budget_mode=config.workflow.limits.budget_mode,
            )
        )
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
            result = await engine2.resume(cp.current_agent)

        assert result == {"summary": "recovered"}
        assert calls == ["fallback"]  # the source is not re-executed
        assert prompts == ["Recover from provider_error: HTTP 503 from model"] * 2


class TestProviderSessionRecovery:
    """Which provider sessions a checkpoint lets ``resume`` continue (#722)."""

    _WORKFLOW = """
workflow:
  name: recovery
  entry_point: work
  runtime:
    provider: copilot
    default_model: gpt-5
  limits:
    max_iterations: 20
agents:
  - name: work
    prompt: "TASK:work"
    on_failure:
      to: work
    routes:
      - to: done
        when: "{when}"
  - name: done
    type: set
    values:
      ok: "yes"
    routes:
      - to: $end
output:
  finished: "yes"
"""

    @pytest.fixture(autouse=True)
    def _checkpoints(self, tmp_path: Path) -> Any:
        directory = tmp_path / "checkpoints"
        directory.mkdir()
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=directory):
            yield

    def _workflow(self, tmp_path: Path, when: str = "{{ true }}") -> Path:
        path = tmp_path / "workflow.yaml"
        path.write_text(self._WORKFLOW.replace("{when}", when), encoding="utf-8")
        return path

    async def _interrupted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **engine_kwargs: Any
    ) -> tuple[Path, Any, CheckpointData]:
        from conductor.cli.run import _run_with_stop_signal
        from conductor.config.loader import load_workflow
        from tests.test_providers.copilot_session_harness import (
            ScriptedCopilotClient,
            StopWhen,
            load_latest,
            scripted_provider,
        )

        workflow = self._workflow(tmp_path)
        client = ScriptedCopilotClient()
        client.hang_once.add("work")
        engine = WorkflowEngine(
            load_workflow(workflow), scripted_provider(client, monkeypatch), workflow_path=workflow
        )
        with pytest.raises(ExecutionError, match="stopped by user"):
            await _run_with_stop_signal(engine, {}, StopWhen(client.hung))
        return workflow, client, load_latest(engine)

    async def test_single_provider_engine_restores_the_record(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests.test_providers.copilot_session_harness import resumed_engine, scripted_provider

        workflow, client, checkpoint = await self._interrupted(tmp_path, monkeypatch)
        provider = scripted_provider(client, monkeypatch)
        engine = resumed_engine(workflow, checkpoint, provider=provider)

        await engine.resume(checkpoint.current_agent, checkpoint=checkpoint)

        assert [sid for sid, _ in client.resumes] == ["sid-1"]
        assert provider.get_resume_records() == []

    async def test_registry_engine_restores_the_record_lazily(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.config.loader import load_workflow
        from conductor.providers.registry import ProviderRegistry
        from tests.test_providers.copilot_session_harness import resumed_engine, scripted_provider

        workflow, client, checkpoint = await self._interrupted(tmp_path, monkeypatch)
        registry = ProviderRegistry(load_workflow(workflow))
        engine = resumed_engine(workflow, checkpoint, registry=registry)
        provider = scripted_provider(client, monkeypatch)

        with patch("conductor.providers.registry.create_provider", return_value=provider):
            await engine.resume(checkpoint.current_agent, checkpoint=checkpoint)

        assert [sid for sid, _ in client.resumes] == ["sid-1"]
        assert registry.pending_resume_records() == []

    async def test_failure_before_session_creation_keeps_the_candidate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests.test_providers.copilot_session_harness import (
            load_latest,
            resumed_engine,
            scripted_provider,
        )

        workflow, client, checkpoint = await self._interrupted(tmp_path, monkeypatch)
        provider = scripted_provider(client, monkeypatch)

        async def runtime_down() -> None:
            raise ProviderError("runtime unavailable", is_retryable=False)

        monkeypatch.setattr(provider, "_ensure_client_started", runtime_down)
        engine = resumed_engine(workflow, checkpoint, provider=provider)
        with pytest.raises(ProviderError, match="runtime unavailable"):
            await engine.resume(checkpoint.current_agent, checkpoint=checkpoint)

        # The provider never reached the candidate, so the next resume can.
        assert load_latest(engine).provider_resume_sessions == checkpoint.provider_resume_sessions
        assert client.resumes == []

    async def test_post_completion_routing_failure_exports_no_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.config.loader import load_workflow
        from tests.test_providers.copilot_session_harness import (
            ScriptedCopilotClient,
            load_latest,
            scripted_provider,
        )

        workflow = self._workflow(tmp_path, when="{{ work.output.missing.deeper > 1 }}")
        client = ScriptedCopilotClient()
        engine = WorkflowEngine(
            load_workflow(workflow), scripted_provider(client, monkeypatch), workflow_path=workflow
        )

        with pytest.raises(Exception):  # noqa: B017 - any routing failure
            await engine.run({})

        checkpoint = load_latest(engine)
        assert checkpoint.current_agent == "work"
        # The agent's call completed; only the routing after it failed.
        assert checkpoint.provider_resume_sessions == []

    async def test_handled_failure_session_is_never_resumed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.cli.run import _run_with_stop_signal
        from conductor.config.loader import load_workflow
        from tests.test_providers.copilot_session_harness import (
            ScriptedCopilotClient,
            StopWhen,
            load_latest,
            scripted_provider,
        )

        workflow = self._workflow(tmp_path)
        client = ScriptedCopilotClient()
        # The first call fails and is routed back to ``work`` by on_failure;
        # the handler invocation is then interrupted.
        client.fail_once.add("work")
        client.hang_once.add("work")
        engine = WorkflowEngine(
            load_workflow(workflow), scripted_provider(client, monkeypatch), workflow_path=workflow
        )
        with pytest.raises(ExecutionError, match="stopped by user"):
            await _run_with_stop_signal(engine, {}, StopWhen(client.hung))

        (record,) = load_latest(engine).provider_resume_sessions
        assert record["session"] == "sid-2"
        assert record["identity"]["iteration"] == 1

    async def test_second_interruption_after_resume_exports_the_session_again(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.cli.run import _resume_with_stop_signal
        from tests.test_providers.copilot_session_harness import (
            StopWhen,
            load_latest,
            resumed_engine,
            scripted_provider,
        )

        workflow, client, checkpoint = await self._interrupted(tmp_path, monkeypatch)
        client.hang_once.add("work")
        client.hung.clear()
        engine = resumed_engine(
            workflow, checkpoint, provider=scripted_provider(client, monkeypatch)
        )

        with pytest.raises(ExecutionError, match="stopped by user"):
            await _resume_with_stop_signal(
                engine, checkpoint.current_agent, StopWhen(client.hung), checkpoint=checkpoint
            )

        assert load_latest(engine).provider_resume_sessions == checkpoint.provider_resume_sessions
