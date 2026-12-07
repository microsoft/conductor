"""Tests for --web, --web-port, and --web-bg CLI flags.

This module tests:
- CLI flag acceptance and parameter passing
- Missing web dependency detection with actionable error
- Dashboard startup failure handling (non-fatal)
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click import unstyle
from typer.testing import CliRunner

from conductor.cli.app import app
from conductor.config.schema import ProviderSettings
from conductor.engine.checkpoint import CheckpointManager
from conductor.engine.context import WorkflowContext
from conductor.engine.limits import LimitEnforcer

runner = CliRunner()

# Minimal workflow YAML for test fixtures
_WORKFLOW_YAML = """\
workflow:
  name: test-workflow
  entry_point: agent1

agents:
  - name: agent1
    model: gpt-4
    prompt: "Hello"
    routes:
      - to: $end

output:
  result: "done"
"""


@pytest.fixture()
def workflow_file(tmp_path: Path) -> Path:
    """Create a minimal workflow file for testing."""
    f = tmp_path / "test.yaml"
    f.write_text(_WORKFLOW_YAML)
    return f


class TestWebFlagAcceptance:
    """Test that --web, --web-port, and --web-bg flags are accepted by the CLI."""

    def test_web_flag_passed_to_run_workflow_async(self, workflow_file: Path) -> None:
        """Test --web flag is passed through to run_workflow_async."""
        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            mock_run.return_value = {"result": "done"}

            runner.invoke(app, ["run", str(workflow_file), "--web"])

            assert mock_run.called
            _, kwargs = mock_run.call_args
            assert kwargs["web"] is True

    def test_web_port_flag_passed(self, workflow_file: Path) -> None:
        """Test --web-port value is passed through."""
        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            mock_run.return_value = {"result": "done"}

            runner.invoke(app, ["run", str(workflow_file), "--web", "--web-port", "8080"])

            assert mock_run.called
            _, kwargs = mock_run.call_args
            assert kwargs["web"] is True
            assert kwargs["web_port"] == 8080

    def test_web_bg_flag_passed(self, workflow_file: Path) -> None:
        """Test --web-bg flag forks a background process (does not call run_workflow_async)."""
        from pathlib import Path as _Path

        from conductor.cli.bg_runner import BackgroundLaunch

        with patch("conductor.cli.bg_runner.launch_background") as mock_launch:
            mock_launch.return_value = BackgroundLaunch(
                url="http://127.0.0.1:9999",
                stderr_log=_Path("/tmp/conductor-test-deadbeef.bg.stderr.log"),
                stdout_log=_Path("/tmp/conductor-test-deadbeef.bg.stdout.log"),
                run_id="deadbeef",
            )

            result = runner.invoke(app, ["run", str(workflow_file), "--web-bg"])

            assert result.exit_code == 0
            assert mock_launch.called
            _, kwargs = mock_launch.call_args
            assert kwargs["workflow_path"] == workflow_file
            assert "http://127.0.0.1:9999" in result.output

    def test_silent_web_bg_suppresses_dashboard_output(self, workflow_file: Path) -> None:
        """Test --silent suppresses --web-bg parent-process dashboard output."""
        from pathlib import Path as _Path

        from conductor.cli.bg_runner import BackgroundLaunch

        with patch("conductor.cli.bg_runner.launch_background") as mock_launch:
            mock_launch.return_value = BackgroundLaunch(
                url="http://127.0.0.1:9999",
                stderr_log=_Path("/tmp/conductor-test-deadbeef.bg.stderr.log"),
                stdout_log=_Path("/tmp/conductor-test-deadbeef.bg.stdout.log"),
                run_id="deadbeef",
            )

            result = runner.invoke(app, ["--silent", "run", str(workflow_file), "--web-bg"])

            assert result.exit_code == 0
            assert mock_launch.called
            assert "http://127.0.0.1:9999" not in result.output
            assert "Dashboard" not in result.output
            assert "Workflow running in background" not in result.output
            assert "Child stderr log" not in result.output

    def test_web_flags_default_values(self, workflow_file: Path) -> None:
        """Test that web flags default to False/0 when not specified."""
        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            mock_run.return_value = {"result": "done"}

            runner.invoke(app, ["run", str(workflow_file)])

            assert mock_run.called
            _, kwargs = mock_run.call_args
            assert kwargs["web"] is False
            assert kwargs["web_port"] == 0
            assert kwargs["web_bg"] is False

    def test_web_compatible_with_existing_flags(self, workflow_file: Path) -> None:
        """Test --web works alongside existing flags like --skip-gates."""
        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            mock_run.return_value = {"result": "done"}

            runner.invoke(
                app,
                ["run", str(workflow_file), "--web", "--skip-gates", "--no-interactive"],
            )

            assert mock_run.called
            call_args = mock_run.call_args
            # skip_gates is the 4th positional arg
            assert call_args[0][3] is True
            _, kwargs = call_args
            assert kwargs["web"] is True


class TestWebBgMutualExclusion:
    """Test that --web and --web-bg are mutually exclusive."""

    def test_web_and_web_bg_mutually_exclusive(self, workflow_file: Path) -> None:
        """Test that --web and --web-bg together produce an error."""
        result = runner.invoke(app, ["run", str(workflow_file), "--web", "--web-bg"])
        assert result.exit_code != 0


class TestWorkflowStartedNotice:
    """Issue #410: a note is printed when the launcher never confirmed the start."""

    def test_run_web_bg_not_started_prints_note(self, workflow_file: Path) -> None:
        from pathlib import Path as _Path

        from conductor.cli.bg_runner import BackgroundLaunch

        with patch("conductor.cli.bg_runner.launch_background") as mock_launch:
            mock_launch.return_value = BackgroundLaunch(
                url="http://127.0.0.1:9999",
                stderr_log=_Path("/tmp/conductor-test-deadbeef.bg.stderr.log"),
                stdout_log=_Path("/tmp/conductor-test-deadbeef.bg.stdout.log"),
                run_id="deadbeef",
                workflow_started=False,
            )

            result = runner.invoke(app, ["run", str(workflow_file), "--web-bg"])

        assert result.exit_code == 0
        combined = (result.output or "") + (result.stderr or "")
        assert "has not reported starting" in combined
        assert "CONDUCTOR_WEB_BG_START_TIMEOUT" in combined

    def test_run_web_bg_started_prints_no_note(self, workflow_file: Path) -> None:
        from pathlib import Path as _Path

        from conductor.cli.bg_runner import BackgroundLaunch

        with patch("conductor.cli.bg_runner.launch_background") as mock_launch:
            mock_launch.return_value = BackgroundLaunch(
                url="http://127.0.0.1:9999",
                stderr_log=_Path("/tmp/conductor-test-deadbeef.bg.stderr.log"),
                stdout_log=_Path("/tmp/conductor-test-deadbeef.bg.stdout.log"),
                run_id="deadbeef",
                workflow_started=True,
            )

            result = runner.invoke(app, ["run", str(workflow_file), "--web-bg"])

        assert result.exit_code == 0
        combined = (result.output or "") + (result.stderr or "")
        assert "has not reported starting" not in combined


