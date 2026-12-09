"""Integration tests for periodic / milestone checkpoints (issue #244).

These tests drive the real :class:`WorkflowEngine` execution loop with
provider-free ``script``/``set`` steps and assert the periodic checkpoint
behavior wired in at the loop boundary:

- disabled by default (no behavior change)
- ``every_agent`` saves at each boundary, skipping the first iteration
- ``every_seconds`` throttles saves to boundaries past the interval
- periodic checkpoints are cleaned up on successful completion
- sub-workflow engines never write periodic checkpoints
- on failure, periodic checkpoints are retained alongside the failure one
- resuming from a periodic checkpoint continues forward without re-running
  already-completed steps
"""

from __future__ import annotations

import sys
import time as _time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from conductor.config import load_config_string
from conductor.config.schema import (
    AgentDef,
    CheckpointConfig,
    LimitsConfig,
    RouteDef,
    RuntimeConfig,
    ScriptStepDef,
    SetStepDef,
    TerminateStepDef,
    WorkflowConfig,
    WorkflowDef,
)
from conductor.engine.checkpoint import CheckpointManager
from conductor.engine.workflow import RunContext, WorkflowEngine
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.exceptions import ConductorError

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _runtime_with_checkpoint(checkpoint: CheckpointConfig) -> RuntimeConfig:
    """Build a RuntimeConfig with a periodic-checkpoint block."""
    runtime = RuntimeConfig(provider="copilot")
    runtime.checkpoint = checkpoint
    return runtime


def _script(name: str, text: str, to: str) -> AgentDef:
    """A script step that prints *text* and routes to *to*."""
    return ScriptStepDef(
        name=name,
        command=sys.executable,
        args=["-c", f"print({text!r})"],
        routes=[RouteDef(to=to)],
    )


def _three_step_config(
    checkpoint: CheckpointConfig | None = None,
    *,
    last_step: AgentDef | None = None,
) -> WorkflowConfig:
    """Build a linear step1 -> step2 -> step3 -> $end workflow."""
    runtime = RuntimeConfig(provider="copilot")
    if checkpoint is not None:
        runtime.checkpoint = checkpoint
    third = last_step or _script("step3", "three", "$end")
    return WorkflowConfig(
        workflow=WorkflowDef(
            name="periodic-ckpt",
            entry_point="step1",
            runtime=runtime,
            limits=LimitsConfig(max_iterations=20),
        ),
        agents=[
            _script("step1", "one", "step2"),
            _script("step2", "two", "step3"),
            third,
        ],
        output={},
    )


def _capture_checkpoints(emitter: WorkflowEventEmitter) -> list[dict[str, Any]]:
    """Subscribe to the emitter and collect checkpoint_saved event data."""
    saved: list[dict[str, Any]] = []

    def _on(event: WorkflowEvent) -> None:
        if event.type == "checkpoint_saved":
            saved.append(dict(event.data))

    emitter.subscribe(_on)
    return saved


def _make_engine(
    config: WorkflowConfig,
    workflow_path: Path,
    emitter: WorkflowEventEmitter,
    *,
    run_id: str = "run-1",
    subworkflow_depth: int = 0,
) -> WorkflowEngine:
    return WorkflowEngine(
        config,
        None,
        workflow_path=workflow_path,
        event_emitter=emitter,
        run_context=RunContext(run_id=run_id, log_file=""),
        _subworkflow_depth=subworkflow_depth,
    )


