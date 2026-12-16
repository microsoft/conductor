"""Private request/reply channel between ``conductor service`` commands and the supervisor.

``conductor service trigger``, ``pause`` and ``resume`` never edit ``state.json`` or
launch anything themselves: the running supervisor is the only writer of operational
state. The commands hand it a request through files under ``$CONDUCTOR_HOME/service/``:

- ``control.json``: the *descriptor*, written by a supervisor once it holds the service
  lock and has loaded its configuration, and removed before it releases the lock. It
  names the supervisor's pid and a random *session*; a request carries that session, so
  a restarted supervisor never replays a request meant for its predecessor.
- ``control/requests/<id>.json``: a submitted request (written atomically).
- ``control/claimed/<id>.json``: a request the supervisor has taken. Claiming is an
  atomic rename, and so is a client's cancellation (an unlink of the same file): exactly
  one of them wins, so a request is either withdrawn unexecuted or owned by the
  supervisor.
- ``control/replies/<id>.json``: the outcome, written only after the relevant state
  write or launch.

A client waits a bounded time for its request to be claimed (*admission*) and, once
claimed, a bounded time for the reply (*completion*). Confirmed withdrawal on admission
timeout means not executed; failed withdrawal or a missing reply after the claim is
*indeterminate*. A timeout does not cancel a claimed request: it may have executed or may
still execute. Current status alone cannot establish retry safety; never retry automatically.

Request ids are validated UUIDs and the only part of a file name taken from input;
payloads are size-bounded and type-checked. Requests reject non-regular paths before
claiming; all reads require regular opened files and reject final symlinks on platforms
with ``O_NOFOLLOW``. POSIX directories are owner-only; Windows relies on inherited
filesystem ACLs, and reads, renames and unlinks are retried briefly on a sharing
violation.

This module has no CLI or fleet dependencies, so the commands can import it cheaply.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import logging
import os
import re
import stat
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from conductor.service.state import (
    _retry_sharing_violation,
    atomic_write_json,
    ensure_private_dir,
    read_heartbeat,
)

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
DESCRIPTOR_FILE_NAME = "control.json"
CONTROL_DIR_NAME = "control"
REQUESTS_DIR = "requests"
CLAIMED_DIR = "claimed"
REPLIES_DIR = "replies"

ADMISSION_TIMEOUT_SECONDS = 30.0
"""How long a client waits for the supervisor to take its request."""
COMPLETION_TIMEOUT_SECONDS = 180.0
"""How long a client waits for the outcome once the request was taken."""
CLIENT_POLL_SECONDS = 0.1
ARTIFACT_RETENTION_SECONDS = 600.0
"""Replies and stray files older than this are deleted by the supervisor."""

MAX_REQUEST_BYTES = 4096
MAX_REPLY_BYTES = 65536
MAX_MESSAGE_CHARS = 2000
MAX_MONITOR_CHARS = 256
MAX_SCAN_ENTRIES = 256
"""Directory entries considered per claim, so a flooded directory cannot stall the loop."""

Action = Literal["trigger", "pause", "resume"]
ACTIONS: tuple[str, ...] = ("trigger", "pause", "resume")

_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
_FILE_PATTERN = re.compile(r"^([0-9a-f]{32})\.json$")
_SESSION_PATTERN = _ID_PATTERN

# Stable error codes (``ControlResult.code``).
NOT_RUNNING = "not_running"
UNSUPPORTED = "unsupported"
STALE_ENDPOINT = "stale_endpoint"
ADMISSION_TIMEOUT = "admission_timeout"
CANCELLED = "cancelled"
SUPERVISOR_STOPPED = "supervisor_stopped"
INDETERMINATE = "indeterminate"
IO_ERROR = "io_error"
INVALID_REQUEST = "invalid_request"
STALE_SESSION = "stale_session"
EXPIRED = "expired"
SHUTTING_DOWN = "shutting_down"
INTERRUPTED = "interrupted"
UNKNOWN_MONITOR = "unknown_monitor"
DISABLED = "disabled"
UNAVAILABLE = "unavailable"
NOT_SCHEDULED = "not_scheduled"
PAUSED = "paused"
ALREADY_RUNNING = "already_running"
CONFIG_INVALID = "config_invalid"
BLOCKED = "blocked"
DISCOVERY_INCOMPLETE = "discovery_incomplete"
STATE_ERROR = "state_error"
LAUNCH_FAILED = "launch_failed"
LAUNCH_UNCONFIRMED = "launch_unconfirmed"
INTERNAL_ERROR = "internal_error"

_NOT_EXECUTED_CODES = frozenset(
    {
        NOT_RUNNING,
        UNSUPPORTED,
        STALE_ENDPOINT,
        ADMISSION_TIMEOUT,
        CANCELLED,
        SUPERVISOR_STOPPED,
        IO_ERROR,
        INVALID_REQUEST,
        STALE_SESSION,
        EXPIRED,
        SHUTTING_DOWN,
    }
)


class ControlError(Exception):
    """A control artifact is malformed."""


def control_dir(service_dir: Path) -> Path:
    """Directory holding the request, claim and reply files."""
    return service_dir / CONTROL_DIR_NAME


def descriptor_path(service_dir: Path) -> Path:
    """Path of the running supervisor's control descriptor."""
    return service_dir / DESCRIPTOR_FILE_NAME


