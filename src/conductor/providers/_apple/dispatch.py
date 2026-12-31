"""Invocation-scoped authorization for Apple helper tool callbacks."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from conductor import redaction
from conductor.exceptions import ProviderError
from conductor.providers._apple.protocol import VERSION
from conductor.providers._event_format import extract_tool_result_text, format_tool_arguments

if TYPE_CHECKING:
    from jsonschema.protocols import Validator

    from conductor.mcp.manager import MCPManager
    from conductor.providers.base import EventCallback

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Grant:
    """The exact destination and original schema, independent of the wire descriptor."""

    manager: MCPManager
    server: str
    tool: str
    validator: Validator


class ToolInvocation:
    """Accept calls from a single generation, serializing even same-round callbacks."""

    def __init__(
        self,
        definitions: list[dict[str, Any]],
        grants: dict[str, Grant],
        max_iterations: int,
        event_callback: EventCallback | None,
        agent_name: str,
    ) -> None:
        self.definitions = definitions
        self.dispatched = False
        self._grants = MappingProxyType(grants)
        self._max_iterations = max_iterations
        self._callback = event_callback
        self._agent = agent_name
        self._lock = asyncio.Lock()
        self._request: str | None = None
        self._seen: set[str] = set()
        self._round = 0
        self._active = True

    def revoke(self) -> None:
        """Invalidate queued and future calls without resetting the replay guard."""
        self._active = False

    def _authorize(self, frame: dict[str, Any]) -> Grant:
        # The protocol pump checks the first ID against the outstanding generate request.
        request = frame.get("id")
        call = frame.get("call_id")
        name = frame.get("name")
        number = frame.get("round")
        arguments = frame.get("arguments")
        if (
            not self._active
            or frame.get("kind") != "tool_call"
            or type(frame.get("v")) is not int
            or frame["v"] != VERSION
            or not isinstance(request, str)
            or not request
            or self._request not in (None, request)
            or not isinstance(call, str)
            or not call
            or call in self._seen
            or not isinstance(name, str)
            or name not in self._grants
            or not isinstance(arguments, dict)
        ):
            raise ProviderError("Invalid or unauthorized Apple MCP callback.", is_retryable=False)
        if (
            type(number) is not int
            or not 1 <= number <= self._max_iterations
            or number not in (self._round, self._round + 1)
        ):
            raise ProviderError(
                "Invalid Apple tool round or max_agent_iterations exceeded.", is_retryable=False
            )

        grant = self._grants[name]
        try:
            grant.validator.validate(arguments)
        except Exception:
            # JSON Schema errors include both argument values and schema fragments.
            raise ProviderError(
                f"Invalid arguments for Apple MCP tool '{grant.server}__{grant.tool}'.",
                is_retryable=False,
            ) from None
        self._request = request
        self._seen.add(call)
        self._round = number
        return grant

    async def dispatch(self, frame: dict[str, Any]) -> str:
        """Run one authorized call; a failed or cancelled exchange ends dispatch."""
        try:
            async with self._lock:
                grant = self._authorize(frame)
                return await self._invoke(grant, frame["call_id"], frame["arguments"])
        except BaseException:
            self.revoke()
            raise

    async def _invoke(self, grant: Grant, call: str, arguments: dict[str, Any]) -> str:
        name = f"{grant.server}__{grant.tool}"
        self._emit("agent_tool_start", name, tool_call_id=call, arguments=arguments)
        result = "MCP tool did not complete."
        try:
            task = asyncio.current_task()
            if not self._active or (task and task.cancelling()):
                raise asyncio.CancelledError
            self.dispatched = True
            scrubber = redaction.current()
            needs_preview = self._callback is not None and scrubber is not None and scrubber.active
            preview = redaction.REDACTED_MARKER

            def capture_preview(value: str) -> None:
                nonlocal preview
                preview = value

            try:
                text, is_error, truncated = await grant.manager.call_agent_tool(
                    grant.server,
                    grant.tool,
                    arguments,
                    **({"on_event_text": capture_preview} if needs_preview else {}),
                )
            except Exception as exc:
                from conductor.mcp.manager import McpTimeoutError

                reason = "timed out" if isinstance(exc, McpTimeoutError) else "lost its response"
                raise ProviderError(
                    f"Apple MCP tool '{name}' {reason}; execution is unconfirmed.",
                    suggestion="Check for side effects on the server before restarting.",
                    is_retryable=False,
                ) from None
            if not self._active or (task and task.cancelling()):
                raise asyncio.CancelledError
            if truncated:
                self._truncation(name, text)
            if is_error:
                result = "MCP server reported a tool error."
                raise ProviderError(
                    f"Apple MCP tool '{name}' returned an error.",
                    suggestion="Check the MCP server and the tool arguments before restarting.",
                    is_retryable=False,
                )
            # A sibling can register a secret while the call is in flight.
            # Never fall back to truncated text if a safe preview is missing.
            result = preview if scrubber is not None and scrubber.active else text
            return text
        finally:
            self._emit("agent_tool_complete", name, tool_call_id=call, result=result)

    def _truncation(self, name: str, text: str) -> None:
        from conductor.mcp.manager import GENERIC_HINT, TRUNCATION_MARKER_PREFIX

        marker = text.rpartition(TRUNCATION_MARKER_PREFIX)[2]
        match = re.fullmatch(
            r" (\d+) chars -> (\d+) kept(?:; full output saved to: (.+))?\. "
            + re.escape(GENERIC_HINT)
            + r"\]",
            marker,
            re.DOTALL,
        )
        if not match:
            logger.warning("Missing MCP tool output truncation metadata")
            return
        self._emit(
            "agent_tool_output_truncated",
            name,
            original_chars=int(match[1]),
            kept_chars=int(match[2]),
            spill_path=match[3],
        )

    def _emit(self, event: str, name: str, **data: Any) -> None:
        if self._callback is None:
            return
        try:
            data.update(agent_name=self._agent, tool_name=name)
            # Scrub before formatting: truncating first could expose a partial secret.
            if scrubber := redaction.current():
                data = scrubber.scrub_event_data(data)
            if "arguments" in data:
                data["arguments"] = format_tool_arguments(data["arguments"])
            if "result" in data:
                data["result"] = extract_tool_result_text(data["result"])
            self._callback(event, data)
        except Exception:
            logger.warning("Failed to emit Apple tool event %s", event)
