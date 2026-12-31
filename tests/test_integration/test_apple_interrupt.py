"""Interrupt a real Apple execution after an MCP mutation, before the model replies."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from conductor.config.schema import WorkflowConfig
from conductor.engine.workflow import WorkflowEngine
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.exceptions import InterruptError
from conductor.providers.apple import AppleProvider

_SERVERS = {"local": {"command": "example", "tools": ["update"]}}


def _workflow(kind: str) -> WorkflowConfig:
    worker = {
        "name": "worker",
        "prompt": "Update.",
        "output": {"answer": {"type": "string"}},
        "retry": {"max_attempts": 3, "delay_seconds": 0},
    }
    end = [{"to": "$end"}]
    config: dict[str, Any] = {
        "workflow": {
            "name": "apple-interrupt",
            "entry_point": "worker" if kind == "single" else "group",
            "runtime": {"provider": "apple", "mcp_servers": _SERVERS},
            "input": {"items": {"type": "array", "default": ["one", "two"]}},
        },
        "tools": ["local__update"],
        "agents": [],
        "output": {"done": "ok"},
    }
    if kind == "parallel":
        config["agents"] = [worker, {**worker, "name": "queued"}]
        config["parallel"] = [{"name": "group", "agents": ["worker", "queued"], "routes": end}]
    elif kind == "for_each":
        config["for_each"] = [
            {
                "type": "for_each",
                "name": "group",
                "agent": worker,
                "source": "workflow.input.items",
                "as": "item",
                "routes": end,
            }
        ]
    else:
        config["agents"] = [{**worker, "routes": end}]
    return WorkflowConfig.model_validate(config)


@pytest.mark.parametrize("kind", ["single", "parallel", "for_each"])
async def test_pause_after_mutation_joins_work_before_disconnect(
    kind: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    interrupt = asyncio.Event()
    dashboard = SimpleNamespace(
        has_connections=lambda: True,
        disconnect_event=asyncio.Event(),
        resume_event=asyncio.Event(),
        kill_event=asyncio.Event(),
    )
    provider = AppleProvider(mcp_servers=_SERVERS)
    mutation = AsyncMock(return_value=("updated", False, False))
    tool = {
        "server": "local",
        "original_name": "update",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    }
    monkeypatch.setattr(
        provider._tools,
        "_connect",
        AsyncMock(return_value=(SimpleNamespace(call_agent_tool=mutation), [tool])),
    )
    receipts: list[str] = []
    joined = asyncio.Event()
    pending: list[asyncio.Task[Any]] = []

    async def request(kind: str, params: dict[str, Any], on_tool: Any = None) -> dict[str, Any]:
        if kind == "count_tokens":
            return {"tokens": 20}
        task = asyncio.current_task()
        assert task is not None
        pending.append(task)
        receipt = await on_tool(
            {
                "kind": "tool_call",
                "v": 1,
                "id": "request",
                "call_id": "mutation",
                "round": 1,
                "batch_size": 1,
                "name": params["tools"][0]["name"],
                "arguments": {},
            }
        )
        receipts.append(receipt)
        if len(receipts) == 1:
            engine.submit_guidance("Check the result before moving on.")
        interrupt.set()
        try:
            await asyncio.Event().wait()
            pytest.fail("The pending generation should have been cancelled")
        finally:
            await asyncio.sleep(0)
            joined.set()

    peer = SimpleNamespace(
        cwd=str(tmp_path), description={"available": True, "context_size": 4096}, request=request
    )
    monkeypatch.setattr(provider._client, "_start", AsyncMock(return_value=peer))
    events: list[str] = []
    drained_at_pause: list[bool] = []
    emitter = WorkflowEventEmitter()

    def observe(event: WorkflowEvent) -> None:
        events.append(event.type)
        if event.type == "agent_paused":
            drained_at_pause.append(joined.is_set() and all(task.done() for task in pending))
            asyncio.get_running_loop().call_soon(dashboard.disconnect_event.set)

    emitter.subscribe(observe)
    engine = WorkflowEngine(
        _workflow(kind),
        provider,
        interrupt_event=interrupt,
        web_dashboard=dashboard,  # type: ignore[arg-type]
        event_emitter=emitter,
        skip_gates=True,
    )
    try:
        with pytest.raises(InterruptError):
            await asyncio.wait_for(engine.run({}), timeout=5)
        assert drained_at_pause == [True]
        assert not provider._client._gate.locked()
        assert receipts == ["updated"]
        mutation.assert_awaited_once_with("local", "update", {})
        assert engine._guidance.pending == 1
        assert events.count("agent_tool_start") == events.count("agent_tool_complete") == 1
        assert not {"agent_retry", "agent_resumed", "agent_completed"}.intersection(events)
    finally:
        await provider.close()
