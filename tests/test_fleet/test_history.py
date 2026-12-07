"""Tests for ``conductor.fleet.history`` (Fleet Manager E14).

Covers:
- A log ending in ``workflow_completed`` classifies as ``"completed"``.
- A log ending in ``workflow_failed`` classifies as ``"failed"``.
- A log with no terminal event at all classifies as ``"unknown"`` --
  **never** as ``"running"`` (the core constraint this epic exists to
  enforce: a non-terminal log is not evidence of a live run).
- Token/cost totals are summed the same way ``fleet.summary`` does,
  including the unpriced-agent count.
- The returned list is bounded by the retention ``keep_last`` setting
  (both the explicit override and the settings-driven default), sorted
  newest-first by mtime.
- A corrupt/unreadable log is skipped rather than aborting the whole scan.
- The workflow name and run id are recovered from the standard
  ``conductor-<name>-<ts>-<run_id>.events.jsonl`` filename shape.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import tempfile
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import conductor.fleet.history as history_module
import conductor.fleet.summary as summary_module
from conductor.billing import AggregateBilling
from conductor.fleet.history import (
    HistoryEntry,
    _CorruptEventLogError,
    _read_full_log,
    _scan_history_events,
    build_history_entries,
)
from conductor.fleet.retention import event_log_root

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def temp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect ``event_log_root()`` to an isolated directory.

    Mirrors ``tests/test_fleet/test_retention.py``'s own fixture -- patches
    ``tempfile.gettempdir`` directly rather than the ``TMPDIR`` env var,
    since ``tempfile`` caches its resolved directory per-process.
    """
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    return event_log_root()


