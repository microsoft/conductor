"""Tests for the provider generation-reset contract used by continue-as-new."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from conductor.config.schema import (
    AgentDef,
    ProviderSettings,
    RuntimeConfig,
    WorkflowConfig,
    WorkflowDef,
)
from conductor.exceptions import ProviderError
from conductor.mcp.manager import MCPManager
from conductor.providers.base import AgentOutput, AgentProvider
from conductor.providers.capabilities import generation_reset_supported, get_capabilities
from conductor.providers.claude import ClaudeProvider
from conductor.providers.claude_agent_sdk import ClaudeAgentSdkProvider
from conductor.providers.copilot import CopilotProvider
from conductor.providers.openai import OpenAIProvider
from conductor.providers.registry import ProviderRegistry


class _Provider(AgentProvider, abstract=True):
    CAPABILITIES = get_capabilities("claude")

    def __init__(self, failure: Exception | None = None) -> None:
        self.failure = failure
        self.resets = 0
        self.closed = False
        self.resume_ids: dict[str, str] | None = None
        self.resume_cwds: dict[str, str] | None = None

    async def execute(self, *args: Any, **kwargs: Any) -> AgentOutput:
        return AgentOutput(content={}, raw_response="")

    async def validate_connection(self) -> bool:
        return True

    async def close(self) -> None:
        self.closed = True

    async def reset_for_generation(self) -> None:
        self.resets += 1
        if self.failure is not None:
            raise self.failure

    def set_resume_session_ids(self, ids: dict[str, str]) -> None:
        self.resume_ids = dict(ids)

    def set_resume_session_cwds(self, cwds: dict[str, str]) -> None:
        self.resume_cwds = dict(cwds)


class _Unsupported(AgentProvider, abstract=True):
    async def execute(self, *args: Any, **kwargs: Any) -> AgentOutput:
        return AgentOutput(content={}, raw_response="")

    async def validate_connection(self) -> bool:
        return True

    async def close(self) -> None:
        pass


def _config(provider: str | ProviderSettings = "copilot") -> WorkflowConfig:
    settings = (
        ProviderSettings.model_validate({"name": provider})
        if isinstance(provider, str)
        else provider
    )
    return WorkflowConfig(
        workflow=WorkflowDef(name="wf", entry_point="a", runtime=RuntimeConfig(provider=settings)),
        agents=[AgentDef(name="a", prompt="p")],
        output={"result": "x"},
    )


class _MCPTransport:
    def __init__(self) -> None:
        self.exit_started = asyncio.Event()
        self.exit_blocker = asyncio.Event()
        self.exit_blocker.set()
        self.exit_error: Exception | None = None
        self.exit_finished = False

    @asynccontextmanager
    async def stdio(self) -> AsyncIterator[tuple[_MCPTransport, _MCPTransport]]:
        try:
            yield self, self
        finally:
            self.exit_started.set()
            await self.exit_blocker.wait()
            self.exit_finished = True
            if self.exit_error is not None:
                raise self.exit_error

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncMock]:
        session = AsyncMock()
        session.list_tools.return_value = MagicMock(tools=[])
        yield session


@pytest.fixture
def mcp_transports(monkeypatch: pytest.MonkeyPatch) -> dict[str, _MCPTransport]:
    transports = {name: _MCPTransport() for name in ("bad", "good", "last")}
    monkeypatch.setattr(
        "conductor.mcp.manager.stdio_client", lambda params: transports[params.command].stdio()
    )
    monkeypatch.setattr("conductor.mcp.manager.ClientSession", lambda read, write: read.session())
    return transports


@pytest.fixture
def owner_waits(monkeypatch: pytest.MonkeyPatch) -> asyncio.Queue[None]:
    original_wait = asyncio.wait
    entries: asyncio.Queue[None] = asyncio.Queue()

    async def observed_wait(
        tasks: Iterable[asyncio.Task[None]], *, timeout: float | None = None
    ) -> tuple[set[asyncio.Task[None]], set[asyncio.Task[None]]]:
        entries.put_nowait(None)
        return await original_wait(tasks, timeout=timeout)

    monkeypatch.setattr("conductor.mcp.manager.asyncio.wait", observed_wait)
    return entries


async def test_base_provider_refuses_reset_with_its_refusal() -> None:
    provider = _Unsupported()
    refusal = provider.generation_reset_refusal()
    assert refusal is not None and "_Unsupported" in refusal
    with pytest.raises(ProviderError) as caught:
        await provider.reset_for_generation()
    assert str(caught.value).startswith(refusal)
    assert caught.value.is_retryable is False


def test_registered_provider_refusal_uses_yaml_name() -> None:
    from conductor.providers.aca import AcaRuntimeProvider

    aca = object.__new__(AcaRuntimeProvider)
    assert aca.generation_reset_refusal() == (
        "provider 'aca' does not support continue-as-new generation reset"
    )


def test_capability_declarations() -> None:
    for name in (
        "copilot",
        "claude",
        "openai",
        "claude-agent-sdk",
        "hermes",
        "apple",
        "cursor",
        "antigravity",
    ):
        assert get_capabilities(name).generation_reset is True
    assert get_capabilities("aca").generation_reset is False


@pytest.mark.parametrize("reset", [True, False])
async def test_apple_attempts_both_owners_on_shutdown_failure(reset: bool) -> None:
    from conductor.providers.apple import AppleProvider

    provider = AppleProvider()
    helper = AsyncMock(side_effect=ProviderError("helper did not stop"))
    tools = AsyncMock(side_effect=ProviderError("manager did not stop"))
    with (
        patch.object(provider._client, "reset" if reset else "close", helper),
        patch.object(provider._tools, "close", tools),
        pytest.raises(ProviderError, match="helper did not stop") as caught,
    ):
        await (provider.reset_for_generation() if reset else provider.close())
    helper.assert_awaited_once_with()
    tools.assert_awaited_once_with()
    assert "MCP shutdown also failed" in caught.value.__notes__[0]


async def test_apple_mcp_failure_blocks_new_generation() -> None:
    from conductor.providers.apple import AppleProvider

    provider = AppleProvider()
    with (
        patch.object(provider._tools, "close", side_effect=ProviderError("MCP still active")),
        pytest.raises(ProviderError, match="MCP still active"),
    ):
        await provider.reset_for_generation()


def test_copilot_external_runtime_is_not_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_URL", raising=False)
    assert generation_reset_supported("copilot", None)
    external = ProviderSettings(name="copilot", runtime_url="localhost:4321")
    assert not generation_reset_supported("copilot", external)
    assert not generation_reset_supported("aca", None)
    monkeypatch.setenv("COPILOT_PROVIDER_RUNTIME_URL", "localhost:4321")
    assert not generation_reset_supported("copilot", None)
    assert not ProviderRegistry(_config()).supports_generation_reset("copilot")
    assert generation_reset_supported("copilot", None, resolve_environment=False)


def _recovery_record(provider: str, session: str, iteration: int = 0) -> Any:
    from conductor.session_resume import InvocationIdentity, ResumeRecord

    identity = InvocationIdentity(workflow="wf", generation=1, step="a", iteration=iteration)
    return ResumeRecord(provider, identity, session, {"model": None})


class TestRegistry:
    async def test_clears_dormant_seeds_without_instantiating(self) -> None:
        registry = ProviderRegistry(_config())
        registry.set_resume_session_ids({"a": "old-session"})
        registry.set_resume_session_cwds({"a": "/old"})
        registry.restore_resume_records([_recovery_record("copilot", "old-session")])
        with patch("conductor.providers.registry.create_provider") as create:
            await registry.reset_for_generation()
        create.assert_not_called()
        assert registry.get_active_providers() == {}
        assert registry.pending_resume_records() == []

        fresh = _Provider()
        with patch("conductor.providers.registry.create_provider", return_value=fresh):
            await registry.get_provider(AgentDef(name="a", prompt="p"))
        assert fresh.resume_ids is None and fresh.resume_cwds is None

    async def test_resets_every_active_provider_and_raises_first_failure(self) -> None:
        registry = ProviderRegistry(_config())
        first, second, ok = (
            _Provider(RuntimeError("first")),
            _Provider(ProviderError("second")),
            _Provider(),
        )
        registry._providers["copilot"] = first
        registry._providers["claude"] = second
        registry._providers["openai"] = ok
        with pytest.raises(RuntimeError, match="first") as caught:
            await registry.reset_for_generation()
        assert (first.resets, second.resets, ok.resets) == (1, 1, 1)
        notes = "\n".join(caught.value.__notes__)
        assert "'copilot'" in notes and "'claude'" in notes and "second" in notes
        assert not any(provider.closed for provider in (first, second, ok))
        assert len(registry.get_active_providers()) == 3

    def test_refusals_cover_active_providers_only(self) -> None:
        registry = ProviderRegistry(_config())
        assert registry.generation_reset_refusals() == {}
        injected = CopilotProvider()
        injected._client = MagicMock()
        registry._providers["claude"] = _Provider()
        registry._providers["copilot"] = injected
        refusals = registry.generation_reset_refusals()
        assert set(refusals) == {"copilot"} and "injected" in refusals["copilot"]
        assert not registry.supports_generation_reset("copilot")
        assert registry.supports_generation_reset("claude")

    async def test_shared_instance_reset_once_and_unsupported_refused(self) -> None:
        registry = ProviderRegistry(_config())
        shared = _Provider()
        registry._providers["copilot"] = shared
        registry._providers["claude"] = shared
        await registry.reset_for_generation()
        assert shared.resets == 1

        registry._providers["aca"] = _Unsupported()
        with pytest.raises(ProviderError, match="does not support continue-as-new"):
            await registry.reset_for_generation()
        assert not registry.supports_generation_reset("aca")


class TestCopilot:
    @pytest.fixture(autouse=True)
    def _spawned(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_URL", raising=False)

    @staticmethod
    def _populate(provider: CopilotProvider) -> None:
        provider._call_history.append({"agent_name": "a"})
        provider._retry_history.append({"attempt": 1})
        provider._session_ids["a"] = "s1"
        provider._resume_session_ids["a"] = "s0"
        provider._session_cwds["a"] = "/w"
        provider._resume_session_cwds["a"] = "/w"
        provider._fusion_session_ids.add("s1")
        provider._interrupted_session = MagicMock()
        provider.restore_resume_records([_recovery_record("copilot", "s0")])
        provider._recovery.track(_recovery_record("copilot", "s1", iteration=1))

    @staticmethod
    def _assert_cleared(provider: CopilotProvider) -> None:
        assert provider.get_call_history() == [] and provider.get_retry_history() == []
        assert provider._session_ids == {} and provider._resume_session_ids == {}
        assert provider._session_cwds == {} and provider._resume_session_cwds == {}
        assert provider._fusion_session_ids == set()
        assert provider._interrupted_session is None
        assert provider.get_resume_records() == []

    async def test_mock_handler_reset_keeps_handler(self) -> None:
        provider = CopilotProvider(mock_handler=lambda agent, prompt, ctx: {"result": "ok"})
        assert provider.generation_reset_refusal() is None
        self._populate(provider)
        await provider.reset_for_generation()
        self._assert_cleared(provider)
        output = await provider.execute(AgentDef(name="a", prompt="p"), {}, "p")
        assert output.content == {"result": "ok"}

    async def test_owned_runtime_is_stopped_and_restarted_lazily(self) -> None:
        provider = CopilotProvider()
        old = MagicMock(stop=AsyncMock())
        provider._client = provider._owned_legacy_client = old
        provider._started = True
        provider._consecutive_runtime_restarts = 2
        assert provider.generation_reset_refusal() is None
        self._populate(provider)

        await provider.reset_for_generation()

        old.stop.assert_awaited_once()
        self._assert_cleared(provider)
        assert provider._client is None and not provider._started
        assert provider._consecutive_runtime_restarts == 0

        new = MagicMock()
        with (
            patch.object(provider, "_build_client", return_value=new) as build,
            patch("conductor.providers.copilot._start_sdk_client", AsyncMock()) as start,
            patch.object(provider, "_fix_pipe_blocking_mode"),
        ):
            await provider._ensure_client_started()
        build.assert_called_once()
        start.assert_awaited_once_with(new)
        assert provider._client is new and provider._started

    async def test_stop_failure_raises_and_keeps_client(self) -> None:
        provider = CopilotProvider()
        client = MagicMock(stop=AsyncMock(side_effect=RuntimeError("child survived")))
        provider._client = provider._owned_legacy_client = client
        provider._started = True
        self._populate(provider)
        with pytest.raises(ProviderError, match="child survived") as caught:
            await provider.reset_for_generation()
        assert caught.value.is_retryable is False
        assert provider._client is client and provider._started
        self._assert_cleared(provider)

    async def test_injected_client_is_refused(self) -> None:
        provider = CopilotProvider()
        injected = MagicMock(stop=AsyncMock())
        provider._client = injected
        provider._started = True
        provider._session_ids["a"] = "s1"
        refusal = provider.generation_reset_refusal()
        assert refusal is not None and "injected" in refusal
        with pytest.raises(ProviderError, match="injected") as caught:
            await provider.reset_for_generation()
        assert str(caught.value).startswith(refusal)
        injected.stop.assert_not_awaited()
        assert provider._session_ids == {"a": "s1"}

    async def test_external_runtime_is_refused(self) -> None:
        settings = ProviderSettings(name="copilot", runtime_url="localhost:4321")
        provider = CopilotProvider(provider_settings=settings)
        refusal = provider.generation_reset_refusal()
        assert refusal is not None and "external Copilot runtime" in refusal
        with pytest.raises(ProviderError, match="external Copilot runtime"):
            await provider.reset_for_generation()


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(lambda: ClaudeProvider(api_key="test-key"), id="claude"),
        pytest.param(lambda: OpenAIProvider(api_key="test-key"), id="openai"),
    ],
)
class TestPydanticAiProviders:
    async def test_clears_diagnostics_and_closes_mcp_pool(self, factory: Any) -> None:
        provider = factory()
        client = provider._client
        manager = MCPManager()
        provider._retry_history.append({"attempt": 1})
        provider._mcp_managers["/w"] = manager
        provider._mcp_manager_locks["/w"] = asyncio.Lock()
        provider._mcp_manager_locks["/unpooled"] = asyncio.Lock()

        await provider.reset_for_generation()

        assert manager._strict_closed
        assert provider._retry_history == []
        assert provider._mcp_managers == {} and provider._mcp_manager_locks == {}
        assert provider._client is client

    @pytest.mark.parametrize("legacy_closed", [False, True])
    async def test_mcp_close_failure_surfaces_after_attempting_all(
        self, factory: Any, mcp_transports: dict[str, _MCPTransport], legacy_closed: bool
    ) -> None:
        provider = factory()
        bad, good = MCPManager(), MCPManager()
        await bad.connect_server(name="bad", command="bad")
        await good.connect_server(name="good", command="good")
        mcp_transports["bad"].exit_error = RuntimeError("stdio wedged")
        if legacy_closed:
            await bad.close()
        provider._mcp_managers.update({"/bad": bad, "/good": good})
        provider._mcp_manager_locks.update({"/bad": asyncio.Lock(), "/good": asyncio.Lock()})

        with pytest.raises(ProviderError, match="MCP cleanup is unconfirmed") as caught:
            await provider.reset_for_generation()

        assert caught.value.is_retryable is False
        assert bad._cleanup_uncertain
        assert all(task.done() for manager in (bad, good) for task in manager._owners)
        assert all(mcp_transports[name].exit_finished for name in ("bad", "good"))
        assert good._strict_closed
        assert provider._mcp_managers == {"/bad": bad}
        assert set(provider._mcp_manager_locks) == {"/bad"}
        with pytest.raises(ProviderError, match="MCP cleanup is unconfirmed"):
            await provider.reset_for_generation()
        with patch.object(bad, "close", wraps=bad.close) as terminal_close:
            await provider.close()
        terminal_close.assert_awaited_once_with()

    async def test_cancelled_mcp_close_drains_remaining_managers(
        self,
        factory: Any,
        mcp_transports: dict[str, _MCPTransport],
        owner_waits: asyncio.Queue[None],
    ) -> None:
        provider = factory()
        managers = {f"/{name}": MCPManager() for name in mcp_transports}
        for cwd, manager in managers.items():
            await manager.connect_server(name=cwd[1:], command=cwd[1:])
        provider._mcp_managers.update(managers)
        provider._mcp_manager_locks.update({cwd: asyncio.Lock() for cwd in managers})
        provider._mcp_manager_locks["/unpooled"] = asyncio.Lock()
        for name in ("bad", "good"):
            mcp_transports[name].exit_blocker.clear()
        resetting = asyncio.create_task(provider.reset_for_generation())
        try:
            for name in ("bad", "good"):
                await mcp_transports[name].exit_started.wait()
                await owner_waits.get()
                assert not resetting.done()
                resetting.cancel()
                await owner_waits.get()
                mcp_transports[name].exit_blocker.set()
            with pytest.raises(asyncio.CancelledError):
                await resetting
        finally:
            for transport in mcp_transports.values():
                transport.exit_blocker.set()
            await asyncio.gather(resetting, return_exceptions=True)
            for manager in managers.values():
                await manager.close()

        assert all(task.done() for manager in managers.values() for task in manager._owners)
        assert all(transport.exit_finished for transport in mcp_transports.values())
        assert all(manager._strict_closed for manager in managers.values())
        assert provider._mcp_managers == {
            cwd: manager for cwd, manager in managers.items() if cwd != "/last"
        }
        assert set(provider._mcp_manager_locks) == {"/bad", "/good"}

    async def test_in_flight_connect_is_refused(self, factory: Any) -> None:
        provider = factory()
        lock = asyncio.Lock()
        provider._mcp_manager_locks["/w"] = lock
        async with lock:
            with pytest.raises(ProviderError, match="in flight"):
                await provider.reset_for_generation()


class TestClaudeAgentSdk:
    async def test_clears_session_maps_and_warning_latch(self) -> None:
        provider = ClaudeAgentSdkProvider()
        provider._session_ids[("k", "/w")] = "new"
        provider.set_resume_session_ids({'claude-agent-sdk:["k", "/w"]': "restored"})
        provider._settings_dir_tier_warned.add(("/s", True, False))

        await provider.reset_for_generation()

        assert provider.get_session_ids() == {}
        assert provider._settings_dir_tier_warned == set()
        assert await provider._resolve_resume_session("k", "/w") is None

    async def test_in_flight_session_is_refused(self) -> None:
        provider = ClaudeAgentSdkProvider()
        provider._session_ids[("k", "/w")] = "new"
        provider._in_flight_sessions.add(("k", "/w"))
        with pytest.raises(ProviderError, match="in flight"):
            await provider.reset_for_generation()
        assert provider._session_ids == {("k", "/w"): "new"}


@patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True)
@patch("conductor.providers.hermes.AIAgent", MagicMock())
async def test_hermes_drops_references_but_keeps_session_files(tmp_path: Path) -> None:
    from conductor.providers.hermes import HermesProvider

    provider = HermesProvider()
    provider._session_dir = tmp_path
    provider._save_session("a", [{"role": "user", "content": "hi"}])
    saved = Path(provider.get_session_ids()["a"])
    provider.set_resume_session_ids({"a": str(saved)})
    provider.restore_resume_records([_recovery_record("hermes", str(saved))])
    provider._recovery.track(_recovery_record("hermes", str(saved), iteration=1))

    await provider.reset_for_generation()

    assert provider.get_session_ids() == {}
    assert provider._resume_session_ids == {}
    assert provider.get_resume_records() == []
    # A snapshot an earlier checkpoint may reference is never deleted.
    assert saved.exists()
