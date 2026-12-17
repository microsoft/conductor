"""The per-server ``timeout`` (milliseconds) bounds startup and tool calls."""

import asyncio
import sys
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any
from unittest.mock import patch

import anyio
import pytest

from conductor.engine.workflow import WorkflowEngine
from conductor.mcp import manager as manager_module
from conductor.mcp.manager import MCPManager, McpTimeoutError


async def _close(manager: MCPManager) -> None:
    tasks = list(manager._connection_tasks.values())
    with anyio.fail_after(15):
        await manager.close(strict=True)
    assert all(task.done() for task in tasks)


_SERVER = """
import asyncio
from mcp.server.fastmcp import FastMCP

server = FastMCP("slow")

@server.tool()
async def fast() -> str:
    return "quick"

@server.tool()
async def hang() -> str:
    await asyncio.sleep(60)
    return "late"

server.run()
"""


async def test_connect_times_out_on_silent_server(tmp_path: Path) -> None:
    manager = MCPManager()
    try:
        with anyio.fail_after(15):
            with pytest.raises(RuntimeError, match="timed out after 500 ms"):
                await manager.connect_server(
                    "srv",
                    sys.executable,
                    ["-c", "import sys; sys.stdin.read()"],
                    timeout=500,
                    cwd=str(tmp_path),
                )
        assert not manager.has_servers()
    finally:
        await _close(manager)


@pytest.mark.parametrize("structured", [False, True])
async def test_tool_call_times_out(tmp_path: Path, structured: bool) -> None:
    manager = MCPManager()
    try:
        with anyio.fail_after(30):
            await manager.connect_server(
                "srv", sys.executable, ["-c", _SERVER], timeout=5000, cwd=str(tmp_path)
            )
            with pytest.raises(RuntimeError, match="timed out after 5000 ms"):
                if structured:
                    await manager.call_tool_structured("srv", "hang", {})
                else:
                    await manager.call_tool("srv__hang", {})
            # The connection is kept after a tool timeout and must stay usable.
            if structured:
                envelope = await manager.call_tool_structured("srv", "fast", {})
                assert [block["text"] for block in envelope["content"]] == ["quick"]
            else:
                assert await manager.call_tool("srv__fast", {}) == "quick"
    finally:
        await _close(manager)


_STALLING_LIST_SERVER = """
import json, sys

stall_on_page = int(sys.argv[1])
pages = 0
for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    if method == "initialize":
        result = {
            "protocolVersion": message["params"]["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "stall", "version": "1"},
        }
    elif method == "tools/list":
        pages += 1
        if pages == stall_on_page:
            continue
        tool = {"name": "first", "inputSchema": {"type": "object"}}
        result = {"tools": [tool], "nextCursor": "page-2"}
    else:
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
"""


@pytest.mark.parametrize("stall_on_page", [1, 2])
async def test_connect_times_out_during_tool_discovery(tmp_path: Path, stall_on_page: int) -> None:
    manager = MCPManager()
    try:
        with anyio.fail_after(30):
            with pytest.raises(McpTimeoutError, match="timed out after 5000 ms"):
                await manager.connect_server(
                    "srv",
                    sys.executable,
                    ["-c", _STALLING_LIST_SERVER, str(stall_on_page)],
                    timeout=5000,
                    cwd=str(tmp_path),
                )
        assert not manager.has_servers()
        assert not manager.tools
        assert not manager.tool_to_server
    finally:
        await _close(manager)


class _SilentSession:
    async def __aenter__(self) -> "_SilentSession":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    async def initialize(self) -> None:
        await asyncio.Event().wait()


async def test_cancellation_during_timeout_teardown_reaches_the_caller() -> None:
    tearing_down = asyncio.Event()
    release = asyncio.Event()

    @asynccontextmanager
    async def held_stdio(*args: Any, **kwargs: Any) -> Any:
        try:
            yield object(), object()
        finally:
            tearing_down.set()
            await release.wait()

    continued = False

    async def provider_caller(manager: MCPManager) -> None:
        # Same shape as the Claude and OpenAI providers: fail open per server.
        nonlocal continued
        with suppress(Exception):
            await manager.connect_server("srv", "unused", [], timeout=50)
        continued = True

    manager = MCPManager()
    with (
        patch.object(manager_module, "stdio_client", held_stdio),
        patch.object(manager_module, "ClientSession", lambda *args: _SilentSession()),
    ):
        caller = asyncio.create_task(provider_caller(manager))
        with anyio.fail_after(15):
            await tearing_down.wait()
            for _ in range(5):
                await asyncio.sleep(0)
            caller.cancel()
            for _ in range(5):
                await asyncio.sleep(0)
            assert not caller.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await caller
    assert not continued
    await _close(manager)


@pytest.mark.parametrize("phase", ["startup", "call"])
async def test_safe_diagnostics_keep_the_configured_timeout(tmp_path: Path, phase: str) -> None:
    manager = MCPManager()
    try:
        with anyio.fail_after(30):
            with pytest.raises(McpTimeoutError) as raised:
                if phase == "startup":
                    await manager.connect_server(
                        "srv",
                        sys.executable,
                        ["-c", "import sys; sys.stdin.read()"],
                        timeout=500,
                        cwd=str(tmp_path),
                        safe_transport_diagnostics=True,
                    )
                else:
                    await manager.connect_server(
                        "srv",
                        sys.executable,
                        ["-c", _SERVER],
                        timeout=5000,
                        cwd=str(tmp_path),
                        safe_transport_diagnostics=True,
                    )
                    await manager.call_tool_structured("srv", "hang", {})
        expected = 500 if phase == "startup" else 5000
        assert raised.value.timeout_ms == expected
        assert f"timed out after {expected} ms" in str(raised.value)
        assert "stderr suppressed for secrets" in str(raised.value)
    finally:
        await _close(manager)


def test_docker_diagnostic_metadata_records_the_timeout(tmp_path: Path) -> None:
    engine = WorkflowEngine.__new__(WorkflowEngine)
    path = tmp_path / "diagnostics.log"
    error = McpTimeoutError("server text must not appear", timeout_ms=500)
    with patch.object(WorkflowEngine, "_mcp_diagnostic_path", return_value=path):
        engine._write_mcp_diagnostic(
            agent_name="step", server="srv", tool="t", exc=error, metadata_only=True
        )
    text = path.read_text()
    assert "timeout_ms=500" in text
    assert "must not appear" not in text
