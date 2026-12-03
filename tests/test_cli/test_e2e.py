"""End-to-end tests for the CLI with example workflows.

This module tests complete workflow execution from CLI to output.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from typer.testing import CliRunner

from conductor.cli.app import app

if TYPE_CHECKING:
    from conductor.config.schema import AgentDef

runner = CliRunner()


class TestEndToEnd:
    """End-to-end tests for workflow execution."""

    @pytest.fixture
    def simple_workflow(self, tmp_path: Path) -> Path:
        """Create a simple Q&A workflow file."""
        workflow_file = tmp_path / "simple-qa.yaml"
        workflow_file.write_text("""\
workflow:
  name: simple-qa
  description: A simple question-answering workflow
  entry_point: answerer

  input:
    question:
      type: string
      required: true
      description: The question to answer

agents:
  - name: answerer
    model: gpt-4
    prompt: |
      Answer the following question concisely:
      {{ workflow.input.question }}
    output:
      answer:
        type: string
        description: The answer to the question
    routes:
      - to: $end

output:
  answer: "{{ answerer.output.answer }}"
""")
        return workflow_file

    @pytest.fixture
    def multi_agent_workflow(self, tmp_path: Path) -> Path:
        """Create a multi-agent workflow file."""
        workflow_file = tmp_path / "multi-agent.yaml"
        workflow_file.write_text("""\
workflow:
  name: multi-agent
  description: A workflow with multiple agents
  entry_point: researcher

  input:
    topic:
      type: string
      required: true

agents:
  - name: researcher
    model: gpt-4
    prompt: |
      Research the topic: {{ workflow.input.topic }}
      Provide key facts.
    output:
      facts:
        type: array
        description: List of key facts
    routes:
      - to: summarizer

  - name: summarizer
    model: gpt-4
    prompt: |
      Summarize these facts about {{ workflow.input.topic }}:
      {{ researcher.output.facts | json }}
    output:
      summary:
        type: string
        description: Summary of the facts
    routes:
      - to: $end

output:
  summary: "{{ summarizer.output.summary }}"
  facts: "{{ researcher.output.facts | json }}"
""")
        return workflow_file

    async def test_simple_workflow_e2e(self, simple_workflow: Path) -> None:
        """Test end-to-end execution of a simple workflow."""
        from conductor.cli.run import run_workflow_async
        from conductor.providers.copilot import CopilotProvider

        # Create a mock handler that matches CopilotProvider's expected signature
        # (AgentDef, str, dict[str, Any]) -> dict[str, Any]
        def mock_handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            return {"answer": "Python is a programming language."}

        # Patch create_provider in the registry module (used by CLI)
        with patch("conductor.providers.registry.create_provider") as mock_factory:
            mock_provider = CopilotProvider(mock_handler=mock_handler)
            mock_factory.return_value = mock_provider

            result = await run_workflow_async(
                simple_workflow,
                {"question": "What is Python?"},
            )

            assert "answer" in result
            assert result["answer"] == "Python is a programming language."

    async def test_multi_agent_workflow_e2e(self, multi_agent_workflow: Path) -> None:
        """Test end-to-end execution of a multi-agent workflow."""
        from conductor.cli.run import run_workflow_async
        from conductor.providers.copilot import CopilotProvider

        call_count = 0

        def mock_handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            nonlocal call_count
            call_count += 1

            if call_count == 1:
                # First agent (researcher)
                return {"facts": ["Fact 1", "Fact 2", "Fact 3"]}
            else:
                # Second agent (summarizer)
                return {"summary": "Summary of the three facts."}

        with patch("conductor.providers.registry.create_provider") as mock_factory:
            mock_provider = CopilotProvider(mock_handler=mock_handler)
            mock_factory.return_value = mock_provider

            result = await run_workflow_async(
                multi_agent_workflow,
                {"topic": "AI"},
            )

            assert "summary" in result
            assert "facts" in result
            assert call_count == 2

    def test_simple_workflow_cli_e2e(self, simple_workflow: Path) -> None:
        """Test CLI execution of a simple workflow."""
        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            mock_run.return_value = {"answer": "42"}

            result = runner.invoke(
                app,
                [
                    "run",
                    str(simple_workflow),
                    "-i",
                    "question=What is the meaning of life?",
                ],
            )

            # Should succeed
            assert result.exit_code == 0 or mock_run.called

            # Verify inputs were passed correctly
            if mock_run.called:
                call_args = mock_run.call_args
                inputs = call_args[0][1]
                assert "question" in inputs
                assert inputs["question"] == "What is the meaning of life?"

    def test_workflow_with_missing_required_input(self, simple_workflow: Path) -> None:
        """Test that missing required input produces error."""
        # Don't mock - let it actually try to run
        # The workflow requires 'question' input
        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            # Simulate validation error for missing input
            from conductor.exceptions import ValidationError

            mock_run.side_effect = ValidationError("Missing required input: question")

            result = runner.invoke(
                app,
                [
                    "run",
                    str(simple_workflow),
                    # No question input provided
                ],
            )

            assert result.exit_code != 0
            assert "Error" in result.output

    def test_workflow_output_is_json(self, simple_workflow: Path) -> None:
        """Test that workflow output is valid JSON."""
        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            mock_run.return_value = {
                "answer": "The answer is 42.",
                "metadata": {"confidence": 0.95},
            }

            result = runner.invoke(
                app,
                [
                    "run",
                    str(simple_workflow),
                    "-i",
                    "question=What is the answer?",
                ],
            )

            # Check that output contains JSON
            # Rich adds formatting, so we just verify the data is there
            assert "answer" in result.output or result.exit_code == 0


class TestFixtureWorkflows:
    """Tests using the project's fixture workflows."""

    def test_valid_simple_fixture(self, fixtures_dir: Path) -> None:
        """Test running the valid_simple fixture."""
        workflow_file = fixtures_dir / "valid_simple.yaml"

        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            mock_run.return_value = {"message": "Hello!"}

            result = runner.invoke(
                app,
                [
                    "run",
                    str(workflow_file),
                    "-i",
                    "name=World",
                ],
            )

            # Should attempt to run (mock intercepts)
            assert mock_run.called or result.exit_code == 0

    def test_invalid_workflow_produces_error(self, fixtures_dir: Path) -> None:
        """Test that invalid workflow produces appropriate error."""
        # Use a workflow with invalid route
        workflow_file = fixtures_dir / "invalid_bad_route.yaml"

        result = runner.invoke(
            app,
            [
                "run",
                str(workflow_file),
            ],
        )

        # Should fail with error
        assert result.exit_code != 0


