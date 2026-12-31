"""Lazy, workflow-owned MCP connections and per-invocation Apple tool catalogs."""

from __future__ import annotations

import asyncio
import re
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from conductor.exceptions import ProviderError, ValidationError, suppress_failure_routing
from conductor.providers._apple.dispatch import Grant, ToolInvocation

if TYPE_CHECKING:
    from jsonschema.protocols import Validator

    from conductor.config.schema import ToolOutputConfig
    from conductor.mcp.manager import MCPManager
    from conductor.providers.base import EventCallback


def _validator(name: str, schema: dict[str, Any]) -> Validator:
    from jsonschema import Draft202012Validator
    from jsonschema.validators import validator_for
    from referencing import Registry
    from referencing.jsonschema import specification_with

    try:
        if "$schema" in schema:
            specification_with(schema["$schema"])
        dialect = validator_for(schema, default=Draft202012Validator)
        dialect.check_schema(schema)
        # jsonschema's default registry may retrieve missing references over HTTP.
        return dialect(schema, registry=Registry())
    except Exception:
        raise ValidationError(f"Invalid JSON Schema for Apple MCP tool '{name}'.") from None


def _selection(servers: dict[str, Any], requested: set[str] | None) -> dict[str, set[str] | None]:
    """Find candidate servers without guessing a split point in a flattened name."""
    if requested is not None and not requested:
        return {}
    selected: dict[str, set[str] | None] = {}
    remaining = requested.copy() if requested is not None else set()
    for server, config in servers.items():
        allowed = config.get("tools", ["*"])
        if not isinstance(allowed, list) or not all(isinstance(t, str) and t for t in allowed):
            raise ValidationError(f"Invalid Apple MCP tool filter for '{server}'.")
        if not allowed:
            continue
        if "*" in allowed and allowed != ["*"]:
            raise ValidationError(f"Use ['*'] alone to allow all MCP tools on '{server}'.")
        originals = None if allowed == ["*"] else set(allowed)
        if requested is not None:
            prefix = f"{server}__"
            candidates = {name[len(prefix) :] for name in requested if name.startswith(prefix)}
            candidates.discard("")
            originals = candidates if originals is None else originals & candidates
            if not originals:
                continue
            remaining.difference_update(prefix + tool for tool in originals)
        selected[server] = originals
    if remaining:
        raise ValidationError(f"No MCP server grants Apple tool '{min(remaining)}'.")
    return selected


