"""Short-lived provider state owned by one runner process."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from conductor.providers.base import AgentProvider


@dataclass(frozen=True, slots=True)
class _PendingTurn:
    provider: AgentProvider
    binding: str
    state: object = field(repr=False)
    expiry: asyncio.TimerHandle = field(repr=False)


class Continuations:
    """Store opaque state without exporting it or persisting it in the workspace."""

    def __init__(self) -> None:
        self._entries: dict[str, _PendingTurn] = {}
        self._unused: OrderedDict[str, None] = OrderedDict()

    def retain(self, provider: AgentProvider, binding: str, state: object) -> str | None:
        if len(self._entries) >= 32:
            return None
        token = uuid4().hex
        expiry = asyncio.get_running_loop().call_later(3600, self.discard, token)
        self._entries[token] = _PendingTurn(provider, binding, state, expiry)
        return token

    def take(self, token: str, provider: AgentProvider, binding: str) -> object | None:
        entry = self._entries.get(token)
        if entry is None or entry.provider is not provider or entry.binding != binding:
            return None
        del self._entries[token]
        entry.expiry.cancel()
        return entry.state

    def take_discarded(self, token: str) -> bool:
        """Claim proof of a discarded, unused turn at most once."""
        if token not in self._unused:
            return False
        del self._unused[token]
        return True

    def discard(self, token: str) -> None:
        if entry := self._entries.pop(token, None):
            entry.expiry.cancel()
            self._unused[token] = None
            if len(self._unused) > 32:
                self._unused.popitem(last=False)

    def clear(self) -> None:
        for token in tuple(self._entries):
            self.discard(token)
        self._unused.clear()
