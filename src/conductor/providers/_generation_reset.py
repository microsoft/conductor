"""Shared helpers for :meth:`AgentProvider.reset_for_generation` implementations."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import TYPE_CHECKING

from conductor.exceptions import ProviderError

if TYPE_CHECKING:
    from conductor.mcp.manager import MCPManager


def raise_reset_failures(provider_name: str, what: str, errors: Sequence[BaseException]) -> None:
    """Raise one non-retryable error for failed reset steps, chaining the first cause.

    Args:
        provider_name: Provider name used in the message.
        what: Short description of the step that failed.
        errors: Every failure observed; nothing is raised when empty.

    Raises:
        ProviderError: When ``errors`` is non-empty.
    """
    if not errors:
        return
    error = ProviderError(
        f"{provider_name} could not reset for a new workflow generation: {what} "
        f"({len(errors)} failure(s)): {errors[0]}",
        is_retryable=False,
    )
    for other in errors[1:]:
        error.add_note(f"Additional reset failure: {type(other).__name__}: {other}")
    raise error from errors[0]


async def close_mcp_managers_for_generation(
    provider_name: str,
    managers: dict[str, MCPManager],
    locks: dict[str, asyncio.Lock],
) -> None:
    """Strictly close every pooled per-cwd MCP manager and drop its pool entry.

    Every manager is attempted. A manager whose close succeeded is removed with
    its lock; a failed one stays pooled so terminal ``close()`` still owns it.
    Locks for working directories that never pooled a manager are dropped too.

    Args:
        provider_name: Provider name used in the failure message.
        managers: The provider's per-cwd manager pool (mutated in place).
        locks: The provider's per-cwd connect locks (mutated in place).

    Raises:
        ProviderError: A connect is still in flight, or a manager failed to close.
        asyncio.CancelledError: Cancellation occurred; all managers are attempted first.
    """
    if any(lock.locked() for lock in locks.values()):
        raise ProviderError(
            f"{provider_name} cannot reset for a new workflow generation while an MCP "
            "server connect is in flight",
            is_retryable=False,
        )
    errors: list[BaseException] = []
    cancelled: asyncio.CancelledError | None = None
    for cwd, manager in tuple(managers.items()):
        try:
            await manager.close(strict=True)
        except asyncio.CancelledError as error:
            cancelled = cancelled or error
            continue
        except Exception as error:
            errors.append(error)
            continue
        del managers[cwd]
        locks.pop(cwd, None)
    for cwd in tuple(locks):
        if cwd not in managers:
            del locks[cwd]
    if cancelled is not None:
        for error in errors:
            cancelled.add_note(f"Additional reset failure: {type(error).__name__}: {error}")
        raise cancelled
    raise_reset_failures(provider_name, "closing pooled MCP servers failed", errors)