def _periodic_files(ckpt_dir: Path) -> list[Path]:
    return sorted(ckpt_dir.glob("*.json"))


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestPeriodicCheckpointEngine:
    @pytest.mark.asyncio
    async def test_disabled_by_default_emits_no_periodic(self, tmp_path: Path) -> None:
        wf = tmp_path / "wf.yaml"
        wf.write_text("name: periodic-ckpt\n")
        ckpt_dir = tmp_path / "ckpts"
        ckpt_dir.mkdir()
        emitter = WorkflowEventEmitter()
        saved = _capture_checkpoints(emitter)

        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=ckpt_dir):
            engine = _make_engine(_three_step_config(), wf, emitter)
            await engine.run({})

        assert saved == []
        assert _periodic_files(ckpt_dir) == []

    @pytest.mark.asyncio
    async def test_every_agent_saves_each_boundary_skipping_first(self, tmp_path: Path) -> None:
        wf = tmp_path / "wf.yaml"
        wf.write_text("name: periodic-ckpt\n")
        ckpt_dir = tmp_path / "ckpts"
        ckpt_dir.mkdir()
        emitter = WorkflowEventEmitter()
        saved = _capture_checkpoints(emitter)

        config = _three_step_config(CheckpointConfig(every_agent=True))
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=ckpt_dir):
            engine = _make_engine(config, wf, emitter)
            await engine.run({})

        # The entry-point boundary (step1) is skipped; step2 and step3 save.
        assert [d["agent_name"] for d in saved] == ["step2", "step3"]
        assert all(d["trigger"] == "periodic" for d in saved)
        assert all(d["error_type"] is None for d in saved)

    @pytest.mark.asyncio
    async def test_every_seconds_throttles_to_first_boundary(self, tmp_path: Path) -> None:
        wf = tmp_path / "wf.yaml"
        wf.write_text("name: periodic-ckpt\n")
        ckpt_dir = tmp_path / "ckpts"
        ckpt_dir.mkdir()
        emitter = WorkflowEventEmitter()
        saved = _capture_checkpoints(emitter)

        # A huge interval means only the first eligible boundary saves; later
        # boundaries are throttled out.
        config = _three_step_config(CheckpointConfig(every_seconds=9999))
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=ckpt_dir):
            engine = _make_engine(config, wf, emitter)
            await engine.run({})

        assert [d["agent_name"] for d in saved] == ["step2"]

    @pytest.mark.asyncio
    async def test_periodic_checkpoints_cleaned_up_on_success(self, tmp_path: Path) -> None:
        wf = tmp_path / "wf.yaml"
        wf.write_text("name: periodic-ckpt\n")
        ckpt_dir = tmp_path / "ckpts"
        ckpt_dir.mkdir()
        emitter = WorkflowEventEmitter()
        saved = _capture_checkpoints(emitter)

        config = _three_step_config(CheckpointConfig(every_agent=True))
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=ckpt_dir):
            engine = _make_engine(config, wf, emitter)
            await engine.run({})

        # Checkpoints were written during the run...
        assert len(saved) == 2
        # ...but cleaned up once the run completed successfully.
        assert _periodic_files(ckpt_dir) == []

    @pytest.mark.asyncio
    async def test_subworkflow_engine_does_not_checkpoint(self, tmp_path: Path) -> None:
        wf = tmp_path / "wf.yaml"
        wf.write_text("name: periodic-ckpt\n")
        ckpt_dir = tmp_path / "ckpts"
        ckpt_dir.mkdir()
        emitter = WorkflowEventEmitter()
        saved = _capture_checkpoints(emitter)

        config = _three_step_config(CheckpointConfig(every_agent=True))
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=ckpt_dir):
            engine = _make_engine(config, wf, emitter, subworkflow_depth=1)
            await engine.run({})

        assert saved == []
        assert _periodic_files(ckpt_dir) == []

    @pytest.mark.asyncio
    async def test_failure_retains_periodic_checkpoints(self, tmp_path: Path) -> None:
        wf = tmp_path / "wf.yaml"
        wf.write_text("name: periodic-ckpt\n")
        ckpt_dir = tmp_path / "ckpts"
        ckpt_dir.mkdir()
        emitter = WorkflowEventEmitter()
        _capture_checkpoints(emitter)

        # Last step is a set step that raises at render time (division by zero),
        # forcing a runtime failure after periodic checkpoints were saved.
        boom = SetStepDef(
            name="step3",
            value="{{ 1 // 0 }}",
            routes=[RouteDef(to="$end")],
        )
        config = _three_step_config(CheckpointConfig(every_agent=True), last_step=boom)
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=ckpt_dir):
            engine = _make_engine(config, wf, emitter)
            with pytest.raises(ConductorError):
                await engine.run({})

            checkpoints = CheckpointManager.list_checkpoints(wf)

        triggers = sorted(c.trigger for c in checkpoints)
        # Both periodic checkpoints (step2, step3) survive the failure, and a
        # failure checkpoint is written for the failed step.
        assert triggers.count("periodic") == 2
        assert triggers.count("failure") == 1

    @pytest.mark.asyncio
    async def test_resume_from_periodic_checkpoint_continues_forward(self, tmp_path: Path) -> None:
        wf = tmp_path / "wf.yaml"
        wf.write_text("name: periodic-ckpt\n")
        ckpt_dir = tmp_path / "ckpts"
        ckpt_dir.mkdir()

        # Each step appends to its own marker file so we can prove which steps
        # executed across the original run and the resume.
        c1, c2, c3 = (tmp_path / f"c{i}.txt" for i in (1, 2, 3))

        def counter_step(name: str, path: Path, to: str) -> AgentDef:
            code = f"open({str(path)!r}, 'a').write('x')"
            return ScriptStepDef(
                name=name,
                command=sys.executable,
                args=["-c", code],
                routes=[RouteDef(to=to)],
            )

        def build() -> WorkflowConfig:
            runtime = RuntimeConfig(provider="copilot")
            runtime.checkpoint = CheckpointConfig(every_agent=True)
            return WorkflowConfig(
                workflow=WorkflowDef(
                    name="periodic-ckpt",
                    entry_point="step1",
                    runtime=runtime,
                    limits=LimitsConfig(max_iterations=20),
                ),
                agents=[
                    counter_step("step1", c1, "step2"),
                    counter_step("step2", c2, "step3"),
                    counter_step("step3", c3, "$end"),
                ],
                output={},
            )

        emitter = WorkflowEventEmitter()
        # Keep the periodic checkpoint files around after success so we can
        # resume from one (the engine would otherwise clean them up).
        with (
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=ckpt_dir),
            patch.object(CheckpointManager, "cleanup_periodic_for_run"),
        ):
            engine = _make_engine(build(), wf, emitter)
            await engine.run({})

            # After the original run each step ran exactly once.
            assert c1.read_text() == "x"
            assert c2.read_text() == "x"
            assert c3.read_text() == "x"

            # Find the periodic checkpoint taken just before step3.
            step3_cp = next(
                c
                for c in CheckpointManager.list_checkpoints(wf)
                if c.trigger == "periodic" and c.current_agent == "step3"
            )

            # Resume from it with a fresh engine.
            from conductor.engine.context import WorkflowContext
            from conductor.engine.limits import LimitEnforcer

            resume_engine = _make_engine(build(), wf, WorkflowEventEmitter())
            resume_engine.set_context(WorkflowContext.from_dict(step3_cp.context))
            resume_engine.set_limits(
                LimitEnforcer.from_dict(
                    step3_cp.limits, timeout_seconds=None, budget_usd=None, budget_mode="audit"
                )
            )
            await resume_engine.resume("step3")

        # Resume re-ran only step3; step1 and step2 were not executed again.
        assert c1.read_text() == "x"
        assert c2.read_text() == "x"
        assert c3.read_text() == "xx"


