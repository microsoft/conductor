"""Agent-facing MCP identity, protocol and owner tests; no live network or credentials."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import anyio
import httpx2
import pytest
from mcp.types import CallToolResult, ListToolsResult, Tool

from conductor.config.schema import ToolOutputConfig
from conductor.mcp import manager as manager_module
from conductor.mcp import remote
from conductor.mcp.manager import MCPManager, McpTimeoutError, McpTransportError

_SECRET = "synthetic-private-token"
_URL = f"https://example.invalid/mcp?token={_SECRET}"
_HEADERS = {"Authorization": f"Bearer {_SECRET}", "X-Private": _SECRET}


class _Peer(httpx2.AsyncByteStream):
    """JSON-RPC over Streamable HTTP or an SSE event queue, below both real SDKs."""

    def __init__(self, transport: str) -> None:
        self.transport = transport
        self.requests: list[httpx2.Request] = []
        self.calls: list[dict[str, Any]] = []
        self.pages: list[str | None] = []
        self.events: asyncio.Queue[bytes] = asyncio.Queue()
        self.redirect: str | None = None
        self.endpoint = f"/post?sessionId={_SECRET}"
        self.lose_reply = False
        self.duplicate = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield f"event: endpoint\ndata: {self.endpoint}\n\n".encode()
        while True:
            yield await self.events.get()

    async def request(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if self.redirect:
            return httpx2.Response(307, headers={"Location": self.redirect})
        if request.method == "GET":
            return httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, stream=self)
        message = json.loads(await request.aread())
        if "id" not in message:
            return httpx2.Response(202)
        params = message.get("params", {})
        result: dict[str, Any]
        if message["method"] == "initialize":
            result = {
                "protocolVersion": params["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake", "version": "1"},
            }
        elif message["method"] == "tools/list":
            cursor = params.get("cursor")
            self.pages.append(cursor)
            name = "first" if cursor is None or self.duplicate else "run__now"
            result = {"tools": [{"name": name, "inputSchema": {"type": "object"}}]}
            if cursor is None:
                result["nextCursor"] = "second"
        else:
            self.calls.append(params)
            if self.lose_reply:
                raise httpx2.ReadError(_SECRET)
            result = {"content": [], "structuredContent": {"answer": "雪"}}
        reply = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        if self.transport == "sse":
            self.events.put_nowait(f"event: message\ndata: {json.dumps(reply)}\n\n".encode())
            return httpx2.Response(202)
        return httpx2.Response(200, json=reply)


@pytest.fixture(params=["http", "sse"])
def peer(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> _Peer:
    peer = _Peer(request.param)
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", peer.request)
    return peer


async def test_remote_discovery_and_single_dispatch(
    peer: _Peer, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    manager = MCPManager()
    try:
        tools = await manager.connect_remote_server("srv__a", peer.transport, _URL, _HEADERS, 2000)
        assert peer.pages == [None, "second"]
        assert [t["name"] for t in tools] == ["srv__a__first", "srv__a__run__now"]
        assert [msg for msg in caplog.messages if msg.startswith("Connected to ")] == [
            "Connected to remote MCP server 'srv__a' with 2 tools"
        ]
        with pytest.raises(ValueError, match="ambiguous"):
            await manager.call_agent_tool("srv__a", "run", {})
        text, error, truncated = await manager.call_agent_tool(
            "srv__a", "run__now", {"a": [_SECRET]}
        )
        assert json.loads(text) == {"answer": "雪"}
        assert not error and not truncated
        assert [(p["name"], p["arguments"]) for p in peer.calls] == [("run__now", {"a": [_SECRET]})]
        assert all(
            req.headers[key] == value for req in peer.requests for key, value in _HEADERS.items()
        )
        assert {req.url.path for req in peer.requests} == (
            {"/mcp", "/post"} if peer.transport == "sse" else {"/mcp"}
        )
        peer.lose_reply = True
        with pytest.raises(McpTransportError, match="outcome unknown") as lost:
            await manager.call_agent_tool("srv__a", "run__now", {})
        assert _SECRET not in str(lost.value)
        assert manager.transport_closed("srv__a")
        with pytest.raises(McpTransportError):
            await manager.call_agent_tool("srv__a", "run__now", {})
        assert len(peer.calls) == 2
    finally:
        await manager.close(strict=True)
    assert not manager.has_servers()
    assert _SECRET not in caplog.text
    logging.getLogger("httpx2").info("unrelated HTTP request")
    assert "unrelated HTTP request" in caplog.text


@pytest.mark.parametrize("location", ["https://other.invalid/post", "/replacement"])
async def test_no_redirect_or_replay(peer: _Peer, location: str) -> None:
    peer.redirect = location
    manager = MCPManager()
    try:
        with pytest.raises(RuntimeError, match="Failed to connect") as caught:
            await manager.connect_remote_server("srv", peer.transport, _URL, _HEADERS, 2000)
        assert _SECRET not in str(caught.value)
        assert [str(req.url) for req in peer.requests] == [_URL]
        assert not manager.has_servers()
    finally:
        await manager.close(strict=True)


async def test_duplicate_across_pages_never_published(peer: _Peer) -> None:
    peer.duplicate = True
    manager = MCPManager()
    try:
        with pytest.raises(RuntimeError, match="Failed to connect"):
            await manager.connect_remote_server("srv", peer.transport, _URL, _HEADERS, 2000)
        assert not (manager.sessions or manager.tools or manager.tool_to_server)
    finally:
        await manager.close(strict=True)


async def test_foreign_sse_message_endpoint_is_never_contacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    peer = _Peer("sse")
    peer.endpoint = "https://other.invalid/post"
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", peer.request)
    manager = MCPManager()
    try:
        with pytest.raises(RuntimeError):
            await manager.connect_remote_server("srv", "sse", _URL, _HEADERS, 100)
        assert [str(req.url) for req in peer.requests] == [_URL]
        assert not manager.has_servers()
    finally:
        await manager.close(strict=True)


class _OwnerProbe:
    def __init__(self) -> None:
        self.session = AsyncMock()
        self.session.list_tools.return_value = ListToolsResult(
            tools=[Tool(name="tool__id", input_schema={"type": "object"})]
        )
        self.entries: list[asyncio.Task[Any] | None] = []
        self.exits: list[asyncio.Task[Any] | None] = []
        self.started = asyncio.Event()
        self.fail_close = False

    @asynccontextmanager
    async def streams(self, *args: Any, **kwargs: Any) -> AsyncIterator[tuple[Any, Any]]:
        self.entries.append(asyncio.current_task())
        with anyio.CancelScope():
            try:
                yield object(), object()
            finally:
                self.exits.append(asyncio.current_task())
                if self.fail_close:
                    raise RuntimeError(_SECRET)

    @asynccontextmanager
    async def client(self, *args: Any) -> AsyncIterator[AsyncMock]:
        self.entries.append(asyncio.current_task())
        with anyio.CancelScope():
            try:
                yield self.session
            finally:
                self.exits.append(asyncio.current_task())

    async def block(self, *args: Any, **kwargs: Any) -> None:
        self.started.set()
        await asyncio.Event().wait()


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> _OwnerProbe:
    probe = _OwnerProbe()
    monkeypatch.setattr(manager_module, "stdio_client", probe.streams)
    monkeypatch.setattr(remote, "remote_client", probe.streams)
    monkeypatch.setattr(manager_module, "ClientSession", probe.client)
    return probe


async def _connect(manager: MCPManager, transport: str) -> None:
    if transport == "stdio":
        await manager.connect_server(
            "srv__a",
            "unused",
            [_SECRET],
            timeout=100,
            safe_transport_diagnostics=True,
            redact_errors=True,
        )
    else:
        await manager.connect_remote_server("srv__a", transport, _URL, _HEADERS, 100)


@pytest.mark.parametrize("transport", ["http", "sse", "stdio"])
@pytest.mark.parametrize("phase", ["initialize", "timeout", "cancel", "call", "close"])
async def test_owner_cleanup(
    transport: str, phase: str, probe: _OwnerProbe, caplog: pytest.LogCaptureFixture
) -> None:
    manager = MCPManager()
    caplog.set_level(logging.DEBUG)
    if phase == "initialize":
        probe.session.initialize.side_effect = RuntimeError(_SECRET)
        with pytest.raises(RuntimeError) as raised:
            await _connect(manager, transport)
        assert _SECRET not in str(raised.value)
    elif phase == "timeout":
        probe.session.list_tools.side_effect = probe.block
        with pytest.raises(McpTimeoutError) as timed_out:
            await _connect(manager, transport)
        assert timed_out.value.timeout_ms == 100
    elif phase == "cancel":
        probe.session.initialize.side_effect = probe.block
        caller = asyncio.create_task(_connect(manager, transport))
        await asyncio.wait_for(probe.started.wait(), 2)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
    else:
        await _connect(manager, transport)
        if phase == "call":
            probe.session.call_tool.side_effect = probe.block
            with pytest.raises(McpTimeoutError):
                await manager.call_agent_tool("srv__a", "tool__id", {})
            probe.session.call_tool.assert_awaited_once_with("tool__id", arguments={})
        else:
            probe.fail_close = True
    if phase == "close":
        with pytest.raises(RuntimeError, match="unconfirmed"):
            await manager.close(strict=True)
    else:
        await manager.close(strict=True)
    assert not (manager.sessions or manager.tools or manager.tool_to_server)
    assert len(probe.entries) == 2 and probe.entries == probe.exits
    assert len(set(probe.entries)) == 1 and asyncio.current_task() not in probe.entries
    assert all(task.done() for task in manager._owners)
    assert _SECRET not in caplog.text


async def test_shutdown_interrupts_unbounded_remote_handshake(probe: _OwnerProbe) -> None:
    probe.session.initialize.side_effect = probe.block
    manager = MCPManager()
    caller = asyncio.create_task(manager.connect_remote_server("srv", "sse", _URL))
    await asyncio.wait_for(probe.started.wait(), 2)
    await manager.close(strict=True)
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert not manager.has_servers()
    assert probe.entries == probe.exits


@pytest.mark.parametrize("transport", ["http", "sse", "stdio"])
async def test_cancellation_does_not_repeat_tool(transport: str, probe: _OwnerProbe) -> None:
    manager = MCPManager()
    try:
        await _connect(manager, transport)
        probe.session.call_tool.side_effect = probe.block
        caller = asyncio.create_task(manager.call_agent_tool("srv__a", "tool__id", {}))
        await asyncio.wait_for(probe.started.wait(), 2)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        probe.session.call_tool.assert_awaited_once()
    finally:
        await manager.close(strict=True)


@pytest.mark.parametrize("spill", [True, False])
async def test_agent_error_truncation_and_spill(
    probe: _OwnerProbe, tmp_path: Path, spill: bool
) -> None:
    manager = MCPManager(
        ToolOutputConfig(max_chars=1000, spill_to_file=spill, spill_dir=str(tmp_path))
    )
    try:
        await _connect(manager, "stdio")
        full = "雪" * 1001
        probe.session.call_tool.return_value = CallToolResult.model_validate(
            {"isError": True, "content": [{"type": "text", "text": full}]}
        )
        text, error, truncated = await manager.call_agent_tool("srv__a", "tool__id", {})
        assert error and truncated
        assert text.startswith(full[:1000] + "\n\n[output truncated:")
        files = list(tmp_path.glob("mcp-*.txt"))
        assert [path.read_text(encoding="utf-8") for path in files] == ([full] if spill else [])
        probe.session.call_tool.return_value = CallToolResult.model_validate(
            {"content": [{"type": "text", "text": "[output truncated: fake]"}]}
        )
        assert await manager.call_agent_tool("srv__a", "tool__id", {}) == (
            "[output truncated: fake]",
            False,
            False,
        )
    finally:
        await manager.close(strict=True)


async def test_flattening_collision_rejected_before_agent_dispatch(probe: _OwnerProbe) -> None:
    manager = MCPManager()
    try:
        await _connect(manager, "http")
        probe.session.list_tools.return_value = ListToolsResult(
            tools=[Tool(name="a__tool__id", input_schema={})]
        )
        await manager.connect_server("srv", "unused")
        with pytest.raises(ValueError, match="ambiguous"):
            await manager.call_agent_tool("srv__a", "tool__id", {})
        probe.session.call_tool.assert_not_awaited()
    finally:
        await manager.close(strict=True)
