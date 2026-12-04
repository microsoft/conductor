"""Tests for the grouped key list (``?``) -- :mod:`conductor.fleet.tui.screens.keys`
(issue #684).

The list is generated from the Runs screen's declared ``BINDINGS``, so these
pin that it covers every declaration (hidden, currently unavailable, and the
command palette included), groups and merges them, and that the modal opens,
closes, scrolls and leaves the Runs screen as it found it.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from textual.binding import Binding
from textual.command import CommandPalette
from textual.containers import VerticalScroll
from textual.widgets import DataTable

from conductor.fleet.records import RunRecord, write_run_record
from conductor.fleet.tui.app import FleetApp
from conductor.fleet.tui.screens.keys import (
    HELP_GROUPS,
    KeyBinding,
    KeysScreen,
    build_key_entries,
)
from conductor.fleet.tui.screens.runs import RunsScreen
from tests.test_fleet.conftest import settle, wait_for


@pytest.fixture()
def fleet_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate the run-record directories, mirroring ``test_tui_runs.py``."""
    home = tmp_path / "conductor_home"
    home.mkdir()
    monkeypatch.setenv("CONDUCTOR_HOME", str(home))

    legacy_dir = tmp_path / "legacy_runs"
    legacy_dir.mkdir()
    monkeypatch.setattr("conductor.cli.pid.pid_dir", lambda: legacy_dir)

    return home


def _write_record(tmp_path: Path, run_id: str, *, started_at: str) -> None:
    log = tmp_path / f"{run_id}.events.jsonl"
    log.write_text("")
    write_run_record(
        RunRecord(
            run_id=run_id,
            pid=os.getpid(),
            workflow_path=f"/tmp/{run_id}.yaml",
            workflow_name=run_id,
            started_at=started_at,
            event_log_path=str(log),
            port=8080,
            mode="bg",
            checkpoint_dir=None,
        )
    )


def _declared() -> list[Binding]:
    return [b if isinstance(b, Binding) else Binding(*b) for b in RunsScreen.BINDINGS]


def _painted(app: FleetApp, region: Any = None) -> str:
    strips = list(app.screen._compositor.render_strips())
    lines = ["".join(segment.text for segment in strip) for strip in strips]
    if region is None:
        return "\n".join(lines)
    return "\n".join(line[region.x : region.right] for line in lines[region.y : region.bottom])


async def _open_keys(pilot: Any, app: FleetApp) -> KeysScreen:
    await pilot.press("question_mark")
    await wait_for(
        pilot, lambda: isinstance(app.screen, KeysScreen), message="? never opened the key list"
    )
    screen = app.screen
    assert isinstance(screen, KeysScreen)
    return screen


class TestKeyEntries:
    def test_every_declared_runs_binding_is_listed(self) -> None:
        """Including `show=False` keys and `ctrl+p` -- the footer's omissions
        are exactly what this list is for."""
        entries = build_key_entries(RunsScreen.BINDINGS)
        listed = {action for entry in entries for action in entry.actions}
        declared = {b.action for b in _declared()}
        assert listed == declared
        assert any(not b.show for b in _declared())
        assert "app.command_palette" in listed

    def test_entries_are_grouped_in_order(self) -> None:
        entries = build_key_entries(RunsScreen.BINDINGS)
        groups = {group: [e.key for e in entries if e.group == group] for group in HELP_GROUPS}
        assert groups == {
            "Row": ["enter", "w", "k", "g", "x"],
            "Fleet": ["n", "d", "K", "h", "p", "r"],
            "View": [".", "?", "ctrl+p", "q"],
        }
        assert [e.group for e in entries] == sorted(
            (e.group for e in entries), key=HELP_GROUPS.index
        )

    def test_the_two_x_bindings_merge_without_losing_either_meaning(self) -> None:
        (entry,) = [e for e in build_key_entries(RunsScreen.BINDINGS) if e.key == "x"]
        assert entry.actions == ["hide", "unhide"]
        assert entry.label == "Hide/unhide"
        descriptions = [description for description, _ in entry.details]
        assert any(d.startswith("Hide ") for d in descriptions)
        assert any(d.startswith("Unhide ") for d in descriptions)
        assert all(availability for _, availability in entry.details)

    def test_entries_use_full_descriptions_from_the_declarations(self) -> None:
        by_action = {
            action: entry
            for entry in build_key_entries(RunsScreen.BINDINGS)
            for action in entry.actions
        }
        for binding in _declared():
            assert isinstance(binding, KeyBinding)
            assert binding.tooltip, f"{binding.key} has no full description"
            details = by_action[binding.action].details
            assert (binding.tooltip, binding.availability) in details

    def test_a_synthetic_declaration_is_generated_not_copied(self) -> None:
        synthetic = KeyBinding(
            "z", "zap", "Zap", show=False, tooltip="Zap the fleet.", help_group="Fleet"
        )
        entries = build_key_entries([*RunsScreen.BINDINGS, synthetic])
        (entry,) = [e for e in entries if e.key == "z"]
        assert entry.group == "Fleet"
        assert entry.details == [("Zap the fleet.", "")]

    def test_untagged_declarations_are_still_listed(self) -> None:
        entries = build_key_entries([("a", "alpha", "Alpha"), Binding("b", "beta", "Beta")])
        assert [(e.key, e.group, e.label) for e in entries] == [
            ("a", "View", "Alpha"),
            ("b", "View", "Beta"),
        ]