class TestPeriodicCheckpointDue:
    """Unit tests for the _periodic_checkpoint_due throttle predicate."""

    def _engine(self, tmp_path: Path, cfg: CheckpointConfig) -> WorkflowEngine:
        wf = tmp_path / "wf.yaml"
        wf.write_text("name: periodic-ckpt\n")
        return _make_engine(_three_step_config(cfg), wf, WorkflowEventEmitter())

    def test_every_agent_always_due(self, tmp_path: Path) -> None:
        engine = self._engine(tmp_path, CheckpointConfig(every_agent=True))
        engine._last_periodic_checkpoint_time = _time.monotonic()  # recent
        assert engine._periodic_checkpoint_due(_time.monotonic()) is True

    def test_first_save_always_due(self, tmp_path: Path) -> None:
        engine = self._engine(tmp_path, CheckpointConfig(every_seconds=300))
        assert engine._last_periodic_checkpoint_time is None
        assert engine._periodic_checkpoint_due(_time.monotonic()) is True

    def test_throttled_before_interval(self, tmp_path: Path) -> None:
        engine = self._engine(tmp_path, CheckpointConfig(every_seconds=50))
        now = _time.monotonic()
        engine._last_periodic_checkpoint_time = now
        assert engine._periodic_checkpoint_due(now + 1.0) is False

    def test_refires_after_interval(self, tmp_path: Path) -> None:
        engine = self._engine(tmp_path, CheckpointConfig(every_seconds=50))
        now = _time.monotonic()
        engine._last_periodic_checkpoint_time = now
        assert engine._periodic_checkpoint_due(now + 60.0) is True


