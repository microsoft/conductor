"""Checkpoint recovery remains live until managed Copilot teardown is proven."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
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
from conductor.providers.base import AgentOutput
from conductor.providers.copilot import CopilotProvider, RetryConfig
from conductor.session_resume import InvocationIdentity, ResumeRecord, invocation_scope
from tests.test_providers.copilot_session_harness import ScriptedCopilotClient


class _ManagedClient(ScriptedCopilotClient):
    def __init__(self) -> None:
        super().__init__()
        self._client = None
        self._cli_process = None
        self._start_cli_server = AsyncMock()
        self.start = AsyncMock()
        self.stop_entered = asyncio.Event()
        self.allow_stop = asyncio.Event()
        self.stop_finished = False

    async def stop(self) -> None:
        self.stop_entered.set()
        await self.allow_stop.wait()
        self.stop_finished = True


@dataclass
class _ManagedRecovery:
    provider: CopilotProvider
    workspace: ManagedWorkspaceContext
    client: _ManagedClient
    scopes: Any
    identity: InvocationIdentity
    tasks: list[asyncio.Task[AgentOutput]] = field(default_factory=list)

    def start(self) -> asyncio.Task[AgentOutput]:
        async def execute() -> AgentOutput:
            with invocation_scope(self.identity):
                return await self.provider.execute(
                    AgentDef(
                        name="worker",
                        model="gpt-5",
                        prompt="Work",
                        working_dir=str(Path(self.workspace.root) / "work"),
                        timeout_seconds=None,
                        max_session_seconds=None,
                        max_agent_iterations=None,
                    ),
                    {},
                    "TASK:managed",
                    managed_workspace=self.workspace,
                )

        task = asyncio.create_task(execute())
        self.tasks.append(task)
        return task

    def expected_record(self) -> ResumeRecord:
        return ResumeRecord(
            provider="copilot",
            identity=self.identity,
            session=self.client.creates[0][0],
            settings={
                "cwd": str(Path(self.workspace.root) / "work"),
                "model": "gpt-5",
                "reasoning_effort": None,
                "context_tier": None,
            },
        )


@pytest.fixture
async def managed_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_ManagedRecovery]:
    root = tmp_path / "workspace"
    (root / "work").mkdir(parents=True)
    client = _ManagedClient()
    monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", True)
    monkeypatch.setattr(
        "conductor.providers.copilot.RuntimeConnection",
        SimpleNamespace(for_spawned_stdio=lambda **kwargs: SimpleNamespace(path="fake-copilot")),
    )
    monkeypatch.setattr("conductor.providers.copilot.CopilotClient", lambda **kwargs: client)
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
    harness = _ManagedRecovery(
        provider=CopilotProvider(
            retry_config=RetryConfig(max_attempts=1), resolve_environment=False
        ),
        workspace=ManagedWorkspaceContext(str(root), "test-incarnation", scopes),
        client=client,
        scopes=scopes,
        identity=InvocationIdentity("managed-recovery", 1, "worker", 0),
    )
    try:
        yield harness
    finally:
        client.allow_stop.set()
        if harness.tasks:
            async with asyncio.timeout(5):
                await asyncio.gather(*harness.tasks, return_exceptions=True)


async def test_cancellation_during_client_stop_keeps_recovery_record(
    managed_recovery: _ManagedRecovery,
) -> None:
    harness = managed_recovery
    task = harness.start()
    async with asyncio.timeout(5):
        await harness.client.stop_entered.wait()
        assert harness.client.answered == [("managed", harness.client.creates[0][0])]
        assert not task.done()
        task.cancel()
        harness.client.allow_stop.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert harness.client.stop_finished
    harness.scopes.await_release.assert_awaited_once()
    assert harness.provider.get_resume_records() == [harness.expected_record()]


async def test_unconfirmed_managed_release_keeps_recovery_record(
    managed_recovery: _ManagedRecovery,
) -> None:
    harness = managed_recovery
    harness.scopes.await_release.return_value = ShutdownResult(
        "unconfirmed", ("native process release is unconfirmed",)
    )
    task = harness.start()
    async with asyncio.timeout(5):
        await harness.client.stop_entered.wait()
        harness.client.allow_stop.set()
        with pytest.raises(ProviderError, match="Managed Copilot cleanup is unconfirmed"):
            await task

    assert harness.client.stop_finished
    harness.scopes.await_release.assert_awaited_once()
    assert harness.workspace.root in harness.provider._managed_sealed_roots
    assert harness.provider.get_resume_records() == [harness.expected_record()]


async def test_success_clears_recovery_only_after_managed_release(
    managed_recovery: _ManagedRecovery,
) -> None:
    harness = managed_recovery
    task = harness.start()
    async with asyncio.timeout(5):
        await harness.client.stop_entered.wait()
        assert not task.done()
        assert harness.provider.get_resume_records() == [harness.expected_record()]
        harness.scopes.await_release.assert_not_awaited()
        harness.client.allow_stop.set()
        output = await task

    assert output.content == {"result": "done managed"}
    assert not output.partial
    assert harness.client.stop_finished
    harness.scopes.await_release.assert_awaited_once()
    assert harness.provider.get_resume_records() == []
