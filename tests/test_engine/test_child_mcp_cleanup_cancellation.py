"""Cancellation at the child pool boundary with real SDK peers."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest

from conductor.config.schema import MCPStepDef, RouteDef
from conductor.engine.mcp_entry import McpStepEntry
from conductor.engine.workflow import WorkflowEngine
from tests.test_engine.mcp_placement import placement_config, placement_engine
from tests.test_mcp.fixtures.docker_realm import create_realm


@pytest.mark.parametrize("window", ["detached", "staggered"])
async def test_cancelled_child_observes_both_peer_releases(
    window: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: neither peer may remain live when the child's cancellation reaches its caller.
    realm = create_realm(tmp_path, monkeypatch)
    config = placement_config()
    config.workflow.entry_point = "call"
    step = config.agents[0]
    assert isinstance(step, MCPStepDef)
    step.routes = [RouteDef(to="$end")]
    async with placement_engine(config, realm) as root:
        session = root._execution_session
        session.root_task = asyncio.current_task()
        child = WorkflowEngine(config, _execution_session=session, _subworkflow_depth=1)
        fast = await child._get_mcp_step_manager("srv", None, step_key="call")
        (fast_entry,) = child._mcp_step_managers.values()
        assert isinstance(fast_entry, McpStepEntry)
        target = fast_entry.target
        assert target is not None
        slow = await child._get_mcp_step_manager("srv", "other", step_key="call")
        loop = asyncio.get_running_loop()
        closing = child._close_mcp_step_managers
        slow_entered = asyncio.Event()
        fast_released = asyncio.Event()
        slow_close = slow.close

        async def release_fast() -> None:
            await target.aclose()
            fast_released.set()

        async def close_slow(*, strict: bool) -> None:
            # Keep the slow SDK peer connected until the first container is gone.
            slow_entered.set()
            await fast_released.wait()
            await slow_close(strict=strict)

        fast_entry.target = replace(target, aclose=release_fast)
        monkeypatch.setattr(slow, "close", close_slow)

        async def cancel_at_detach() -> None:
            # This callback runs at the first suspension after the pool is detached.
            loop.call_soon(run.cancel, "stop child")
            await closing()

        if window == "detached":
            monkeypatch.setattr(child, "_close_mcp_step_managers", cancel_at_detach)
        else:
            fast_close = fast.close

            async def close_fast(*, strict: bool) -> None:
                await slow_entered.wait()
                run.cancel("stop child")
                loop.call_soon(run.cancel, "stop again")
                await fast_close(strict=strict)

            monkeypatch.setattr(fast, "close", close_fast)

        run = asyncio.create_task(child.run({}))
        try:
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await run
            assert not child._mcp_step_managers
            state = json.loads((realm.root / "state.json").read_text())
            assert state["containers"] == {}
            assert state["volumes"] and not session.sealed
            assert cancelled.value.args == ("stop child",)
        finally:
            # Root callbacks must also be able to drain if the child regression recurs.
            fast_released.set()
