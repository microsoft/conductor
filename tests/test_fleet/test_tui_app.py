"""Pilot tests for :class:`~conductor.fleet.tui.app.FleetApp`'s remote-session
detection wiring (issue #462 review), and its app-local hidden-run state
(issue #684).

The package-wide fixture in ``conftest.py`` sets ``CONDUCTOR_FLEET_NO_ANIM=1``
for every test in this package, which makes ``anim.disabled_reason()`` return
``None`` unconditionally and the ``self.notify(...)`` branch in
``FleetApp.on_mount`` unreachable -- these tests opt back out of that default
(the same way ``test_tui_splash.py`` and parts of ``test_tui_runs.py`` opt
back into animation) so the branch that only ever fires under RDP is
actually exercised somewhere in CI.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from textual.widgets import DataTable

from conductor.fleet.tui.app import FleetApp
from conductor.fleet.tui.screens.splash import SplashScreen
from tests.test_fleet.conftest import settle


@pytest.fixture()
def fleet_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate the run-record directories, mirroring ``test_tui_runs.py``'s
    fixture of the same name, so these pilot tests never scan the developer's
    real ``~/.conductor/``."""
    home = tmp_path / "conductor_home"
    home.mkdir()
    monkeypatch.setenv("CONDUCTOR_HOME", str(home))

    legacy_dir = tmp_path / "legacy_runs"
    legacy_dir.mkdir()
    monkeypatch.setattr("conductor.cli.pid.pid_dir", lambda: legacy_dir)

    return home


class TestRemoteSessionDetectionWiring:
    """`app.py::on_mount` reacts to `anim.disabled_reason()` by disabling
    Textual's own `App.animation_level` and telling the user why. The
    detection rules themselves (`is_remote_session`, `animations_enabled`,
    `disabled_reason`) are unit-tested in isolation in `test_tui_anim.py`;
    these tests cover the wiring those functions feed into.
    """

    async def test_detected_remote_session_disables_animation_and_notifies(
        self, fleet_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CONDUCTOR_FLEET_NO_ANIM", raising=False)
        monkeypatch.setenv("SESSIONNAME", "RDP-Tcp#0")

        app = FleetApp()
        async with app.run_test(notifications=True) as pilot:
            await settle(pilot)

            assert not isinstance(app.screen, SplashScreen), (
                "a detected remote session must skip the splash entirely"
            )
            assert app.animation_level == "none"
            assert len(app._notifications) == 1
            (notification,) = list(app._notifications)
            assert "RDP" in notification.message

    async def test_explicit_no_anim_disables_animation_without_a_notification(
        self, fleet_env: Path
    ) -> None:
        """`CONDUCTOR_FLEET_NO_ANIM` is left set by the package-wide fixture
        here, so this pins the other half of `disabled_reason`'s contract:
        an explicit opt-out disables animation exactly like detection does,
        but must never produce the notification reserved for detection."""
        app = FleetApp()
        async with app.run_test(notifications=True) as pilot:
            await settle(pilot)

            assert not isinstance(app.screen, SplashScreen)
            assert app.animation_level == "none"
            assert len(app._notifications) == 0

    @pytest.mark.usefixtures("hold_splash")
    async def test_forced_on_animation_shows_splash_without_a_notification(
        self, fleet_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CONDUCTOR_FLEET_NO_ANIM", raising=False)
        monkeypatch.setenv("CONDUCTOR_FLEET_ANIM", "1")
        monkeypatch.setenv("SESSIONNAME", "RDP-Tcp#0")

        app = FleetApp()
        async with app.run_test(notifications=True) as pilot:
            await pilot.pause()

            assert isinstance(app.screen, SplashScreen)
            assert len(app._notifications) == 0


class TestHiddenRunState:
    """`FleetApp.hidden_run_ids` / `show_hidden` (issue #684): app-local,
    process-lifetime visibility state with named mutation sites."""

    def test_defaults(self) -> None:
        app = FleetApp()
        assert app.hidden_run_ids == set()
        assert app.show_hidden is False

    def test_instances_do_not_share_state(self) -> None:
        first, second = FleetApp(), FleetApp()
        assert first.hidden_run_ids is not second.hidden_run_ids
        first.hide_run("run-a")
        first.toggle_show_hidden()
        assert second.hidden_run_ids == set()
        assert second.show_hidden is False

    def test_named_mutations(self) -> None:
        app = FleetApp()
        assert app.hide_run("run-a") is True
        assert app.hide_run("run-a") is False
        assert app.hidden_run_ids == {"run-a"}
        assert app.unhide_run("run-b") is False
        assert app.unhide_run("run-a") is True
        assert app.hidden_run_ids == set()
        assert app.toggle_show_hidden() is True
        assert app.show_hidden is True
        assert app.toggle_show_hidden() is False
        assert app.show_hidden is False

    def test_empty_ids_are_rejected(self) -> None:
        app = FleetApp()
        assert app.hide_run("") is False
        assert app.hidden_run_ids == set()
        app.hide_run("run-a")
        assert app.unhide_run("") is False
        assert app.hidden_run_ids == {"run-a"}

    async def test_state_survives_navigation_and_resets_with_a_new_app(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        from conductor.fleet.records import RunRecord, write_run_record
        from conductor.fleet.tui.screens.history import HistoryScreen
        from conductor.fleet.tui.screens.keys import KeysScreen
        from conductor.fleet.tui.screens.runs import RunsScreen

        log = tmp_path / "run-a.events.jsonl"
        log.write_text("")
        write_run_record(
            RunRecord(
                run_id="run-a",
                pid=os.getpid(),
                workflow_path="/tmp/alpha.yaml",
                workflow_name="alpha",
                started_at="2026-01-01T00:00:00+00:00",
                event_log_path=str(log),
                port=8080,
                mode="bg",
                checkpoint_dir=None,
            )
        )

        app = FleetApp()
        async with app.run_test() as pilot:
            await settle(pilot)
            await pilot.press("x")
            await pilot.press("full_stop")
            await settle(pilot)
            assert app.hidden_run_ids == {"run-a"}
            assert app.show_hidden is True

            await pilot.press("h")
            await settle(pilot)
            assert isinstance(app.screen, HistoryScreen)
            await pilot.press("escape")
            await settle(pilot)
            await pilot.press("question_mark")
            await pilot.pause()
            assert isinstance(app.screen, KeysScreen)
            await pilot.press("escape")
            await settle(pilot)

            screen = app.screen
            assert isinstance(screen, RunsScreen)
            assert app.hidden_run_ids == {"run-a"}
            assert app.show_hidden is True
            assert "hidden" in screen.query_one(DataTable).get_row("run-a")[0].plain

        fresh = FleetApp()
        async with fresh.run_test() as pilot:
            await settle(pilot)
            assert fresh.hidden_run_ids == set()
            assert fresh.show_hidden is False
            screen = fresh.screen
            assert isinstance(screen, RunsScreen)
            assert screen.query_one(DataTable).row_count == 1
