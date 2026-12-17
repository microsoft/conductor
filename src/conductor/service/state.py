"""Persistent operational state of the service supervisor.

Lives under ``$CONDUCTOR_HOME/service/``, separate from fleet run records:

- ``state.json``: per-monitor failure counts, retry deadlines, the identity
  of the last attempt, successful completion, and pending launch intents.
- ``heartbeat.json``: when the supervisor last looked, what it last did, and
  any configuration or discovery error, for ``conductor service status``.

Input and environment mappings are not stored directly. Operational identifiers
and free-form diagnostics are stored; diagnostics may contain sensitive values
from launch failures. Run ownership is rediscovered from the runs' own metadata.

Writes are atomic (same-directory temporary file, ``os.replace``); writes and
reads are retried briefly on a Windows sharing violation. POSIX directories and
files are owner-only; Windows access depends on inherited filesystem ACLs.
Permission failures abort the write.
A corrupt or unrecognized file is an error, never an empty state: an empty
state would forget a pending launch and allow a duplicate.

Scheduled monitors add a ``schedule`` object (cadence cursor, the one coalesced
work item, the active pass, health counters) and pending launches gain their
occurrence (``due_at``, ``missed``). These fields are written only when set, so
the state of a configuration without schedules is byte-for-byte what earlier
releases wrote and read.

Per-monitor control adds ``paused_at`` (a monitor paused with ``conductor service
pause``) and a ``manual`` marker on the owed work item (a pass accepted by
``conductor service trigger``). Both are omitted while unset, so state that never
used them is unchanged; a release without them refuses state that does.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Literal

from conductor.exceptions import ConductorError
from conductor.run_id import is_valid_run_id

STATE_VERSION = 1
STATE_FILE_NAME = "state.json"
HEARTBEAT_FILE_NAME = "heartbeat.json"

_SHARING_VIOLATION_RETRIES = 10
_SHARING_VIOLATION_DELAY_SECONDS = 0.05

PendingStage = Literal["intent", "unconfirmed", "unrecorded"]


class ServiceStateError(ConductorError):
    """The state file could not be read, parsed or written."""


@dataclass
class PendingLaunch:
    """A launch whose outcome is not yet known.

    Journaled *before* spawning, so a supervisor that crashes mid-launch
    finds it on restart and looks for the run instead of launching another.

    Attributes:
        run_id: The preallocated run id.
        port: The preallocated dashboard port.
        spec: The specification hash the launch used.
        created_at: Epoch seconds when the intent was journaled.
        stage: ``intent`` (spawn not yet reported), ``unconfirmed`` (the
            launcher could not confirm the outcome) or ``unrecorded`` (running
            but its run record was not confirmed).
        candidate_pids: Pids that may belong to the launch.
        helper_pid: The launch helper's pid, when known.
        reason: The launcher's diagnostic, when there was one.
        due_at: The scheduled occurrence the launch is for (scheduled monitors only).
        missed: Whether that occurrence is a recovery for a missed one.
    """

    run_id: str
    port: int
    spec: str
    created_at: float
    stage: PendingStage = "intent"
    candidate_pids: list[int] = field(default_factory=list)
    helper_pid: int | None = None
    reason: str | None = None
    due_at: float | None = None
    missed: bool | None = None


@dataclass
class WorkItem:
    """The one pass a scheduled monitor still owes.

    Newly due occurrences and failure retries coalesce into this single item; it is
    consumed in the same journal write that records the launch intent.

    Attributes:
        due_at: The occurrence (epoch seconds) the pass is for.
        missed: Whether the occurrence was missed while the supervisor was away.
        retry: Whether the item retries a failed pass rather than a new occurrence.
        queued_at: Epoch seconds the item was created or last coalesced.
        manual: Whether a ``conductor service trigger`` request owes this pass. A manual
            item bypasses restart backoff once and is never replaced by a schedule tick.
    """

    due_at: float
    queued_at: float
    missed: bool = False
    retry: bool = False
    manual: bool = False


@dataclass
class ActivePass:
    """The scheduled pass currently launched and not yet counted as ended.

    Attributes:
        run_id: The pass's run id.
        due_at: Its occurrence.
        missed: Whether it recovers a missed occurrence.
        started_at: Epoch seconds it was launched.
        deadline: Epoch seconds after which it is stopped (``pass_timeout``), or ``None``.
        timeout_requested_at: When the timeout stop was decided; journaled before stopping
            so the timeout is counted exactly once, even across a crash.
        stop_problem: Why the timeout stop could not be confirmed, while it cannot.
    """

    run_id: str
    due_at: float
    started_at: float
    missed: bool = False
    deadline: float | None = None
    timeout_requested_at: float | None = None
    stop_problem: str | None = None


@dataclass
class SkipRecord:
    """The most recent occurrence a scheduled monitor did not run.

    Attributes:
        due_at: The skipped occurrence.
        at: When it was skipped.
        reason: ``overlap`` (a pass was still running) or ``missed`` (missed while away).
    """

    due_at: float
    at: float
    reason: str


@dataclass
class ScheduleState:
    """Cadence and health of a scheduled monitor.

    Attributes:
        key: The cadence identity the cursor belongs to; a different key resets it.
        anchor: The instant an interval schedule counts from (when it was enabled).
        cursor: Occurrences at or before this instant are consumed and never revisited,
            even if the clock moves backwards.
        next_due: The next occurrence after the cursor, for status and wake-ups.
        work: The coalesced pass still owed, if any.
        active: The launched pass not yet counted as ended.
        last_success_at: When a pass last succeeded.
        blocked_streak: Consecutive occurrences that came due while a pass was still
            running; three or more mark the monitor degraded.
        skipped: Occurrences skipped in total.
        last_skip: The most recent skipped occurrence.
    """

    key: str
    anchor: float
    cursor: float
    next_due: float | None = None
    work: WorkItem | None = None
    active: ActivePass | None = None
    last_success_at: float | None = None
    blocked_streak: int = 0
    skipped: int = 0
    last_skip: SkipRecord | None = None


@dataclass
class MonitorState:
    """Operational state of one monitor.

    Attributes:
        spec: Specification hash of the last attempt.
        failures: Consecutive quick exits or launch failures.
        retry_at: Epoch seconds before which no launch is attempted.
        last_run_id: Run id of the last attempt (launched or adopted).
        last_started_at: Epoch seconds the last attempt started.
        last_counted_run_id: The attempt most recently counted as ended, so
            an end is counted exactly once, across restarts too.
        completed_spec: Specification that completed and must not be
            relaunched (``on-failure`` success, or any end under ``never``).
        pending: A launch whose outcome is unknown.
        last_error: The last launch or stop problem, for status.
        last_exit: Terminal status, ``launch-failed`` or ``unknown`` for the last end.
        last_ended_at: Epoch seconds the last attempt was seen to end.
        schedule: Cadence and pass state of a scheduled monitor; ``None`` otherwise.
        paused_at: Epoch seconds the monitor was paused; ``None`` while it is not. A paused
            monitor launches nothing but its runs are still tracked and timed out.
    """

    spec: str | None = None
    failures: int = 0
    retry_at: float | None = None
    last_run_id: str | None = None
    last_started_at: float | None = None
    last_counted_run_id: str | None = None
    completed_spec: str | None = None
    pending: PendingLaunch | None = None
    last_error: str | None = None
    last_exit: str | None = None
    last_ended_at: float | None = None
    schedule: ScheduleState | None = None
    paused_at: float | None = None

    @property
    def paused(self) -> bool:
        """Whether the monitor is paused."""
        return self.paused_at is not None


_OPTIONAL_PENDING_FIELDS = ("due_at", "missed")


def _monitor_to_dict(ms: MonitorState) -> dict[str, Any]:
    """Serialize ``ms``, omitting scheduled-only and control fields that are unset."""
    data = asdict(ms)
    if data.get("schedule") is None:
        data.pop("schedule", None)
    else:
        work = data["schedule"].get("work")
        if isinstance(work, dict) and not work.get("manual"):
            work.pop("manual", None)
    if data.get("paused_at") is None:
        data.pop("paused_at", None)
    pending = data.get("pending")
    if isinstance(pending, dict):
        for name in _OPTIONAL_PENDING_FIELDS:
            if pending.get(name) is None:
                pending.pop(name, None)
    return data


@dataclass
class ServiceState:
    """The whole state file."""

    monitors: dict[str, MonitorState] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize with the schema version."""
        return {
            "version": STATE_VERSION,
            "monitors": {name: _monitor_to_dict(ms) for name, ms in sorted(self.monitors.items())},
        }


