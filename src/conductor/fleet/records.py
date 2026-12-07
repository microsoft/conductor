"""Run record read/write/prune primitives (Fleet Manager E1 — Run record core).

Every ``conductor run`` invocation (foreground, foreground-with-dashboard, or
``--web-bg``) writes a small JSON record here so that ``conductor stop`` and a
future ``conductor fleet`` TUI can discover it — see the design's *The fix*
section in ``docs/projects/fleet-manager/fleet-manager.design.md``.

Design points this module implements:

- **Keyed by ``run_id``, not port.** Foreground runs have no port, and port
  was already a poor key (stale, colliding ``.pid`` files).
- **Nine fields**, exactly: ``run_id``, ``pid``, ``workflow_path``,
  ``workflow_name``, ``started_at``, ``event_log_path``, ``port`` (nullable),
  ``mode`` (``fg`` / ``fg-web`` / ``bg``), ``checkpoint_dir``.
- **Atomic writes** (temp file in the same directory + ``os.replace``) so a
  reader never observes a partially-written record.
- **Tolerant readers.** ``read_run_records()`` mirrors the existing posture of
  ``cli.pid.read_pid_files()``: a corrupt, vanished, or unparseable file is
  removed rather than raised. ``read_run_record()`` (the single-key lookup)
  is stricter about *not* deleting on a parse failure, since a concurrent
  atomic write is the expected reason a read might transiently fail.
- **Liveness** delegates to :func:`conductor.cli.pid.is_process_alive` — the
  one process-probe implementation in the repo, already hardened for
  Windows footguns (issues #166, #344). This module does not reimplement it.
- **Legacy tolerance.** Pre-upgrade ``--web-bg`` runs left port-keyed
  ``*.pid`` files (via ``cli.pid.write_pid_file``) under the *default*
  ``cli.pid.pid_dir()`` (``~/.conductor/runs/``, which does **not** honor
  ``CONDUCTOR_HOME``). ``read_run_records()`` reads those too, surfacing them
  as ``RunRecord``s with ``mode="bg"`` (so D1's stop-confirmation gate never
  prompts for them) and best-effort field mapping rather than dropping or
  crashing on the unfamiliar shape.
- **The ``run_id`` contract itself lives in :mod:`conductor.run_id`**, not
  here — that leaf module is shared with
  :class:`conductor.engine.event_log.EventLogSubscriber` (which must not
  import this module, since it would drag in ``conductor.cli``) and with
  the filename parsers in ``fleet/history.py`` / ``fleet/retention.py``.
  ``is_valid_run_id`` is re-exported from here (rather than only available
  from ``conductor.run_id``) purely for backward compatibility with
  ``cli.bg_runner`` and the existing test suite, which import it from this
  module.

Also implements the **terminal run record** (MCP server plan E2 — see
``docs/projects/mcp-server/conductor-mcp.design.md``'s *Key Components → 4*
and *Why a subdirectory, not a sibling file*). A completed run's ``finally``
block writes a :class:`TerminalRunRecord` companion to
``run_records_dir()/"terminal"/<run_id>.json``, carrying the run's
identifying fields plus its terminal status, rendered output, error, and
usage totals — so `conductor status` / `fleet list` / a future MCP
`conductor_run_status` tool can resolve a run by ``run_id`` *after* its
process has exited, not only while it is alive. The subdirectory placement
is deliberate: ``run_records_dir().glob("*.json")`` (used non-recursively by
``read_run_records()``, ``scan_run_records()``, and
``remove_run_record_for_current_process()``) never lists anything under
``terminal/``, so a terminal record can never be mistaken for — or race
against — a live one.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final, Literal, cast, get_args

from conductor.billing import AggregateBilling
from conductor.cli import pid as cli_pid
from conductor.exceptions import ConductorError
from conductor.run_id import RUN_ID_PATTERN_SOURCE
from conductor.run_id import is_valid_run_id as is_valid_run_id

logger = logging.getLogger(__name__)

_RUN_RECORDS_DIR_NAME = "runs"

RunMode = Literal["fg", "fg-web", "bg"]
"""How a run was launched: plain foreground, foreground with a dashboard, or
detached background. Written verbatim into a run record's ``mode`` field, so
the writer is checked against the same closed set the reader accepts."""

_VALID_MODES: frozenset[str] = frozenset(get_args(RunMode))

# Bounded retry for the Windows-only sharing-violation family (`os.replace`
# on write, `os.unlink` on remove, `os.rename` into quarantine on
# self-cleanup) -- see `_retry_on_windows_sharing_violation`. Deliberately
# short: the contended window is a single small-file read, and a genuine
# permission problem must still surface rather than being hidden behind a
# long stall.
_SHARING_VIOLATION_RETRIES: Final[int] = 10
_SHARING_VIOLATION_RETRY_DELAY_SECONDS = 0.02

# The path-safe run-id contract itself now lives in ``conductor.run_id`` (the
# leaf module ``engine/event_log.py`` also depends on, without pulling in
# this module and hence ``conductor.cli``) -- see that module's docstring
# for why a single source is what makes a mismatch here unwritable rather
# than merely fixed once. ``is_valid_run_id`` is re-exported (rather than
# only available from ``conductor.run_id``) so ``cli.bg_runner``'s
# ``_peek_resume_run_id`` / ``BackgroundLaunch.__post_init__`` and the
# existing test suite can keep importing it from here.

# The ``YYYYMMDD-HHMMSS`` stamp `EventLogSubscriber` puts in a log's name,
# anchored to the ``-<run_id>.events.jsonl`` tail. Built from the shared
# ``RUN_ID_PATTERN_SOURCE`` (rather than a hand-rolled ``[^-]+``) so a
# hyphenated run id -- which the old ``[^-]+`` could not match at all --
# still round-trips. Because that charset can itself span hyphens, a plain
# ``re.search`` would anchor on the *first* ``\d{8}-\d{6}``-shaped segment
# it finds, which is the wrong one whenever the workflow name also contains
# a timestamp-shaped segment (e.g. ``report-20250101-120000``). A greedy
# ``.*`` prefix plus ``.match()`` (mirroring ``fleet/history.py``'s
# ``_FILENAME_PATTERN``) forces the timestamp group to be the *last*
# match, i.e. the one immediately before the run-id and the
# ``.events.jsonl`` suffix.
_LOG_STEM_TIMESTAMP_RE = re.compile(
    rf"^.*-(\d{{8}}-\d{{6}})-{RUN_ID_PATTERN_SOURCE}\.events\.jsonl$"
)

# How far a candidate log's start time may sit from the record's before it
# stops being considered the same run. The child writes its log moments
# after the parent stamps the record, so this only has to absorb startup.
_LOG_MATCH_TOLERANCE_SECONDS = 120.0


def _max_pid() -> int:
    """Largest value the platform's liveness probe can accept as a ``pid``.

    Checked dynamically (rather than baked into a module-level constant at
    import time) so tests can exercise both branches by patching
    ``conductor.fleet.records.sys.platform``, mirroring the dispatch
    convention already used by ``cli.pid.is_process_alive``.

    On POSIX, ``os.kill`` parses its ``pid`` argument as a signed 32-bit C
    ``int``, so ``2**31 - 1`` is the largest value it accepts before raising
    ``OverflowError``. On Windows, ``is_process_alive`` passes the value to
    ``OpenProcess`` via a ctypes wrapper typed ``wintypes.DWORD`` (unsigned
    32-bit), so a Windows PID can legally range up to ``2**32 - 1`` --
    bounding it at the POSIX ceiling there would wrongly reject a real (if
    unlikely) high-numbered Windows PID. Real PIDs never approach either
    bound in practice (Linux's own hard cap is far lower), so these are
    generous safety bounds, not realistic ceilings.
    """
    return 2**32 - 1 if sys.platform == "win32" else 2**31 - 1


def _validate_run_id(run_id: str) -> None:
    """Raise ``ValueError`` if ``run_id`` is not safe to use in a filename.

    Args:
        run_id: The run identifier to validate.

    Raises:
        ValueError: If ``run_id`` doesn't match the path-safe pattern (e.g.
            contains path separators or traversal sequences like ``".."``).
    """
    if not is_valid_run_id(run_id):
        raise ValueError(f"Invalid run_id (must be path-safe): {run_id!r}")


def _coerce_pid(value: Any) -> int:
    """Coerce a parsed JSON value into a safe, positive process ID.

    Rejects booleans (``bool`` is a subclass of ``int`` in Python),
    non-integral floats, out-of-range floats that would overflow ``int()``
    (e.g. ``1e10000``), non-numeric types, non-positive values, and integers
    outside the range a real PID can take on the current platform (see
    :func:`_max_pid`) — all of which would otherwise be handed to
    ``os.kill`` / ``OpenProcess`` via ``is_process_alive``, or used to gate
    a foreground-stop confirmation.

    The upper bound matters even for a plain (non-overflowing) Python
    ``int``: ``os.kill`` on POSIX parses its ``pid`` argument as a C
    ``int``, so a JSON payload with e.g. ``"pid": 8589934592`` parses fine
    as a Python integer but raises an uncaught ``OverflowError`` the moment
    it reaches ``os.kill`` — well before ``is_process_alive`` gets a chance
    to catch ``OSError``. Bounding it here, at parse time, keeps every
    downstream caller (including the tolerant bulk reader) from ever
    handing such a value to a process-signaling API.

    Raises:
        ValueError: If ``value`` is not a safe, positive integral PID
            within the platform's PID range (see :func:`_max_pid`).
    """
    if isinstance(value, bool):
        raise ValueError("pid must not be a boolean")
    if isinstance(value, int):
        pid = value
    elif isinstance(value, float):
        if not value.is_integer():
            raise ValueError("pid must be an integral value")
        try:
            pid = int(value)
        except (OverflowError, ValueError) as exc:
            raise ValueError("pid is out of range") from exc
    else:
        raise ValueError(f"pid must be an int, got {type(value).__name__}")
    if pid <= 0:
        raise ValueError("pid must be a positive integer")
    max_pid = _max_pid()
    if pid > max_pid:
        raise ValueError(f"pid is out of range (must be <= {max_pid})")
    return pid


def _coerce_optional_str(value: Any, field: str) -> str:
    """Coerce an optional string field, defaulting a missing (``None``) value to ``""``.

    Deliberately does *not* treat every falsy value as "missing": an
    explicitly-provided ``run_id: []`` or ``workflow_path: false`` is a
    malformed payload, not an omitted field, and must be rejected rather
    than silently collapsed to ``""``. Only ``None`` (absent key, or an
    explicit JSON ``null``) defaults; any other non-string is an error.
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    return value