@pytest.fixture()
def terminal_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect the run-record directory (and thus ``terminal_records_dir()``)
    to an isolated location, mirroring ``tests/test_fleet/test_records.py``'s
    own fixture -- so E4-T4's enrichment tests never touch the developer's
    real ``~/.conductor/``.
    """
    home = tmp_path / "conductor_home"
    home.mkdir()
    monkeypatch.setenv("CONDUCTOR_HOME", str(home))
    return home


def _write_terminal_record(
    run_id: str,
    *,
    status: str = "success",
    workflow: str = "/tmp/my-workflow.yaml",
    output: dict[str, Any] | None = None,
    error_type: str | None = None,
    error_message: str | None = None,
    billing: AggregateBilling | None = None,
    service: dict[str, str] | None = None,
) -> None:
    """Write a terminal run record via the real ``write_terminal_record``,
    matching E2's ``TerminalRunRecord``/``write_terminal_record`` contract
    (see ``tests/test_fleet/test_terminal_records.py``)."""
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
            billing=billing,
            service=service,
        )
    )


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


# ---------------------------------------------------------------------------
# Terminal-event classification (E14-T1)
# ---------------------------------------------------------------------------


class TestOutcomeClassification:
    def test_completed_log_classifies_as_completed(self, temp_root: Path) -> None:
        _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
                _event("workflow_completed", {"elapsed": 42.0}, ts=1042.0),
            ],
        )

        entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].outcome == "completed"

    def test_failed_log_classifies_as_failed(self, temp_root: Path) -> None:
        _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
                _event("workflow_failed", {"error_type": "ValueError"}, ts=1010.0),
            ],
        )

        entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].outcome == "failed"

    def test_log_with_no_terminal_event_is_unknown_never_running(self, temp_root: Path) -> None:
        """The core constraint (acceptance criterion): a log with no
        terminal event must never be presented as "running" -- it is
        "unknown", regardless of whether the process behind it happens to
        still be alive."""
        _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
                _event("agent_started", {"agent_name": "helper"}, ts=1001.0),
            ],
        )

        entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].outcome == "unknown"
        assert entries[0].outcome != "running"

    def test_empty_log_is_unknown(self, temp_root: Path) -> None:
        _write_log(temp_root, lines=[])

        entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].outcome == "unknown"

    def test_garbled_content_is_skipped_not_shown_as_unknown(self, temp_root: Path) -> None:
        """A non-empty log containing only malformed (non-JSON) line
        content is corrupt, not "legitimately empty" -- E14-T4 requires a
        corrupt log to be skipped from the returned list entirely, never
        presented as an ordinary "unknown" entry (E14 review round 2)."""
        path = temp_root / "conductor-garbled-20260101-120000-cafef00d.events.jsonl"
        path.write_bytes(b"not json at all\n\x00\x01binary garbage\n")

        entries = build_history_entries()

        assert entries == []

    def test_one_parseable_line_among_garbage_is_not_corrupt(self, temp_root: Path) -> None:
        """A mix of unparseable and parseable lines is tolerated -- only
        an *entirely* unparseable, non-empty log counts as corrupt
        (`saw_nonblank_line and not yielded_any`). The one good line must
        still produce a normal entry, not a skipped/corrupt one."""
        path = temp_root / "conductor-mixed-20260101-120000-cafef00d.events.jsonl"
        path.write_bytes(
            b"not json at all\n"
            + _event("workflow_started", {"name": "my-workflow"}, ts=1000.0).encode()
            + b"\nmore garbage\n"
        )

        entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].outcome == "unknown"


# ---------------------------------------------------------------------------
# Token/cost totals (mirrors fleet.summary's own accounting)
# ---------------------------------------------------------------------------


class TestTokenCostTotals:
    def test_sums_tokens_and_cost_across_completed_agents(self, temp_root: Path) -> None:
        _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
                _event(
                    "agent_completed",
                    {"agent_name": "a", "tokens": 100, "cost_usd": 0.05},
                    ts=1010.0,
                ),
                _event(
                    "agent_completed",
                    {"agent_name": "b", "tokens": 200, "cost_usd": 0.10},
                    ts=1020.0,
                ),
                _event("workflow_completed", {"elapsed": 42.0}, ts=1042.0),
            ],
        )

        entries = build_history_entries()

        assert entries[0].total_tokens == 300
        assert entries[0].total_cost_usd == pytest.approx(0.15)
        assert entries[0].unpriced_agent_count == 0
        assert entries[0].has_unpriced is False

    def test_unpriced_completed_agent_is_counted_not_summed_as_zero(self, temp_root: Path) -> None:
        _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
                _event(
                    "agent_completed",
                    {"agent_name": "a", "tokens": 100, "cost_usd": None},
                    ts=1010.0,
                ),
                _event("workflow_completed", {"elapsed": 42.0}, ts=1042.0),
            ],
        )

        entries = build_history_entries()

        assert entries[0].total_tokens == 100
        assert entries[0].total_cost_usd is None
        assert entries[0].unpriced_agent_count == 1
        assert entries[0].has_unpriced is True


# ---------------------------------------------------------------------------
# Duration
# ---------------------------------------------------------------------------


class TestDuration:
    def test_prefers_the_engine_reported_elapsed(self, temp_root: Path) -> None:
        _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
                _event("workflow_completed", {"elapsed": 42.0}, ts=1999.0),
            ],
        )

        entries = build_history_entries()

        assert entries[0].duration_seconds == pytest.approx(42.0)

    def test_falls_back_to_started_minus_ended_when_no_elapsed_field(self, temp_root: Path) -> None:
        _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
                _event("workflow_failed", {"error_type": "ValueError"}, ts=1010.0),
            ],
        )

        entries = build_history_entries()

        assert entries[0].duration_seconds == pytest.approx(10.0)

    def test_none_when_neither_is_available(self, temp_root: Path) -> None:
        _write_log(temp_root, lines=[_event("agent_started", {"agent_name": "a"}, ts=1000.0)])

        entries = build_history_entries()

        assert entries[0].duration_seconds is None


# ---------------------------------------------------------------------------
# Filename parsing (workflow name / run id)
# ---------------------------------------------------------------------------


class TestFilenameParsing:
    def test_recovers_workflow_name_and_run_id_from_filename(self, temp_root: Path) -> None:
        _write_log(temp_root, name="my-workflow", run_id="deadbeef", lines=[])

        entries = build_history_entries()

        assert entries[0].workflow_name == "my-workflow"
        assert entries[0].run_id == "deadbeef"

    def test_workflow_name_with_hyphens_recovered_correctly(self, temp_root: Path) -> None:
        """The workflow-name segment itself may contain hyphens (a common
        workflow-file-stem convention); only the fixed-format timestamp and
        hex run-id segments anchor the parse from the right."""
        _write_log(temp_root, name="simple-qa-bot", run_id="cafe1234", lines=[])

        entries = build_history_entries()

        assert entries[0].workflow_name == "simple-qa-bot"
        assert entries[0].run_id == "cafe1234"

    def test_unrecognized_filename_shape_falls_back_to_stem(self, temp_root: Path) -> None:
        """An unrelated file that happens to match the glob (e.g. a
        hand-crafted or legacy-shaped file) still produces a usable entry
        rather than being dropped outright."""
        path = temp_root / "conductor-not-the-expected-shape.events.jsonl"
        path.write_text("")

        entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].run_id is None

    def test_hyphenated_run_id_recovered_correctly(self, temp_root: Path) -> None:
        """A run id containing ``-``/``_`` (issue #435's broadened
        ``conductor.run_id`` contract) still round-trips through the
        filename parser -- without anchoring on the fixed-format timestamp,
        a hyphenated run id could otherwise be split apart and lost."""
        _write_log(temp_root, name="my-workflow", run_id="nightly-run_7", lines=[])

        entries = build_history_entries()

        assert entries[0].workflow_name == "my-workflow"
        assert entries[0].run_id == "nightly-run_7"


# ---------------------------------------------------------------------------
# Bounded by retention (E14-T2's acceptance criterion)
# ---------------------------------------------------------------------------


class TestBoundedByRetention:
    def test_explicit_keep_last_bounds_the_list(self, temp_root: Path) -> None:
        now = time.time()
        for i in range(5):
            path = _write_log(temp_root, name=f"wf{i}", run_id=f"{i:08x}", lines=[])
            # Stagger mtimes so sort order is deterministic (newest last
            # created -> should sort first).
            import os

            os.utime(path, (now + i, now + i))

        entries = build_history_entries(keep_last=2)

        assert len(entries) == 2
        assert entries[0].workflow_name == "wf4"
        assert entries[1].workflow_name == "wf3"

    def test_keep_last_less_than_one_means_unbounded(self, temp_root: Path) -> None:
        """Mirrors ``prune_event_logs``'s own ``keep_last < 1`` semantics:
        a non-positive value means "don't bound", not "show nothing"."""
        for i in range(3):
            _write_log(temp_root, name=f"wf{i}", run_id=f"{i:08x}", lines=[])

        entries = build_history_entries(keep_last=0)

        assert len(entries) == 3

    def test_default_keep_last_reads_from_settings(self, temp_root: Path) -> None:
        for i in range(5):
            _write_log(temp_root, name=f"wf{i}", run_id=f"{i:08x}", lines=[])

        with patch("conductor.fleet.history._resolve_keep_last", return_value=3):
            entries = build_history_entries()

        assert len(entries) == 3

    def test_malformed_settings_falls_back_to_a_default_bound(self, temp_root: Path) -> None:
        """A broken ``~/.conductor/config.toml`` must not crash the History
        screen -- mirrors ``maybe_prune_event_logs``'s own
        never-break-on-bad-settings contract."""
        for i in range(3):
            _write_log(temp_root, name=f"wf{i}", run_id=f"{i:08x}", lines=[])

        with patch("conductor.settings.load_settings", side_effect=Exception("boom")):
            entries = build_history_entries()

        assert len(entries) == 3


# ---------------------------------------------------------------------------
# Corrupt / unreadable logs are skipped, not fatal (E14-T4)
# ---------------------------------------------------------------------------


class TestCorruptLogSkipped:
    def test_one_bad_file_does_not_abort_the_whole_scan(self, temp_root: Path) -> None:
        _write_log(
            temp_root,
            name="good-one",
            run_id="00000001",
            lines=[
                _event("workflow_started", {"name": "good-one"}, ts=1000.0),
                _event("workflow_completed", {"elapsed": 5.0}, ts=1005.0),
            ],
        )
        _write_log(temp_root, name="bad-one", run_id="00000002", lines=[])

        # Monkeypatch the module-level per-file builder to raise only for
        # the "bad-one" path, proving that specific failure is contained
        # and does not prevent the other (good) file from being returned.
        original_build_entry = history_module._build_entry

        def _flaky_build_entry(path: Path):
            if "bad-one" in path.name:
                raise RuntimeError("simulated corruption")
            return original_build_entry(path)

        with patch.object(history_module, "_build_entry", side_effect=_flaky_build_entry):
            entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].workflow_name == "good-one"

    def test_unreadable_directory_root_never_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Even a total failure resolving/scanning the event-log root
        degrades to an empty list rather than propagating."""
        monkeypatch.setattr(
            "conductor.fleet.history.event_log_root",
            lambda: (_ for _ in ()).throw(RuntimeError("boom")),
        )

        entries = build_history_entries()

        assert entries == []

    def test_unreadable_individual_file_is_skipped_not_shown_as_unknown(
        self, temp_root: Path
    ) -> None:
        """A log that cannot even be opened (permission denied, vanished
        mid-scan, any other OSError) must be omitted from the returned
        list entirely -- never presented as a fabricated "unknown" entry
        with zero totals, which would misrepresent a read failure as
        legitimate (if inconclusive) retrospective data (E14 review round 1)."""
        _write_log(
            temp_root,
            name="good-one",
            run_id="00000001",
            lines=[
                _event("workflow_started", {"name": "good-one"}, ts=1000.0),
                _event("workflow_completed", {"elapsed": 5.0}, ts=1005.0),
            ],
        )
        unreadable = _write_log(temp_root, name="unreadable-one", run_id="00000002", lines=[])

        import builtins

        real_open = builtins.open

        def _flaky_open(file, *args, **kwargs):
            if str(file) == str(unreadable):
                raise PermissionError("simulated permission denied")
            return real_open(file, *args, **kwargs)

        with patch("builtins.open", side_effect=_flaky_open):
            entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].workflow_name == "good-one"

    def test_empty_but_readable_log_is_unknown_not_skipped(self, temp_root: Path) -> None:
        """A genuinely empty log (no non-blank lines at all) is
        legitimate data -- readable, with nothing recorded yet -- and
        must still produce a normal "unknown" entry, distinct from both
        an unreadable file and a non-empty-but-corrupt one (E14 review
        round 1 / round 2)."""
        _write_log(temp_root, name="empty-one", lines=[])

        entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].outcome == "unknown"

    def test_non_empty_corrupt_log_is_skipped(self, temp_root: Path) -> None:
        """A non-empty log whose lines all fail to parse as JSON is
        corrupt, not empty -- it must be skipped from the returned list
        entirely, distinguishing it from the genuinely-empty case above
        (E14 review round 2)."""
        path = temp_root / "conductor-corrupt-20260101-120000-cafef00d.events.jsonl"
        path.write_bytes(b"not json at all\n\x00\x01binary garbage\n")

        entries = build_history_entries()

        assert entries == []


# ---------------------------------------------------------------------------
# Non-finite numeric data is rejected, not allowed to crash rendering
# (E14 review round 1)
# ---------------------------------------------------------------------------


