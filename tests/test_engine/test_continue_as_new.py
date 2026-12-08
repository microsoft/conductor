"""Engine tests for continue-as-new (``$continue`` routes, issue #669).

Drives the real :class:`WorkflowEngine` loop with provider-free steps (or the
Copilot mock handler) and asserts the generation boundary contract: counters,
history, outputs and sessions reset; run identity, cost, and the timeout
deadline persist; boundaries are checkpointed and bounded.
"""

from __future__ import annotations

import asyncio
import json
import sys
import textwrap
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from conductor.config import load_config_string
from conductor.engine.checkpoint import CheckpointManager
from conductor.engine.context import WorkflowContext
from conductor.engine.limits import LimitEnforcer
from conductor.engine.workflow import RunContext, WorkflowEngine
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.exceptions import (
    BudgetExceededError,
    ConfigurationError,
    MaxGenerationsError,
)
from conductor.providers.base import AgentOutput
from conductor.providers.copilot import CopilotProvider


def _config(body: str):
    return load_config_string(textwrap.dedent(body))


def _collect(emitter: WorkflowEventEmitter) -> list[WorkflowEvent]:
    events: list[WorkflowEvent] = []
    emitter.subscribe(events.append)
    return events


POLL = """
workflow:
  name: poll
  entry_point: poll
  input:
    cursor: {type: string, required: false, default: "000"}
    stop_at: {type: number, required: false, default: 3}
  limits: {max_iterations: 2}
agents:
  - name: poll
    type: set
    values:
      seen: "{{ workflow.input.cursor }}"
      gen: "{{ workflow.generation }}"
    routes:
      - to: $continue
        when: "{{ workflow.generation < workflow.input.stop_at }}"
        with:
          cursor: "00{{ workflow.generation }}"
      - to: $end
output:
  seen: "{{ poll.output.seen }}"
  gen: "{{ poll.output.gen }}"
"""


