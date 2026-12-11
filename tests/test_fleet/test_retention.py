"""Tests for ``conductor.fleet.retention`` (Fleet Manager E5 — D3, MCP plan E3).

Covers:
- ``keep_last`` retains the newest N event logs by mtime, deleting the rest.
- ``keep_last`` of 0 or negative never deletes anything (mirrors
  ``CheckpointManager.rotate_periodic_checkpoints``'s negative-slice guard).
- The ``checkpoints/`` subdirectory is never touched.
- An event log referenced by a live run record always survives, regardless
  of its age.
- ``.bg.stderr.log`` / ``.bg.stdout.log`` companions are pruned or kept
  together with their events log.
- An unreadable/undeletable file does not abort the sweep.
- ``dry_run=True`` lists what would be deleted without deleting anything.
- ``maybe_prune_event_logs()`` (the settings-driven wrapper) sweeps nothing
  when ``[fleet.retention].enabled`` is false, and never raises on
  malformed settings.
- Terminal run records (MCP plan E3, DD13) are a fourth companion of the
  events log they belong to: deleted or kept alongside it, matched by
  ``run_id``. A run still referenced by a live run record keeps its
  terminal record regardless of age. An orphan sweep separately bounds
  terminal records whose events log has already disappeared.
"""

from __future__ import annotations

import os
import stat
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest

