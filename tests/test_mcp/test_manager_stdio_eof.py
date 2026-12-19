"""Error provenance and pool health at the real stdio/SDK boundary."""

import sys
from collections.abc import AsyncIterator
from pathlib import Path

import anyio
import pytest
from mcp import ConnectionClosedError, MCPError
from mcp.types import CallToolResult

from conductor.mcp.manager import MCPManager, McpTransportError


@pytest.fixture
async def manager(tmp_path: Path) -> AsyncIterator[MCPManager]:
    manager = MCPManager()
    peer = Path(__file__).with_name("fixtures") / "eof_stdio.py"
    try:
        with anyio.fail_after(10):
            await manager.connect_server(
                "srv",
                sys.executable,
                [str(peer)],
                env=dict.fromkeys(("HOME", "USERPROFILE", "TMPDIR", "TMP", "TEMP"), str(tmp_path)),
                cwd=str(tmp_path),
            )
        yield manager
    finally:
        await manager.close(strict=True)


async def test_server_connection_closed_error_keeps_session(manager: MCPManager) -> None:
    # Requirement: even the exact SDK closed error can come from a healthy peer.
    with pytest.raises(MCPError) as exc:
        await manager.call_tool_structured("srv", "probe", {"reply": "error"})
    assert type(exc.value) is MCPError
    assert (exc.value.error.code, exc.value.error.message) == (-32000, "Connection closed")
    assert not manager.transport_closed("srv")
    result = await manager.call_tool_structured("srv", "probe", {"reply": "result"})
    assert result["content"][0]["text"] == "received"


@pytest.mark.parametrize("reply", ["result", "error"])
async def test_last_response_survives_eof(
    manager: MCPManager, reply: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: EOF fails only the unanswered request, even if the previous caller
    # resumes after that EOF. Neither the process nor the connection owner has exited.
    session = manager.sessions["srv"]
    call = session.call_tool
    received, resume = anyio.Event(), anyio.Event()

    async def delayed_call(name: str, arguments: dict[str, str]) -> CallToolResult:
        try:
            return await call(name, arguments=arguments)
        finally:
            if arguments["reply"] == reply:
                received.set()
                await resume.wait()

    monkeypatch.setattr(session, "call_tool", delayed_call)

    async def last_response() -> None:
        if reply == "error":
            with pytest.raises(MCPError) as exc:
                await manager.call_tool_structured("srv", "probe", {"reply": reply})
            assert type(exc.value) is MCPError
            assert (exc.value.error.code, exc.value.error.message) == (-32000, "Connection closed")
        else:
            result = await manager.call_tool_structured("srv", "probe", {"reply": reply})
            assert result["content"][0]["text"] == "received"

    with anyio.fail_after(5):
        async with anyio.create_task_group() as group:
            group.start_soon(last_response)
            await received.wait()
            with pytest.raises(McpTransportError) as lost:
                await manager.call_tool_structured("srv", "probe", {"reply": "eof"})
            closed = lost.value.__context__
            assert isinstance(closed, ConnectionClosedError)
            assert (closed.code, closed.message) == (-32000, "Connection closed")
            resume.set()
    assert manager.transport_closed("srv")
    with anyio.fail_after(5), pytest.raises(McpTransportError):
        await manager.call_tool_structured("srv", "probe", {"reply": "result"})