class TestKeysScreen:
    async def test_question_mark_opens_and_both_keys_close(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        _write_record(tmp_path, "run-old", started_at="2026-01-01T00:00:00+00:00")
        _write_record(tmp_path, "run-new", started_at="2026-02-01T00:00:00+00:00")

        app = FleetApp()
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            runs = app.screen
            assert isinstance(runs, RunsScreen)
            runs.query_one(DataTable).move_cursor(row=1)
            await pilot.pause()
            assert runs._selected_key() == "run-old"

            for close in ("escape", "question_mark"):
                await _open_keys(pilot, app)
                await pilot.press(close)
                await wait_for(
                    pilot,
                    lambda: app.screen is runs,
                    message=f"{close} did not close the key list",
                )
                assert runs._selected_key() == "run-old"

            # The command palette is still one keypress away.
            await pilot.press("ctrl+p")
            await wait_for(
                pilot,
                lambda: isinstance(app.screen, CommandPalette),
                message="ctrl+p no longer opens the command palette",
            )
            await pilot.press("escape")
            await pilot.pause()

    async def test_lists_unavailable_keys_and_the_hidden_state(
        self, fleet_env: Path, tmp_path: Path
    ) -> None:
        _write_record(tmp_path, "run-a", started_at="2026-01-01T00:00:00+00:00")

        app = FleetApp()
        async with app.run_test(size=(100, 60)) as pilot:
            await settle(pilot)
            await pilot.press("x")
            await settle(pilot)
            runs = app.screen
            assert isinstance(runs, RunsScreen)
            # Nothing is highlighted any more, so every row key is unavailable.
            for action in ("open_detail", "kill", "resolve_gate", "hide", "unhide"):
                assert runs.check_action(action, ()) is False

            keys = await _open_keys(pilot, app)
            await pilot.pause()
            painted = _painted(app, keys.query_one("#keys-dialog").region)
            for text in ("Row", "Fleet", "View", "Detail", "Gate", "Hide/unhide", "Kill all"):
                assert text in painted, f"{text!r} missing from the key list"
            assert "ctrl+p" in painted
            assert "Now off · 1 hidden live run(s)" in painted
            await pilot.press("escape")
            await pilot.pause()

            await pilot.press("full_stop")
            await settle(pilot)
            keys = await _open_keys(pilot, app)
            await pilot.pause()
            painted = _painted(app, keys.query_one("#keys-dialog").region)
            assert "Now on · 1 hidden live run(s)" in painted
            await pilot.press("escape")
            await pilot.pause()

    async def test_a_new_declaration_reaches_the_modal(
        self, fleet_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        synthetic = KeyBinding(
            "z", "zap", "Zap", show=False, tooltip="Zap the whole fleet.", help_group="Fleet"
        )
        monkeypatch.setattr(RunsScreen, "BINDINGS", [*RunsScreen.BINDINGS, synthetic])

        app = FleetApp()
        async with app.run_test(size=(100, 60)) as pilot:
            await settle(pilot)
            keys = await _open_keys(pilot, app)
            await pilot.pause()
            assert any(entry.key == "z" for entry in keys.entries)
            assert "Zap the whole fleet." in _painted(app, keys.query_one("#keys-dialog").region)
            await pilot.press("escape")
            await pilot.pause()

    async def test_the_list_scrolls_and_the_close_hint_stays_visible(self, fleet_env: Path) -> None:
        app = FleetApp()
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            keys = await _open_keys(pilot, app)
            await pilot.pause()

            dialog = keys.query_one("#keys-dialog")
            hint = keys.query_one("#keys-hint")
            scroll = keys.query_one("#keys-scroll", VerticalScroll)
            screen_region = app.screen.region
            assert dialog.region.width <= 80
            assert screen_region.contains_region(dialog.region)
            assert dialog.region.contains_region(hint.region)
            assert "close" in _painted(app, hint.region)
            # Too long for 24 rows, so it must scroll rather than clip.
            assert scroll.max_scroll_y > 0
            assert scroll.has_focus

            await pilot.press("end")
            await wait_for(
                pilot,
                lambda: scroll.scroll_y == scroll.max_scroll_y,
                message="the key list did not scroll",
            )
            assert "Quit" in _painted(app, scroll.region)
            assert "close" in _painted(app, hint.region)

            await pilot.press("escape")
            await pilot.pause()
            assert isinstance(app.screen, RunsScreen)