def _number_or_none(value: Any, where: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{where} must be a number or null")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError(f"{where} must be finite") from exc
    if not math.isfinite(number):
        raise ValueError(f"{where} must be finite")
    return number


def _str_or_none(value: Any, where: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{where} must be a string or null")
    return value


def _run_id_or_none(value: Any, where: str) -> str | None:
    text = _str_or_none(value, where)
    if text is not None and not is_valid_run_id(text):
        raise ValueError(f"{where} is not a valid run id")
    return text


def _bool_or_none(value: Any, where: str) -> bool | None:
    if value is None or isinstance(value, bool):
        return value
    raise ValueError(f"{where} must be a boolean or null")


def _flag(value: Any, where: str) -> bool:
    if isinstance(value, bool):
        return value
    raise ValueError(f"{where} must be a boolean")


def _required_number(value: Any, where: str) -> float:
    number = _number_or_none(value, where)
    if number is None:
        raise ValueError(f"{where} is required")
    return number


def _count(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{where} must be a non-negative integer")
    return value


def _object(data: Any, cls: type, where: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError(f"{where} must be an object")
    if data.keys() - {f.name for f in fields(cls)}:
        raise ValueError(f"{where} contains unrecognized fields")
    return data


def _work_from_dict(data: Any, where: str) -> WorkItem | None:
    if data is None:
        return None
    data = _object(data, WorkItem, where)
    return WorkItem(
        due_at=_required_number(data.get("due_at"), f"{where}.due_at"),
        queued_at=_required_number(data.get("queued_at"), f"{where}.queued_at"),
        missed=bool(_bool_or_none(data.get("missed", False), f"{where}.missed")),
        retry=bool(_bool_or_none(data.get("retry", False), f"{where}.retry")),
        manual=_flag(data.get("manual", False), f"{where}.manual"),
    )


def _active_from_dict(data: Any, where: str) -> ActivePass | None:
    if data is None:
        return None
    data = _object(data, ActivePass, where)
    run_id = _run_id_or_none(data.get("run_id"), f"{where}.run_id")
    if run_id is None:
        raise ValueError(f"{where}.run_id is required")
    return ActivePass(
        run_id=run_id,
        due_at=_required_number(data.get("due_at"), f"{where}.due_at"),
        started_at=_required_number(data.get("started_at"), f"{where}.started_at"),
        missed=bool(_bool_or_none(data.get("missed", False), f"{where}.missed")),
        deadline=_number_or_none(data.get("deadline"), f"{where}.deadline"),
        timeout_requested_at=_number_or_none(
            data.get("timeout_requested_at"), f"{where}.timeout_requested_at"
        ),
        stop_problem=_str_or_none(data.get("stop_problem"), f"{where}.stop_problem"),
    )


def _skip_from_dict(data: Any, where: str) -> SkipRecord | None:
    if data is None:
        return None
    data = _object(data, SkipRecord, where)
    reason = _str_or_none(data.get("reason"), f"{where}.reason")
    if reason is None:
        raise ValueError(f"{where}.reason is required")
    return SkipRecord(
        due_at=_required_number(data.get("due_at"), f"{where}.due_at"),
        at=_required_number(data.get("at"), f"{where}.at"),
        reason=reason,
    )


def _schedule_from_dict(data: Any, where: str) -> ScheduleState | None:
    if data is None:
        return None
    data = _object(data, ScheduleState, where)
    key = _str_or_none(data.get("key"), f"{where}.key")
    if not key:
        raise ValueError(f"{where}.key is required")
    return ScheduleState(
        key=key,
        anchor=_required_number(data.get("anchor"), f"{where}.anchor"),
        cursor=_required_number(data.get("cursor"), f"{where}.cursor"),
        next_due=_number_or_none(data.get("next_due"), f"{where}.next_due"),
        work=_work_from_dict(data.get("work"), f"{where}.work"),
        active=_active_from_dict(data.get("active"), f"{where}.active"),
        last_success_at=_number_or_none(data.get("last_success_at"), f"{where}.last_success_at"),
        blocked_streak=_count(data.get("blocked_streak", 0), f"{where}.blocked_streak"),
        skipped=_count(data.get("skipped", 0), f"{where}.skipped"),
        last_skip=_skip_from_dict(data.get("last_skip"), f"{where}.last_skip"),
    )


def _pid(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{where} must be a positive integer")
    return value


def _pending_from_dict(data: Any, where: str) -> PendingLaunch | None:
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ValueError(f"{where} must be an object or null")
    if data.keys() - {f.name for f in fields(PendingLaunch)}:
        raise ValueError(f"{where} contains unrecognized fields")
    run_id = _run_id_or_none(data.get("run_id"), f"{where}.run_id")
    if run_id is None:
        raise ValueError(f"{where}.run_id is required")
    port = data.get("port")
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        raise ValueError(f"{where}.port must be a TCP port")
    spec = _str_or_none(data.get("spec"), f"{where}.spec")
    created_at = _number_or_none(data.get("created_at"), f"{where}.created_at")
    if spec is None or created_at is None:
        raise ValueError(f"{where} requires spec and created_at")
    stage = data.get("stage", "intent")
    if stage not in ("intent", "unconfirmed", "unrecorded"):
        raise ValueError(f"{where}.stage is not recognized")
    pids = data.get("candidate_pids", [])
    if not isinstance(pids, list):
        raise ValueError(f"{where}.candidate_pids must be a list")
    helper_pid = data.get("helper_pid")
    return PendingLaunch(
        run_id=run_id,
        port=port,
        spec=spec,
        created_at=created_at,
        stage=stage,
        candidate_pids=[_pid(p, f"{where}.candidate_pids") for p in pids],
        helper_pid=None if helper_pid is None else _pid(helper_pid, f"{where}.helper_pid"),
        reason=_str_or_none(data.get("reason"), f"{where}.reason"),
        due_at=_number_or_none(data.get("due_at"), f"{where}.due_at"),
        missed=_bool_or_none(data.get("missed"), f"{where}.missed"),
    )


def _monitor_from_dict(data: Any, where: str) -> MonitorState:
    if not isinstance(data, dict):
        raise ValueError(f"{where} must be an object")
    if data.keys() - {f.name for f in fields(MonitorState)}:
        raise ValueError(f"{where} contains unrecognized fields")
    failures = data.get("failures", 0)
    if isinstance(failures, bool) or not isinstance(failures, int) or failures < 0:
        raise ValueError(f"{where}.failures must be a non-negative integer")
    return MonitorState(
        spec=_str_or_none(data.get("spec"), f"{where}.spec"),
        failures=failures,
        retry_at=_number_or_none(data.get("retry_at"), f"{where}.retry_at"),
        last_run_id=_run_id_or_none(data.get("last_run_id"), f"{where}.last_run_id"),
        last_started_at=_number_or_none(data.get("last_started_at"), f"{where}.last_started_at"),
        last_counted_run_id=_run_id_or_none(
            data.get("last_counted_run_id"), f"{where}.last_counted_run_id"
        ),
        completed_spec=_str_or_none(data.get("completed_spec"), f"{where}.completed_spec"),
        pending=_pending_from_dict(data.get("pending"), f"{where}.pending"),
        last_error=_str_or_none(data.get("last_error"), f"{where}.last_error"),
        last_exit=_str_or_none(data.get("last_exit"), f"{where}.last_exit"),
        last_ended_at=_number_or_none(data.get("last_ended_at"), f"{where}.last_ended_at"),
        schedule=_schedule_from_dict(data.get("schedule"), f"{where}.schedule"),
        paused_at=_number_or_none(data.get("paused_at"), f"{where}.paused_at"),
    )


def state_from_dict(data: Any) -> ServiceState:
    """Parse required integer ``version`` and ``monitors`` fields.

    Monitor fields default to :class:`MonitorState` defaults. Pending launches
    require run_id, port, spec and created_at; other fields use their defaults.
    Unknown fields or invalid values raise ``ValueError``.
    """
    if not isinstance(data, dict):
        raise ValueError("state must be a JSON object")
    if data.keys() - {"version", "monitors"}:
        raise ValueError("state contains unrecognized fields")
    version = data.get("version")
    if type(version) is not int or version != STATE_VERSION:
        raise ValueError(f"unsupported state version {data.get('version')!r}")
    monitors = data.get("monitors")
    if not isinstance(monitors, dict):
        raise ValueError("monitors must be an object")
    return ServiceState(
        monitors={
            str(name): _monitor_from_dict(ms, f"monitors.{name}") for name, ms in monitors.items()
        }
    )


def _retry_sharing_violation[T](op: Callable[[], T]) -> T:
    if sys.platform != "win32":
        return op()
    for _ in range(_SHARING_VIOLATION_RETRIES - 1):
        try:
            return op()
        except PermissionError:
            time.sleep(_SHARING_VIOLATION_DELAY_SECONDS)
    return op()


def ensure_private_dir(directory: Path) -> None:
    """Ensure POSIX owner-only access, raising ``OSError`` if tightening fails.

    Windows directories retain their inherited filesystem ACLs.
    """
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if sys.platform != "win32":
        os.chmod(directory, 0o700)


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically replace ``path`` with JSON, owner-only on POSIX.

    Raises:
        OSError: When the directory, temporary file or replacement fails.
    """
    ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if sys.platform != "win32":
            os.chmod(tmp_name, 0o600)
        _retry_sharing_violation(lambda: os.replace(tmp_name, path))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


class StateStore:
    """Loads and saves :class:`ServiceState` at a fixed path."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> ServiceState:
        """Return the saved state; an absent file is an empty state.

        Raises:
            ServiceStateError: When the file is unreadable, corrupt or of an
                unknown version.
        """
        try:
            raw = _retry_sharing_violation(self.path.read_bytes)
        except FileNotFoundError:
            return ServiceState()
        except OSError as exc:
            raise ServiceStateError(f"{self.path}: could not be read ({exc})") from exc
        try:
            return state_from_dict(json.loads(raw.decode("utf-8")))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise ServiceStateError(f"{self.path}: {exc}") from exc

    def save(self, state: ServiceState) -> None:
        """Persist ``state`` atomically.

        Raises:
            ServiceStateError: When the write fails.
        """
        try:
            atomic_write_json(self.path, state.to_dict())
        except (OSError, ValueError) as exc:
            raise ServiceStateError(f"{self.path}: could not be written ({exc})") from exc


def write_heartbeat(path: Path, payload: dict[str, Any]) -> None:
    """Write the heartbeat document; failures raise ``OSError``."""
    atomic_write_json(path, payload)


def read_heartbeat(path: Path) -> dict[str, Any] | None:
    """Return the heartbeat, ``None`` when absent.

    Raises:
        ServiceStateError: When it is unreadable or not a JSON object.
    """
    try:
        raw = _retry_sharing_violation(path.read_bytes)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ServiceStateError(f"{path}: could not be read ({exc})") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ServiceStateError(f"{path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ServiceStateError(f"{path}: not a JSON object")
    return data