class TestNonFiniteNumericDataRejected:
    def test_nan_infinity_timestamps_are_ignored(self, temp_root: Path) -> None:
        """A NaN/Infinity timestamp -- valid JSON, never a legitimate Unix
        time -- must not become ``started_at``/``ended_at``, which would
        later crash duration formatting (``int(nan)``/``int(inf)`` both
        raise)."""
        _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=float("nan")),
                _event("workflow_completed", {"elapsed": 5.0}, ts=float("inf")),
            ],
        )

        entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].started_at is None
        assert entries[0].ended_at is None
        # The engine-reported elapsed is still finite and used directly.
        assert entries[0].duration_seconds == 5.0

    def test_non_finite_elapsed_falls_back_to_none(self, temp_root: Path) -> None:
        _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
                _event("workflow_completed", {"elapsed": float("nan")}, ts=1005.0),
            ],
        )

        entries = build_history_entries()

        assert len(entries) == 1
        # No finite elapsed, but started_at/ended_at are both known and
        # finite, so duration falls back to their difference.
        assert entries[0].duration_seconds == 5.0

    def test_non_finite_tokens_and_cost_are_ignored(self, temp_root: Path) -> None:
        _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
                _event(
                    "agent_completed",
                    {"agent_name": "a", "tokens": float("inf"), "cost_usd": float("nan")},
                    ts=1001.0,
                ),
                _event("workflow_completed", {"elapsed": 5.0}, ts=1005.0),
            ],
        )

        entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].total_tokens == 0
        assert entries[0].total_cost_usd is None


# ---------------------------------------------------------------------------
# Full stream-scan (not a byte-bounded tail read) (E14 review round 1)
# ---------------------------------------------------------------------------


class TestFullStreamScan:
    def test_token_cost_event_beyond_512kib_from_the_start_is_not_omitted(
        self, temp_root: Path
    ) -> None:
        """A token/cost-bearing ``agent_completed`` near the *start* of a
        log larger than the old 512 KiB tail-read window must still be
        counted -- a byte-capped tail read would have silently dropped
        it, presenting a genuinely completed run with an incomplete
        total (E14 review round 1)."""
        padding_event = _event("agent_message", {"content": "x" * 2000})
        lines = [
            _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
            _event(
                "agent_completed",
                {"agent_name": "early-agent", "tokens": 500, "cost_usd": 0.05},
                ts=1001.0,
            ),
        ]
        # Pad well past 512 KiB so the old tail-bounded reader would have
        # discarded the early agent_completed event above.
        while sum(len(line) + 1 for line in lines) < 600 * 1024:
            lines.append(padding_event)
        lines.append(_event("workflow_completed", {"elapsed": 42.0}, ts=1042.0))

        _write_log(temp_root, lines=lines)

        entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].outcome == "completed"
        assert entries[0].total_tokens == 500
        assert entries[0].total_cost_usd == 0.05

    def test_oversized_terminal_event_is_not_discarded(self, temp_root: Path) -> None:
        """A ``workflow_completed`` whose own line -- or whose position in
        the file -- would have fallen outside a 512 KiB tail window (e.g.
        because a huge earlier payload pushed the file past that size)
        must still be found and classified correctly."""
        padding_event = _event("agent_message", {"content": "x" * 2000})
        lines = [_event("workflow_started", {"name": "my-workflow"}, ts=1000.0)]
        while sum(len(line) + 1 for line in lines) < 520 * 1024:
            lines.append(padding_event)
        lines.append(_event("workflow_completed", {"elapsed": 42.0}, ts=1042.0))

        _write_log(temp_root, lines=lines)

        entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].outcome == "completed"
        assert entries[0].duration_seconds == 42.0


# ---------------------------------------------------------------------------
# Display cap is independent of the retention keep_last bound
# (E14 review round 1)
# ---------------------------------------------------------------------------


class TestDisplayCapIndependentOfRetentionSetting:
    def test_keep_last_less_than_one_still_bounds_the_display(self, temp_root: Path) -> None:
        """``keep_last < 1`` means "don't prune" to the retention sweep,
        but the History screen itself must never grow without limit --
        the display cap applies independently of that setting (E14
        review round 1)."""
        import conductor.fleet.history as history_module

        with patch.object(history_module, "_MAX_HISTORY_ENTRIES", 3):
            for i in range(10):
                _write_log(temp_root, name=f"wf{i}", run_id=f"{i:08x}", lines=[])

            entries = build_history_entries(keep_last=0)

        assert len(entries) == 3


# ---------------------------------------------------------------------------
# Resumed runs: a new root workflow_started resets stale terminal state
# (E14 review round 1)
# ---------------------------------------------------------------------------


class TestResumedRunResetsTerminalState:
    def test_activity_after_an_earlier_terminal_event_resets_to_unknown(
        self, temp_root: Path
    ) -> None:
        """A resumed run (no dashboard attached) appends a fresh
        ``workflow_started`` after an earlier ``workflow_failed`` without
        the engine's own re-emit being suppressed -- the scanner must
        treat that as a new execution attempt and stop reporting the
        stale prior outcome until this attempt's own terminal event (if
        any) appears."""
        _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
                _event("workflow_failed", {"error_type": "ValueError"}, ts=1010.0),
                # Resume: a second root-level workflow_started, then more
                # activity with no terminal event of its own yet.
                _event("workflow_started", {"name": "my-workflow"}, ts=2000.0),
                _event("agent_started", {"agent_name": "helper"}, ts=2001.0),
            ],
        )

        entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].outcome == "unknown"
        assert entries[0].ended_at is None

    def test_a_resumed_attempts_own_terminal_event_is_used(self, temp_root: Path) -> None:
        """Once the resumed attempt reaches its own terminal event, that
        (not the earlier, superseded one) is what the entry reports."""
        _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
                _event("workflow_failed", {"error_type": "ValueError"}, ts=1010.0),
                _event("workflow_started", {"name": "my-workflow"}, ts=2000.0),
                _event("workflow_completed", {"elapsed": 55.0}, ts=2055.0),
            ],
        )

        entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].outcome == "completed"
        assert entries[0].duration_seconds == 55.0

    def test_started_at_is_the_latest_generations_not_the_first(self, temp_root: Path) -> None:
        """Issue #485, Q2: `started_at` is not itself a displayed column,
        but it feeds `duration_seconds`'s fallback, so a resumed run's
        entry must not span the idle gap between the original attempt
        and its resume."""
        _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
                _event("workflow_failed", {"error_type": "ValueError"}, ts=1010.0),
                _event("workflow_started", {"name": "my-workflow"}, ts=2000.0),
                _event("workflow_completed", {"elapsed": 55.0}, ts=2055.0),
            ],
        )

        entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].started_at == 2000.0

    def test_resumed_then_failed_duration_measures_the_latest_generation_only(
        self, temp_root: Path
    ) -> None:
        """A resumed-then-failed run has no engine-reported `elapsed`
        (`workflow_failed` carries none), so `duration_seconds` falls back
        to `ended_at - started_at` -- which must not span the idle gap
        between the original attempt (far in the past) and the resume
        that actually failed (issue #485, Q2)."""
        _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
                _event("workflow_failed", {"error_type": "ValueError"}, ts=1010.0),
                # A long idle gap before the resume -- if `started_at`
                # were still the first generation's, duration_seconds
                # would (wrongly) include this gap.
                _event("workflow_started", {"name": "my-workflow"}, ts=100_000.0),
                _event("workflow_failed", {"error_type": "RuntimeError"}, ts=100_005.0),
            ],
        )

        entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].outcome == "failed"
        assert entries[0].started_at == 100_000.0
        assert entries[0].ended_at == 100_005.0
        assert entries[0].duration_seconds == pytest.approx(5.0)

    def test_a_nested_subworkflow_start_is_not_mistaken_for_a_resume(self, temp_root: Path) -> None:
        """A nested sub-workflow's own `workflow_started` (`subworkflow_path`
        stamped) must not be treated as a root resume boundary -- it would
        otherwise wrongly reset `started_at` (Q2) and, before this guard
        moved `started_at`'s assignment out of the `else` branch, could
        overwrite it where first-wins previously made that impossible."""
        _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
                _event("agent_started", {"agent_name": "a"}, ts=1001.0),
                _event(
                    "workflow_started",
                    {"name": "sub", "subworkflow_path": ["sub"]},
                    ts=1500.0,
                ),
                _event(
                    "workflow_completed",
                    {"subworkflow_path": ["sub"]},
                    ts=1800.0,
                ),
                _event("workflow_failed", {"error_type": "ValueError"}, ts=2000.0),
            ],
        )

        entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].outcome == "failed"
        assert entries[0].started_at == 1000.0
        assert entries[0].ended_at == 2000.0


