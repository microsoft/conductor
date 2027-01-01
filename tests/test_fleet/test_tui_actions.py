"""Pilot tests for the Fleet Manager TUI's shared actions (Fleet Manager E8).

Uses Textual's ``App.run_test()`` to drive a real (headless) instance of
:class:`~conductor.fleet.tui.app.FleetApp` against seeded run records,
covering E8-T4:

- ``w`` on a portless run is disabled with a visible reason.
- ``w`` on a ``--web``/``--web-bg`` run invokes the browser opener with the
  right URL.
- ``k`` signals exactly the selected PID and does not report success until
  the process is confirmed gone (E3-T10's verify-then-report contract).
- ``K`` prompts exactly once and signals every live run, hidden ones included.
- Declining the confirmation modal signals nothing.
- A kill on an already-dead PID does not raise.
- The TUI and CLI resolve to the same shared implementation
  (``conductor.cli.app.stop_records``).
- A gate choice that declares ``prompt_for`` (e.g. a ``questions`` node's
  "Write your own") collects and confirms its text before anything is
  posted, and Escape leaves the gate unanswered (issue #620).
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
from rich.console import Console
from textual.widgets._directory_tree import DirEntry

from conductor.cli.app import Identity, StopOutcome
from conductor.cli.app import stop_records as cli_stop_records
from conductor.fleet.records import RunRecord, read_run_record, write_run_record
from conductor.fleet.tui import actions as tui_actions
from conductor.fleet.tui.app import FleetApp
from conductor.fleet.tui.screens.runs import RunsScreen
from tests.test_fleet.conftest import settle, wait_for

# ---------------------------------------------------------------------------
# Helpers (mirroring tests/test_cli/test_stop.py's established patterns)
# ---------------------------------------------------------------------------


class _DiesWhenSignalled:
    """Liveness stubs for a process that runs until it is signalled.

    Patch ``is_process_alive`` with :meth:`is_alive` and ``cli.app.os.kill``
    with :meth:`kill`, so ``_stop_process`` sees the target gone after
    signalling it (E3-T10) without waiting out the real grace period.

    Liveness is keyed to the signal, not to a probe count: the Runs screen's
    real 2s poll timer rescans records, and on a loaded CI runner it can
    fire before the test presses a key. A count-based stub then reported
    the runs dead, the rescan deleted their records and the kill action
    found nothing to confirm.
    """

    def __init__(self) -> None:
        self.signalled: set[int] = set()

    def is_alive(self, pid: int) -> bool:
        return pid not in self.signalled

    def kill(self, pid: int, sig: int) -> None:
        self.signalled.add(pid)


@contextlib.contextmanager
def _fast_grace_period():
    """Confirm the target dead on the first rung so kill tests stay fast.

    The escalation ladder lives in ``cli/pid.py`` (``terminate_process`` /
    ``wait_for_exit``) rather than as grace-period constants on ``cli.app``,
    so its bounded waits are neutralised by stubbing those outcomes -- the
    same seam ``tests/test_cli/test_stop.py::_stops_cleanly`` uses.
    """
    from conductor.cli.pid import Liveness

    with (
        patch("conductor.cli.pid.process_liveness", return_value=Liveness.ALIVE),
        patch("conductor.cli.pid.wait_for_exit", return_value=Liveness.DEAD),
        patch("conductor.cli.app._confirm_identity", return_value=Identity.CONFIRMED),
        # False, not True: a successful graceful cancel ends the ladder at the
        # dashboard rung, and these tests assert on the *signal* rung below it.
        patch("conductor.cli.app._request_graceful_kill", return_value=False),
    ):
        yield


@pytest.fixture()
def fleet_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect both the run-record directory and the legacy ``.pid`` directory.

    Mirrors the ``fleet_env`` fixture used across
    ``tests/test_fleet/test_records.py``, ``tests/test_cli/test_fleet_list.py``,
    and ``tests/test_fleet/test_tui_runs.py``.
    """
    home = tmp_path / "conductor_home"
    home.mkdir()
    monkeypatch.setenv("CONDUCTOR_HOME", str(home))

    legacy_dir = tmp_path / "legacy_runs"
    legacy_dir.mkdir()
    monkeypatch.setattr("conductor.cli.pid.pid_dir", lambda: legacy_dir)

    return home


def _write_record(
    tmp_path: Path,
    run_id: str,
    *,
    pid: int | None = None,
    workflow_name: str | None = None,
    started_at: str = "2026-01-01T00:00:00+00:00",
    port: int | None = 8080,
    mode: str = "bg",
) -> RunRecord:
    """Write a live run record with a real (empty) event log file backing it."""
    log_path = tmp_path / f"{run_id}.events.jsonl"
    if not log_path.exists():
        log_path.write_text("")

    record = RunRecord(
        run_id=run_id,
        pid=pid if pid is not None else os.getpid(),
        workflow_path=f"/tmp/{workflow_name or run_id}.yaml",
        workflow_name=workflow_name or run_id,
        started_at=started_at,
        event_log_path=str(log_path),
        port=port,
        mode=mode,
        checkpoint_dir=None,
    )
    write_run_record(record)
    return record


# ---------------------------------------------------------------------------
# Dashboard action (E8-T2)
# ---------------------------------------------------------------------------