from conductor.fleet.records import (
    RunRecord,
    TerminalRunRecord,
    read_terminal_record,
    terminal_records_dir,
    write_run_record,
    write_terminal_record,
)
from conductor.fleet.retention import (
    PruneResult,
    event_log_root,
    maybe_prune_event_logs,
    prune_event_logs,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def temp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect ``event_log_root()`` to an isolated directory.

    Patches ``tempfile.gettempdir`` directly (rather than the ``TMPDIR``
    env var) so this is immune to ``tempfile``'s internal caching of the
    resolved temp directory across the test process's lifetime -- an env
    var change has no effect once ``tempfile`` has already resolved and
    cached a value earlier in the same interpreter (see the flakiness this
    caused in ``tests/test_engine/test_event_log.py``).
    """
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    root = event_log_root()
    return root


@pytest.fixture()
def fleet_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect the run-record directory (for liveness checks) to an isolated dir."""
    home = tmp_path / "conductor_home"
    home.mkdir()
    monkeypatch.setenv("CONDUCTOR_HOME", str(home))

    legacy_dir = tmp_path / "legacy_runs"
    legacy_dir.mkdir()
    monkeypatch.setattr("conductor.cli.pid.pid_dir", lambda: legacy_dir)

    return home


def _make_event_log(root: Path, name: str, *, age_seconds: float = 0.0) -> Path:
    """Create an event log file under ``root`` and backdate its mtime."""
    path = root / name
    path.write_text("{}\n")
    if age_seconds:
        now = time.time()
        os.utime(path, (now - age_seconds, now - age_seconds))
    return path


def _make_record(**overrides: object) -> RunRecord:
    defaults: dict[str, object] = {
        "run_id": "abc123",
        "pid": os.getpid(),
        "workflow_path": "/tmp/workflow.yaml",
        "workflow_name": "workflow",
        "started_at": "2026-01-01T00:00:00+00:00",
        "event_log_path": "/tmp/conductor/workflow.events.jsonl",
        "port": 8080,
        "mode": "bg",
        "checkpoint_dir": "/tmp/conductor/checkpoints",
    }
    defaults.update(overrides)
    return RunRecord(**defaults)  # type: ignore[arg-type]


def _make_terminal_record(**overrides: object) -> TerminalRunRecord:
    defaults: dict[str, object] = {
        "run_id": "abcd1234",
        "workflow_path": "/tmp/workflow.yaml",
        "workflow_name": "workflow",
        "started_at": "2026-01-01T00:00:00+00:00",
        "ended_at": "2026-01-01T00:05:00+00:00",
        "status": "success",
        "output": {},
        "error_type": None,
        "error_message": None,
        "total_tokens": None,
        "total_cost_usd": None,
        "unpriced_agent_count": 0,
        "event_log_path": "/tmp/conductor/workflow.events.jsonl",
        "bg_stderr_log": None,
        "bg_stdout_log": None,
    }
    defaults.update(overrides)
    return TerminalRunRecord(**defaults)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# keep_last semantics
# ---------------------------------------------------------------------------


class TestEventLogRootSymlinkGuard:
    def test_refuses_symlinked_conductor_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A `$TMPDIR/conductor` that's actually a symlink must be refused
        rather than followed -- deleting files through it could reach
        outside the intended directory."""
        real_target = tmp_path / "elsewhere"
        real_target.mkdir()
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
        (tmp_path / "conductor").symlink_to(real_target, target_is_directory=True)

        with pytest.raises(RuntimeError, match="symlink"):
            event_log_root()


class TestKeepLastSemantics:
    def test_retains_newest_n(self, temp_root: Path) -> None:
        oldest = _make_event_log(temp_root, "conductor-a-old.events.jsonl", age_seconds=300)
        middle = _make_event_log(temp_root, "conductor-b-mid.events.jsonl", age_seconds=150)
        newest = _make_event_log(temp_root, "conductor-c-new.events.jsonl", age_seconds=0)

        result = prune_event_logs(keep_last=2)

        assert newest.exists()
        assert middle.exists()
        assert not oldest.exists()
        assert oldest in result.deleted

    def test_keep_last_zero_deletes_nothing(self, temp_root: Path) -> None:
        """Mirrors rotate_periodic_checkpoints: keep_last < 1 means 'prune
        nothing', not 'delete everything' -- without the guard, a slice like
        candidates[0:] would still delete everything, so this specifically
        exercises that keep_last=0 is treated as a no-op."""
        a = _make_event_log(temp_root, "conductor-a.events.jsonl", age_seconds=300)
        b = _make_event_log(temp_root, "conductor-b.events.jsonl", age_seconds=0)

        result = prune_event_logs(keep_last=0)

        assert a.exists()
        assert b.exists()
        assert result.deleted == []

    def test_negative_keep_last_deletes_nothing(self, temp_root: Path) -> None:
        """A negative keep_last must not produce a negative-slice bug that
        would retain exactly the files meant to be deleted (or worse,
        delete the wrong set)."""
        a = _make_event_log(temp_root, "conductor-a.events.jsonl", age_seconds=300)
        b = _make_event_log(temp_root, "conductor-b.events.jsonl", age_seconds=0)

        result = prune_event_logs(keep_last=-5)

        assert a.exists()
        assert b.exists()
        assert result.deleted == []

    def test_keep_last_exceeds_file_count(self, temp_root: Path) -> None:
        a = _make_event_log(temp_root, "conductor-a.events.jsonl")
        result = prune_event_logs(keep_last=100)
        assert a.exists()
        assert result.deleted == []


# ---------------------------------------------------------------------------
# Exclusions
# ---------------------------------------------------------------------------


class TestExclusions:
    def test_checkpoints_subdirectory_survives(self, temp_root: Path) -> None:
        checkpoints_dir = temp_root / "checkpoints"
        checkpoints_dir.mkdir()
        checkpoint_file = checkpoints_dir / "workflow-20260101-000000.json"
        checkpoint_file.write_text("{}")

        for i in range(5):
            _make_event_log(temp_root, f"conductor-run{i}.events.jsonl", age_seconds=i * 10)

        prune_event_logs(keep_last=1)

        assert checkpoint_file.exists()

    def test_live_run_log_survives(self, temp_root: Path, fleet_env: Path) -> None:
        live_log = _make_event_log(temp_root, "conductor-live-run.events.jsonl", age_seconds=1000)
        newest = _make_event_log(temp_root, "conductor-newest.events.jsonl", age_seconds=0)

        write_run_record(
            _make_record(run_id="liverun", pid=os.getpid(), event_log_path=str(live_log))
        )

        result = prune_event_logs(keep_last=1)

        assert live_log.exists()
        assert newest.exists()
        assert live_log in result.skipped_live

    def test_dead_run_log_is_pruned(self, temp_root: Path, fleet_env: Path) -> None:
        """A run record for a dead PID is not "live" -- read_run_records()
        itself filters to alive PIDs, so its event log is prunable like any
        other old file."""
        old_log = _make_event_log(temp_root, "conductor-dead-run.events.jsonl", age_seconds=1000)
        newest = _make_event_log(temp_root, "conductor-newest.events.jsonl", age_seconds=0)

        # An astronomically unlikely-to-be-alive PID.
        write_run_record(_make_record(run_id="deadrun", pid=2**30 - 1, event_log_path=str(old_log)))

        result = prune_event_logs(keep_last=1)

        assert not old_log.exists()
        assert newest.exists()
        assert old_log in result.deleted

    def test_liveness_read_failure_fails_closed(
        self, temp_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """If liveness can't be determined, nothing is pruned -- an empty
        set of "live" paths must never be mistaken for "nothing is live"."""
        old_log = _make_event_log(temp_root, "conductor-old.events.jsonl", age_seconds=1000)
        newest = _make_event_log(temp_root, "conductor-newest.events.jsonl", age_seconds=0)

        def _boom() -> list[Any]:
            raise RuntimeError("boom")

        monkeypatch.setattr("conductor.fleet.records.read_run_records", _boom)

        result = prune_event_logs(keep_last=1)

        assert old_log.exists()
        assert newest.exists()
        assert result == PruneResult()

    def test_bg_companions_pruned_with_events_log(self, temp_root: Path) -> None:
        old_log = _make_event_log(
            temp_root, "conductor-bgrun-20260101-000000-abcd1234.events.jsonl", age_seconds=1000
        )
        stderr_log = temp_root / "conductor-bgrun-20260101-000000-abcd1234.bg.stderr.log"
        stdout_log = temp_root / "conductor-bgrun-20260101-000000-abcd1234.bg.stdout.log"
        stderr_log.write_text("")
        stdout_log.write_text("")
        newest = _make_event_log(temp_root, "conductor-newest.events.jsonl", age_seconds=0)

        result = prune_event_logs(keep_last=1)

        assert not old_log.exists()
        assert not stderr_log.exists()
        assert not stdout_log.exists()
        assert newest.exists()
        assert set(result.deleted) == {old_log, stderr_log, stdout_log}

    def test_bg_companions_pruned_with_hyphenated_run_id(self, temp_root: Path) -> None:
        """A run id containing ``-``/``_`` (issue #435's broadened
        ``conductor.run_id`` contract) still matches its companions --
        without the timestamp anchor in ``_RUN_ID_FROM_EVENT_LOG``, a
        hyphenated run id could backtrack across the timestamp segment and
        fail to match its own companion files."""
        old_log = _make_event_log(
            temp_root,
            "conductor-bgrun-20260101-000000-nightly-run_7.events.jsonl",
            age_seconds=1000,
        )
        stderr_log = temp_root / "conductor-bgrun-20260101-000000-nightly-run_7.bg.stderr.log"
        stdout_log = temp_root / "conductor-bgrun-20260101-000000-nightly-run_7.bg.stdout.log"
        stderr_log.write_text("")
        stdout_log.write_text("")
        newest = _make_event_log(temp_root, "conductor-newest.events.jsonl", age_seconds=0)

        result = prune_event_logs(keep_last=1)

        assert not old_log.exists()
        assert not stderr_log.exists()
        assert not stdout_log.exists()
        assert newest.exists()
        assert set(result.deleted) == {old_log, stderr_log, stdout_log}

    def test_bg_companions_do_not_over_match_a_suffix_run_id(self, temp_root: Path) -> None:
        """A companion log glob is unanchored (``conductor-*-<run_id>...``),
        so a *different* run whose own run id happens to end in this run's
        run id (e.g. ``x-abc`` ending in ``abc``) must not be swept up as
        this run's companion -- that would delete a live/foreign run's
        captured stderr/stdout out from under it."""
        old_log = _make_event_log(
            temp_root, "conductor-bgrun-20260101-000000-abc.events.jsonl", age_seconds=1000
        )
        stderr_log = temp_root / "conductor-bgrun-20260101-000000-abc.bg.stderr.log"
        stderr_log.write_text("")
        # Belongs to a different run id ("x-abc"), but its filename ends in
        # the same "-abc.bg.stderr.log" suffix as the one above.
        foreign_stderr_log = temp_root / "conductor-wf-20260101-000000-x-abc.bg.stderr.log"
        foreign_stderr_log.write_text("")
        newest = _make_event_log(temp_root, "conductor-newest.events.jsonl", age_seconds=0)

        result = prune_event_logs(keep_last=1)

        assert not old_log.exists()
        assert not stderr_log.exists()
        assert foreign_stderr_log.exists()
        assert newest.exists()
        assert set(result.deleted) == {old_log, stderr_log}

    def test_bg_companions_of_retained_log_survive(self, temp_root: Path) -> None:
        """A retained (not-yet-pruned) events log's companions are simply
        never inspected/deleted -- they were never candidates."""
        newest_log = _make_event_log(
            temp_root,
            "conductor-bgrun-20260101-000000-abcd1234.events.jsonl",
            age_seconds=0,
        )
        stderr_log = temp_root / "conductor-bgrun-20260101-000000-abcd1234.bg.stderr.log"
        stdout_log = temp_root / "conductor-bgrun-20260101-000000-abcd1234.bg.stdout.log"
        stderr_log.write_text("")
        stdout_log.write_text("")

        prune_event_logs(keep_last=1)

        assert newest_log.exists()
        assert stderr_log.exists()
        assert stdout_log.exists()


# ---------------------------------------------------------------------------
# Terminal run records (MCP plan E3, DD13)
# ---------------------------------------------------------------------------


class TestTerminalRecordCompanion:
    """A terminal record is a fourth companion of its events log, matched
    by the `run_id` embedded in the events log's filename -- pruned or
    kept alongside it exactly like the `.bg.stderr.log`/`.bg.stdout.log`
    companions."""

    def test_terminal_record_pruned_with_its_event_log(
        self, temp_root: Path, fleet_env: Path
    ) -> None:
        old_log = _make_event_log(
            temp_root, "conductor-bgrun-20260101-000000-abcd1234.events.jsonl", age_seconds=1000
        )
        write_terminal_record(_make_terminal_record(run_id="abcd1234", event_log_path=str(old_log)))
        terminal_path = terminal_records_dir() / "abcd1234.json"
        assert terminal_path.exists()

        newest = _make_event_log(temp_root, "conductor-newest.events.jsonl", age_seconds=0)

        result = prune_event_logs(keep_last=1)

        assert not old_log.exists()
        assert not terminal_path.exists()
        assert newest.exists()
        assert terminal_path in result.deleted

    def test_terminal_record_survives_with_non_hex_run_id(
        self, temp_root: Path, fleet_env: Path
    ) -> None:
        """A `run_id` containing hyphens/underscores (valid per
        `records.py::_RUN_ID_PATTERN`, not just the hex `secrets.token_hex(4)`
        default) must be extracted in full, not truncated to its last
        hyphen-delimited segment -- otherwise the terminal record is
        misclassified as orphaned and pruned despite its retained log."""
        run_id = "custom-run_ID-42"
        log = _make_event_log(
            temp_root,
            f"conductor-bgrun-20260101-000000-{run_id}.events.jsonl",
            age_seconds=0,
        )
        write_terminal_record(_make_terminal_record(run_id=run_id, event_log_path=str(log)))
        terminal_path = terminal_records_dir() / f"{run_id}.json"

        result = prune_event_logs(keep_last=1)

        assert log.exists()
        assert terminal_path.exists()
        assert terminal_path not in result.deleted

    def test_terminal_record_of_retained_log_survives(
        self, temp_root: Path, fleet_env: Path
    ) -> None:
        log = _make_event_log(
            temp_root, "conductor-bgrun-20260101-000000-abcd1234.events.jsonl", age_seconds=0
        )
        write_terminal_record(_make_terminal_record(run_id="abcd1234", event_log_path=str(log)))
        terminal_path = terminal_records_dir() / "abcd1234.json"

        result = prune_event_logs(keep_last=1)

        assert log.exists()
        assert terminal_path.exists()
        assert terminal_path not in result.deleted

    def test_terminal_record_of_live_event_log_survives_regardless_of_age(
        self, temp_root: Path, fleet_env: Path
    ) -> None:
        """A resumed run reuses its `run_id`; its previous leg's terminal
        record must not be deleted out from under the still-live run."""
        live_log = _make_event_log(
            temp_root,
            "conductor-bgrun-20260101-000000-abcd1234.events.jsonl",
            age_seconds=1000,
        )
        write_terminal_record(
            _make_terminal_record(run_id="abcd1234", event_log_path=str(live_log))
        )
        terminal_path = terminal_records_dir() / "abcd1234.json"
        write_run_record(
            _make_record(run_id="abcd1234", pid=os.getpid(), event_log_path=str(live_log))
        )
        newest = _make_event_log(temp_root, "conductor-newest.events.jsonl", age_seconds=0)

        result = prune_event_logs(keep_last=1)

        assert live_log.exists()
        assert terminal_path.exists()
        assert newest.exists()
        assert live_log in result.skipped_live

    def test_terminal_record_survives_when_older_log_shares_live_run_id(
        self, temp_root: Path, fleet_env: Path
    ) -> None:
        """A live resumed run keeps all artifacts beyond its bucket's allowance."""
        stale_log = _make_event_log(
            temp_root,
            "conductor-bgrun-20260101-000000-abcd1234.events.jsonl",
            age_seconds=2000,
        )
        live_log = _make_event_log(
            temp_root,
            "conductor-bgrun-20260102-000000-abcd1234.events.jsonl",
            age_seconds=100,
        )
        write_terminal_record(
            _make_terminal_record(run_id="abcd1234", event_log_path=str(live_log))
        )
        terminal_path = terminal_records_dir() / "abcd1234.json"
        write_run_record(
            _make_record(run_id="abcd1234", pid=os.getpid(), event_log_path=str(live_log))
        )
        newest = _make_event_log(temp_root, "conductor-bgrun-20260103-000000-newer.events.jsonl")
        companions = [
            temp_root / f"conductor-bgrun-20260101-000000-abcd1234.bg.{stream}.log"
            for stream in ("stderr", "stdout")
        ]
        for path in companions:
            path.write_text("captured output")
        artifacts = {stale_log, live_log, terminal_path, newest, *companions}

        for dry_run in (True, False):
            result = prune_event_logs(keep_last=1, dry_run=dry_run)
            assert result.error is None
            assert result.deleted == []
            assert live_log in result.skipped_live
            assert artifacts.isdisjoint(result.deleted)
            assert all(path.exists() for path in artifacts)

    def test_terminal_record_survives_when_older_log_shares_non_live_run_id(
        self, temp_root: Path, fleet_env: Path
    ) -> None:
        """Two *completed* (non-live) event logs can share a `run_id` from a
        resumed run whose dashboard has since stopped. They are one logical
        run: `keep_last=1` retains it whole, both logs and the shared
        terminal record together."""
        stale_log = _make_event_log(
            temp_root,
            "conductor-bgrun-20260101-000000-abcd1234.events.jsonl",
            age_seconds=2000,
        )
        retained_log = _make_event_log(
            temp_root,
            "conductor-bgrun-20260102-000000-abcd1234.events.jsonl",
            age_seconds=0,
        )
        write_terminal_record(
            _make_terminal_record(run_id="abcd1234", event_log_path=str(retained_log))
        )
        terminal_path = terminal_records_dir() / "abcd1234.json"

        result = prune_event_logs(keep_last=1)

        assert stale_log.exists()
        assert retained_log.exists()
        assert terminal_path.exists()
        assert terminal_path not in result.deleted

    def test_dry_run_includes_terminal_record(self, temp_root: Path, fleet_env: Path) -> None:
        old_log = _make_event_log(
            temp_root, "conductor-bgrun-20260101-000000-abcd1234.events.jsonl", age_seconds=1000
        )
        write_terminal_record(_make_terminal_record(run_id="abcd1234", event_log_path=str(old_log)))
        terminal_path = terminal_records_dir() / "abcd1234.json"
        _make_event_log(temp_root, "conductor-newest.events.jsonl", age_seconds=0)

        result = prune_event_logs(keep_last=1, dry_run=True)

        assert old_log.exists()
        assert terminal_path.exists()
        assert terminal_path in result.deleted


class TestOrphanedTerminalRecords:
    """Terminal records whose events log has already disappeared (pruned
    earlier, or reaped independently) are bounded by their own sweep,
    newest-first by `ended_at`, using the same `keep_last`."""

    def test_orphan_records_bounded_by_keep_last(self, temp_root: Path, fleet_env: Path) -> None:
        oldest = _make_terminal_record(run_id="aaaaaaaa", ended_at="2026-01-01T00:00:00+00:00")
        middle = _make_terminal_record(run_id="bbbbbbbb", ended_at="2026-01-02T00:00:00+00:00")
        newest = _make_terminal_record(run_id="cccccccc", ended_at="2026-01-03T00:00:00+00:00")
        for record in (oldest, middle, newest):
            write_terminal_record(record)

        result = prune_event_logs(keep_last=2)

        assert read_terminal_record("cccccccc") is not None
        assert read_terminal_record("bbbbbbbb") is not None
        assert read_terminal_record("aaaaaaaa") is None
        assert terminal_records_dir() / "aaaaaaaa.json" in result.deleted

    def test_orphan_record_of_live_run_survives_regardless_of_age(
        self, temp_root: Path, fleet_env: Path
    ) -> None:
        """The event log itself is gone, but the run_id is still live
        (sourced from the same `_live_event_log_paths()` call, not a
        second `read_run_records()`) so the record must survive."""
        live_log_path = str(temp_root / "conductor-bgrun-20260101-000000-abcd1234.events.jsonl")
        write_terminal_record(
            _make_terminal_record(
                run_id="abcd1234",
                ended_at="2020-01-01T00:00:00+00:00",
                event_log_path=live_log_path,
            )
        )
        write_run_record(
            _make_record(run_id="abcd1234", pid=os.getpid(), event_log_path=live_log_path)
        )
        newer = _make_terminal_record(run_id="eeeeeeee", ended_at="2026-01-01T00:00:00+00:00")
        write_terminal_record(newer)

        result = prune_event_logs(keep_last=1)

        assert read_terminal_record("abcd1234") is not None
        assert terminal_records_dir() / "abcd1234.json" not in result.deleted

    def test_keep_last_zero_prunes_no_orphaned_records(
        self, temp_root: Path, fleet_env: Path
    ) -> None:
        write_terminal_record(
            _make_terminal_record(run_id="aaaaaaaa", ended_at="2020-01-01T00:00:00+00:00")
        )
        write_terminal_record(
            _make_terminal_record(run_id="bbbbbbbb", ended_at="2026-01-01T00:00:00+00:00")
        )

        result = prune_event_logs(keep_last=0)

        assert read_terminal_record("aaaaaaaa") is not None
        assert read_terminal_record("bbbbbbbb") is not None
        assert result.deleted == []

    def test_negative_keep_last_prunes_no_orphaned_records(
        self, temp_root: Path, fleet_env: Path
    ) -> None:
        write_terminal_record(
            _make_terminal_record(run_id="aaaaaaaa", ended_at="2020-01-01T00:00:00+00:00")
        )

        result = prune_event_logs(keep_last=-3)

        assert read_terminal_record("aaaaaaaa") is not None
        assert result.deleted == []

    @pytest.mark.skipif(
        os.name == "nt" or os.geteuid() == 0,
        reason="Read-only directory permissions aren't meaningfully enforced "
        "for the current user on Windows, or when running as root.",
    )
    def test_read_only_directory_produces_failed_not_exception(
        self, temp_root: Path, fleet_env: Path
    ) -> None:
        """A `terminal/` directory that can't be written to (so `unlink()`
        fails with `PermissionError`) is reported via `result.failed`
        rather than raising or aborting the rest of the sweep."""
        d = terminal_records_dir()
        write_terminal_record(
            _make_terminal_record(run_id="aaaaaaaa", ended_at="2020-01-01T00:00:00+00:00")
        )
        write_terminal_record(
            _make_terminal_record(run_id="bbbbbbbb", ended_at="2026-01-01T00:00:00+00:00")
        )
        old_path = d / "aaaaaaaa.json"

        # Removing a file requires write permission on its *parent*
        # directory, not the file itself -- so it's `d`, not the file,
        # that must be made read-only.
        d.chmod(stat.S_IRUSR | stat.S_IXUSR)
        try:
            result = prune_event_logs(keep_last=1)
        finally:
            # Restore write permission so tmp_path cleanup can proceed.
            d.chmod(stat.S_IRWXU)

        assert old_path.exists()
        assert any(path == old_path for path, _reason in result.failed)
        assert result.deleted == []


# ---------------------------------------------------------------------------
# Robustness
# ---------------------------------------------------------------------------


class TestRobustness:
    def test_unreadable_file_does_not_abort_sweep(self, temp_root: Path) -> None:
        """A directory colliding with the events-log glob pattern is
        filtered out before it can consume a `keep_last` slot or be
        unlinked; the sweep still prunes the genuinely old file rather
        than aborting entirely."""
        bogus_dir = temp_root / "conductor-bogus.events.jsonl"
        bogus_dir.mkdir()
        old_log = _make_event_log(temp_root, "conductor-old.events.jsonl", age_seconds=1000)
        newest = _make_event_log(temp_root, "conductor-newest.events.jsonl", age_seconds=0)

        result = prune_event_logs(keep_last=1)

        # The bogus directory survives (unlink failed), but the sweep still
        # pruned the genuinely old file rather than aborting entirely.
        assert bogus_dir.exists()
        assert not old_log.exists()
        assert newest.exists()
        assert old_log in result.deleted

    def test_never_raises_on_unexpected_error(
        self, temp_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """prune_event_logs() is documented never to raise; force an
        unexpected exception deep in the implementation and confirm it is
        swallowed, reported via ``error``, and deletes nothing.

        ``error`` is what stops the CLI rendering a failed sweep as
        "Nothing to prune." with exit 0 -- an empty result alone is
        indistinguishable from having had nothing to do.
        """
        _make_event_log(temp_root, "conductor-a.events.jsonl")

        def _boom() -> None:
            raise RuntimeError("boom")

        monkeypatch.setattr("conductor.fleet.retention.event_log_root", _boom)

        result = prune_event_logs(keep_last=1)
        assert result.deleted == []
        assert result.skipped_live == []
        assert result.failed == []
        assert result.error is not None
        assert "boom" in result.error


# ---------------------------------------------------------------------------
# dry_run
# ---------------------------------------------------------------------------


class TestDryRun:
    def test_dry_run_lists_without_deleting(self, temp_root: Path) -> None:
        old_log = _make_event_log(temp_root, "conductor-old.events.jsonl", age_seconds=1000)
        newest = _make_event_log(temp_root, "conductor-newest.events.jsonl", age_seconds=0)

        result = prune_event_logs(keep_last=1, dry_run=True)

        assert old_log.exists()
        assert newest.exists()
        assert old_log in result.deleted

    def test_dry_run_includes_bg_companions(self, temp_root: Path) -> None:
        old_log = _make_event_log(
            temp_root, "conductor-bgrun-20260101-000000-abcd1234.events.jsonl", age_seconds=1000
        )
        stderr_log = temp_root / "conductor-bgrun-20260101-000000-abcd1234.bg.stderr.log"
        stderr_log.write_text("")
        _make_event_log(temp_root, "conductor-newest.events.jsonl", age_seconds=0)

        result = prune_event_logs(keep_last=1, dry_run=True)

        assert old_log.exists()
        assert stderr_log.exists()
        assert old_log in result.deleted
        assert stderr_log in result.deleted


# ---------------------------------------------------------------------------
# maybe_prune_event_logs (settings-driven wrapper)
# ---------------------------------------------------------------------------


class TestMaybePruneEventLogs:
    def test_enabled_by_default_sweeps(
        self, temp_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No config.toml at all -> defaults -> enabled=True, keep_last=200.

        A single old log doesn't exceed the default keep_last, so nothing
        is actually deleted, but the sweep does run (result is not None).
        """
        home = tmp_path / "settings_home"
        home.mkdir()
        monkeypatch.setenv("CONDUCTOR_HOME", str(home))

        old_log = _make_event_log(temp_root, "conductor-old.events.jsonl", age_seconds=1000)

        result = maybe_prune_event_logs()

        assert result is not None
        assert old_log.exists()

    def test_enabled_false_explicit_sweeps_nothing(
        self, temp_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "settings_home"
        home.mkdir()
        monkeypatch.setenv("CONDUCTOR_HOME", str(home))
        (home / "config.toml").write_text("[fleet.retention]\nenabled = false\nkeep_last = 1\n")

        old_log = _make_event_log(temp_root, "conductor-old.events.jsonl", age_seconds=1000)

        result = maybe_prune_event_logs()

        assert result is None
        assert old_log.exists()

    def test_enabled_true_sweeps(
        self, temp_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "settings_home"
        home.mkdir()
        monkeypatch.setenv("CONDUCTOR_HOME", str(home))
        (home / "config.toml").write_text("[fleet.retention]\nenabled = true\nkeep_last = 1\n")

        old_log = _make_event_log(temp_root, "conductor-old.events.jsonl", age_seconds=1000)
        newest = _make_event_log(temp_root, "conductor-newest.events.jsonl", age_seconds=0)

        result = maybe_prune_event_logs()

        assert result is not None
        assert not old_log.exists()
        assert newest.exists()

    def test_malformed_settings_never_raises(
        self, temp_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A malformed config.toml must be swallowed by the startup-sweep
        wrapper (contrast with settings.load_settings() itself, and with the
        explicit `conductor fleet prune` CLI path, which both surface the
        error to an interactive caller)."""
        home = tmp_path / "settings_home"
        home.mkdir()
        monkeypatch.setenv("CONDUCTOR_HOME", str(home))
        (home / "config.toml").write_text("not valid [[[toml")

        old_log = _make_event_log(temp_root, "conductor-old.events.jsonl", age_seconds=1000)

        result = maybe_prune_event_logs()  # must not raise

        assert result is None
        assert old_log.exists()


# ---------------------------------------------------------------------------
# Per-bucket allowances (service monitors and ordinary runs)
# ---------------------------------------------------------------------------


def _service_log(
    root: Path, run_id: str, monitor: str | None, *, age_seconds: float, nested: bool = False
) -> Path:
    """An event log whose first root ``workflow_started`` carries service tags."""
    import json

    metadata = (
        {
            "conductor_service": "true",
            "conductor_service_monitor": monitor,
            "conductor_service_spec": "s",
        }
        if monitor
        else {"team": "core"}
    )
    events = []
    if nested:
        events.append(
            {
                "type": "workflow_started",
                "data": {"subworkflow_path": ["x"], "metadata": {"conductor_service": "true"}},
            }
        )
    events.append({"type": "workflow_started", "data": {"metadata": metadata}})
    path = root / f"conductor-wf-20260101-000000-{run_id}.events.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    now = time.time()
    os.utime(path, (now - age_seconds, now - age_seconds))
    return path


class TestPerBucketAllowance:
    @pytest.mark.parametrize("unreadable_age", [0, 1000])
    def test_unreadable_attribution_preserves_every_bucket(
        self,
        temp_root: Path,
        fleet_env: Path,
        monkeypatch: pytest.MonkeyPatch,
        unreadable_age: float,
    ) -> None:
        ordinary = [_service_log(temp_root, f"ord{i}", None, age_seconds=100 + i) for i in range(2)]
        passes = [_service_log(temp_root, f"pass{i}", "busy", age_seconds=10 + i) for i in range(2)]
        unreadable = _service_log(temp_root, "unknown", "busy", age_seconds=unreadable_age)
        artifacts = set(ordinary + passes + [unreadable])
        for log in tuple(artifacts):
            run_id = log.name.removesuffix(".events.jsonl").rsplit("-", 1)[1]
            write_terminal_record(_make_terminal_record(run_id=run_id))
            artifacts.add(terminal_records_dir() / f"{run_id}.json")
            for stream in ("stderr", "stdout"):
                companion = log.with_name(
                    log.name.removesuffix(".events.jsonl") + f".bg.{stream}.log"
                )
                companion.write_text("captured output")
                artifacts.add(companion)
        original_open = Path.open

        def guarded_open(path: Path, *args: Any, **kwargs: Any) -> Any:
            if path == unreadable:
                raise PermissionError("attribution unreadable")
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", guarded_open)

        for dry_run in (True, False):
            result = prune_event_logs(keep_last=1, dry_run=dry_run)
            assert result.error is not None
            assert "attribution" in result.error
            assert result.deleted == []
            assert all(path.exists() for path in artifacts)

    def test_a_busy_monitor_cannot_prune_ordinary_runs(
        self, temp_root: Path, fleet_env: Path
    ) -> None:
        ordinary = [
            _service_log(temp_root, f"ord{i}", None, age_seconds=10_000 + i) for i in range(2)
        ]
        passes = [_service_log(temp_root, f"pass{i}", "busy", age_seconds=i) for i in range(5)]

        result = prune_event_logs(keep_last=2)

        assert all(p.exists() for p in ordinary)
        assert [p.exists() for p in passes] == [True, True, False, False, False]
        assert set(result.deleted) == set(passes[2:])

    def test_each_monitor_has_its_own_allowance(self, temp_root: Path, fleet_env: Path) -> None:
        a = [_service_log(temp_root, f"a{i}", "alpha", age_seconds=0) for i in range(3)]
        b = [_service_log(temp_root, f"b{i}", "beta", age_seconds=0) for i in range(3)]
        # Pin the newest log in each bucket independently of file creation timing.
        now = time.time()
        for i, log in enumerate(a + b):
            timestamp = now - i
            os.utime(log, (timestamp, timestamp))

        prune_event_logs(keep_last=1)

        assert [p.exists() for p in a] == [True, False, False]
        assert [p.exists() for p in b] == [True, False, False]

    def test_terminal_snapshot_attributes_a_log_without_tags(
        self, temp_root: Path, fleet_env: Path
    ) -> None:
        newest = _service_log(temp_root, "t1", None, age_seconds=0)
        older = _service_log(temp_root, "t2", None, age_seconds=50)
        for run_id in ("t1", "t2"):
            write_terminal_record(
                _make_terminal_record(
                    run_id=run_id,
                    service={
                        "conductor_service": "true",
                        "conductor_service_monitor": "nightly",
                        "conductor_service_spec": "s",
                    },
                )
            )
        ordinary = _service_log(temp_root, "o1", None, age_seconds=100)

        prune_event_logs(keep_last=1)

        assert newest.exists() and not older.exists() and ordinary.exists()
        assert not (terminal_records_dir() / "t2.json").exists()

    def test_nested_events_are_never_ownership_evidence(
        self, temp_root: Path, fleet_env: Path
    ) -> None:
        tagged = _service_log(temp_root, "n1", None, age_seconds=0, nested=True)
        other = _service_log(temp_root, "n2", None, age_seconds=10)

        prune_event_logs(keep_last=1)

        # Both are ordinary (the nested claim is ignored), so only one survives.
        assert tagged.exists() and not other.exists()

    def test_orphans_share_their_bucket_budget(self, temp_root: Path, fleet_env: Path) -> None:
        log = _service_log(temp_root, "live1", "nightly", age_seconds=0)
        write_terminal_record(
            _make_terminal_record(
                run_id="orphan1",
                ended_at="2020-01-01T00:00:00+00:00",
                service={
                    "conductor_service": "true",
                    "conductor_service_monitor": "nightly",
                    "conductor_service_spec": "s",
                },
            )
        )
        write_terminal_record(
            _make_terminal_record(run_id="orphan2", ended_at="2020-01-01T00:00:00+00:00")
        )

        prune_event_logs(keep_last=1)

        assert log.exists()
        # The monitor's allowance is spent on its log-backed pass.
        assert not (terminal_records_dir() / "orphan1.json").exists()
        # The ordinary orphan has its own allowance.
        assert (terminal_records_dir() / "orphan2.json").exists()

    def test_live_passes_are_protected_beyond_the_allowance(
        self, temp_root: Path, fleet_env: Path
    ) -> None:
        newest = _service_log(temp_root, "p1", "busy", age_seconds=0)
        live = _service_log(temp_root, "p2", "busy", age_seconds=10)
        write_run_record(_make_record(run_id="p2", pid=os.getpid(), event_log_path=str(live)))

        result = prune_event_logs(keep_last=1)

        assert newest.exists() and live.exists()
        assert live in result.skipped_live

    def test_bg_companions_and_terminal_go_with_their_pass(
        self, temp_root: Path, fleet_env: Path
    ) -> None:
        _service_log(temp_root, "keep1", "m", age_seconds=0)
        old = _service_log(temp_root, "drop1", "m", age_seconds=100)
        stderr = temp_root / "conductor-wf-20260101-000001-drop1.bg.stderr.log"
        stderr.write_text("x")
        write_terminal_record(_make_terminal_record(run_id="drop1"))

        result = prune_event_logs(keep_last=1, dry_run=True)

        assert old.exists() and stderr.exists()
        assert {old, stderr, terminal_records_dir() / "drop1.json"} <= set(result.deleted)