class TestStillRunningNotice:
    """Issue #410 follow-up: suppress the live URL for an already-exited child.

    ``BackgroundLaunch.still_running=False`` means the child completed
    (cleanly) inside the launcher's own wait window -- printing the
    dashboard URL / "running in background" for a process that no longer
    exists would be a narrower recurrence of the false-success bug this PR
    closes.
    """

    def test_run_web_bg_still_running_false_prints_completed_notice(
        self, workflow_file: Path
    ) -> None:
        from pathlib import Path as _Path

        from conductor.cli.bg_runner import BackgroundLaunch

        with patch("conductor.cli.bg_runner.launch_background") as mock_launch:
            mock_launch.return_value = BackgroundLaunch(
                url="http://127.0.0.1:9999",
                stderr_log=_Path("/tmp/conductor-test-deadbeef.bg.stderr.log"),
                stdout_log=_Path("/tmp/conductor-test-deadbeef.bg.stdout.log"),
                run_id="deadbeef",
                workflow_started=True,
                still_running=False,
            )

            result = runner.invoke(app, ["run", str(workflow_file), "--web-bg"])

        assert result.exit_code == 0
        combined = (result.output or "") + (result.stderr or "")
        assert "Workflow completed" in combined
        assert "Dashboard:" not in combined
        assert "running in background" not in combined

    def test_run_web_bg_still_running_true_prints_dashboard_url(self, workflow_file: Path) -> None:
        from pathlib import Path as _Path

        from conductor.cli.bg_runner import BackgroundLaunch

        with patch("conductor.cli.bg_runner.launch_background") as mock_launch:
            mock_launch.return_value = BackgroundLaunch(
                url="http://127.0.0.1:9999",
                stderr_log=_Path("/tmp/conductor-test-deadbeef.bg.stderr.log"),
                stdout_log=_Path("/tmp/conductor-test-deadbeef.bg.stdout.log"),
                run_id="deadbeef",
                workflow_started=True,
                still_running=True,
            )

            result = runner.invoke(app, ["run", str(workflow_file), "--web-bg"])

        assert result.exit_code == 0
        combined = (result.output or "") + (result.stderr or "")
        assert "Dashboard:" in combined
        assert "running in background" in combined
        assert "Workflow completed" not in combined


class TestNoRunRecordNotice:
    """Issue #435: a note is printed when the launch gate couldn't confirm the run record.

    ``BackgroundLaunch.run_record_written=False`` means the workflow is
    running normally, but the launch gate's own bookkeeping (the run-record
    poll) failed to confirm it within the deadline while the child stayed
    alive and reachable. This must be surfaced as an advisory, not silently
    dropped -- otherwise a user has no way to learn why a "successful"
    launch never shows up in `conductor status` / `fleet list`.
    """

    def test_run_web_bg_no_run_record_prints_note(self, workflow_file: Path) -> None:
        from pathlib import Path as _Path

        from conductor.cli.bg_runner import BackgroundLaunch

        with patch("conductor.cli.bg_runner.launch_background") as mock_launch:
            mock_launch.return_value = BackgroundLaunch(
                url="http://127.0.0.1:9999",
                stderr_log=_Path("/tmp/conductor-test-deadbeef.bg.stderr.log"),
                stdout_log=_Path("/tmp/conductor-test-deadbeef.bg.stdout.log"),
                run_id="deadbeef",
                workflow_started=True,
                still_running=True,
                run_record_written=False,
            )

            result = runner.invoke(app, ["run", str(workflow_file), "--web-bg"])

        assert result.exit_code == 0
        combined = (result.output or "") + (result.stderr or "")
        assert "could not register itself for discovery" in combined
        assert "conductor stop" in combined

    def test_run_web_bg_no_run_record_note_absent_when_written(self, workflow_file: Path) -> None:
        from pathlib import Path as _Path

        from conductor.cli.bg_runner import BackgroundLaunch

        with patch("conductor.cli.bg_runner.launch_background") as mock_launch:
            mock_launch.return_value = BackgroundLaunch(
                url="http://127.0.0.1:9999",
                stderr_log=_Path("/tmp/conductor-test-deadbeef.bg.stderr.log"),
                stdout_log=_Path("/tmp/conductor-test-deadbeef.bg.stdout.log"),
                run_id="deadbeef",
                workflow_started=True,
                still_running=True,
                run_record_written=True,
            )

            result = runner.invoke(app, ["run", str(workflow_file), "--web-bg"])

        assert result.exit_code == 0
        combined = (result.output or "") + (result.stderr or "")
        assert "could not register itself for discovery" not in combined

    def test_run_web_bg_no_run_record_note_suppressed_by_silent(self, workflow_file: Path) -> None:
        from pathlib import Path as _Path

        from conductor.cli.bg_runner import BackgroundLaunch

        with patch("conductor.cli.bg_runner.launch_background") as mock_launch:
            mock_launch.return_value = BackgroundLaunch(
                url="http://127.0.0.1:9999",
                stderr_log=_Path("/tmp/conductor-test-deadbeef.bg.stderr.log"),
                stdout_log=_Path("/tmp/conductor-test-deadbeef.bg.stdout.log"),
                run_id="deadbeef",
                workflow_started=True,
                still_running=True,
                run_record_written=False,
            )

            result = runner.invoke(app, ["--silent", "run", str(workflow_file), "--web-bg"])

        assert result.exit_code == 0
        combined = (result.output or "") + (result.stderr or "")
        assert "could not register itself for discovery" not in combined