class TestPeriodicCheckpointFailureSurfacing:
    @pytest.mark.asyncio
    async def test_save_failure_is_nondisruptive_and_surfaced(self, tmp_path: Path) -> None:
        wf = tmp_path / "wf.yaml"
        wf.write_text("name: periodic-ckpt\n")
        ckpt_dir = tmp_path / "ckpts"
        ckpt_dir.mkdir()
        emitter = WorkflowEventEmitter()
        failed: list[dict[str, Any]] = []
        emitter.subscribe(
            lambda e: failed.append(dict(e.data)) if e.type == "checkpoint_save_failed" else None
        )

        config = _three_step_config(CheckpointConfig(every_agent=True))
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=ckpt_dir):
            engine = _make_engine(config, wf, emitter)
            # Make every periodic save raise; the run must still complete.
            with patch.object(engine, "_write_checkpoint", side_effect=RuntimeError("disk full")):
                result = await engine.run({})

        assert result == {}  # run completed undisturbed
        # Both boundaries (step2, step3) failed and were surfaced.
        assert len(failed) == 2
        assert failed[0]["trigger"] == "periodic"
        assert failed[0]["error_type"] == "RuntimeError"
        assert failed[0]["consecutive_failures"] == 1
        assert failed[1]["consecutive_failures"] == 2

    @pytest.mark.asyncio
    async def test_save_returning_none_is_surfaced(self, tmp_path: Path) -> None:
        wf = tmp_path / "wf.yaml"
        wf.write_text("name: periodic-ckpt\n")
        ckpt_dir = tmp_path / "ckpts"
        ckpt_dir.mkdir()
        emitter = WorkflowEventEmitter()
        failed: list[dict[str, Any]] = []
        emitter.subscribe(
            lambda e: failed.append(dict(e.data)) if e.type == "checkpoint_save_failed" else None
        )

        config = _three_step_config(CheckpointConfig(every_agent=True))
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=ckpt_dir):
            engine = _make_engine(config, wf, emitter)
            # save_checkpoint swallows its error and returns None.
            with patch.object(CheckpointManager, "save_checkpoint", return_value=None):
                await engine.run({})

        assert len(failed) == 2
        assert failed[0]["error_type"] is None  # no exception, just a None return


