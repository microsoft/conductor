"""Pilot tests for the Fleet Manager TUI's History screen (Fleet Manager E14).

Uses Textual's ``App.run_test()`` to drive a real (headless) instance of
:class:`~conductor.fleet.tui.app.FleetApp` against a real event-log
directory (redirected via ``tempfile.gettempdir``, mirroring
``tests/test_fleet/test_history.py``'s own fixture), covering E14-T2/E14-T3:

- ``h`` from the Runs screen pushes the History screen; ``escape`` returns.
- The table renders workflow/outcome/duration/tokens/cost for completed,
  failed, and outcome-unknown logs.
- The empty state renders when there is no history yet.
- Selecting a row offers ``conductor replay <log>`` via a notification --
  it never opens a replay dashboard itself (depth is delegated, not
  re-implemented for viewing).
- ``TestHistoryResume`` (issue #460): pressing ``r`` on a row correlated to
  an on-disk checkpoint resumes it in the background via the exact same
  ``launch_background_resume`` path ``conductor resume --web-bg`` uses,
  gated purely on checkpoint existence -- never on the row's ``outcome``.
- ``TestReplayCommandFooter`` (issue #459): ``enter`` is a ``priority``
  binding that survives ``DataTable``'s own hidden ``enter`` binding and
  actually appears in the footer, without notifying more than once and
  without disturbing the mouse-click path.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
from textual.widgets import DataTable, Static

from conductor.cli.bg_runner import BackgroundLaunch
from conductor.engine.checkpoint import CheckpointManager
from conductor.fleet.history import build_history_view
from conductor.fleet.resume import correlate_checkpoints
from conductor.fleet.retention import event_log_root
from conductor.fleet.tui.app import FleetApp
from conductor.fleet.tui.screens.history import HistoryScreen
from conductor.fleet.tui.screens.runs import RunsScreen
from tests.test_fleet.conftest import settle, wait_for

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def fleet_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect both the run-record directory and the legacy ``.pid`` directory.

    Mirrors the ``fleet_env`` fixture used across the other TUI pilot test
    modules -- the History screen itself never touches run records, but
    the app still mounts the Runs screen first, which does.
    """
    home = tmp_path / "conductor_home"
    home.mkdir()
    monkeypatch.setenv("CONDUCTOR_HOME", str(home))

    legacy_dir = tmp_path / "legacy_runs"
    legacy_dir.mkdir()
    monkeypatch.setattr("conductor.cli.pid.pid_dir", lambda: legacy_dir)

    return home


@pytest.fixture()
def event_log_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect ``event_log_root()`` to an isolated directory.

    Mirrors ``tests/test_fleet/test_history.py``'s own ``temp_root``
    fixture -- patches ``tempfile.gettempdir`` directly since ``tempfile``
    caches its resolved directory per-process. This is also the same seam
    ``CheckpointManager.get_checkpoints_dir()`` reads, so a checkpoint
    written under it and an event log written under it can genuinely join.
    """
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    return event_log_root()


def _event(etype: str, data: dict[str, Any] | None = None, *, ts: float | None = None) -> str:
    """Serialize a single JSONL event line matching WorkflowEvent.to_dict()'s shape."""
    return json.dumps(
        {"type": etype, "timestamp": ts if ts is not None else time.time(), "data": data or {}}
    )


def _write_log(
    root: Path,
    *,
    name: str = "my-workflow",
    ts: str = "20260101-120000",
    run_id: str = "deadbeef",
    lines: list[str] | None = None,
) -> Path:
    """Write a ``conductor-<name>-<ts>-<run_id>.events.jsonl`` file under ``root``."""
    path = root / f"conductor-{name}-{ts}-{run_id}.events.jsonl"
    path.write_text("\n".join(lines or []) + ("\n" if lines else ""))
    return path


_RESUME_WORKFLOW_YAML = """\
workflow:
  name: resumable-workflow
  entry_point: helper
agents:
  - name: helper
    model: copilot
    prompt: Say hello
"""


@pytest.fixture()
def resume_workflow_file(tmp_path: Path) -> Path:
    """A real workflow YAML on disk -- ``correlate_checkpoints``'s validity
    filter requires the checkpoint's recorded ``workflow_path`` to exist."""
    path = tmp_path / "resumable-workflow.yaml"
    path.write_text(_RESUME_WORKFLOW_YAML)
    return path


def _write_checkpoint(
    workflow_path: Path,
    *,
    event_log_path: str,
    run_id: str = "",
    created_at: str | None = None,
    current_agent: str = "step-1",
    trigger: str = "failure",
) -> Path:
    """Write a schema-valid checkpoint JSON file to
    ``CheckpointManager.get_checkpoints_dir()`` -- which, under the
    ``event_log_dir`` fixture, resolves under the same ``tmp_path`` as the
    event logs it correlates to.
    """
    if created_at is None:
        created_at = time.strftime("%Y-%m-%dT%H:%M:%S+00:00")
    data = {
        "version": CheckpointManager.CHECKPOINT_VERSION,
        "working_dir_base": str(workflow_path.parent),
        "workflow_path": str(workflow_path),
        "workflow_hash": "sha256:deadbeef",
        "created_at": created_at,
        "failure": {"error_type": None, "message": None, "agent": current_agent, "iteration": 0},
        "inputs": {},
        "current_agent": current_agent,
        "context": {},
        "limits": {},
        "run_id": run_id,
        "event_log_path": event_log_path,
        "trigger": trigger,
    }
    checkpoints_dir = CheckpointManager.get_checkpoints_dir()
    path = checkpoints_dir / f"{workflow_path.stem}-{run_id or 'nocp'}.json"
    path.write_text(json.dumps(data))
    return path


def _write_terminal_record(
    run_id: str,
    *,
    status: str = "success",
    workflow: str = "/tmp/my-workflow.yaml",
    output: dict[str, Any] | None = None,
    error_type: str | None = None,
    error_message: str | None = None,
) -> None:
    """Write a terminal run record via the real ``write_terminal_record``
    (E4-T4/E4-T5), mirroring ``tests/test_fleet/test_history.py``'s own
    helper. Requires ``CONDUCTOR_HOME`` already redirected (``fleet_env``).
    """
    from conductor.fleet.records import TerminalRunRecord, write_terminal_record

    write_terminal_record(
        TerminalRunRecord(
            run_id=run_id,
            workflow_path=workflow,
            workflow_name=Path(workflow).stem,
            started_at="2026-01-01T00:00:00+00:00",
            ended_at="2026-01-01T00:05:00+00:00",
            status=status,
            output=output or {},
            error_type=error_type,
            error_message=error_message,
            total_tokens=None,
            total_cost_usd=None,
            unpriced_agent_count=0,
            event_log_path=f"/tmp/conductor/{run_id}.events.jsonl",
            bg_stderr_log=None,
            bg_stdout_log=None,
        )
    )


async def _goto_history(pilot) -> None:
    """Navigate from the (already-mounted) Runs screen to History."""
    await settle(pilot)
    await pilot.press("h")
    await settle(pilot)


# ---------------------------------------------------------------------------
# Navigation
# ---------------------------------------------------------------------------


class TestHistoryNavigation:
    async def test_h_pushes_history_screen(self, fleet_env: Path, event_log_dir: Path) -> None:
        app = FleetApp()
        async with app.run_test() as pilot:
            assert isinstance(app.screen, RunsScreen)
            await _goto_history(pilot)

            assert isinstance(app.screen, HistoryScreen)

    async def test_escape_returns_to_runs(self, fleet_env: Path, event_log_dir: Path) -> None:
        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)
            assert isinstance(app.screen, HistoryScreen)

            await pilot.press("escape")
            await settle(pilot)

            assert isinstance(app.screen, RunsScreen)


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------