@dataclass(frozen=True)
class ControlResult:
    """What the supervisor did with one request.

    Attributes:
        ok: Whether the request succeeded (including an idempotent no-op).
        outcome: ``launched``, ``queued``, ``paused``, ``already_paused``, ``resumed``,
            ``not_paused``, ``refused`` (the requested action was rejected), ``failed``
            (a launch was attempted and failed) or ``unknown`` (execution is uncertain).
        code: Stable error code when not ``ok``.
        message: Human-readable detail.
        run_id: The run launched, attempted or waited for, when there is one.
    """

    ok: bool
    outcome: str
    code: str | None = None
    message: str = ""
    run_id: str | None = None

    @classmethod
    def refused(cls, code: str, message: str, run_id: str | None = None) -> ControlResult:
        """Reject the requested action; trigger reconciliation may still change state."""
        return cls(ok=False, outcome="refused", code=code, message=message, run_id=run_id)

    @property
    def executed(self) -> bool | None:
        """Outcome classification, not a mutation indicator; ``None`` means unknown."""
        if self.outcome == "unknown":
            return None
        return not (self.outcome == "refused" or self.code in _NOT_EXECUTED_CODES)


@dataclass(frozen=True)
class ControlRequest:
    """One validated request."""

    id: str
    session: str
    action: str
    monitor: str
    created_at: float
    admission_deadline: float

    def to_dict(self) -> dict[str, Any]:
        """The on-disk form."""
        return {
            "version": PROTOCOL_VERSION,
            "id": self.id,
            "session": self.session,
            "action": self.action,
            "monitor": self.monitor,
            "created_at": self.created_at,
            "admission_deadline": self.admission_deadline,
        }


@dataclass(frozen=True)
class ControlResponse:
    """What a client learned about its request."""

    action: str
    monitor: str
    request_id: str | None
    result: ControlResult

    @property
    def ok(self) -> bool:
        """Whether the request succeeded."""
        return self.result.ok

    def to_dict(self) -> dict[str, Any]:
        """The command's JSON output."""
        return {
            "ok": self.result.ok,
            "action": self.action,
            "monitor": self.monitor,
            "request_id": self.request_id,
            "outcome": self.result.outcome,
            "run_id": self.result.run_id,
            "code": self.result.code,
            "message": self.result.message,
            "executed": self.result.executed,
        }


@dataclass(frozen=True)
class Descriptor:
    """The running supervisor's control endpoint."""

    session: str
    pid: int
    started_at: float


