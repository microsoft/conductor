"""Apple catalog grants, transport wiring, isolation and lifecycle."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import anyio
import pytest
from mcp.types import CallToolResult, ListToolsResult, Tool

from conductor.exceptions import ProviderError, ValidationError
from conductor.mcp import manager, remote
from conductor.mcp.manager import MCPManager
from conductor.providers._apple.tools import AppleTools

_SECRET = "private-test-header"


def _frame(name: str) -> dict[str, Any]:
    return {
        "v": 1,
        "id": "r",
        "kind": "tool_call",
        "call_id": "c",
        "name": name,
        "round": 1,
        "arguments": {},
    }


@asynccontextmanager
async def _streams(*args: Any, **kwargs: Any) -> AsyncIterator[tuple[Any, Any]]:
    writer, reader = anyio.create_memory_object_stream[Any]()
    async with writer, reader:
        yield reader, writer


@pytest.mark.parametrize("transport", ["stdio", "http", "sse"])
@pytest.mark.parametrize(
    ("filters", "names", "expected"),
    [
        (["*"], None, ["one", "two__parts"]),
        (["two__parts"], None, ["two__parts"]),
        (["one", "two__parts"], ["srv__a__two__parts"], ["two__parts"]),
        (["*"], [], []),
        ([], None, []),
    ],
)
async def test_filtered_pagination_and_exact_dispatch(
    transport: str,
    filters: list[str],
    names: list[str] | None,
    expected: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.list_tools.side_effect = [
        ListToolsResult(tools=[Tool(name="one", input_schema={"type": "object"})], next_cursor="p"),
        ListToolsResult(tools=[Tool(name="two__parts", input_schema={"type": "object"})]),
    ]
    session.call_tool.return_value = CallToolResult(content=[], structured_content={"ok": True})
    stdio = Mock(side_effect=_streams)
    http = Mock(side_effect=_streams)
    monkeypatch.setattr(manager, "ClientSession", Mock(return_value=session))
    monkeypatch.setattr(manager, "stdio_client", stdio)
    monkeypatch.setattr(remote, "remote_client", http)
    config = (
        {"command": "fake", "args": ["arg"], "env": {"TOKEN": _SECRET}}
        if transport == "stdio"
        else {"url": "https://service.invalid", "headers": {"Authorization": _SECRET}}
    )
    servers = {"srv__a": {**config, "type": transport, "timeout": 5000, "tools": filters}}
    pool = AppleTools(servers, None)
    events = Mock()
    try:
        invocation = await pool.catalog("/work", names, 3, events, "agent")
        assert [d["name"] for d in invocation.definitions] == [f"srv__a__{t}" for t in expected]
        if not expected:
            assert not (stdio.called or http.called)
            with pytest.raises(ProviderError):
                await invocation.dispatch(_frame("srv__a__one"))
            assert not invocation.dispatched
            return
        if transport == "stdio":
            params = stdio.call_args.args[0]
            assert (params.command, params.args, params.env, Path(params.cwd)) == (
                "fake",
                ["arg"],
                {"TOKEN": _SECRET},
                Path("/work"),
            )
            http.assert_not_called()
        else:
            http.assert_called_once_with(transport, config["url"], config["headers"], 5000)
            stdio.assert_not_called()
        assert session.list_tools.await_count == 2
        delivered = await invocation.dispatch(_frame(invocation.definitions[-1]["name"]))
        assert delivered == '{"ok": true}'
        session.call_tool.assert_awaited_once_with(expected[-1], arguments={})
        assert _SECRET not in repr((events.call_args_list, invocation.definitions))
    finally:
        await pool.close()
    session.__aexit__.assert_awaited_once()


@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_new_execution_replaces_lost_transport_only_after_strict_close(
    monkeypatch: pytest.MonkeyPatch, cleanup_fails: bool
) -> None:
    first, second = AsyncMock(), AsyncMock()
    for session in (first, second):
        session.__aenter__.return_value = session
        session.list_tools.return_value = ListToolsResult(
            tools=[Tool(name="save", input_schema={"type": "object"})]
        )
    first.call_tool.side_effect = ConnectionError(_SECRET)
    if cleanup_fails:
        first.__aexit__.side_effect = RuntimeError(_SECRET)
    second.call_tool.return_value = CallToolResult(content=[], structured_content={"saved": True})
    sessions = Mock(side_effect=[first, second])
    monkeypatch.setattr(manager, "ClientSession", sessions)
    monkeypatch.setattr(manager, "stdio_client", _streams)
    retired: list[MCPManager] = []
    original_close = MCPManager.close

    async def close(self: MCPManager, *, strict: bool) -> None:
        assert strict
        if not retired:
            assert sessions.call_count == 1
            assert self.transport_closed("srv") and not self.has_servers()
        retired.append(self)
        await original_close(self, strict=strict)

    monkeypatch.setattr(MCPManager, "close", close)
    pool = AppleTools({"srv": {"command": "fake"}}, None)
    original = await pool.catalog("/work", None, 1, None, "first")
    with pytest.raises(ProviderError, match="execution is unconfirmed"):
        await original.dispatch(_frame("srv__save"))
    first.call_tool.assert_awaited_once_with("save", arguments={})
    assert sessions.call_count == 1
    if cleanup_fails:
        with pytest.raises(ProviderError, match="cleanup is unconfirmed") as error:
            await pool.catalog("/work", None, 1, None, "second")
        assert _SECRET not in str(error.value)
        assert sessions.call_count == 1
        second.call_tool.assert_not_awaited()
        return

    try:
        fresh = await pool.catalog("/work", None, 1, None, "second")
        assert len(retired) == 1
        first.__aexit__.assert_awaited_once()
        second.call_tool.assert_not_awaited()
        assert await fresh.dispatch(_frame("srv__save")) == '{"saved": true}'
        first.call_tool.assert_awaited_once()
        second.call_tool.assert_awaited_once_with("save", arguments={})
    finally:
        await pool.close()
    assert len(retired) == 2 and retired[0] is not retired[1]


def _tool(server: str, tool: str, **schema: Any) -> dict[str, Any]:
    return {
        "name": f"{server}__{tool}",
        "server": server,
        "original_name": tool,
        "description": "Example",
        "input_schema": {"type": "object", **schema},
    }


async def test_cwd_pool_never_reuses_grants_or_failed_owners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[tuple[str, str]] = []
    closed: list[MCPManager] = []

    async def connect(self: MCPManager, name: str, cwd: str, **kwargs: Any) -> list[dict[str, Any]]:
        opened.append((name, cwd))
        self.sessions[name] = object()
        self.tools[name] = [_tool(name, "read"), _tool(name, "write")]
        return self.tools[name]

    async def close(self: MCPManager, *, strict: bool) -> None:
        assert strict
        closed.append(self)
        if len(closed) == 1:
            raise RuntimeError(_SECRET)

    monkeypatch.setattr(MCPManager, "connect_server", connect)
    monkeypatch.setattr(MCPManager, "close", close)
    spy = AsyncMock(return_value=("done", False, False))
    monkeypatch.setattr(MCPManager, "call_agent_tool", spy)
    servers = {"a": {"command": "a"}, "ignored": {"command": "b"}}
    pool = AppleTools(servers, None)
    first = await pool.catalog("/1", ["a__read"], 1, None, "reader")
    second = await pool.catalog("/1", ["a__write"], 1, None, "writer")
    for invocation in (first, second):
        with pytest.raises(ProviderError):
            await invocation.dispatch(_frame("a__read"))
    spy.assert_not_awaited()
    third = await pool.catalog("/2", ["a__read"], 1, None, "reader")
    assert opened == [("a", "/1"), ("a", "/2")]
    with pytest.raises(ProviderError, match="unconfirmed") as caught:
        await pool.close()
    assert _SECRET not in str(caught.value)
    assert len(closed) == 2
    with pytest.raises(ProviderError):
        await third.dispatch(_frame("a__read"))
    with pytest.raises(ProviderError, match="unconfirmed"):
        await pool.catalog("/1", None, 1, None, "agent")
    await pool.close()
    assert closed[2] is closed[0]
    await pool.catalog("/1", ["a__read"], 1, None, "reader")
    assert opened[-1] == ("a", "/1") and len(opened) == 3
    await pool.close()


@pytest.mark.parametrize("name", ["other__read", "a__write", "read"])
async def test_no_connection_for_disallowed_grant(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect = AsyncMock()
    monkeypatch.setattr(MCPManager, "connect_server", connect)
    pool = AppleTools({"a": {"command": "fake", "tools": ["read"]}}, None)
    with pytest.raises(ValidationError, match="grants"):
        await pool.catalog("/1", [name], 1, None, "agent")
    connect.assert_not_awaited()


@pytest.mark.parametrize("failure", ["missing", "server", "ambiguous", "schema", "reference"])
async def test_no_partial_catalog(failure: str, monkeypatch: pytest.MonkeyPatch) -> None:
    bad = _tool("a__b", "c")
    if failure == "schema":
        bad["input_schema"]["required"] = "not a list"
    elif failure == "reference":
        bad["input_schema"]["properties"] = {"x": {"$ref": "https://forbidden.invalid/spec"}}
    connect = AsyncMock(
        side_effect=[
            [_tool("a", "b__c" if failure == "ambiguous" else "safe")],
            RuntimeError(_SECRET) if failure == "server" else [bad],
        ]
    )
    close = AsyncMock()
    monkeypatch.setattr(MCPManager, "connect_server", connect)
    monkeypatch.setattr(MCPManager, "close", close)
    servers = {"a": {"command": "fake"}, "a__b": {"command": "fake"}}
    pool = AppleTools(servers, None)
    names = ["a__safe", "a__b__missing"] if failure == "missing" else None
    with pytest.raises((ValidationError, ProviderError)) as caught:
        await pool.catalog("/work", names, 1, None, "agent")
    assert _SECRET not in str(caught.value)
    assert close.await_count == 2
    close.assert_awaited_with(strict=True)


async def test_cancelled_startup_preserves_cancellation_and_reports_failed_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    pool = AppleTools({"a": {"command": "fake"}}, None)
    connect = AsyncMock(side_effect=asyncio.CancelledError)
    close = AsyncMock(side_effect=[RuntimeError(_SECRET), None])
    monkeypatch.setattr(MCPManager, "connect_server", connect)
    monkeypatch.setattr(MCPManager, "close", close)
    with pytest.raises(asyncio.CancelledError) as caught:
        await pool.catalog("/work", None, 1, None, "agent")
    assert "unconfirmed" in caught.value.__notes__[0]
    assert _SECRET not in repr(caught.value.__notes__)
    await pool.close()
    assert close.await_count == 2