# ---------------------------------------------------------------------------
# Continue-as-new generations (issue #669)
# ---------------------------------------------------------------------------


def _run_continued(generation: int, *, ts: float) -> str:
    """A `run_continued` marker whose lifetime totals restate earlier completions."""
    return _event(
        "run_continued",
        {
            "generation": generation,
            "previous_generation": generation - 1,
            "from_agent": "loop",
            "entry_point": "work",
            "carried_inputs": [],
            "lifetime_usage": {"total_tokens": 999_999, "cost_usd": 999.0},
        },
        ts=ts,
    )


class TestContinuedRunGenerations:
    def test_a_continuation_marker_is_not_terminal(self, temp_root: Path) -> None:
        _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "wf", "generation": 1}, ts=1000.0),
                _event("agent_completed", {"agent_name": "work", "generation": 1}, ts=1001.0),
                _run_continued(2, ts=1002.0),
                _event("agent_started", {"agent_name": "work", "generation": 2}, ts=1003.0),
            ],
        )

        [entry] = build_history_entries()

        assert entry.outcome == "unknown"
        assert entry.ended_at is None
        assert entry.generation == 2

    def test_final_outcome_and_duration_span_every_in_process_generation(
        self, temp_root: Path
    ) -> None:
        """`run_continued` is not a new process start, so the duration
        fallback measures from the attempt's `workflow_started`, not from
        the latest marker."""
        _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "wf", "generation": 1}, ts=1000.0),
                _run_continued(2, ts=1100.0),
                _run_continued(3, ts=1200.0),
                _event("workflow_failed", {"generation": 3}, ts=1300.0),
            ],
        )

        [entry] = build_history_entries()

        assert entry.outcome == "failed"
        assert entry.started_at == 1000.0
        assert entry.duration_seconds == pytest.approx(300.0)
        assert entry.generation == 3

    def test_a_resume_after_continuations_still_marks_a_new_attempt(self, temp_root: Path) -> None:
        _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "wf", "generation": 1}, ts=1000.0),
                _run_continued(2, ts=1100.0),
                _event("workflow_failed", {"generation": 2}, ts=1200.0),
                _event("workflow_started", {"name": "wf", "generation": 2}, ts=5000.0),
                _event("workflow_completed", {"generation": 2}, ts=5010.0),
            ],
        )

        [entry] = build_history_entries()

        assert entry.outcome == "completed"
        assert entry.started_at == 5000.0
        assert entry.duration_seconds == pytest.approx(10.0)

    def test_usage_is_summed_from_completions_never_from_the_marker(self, temp_root: Path) -> None:
        _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "wf", "generation": 1}, ts=1000.0),
                _event(
                    "agent_completed",
                    {"agent_name": "work", "tokens": 100, "cost_usd": 0.5, "generation": 1},
                    ts=1001.0,
                ),
                _run_continued(2, ts=1002.0),
                _event(
                    "agent_completed",
                    {"agent_name": "work", "tokens": 40, "cost_usd": 0.25, "generation": 2},
                    ts=1003.0,
                ),
                _event("workflow_completed", {"generation": 2}, ts=1004.0),
            ],
        )

        [entry] = build_history_entries()

        assert entry.total_tokens == 140
        assert entry.total_cost_usd == pytest.approx(0.75)

    def test_a_legacy_log_has_no_generation(self, temp_root: Path) -> None:
        _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "wf"}, ts=1000.0),
                _event("workflow_completed", {}, ts=1001.0),
            ],
        )

        [entry] = build_history_entries()

        assert entry.generation is None


# ---------------------------------------------------------------------------
# HistoryEntry shape
# ---------------------------------------------------------------------------


class TestHistoryEntryShape:
    def test_entry_carries_the_path(self, temp_root: Path) -> None:
        path = _write_log(temp_root, lines=[])

        entries = build_history_entries()

        assert isinstance(entries[0], HistoryEntry)
        assert entries[0].path == path


# ---------------------------------------------------------------------------
# Terminal-record enrichment (MCP server plan E4-T4): output/error_type/
# error_message are joined onto the log-derived entry by run_id, never
# replacing the outcome the log scan already produced.
# ---------------------------------------------------------------------------


class TestTerminalRecordEnrichment:
    def test_matching_record_enriches_output_never_replaces_outcome(
        self, temp_root: Path, terminal_env: Path
    ) -> None:
        _write_log(
            temp_root,
            run_id="cafe0001",
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
                _event("workflow_completed", {"elapsed": 5.0}, ts=1005.0),
            ],
        )
        _write_terminal_record("cafe0001", status="success", output={"answer": "42"})

        entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].output == {"answer": "42"}
        assert entries[0].error_type is None
        assert entries[0].error_message is None
        # The join is additive -- outcome still comes from the event log,
        # not the terminal record's own status field.
        assert entries[0].outcome == "completed"

    def test_failed_run_carries_error_type_and_message(
        self, temp_root: Path, terminal_env: Path
    ) -> None:
        _write_log(
            temp_root,
            run_id="cafe0002",
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
                _event("workflow_failed", {"error_type": "ValueError"}, ts=1010.0),
            ],
        )
        _write_terminal_record(
            "cafe0002", status="failed", error_type="ValueError", error_message="boom"
        )

        entries = build_history_entries()

        assert entries[0].outcome == "failed"
        assert entries[0].error_type == "ValueError"
        assert entries[0].error_message == "boom"

    def test_no_matching_terminal_record_keeps_fields_none(
        self, temp_root: Path, terminal_env: Path
    ) -> None:
        """A pre-upgrade or crashed run has no terminal record at all --
        the row must keep working with the new fields at their defaults."""
        _write_log(
            temp_root,
            run_id="cafe0003",
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
                _event("workflow_completed", {"elapsed": 5.0}, ts=1005.0),
            ],
        )

        entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].output == {}
        assert entries[0].error_type is None
        assert entries[0].error_message is None

    def test_unrecognized_filename_never_attempts_the_lookup(
        self, temp_root: Path, terminal_env: Path
    ) -> None:
        """An entry whose ``run_id`` is ``None`` (an unrecognized filename)
        must not be dropped -- enrichment is skipped, not fatal."""
        path = temp_root / "conductor-not-the-expected-shape.events.jsonl"
        path.write_text("")

        entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].run_id is None
        assert entries[0].output == {}
        assert entries[0].error_type is None

    def test_corrupt_terminal_record_does_not_drop_the_row(
        self, temp_root: Path, terminal_env: Path
    ) -> None:
        """A terminal record that fails to parse must not turn a
        displayable history row into a dropped one."""
        _write_log(
            temp_root,
            run_id="cafe0004",
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
                _event("workflow_completed", {"elapsed": 5.0}, ts=1005.0),
            ],
        )
        from conductor.fleet.records import terminal_records_dir

        (terminal_records_dir() / "cafe0004.json").write_text("{not json")

        entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].output == {}
        assert entries[0].error_type is None

    def test_terminal_record_read_failure_does_not_raise(
        self, temp_root: Path, terminal_env: Path
    ) -> None:
        """Any unexpected failure reading the terminal record is swallowed
        -- the row `_build_entry` already produced must survive."""
        _write_log(
            temp_root,
            run_id="cafe0005",
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
                _event("workflow_completed", {"elapsed": 5.0}, ts=1005.0),
            ],
        )

        with patch(
            "conductor.fleet.history.read_terminal_record",
            side_effect=RuntimeError("boom"),
        ):
            entries = build_history_entries()

        assert len(entries) == 1
        assert entries[0].output == {}
        assert entries[0].error_type is None


