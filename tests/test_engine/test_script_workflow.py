"""Integration tests for script steps in WorkflowEngine.

Tests cover:
- Linear workflow with script step
- Script output accessible in subsequent agent context
- Route branching on exit_code (simpleeval and Jinja2)
- Script step iteration limit counting
- Script step workflow-level timeout
- Mixed agent + script workflows
- Dry-run plan includes script steps
- Jinja2-templated command with workflow input
- Non-zero exit with no routes defaults to $end
- Script step in parallel group is rejected at engine level
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from conductor.config.schema import (
    AgentDef,
    ContextConfig,
    LimitsConfig,
    OutputField,
    ParallelGroup,
    RouteDef,
    RuntimeConfig,
    ScriptStepDef,
    WorkflowConfig,
    WorkflowDef,
)
from conductor.engine.workflow import WorkflowEngine
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.exceptions import ConfigurationError, ExecutionError, TemplateError, ValidationError
from conductor.providers.copilot import CopilotProvider


class TestScriptWorkflowLinear:
    """Tests for linear workflows with script steps."""

    @pytest.mark.parametrize(
        ("target", "error"),
        [("", "rendered to an empty string"), ("missing", "does not exist or is not a directory")],
    )
    async def test_invalid_runtime_cwd_never_spawns(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, error: str
    ) -> None:
        # Requirement: invalid selected cwd must fail before starting a Local script.
        monkeypatch.chdir(tmp_path)
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="invalid-cwd",
                entry_point="run",
                runtime=RuntimeConfig(working_dir="{{ workflow.input.target }}"),
            ),
            agents=[ScriptStepDef(name="run", command=sys.executable)],
        )
        with (
            patch("asyncio.create_subprocess_exec") as spawn,
            pytest.raises(ExecutionError, match=error) as refusal,
        ):
            await WorkflowEngine(config).run({"target": target})
        spawn.assert_not_called()
        print(f"refusal={refusal.value}; spawn_calls={spawn.call_count}")

    async def test_continue_preserves_run_base(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Requirement: $continue preserves the root base even if ambient cwd changes.
        launch = tmp_path / "launch"
        moved = tmp_path / "moved"
        launch.mkdir()
        moved.mkdir()
        (launch / "marker").write_text("run-base", encoding="utf-8")
        (moved / "marker").write_text("ambient", encoding="utf-8")
        monkeypatch.chdir(launch)
        config = WorkflowConfig(
            workflow=WorkflowDef(name="stable-cwd", entry_point="read"),
            agents=[
                ScriptStepDef(
                    name="read",
                    command=sys.executable,
                    args=["-c", "from pathlib import Path; print(Path('marker').read_text())"],
                    routes=[
                        RouteDef(to="$continue", when="{{ workflow.generation == 1 }}"),
                        RouteDef(to="$end"),
                    ],
                ),
            ],
            output={"marker": "{{ read.output.stdout | trim }}"},
        )
        emitter = WorkflowEventEmitter()

        def move_on_continue(event: WorkflowEvent) -> None:
            if event.type == "run_continued":
                monkeypatch.chdir(moved)

        emitter.subscribe(move_on_continue)
        result = await WorkflowEngine(config, event_emitter=emitter).run({})
        assert Path.cwd() == moved.resolve()
        assert result == {"marker": "run-base"}
        print(f"generation 2: {result=}, ambient={(moved / 'marker').read_text(encoding='utf-8')}")

    @pytest.mark.skipif(os.name != "posix", reason="requires POSIX directory search permissions")
    async def test_unsearchable_runtime_cwd_never_spawns(self, tmp_path: Path) -> None:
        # Requirement: a directory without search access must fail before spawning.
        target = tmp_path / "no-search"
        target.mkdir()
        target.chmod(0o600)
        try:
            assert target.is_dir()
            if os.access(target, os.X_OK):
                pytest.skip("test user can traverse directories without search mode bits")
            config = WorkflowConfig(
                workflow=WorkflowDef(
                    name="permission",
                    entry_point="run",
                    runtime=RuntimeConfig(working_dir=str(target)),
                ),
                agents=[ScriptStepDef(name="run", command=sys.executable)],
            )
            with (
                patch(
                    "asyncio.create_subprocess_exec", wraps=asyncio.create_subprocess_exec
                ) as spawn,
                pytest.raises(ExecutionError, match="is not searchable") as refusal,
            ):
                await WorkflowEngine(config).run({})
            spawn.assert_not_called()
            print(f"refusal={refusal.value}; actual spawn_calls={spawn.call_count}")
        finally:
            target.chmod(0o700)

    @pytest.mark.asyncio
    async def test_script_step_runs_to_end(self) -> None:
        """Test linear workflow with script step that succeeds and routes to $end."""
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="script-linear",
                entry_point="run_echo",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                ScriptStepDef(
                    name="run_echo",
                    command=sys.executable,
                    args=["-c", "print('hello world')"],
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={
                "result": "{{ run_echo.output.stdout }}",
            },
        )

        mock_provider = MagicMock()
        engine = WorkflowEngine(config, mock_provider)
        result = await engine.run({})

        assert "hello world" in result["result"]

    @pytest.mark.asyncio
    async def test_script_output_in_context(self) -> None:
        """Test script step output accessible in subsequent agent's context."""
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="script-context",
                entry_point="checker",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                ScriptStepDef(
                    name="checker",
                    command=sys.executable,
                    args=["-c", "print('test output')"],
                    routes=[RouteDef(to="processor")],
                ),
                AgentDef(
                    name="processor",
                    prompt="Process: {{ checker.output.stdout }}",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={
                "processed": "{{ processor.output.result }}",
            },
        )

        received_prompts = []

        def mock_handler(agent, prompt, context):
            received_prompts.append(prompt)
            return {"result": "done"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider)
        await engine.run({})

        # The processor should have received the script's stdout in its prompt
        assert len(received_prompts) == 1
        assert "test output" in received_prompts[0]