class TestPeriodicRotationEndToEnd:
    @pytest.mark.asyncio
    async def test_rotation_keeps_keep_last_during_run(self, tmp_path: Path) -> None:
        wf = tmp_path / "wf.yaml"
        wf.write_text("name: periodic-ckpt\n")
        ckpt_dir = tmp_path / "ckpts"
        ckpt_dir.mkdir()
        emitter = WorkflowEventEmitter()

        # 4 successful steps then a failing set step (so success-cleanup does
        # NOT run and we can observe the rotated periodic checkpoints on disk).
        boom = SetStepDef(name="boom", value="{{ 1 // 0 }}", routes=[RouteDef(to="$end")])
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="periodic-ckpt",
                entry_point="s1",
                runtime=_runtime_with_checkpoint(CheckpointConfig(every_agent=True, keep_last=2)),
                limits=LimitsConfig(max_iterations=20),
            ),
            agents=[
                _script("s1", "1", "s2"),
                _script("s2", "2", "s3"),
                _script("s3", "3", "s4"),
                _script("s4", "4", "boom"),
                boom,
            ],
            output={},
        )
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=ckpt_dir):
            engine = _make_engine(config, wf, emitter)
            with pytest.raises(ConductorError):
                await engine.run({})
            periodic = [
                c for c in CheckpointManager.list_checkpoints(wf) if c.trigger == "periodic"
            ]

        # keep_last=2 caps the retained periodic checkpoints despite >2 boundaries.
        assert len(periodic) == 2


class TestPeriodicCheckpointGroups:
    @pytest.mark.asyncio
    async def test_periodic_save_after_parallel_group(self, tmp_path: Path) -> None:
        wf = tmp_path / "wf.yaml"
        yaml = """
workflow:
  name: pgroup
  entry_point: group1
  runtime:
    checkpoint:
      every_agent: true
parallel:
  - name: group1
    agents:
      - a1
      - a2
    routes:
      - to: after
agents:
  - name: a1
    type: set
    value: "1"
  - name: a2
    type: set
    value: "2"
  - name: after
    type: set
    value: "done"
    routes:
      - to: $end
"""
        wf.write_text(yaml)
        ckpt_dir = tmp_path / "ckpts"
        ckpt_dir.mkdir()
        emitter = WorkflowEventEmitter()
        saved = _capture_checkpoints(emitter)

        config = load_config_string(yaml)
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=ckpt_dir):
            engine = _make_engine(config, wf, emitter)
            await engine.run({})

        # The boundary after the parallel group saves a periodic checkpoint
        # pointing at the next step ("after").
        assert [d["agent_name"] for d in saved] == ["after"]
        assert saved[0]["trigger"] == "periodic"


class TestPeriodicCleanupTerminalOutcomes:
    @pytest.mark.asyncio
    async def test_resume_to_success_cleans_periodic(self, tmp_path: Path) -> None:
        from conductor.engine.context import WorkflowContext
        from conductor.engine.limits import LimitEnforcer

        wf = tmp_path / "wf.yaml"
        wf.write_text("name: periodic-ckpt\n")
        ckpt_dir = tmp_path / "ckpts"
        ckpt_dir.mkdir()

        config = _three_step_config(CheckpointConfig(every_agent=True))
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=ckpt_dir):
            # First run: fail at the end so periodic checkpoints persist.
            boom_cfg = _three_step_config(
                CheckpointConfig(every_agent=True),
                last_step=SetStepDef(
                    name="step3", value="{{ 1 // 0 }}", routes=[RouteDef(to="$end")]
                ),
            )
            engine = _make_engine(boom_cfg, wf, WorkflowEventEmitter())
            with pytest.raises(ConductorError):
                await engine.run({})
            step3_cp = next(
                c
                for c in CheckpointManager.list_checkpoints(wf)
                if c.trigger == "periodic" and c.current_agent == "step3"
            )

            # Resume with a healthy config and let it complete successfully.
            resume_engine = _make_engine(config, wf, WorkflowEventEmitter())
            resume_engine.set_context(WorkflowContext.from_dict(step3_cp.context))
            resume_engine.set_limits(
                LimitEnforcer.from_dict(
                    step3_cp.limits, timeout_seconds=None, budget_usd=None, budget_mode="audit"
                )
            )
            await resume_engine.resume("step3")

            remaining = [
                c for c in CheckpointManager.list_checkpoints(wf) if c.trigger == "periodic"
            ]

        # A successful resume cleans up this run's periodic checkpoints.
        assert remaining == []

    @pytest.mark.asyncio
    async def test_failed_terminate_cleans_periodic(self, tmp_path: Path) -> None:
        wf = tmp_path / "wf.yaml"
        wf.write_text("name: periodic-ckpt\n")
        ckpt_dir = tmp_path / "ckpts"
        ckpt_dir.mkdir()

        # step1 -> step2 -> terminate(failed). Explicit failed terminate is
        # non-resumable, so its periodic checkpoints must be cleaned up.
        terminate = TerminateStepDef(name="stop", status="failed", reason="done")
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="periodic-ckpt",
                entry_point="step1",
                runtime=_runtime_with_checkpoint(CheckpointConfig(every_agent=True)),
                limits=LimitsConfig(max_iterations=20),
            ),
            agents=[
                _script("step1", "one", "step2"),
                _script("step2", "two", "stop"),
                terminate,
            ],
            output={},
        )
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=ckpt_dir):
            engine = _make_engine(config, wf, emitter=WorkflowEventEmitter())
            with pytest.raises(ConductorError):
                await engine.run({})
            remaining = [
                c for c in CheckpointManager.list_checkpoints(wf) if c.trigger == "periodic"
            ]

        assert remaining == []


