"""``$TMPDIR/conductor/`` event-log retention (Fleet Manager E5 — D3).

Bounds the unbounded event-log directory (1522 files / 12 MB observed per
the design's *Second-order cleanup*) using the same ``keep_last``
vocabulary already established by
``CheckpointManager.rotate_periodic_checkpoints``
(``engine/checkpoint.py:530``), rather than inventing a second policy
language.

Two constraints hold regardless of ``keep_last``:

- Never descend into the ``checkpoints/`` subdirectory
  (``engine/checkpoint.py:158`` places it inside this same
  ``$TMPDIR/conductor/`` directory). This falls out naturally from using a
  non-recursive glob rooted at ``event_log_root()`` — ``Path.glob`` with a
  plain (non-``**``) pattern never descends into child directories.
- Never delete an event log a live run record still points to — a
  ``resume`` may be actively appending to it
  (``engine/event_log.py:113``). Liveness is sourced from
  ``conductor.fleet.records.read_run_records()``, the same liveness
  primitive the rest of the Fleet Manager uses.

A retained (or live) events log's ``.bg.stderr.log`` / ``.bg.stdout.log``
companions (written by ``cli/bg_runner.py`` for a ``--web-bg`` launch) are
pruned or kept together with it, so the three artefacts of one run are
never split apart. The companions and the events log are matched by the
shared ``run_id`` embedded in each filename, not by a full filename
prefix: the events log's ``ts`` segment (written by the workflow child,
``engine/event_log.py``) and the bg log files' ``ts`` segment (written
independently by the parent, ``cli/bg_runner.py::_open_bg_log_files``)
can differ by a second or more when the two processes cross a clock
tick, so only ``run_id`` is guaranteed to match.

The terminal run record (``conductor.fleet.records.TerminalRunRecord``,
MCP server plan E2/DD13) is a **fourth companion**, matched the same way by
``run_id`` but living at ``terminal_records_dir()/<run_id>.json`` — a
subdirectory of the run-records directory, not ``event_log_root()`` — so it
disappears or survives with its events log rather than outliving it: a
record that outlives its log would advertise a run whose detail is already
unfetchable. A second, orphan-only sweep separately bounds terminal records
whose events log has already disappeared (pruned before this feature
existed, or reaped independently), using the same ``keep_last`` and
``keep_last < 1`` guard, sorted newest-first by the record's own
``ended_at`` rather than mtime. Neither sweep deletes a terminal record for
a ``run_id`` that still has a live run record — sourced from the same
``_live_event_log_paths()`` call, not a second ``read_run_records()`` — since
a resumed run reuses its ``run_id`` and its previous leg's terminal record
is about to be replaced.

**Allowances are per bucket.** ``keep_last`` is not one global budget: every
``conductor service`` monitor gets its own ``keep_last`` allowance of passes,
and ordinary (non-service) runs get one more, so a monitor that runs every
few minutes can never prune away an ordinary run (see
:mod:`conductor.fleet.grouping` for how a run is attributed). The unit is a
*logical run*, keyed by ``run_id``: a resumed run's several event logs, its
bg companions and its terminal record are kept or pruned together, and an
orphan terminal record (whose logs are gone) spends from the same bucket's
allowance rather than from a separate one. Total storage is therefore about
``(monitors + 1) * keep_last`` runs, plus whatever is live.
An unreadable attribution aborts the sweep before any artifacts are deleted.
"""

from __future__ import annotations

import logging
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from conductor.run_id import RUN_ID_PATTERN_SOURCE

logger = logging.getLogger(__name__)

_EVENT_LOG_GLOB = "conductor-*.events.jsonl"
_BG_STDERR_SUFFIX = ".bg.stderr.log"
_BG_STDOUT_SUFFIX = ".bg.stdout.log"
# Anchored on the fixed-format `YYYYMMDD-HHMMSS` timestamp segment
# (`EventLogSubscriber`'s `time.strftime("%Y%m%d-%H%M%S")`) immediately
# before the run-id, not just "whatever follows the last hyphen" -- the
# shared `RUN_ID_PATTERN_SOURCE` charset now includes `-`/`_`, so without
# this anchor a hyphenated run id could backtrack across the timestamp (or
# even the workflow name) instead of stopping at its own boundary.
_RUN_ID_FROM_EVENT_LOG = re.compile(rf"-\d{{8}}-\d{{6}}-({RUN_ID_PATTERN_SOURCE})\.events\.jsonl$")