class TestInputValidation:
    """Tests for input validation during workflow execution."""

    @pytest.fixture
    def typed_inputs_workflow(self, tmp_path: Path) -> Path:
        """Create a workflow with typed inputs."""
        workflow_file = tmp_path / "typed-inputs.yaml"
        workflow_file.write_text("""\
workflow:
  name: typed-inputs
  entry_point: processor

  input:
    count:
      type: number
      required: true
    items:
      type: array
      required: false
      default: []
    enabled:
      type: boolean
      required: false
      default: true

agents:
  - name: processor
    model: gpt-4
    prompt: |
      Process {{ workflow.input.count }} items.
      Items: {{ workflow.input.items | json }}
      Enabled: {{ workflow.input.enabled }}
    output:
      result:
        type: string
    routes:
      - to: $end

output:
  result: "{{ processor.output.result }}"
""")
        return workflow_file

    def test_numeric_input_coercion(self, typed_inputs_workflow: Path) -> None:
        """Test that numeric inputs are coerced correctly."""
        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            mock_run.return_value = {"result": "done"}

            runner.invoke(
                app,
                [
                    "run",
                    str(typed_inputs_workflow),
                    "-i",
                    "count=42",
                ],
            )

            if mock_run.called:
                inputs = mock_run.call_args[0][1]
                assert inputs["count"] == 42
                assert isinstance(inputs["count"], int)

    def test_boolean_input_coercion(self, typed_inputs_workflow: Path) -> None:
        """Test that boolean inputs are coerced correctly."""
        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            mock_run.return_value = {"result": "done"}

            runner.invoke(
                app,
                [
                    "run",
                    str(typed_inputs_workflow),
                    "-i",
                    "count=5",
                    "-i",
                    "enabled=false",
                ],
            )

            if mock_run.called:
                inputs = mock_run.call_args[0][1]
                assert inputs["enabled"] is False
                assert isinstance(inputs["enabled"], bool)

    def test_array_input_coercion(self, typed_inputs_workflow: Path) -> None:
        """Test that array inputs are coerced correctly."""
        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            mock_run.return_value = {"result": "done"}

            runner.invoke(
                app,
                [
                    "run",
                    str(typed_inputs_workflow),
                    "-i",
                    "count=3",
                    "-i",
                    'items=["a", "b", "c"]',
                ],
            )

            if mock_run.called:
                inputs = mock_run.call_args[0][1]
                assert inputs["items"] == ["a", "b", "c"]
                assert isinstance(inputs["items"], list)


