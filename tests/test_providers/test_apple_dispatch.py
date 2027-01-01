"""Exercise Apple reverse callbacks through MCP result handling with a fake session."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from mcp.types import CallToolResult, TextContent

from conductor import redaction
from conductor.config.schema import ToolOutputConfig
from conductor.exceptions import ProviderError
from conductor.mcp.manager import MCPManager, McpTimeoutError
from conductor.providers._apple.tools import AppleTools

_SECRET = "synthetic-private-value"


def _frame(**changes: Any) -> dict[str, Any]:
    return {
        "v": 1,
        "id": "request",
        "kind": "tool_call",
        "name": "srv__save",
        "call_id": "one",
        "round": 1,
        "arguments": {"item": 2},
        **changes,
    }


def _result(text: str, *, error: bool = False) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=error)


@pytest.fixture
def call(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    session = AsyncMock()
    session.call_tool.return_value = _result("saved")

    async def connect(self: MCPManager, name: str, **kwargs: Any) -> list[dict[str, Any]]:
        self.sessions[name] = session
        self.tools[name] = [
            {
                "name": f"{name}__save",
                "server": name,
                "original_name": "save",
                "input_schema": {
                    "type": "object",
                    "$defs": {"Id": {"type": "integer", "minimum": 1}},
                    "properties": {"item": {"$ref": "#/$defs/Id"}, "label": {"type": "string"}},
                    "required": ["item"],
                    "additionalProperties": False,
                },
            }
        ]
        return self.tools[name]

    monkeypatch.setattr(MCPManager, "connect_server", connect)
    return session.call_tool


def _pool(output: ToolOutputConfig | None = None, server: str = "srv") -> AppleTools:
    return AppleTools({server: {"command": "fake"}}, output)


@pytest.mark.parametrize(
    "changes",
    [
        {"call_id": ""},
        {"v": True},
        {"name": "other__save"},
        {"name": "srv__delete"},
        {"kind": "tool_result"},
        {"round": True},
        {"round": 0},
        {"round": 2},
        {"arguments": []},
        {"arguments": {}},
        {"arguments": {"item": True}},
        {"arguments": {"item": 0}},
        {"arguments": {"item": 42, "extra": _SECRET}},
    ],
)
async def test_invalid_frame_never_dispatches(
    changes: dict[str, Any], call: AsyncMock, tmp_path: Path
) -> None:
    events = Mock()
    invocation = await _pool().catalog(str(tmp_path), None, 3, events, "worker")
    invocation.definitions[0]["parameters"].clear()
    with pytest.raises(ProviderError) as caught:
        await invocation.dispatch(_frame(**changes))
    assert _SECRET not in str(caught.value)
    assert not invocation.dispatched
    events.assert_not_called()
    call.assert_not_awaited()


@pytest.mark.parametrize("changes", [{"id": "stale"}, {"call_id": "one"}, {"round": 2}])
async def test_correlation_and_round_limit(
    changes: dict[str, Any], call: AsyncMock, tmp_path: Path
) -> None:
    invocation = await _pool().catalog(str(tmp_path), None, 1, None, "worker")
    assert await invocation.dispatch(_frame()) == "saved"
    with pytest.raises(ProviderError):
        await invocation.dispatch({**_frame(call_id="two"), **changes})
    call.assert_awaited_once_with("save", arguments={"item": 2})


async def test_alias_dispatch_and_event_redaction(call: AsyncMock, tmp_path: Path) -> None:
    events = Mock()
    invocation = await _pool(server="srv-a").catalog(str(tmp_path), None, 1, events, "worker")
    wire_name = invocation.definitions[0]["name"]
    assert wire_name.isidentifier()
    arguments = {"item": 3, "label": "ü" * 480 + _SECRET * 2}
    call.return_value = _result(_SECRET)
    scrubber = redaction.RunRedactor()
    scrubber.register([_SECRET])
    token = redaction.set_current(scrubber)
    try:
        result = await invocation.dispatch(_frame(name=wire_name, arguments=arguments))
    finally:
        redaction.reset_current(token)
    assert result == _SECRET
    call.assert_awaited_once_with("save", arguments=arguments)
    start, complete = events.call_args_list
    assert start.args[1]["tool_name"] == complete.args[1]["tool_name"] == "srv-a__save"
    assert start.args[1]["tool_call_id"] == complete.args[1]["tool_call_id"] == "one"
    assert "synthetic" not in repr(events.call_args_list)
    assert complete.args[1]["result"] == redaction.REDACTED_MARKER


@pytest.mark.parametrize("kind", ["text", "structured", "json_mirror"])
async def test_event_scrubs_full_tool_result_before_model_cap(
    kind: str, call: AsyncMock, tmp_path: Path
) -> None:
    secret = _SECRET + '"\\\n' + "雪" * 1100
    payload = {"nested": [{"label": secret}]}
    if kind == "text":
        full = "saved " + secret
        call.return_value = _result(full)
    else:
        full = json.dumps(payload, ensure_ascii=kind == "json_mirror")
        blocks = [TextContent(type="text", text=full)] if kind == "json_mirror" else []
        call.return_value = CallToolResult(content=blocks, structured_content=payload)
    pool = _pool(ToolOutputConfig(max_chars=1000, spill_to_file=True, spill_dir=str(tmp_path)))
    events = Mock()
    invocation = await pool.catalog(str(tmp_path), None, 1, events, "worker")
    scrubber = redaction.RunRedactor()
    scrubber.register([secret])
    token = redaction.set_current(scrubber)
    try:
        delivered = await invocation.dispatch(_frame())
    finally:
        redaction.reset_current(token)

    assert delivered.startswith(full[:1000] + "\n\n[output truncated:")
    _, truncation, complete = events.call_args_list
    assert Path(truncation.args[1]["spill_path"]).read_text(encoding="utf-8") == full
    assert complete.args[0] == "agent_tool_complete"
    assert _SECRET not in repr(events.call_args_list)
    preview = complete.args[1]["result"]
    if kind == "text":
        assert preview == "saved " + redaction.REDACTED_MARKER
    else:
        assert json.loads(preview) == {"nested": [{"label": redaction.REDACTED_MARKER}]}


@pytest.mark.parametrize("cancel", [False, True])
async def test_same_round_is_serial_and_cancellation_stops_queue(
    cancel: bool, call: AsyncMock, tmp_path: Path
) -> None:
    events = Mock()
    invocation = await _pool().catalog(str(tmp_path), None, 1, events, "worker")
    entered, release = asyncio.Event(), asyncio.Event()

    async def save(*args: Any, **kwargs: Any) -> CallToolResult:
        assert invocation.dispatched
        entered.set()
        await release.wait()
        return _result("saved")

    call.side_effect = save
    first = asyncio.create_task(invocation.dispatch(_frame()))
    await asyncio.wait_for(entered.wait(), 2)
    second = asyncio.create_task(invocation.dispatch(_frame(call_id="two")))
    await asyncio.sleep(0)
    assert call.await_count == 1
    if cancel:
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        with pytest.raises(ProviderError):
            await second
    else:
        release.set()
        assert await asyncio.gather(first, second) == ["saved", "saved"]
    assert call.await_count == (1 if cancel else 2)
    assert [event.args[0] for event in events.call_args_list] == [
        "agent_tool_start",
        "agent_tool_complete",
    ] * call.await_count


@pytest.mark.parametrize("failure", ["error", "timeout", "disconnect"])
async def test_mutation_with_failed_response_is_not_replayed(
    failure: str, call: AsyncMock, tmp_path: Path
) -> None:
    events = Mock()
    invocation = await _pool().catalog(str(tmp_path), None, 2, events, "worker")
    if failure == "error":
        call.return_value = _result(_SECRET, error=True)
    elif failure == "timeout":
        call.side_effect = McpTimeoutError(_SECRET, timeout_ms=5)
    else:
        call.side_effect = ConnectionError(_SECRET)
    with pytest.raises(ProviderError) as caught:
        await invocation.dispatch(_frame())
    assert not caught.value.is_retryable and caught.value.failure_kind is None
    assert invocation.dispatched
    with pytest.raises(ProviderError):
        await invocation.dispatch(_frame(call_id="two", round=2))
    call.assert_awaited_once()
    assert _SECRET not in str(caught.value) + repr(events.call_args_list)
    assert [e.args[0] for e in events.call_args_list] == ["agent_tool_start", "agent_tool_complete"]


@pytest.mark.parametrize("spill", [False, True])
async def test_only_configured_result_reaches_helper(
    spill: bool, call: AsyncMock, tmp_path: Path
) -> None:
    pool = _pool(ToolOutputConfig(max_chars=1000, spill_to_file=spill, spill_dir=str(tmp_path)))
    events = Mock()
    invocation = await pool.catalog(str(tmp_path), None, 2, events, "worker")
    text = "雪" * 1000 + "tail"
    call.return_value = _result(text)
    delivered = await invocation.dispatch(_frame())
    assert delivered.startswith("雪" * 1000 + "\n\n[output truncated:")
    assert "tail" not in delivered
    event, data = events.call_args_list[1].args
    assert event == "agent_tool_output_truncated"
    assert (data["original_chars"], data["kept_chars"]) == (1004, 1000)
    if spill:
        assert data["spill_path"] in delivered
        assert Path(data["spill_path"]).read_text(encoding="utf-8") == text
    else:
        assert data["spill_path"] is None
        assert not list(tmp_path.iterdir())