# ---------------------------------------------------------------------------
# `_read_full_log` streams rather than materializes (issue #436)
# ---------------------------------------------------------------------------


class TestFullLogStreamsWithoutMaterializing:
    """Regression coverage for issue #436: `_read_full_log` must be a
    generator that yields one parsed event at a time, and
    `_scan_history_events` must accept any one-shot iterable, so memory
    for a history scan does not scale with the number of events in the
    log (a single oversized line is still read and parsed whole -- see
    `_read_full_log`'s docstring)."""

    def test_read_full_log_does_not_return_a_list(self, temp_root: Path) -> None:
        """The structural guard: this is the assertion that fails if
        someone reintroduces list accumulation, which no behavioural test
        (all of which pass equally well against the buggy list-based
        implementation) can catch. The path is never opened here (the
        generator is constructed but not advanced), so it need not exist
        -- consistent with the "open() is deferred to first next()"
        contract documented on `_read_full_log`."""
        assert inspect.isgeneratorfunction(_read_full_log)

        result = _read_full_log(temp_root / "unused.events.jsonl")
        assert inspect.isgenerator(result)

    def test_read_full_log_parses_lazily(self, temp_root: Path) -> None:
        """Direct, deterministic proof that memory no longer scales with
        log length: taking a single `next()` off the generator parses
        exactly one line, not the whole file. `_read_full_log` now
        delegates the actual parsing to
        `conductor.fleet.summary.stream_event_log` (issue #485), so the
        call is observed there rather than on `history_module.json`."""
        path = _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
                _event("agent_completed", {"agent_name": "a", "tokens": 1}, ts=1001.0),
                _event("workflow_completed", {"elapsed": 5.0}, ts=1005.0),
            ],
        )

        with (
            patch.object(summary_module.json, "loads", wraps=json.loads) as loads,
            contextlib.closing(_read_full_log(path)) as gen,
        ):
            assert inspect.isgenerator(gen)
            first = next(gen)

            assert loads.call_count == 1
            assert first["type"] == "workflow_started"

    def test_corrupt_log_raises_on_first_next(self, temp_root: Path) -> None:
        """A non-empty, all-unparseable log raises `_CorruptEventLogError`
        on the very first `next()` -- since no line ever parses, the
        generator never suspends at a `yield` and runs straight through
        to the raise. Pins the `saw_nonblank_line`/`yielded_any`
        replacement at the unit level, and the stronger (not merely
        eventual) guarantee that detection does not depend on the
        caller draining the stream."""
        path = temp_root / "conductor-corrupt-20260101-120000-cafef00d.events.jsonl"
        path.write_bytes(b"not json at all\nmore garbage\n")

        with pytest.raises(_CorruptEventLogError):
            next(_read_full_log(path))

    def test_empty_log_yields_nothing_and_does_not_raise(self, temp_root: Path) -> None:
        """The counterpart distinction: a genuinely empty file (no
        non-blank lines at all) yields nothing and raises nothing."""
        path = _write_log(temp_root, lines=[])

        assert list(_read_full_log(path)) == []

    def test_scan_accepts_a_one_shot_iterator(self) -> None:
        """Pins the widened `_scan_history_events` signature: a future
        edit that indexes `events` or calls `len()` on it fails here
        rather than silently at runtime against a live generator. Also
        counts yields to pin single-pass consumption -- a second,
        silently-empty re-iteration over an exhausted generator would
        otherwise satisfy every other assertion below unnoticed."""

        consumed = 0

        def _events() -> Any:
            nonlocal consumed
            for evt in (
                {"type": "workflow_started", "timestamp": 1000.0, "data": {}},
                {
                    "type": "agent_completed",
                    "timestamp": 1001.0,
                    "data": {"agent_name": "a", "tokens": 100, "cost_usd": 0.01},
                },
                {
                    "type": "agent_completed",
                    "timestamp": 1002.0,
                    "data": {"agent_name": "b", "tokens": 50, "cost_usd": None},
                },
                {"type": "workflow_completed", "timestamp": 1005.0, "data": {"elapsed": 5.0}},
            ):
                consumed += 1
                yield evt

        scan = _scan_history_events(_events())

        assert consumed == 4
        assert scan.outcome == "completed"
        assert scan.started_at == 1000.0
        assert scan.ended_at == 1005.0
        assert scan.reported_elapsed == 5.0
        assert scan.total_tokens == 150
        assert scan.total_cost_usd == 0.01
        assert scan.unpriced_agent_count == 1

    def test_build_entry_streams_without_materializing(self, temp_root: Path) -> None:
        """Pins the guarantee at the actual production call site
        (history.py:_build_entry), not just at the two functions in
        isolation -- a future edit such as
        `_scan_history_events(list(_read_full_log(path)))` would pass
        every other test in this module while fully reintroducing the
        memory bug this issue fixes."""
        path = _write_log(
            temp_root,
            lines=[
                _event("workflow_started", {"name": "my-workflow"}, ts=1000.0),
                _event("workflow_completed", {"elapsed": 5.0}, ts=1005.0),
            ],
        )

        saw_generator = False
        real_scan = history_module._scan_history_events

        def _spy(events: Any) -> Any:
            nonlocal saw_generator
            saw_generator = inspect.isgenerator(events)
            return real_scan(events)

        with patch.object(history_module, "_scan_history_events", side_effect=_spy):
            history_module._build_entry(path)

        assert saw_generator, "_build_entry materialized the event stream before scanning"

    def test_open_failure_surfaces_on_first_next_not_at_call_time(self, temp_root: Path) -> None:
        """`_read_full_log` is a generator, so `open()` and any `OSError`
        it raises are deferred to the first `next()`, not raised at call
        time -- a future caller writing
        `try: gen = _read_full_log(p) except OSError:` would otherwise
        silently never catch anything."""
        missing_path = temp_root / "conductor-missing-20260101-120000-cafef00d.events.jsonl"

        gen = _read_full_log(missing_path)

        with pytest.raises(OSError):
            next(gen)


# ---------------------------------------------------------------------------
# Billing provenance: History's own event-log scan counts each entry's billing_mode
# directly from its completion events; it never reads a terminal record's aggregate
# (see test_history_billing_ignores_terminal_record below).
# ---------------------------------------------------------------------------


def _completion(
    etype: str,
    name: str = "a",
    *,
    mode: object = "subscription",
    tokens: object = 100,
    cost: object = 0.01,
    **extra: object,
) -> str:
    """A completion event; a ``mode`` of ``...`` omits ``billing_mode`` (a legacy log)."""
    data: dict[str, Any] = {"agent_name": name, "elapsed": 1.0, **extra}
    if tokens is not ...:
        data["tokens"] = tokens
    if cost is not ...:
        data["cost_usd"] = cost
    if mode is not ...:
        data["billing_mode"] = mode
    return _event(etype, data)