class TestLaunchBackgroundSilentFlag:
    """Regression tests for issue #196 — bg_runner must not pass --silent.

    The child's ``stdout``/``stderr`` are already redirected to ``DEVNULL``, so
    ``--silent`` adds nothing for the user. Worse, it sets
    ``verbose_mode=False`` in the child, which gates provider-side SDK event
    logging that ``--log-file`` would otherwise capture.
    """

    def test_launch_background_does_not_pass_silent(self, tmp_path: Path) -> None:
        """``launch_background`` must not inject ``--silent`` into the cmd.

        Asserts both the negative contract (no ``--silent``) and the positive
        contract (expected flags still present) so that an accidental
        regression that drops both ``--silent`` *and* another flag would
        still be caught. Mirrors ``test_builds_resume_subcommand_with_workflow``
        on the resume side.
        """
        from conductor.cli import bg_runner

        wf_path = tmp_path / "wf.yaml"
        wf_path.write_text("workflow: {name: x, entry_point: a}\nagents: []\n")

        captured: dict[str, list[str]] = {}

        def _fake_popen(
            cmd: list[str], env: dict[str, str] | None = None, **_kwargs: object
        ) -> MagicMock:
            captured["cmd"] = cmd
            proc = MagicMock()
            proc.pid = 12345
            proc.poll.return_value = None
            return proc

        with (
            patch("conductor.cli.bg_runner._spawn_detached", side_effect=_fake_popen),
            patch("conductor.cli.bg_runner._wait_for_server", return_value=True),
            patch(
                "conductor.fleet.records.read_run_record",
                return_value=MagicMock(pid=12345, mode="bg", port=9099),
            ),
            patch("conductor.cli.bg_runner._resolve_start_timeout", return_value=0.0),
        ):
            launch = bg_runner.launch_background(
                workflow_path=wf_path,
                inputs={"question": "hello"},
                provider_override="copilot",
                skip_gates=True,
                metadata={"tracker": "ado"},
                web_port=9099,
            )

        assert launch.url == "http://127.0.0.1:9099"
        cmd = captured["cmd"]
        # Issue #196: ``--silent`` must NOT be injected — see class docstring.
        assert "--silent" not in cmd
        # Positive contract: expected flags must still be present.
        assert "run" in cmd
        assert str(wf_path) in cmd
        assert "--web" in cmd
        assert "--web-port" in cmd
        assert "9099" in cmd
        assert "--no-interactive" in cmd
        assert "--input-json" in cmd
        # Inputs are always JSON-encoded and forwarded via the hidden,
        # strictly-typed --input-json flag (not the public --input, whose
        # heuristic would reinterpret an already-typed value) so a
        # declared-string value round-trips correctly across the
        # --web-bg boundary (see bg_runner.py::_serialize_input_value /
        # cli/run.py::coerce_typed_value).
        assert 'question="hello"' in cmd
        assert "--provider" in cmd and "copilot" in cmd
        assert "--skip-gates" in cmd
        assert "--metadata" in cmd
        assert "tracker=ado" in cmd


