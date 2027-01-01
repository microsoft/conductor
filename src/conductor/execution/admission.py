"""Single-loop workspace write fence shared by remote backends."""

from asyncio import get_running_loop
from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass(slots=True)
class WorkspaceAdmission:
    """Single-loop handoff barrier shared with the root before lease acquisition."""

    revoked: bool = False
    deadline: float | None = None
    writes: int = 0
    lost: bool = False
    _callbacks: list[Callable[[], None]] = field(default_factory=list)

    # The root persists the exact reservation before POST, until a definitive receipt.
    begin_create: Callable[[str, str], None] | None = None
    confirm_create: Callable[[], None] | None = None
    check_target: Callable[[str], None] | None = None

    @property
    def open(self) -> bool:
        return not self.revoked and (
            self.deadline is None or get_running_loop().time() < self.deadline
        )

    @property
    def safe(self) -> bool:
        return not self.writes and not self.lost

    def revoke(self) -> None:
        self.revoked = True

    def when_safe(self, callback: Callable[[], None]) -> None:
        """Call synchronously when no sent write can outlive the handoff."""
        if self.safe:
            callback()
        elif not self.lost:
            self._callbacks.append(callback)

    def finish(self, confirmed: bool) -> None:
        self.writes -= 1
        if not confirmed:
            self.lost = True
            self._callbacks.clear()
        if self.safe:
            callbacks, self._callbacks = self._callbacks, []
            for callback in callbacks:
                callback()