class TestDashboardStopWithPeriodicCheckpoints:
    """Merge-interaction guard (#244 x #245): a prior periodic checkpoint sets
    _last_checkpoint_path, which must NOT cause handle_dashboard_stop to skip
    its save + workflow_failed emit (it uses a dedicated _dashboard_stop_handled
    flag instead)."""

    def test_stop_not_skipped_by_prior_periodic_checkpoint(self, tmp_path: Path) -> None:
        wf = tmp_path / "wf.yaml"
        wf.write_text("name: periodic-ckpt\n")
        ckpt_dir = tmp_path / "ckpts"
        ckpt_dir.mkdir()
        emitter = WorkflowEventEmitter()
        failed: list[dict[str, Any]] = []
        emitter.subscribe(
            lambda e: failed.append(dict(e.data)) if e.type == "workflow_failed" else None
        )

        config = _three_step_config(CheckpointConfig(every_agent=True))
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=ckpt_dir):
            engine = _make_engine(config, wf, emitter)
            engine._current_agent_name = "step2"
            # Simulate a periodic checkpoint already recorded earlier this run.
            engine._last_checkpoint_path = ckpt_dir / "prior-periodic.json"

            result = engine.handle_dashboard_stop("stopped by user")

        # handle_dashboard_stop still ran: it emitted the terminal event and
        # wrote a fresh checkpoint (did not early-return on the periodic path).
        assert len(failed) == 1
        assert failed[0]["stopped_by_user"] is True
        assert result is not None and result.exists()

    def test_stop_is_idempotent(self, tmp_path: Path) -> None:
        wf = tmp_path / "wf.yaml"
        wf.write_text("name: periodic-ckpt\n")
        ckpt_dir = tmp_path / "ckpts"
        ckpt_dir.mkdir()
        emitter = WorkflowEventEmitter()
        failed: list[dict[str, Any]] = []
        emitter.subscribe(
            lambda e: failed.append(dict(e.data)) if e.type == "workflow_failed" else None
        )

        config = _three_step_config(CheckpointConfig(every_agent=True))
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=ckpt_dir):
            engine = _make_engine(config, wf, emitter)
            engine._current_agent_name = "step2"
            first = engine.handle_dashboard_stop("stopped by user")
            second = engine.handle_dashboard_stop("stopped by user")

        # Second call is a no-op: same path returned, no duplicate event.
        assert first == second
        assert len(failed) == 1


