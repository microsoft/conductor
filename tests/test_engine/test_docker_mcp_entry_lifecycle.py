"""Cancellation, cleanup proof and child ownership of direct Docker MCP entries."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from conductor.config.schema import MCPStepDef, RouteDef
from conductor.engine.mcp_entry import McpStepEntry
from conductor.engine.workflow import WorkflowEngine
from conductor.events import WorkflowEvent
from conductor.exceptions import ExecutionError
from conductor.execution.errors import ExecutionSpecError
from conductor.execution.types import McpServerSpec, McpStdioTarget, WorkspaceLease
from tests.test_engine.mcp_placement import placement_config, placement_engine
from tests.test_mcp.fixtures.docker_realm import _Realm, create_realm


@pytest.fixture
def realm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Realm:
    return create_realm(tmp_path, monkeypatch)


@pytest.mark.parametrize("phase", ["eviction", "startup", "transport"])
async def test_cancel_during_release_stops_dispatch(
    phase: str, realm: _Realm, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: cancellation during cleanup wins over either failure; no retry or mcp_failed.
    monkeypatch.setattr("conductor.engine.workflow._MCP_STEP_POOL_MAX", 1)
    config = placement_config(cwd="{{ cwd }}", failure="none" if phase == "eviction" else phase)
    async with placement_engine(config, realm) as engine:
        entered, release = asyncio.Event(), asyncio.Event()
        allocate = realm.backend.open_mcp_stdio

        async def gated_target(spec: McpServerSpec, lease: WorkspaceLease) -> McpStdioTarget:
            target = await allocate(spec, lease)

            async def close() -> None:
                await target.aclose()
                entered.set()
                await release.wait()
                if phase == "eviction":
                    raise ExecutionSpecError("target release unconfirmed")

            return replace(target, aclose=close)

        monkeypatch.setattr(realm.backend, "open_mcp_stdio", gated_target)
        events: list[WorkflowEvent] = []
        assert engine._event_emitter is not None
        engine._event_emitter.subscribe(events.append)
        step = config.agents[0]
        assert isinstance(step, MCPStepDef)
        if phase == "eviction":
            await engine._run_mcp_step(step, {"cwd": "first"})
        async with asyncio.TaskGroup() as tasks:
            call = tasks.create_task(engine._run_mcp_step(step, {"cwd": "next"}))
            try:
                await asyncio.wait_for(entered.wait(), timeout=15)
            finally:
                call.cancel()
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await call
        assert "mcp_failed" not in [event.type for event in events]
        assert not engine._mcp_step_managers and engine._mcp_step_pending == 0
        assert len(list(realm.root.glob("*.launcher.json"))) == 1
        await engine._execution_session.finalize_leases("cancelled")
        assert engine._execution_session.cleanup_uncertain is (phase == "eviction")


@pytest.mark.parametrize("overdue", [False, True])
async def test_original_deadline_uses_owner_completion_not_waiter_observation(
    overdue: bool, realm: _Realm, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: only an on-time close is proof, even if both waiters observe it much later.
    loop = asyncio.get_running_loop()
    clock = loop.time
    offset = 0
    monkeypatch.setattr(loop, "time", lambda: clock() + offset)

    def advance() -> None:
        nonlocal offset
        offset = 60

    async with placement_engine(placement_config(), realm) as engine:
        session = engine._execution_session
        await engine._get_mcp_step_manager("srv", None, step_key="call")
        (entry,) = engine._mcp_step_managers.values()
        assert isinstance(entry, McpStepEntry)
        target = entry.target
        assert target is not None

        async def close() -> None:
            await target.aclose()
            if overdue:
                advance()
            else:
                loop.call_soon(advance)

        entry.target = replace(target, aclose=close)
        deadline = loop.time() + 30
        entry.seal(deadline)
        if overdue:
            with pytest.raises(ExecutionSpecError):
                await entry.aclose(deadline + 100)
        else:
            await entry.aclose(deadline + 100)
        assert entry.cleanup_unconfirmed is overdue
        await session.finalize_leases("succeeded")
        assert session.cleanup_deadline is not None and session.cleanup_deadline > deadline
        volumes = json.loads((realm.root / "state.json").read_text())["volumes"]
        assert bool(volumes) is overdue
        assert session.cleanup_uncertain is overdue


@pytest.mark.parametrize("cancel", [False, True])
async def test_child_releases_share_one_deadline_and_drain_before_return(cancel: bool) -> None:
    # Requirement: a slow child entry cannot prevent another release from starting.
    config = placement_config()
    config.for_each = []
    config.workflow.entry_point = "call"
    child = WorkflowEngine(config, _subworkflow_depth=1)
    child._execution_session.root_task = asyncio.current_task()
    started = [asyncio.Event(), asyncio.Event()]
    release = asyncio.Event()
    entries = []
    for index, event in enumerate(started):

        async def close(*, strict: bool, entered: asyncio.Event = event) -> None:
            assert strict
            entered.set()
            await release.wait()

        manager = MagicMock()
        manager.close = AsyncMock(side_effect=close)
        entry = McpStepEntry(manager)
        entries.append(entry)
        child._mcp_step_managers[("srv", str(index))] = entry

    local = MagicMock()
    local.close = AsyncMock()
    child._mcp_step_managers[("local", "/tmp")] = local
    async with asyncio.TaskGroup() as tasks:
        closing = tasks.create_task(child._close_mcp_step_managers())
        try:
            await asyncio.wait_for(asyncio.gather(*(event.wait() for event in started)), timeout=5)
            assert not closing.done()
            assert entries[0].deadline is not None and entries[0].deadline == entries[1].deadline
            if cancel:
                closing.cancel()
        finally:
            release.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await closing
    local.close.assert_awaited_once()
    assert not any(entry.cleanup_unconfirmed for entry in entries)


@pytest.mark.parametrize("managed", [False, True])
async def test_sequential_children_release_peers_without_finalizing_root(
    managed: bool, realm: _Realm, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: run and resume close each child's peer, not its shared lease or a root peer.
    from conductor.engine.workspace_claim import acquire_workspace_claim

    config = placement_config()
    config.workflow.entry_point = "call"
    step = config.agents[0]
    assert isinstance(step, MCPStepDef)
    step.routes = [RouteDef(to="$end")]
    async with placement_engine(config, realm) as root:
        session = root._execution_session
        session.root_task = asyncio.current_task()
        monkeypatch.setenv("CONDUCTOR_HOME", str(realm.root / "home"))
        claim = acquire_workspace_claim(realm.run.run_id) if managed else None
        try:
            if claim is not None:
                session._claim_active = True
                session._local_consumer = True
                session._root_run_spec = replace(realm.run, workspace_persistence="on-failure")
                await session.ensure_backends(["local"])
            assert session.managed is managed
            await root._run_mcp_step(step, {})
            (root_receipt,) = realm.root.glob("*.launcher.json")
            for resume in (False, True):
                child = WorkflowEngine(config, _execution_session=session, _subworkflow_depth=1)
                if resume:
                    await child.resume("call")
                else:
                    await child.run({})
                children = set(realm.root.glob("*.launcher.json")) - {root_receipt}
                assert len(children) == (2 if resume else 1)
                assert all(json.loads(path.read_text())["joined"] for path in children)
                assert not json.loads(root_receipt.read_text())["joined"]
                state = json.loads((realm.root / "state.json").read_text())
                root_container = root_receipt.name.removesuffix(".launcher.json")
                assert set(state["containers"]) == {root_container}
                assert not session.sealed
            await session.finalize_leases("succeeded")
            assert json.loads(root_receipt.read_text())["joined"]
            assert not session.cleanup_uncertain
        finally:
            await session.finalize_leases("failed")
            if claim is not None:
                claim.release()


async def test_server_error_then_eof_replaces_peer_only_on_next_step(
    realm: _Realm, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: a server reply remains final; observed EOF retires its peer on next lookup.
    config = placement_config(failure="diagnostic-stderr-call")
    async with placement_engine(config, realm) as engine:
        old = await engine._get_mcp_step_manager("srv", None, step_key="call")
        events: list[WorkflowEvent] = []
        assert engine._event_emitter is not None
        engine._event_emitter.subscribe(events.append)
        step, following = config.agents
        assert isinstance(step, MCPStepDef) and isinstance(following, MCPStepDef)
        with pytest.raises(ExecutionError):
            await engine._run_mcp_step(step, {})
        assert [e.data["error_type"] for e in events if e.type == "mcp_failed"] == ["McpError"]
        (first_receipt,) = realm.root.glob("*.launcher.json")
        assert not json.loads(first_receipt.read_text())["joined"]

        # The manager's SDK tests cover EOF detection. Supply that observation
        # at its public boundary; the pool must not spend the next call discovering it.
        monkeypatch.setattr(old, "transport_closed", lambda name: name == "srv")
        config.workflow.runtime.mcp_servers["srv"].env["PEER_FAILURE"] = "none"
        result = await engine._run_mcp_step(following, {})
        assert result["is_error"] is False
        assert json.loads(first_receipt.read_text())["joined"]
        assert len(list(realm.root.glob("*.launcher.json"))) == 2
