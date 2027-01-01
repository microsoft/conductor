"""Ordered release of failed and unpublished lease resources."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from conductor.config.environment import builtin_local_environment
from conductor.engine.execution_resolution import ExecutionResolverSession
from conductor.engine.mcp_entry import McpStepEntry
from conductor.engine.workspace_claim import WorkspaceClaim
from conductor.execution.docker import DockerRunnerBackend
from conductor.execution.kubernetes_client import Forbidden
from conductor.execution.types import McpServerSpec, RunSpec
from conductor.mcp.manager import MCPManager
from tests.test_execution.test_docker_agent_realm import _bundle, _rows, _spec
from tests.test_execution.test_workspace_session import _kubernetes_session


async def test_kubernetes_completed_sweep_failure_is_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: a completed failing sweep must not be mistaken for successful cleanup.
    session, cluster, run = _kubernetes_session(tmp_path, monkeypatch)
    await session.ensure_backends(["kubernetes"])
    await session.prepare_leases(run, claim_active=True)
    lease = session.leases["kubernetes"]
    session.register_resource(lease, AsyncMock(return_value=None), lease=lease)
    cluster.errors["list"] = Forbidden()
    await session.finalize_leases("succeeded")
    await session.finalize_leases("failed")
    session._lease_generation.handoff(WorkspaceClaim.release)
    assert session.cleanup_uncertain
    assert cluster.log.count(("list", "")) == 1 and not cluster.deletes
    assert cluster.closed.is_set() and len(cluster.objects) == 1


@pytest.mark.parametrize("mode", ["error", "late", "deadline", "success", "retain"])
async def test_docker_partial_shutdown(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    mcp_spec: McpServerSpec,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    mode: str,
) -> None:
    # Requirement: a blocked or failed SDK close cannot strand a runner or authorize a sweep.
    backend, log, store = fake_realm
    session = ExecutionResolverSession(builtin_local_environment())
    session.backends["docker"] = backend
    await session.prepare_leases(RunSpec("partial", bundle=_bundle(tmp_path)))
    lease = session.leases["docker"]
    await backend.run_agent(_spec(), lease)
    (runner,) = json.loads(store.read_text())["containers"].values()
    closing, release, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def close(*, strict: bool) -> None:
        assert strict
        closing.set()
        await release.wait()
        if mode == "error":
            raise RuntimeError("SDK close failed")

    manager = AsyncMock(spec=MCPManager)
    manager.close.side_effect = close
    entry = McpStepEntry(manager)
    session.register_resource(entry, lambda: entry.aclose(session.cleanup_deadline), lease=lease)
    target = await entry.allocate(lambda: backend.open_mcp_stdio(mcp_spec, lease))
    original = backend._run_docker

    async def observe(argv: Sequence[str], *, timeout: float = 300) -> tuple[int, str, str]:
        result = await original(argv, timeout=timeout)
        if tuple(argv) == ("rm", "-f", runner["Id"]):
            stopped.set()
        return result

    monkeypatch.setattr(backend, "_run_docker", observe)
    if mode == "deadline":
        # Requirement: timely releases followed by a missed sweep warrant a lease warning only.
        finish = session._finish_lease_releases

        async def resume_after_deadline(attempts: set[asyncio.Future[None]]) -> None:
            await asyncio.gather(*attempts)
            session.cleanup_deadline = asyncio.get_running_loop().time()
            await finish(attempts)

        monkeypatch.setattr(session, "_finish_lease_releases", resume_after_deadline)

    before = len(_rows(log))
    root = asyncio.create_task(session.finalize_leases("succeeded", retain=mode == "retain"))
    try:
        await asyncio.wait_for(closing.wait(), 5)
        if mode != "error":
            await asyncio.wait_for(stopped.wait(), 5)
            assert set(json.loads(store.read_text())["containers"]) == {target.identity}
        if mode == "late":
            loop = asyncio.get_running_loop()
            clock = loop.time
            monkeypatch.setattr(loop, "time", lambda: clock() + 31)
            await asyncio.wait_for(asyncio.shield(root), 5)
            assert session.cleanup_uncertain
    finally:
        release.set()
        async with asyncio.timeout(10):
            await root
            assert entry._cleanup is not None
            await entry._cleanup
            await asyncio.gather(*session._resource_tasks)
    commands = [row["argv"] for row in _rows(log)[before:]]
    state = json.loads(store.read_text())
    assert stopped.is_set() and not state["containers"]
    assert ["rm", "-f", target.args[-1]] in commands
    assert session.cleanup_uncertain is (mode in {"late", "error"})
    assert sum(cmd[0] == "ps" for cmd in commands) == int(mode in {"success", "retain"})
    assert bool(state["volumes"]) is (mode != "success")
    assert not backend._lease_states
    warnings = [
        record.message
        for record in caplog.records
        if record.levelname == "WARNING" and "Docker cleanup deadline" in record.message
    ]
    if mode == "deadline":
        assert not any(cmd[:2] == ["volume", "rm"] for cmd in commands)
        assert len(warnings) == 1
        assert lease.lease_id in warnings[0] and "sweep" in warnings[0]
    else:
        assert not warnings


async def test_failed_release_refuses_workspace_disposal(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    mcp_run: RunSpec,
    mcp_spec: McpServerSpec,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Requirement: a failed release is not a clean shutdown and cannot authorize a sweep.
    backend, log, store = fake_realm
    session = ExecutionResolverSession(builtin_local_environment())
    session.backends["docker"] = backend
    await session.prepare_leases(mcp_run)
    lease = session.leases["docker"]
    target = await backend.open_mcp_stdio(mcp_spec, lease)
    session.register_resource(target, target.aclose, lease=lease)
    original = backend._run_docker
    attempted = []

    async def refuse(argv, **kwargs):
        attempted.append(tuple(argv))
        if argv[0] == "rm":
            return 1, "", "error: no such container: PRIVATE_OTHER_REFERENCE"
        return await original(argv, **kwargs)

    monkeypatch.setattr(backend, "_run_docker", refuse)
    before = len(log.read_text().splitlines())

    await session.finalize_leases("failed")

    assert session.quarantined
    assert attempted == [("rm", "-f", target.args[-1])]
    assert len(log.read_text().splitlines()) == before
    assert "PRIVATE_OTHER_REFERENCE" not in caplog.text
    state = json.loads(store.read_text())
    assert state["containers"][target.identity]["Id"] == target.args[-1]
    assert f"conductor-ws-{lease.lease_id}" in state["volumes"]


async def test_late_lease_owners_cannot_dispose_after_original_root_deadline(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    mcp_run: RunSpec,
    mcp_spec: McpServerSpec,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requirement: independent leases start together; even a successful late release cannot sweep.
    backend, _, store = fake_realm
    session = ExecutionResolverSession(builtin_local_environment())
    session.backends["docker"] = backend
    await session.prepare_leases(mcp_run)
    docker_lease = session.leases["docker"]
    target = await backend.open_mcp_stdio(mcp_spec, docker_lease)
    volume = f"conductor-ws-{docker_lease.lease_id}"
    release = asyncio.Event()
    started = [asyncio.Event() for _ in session.leases]

    async def close(ready: asyncio.Event, docker: bool) -> None:
        ready.set()
        await release.wait()
        if docker:
            await target.aclose()

    for lease, ready in zip(session.leases.values(), started, strict=True):
        session.register_resource(ready, partial(close, ready, lease == docker_lease), lease=lease)

    root = asyncio.create_task(session.finalize_leases("succeeded"))
    try:
        await asyncio.wait_for(asyncio.gather(*(ready.wait() for ready in started)), 3)
        deadline = session.cleanup_deadline
        assert deadline is not None
        loop = asyncio.get_running_loop()
        clock = loop.time
        monkeypatch.setattr(loop, "time", lambda: clock() + 31)
        await asyncio.wait_for(session.finalize_leases("cancelled", retain=True), 3)
        assert session.cleanup_deadline == deadline
        assert session.quarantined
    finally:
        release.set()
        await root
        await asyncio.gather(*session._resource_tasks)

    state = json.loads(store.read_text())
    assert not state["containers"]
    assert volume in state["volumes"]