class TestHistoryListing:
    async def test_markup_like_workflow_name_does_not_crash_or_misrender(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        """A workflow name recovered from the filename is data, not
        authored Rich markup -- a value containing markup-like bracket
        syntax (e.g. ``evil[bold]name``; a filename cannot itself contain
        a literal ``/``, so a full closing tag like ``[/red]`` cannot
        appear here) must render as literal text in the table, never be
        silently swallowed/misrendered as markup (E14 review round 1)."""
        _write_log(
            event_log_dir,
            name="evil[bold]workflow",
            run_id="00000009",
            lines=[
                _event("workflow_started", {"name": "evil"}, ts=1000.0),
                _event("workflow_completed", {"elapsed": 1.0}, ts=1001.0),
            ],
        )

        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)

            table = app.screen.query_one(DataTable)
            assert table.row_count == 1
            row = table.get_row_at(0)

            assert row[0].plain == "evil[bold]workflow"

    async def test_renders_completed_failed_and_unknown_logs(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        _write_log(
            event_log_dir,
            name="completed-wf",
            run_id="00000001",
            lines=[
                _event("workflow_started", {"name": "completed-wf"}, ts=1000.0),
                _event(
                    "agent_completed",
                    {"agent_name": "a", "tokens": 500, "cost_usd": 0.25},
                    ts=1010.0,
                ),
                _event("workflow_completed", {"elapsed": 42.0}, ts=1042.0),
            ],
        )
        _write_log(
            event_log_dir,
            name="failed-wf",
            run_id="00000002",
            lines=[
                _event("workflow_started", {"name": "failed-wf"}, ts=2000.0),
                _event("workflow_failed", {"error_type": "ValueError"}, ts=2010.0),
            ],
        )
        _write_log(
            event_log_dir,
            name="unknown-wf",
            run_id="00000003",
            lines=[_event("workflow_started", {"name": "unknown-wf"}, ts=3000.0)],
        )

        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)

            table = app.screen.query_one(DataTable)
            assert table.row_count == 3
            rows = [table.get_row_at(i) for i in range(3)]

            completed_row = next(r for r in rows if str(r[0]) == "completed-wf")
            assert "completed" in str(completed_row[1]).lower()
            assert "42s" in str(completed_row[2])
            assert "500" in str(completed_row[3]) or "tok" in str(completed_row[3])
            assert "0.25" in str(completed_row[4])

            failed_row = next(r for r in rows if str(r[0]) == "failed-wf")
            assert "failed" in str(failed_row[1]).lower()

            unknown_row = next(r for r in rows if str(r[0]) == "unknown-wf")
            assert "unknown" in str(unknown_row[1]).lower()
            assert "running" not in str(unknown_row[1]).lower()

    async def test_empty_state_renders_when_no_history(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)

            table = app.screen.query_one(DataTable)
            assert table.display is False
            empty_state = app.screen.query_one("#history-empty-state", Static)
            assert empty_state.display is True

    async def test_list_is_bounded_by_retention(self, fleet_env: Path, event_log_dir: Path) -> None:
        for i in range(5):
            _write_log(event_log_dir, name=f"wf{i}", run_id=f"{i:08x}", lines=[])

        with patch("conductor.fleet.history._resolve_keep_last", return_value=2):
            app = FleetApp()
            async with app.run_test() as pilot:
                await _goto_history(pilot)

                table = app.screen.query_one(DataTable)
                assert table.row_count == 2

    async def test_duplicate_run_id_does_not_crash_the_screen(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        """Two retained event logs can share a ``run_id`` in ordinary use:
        ``CONDUCTOR_RUN_ID`` is inherited by any nested ``conductor``
        invocation (exactly what ``bg_runner`` exports to its child), so a
        workflow that shells out to ``conductor`` from a ``type: script``
        step produces sibling logs under one id. Before the row-key fix,
        ``HistoryScreen.load_history`` keyed rows by the bare ``run_id`` and
        crashed with ``DuplicateKey`` out of ``on_mount``; both rows must
        now render without raising."""
        _write_log(
            event_log_dir,
            name="wf-a",
            run_id="aaaa1111",
            lines=[
                _event("workflow_started", {"name": "wf-a"}, ts=1000.0),
                _event("workflow_completed", {"elapsed": 1.0}, ts=1001.0),
            ],
        )
        _write_log(
            event_log_dir,
            name="wf-b",
            run_id="aaaa1111",
            ts="20260101-130000",
            lines=[
                _event("workflow_started", {"name": "wf-b"}, ts=2000.0),
                _event("workflow_failed", {"error_type": "ValueError"}, ts=2001.0),
            ],
        )

        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)

            table = app.screen.query_one(DataTable)
            assert table.row_count == 2
            names = {str(table.get_row_at(i)[0]) for i in range(2)}
            assert names == {"wf-a", "wf-b"}


# ---------------------------------------------------------------------------
# Depth delegated to `conductor replay` (E14-T3)
# ---------------------------------------------------------------------------