class TestScriptRouting:
    """Tests for route branching on exit_code."""

    @pytest.mark.asyncio
    async def test_route_on_exit_code_simpleeval_success(self) -> None:
        """Test routing on exit_code == 0 using simpleeval."""
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="script-route-simpleeval",
                entry_point="checker",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                ScriptStepDef(
                    name="checker",
                    command=sys.executable,
                    args=["-c", "import sys; sys.exit(0)"],
                    routes=[
                        RouteDef(to="success_handler", when="exit_code == 0"),
                        RouteDef(to="failure_handler"),
                    ],
                ),
                AgentDef(
                    name="success_handler",
                    prompt="Success",
                    routes=[RouteDef(to="$end")],
                ),
                AgentDef(
                    name="failure_handler",
                    prompt="Failure",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"path": "{{ success_handler.output.result }}"},
        )

        def mock_handler(agent, prompt, context):
            return {"result": f"ran {agent.name}"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider)
        result = await engine.run({})

        assert result["path"] == "ran success_handler"


class TestScriptRouteDiagnostics:
    @staticmethod
    def _config(args: list[str], routes: list[RouteDef]) -> WorkflowConfig:
        return WorkflowConfig(
            workflow=WorkflowDef(name="route-diagnostics", entry_point="detector"),
            agents=[
                ScriptStepDef(name="detector", command=sys.executable, args=args, routes=routes),
                ScriptStepDef(
                    name="handler",
                    command=sys.executable,
                    args=["-c", "print('handled')"],
                    routes=[RouteDef(to="$end")],
                ),
            ],
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("resume", [False, True])
    async def test_missing_file_surfaces_raw_result_and_failure_event(
        self, tmp_path, resume: bool
    ) -> None:
        missing = tmp_path / "missing.py"
        events: list[WorkflowEvent] = []
        emitter = WorkflowEventEmitter()
        emitter.subscribe(events.append)
        config = self._config(
            [str(missing)],
            [
                RouteDef(to="handler", when="{{ output.ok }}"),
                RouteDef(to="$end"),
            ],
        )
        engine = WorkflowEngine(config, MagicMock(), event_emitter=emitter)
        with pytest.raises(TemplateError) as exc_info:
            if resume:
                await engine.resume("detector")
            else:
                await engine.run({})
        error = exc_info.value
        assert "from 'detector' to 'handler'" in str(error)
        assert "{{ output.ok }}" in str(error)
        assert "script exit 2" in str(error)
        assert "stdout: empty or whitespace-only" in str(error)
        assert "stderr:" in str(error)
        assert missing.name in str(error)
        assert "dict object" not in error.suggestion
        assert error.undefined_variable is None
        completed = next(e for e in events if e.type == "script_completed")
        assert completed.data["exit_code"] == 2
        assert completed.data["stdout"] == ""
        assert missing.name in completed.data["stderr"]
        failed = next(e for e in events if e.type == "workflow_failed")
        assert "script exit 2" in failed.data["message"]
        assert "{{ output.ok }}" in failed.data["message"]
        assert "handler" not in engine.context.agent_outputs
        assert not any(e.type == "route_taken" for e in events)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("program", "classification"),
        [
            ("print('not json')", "invalid JSON"),
            ("print('[1, 2]')", "JSON list (not an object)"),
            ("print('42')", "JSON int (not an object)"),
            ("print('null')", "JSON NoneType (not an object)"),
            ("print('{}')", "JSON object"),
            ("print('   ')", "empty or whitespace-only"),
        ],
    )
    async def test_stdout_classification(self, program: str, classification: str) -> None:
        config = self._config(["-c", program], [RouteDef(to="handler", when="{{ output.ok }}")])
        engine = WorkflowEngine(config, MagicMock())
        with pytest.raises(TemplateError) as exc_info:
            await engine.run({})
        assert f"stdout: {classification}" in str(exc_info.value)
        assert "script exit 0" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_stderr_tail_is_bounded(self) -> None:
        program = "import sys; sys.stderr.write('a' * 3000 + 'TAIL'); sys.exit(3)"
        config = self._config(["-c", program], [RouteDef(to="handler", when="{{ output.ok }}")])
        engine = WorkflowEngine(config, MagicMock())
        with pytest.raises(TemplateError) as exc_info:
            await engine.run({})
        diagnostic = str(exc_info.value).split("; stderr: ", 1)[1].split("\n\n", 1)[0]
        assert len(diagnostic) == 2000
        assert diagnostic.startswith("...[truncated] ")
        assert diagnostic.endswith("TAIL")

    @pytest.mark.asyncio
    async def test_shadowed_fields_do_not_change_diagnostics(self) -> None:
        program = (
            "import sys, json; sys.stderr.write('real stderr'); "
            "print(json.dumps({'stdout': 'fake', 'stderr': 'fake', 'exit_code': 0})); "
            "sys.exit(4)"
        )
        config = self._config(["-c", program], [RouteDef(to="handler", when="{{ output.ok }}")])
        engine = WorkflowEngine(config, MagicMock())
        with pytest.raises(TemplateError) as exc_info:
            await engine.run({})
        output = engine.context.agent_outputs["detector"]
        assert output["stdout"] == "fake"
        assert output["stderr"] == "fake"
        assert output["exit_code"] == 0
        assert "script exit 4; stdout: JSON object; stderr: real stderr" in str(exc_info.value)
        assert "fake" not in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_nonzero_and_guarded_fields_reach_authored_handler(self) -> None:
        routes = [
            RouteDef(to="handler", when="{{ output.exit_code != 0 }}"),
            RouteDef(to="handler", when="{{ output.ok is defined and output.ok == false }}"),
            RouteDef(to="handler", when="{{ output.ok | default(false) }}"),
            RouteDef(to="$end"),
        ]
        for program in [
            "import sys; sys.exit(2)",
            "print('{\"ok\": false}')",
        ]:
            engine = WorkflowEngine(self._config(["-c", program], routes), MagicMock())
            await engine.run({})
            assert "handler" in engine.context.agent_outputs