def event_log_root() -> Path:
    """Return ``$TMPDIR/conductor/``, creating it if needed.

    The same directory ``conductor.engine.event_log.EventLogSubscriber``
    writes event logs to, and that also holds the ``checkpoints/``
    subdirectory this module must never touch.

    Raises:
        RuntimeError: If ``$TMPDIR/conductor`` already exists as a
            symlink. ``$TMPDIR`` is a world-writable shared directory, so
            an attacker (or a stale/malicious leftover) could replace this
            path with a symlink pointing anywhere on the filesystem; since
            this module deletes files under this root, following such a
            symlink would make it possible to delete files outside the
            intended directory. Refusing outright is safer than silently
            resolving through it.
    """
    path = Path(tempfile.gettempdir()) / "conductor"
    if path.is_symlink():
        raise RuntimeError(
            f"Refusing to use {path} for event-log retention: it is a symlink, "
            "not a real directory. This could indicate tampering with a "
            "shared temporary directory."
        )
    path.mkdir(parents=True, exist_ok=True)
    return path


@dataclass(frozen=True)
class PruneResult:
    """Outcome of a single :func:`prune_event_logs` sweep."""

    deleted: list[Path] = field(default_factory=list)
    """Files actually removed (or, for ``dry_run=True``, that *would* have
    been removed). Includes any ``.bg.stderr.log`` / ``.bg.stdout.log``
    companions of a deleted events log, its terminal run record (if any),
    and any orphaned terminal record pruned by the separate orphan sweep."""

    skipped_live: list[Path] = field(default_factory=list)
    """Event logs that were past ``keep_last`` by age but were retained
    anyway because a live run record still references them."""

    failed: list[tuple[Path, str]] = field(default_factory=list)
    """``(path, reason)`` for each file this sweep tried and failed to
    delete. Populated only for a real ``OSError`` — a file that was already
    gone is not a failure, since "absent" is the outcome the caller wanted.
    A caller that renders only ``deleted`` reports a success it did not
    achieve: a read-only or root-owned log directory fails *every* deletion,
    forever, and looks identical to having nothing to prune."""

    error: str | None = None
    """Non-None when the sweep aborted before completing, leaving every file
    in place. :func:`prune_event_logs` still never raises — the opportunistic
    startup sweep depends on that — so this is how a caller that is an
    *explicit* user request tells "the sweep failed" apart from "there was
    nothing to do"."""


def _companion_paths(event_log: Path, *, live_run_ids: set[str] | None = None) -> list[Path]:
    """Return the companions of ``event_log``: bg logs plus its terminal record.

    Bg log companions share the events log's ``run_id`` (see
    ``cli/bg_runner.py::_open_bg_log_files`` and
    ``engine/event_log.py``'s default-path construction) but **not**
    necessarily its full filename prefix: the ``ts`` segment is generated
    independently by the parent (bg log files) and the child (events log)
    processes, and a clock tick between the two calls makes them differ.
    Matching is therefore done by extracting ``run_id`` from the events
    log's filename and globbing for companions ending in that same
    ``run_id``. Only paths that actually exist are returned — a
    foreground or foreground+web run has no such companions.

    The terminal run record (MCP plan E3/DD13) is a fourth companion,
    matched by the same ``run_id`` but resolved directly at
    ``terminal_records_dir()/<run_id>.json`` rather than by globbing,
    since it lives in its own subdirectory rather than beside
    ``event_log``. It is excluded here when ``run_id`` is in
    ``live_run_ids``: a resumed run reuses its ``run_id`` across event
    logs, so an *older*, prunable events log can share a ``run_id`` with a
    still-live one, and its terminal record must survive alongside the
    live run rather than being deleted with the stale log.
    """
    match = _RUN_ID_FROM_EVENT_LOG.search(event_log.name)
    if match is None:
        return []
    run_id = match.group(1)
    live_run_ids = live_run_ids or set()
    parent = event_log.parent
    patterns = [
        f"conductor-*-{run_id}{_BG_STDERR_SUFFIX}",
        f"conductor-*-{run_id}{_BG_STDOUT_SUFFIX}",
    ]
    # The glob's `*` is unanchored, so it also matches a companion whose
    # *own* run id merely ends in this one (e.g. run_id="abc" matching a
    # file actually keyed by "x-abc") -- filter to the timestamp-anchored
    # boundary so a hyphen-adjacent run id can't be mistaken for this run's
    # companion log.
    boundary = re.compile(rf"^conductor-.+-\d{{8}}-\d{{6}}-{re.escape(run_id)}(?:\.bg\.\w+\.log)$")
    companions: list[Path] = []
    for pattern in patterns:
        companions.extend(p for p in parent.glob(pattern) if p.is_file() and boundary.match(p.name))

    if run_id not in live_run_ids:
        # Local import mirrors `_live_event_log_paths()`'s own lazy import
        # of `conductor.fleet.records` below -- avoids a module-level
        # dependency from this module onto `records.py` for what is
        # otherwise a leaf retention module.
        from conductor.fleet.records import terminal_records_dir

        terminal_record = terminal_records_dir() / f"{run_id}.json"
        if terminal_record.is_file():
            companions.append(terminal_record)

    return companions