class TestHistoryReplayDelegation:
    async def test_selecting_a_row_offers_the_replay_command(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        log_path = _write_log(
            event_log_dir,
            name="completed-wf",
            run_id="00000001",
            lines=[
                _event("workflow_started", {"name": "completed-wf"}, ts=1000.0),
                _event("workflow_completed", {"elapsed": 42.0}, ts=1042.0),
            ],
        )

        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)

            table = app.screen.query_one(DataTable)
            table.move_cursor(row=0)
            with patch.object(HistoryScreen, "notify") as mock_notify:
                await pilot.press("enter")
                await settle(pilot)

        mock_notify.assert_called_once()
        message = mock_notify.call_args.args[0]
        assert "conductor replay" in message
        assert str(log_path) in message

    async def test_selecting_a_row_never_opens_a_dashboard_or_browser(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        """Depth is delegated, not re-implemented -- selecting a history
        row must never itself start a replay dashboard or open a
        browser."""
        _write_log(
            event_log_dir,
            name="completed-wf",
            run_id="00000001",
            lines=[
                _event("workflow_started", {"name": "completed-wf"}, ts=1000.0),
                _event("workflow_completed", {"elapsed": 42.0}, ts=1042.0),
            ],
        )

        with (
            patch("webbrowser.open") as mock_open,
            patch("conductor.web.replay.ReplayDashboard") as mock_dashboard,
        ):
            app = FleetApp()
            async with app.run_test() as pilot:
                await _goto_history(pilot)
                table = app.screen.query_one(DataTable)
                table.move_cursor(row=0)
                await pilot.press("enter")
                await settle(pilot)

        mock_open.assert_not_called()
        mock_dashboard.assert_not_called()


# ---------------------------------------------------------------------------
# Off-loop loading (issue #437)
# ---------------------------------------------------------------------------


class TestHistoryWorkerThreading:
    async def test_build_history_view_runs_off_the_main_thread(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        _write_log(
            event_log_dir,
            name="completed-wf",
            run_id="00000001",
            lines=[
                _event("workflow_started", {"name": "completed-wf"}, ts=1000.0),
                _event("workflow_completed", {"elapsed": 42.0}, ts=1042.0),
            ],
        )

        seen_main_thread: list[bool] = []

        def _tracking_build():
            seen_main_thread.append(threading.current_thread() is threading.main_thread())
            return build_history_view()

        with patch(
            "conductor.fleet.tui.screens.history.build_history_view",
            side_effect=_tracking_build,
        ):
            app = FleetApp()
            async with app.run_test() as pilot:
                await _goto_history(pilot)

        assert seen_main_thread == [False]

    @pytest.mark.parametrize(
        ("write_log", "revealed_id"),
        [(True, "#history-table"), (False, "#history-empty-state")],
    )
    async def test_loading_indicator_shows_then_yields_to_the_result(
        self, fleet_env: Path, event_log_dir: Path, write_log: bool, revealed_id: str
    ) -> None:
        if write_log:
            _write_log(
                event_log_dir,
                name="completed-wf",
                run_id="00000001",
                lines=[
                    _event("workflow_started", {"name": "completed-wf"}, ts=1000.0),
                    _event("workflow_completed", {"elapsed": 42.0}, ts=1042.0),
                ],
            )

        release = threading.Event()

        def _blocking_build():
            release.wait(timeout=10)
            return build_history_view()

        with patch(
            "conductor.fleet.tui.screens.history.build_history_view",
            side_effect=_blocking_build,
        ):
            app = FleetApp()
            async with app.run_test() as pilot:
                await settle(pilot)
                await pilot.press("h")
                await pilot.pause()

                # Assert the whole pre-load frame, not just that a Static
                # exists: a freshly-mounted Static defaults to display=True,
                # so checking only that would pass against a screen which
                # never touched it (issue #446 review).
                loading = app.screen.query_one("#history-loading", Static)
                assert loading.display is True
                assert "Loading" in str(loading.render())
                assert app.screen.query_one(DataTable).display is False
                assert app.screen.query_one("#history-empty-state", Static).display is False

                release.set()
                await settle(pilot)

                assert loading.display is False
                assert app.screen.query_one(revealed_id, Static | DataTable).display is True

    async def test_a_failed_build_is_not_reported_as_no_history(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        """Degrading a read failure into the empty state makes a positive
        claim of absence -- and because this screen loads once, with no
        poll to self-heal, that claim is permanent and the operator stops
        looking (issue #446 review)."""
        with patch(
            "conductor.fleet.tui.screens.history.build_history_view",
            side_effect=OSError("unreadable"),
        ):
            app = FleetApp()
            async with app.run_test() as pilot:
                await settle(pilot)
                await pilot.press("h")
                await settle(pilot)

                assert app.is_running
                assert app.screen.query_one("#history-empty-state", Static).display is False
                loading = app.screen.query_one("#history-loading", Static)
                assert loading.display is True
                assert "Could not read run history" in str(loading.render())

    async def test_a_render_failure_does_not_exit_the_app(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        """``@work`` defaults to ``exit_on_error``, so an unguarded render
        exception here would take the whole TUI down -- while the identical
        bug on the two polled screens is only a logged warning."""
        with patch.object(HistoryScreen, "_render_history", side_effect=RuntimeError("render bug")):
            app = FleetApp()
            async with app.run_test() as pilot:
                await settle(pilot)
                await pilot.press("h")
                await settle(pilot)

                assert app.is_running


# ---------------------------------------------------------------------------
# Resume from a correlated checkpoint (issue #460)
# ---------------------------------------------------------------------------


class TestHistoryResume:
    async def test_matched_row_offers_resume(
        self, fleet_env: Path, event_log_dir: Path, resume_workflow_file: Path
    ) -> None:
        log_path = _write_log(
            event_log_dir,
            name="resumable-workflow",
            run_id="aaaa1111",
            lines=[_event("workflow_started", {"name": "resumable-workflow"}, ts=1000.0)],
        )
        _write_checkpoint(resume_workflow_file, event_log_path=str(log_path), run_id="aaaa1111")

        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)
            table = app.screen.query_one(DataTable)
            table.move_cursor(row=0)

            assert app.screen.check_action("resume", ()) is True

    async def test_unmatched_row_hides_resume(self, fleet_env: Path, event_log_dir: Path) -> None:
        _write_log(
            event_log_dir,
            name="no-checkpoint-workflow",
            run_id="bbbb1111",
            lines=[_event("workflow_started", {"name": "no-checkpoint-workflow"}, ts=1000.0)],
        )

        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)
            table = app.screen.query_one(DataTable)
            table.move_cursor(row=0)

            assert app.screen.check_action("resume", ()) is False

    async def test_explicit_terminate_failure_with_no_checkpoint_hides_resume(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        """A ``status: failed`` terminate step writes no checkpoint by
        design -- gating must fall out of "no checkpoint correlates",
        never a special-cased read of ``is_explicit``/``outcome``."""
        _write_log(
            event_log_dir,
            name="terminated-workflow",
            run_id="cccc1111",
            lines=[
                _event("workflow_started", {"name": "terminated-workflow"}, ts=1000.0),
                _event(
                    "workflow_failed",
                    {"error_type": "WorkflowTerminated", "is_explicit": True},
                    ts=1001.0,
                ),
            ],
        )

        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)
            table = app.screen.query_one(DataTable)
            table.move_cursor(row=0)

            assert app.screen.check_action("resume", ()) is False

    async def test_missing_workflow_path_hides_resume(
        self, fleet_env: Path, event_log_dir: Path, tmp_path: Path
    ) -> None:
        log_path = _write_log(
            event_log_dir,
            name="gone-workflow",
            run_id="dddd1111",
            lines=[_event("workflow_started", {"name": "gone-workflow"}, ts=1000.0)],
        )
        missing_workflow = tmp_path / "gone.yaml"  # never written
        _write_checkpoint(missing_workflow, event_log_path=str(log_path), run_id="dddd1111")

        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)
            table = app.screen.query_one(DataTable)
            table.move_cursor(row=0)

            assert app.screen.check_action("resume", ()) is False

    async def test_completed_row_with_checkpoint_offers_resume(
        self, fleet_env: Path, event_log_dir: Path, resume_workflow_file: Path
    ) -> None:
        """Q2 regression guard: gating is checkpoint-driven only. A
        ``completed`` row must offer Resume exactly like any other outcome
        when a checkpoint correlates to it -- no outcome special-case."""
        log_path = _write_log(
            event_log_dir,
            name="resumable-workflow",
            run_id="eeee1111",
            lines=[
                _event("workflow_started", {"name": "resumable-workflow"}, ts=1000.0),
                _event("workflow_completed", {"elapsed": 1.0}, ts=1001.0),
            ],
        )
        _write_checkpoint(resume_workflow_file, event_log_path=str(log_path), run_id="eeee1111")

        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)
            table = app.screen.query_one(DataTable)
            table.move_cursor(row=0)

            assert app.screen.check_action("resume", ()) is True

    async def test_unknown_row_with_periodic_checkpoint_offers_resume(
        self, fleet_env: Path, event_log_dir: Path, resume_workflow_file: Path
    ) -> None:
        log_path = _write_log(
            event_log_dir,
            name="resumable-workflow",
            run_id="ffff1111",
            lines=[_event("workflow_started", {"name": "resumable-workflow"}, ts=1000.0)],
        )
        _write_checkpoint(
            resume_workflow_file,
            event_log_path=str(log_path),
            run_id="ffff1111",
            trigger="periodic",
        )

        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)
            table = app.screen.query_one(DataTable)
            table.move_cursor(row=0)

            assert app.screen.check_action("resume", ()) is True

    async def test_pressing_r_launches_resume_and_returns_to_runs(
        self, fleet_env: Path, event_log_dir: Path, resume_workflow_file: Path
    ) -> None:
        log_path = _write_log(
            event_log_dir,
            name="resumable-workflow",
            run_id="00001111",
            lines=[_event("workflow_started", {"name": "resumable-workflow"}, ts=1000.0)],
        )
        cp_path = _write_checkpoint(
            resume_workflow_file, event_log_path=str(log_path), run_id="00001111"
        )

        launch = BackgroundLaunch(
            url="http://127.0.0.1:8080",
            stderr_log=event_log_dir / "00001111.bg.stderr.log",
            stdout_log=event_log_dir / "00001111.bg.stdout.log",
            run_id="00001111",
        )
        fake_launch = Mock(return_value=launch)

        app = FleetApp()
        async with app.run_test() as pilot:
            with patch("conductor.cli.bg_runner.launch_background_resume", fake_launch):
                await _goto_history(pilot)
                table = app.screen.query_one(DataTable)
                table.move_cursor(row=0)

                await pilot.press("r")
                await settle(pilot)

            assert isinstance(app.screen, RunsScreen)

        fake_launch.assert_called_once()
        _args, kwargs = fake_launch.call_args
        assert kwargs["workflow_path"] is None
        assert kwargs["checkpoint_path"] == cp_path

    async def test_oci_row_resumes_the_recorded_checkpoint_after_tag_moves(
        self, event_log_dir: Path
    ) -> None:
        # Requirement: History launches --from the selected OCI checkpoint, not a mutable tag.
        from tests.oci_handoff_fixture import publish_artifact, save_checkpoint

        a = publish_artifact("history-a").select()
        log_path = _write_log(
            event_log_dir, lines=[_event("workflow_started", {"name": "history-a"})]
        )
        checkpoint = save_checkpoint(a, log_path, "deadbeef")
        publish_artifact("newer-b").select()
        a.store_path.rename(a.store_path.with_name("relocated"))
        launch = BackgroundLaunch(
            url="http://127.0.0.1:8080",
            stderr_log=event_log_dir / "deadbeef.stderr.log",
            stdout_log=event_log_dir / "deadbeef.stdout.log",
            run_id="deadbeef",
        )
        with patch("conductor.cli.bg_runner.launch_background_resume", return_value=launch) as fork:
            async with FleetApp().run_test() as pilot:
                await _goto_history(pilot)
                pilot.app.screen.query_one(DataTable).move_cursor(row=0)
                await pilot.press("r")
                await settle(pilot)
                assert isinstance(pilot.app.screen, RunsScreen)

        assert fork.call_args.kwargs["checkpoint_path"] == checkpoint
        assert fork.call_args.kwargs["workflow_path"] is None
        assert fork.call_args.kwargs["oci_identity"] == a.identity

    async def test_pressing_r_forwards_app_launch_dir_as_cwd(
        self, fleet_env: Path, event_log_dir: Path, resume_workflow_file: Path
    ) -> None:
        """Blocking finding 1 (issue #477 review): ``launch_resume``'s
        ``cwd`` parameter is only useful if the History screen actually
        supplies it -- assert the app's current ``launch_dir`` reaches the
        detached child's spawn call."""
        log_path = _write_log(
            event_log_dir,
            name="resumable-workflow",
            run_id="00002222",
            lines=[_event("workflow_started", {"name": "resumable-workflow"}, ts=1000.0)],
        )
        _write_checkpoint(resume_workflow_file, event_log_path=str(log_path), run_id="00002222")

        launch = BackgroundLaunch(
            url="http://127.0.0.1:8080",
            stderr_log=event_log_dir / "00002222.bg.stderr.log",
            stdout_log=event_log_dir / "00002222.bg.stdout.log",
            run_id="00002222",
        )
        fake_launch = Mock(return_value=launch)
        launch_dir = resume_workflow_file.parent

        app = FleetApp()
        async with app.run_test() as pilot:
            with patch("conductor.cli.bg_runner.launch_background_resume", fake_launch):
                app.set_launch_dir(launch_dir)
                await _goto_history(pilot)
                table = app.screen.query_one(DataTable)
                table.move_cursor(row=0)

                await pilot.press("r")
                await settle(pilot)

        fake_launch.assert_called_once()
        _args, kwargs = fake_launch.call_args
        assert kwargs["cwd"] == launch_dir

    async def test_pressing_r_resumes_the_highlighted_rows_checkpoint(
        self, fleet_env: Path, event_log_dir: Path, resume_workflow_file: Path
    ) -> None:
        """Blocking finding 4 (issue #460 review): every existing resume
        test wrote exactly one row, so ``move_cursor(row=0)`` was a no-op
        and nothing verified that ``r`` resumes the *highlighted* row
        rather than always the first one. Two mutation probes confirmed
        the gap: replacing ``_selected_entry`` with a version that ignores
        the cursor, and deleting ``on_data_table_row_highlighted``
        entirely, both left the full suite green."""

        log_path_a = _write_log(
            event_log_dir,
            name="wf-a",
            run_id="aaaa0001",
            lines=[_event("workflow_started", {"name": "wf-a"}, ts=1000.0)],
        )
        log_path_b = _write_log(
            event_log_dir,
            name="wf-b",
            run_id="bbbb0002",
            lines=[_event("workflow_started", {"name": "wf-b"}, ts=1000.0)],
        )
        # `build_history_entries` sorts newest-mtime-first -- pin the order
        # explicitly rather than relying on write-call timing, which is a
        # sub-millisecond race on a fast filesystem.
        now = time.time()
        os.utime(log_path_a, (now - 10, now - 10))
        os.utime(log_path_b, (now, now))
        # Row 0 is therefore wf-b (newer), row 1 is wf-a (older).

        cp_a = _write_checkpoint(
            resume_workflow_file, event_log_path=str(log_path_a), run_id="aaaa0001"
        )
        cp_b = _write_checkpoint(
            resume_workflow_file, event_log_path=str(log_path_b), run_id="bbbb0002"
        )

        launch = BackgroundLaunch(
            url="http://127.0.0.1:8080",
            stderr_log=event_log_dir / "resumed.bg.stderr.log",
            stdout_log=event_log_dir / "resumed.bg.stdout.log",
            run_id="resumed",
        )
        fake_launch = Mock(return_value=launch)

        app = FleetApp()
        async with app.run_test() as pilot:
            with patch("conductor.cli.bg_runner.launch_background_resume", fake_launch):
                await _goto_history(pilot)
                table = app.screen.query_one(DataTable)
                table.move_cursor(row=1)

                await pilot.press("r")
                await settle(pilot)

        fake_launch.assert_called_once()
        _args, kwargs = fake_launch.call_args
        assert kwargs["checkpoint_path"] == cp_a
        assert kwargs["checkpoint_path"] != cp_b

    async def test_pressing_r_resumes_row_zero_when_highlighted(
        self, fleet_env: Path, event_log_dir: Path, resume_workflow_file: Path
    ) -> None:
        """Mirror of the above with the cursor left on row 0, so a naive
        "always resume the first displayed entry" implementation can't pass
        both."""

        log_path_a = _write_log(
            event_log_dir,
            name="wf-a",
            run_id="aaaa0003",
            lines=[_event("workflow_started", {"name": "wf-a"}, ts=1000.0)],
        )
        log_path_b = _write_log(
            event_log_dir,
            name="wf-b",
            run_id="bbbb0004",
            lines=[_event("workflow_started", {"name": "wf-b"}, ts=1000.0)],
        )
        now = time.time()
        os.utime(log_path_a, (now - 10, now - 10))
        os.utime(log_path_b, (now, now))
        # Row 0 is wf-b (newer), row 1 is wf-a (older).

        cp_a = _write_checkpoint(
            resume_workflow_file, event_log_path=str(log_path_a), run_id="aaaa0003"
        )
        cp_b = _write_checkpoint(
            resume_workflow_file, event_log_path=str(log_path_b), run_id="bbbb0004"
        )

        launch = BackgroundLaunch(
            url="http://127.0.0.1:8080",
            stderr_log=event_log_dir / "resumed.bg.stderr.log",
            stdout_log=event_log_dir / "resumed.bg.stdout.log",
            run_id="resumed",
        )
        fake_launch = Mock(return_value=launch)

        app = FleetApp()
        async with app.run_test() as pilot:
            with patch("conductor.cli.bg_runner.launch_background_resume", fake_launch):
                await _goto_history(pilot)
                table = app.screen.query_one(DataTable)
                table.move_cursor(row=0)

                await pilot.press("r")
                await settle(pilot)

        fake_launch.assert_called_once()
        _args, kwargs = fake_launch.call_args
        assert kwargs["checkpoint_path"] == cp_b
        assert kwargs["checkpoint_path"] != cp_a

    async def test_pressing_r_on_a_row_without_a_checkpoint_launches_nothing(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        """The three existing "hides resume" tests only assert
        ``check_action``'s return value, never that the key is actually
        inert -- so they'd all pass even if the binding fired regardless.
        Drive the real key here and assert nothing was launched."""
        _write_log(
            event_log_dir,
            name="no-checkpoint-workflow",
            run_id="cccc0005",
            lines=[_event("workflow_started", {"name": "no-checkpoint-workflow"}, ts=1000.0)],
        )

        fake_launch = Mock()

        app = FleetApp()
        async with app.run_test() as pilot:
            with patch("conductor.cli.bg_runner.launch_background_resume", fake_launch):
                await _goto_history(pilot)
                table = app.screen.query_one(DataTable)
                table.move_cursor(row=0)

                await pilot.press("r")
                await settle(pilot)

            assert isinstance(app.screen, HistoryScreen)

        fake_launch.assert_not_called()

    async def test_cursor_movement_flips_the_resume_gate(
        self, fleet_env: Path, event_log_dir: Path, resume_workflow_file: Path
    ) -> None:
        """Drive real cursor movement (not ``move_cursor`` directly) between
        a resumable row and a non-resumable one, and assert the footer gate
        actually flips -- covering ``on_data_table_row_highlighted``, which
        a mutation probe showed was otherwise dead code as far as the suite
        was concerned."""

        log_path_resumable = _write_log(
            event_log_dir,
            name="resumable-workflow",
            run_id="dddd0006",
            lines=[_event("workflow_started", {"name": "resumable-workflow"}, ts=1000.0)],
        )
        log_path_bare = _write_log(
            event_log_dir,
            name="no-checkpoint-workflow",
            run_id="eeee0007",
            lines=[_event("workflow_started", {"name": "no-checkpoint-workflow"}, ts=1000.0)],
        )
        now = time.time()
        os.utime(log_path_bare, (now, now))
        os.utime(log_path_resumable, (now - 10, now - 10))
        # Row 0 is the bare (non-resumable) log, row 1 is the resumable one.
        _write_checkpoint(
            resume_workflow_file, event_log_path=str(log_path_resumable), run_id="dddd0006"
        )

        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)
            table = app.screen.query_one(DataTable)
            table.move_cursor(row=0)
            await settle(pilot)

            assert app.screen.check_action("resume", ()) is False

            await pilot.press("down")
            await settle(pilot)

            assert app.screen.check_action("resume", ()) is True

    async def test_run_record_not_written_shows_warning_notification(
        self, fleet_env: Path, event_log_dir: Path, resume_workflow_file: Path
    ) -> None:
        """Issue #435: a resume that succeeded but could not confirm its own
        discovery record must warn -- a real ``BackgroundLaunch`` is
        required since a ``Mock(...)`` would leave ``run_record_written``
        an auto-created truthy attribute (mirrors
        ``test_tui_new_run.py``'s identical case)."""
        log_path = _write_log(
            event_log_dir,
            name="resumable-workflow",
            run_id="00002222",
            lines=[_event("workflow_started", {"name": "resumable-workflow"}, ts=1000.0)],
        )
        _write_checkpoint(resume_workflow_file, event_log_path=str(log_path), run_id="00002222")

        launch = BackgroundLaunch(
            url="http://127.0.0.1:8080",
            stderr_log=event_log_dir / "00002222.bg.stderr.log",
            stdout_log=event_log_dir / "00002222.bg.stdout.log",
            run_id="00002222",
            run_record_written=False,
        )

        notifications: list[tuple[str, str]] = []

        app = FleetApp()
        async with app.run_test() as pilot:
            original_notify = app.notify

            def _capture(message, **kwargs):
                notifications.append((message, str(kwargs.get("severity", "information"))))
                original_notify(message, **kwargs)

            with (
                patch(
                    "conductor.cli.bg_runner.launch_background_resume",
                    Mock(return_value=launch),
                ),
                patch.object(app, "notify", _capture),
            ):
                await _goto_history(pilot)
                table = app.screen.query_one(DataTable)
                table.move_cursor(row=0)

                await pilot.press("r")
                await settle(pilot)

            assert isinstance(app.screen, RunsScreen)

        warnings = [message for message, severity in notifications if severity == "warning"]
        assert any("could not register itself for discovery" in m for m in warnings), notifications

    async def test_resume_that_already_completed_reports_no_url(
        self, fleet_env: Path, event_log_dir: Path, resume_workflow_file: Path
    ) -> None:
        """Blocking finding 2 (issue #460 review): this action previously
        reported ``Resumed: {launch.url}`` unconditionally, in direct
        violation of ``BackgroundLaunch.still_running``'s documented
        contract (issue #410) -- a real ``BackgroundLaunch`` is required
        since a ``Mock(...)`` would leave ``still_running`` an
        auto-created truthy attribute and this branch unreachable."""
        log_path = _write_log(
            event_log_dir,
            name="resumable-workflow",
            run_id="00007777",
            lines=[_event("workflow_started", {"name": "resumable-workflow"}, ts=1000.0)],
        )
        _write_checkpoint(resume_workflow_file, event_log_path=str(log_path), run_id="00007777")

        launch = BackgroundLaunch(
            url="http://127.0.0.1:8080",
            stderr_log=event_log_dir / "00007777.bg.stderr.log",
            stdout_log=event_log_dir / "00007777.bg.stdout.log",
            run_id="00007777",
            still_running=False,
        )

        notifications: list[tuple[str, str]] = []

        app = FleetApp()
        async with app.run_test() as pilot:
            original_notify = app.notify

            def _capture(message, **kwargs):
                notifications.append((message, str(kwargs.get("severity", "information"))))
                original_notify(message, **kwargs)

            with (
                patch(
                    "conductor.cli.bg_runner.launch_background_resume",
                    Mock(return_value=launch),
                ),
                patch.object(app, "notify", _capture),
            ):
                await _goto_history(pilot)
                table = app.screen.query_one(DataTable)
                table.move_cursor(row=0)

                await pilot.press("r")
                await settle(pilot)

            assert isinstance(app.screen, RunsScreen)

        messages = [message for message, _severity in notifications]
        assert not any(launch.url in m for m in messages), notifications
        assert any("completed" in m.lower() for m in messages), notifications

    async def test_resume_not_yet_started_shows_initializing_warning(
        self, fleet_env: Path, event_log_dir: Path, resume_workflow_file: Path
    ) -> None:
        """The other half of the CLI's three-way branch: ``workflow_started
        =False`` (process still alive) must warn about initialization,
        distinct from the ``run_record_written`` warning above."""
        log_path = _write_log(
            event_log_dir,
            name="resumable-workflow",
            run_id="00008888",
            lines=[_event("workflow_started", {"name": "resumable-workflow"}, ts=1000.0)],
        )
        _write_checkpoint(resume_workflow_file, event_log_path=str(log_path), run_id="00008888")

        launch = BackgroundLaunch(
            url="http://127.0.0.1:8080",
            stderr_log=event_log_dir / "00008888.bg.stderr.log",
            stdout_log=event_log_dir / "00008888.bg.stdout.log",
            run_id="00008888",
            workflow_started=False,
        )

        notifications: list[tuple[str, str]] = []

        app = FleetApp()
        async with app.run_test() as pilot:
            original_notify = app.notify

            def _capture(message, **kwargs):
                notifications.append((message, str(kwargs.get("severity", "information"))))
                original_notify(message, **kwargs)

            with (
                patch(
                    "conductor.cli.bg_runner.launch_background_resume",
                    Mock(return_value=launch),
                ),
                patch.object(app, "notify", _capture),
            ):
                await _goto_history(pilot)
                table = app.screen.query_one(DataTable)
                table.move_cursor(row=0)

                await pilot.press("r")
                await settle(pilot)

            assert isinstance(app.screen, RunsScreen)

        warnings = [message for message, severity in notifications if severity == "warning"]
        assert any("initializ" in m.lower() for m in warnings), notifications

    async def test_launch_error_surfaces_as_notification_without_navigating(
        self, fleet_env: Path, event_log_dir: Path, resume_workflow_file: Path
    ) -> None:
        log_path = _write_log(
            event_log_dir,
            name="resumable-workflow",
            run_id="00003333",
            lines=[_event("workflow_started", {"name": "resumable-workflow"}, ts=1000.0)],
        )
        _write_checkpoint(resume_workflow_file, event_log_path=str(log_path), run_id="00003333")

        app = FleetApp()
        async with app.run_test() as pilot:
            with patch(
                "conductor.cli.bg_runner.launch_background_resume",
                side_effect=RuntimeError("boom"),
            ):
                await _goto_history(pilot)
                table = app.screen.query_one(DataTable)
                table.move_cursor(row=0)

                with patch.object(HistoryScreen, "notify") as mock_notify:
                    await pilot.press("r")
                    await settle(pilot)

            assert app.is_running
            assert isinstance(app.screen, HistoryScreen)

        severities = [call.kwargs.get("severity") for call in mock_notify.call_args_list]
        assert "error" in severities

    async def test_correlate_checkpoints_runs_off_the_main_thread(
        self, fleet_env: Path, event_log_dir: Path, resume_workflow_file: Path
    ) -> None:
        log_path = _write_log(
            event_log_dir,
            name="resumable-workflow",
            run_id="00004444",
            lines=[_event("workflow_started", {"name": "resumable-workflow"}, ts=1000.0)],
        )
        _write_checkpoint(resume_workflow_file, event_log_path=str(log_path), run_id="00004444")

        seen_main_thread: list[bool] = []

        from conductor.fleet.resume import correlate_checkpoints

        def _tracking_correlate(entries):
            seen_main_thread.append(threading.current_thread() is threading.main_thread())
            return correlate_checkpoints(entries)

        with patch(
            "conductor.fleet.tui.screens.history.correlate_checkpoints",
            side_effect=_tracking_correlate,
        ):
            app = FleetApp()
            async with app.run_test() as pilot:
                await _goto_history(pilot)

        assert seen_main_thread == [False]

    async def test_correlate_checkpoints_failure_still_renders_rows_and_warns(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        _write_log(
            event_log_dir,
            name="resumable-workflow",
            run_id="00005555",
            lines=[_event("workflow_started", {"name": "resumable-workflow"}, ts=1000.0)],
        )

        with patch(
            "conductor.fleet.tui.screens.history.correlate_checkpoints",
            side_effect=OSError("checkpoints unreadable"),
        ):
            app = FleetApp()
            async with app.run_test() as pilot:
                await _goto_history(pilot)

                table = app.screen.query_one(DataTable)
                assert table.display is True
                assert table.row_count == 1
                assert app.screen.check_action("resume", ()) is False

    async def test_second_r_while_resuming_does_not_launch_twice(
        self, fleet_env: Path, event_log_dir: Path, resume_workflow_file: Path
    ) -> None:
        log_path = _write_log(
            event_log_dir,
            name="resumable-workflow",
            run_id="00006666",
            lines=[_event("workflow_started", {"name": "resumable-workflow"}, ts=1000.0)],
        )
        _write_checkpoint(resume_workflow_file, event_log_path=str(log_path), run_id="00006666")

        call_count = 0
        release_launch = threading.Event()

        def _blocking_launch_background_resume(**kwargs):
            nonlocal call_count
            call_count += 1
            release_launch.wait(timeout=2)
            return BackgroundLaunch(
                url="http://127.0.0.1:8080",
                stderr_log=event_log_dir / "00006666.bg.stderr.log",
                stdout_log=event_log_dir / "00006666.bg.stdout.log",
                run_id="00006666",
            )

        app = FleetApp()
        async with app.run_test() as pilot:
            with patch(
                "conductor.cli.bg_runner.launch_background_resume",
                _blocking_launch_background_resume,
            ):
                await _goto_history(pilot)
                table = app.screen.query_one(DataTable)
                table.move_cursor(row=0)

                await pilot.press("r")
                # Not `settle`: the launch worker is genuinely blocked on
                # `release_launch`, so this must observe the in-flight
                # state rather than wait it out (see the test caution in
                # docs/development/fleet-tui.md about `settle` deadlocking on
                # a suspended worker).
                await pilot.pause()

                assert app.screen._resuming is True

                await pilot.press("r")
                await pilot.pause()

                release_launch.set()
                await pilot.pause(0.3)

        assert call_count == 1


# ---------------------------------------------------------------------------
# `enter` footer advertisement (issue #459)
# ---------------------------------------------------------------------------


class TestReplayCommandFooter:
    """`enter` must both surface the replay command *and* actually appear
    in the footer -- `DataTable` binds `enter` itself (`show=False`), so
    without `priority=True` the screen's own binding is shadowed and the
    key silently vanishes from the footer while it still works (see
    `runs.py`'s identical `Detail` binding, which this mirrors)."""

    async def test_replay_cmd_binding_survives_datatables_own_enter(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        _write_log(
            event_log_dir,
            name="completed-wf",
            run_id="00000001",
            lines=[
                _event("workflow_started", {"name": "completed-wf"}, ts=1000.0),
                _event("workflow_completed", {"elapsed": 42.0}, ts=1042.0),
            ],
        )

        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)

            shown = [
                ab.binding.description
                for ab in app.screen.active_bindings.values()
                if ab.binding.show and ab.enabled
            ]
            assert "Replay cmd" in shown

    async def test_enter_notifies_exactly_once(self, fleet_env: Path, event_log_dir: Path) -> None:
        """`enter` is bound twice over -- `DataTable`'s own hidden binding
        and the screen's visible one -- so prove the two paths stay
        mutually exclusive and don't double-notify."""
        log_path = _write_log(
            event_log_dir,
            name="completed-wf",
            run_id="00000001",
            lines=[
                _event("workflow_started", {"name": "completed-wf"}, ts=1000.0),
                _event("workflow_completed", {"elapsed": 42.0}, ts=1042.0),
            ],
        )

        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)

            table = app.screen.query_one(DataTable)
            table.move_cursor(row=0)
            with patch.object(HistoryScreen, "notify") as mock_notify:
                await pilot.press("enter")
                await settle(pilot)

        mock_notify.assert_called_once()
        message = mock_notify.call_args.args[0]
        assert "conductor replay" in message
        assert str(log_path) in message

    async def test_hidden_and_harmless_with_no_history(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        """With no run history at all, the table is empty, so `enter` must
        not be advertised -- and pressing it anyway must not crash the app."""
        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)

            table = app.screen.query_one(DataTable)
            assert table.row_count == 0
            assert app.screen.check_action("show_replay_command", ()) is False
            shown = [
                ab.binding.description
                for ab in app.screen.active_bindings.values()
                if ab.binding.show and ab.enabled
            ]
            assert "Replay cmd" not in shown

            with patch.object(HistoryScreen, "notify") as mock_notify:
                await pilot.press("enter")
                await settle(pilot)

            mock_notify.assert_not_called()
            assert app.is_running

    async def test_mouse_click_still_notifies(self, fleet_env: Path, event_log_dir: Path) -> None:
        """A mouse click posts `RowSelected` directly (rather than going
        through the `priority` screen binding), so this exercises
        `on_data_table_row_selected` -- the other of the two paths that
        must both funnel into the same notification."""
        log_path = _write_log(
            event_log_dir,
            name="completed-wf",
            run_id="00000001",
            lines=[
                _event("workflow_started", {"name": "completed-wf"}, ts=1000.0),
                _event("workflow_completed", {"elapsed": 42.0}, ts=1042.0),
            ],
        )

        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)

            table = app.screen.query_one(DataTable)
            table.move_cursor(row=0)
            row_key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key
            with patch.object(HistoryScreen, "notify") as mock_notify:
                app.screen.post_message(DataTable.RowSelected(table, 0, row_key))
                await settle(pilot)

        mock_notify.assert_called_once()
        message = mock_notify.call_args.args[0]
        assert "conductor replay" in message
        assert str(log_path) in message