def _entry_for(root: Path, lines: list[str], *, run_id: str = "deadbeef") -> HistoryEntry:
    """Build the entry through ``build_history_entries`` so ``_build_entry``'s wiring is covered."""
    _write_log(root, run_id=run_id, lines=lines)
    (entry,) = build_history_entries(keep_last=5)
    return entry


def _counts(entry: HistoryEntry) -> dict[str, int]:
    return dict(entry.billing.breakdown) if entry.billing is not None else {}


def _child_completion(
    name: str = "child",
    *,
    tokens: object = 100,
    cost: object = 0.02,
    unpriced: object = 0,
    billing: object = ...,
    **extra: object,
) -> str:
    data: dict[str, Any] = {
        "agent_name": name,
        "parent_path": [],
        "slot_key": name,
        "tokens": tokens,
        "cost_usd": cost,
        "unpriced_agent_count": unpriced,
        **extra,
    }
    if billing is not ...:
        data["billing"] = billing
    return _event("subworkflow_completed", data)


class TestSubworkflowUsageInHistory:
    @pytest.mark.parametrize("cost", [None, float("inf")])
    def test_explicit_zero_does_not_hide_missing_child_price(
        self, temp_root: Path, cost: object
    ) -> None:
        entry = _entry_for(
            temp_root,
            [
                _completion("agent_completed", "parent", tokens=10, cost=0.01),
                _child_completion(tokens=20, cost=cost, unpriced=0),
            ],
        )
        assert entry.total_cost_usd == pytest.approx(0.01)
        assert entry.unpriced_agent_count == 1

    @pytest.mark.parametrize("execution_count,expected", [(2, 2), (0, 1), (True, 1), (..., 1)])
    def test_unstated_child_execution_multiplicity(
        self, temp_root: Path, execution_count: object, expected: int
    ) -> None:
        extras = {} if execution_count is ... else {"execution_count": execution_count}
        entry = _entry_for(
            temp_root,
            [
                _completion("agent_completed", "parent", tokens=10, cost=0.01),
                _child_completion(tokens=20, cost=None, unpriced=2, **extras),
            ],
        )
        assert _counts(entry) == {"subscription": 1, "unstated": expected}

    def test_malformed_aggregate_ignores_envelope_billing_mode(self, temp_root: Path) -> None:
        entry = _entry_for(
            temp_root,
            [
                _child_completion(
                    tokens=10,
                    cost=0.01,
                    billing={"breakdown": {"subscription": True}},
                    billing_mode="subscription",
                )
            ],
        )
        assert _counts(entry) == {"unstated": 1}

    def test_public_reader_accepts_legacy_child_completion_without_usage(
        self, temp_root: Path
    ) -> None:
        entry = _entry_for(
            temp_root,
            [
                _event("workflow_started", {"name": "parent"}, ts=1.0),
                _event("subworkflow_completed", {"agent_name": "child"}, ts=2.0),
                _event("workflow_completed", {}, ts=3.0),
            ],
        )
        assert entry.outcome == "completed"
        assert entry.total_tokens == 0
        assert entry.total_cost_usd is None
        assert entry.unpriced_agent_count == 0
        assert entry.billing is None

    def test_public_reader_sees_child_only_usage_without_nested_double_counting(
        self, temp_root: Path
    ) -> None:
        entry = _entry_for(
            temp_root,
            [
                _event("workflow_started", {"name": "parent"}, ts=1000.0),
                _event(
                    "agent_completed",
                    {
                        "agent_name": "child",
                        "tokens": 20,
                        "cost_usd": 0.02,
                        "subworkflow_path": ["child"],
                    },
                ),
                _child_completion(
                    tokens=20,
                    cost=0.02,
                    billing={"state": "subscription", "breakdown": {"subscription": 2}},
                ),
                _event("workflow_completed", {"elapsed": 5.0}, ts=1005.0),
            ],
        )
        assert entry.outcome == "completed"
        assert entry.total_tokens == 20
        assert entry.total_cost_usd == pytest.approx(0.02)
        assert entry.unpriced_agent_count == 0
        assert _counts(entry) == {"subscription": 2}

    def test_root_and_child_same_name_with_nested_completions_count_once(
        self, temp_root: Path
    ) -> None:
        entry = _entry_for(
            temp_root,
            [
                _event("workflow_started", {"name": "parent"}, ts=1.0),
                _completion("agent_completed", "child", tokens=10, cost=0.01, mode="metered_api"),
                _event("workflow_started", {"name": "nested", "subworkflow_path": ["child"]}),
                _completion(
                    "agent_completed",
                    "child",
                    tokens=40,
                    cost=0.04,
                    subworkflow_path=["child"],
                ),
                _child_completion(
                    "grandchild",
                    tokens=40,
                    cost=0.04,
                    billing={"state": "subscription", "breakdown": {"subscription": 1}},
                    subworkflow_path=["child"],
                ),
                _event("workflow_completed", {"subworkflow_path": ["child"]}),
                _child_completion(
                    tokens=40,
                    cost=0.04,
                    billing={
                        "state": "mixed",
                        "breakdown": {"subscription": 1, "unknown": 1},
                    },
                ),
            ],
        )
        assert entry.outcome == "unknown"
        assert entry.total_tokens == 50
        assert entry.total_cost_usd == pytest.approx(0.05)
        assert _counts(entry) == {"metered_api": 1, "subscription": 1, "unknown": 1}

    def test_repeated_calls_and_resume_keep_all_child_spend(self, temp_root: Path) -> None:
        entry = _entry_for(
            temp_root,
            [
                _event("workflow_started", {"name": "parent"}, ts=1.0),
                _child_completion(
                    tokens=10,
                    cost=0.01,
                    billing={"state": "subscription", "breakdown": {"subscription": 1}},
                ),
                _child_completion(
                    tokens=20,
                    cost=0.02,
                    billing={"state": "metered_api", "breakdown": {"metered_api": 2}},
                ),
                _event("workflow_failed", {}, ts=2.0),
                _event("workflow_started", {"name": "parent"}, ts=3.0),
                _child_completion(
                    tokens=30,
                    cost=None,
                    unpriced=2,
                    billing={"state": "unknown", "breakdown": {"unknown": 2}},
                ),
                _event("workflow_completed", {"elapsed": 3.0}, ts=6.0),
            ],
        )
        assert entry.outcome == "completed"
        assert entry.total_tokens == 60
        assert entry.total_cost_usd == pytest.approx(0.03)
        assert entry.unpriced_agent_count == 2
        assert _counts(entry) == {"subscription": 1, "metered_api": 2, "unknown": 2}

    def test_partially_priced_child_keeps_unpriced_count_and_aggregate(
        self, temp_root: Path
    ) -> None:
        entry = _entry_for(
            temp_root,
            [
                _child_completion(
                    tokens=50,
                    cost=0.03,
                    unpriced=2,
                    billing={
                        "state": "mixed",
                        "breakdown": {"subscription": 1, "unstated": 2},
                    },
                )
            ],
        )
        assert entry.total_tokens == 50
        assert entry.total_cost_usd == pytest.approx(0.03)
        assert entry.unpriced_agent_count == 2
        assert _counts(entry) == {"subscription": 1, "unstated": 2}

    @pytest.mark.parametrize(
        (
            "tokens",
            "cost",
            "unpriced",
            "billing",
            "expected_tokens",
            "expected_cost",
            "expected_unpriced",
            "expected_billing",
        ),
        [
            (True, False, True, {"breakdown": {"subscription": 1}}, 0, None, 0, {}),
            ("50", float("inf"), -1, "subscription", 0, None, 0, {}),
            (10, None, "two", ["subscription"], 10, None, 1, {"unstated": 1}),
            (10, 0.01, 2.5, {"breakdown": {"subscription": True}}, 10, 0.01, 0, {"unstated": 1}),
            (10, 0.01, 0, {"breakdown": {"subscription": 2}}, 10, 0.01, 0, {"subscription": 2}),
        ],
    )
    def test_malformed_child_fields_do_not_poison_history(
        self,
        temp_root: Path,
        tokens: object,
        cost: object,
        unpriced: object,
        billing: object,
        expected_tokens: int,
        expected_cost: float | None,
        expected_unpriced: int,
        expected_billing: dict[str, int],
    ) -> None:
        entry = _entry_for(
            temp_root,
            [_child_completion(tokens=tokens, cost=cost, unpriced=unpriced, billing=billing)],
        )
        assert entry.total_tokens == expected_tokens
        assert entry.total_cost_usd == expected_cost
        assert entry.unpriced_agent_count == expected_unpriced
        assert _counts(entry) == expected_billing

    def test_for_each_item_envelopes_count_once_per_item(self, temp_root: Path) -> None:
        entry = _entry_for(
            temp_root,
            [
                _event("workflow_started", {"name": "parent"}, ts=1.0),
                _child_completion(
                    "jobs",
                    tokens=20,
                    cost=0.01,
                    item_key="a",
                    iteration=1,
                    slot_key="jobs[a]",
                    billing={"state": "subscription", "breakdown": {"subscription": 1}},
                ),
                _event(
                    "for_each_item_completed",
                    {"group_name": "jobs", "item_key": "a", "tokens": 20, "cost_usd": 0.01},
                ),
                _child_completion(
                    "jobs",
                    tokens=30,
                    cost=None,
                    unpriced=1,
                    item_key="b",
                    iteration=2,
                    slot_key="jobs[b]",
                    billing={"state": "metered_api", "breakdown": {"metered_api": 1}},
                ),
                _event("for_each_completed", {"group_name": "jobs", "tokens": 50}),
                _event("workflow_completed", {}, ts=5.0),
            ],
        )
        assert entry.outcome == "completed"
        assert entry.total_tokens == 50
        assert entry.total_cost_usd == pytest.approx(0.01)
        assert entry.unpriced_agent_count == 1
        assert _counts(entry) == {"subscription": 1, "metered_api": 1}

    def test_one_shot_iterator_includes_child_aggregate(self) -> None:
        events = [
            json.loads(_event("workflow_started", {"name": "parent"}, ts=1.0)),
            json.loads(
                _child_completion(
                    tokens=12,
                    cost=0.03,
                    billing={"state": "mixed", "breakdown": {"subscription": 1, "unknown": 2}},
                )
            ),
            json.loads(_event("workflow_completed", {}, ts=3.0)),
        ]
        consumed = 0

        def one_shot() -> Any:
            nonlocal consumed
            for event in events:
                consumed += 1
                yield event

        scan = _scan_history_events(one_shot())
        assert consumed == len(events)
        assert scan.outcome == "completed"
        assert scan.total_tokens == 12
        assert scan.total_cost_usd == pytest.approx(0.03)
        assert dict(scan.billing.breakdown) == {"subscription": 1, "unknown": 2}


