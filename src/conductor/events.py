"""Event system for Conductor workflow execution.

This module provides the pub/sub event system that decouples workflow
execution events from output rendering, enabling multiple simultaneous
consumers (console logging, web dashboard, etc.).

Example:
    Create an emitter and subscribe to events::

        emitter = WorkflowEventEmitter()
        emitter.subscribe(lambda event: print(event.type))
        emitter.emit(WorkflowEvent(type="agent_started", timestamp=time.time(), data={}))
"""

from __future__ import annotations

import contextlib
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from conductor.redaction import RunRedactor

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkflowEvent:
    """An event emitted during workflow execution.

    Attributes:
        type: The event type identifier (e.g., "agent_started", "workflow_completed").
        timestamp: Unix timestamp when the event was created.
        data: Event-specific payload data.
    """

    type: str
    timestamp: float
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the event to a dictionary.

        Returns:
            Dictionary with type, timestamp, and data fields.
        """
        return {
            "type": self.type,
            "timestamp": self.timestamp,
            "data": self.data,
        }


class WorkflowEventEmitter:
    """Pub/sub event emitter for workflow execution events.

    Subscribers are called synchronously in registration order when an
    event is emitted. A threading.Lock protects the subscriber list during
    iteration to prevent corruption from concurrent modifications.

    Note:
        The Lock protects only the emitter's own subscriber list. It does
        NOT make downstream consumers (e.g., asyncio.Queue.put_nowait())
        thread-safe. In the current single-threaded asyncio architecture
        this is fine. See NFR-2 in the implementation plan.
    """

    def __init__(self) -> None:
        """Initialize the event emitter with an empty subscriber list."""
        self._subscribers: list[Callable[[WorkflowEvent], None]] = []
        self._lock = threading.Lock()
        self._redactor: RunRedactor | None = None
        self._generation: int | None = None

    @property
    def generation(self) -> int | None:
        """The root generation annotated onto events, or ``None`` when inactive."""
        return self._generation

    def set_generation(self, generation: int | None) -> None:
        """Activate (or clear) root-owned generation annotation.

        While active, every emitted event's payload carries ``generation`` —
        including events emitted directly by dialog handlers or the dashboard,
        and by sub-workflow engines sharing this emitter. Only the root engine of
        a continuation-enabled workflow sets it; legacy runs never do, so their
        events pass through unchanged.

        Args:
            generation: The current generation (>= 1), or ``None`` to deactivate.
        """
        self._generation = generation

    def set_redactor(self, redactor: RunRedactor | None) -> None:
        """Attach (or clear) the run-scoped redactor used to sanitize event payloads.

        Idempotent — repeated calls with the same redactor are no-ops. While a
        redactor is attached and :attr:`RunRedactor.active`, every emitted event
        payload is scrubbed before dispatch; an inactive redactor performs zero
        work and events pass through byte-identically.

        Args:
            redactor: The redactor to attach, or ``None`` to detach.
        """
        self._redactor = redactor

    def subscribe(self, callback: Callable[[WorkflowEvent], None]) -> None:
        """Register a callback to receive events.

        Args:
            callback: Function called with each emitted WorkflowEvent.
        """
        with self._lock:
            self._subscribers.append(callback)

    def unsubscribe(self, callback: Callable[[WorkflowEvent], None]) -> None:
        """Remove a previously registered callback.

        Args:
            callback: The callback to remove. No-op if not found.
        """
        with self._lock, contextlib.suppress(ValueError):
            self._subscribers.remove(callback)

    def emit(self, event: WorkflowEvent) -> None:
        """Emit an event to all registered subscribers.

        Subscribers always receive a (possibly) sanitized copy: when a
        redactor is attached and active, the event is replaced with a copy
        whose payload is scrubbed *before* the subscriber snapshot, and the
        caller's original event object is never mutated. When no redactor is
        attached, or the attached redactor is inactive, the original event
        object reaches subscribers unchanged (identity passthrough) unless
        generation annotation is active (see :meth:`set_generation`), in which
        case subscribers receive an annotated copy.

        Callbacks are invoked synchronously in registration order. If a
        callback raises an exception, it is logged and the remaining
        callbacks still execute.

        Args:
            event: The event to broadcast.
        """
        generation = self._generation
        if generation is not None:
            # Copy so the caller's event and payload are never mutated; annotate
            # before redaction so the scrub sees the final payload.
            event = WorkflowEvent(
                type=event.type,
                timestamp=event.timestamp,
                data={**event.data, "generation": generation},
            )

        redactor = self._redactor
        if redactor is not None and redactor.active:
            event = WorkflowEvent(
                type=event.type,
                timestamp=event.timestamp,
                data=redactor.scrub_event_data(event.data),
            )

        with self._lock:
            subscribers = list(self._subscribers)

        for callback in subscribers:
            try:
                callback(event)
            except Exception:
                logger.exception(
                    "Event subscriber raised an exception for event '%s'",
                    event.type,
                )
