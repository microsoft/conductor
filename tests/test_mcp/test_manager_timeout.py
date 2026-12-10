"""The per-server ``timeout`` (milliseconds) bounds startup and tool calls."""

import sys
from pathlib import Path

import anyio
import pytest

from conductor.mcp.manager import MCPManager

_SERVER = """
import asyncio
from mcp.server.fastmcp import FastMCP

server = FastMCP("slow")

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
        await manager.close()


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
    finally:
        await manager.close()