class TestDashboardStartupFailure:
    """Test that dashboard startup failure is non-fatal."""

    def test_dashboard_start_failure_continues_workflow(self, workflow_file: Path) -> None:
        """Test that when dashboard fails, CLI still succeeds."""
        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            mock_run.return_value = {"result": "done"}
            result = runner.invoke(app, ["run", str(workflow_file), "--web"])
            assert result.exit_code == 0

    @pytest.mark.asyncio
    async def test_dashboard_start_oserror_is_non_fatal(self, monkeypatch: Any) -> None:
        """Test the actual code path: dashboard.start() OSError is caught.

        Mocks WebDashboard so start() raises OSError, verifies the
        workflow result is still returned (dashboard=None after failure).

        Explicitly clears ``CONDUCTOR_WEB_BG``/``CONDUCTOR_WEB_PORT``: this
        test asserts the non-bg fallback behavior, which must not depend on
        ambient environment state possibly leaked from a --web-bg parent
        process (this repo's own dogfooding pattern can do exactly that).
        """
        monkeypatch.delenv("CONDUCTOR_WEB_BG", raising=False)
        monkeypatch.delenv("CONDUCTOR_WEB_PORT", raising=False)
        from conductor.cli.run import run_workflow_async

        mock_dashboard = MagicMock()
        mock_dashboard.start = AsyncMock(side_effect=OSError("Address already in use"))
        mock_dashboard.stop = AsyncMock()

        mock_web_module = MagicMock()
        mock_web_module.WebDashboard.return_value = mock_dashboard

        # Mock config loading and the full engine flow
        mock_config = MagicMock()
        mock_config.workflow.name = "test"
        mock_config.workflow.entry_point = "agent1"
        mock_config.agents = []
        mock_config.workflow.runtime.provider = ProviderSettings(name="copilot")
        mock_config.workflow.limits.max_iterations = 50
        mock_config.workflow.limits.timeout_seconds = None
        mock_config.workflow.cost.show_summary = False
        mock_config.tools = None
        mock_config.mcp_servers = []

        mock_engine = MagicMock()
        mock_engine.run = AsyncMock(return_value={"result": "done"})
        mock_engine._last_checkpoint_path = None
        mock_engine.get_execution_summary.return_value = {}

        with (
            patch("conductor.cli.run.load_config", return_value=mock_config),
            patch.dict(sys.modules, {"conductor.web.server": mock_web_module}),
            patch("conductor.cli.run.WorkflowEngine", return_value=mock_engine),
            patch("conductor.cli.run.ProviderRegistry") as mock_registry,
            patch(
                "conductor.cli.run._build_mcp_servers",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch("sys.stdin") as mock_stdin,
        ):
            mock_stdin.isatty.return_value = False
            mock_registry.return_value.__aenter__ = AsyncMock(return_value=mock_registry)
            mock_registry.return_value.__aexit__ = AsyncMock(return_value=None)

            result = await run_workflow_async(
                Path("/tmp/fake.yaml"),
                {},
                web=True,
            )
            assert result == {"result": "done"}

    @pytest.mark.asyncio
    async def test_dashboard_start_failure_falls_back_despite_leaked_bg_env(
        self, monkeypatch: Any
    ) -> None:
        """A non-bg invocation must not be misidentified as the tracked bg child.

        Regression guard: ``CONDUCTOR_WEB_BG`` is a normal env var inherited
        by every descendant of a --web-bg child (see ``cli/self_run.py``'s
        docstring), so a workflow that shells out and spawns a fresh,
        non-bg ``conductor run --web`` would otherwise inherit it and be
        wrongly treated as the launcher-tracked child — turning a should-be
        graceful dashboard-start failure into a hard crash. Simulates that
        exact leak: ``CONDUCTOR_WEB_BG=1`` present but ``CONDUCTOR_WEB_PORT``
        naming a *different* port than this invocation's own ``web_port``.
        """
        monkeypatch.setenv("CONDUCTOR_WEB_BG", "1")
        monkeypatch.setenv("CONDUCTOR_WEB_PORT", "55555")  # not this invocation's port
        from conductor.cli.run import run_workflow_async

        mock_dashboard = MagicMock()
        mock_dashboard.start = AsyncMock(side_effect=OSError("Address already in use"))
        mock_dashboard.stop = AsyncMock()

        mock_web_module = MagicMock()
        mock_web_module.WebDashboard.return_value = mock_dashboard

        mock_config = MagicMock()
        mock_config.workflow.name = "test"
        mock_config.workflow.entry_point = "agent1"
        mock_config.agents = []
        mock_config.workflow.runtime.provider = ProviderSettings(name="copilot")
        mock_config.workflow.limits.max_iterations = 50
        mock_config.workflow.limits.timeout_seconds = None
        mock_config.workflow.cost.show_summary = False
        mock_config.tools = None
        mock_config.mcp_servers = []

        mock_engine = MagicMock()
        mock_engine.run = AsyncMock(return_value={"result": "done"})
        mock_engine._last_checkpoint_path = None
        mock_engine.get_execution_summary.return_value = {}

        with (
            patch("conductor.cli.run.load_config", return_value=mock_config),
            patch.dict(sys.modules, {"conductor.web.server": mock_web_module}),
            patch("conductor.cli.run.WorkflowEngine", return_value=mock_engine),
            patch("conductor.cli.run.ProviderRegistry") as mock_registry,
            patch(
                "conductor.cli.run._build_mcp_servers",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch("sys.stdin") as mock_stdin,
        ):
            mock_stdin.isatty.return_value = False
            mock_registry.return_value.__aenter__ = AsyncMock(return_value=mock_registry)
            mock_registry.return_value.__aexit__ = AsyncMock(return_value=None)

            # web_port defaults to 0 here, which never equals the leaked
            # CONDUCTOR_WEB_PORT=55555 -- this invocation must fall back
            # gracefully rather than raising.
            result = await run_workflow_async(
                Path("/tmp/fake.yaml"),
                {},
                web=True,
            )
            assert result == {"result": "done"}

    @pytest.mark.asyncio
    async def test_dashboard_start_failure_raises_in_web_bg_child(self) -> None:
        """A genuine ``--web-bg`` child must propagate a dashboard-start failure.

        Complements the two fallback tests above: when this invocation
        really is the tracked bg child (``web_bg=True``), a dashboard
        failure must surface as a ``RuntimeError`` so the launcher's
        "process exited" path reports the real cause (issue #410), instead
        of silently continuing and leaving the port never reachable.

        Also guards the ordering fix: ``dashboard.stop()`` must never be
        awaited after a failed ``start()`` -- awaiting a dashboard whose
        serve task never came up would re-raise (or replace) the very error
        this test asserts on.
        """
        from conductor.cli.run import run_workflow_async

        mock_dashboard = MagicMock()
        mock_dashboard.start = AsyncMock(side_effect=OSError("Address already in use"))
        mock_dashboard.stop = AsyncMock()

        mock_web_module = MagicMock()
        mock_web_module.WebDashboard.return_value = mock_dashboard

        mock_config = MagicMock()
        mock_config.workflow.name = "test"
        mock_config.workflow.entry_point = "agent1"
        mock_config.agents = []
        mock_config.workflow.runtime.provider = ProviderSettings(name="copilot")
        mock_config.workflow.limits.max_iterations = 50
        mock_config.workflow.limits.timeout_seconds = None
        mock_config.workflow.cost.show_summary = False
        mock_config.tools = None
        mock_config.mcp_servers = []

        mock_engine = MagicMock()
        mock_engine.run = AsyncMock(return_value={"result": "done"})
        mock_engine._last_checkpoint_path = None
        mock_engine.get_execution_summary.return_value = {}

        with (
            patch("conductor.cli.run.load_config", return_value=mock_config),
            patch.dict(sys.modules, {"conductor.web.server": mock_web_module}),
            patch("conductor.cli.run.WorkflowEngine", return_value=mock_engine),
            patch("conductor.cli.run.ProviderRegistry") as mock_registry,
            patch(
                "conductor.cli.run._build_mcp_servers",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch("sys.stdin") as mock_stdin,
        ):
            mock_stdin.isatty.return_value = False
            mock_registry.return_value.__aenter__ = AsyncMock(return_value=mock_registry)
            mock_registry.return_value.__aexit__ = AsyncMock(return_value=None)

            with pytest.raises(RuntimeError, match="Dashboard failed to start"):
                await run_workflow_async(
                    Path("/tmp/fake.yaml"),
                    {},
                    web=True,
                    web_bg=True,
                )

        mock_dashboard.stop.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_dashboard_start_not_awaited_when_config_load_fails(self) -> None:
        """Regression guard for issue #410: a bad workflow must never bind the port.

        ``dashboard.start()`` is only reached after ``load_config`` succeeds
        (see ``run_workflow_async``) — moved there so a workflow that fails
        to even parse leaves no live socket for a ``--web-bg`` launcher to
        mistake for "started".
        """
        from conductor.cli.run import run_workflow_async
        from conductor.exceptions import ConfigurationError

        mock_dashboard = MagicMock()
        mock_dashboard.start = AsyncMock()
        mock_dashboard.stop = AsyncMock()

        mock_web_module = MagicMock()
        mock_web_module.WebDashboard.return_value = mock_dashboard

        with (
            patch(
                "conductor.cli.run.load_config",
                side_effect=ConfigurationError("bad workflow"),
            ),
            patch.dict(sys.modules, {"conductor.web.server": mock_web_module}),
            pytest.raises(ConfigurationError),
        ):
            await run_workflow_async(
                Path("/tmp/fake.yaml"),
                {},
                web=True,
            )

        mock_dashboard.start.assert_not_awaited()
        mock_dashboard.stop.assert_awaited()

    @pytest.mark.asyncio
    async def test_telemetry_subscribes_and_closes_with_run(self) -> None:
        from conductor.cli.run import run_workflow_async
        from conductor.events import WorkflowEvent, WorkflowEventEmitter

        mock_config = MagicMock()
        mock_config.workflow.name = "telemetry"
        mock_config.workflow.entry_point = "agent1"
        mock_config.workflow.runtime.provider = ProviderSettings(name="copilot")
        mock_config.workflow.cost.show_summary = False
        mock_config.agents = []
        mock_config.tools = None
        mock_config.mcp_servers = []

        mock_engine = MagicMock()
        mock_engine.run = AsyncMock(return_value={"result": "done"})
        mock_engine.get_execution_summary.return_value = {}
        mock_registry = AsyncMock()
        mock_registry.__aenter__ = AsyncMock(return_value=mock_registry)
        mock_registry.__aexit__ = AsyncMock(return_value=False)
        telemetry_subscriber = MagicMock()
        subscribed_callbacks: list[Callable[[WorkflowEvent], None]] = []
        original_subscribe = WorkflowEventEmitter.subscribe

        def capture_subscribe(
            emitter: WorkflowEventEmitter, callback: Callable[[WorkflowEvent], None]
        ) -> None:
            subscribed_callbacks.append(callback)
            original_subscribe(emitter, callback)

        # Given: a completed workflow and an active tracer provider.
        # When: the CLI executes the workflow.
        with (
            patch("conductor.cli.run.load_config", return_value=mock_config),
            patch("conductor.cli.run.ProviderRegistry", return_value=mock_registry),
            patch("conductor.cli.run.WorkflowEngine", return_value=mock_engine),
            patch(
                "conductor.cli.run._build_mcp_servers",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "conductor.cli.run._prefetch_plugin_sources",
                new_callable=AsyncMock,
                return_value={},
            ),
            patch("conductor.cli.run._write_run_record_for_current_process"),
            patch("conductor.cli.run._remove_run_record_for_current_process_safe"),
            patch("conductor.fleet.retention.maybe_prune_event_logs"),
            patch(
                "conductor.telemetry.setup.init_tracer_provider", return_value=MagicMock()
            ) as init,
            patch(
                "conductor.telemetry.subscriber.TelemetrySubscriber",
                return_value=telemetry_subscriber,
            ) as subscriber_type,
            patch.object(WorkflowEventEmitter, "subscribe", new=capture_subscribe),
            patch("sys.stdin") as mock_stdin,
        ):
            mock_stdin.isatty.return_value = False
            result = await run_workflow_async(Path("/tmp/telemetry.yaml"), {})

        # Then: telemetry receives every event and is finalized after the run.
        assert result == {"result": "done"}
        init.assert_called_once()
        subscriber_type.assert_called_once_with(init.return_value)
        assert telemetry_subscriber.on_event in subscribed_callbacks
        telemetry_subscriber.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_dashboard_stop_failure_preserves_workflow_error_and_late_cleanup(self) -> None:
        """Requirement: cleanup failures cannot replace a workflow failure or skip resources."""
        from conductor.cli.run import run_workflow_async

        # Given: workflow execution fails, and dashboard shutdown fails afterwards.
        mock_config = MagicMock()
        mock_config.workflow.name = "telemetry-cleanup"
        mock_config.workflow.entry_point = "agent1"
        mock_config.workflow.runtime.provider = ProviderSettings(name="copilot")
        mock_config.workflow.cost.show_summary = False
        mock_config.agents = []
        mock_config.tools = None
        mock_config.mcp_servers = []

        mock_engine = MagicMock()
        mock_engine.run = AsyncMock(side_effect=RuntimeError("workflow boom"))
        mock_engine._last_checkpoint_path = None
        mock_engine.get_execution_summary.return_value = {}
        mock_registry = AsyncMock()
        mock_registry.__aenter__ = AsyncMock(return_value=mock_registry)
        mock_registry.__aexit__ = AsyncMock(return_value=False)

        dashboard = MagicMock()
        dashboard.start = AsyncMock()
        dashboard.stop = AsyncMock(side_effect=RuntimeError("dashboard boom"))
        dashboard.wait_for_stop = AsyncMock()
        dashboard.port = 8080
        dashboard.url = "http://localhost:8080"
        web_module = MagicMock()
        web_module.WebDashboard.return_value = dashboard

        event_log = MagicMock()
        event_log.run_id = "run-cleanup"
        event_log.path = Path("/tmp/run-cleanup.events.jsonl")
        telemetry = MagicMock()

        with (
            patch("conductor.cli.run.load_config", return_value=mock_config),
            patch("conductor.cli.run.ProviderRegistry", return_value=mock_registry),
            patch("conductor.cli.run.WorkflowEngine", return_value=mock_engine),
            patch(
                "conductor.cli.run._build_mcp_servers", new_callable=AsyncMock, return_value=None
            ),
            patch(
                "conductor.cli.run._prefetch_plugin_sources",
                new_callable=AsyncMock,
                return_value={},
            ),
            patch("conductor.cli.run._write_run_record_for_current_process"),
            patch("conductor.cli.run._write_terminal_record_for_current_process"),
            patch("conductor.cli.run._remove_run_record_for_current_process_safe"),
            patch("conductor.fleet.retention.maybe_prune_event_logs"),
            patch("conductor.engine.event_log.EventLogSubscriber", return_value=event_log),
            patch("conductor.telemetry.setup.init_tracer_provider", return_value=MagicMock()),
            patch("conductor.telemetry.subscriber.TelemetrySubscriber", return_value=telemetry),
            patch("conductor.cli.run.close_file_logging") as close_logging,
            patch.dict(sys.modules, {"conductor.web.server": web_module}),
            patch("sys.stdin") as mock_stdin,
            pytest.raises(RuntimeError, match="workflow boom"),
        ):
            # When: the CLI run unwinds both failures.
            mock_stdin.isatty.return_value = False
            await run_workflow_async(Path("/tmp/telemetry-cleanup.yaml"), {}, web=True)

        # Then: the workflow error remains primary and every later resource closes.
        dashboard.stop.assert_awaited_once()
        telemetry.close.assert_called_once()
        event_log.close.assert_called_once()
        close_logging.assert_called_once()


# ---------------------------------------------------------------------------
# --web-bg + human_gate validation (external-workflow-friction Item 4)
# ---------------------------------------------------------------------------

_GATE_WORKFLOW_YAML = """\
workflow:
  name: gate-workflow
  entry_point: ask

agents:
  - name: ask
    type: human_gate
    prompt: "Continue?"
    options:
      - label: "Yes"
        value: yes
        route: $end
      - label: "No"
        value: no
        route: $end

output:
  result: "done"
"""


@pytest.fixture()
def gate_workflow_file(tmp_path: Path) -> Path:
    """Workflow containing a ``human_gate`` agent."""
    f = tmp_path / "gate.yaml"
    f.write_text(_GATE_WORKFLOW_YAML)
    return f


@pytest.fixture
def gate_checkpoint(gate_workflow_file: Path) -> Path:
    checkpoint = CheckpointManager.save_checkpoint(
        gate_workflow_file, WorkflowContext(), LimitEnforcer(), "ask", None, {}
    )
    assert checkpoint is not None
    return checkpoint


def _fake_bg_launch(url: str = "http://127.0.0.1:9999") -> object:
    """Build a ``BackgroundLaunch`` stand-in for a mocked ``--web-bg`` fork."""
    from conductor.cli.bg_runner import BackgroundLaunch

    return BackgroundLaunch(
        url=url,
        stderr_log=Path("/tmp/conductor-test-deadbeef.bg.stderr.log"),
        stdout_log=Path("/tmp/conductor-test-deadbeef.bg.stdout.log"),
        run_id="deadbeef",
    )


# Pin a wide console so the Rich-rendered gate notice never wraps mid-token on
# CI's narrow non-TTY width (see repo memory on width-sensitive CLI tests).
_WIDE = {"COLUMNS": "200"}


class TestWebBgHumanGateNotice:
    """``--web-bg`` + ``human_gate`` now forks and points at gate resolution.

    Background human gates are resolvable from the dashboard modal or the
    ``conductor gate respond`` CLI (issue #286), so ``--web-bg`` no longer
    aborts pre-fork. Instead the launch proceeds and prints a notice naming
    the dashboard URL / port and ``conductor gate respond``. ``--skip-gates``
    still auto-selects the first option, so no notice is shown in that mode.
    """

    @pytest.mark.parametrize("verb", ["run", "resume"])
    def test_oci_probe_reads_questions_from_a_bound_include(
        self, verb: str, tmp_path: Path
    ) -> None:
        # Requirement: both parents detect questions through the recorded OCI binding.
        from dataclasses import replace

        from tests.oci_handoff_fixture import publish_artifact, save_checkpoint

        a = publish_artifact("questions-a").select()
        checkpoint = None
        if verb == "run":
            args = [verb, a.identity.pinned_ref, "--web-bg"]
            launcher = "launch_background"
            expected = replace(a.identity, authored_ref=a.identity.pinned_ref)
        else:
            checkpoint = save_checkpoint(a, tmp_path / "obsolete.events.jsonl", "query")
            publish_artifact("moved-b", questions=False).select()
            args = [verb, "--from", str(checkpoint), "--web-bg"]
            launcher = "launch_background_resume"
            expected = a.identity
        with patch(f"conductor.cli.bg_runner.{launcher}", return_value=_fake_bg_launch()) as fork:
            result = runner.invoke(app, args, env=_WIDE)

        assert result.exit_code == 0, result.output
        assert "gate respond" in result.output
        assert fork.call_args.kwargs["oci_identity"] == expected
        if checkpoint is not None:
            assert fork.call_args.kwargs["checkpoint_path"] == checkpoint
            assert fork.call_args.kwargs["workflow_path"] is None

    def test_damaged_oci_checkpoint_does_not_probe_a_planted_legacy_path(
        self, gate_workflow_file: Path, tmp_path: Path
    ) -> None:
        # Requirement: damaged OCI control metadata must not turn a path into a legacy source.
        import json

        from conductor.exceptions import CheckpointError
        from tests.oci_handoff_fixture import publish_artifact, save_checkpoint

        a = publish_artifact("questions-a").select()
        checkpoint = save_checkpoint(a, tmp_path / "obsolete.events.jsonl", "query")
        document = json.loads(checkpoint.read_text())
        del document["workflow_source"]
        document["workflow_path"] = str(gate_workflow_file)
        checkpoint.write_text(json.dumps(document))
        with (
            patch("conductor.config.loader.load_config") as load,
            patch(
                "conductor.cli.bg_runner.launch_background_resume",
                side_effect=CheckpointError("Corrupt OCI checkpoint"),
            ),
        ):
            result = runner.invoke(
                app, ["resume", "--from", str(checkpoint), "--web-bg"], env=_WIDE
            )

        assert result.exit_code == 1
        assert "Corrupt OCI checkpoint" in result.output
        load.assert_not_called()

    def test_run_web_bg_with_human_gate_proceeds_with_notice(
        self, gate_workflow_file: Path
    ) -> None:
        """``run --web-bg`` + ``human_gate`` (no ``--skip-gates``) → fork + notice."""
        with patch("conductor.cli.bg_runner.launch_background") as mock_launch:
            mock_launch.return_value = _fake_bg_launch()
            result = runner.invoke(app, ["run", str(gate_workflow_file), "--web-bg"], env=_WIDE)

        assert result.exit_code == 0
        assert mock_launch.called
        # The notice must name the problem and how to resolve it. It is emitted
        # to stderr (Console(stderr=True)); Click 8.3+ separates the streams.
        combined = (result.output or "") + (result.stderr or "")
        assert "human_gate" in combined
        assert "gate respond" in combined
        assert "9999" in combined  # port extracted from the dashboard URL

    def test_run_web_bg_with_human_gate_and_skip_gates_proceeds_without_notice(
        self, gate_workflow_file: Path
    ) -> None:
        """``--skip-gates`` auto-selects; fork proceeds and no gate notice is shown."""
        with patch("conductor.cli.bg_runner.launch_background") as mock_launch:
            mock_launch.return_value = _fake_bg_launch()
            result = runner.invoke(
                app, ["run", str(gate_workflow_file), "--web-bg", "--skip-gates"], env=_WIDE
            )

        assert result.exit_code == 0
        assert mock_launch.called
        combined = (result.output or "") + (result.stderr or "")
        assert "gate respond" not in combined

    def test_run_web_bg_without_gate_shows_no_notice(self, tmp_path: Path) -> None:
        """A gate-free workflow forks without any gate notice."""
        f = tmp_path / "plain.yaml"
        f.write_text(_WORKFLOW_YAML)
        with patch("conductor.cli.bg_runner.launch_background") as mock_launch:
            mock_launch.return_value = _fake_bg_launch()
            result = runner.invoke(app, ["run", str(f), "--web-bg"], env=_WIDE)

        assert result.exit_code == 0
        assert mock_launch.called
        combined = (result.output or "") + (result.stderr or "")
        assert "gate respond" not in combined

    def test_resume_web_bg_with_human_gate_proceeds_with_notice(
        self, gate_workflow_file: Path, gate_checkpoint: Path
    ) -> None:
        """Same behavior applies to ``resume --web-bg`` (run/resume parity)."""
        # Requirement: auto-discovery passes the selected checkpoint to the background launcher.
        with patch("conductor.cli.bg_runner.launch_background_resume") as mock_launch:
            mock_launch.return_value = _fake_bg_launch()
            result = runner.invoke(app, ["resume", str(gate_workflow_file), "--web-bg"], env=_WIDE)

        assert result.exit_code == 0
        assert mock_launch.called
        assert mock_launch.call_args.kwargs["checkpoint_path"] == gate_checkpoint.resolve()
        combined = (result.output or "") + (result.stderr or "")
        assert "human_gate" in combined
        assert "gate respond" in combined

    def test_run_web_bg_with_human_gate_inside_for_each_proceeds_with_notice(
        self, tmp_path: Path
    ) -> None:
        """``human_gate`` nested in a ``for_each.agent`` also triggers the notice.

        The top-level walk over ``config.agents`` misses inline agents declared
        inside ``for_each`` groups, so the notice check must scan those too.
        """
        for_each_yaml = """\
workflow:
  name: gate-in-foreach
  entry_point: source

agents:
  - name: source
    type: agent
    prompt: "List items"
    output:
      items:
        type: array
        items: { type: string }
    routes:
      - to: loop

for_each:
  - name: loop
    type: for_each
    source: source.output.items
    as: item
    agent:
      name: inner
      type: human_gate
      prompt: "Approve {{ item }}?"
      options:
        - label: "Yes"
          value: yes
          route: $end
        - label: "No"
          value: no
          route: $end

output:
  result: "done"
"""
        f = tmp_path / "gate_in_foreach.yaml"
        f.write_text(for_each_yaml)

        with patch("conductor.cli.bg_runner.launch_background") as mock_launch:
            mock_launch.return_value = _fake_bg_launch()
            result = runner.invoke(app, ["run", str(f), "--web-bg"], env=_WIDE)

        assert result.exit_code == 0
        assert mock_launch.called
        combined = (result.output or "") + (result.stderr or "")
        assert "human_gate" in combined
        assert "gate respond" in combined

    def test_resume_web_bg_from_checkpoint_only_proceeds_with_notice(
        self, gate_checkpoint: Path
    ) -> None:
        """``resume --from <checkpoint> --web-bg`` (no workflow arg) still notices.

        ``resolved_workflow`` is ``None`` in this code path; the workflow path
        is recovered from the checkpoint JSON so the gate notice still fires.
        """
        # Requirement: checkpoint-only resume recovers the workflow for the human-gate notice.
        with patch("conductor.cli.bg_runner.launch_background_resume") as mock_launch:
            mock_launch.return_value = _fake_bg_launch()
            result = runner.invoke(
                app, ["resume", "--from", str(gate_checkpoint), "--web-bg"], env=_WIDE
            )

        assert result.exit_code == 0
        assert mock_launch.called
        combined = (result.output or "") + (result.stderr or "")
        assert "human_gate" in combined
        assert "gate respond" in combined


_GATED_YAML = """\
workflow:
  name: gated
  entry_point: approve
agents:
  - name: approve
    type: human_gate
    prompt: "Ship?"
    options:
      - label: Yes
        value: yes
        route: $end
"""


class TestGatePolicyAndCompletionFlags:
    """``--gates`` and ``--exit-on-completion`` parity between ``run`` and ``resume``."""

    def _launch(self) -> Any:
        from conductor.cli.bg_runner import BackgroundLaunch

        return BackgroundLaunch(
            url="http://127.0.0.1:9999",
            stderr_log=Path("/tmp/conductor-g-deadbeef.bg.stderr.log"),
            stdout_log=Path("/tmp/conductor-g-deadbeef.bg.stdout.log"),
            run_id="deadbeef",
        )

    def test_run_forwards_both_options(self, workflow_file: Path) -> None:
        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            mock_run.return_value = {"result": "done"}
            result = runner.invoke(
                app, ["run", str(workflow_file), "--gates", "fail", "--exit-on-completion"]
            )
        assert result.exit_code == 0, result.output
        kwargs = mock_run.call_args.kwargs
        assert kwargs["gates"] == "fail" and kwargs["exit_on_completion"] is True

    def test_run_defaults_forward_nothing_new(self, workflow_file: Path) -> None:
        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            mock_run.return_value = {"result": "done"}
            runner.invoke(app, ["run", str(workflow_file)])
        kwargs = mock_run.call_args.kwargs
        assert "gates" not in kwargs and "exit_on_completion" not in kwargs

    def test_resume_forwards_both_options(self, workflow_file: Path, tmp_path: Path) -> None:
        checkpoint = tmp_path / "cp.json"
        checkpoint.write_text("{}")
        with patch("conductor.cli.run.resume_workflow_async") as mock_resume:
            mock_resume.return_value = {"result": "done"}
            result = runner.invoke(
                app,
                [
                    "resume",
                    "--from",
                    str(checkpoint),
                    "--gates",
                    "skip",
                    "--exit-on-completion",
                ],
            )
        assert result.exit_code == 0, result.output
        kwargs = mock_resume.call_args.kwargs
        assert kwargs["gates"] == "skip" and kwargs["exit_on_completion"] is True

    @pytest.mark.parametrize("command", ["run", "resume"])
    @pytest.mark.parametrize("gates", ["fail", "wait"])
    @pytest.mark.parametrize("force_color", [False, True])
    def test_skip_gates_conflicts_with_another_policy(
        self,
        workflow_file: Path,
        command: str,
        gates: str,
        force_color: bool,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("NO_COLOR", raising=False)
        if force_color:
            monkeypatch.setenv("FORCE_COLOR", "1")
        else:
            monkeypatch.delenv("FORCE_COLOR", raising=False)
        with (
            patch("conductor.cli.run.run_workflow_async") as mock_run,
            patch("conductor.cli.run.resume_workflow_async") as mock_resume,
        ):
            result = runner.invoke(
                app, [command, str(workflow_file), "--skip-gates", "--gates", gates]
            )
        assert result.exit_code == 2
        output = unstyle(result.output)
        assert "Invalid value for --gates" in output
        assert f"--skip-gates conflicts with gate policy {gates!r}" in output
        mock_run.assert_not_called()
        mock_resume.assert_not_called()

    @pytest.mark.parametrize("command", ["run", "resume"])
    def test_unknown_policy_is_rejected(self, workflow_file: Path, command: str) -> None:
        result = runner.invoke(app, [command, str(workflow_file), "--gates", "maybe"])
        assert result.exit_code != 0
        assert "gate policy" in result.output

    def test_web_bg_forwards_both_options(self, workflow_file: Path) -> None:
        with patch("conductor.cli.bg_runner.launch_background") as mock_launch:
            mock_launch.return_value = self._launch()
            result = runner.invoke(
                app,
                ["run", str(workflow_file), "--web-bg", "--gates", "fail", "--exit-on-completion"],
            )
        assert result.exit_code == 0, result.output
        kwargs = mock_launch.call_args.kwargs
        assert kwargs["gates"] == "fail" and kwargs["exit_on_completion"] is True

    def test_resume_web_bg_forwards_both_options(self, workflow_file: Path) -> None:
        # The selected checkpoint must not prevent forwarding the requested gate policy.
        checkpoint = CheckpointManager.save_checkpoint(
            workflow_file, WorkflowContext(), LimitEnforcer(), "agent1", None, {}
        )
        assert checkpoint is not None
        with patch("conductor.cli.bg_runner.launch_background_resume") as mock_launch:
            mock_launch.return_value = self._launch()
            result = runner.invoke(
                app,
                ["resume", str(workflow_file), "--web-bg", "--gates", "wait"],
            )
        assert result.exit_code == 0, result.output
        kwargs = mock_launch.call_args.kwargs
        assert kwargs["checkpoint_path"] == checkpoint
        assert kwargs["gates"] == "wait" and "exit_on_completion" not in kwargs

    @pytest.mark.parametrize(
        ("flags", "notice"),
        [
            ([], True),
            (["--gates", "wait"], True),
            (["--gates", "fail"], False),
            (["--skip-gates"], False),
        ],
    )
    def test_gate_notice_only_when_waiting(
        self, tmp_path: Path, flags: list[str], notice: bool
    ) -> None:
        gated = tmp_path / "gated.yaml"
        gated.write_text(_GATED_YAML)
        with patch("conductor.cli.bg_runner.launch_background") as mock_launch:
            mock_launch.return_value = self._launch()
            result = runner.invoke(app, ["run", str(gated), "--web-bg", *flags])
        assert result.exit_code == 0, result.output
        assert ("conductor gate respond" in result.output) is notice