class TestDashboardAction:
    async def test_portless_run_disables_dashboard_with_reason(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        """A foreground record (no port) shows a visible reason instead of
        opening a browser or failing silently."""
        _write_record(tmp_path, "run-fg", port=None, mode="fg")

        with patch.object(tui_actions.webbrowser, "open") as mock_open:
            app = FleetApp()
            async with app.run_test() as pilot:
                await settle(pilot)
                screen = app.screen
                assert isinstance(screen, RunsScreen)
                with patch.object(RunsScreen, "notify") as mock_notify:
                    await pilot.press("w")
                    await settle(pilot)

        mock_open.assert_not_called()
        mock_notify.assert_called_once()
        message = mock_notify.call_args.args[0]
        assert "unavailable" in message.lower()
        assert "no dashboard" in message.lower()

    async def test_web_run_opens_browser_with_correct_url(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        """`w` on a run with a dashboard port invokes the browser opener
        with the right http://127.0.0.1:<port> URL.

        Patches `_is_wsl` off so this asserts the ordinary `webbrowser`
        path regardless of where the suite runs -- on a WSL host the real
        detection routes around `webbrowser` entirely (see
        `TestDashboardOnWsl`), which would otherwise make this pass or fail
        by accident of the developer's machine.
        """
        _write_record(tmp_path, "run-web", port=9123, mode="fg-web")

        with (
            patch.object(tui_actions, "_is_wsl", return_value=False),
            patch.object(tui_actions.webbrowser, "open", return_value=True) as mock_open,
        ):
            app = FleetApp()
            async with app.run_test() as pilot:
                await settle(pilot)
                await pilot.press("w")
                await settle(pilot)

        mock_open.assert_called_once_with("http://127.0.0.1:9123")

    async def test_no_selection_does_not_crash(self, fleet_env: Path) -> None:
        """Pressing `w` with no runs at all (empty state) is a no-op, not a crash."""
        with (
            patch.object(tui_actions, "_is_wsl", return_value=False),
            patch.object(tui_actions.webbrowser, "open") as mock_open,
        ):
            app = FleetApp()
            async with app.run_test() as pilot:
                await settle(pilot)
                await pilot.press("w")
                await settle(pilot)

        mock_open.assert_not_called()


# ---------------------------------------------------------------------------
# Kill (single) action (E8-T3)
# ---------------------------------------------------------------------------


class TestKillAction:
    async def test_kill_signals_exactly_the_selected_pid(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        pid = os.getpid()
        _write_record(tmp_path, "run-a", pid=pid, mode="bg")

        process = _DiesWhenSignalled()
        with (
            _fast_grace_period(),
            patch("conductor.cli.pid.is_process_alive", side_effect=process.is_alive),
            patch("conductor.cli.app.os.kill", side_effect=process.kill) as mock_kill,
        ):
            app = FleetApp()
            async with app.run_test() as pilot:
                await settle(pilot)
                await pilot.press("k")
                # Not `settle`: `action_kill` is a `@work` method that
                # suspends on `push_screen_wait` until the modal below is
                # answered, so waiting for all workers here would deadlock.
                await pilot.pause()
                # Confirm the kill via the modal (D1: TUI always confirms).
                await pilot.press("y")
                await settle(pilot)

        mock_kill.assert_called_once()
        called_pid = mock_kill.call_args.args[0]
        assert called_pid == pid

    async def test_kill_works_with_no_dashboard_running(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        """Kill works purely by signal via the run record -- a foreground
        run with no dashboard/port at all is still killable (independent of
        any dashboard or API being reachable, per *Patterns adopted from
        prior art*)."""
        pid = os.getpid()
        _write_record(tmp_path, "run-fg", pid=pid, port=None, mode="fg")

        process = _DiesWhenSignalled()
        with (
            _fast_grace_period(),
            patch("conductor.cli.pid.is_process_alive", side_effect=process.is_alive),
            patch("conductor.cli.app.os.kill", side_effect=process.kill) as mock_kill,
        ):
            app = FleetApp()
            async with app.run_test() as pilot:
                await settle(pilot)
                await pilot.press("k")
                # Not `settle`: the kill worker suspends on the confirmation
                # modal below, so waiting for all workers here would deadlock.
                await pilot.pause()
                await pilot.press("y")
                await settle(pilot)

        mock_kill.assert_called_once()
        assert mock_kill.call_args.args[0] == pid
        assert read_run_record("run-fg") is None

    async def test_kill_does_not_report_success_until_process_confirmed_gone(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        """E3-T10: `_stop_process` (via `stop_records`) verifies termination
        by polling `is_process_alive` before the record is removed -- a
        process that never actually dies must not have its record removed."""
        pid = os.getpid()
        _write_record(tmp_path, "run-a", pid=pid, mode="bg")

        # Deliberately not `_fast_grace_period()`: that helper stubs
        # `wait_for_exit` to DEAD, which is the opposite of what this test
        # needs. Here every rung reports the process still ALIVE.
        from conductor.cli.pid import Liveness

        with (
            patch("conductor.cli.pid.is_process_alive", return_value=True),
            patch("conductor.cli.pid.process_liveness", return_value=Liveness.ALIVE),
            patch("conductor.cli.pid.wait_for_exit", return_value=Liveness.ALIVE),
            patch("conductor.cli.pid.terminate_process", return_value=Liveness.ALIVE),
            patch("conductor.cli.app._confirm_identity", return_value=Identity.CONFIRMED),
            patch("conductor.cli.app._request_graceful_kill", return_value=False),
            patch("conductor.cli.app.os.kill"),
        ):
            app = FleetApp()
            async with app.run_test() as pilot:
                await settle(pilot)
                await pilot.press("k")
                # Not `settle`: the kill worker suspends on the confirmation
                # modal below, so waiting for all workers here would deadlock.
                await pilot.pause()
                await pilot.press("y")
                await settle(pilot)

        # The process never actually died, even after SIGKILL escalation --
        # the record must survive.
        assert read_run_record("run-a") is not None

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason=(
            "Patches `os.kill` to raise ProcessLookupError, which only the POSIX "
            "kill path calls -- `terminate_process` dispatches to the ctypes "
            "`TerminateProcess` implementation on Windows, so the simulated race "
            "never occurs there."
        ),
    )
    async def test_kill_already_dead_pid_does_not_raise(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        """A PID that's already gone by the time we signal it raises
        ProcessLookupError from os.kill -- this must be handled gracefully,
        not propagate up through the TUI action.

        ``is_process_alive`` is mocked to always report alive so the
        record is still displayed (and thus selectable/killable) at the
        point ``k`` is pressed -- isolating this test to the "process
        vanished between listing and signalling" race that
        ``_stop_process`` itself is documented to handle, rather than the
        record simply having been pruned by discovery before ever
        reaching the table.
        """
        _write_record(tmp_path, "run-a", pid=os.getpid(), mode="bg")

        with (
            patch("conductor.cli.pid.is_process_alive", return_value=True),
            patch("conductor.cli.app.os.kill", side_effect=ProcessLookupError),
        ):
            app = FleetApp()
            async with app.run_test() as pilot:
                await settle(pilot)
                await pilot.press("k")
                # Not `settle`: the kill worker suspends on the confirmation
                # modal below, so waiting for all workers here would deadlock.
                await pilot.pause()
                await pilot.press("y")
                await settle(pilot)

        # Reaching here without an unhandled exception is the assertion;
        # additionally confirm the record was cleaned up (already-gone
        # processes are treated as successfully stopped).
        assert read_run_record("run-a") is None

    async def test_declining_confirmation_signals_nothing(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        pid = os.getpid()
        _write_record(tmp_path, "run-a", pid=pid, mode="bg")

        with (
            patch("conductor.cli.pid.is_process_alive", return_value=True),
            patch("conductor.cli.app.os.kill") as mock_kill,
        ):
            app = FleetApp()
            async with app.run_test() as pilot:
                await settle(pilot)
                await pilot.press("k")
                # Not `settle`: the kill worker suspends on the confirmation
                # modal below, so waiting for all workers here would deadlock.
                await pilot.pause()
                # Cancel the confirmation modal.
                await pilot.press("n")
                await settle(pilot)

        mock_kill.assert_not_called()
        assert read_run_record("run-a") is not None


# ---------------------------------------------------------------------------
# Kill-all action (E8-T3)
# ---------------------------------------------------------------------------


class TestKillAllAction:
    async def test_kill_all_confirms_once_and_signals_all(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        pid_a = os.getpid()
        pid_b = os.getpid() + 1
        _write_record(tmp_path, "run-a", pid=pid_a, mode="bg")
        _write_record(tmp_path, "run-b", pid=pid_b, mode="bg")

        process = _DiesWhenSignalled()
        with (
            _fast_grace_period(),
            patch("conductor.cli.pid.is_process_alive", side_effect=process.is_alive),
            patch("conductor.cli.app.os.kill", side_effect=process.kill) as mock_kill,
            patch.object(
                tui_actions, "ConfirmKillModal", wraps=tui_actions.ConfirmKillModal
            ) as modal_spy,
        ):
            app = FleetApp()
            async with app.run_test() as pilot:
                await settle(pilot)
                await pilot.press("K")
                # Not `settle`: `action_kill_all` is a `@work` method that
                # suspends on `push_screen_wait` until the modal below is
                # answered, so waiting for all workers here would deadlock.
                await pilot.pause()
                await pilot.press("y")
                await settle(pilot)

        # Exactly one modal for the whole kill-all, not one per run.
        modal_spy.assert_called_once()
        assert mock_kill.call_count == 2
        signalled_pids = {call.args[0] for call in mock_kill.call_args_list}
        assert signalled_pids == {pid_a, pid_b}

    async def test_kill_all_names_foreground_runs_in_confirmation(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        """D1: the TUI confirms always, but must specifically call out any
        foreground runs in scope (their progress is lossy)."""
        _write_record(tmp_path, "run-fg", pid=os.getpid(), port=None, mode="fg")
        _write_record(tmp_path, "run-bg", pid=os.getpid() + 1, port=9999, mode="bg")

        captured_message = None
        original_init = tui_actions.ConfirmKillModal.__init__

        def _capture_init(self, message: str) -> None:
            nonlocal captured_message
            captured_message = message
            original_init(self, message)

        with (
            patch.object(tui_actions.ConfirmKillModal, "__init__", _capture_init),
            patch("conductor.cli.app.os.kill"),
        ):
            app = FleetApp()
            async with app.run_test() as pilot:
                await settle(pilot)
                await pilot.press("K")
                # Not `settle`: the kill-all worker suspends on the
                # confirmation modal below, so waiting for all workers here
                # would deadlock.
                await pilot.pause()
                # Decline -- we only care about the confirmation message here.
                await pilot.press("n")
                await settle(pilot)

        assert captured_message is not None
        assert "run-fg" in captured_message
        assert "progress" in captured_message.lower()

    async def test_kill_all_declines_signals_nothing(self, fleet_env: Path, tmp_path: Path) -> None:
        _write_record(tmp_path, "run-a", pid=os.getpid(), mode="bg")
        _write_record(tmp_path, "run-b", pid=os.getpid() + 1, mode="bg")

        with (
            patch("conductor.cli.pid.is_process_alive", return_value=True),
            patch("conductor.cli.app.os.kill") as mock_kill,
        ):
            app = FleetApp()
            async with app.run_test() as pilot:
                await settle(pilot)
                await pilot.press("K")
                # Not `settle`: the kill-all worker suspends on the
                # confirmation modal below, so waiting for all workers here
                # would deadlock.
                await pilot.pause()
                await pilot.press("escape")
                await settle(pilot)

        mock_kill.assert_not_called()

    async def test_kill_all_no_runs_is_a_noop(self, fleet_env: Path) -> None:
        with patch("conductor.cli.app.os.kill") as mock_kill:
            app = FleetApp()
            async with app.run_test() as pilot:
                await settle(pilot)
                await pilot.press("K")
                await settle(pilot)

        mock_kill.assert_not_called()


# ---------------------------------------------------------------------------
# Shared implementation (E8-T1)
# ---------------------------------------------------------------------------


class TestKillAllWithHiddenRuns:
    """`K` kills every live run, hidden ones included, and the single
    confirmation says which of them are hidden (issue #684)."""

    @staticmethod
    def _capture_messages() -> tuple[list[str], Any]:
        messages: list[str] = []
        original_init = tui_actions.ConfirmKillModal.__init__

        def _capture_init(self, message: str) -> None:
            messages.append(message)
            original_init(self, message)

        return messages, patch.object(tui_actions.ConfirmKillModal, "__init__", _capture_init)

    @staticmethod
    def _fake_outcome(targets: list[RunRecord]) -> Mock:
        outcome = Mock()
        outcome.declined = False
        outcome.stopped = list(targets)
        outcome.failed = []
        return outcome

    async def test_mixed_visible_and_hidden_fleet(self, fleet_env: Path, tmp_path: Path) -> None:
        _write_record(
            tmp_path, "run-a", workflow_name="alpha", started_at="2026-03-01T00:00:00+00:00"
        )
        _write_record(
            tmp_path, "run-b", workflow_name="beta", started_at="2026-02-01T00:00:00+00:00"
        )
        _write_record(tmp_path, "run-c", workflow_name="gamma")

        messages, capture = self._capture_messages()
        with (
            capture,
            patch.object(
                tui_actions, "stop_records", side_effect=lambda t, _c: self._fake_outcome(t)
            ) as stop,
        ):
            app = FleetApp()
            async with app.run_test() as pilot:
                await settle(pilot)
                await pilot.press("x")  # hide alpha
                await settle(pilot)
                app.hide_run("ghost")  # remembered, but not a live run
                await pilot.press("K")
                await pilot.pause()
                await pilot.press("y")
                await settle(pilot)

        assert len(messages) == 1
        (message,) = messages
        assert message.startswith("Kill 3 run(s) (1 hidden): ")
        assert "alpha (hidden)" in message
        assert "beta (hidden)" not in message and "gamma (hidden)" not in message
        stop.assert_called_once()
        assert sorted(r.run_id for r in stop.call_args.args[0]) == ["run-a", "run-b", "run-c"]

    async def test_an_entirely_hidden_fleet_is_still_killed(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        _write_record(
            tmp_path, "run-a", workflow_name="alpha", started_at="2026-03-01T00:00:00+00:00"
        )
        _write_record(tmp_path, "run-b", workflow_name="beta")

        messages, capture = self._capture_messages()
        with (
            capture,
            patch.object(
                tui_actions, "stop_records", side_effect=lambda t, _c: self._fake_outcome(t)
            ) as stop,
        ):
            app = FleetApp()
            async with app.run_test() as pilot:
                await settle(pilot)
                await pilot.press("x")
                await settle(pilot)
                await pilot.press("x")
                await settle(pilot)
                screen = app.screen
                assert isinstance(screen, RunsScreen)
                assert screen.check_action("kill_all", ()) is True
                await pilot.press("K")
                await pilot.pause()
                await pilot.press("y")
                await settle(pilot)

        assert len(messages) == 1
        assert messages[0].startswith("Kill 2 run(s) (2 hidden): ")
        assert "alpha (hidden)" in messages[0] and "beta (hidden)" in messages[0]
        stop.assert_called_once()
        assert sorted(r.run_id for r in stop.call_args.args[0]) == ["run-a", "run-b"]

    async def test_cancelling_an_all_hidden_kill_signals_nothing(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        _write_record(tmp_path, "run-a", pid=os.getpid(), mode="bg")
        _write_record(tmp_path, "run-b", pid=os.getpid() + 1, mode="bg")

        with (
            patch("conductor.cli.pid.is_process_alive", return_value=True),
            patch("conductor.cli.app.os.kill") as mock_kill,
        ):
            app = FleetApp()
            async with app.run_test() as pilot:
                await settle(pilot)
                await pilot.press("x")
                await settle(pilot)
                await pilot.press("x")
                await settle(pilot)
                await pilot.press("K")
                await pilot.pause()
                await pilot.press("n")
                await settle(pilot)

        mock_kill.assert_not_called()

    async def test_a_single_kill_of_a_shown_hidden_run_is_annotated(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        _write_record(tmp_path, "run-a", workflow_name="alpha")

        messages, capture = self._capture_messages()
        with capture, patch("conductor.cli.app.os.kill") as mock_kill:
            app = FleetApp()
            async with app.run_test() as pilot:
                await settle(pilot)
                await pilot.press("x")
                await settle(pilot)
                await pilot.press("full_stop")
                await settle(pilot)
                await pilot.press("k")
                await pilot.pause()
                await pilot.press("n")
                await settle(pilot)

        assert messages == ["Kill 1 run(s) (1 hidden): alpha (hidden)?"]
        # Signal 0 is the liveness probe the poll itself sends; nothing else.
        assert all(call.args[1] == 0 for call in mock_kill.call_args_list)


class TestKillConfirmationHiddenMessage:
    def _record(self, run_id: str, name: str, mode: str = "bg") -> RunRecord:
        return RunRecord(
            run_id=run_id,
            pid=os.getpid(),
            workflow_path=f"/tmp/{name}.yaml",
            workflow_name=name,
            started_at="2026-01-01T00:00:00+00:00",
            event_log_path=None,
            port=None if mode == "fg" else 8080,
            mode=mode,
            checkpoint_dir=None,
        )

    def test_without_hidden_ids_the_message_is_unchanged(self) -> None:
        targets = [self._record("a", "alpha"), self._record("b", "beta")]
        expected = "Kill 2 run(s): alpha, beta?"
        assert tui_actions.build_kill_confirmation_message(targets) == expected
        assert tui_actions.build_kill_confirmation_message(targets, set()) == expected

    def test_only_hidden_targets_are_counted(self) -> None:
        targets = [self._record("a", "alpha"), self._record("", "legacy")]
        message = tui_actions.build_kill_confirmation_message(targets, {"a", "ghost", ""})
        assert message == "Kill 2 run(s) (1 hidden): alpha (hidden), legacy?"

    def test_foreground_warnings_survive_the_annotation(self) -> None:
        targets = [self._record("a", "alpha", mode="fg")]
        message = tui_actions.build_kill_confirmation_message(targets, {"a"})
        assert message.splitlines()[0] == "Kill 1 run(s) (1 hidden): alpha (hidden)?"
        assert "progress will be lost" in message


class TestSharedImplementation:
    def test_tui_and_cli_resolve_to_the_same_stop_records(self) -> None:
        """The TUI's kill actions and `conductor stop` must funnel through
        the exact same function object -- not two independently-maintained
        copies of "signal, verify, remove record" (E8-T1)."""
        assert tui_actions.stop_records is cli_stop_records

    async def test_kill_runs_delegates_to_stop_records(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        """kill_runs's actual stopping mechanics are `stop_records`, not a
        re-implementation -- verified by patching `stop_records` itself and
        confirming it (not some parallel kill path) is what gets called."""
        record = _write_record(tmp_path, "run-a", pid=os.getpid(), mode="bg")

        fake_outcome = Mock()
        fake_outcome.declined = False
        fake_outcome.stopped = [record]
        fake_outcome.failed = []

        with patch.object(
            tui_actions, "stop_records", return_value=fake_outcome
        ) as mock_stop_records:
            app = FleetApp()
            async with app.run_test() as pilot:
                await settle(pilot)
                await pilot.press("k")
                # Not `settle`: the kill worker suspends on the confirmation
                # modal below, so waiting for all workers here would deadlock.
                await pilot.pause()
                await pilot.press("y")
                await settle(pilot)

        mock_stop_records.assert_called_once()
        called_targets = mock_stop_records.call_args.args[0]
        assert [r.run_id for r in called_targets] == ["run-a"]

    async def test_stop_records_runs_off_the_main_thread(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        """``kill_runs`` awaits ``stop_records`` via ``asyncio.to_thread``
        (issue #437) rather than calling it inline on the event loop --
        ``stop_records``'s underlying signal-and-poll escalation ladder can
        take seconds."""
        pid = os.getpid()
        _write_record(tmp_path, "run-a", pid=pid, mode="bg")

        seen_main_thread: list[bool] = []

        with (
            _fast_grace_period(),
            # Refreshes must keep the target live; wait_for_exit confirms death after stopping.
            patch("conductor.cli.pid.is_process_alive", return_value=True),
            patch("conductor.cli.app.os.kill"),
        ):
            real_stop_records = tui_actions.stop_records

            def _tracking_stop_records(targets: list[RunRecord], con: Console) -> StopOutcome:
                seen_main_thread.append(threading.current_thread() is threading.main_thread())
                return real_stop_records(targets, con)

            with patch.object(tui_actions, "stop_records", side_effect=_tracking_stop_records):
                app = FleetApp()
                async with app.run_test() as pilot:
                    await settle(pilot)
                    await pilot.press("k")
                    await wait_for(
                        pilot,
                        lambda: isinstance(app.screen, tui_actions.ConfirmKillModal),
                        message="Kill confirmation modal did not open",
                    )
                    await pilot.press("y")
                    await settle(pilot)

        assert seen_main_thread == [False]


# ---------------------------------------------------------------------------
# Gate resolution (Fleet Manager E13, D4) -- review round 1 regression tests
# ---------------------------------------------------------------------------


def _gate_info(
    *,
    agent_name: str = "reviewer",
    prompt: str = "Approve?",
    options: list[str] | None = None,
    option_details: list[dict] | None = None,
):
    from conductor.fleet.summary import GateInfo

    return GateInfo(
        agent_name=agent_name,
        prompt=prompt,
        options=options if options is not None else ["yes", "no"],
        option_details=option_details if option_details is not None else [],
    )


class TestGateOptionsModalMarkupSafety:
    async def test_path_is_visible_literal_and_clipped(self, fleet_env: Path) -> None:
        from textual.widgets import Static

        from conductor.fleet.summary import GateInfo
        from conductor.fleet.tui.actions import GateOptionsModal

        gate = _gate_info()
        gate = GateInfo(
            gate.agent_name,
            gate.prompt,
            gate.options,
            gate.option_details,
            subworkflow_path=["batch[***redacted***]", "inner[key]"],
        )
        app = FleetApp()
        async with app.run_test(size=(40, 20)) as pilot:
            app.push_screen(GateOptionsModal(gate))
            await pilot.pause()
            widget = app.screen.query_one("#gate-path", Static)
            assert "batch[***redacted***]/inner[key]" in str(widget.render())
            assert widget.styles.text_overflow == "ellipsis"
            line = "".join(segment.text for segment in widget.render_line(0))
            assert line.endswith("…")
            assert "inner[key]" not in line
            app.pop_screen()
            await pilot.pause()

    async def test_markup_like_prompt_and_labels_do_not_crash(self, fleet_env: Path) -> None:
        """A workflow-controlled gate prompt/option label containing Rich
        markup syntax (e.g. ``[/red]``) must render as literal text, never
        raise ``rich.errors.MarkupError`` (E13 review round 1)."""
        from conductor.fleet.tui.actions import GateOptionsModal

        gate = _gate_info(
            agent_name="[/red]evil agent[/bold]",
            prompt="[/red]evil prompt[/bold]",
            options=["yes"],
            option_details=[{"value": "yes", "label": "[/red]evil label[/bold]"}],
        )

        app = FleetApp()
        async with app.run_test() as pilot:
            result_holder: dict[str, object] = {}

            async def _push_modal() -> None:
                result_holder["result"] = await app.push_screen_wait(GateOptionsModal(gate))

            app.run_worker(_push_modal())
            # Not `settle`: `_push_modal`'s worker suspends on
            # `push_screen_wait` until `escape` dismisses it below, so
            # waiting for all workers here would deadlock.
            await pilot.pause()

            from textual.widgets import Static

            prompt_widget = app.screen.query_one("#gate-prompt", Static)
            text = str(prompt_widget.render())
            assert "[/red]evil prompt[/bold]" in text

            await pilot.press("escape")
            await settle(pilot)
            assert result_holder["result"] is None


class TestGateOptionsModalDuplicateValues:
    async def test_duplicate_option_values_do_not_raise_duplicate_id(self, fleet_env: Path) -> None:
        """Gate option values are schema-valid but not guaranteed unique --
        opening the modal must use opaque, unique widget ids internally
        rather than the raw (possibly duplicate) values, and the dismissed
        result must still be the correct underlying value (E13 review
        round 1)."""
        from textual.widgets import OptionList

        from conductor.fleet.tui.actions import GateOptionsModal

        gate = _gate_info(options=["retry", "retry", "abort"])

        app = FleetApp()
        async with app.run_test() as pilot:
            result_holder: dict[str, object] = {}

            async def _push_modal() -> None:
                result_holder["result"] = await app.push_screen_wait(GateOptionsModal(gate))

            app.run_worker(_push_modal())
            # Not `settle`: `_push_modal`'s worker suspends on
            # `push_screen_wait` until `enter` selects an option below, so
            # waiting for all workers here would deadlock.
            await pilot.pause()

            option_list = app.screen.query_one(OptionList)
            assert option_list.option_count == 3

            # Select the third option (the unique "abort") and confirm the
            # dismissed value is the real gate option value, not the
            # internal opaque id.
            option_list.highlighted = 2
            await pilot.press("enter")
            await settle(pilot)

            assert result_holder["result"] == "abort"


class TestResolveGateSyncErrorHandling:
    def test_unexpected_exception_surfaces_as_failed_outcome(self) -> None:
        """`_resolve_gate_sync` must translate *any* unexpected exception
        from the HTTP path (not just `typer.Exit`) into a failed
        `GateResolveOutcome` -- a malformed 409/422 body or a raw
        connection error must not escape the worker thread (E13 review
        round 1)."""
        import conductor.cli.gate as gate_module
        from conductor.fleet.tui.actions import _resolve_gate_sync

        with patch.object(
            gate_module, "_gate_respond_impl", side_effect=ValueError("malformed response body")
        ):
            outcome = _resolve_gate_sync(8080, "yes", "reviewer")

        assert outcome.success is False
        assert outcome.message

    def test_console_is_restored_after_unexpected_exception(self) -> None:
        """The module-level console global must be restored even when an
        unexpected (non-typer.Exit) exception is raised."""
        import conductor.cli.gate as gate_module
        from conductor.fleet.tui.actions import _resolve_gate_sync

        original = gate_module.console
        with patch.object(gate_module, "_gate_respond_impl", side_effect=RuntimeError("boom")):
            _resolve_gate_sync(8080, "yes", "reviewer")

        assert gate_module.console is original

    def test_markup_like_agent_and_choice_report_success_not_failure(self) -> None:
        """A workflow-controlled agent/choice value containing Rich markup
        syntax (e.g. ``[/cyan]``) must not make ``_gate_respond_impl``'s
        success-message print raise ``MarkupError`` after an accepted
        (HTTP 200) response -- which would otherwise make
        ``_resolve_gate_sync`` report a successfully accepted response as
        failed (review round 2)."""
        import json as json_module
        from unittest.mock import MagicMock

        import httpx

        from conductor.fleet.tui.actions import _resolve_gate_sync

        resp = MagicMock(spec=httpx.Response)
        resp.status_code = 200
        resp.text = json_module.dumps({"status": "accepted"})
        resp.json.return_value = {"status": "accepted"}

        with patch("httpx.post", return_value=resp):
            outcome = _resolve_gate_sync(8080, "[/cyan]evil-choice", "[/cyan]evil-agent")

        assert outcome.success is True
        assert "Gate resolved" in outcome.message


class TestResolveGateSyncConcurrency:
    def test_concurrent_calls_do_not_leave_a_stale_global_console(self) -> None:
        """Two `_resolve_gate_sync` calls racing the module-level
        `gate_module.console` swap must not interleave -- each call's
        capture/restore region is serialized so the global console is
        never left pointed at a discarded buffer (E13 review round 1).

        Because the fix serializes the whole swap/call/restore region,
        the two calls cannot genuinely execute inside it at the same
        time -- that serialization *is* the property under test. A short
        sleep inside the faked ``_gate_respond_impl`` maximizes the
        chance a naive (unlocked) implementation would have interleaved,
        without requiring the two threads to rendezvous mid-call.
        """
        import threading
        import time

        import conductor.cli.gate as gate_module
        from conductor.fleet.tui.actions import _resolve_gate_sync

        original = gate_module.console

        def _slow_gate_respond(port, choice, agent, input_text, token, **_kwargs) -> None:
            time.sleep(0.05)
            gate_module.console.print(f"resolved {choice}")

        results: list = []
        results_lock = threading.Lock()

        def _call(choice: str) -> None:
            outcome = _resolve_gate_sync(8080, choice, "reviewer")
            with results_lock:
                results.append(outcome)

        with patch.object(gate_module, "_gate_respond_impl", side_effect=_slow_gate_respond):
            t1 = threading.Thread(target=_call, args=("yes",))
            t2 = threading.Thread(target=_call, args=("no",))
            t1.start()
            t2.start()
            t1.join(timeout=5)
            t2.join(timeout=5)

        assert len(results) == 2
        # Each call's captured message reflects its own choice, never the
        # other thread's -- proof the swap/call/restore region did not
        # interleave.
        messages = {r.message for r in results}
        assert "resolved yes" in messages
        assert "resolved no" in messages
        assert gate_module.console is original


# ---------------------------------------------------------------------------
# Gate input collection (issue #620): a choice that declares `prompt_for`
# collects its text before anything is posted.
# ---------------------------------------------------------------------------


def _detail(
    value: str,
    label: str | None = None,
    *,
    prompt_for: str | None = None,
    multiline: bool = False,
) -> dict[str, Any]:
    """One ``option_details`` entry, shaped like the engine's
    ``gate_presented`` payload."""
    return {
        "label": label if label is not None else value,
        "value": value,
        "route": "",
        "prompt_for": prompt_for,
        "multiline": multiline,
    }


def _questions_gate(*, multiline: bool = False, suggested: tuple[str, ...] = ()):
    """A ``questions``-node gate: optional suggested answers, "Write your
    own", then the navigation controls -- as ``build_question_prompt`` emits."""
    from conductor.executor import questions as questions_mod

    details = [_detail(s) for s in suggested]
    details.append(
        _detail(
            questions_mod.FREE_TEXT,
            "✎ Write your own",
            prompt_for=questions_mod.FREE_TEXT_FIELD,
            multiline=multiline,
        )
    )
    details.append(_detail(questions_mod.NAV_SKIP, "⤼ Skip this question"))
    details.append(_detail(questions_mod.NAV_ABORT, "✕ Abort"))
    return _gate_info(
        agent_name="ask",
        prompt="**Question 1 of 1**\n\nWhat should we call it?",
        options=[d["value"] for d in details],
        option_details=details,
    )


def _accepted_post() -> Mock:
    """An ``httpx.post`` stand-in that accepts every response.

    Patched at the HTTP boundary rather than at ``_gate_respond_impl`` so
    these tests exercise the real shared CLI implementation and assert on
    the request body it actually builds.
    """
    import httpx

    resp = Mock(spec=httpx.Response)
    resp.status_code = 200
    resp.text = '{"status": "accepted"}'
    resp.json.return_value = {"status": "accepted"}
    return Mock(return_value=resp)


class _GateDriver:
    """Runs the real :func:`resolve_gate` in a worker and steps through it."""

    def __init__(self, pilot: Any, app: FleetApp) -> None:
        self.pilot = pilot
        self.app = app
        self.result: dict[str, object] = {}

    async def start(self, record: RunRecord, gate: Any) -> None:
        async def _resolve() -> None:
            self.result["outcome"] = await tui_actions.resolve_gate(self.app, record, gate)

        self.app.run_worker(_resolve())
        # Not `settle`: the worker suspends on `push_screen_wait` until the
        # modal is answered, so waiting for all workers would deadlock.
        await self.pilot.pause()

    async def choose(self, value: str, gate: Any) -> None:
        from textual.widgets import OptionList

        assert isinstance(self.app.screen, tui_actions.GateOptionsModal)
        option_list = self.app.screen.query_one(OptionList)
        option_list.highlighted = gate.options.index(value)
        await self.pilot.press("enter")
        await self.pilot.pause()

    async def type(self, text: str) -> None:
        keys = ["space" if ch == " " else ch for ch in text]
        await self.pilot.press(*keys)
        await self.pilot.pause()

    async def finished(self) -> object:
        await wait_for(
            self.pilot,
            lambda: "outcome" in self.result,
            message="resolve_gate never returned",
        )
        return self.result["outcome"]


class TestGateInputCollection:
    """Selecting a choice with ``prompt_for`` must not respond until the
    text it asks for has been typed and confirmed. Before #620, choosing
    "Write your own" posted at once with no ``additional_input``, so the
    question advanced with nothing collected."""

    @pytest.mark.parametrize("multiline", [False, True], ids=["single-line", "multiline"])
    @pytest.mark.parametrize("failure", ["connection", "http-403"])
    @pytest.mark.parametrize("retry", [False, True], ids=["cancel-retry", "confirm-retry"])
    async def test_failed_submission_preserves_choice_and_draft_for_explicit_retry(
        self, fleet_env: Path, tmp_path: Path, multiline: bool, failure: str, retry: bool
    ) -> None:
        import httpx
        from textual.widgets import Input, Static, TextArea

        from conductor.executor import questions as questions_mod

        record = _write_record(tmp_path, "run-retry")
        gate = _questions_gate(multiline=multiline)
        draft = "my answer\nsecond line" if multiline else "my answer"
        post = _accepted_post()
        if failure == "connection":
            error: Exception | Mock = httpx.ConnectError("connection lost")
            expected_error = "Cannot connect"
        else:
            error = Mock(spec=httpx.Response)
            error.status_code = 403
            expected_error = "token"
        post.side_effect = [error, post.return_value]

        with patch("httpx.post", post):
            app = FleetApp()
            with patch.object(app, "notify", wraps=app.notify) as notify:
                async with app.run_test(size=(80, 24)) as pilot:
                    await settle(pilot)
                    driver = _GateDriver(pilot, app)
                    await driver.start(record, gate)
                    await driver.choose(questions_mod.FREE_TEXT, gate)
                    editor = app.screen.query_one("#gate-input-editor")
                    assert app.screen.focused is editor
                    # The retry matrix tests draft preservation, not how keys enter the draft.
                    if multiline:
                        assert isinstance(editor, TextArea)
                        editor.load_text(draft)
                    else:
                        assert isinstance(editor, Input)
                        editor.value = draft
                    await pilot.press("ctrl+s")
                    await wait_for(
                        pilot,
                        lambda: isinstance(app.screen, tui_actions.GateInputModal)
                        and app.screen._retry,
                        message="failed submission did not reopen the draft",
                    )

                    editor = app.screen.query_one("#gate-input-editor")
                    assert app.screen.focused is editor
                    if multiline:
                        assert isinstance(editor, TextArea)
                        assert editor.text == draft
                    else:
                        assert isinstance(editor, Input)
                        assert editor.value == draft
                    hint = str(app.screen.query_one("#gate-input-hint", Static).render())
                    assert "retry" in hint
                    assert expected_error.lower() in notify.call_args.args[0].lower()
                    assert notify.call_args.kwargs["severity"] == "error"
                    await pilot.pause()
                    assert post.call_count == 1, "an ambiguous failure must not auto-retry"
                    assert "outcome" not in driver.result

                    await pilot.press(("ctrl+s" if multiline else "enter") if retry else "escape")
                    outcome = await driver.finished()

        assert isinstance(outcome, tui_actions.GateResolveOutcome)
        assert outcome.success is retry
        assert post.call_count == (2 if retry else 1)
        for call in post.call_args_list:
            assert call.kwargs["json"]["selected_value"] == questions_mod.FREE_TEXT
            assert call.kwargs["json"]["additional_input"] == draft

    async def test_write_your_own_alone_collects_single_line_text(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        from conductor.executor import questions as questions_mod

        record = _write_record(tmp_path, "run-q1")
        gate = _questions_gate()
        post = _accepted_post()

        with patch("httpx.post", post):
            app = FleetApp()
            async with app.run_test(size=(80, 24)) as pilot:
                await settle(pilot)
                driver = _GateDriver(pilot, app)
                await driver.start(record, gate)
                await driver.choose(questions_mod.FREE_TEXT, gate)

                assert isinstance(app.screen, tui_actions.GateInputModal), (
                    "Write your own must open an input editor, not respond"
                )
                assert post.call_count == 0, "selecting the choice must not respond"

                await driver.type("my own name")
                assert post.call_count == 0, "typing must not respond"

                await pilot.press("enter")
                outcome = await driver.finished()

        assert isinstance(outcome, tui_actions.GateResolveOutcome)
        assert outcome.success is True
        post.assert_called_once()
        body = post.call_args.kwargs["json"]
        assert body["agent_name"] == "ask"
        assert body["selected_value"] == questions_mod.FREE_TEXT
        assert body["additional_input"] == "my own name"

    async def test_multiline_enter_inserts_newline_and_ctrl_s_submits(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        from textual.widgets import TextArea

        from conductor.executor import questions as questions_mod

        record = _write_record(tmp_path, "run-q2")
        gate = _questions_gate(multiline=True)
        post = _accepted_post()

        with patch("httpx.post", post):
            app = FleetApp()
            async with app.run_test(size=(80, 24)) as pilot:
                await settle(pilot)
                driver = _GateDriver(pilot, app)
                await driver.start(record, gate)
                await driver.choose(questions_mod.FREE_TEXT, gate)

                assert isinstance(app.screen, tui_actions.GateInputModal)
                editor = app.screen.query_one("#gate-input-editor", TextArea)
                assert app.screen.focused is editor

                await driver.type("line one")
                await pilot.press("enter")
                await pilot.pause()
                await driver.type("line two")

                assert isinstance(app.screen, tui_actions.GateInputModal), (
                    "Enter in a multi-line editor must not dismiss it"
                )
                assert post.call_count == 0, "Enter in a multi-line editor must not respond"
                assert editor.text == "line one\nline two"

                await pilot.press("ctrl+s")
                outcome = await driver.finished()

        assert isinstance(outcome, tui_actions.GateResolveOutcome)
        assert outcome.success is True
        post.assert_called_once()
        assert post.call_args.kwargs["json"]["additional_input"] == "line one\nline two"

    async def test_ordinary_gate_choice_with_prompt_for_collects_text(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        """Not a questions-only defect: a plain ``human_gate`` option with
        ``prompt_for: feedback`` lost its text the same way."""
        record = _write_record(tmp_path, "run-g1")
        gate = _gate_info(
            agent_name="review_gate",
            options=["approve", "revise"],
            option_details=[
                _detail("approve", "Approve"),
                _detail("revise", "Request changes", prompt_for="feedback"),
            ],
        )
        post = _accepted_post()
        threads: list[threading.Thread] = []
        post.side_effect = lambda *a, **k: (
            threads.append(threading.current_thread()),
            post.return_value,
        )[1]

        with patch("httpx.post", post):
            app = FleetApp()
            async with app.run_test(size=(80, 24)) as pilot:
                await settle(pilot)
                driver = _GateDriver(pilot, app)
                await driver.start(record, gate)
                await driver.choose("revise", gate)

                assert isinstance(app.screen, tui_actions.GateInputModal)
                assert post.call_count == 0

                await driver.type("tighten section 2")
                await pilot.press("ctrl+s")
                outcome = await driver.finished()

        assert isinstance(outcome, tui_actions.GateResolveOutcome)
        assert outcome.success is True
        post.assert_called_once()
        body = post.call_args.kwargs["json"]
        assert body["selected_value"] == "revise"
        assert body["additional_input"] == "tighten section 2"
        # Still dispatched to a worker thread, never the UI thread.
        assert threads and threads[0] is not threading.main_thread()

    @pytest.mark.parametrize("typed", ["", "half an answ"], ids=["before-typing", "after-typing"])
    @pytest.mark.parametrize("multiline", [False, True], ids=["single-line", "multiline"])
    async def test_escape_in_the_editor_cancels_without_responding(
        self, fleet_env: Path, tmp_path: Path, typed: str, multiline: bool
    ) -> None:
        from conductor.executor import questions as questions_mod

        record = _write_record(tmp_path, "run-q3")
        gate = _questions_gate(multiline=multiline)
        post = _accepted_post()

        with patch("httpx.post", post):
            app = FleetApp()
            async with app.run_test(size=(80, 24)) as pilot:
                await settle(pilot)
                driver = _GateDriver(pilot, app)
                await driver.start(record, gate)
                await driver.choose(questions_mod.FREE_TEXT, gate)
                assert isinstance(app.screen, tui_actions.GateInputModal)

                if typed:
                    await driver.type(typed)
                await pilot.press("escape")
                outcome = await driver.finished()

                assert isinstance(app.screen, RunsScreen), (
                    "cancelling must return to the Runs screen, not the options"
                )

        assert outcome is None
        post.assert_not_called()

    @pytest.mark.parametrize("submit_key", ["enter", "ctrl+s"])
    async def test_confirmed_empty_input_is_submitted_not_cancelled(
        self, fleet_env: Path, tmp_path: Path, submit_key: str
    ) -> None:
        """Confirming an empty entry is a submission -- distinct from
        Escape -- and is left to the engine's own validation (a required
        question re-presents with its rejection) rather than refused here."""
        from conductor.executor import questions as questions_mod

        record = _write_record(tmp_path, "run-q4")
        gate = _questions_gate()
        post = _accepted_post()

        with patch("httpx.post", post):
            app = FleetApp()
            async with app.run_test(size=(80, 24)) as pilot:
                await settle(pilot)
                driver = _GateDriver(pilot, app)
                await driver.start(record, gate)
                await driver.choose(questions_mod.FREE_TEXT, gate)
                await pilot.press(submit_key)
                outcome = await driver.finished()

        assert isinstance(outcome, tui_actions.GateResolveOutcome)
        post.assert_called_once()
        assert post.call_args.kwargs["json"]["additional_input"] == ""

    @pytest.mark.parametrize(
        "value",
        ["Widget", "__skip__", "__abort__"],
        ids=["suggested-answer", "skip", "abort"],
    )
    async def test_choice_without_prompt_for_responds_immediately(
        self, fleet_env: Path, tmp_path: Path, value: str
    ) -> None:
        record = _write_record(tmp_path, "run-q5")
        gate = _questions_gate(suggested=("Widget", "Gadget"))
        post = _accepted_post()

        with patch("httpx.post", post):
            app = FleetApp()
            async with app.run_test(size=(80, 24)) as pilot:
                await settle(pilot)
                driver = _GateDriver(pilot, app)
                await driver.start(record, gate)
                await driver.choose(value, gate)
                outcome = await driver.finished()
                assert not isinstance(app.screen, tui_actions.GateInputModal)

        assert isinstance(outcome, tui_actions.GateResolveOutcome)
        post.assert_called_once()
        body = post.call_args.kwargs["json"]
        assert body["selected_value"] == value
        assert "additional_input" not in body

    async def test_gate_without_option_details_keeps_select_and_submit(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        """An older event carries no metadata; input requirements are never
        inferred from a label or a reserved value."""
        from conductor.executor import questions as questions_mod

        record = _write_record(tmp_path, "run-q6")
        gate = _gate_info(options=[questions_mod.FREE_TEXT, "no"], option_details=[])
        post = _accepted_post()

        with patch("httpx.post", post):
            app = FleetApp()
            async with app.run_test(size=(80, 24)) as pilot:
                await settle(pilot)
                driver = _GateDriver(pilot, app)
                await driver.start(record, gate)
                await driver.choose(questions_mod.FREE_TEXT, gate)
                await driver.finished()

        post.assert_called_once()
        assert "additional_input" not in post.call_args.kwargs["json"]


class TestGateInputRequest:
    def test_prompt_for_metadata_drives_the_request(self) -> None:
        gate = _gate_info(
            options=["a", "b", "c", "d"],
            option_details=[
                _detail("a", "Alpha", prompt_for="answer", multiline=True),
                _detail("b", prompt_for="feedback"),
                _detail("c", prompt_for=""),
                {"value": "d", "label": "Delta", "prompt_for": "note"},
            ],
        )
        assert tui_actions.gate_input_request(gate, "a") == tui_actions.GateInputRequest(
            label="Alpha", field="answer", multiline=True
        )
        assert tui_actions.gate_input_request(gate, "b") == tui_actions.GateInputRequest(
            label="b", field="feedback", multiline=False
        )
        # An empty `prompt_for` asks for nothing.
        assert tui_actions.gate_input_request(gate, "c") is None
        # A missing `multiline` (an older event) means single-line.
        request = tui_actions.gate_input_request(gate, "d")
        assert request is not None and request.multiline is False
        assert tui_actions.gate_input_request(gate, "absent") is None

    def test_duplicate_values_use_the_first_detail(self) -> None:
        """Matches `_option_label`'s first-match rule for duplicate values."""
        gate = _gate_info(
            options=["retry", "retry"],
            option_details=[_detail("retry", prompt_for="why"), _detail("retry")],
        )
        request = tui_actions.gate_input_request(gate, "retry")
        assert request is not None and request.field == "why"


class TestGateInputModal:
    """The editor itself: focus, layout at 80x24, markup safety."""

    @staticmethod
    def _long_gate(multiline: bool):
        return _gate_info(
            agent_name="ask",
            prompt="\n".join(f"context line {i}" for i in range(400)),
            options=["__free_text__"],
            option_details=[
                _detail(
                    "__free_text__",
                    "✎ Write your own",
                    prompt_for="answer",
                    multiline=multiline,
                )
            ],
        )

    @pytest.mark.parametrize("multiline", [False, True], ids=["single-line", "multiline"])
    async def test_editor_holds_focus_on_mount(self, fleet_env: Path, multiline: bool) -> None:
        from textual.widgets import Input, TextArea

        gate = self._long_gate(multiline)
        request = tui_actions.gate_input_request(gate, "__free_text__")
        assert request is not None

        app = FleetApp()
        async with app.run_test(size=(80, 24)) as pilot:
            app.push_screen(tui_actions.GateInputModal(gate, request))
            await settle(pilot)
            focused = app.screen.focused
            assert isinstance(focused, TextArea if multiline else Input)
            assert focused.id == "gate-input-editor"

    @pytest.mark.parametrize("label", ["✎ Write your own", "Request changes " * 15])
    @pytest.mark.parametrize("multiline", [False, True], ids=["single-line", "multiline"])
    async def test_editor_and_hint_stay_on_screen_with_a_long_prompt(
        self, fleet_env: Path, multiline: bool, label: str
    ) -> None:
        from textual.widgets import Static

        gate = self._long_gate(multiline)
        gate.option_details[0]["label"] = label
        request = tui_actions.gate_input_request(gate, "__free_text__")
        assert request is not None

        app = FleetApp()
        async with app.run_test(size=(80, 24)) as pilot:
            app.push_screen(tui_actions.GateInputModal(gate, request))
            await settle(pilot)

            screen = app.screen
            width, height = screen.size.width, screen.size.height
            dialog = screen.query_one("#gate-input-modal")
            assert dialog.region.bottom <= height and dialog.region.right <= width

            for selector in ("#gate-input-heading", "#gate-input-editor", "#gate-input-hint"):
                region = screen.query_one(selector).region
                assert region.height > 0, f"{selector} collapsed"
                assert dialog.content_region.contains_region(region), (
                    f"{selector} pushed outside the dialog by a long prompt"
                )
            editor = screen.query_one("#gate-input-editor").region
            assert editor.height >= (3 if multiline else 1)

            hint = str(screen.query_one("#gate-input-hint", Static).render())
            assert "esc cancel" in hint
            assert "ctrl+↑/↓ scroll" in hint
            assert ("ctrl+s submit" in hint) is multiline

    @pytest.mark.parametrize("multiline", [False, True], ids=["single-line", "multiline"])
    async def test_prompt_scroll_bindings_preserve_editor_focus_and_draft(
        self, fleet_env: Path, multiline: bool
    ) -> None:
        from textual.containers import VerticalScroll
        from textual.widgets import Input, TextArea

        gate = self._long_gate(multiline)
        request = tui_actions.gate_input_request(gate, "__free_text__")
        assert request is not None
        draft = "unfinished answer\nsecond line" if multiline else "unfinished answer"

        app = FleetApp()
        async with app.run_test(size=(80, 24)) as pilot:
            app.push_screen(tui_actions.GateInputModal(gate, request, draft=draft))
            await settle(pilot)
            editor = app.screen.query_one("#gate-input-editor", TextArea if multiline else Input)
            scroll = app.screen.query_one("#gate-input-prompt-scroll", VerticalScroll)
            for down, up in [
                ("ctrl+down", "ctrl+up"),
                ("ctrl+shift+down", "ctrl+shift+up"),
            ]:
                before = scroll.scroll_y
                await pilot.press(down)
                await pilot.pause()
                after = scroll.scroll_y
                assert after > before
                await pilot.press(up)
                await pilot.pause()
                assert scroll.scroll_y < after
                assert app.screen.focused is editor
                assert (editor.text if isinstance(editor, TextArea) else editor.value) == draft

    async def test_markup_like_label_field_and_prompt_render_literally(
        self, fleet_env: Path
    ) -> None:
        from textual.widgets import Static

        gate = _gate_info(
            prompt="[/red]evil prompt[/bold]",
            options=["x"],
            option_details=[_detail("x", "[/red]evil label[/bold]", prompt_for="[b]field[/b]")],
        )
        request = tui_actions.gate_input_request(gate, "x")
        assert request is not None

        app = FleetApp()
        async with app.run_test(size=(80, 24)) as pilot:
            app.push_screen(tui_actions.GateInputModal(gate, request))
            await settle(pilot)
            heading = str(app.screen.query_one("#gate-input-heading", Static).render())
            prompt = str(app.screen.query_one("#gate-input-prompt", Static).render())

        assert "[/red]evil label[/bold]" in heading
        assert "[b]field[/b]" in heading
        assert "[/red]evil prompt[/bold]" in prompt


class TestResolveGateSyncInputText:
    def test_input_text_is_forwarded_to_the_shared_implementation(self) -> None:
        import conductor.cli.gate as gate_module

        with patch.object(gate_module, "_gate_respond_impl") as impl:
            tui_actions._resolve_gate_sync(8080, "__free_text__", "ask", "line 1\nline 2")
        impl.assert_called_once_with(
            8080, "__free_text__", "ask", "line 1\nline 2", None, prompt_id=None, discover=False
        )

    def test_no_input_text_sends_none(self) -> None:
        import conductor.cli.gate as gate_module

        with patch.object(gate_module, "_gate_respond_impl") as impl:
            tui_actions._resolve_gate_sync(8080, "yes", "reviewer")
        impl.assert_called_once_with(
            8080, "yes", "reviewer", None, None, prompt_id=None, discover=False
        )


class TestDashboardOnWsl:
    """WSL has no working Linux browser handler, so `webbrowser` must not be
    the mechanism there: on a stock WSL2 image it falls through to `gio`,
    which answers "Operation not supported" and opens nothing."""

    def test_wsl_uses_wslview_when_available(self) -> None:
        with (
            patch.object(tui_actions, "_is_wsl", return_value=True),
            patch.object(tui_actions.shutil, "which", return_value="/usr/bin/wslview"),
            patch.object(tui_actions.subprocess, "run") as mock_run,
        ):
            mock_run.return_value = Mock(returncode=0, stderr=b"")
            assert tui_actions.open_url("http://127.0.0.1:9123") is True

        argv = mock_run.call_args.args[0]
        assert argv[0] == "wslview"
        assert argv[-1] == "http://127.0.0.1:9123"

    def test_wsl_falls_back_to_powershell(self) -> None:
        """`wslview` ships in `wslu`, which is not installed by default."""
        with (
            patch.object(tui_actions, "_is_wsl", return_value=True),
            patch.object(tui_actions.shutil, "which", return_value=None),
            patch.object(tui_actions.subprocess, "run") as mock_run,
        ):
            mock_run.return_value = Mock(returncode=0, stderr=b"")
            assert tui_actions.open_url("http://127.0.0.1:9123") is True

        argv = mock_run.call_args.args[0]
        assert argv[0] == "powershell.exe"
        assert argv[-1] == "http://127.0.0.1:9123"

    def test_wsl_never_uses_a_shell(self) -> None:
        """List-form argv only -- a URL must never be concatenated into a
        shell command line."""
        with (
            patch.object(tui_actions, "_is_wsl", return_value=True),
            patch.object(tui_actions.shutil, "which", return_value=None),
            patch.object(tui_actions.subprocess, "run") as mock_run,
        ):
            mock_run.return_value = Mock(returncode=0, stderr=b"")
            tui_actions.open_url("http://127.0.0.1:9123")

        assert isinstance(mock_run.call_args.args[0], list)
        assert mock_run.call_args.kwargs.get("shell") is not True

    def test_failed_open_reports_false(self) -> None:
        """The caller shows the URL for hand-copying when this is False, so
        a non-zero exit must not be reported as success."""
        with (
            patch.object(tui_actions, "_is_wsl", return_value=True),
            patch.object(tui_actions.shutil, "which", return_value=None),
            patch.object(tui_actions.subprocess, "run") as mock_run,
        ):
            mock_run.return_value = Mock(returncode=1, stderr=b"nope")
            assert tui_actions.open_url("http://127.0.0.1:9123") is False

    def test_opener_raising_does_not_propagate(self) -> None:
        with (
            patch.object(tui_actions, "_is_wsl", return_value=True),
            patch.object(tui_actions.shutil, "which", return_value=None),
            patch.object(tui_actions.subprocess, "run", side_effect=OSError("boom")),
        ):
            assert tui_actions.open_url("http://127.0.0.1:9123") is False

    def test_non_wsl_uses_webbrowser(self) -> None:
        with (
            patch.object(tui_actions, "_is_wsl", return_value=False),
            patch.object(tui_actions.webbrowser, "open", return_value=True) as mock_open,
        ):
            assert tui_actions.open_url("http://x") is True
        mock_open.assert_called_once_with("http://x")


class TestGateModalScrolling:
    """A real gate prompt (a plan-approval gate carries the whole plan) is
    routinely longer than the terminal is tall. The modal used to be
    `height: auto`, so it grew past the screen and took its own option list
    off the bottom with it."""

    def _long_gate(self):
        from conductor.fleet.summary import GateInfo

        return GateInfo(
            agent_name="plan_approval",
            prompt="\n".join(f"plan line {i}" for i in range(400)),
            options=["approve", "abort"],
            option_details=[],
        )

    async def test_options_stay_on_screen_with_a_long_prompt(self, fleet_env: Path) -> None:
        from textual.widgets import OptionList

        from conductor.fleet.tui.actions import GateOptionsModal

        app = FleetApp()
        async with app.run_test(size=(80, 24)) as pilot:
            app.push_screen(GateOptionsModal(self._long_gate()))
            await settle(pilot)

            option_list = app.screen.query_one(OptionList)
            screen_height = app.screen.size.height
            assert option_list.region.y + option_list.region.height <= screen_height, (
                "the option list must stay within the screen -- an auto-sized "
                "modal pushed it off the bottom"
            )

    async def test_option_list_holds_focus_not_the_scroller(self, fleet_env: Path) -> None:
        """A scroll container is focusable by default and would otherwise take
        arrows and Enter away from the choices."""
        from textual.widgets import OptionList

        from conductor.fleet.tui.actions import GateOptionsModal

        app = FleetApp()
        async with app.run_test(size=(80, 24)) as pilot:
            app.push_screen(GateOptionsModal(self._long_gate()))
            await settle(pilot)
            assert isinstance(app.screen.focused, OptionList)

    async def test_ctrl_down_scrolls_the_prompt(self, fleet_env: Path) -> None:
        from textual.containers import VerticalScroll

        from conductor.fleet.tui.actions import GateOptionsModal

        app = FleetApp()
        async with app.run_test(size=(80, 24)) as pilot:
            app.push_screen(GateOptionsModal(self._long_gate()))
            await settle(pilot)

            scroller = app.screen.query_one("#gate-prompt-scroll", VerticalScroll)
            assert scroller.scroll_offset.y == 0
            await pilot.press("ctrl+down")
            await settle(pilot)
            assert scroller.scroll_offset.y > 0, "ctrl+down must scroll the prompt"

    async def test_page_binding_scrolls_further_than_a_line(self, fleet_env: Path) -> None:
        """Not pageup/pagedown: the focused OptionList binds those for option
        navigation, so a screen-level binding for them never fires."""
        from textual.containers import VerticalScroll

        from conductor.fleet.tui.actions import GateOptionsModal

        app = FleetApp()
        async with app.run_test(size=(80, 24)) as pilot:
            app.push_screen(GateOptionsModal(self._long_gate()))
            await settle(pilot)

            scroller = app.screen.query_one("#gate-prompt-scroll", VerticalScroll)
            await pilot.press("ctrl+shift+down")
            await settle(pilot)
            assert scroller.scroll_offset.y > 1

    async def test_a_refused_kill_is_reported_not_counted_as_zero(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        """A kill the shared implementation refused must reach the user.

        `stop_records` writes its per-record diagnostics -- including the
        identity-mismatch refusal, which is a safety stop the user has to
        act on -- to the silent console the TUI hands it, and that buffer is
        discarded. So `StopOutcome.failed` is the only channel left. Before
        this, the screen announced "Killed 0 run(s)." at *informational*
        severity and the reason was unreachable.
        """
        record = _write_record(tmp_path, "run-a", pid=os.getpid(), mode="bg")

        fake_outcome = Mock()
        fake_outcome.declined = False
        fake_outcome.stopped = []
        fake_outcome.failed = [(record, "survived")]

        notifications: list[tuple[str, str]] = []

        with patch.object(tui_actions, "stop_records", return_value=fake_outcome):
            app = FleetApp()
            async with app.run_test() as pilot:
                await settle(pilot)
                screen = app.screen
                original_notify = screen.notify

                def _capture(message: str, **kwargs: object) -> None:
                    notifications.append((message, str(kwargs.get("severity", "information"))))
                    original_notify(message, **kwargs)  # type: ignore[arg-type]

                with patch.object(screen, "notify", _capture):
                    await pilot.press("k")
                    # Not `settle`: the kill worker suspends on the
                    # confirmation modal below, so waiting for all workers
                    # here would deadlock.
                    await pilot.pause()
                    await pilot.press("y")
                    await settle(pilot)

        assert notifications, "the kill produced no notification at all"
        assert not any("Killed 0 run(s)" in message for message, _ in notifications)
        failures = [m for m, sev in notifications if sev == "error"]
        assert failures, f"no error notification; got {notifications}"
        assert "survived" in failures[0]
        assert "run-a" in failures[0]


# ---------------------------------------------------------------------------
# Kill confirmation dialog rendering (#449)
# ---------------------------------------------------------------------------


class TestKillConfirmationRendering:
    """`#confirm-dialog` is a `Vertical` with `width: auto`, and both its
    children were `Static`s. `Static.DEFAULT_CSS` sets only `height: auto`,
    so its width fell back to Textual's base `1fr` -- and an `auto`-width
    container whose children are all `1fr` resolves to 0. Both children
    collapsed to 0x0 and the dialog painted as nothing but its own
    `border: thick $error` -- an empty red box.

    These assert against painted geometry and composited text (the
    convention established in ``test_tui_runs.py`` and
    ``test_tui_run_detail.py``), not just the string handed to
    ``ConfirmKillModal.__init__`` -- which is what let a completely
    invisible dialog pass the rest of this suite for as long as it did.
    Five of the seven tests below are rendering regressions in that sense;
    the remaining two (``test_confirm_still_works_while_the_scroll_holds_focus``,
    ``test_cancel_still_works_while_the_scroll_holds_focus``) are forward
    guards on the newly-focusable scroll container rather than #449
    regressions -- they pass against the pre-fix CSS too.
    """

    def _painted_within(self, app: FleetApp, region, clip_to=None) -> str:
        """Text painted strictly inside ``region`` (row-major, unjoined by
        row so a wrapped multi-line message stays readable).

        Used where the full-screen text would be ambiguous -- the
        underlying ``RunsScreen`` table already shows a run's workflow
        name in its own column, so a plain "is this substring anywhere on
        screen" check can't tell a widget that never painted from one
        that did. Scoping to the widget's own ``region`` closes that gap:
        on the pre-fix CSS the widget's region is 0x0, so this is always
        empty there regardless of what the table underneath shows.

        A ``Static`` inside a ``VerticalScroll`` has an *unclipped* content
        region -- it can extend past the scroll's own viewport, painting
        rows that belong to the hint below or the screen underneath the
        modal entirely. Pass ``clip_to`` (typically the scroll container's
        ``region``) to intersect against that viewport when the caller's
        message can overflow it; short messages that never overflow are
        unaffected either way.
        """
        if clip_to is not None:
            region = region.intersection(clip_to)
        strips = list(app.screen._compositor.render_strips())
        lines = []
        for y in range(region.y, region.y + region.height):
            if y < 0 or y >= len(strips):
                continue
            line = "".join(segment.text for segment in strips[y])
            lines.append(line[region.x : region.x + region.width])
        return "\n".join(lines)

    def _many_foreground_records(self, tmp_path: Path, count: int = 8) -> None:
        for i in range(count):
            _write_record(
                tmp_path,
                f"run-fg-{i}",
                pid=os.getpid() + i + 1,
                workflow_name=f"foreground-workflow-{i}",
                port=None,
                mode="fg",
            )

    async def test_the_dialog_paints_its_message(self, fleet_env: Path, tmp_path: Path) -> None:
        """The direct #449 regression: the message widget must actually
        occupy space, not collapse to 0x0."""
        _write_record(tmp_path, "run-a", pid=os.getpid(), mode="bg")

        app = FleetApp()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await pilot.press("k")
            await pilot.pause()

            message = app.screen.query_one("#confirm-message")
            assert message.size.width > 0
            assert message.size.height > 0

            dialog = app.screen.query_one("#confirm-dialog")
            assert dialog.region.width == 60, (
                "the dialog must be fixed-width, not sized to its content"
            )
            assert dialog.region.x > 0, (
                "a 60-wide dialog on an 80-col screen must be inset, not full-bleed"
            )

            painted_message = self._painted_within(app, message.region)
            assert "run-a" in painted_message

            hint = app.screen.query_one("#confirm-hint")
            assert "Confirm" in self._painted_within(app, hint.region)

            await pilot.press("n")
            await pilot.pause()

    async def test_a_long_foreground_warning_line_wraps_not_stretches(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        """Pins the CSS comment's other claim: a ~100-char foreground
        warning line must wrap inside the fixed-width dialog rather than
        stretching it -- an `auto`-width dialog would size to the longest
        line instead."""
        _write_record(tmp_path, "run-fg", pid=os.getpid(), port=None, mode="fg")

        with patch("conductor.cli.app.os.kill"):
            app = FleetApp()
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause()
                await pilot.press("K")
                await pilot.pause()

                dialog = app.screen.query_one("#confirm-dialog")
                message = app.screen.query_one("#confirm-message")
                painted_message = self._painted_within(app, message.region)
                for line in painted_message.splitlines():
                    assert len(line.rstrip()) <= message.size.width, (
                        f"line exceeds dialog content width: {line!r}"
                    )
                assert dialog.region.width == 60

                await pilot.press("n")
                await pilot.pause()

    async def test_a_bracketed_workflow_name_survives(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        """`Static(Text(...))`, not a plain str, is what stops
        `plan[wip].yaml` being rendered as `plan.yaml` -- this is only
        observable now that anything renders at all.

        Asserted within the message widget's own painted region, not
        anywhere on screen -- the underlying `RunsScreen` table already
        shows this workflow name in its own column, so a full-screen
        search would pass even if the dialog itself painted nothing.
        """
        _write_record(tmp_path, "run-a", pid=os.getpid(), workflow_name="plan[wip]", mode="bg")

        app = FleetApp()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await pilot.press("k")
            await pilot.pause()

            message = app.screen.query_one("#confirm-message")
            painted_message = self._painted_within(app, message.region)
            assert "plan[wip]" in painted_message

            await pilot.press("n")
            await pilot.pause()

    async def test_a_hidden_bracketed_foreground_run_renders_whole(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        """The hidden annotation (issue #684) must not disturb markup
        safety, the foreground warning or the fixed-width layout."""
        _write_record(
            tmp_path, "run-a", pid=os.getpid(), workflow_name="plan[wip]", port=None, mode="fg"
        )

        with patch("conductor.cli.app.os.kill"):
            app = FleetApp()
            async with app.run_test(size=(80, 24)) as pilot:
                await settle(pilot)
                await pilot.press("x")
                await settle(pilot)
                await pilot.press("K")
                await pilot.pause()

                dialog = app.screen.query_one("#confirm-dialog")
                message = app.screen.query_one("#confirm-message")
                scroll = app.screen.query_one("#confirm-message-scroll")
                painted = self._painted_within(app, message.region, clip_to=scroll.region)
                assert "plan[wip] (hidden)" in painted
                assert "(1 hidden)" in painted
                assert "progress" in painted.lower()
                assert dialog.region.width == 60
                hint = app.screen.query_one("#confirm-hint")
                assert "Confirm" in self._painted_within(app, hint.region)

                await pilot.press("n")
                await pilot.pause()

    async def test_the_foreground_warning_is_visible_not_just_constructed(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        """`test_kill_all_names_foreground_runs_in_confirmation` only checks
        the string passed to `ConfirmKillModal.__init__` -- this checks the
        warning is actually painted on screen."""
        _write_record(tmp_path, "run-fg", pid=os.getpid(), port=None, mode="fg")

        with patch("conductor.cli.app.os.kill"):
            app = FleetApp()
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause()
                await pilot.press("K")
                await pilot.pause()

                message = app.screen.query_one("#confirm-message")
                painted_message = self._painted_within(app, message.region)
                assert "run-fg" in painted_message
                assert "progress" in painted_message.lower()

                await pilot.press("n")
                await pilot.pause()

    async def test_the_hint_stays_on_screen_with_many_foreground_runs(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        """Mirrors `TestGateModalScrolling::test_options_stay_on_screen_with_a_long_prompt`:
        a kill-all naming several foreground runs is routinely taller than
        the terminal, and the hint must never be pushed off the bottom."""
        self._many_foreground_records(tmp_path)

        with (
            patch("conductor.cli.pid.is_process_alive", return_value=True),
            patch("conductor.cli.app.os.kill"),
        ):
            app = FleetApp()
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause()
                await pilot.press("K")
                await pilot.pause()

                dialog = app.screen.query_one("#confirm-dialog")
                hint = app.screen.query_one("#confirm-hint")
                scroll = app.screen.query_one("#confirm-message-scroll")
                screen_height = app.screen.size.height
                assert dialog.region.y + dialog.region.height <= screen_height, (
                    "the dialog must stay within the screen -- an auto-height "
                    "dialog overflowed it and clipped the hint off the bottom"
                )
                assert hint.region.y + hint.region.height <= app.screen.size.height
                assert "Confirm" in self._painted_within(app, hint.region), (
                    "the hint must be painted in its own region, not merely laid out"
                )
                assert not hint.region.overlaps(scroll.region), (
                    "dock:bottom must reserve a row, not paint over the message"
                )

                await pilot.press("n")
                await pilot.pause()

    async def test_a_long_message_scrolls_rather_than_truncating(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        """Pins `max-height: 100%` on `#confirm-message-scroll` -- without
        it `max_scroll_y` is 0 and the tail of the message is silently
        lost with no scrollbar."""
        from textual.containers import VerticalScroll

        self._many_foreground_records(tmp_path)

        with (
            patch("conductor.cli.pid.is_process_alive", return_value=True),
            patch("conductor.cli.app.os.kill"),
        ):
            app = FleetApp()
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause()
                await pilot.press("K")
                await pilot.pause()

                scroller = app.screen.query_one("#confirm-message-scroll", VerticalScroll)
                assert scroller.max_scroll_y > 0

                await pilot.press("pagedown")
                await pilot.pause()
                assert scroller.scroll_offset.y > 0

                await pilot.press("n")
                await pilot.pause()

    async def test_the_dialog_stays_bounded_on_a_narrow_terminal(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        """Pins `max-width: 90%` (src/conductor/fleet/tui/actions.py) --
        every other test in this class runs at 80 columns, where the
        60-wide dialog never reaches this branch. Below ~67 columns the
        fixed `width: 60` would overflow the screen without the cap."""
        _write_record(tmp_path, "run-a", pid=os.getpid(), mode="bg")

        app = FleetApp()
        async with app.run_test(size=(40, 12)) as pilot:
            await pilot.pause()
            await pilot.press("k")
            await pilot.pause()

            dialog = app.screen.query_one("#confirm-dialog")
            hint = app.screen.query_one("#confirm-hint")
            assert dialog.region.width <= 36
            assert dialog.region.x >= 0
            assert dialog.region.right <= 40
            assert "Confirm" in self._painted_within(app, hint.region)

            await pilot.press("n")
            await pilot.pause()

    async def test_confirm_still_works_while_the_scroll_holds_focus(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        """The `VerticalScroll` is the modal's only focusable widget (unlike
        `GateOptionsModal`'s, this one is not `can_focus=False`). `y` is a
        screen-level binding and must still dismiss the modal correctly
        regardless of what holds focus (`escape` is covered by the
        pre-existing `test_kill_all_declines_signals_nothing`)."""
        self._many_foreground_records(tmp_path)

        process = _DiesWhenSignalled()
        with (
            _fast_grace_period(),
            patch("conductor.cli.pid.is_process_alive", side_effect=process.is_alive),
            patch("conductor.cli.app.os.kill", side_effect=process.kill) as mock_kill,
        ):
            app = FleetApp()
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause()
                await pilot.press("K")
                await pilot.pause()
                await pilot.press("y")
                await pilot.pause()

        assert mock_kill.call_count == 8

    async def test_cancel_still_works_while_the_scroll_holds_focus(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        self._many_foreground_records(tmp_path)

        with (
            patch("conductor.cli.pid.is_process_alive", return_value=True),
            patch("conductor.cli.app.os.kill") as mock_kill,
        ):
            app = FleetApp()
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause()
                await pilot.press("K")
                await pilot.pause()
                await pilot.press("n")
                await pilot.pause()

        mock_kill.assert_not_called()


# ---------------------------------------------------------------------------
# DirectoryPickerModal (issue #477)
# ---------------------------------------------------------------------------


class TestDirectoryPickerModal:
    """The launch-directory picker: reject-in-place validation, ``~``
    expansion, directories-only tree filtering, and dismiss-with-Path on a
    valid directory."""

    @pytest.fixture
    def picker_dir(self, tmp_path: Path) -> Path:
        # The picker scans the current directory's parent. Keep it inside this test's tree.
        current = tmp_path / "current"
        current.mkdir()
        return current

    @staticmethod
    async def _push(pilot: Any, app: FleetApp, current: Path) -> dict[str, object]:
        """Push :class:`DirectoryPickerModal` and wait until it has settled.

        Pushing goes through ``push_screen_wait`` in a worker, mirroring
        ``TestGateOptionsModalMarkupSafety``'s pattern -- a plain
        ``push_screen`` wouldn't let the test read the eventual dismiss
        result.

        Waiting for ``#dir-path`` to actually *hold* focus is the
        load-bearing half, and is why this takes a ``pilot``. "The modal is
        on the stack and composed" and "the modal's mount-time focus has
        landed" are two different moments: ``DirectoryPickerModal.on_mount``
        focuses the input, and ``Widget.focus()`` defers the real work to
        ``App.call_later``. A test that focused another widget in between
        therefore *lost* it -- its own ``call_later`` ran first, and the
        modal's mount-time focus arrived afterwards and won.

        A single ``pilot.pause()`` hid that gap on Linux but not on Windows.
        ``Pilot.pause()`` returns once ``textual._wait.wait_for_idle``
        judges the process idle by comparing ``time.process_time()`` against
        wall clock, and Windows reports process time in ~15.6ms ticks, so
        that comparison reads no CPU used and returns after its first sleep
        however much work is still queued. That is how
        ``test_tree_highlight_while_focused_mirrors_into_the_input`` failed
        on Windows CI (screen mounted, ``screen.focused`` still ``None``)
        while passing everywhere else -- the same fixed-guess-about-machine-
        speed mistake ``wait_for`` was introduced for.
        """
        from textual.widgets import Input

        result_holder: dict[str, object] = {}

        async def _push_modal() -> None:
            result_holder["result"] = await app.push_screen_wait(
                tui_actions.DirectoryPickerModal(current)
            )

        app.run_worker(_push_modal())
        await wait_for(
            pilot,
            lambda: isinstance(app.screen, tui_actions.DirectoryPickerModal)
            and bool(app.screen.query("#dir-path"))
            and app.screen.query_one("#dir-path", Input).has_focus,
            message="DirectoryPickerModal never mounted with its input focused",
        )
        return result_holder

    async def test_nonexistent_path_is_rejected_in_place(
        self, fleet_env: Path, tmp_path: Path, picker_dir: Path
    ) -> None:
        from textual.widgets import Input, Static

        app = FleetApp()
        async with app.run_test() as pilot:
            result_holder = await self._push(pilot, app, picker_dir)

            modal = app.screen
            bad_path = tmp_path / "does-not-exist"
            modal.query_one("#dir-path", Input).value = str(bad_path)
            await pilot.press("enter")
            await pilot.pause()

            # Rejected in place: still on the stack, dismiss not called.
            assert app.screen is modal
            assert "result" not in result_holder
            message = str(modal.query_one("#dir-message", Static).render())
            assert str(bad_path) in message

            await pilot.press("escape")
            await settle(pilot)
            assert result_holder["result"] is None

    async def test_empty_input_is_rejected_in_place(
        self, fleet_env: Path, picker_dir: Path
    ) -> None:
        """Blocking finding 3 (issue #477 review): clearing the pre-filled
        input and pressing Enter must not silently dismiss with the
        *process* cwd (``os.path.abspath("")`` -- what an empty string
        maps to)."""
        from textual.widgets import Input

        app = FleetApp()
        async with app.run_test() as pilot:
            result_holder = await self._push(pilot, app, picker_dir)

            modal = app.screen
            modal.query_one("#dir-path", Input).value = ""
            await pilot.press("enter")
            await pilot.pause()

            # Rejected in place: still on the stack, dismiss not called.
            assert app.screen is modal
            assert "result" not in result_holder

            await pilot.press("escape")
            await settle(pilot)
            assert result_holder["result"] is None

    async def test_path_naming_a_file_is_rejected_in_place(
        self, fleet_env: Path, tmp_path: Path, picker_dir: Path
    ) -> None:
        from textual.widgets import Input, Static

        a_file = tmp_path / "not-a-dir.txt"
        a_file.write_text("")

        app = FleetApp()
        async with app.run_test() as pilot:
            result_holder = await self._push(pilot, app, picker_dir)

            modal = app.screen
            modal.query_one("#dir-path", Input).value = str(a_file)
            await pilot.press("enter")
            await pilot.pause()

            assert app.screen is modal
            assert "result" not in result_holder
            message = str(modal.query_one("#dir-message", Static).render())
            assert str(a_file) in message

            await pilot.press("escape")
            await settle(pilot)

    async def test_tilde_is_expanded(
        self, fleet_env: Path, tmp_path: Path, picker_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from textual.widgets import Input

        home = tmp_path / "home"
        home.mkdir()
        sub = home / "project"
        sub.mkdir()
        monkeypatch.setenv("HOME", str(home))
        # `_accept` expands via `os.path.expanduser`, and `ntpath.expanduser`
        # reads `USERPROFILE` (falling back to `HOMEDRIVE`+`HOMEPATH`) rather
        # than `HOME` on Windows -- both must be set for `~` to actually
        # expand into `tmp_path` there (issue #486).
        monkeypatch.setenv("USERPROFILE", str(home))

        app = FleetApp()
        async with app.run_test() as pilot:
            result_holder = await self._push(pilot, app, picker_dir)

            modal = app.screen
            modal.query_one("#dir-path", Input).value = "~/project"
            await pilot.press("enter")
            await settle(pilot)

        assert result_holder["result"] == Path(os.path.abspath(sub))

    async def test_tree_highlight_while_unfocused_leaves_the_input_alone(
        self, fleet_env: Path, tmp_path: Path, picker_dir: Path
    ) -> None:
        """The regression itself (issue #486): Textual posts a
        ``NodeHighlighted`` for the tree's own root as soon as the
        background ``DirectoryTree`` load lands, with no user interaction
        at all. Posting the message directly (rather than waiting for the
        real load) exercises the same bubbling path
        ``on_tree_node_highlighted`` handles, deterministically."""
        from textual.widgets import Input, Tree

        other = tmp_path / "other"
        other.mkdir()

        app = FleetApp()
        async with app.run_test() as pilot:
            await self._push(pilot, app, picker_dir)

            modal = app.screen
            tree = modal.query_one("#dir-tree", Tree)
            assert not tree.has_focus

            tree.root.data = DirEntry(path=other)
            tree.post_message(Tree.NodeHighlighted(tree.root))
            await pilot.pause()

            assert modal.query_one("#dir-path", Input).value == str(picker_dir)

            await pilot.press("escape")
            await settle(pilot)

    async def test_tree_highlight_while_focused_mirrors_into_the_input(
        self, fleet_env: Path, tmp_path: Path, picker_dir: Path
    ) -> None:
        """The other half of the fix: a genuine highlight while the user is
        actually browsing the tree must still mirror -- otherwise the fix
        would just be "delete the handler."""
        from textual.widgets import Input, Tree

        other = tmp_path / "other"
        other.mkdir()

        app = FleetApp()
        async with app.run_test() as pilot:
            await self._push(pilot, app, picker_dir)

            modal = app.screen
            tree = modal.query_one("#dir-tree", Tree)
            tree.focus()
            # `has_focus` is a reactive the tree only sets once it processes
            # the `Focus` message `Screen.set_focus` posts, which is two
            # message-pump hops after `focus()` -- one for the deferred
            # `set_focus` callback, one for the event itself. Waiting on the
            # condition rather than on one `pilot.pause()` is what keeps
            # this off the "how fast is this machine" guess (see `_push`).
            await wait_for(
                pilot,
                lambda: tree.has_focus,
                message="the directory tree never took focus",
            )

            tree.root.data = DirEntry(path=other)
            tree.post_message(Tree.NodeHighlighted(tree.root))
            await pilot.pause()

            assert modal.query_one("#dir-path", Input).value == str(other)

            await pilot.press("escape")
            await settle(pilot)

    async def test_prefilled_input_survives_the_tree_loading(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        """Give the tree's root a child so this exercises a realistic load
        rather than an empty directory; the automatic root highlight fires
        either way."""
        from textual.widgets import Input, Tree

        # `current`'s parent must have children for the tree (rooted at the
        # parent) to load anything and post the automatic root highlight.
        current = tmp_path / "current"
        current.mkdir()
        (tmp_path / "sibling").mkdir()

        app = FleetApp()
        async with app.run_test() as pilot:
            await self._push(pilot, app, current)

            modal = app.screen
            tree = modal.query_one("#dir-tree", Tree)
            await wait_for(
                pilot,
                lambda: bool(tree.root.children),
                message="tree never finished its background directory load",
            )
            await pilot.pause()

            assert modal.query_one("#dir-path", Input).value == str(current)

            await pilot.press("escape")
            await settle(pilot)

    async def test_relative_input_resolves_against_current_directory(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        """Recommendation 2 (issue #477 review): a relative path typed into
        the picker must anchor on the directory the picker is currently
        showing (``self._current``), not the process cwd -- otherwise a
        sibling name typed while browsing ``/work/a`` resolves against
        wherever ``conductor fleet`` happened to be started from."""
        from textual.widgets import Input

        work = tmp_path / "work"
        work.mkdir()
        sibling_a = work / "a"
        sibling_a.mkdir()
        sibling_b = work / "b"
        sibling_b.mkdir()

        app = FleetApp()
        async with app.run_test() as pilot:
            result_holder = await self._push(pilot, app, sibling_a)

            modal = app.screen
            modal.query_one("#dir-path", Input).value = "b"
            await pilot.press("enter")
            await settle(pilot)

        assert result_holder["result"] == Path(os.path.abspath(sibling_b))

    async def test_valid_directory_dismisses_with_absolute_path(
        self, fleet_env: Path, tmp_path: Path, picker_dir: Path
    ) -> None:
        from textual.widgets import Input

        chosen = tmp_path / "chosen"
        chosen.mkdir()

        app = FleetApp()
        async with app.run_test() as pilot:
            result_holder = await self._push(pilot, app, picker_dir)

            modal = app.screen
            modal.query_one("#dir-path", Input).value = str(chosen)
            await pilot.press("enter")
            await settle(pilot)

            assert app.screen is not modal

        result = result_holder["result"]
        assert isinstance(result, Path)
        assert result == chosen
        assert result.is_absolute()

    async def test_escape_dismisses_with_none(self, fleet_env: Path, picker_dir: Path) -> None:
        app = FleetApp()
        async with app.run_test() as pilot:
            result_holder = await self._push(pilot, app, picker_dir)

            await pilot.press("escape")
            await settle(pilot)

        assert result_holder["result"] is None

    async def test_filter_paths_yields_directories_only(self, tmp_path: Path) -> None:
        a_dir = tmp_path / "a_dir"
        a_dir.mkdir()
        a_file = tmp_path / "a_file.txt"
        a_file.write_text("")

        tree = tui_actions._DirectoryOnlyTree(tmp_path)
        filtered = list(tree.filter_paths([a_dir, a_file]))

        assert filtered == [a_dir]


# ---------------------------------------------------------------------------
# change_launch_directory (issue #477)
# ---------------------------------------------------------------------------


class TestChangeLaunchDirectory:
    """The shared helper both the Runs and New Run screens' ``d``/``ctrl+d``
    bindings dispatch through."""

    async def test_applies_the_chosen_directory(self, fleet_env: Path, tmp_path: Path) -> None:
        from textual.widgets import Input

        chosen = tmp_path / "chosen"
        chosen.mkdir()

        app = FleetApp()
        async with app.run_test() as pilot:
            result_holder: dict[str, object] = {}

            async def _call() -> None:
                result_holder["result"] = await tui_actions.change_launch_directory(app)

            app.run_worker(_call())
            await pilot.pause()

            modal = app.screen
            modal.query_one("#dir-path", Input).value = str(chosen)
            await pilot.press("enter")
            await settle(pilot)

        assert app.launch_dir == chosen
        assert result_holder["result"] == chosen

    async def test_cancelling_leaves_launch_dir_unchanged(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        app = FleetApp()
        async with app.run_test() as pilot:
            original = app.launch_dir
            result_holder: dict[str, object] = {}

            async def _call() -> None:
                result_holder["result"] = await tui_actions.change_launch_directory(app)

            app.run_worker(_call())
            await pilot.pause()

            await pilot.press("escape")
            await settle(pilot)

        assert app.launch_dir == original
        assert result_holder["result"] is None


class TestGatePromptTokenIsCaptured:
    """Composed feedback stays bound to the prompt the operator saw (#700)."""

    async def test_token_survives_composition_and_retry_without_rediscovery(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        import dataclasses
        import time

        import httpx
        from textual.widgets import Input, Static

        from conductor.executor import questions as questions_mod

        record = _write_record(tmp_path, "run-token")
        gate = dataclasses.replace(
            _questions_gate(), prompt_id="ask:shown", deadline=time.time() + 600
        )
        post = _accepted_post()
        post.side_effect = [httpx.ConnectError("connection lost"), post.return_value]
        rediscover = Mock(side_effect=AssertionError("gate-status must not be re-read"))

        with patch("httpx.post", post), patch("httpx.get", rediscover):
            app = FleetApp()
            async with app.run_test(size=(80, 24)) as pilot:
                await settle(pilot)
                driver = _GateDriver(pilot, app)
                await driver.start(record, gate)
                await driver.choose(questions_mod.FREE_TEXT, gate)
                warning = str(app.screen.query_one("#gate-input-deadline", Static).render())
                assert "does not extend" in warning
                editor = app.screen.query_one("#gate-input-editor", Input)
                editor.value = "composed"
                await pilot.press("enter")
                await wait_for(
                    pilot,
                    lambda: isinstance(app.screen, tui_actions.GateInputModal)
                    and app.screen._retry,
                    message="failed submission did not reopen the draft",
                )
                await pilot.press("enter")
                outcome = await driver.finished()

        assert outcome.success  # type: ignore[attr-defined]
        assert [c.kwargs["json"]["prompt_id"] for c in post.call_args_list] == [
            "ask:shown",
            "ask:shown",
        ]
        rediscover.assert_not_called()