def _first_present(data: dict[str, Any], *keys: str) -> Any:
    """Return the value of the first key in ``keys`` that is present in ``data``.

    Unlike ``data.get(a) or data.get(b)``, this does not fall through to an
    alias key when the primary key is present but holds an explicitly
    invalid falsy value (e.g. ``False``, ``[]``, ``0``) — that would
    silently hide the invalid value behind the alias's value instead of
    surfacing it as a validation error. Returns ``None`` if none of
    ``keys`` are present at all.
    """
    for key in keys:
        if key in data:
            return data[key]
    return None


def _coerce_optional_str_or_none(value: Any, field: str) -> str | None:
    """Coerce a nullable string field (e.g. ``checkpoint_dir``), keeping ``None`` as-is."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string or null")
    return value


def _coerce_optional_int(value: Any, field: str) -> int | None:
    """Coerce a nullable integer field (e.g. ``port``), keeping ``None`` as-is."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be an int or null")
    return value


def _coerce_optional_float(value: Any, field: str) -> float | None:
    """Coerce a nullable numeric field (e.g. ``total_cost_usd``), keeping ``None`` as-is.

    Accepts a plain ``int`` too (widened to ``float``), since JSON has no
    separate integer/float distinction and a whole-dollar cost or token
    total may round-trip through ``json.dumps``/``json.loads`` as an
    ``int``.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a number or null")
    if isinstance(value, int):
        return float(value)
    if isinstance(value, float):
        return value
    raise ValueError(f"{field} must be a number or null")


def _coerce_int_default(value: Any, field: str, default: int) -> int:
    """Coerce an integer field, defaulting a genuinely *missing* value to ``default``.

    Unlike :func:`_coerce_optional_int`, the field itself is never
    ``None``-valued in a well-formed record (e.g. ``unpriced_agent_count``
    is always a count) -- only its *absence* from an older or corrupted
    payload is tolerated, by substituting ``default``.
    """
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be an int")
    return value


def _coerce_dict(value: Any, field: str) -> dict[str, Any]:
    """Coerce a JSON-object field (e.g. ``output``), defaulting a missing value to ``{}``."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    return value


def _coerce_billing(value: Any, field: str) -> AggregateBilling | None:
    """Coerce a nullable billing aggregate, raising ``ValueError`` for a malformed one.

    Strict, like every other field of a terminal record: an absent or ``null`` value is
    "not stated", but a present value of the wrong shape is corrupt content and is never
    logged-and-ignored.
    """
    try:
        return AggregateBilling.from_wire(value, strict=True)
    except ValueError as exc:
        raise ValueError(f"{field}: {exc}") from exc


def _coerce_mode(data: dict[str, Any]) -> RunMode:
    """Coerce the ``mode`` field, defaulting a genuinely *missing* key to ``"bg"``.

    Legacy records (which never had a ``mode`` key at all) are always
    treated as a background process — D1 relies on this to never prompt for
    one. Distinguishing "key absent" from "key present with value ``None``"
    matters here: an explicit ``"mode": null`` is a malformed payload (this
    field is written as a plain string, never null, by ``write_run_record``)
    and must be rejected like any other explicit-but-invalid value, rather
    than silently defaulting to ``"bg"`` the same way a truly missing key
    does.

    An *unrecognised* string is a different case and normalises rather than
    raising. A newer Conductor may write a mode this version has never heard
    of, and a raise here reaches ``_load_record_file`` as ``corrupt``, which
    ``_read_and_prune`` deletes **without consulting liveness** — so a
    version skew would silently delete a live run's record and orphan that
    process from ``stop``, ``status`` and the fleet. This mirrors
    :func:`conductor.engine.checkpoint.CheckpointManager.load_checkpoint`,
    which is likewise total on an unknown ``trigger``.

    The normalisation is prefix-based rather than a flat default to ``"bg"``,
    because ``mode`` is also what arms D1's stop confirmation
    (``cli/app.py::_foreground_targets`` matches ``fg``/``fg-web``). Folding
    an unknown ``"fg-…"`` into ``"bg"`` would keep the record intact and
    silently remove the prompt guarding it, so an unknown foreground variant
    fails *closed* into ``"fg"`` (confirm before killing) and anything else
    into ``"bg"``.

    Raises:
        ValueError: If ``mode`` is present but not a string (including an
            explicit ``null``).
    """
    if "mode" not in data:
        return "bg"
    value = data["mode"]
    if not isinstance(value, str):
        raise ValueError(f"invalid mode: {value!r}")
    if value not in _VALID_MODES:
        normalised: RunMode = "fg" if value.startswith("fg") else "bg"
        logger.warning(
            "Unrecognised run-record mode %r (from a newer Conductor?); treating as %r",
            value,
            normalised,
        )
        return normalised
    return cast(RunMode, value)