class TestContinuationAndPeriodicCheckpoints:
    """Mandatory continuation saves are separate from best-effort periodic ones (#669)."""

    @staticmethod
    def _config(every_agent: bool) -> str:
        block = "    checkpoint: {every_agent: true}\n" if every_agent else ""
        return (
            "workflow:\n  name: cont\n  entry_point: s\n  limits: {max_generations: 3}\n"
            "  runtime:\n    provider: copilot\n" + block + "agents:\n"
            "  - name: s\n    type: set\n    value: '1'\n    routes:\n"
            "      - to: $continue\n        when: '{{ workflow.generation < 3 }}'\n"
            "      - to: $end\n"
        )

    @pytest.mark.parametrize("every_agent", [False, True])
    @pytest.mark.asyncio
    async def test_continuation_saves_without_periodic_and_cleans_up(
        self, tmp_path: Path, every_agent: bool
    ) -> None:
        path = tmp_path / "cont.yaml"
        path.write_text(self._config(every_agent))
        from conductor.config import load_config

        emitter = WorkflowEventEmitter()
        events: list[WorkflowEvent] = []
        emitter.subscribe(events.append)
        engine = WorkflowEngine(
            load_config(path),
            workflow_path=path,
            event_emitter=emitter,
            run_context=RunContext(run_id="cp000001"),
        )
        await engine.run({})
        markers = [e for e in events if e.type == "run_continued"]
        assert len(markers) == 2
        assert all(m.data["checkpoint_path"] for m in markers)
        # Iteration-zero skip: no periodic save at a fresh generation boundary.
        periodic = [
            e for e in events if e.type == "checkpoint_saved" and e.data["trigger"] == "periodic"
        ]
        assert periodic == []
        assert CheckpointManager.list_checkpoints(path) == []


class TestHandledFailurePeriodicCheckpoint:
    """A handled failure is persisted only by the existing loop-top save (issue #698)."""

    @pytest.mark.asyncio
    async def test_loop_top_save_captures_handler_cursor_and_error(self, tmp_path: Path) -> None:
        from conductor.config.schema import OnFailureDef, OutputField
        from conductor.exceptions import ProviderError
        from conductor.providers.copilot import CopilotProvider

        wf = tmp_path / "wf.yaml"
        wf.write_text("name: periodic-ckpt\n")
        ckpt_dir = tmp_path / "ckpts"
        ckpt_dir.mkdir()
        emitter = WorkflowEventEmitter()
        saved = _capture_checkpoints(emitter)
        runtime = _runtime_with_checkpoint(CheckpointConfig(every_agent=True))
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="periodic-ckpt",
                entry_point="analyzer",
                runtime=runtime,
                limits=LimitsConfig(max_iterations=20),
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
                    prompt="Recover from {{ analyzer.error.kind }}",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={},
        )

        def handler(agent: Any, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            if agent.name == "analyzer":
                raise ProviderError("HTTP 500", is_retryable=False, failure_kind="provider_error")
            raise ProviderError("handler broke", is_retryable=False)

        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=ckpt_dir):
            engine = WorkflowEngine(
                config,
                CopilotProvider(mock_handler=handler),
                workflow_path=wf,
                event_emitter=emitter,
                run_context=RunContext(run_id="run-1", log_file=""),
            )
            with pytest.raises(ProviderError, match="handler broke"):
                await engine.run({})

        periodic = [d for d in saved if d.get("trigger") == "periodic"]
        # No save is triggered by the handled failure itself: the only periodic
        # save is the existing loop-top boundary before the handler runs.
        assert [d["agent_name"] for d in periodic] == ["fallback"]
        loaded = [CheckpointManager.load_checkpoint(p) for p in _periodic_files(ckpt_dir)]
        at_handler = [cp for cp in loaded if cp.trigger == "periodic"]
        assert len(at_handler) == 1
        assert at_handler[0].current_agent == "fallback"
        assert at_handler[0].context["agent_errors"]["analyzer"]["kind"] == "provider_error"


