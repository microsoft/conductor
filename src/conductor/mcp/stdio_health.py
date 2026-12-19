"""Separate stdio lifetime from the origin of an MCP request's error."""

from __future__ import annotations

from collections.abc import AsyncIterable
from typing import TYPE_CHECKING

from anyio.streams.memory import MemoryObjectReceiveStream

if TYPE_CHECKING:
    from mcp.shared.message import SessionMessage


class StdioHealth:
    """Track peer closure independently of wire errors delivered to structured calls."""

    def __init__(self, reader: AsyncIterable[SessionMessage | Exception]) -> None:
        self._reader = reader

    @property
    def closed(self) -> bool:
        # The SDK types all transports alike, but stdio closes its memory stream
        # on stdout EOF independently of process exit. Never probe by sending a request.
        if not isinstance(self._reader, MemoryObjectReceiveStream):
            raise TypeError("MCP stdio transport does not expose memory stream health")
        stats = self._reader.statistics()
        return stats.open_send_streams == 0 or stats.open_receive_streams == 0