class TestGenerations:
    async def test_boundary_cleanup_drains_pool_before_propagating_cancellation(self) -> None:
        engine = WorkflowEngine(_config(POLL))
        first = AsyncMock()
        second = AsyncMock()
        closing = asyncio.Event()

        async def close_first(*, strict: bool) -> None:
            assert strict
            closing.set()
            await asyncio.Event().wait()

        first.close.side_effect = close_first
        keys = [("first",), ("second",)]
        engine._mcp_step_managers.update(zip(keys, [first, second], strict=True))
        engine._mcp_step_locks.update({key[0]: asyncio.Lock() for key in keys})

        cleanup = asyncio.create_task(engine._close_mcp_step_managers_strict())
        await closing.wait()
        cleanup.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cleanup

        first.close.assert_awaited_once_with(strict=True)
        second.close.assert_awaited_once_with(strict=True)
        assert engine._mcp_step_managers == {keys[0]: first}
        assert set(engine._mcp_step_locks) == {keys[0][0]}

    async def test_provider_free_generations_allow_heartbeat_progress(self) -> None:
        engine = WorkflowEngine(_config(POLL))
        observed: list[int] = []

        async def heartbeat() -> None:
            while engine.context.generation < 100:
                observed.append(engine.context.generation)
                await asyncio.sleep(0)

        task = asyncio.create_task(heartbeat())
        try:
            await engine.run({"stop_at": 100})
            await task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        assert any(1 < generation < 100 for generation in observed)

    async def test_provider_free_generations_accept_scheduled_cancellation(self) -> None:
        engine = WorkflowEngine(_config(POLL))
        task = asyncio.create_task(engine.run({"stop_at": 500}))
        asyncio.get_running_loop().call_later(0.01, task.cancel)

        with pytest.raises(asyncio.CancelledError):
            await task

        assert engine.context.generation < 500

    @pytest.mark.asyncio
    async def test_generations_restart_entry_point_with_carried_inputs(self) -> None:
        emitter = WorkflowEventEmitter()
        events = _collect(emitter)
        engine = WorkflowEngine(_config(POLL), event_emitter=emitter)

        result = await engine.run({})

        assert engine.context.generation == 3
        assert engine.context.workflow_inputs["cursor"] == "002"
        assert result["gen"] == 3
        markers = [e for e in events if e.type == "run_continued"]
        assert [m.data["generation"] for m in markers] == [2, 3]
        assert markers[0].data["previous_generation"] == 1
        assert markers[0].data["from_agent"] == "poll"
        assert markers[0].data["entry_point"] == "poll"
        assert markers[0].data["carried_inputs"] == ["cursor"]
        assert markers[1].data["lifetime_iterations"] == 2
        assert all(e.data["generation"] >= 1 for e in events)
        started = next(e for e in events if e.type == "workflow_started")
        assert started.data["generation"] == 1
        assert started.data["continuation_enabled"] is True

    @pytest.mark.asyncio
    async def test_numeric_looking_string_cursor_is_preserved(self) -> None:
        engine = WorkflowEngine(_config(POLL))
        await engine.run({"stop_at": 2})
        assert engine.context.workflow_inputs["cursor"] == "001"
        assert isinstance(engine.context.workflow_inputs["cursor"], str)

    @pytest.mark.asyncio
    async def test_next_inputs_overlay_original_inputs_not_previous_overrides(self) -> None:
        config = _config(
            """
            workflow:
              name: overlay
              entry_point: step
              input:
                a: {type: string, required: false, default: "a0"}
                b: {type: string, required: false, default: "b0"}
              limits: {max_generations: 3}
            agents:
              - name: step
                type: set
                value: "{{ workflow.input.a }}-{{ workflow.input.b }}"
                routes:
                  - to: $continue
                    when: "{{ workflow.generation == 1 }}"
                    with: {a: "a1"}
                  - to: $continue
                    when: "{{ workflow.generation == 2 }}"
                    with: {b: "b2"}
                  - to: $end
            output:
              value: "{{ step.output }}"
            """
        )
        engine = WorkflowEngine(config)
        result = await engine.run({"b": "given"})
        # Generation 3 starts from the original inputs plus only b's carry.
        assert result["value"] == "a0-b2"
        assert engine.context.original_inputs == {"a": "a0", "b": "given"}

    @pytest.mark.asyncio
    async def test_counters_history_and_outputs_reset(self) -> None:
        config = _config(
            """
            workflow:
              name: reset
              entry_point: first
              limits: {max_iterations: 2}
            agents:
              - name: first
                type: set
                value: "{{ workflow.generation }}"
                routes:
                  - to: second
              - name: second
                type: set
                value: "{{ first.output }}"
                routes:
                  - to: $continue
                    when: "{{ workflow.generation < 5 }}"
                  - to: $end
            output:
              history: "{{ context.history | length if context is defined else 0 }}"
            """
        )
        engine = WorkflowEngine(config)
        await engine.run({})
        assert engine.context.generation == 5
        assert engine.limits.current_iteration == 2
        assert engine.limits.execution_history == ["first", "second"]
        assert engine.limits.lifetime_iterations == 8
        assert engine.limits.total_iterations == 10
        assert set(engine.context.agent_outputs) == {"first", "second"}
        summary = engine.get_execution_summary()
        assert summary["generation"] == 5
        assert summary["total_iterations"] == 10
        assert summary["iterations"] == 2

    @pytest.mark.asyncio
    async def test_exact_iteration_boundary_continues(self) -> None:
        """A route at the last allowed iteration continues; continuation is not an iteration."""
        config = _config(
            """
            workflow:
              name: exact
              entry_point: only
              limits: {max_iterations: 1, max_generations: 4}
            agents:
              - name: only
                type: set
                value: "x"
                routes:
                  - to: $continue
                    when: "{{ workflow.generation < 4 }}"
                  - to: $end
            """
        )
        engine = WorkflowEngine(config)
        await engine.run({})
        assert engine.context.generation == 4

    @pytest.mark.asyncio
    async def test_iteration_extension_does_not_carry_over(self) -> None:
        engine = WorkflowEngine(_config(POLL))
        engine.limits.increase_limit(7)
        await engine.run({"stop_at": 2})
        assert engine.limits.max_iterations == 2

    @pytest.mark.asyncio
    async def test_thousands_of_generations_stay_bounded(self) -> None:
        config = _config(
            """
            workflow:
              name: many
              entry_point: tick
              input:
                n: {type: number, required: false, default: 0}
              limits: {max_iterations: 1}
            agents:
              - name: tick
                type: set
                value: "{{ workflow.input.n + 1 }}"
                routes:
                  - to: $continue
                    when: "{{ output < 2500 }}"
                    with: {n: "{{ output }}"}
                  - to: $end
            output:
              n: "{{ tick.output }}"
            """
        )
        emitter = WorkflowEventEmitter()
        engine = WorkflowEngine(config, event_emitter=emitter)
        result = await engine.run({})
        assert result["n"] == 2500
        assert engine.context.generation == 2500
        assert len(engine.limits.execution_history) == 1
        assert len(engine.context.agent_outputs) == 1
        assert engine.usage_tracker.get_summary().agents == []
        assert engine._pricing_resolved == {}
        assert engine._in_flight_attempts == {}