class TestScriptFailureLeadsRouteDiagnostics:
    """A nonzero script exit is named before the route error it caused."""

    _FAILING = (
        "import json, sys; "
        "sys.stderr.write('Traceback (most recent call last):\\n'); "
        "sys.stderr.write('  File \"run.py\", line 3\\n'); "
        "sys.stderr.write(\"ModuleNotFoundError: No module named 'shared'\\n\\n\"); "
        "print(json.dumps({'other': 1})); sys.exit(1)"
    )

    _config = staticmethod(TestScriptRouteDiagnostics._config)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("resume", [False, True])
    async def test_nonzero_exit_leads_template_route_error(self, resume: bool) -> None:
        events: list[WorkflowEvent] = []
        emitter = WorkflowEventEmitter()
        emitter.subscribe(events.append)
        routes = [RouteDef(to="handler", when="{{ output.passed }}"), RouteDef(to="$end")]
        engine = WorkflowEngine(
            self._config(["-c", self._FAILING], routes), MagicMock(), event_emitter=emitter
        )
        with pytest.raises(TemplateError) as exc_info:
            if resume:
                await engine.resume("detector")
            else:
                await engine.run({})
        error = exc_info.value
        message = str(error)
        assert message.startswith(
            "Script 'detector' exited with code 1 "
            "(last stderr line: ModuleNotFoundError: No module named 'shared'); "
            "Route from 'detector' to 'handler' condition '{{ output.passed }}' failed"
        )
        assert "script exit 1; stdout: JSON object; stderr: Traceback" in message
        assert isinstance(error.__cause__, TemplateError)
        assert error.template_string is not None

        control = WorkflowEngine(
            self._config(["-c", "import json; print(json.dumps({'other': 1}))"], routes),
            MagicMock(),
        )
        with pytest.raises(TemplateError) as control_info:
            await control.run({})
        assert "exited with code" not in str(control_info.value)
        assert error.suggestion == control_info.value.suggestion
        assert error.undefined_variable == control_info.value.undefined_variable

        completed = next(e for e in events if e.type == "script_completed")
        assert completed.data["exit_code"] == 1
        failed = next(e for e in events if e.type == "workflow_failed")
        assert failed.data["message"].startswith("Script 'detector' exited with code 1")
        assert not any(e.type == "route_taken" for e in events)
        assert not any(e.type == "script_failed" for e in events)

    @pytest.mark.asyncio
    async def test_long_last_stderr_line_is_bounded(self) -> None:
        program = "import sys; sys.stderr.write('x' * 5000 + 'END\\n'); sys.exit(2)"
        routes = [RouteDef(to="handler", when="{{ output.passed }}")]
        engine = WorkflowEngine(self._config(["-c", program], routes), MagicMock())
        with pytest.raises(TemplateError) as exc_info:
            await engine.run({})
        lead = str(exc_info.value).split("; Route from", 1)[0]
        assert lead.startswith("Script 'detector' exited with code 2 (last stderr line: ...")
        assert lead.endswith("END)")
        assert len(lead) < 400

    @pytest.mark.asyncio
    async def test_raw_exit_code_is_used_despite_json_shadowing(self) -> None:
        routes = [RouteDef(to="handler", when="{{ output.passed }}")]
        shadow_zero = (
            "import json, sys; print(json.dumps({'exit_code': 0, 'stderr': 'fake'})); sys.exit(4)"
        )
        engine = WorkflowEngine(self._config(["-c", shadow_zero], routes), MagicMock())
        with pytest.raises(TemplateError) as exc_info:
            await engine.run({})
        assert str(exc_info.value).startswith("Script 'detector' exited with code 4;")

        shadow_nonzero = "import json; print(json.dumps({'exit_code': 3}))"
        engine = WorkflowEngine(self._config(["-c", shadow_nonzero], routes), MagicMock())
        with pytest.raises(TemplateError) as exc_info:
            await engine.run({})
        assert "exited with code" not in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_simpleeval_routing_error_leads_with_script_failure(self) -> None:
        routes = [RouteDef(to="handler", when="passed == True"), RouteDef(to="$end")]
        engine = WorkflowEngine(self._config(["-c", self._FAILING], routes), MagicMock())
        with pytest.raises(ValueError) as exc_info:
            await engine.run({})
        message = str(exc_info.value)
        assert message.startswith(
            "Script 'detector' exited with code 1 "
            "(last stderr line: ModuleNotFoundError: No module named 'shared'); "
            "Route from 'detector' to 'handler' condition 'passed == True' failed"
        )
        assert exc_info.value.__cause__ is not None

    @pytest.mark.asyncio
    async def test_authored_failure_route_still_handles_nonzero_exit(self) -> None:
        routes = [
            RouteDef(to="handler", when="{{ output.exit_code != 0 }}"),
            RouteDef(to="$end"),
        ]
        engine = WorkflowEngine(self._config(["-c", self._FAILING], routes), MagicMock())
        await engine.run({})
        assert "handler" in engine.context.agent_outputs