def _live_event_log_paths() -> set[Path] | None:
    """Return every ``event_log_path`` referenced by a currently-live run record.

    Returns ``None`` (rather than an empty set) when liveness can't be
    determined, so the caller fails **closed**: an empty set would be
    read as "nothing is live," which would let the sweep delete an
    actively-appended event log the moment run-record discovery hiccups.
    ``None`` instead tells the caller to skip pruning entirely for this
    sweep. :func:`conductor.fleet.records.read_run_records` is itself
    documented never to raise, but this is wrapped defensively anyway.
    """
    from conductor.fleet.records import read_run_records

    try:
        records = read_run_records()
    except Exception:
        logger.warning("Failed to read run records for retention liveness check", exc_info=True)
        return None
    return {Path(r.event_log_path) for r in records if r.event_log_path}


def _live_run_ids(live_paths: set[Path]) -> set[str]:
    """Extract the ``run_id`` embedded in each live event log's filename.

    Reused so the orphan terminal-record sweep (:func:`_prune_orphaned_terminal_records`)
    sources liveness from the same ``_live_event_log_paths()`` call the main
    sweep already made, rather than a second ``read_run_records()`` call — a
    resumed run reuses its ``run_id``, so its previous leg's terminal record
    must not be deleted out from under it.
    """
    run_ids: set[str] = set()
    for path in live_paths:
        match = _RUN_ID_FROM_EVENT_LOG.search(path.name)
        if match is not None:
            run_ids.add(match.group(1))
    return run_ids


def _safe_mtime(path: Path) -> float:
    """Return ``path``'s mtime, or ``-inf`` if it can't be stat'd.

    A file that vanishes mid-scan (or is otherwise unreadable) sorts as
    "oldest" rather than aborting the whole sweep or crashing the sort.
    """
    try:
        return path.stat().st_mtime
    except OSError:
        return float("-inf")


def _safe_unlink(path: Path) -> tuple[bool, str | None]:
    """Best-effort delete of ``path``, never raising.

    Returns:
        ``(removed, failure_reason)``. ``removed`` is True only when this
        call's ``unlink()`` actually removed the file. ``failure_reason`` is
        non-None only when an ``OSError`` prevented removal; a file that was
        already absent is neither removed nor a failure, because "gone" is
        the outcome the caller asked for. The two are distinct so the caller
        can report a refused deletion instead of silently omitting it.
    """
    try:
        path.unlink()
    except FileNotFoundError:
        return False, None
    except OSError as exc:
        logger.warning("Could not delete event log file: %s", path, exc_info=True)
        return False, f"{type(exc).__name__}: {exc}"
    return True, None