def _script_step(name: str, routes: str) -> str:
    return f"""
  - name: {name}
    type: script
    command: {json.dumps(sys.executable)}
    args: ["-c", "print(1)"]
{routes}"""


ROUTES = """    routes:
      - to: $continue
        when: "{{ workflow.generation < 2 }}"
      - to: $end
"""


class TestEveryRoutePath:
    """Every routable step and group handles ``$continue`` through one transition."""

    @pytest.mark.parametrize(
        "agents,parallel,for_each,entry",
        [
            (
                "  - name: s\n    type: set\n    value: '1'\n" + ROUTES,
                "",
                "",
                "s",
            ),
            (_script_step("s", ROUTES), "", "", "s"),
            ("  - name: s\n    type: wait\n    duration: 0.001\n" + ROUTES, "", "", "s"),
            (
                "  - name: a\n    type: set\n    value: '1'\n"
                "  - name: b\n    type: set\n    value: '2'\n",
                "parallel:\n  - name: g\n    agents: [a, b]\n" + ROUTES,
                "",
                "g",
            ),
            (
                "  - name: seed\n    type: set\n    values: {items: '[1, 2]'}\n"
                "    routes: [{to: fe}]\n",
                "",
                "for_each:\n  - name: fe\n    type: for_each\n    source: seed.output.items\n"
                "    as: item\n    agent:\n      name: inner\n      type: set\n"
                "      value: '{{ item }}'\n" + ROUTES,
                "seed",
            ),
        ],
        ids=["set", "script", "wait", "parallel", "for_each"],
    )
    @pytest.mark.asyncio
    async def test_route_path(self, agents: str, parallel: str, for_each: str, entry: str) -> None:
        body = (
            f"workflow:\n  name: paths\n  entry_point: {entry}\n"
            f"  limits: {{max_generations: 2}}\nagents:\n{agents}{parallel}{for_each}"
        )
        engine = WorkflowEngine(load_config_string(body))
        await engine.run({})
        assert engine.context.generation == 2

    @pytest.mark.asyncio
    async def test_mcp_and_questions_paths(self) -> None:
        config = _config(
            """
            workflow:
              name: paths
              entry_point: ask
              limits: {max_generations: 3}
              runtime:
                mcp_servers:
                  srv: {command: "true"}
            agents:
              - name: ask
                type: questions
                questions: [{text: "q?"}]
                routes:
                  - to: $continue
                    when: "{{ workflow.generation < 2 }}"
                  - to: call
              - name: call
                type: mcp
                server: srv
                tool: t
                routes:
                  - to: $continue
                    when: "{{ workflow.generation < 3 }}"
                  - to: $end
            """
        )
        engine = WorkflowEngine(config)

        async def fake_questions(agent: Any) -> dict[str, Any]:
            return {"outcome": "completed", "answers": {}}

        async def fake_mcp(agent: Any, ctx: Any, **_kw: Any) -> dict[str, Any]:
            return {"content": [], "structured": None, "is_error": False}

        with (
            patch.object(engine, "_run_questions_step", side_effect=fake_questions),
            patch.object(engine, "_run_mcp_step", side_effect=fake_mcp),
        ):
            await engine.run({})
        assert engine.context.generation == 3

    @pytest.mark.asyncio
    async def test_agent_and_subworkflow_paths(self, tmp_path: Path) -> None:
        child = tmp_path / "child.yaml"
        child.write_text(
            textwrap.dedent(
                """
                workflow: {name: child, entry_point: c}
                agents:
                  - name: c
                    type: set
                    value: "done"
                    routes: [{to: $end}]
                output: {v: "{{ c.output }}"}
                """
            )
        )
        parent = tmp_path / "parent.yaml"
        parent.write_text(
            textwrap.dedent(
                """
                workflow:
                  name: parent
                  entry_point: think
                  limits: {max_generations: 3}
                agents:
                  - name: think
                    prompt: "hi"
                    routes:
                      - to: $continue
                        when: "{{ workflow.generation < 2 }}"
                      - to: sub
                  - name: sub
                    type: workflow
                    workflow: ./child.yaml
                    routes:
                      - to: $continue
                        when: "{{ workflow.generation < 3 }}"
                      - to: $end
                """
            )
        )
        from conductor.config import load_config

        provider = CopilotProvider(mock_handler=lambda *_a, **_kw: {})
        resets: list[int] = []
        original_reset = provider.reset_for_generation

        async def counting_reset() -> None:
            resets.append(1)
            await original_reset()

        provider.reset_for_generation = counting_reset  # type: ignore[method-assign]

        async def execute(*_a: Any, **_kw: Any) -> AgentOutput:
            return AgentOutput(content={"ok": True}, raw_response="{}")

        provider.execute = execute  # type: ignore[method-assign]
        engine = WorkflowEngine(load_config(parent), provider, workflow_path=parent)
        await engine.run({})
        assert engine.context.generation == 3
        assert len(resets) == 2


