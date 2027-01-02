"""Invocation-scoped, one-shot recovery of provider sessions across ``conductor resume``.

A checkpoint may carry the provider session of a step invocation that was
still running when the run stopped. Resuming that step continues the same
conversation instead of starting over. Every other invocation, including later
visits to a step with the same agent name, starts a fresh session.

The engine names each eligible invocation with an :class:`InvocationIdentity`
and binds it with :func:`invocation_scope` only around the provider call. A
provider that supports recovery reads it with :func:`current_invocation`,
records the session it creates in a :class:`RecoveryLedger`, and consumes a
restored :class:`ResumeRecord` at most once. Runtime handles and credentials
are never part of a record.

This module is a leaf (stdlib only) so the engine, executor, providers,
checkpoint manager and CLI can share it without import cycles.
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Iterable, Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final, cast

PRIMARY_PHASE: Final[str] = "primary"
"""Phase of the engine's first dispatch of a step invocation.

Auxiliary calls (validator retries, dialog and guidance re-runs) are never
scoped, so they cannot claim or overwrite the primary call's session.
"""

CLAUDE_SESSION_KEY_NAMESPACE: Final[str] = "claude-agent-sdk:"
"""Prefix of explicit ``session_key`` continuity entries in the legacy session map."""

CURSOR_SESSION_KEY_NAMESPACE: Final[str] = "cursor:"
"""Prefix of explicit ``session_key`` continuity entries for the Cursor CLI provider."""

ANTIGRAVITY_SESSION_KEY_NAMESPACE: Final[str] = "antigravity:"
"""Prefix of explicit ``session_key`` continuity entries for the Antigravity CLI provider."""

_EXPLICIT_SESSION_PREFIXES: Final[tuple[str, ...]] = (
    CLAUDE_SESSION_KEY_NAMESPACE,
    CURSOR_SESSION_KEY_NAMESPACE,
    ANTIGRAVITY_SESSION_KEY_NAMESPACE,
)

_IDENTITY_FIELDS: Final[frozenset[str]] = frozenset(
    {"workflow", "generation", "step", "iteration", "member", "item_key", "item_index", "phase"}
)
_RECORD_FIELDS: Final[frozenset[str]] = frozenset({"provider", "identity", "session", "settings"})


@dataclass(frozen=True, slots=True)
class InvocationIdentity:
    """Structured identity of one provider-backed step invocation.

    Attributes:
        workflow: Name of the root workflow.
        generation: Continue-as-new generation the invocation belongs to.
        step: Top-level step name: the agent, parallel group or for-each group.
        iteration: ``WorkflowContext.current_iteration`` when it was dispatched.
        member: Agent name of a parallel member or a for-each inline agent.
        item_key: For-each item key.
        item_index: For-each item index.
        phase: Dispatch phase; only :data:`PRIMARY_PHASE` is ever restored.
    """

    workflow: str
    generation: int
    step: str
    iteration: int
    member: str | None = None
    item_key: str | None = None
    item_index: int | None = None
    phase: str = PRIMARY_PHASE

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-safe mapping."""
        return {
            "workflow": self.workflow,
            "generation": self.generation,
            "step": self.step,
            "iteration": self.iteration,
            "member": self.member,
            "item_key": self.item_key,
            "item_index": self.item_index,
            "phase": self.phase,
        }

    @classmethod
    def from_dict(cls, data: object) -> InvocationIdentity:
        """Parse a mapping written by :meth:`to_dict`.

        Raises:
            ValueError: If the mapping is not exactly a valid identity.
        """
        if not isinstance(data, dict) or set(data) != _IDENTITY_FIELDS:
            raise ValueError("identity must contain exactly the identity fields")
        data = cast("dict[str, object]", data)
        return cls(
            workflow=_text(data["workflow"], "workflow"),
            generation=_count(data["generation"], "generation", minimum=1),
            step=_text(data["step"], "step"),
            iteration=_count(data["iteration"], "iteration", minimum=0),
            member=_optional_text(data["member"], "member"),
            item_key=_optional_text(data["item_key"], "item_key", allow_empty=True),
            item_index=(
                None
                if data["item_index"] is None
                else _count(data["item_index"], "item_index", minimum=0)
            ),
            phase=_text(data["phase"], "phase"),
        )

    def describe(self) -> str:
        """Human-readable label for logs and warnings."""
        label = self.step
        if self.member is not None:
            label += f".{self.member}"
        if self.item_key is not None:
            label += f"[{self.item_key}]"
        return f"{label} (iteration {self.iteration}, generation {self.generation})"