class TestHistoryBilling:
    def test_history_billing_counts_agent_completed(self, temp_root: Path) -> None:
        entry = _entry_for(
            temp_root,
            [_completion("agent_completed", "a"), _completion("agent_completed", "b")],
        )
        assert _counts(entry) == {"subscription": 2}

    def test_history_billing_counts_parallel_agent_completed(self, temp_root: Path) -> None:
        entry = _entry_for(
            temp_root,
            [
                _completion("parallel_agent_completed", "a", mode="metered_api"),
                _completion("parallel_agent_completed", "b", mode="metered_api"),
            ],
        )
        assert _counts(entry) == {"metered_api": 2}

    def test_history_billing_mixed_counts_are_exact(self, temp_root: Path) -> None:
        entry = _entry_for(
            temp_root,
            [
                _completion("agent_completed", "a", mode="subscription"),
                _completion("agent_completed", "b", mode="subscription"),
                _completion("parallel_agent_completed", "c", mode="metered_api"),
                _completion("parallel_agent_completed", "d", mode="unknown"),
            ],
        )
        assert _counts(entry) == {"subscription": 2, "metered_api": 1, "unknown": 1}
        assert entry.billing is not None and entry.billing.state == "mixed"

    @pytest.mark.parametrize(
        ("tokens", "cost", "counted", "total_cost", "unpriced"),
        [
            (100, 0.01, True, 0.01, 0),
            (100, None, True, None, 1),
            (0, 0.0, False, 0.0, 0),
            (0, None, False, None, 0),
            (None, 0.5, True, 0.5, 0),
            (None, None, False, None, 0),
            (float("nan"), None, False, None, 0),
            # bool is a subclass of int, but True/False are not token counts or dollars:
            # _finite_float rejects them, so they neither sum nor count as an execution.
            (True, None, False, None, 0),
            (False, None, False, None, 0),
            (None, True, False, None, 0),
            (None, False, False, None, 0),
            (True, True, False, None, 0),
            (100, True, True, None, 1),  # real tokens, boolean cost: an unpriced execution
            (100, False, True, None, 1),
            (True, 0.5, True, 0.5, 0),  # boolean tokens ignored; the real cost still contributes
        ],
    )
    def test_history_billing_same_predicate_table(
        self,
        temp_root: Path,
        tokens: object,
        cost: object,
        counted: bool,
        total_cost: float | None,
        unpriced: int,
    ) -> None:
        entry = _entry_for(
            temp_root,
            [_completion("agent_completed", tokens=tokens, cost=cost, mode="subscription")],
        )
        assert entry.total_cost_usd == total_cost
        assert entry.unpriced_agent_count == unpriced
        assert _counts(entry) == ({"subscription": 1} if counted else {})

    def test_history_billing_zero_usage_member_is_not_counted(self, temp_root: Path) -> None:
        entry = _entry_for(
            temp_root,
            [
                _completion("parallel_agent_completed", "llm", mode="subscription"),
                _completion("parallel_agent_completed", "tagger", mode=..., tokens=0, cost=0.0),
            ],
        )
        assert _counts(entry) == {"subscription": 1}

    def test_history_billing_legacy_log_is_unstated(self, temp_root: Path) -> None:
        entry = _entry_for(temp_root, [_completion("agent_completed", mode=...)])
        assert _counts(entry) == {"unstated": 1}
        assert entry.billing is not None and entry.billing.to_wire() is None

    def test_history_billing_none_without_contributing_events(self, temp_root: Path) -> None:
        entry = _entry_for(temp_root, [_event("workflow_started", {"name": "wf"}, ts=1.0)])
        assert entry.billing is None

    def test_history_billing_unrecognized_and_non_string(self, temp_root: Path) -> None:
        entry = _entry_for(
            temp_root,
            [
                _completion("agent_completed", "a", mode="bedrock"),
                _completion("agent_completed", "b", mode=7),
            ],
        )
        assert _counts(entry) == {"unknown": 1, "unstated": 1}

    def test_history_billing_skips_nested_subworkflow_events(self, temp_root: Path) -> None:
        nested = json.dumps(
            {
                "type": "agent_completed",
                "timestamp": 1.0,
                "data": {
                    "agent_name": "n",
                    "tokens": 5,
                    "cost_usd": 0.1,
                    "billing_mode": "subscription",
                    "subworkflow_path": ["child"],
                },
            }
        )
        entry = _entry_for(
            temp_root, [_completion("agent_completed", "root", mode="metered_api"), nested]
        )
        assert _counts(entry) == {"metered_api": 1}

    def test_history_billing_accumulates_across_generations(self, temp_root: Path) -> None:
        entry = _entry_for(
            temp_root,
            [
                _event("workflow_started", {"name": "wf"}, ts=1.0),
                _completion("agent_completed", "a", mode="subscription"),
                _event("workflow_started", {"name": "wf"}, ts=2.0),
                _completion("agent_completed", "b", mode="metered_api"),
            ],
        )
        assert _counts(entry) == {"subscription": 1, "metered_api": 1}

    def test_history_has_no_gate_skip(self, temp_root: Path) -> None:
        """History's scanner does not share the Runs screen's ``_scan_events`` gate-skip
        quirk (see ``test_runs_billing_follows_the_gate_skip_of_the_cost`` in
        ``test_summary.py``): the completion for the agent that owns an open gate is
        counted here (tokens, cost and billing alike)."""
        entry = _entry_for(
            temp_root,
            [
                _event("agent_started", {"agent_name": "X"}, ts=1.0),
                _event("gate_presented", {"agent_name": "X", "prompt": "ok?"}, ts=2.0),
                _completion("agent_completed", "X", mode="subscription"),
            ],
        )
        assert entry.total_tokens == 100
        assert _counts(entry) == {"subscription": 1}

    def test_history_billing_ignores_terminal_record(
        self, temp_root: Path, terminal_env: Path
    ) -> None:
        """The events say metered; the matching terminal record says subscription. The row
        stays on the events' basis (D12): the record's aggregate is engine-basis."""
        _write_terminal_record("deadbeef", billing=AggregateBilling({"subscription": 5}))
        entry = _entry_for(temp_root, [_completion("agent_completed", mode="metered_api")])
        assert _counts(entry) == {"metered_api": 1}

    def test_terminal_record_does_not_supply_billing_for_a_legacy_log(
        self, temp_root: Path, terminal_env: Path
    ) -> None:
        _write_terminal_record("deadbeef", billing=AggregateBilling({"subscription": 5}))
        entry = _entry_for(temp_root, [_completion("agent_completed", mode=...)])
        assert _counts(entry) == {"unstated": 1}
        assert entry.billing is not None and entry.billing.stated is False