class TestScope:
    @pytest.mark.asyncio
    async def test_nested_continuation_rejected_without_static_validation(
        self, tmp_path: Path
    ) -> None:
        child = tmp_path / "child.yaml"
        child.write_text(
            "workflow: {name: child, entry_point: c}\n"
            "agents:\n  - name: c\n    type: set\n    value: '1'\n"
            "    routes: [{to: $continue}]\n"
        )
        parent = tmp_path / "parent.yaml"
        parent.write_text(
            "workflow: {name: parent, entry_point: sub}\n"
            "agents:\n  - name: sub\n    type: workflow\n    workflow: ./child.yaml\n"
        )
        from conductor.config import load_config

        engine = WorkflowEngine(load_config(parent), workflow_path=parent)
        with pytest.raises(ConfigurationError, match="supported only in the root"):
            await engine.run({})

    @pytest.mark.asyncio
    async def test_retained_workspace_rejected(self) -> None:
        config = _config(
            """
            workflow:
              name: ws
              entry_point: s
              workspace: {persistence: durable}
            agents:
              - name: s
                type: set
                value: "1"
                routes: [{to: $continue}]
            """
        )
        engine = WorkflowEngine(config)
        with pytest.raises(ConfigurationError, match="workflow.workspace"):
            await engine.run({})

    @pytest.mark.asyncio
    async def test_unresettable_provider_rejected_before_dispatch(self) -> None:
        config = _config(
            """
            workflow:
              name: remote
              entry_point: a
            agents:
              - name: a
                provider: aca
                prompt: hi
                routes: [{to: $continue}]
            """
        )
        engine = WorkflowEngine(config)
        with pytest.raises(ConfigurationError, match="cannot reset"):
            await engine.run({})

    @pytest.mark.asyncio
    async def test_script_only_workflow_instantiates_no_provider(self) -> None:
        from conductor.providers.registry import ProviderRegistry

        config = _config(
            f"""
            workflow:
              name: scripts
              entry_point: s
              limits: {{max_generations: 3}}
            agents:
              - name: s
                type: script
                command: {json.dumps(sys.executable)}
                args: ["-c", "print(1)"]
                routes:
                  - to: $continue
                    when: "{{{{ workflow.generation < 3 }}}}"
                  - to: $end
            """
        )
        async with ProviderRegistry(config) as registry:
            engine = WorkflowEngine(config, registry=registry)
            await engine.run({})
            assert registry.get_active_providers() == {}
        assert engine.context.generation == 3