@dataclass(frozen=True)
class RunRecord:
    """A single run's discovery record.

    Carries exactly the nine fields listed in the Fleet Manager design's
    *The fix* section — no more (D4 explicitly rejected a tenth ``tty``
    field).

    Attributes:
        run_id: Unique run identifier (from ``EventLogSubscriber``). Empty
            string for a legacy port-keyed ``.pid`` record that predates
            this field.
        pid: Process ID of the run.
        workflow_path: Path to the workflow YAML file, as given on the CLI.
        workflow_name: The workflow file's stem (e.g. ``"my-workflow"``).
        started_at: ISO 8601 timestamp of when the run started.
        event_log_path: Path to the run's JSONL event log.
        port: TCP port the web dashboard is listening on, or ``None`` for a
            run with no dashboard (``mode == "fg"``).
        mode: One of ``"fg"``, ``"fg-web"``, or ``"bg"``.
        checkpoint_dir: The (global, ``$TMPDIR``-rooted) checkpoints
            directory, or ``None`` if unknown.
    """

    run_id: str
    pid: int
    workflow_path: str
    workflow_name: str
    started_at: str
    event_log_path: str
    port: int | None
    mode: RunMode
    checkpoint_dir: str | None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe representation."""
        return {
            "run_id": self.run_id,
            "pid": self.pid,
            "workflow_path": self.workflow_path,
            "workflow_name": self.workflow_name,
            "started_at": self.started_at,
            "event_log_path": self.event_log_path,
            "port": self.port,
            "mode": self.mode,
            "checkpoint_dir": self.checkpoint_dir,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RunRecord:
        """Build a :class:`RunRecord` from a parsed JSON payload.

        Tolerant of the legacy port-keyed ``.pid`` shape written by
        ``cli.pid.write_pid_file`` (keys ``pid``, ``port``, ``workflow``,
        ``started_at``, ``run_id``, ``log_file``), which lacks ``mode`` and
        ``checkpoint_dir`` entirely and may carry an empty ``run_id``. Only
        ``pid`` is required; every other field defaults/optionalizes so a
        legacy or partially-populated record still parses.

        Every field is also type- and range-checked: ``pid`` must be a
        positive integral value (not a bool, zero, negative, or a
        non-integral/overflowing float), ``mode`` must be one of ``"fg"`` /
        ``"fg-web"`` / ``"bg"`` when present, and the string/int-or-null
        fields must actually be strings/ints. These values go on to drive
        process signaling (``pid``) and foreground-stop confirmation
        (``mode``), so a malformed or attacker-influenced value is rejected
        here rather than silently accepted.

        Raises:
            ValueError: If ``pid`` is missing or unsafe, ``mode`` is present
                but not a recognized value, or any other field has the
                wrong type.
        """
        pid_raw = data.get("pid")
        if pid_raw is None:
            raise ValueError("run record is missing required field 'pid'")
        pid = _coerce_pid(pid_raw)

        # Legacy `.pid` files use "workflow" / "log_file" instead of
        # "workflow_path" / "event_log_path". `_first_present` (rather than
        # `data.get(a) or data.get(b)`) makes sure an explicitly-invalid
        # primary value (e.g. `workflow_path: false`) is rejected instead of
        # silently falling through to the alias.
        workflow_path = _coerce_optional_str(
            _first_present(data, "workflow_path", "workflow"), "workflow_path"
        )
        workflow_name = _coerce_optional_str(data.get("workflow_name"), "workflow_name") or (
            Path(workflow_path).stem if workflow_path else ""
        )
        event_log_path = _coerce_optional_str(
            _first_present(data, "event_log_path", "log_file"), "event_log_path"
        )

        run_id = _coerce_optional_str(data.get("run_id"), "run_id")
        if not event_log_path and run_id:
            # A legacy `.pid` file has no event-log field at all, so every
            # derived detail (current step, tokens, cost, topology) came out
            # empty even though the log was sitting on disk the whole time.
            # It does record the run id, and the log's filename ends in it,
            # so the pairing is recoverable -- see `find_event_log_for_run`
            # for why this only ever adopts an unambiguous match.
            recovered = find_event_log_for_run(
                run_id, _coerce_optional_str(data.get("started_at"), "started_at")
            )
            if recovered is not None:
                event_log_path = str(recovered)

        return cls(
            run_id=run_id,
            pid=pid,
            workflow_path=workflow_path,
            workflow_name=workflow_name,
            started_at=_coerce_optional_str(data.get("started_at"), "started_at"),
            event_log_path=event_log_path,
            port=_coerce_optional_int(data.get("port"), "port"),
            mode=_coerce_mode(data),
            checkpoint_dir=_coerce_optional_str_or_none(
                data.get("checkpoint_dir"), "checkpoint_dir"
            ),
        )


def run_records_dir() -> Path:
    """Return the directory used for run records, creating it if needed.

    Respects the ``CONDUCTOR_HOME`` environment variable (mirroring
    ``registry/config.py::get_config_path``) so tests and isolated
    environments can redirect it. Note this deliberately differs from
    ``cli.pid.pid_dir()``, which does not honor ``CONDUCTOR_HOME`` — legacy
    ``.pid`` files are read from that unredirected location explicitly (see
    :func:`read_run_records`).

    Returns:
        Path to ``$CONDUCTOR_HOME/runs/`` or ``~/.conductor/runs/``.
    """
    home = os.environ.get("CONDUCTOR_HOME")
    base = Path(home) if home else Path.home() / ".conductor"
    d = base / _RUN_RECORDS_DIR_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def _retry_on_windows_sharing_violation(op: Callable[[], None]) -> None:
    """Run ``op``, retrying briefly on Windows if it raises ``PermissionError``.

    On Windows, a concurrent reader — ``conductor status``, ``fleet list``,
    the TUI's ~2s poll, or the ``--web-bg`` launch gate — can make
    ``os.replace``/``os.unlink``/``os.rename`` fail with ``PermissionError``
    (``ERROR_ACCESS_DENIED``/``ERROR_SHARING_VIOLATION``): ``os.replace``
    contends on its *destination* (the file being written), while
    ``os.unlink``/``os.rename`` contend on their *source* (the file being
    read). CPython opening files without ``FILE_SHARE_DELETE`` is one
    contributor; antivirus and indexer handles routinely hold the same kind
    of lock. POSIX ``rename``/``unlink`` are unaffected by a concurrent
    reader and never fail this way.

    ``op`` is called with no arguments and is expected to raise on failure
    (never return a status code) -- callers close over whatever arguments
    the real syscall needs.

    ``FileNotFoundError`` is deliberately *not* retried: it means the target
    is already gone, which is the common case and must not cost a stall on
    every "already gone" call site.

    On non-Windows platforms this is a plain passthrough -- ``op()`` runs
    once, with no retry loop and no ``time.sleep`` overhead.

    Args:
        op: A zero-argument callable performing the filesystem operation.
            Raises on failure; returns nothing meaningful on success.

    Raises:
        PermissionError: On Windows, if every attempt in the retry budget
            raised it. On other platforms, if the single call to ``op``
            raised it.
        BaseException: Anything else ``op`` raises propagates unchanged and
            unretried -- only ``PermissionError``, and only on Windows, is
            retried. ``FileNotFoundError`` in particular surfaces
            immediately.
    """
    if sys.platform != "win32":
        op()
        return

    for attempt in range(_SHARING_VIOLATION_RETRIES):
        try:
            op()
            return
        # Deliberately NOT `except OSError`: `FileNotFoundError` must fall
        # straight through unretried (see the docstring above).
        except PermissionError:
            if attempt == _SHARING_VIOLATION_RETRIES - 1:
                raise
            time.sleep(_SHARING_VIOLATION_RETRY_DELAY_SECONDS)

    # Unreachable when `_SHARING_VIOLATION_RETRIES >= 1`: the last loop
    # iteration either returns (success) or raises (final failure). Guards
    # against a mistuned (or test-patched) constant silently reporting
    # success without ever calling `op` -- see the docstring's `Raises:`.
    raise AssertionError(
        f"_SHARING_VIOLATION_RETRIES must be >= 1, got {_SHARING_VIOLATION_RETRIES}"
    )


def _replace_with_retry(tmp_name: str, filepath: Path) -> None:
    """``os.replace`` the temp file into place, retrying briefly on Windows.

    Without the retry the write fails, ``cli/run.py`` swallows it, and the
    run silently becomes undiscoverable and unstoppable: exactly the defect
    the run record exists to prevent, reproduced only on Windows.

    The window is a single ``read_text`` on a small file, so a short bounded
    retry closes it in practice. A genuine permission problem still surfaces:
    the final attempt is allowed to raise. See
    :func:`_retry_on_windows_sharing_violation` for the mechanism, shared
    with the removal paths (:func:`_safe_unlink`, :func:`_delete_if_unchanged`).
    """
    _retry_on_windows_sharing_violation(lambda: os.replace(tmp_name, filepath))


def write_run_record(record: RunRecord) -> Path:
    """Atomically write ``record`` to ``<run_records_dir>/<run_id>.json``.

    Writes to a temp file in the same directory first, then ``os.replace``s
    it into place, so a concurrent reader never observes a partially-written
    file (readers may still race the *absence* of the file, which is fine —
    see :func:`read_run_record`). On Windows the replace is retried briefly
    — see :func:`_replace_with_retry`.

    Args:
        record: The run record to persist.

    Returns:
        Path to the written record file.

    Raises:
        ValueError: If ``record.run_id`` is not a path-safe run id.
    """
    _validate_run_id(record.run_id)
    d = run_records_dir()
    filepath = d / f"{record.run_id}.json"

    fd, tmp_name = tempfile.mkstemp(prefix=f".{record.run_id}.", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(record.to_dict(), f, indent=2)
        _replace_with_retry(tmp_name, filepath)
    except BaseException:
        # Best-effort cleanup of the temp file on any failure. `os.replace`
        # either fully completed (in which case tmp_name no longer exists)
        # or didn't happen at all, so partial content never becomes visible
        # under the real filename either way.
        Path(tmp_name).unlink(missing_ok=True)
        raise

    logger.debug("Wrote run record: %s", filepath)
    return filepath


def _safe_unlink(f: Path) -> bool:
    """Best-effort delete of ``f``, never raising.

    On Windows, a bounded retry (:func:`_retry_on_windows_sharing_violation`)
    absorbs a transient sharing violation from a concurrent reader (e.g.
    ``conductor status``, ``fleet list``, the TUI's ~2s poll) before giving
    up. Uses ``os.unlink`` rather than ``Path.unlink()`` for symmetry with
    the other two operations routed through the same helper (``os.replace``
    on write, ``os.rename`` into quarantine); the two are otherwise
    equivalent.

    Args:
        f: Path to delete.

    Returns:
        True if this call's ``unlink()`` actually removed the file. False if
        the file was already absent, or an ``OSError`` (permission denied,
        read-only filesystem, a Windows sharing violation that outlasted the
        retry budget, etc.) prevented removal — the latter is logged but
        never raised, since a bulk scan (:func:`read_run_records`) must
        never crash on one bad file, and a caller reporting deletion status
        must not claim success for a removal that didn't happen.
    """
    try:
        _retry_on_windows_sharing_violation(lambda: os.unlink(f))
    except FileNotFoundError:
        return False
    except OSError as e:
        logger.warning(
            "Could not remove run record file %s (%s); it will be retried on the "
            "next scan and may linger in `conductor status` / `fleet list`",
            f,
            e,
        )
        return False
    return True


def _restore_if_absent(src: Path, dst: Path) -> None:
    """Best-effort, non-clobbering restore of the quarantined file ``src`` back to ``dst``.

    Uses ``os.link`` rather than ``os.replace`` for the restoration step:
    ``os.link`` atomically fails with ``FileExistsError`` when ``dst``
    already exists, so a fresh record concurrently written to ``dst`` (by a
    writer racing this quarantine-then-restore sequence) is never clobbered
    by restoring stale/corrupt content back over it. This is the no-clobber
    counterpart to :func:`_delete_if_unchanged`'s own use of ``os.rename``'s
    atomicity: neither operation needs a separate ``stat()``-then-act pair
    that a concurrent writer could slip through the middle of.

    If ``dst`` already exists, the quarantined copy at ``src`` is simply
    discarded (best-effort) -- something newer has legitimately taken its
    place in the interim and the quarantine copy is no longer needed. If
    ``src`` itself is already gone (e.g. the caller's own earlier ``stat()``
    of it failed), this is a silent no-op -- there is nothing to restore.
    Any other failure (permission denied, read-only filesystem, a Windows
    sharing violation that outlasted the retry budget, etc.) is logged and
    ``src`` is left in place; a subsequent scan may retry.

    Never raises.

    Args:
        src: The quarantined file to restore (or discard).
        dst: The original path to restore it to, iff still absent.
    """
    try:
        _retry_on_windows_sharing_violation(lambda: os.link(src, dst))
    except FileNotFoundError:
        # `src` no longer exists -- nothing to restore.
        return
    except FileExistsError:
        # `dst` already holds a newer record written since `src` was
        # quarantined -- the quarantined copy is superseded; discard it so
        # it doesn't linger as an orphaned `.prune-*` artifact.
        _safe_unlink(src)
        return
    except OSError as e:
        logger.warning(
            "Could not restore quarantined run record %s to %s (%s); it will be "
            "retried on the next scan and may linger in `conductor status` / "
            "`fleet list`",
            src,
            dst,
            e,
        )
        return
    # `src` and `dst` now both point at the same inode (two names for one
    # file) -- drop the quarantine name so only the canonical path remains.
    _safe_unlink(src)


def _delete_if_unchanged(f: Path, stat_before: os.stat_result | None) -> bool:
    """Atomically delete ``f`` iff its on-disk identity still matches ``stat_before``.

    Guards against a read-then-delete race: a reader may load a stale
    (dead-``pid``) or corrupt record, and *before* it acts on that, a
    ``resume`` (or any other writer) can atomically replace the same
    ``run_id`` file via ``write_run_record``'s ``os.replace``. A naive
    "``stat()`` again, compare, then ``unlink()``" only narrows this race —
    it leaves a window between the confirming ``stat()`` and the ``unlink()``
    call itself where a concurrent replacement can still land, silently
    deleting the writer's brand-new, live record instead of the stale one
    that was actually read.

    There is no atomic "unlink-if-inode-matches" syscall exposed to Python,
    so this closes the gap using ``os.rename``'s own atomicity instead of a
    second, separate check: ``f`` is unconditionally moved to a private
    quarantine path in the same directory first (a single, indivisible
    filesystem operation — a concurrent ``os.replace(tmp, f)`` either
    completes fully before this rename or not at all; there is no
    in-between state either side can observe). Only *after* the move do we
    inspect what was actually captured:

    - If its identity matches ``stat_before``, it genuinely was the
      stale/corrupt file that was read — unlink the quarantined copy.
    - If it doesn't match, a concurrent writer's replacement won the race
      for the original path (this call's rename captured the *new* file
      instead of the one it intended to remove) — restore it, but only if
      nothing has been written back to ``f`` since (see
      :func:`_restore_if_absent`): a *second* writer could land in the gap
      between this function's own rename and the restoration attempt, and
      an unconditional ``os.replace`` restoration would clobber that
      second writer's file with the (older) quarantined one. Using a
      non-clobbering restore instead means the newest writer always wins,
      no matter how many races stack up.

    Args:
        f: Path to the record file to (conditionally) delete.
        stat_before: The ``stat()`` result captured just before the
            (stale/corrupt) content was read, or ``None`` if no such
            snapshot is available (in which case this is a no-op).

    Returns:
        True if ``f`` was actually removed by this call. False if it was
        already gone, a Windows sharing violation on the quarantine rename
        outlasted the retry budget (see
        :func:`_retry_on_windows_sharing_violation`), a concurrent
        replacement was detected and restored (or superseded by a
        still-newer replacement, in which case the quarantined copy is
        simply discarded), or the final removal itself failed (e.g.
        permission denied) — in the quarantine-restore cases the original
        content is put back at its original path (when nothing newer has
        since taken its place) so it isn't silently lost as an orphaned
        quarantine file.
    """
    if stat_before is None:
        return False

    quarantine = f.with_name(f".{f.name}.prune-{uuid.uuid4().hex}")
    try:
        _retry_on_windows_sharing_violation(lambda: os.rename(f, quarantine))
    except FileNotFoundError:
        return False  # Already gone -- nothing to prune.
    except OSError as e:
        logger.warning(
            "Could not quarantine run record %s for deletion (%s); it will be "
            "retried on the next scan and may linger in `conductor status` / "
            "`fleet list`",
            f,
            e,
        )
        return False

    try:
        stat_now = quarantine.stat()
    except OSError:
        # Vanished (or otherwise un-stat-able) between the rename we just
        # did and this stat. A best-effort, non-clobbering restore handles
        # both sub-cases without crashing a tolerant scan: if the
        # quarantine file is genuinely gone this is a silent no-op, and if
        # it merely couldn't be stat'd (but still exists) it is restored
        # rather than left behind as an orphaned `.prune-*` artifact.
        _restore_if_absent(quarantine, f)
        return False

    if (stat_now.st_ino, stat_now.st_dev) != (stat_before.st_ino, stat_before.st_dev):
        logger.debug(
            "Restoring %s: replaced concurrently since it was read (captured via %s)",
            f,
            quarantine,
        )
        _restore_if_absent(quarantine, f)
        return False

    if _safe_unlink(quarantine):
        return True

    # The final unlink itself failed (e.g. permission denied, read-only
    # filesystem). Restore the file to its original path rather than
    # leaving an orphaned `.prune-*` artifact around -- the next scan will
    # retry deletion from scratch. Non-clobbering: a concurrent writer may
    # already have created a fresh record at `f` in the gap between the
    # quarantine rename above and this restoration attempt.
    _restore_if_absent(quarantine, f)
    return False


def _load_record_file(f: Path) -> tuple[RunRecord | None, bool, os.stat_result | None]:
    """Read and parse a single record file.

    ``stat`` is captured *before* the read (rather than atomically via an
    open file descriptor) so the file's identity snapshot is available even
    when the read itself fails — this is what lets a caller later delete the
    file only if it is unchanged (see :func:`_delete_if_unchanged`). The
    stat-then-read ordering leaves a narrow window (a concurrent replace
    landing between the two calls) that a single-descriptor read would
    close entirely, but it keeps this function's I/O calls independently
    mockable, which the existing test suite relies on.

    Returns:
        A ``(record, corrupt, stat)`` tuple. ``record`` is the parsed
        :class:`RunRecord`, or ``None`` if it couldn't be produced.
        ``corrupt`` is only meaningful when ``record`` is ``None``: ``True``
        means the file's *content* is unrecoverable (malformed JSON, not a
        JSON object, invalid UTF-8, missing the required ``pid`` field, or a
        field with an unsafe/wrong-typed value) and safe to delete;
        ``False`` means the file could not even be *read* (vanished
        mid-scan, a permission error, or another transient I/O error) — in
        that case the file must be left alone rather than treated as
        corrupt, since a transient read failure is not evidence the record
        is bad. ``stat`` is the pre-read snapshot described above, or
        ``None`` when the file had already vanished before it could even be
        stat'd.
    """
    try:
        stat_before = f.stat()
    except OSError:
        # Vanished before we could even stat it — nothing to prune.
        return None, False, None

    try:
        text = f.read_text(encoding="utf-8")
    except FileNotFoundError:
        # Vanished mid-scan (e.g. removed by its own process exiting).
        # Nothing to delete — the file is already gone.
        return None, False, None
    except UnicodeDecodeError:
        # Bytes on disk aren't valid UTF-8 -- genuinely corrupt content, not
        # a transient I/O issue.
        return None, True, stat_before
    except OSError:
        # Permission denied or other transient I/O error. Leave the file in
        # place; a corrupt read must not delete a record that may well
        # belong to a still-running process.
        logger.warning("Could not read run record file: %s", f, exc_info=True)
        return None, False, None

    try:
        data = json.loads(text)
    except ValueError:
        # `json.JSONDecodeError` (a `ValueError` subclass) covers malformed
        # or truncated JSON from a non-atomic legacy write. A syntactically
        # valid but absurdly large integer literal (e.g. a corrupted/
        # attacker-influenced `"pid"` with thousands of digits) also raises
        # a plain `ValueError` here — CPython's integer-string conversion
        # guard (PEP hardening for CVE-2020-10735) rejects it during
        # `json.loads` itself, before `RunRecord.from_dict` ever runs. Both
        # cases are genuinely corrupt content, not a transient I/O issue.
        return None, True, stat_before
    except RecursionError:
        # A deeply nested malformed payload (e.g. thousands of unclosed
        # `[` / `{`) exhausts the interpreter's recursion limit inside the
        # (recursive-descent) JSON decoder before it can raise its usual
        # `JSONDecodeError`. `RecursionError` is a `RuntimeError` subclass,
        # not a `ValueError`, so it needs its own arm here -- but it's the
        # same class of problem (unrecoverable content), not a transient
        # I/O issue, so it's classified as corrupt too.
        return None, True, stat_before

    if not isinstance(data, dict):
        return None, True, stat_before

    try:
        return RunRecord.from_dict(data), False, stat_before
    except (ValueError, TypeError):
        return None, True, stat_before


def _read_and_prune(files: list[Path], *, require_run_id_match: bool = False) -> list[RunRecord]:
    """Parse ``files`` as run records, pruning stale/corrupt ones.

    A file whose *content* fails to parse is deleted (treated as
    corrupt/unrecoverable). A file that parses but whose ``pid`` is no
    longer alive is deleted (a stale record from a process that exited
    without cleaning up after itself, e.g. ``kill -9``). A file that could
    not be *read* at all (vanished mid-scan or a transient I/O error) is
    left alone. Every deletion goes through :func:`_delete_if_unchanged`,
    which performs the identity check and the removal as a single atomic
    rename rather than a separate ``stat()``-then-``unlink()`` pair — this
    closes (not just narrows) the window where a concurrent writer (e.g. a
    `resume` re-writing the same `run_id`) replaces the file between this
    function reading stale/corrupt content and deciding to delete it, which
    would otherwise destroy the new, live record instead of the stale one
    that was actually read. Deletions themselves are best-effort — an
    ``OSError`` while unlinking never escapes this function. All of this
    mirrors the existing posture of ``cli.pid.read_pid_files()``.

    Args:
        files: Candidate record files to parse.
        require_run_id_match: When ``True`` (used for this module's own
            ``<run_id>.json`` files, never for legacy ``.pid`` files), a
            parsed record whose ``run_id`` doesn't exactly equal the
            file's own stem is treated as corrupt and pruned rather than
            surfaced — a payload must not be allowed to claim an identity
            other than the one it was filed under.
    """
    results: list[RunRecord] = []
    for f in files:
        record, corrupt, stat_before = _load_record_file(f)
        if record is None:
            if corrupt:
                logger.debug("Removing corrupt run record: %s", f)
                _delete_if_unchanged(f, stat_before)
            continue
        if require_run_id_match and record.run_id != f.stem:
            logger.debug(
                "Removing run record with mismatched identity: %s (payload run_id=%r)",
                f,
                record.run_id,
            )
            _delete_if_unchanged(f, stat_before)
            continue
        if cli_pid.is_process_alive(record.pid):
            results.append(record)
        else:
            logger.debug("Cleaning up stale run record: %s (PID %s)", f, record.pid)
            _delete_if_unchanged(f, stat_before)
    return results


def _log_stem_timestamp(path: Path) -> datetime | None:
    """Extract the ``YYYYMMDD-HHMMSS`` start time from an event log's name.

    ``EventLogSubscriber`` formats that stamp with a naive ``datetime.now()``,
    so the value read back here is naive local time and is compared as such.

    Args:
        path: The candidate event log path.

    Returns:
        The parsed local start time, or ``None`` if the name does not carry
        one in the expected position.
    """
    m = _LOG_STEM_TIMESTAMP_RE.match(path.name)
    if m is None:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y%m%d-%H%M%S")
    except ValueError:
        return None


def _started_at_as_local_naive(started_at: str | None) -> datetime | None:
    """Parse a record's ``started_at`` into naive local time.

    Event log names carry a naive *local* stamp while ``started_at`` is
    written as an aware UTC timestamp, so the two are only comparable once
    the latter is converted and flattened.

    Args:
        started_at: ISO 8601 timestamp from a run record, or ``None``.

    Returns:
        The equivalent naive local ``datetime``, or ``None`` if unparseable.
    """
    if not started_at:
        return None
    try:
        parsed = datetime.fromisoformat(started_at)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def find_event_log_for_run(run_id: str, started_at: str | None = None) -> Path | None:
    """Locate the event log belonging to ``run_id``.

    ``EventLogSubscriber`` names its file
    ``conductor-<workflow>-<timestamp>-<run_id>.events.jsonl``, so a run id
    is enough to find the log even when the record that should have carried
    its path does not (a pre-Fleet-Manager ``.pid`` file, which has no such
    field). Without this, a run launched by an older installed Conductor
    shows up in the TUI with every derived column blank -- current step,
    tokens, cost, topology -- while its log sits on disk beside it.

    Run ids are short (8 hex chars) and a resumed run deliberately reuses
    its predecessor's, so one id can legitimately name several logs — and a
    test suite that pins an id produces dozens in the very same directory a
    real run writes to. Adopting the wrong one would show a run's details
    against another run's log, which is worse than showing none.

    ``started_at`` is what resolves that safely rather than giving up: the
    same stamp the filename carries is already in the record, so a candidate
    is only adopted when its embedded start time is the single nearest one
    within :data:`_LOG_MATCH_TOLERANCE_SECONDS` of it. Ambiguity that
    survives that — no ``started_at``, nothing inside the window, or two
    candidates equidistant — still returns ``None``.

    Args:
        run_id: The run identifier to search for.
        started_at: The record's ISO 8601 start time, used to disambiguate
            when the id alone matches more than one log.

    Returns:
        The matching log's path, or ``None`` when there is no match, the
        match cannot be resolved unambiguously, or the directory cannot be
        listed.
    """
    if not is_valid_run_id(run_id):
        return None
    try:
        # Not `retention.event_log_root()`: that one *creates* the directory
        # (and refuses a symlinked one) because it is about to delete inside
        # it. This is a read-only lookup on a path that may not exist yet.
        log_dir = Path(tempfile.gettempdir()) / "conductor"
        matches = sorted(log_dir.glob(f"conductor-*-{run_id}.events.jsonl"))
    except OSError:
        logger.debug("Could not scan for an event log for run_id=%s", run_id, exc_info=True)
        return None

    if not matches:
        return None
    if len(matches) == 1:
        return matches[0]

    target = _started_at_as_local_naive(started_at)
    if target is None:
        logger.debug(
            "Not adopting an event log for run_id=%s: %d candidates and no usable started_at",
            run_id,
            len(matches),
        )
        return None

    scored: list[tuple[float, Path]] = []
    for candidate in matches:
        stamp = _log_stem_timestamp(candidate)
        if stamp is None:
            continue
        delta = abs((stamp - target).total_seconds())
        if delta <= _LOG_MATCH_TOLERANCE_SECONDS:
            scored.append((delta, candidate))

    if not scored:
        logger.debug(
            "Not adopting an event log for run_id=%s: none of %d candidates started near %s",
            run_id,
            len(matches),
            started_at,
        )
        return None

    scored.sort(key=lambda pair: pair[0])
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        logger.debug(
            "Not adopting an event log for run_id=%s: %d candidates tie at %.0fs from start",
            run_id,
            len(scored),
            scored[0][0],
        )
        return None
    return scored[0][1]


class RunRecordScanError(ConductorError):
    """A strict record read could not establish complete evidence.

    Raised only by the opt-in ``strict=True`` readers. Their callers treat an
    incomplete inventory as "unknown", never as "no runs", so every problem
    found is collected rather than the first one alone.

    Attributes:
        problems: One human-readable description per unreadable, corrupt or
            mis-filed record, or per directory that could not be listed.
    """

    def __init__(self, problems: list[str]) -> None:
        self.problems = list(problems)
        summary = "; ".join(self.problems[:5])
        if len(self.problems) > 5:
            summary += f"; and {len(self.problems) - 5} more"
        super().__init__(f"Run record evidence is incomplete: {summary}")


def _list_strict(directory: Path, suffix: str, *, missing_ok: bool) -> list[Path]:
    """List ``*<suffix>`` files in ``directory``, raising on enumeration failure.

    ``Path.glob`` swallows ``OSError`` from the directory listing and yields
    nothing, which a strict reader must not mistake for "no records". Names
    starting with ``.`` are this module's own temp and quarantine files.
    """
    try:
        with os.scandir(directory) as entries:
            names = [e.name for e in entries]
    except FileNotFoundError:
        if missing_ok:
            return []
        raise
    return [
        directory / name
        for name in sorted(names)
        if name.endswith(suffix) and not name.startswith(".")
    ]


def _load_record_file_strict(f: Path) -> RunRecord | None:
    """Read one record file, raising ``ValueError`` for unreadable or corrupt content.

    Returns ``None`` only when the file disappeared (a run removing its own
    record on exit is the expected race, not missing evidence).
    """
    try:
        raw = f.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"{f}: could not be read ({exc})") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ValueError(f"{f}: malformed record ({type(exc).__name__})") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{f}: malformed record (not a JSON object)")
    try:
        return RunRecord.from_dict(data)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{f}: invalid record ({exc})") from exc


def _scan_run_records_strict() -> list[RunRecord]:
    """Strict, non-pruning live scan; see :func:`scan_run_records`."""
    problems: list[str] = []
    results: list[RunRecord] = []
    sources: list[tuple[Path, str, bool]] = []
    try:
        sources.append((run_records_dir(), ".json", True))
    except OSError as exc:
        raise RunRecordScanError([f"run records directory unavailable ({exc})"]) from exc
    sources.append((cli_pid.pid_dir(), ".pid", False))

    for directory, suffix, is_json in sources:
        try:
            files = _list_strict(directory, suffix, missing_ok=True)
        except OSError as exc:
            problems.append(f"{directory}: could not be listed ({exc})")
            continue
        for f in files:
            try:
                record = _load_record_file_strict(f)
            except ValueError as exc:
                problems.append(str(exc))
                continue
            if record is None:
                continue
            if is_json and record.run_id != f.stem:
                problems.append(f"{f}: records run_id {record.run_id!r}, not its filename")
                continue
            if not is_json and record.port is None:
                if cli_pid.is_process_alive(record.pid):
                    problems.append(f"{f}: live legacy PID record has no port")
                continue
            if cli_pid.is_process_alive(record.pid):
                results.append(record)
    if problems:
        raise RunRecordScanError(problems)
    return results


def scan_run_records(*, strict: bool = False) -> list[RunRecord]:
    """Read every run record **without modifying anything on disk**.

    :func:`read_run_records` is the maintenance path: it prunes stale and
    corrupt records as it goes, which is right for ``stop`` and wrong for
    anything whose contract is to observe. A reader that deletes turns a
    diagnostic command into the one that loses the run it was asked about,
    so read-only callers (``conductor status``) use this instead — the same
    split ``cli.pid`` draws between ``scan_pid_files`` and
    ``read_pid_files``.

    Like that pair, this still filters to live processes (a dead run is not
    "running") and still tolerates corrupt, vanished, unreadable, or
    legacy-shaped files by skipping them: one bad file must not take down
    the listing of every other run.

    ``strict=True`` (used by ``conductor service``, which must not read an
    incomplete inventory as "nothing is running") keeps the same scope and
    the same non-pruning contract, but raises :class:`RunRecordScanError`
    for a directory that cannot be listed or a record that is unreadable,
    corrupt, filed under another run's id, or a live legacy PID record without
    a port. A record that disappears mid-scan is still skipped: that is a run
    removing its own record.

    Returns:
        List of :class:`RunRecord` for every run whose process is confirmed
        alive, in filename order, merging ``run_id``-keyed records with
        legacy port-keyed ``.pid`` files.

    Raises:
        RunRecordScanError: Only with ``strict=True``.
    """
    if strict:
        return _scan_run_records_strict()

    results: list[RunRecord] = []

    # Sorted rather than raw glob order: the listing is user-facing, and
    # ``Path.glob`` order is filesystem-dependent.
    for f in sorted(run_records_dir().glob("*.json")):
        record, _corrupt, _stat = _load_record_file(f)
        if record is None:
            continue
        if record.run_id != f.stem:
            # Same identity guard read_run_records applies, minus the delete.
            continue
        if cli_pid.is_process_alive(record.pid):
            results.append(record)

    for f in sorted(cli_pid.pid_dir().glob("*.pid")):
        record, _corrupt, _stat = _load_record_file(f)
        if record is None:
            continue
        if record.port is None:
            # A *legacy* .pid file always recorded a port -- it was the file's
            # own key. One without a port is malformed, not a foreground run,
            # so it is skipped here exactly as ``cli.pid.scan_pid_files``
            # skips it. (``port=None`` is only meaningful for a modern ``fg``
            # run record, which lives in the .json branch above.)
            logger.warning("Skipping legacy PID file without a port: %s", f)
            continue
        if cli_pid.is_process_alive(record.pid):
            results.append(record)

    return results


def read_run_records() -> list[RunRecord]:
    """Return run records for every process that is still alive.

    Combines two sources:

    - Every ``*.json`` file in :func:`run_records_dir` (the
      ``CONDUCTOR_HOME``-aware location this module writes to).
    - Every legacy ``*.pid`` file in ``cli.pid.pid_dir()`` (always
      ``~/.conductor/runs/``, ignoring ``CONDUCTOR_HOME`` — see that
      function's docstring), surfaced as ``RunRecord``s with ``mode="bg"``.

    Stale records (dead ``pid``) and corrupt/unparseable files are pruned
    from disk as a side effect, matching the tolerant posture of
    ``cli.pid.read_pid_files()``. This function never raises for a corrupt,
    vanished, unreadable, or legacy-shaped file.

    Returns:
        List of :class:`RunRecord` for every run whose process is confirmed
        alive.
    """
    results = _read_and_prune(list(run_records_dir().glob("*.json")), require_run_id_match=True)
    results += _read_and_prune(list(cli_pid.pid_dir().glob("*.pid")))
    return results


def read_run_record(run_id: str) -> RunRecord | None:
    """Return the single run record keyed by ``run_id``.

    Unlike :func:`read_run_records`, this never deletes anything: a
    concurrent atomic write (temp file + ``os.replace``) is the expected
    reason a read might transiently fail to find or parse the file, not
    corruption. This is the primitive a parent-side launch gate polls while
    waiting for its child to report in (D2).

    Args:
        run_id: The run identifier to look up.

    Returns:
        The parsed :class:`RunRecord`, or ``None`` if ``run_id`` isn't a
        path-safe run id, the record is absent, it could not (yet) be
        parsed, or the parsed payload's own ``run_id`` field doesn't
        exactly equal the requested key (guards against a record written
        under one name that claims to be another, including a payload with
        a missing/empty ``run_id`` — since ``run_id`` here is always a
        non-empty path-safe string, that can never match by coincidence).
        Does not check liveness — a caller that just wrote the record for
        its own process wouldn't want a liveness race to hide it.
    """
    if not is_valid_run_id(run_id):
        return None
    filepath = run_records_dir() / f"{run_id}.json"
    record, _corrupt, _stat = _load_record_file(filepath)
    if record is None:
        return None
    if record.run_id != run_id:
        return None
    return record


def remove_run_record(run_id: str) -> bool:
    """Remove the run record file for ``run_id``, if it exists.

    Args:
        run_id: The run identifier to remove.

    Returns:
        True only if a record file existed and this call actually removed
        it. False otherwise — this includes ``run_id`` values that aren't
        path-safe (which never have a corresponding file by construction,
        see :func:`write_run_record`), a ``run_id`` with no on-disk record,
        and a removal that was attempted but failed (e.g. permission
        denied) or lost a race to a concurrent deletion. A prior
        ``.exists()`` check followed by a separate ``unlink()`` call would
        itself be a check-then-act race (the file could vanish in between)
        and would also report success even when the removal failed — both
        are avoided by treating ``_safe_unlink``'s own return value as the
        single source of truth for whether removal occurred.
    """
    if not is_valid_run_id(run_id):
        return False
    filepath = run_records_dir() / f"{run_id}.json"
    removed = _safe_unlink(filepath)
    if removed:
        logger.debug("Removed run record: %s", filepath)
    return removed


def remove_run_record_for_current_process() -> bool:
    """Find and remove the run record matching the current process.

    Mirrors the shape of ``cli.pid.remove_pid_file_for_current_process()``:
    called by a run on exit to clean up its own record, matching by ``pid``
    rather than requiring the caller to have retained its own ``run_id``.

    Returns:
        True only if a matching record file existed and this call actually
        removed it. False otherwise, including when a match was found but
        the removal itself was suppressed by :func:`_delete_if_unchanged`
        (a concurrent replacement was detected and restored, or the
        underlying unlink failed) — the record was not actually removed in
        that case, so this must not report success.
    """
    current_pid = os.getpid()
    d = run_records_dir()

    for f in d.glob("*.json"):
        record, _corrupt, stat_before = _load_record_file(f)
        if record is not None and record.pid == current_pid:
            removed = _delete_if_unchanged(f, stat_before)
            if removed:
                logger.debug("Removed run record for current process (PID %s): %s", current_pid, f)
            return removed
    return False


# ---------------------------------------------------------------------------
# Terminal run records (MCP server plan E2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TerminalRunRecord:
    """A completed run's tombstone, resolvable by ``run_id`` after its process exits.

    Written once, in the same ``finally`` block that removes the *live*
    :class:`RunRecord`, to ``terminal_records_dir()/<run_id>.json`` — see
    ``docs/projects/mcp-server/conductor-mcp.design.md``'s *Key Components →
    4* for the full rationale, including why this lives in a ``terminal/``
    subdirectory rather than beside the live record.

    Every field tolerates being *absent* from a parsed payload (see
    :meth:`from_dict`): unlike :class:`RunRecord`, no field here is required
    for a record to parse, so a tombstone written by a newer Conductor that
    has since dropped or renamed a field still loads with sensible
    defaults rather than being rejected outright.

    Attributes:
        run_id: Unique run identifier, matching the (now-removed) live
            record's.
        workflow_path: Path to the workflow YAML file, as given on the CLI.
        workflow_name: The workflow file's stem.
        started_at: ISO 8601 timestamp of when the run started.
        ended_at: ISO 8601 timestamp of when the run's process wrote this
            tombstone.
        status: The run's terminal status — ``"success"`` or ``"failed"``
            for every record this module itself writes; a forward-compat
            placeholder of ``"unknown"`` is substituted when the field is
            absent from the parsed payload.
        output: The rendered ``output:`` dict (or the ``WorkflowTerminated``
            exception's own ``output``) — ``{}`` on an unexpected failure
            that never produced one.
        error_type: The exception's class name on failure, else ``None``.
        error_message: The exception's message on failure, else ``None``.
        total_tokens: Total tokens consumed across the run, else ``None``
            when usage totals could not be read.
        total_cost_usd: Total USD cost across the run, else ``None``.
        unpriced_agent_count: Count of agents whose model had no resolvable
            pricing (see ``engine/pricing.py``); ``0`` when absent.
        event_log_path: Path to the run's JSONL event log.
        bg_stderr_log: Path to the ``--web-bg`` child's captured stderr
            log, or ``None`` for a foreground run (or an unavailable one).
        bg_stdout_log: Path to the ``--web-bg`` child's captured stdout
            log, or ``None``.
        billing: Provenance of the executions behind ``total_cost_usd`` (engine
            basis), or ``None`` when no execution stated it (older records,
            providers that report nothing).
        service: Snapshot of the run's reserved ``conductor_service*`` metadata
            (monitor, spec, scheduled occurrence) for a service-launched run,
            else ``None``. Optional enrichment: a malformed value is logged
            and read as ``None`` rather than making the outcome unreadable.
    """

    run_id: str
    workflow_path: str
    workflow_name: str
    started_at: str
    ended_at: str
    status: str
    output: dict[str, Any]
    error_type: str | None
    error_message: str | None
    total_tokens: int | None
    total_cost_usd: float | None
    unpriced_agent_count: int
    event_log_path: str
    bg_stderr_log: str | None
    bg_stdout_log: str | None
    billing: AggregateBilling | None = None
    service: dict[str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe representation."""
        data = self._base_dict()
        if self.service:
            data["service"] = dict(self.service)
        return data

    def _base_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "workflow_path": self.workflow_path,
            "workflow_name": self.workflow_name,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "status": self.status,
            "output": self.output,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "total_tokens": self.total_tokens,
            "total_cost_usd": self.total_cost_usd,
            "unpriced_agent_count": self.unpriced_agent_count,
            "event_log_path": self.event_log_path,
            "bg_stderr_log": self.bg_stderr_log,
            "bg_stdout_log": self.bg_stdout_log,
            "billing": self.billing.to_wire() if self.billing is not None else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TerminalRunRecord:
        """Build a :class:`TerminalRunRecord` from a parsed JSON payload.

        Every field is optional: a missing key falls back to an empty
        string / ``None`` / ``0`` / ``{}`` as appropriate rather than
        raising, so a record written by a newer Conductor version (which
        may have dropped a field this version still expects) still parses.
        A field that *is* present but the wrong type still raises
        ``ValueError`` — that is genuinely corrupt content, not a forward-
        compatible omission.

        Raises:
            ValueError: If any present field has the wrong type.
        """
        workflow_path = _coerce_optional_str(data.get("workflow_path"), "workflow_path")
        workflow_name = _coerce_optional_str(data.get("workflow_name"), "workflow_name") or (
            Path(workflow_path).stem if workflow_path else ""
        )
        status = _coerce_optional_str(data.get("status"), "status") or "unknown"

        return cls(
            run_id=_coerce_optional_str(data.get("run_id"), "run_id"),
            workflow_path=workflow_path,
            workflow_name=workflow_name,
            started_at=_coerce_optional_str(data.get("started_at"), "started_at"),
            ended_at=_coerce_optional_str(data.get("ended_at"), "ended_at"),
            status=status,
            output=_coerce_dict(data.get("output"), "output"),
            error_type=_coerce_optional_str_or_none(data.get("error_type"), "error_type"),
            error_message=_coerce_optional_str_or_none(data.get("error_message"), "error_message"),
            total_tokens=_coerce_optional_int(data.get("total_tokens"), "total_tokens"),
            total_cost_usd=_coerce_optional_float(data.get("total_cost_usd"), "total_cost_usd"),
            unpriced_agent_count=_coerce_int_default(
                data.get("unpriced_agent_count"), "unpriced_agent_count", 0
            ),
            event_log_path=_coerce_optional_str(data.get("event_log_path"), "event_log_path"),
            bg_stderr_log=_coerce_optional_str_or_none(data.get("bg_stderr_log"), "bg_stderr_log"),
            bg_stdout_log=_coerce_optional_str_or_none(data.get("bg_stdout_log"), "bg_stdout_log"),
            billing=_coerce_billing(data.get("billing"), "billing"),
            service=_coerce_service_snapshot(data.get("service")),
        )


def _coerce_service_snapshot(value: Any) -> dict[str, str] | None:
    """Read the optional service snapshot, tolerating (and reporting) a malformed one."""
    if value is None:
        return None
    if isinstance(value, dict) and all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        return dict(value)
    logger.warning("Ignoring malformed service metadata in a terminal run record")
    return None


def terminal_records_dir() -> Path:
    """Return the directory used for terminal run records, creating it if needed.

    A subdirectory of :func:`run_records_dir`, not a sibling file. This is
    load-bearing, not cosmetic: :func:`read_run_records`,
    :func:`scan_run_records`, and
    :func:`remove_run_record_for_current_process` all glob
    ``run_records_dir().glob("*.json")`` **non-recursively**, so nothing
    filed under ``terminal/`` is ever listed, mistaken for a live record, or
    raced against by those three functions — see
    ``docs/projects/mcp-server/conductor-mcp.design.md``'s *Why a
    subdirectory, not a sibling file*.

    Returns:
        Path to ``<run_records_dir>/terminal/``.
    """
    d = run_records_dir() / "terminal"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _load_terminal_record_file(
    f: Path,
) -> tuple[TerminalRunRecord | None, bool, os.stat_result | None]:
    """Read and parse a single terminal record file.

    Mirrors :func:`_load_record_file`'s classification of a parse failure
    into "corrupt content" vs. "transient read error" (see that function's
    docstring for the detailed rationale of each branch), but for
    :class:`TerminalRunRecord`. There is no liveness to check for a
    terminal record — the process it describes has, by definition, already
    exited — so this helper never itself deletes anything; that is left to
    :func:`remove_terminal_record` and, longer-term, ``fleet.retention``.

    Returns:
        A ``(record, corrupt, stat)`` tuple with the same meaning as
        :func:`_load_record_file`'s.
    """
    try:
        stat_before = f.stat()
    except OSError:
        return None, False, None

    try:
        text = f.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, False, None
    except UnicodeDecodeError:
        return None, True, stat_before
    except OSError:
        logger.warning("Could not read terminal run record file: %s", f, exc_info=True)
        return None, False, None

    try:
        data = json.loads(text)
    except ValueError:
        # See `_load_record_file`'s matching branch: malformed/truncated
        # JSON and CPython's integer-string conversion guard both surface
        # as `ValueError` here.
        return None, True, stat_before
    except RecursionError:
        return None, True, stat_before

    if not isinstance(data, dict):
        return None, True, stat_before

    try:
        return TerminalRunRecord.from_dict(data), False, stat_before
    except (ValueError, TypeError):
        return None, True, stat_before


def write_terminal_record(record: TerminalRunRecord) -> Path | None:
    """Atomically write ``record`` to ``<terminal_records_dir>/<run_id>.json``.

    Unlike :func:`write_run_record`, this function never raises. It is
    called from ``cli/run.py``'s ``finally`` block, immediately before
    :func:`remove_run_record_for_current_process` removes the live record,
    and a failure to persist this diagnostic tombstone — an unsafe
    ``run_id``, a read-only ``$CONDUCTOR_HOME``, a full disk — must never
    prevent that cleanup, or the rest of the run's teardown, from
    completing.

    Args:
        record: The terminal run record to persist.

    Returns:
        Path to the written record file, or ``None`` if the write could
        not be completed.
    """
    if not is_valid_run_id(record.run_id):
        logger.warning(
            "Refusing to write terminal run record with unsafe run_id: %r", record.run_id
        )
        return None

    try:
        d = terminal_records_dir()
        filepath = d / f"{record.run_id}.json"

        fd, tmp_name = tempfile.mkstemp(prefix=f".{record.run_id}.", suffix=".tmp", dir=d)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(record.to_dict(), f, indent=2)
            _replace_with_retry(tmp_name, filepath)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise
    except OSError:
        logger.warning(
            "Could not write terminal run record for run_id=%s", record.run_id, exc_info=True
        )
        return None

    logger.debug("Wrote terminal run record: %s", filepath)
    return filepath


def read_terminal_record(run_id: str, *, strict: bool = False) -> TerminalRunRecord | None:
    """Return the single terminal record keyed by ``run_id``.

    A single-key lookup, mirroring :func:`read_run_record`: never scans the
    whole directory and never deletes anything, even if the file is
    corrupt or its own ``run_id`` field doesn't match the requested key —
    pruning a terminal record is out of scope for this function (and for
    this epic; see ``fleet.retention``).

    Args:
        run_id: The run identifier to look up.

    Returns:
        The parsed :class:`TerminalRunRecord`, or ``None`` if ``run_id``
        isn't a path-safe run id, the record is absent, it could not be
        parsed, or the parsed payload's own ``run_id`` field doesn't
        exactly equal the requested key.

        With ``strict=True``, ``None`` means only "no such record": an
        unreadable directory or file, corrupt content, or a payload claiming
        another run's id raises :class:`RunRecordScanError` instead, so a
        caller deciding whether a run completed can tell absence from
        evidence it could not read. Still never deletes anything.

    Raises:
        RunRecordScanError: Only with ``strict=True``.
        ValueError: With ``strict=True``, for an unsafe ``run_id``.
    """
    if strict:
        return _read_terminal_record_strict(run_id)
    if not is_valid_run_id(run_id):
        return None
    filepath = terminal_records_dir() / f"{run_id}.json"
    record, _corrupt, _stat = _load_terminal_record_file(filepath)
    if record is None:
        return None
    if record.run_id != run_id:
        return None
    return record


def _read_terminal_record_strict(run_id: str) -> TerminalRunRecord | None:
    """Strict single-key terminal lookup; see :func:`read_terminal_record`."""
    _validate_run_id(run_id)
    try:
        filepath = terminal_records_dir() / f"{run_id}.json"
        raw = filepath.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RunRecordScanError([f"terminal record for {run_id}: unreadable ({exc})"]) from exc
    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
        record = TerminalRunRecord.from_dict(data)
    except (UnicodeDecodeError, ValueError, TypeError, RecursionError) as exc:
        raise RunRecordScanError([f"{filepath}: corrupt terminal record ({exc})"]) from exc
    if record.run_id != run_id:
        raise RunRecordScanError(
            [f"{filepath}: records run_id {record.run_id!r}, not its filename"]
        )
    return record


def read_terminal_records(limit: int | None = None) -> list[TerminalRunRecord]:
    """Return every terminal run record, sorted newest-first by ``ended_at``.

    Read-only: unlike :func:`read_run_records`, this never prunes anything
    from disk as a side effect. A corrupt, vanished, or unparseable file is
    silently skipped rather than raised or deleted — deleting a stale
    terminal record is ``fleet.retention``'s job (matched to its run's
    event log lifecycle), not this query path's.

    Args:
        limit: If given, return at most this many records — the newest
            ``limit`` by ``ended_at``. A caller such as a future MCP
            ``runs`` toolset or the TUI History screen renders this list
            on every invocation and must bound how much it reads.

    Returns:
        List of :class:`TerminalRunRecord`, newest-first by ``ended_at``.
    """
    results: list[TerminalRunRecord] = []

    # Sorted rather than raw glob order, matching `scan_run_records()`:
    # `Path.glob` order is filesystem-dependent and this listing is
    # user-facing (indirectly re-sorted by `ended_at` below, but a stable
    # starting order keeps ties -- e.g. two records with an identical
    # `ended_at` -- deterministic).
    for f in sorted(terminal_records_dir().glob("*.json")):
        record, _corrupt, _stat = _load_terminal_record_file(f)
        if record is None:
            continue
        if record.run_id != f.stem:
            # Same identity guard `read_run_records` applies: a payload
            # must not be allowed to claim an identity other than the one
            # it was filed under.
            continue
        results.append(record)

    results.sort(key=lambda r: r.ended_at, reverse=True)
    if limit is not None:
        results = results[:limit]
    return results


def remove_terminal_record(run_id: str) -> bool:
    """Remove the terminal run record file for ``run_id``, if it exists.

    Args:
        run_id: The run identifier to remove.

    Returns:
        True only if a record file existed and this call actually removed
        it. False otherwise — including an unsafe ``run_id`` (which never
        has a corresponding file by construction) and a removal that was
        attempted but failed or found nothing to remove.
    """
    if not is_valid_run_id(run_id):
        return False
    filepath = terminal_records_dir() / f"{run_id}.json"
    removed = _safe_unlink(filepath)
    if removed:
        logger.debug("Removed terminal run record: %s", filepath)
    return removed
