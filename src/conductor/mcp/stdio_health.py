"""Separate stdio lifetime from the origin of an MCP request's error."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary

if TYPE_CHECKING:
    from anyio.streams.memory import MemoryObjectReceiveStream
    from mcp import ClientSession
    from mcp.shared.message import SessionMessage
    from mcp.types import ErrorData, RequestId


class StdioHealth:
    """Track peer closure independently of wire errors delivered to structured calls."""

    def __init__(self, reader: MemoryObjectReceiveStream[SessionMessage | Exception]) -> None:
        self._reader = reader
        self._wire_errors: WeakValueDictionary[int, ErrorData] = WeakValueDictionary()
        self._observing = False

    @property
    def closed(self) -> bool:
        # stdio_client closes its send endpoint on stdout EOF, independently of process exit.
        stats = self._reader.statistics()
        return stats.open_send_streams == 0 or stats.open_receive_streams == 0

    def observe(self, session: ClientSession) -> None:
        # Provider-only sessions do not need the SDK's response-router hook.
        if not self._observing:
            session.add_response_router(self)
            self._observing = True

    def route_response(self, request_id: RequestId, response: dict[str, Any]) -> bool:
        return False

    def route_error(self, request_id: RequestId, error: ErrorData) -> bool:
        # MCP 1.x drops the request ID from McpError but passes through the wire ErrorData.
        # Its receive-loop EOF error bypasses this experimental hook. Without it identical
        # errors racing EOF would require interposing on both directions to correlate IDs.
        # Never claim a response or retain a payload past cancellation/SDK delivery.
        from mcp.types import CONNECTION_CLOSED

        if error.code == CONNECTION_CLOSED:
            self._wire_errors[id(error)] = error
        return False

    def lost_response(self, error: ErrorData) -> bool:
        from mcp.types import CONNECTION_CLOSED

        return (
            error.code == CONNECTION_CLOSED
            and self.closed
            and self._wire_errors.get(id(error)) is not error
        )