class TestCeilingAndSafeguards:
    @pytest.mark.asyncio
    async def test_generation_ceiling_is_terminal_without_checkpoint(self, tmp_path: Path) -> None:
        path = tmp_path / "ceiling.yaml"
        path.write_text(
            "workflow:\n  name: ceiling\n  entry_point: s\n  limits: {max_generations: 2}\n"
            "agents:\n  - name: s\n    type: set\n    value: '1'\n"
            "    routes: [{to: $continue}]\n"
        )
        from conductor.config import load_config

        emitter = WorkflowEventEmitter()
        events = _collect(emitter)
        engine = WorkflowEngine(
            load_config(path),
            workflow_path=path,
            event_emitter=emitter,
            run_context=RunContext(run_id="ceil0001"),
        )
        with pytest.raises(MaxGenerationsError) as excinfo:
            await engine.run({})
        assert excinfo.value.generation == 2
        assert excinfo.value.max_generations == 2
        failed = [e for e in events if e.type == "workflow_failed"]
        assert len(failed) == 1
        assert failed[0].data["max_generations"] == 2
        assert [e for e in events if e.type == "checkpoint_saved"] == []
        assert CheckpointManager.list_checkpoints(path) == []
        assert engine._last_checkpoint_path is None

    @pytest.mark.asyncio
    async def test_cost_and_timeout_deadline_persist(self) -> None:
        config = _config(
            """
            workflow:
              name: cost
              entry_point: a
              limits: {max_generations: 3, timeout_seconds: 600}
            agents:
              - name: a
                prompt: hi
                routes:
                  - to: $continue
                    when: "{{ workflow.generation < 3 }}"
                  - to: $end
            """
        )
        provider = CopilotProvider(mock_handler=lambda *_a, **_kw: {})

        async def execute(*_a: Any, **_kw: Any) -> AgentOutput:
            return AgentOutput(
                content={},
                raw_response="{}",
                input_tokens=1000,
                output_tokens=0,
                model="claude-sonnet-4",
            )

        provider.execute = execute  # type: ignore[method-assign]
        engine = WorkflowEngine(config, provider)
        start_times: list[float | None] = []
        original = engine._continue_as_new

        async def spy(source: str, carried: dict[str, Any]) -> str:
            start_times.append(engine.limits.start_time)
            return await original(source, carried)

        engine._continue_as_new = spy  # type: ignore[method-assign]
        await engine.run({})
        summary = engine.usage_tracker.get_summary()
        assert summary.total_input_tokens == 3000
        assert len(summary.agents) == 1
        assert summary.lifetime.row_count == 2
        assert start_times[0] == start_times[1] == engine.limits.start_time

    @pytest.mark.asyncio
    async def test_enforced_budget_does_not_reset_at_continuation(self) -> None:
        config = _config(
            """
            workflow:
              name: budget
              entry_point: a
              limits: {budget_usd: 0.005, budget_mode: enforce, max_generations: 10}
            agents:
              - name: a
                prompt: hi
                routes: [{to: $continue}]
            """
        )
        provider = CopilotProvider(mock_handler=lambda *_a, **_kw: {})

        async def execute(*_a: Any, **_kw: Any) -> AgentOutput:
            # ~$0.003 per call on claude-sonnet-4: one call is under budget, two are over.
            return AgentOutput(
                content={},
                raw_response="{}",
                input_tokens=1000,
                output_tokens=0,
                model="claude-sonnet-4",
            )

        provider.execute = execute  # type: ignore[method-assign]
        engine = WorkflowEngine(config, provider)
        with pytest.raises(BudgetExceededError):
            await engine.run({})
        assert engine.context.generation == 2