class TestHistoryBooleanUsageValues:
    @pytest.mark.parametrize("etype", ["agent_completed", "parallel_agent_completed"])
    @pytest.mark.parametrize("flag", [True, False])
    def test_history_totals_ignore_booleans(self, temp_root: Path, etype: str, flag: bool) -> None:
        entry = _entry_for(
            temp_root, [_completion(etype, tokens=flag, cost=flag, mode="subscription")]
        )
        assert entry.total_tokens == 0
        assert entry.total_cost_usd is None
        assert entry.unpriced_agent_count == 0
        assert entry.billing is None

    def test_a_boolean_never_adds_to_a_real_total(self, temp_root: Path) -> None:
        entry = _entry_for(
            temp_root,
            [
                _completion("agent_completed", "a", tokens=100, cost=0.05, mode="subscription"),
                _completion("agent_completed", "b", tokens=True, cost=True, mode="metered_api"),
            ],
        )
        assert entry.total_tokens == 100
        assert entry.total_cost_usd == 0.05
        assert _counts(entry) == {"subscription": 1}


def _tagged_started(monitor: str | None, *, ts: float | None = None, **extra: str) -> str:
    metadata: dict[str, str] = {}
    if monitor:
        metadata = {
            "conductor_service": "true",
            "conductor_service_monitor": monitor,
            "conductor_service_spec": "s",
            **extra,
        }
    return _event("workflow_started", {"metadata": metadata}, ts=ts)


def _aged(path: Path, age: float) -> Path:
    import os

    now = time.time()
    os.utime(path, (now - age, now - age))
    return path


class TestMonitorBuckets:
    @pytest.mark.parametrize("monitor", [None, "terminal", "from-log"])
    def test_terminal_attribution_replaces_all_log_service_fields(
        self, temp_root: Path, terminal_env: Path, monitor: str | None
    ) -> None:
        _write_log(
            temp_root,
            run_id="conflict",
            lines=[
                _tagged_started(
                    "from-log",
                    conductor_service_due_at="2026-12-07T02:00:00-05:00",
                    conductor_service_missed="true",
                )
            ],
        )
        service = {"conductor_service": "false"}
        if monitor is not None:
            service = {
                "conductor_service": "true",
                "conductor_service_monitor": monitor,
                "conductor_service_spec": "s",
                "conductor_service_missed": "false",
            }
        _write_terminal_record("conflict", service=service)

        [entry] = build_history_entries(keep_last=1)
        assert (entry.service_monitor, entry.service_due_at, entry.service_missed) == (
            monitor,
            None,
            False if monitor is not None else None,
        )
        view = history_module.build_history_view(keep_last=1)
        if monitor is None:
            assert view.entries == [entry]
            assert view.groups == []
            assert build_history_entries(keep_last=1, monitor="from-log") == []
        else:
            assert view.entries == []
            [group] = view.groups
            assert group.monitor == monitor
            assert group.latest == entry
            assert build_history_entries(keep_last=1, monitor=monitor) == [entry]

    def _fill(self, root: Path, *, passes: int, ordinary: int) -> None:
        for i in range(passes):
            _aged(
                _write_log(
                    root,
                    run_id=f"pass{i:03d}",
                    lines=[_tagged_started("busy"), _event("workflow_completed", {})],
                ),
                i,
            )
        for i in range(ordinary):
            _aged(
                _write_log(
                    root,
                    run_id=f"ord{i:03d}",
                    lines=[_tagged_started(None), _event("workflow_failed", {})],
                ),
                10_000 + i,
            )

    def test_ordinary_runs_survive_a_large_monitor_history(
        self, temp_root: Path, terminal_env: Path
    ) -> None:
        self._fill(temp_root, passes=12, ordinary=3)
        entries = build_history_entries(keep_last=5)
        ordinary = [e for e in entries if e.service_monitor is None]
        busy = [e for e in entries if e.service_monitor == "busy"]
        assert len(ordinary) == 3
        assert len(busy) == 5
        assert [e.run_id for e in busy] == [f"pass{i:03d}" for i in range(5)]

    def test_monitor_drill_down_is_bounded(self, temp_root: Path, terminal_env: Path) -> None:
        self._fill(temp_root, passes=8, ordinary=2)
        entries = build_history_entries(keep_last=3, monitor="busy")
        assert [e.run_id for e in entries] == ["pass000", "pass001", "pass002"]
        assert build_history_entries(keep_last=3, monitor="nope") == []

    def test_view_groups_monitors_and_scans_only_the_latest_pass(
        self, temp_root: Path, terminal_env: Path
    ) -> None:
        from conductor.fleet.history import build_history_view

        self._fill(temp_root, passes=6, ordinary=2)
        scanned: list[Path] = []
        original = history_module._build_entry

        def counting(path: Path) -> HistoryEntry:
            scanned.append(path)
            return original(path)

        with patch.object(history_module, "_build_entry", counting):
            view = build_history_view(keep_last=4)
        assert [e.run_id for e in view.entries] == ["ord000", "ord001"]
        [group] = view.groups
        assert group.monitor == "busy" and group.retained == 4
        assert group.latest.run_id == "pass000" and group.latest.outcome == "completed"
        assert len(scanned) == 3

    def test_due_and_missed_are_exposed(self, temp_root: Path, terminal_env: Path) -> None:
        _write_log(
            temp_root,
            lines=[
                _tagged_started(
                    "nightly",
                    conductor_service_due_at="2026-12-07T02:00:00-05:00",
                    conductor_service_missed="true",
                )
            ],
        )
        [entry] = build_history_entries(keep_last=5)
        assert entry.service_monitor == "nightly"
        assert entry.service_due_at == "2026-12-07T02:00:00-05:00"
        assert entry.service_missed is True
