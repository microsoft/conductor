"""Single-winner arbitration for one presented human prompt.

A human prompt can be answered from the terminal, the dashboard (WebSocket or
HTTP) or, when its author configured a timeout, by the deadline passing. This
module decides which of those wins. It is a leaf (stdlib only) so the engine,
the web server and the gate handler can all share it without import cycles.

Rules:

* A submission is timestamped and claimed when it arrives, not when an
  awaiting task resumes. An accepted submission can never be displaced, so a
  pre-deadline answer still wins even if the engine only observes it after
  the deadline.
* A submission arriving at or after the deadline loses, and the timeout
  becomes the winner at that moment.
* The deadline is an absolute wall-clock instant. Waiting uses short bounded
  polls that re-read the clock, so a wall-clock jump or a sleep/wake cycle is
  noticed promptly rather than after one long monotonic timeout.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

Clock = Callable[[], float]
"""Wall-clock source returning Unix seconds. Injectable for tests."""

GateChannel = Literal["terminal", "web", "timeout", "restored"]
"""Where a winning submission came from."""

RejectReason = Literal["resolved", "expired", "stale", "closed"]
"""Why a submission lost."""

DEFAULT_POLL_INTERVAL = 1.0
"""Longest a waiter sleeps before re-reading the wall clock."""


@dataclass(frozen=True)
class GateSubmission:
    """One complete answer to a prompt, or the timeout standing in for one."""

    channel: GateChannel
    value: str = ""
    label: str = ""
    additional_input: Mapping[str, str] = field(default_factory=dict)
    prompt_id: str | None = None
    accepted_at: float = 0.0
    """Wall-clock instant the submission was claimed (set by the resolver)."""

    def __post_init__(self) -> None:
        object.__setattr__(self, "additional_input", MappingProxyType(dict(self.additional_input)))


@dataclass(frozen=True)
class ClaimResult:
    """Outcome of offering a submission to a :class:`GateResolver`."""

    accepted: bool
    reason: RejectReason | None = None
    message: str = ""


@dataclass(frozen=True)
class GateSubmitOutcome:
    """Result a response channel reports back to its client.

    ``status`` is an HTTP-style code: 200 accepted, 409 the target is closed,
    expired or stale, 422 the submission itself is invalid.
    """

    accepted: bool
    status: int
    error: str | None = None


@dataclass(frozen=True)
class GateRegistration:
    """A prompt currently open for dashboard and HTTP responses.

    The engine builds one per presentation and registers it with the web
    server before publishing the prompt, so a response can never arrive for a
    prompt the server does not know about yet.
    """

    agent_name: str
    prompt_id: str | None
    submit: Callable[[Mapping[str, object]], GateSubmitOutcome]
    """Validates a raw client message and claims it; never raises."""

    timed: bool = False
    """Whether a deadline applies, which makes ``prompt_id`` mandatory."""

    deadline: float | None = None
    activation_id: str | None = None
    step_type: str | None = None
    timeout: Mapping[str, object] | None = None
    """Fallback metadata exposed through ``/api/gate-status``."""

    subworkflow_path: list[str] = field(default_factory=list)
    """Slot-key path locating the presentation within the workflow tree."""


def validate_deadline_seconds(seconds: float) -> float:
    """Reject durations that cannot produce a usable deadline.

    Args:
        seconds: Parsed duration in seconds.

    Returns:
        ``seconds`` unchanged.

    Raises:
        ValueError: If the value is negative or not finite.
    """
    if not math.isfinite(seconds):
        raise ValueError(f"timeout must be finite (got {seconds!r})")
    if seconds < 0:
        raise ValueError(f"timeout must not be negative (got {seconds!r})")
    return seconds


def remaining_seconds(deadline: float | None, now: float) -> float | None:
    """Return the nonnegative time left before ``deadline``, or ``None`` if untimed."""
    if deadline is None:
        return None
    return max(0.0, deadline - now)


class GateResolver:
    """Thread-safe single-winner state for one presented prompt.

    Claims may come from the event loop (web handlers) or from a terminal
    reader thread; the transition to a winner happens under one lock, and
    waiters are woken thread-safely.
    """

    def __init__(
        self,
        *,
        prompt_id: str | None,
        deadline: float | None = None,
        activation_id: str | None = None,
        clock: Clock = time.time,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
    ) -> None:
        if deadline is not None and not math.isfinite(deadline):
            raise ValueError(f"deadline must be finite (got {deadline!r})")
        if poll_interval <= 0:
            raise ValueError("poll_interval must be positive")
        self._prompt_id = prompt_id
        self._deadline = deadline
        self._activation_id = activation_id
        self._clock = clock
        self._poll_interval = poll_interval
        self._lock = threading.Lock()
        self._winner: GateSubmission | None = None
        self._closed = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: int | None = None
        self._wakeup: asyncio.Event | None = None

    @property
    def prompt_id(self) -> str | None:
        """Presentation token this resolver accepts."""
        return self._prompt_id

    @property
    def deadline(self) -> float | None:
        """Absolute Unix deadline, or ``None`` when untimed."""
        return self._deadline

    @property
    def activation_id(self) -> str | None:
        """Identity of the gate activation this prompt belongs to."""
        return self._activation_id

    @property
    def winner(self) -> GateSubmission | None:
        """The accepted submission, if any."""
        with self._lock:
            return self._winner

    def now(self) -> float:
        """Read the resolver's wall clock."""
        return self._clock()

    def remaining(self) -> float | None:
        """Seconds left before the deadline (never negative), or ``None``."""
        return remaining_seconds(self._deadline, self._clock())

    def claim(self, submission: GateSubmission) -> ClaimResult:
        """Offer a complete submission; the first valid one wins.

        Args:
            submission: The answer. ``accepted_at`` is overwritten with the
                resolver's clock at the moment of the claim.

        Returns:
            Whether it was accepted and, if not, why.
        """
        with self._lock:
            now = self._clock()
            if self._winner is not None:
                if self._winner.channel == "timeout":
                    return ClaimResult(False, "expired", "The gate already timed out.")
                return ClaimResult(False, "resolved", "The gate has already been answered.")
            if self._closed:
                return ClaimResult(False, "closed", "The gate is no longer waiting.")
            if (
                self._prompt_id is not None
                and submission.prompt_id is not None
                and submission.prompt_id != self._prompt_id
            ):
                return ClaimResult(
                    False,
                    "stale",
                    f"The response targets prompt {submission.prompt_id!r} but the "
                    f"waiting prompt is {self._prompt_id!r}.",
                )
            if self._deadline is not None and now >= self._deadline:
                # The deadline passed before this answer was complete: the
                # timeout wins now, whoever polls next.
                self._winner = GateSubmission(
                    channel="timeout", prompt_id=self._prompt_id, accepted_at=self._deadline
                )
                self._signal()
                return ClaimResult(
                    False, "expired", "The gate timed out before the response arrived."
                )
            self._winner = GateSubmission(
                channel=submission.channel,
                value=submission.value,
                label=submission.label,
                additional_input=dict(submission.additional_input),
                prompt_id=submission.prompt_id,
                accepted_at=now,
            )
            self._signal()
            return ClaimResult(True)

    def claim_timeout(self) -> bool:
        """Make the timeout the winner if the deadline has passed and nobody won.

        Returns:
            True if the timeout is (now) the winner.
        """
        with self._lock:
            if self._winner is not None:
                return self._winner.channel == "timeout"
            if self._deadline is None or self._clock() < self._deadline:
                return False
            self._winner = GateSubmission(
                channel="timeout", prompt_id=self._prompt_id, accepted_at=self._deadline
            )
            self._signal()
            return True

    def resolve_restored(self, submission: GateSubmission) -> None:
        """Install a winner recovered from a checkpoint, bypassing the deadline.

        A response accepted before the deadline in an earlier process keeps
        winning after resume even though the deadline has since passed.
        """
        with self._lock:
            if self._winner is None:
                self._winner = submission
                self._signal()

    def close(self) -> None:
        """Refuse any further claims (the prompt is no longer presented)."""
        with self._lock:
            self._closed = True

    async def wait(self) -> GateSubmission:
        """Wait until a submission wins or the deadline passes.

        Returns:
            The winning submission; ``channel == "timeout"`` when the deadline
            decided it.
        """
        self._bind_loop()
        assert self._wakeup is not None  # noqa: S101
        while True:
            self._wakeup.clear()
            winner = self.winner
            if winner is not None:
                return winner
            if self.claim_timeout():
                winner = self.winner
                assert winner is not None  # noqa: S101
                return winner
            remaining = self.remaining()
            delay = (
                self._poll_interval if remaining is None else min(self._poll_interval, remaining)
            )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wakeup.wait(), timeout=max(delay, 0.001))

    def _bind_loop(self) -> None:
        loop = asyncio.get_running_loop()
        with self._lock:
            if self._loop is None:
                self._loop = loop
                self._loop_thread = threading.get_ident()
                self._wakeup = asyncio.Event()

    def _signal(self) -> None:
        """Wake a waiter; caller holds the lock."""
        loop, wakeup = self._loop, self._wakeup
        if loop is None or wakeup is None:
            return
        if threading.get_ident() == self._loop_thread:
            wakeup.set()
        else:
            with contextlib.suppress(RuntimeError):  # loop already closed
                loop.call_soon_threadsafe(wakeup.set)


__all__ = [
    "DEFAULT_POLL_INTERVAL",
    "ClaimResult",
    "Clock",
    "GateChannel",
    "GateRegistration",
    "GateResolver",
    "GateSubmission",
    "GateSubmitOutcome",
    "RejectReason",
    "remaining_seconds",
    "validate_deadline_seconds",
]