def prune_event_logs(*, keep_last: int, dry_run: bool = False) -> PruneResult:
    """Delete runs beyond the newest ``keep_last`` of each bucket.

    Each service monitor and the ordinary (non-service) runs form separate
    buckets with their own ``keep_last`` allowance (see the module docstring).
    Within a bucket, runs are sorted newest-first (an event log's mtime, an
    orphan terminal record's ``ended_at``), mirroring
    ``CheckpointManager.rotate_periodic_checkpoints``'s semantics
    (including its ``keep_last < 1`` guard: a non-positive ``keep_last``
    means "prune nothing", not "delete everything" — without this guard, a
    negative ``keep_last`` would produce a negative slice that *retains*
    exactly the files it was meant to delete). An event log still
    referenced by a live run record is never deleted regardless of age,
    and a retained/live events log's ``.bg.stderr.log`` /
    ``.bg.stdout.log`` companions, plus its terminal run record (MCP plan
    E3/DD13), are always kept alongside it. A separate, ``keep_last``-bounded
    sweep also prunes any terminal record whose events log has already
    disappeared, so the ``terminal/`` directory can't grow unbounded for
    exactly the records the main sweep never revisits.

    Best-effort: this function never raises. Any unexpected failure
    during the sweep is logged and treated as "nothing was pruned" —
    callers on the opportunistic startup path
    (``cli/run.py``) rely on this so a retention bug can never break
    ``conductor run``.

    Args:
        keep_last: Number of most-recent event logs to retain.
        dry_run: When True, compute what would be deleted without
            actually deleting anything.

    Returns:
        A :class:`PruneResult` describing what was (or would be) deleted,
        which normally-prunable logs were skipped because a live run still
        references them, which deletions were refused, and — via
        :attr:`PruneResult.error` — whether the sweep aborted wholesale.
    """
    try:
        return _prune_event_logs_impl(keep_last=keep_last, dry_run=dry_run)
    except Exception as exc:
        logger.warning("Event-log retention sweep failed; leaving files in place", exc_info=True)
        return PruneResult(error=f"{type(exc).__name__}: {exc}")


@dataclass
class _LogicalRun:
    """Every retained artifact of one run id, for per-bucket retention."""

    key: str
    run_id: str | None
    logs: list[Path] = field(default_factory=list)
    terminal: Path | None = None
    newest: float = float("-inf")
    bucket: str = ""


def _epoch(value: str | None) -> float:
    from datetime import datetime

    if not value:
        return float("-inf")
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return float("-inf")


def _logical_runs(logs: list[Path], live_run_ids: set[str]) -> list[_LogicalRun]:
    """Group logs and terminal records by run id, attribute each run, newest first."""
    from conductor.fleet import grouping
    from conductor.fleet.records import read_terminal_record, terminal_records_dir

    runs: dict[str, _LogicalRun] = {}
    for log in logs:
        match = _RUN_ID_FROM_EVENT_LOG.search(log.name)
        run_id = match.group(1) if match is not None else None
        key = run_id if run_id is not None else f"path:{log}"
        run = runs.setdefault(key, _LogicalRun(key=key, run_id=run_id))
        run.logs.append(log)
        run.newest = max(run.newest, _safe_mtime(log))

    for path in terminal_records_dir().glob("*.json"):
        run_id = path.stem
        run = runs.get(run_id)
        if run is None:
            if run_id in live_run_ids:
                # A live run's record is never an orphan, whatever its age.
                continue
            run = runs.setdefault(run_id, _LogicalRun(key=run_id, run_id=run_id))
        run.terminal = path

    for run in runs.values():
        # A corrupt or unreadable record reads as None: attributed from the log,
        # and (as an orphan) sorted oldest so it is bounded like any other.
        record = (
            read_terminal_record(run.run_id) if run.terminal is not None and run.run_id else None
        )
        if not run.logs:
            run.newest = _epoch(record.ended_at if record is not None else None)
        oldest_log = min(run.logs, key=_safe_mtime) if run.logs else None
        run.bucket = grouping.attribute(
            run.run_id, oldest_log, terminal=record, read_terminal=False
        ).bucket

    return sorted(runs.values(), key=lambda r: (r.newest, r.key), reverse=True)