# ---------------------------------------------------------------------------
# Outcome detail surfaced on row selection (E4-T5)
# ---------------------------------------------------------------------------


class TestHistoryOutcomeDetail:
    """The design says this screen "currently cannot show" a failed run's
    error message or a completed run's rendered output -- E4-T5 surfaces
    both where a row selection can reach them, without adding a sixth
    column to the table."""

    async def test_selecting_a_failed_row_surfaces_the_error_message(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        _write_log(
            event_log_dir,
            name="failed-wf",
            run_id="00000002",
            lines=[
                _event("workflow_started", {"name": "failed-wf"}, ts=2000.0),
                _event("workflow_failed", {"error_type": "ValueError"}, ts=2010.0),
            ],
        )
        _write_terminal_record(
            "00000002",
            status="failed",
            workflow="/tmp/failed-wf.yaml",
            error_type="ValueError",
            error_message="something went wrong",
        )

        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)
            table = app.screen.query_one(DataTable)
            table.move_cursor(row=0)
            with patch.object(HistoryScreen, "notify") as mock_notify:
                await pilot.press("enter")
                await pilot.pause()

        mock_notify.assert_called_once()
        message = mock_notify.call_args.args[0]
        assert "ValueError" in message
        assert "something went wrong" in message
        # The replay hint must still be present alongside the new detail.
        assert "conductor replay" in message

    async def test_selecting_a_completed_row_surfaces_the_output(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        _write_log(
            event_log_dir,
            name="completed-wf",
            run_id="00000001",
            lines=[
                _event("workflow_started", {"name": "completed-wf"}, ts=1000.0),
                _event("workflow_completed", {"elapsed": 42.0}, ts=1042.0),
            ],
        )
        _write_terminal_record(
            "00000001",
            status="success",
            workflow="/tmp/completed-wf.yaml",
            output={"answer": "42"},
        )

        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)
            table = app.screen.query_one(DataTable)
            table.move_cursor(row=0)
            with patch.object(HistoryScreen, "notify") as mock_notify:
                await pilot.press("enter")
                await pilot.pause()

        mock_notify.assert_called_once()
        message = mock_notify.call_args.args[0]
        assert "42" in message
        assert "conductor replay" in message

    async def test_a_row_with_no_terminal_record_still_offers_replay_only(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        """No matching terminal record (e.g. a pre-upgrade run) must not
        crash the row-selection handler -- it just falls back to the
        replay-only notification."""
        _write_log(
            event_log_dir,
            name="no-record-wf",
            run_id="00000003",
            lines=[
                _event("workflow_started", {"name": "no-record-wf"}, ts=3000.0),
                _event("workflow_completed", {"elapsed": 1.0}, ts=3001.0),
            ],
        )

        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)
            table = app.screen.query_one(DataTable)
            table.move_cursor(row=0)
            with patch.object(HistoryScreen, "notify") as mock_notify:
                await pilot.press("enter")
                await pilot.pause()

        mock_notify.assert_called_once()
        message = mock_notify.call_args.args[0]
        assert "conductor replay" in message

    async def test_the_five_columns_are_unchanged(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        """The table itself must stay exactly as wide as before -- the new
        detail is reachable only via row selection, not a sixth column."""
        _write_log(
            event_log_dir,
            name="completed-wf",
            run_id="00000001",
            lines=[
                _event("workflow_started", {"name": "completed-wf"}, ts=1000.0),
                _event("workflow_completed", {"elapsed": 42.0}, ts=1042.0),
            ],
        )
        _write_terminal_record("00000001", status="success", output={"answer": "42"})

        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)
            table = app.screen.query_one(DataTable)

        assert len(table.columns) == 5