def _number(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ControlError(f"{where} must be a number")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ControlError(f"{where} must be finite") from exc
    if number != number or number in (float("inf"), float("-inf")):
        raise ControlError(f"{where} must be finite")
    return number


def validate_monitor_name(value: Any) -> str:
    """Return ``value`` if it can name a monitor in a request, else raise ``ControlError``."""
    if not isinstance(value, str) or not value or len(value) > MAX_MONITOR_CHARS:
        raise ControlError("monitor must be a non-empty string")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ControlError("monitor must not contain control characters")
    return value


def request_from_dict(data: Any) -> ControlRequest:
    """Validate a request payload."""
    if not isinstance(data, dict):
        raise ControlError("request must be a JSON object")
    expected = {
        "version",
        "id",
        "session",
        "action",
        "monitor",
        "created_at",
        "admission_deadline",
    }
    if set(data) != expected:
        raise ControlError("request fields are not recognized")
    if type(data["version"]) is not int or data["version"] != PROTOCOL_VERSION:
        raise ControlError(f"unsupported request version {data['version']!r}")
    request_id, session = data["id"], data["session"]
    if not isinstance(request_id, str) or not _ID_PATTERN.match(request_id):
        raise ControlError("request id is not valid")
    if not isinstance(session, str) or not _SESSION_PATTERN.match(session):
        raise ControlError("request session is not valid")
    if data["action"] not in ACTIONS:
        raise ControlError("request action is not recognized")
    return ControlRequest(
        id=request_id,
        session=session,
        action=data["action"],
        monitor=validate_monitor_name(data["monitor"]),
        created_at=_number(data["created_at"], "created_at"),
        admission_deadline=_number(data["admission_deadline"], "admission_deadline"),
    )


def result_to_dict(request_id: str, result: ControlResult) -> dict[str, Any]:
    """The on-disk form of a reply."""
    return {
        "version": PROTOCOL_VERSION,
        "id": request_id,
        "ok": result.ok,
        "outcome": result.outcome,
        "code": result.code,
        "message": result.message[:MAX_MESSAGE_CHARS],
        "run_id": result.run_id,
    }


_OUTCOMES = frozenset(
    {
        "launched",
        "queued",
        "paused",
        "already_paused",
        "resumed",
        "not_paused",
        "refused",
        "failed",
        "unknown",
    }
)


def result_from_dict(data: Any, request_id: str) -> ControlResult:
    """Validate a reply payload for ``request_id``."""
    if not isinstance(data, dict):
        raise ControlError("reply must be a JSON object")
    if set(data) != {"version", "id", "ok", "outcome", "code", "message", "run_id"}:
        raise ControlError("reply fields are not recognized")
    if type(data["version"]) is not int or data["version"] != PROTOCOL_VERSION:
        raise ControlError(f"unsupported reply version {data['version']!r}")
    if data["id"] != request_id:
        raise ControlError("reply is for another request")
    if (
        not isinstance(data["ok"], bool)
        or not isinstance(data["outcome"], str)
        or data["outcome"] not in _OUTCOMES
    ):
        raise ControlError("reply outcome is not valid")
    for name in ("code", "run_id"):
        if data[name] is not None and not isinstance(data[name], str):
            raise ControlError(f"reply {name} must be a string or null")
    if not isinstance(data["message"], str):
        raise ControlError("reply message must be a string")
    return ControlResult(
        ok=data["ok"],
        outcome=data["outcome"],
        code=data["code"],
        message=data["message"][:MAX_MESSAGE_CHARS],
        run_id=data["run_id"],
    )


def _read_bounded(path: Path, limit: int) -> bytes:
    """Read a regular file, rejecting final symlinks when ``O_NOFOLLOW`` is available."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = _retry_sharing_violation(lambda: os.open(path, flags))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ControlError(f"{path.name} is not a regular file")
        data = os.read(fd, limit + 1)
    finally:
        os.close(fd)
    if len(data) > limit:
        raise ControlError(f"{path.name} is larger than {limit} bytes")
    return data


def _load_json(path: Path, limit: int) -> Any:
    raw = _read_bounded(path, limit)
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ControlError(f"{path.name} is not valid JSON ({exc})") from exc


def _unlink(path: Path) -> bool:
    """Remove ``path``; ``False`` when it was already gone."""
    try:
        _retry_sharing_violation(lambda: os.unlink(path))
    except FileNotFoundError:
        return False
    return True


def read_descriptor(service_dir: Path) -> Descriptor | None:
    """Return the control descriptor, ``None`` when there is none.

    Raises:
        ControlError: When it exists but is unreadable, malformed or of another version.
    """
    path = descriptor_path(service_dir)
    try:
        data = _load_json(path, MAX_REQUEST_BYTES)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ControlError(f"{path}: could not be read ({exc})") from exc
    if not isinstance(data, dict):
        raise ControlError(f"{path}: not a JSON object")
    if data.get("version") != PROTOCOL_VERSION:
        raise ControlError(f"{path}: unsupported control protocol {data.get('version')!r}")
    session, pid = data.get("session"), data.get("pid")
    if not isinstance(session, str) or not _SESSION_PATTERN.match(session):
        raise ControlError(f"{path}: session is not valid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise ControlError(f"{path}: pid is not valid")
    return Descriptor(
        session=session, pid=pid, started_at=_number(data.get("started_at"), "started_at")
    )


def _pid_alive(pid: int) -> bool:
    import psutil

    try:
        return psutil.pid_exists(pid)
    except Exception:  # noqa: BLE001 - an unanswerable probe is not proof of death
        return True


class ControlEndpoint:
    """The supervisor's end of the channel; used only while it holds the service lock."""

    def __init__(
        self,
        service_dir: Path,
        *,
        clock: Callable[[], float] = time.time,
        pid: int | None = None,
        session: str | None = None,
    ) -> None:
        self.service_dir = service_dir
        self.root = control_dir(service_dir)
        self.requests = self.root / REQUESTS_DIR
        self.claimed = self.root / CLAIMED_DIR
        self.replies = self.root / REPLIES_DIR
        self.clock = clock
        self.pid = pid if pid is not None else os.getpid()
        self.session = session or uuid.uuid4().hex
        self.published = False
        self._last_cleanup: float | None = None

    def publish(self) -> None:
        """Settle what earlier supervisors left behind, then advertise this one.

        Unclaimed requests belong to an earlier session and are refused unexecuted; a
        request an earlier supervisor claimed but never answered is answered as
        interrupted (its outcome is unknown), never replayed.

        Raises:
            OSError: When the directories or the descriptor cannot be written.
        """
        for directory in (self.root, self.requests, self.claimed, self.replies):
            ensure_private_dir(directory)
        for request_id, path in self._entries(self.claimed):
            if not (self.replies / f"{request_id}.json").exists():
                self._write_reply(
                    request_id,
                    ControlResult(
                        ok=False,
                        outcome="unknown",
                        code=INTERRUPTED,
                        message=(
                            "the supervisor stopped while handling this request; "
                            "whether anything ran is unknown"
                        ),
                    ),
                )
            _unlink(path)
        self.refuse_pending(STALE_SESSION, "the supervisor restarted before handling this request")
        self.cleanup(force=True)
        atomic_write_json(
            descriptor_path(self.service_dir),
            {
                "version": PROTOCOL_VERSION,
                "session": self.session,
                "pid": self.pid,
                "started_at": self.clock(),
            },
        )
        self.published = True

    def retire(self) -> None:
        """Withdraw the descriptor (only this session's), then refuse what is left."""
        if not self.published:
            return
        self.published = False
        path = descriptor_path(self.service_dir)
        try:
            current = read_descriptor(self.service_dir)
        except ControlError:
            current = None
        if current is not None and current.session == self.session:
            with contextlib.suppress(OSError):
                _unlink(path)
        try:
            self.refuse_pending(SHUTTING_DOWN, "the supervisor is shutting down")
        except OSError as exc:
            logger.warning("Could not refuse pending control requests: %s", exc)

    def _entries(self, directory: Path) -> list[tuple[str, Path]]:
        """Request-named entries of ``directory``, oldest first, bounded."""
        found: list[tuple[float, str, Path]] = []
        try:
            with os.scandir(directory) as it:
                for count, entry in enumerate(it):
                    if count >= MAX_SCAN_ENTRIES:
                        break
                    match = _FILE_PATTERN.match(entry.name)
                    if match is None:
                        continue
                    try:
                        mtime = entry.stat(follow_symlinks=False).st_mtime
                    except OSError:
                        continue
                    found.append((mtime, match.group(1), Path(entry.path)))
        except FileNotFoundError:
            return []
        found.sort()
        return [(request_id, path) for _, request_id, path in found]

    def has_requests(self) -> bool:
        """Cheap check for a waiting request."""
        try:
            with os.scandir(self.requests) as it:
                for count, entry in enumerate(it):
                    if count >= MAX_SCAN_ENTRIES:
                        return True
                    if _FILE_PATTERN.match(entry.name):
                        return True
        except OSError:
            return False
        return False

    def _claim(self, request_id: str, path: Path) -> bool:
        """Atomically take ``path``; ``False`` when it was cancelled, a duplicate or unsafe."""
        target = self.claimed / f"{request_id}.json"
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(info.st_mode):
            logger.warning("Discarding control request %s: not a regular file", request_id)
            with contextlib.suppress(OSError):
                _unlink(path)
            return False
        if target.exists() or (self.replies / f"{request_id}.json").exists():
            logger.warning("Discarding duplicate control request %s", request_id)
            with contextlib.suppress(OSError):
                _unlink(path)
            return False
        try:
            _retry_sharing_violation(lambda: os.rename(path, target))
        except FileNotFoundError:
            return False  # withdrawn by its client
        return True

    def claim(self, limit: int) -> list[ControlRequest]:
        """Take up to ``limit`` valid, current requests, oldest first.

        Invalid, stale-session and expired requests are answered here and not returned.
        """
        taken: list[ControlRequest] = []
        for request_id, path in self._entries(self.requests):
            if len(taken) >= limit:
                break
            try:
                if not self._claim(request_id, path):
                    continue
                claimed = self.claimed / f"{request_id}.json"
                try:
                    request = request_from_dict(_load_json(claimed, MAX_REQUEST_BYTES))
                    if request.id != request_id:
                        raise ControlError("request id does not match its file name")
                except (ControlError, OSError) as exc:
                    self.reply_id(request_id, ControlResult.refused(INVALID_REQUEST, str(exc)))
                    continue
                if request.session != self.session:
                    self.reply_id(
                        request_id,
                        ControlResult.refused(
                            STALE_SESSION, "the request was addressed to an earlier supervisor"
                        ),
                    )
                    continue
                if self.clock() > request.admission_deadline:
                    self.reply_id(
                        request_id,
                        ControlResult.refused(EXPIRED, "the request expired before it was handled"),
                    )
                    continue
            except OSError as exc:
                logger.warning("Could not claim or refuse control request %s: %s", request_id, exc)
                continue
            taken.append(request)
        return taken

    def _write_reply(self, request_id: str, result: ControlResult) -> None:
        atomic_write_json(self.replies / f"{request_id}.json", result_to_dict(request_id, result))

    def reply_id(self, request_id: str, result: ControlResult) -> None:
        """Publish the outcome of a claimed request, then release the claim.

        Raises:
            OSError: When the reply cannot be written (the claim is kept, so a later
                supervisor answers it as interrupted).
        """
        self._write_reply(request_id, result)
        with contextlib.suppress(OSError):
            _unlink(self.claimed / f"{request_id}.json")

    def reply(self, request: ControlRequest, result: ControlResult) -> None:
        """Publish the outcome of ``request``."""
        self.reply_id(request.id, result)

    def refuse_pending(self, code: str, message: str) -> int:
        """Refuse every unclaimed request; return how many."""
        count = 0
        for request_id, path in self._entries(self.requests):
            if self._claim(request_id, path):
                self.reply_id(request_id, ControlResult.refused(code, message))
                count += 1
        return count

    def cleanup(self, *, force: bool = False, now: float | None = None) -> None:
        """Delete expired replies and stray files, at most once a minute unless forced."""
        wall = time.time() if now is None else now
        if not force and self._last_cleanup is not None and 0 <= wall - self._last_cleanup < 60.0:
            return
        self._last_cleanup = wall
        for directory in (self.requests, self.claimed, self.replies):
            try:
                with os.scandir(directory) as it:
                    entries = list(itertools.islice(it, MAX_SCAN_ENTRIES * 4))
            except OSError:
                continue
            for entry in entries:
                is_request = _FILE_PATTERN.match(entry.name) is not None
                if is_request and directory is not self.replies:
                    continue  # live requests and claims are answered, never aged out
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if wall - info.st_mtime < ARTIFACT_RETENTION_SECONDS:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    continue
                with contextlib.suppress(OSError):
                    _unlink(Path(entry.path))


def _not_executed(code: str, message: str) -> ControlResult:
    return ControlResult.refused(code, message)


def _supervisor_heartbeat_fresh(service_dir: Path, now: float) -> bool:
    from conductor.service.state import HEARTBEAT_FILE_NAME, ServiceStateError

    try:
        heartbeat = read_heartbeat(service_dir / HEARTBEAT_FILE_NAME)
    except ServiceStateError:
        return False
    if not heartbeat or heartbeat.get("stopping"):
        return False
    updated, interval = heartbeat.get("updated_at_epoch"), heartbeat.get("heartbeat_interval")
    if isinstance(updated, bool) or not isinstance(updated, int | float):
        return False
    if isinstance(interval, bool) or not isinstance(interval, int | float) or interval <= 0:
        interval = 15.0
    return now - updated <= interval * 3


def submit(
    service_dir: Path,
    action: str,
    monitor: str,
    *,
    admission_timeout: float = ADMISSION_TIMEOUT_SECONDS,
    completion_timeout: float = COMPLETION_TIMEOUT_SECONDS,
    poll: float = CLIENT_POLL_SECONDS,
    clock: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    pid_alive: Callable[[int], bool] = _pid_alive,
) -> ControlResponse:
    """Hand one request to the running supervisor and wait for its outcome.

    Never retries: an outcome that cannot be established is reported as such.
    Never writes supervisor state.
    """
    if action not in ACTIONS:
        raise ValueError(f"unknown control action {action!r}")

    def respond(result: ControlResult, request_id: str | None = None) -> ControlResponse:
        return ControlResponse(action, monitor, request_id, result)

    try:
        validate_monitor_name(monitor)
    except ControlError as exc:
        return respond(_not_executed(INVALID_REQUEST, f"invalid monitor name: {exc}"))
    try:
        descriptor = read_descriptor(service_dir)
    except ControlError as exc:
        return respond(
            _not_executed(
                UNSUPPORTED,
                f"the supervisor's control endpoint is not usable by this version ({exc})",
            )
        )
    if descriptor is None:
        if _supervisor_heartbeat_fresh(service_dir, clock()):
            return respond(
                _not_executed(
                    UNSUPPORTED,
                    "the running supervisor does not accept control requests "
                    "(it may be an older Conductor version)",
                )
            )
        return respond(_not_executed(NOT_RUNNING, "the service supervisor is not running"))
    if not pid_alive(descriptor.pid):
        return respond(
            _not_executed(
                STALE_ENDPOINT,
                f"the supervisor that published the control endpoint (PID {descriptor.pid}) "
                "is no longer running",
            )
        )

    request_id = uuid.uuid4().hex
    root = control_dir(service_dir)
    request_path = root / REQUESTS_DIR / f"{request_id}.json"
    reply_path = root / REPLIES_DIR / f"{request_id}.json"
    created = clock()
    request = ControlRequest(
        id=request_id,
        session=descriptor.session,
        action=action,
        monitor=monitor,
        created_at=created,
        admission_deadline=created + admission_timeout,
    )
    admission_started = monotonic()

    def read_reply() -> ControlResult | None:
        try:
            data = _load_json(reply_path, MAX_REPLY_BYTES)
        except FileNotFoundError:
            return None
        except (OSError, ControlError) as exc:
            return ControlResult(
                ok=False,
                outcome="unknown",
                code=INDETERMINATE,
                message=f"the supervisor's reply could not be read: {exc}",
            )
        try:
            result = result_from_dict(data, request_id)
        except ControlError as exc:
            result = ControlResult(
                ok=False,
                outcome="unknown",
                code=INDETERMINATE,
                message=f"the supervisor's reply is not valid: {exc}",
            )
        with contextlib.suppress(OSError):
            _unlink(reply_path)
        return result

    def same_supervisor() -> bool:
        try:
            current = read_descriptor(service_dir)
        except ControlError:
            return False
        return current is not None and current.session == descriptor.session

    def wait() -> ControlResponse:
        claimed_at: float | None = None
        while True:
            result = read_reply()
            if result is not None:
                return respond(result, request_id)
            now = monotonic()
            if claimed_at is None:
                if not request_path.exists():
                    claimed_at = now
                    continue
                gone = not same_supervisor()
                if gone or now - admission_started >= admission_timeout:
                    try:
                        withdrawn = _unlink(request_path)
                    except OSError:
                        withdrawn = False
                    if withdrawn:
                        if gone:
                            return respond(
                                _not_executed(
                                    SUPERVISOR_STOPPED,
                                    "the supervisor stopped before taking the request; "
                                    "nothing was done",
                                ),
                                request_id,
                            )
                        return respond(
                            _not_executed(
                                ADMISSION_TIMEOUT,
                                f"the supervisor did not take the request within "
                                f"{admission_timeout:.0f}s (it may be busy); the request was "
                                "withdrawn and nothing was done",
                            ),
                            request_id,
                        )
                    claimed_at = now
                    continue
            else:
                if now - claimed_at >= completion_timeout or not same_supervisor():
                    result = read_reply()
                    if result is not None:
                        return respond(result, request_id)
                    return respond(
                        ControlResult(
                            ok=False,
                            outcome="unknown",
                            code=INDETERMINATE,
                            message=(
                                "no outcome arrived and withdrawal was not confirmed; "
                                "timeout does not cancel a claimed request: it may have "
                                "executed or may still execute. Checking current status "
                                "alone does not make retrying safe"
                            ),
                        ),
                        request_id,
                    )
            sleep(poll)

    try:
        try:
            atomic_write_json(request_path, request.to_dict())
        except (OSError, ValueError) as exc:
            return respond(_not_executed(IO_ERROR, f"could not submit the request: {exc}"))
        return wait()
    except BaseException as exc:
        # An interrupted client must not leave behind a request the supervisor would still run.
        withdrawn = False
        with contextlib.suppress(OSError):
            withdrawn = _unlink(request_path)
        if not isinstance(exc, KeyboardInterrupt):
            raise
        if withdrawn:
            return respond(
                _not_executed(
                    CANCELLED,
                    "interrupted before the supervisor took the request; it was withdrawn "
                    "and nothing was done",
                ),
                request_id,
            )
        result = read_reply()
        if result is not None:
            return respond(result, request_id)
        return respond(
            ControlResult(
                ok=False,
                outcome="unknown",
                code=INDETERMINATE,
                message=(
                    "interrupted without confirmed withdrawal; the request may have "
                    "executed or may still execute. Checking current status alone "
                    "does not make retrying safe"
                ),
            ),
            request_id,
        )
