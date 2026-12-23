"""Copilot ``session_key`` continuity on the managed-workspace path (#665).

Each managed call owns a fresh stdio client and runtime, so every keyed resume
there is cold: the runtime has never held the session in memory and knows it
only from disk. The keyed map, the access check and the full option re-send
must work the same way as on the shared runtime.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from conductor.config.schema import AgentDef
from conductor.exceptions import ProviderError
from conductor.execution.types import (
    ManagedWorkspaceContext,
    ProcessScopeController,
    ShutdownResult,
)
from conductor.providers.copilot import (
    CopilotProvider,
    RetryConfig,
    _ManagedCopilotSession,
)
from tests.test_providers.copilot_session_harness import MetadataClient, ScriptedSession


class _Disk:
    """Session ids persisted across runtimes, as the CLI's session store is."""

    def __init__(self) -> None:
        self.sessions: set[str] = set()
        self.created = 0


class _ManagedClient(MetadataClient):
    """One managed call's client: a fresh runtime over a shared session store."""

    def __init__(self, disk: _Disk) -> None:
        super().__init__()
        self._disk = disk
        self.known = disk.sessions
        self._client = None
        self._cli_process = None
        self._start_cli_server = AsyncMock()
        self.start = AsyncMock()

    async def create_session(self, **kwargs: Any) -> Any:
        # Session ids stay unique across runtimes, as the store's are.
        self._disk.created += 1
        session_id = f"disk-{self._disk.created}"
        self.calls.append(("create", session_id, kwargs))
        session = ScriptedSession(self, session_id, kwargs.get("model"))
        self.sessions[session_id] = session
        self.known.add(session_id)
        return session

    async def stop(self) -> None:
        return None


@pytest.fixture
def managed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    root = tmp_path / "workspace"
    (root / "work").mkdir(parents=True)
    disk = _Disk()
    clients: list[_ManagedClient] = []

    def factory(**kwargs: Any) -> _ManagedClient:
        client = _ManagedClient(disk)
        clients.append(client)
        return client

    monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", True)
    monkeypatch.setattr(
        "conductor.providers.copilot.RuntimeConnection",
        SimpleNamespace(for_spawned_stdio=lambda **kwargs: SimpleNamespace(path="fake-copilot")),
    )
    monkeypatch.setattr("conductor.providers.copilot.CopilotClient", factory)
    scopes = MagicMock(spec=ProcessScopeController)
    scopes.owners = MagicMock()
    scopes.owners.mutations_allowed.return_value = True
    scopes.proofs = ()
    registered: dict[str, list[asyncio.Future[Any]]] = {}

    def register(invocation_id: str, owner: asyncio.Future[Any]) -> None:
        registered.setdefault(invocation_id, []).append(owner)

    async def observe(invocation_id: str, owner: asyncio.Future[Any]) -> bool:
        await asyncio.gather(*registered[invocation_id])
        return True

    async def wrap_stdio(invocation_id: str, launch: Any) -> Any:
        return launch

    scopes.owners.register.side_effect = register
    scopes.owners.observe = AsyncMock(side_effect=observe)
    scopes.wrap_stdio = AsyncMock(side_effect=wrap_stdio)
    scopes.await_release = AsyncMock(return_value=ShutdownResult("released"))
    provider = CopilotProvider(retry_config=RetryConfig(max_attempts=1), resolve_environment=False)
    workspace = ManagedWorkspaceContext(str(root), "test-incarnation", scopes)
    return SimpleNamespace(
        provider=provider, workspace=workspace, clients=clients, disk=disk, root=root
    )


async def _run(managed: Any, name: str, **fields: Any) -> Any:
    fields.setdefault("model", "gpt-5")
    agent = AgentDef(
        name=name,
        prompt=f"TASK:{name}",
        session_key="investigation",
        working_dir=str(managed.root / "work"),
        **fields,
    )
    return await managed.provider.execute(
        agent, {}, agent.prompt, tools=agent.tools, managed_workspace=managed.workspace
    )


async def test_keyed_executions_resume_cold_on_a_fresh_runtime(managed: Any) -> None:
    await _run(managed, "plan")
    await _run(managed, "build", model="claude-sonnet-4.5")

    first, second = managed.clients
    assert [sid for sid, _ in first.creates] == ["disk-1"]
    assert second.creates == []
    assert [sid for sid, options in second.resumes] == ["disk-1"]
    _, options = second.resumes[0]
    assert options["model"] == "claude-sonnet-4.5"
    assert options["events"]["streaming"] is True
    assert options["mcp"]["servers"] == {}
    assert second.metadata_calls == ["disk-1"]


async def test_a_session_missing_from_disk_starts_fresh(managed: Any) -> None:
    await _run(managed, "plan")
    managed.disk.sessions.clear()

    await _run(managed, "build")

    second = managed.clients[1]
    assert second.resumes == []
    assert [sid for sid, _ in second.creates] == ["disk-2"]


async def test_different_access_is_refused_before_a_runtime_resumes(managed: Any) -> None:
    await _run(managed, "plan", tools=[])

    with pytest.raises(ProviderError, match="session_key"):
        await _run(managed, "build", tools=["bash"])

    assert all(client.resumes == [] for client in managed.clients)


async def test_the_slot_stays_held_until_the_runtime_is_torn_down(
    managed: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first runtime still owns the session until its teardown ends."""
    stopping = asyncio.Event()
    stopped = asyncio.Event()

    async def slow_stop(self: _ManagedClient) -> None:
        stopping.set()
        await stopped.wait()

    monkeypatch.setattr(_ManagedClient, "stop", slow_stop)
    first = asyncio.create_task(_run(managed, "plan"))
    await stopping.wait()

    # Bounded: an execution let through would wait for a teardown of its own.
    second = asyncio.create_task(_run(managed, "build"))
    await asyncio.wait({second}, timeout=1)
    stopped.set()
    await first
    with pytest.raises(ProviderError, match="still running"):
        await second

    await _run(managed, "build")
    assert [sid for sid, _ in managed.clients[-1].resumes] == ["disk-1"]


async def test_the_slot_is_held_during_a_managed_followup(managed: Any) -> None:
    await _run(managed, "plan")
    handle = _ManagedCopilotSession(
        managed.workspace.root,
        managed.workspace.incarnation,
        "disk-1",
        str(managed.root / "work"),
        {},
    )
    release = asyncio.Event()
    started = asyncio.Event()

    async def resume_session(self: _ManagedClient, session_id: str, **kwargs: Any) -> Any:
        started.set()
        await release.wait()
        return await MetadataClient.resume_session(self, session_id, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_ManagedClient, "resume_session", resume_session)
        followup = asyncio.create_task(
            managed.provider.send_followup(
                handle, "TASK:guidance", managed_workspace=managed.workspace
            )
        )
        await started.wait()
        try:
            with pytest.raises(ProviderError, match="still running"):
                await asyncio.wait_for(_run(managed, "build"), timeout=5)
        finally:
            release.set()
            await followup

    await _run(managed, "build")