class TestScriptRoutingFailureAndJinja:
    @pytest.mark.asyncio
    async def test_route_on_exit_code_simpleeval_failure(self) -> None:
        """Test routing on non-zero exit_code using simpleeval."""
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="script-route-fail",
                entry_point="checker",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                ScriptStepDef(
                    name="checker",
                    command=sys.executable,
                    args=["-c", "import sys; sys.exit(1)"],
                    routes=[
                        RouteDef(to="success_handler", when="exit_code == 0"),
                        RouteDef(to="failure_handler"),
                    ],
                ),
                AgentDef(
                    name="success_handler",
                    prompt="Success",
                    routes=[RouteDef(to="$end")],
                ),
                AgentDef(
                    name="failure_handler",
                    prompt="Failure",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"path": "{{ failure_handler.output.result }}"},
        )

        def mock_handler(agent, prompt, context):
            return {"result": f"ran {agent.name}"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider)
        result = await engine.run({})

        assert result["path"] == "ran failure_handler"

    @pytest.mark.asyncio
    async def test_route_on_exit_code_jinja2(self) -> None:
        """Test routing on exit_code using Jinja2 syntax."""
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="script-route-jinja2",
                entry_point="checker",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                ScriptStepDef(
                    name="checker",
                    command=sys.executable,
                    args=["-c", "import sys; sys.exit(0)"],
                    routes=[
                        RouteDef(to="success_handler", when="{{ output.exit_code == 0 }}"),
                        RouteDef(to="failure_handler"),
                    ],
                ),
                AgentDef(
                    name="success_handler",
                    prompt="Success",
                    routes=[RouteDef(to="$end")],
                ),
                AgentDef(
                    name="failure_handler",
                    prompt="Failure",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"path": "{{ success_handler.output.result }}"},
        )

        def mock_handler(agent, prompt, context):
            return {"result": f"ran {agent.name}"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider)
        result = await engine.run({})

        assert result["path"] == "ran success_handler"


class TestScriptLimits:
    """Tests for script step limit enforcement."""

    @pytest.mark.asyncio
    async def test_script_counts_toward_iteration_limit(self) -> None:
        """Test that script step counts as one iteration."""
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="script-iteration",
                entry_point="step1",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                ScriptStepDef(
                    name="step1",
                    command=sys.executable,
                    args=["-c", "print('step1')"],
                    routes=[RouteDef(to="step2")],
                ),
                ScriptStepDef(
                    name="step2",
                    command=sys.executable,
                    args=["-c", "print('step2')"],
                    routes=[RouteDef(to="$end")],
                ),
            ],
        )

        mock_provider = MagicMock()
        engine = WorkflowEngine(config, mock_provider)
        await engine.run({})

        # Both scripts should have been recorded
        assert engine.limits.current_iteration == 2

    @pytest.mark.asyncio
    async def test_script_non_zero_exit_no_routes_ends(self) -> None:
        """Test that non-zero exit with no routes defaults to $end (no error)."""
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="script-noroutes",
                entry_point="failing",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                ScriptStepDef(
                    name="failing",
                    command=sys.executable,
                    args=["-c", "import sys; sys.exit(1)"],
                ),
            ],
            output={
                "code": "{{ failing.output.exit_code }}",
            },
        )

        mock_provider = MagicMock()
        engine = WorkflowEngine(config, mock_provider)
        result = await engine.run({})

        # Should complete without error, exit_code available in output
        assert result["code"] == 1


class TestScriptMixed:
    """Tests for mixed agent + script workflows."""

    @pytest.mark.asyncio
    async def test_mixed_agent_and_script(self) -> None:
        """Test workflow with both agent and script steps."""
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="mixed-workflow",
                entry_point="setup_script",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                ScriptStepDef(
                    name="setup_script",
                    command=sys.executable,
                    args=["-c", "print('setup complete')"],
                    routes=[RouteDef(to="analyzer")],
                ),
                AgentDef(
                    name="analyzer",
                    prompt="Analyze: {{ setup_script.output.stdout }}",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={
                "analysis": "{{ analyzer.output.result }}",
            },
        )

        def mock_handler(agent, prompt, context):
            return {"result": "analysis done"}

        provider = CopilotProvider(mock_handler=mock_handler)
        engine = WorkflowEngine(config, provider)
        result = await engine.run({})

        assert result["analysis"] == "analysis done"