class TestBoundaryCheckpoints:
    async def test_oci_resume_from_continuation_uses_recorded_pin(self, tmp_path: Path) -> None:
        # Requirement: a continuation checkpoint restores the original OCI snapshot and generation.
        from conductor.bundle.collector import collect_bundle
        from conductor.bundle.importer import prepare_bundle_push
        from conductor.bundle.oci import parse_oci_reference
        from conductor.bundle.oci_receipts import record_receipt
        from conductor.bundle.oci_source import (
            OciWorkflowFiles,
            resolve_oci_source,
            restore_oci_source,
        )
        from conductor.config.loader import ConfigLoader

        tag = "oci://registry.example/repo:live"
        ref = parse_oci_reference(tag)
        path = tmp_path / "poll.yaml"

        def publish(yaml: str, digest: str) -> OciWorkflowFiles:
            path.write_text(textwrap.dedent(yaml), encoding="utf-8")
            collected = collect_bundle(
                path, environment=None, allow_network=False, on_warning=lambda _: None, oci=True
            )
            with prepare_bundle_push(collected, reference=ref) as (config, _, _):
                record_receipt(ref, f"sha256:{digest * 64}", config)
            return OciWorkflowFiles(resolve_oci_source(tag, offline=True))

        authored = POLL.replace('cursor: "00{{', 'cursor: "cursor-{{')
        files = publish(authored, "a")

        def create(files: OciWorkflowFiles) -> WorkflowEngine:
            return WorkflowEngine(
                ConfigLoader(oci_files=files).load(files.entrypoint),
                workflow_path=files.entrypoint,
                oci_files=files,
                run_context=RunContext(run_id="contoci1"),
            )

        with (
            patch.object(
                CheckpointManager, "retain_latest_continuation", side_effect=KeyboardInterrupt
            ),
            pytest.raises(KeyboardInterrupt),
        ):
            await create(files).run({})
        saved = CheckpointManager.list_checkpoints(oci_ref=tag)
        [checkpoint] = [cp for cp in saved if cp.trigger == "continuation"]
        assert checkpoint.generation == 2
        assert checkpoint.workflow_source is not None
        assert checkpoint.accounting is not None
        moved = publish(authored.replace("name: poll", "name: moved", 1), "b")
        assert moved.source.identity != checkpoint.workflow_source

        resumed = create(OciWorkflowFiles(restore_oci_source(checkpoint.workflow_source)))
        resumed.set_context(WorkflowContext.from_dict(checkpoint.context))
        resumed.set_limits(
            LimitEnforcer.from_dict(
                checkpoint.limits, timeout_seconds=None, budget_usd=None, budget_mode="audit"
            )
        )
        resumed.restore_accounting(checkpoint.accounting)
        assert await resumed.resume(checkpoint.current_agent, checkpoint=checkpoint) == {
            "seen": "cursor-2",
            "gen": 3,
        }
        assert resumed.limits.total_iterations == 3
        assert CheckpointManager.list_checkpoints(oci_ref=tag) == [
            cp for cp in saved if cp.trigger == "failure"
        ]

    @pytest.mark.asyncio
    async def test_boundary_checkpoint_saved_retained_once_and_cleaned(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "poll.yaml"
        path.write_text(textwrap.dedent(POLL))
        from conductor.config import load_config

        seen: list[list[Path]] = []
        emitter = WorkflowEventEmitter()

        def observe(event: WorkflowEvent) -> None:
            if event.type == "run_continued":
                files = [cp.file_path for cp in CheckpointManager.list_checkpoints(path)]
                seen.append(files)
                assert event.data["checkpoint_path"] is not None

        emitter.subscribe(observe)
        engine = WorkflowEngine(
            load_config(path),
            workflow_path=path,
            event_emitter=emitter,
            run_context=RunContext(run_id="cont0001"),
        )
        await engine.run({})
        # One continuation checkpoint at each boundary (older ones rotated away
        # after the marker), and none after success.
        assert [len(files) for files in seen] == [1, 2]
        assert CheckpointManager.list_checkpoints(path) == []

    @pytest.mark.asyncio
    async def test_continuation_checkpoint_contents(self, tmp_path: Path) -> None:
        path = tmp_path / "poll.yaml"
        path.write_text(textwrap.dedent(POLL))
        from conductor.config import load_config

        engine = WorkflowEngine(
            load_config(path), workflow_path=path, run_context=RunContext(run_id="cont0002")
        )
        captured: dict[str, Any] = {}
        original = CheckpointManager.retain_latest_continuation

        def capture(workflow_path: Path, run_id: str, keep: Path) -> None:
            captured.setdefault("cp", CheckpointManager.load_checkpoint(keep))
            original(workflow_path, run_id, keep)

        with patch.object(CheckpointManager, "retain_latest_continuation", side_effect=capture):
            await engine.run({"cursor": "start"})
        cp = captured["cp"]
        assert cp.trigger == "continuation"
        assert cp.generation == 2
        assert cp.current_agent == "poll"
        assert cp.context["agent_outputs"] == {}
        assert cp.context["workflow_inputs"]["cursor"] == "001"
        assert cp.original_inputs == {"cursor": "start", "stop_at": 3}
        assert cp.copilot_session_ids == {}
        assert cp.limits["current_iteration"] == 0
        assert cp.limits["lifetime_iterations"] == 1
        assert cp.accounting is not None
        assert cp.accounting["usage"]["agents"] == []

    @pytest.mark.asyncio
    async def test_failed_required_save_stops_before_entry_point(self, tmp_path: Path) -> None:
        path = tmp_path / "poll.yaml"
        path.write_text(textwrap.dedent(POLL))
        from conductor.config import load_config
        from conductor.exceptions import CheckpointError

        emitter = WorkflowEventEmitter()
        events = _collect(emitter)
        engine = WorkflowEngine(load_config(path), workflow_path=path, event_emitter=emitter)
        real_save = CheckpointManager.save_checkpoint

        def failing(*args: Any, **kwargs: Any) -> Path | None:
            if kwargs.get("trigger") == "continuation":
                return None
            return real_save(*args, **kwargs)

        with (
            patch.object(CheckpointManager, "save_checkpoint", side_effect=failing),
            pytest.raises(CheckpointError, match="continuation checkpoint"),
        ):
            await engine.run({})
        assert engine.context.generation == 1
        assert [e for e in events if e.type == "run_continued"] == []
        assert sum(1 for e in events if e.type == "agent_started") == 1

    async def test_redacted_base_preserves_previous_continuation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Requirement: a redacted base prevents publishing or installing the next generation.
        from conductor.config import load_config
        from conductor.exceptions import CheckpointError

        base = tmp_path / "synthetic-base-secret"
        base.mkdir()
        monkeypatch.chdir(base)
        path = tmp_path / "poll.yaml"
        path.write_text(textwrap.dedent(POLL))
        emitter = WorkflowEventEmitter()
        events = _collect(emitter)
        engine = WorkflowEngine(load_config(path), workflow_path=path, event_emitter=emitter)
        previous: dict[Path, bytes] = {}

        def register_after_first_save(event: WorkflowEvent) -> None:
            if event.type == "run_continued":
                checkpoint = Path(event.data["checkpoint_path"])
                previous[checkpoint] = checkpoint.read_bytes()
                engine._execution_session.redactor.register([base.name])

        emitter.subscribe(register_after_first_save)
        with pytest.raises(CheckpointError, match="continuation checkpoint for generation 3"):
            await engine.run({})

        assert engine.context.generation == 2
        [retained] = CheckpointManager.list_checkpoints(path)
        assert retained.generation == 2
        assert retained.file_path.read_bytes() == previous[retained.file_path]
        generations = [
            event.data["generation"] for event in events if event.type == "run_continued"
        ]
        assert generations == [2]

    @pytest.mark.asyncio
    async def test_resume_from_continuation_checkpoint(self, tmp_path: Path) -> None:
        path = tmp_path / "poll.yaml"
        path.write_text(textwrap.dedent(POLL))
        from conductor.config import load_config

        engine = WorkflowEngine(
            load_config(path), workflow_path=path, run_context=RunContext(run_id="cont0003")
        )
        captured: list[Path] = []

        def stop_after_first(workflow_path: Path, run_id: str, keep: Path) -> None:
            captured.append(keep)
            raise KeyboardInterrupt

        with (
            patch.object(
                CheckpointManager, "retain_latest_continuation", side_effect=stop_after_first
            ),
            pytest.raises(KeyboardInterrupt),
        ):
            await engine.run({})
        cp = CheckpointManager.load_checkpoint(captured[0])
        config = load_config(path)
        resumed = WorkflowEngine(
            config, workflow_path=path, run_context=RunContext(run_id="cont0003")
        )
        resumed.set_context(WorkflowContext.from_dict(cp.context))
        resumed.set_limits(
            LimitEnforcer.from_dict(
                cp.limits, timeout_seconds=None, budget_usd=None, budget_mode="audit"
            )
        )
        resumed.restore_accounting(cp.accounting)
        result = await resumed.resume(cp.current_agent, checkpoint=cp)
        assert result["gen"] == 3
        assert resumed.context.original_inputs == {"cursor": "000", "stop_at": 3}
        assert resumed.limits.total_iterations == 3


class TestInterruptOrdering:
    @pytest.mark.asyncio
    async def test_post_route_interrupt_sees_committed_generation(self) -> None:
        config = _config(
            f"""
            workflow:
              name: intr
              entry_point: s
              limits: {{max_generations: 2}}
            agents:
              - name: s
                type: script
                command: {json.dumps(sys.executable)}
                args: ["-c", "print(1)"]
                routes:
                  - to: $continue
                    when: "{{{{ workflow.generation < 2 }}}}"
                  - to: $end
            """
        )
        engine = WorkflowEngine(config)
        observed: list[tuple[str, int]] = []

        async def check(name: str) -> None:
            observed.append((name, engine.context.generation))
            return None

        with patch.object(engine, "_check_interrupt", side_effect=check):
            await engine.run({})
        assert observed[0] == ("s", 2)
