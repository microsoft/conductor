"""Adapt Conductor's tool contracts to the low-level MCP request handlers."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import jsonschema
from mcp import MCPError
from mcp.server import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ContentBlock,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
)

from conductor import __version__

type ToolResult = dict[str, Any] | tuple[Sequence[ContentBlock], dict[str, Any]]
type Dispatch = Callable[[ServerRequestContext, str, dict[str, Any]], Awaitable[ToolResult]]
type ProgressSender = Callable[[float, float | None, str | None], Awaitable[None]]


def _tool_error(message: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)


def _tool_result(result: ToolResult) -> CallToolResult:
    """Keep authored blocks intact; mirror bare dictionaries for text-only clients."""
    if isinstance(result, tuple):
        blocks, structured = result
        return CallToolResult(content=list(blocks), structured_content=structured)
    text = TextContent(type="text", text=json.dumps(result, indent=2))
    return CallToolResult(content=[text], structured_content=result)


def tool_server(name: str, tools: tuple[Tool, ...], dispatch: Dispatch) -> Server:
    """Use the same startup snapshot for listing, authorization and validation."""
    schemas = {tool.name: tool.input_schema for tool in tools}

    async def list_tools(
        ctx: ServerRequestContext, params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        return ListToolsResult(tools=[tool.model_copy(deep=True) for tool in tools])

    async def call_tool(ctx: ServerRequestContext, params: CallToolRequestParams) -> CallToolResult:
        schema = schemas.get(params.name)
        if schema is None:
            return _tool_error(f"Unknown tool: {params.name!r}.")
        arguments = params.arguments or {}
        try:
            jsonschema.validate(instance=arguments, schema=schema)
        except jsonschema.ValidationError as exc:
            return _tool_error(f"Input validation error: {exc.message}")

        try:
            return _tool_result(await dispatch(ctx, params.name, arguments))
        except MCPError:
            raise
        except Exception as exc:
            # As in SDK v1, a failed tool invocation is a result, not a JSON-RPC failure.
            return _tool_error(str(exc))

    return Server(name, version=__version__, on_list_tools=list_tools, on_call_tool=call_tool)