class TestPeriodicCheckpointProviderSessions:
    """Boundary checkpoints never carry completed provider sessions (#722)."""

    _WORKFLOW = """
workflow:
  name: periodic-sessions
  entry_point: seed
  runtime:
    provider: copilot
    default_model: gpt-5
    checkpoint:
      every_agent: true
  limits:
    max_iterations: 30
agents:
  - name: seed
    type: set
    values:
      ready: "yes"
    routes:
      - to: work
  - name: work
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

    @staticmethod
    def _answer(engine: WorkflowEngine, answers: list[str]) -> None:
        from conductor.gates.human import GateResponse

        async def prompt(_gate: Any) -> GateResponse:
            value = answers.pop(0)
            return GateResponse(value=value, label=value)

        engine.gate_handler.prompt = prompt  # type: ignore[method-assign]

    async def test_loop_back_boundaries_export_no_completed_sessions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.config.loader import load_workflow
        from tests.test_providers.copilot_session_harness import (
            ScriptedCopilotClient,
            scripted_provider,
        )

        workflow = tmp_path / "workflow.yaml"
        workflow.write_text(self._WORKFLOW, encoding="utf-8")
        client = ScriptedCopilotClient()
        engine = WorkflowEngine(
            load_workflow(workflow), scripted_provider(client, monkeypatch), workflow_path=workflow
        )
        self._answer(engine, ["again", "again", "done"])
        save = CheckpointManager.save_checkpoint

        with (
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
            patch.object(CheckpointManager, "save_checkpoint", wraps=save) as spy,
        ):
            await engine.run({})

        periodic = [c.kwargs for c in spy.call_args_list if c.kwargs["trigger"] == "periodic"]
        assert {kwargs["current_agent"] for kwargs in periodic} >= {"work", "gate"}
        assert all(kwargs["provider_resume_sessions"] == [] for kwargs in periodic)
        assert all(kwargs["copilot_session_ids"] == {} for kwargs in periodic)
        assert len(client.creates) == 3

    async def test_unconsumed_restored_candidate_survives_a_boundary_save(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.cli.run import _run_with_stop_signal
        from conductor.config.loader import load_workflow
        from conductor.exceptions import ExecutionError
        from tests.test_providers.copilot_session_harness import (
            ScriptedCopilotClient,
            StopWhen,
            load_latest,
            resumed_engine,
            scripted_provider,
        )

        workflow = tmp_path / "workflow.yaml"
        workflow.write_text(self._WORKFLOW, encoding="utf-8")
        client = ScriptedCopilotClient()
        client.hang_once.add("work")
        engine = WorkflowEngine(
            load_workflow(workflow), scripted_provider(client, monkeypatch), workflow_path=workflow
        )
        with (
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
            pytest.raises(ExecutionError, match="stopped by user"),
        ):
            await _run_with_stop_signal(engine, {}, StopWhen(client.hung))
        checkpoint = load_latest(engine)
        (record,) = checkpoint.provider_resume_sessions

        resumed = resumed_engine(
            workflow, checkpoint, provider=scripted_provider(client, monkeypatch)
        )
        self._answer(resumed, ["done"])
        save = CheckpointManager.save_checkpoint
        with (
            patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
            patch.object(CheckpointManager, "save_checkpoint", wraps=save) as spy,
        ):
            await resumed.resume(checkpoint.current_agent, checkpoint=checkpoint)

        periodic = [c.kwargs for c in spy.call_args_list if c.kwargs["trigger"] == "periodic"]
        # Written at the loop top before the step dispatched: still recoverable.
        assert periodic[0]["current_agent"] == "work"
        assert periodic[0]["provider_resume_sessions"] == [record]
        # Once the step completed, nothing is exported.
        assert all(kwargs["provider_resume_sessions"] == [] for kwargs in periodic[1:])
        assert [sid for sid, _ in client.resumes] == [record["session"]]