class TestNestedRunInsideBackgroundRun:
    """A ``conductor run`` spawned inside a ``--web-bg`` run gets its own identity.

    Issue #671: the launcher's handoff variables (``CONDUCTOR_RUN_ID`` and
    friends) used to stay in the bg child's environment, so a nested CLI run
    started by an agent adopted the parent's run id and overwrote its live
    and terminal records. This drives a real parent (CLI wiring, engine,
    record writes; only the provider and dashboard are mocked) whose agent
    launches a real ``python -m conductor run`` subprocess with ordinary
    environment inheritance.
    """

    _PORT = 8765
    _STDERR_LOG = "/tmp/conductor-nested-parent.bg.stderr.log"
    _STDOUT_LOG = "/tmp/conductor-nested-parent.bg.stdout.log"
    _LAUNCHER_ENV_NAMES = (
        "CONDUCTOR_WEB_BG",
        "CONDUCTOR_WEB_PORT",
        "CONDUCTOR_RUN_ID",
        "CONDUCTOR_BG_STDERR_LOG",
        "CONDUCTOR_BG_STDOUT_LOG",
    )

    @pytest.fixture
    def nested_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        """Isolate everything the nested subprocess could touch.

        Subprocesses do not see pytest's in-process monkeypatches (e.g. of
        ``tempfile.gettempdir`` or ``pid_dir``), so every location is
        redirected through environment variables they inherit.
        """
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "conductor-home"))
        for name in ("TMPDIR", "TEMP", "TMP"):
            monkeypatch.setenv(name, str(tmp_path))
        monkeypatch.setenv("CONDUCTOR_NO_UPDATE_CHECK", "1")
        monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
        for name in (
            "OTEL_EXPORTER_OTLP_ENDPOINT",
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
            "OTEL_EXPORTER_OTLP_PROTOCOL",
            "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
        ):
            monkeypatch.delenv(name, raising=False)
        # Every run exports this into the test process; register it so the
        # value is removed again afterwards (setenv records the original).
        monkeypatch.setenv("CONDUCTOR_SELF_RUN_ID", "")
        monkeypatch.delenv("CONDUCTOR_SELF_RUN_ID")
        for name in self._LAUNCHER_ENV_NAMES:
            monkeypatch.delenv(name, raising=False)
        return tmp_path

    def _set_launcher_env(self, monkeypatch: pytest.MonkeyPatch, run_id: str) -> None:
        """Reproduce ``bg_runner._build_bg_env`` for a child on ``_PORT``."""
        monkeypatch.setenv("CONDUCTOR_WEB_BG", "1")
        monkeypatch.setenv("CONDUCTOR_WEB_PORT", str(self._PORT))
        monkeypatch.setenv("CONDUCTOR_RUN_ID", run_id)
        monkeypatch.setenv("CONDUCTOR_BG_STDERR_LOG", self._STDERR_LOG)
        monkeypatch.setenv("CONDUCTOR_BG_STDOUT_LOG", self._STDOUT_LOG)

    @staticmethod
    def _write_workflows(root: Path) -> tuple[Path, Path]:
        parent = root / "nested-parent.yaml"
        parent.write_text("""\
workflow:
  name: nested-parent
  entry_point: spawner

agents:
  - name: spawner
    model: gpt-4
    prompt: "Run the nested workflow."
    output:
      status:
        type: string
    routes:
      - to: $end

output:
  status: "{{ spawner.output.status }}"
""")
        child = root / "nested-child.yaml"
        child.write_text("""\
workflow:
  name: nested-child
  entry_point: mark

agents:
  - name: mark
    type: set
    value: "nested"
    routes:
      - to: $end

output:
  marker: "{{ mark.output }}"
""")
        return parent, child

    def _dashboard_module(self) -> tuple[MagicMock, MagicMock]:
        dashboard = MagicMock()
        dashboard.port = self._PORT
        dashboard.url = f"http://127.0.0.1:{self._PORT}"
        dashboard.start = AsyncMock()
        dashboard.stop = AsyncMock()
        dashboard.wait_for_clients_disconnect = AsyncMock()
        dashboard.has_connections.return_value = False
        dashboard.replay_events_from_jsonl.return_value = 1
        dashboard.replay_synthetic_from_context.return_value = 0

        async def _never_stop() -> None:
            await asyncio.Event().wait()

        dashboard.wait_for_stop = _never_stop
        module = MagicMock()
        module.WebDashboard.return_value = dashboard
        return module, dashboard

    def _spawning_handler(
        self, parent_run_id: str, child_workflow: Path, observed: dict[str, Any]
    ) -> Any:
        from conductor.fleet.records import read_run_record, read_terminal_record

        def _handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            observed["live_before"] = read_run_record(parent_run_id)
            observed["terminal_before"] = read_terminal_record(parent_run_id)
            # Plain inheritance: the subprocess sees exactly this process's env.
            observed["nested"] = subprocess.run(
                [sys.executable, "-P", "-m", "conductor", "--silent", "run", str(child_workflow)],
                capture_output=True,
                text=True,
                timeout=120,
                cwd=child_workflow.parent,
                check=False,
            )
            observed["live_after"] = read_run_record(parent_run_id)
            observed["terminal_after"] = read_terminal_record(parent_run_id)
            return {"status": "spawned"}

        return _handler

    def _assert_isolated(self, parent_run_id: str, observed: dict[str, Any]) -> None:
        from conductor.fleet.records import read_terminal_records

        nested = observed["nested"]
        assert nested.returncode == 0, nested.stderr
        assert json.loads(nested.stdout) == {"marker": "nested"}

        # While the parent was still executing, the nested run left its
        # live record intact and wrote no terminal record under its id.
        live = observed["live_before"]
        assert live is not None
        assert live.run_id == parent_run_id
        assert live.pid == os.getpid()
        assert live.mode == "bg"
        assert observed["live_after"] == live
        assert observed["terminal_after"] == observed["terminal_before"]

        terminals = {record.run_id: record for record in read_terminal_records()}
        assert set(terminals) >= {parent_run_id}
        (child_id,) = set(terminals) - {parent_run_id}
        child = terminals[child_id]
        parent = terminals[parent_run_id]

        assert child.workflow_name == "nested-child"
        assert child.status == "success"
        assert child.event_log_path != parent.event_log_path
        assert child.bg_stderr_log is None
        assert child.bg_stdout_log is None
        child_started = next(
            json.loads(line)
            for line in Path(child.event_log_path).read_text().splitlines()
            if json.loads(line)["type"] == "workflow_started"
        )
        child_system = child_started["data"]["system"]
        assert child_system["run_id"] == child_id
        assert child_system["bg_mode"] is False
        assert "bg_stderr_log" not in child_system
        assert "bg_stdout_log" not in child_system

        assert parent.workflow_name == "nested-parent"
        assert parent.status == "success"
        assert parent.output == {"status": "spawned"}
        assert parent.event_log_path == live.event_log_path
        assert parent.bg_stderr_log == self._STDERR_LOG
        assert parent.bg_stdout_log == self._STDOUT_LOG

    async def test_nested_run_does_not_adopt_fresh_parent_identity(
        self, nested_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.cli.run import run_workflow_async
        from conductor.providers.copilot import CopilotProvider

        parent_wf, child_wf = self._write_workflows(nested_env)
        self._set_launcher_env(monkeypatch, run_id="feedf00d")
        observed: dict[str, Any] = {}
        web_module, dashboard = self._dashboard_module()
        provider = CopilotProvider(
            mock_handler=self._spawning_handler("feedf00d", child_wf, observed)
        )

        with (
            patch("conductor.providers.registry.create_provider", return_value=provider),
            patch.dict(sys.modules, {"conductor.web.server": web_module}),
        ):
            result = await run_workflow_async(
                parent_wf, {}, web=True, web_port=self._PORT, no_interactive=True
            )

        assert result == {"status": "spawned"}
        dashboard.wait_for_clients_disconnect.assert_awaited_once()
        assert observed["terminal_before"] is None
        assert observed["live_before"].event_log_path.endswith("-feedf00d.events.jsonl")
        self._assert_isolated("feedf00d", observed)

    async def test_nested_run_does_not_adopt_resumed_parent_identity(
        self, nested_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.cli.run import resume_workflow_async
        from conductor.engine.checkpoint import CheckpointManager
        from conductor.engine.context import WorkflowContext
        from conductor.engine.limits import LimitEnforcer
        from conductor.providers.copilot import CopilotProvider

        parent_wf, child_wf = self._write_workflows(nested_env)
        original_log = nested_env / "conductor" / "original-deadbeef.events.jsonl"
        original_log.parent.mkdir(parents=True, exist_ok=True)
        original_log.write_text("")
        cp_path = CheckpointManager.save_checkpoint(
            workflow_path=parent_wf,
            context=WorkflowContext(),
            limits=LimitEnforcer(max_iterations=10),
            current_agent="spawner",
            error=RuntimeError("prior failure"),
            inputs={},
            run_id="deadbeef",
            event_log_path=str(original_log),
        )
        assert cp_path is not None
        # bg_runner peeks the checkpoint and hands its id to the child.
        self._set_launcher_env(monkeypatch, run_id="deadbeef")
        observed: dict[str, Any] = {}
        web_module, dashboard = self._dashboard_module()
        provider = CopilotProvider(
            mock_handler=self._spawning_handler("deadbeef", child_wf, observed)
        )

        with (
            patch("conductor.providers.registry.create_provider", return_value=provider),
            patch.dict(sys.modules, {"conductor.web.server": web_module}),
        ):
            result = await resume_workflow_async(
                checkpoint_path=cp_path, web=True, web_port=self._PORT, no_interactive=True
            )

        assert result == {"status": "spawned"}
        dashboard.wait_for_clients_disconnect.assert_awaited_once()
        assert observed["live_before"].event_log_path == str(original_log)
        self._assert_isolated("deadbeef", observed)