# ---------------------------------------------------------------------------
# Billing provenance labels: the History screen's compact chip and its Enter-notification
# expansion, driven by the same HistoryEntry.billing aggregate.
# ---------------------------------------------------------------------------


def _completed_event(
    etype: str = "agent_completed",
    name: str = "a",
    *,
    mode: object = "subscription",
    tokens: object = 100,
    cost: object = 0.05,
) -> str:
    """A completion event; ``mode=...`` omits ``billing_mode`` (a legacy log, predating
    this field)."""
    data: dict[str, Any] = {"agent_name": name}
    if tokens is not ...:
        data["tokens"] = tokens
    if cost is not ...:
        data["cost_usd"] = cost
    if mode is not ...:
        data["billing_mode"] = mode
    return _event(etype, data)


def _seed_history_run(root: Path, lines: list[str], *, run_id: str = "00000001") -> Path:
    return _write_log(
        root,
        name="billed-wf",
        run_id=run_id,
        lines=[
            _event("workflow_started", {"name": "billed-wf"}, ts=1000.0),
            *lines,
            _event("workflow_completed", {"elapsed": 42.0}, ts=1042.0),
        ],
    )


async def _history_cost_cell(app: FleetApp, pilot: Any) -> str:
    await _goto_history(pilot)
    return str(app.screen.query_one(DataTable).get_row_at(0)[4])