class TestScriptTemplating:
    """Tests for Jinja2-templated commands with workflow input."""

    @pytest.mark.asyncio
    async def test_script_command_with_workflow_input(self) -> None:
        """Test script step with Jinja2-templated command using workflow input."""
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="script-template",
                entry_point="runner",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                ScriptStepDef(
                    name="runner",
                    command=sys.executable,
                    args=["-c", "import sys; print(sys.argv[1])", "{{ workflow.input.message }}"],
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={
                "result": "{{ runner.output.stdout }}",
            },
        )

        mock_provider = MagicMock()
        engine = WorkflowEngine(config, mock_provider)
        result = await engine.run({"message": "dynamic value"})

        assert "dynamic value" in result["result"]


class TestScriptDryRun:
    """Tests for dry-run plan generation with script steps."""

    def test_dry_run_includes_script_type(self) -> None:
        """Test that dry-run plan includes script steps with correct agent_type."""
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="script-dryrun",
                entry_point="setup",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                ScriptStepDef(
                    name="setup",
                    command="echo",
                    args=["init"],
                    routes=[RouteDef(to="$end")],
                ),
            ],
        )

        mock_provider = MagicMock()
        engine = WorkflowEngine(config, mock_provider)
        plan = engine.build_execution_plan()

        assert len(plan.steps) == 1
        assert plan.steps[0].agent_name == "setup"
        assert plan.steps[0].agent_type == "script"


class TestScriptInParallelRejected:
    """Tests that script steps are rejected in parallel groups at the engine level."""

    def test_script_in_parallel_group_raises_configuration_error(self) -> None:
        """Test that a WorkflowConfig with a script step in a parallel group raises at validation.

        This is a negative integration test: script steps are forbidden in parallel groups.
        The restriction is enforced by validate_workflow_config, which is called before
        WorkflowEngine.run(). This test exercises the full config→validate path.
        """
        from conductor.config.validator import validate_workflow_config

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="bad-parallel",
                entry_point="pg",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                AgentDef(name="agent_a", prompt="do something", routes=[RouteDef(to="$end")]),
                ScriptStepDef(name="script_b", command="echo"),
            ],
            parallel=[
                ParallelGroup(
                    name="pg",
                    agents=["agent_a", "script_b"],
                    routes=[RouteDef(to="$end")],
                ),
            ],
        )

        with pytest.raises(ConfigurationError, match="script step"):
            validate_workflow_config(config)


class TestScriptJsonStdout:
    """Tests for auto-parsing script stdout as JSON into output fields.

    See PR #122. When a script's stdout is a valid JSON object, parsed fields
    are merged into output_content alongside stdout/stderr/exit_code so they
    are accessible as `output.field_name` in templates and route conditions
    (matching LLM structured-output behavior).
    """

    @staticmethod
    def _single_script_config(args: list[str]) -> WorkflowConfig:
        """Build a minimal single-script workflow config."""
        return WorkflowConfig(
            workflow=WorkflowDef(
                name="json-script",
                entry_point="detector",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                ScriptStepDef(
                    name="detector",
                    command=sys.executable,
                    args=args,
                    routes=[RouteDef(to="$end")],
                ),
            ],
        )

    @pytest.mark.asyncio
    async def test_json_object_parsed_with_field_routing(self) -> None:
        """Happy path: JSON object stdout is parsed and fields drive routing."""
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="json-script",
                entry_point="detector",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                ScriptStepDef(
                    name="detector",
                    command=sys.executable,
                    args=[
                        "-c",
                        "import json;"
                        ' print(json.dumps({"plan_exists": True, "route": "planning"}))',
                    ],
                    routes=[
                        RouteDef(to="planner", when="route == 'planning'"),
                        RouteDef(to="$end"),
                    ],
                ),
                ScriptStepDef(
                    name="planner",
                    command=sys.executable,
                    args=["-c", "print('done')"],
                    routes=[RouteDef(to="$end")],
                ),
            ],
        )

        engine = WorkflowEngine(config, MagicMock())
        await engine.run({})

        det = engine.context.agent_outputs["detector"]
        assert det["plan_exists"] is True
        assert det["route"] == "planning"
        # Backward compat: built-in fields still present
        assert "stdout" in det
        assert det["exit_code"] == 0
        # Routing reached planner via parsed field
        assert "planner" in engine.context.agent_outputs

    @pytest.mark.asyncio
    async def test_non_json_stdout_preserved_no_extra_fields(self) -> None:
        """Non-JSON stdout: output.stdout preserved, no extra fields, no exception."""
        config = self._single_script_config(args=["-c", "print('hello world')"])
        engine = WorkflowEngine(config, MagicMock())
        await engine.run({})

        out = engine.context.agent_outputs["detector"]
        assert "hello world" in out["stdout"]
        assert set(out.keys()) == {"stdout", "stderr", "exit_code"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "stdout_payload",
        ["[1, 2, 3]", "42", '"a string"', "true"],
        ids=["array", "int", "string", "bool"],
    )
    async def test_json_non_object_ignored(self, stdout_payload: str) -> None:
        """JSON arrays/scalars are not merged (only dict objects are)."""
        config = self._single_script_config(args=["-c", f"print({stdout_payload!r})"])
        engine = WorkflowEngine(config, MagicMock())
        await engine.run({})

        out = engine.context.agent_outputs["detector"]
        assert set(out.keys()) == {"stdout", "stderr", "exit_code"}

    @pytest.mark.asyncio
    async def test_json_field_shadows_builtin(self) -> None:
        """Parsed JSON value wins over built-in field of the same name (PR #122 contract)."""
        config = self._single_script_config(
            args=["-c", 'import json; print(json.dumps({"exit_code": "ok"}))'],
        )
        engine = WorkflowEngine(config, MagicMock())
        await engine.run({})

        out = engine.context.agent_outputs["detector"]
        assert out["exit_code"] == "ok"

    @pytest.mark.asyncio
    async def test_empty_stdout_no_crash(self) -> None:
        """Empty stdout: doesn't crash, no extra fields merged."""
        config = self._single_script_config(args=["-c", "pass"])
        engine = WorkflowEngine(config, MagicMock())
        await engine.run({})

        out = engine.context.agent_outputs["detector"]
        assert set(out.keys()) == {"stdout", "stderr", "exit_code"}
        assert out["stdout"] == ""