class AppleTools:
    """Pool by server and cwd within one immutable resolved configuration.

    Catalog construction and reset run under the provider's exclusive execution lease.
    """

    def __init__(self, servers: dict[str, Any], tool_output: ToolOutputConfig | None) -> None:
        self._servers = deepcopy(servers)
        self._tool_output = deepcopy(tool_output)
        self._managers: dict[tuple[str, str], MCPManager] = {}
        self._invocation: ToolInvocation | None = None
        self._uncertain = False

    async def _connect(self, cwd: str, server: str) -> tuple[MCPManager, list[dict[str, Any]]]:
        from conductor.mcp.manager import MCPManager, McpTimeoutError

        key = (cwd, server)
        config = self._servers[server]
        transport = config.get("type", "stdio")
        if transport == "stdio":
            if config.get("headers") or not config.get("command"):
                raise ValidationError(f"Invalid stdio MCP configuration for '{server}'.")
        elif transport in ("http", "sse"):
            if config.get("env") or not config.get("url"):
                raise ValidationError(f"Invalid remote MCP configuration for '{server}'.")
        else:
            raise ValidationError(f"Unknown MCP transport for '{server}'.")

        if key in self._managers:
            manager = self._managers[key]
            try:
                if not manager.transport_closed(server):
                    return manager, manager.get_server_tools(server)
                # Loss discards the session, not its lifecycle owner. Only a new
                # catalog may reconnect, never the callback that lost its reply.
                await manager.close(strict=True)
            except Exception:
                raise ProviderError(
                    f"Apple MCP server '{server}' cleanup is unconfirmed.", is_retryable=False
                ) from None
            del self._managers[key]

        try:
            manager = MCPManager(tool_output=self._tool_output)
            # Own the attempt before startup: even a cancelled connect needs strict close.
            self._managers[key] = manager
            if transport == "stdio":
                tools = await manager.connect_server(
                    name=server,
                    command=config["command"],
                    args=config.get("args", []),
                    env=config.get("env"),
                    timeout=config.get("timeout"),
                    cwd=cwd,
                    redact_errors=True,
                    safe_transport_diagnostics=True,
                )
            else:
                tools = await manager.connect_remote_server(
                    name=server,
                    transport=transport,
                    url=config["url"],
                    headers=config.get("headers"),
                    timeout=config.get("timeout"),
                )
        except Exception as exc:
            reason = "timed out" if isinstance(exc, McpTimeoutError) else "failed"
            raise ProviderError(
                f"Apple MCP discovery {reason} for server '{server}'.",
                suggestion="Check the server, authorization and configured timeout.",
                is_retryable=False,
            ) from None
        return manager, tools

    async def catalog(
        self,
        cwd: str,
        names: list[str] | None,
        max_iterations: int,
        event_callback: EventCallback | None,
        agent_name: str,
    ) -> ToolInvocation:
        """Discover and validate every authorized tool before publishing any of them."""
        if self._invocation is not None:
            self._invocation.revoke()
            self._invocation = None
        if self._uncertain:
            raise ProviderError("Apple MCP cleanup is unconfirmed.", is_retryable=False)
        requested = None if names is None else set(names)
        selected = _selection(self._servers, requested)
        definitions: list[dict[str, Any]] = []
        grants: dict[str, Grant] = {}
        found: set[str] = set()
        try:
            for server, allowed in selected.items():
                manager, tools = await self._connect(cwd, server)
                discovered: set[str] = set()
                for tool in tools:
                    original = tool.get("original_name")
                    if (
                        not isinstance(original, str)
                        or not original
                        or tool.get("server") != server
                    ):
                        raise ValidationError(f"Invalid MCP tool identity from '{server}'.")
                    if allowed is not None and original not in allowed:
                        continue
                    name = f"{server}__{original}"
                    if name in found:
                        raise ValidationError(f"Ambiguous Apple MCP tool name '{name}'.")
                    found.add(name)
                    discovered.add(original)
                    descriptor, grant = _describe(manager, server, original, tool, len(grants))
                    grants[descriptor["name"]] = grant
                    definitions.append(descriptor)
                if requested is None and allowed is not None and (missing := allowed - discovered):
                    raise ValidationError(f"Missing Apple MCP tool '{server}__{min(missing)}'.")
            if requested and (missing := requested - found):
                raise ValidationError(f"Missing Apple MCP tool '{min(missing)}'.")
        except BaseException as primary:
            try:
                await self.close()
            except ProviderError:
                suppress_failure_routing(primary)
                primary.add_note("Apple MCP server cleanup is also unconfirmed.")
            raise
        self._invocation = ToolInvocation(
            definitions, grants, max_iterations, event_callback, agent_name
        )
        return self._invocation

    async def close(self) -> None:
        """Revoke callbacks, strictly release all owners and retain failed ones for cleanup."""
        if self._invocation is not None:
            self._invocation.revoke()
            self._invocation = None
        cancelled: asyncio.CancelledError | None = None
        failures = 0
        for key, manager in list(self._managers.items()):
            try:
                await manager.close(strict=True)
            except asyncio.CancelledError as exc:
                cancelled = cancelled or exc
            except Exception:
                # Do not expose SDK exception strings or tracebacks containing credentials.
                failures += 1
            else:
                del self._managers[key]
        self._uncertain = bool(self._managers)
        if cancelled is not None:
            if failures:
                cancelled.add_note(f"Failed to close {failures} Apple MCP server(s).")
            raise cancelled
        if self._uncertain:
            raise ProviderError("Apple MCP server cleanup is unconfirmed.", is_retryable=False)


def _describe(
    manager: MCPManager, server: str, original: str, tool: dict[str, Any], index: int
) -> tuple[dict[str, Any], Grant]:
    from conductor.providers._apple.schema import tool_schema

    name = f"{server}__{original}"
    schema = tool.get("input_schema")
    description = tool.get("description") or ""
    if not isinstance(schema, dict) or not isinstance(description, str):
        raise ValidationError(f"Invalid descriptor for Apple MCP tool '{name}'.")
    validator = _validator(name, deepcopy(schema))
    parameters = tool_schema(name, schema)
    # Aliases lack "__", so they can never shadow a literal qualified name.
    wire_name = name
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name):
        wire_name = f"mcp_tool_{index}"
        description = f"{name}: {description}"
    return (
        {"name": wire_name, "description": description, "parameters": parameters},
        Grant(manager, server, original, validator),
    )