def _prune_event_logs_impl(*, keep_last: int, dry_run: bool) -> PruneResult:
    """The actual sweep, allowed to raise -- wrapped by :func:`prune_event_logs`."""
    # Mirrors CheckpointManager.rotate_periodic_checkpoints's guard: without
    # it, a negative keep_last would read as "keep nothing".
    if keep_last < 1:
        return PruneResult()

    from conductor.fleet import grouping

    root = event_log_root()
    live_paths = _live_event_log_paths()
    if live_paths is None:
        # Fail closed: liveness could not be determined, so treat this
        # sweep as "nothing is safely prunable" rather than risk deleting
        # an event log a live run is actively appending to.
        return PruneResult()

    # Non-recursive glob: never descends into the checkpoints/ subdirectory
    # that also lives under `root`. Filter to files only -- a directory
    # that happens to match the glob pattern must not consume a slot meant
    # for real event log files.
    logs = [p for p in root.glob(_EVENT_LOG_GLOB) if p.is_file()]
    live_run_ids = _live_run_ids(live_paths)
    runs = _logical_runs(logs, live_run_ids)
    if any(run.bucket == grouping.UNKNOWN.bucket for run in runs):
        return PruneResult(error="Could not determine run attribution; retaining all artifacts")

    # Bucket first, then apply the allowance per bucket: ordinary runs and
    # each monitor's passes keep their own newest `keep_last`.
    retained = grouping.select_per_bucket(runs, bucket=lambda r: r.bucket, limit=keep_last)
    retained_keys = {r.key for r in retained}
    # Every artifact shared with a retained or live run id is protected: a
    # resumed run reuses its run_id across event logs.
    protected_run_ids = live_run_ids | {r.run_id for r in retained if r.run_id}

    deleted: list[Path] = []
    skipped_live: list[Path] = []
    failed: list[tuple[Path, str]] = []

    for run in runs:
        if run.key in retained_keys:
            continue
        live_logs = [log for log in run.logs if log in live_paths]
        if live_logs or (run.run_id is not None and run.run_id in live_run_ids):
            skipped_live.extend(live_logs or run.logs)
            continue

        targets: list[Path] = []
        for log in sorted(run.logs, key=_safe_mtime, reverse=True):
            targets.append(log)
            targets.extend(_companion_paths(log, live_run_ids=protected_run_ids))
        if run.terminal is not None:
            targets.append(run.terminal)
        unique = list(dict.fromkeys(targets))
        if dry_run:
            deleted.extend(unique)
            continue
        for target in unique:
            removed, reason = _safe_unlink(target)
            if removed:
                deleted.append(target)
            elif reason is not None:
                failed.append((target, reason))

    return PruneResult(deleted=deleted, skipped_live=skipped_live, failed=failed)


def maybe_prune_event_logs() -> PruneResult | None:
    """Run the settings-driven retention sweep, if enabled.

    The single entry point ``cli/run.py``'s opportunistic startup sweep
    calls (E5-T4): reads ``~/.conductor/config.toml`` via
    :func:`conductor.settings.load_settings` (which can raise
    ``ConductorError`` on malformed TOML) and, only when
    ``[fleet.retention].enabled`` is true, delegates to
    :func:`prune_event_logs` (which never raises on its own). Combining
    both under one try/except here gives every caller — the startup sweep
    included — a single "never raises" surface for the whole opt-in
    feature, per D3's requirement that a machine-wide settings file must
    never break ``conductor run``.

    Returns:
        The :class:`PruneResult` from the sweep, or ``None`` when
        retention is disabled, the settings file could not be loaded, or
        any other unexpected error occurred — distinguishing "did nothing
        because it isn't configured / is broken" from a real
        :class:`PruneResult` reporting nothing to prune.
    """
    try:
        from conductor.settings import load_settings

        settings = load_settings()
    except Exception:
        logger.warning(
            "Failed to load Conductor settings for the retention sweep; skipping",
            exc_info=True,
        )
        return None

    if not settings.fleet.retention.enabled:
        return None

    # Inside the try, not after it: `prune_event_logs` builds its error
    # string with `str(exc)`, which is not itself guaranteed safe, and this
    # function's contract is a single never-raises surface for the whole
    # opt-in feature -- a machine-wide settings file must never break
    # `conductor run` (D3).
    try:
        return prune_event_logs(keep_last=settings.fleet.retention.keep_last)
    except Exception:
        logger.warning("Event-log retention sweep failed unexpectedly", exc_info=True)
        return None