class TestScriptOutputSchema:
    """Tests for declared `output:` schemas on script agents (issue #118).

    When a script declares an output schema, the engine validates JSON stdout
    against it before emitting `script_completed`. Validation failures raise
    ValidationError and emit `script_failed` instead.
    """

    @staticmethod
    def _config_with_schema(
        args: list[str],
        output: dict[str, OutputField],
    ) -> WorkflowConfig:
        """Build a single-script workflow config with the given args + schema."""
        return WorkflowConfig(
            workflow=WorkflowDef(
                name="schema-script",
                entry_point="detector",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                ScriptStepDef(
                    name="detector",
                    command=sys.executable,
                    args=args,
                    output=output,
                    routes=[RouteDef(to="$end")],
                ),
            ],
        )

    @staticmethod
    def _make_collector() -> tuple[WorkflowEventEmitter, list[WorkflowEvent]]:
        events: list[WorkflowEvent] = []
        emitter = WorkflowEventEmitter()
        emitter.subscribe(events.append)
        return emitter, events

    @staticmethod
    async def _run_expect_validation_error(config: WorkflowConfig) -> ValidationError:
        """Run the workflow and assert it raises ValidationError; return the error."""
        engine = WorkflowEngine(config, MagicMock())
        with pytest.raises(ValidationError) as exc_info:
            await engine.run({})
        return exc_info.value

    @pytest.mark.asyncio
    async def test_valid_json_matches_schema(self) -> None:
        """Happy path: stdout JSON matches declared schema -> fields available."""
        config = self._config_with_schema(
            args=[
                "-c",
                'import json; print(json.dumps({"route": "planning", "count": 3}))',
            ],
            output={
                "route": OutputField(type="string"),
                "count": OutputField(type="number"),
            },
        )
        engine = WorkflowEngine(config, MagicMock())
        await engine.run({})

        out = engine.context.agent_outputs["detector"]
        assert out["route"] == "planning"
        assert out["count"] == 3
        # Built-ins still present alongside declared fields.
        assert out["exit_code"] == 0
        assert "stdout" in out
        assert "stderr" in out

    @pytest.mark.asyncio
    async def test_script_output_schema_no_warning_for_baseline_keys(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A script whose stdout JSON exactly matches the declared schema must not
        emit an undeclared-fields warning for the injected stdout/stderr/exit_code
        baseline keys."""
        config = self._config_with_schema(
            args=[
                "-c",
                'import json; print(json.dumps({"route": "planning", "count": 3}))',
            ],
            output={
                "route": OutputField(type="string"),
                "count": OutputField(type="number"),
            },
        )
        engine = WorkflowEngine(config, MagicMock())

        with caplog.at_level("WARNING"):
            await engine.run({})

        assert "undeclared fields" not in caplog.text

    @pytest.mark.asyncio
    async def test_script_output_schema_superset_no_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A script that intentionally emits a superset JSON payload must not
        trigger an undeclared-fields warning."""
        config = self._config_with_schema(
            args=[
                "-c",
                'import json; print(json.dumps({"route": "planning", "extra": "ok"}))',
            ],
            output={"route": OutputField(type="string")},
        )
        engine = WorkflowEngine(config, MagicMock())

        with caplog.at_level("WARNING"):
            await engine.run({})

        assert "undeclared fields" not in caplog.text

    @pytest.mark.asyncio
    async def test_non_json_stdout_raises_validation_error(self) -> None:
        """Schema declared + non-JSON stdout → ValidationError surfaces parser detail."""
        config = self._config_with_schema(
            args=["-c", "print('not json')"],
            output={"route": OutputField(type="string")},
        )

        err = await self._run_expect_validation_error(config)

        msg = str(err)
        assert "detector" in msg
        assert "not valid JSON" in msg
        # The underlying json.JSONDecodeError text is surfaced so users can
        # see WHY the parse failed (e.g. "Expecting value: line 1 column 1").
        assert "line 1" in msg or "Expecting" in msg
        # The suggestion explicitly mentions writing logs to stderr.
        assert err.suggestion is not None
        assert "stderr" in err.suggestion.lower()

    @pytest.mark.asyncio
    async def test_malformed_json_surfaces_parser_detail(self) -> None:
        """Truncated/malformed JSON: parser error column/position appears in message."""
        # Truncated object missing the closing brace.
        config = self._config_with_schema(
            args=["-c", 'print(\'{"route": "plan\')'],
            output={"route": OutputField(type="string")},
        )

        err = await self._run_expect_validation_error(config)

        msg = str(err)
        # Underlying JSONDecodeError text describes the unterminated string.
        assert "Unterminated" in msg or "delimiter" in msg or "line 1" in msg

    @pytest.mark.asyncio
    async def test_empty_stdout_raises_validation_error(self) -> None:
        """Empty stdout + schema → ValidationError with stderr-for-logs suggestion."""
        config = self._config_with_schema(
            args=["-c", "pass"],
            output={"route": OutputField(type="string")},
        )

        err = await self._run_expect_validation_error(config)

        assert "detector" in str(err)
        assert err.suggestion is not None
        assert "stderr" in err.suggestion.lower()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "stdout_payload",
        ["[1, 2, 3]", "42", '"a string"', "true"],
        ids=["array", "int", "string", "bool"],
    )
    async def test_json_non_object_raises_validation_error(self, stdout_payload: str) -> None:
        """JSON arrays/scalars at top level + schema → ValidationError."""
        config = self._config_with_schema(
            args=["-c", f"print({stdout_payload!r})"],
            output={"route": OutputField(type="string")},
        )

        err = await self._run_expect_validation_error(config)

        assert "object" in str(err).lower()

    @pytest.mark.asyncio
    async def test_missing_required_field_raises(self) -> None:
        """JSON missing a declared field → ValidationError mentions script + field."""
        config = self._config_with_schema(
            args=["-c", 'import json; print(json.dumps({"route": "planning"}))'],
            output={
                "route": OutputField(type="string"),
                "count": OutputField(type="number"),
            },
        )

        err = await self._run_expect_validation_error(config)

        msg = str(err)
        # Wrapping in workflow.py adds the script name and stdout-JSON suggestion
        # on top of the generic validate_output() message.
        assert "detector" in msg
        assert "count" in msg
        assert err.suggestion is not None
        assert "stderr" in err.suggestion.lower()

    @pytest.mark.asyncio
    async def test_wrong_field_type_raises(self) -> None:
        """JSON field has wrong type → ValidationError mentions script + field."""
        config = self._config_with_schema(
            args=[
                "-c",
                'import json; print(json.dumps({"route": 42, "count": 3}))',
            ],
            output={
                "route": OutputField(type="string"),
                "count": OutputField(type="number"),
            },
        )

        err = await self._run_expect_validation_error(config)

        msg = str(err)
        assert "detector" in msg
        assert "route" in msg

    @pytest.mark.asyncio
    async def test_extra_fields_allowed(self) -> None:
        """Extra JSON fields beyond schema are kept (parity with LLM agent output handling)."""
        config = self._config_with_schema(
            args=[
                "-c",
                'import json; print(json.dumps({"route": "planning", "extra": "ok"}))',
            ],
            output={"route": OutputField(type="string")},
        )
        engine = WorkflowEngine(config, MagicMock())
        await engine.run({})

        out = engine.context.agent_outputs["detector"]
        assert out["route"] == "planning"
        assert out["extra"] == "ok"

    @pytest.mark.asyncio
    async def test_empty_schema_requires_json_object(self) -> None:
        """`output: {}` opts into strict mode: any JSON object passes, non-JSON fails."""
        # Empty schema + JSON object → passes.
        config_ok = self._config_with_schema(
            args=["-c", 'import json; print(json.dumps({"anything": 1}))'],
            output={},
        )
        engine = WorkflowEngine(config_ok, MagicMock())
        await engine.run({})
        assert engine.context.agent_outputs["detector"]["anything"] == 1

        # Empty schema + non-JSON → ValidationError.
        config_bad = self._config_with_schema(
            args=["-c", "print('hi')"],
            output={},
        )
        engine = WorkflowEngine(config_bad, MagicMock())
        with pytest.raises(ValidationError):
            await engine.run({})

    @pytest.mark.asyncio
    async def test_builtin_fields_preserved_when_not_shadowed(self) -> None:
        """Declared schema with non-builtin fields still exposes stdout/stderr/exit_code."""
        config = self._config_with_schema(
            args=[
                "-c",
                "import sys, json;"
                ' sys.stderr.write("warning"); '
                'print(json.dumps({"route": "planning"}))',
            ],
            output={"route": OutputField(type="string")},
        )
        engine = WorkflowEngine(config, MagicMock())
        await engine.run({})

        out = engine.context.agent_outputs["detector"]
        assert out["route"] == "planning"
        assert "warning" in out["stderr"]
        assert out["exit_code"] == 0
        assert isinstance(out["stdout"], str)

    @pytest.mark.asyncio
    async def test_schema_validates_shadowed_builtin(self) -> None:
        """Validation runs on the merged dict, so shadowed built-ins are validated."""
        # Script emits {"exit_code": "ok"} which shadows the built-in int.
        # Schema says exit_code should be a string → passes (validates merged value).
        config = self._config_with_schema(
            args=["-c", 'import json; print(json.dumps({"exit_code": "ok"}))'],
            output={"exit_code": OutputField(type="string")},
        )
        engine = WorkflowEngine(config, MagicMock())
        await engine.run({})
        assert engine.context.agent_outputs["detector"]["exit_code"] == "ok"

        # Conversely: if schema requires exit_code as number but script shadows
        # it with a string → ValidationError on the merged value.
        config_bad = self._config_with_schema(
            args=["-c", 'import json; print(json.dumps({"exit_code": "ok"}))'],
            output={"exit_code": OutputField(type="number")},
        )
        engine = WorkflowEngine(config_bad, MagicMock())
        with pytest.raises(ValidationError, match="exit_code"):
            await engine.run({})

    @pytest.mark.asyncio
    async def test_validation_failure_emits_script_failed_not_completed(self) -> None:
        """On validation failure: script_failed emitted, script_completed is NOT."""
        emitter, events = self._make_collector()
        config = self._config_with_schema(
            args=["-c", "print('not json')"],
            output={"route": OutputField(type="string")},
        )
        engine = WorkflowEngine(config, MagicMock(), event_emitter=emitter)

        with pytest.raises(ValidationError):
            await engine.run({})

        event_types = [e.type for e in events]
        assert "script_started" in event_types
        assert "script_failed" in event_types
        assert "script_completed" not in event_types

        # script_failed should carry stdout/stderr/exit_code so the dashboard
        # can show what the script actually wrote.
        failed = next(e for e in events if e.type == "script_failed")
        assert failed.data["agent_name"] == "detector"
        assert failed.data["error_type"] == "ValidationError"
        assert "stdout" in failed.data
        assert "stderr" in failed.data
        assert "exit_code" in failed.data

    @pytest.mark.asyncio
    async def test_validation_failure_does_not_store_context(self) -> None:
        """On validation failure: agent output is NOT stored in context."""
        config = self._config_with_schema(
            args=["-c", "print('not json')"],
            output={"route": OutputField(type="string")},
        )
        engine = WorkflowEngine(config, MagicMock())

        with pytest.raises(ValidationError):
            await engine.run({})

        # detector should not appear in stored outputs.
        assert "detector" not in engine.context.agent_outputs

    @pytest.mark.asyncio
    async def test_schema_field_drives_route(self) -> None:
        """End-to-end: declared field drives routing to a downstream agent."""
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="schema-route",
                entry_point="detector",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                ScriptStepDef(
                    name="detector",
                    command=sys.executable,
                    args=[
                        "-c",
                        'import json; print(json.dumps({"phase": "planning"}))',
                    ],
                    output={"phase": OutputField(type="string")},
                    routes=[
                        RouteDef(to="planner", when="phase == 'planning'"),
                        RouteDef(to="$end"),
                    ],
                ),
                ScriptStepDef(
                    name="planner",
                    command=sys.executable,
                    args=["-c", "print('planning done')"],
                    routes=[RouteDef(to="$end")],
                ),
            ],
        )
        engine = WorkflowEngine(config, MagicMock())
        await engine.run({})

        assert engine.context.agent_outputs["detector"]["phase"] == "planning"
        assert "planner" in engine.context.agent_outputs