@dataclass(frozen=True, slots=True)
class ResumeRecord:
    """One provider session of an unfinished invocation.

    Attributes:
        provider: Provider type that owns the session (``copilot``, ``hermes``).
        identity: The invocation the session belongs to.
        session: Provider session reference (a session id or a snapshot path).
        settings: Immutable snapshot of resolved settings. An absent key was never
            recorded (unknown); a key mapped to ``None`` was recorded as unset.
    """

    provider: str
    identity: InvocationIdentity
    session: str
    settings: Mapping[str, str | None] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "settings", MappingProxyType(dict(self.settings)))

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-safe mapping."""
        return {
            "provider": self.provider,
            "identity": self.identity.to_dict(),
            "session": self.session,
            "settings": dict(self.settings),
        }

    @classmethod
    def from_dict(cls, data: object, *, reject_marker: str | None = None) -> ResumeRecord:
        """Parse a mapping written by :meth:`to_dict`.

        Args:
            data: The serialized record.
            reject_marker: Text that marks a scrubbed value (the run redactor's
                marker). A record containing it anywhere is refused: a scrubbed
                identity, session or setting can never authorize reuse.

        Raises:
            ValueError: If the record is malformed or contains ``reject_marker``.
        """
        if not isinstance(data, dict) or set(data) != _RECORD_FIELDS:
            raise ValueError("record must contain exactly the record fields")
        data = cast("dict[str, object]", data)
        if reject_marker and _contains(data, reject_marker):
            raise ValueError("record contains a redacted value")
        raw_settings = data["settings"]
        if not isinstance(raw_settings, dict):
            raise ValueError("settings must be a mapping")
        settings: dict[str, str | None] = {}
        for key, value in cast("dict[object, object]", raw_settings).items():
            if not isinstance(key, str) or not key:
                raise ValueError("setting names must be non-empty strings")
            settings[key] = _optional_text(value, f"settings.{key}", allow_empty=True)
        return cls(
            provider=_text(data["provider"], "provider"),
            identity=InvocationIdentity.from_dict(data["identity"]),
            session=_text(data["session"], "session"),
            settings=settings,
        )


def parse_records(
    raw: object, *, reject_marker: str | None = None
) -> tuple[list[ResumeRecord], int]:
    """Parse serialized records, separating valid ones from invalid ones.

    Args:
        raw: The checkpoint's ``provider_resume_sessions`` value.
        reject_marker: See :meth:`ResumeRecord.from_dict`.

    Returns:
        The valid records and the number of entries that were refused. A value
        that is not a list counts as one refused entry.
    """
    if raw is None:
        return [], 0
    if not isinstance(raw, list):
        return [], 1
    valid: list[ResumeRecord] = []
    invalid = 0
    for item in raw:
        try:
            valid.append(ResumeRecord.from_dict(item, reject_marker=reject_marker))
        except ValueError:
            invalid += 1
    return valid, invalid


def settings_mismatch(
    recorded: Mapping[str, str | None], current: Mapping[str, str | None]
) -> str | None:
    """Explain why a recorded session cannot be reused with ``current`` settings.

    Every current setting must have been recorded with an equal value. An
    unrecorded setting is unknown, not a match, so it also refuses reuse.

    Returns:
        A short reason, or ``None`` when the recorded settings match.
    """
    for name, value in current.items():
        if name not in recorded:
            return f"its {name} was not recorded"
        if recorded[name] != value:
            return f"{name} changed from {recorded[name]!r} to {value!r}"
    return None


def partition_legacy_session_map(ids: Mapping[str, str]) -> tuple[dict[str, str], list[str]]:
    """Split a checkpoint's legacy ``copilot_session_ids`` map.

    Explicit continuity entries (namespaced ``session_key`` maps) keep working.
    Bare agent-name entries were written by automatic session tracking that
    cannot tell one invocation of an agent from another, so they are returned
    separately to be discarded.

    Returns:
        The explicit entries and the keys of the discarded entries.
    """
    explicit: dict[str, str] = {}
    discarded: list[str] = []
    for key, value in ids.items():
        if isinstance(key, str) and key.startswith(_EXPLICIT_SESSION_PREFIXES):
            explicit[key] = value
        else:
            discarded.append(str(key))
    return explicit, discarded


_CURRENT_INVOCATION: ContextVar[InvocationIdentity | None] = ContextVar(
    "conductor_recovery_invocation", default=None
)


def current_invocation() -> InvocationIdentity | None:
    """Return the invocation bound to the running provider call, if any."""
    return _CURRENT_INVOCATION.get()


@contextlib.contextmanager
def invocation_scope(identity: InvocationIdentity | None) -> Iterator[None]:
    """Bind ``identity`` for the duration of one provider call.

    The binding is task-local and is reset on every exit path, including
    exceptions and cancellation. ``None`` binds "no recovery identity", so a
    nested call never inherits an outer invocation's identity.
    """
    token = _CURRENT_INVOCATION.set(identity)
    try:
        yield
    finally:
        _CURRENT_INVOCATION.reset(token)


class RecoveryLedger:
    """One provider's restored candidates and sessions of unfinished invocations.

    Restored candidates are consumed at most once by :meth:`take`, which is
    synchronous so no other task can claim the same candidate across an
    ``await``. Sessions are tracked from creation until :meth:`complete`, so a
    call cancelled mid-flight is still exported by the next checkpoint.
    """

    def __init__(self, provider: str) -> None:
        """Create an empty ledger for ``provider``."""
        self._provider = provider
        self._pending: dict[InvocationIdentity, ResumeRecord] = {}
        self._tracked: dict[InvocationIdentity, ResumeRecord] = {}
        self._lock = threading.Lock()

    @property
    def provider(self) -> str:
        """Provider type this ledger accepts records for."""
        return self._provider

    def restore(self, records: Iterable[ResumeRecord]) -> None:
        """Replace restored candidates with this provider's ``records``."""
        pending = {
            record.identity: record for record in records if record.provider == self._provider
        }
        with self._lock:
            self._pending = pending

    def take(self, identity: InvocationIdentity) -> ResumeRecord | None:
        """Consume the restored candidate for exactly ``identity``, if any."""
        with self._lock:
            return self._pending.pop(identity, None)

    def track(self, record: ResumeRecord) -> None:
        """Record an unfinished session; raise ``ValueError`` for another provider."""
        if record.provider != self._provider:
            raise ValueError(
                f"ledger for {self._provider!r} cannot track a record for {record.provider!r}"
            )
        with self._lock:
            self._tracked[record.identity] = record

    def complete(self, identity: InvocationIdentity) -> None:
        """Forget the session of an invocation that finished."""
        with self._lock:
            self._tracked.pop(identity, None)

    def export(self) -> list[ResumeRecord]:
        """Return unconsumed candidates and sessions of unfinished invocations.

        A tracked session replaces a candidate with the same identity: it is
        the newer state of that invocation.
        """
        with self._lock:
            merged = {**self._pending, **self._tracked}
        return list(merged.values())

    def clear(self) -> None:
        """Forget every candidate and tracked session."""
        with self._lock:
            self._pending.clear()
            self._tracked.clear()


def _contains(value: object, marker: str) -> bool:
    if isinstance(value, str):
        return marker in value
    if isinstance(value, Mapping):
        return any(_contains(k, marker) or _contains(v, marker) for k, v in value.items())
    if isinstance(value, list | tuple):
        return any(_contains(item, marker) for item in value)
    return False


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _optional_text(value: object, name: str, *, allow_empty: bool = False) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or (not value and not allow_empty):
        raise ValueError(f"{name} must be a string or null")
    return value


def _count(value: object, name: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer of at least {minimum}")
    return value