class TestHistoryBillingLabels:
    """The Cost cell (column 4) carries the compact label of History's own scan."""

    @pytest.mark.parametrize(
        ("lines", "expected"),
        [
            ([_completed_event(mode=...)], "~$0.05"),  # legacy log: byte-identical
            ([_completed_event(mode="metered_api")], "~$0.05"),
            ([_completed_event(mode="subscription")], "~$0.05 est."),
            ([_completed_event(mode="unknown")], "~$0.05 src?"),
            (
                [
                    _completed_event(mode="subscription", cost=0.03),
                    _completed_event(
                        "parallel_agent_completed", "b", mode="metered_api", cost=0.02
                    ),
                ],
                "~$0.05 mixed",
            ),
        ],
        ids=["legacy", "metered", "subscription", "unknown", "mixed"],
    )
    async def test_cost_cell_for_each_billing_state(
        self, fleet_env: Path, event_log_dir: Path, lines: list[str], expected: str
    ) -> None:
        _seed_history_run(event_log_dir, lines)
        app = FleetApp()
        async with app.run_test() as pilot:
            assert await _history_cost_cell(app, pilot) == expected

    async def test_cost_cell_agent_completed_only_log(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        _seed_history_run(event_log_dir, [_completed_event("agent_completed")])
        app = FleetApp()
        async with app.run_test() as pilot:
            assert await _history_cost_cell(app, pilot) == "~$0.05 est."

    async def test_cost_cell_parallel_only_log(self, fleet_env: Path, event_log_dir: Path) -> None:
        _seed_history_run(event_log_dir, [_completed_event("parallel_agent_completed")])
        app = FleetApp()
        async with app.run_test() as pilot:
            assert await _history_cost_cell(app, pilot) == "~$0.05 est."

    async def test_cost_cell_label_precedes_unpriced_count_and_needs_a_figure(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        _seed_history_run(
            event_log_dir,
            [_completed_event(), _completed_event("agent_completed", "b", cost=None)],
        )
        app = FleetApp()
        async with app.run_test() as pilot:
            assert await _history_cost_cell(app, pilot) == "~$0.05 est. (1 unpriced)"

    async def test_cost_cell_has_no_label_without_a_figure(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        _seed_history_run(event_log_dir, [_completed_event(cost=None)])
        app = FleetApp()
        async with app.run_test() as pilot:
            assert await _history_cost_cell(app, pilot) == "(1 unpriced)"

    async def test_cost_cell_ignores_the_terminal_record(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        """The record's engine-basis ``billing`` must not switch one row's basis (D12)."""
        from conductor.billing import AggregateBilling
        from conductor.fleet.records import TerminalRunRecord, write_terminal_record

        _seed_history_run(event_log_dir, [_completed_event(mode=...)], run_id="00000001")
        write_terminal_record(
            TerminalRunRecord(
                run_id="00000001",
                workflow_path="/tmp/billed-wf.yaml",
                workflow_name="billed-wf",
                started_at="2026-01-01T00:00:00+00:00",
                ended_at="2026-01-01T00:05:00+00:00",
                status="success",
                output={},
                error_type=None,
                error_message=None,
                total_tokens=100,
                total_cost_usd=0.05,
                unpriced_agent_count=0,
                event_log_path="",
                bg_stderr_log=None,
                bg_stdout_log=None,
                billing=AggregateBilling({"subscription": 3}),
            )
        )
        app = FleetApp()
        async with app.run_test() as pilot:
            assert await _history_cost_cell(app, pilot) == "~$0.05"

    async def test_enter_notification_includes_full_label_and_note(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        log_path = _seed_history_run(event_log_dir, [_completed_event(mode="subscription")])
        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)
            app.screen.query_one(DataTable).move_cursor(row=0)
            with patch.object(HistoryScreen, "notify") as mock_notify:
                await pilot.press("enter")
                await settle(pilot)

        mock_notify.assert_called_once()
        message = mock_notify.call_args.args[0]
        assert message == (
            f"Replay with: conductor replay {log_path}\n"
            "Cost basis: API-equivalent estimate\n"
            "Estimated at API rates from token counts; not an invoice or an additional charge."
        )
        assert mock_notify.call_args.kwargs["markup"] is False

    async def test_enter_notification_unchanged_for_legacy_log(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        log_path = _seed_history_run(event_log_dir, [_completed_event(mode=...)])
        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)
            app.screen.query_one(DataTable).move_cursor(row=0)
            with patch.object(HistoryScreen, "notify") as mock_notify:
                await pilot.press("enter")
                await settle(pilot)

        assert mock_notify.call_args.args[0] == f"Replay with: conductor replay {log_path}"

    async def test_enter_notification_names_unknown_without_a_note(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        log_path = _seed_history_run(event_log_dir, [_completed_event(mode="unknown")])
        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)
            app.screen.query_one(DataTable).move_cursor(row=0)
            with patch.object(HistoryScreen, "notify") as mock_notify:
                await pilot.press("enter")
                await settle(pilot)

        assert mock_notify.call_args.args[0] == (
            f"Replay with: conductor replay {log_path}\nCost basis: billing source unknown"
        )


# ---------------------------------------------------------------------------
# Service monitor grouping (issue #704)
# ---------------------------------------------------------------------------


def _pass_lines(monitor: str, *, outcome: str = "workflow_completed") -> list[str]:
    return [
        _event(
            "workflow_started",
            {
                "name": "triage",
                "metadata": {
                    "conductor_service": "true",
                    "conductor_service_monitor": monitor,
                    "conductor_service_spec": "s",
                    "conductor_service_due_at": "2026-12-07T02:00:00-05:00",
                    "conductor_service_missed": "false",
                },
            },
            ts=1000.0,
        ),
        _event(outcome, {"elapsed": 5.0}, ts=1005.0),
    ]


def _seed_monitor(root: Path, passes: int) -> list[Path]:
    import os

    paths = []
    now = time.time()
    for i in range(passes):
        path = _write_log(
            root,
            name="triage",
            run_id=f"pass{i:04d}",
            lines=_pass_lines(
                "nightly", outcome="workflow_failed" if i == 0 else "workflow_completed"
            ),
        )
        os.utime(path, (now - i, now - i))
        paths.append(path)
    return paths


class TestHistoryMonitorGroups:
    @pytest.mark.parametrize("rejection", ["ambiguous", "live", "error"])
    async def test_expansion_removes_rejected_resume_targets(
        self,
        fleet_env: Path,
        event_log_dir: Path,
        resume_workflow_file: Path,
        rejection: str,
    ) -> None:
        latest = _seed_monitor(event_log_dir, 1)[0]
        if rejection == "ambiguous":
            older = _write_log(
                event_log_dir,
                name="duplicate",
                run_id="pass0000",
                lines=_pass_lines("nightly"),
            )
            os.utime(older, (1, 1))
        _write_checkpoint(resume_workflow_file, event_log_path="", run_id="pass0000")
        ordinary = _write_log(
            event_log_dir,
            name="ordinary",
            run_id="ordinary1",
            lines=[_event("workflow_started", {"name": "ordinary"})],
        )
        _write_checkpoint(resume_workflow_file, event_log_path=str(ordinary), run_id="ordinary1")
        live_paths: set[str] = set()
        with patch("conductor.fleet.resume._live_event_log_paths", return_value=live_paths):
            app = FleetApp()
            async with app.run_test() as pilot:
                await _goto_history(pilot)
                screen = app.screen
                assert isinstance(screen, HistoryScreen)
                assert latest in screen._resumable
                if rejection == "live":
                    live_paths.add(str(latest))

                with patch(
                    "conductor.fleet.tui.screens.history.correlate_checkpoints",
                    side_effect=(
                        OSError("unreadable") if rejection == "error" else correlate_checkpoints
                    ),
                ):
                    screen._toggle_group("nightly")
                    await settle(pilot)

                assert latest not in screen._resumable
                assert ordinary in screen._resumable
                table = screen.query_one(DataTable)
                key = next(
                    key for key, entry in screen._displayed_entries.items() if entry.path == latest
                )
                table.move_cursor(row=table.get_row_index(key))
                await pilot.pause()
                assert screen.check_action("resume", ()) is False
                with patch("conductor.fleet.tui.screens.history.launch_resume") as launch:
                    await pilot.press("r")
                    screen.action_resume()
                    await settle(pilot)
                launch.assert_not_called()

    @pytest.mark.parametrize("initial_failure", [False, True])
    async def test_delayed_initial_correlation_cannot_replace_expansion(
        self,
        fleet_env: Path,
        event_log_dir: Path,
        resume_workflow_file: Path,
        initial_failure: bool,
    ) -> None:
        latest, older = _seed_monitor(event_log_dir, 2)
        duplicate = _write_log(
            event_log_dir,
            name="duplicate",
            run_id="pass0000",
            lines=_pass_lines("nightly"),
        )
        os.utime(duplicate, (1, 1))
        _write_checkpoint(resume_workflow_file, event_log_path="", run_id="pass0000")
        _write_checkpoint(resume_workflow_file, event_log_path=str(older), run_id="pass0001")
        ordinary = _write_log(
            event_log_dir,
            name="ordinary",
            run_id="ordinary1",
            lines=[_event("workflow_started", {"name": "ordinary"})],
        )
        _write_checkpoint(resume_workflow_file, event_log_path=str(ordinary), run_id="ordinary1")
        started = threading.Event()
        release = threading.Event()

        def delayed_correlation(entries):
            result = correlate_checkpoints(entries)
            if not started.is_set():
                started.set()
                assert release.wait(timeout=20)
                if initial_failure:
                    raise OSError("unreadable")
            return result

        with patch(
            "conductor.fleet.tui.screens.history.correlate_checkpoints",
            side_effect=delayed_correlation,
        ):
            app = FleetApp()
            async with app.run_test() as pilot:
                try:
                    await settle(pilot)
                    await pilot.press("h")
                    await wait_for(
                        pilot, started.is_set, message="Initial correlation did not start"
                    )
                    screen = app.screen
                    assert isinstance(screen, HistoryScreen)
                    screen._toggle_group("nightly")
                    await wait_for(
                        pilot,
                        lambda: older in screen._resumable,
                        message="Expansion correlation did not finish",
                    )
                    assert latest not in screen._resumable
                finally:
                    release.set()
                await settle(pilot)

                assert latest not in screen._resumable
                assert older in screen._resumable
                assert (ordinary in screen._resumable) is not initial_failure
                table = screen.query_one(DataTable)
                key = next(
                    key for key, entry in screen._displayed_entries.items() if entry.path == latest
                )
                table.move_cursor(row=table.get_row_index(key))
                await pilot.pause()
                assert screen.check_action("resume", ()) is False
                with patch("conductor.fleet.tui.screens.history.launch_resume") as launch:
                    await pilot.press("r")
                    screen.action_resume()
                    await settle(pilot)
                launch.assert_not_called()

    async def test_overlapping_expansions_cannot_restore_a_live_target(
        self, fleet_env: Path, event_log_dir: Path, resume_workflow_file: Path
    ) -> None:
        latest = _seed_monitor(event_log_dir, 1)[0]
        _write_checkpoint(resume_workflow_file, event_log_path=str(latest), run_id="pass0000")
        started = threading.Event()
        release = threading.Event()
        live_paths: set[str] = set()

        def delayed_correlation(entries):
            result = correlate_checkpoints(entries)
            if not started.is_set():
                started.set()
                assert release.wait(timeout=20)
            return result

        with patch("conductor.fleet.resume._live_event_log_paths", return_value=live_paths):
            app = FleetApp()
            async with app.run_test() as pilot:
                await _goto_history(pilot)
                screen = app.screen
                assert isinstance(screen, HistoryScreen)
                assert latest in screen._resumable
                with patch(
                    "conductor.fleet.tui.screens.history.correlate_checkpoints",
                    side_effect=delayed_correlation,
                ) as correlate:
                    try:
                        screen._toggle_group("nightly")
                        await wait_for(
                            pilot, started.is_set, message="Expansion correlation did not start"
                        )
                        assert latest not in screen._resumable
                        screen._toggle_group("nightly")
                        live_paths.add(str(latest))
                        screen._toggle_group("nightly")
                        await wait_for(
                            pilot,
                            lambda: correlate.call_count == 2,
                            message="Second expansion correlation did not start",
                        )
                    finally:
                        release.set()
                    await settle(pilot)

                assert latest not in screen._resumable
                table = screen.query_one(DataTable)
                key = next(iter(screen._displayed_entries))
                table.move_cursor(row=table.get_row_index(key))
                await pilot.pause()
                assert screen.check_action("resume", ()) is False
                with patch("conductor.fleet.tui.screens.history.launch_resume") as launch:
                    await pilot.press("r")
                    screen.action_resume()
                    await settle(pilot)
                launch.assert_not_called()

    async def test_one_row_per_monitor_expands_into_passes(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        _seed_monitor(event_log_dir, 4)
        _write_log(
            event_log_dir,
            name="handrun",
            run_id="ordinary1",
            lines=[_event("workflow_started", {"name": "handrun"}, ts=1.0)],
        )
        app = FleetApp()
        async with app.run_test() as pilot:
            await _goto_history(pilot)
            screen = app.screen
            assert isinstance(screen, HistoryScreen)
            table = screen.query_one(DataTable)
            assert table.row_count == 2
            group_row = table.get_row_at(table.get_row_index("group:nightly"))
            assert "nightly" in str(group_row[0]) and "4 passes" in str(group_row[0])
            assert "failed" in str(group_row[1]).lower()

            table.move_cursor(row=table.get_row_index("group:nightly"))
            await pilot.pause()
            assert screen.check_action("resume", ()) is False
            with patch.object(screen, "notify") as notify:
                await pilot.press("enter")
                await settle(pilot)
            # Expanding is not a replay notification.
            assert not any("Replay" in str(c.args[0]) for c in notify.call_args_list)
            assert table.row_count == 6
            pass_keys = [k for k in screen._displayed_entries if "-nightly-pass-" in k]
            assert len(pass_keys) == 4

            table.move_cursor(row=table.get_row_index(pass_keys[0]))
            await pilot.pause()
            with patch.object(screen, "notify") as notify:
                await pilot.press("enter")
                await pilot.pause()
            message = notify.call_args.args[0]
            assert "conductor replay" in message and "Monitor nightly" in message

            table.move_cursor(row=table.get_row_index("group:nightly"))
            await pilot.pause()
            await pilot.press("enter")
            await settle(pilot)
            assert table.row_count == 2

    async def test_drill_down_is_bounded(self, fleet_env: Path, event_log_dir: Path) -> None:
        _seed_monitor(event_log_dir, 6)
        with patch("conductor.fleet.history._resolve_keep_last", return_value=3):
            app = FleetApp()
            async with app.run_test() as pilot:
                await _goto_history(pilot)
                screen = app.screen
                table = screen.query_one(DataTable)
                assert "3 passes" in str(table.get_row_at(0)[0])
                table.move_cursor(row=0)
                await pilot.press("enter")
                await settle(pilot)
                assert table.row_count == 4

    async def test_passes_are_read_off_the_main_thread(
        self, fleet_env: Path, event_log_dir: Path
    ) -> None:
        from conductor.fleet import history as history_mod

        _seed_monitor(event_log_dir, 2)
        seen: list[bool] = []
        original = history_mod.build_history_entries

        def _tracking(**kwargs: Any):
            seen.append(threading.current_thread() is threading.main_thread())
            return original(**kwargs)

        with patch("conductor.fleet.tui.screens.history.build_history_entries", _tracking):
            app = FleetApp()
            async with app.run_test() as pilot:
                await _goto_history(pilot)
                app.screen.query_one(DataTable).move_cursor(row=0)
                await pilot.press("enter")
                await settle(pilot)
        assert seen == [False]