class TestScriptStdinWorkflow:
    """End-to-end stdin payload transport through the engine (issue #18)."""

    @pytest.mark.asyncio
    async def test_structured_payload_piped_via_stdin(self) -> None:
        """A structured upstream payload is handed to a script as JSON over stdin.

        The script parses it, transforms it, and the auto-parsed result flows to
        the workflow output — exercising the full render → pipe → parse round trip.
        """
        reader = (
            "import sys, json; "
            "d = json.load(sys.stdin); "
            "print(json.dumps({'received_name': d['name'], 'doubled': d['count'] * 2}))"
        )
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="script-stdin",
                entry_point="consume",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                ScriptStepDef(
                    name="consume",
                    command=sys.executable,
                    args=["-c", reader],
                    stdin="{{ workflow.input.payload | tojson }}",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={
                "name": "{{ consume.output.received_name }}",
                "doubled": "{{ consume.output.doubled }}",
            },
        )
        engine = WorkflowEngine(config, MagicMock())
        result = await engine.run({"payload": {"name": "widget", "count": 21}})

        assert result["name"] == "widget"
        assert str(result["doubled"]) == "42"

    @pytest.mark.asyncio
    async def test_large_payload_via_stdin_reports_byte_count(self) -> None:
        """A payload far larger than ARG_MAX flows through stdin intact.

        Also asserts the ``script_completed`` event carries ``stdin_bytes`` so the
        dashboard / JSONL log can surface payload size without the payload itself.
        """
        payload = "z" * (1024 * 1024)  # 1 MB — well beyond any OS arg-length limit
        reader = "import sys; print(len(sys.stdin.read()))"

        events: list[WorkflowEvent] = []
        emitter = WorkflowEventEmitter()
        emitter.subscribe(events.append)

        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="script-stdin-large",
                entry_point="sizer",
                runtime=RuntimeConfig(provider="copilot"),
                context=ContextConfig(mode="accumulate"),
                limits=LimitsConfig(max_iterations=10),
            ),
            agents=[
                ScriptStepDef(
                    name="sizer",
                    command=sys.executable,
                    args=["-c", reader],
                    stdin="{{ workflow.input.blob }}",
                    routes=[RouteDef(to="$end")],
                ),
            ],
            output={"size": "{{ sizer.output.stdout | trim }}"},
        )
        engine = WorkflowEngine(config, MagicMock(), event_emitter=emitter)
        result = await engine.run({"blob": payload})

        # The output template auto-parses the numeric stdout to an int; compare
        # type-robustly. The point is the full 1 MB survived the stdin round trip.
        assert str(result["size"]) == str(len(payload))
        completed = [e for e in events if e.type == "script_completed"]
        assert len(completed) == 1
        assert completed[0].data["stdin_bytes"] == len(payload)
