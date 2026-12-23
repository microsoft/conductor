"""Session-continuity tests for the Copilot provider (``session_key``, #665).

Covers the per-agent ``session_key`` contract on Copilot: executions sharing a
key and working directory continue one SDK session, every resume re-sends the
current agent's options, a session the runtime no longer has degrades to a
fresh one while other failures surface, access never carries over between
agents, and the keyed map round-trips through a checkpoint apart from the
automatic per-invocation recovery path.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from conductor.config.schema import AgentDef, RetryPolicy
from conductor.exceptions import ProviderError
from conductor.providers.aca import AcaRuntimeProvider
from conductor.providers.copilot import CopilotProvider, RetryConfig
from conductor.session_resume import (
    COPILOT_SESSION_KEY_NAMESPACE,
    partition_legacy_session_map,
)
from tests.test_providers.copilot_session_harness import (
    MetadataClient,
    ScriptedSession,
    scripted_provider,
)


def _agent(name: str, key: str | None = "investigation", **fields: Any) -> AgentDef:
    fields.setdefault("model", "gpt-5")
    return AgentDef(name=name, prompt=f"TASK:{name}", session_key=key, **fields)


def _keyed(ids: dict[str, str]) -> dict[tuple[str, str], str]:
    """Keyed entries of an exported session map, as ``{(key, cwd): session_id}``."""
    keyed: dict[tuple[str, str], str] = {}
    for raw_key, session_id in ids.items():
        if raw_key.startswith(COPILOT_SESSION_KEY_NAMESPACE):
            key, cwd, _access = json.loads(raw_key.removeprefix(COPILOT_SESSION_KEY_NAMESPACE))
            keyed[(key, cwd)] = session_id
    return keyed


def _slot(key: str = "investigation") -> tuple[str, str]:
    return (key, os.getcwd())


async def _run(provider: CopilotProvider, agent: AgentDef, **kwargs: Any) -> Any:
    # The executor resolves ``tools`` before the provider sees them; for an
    # agent-level list that is the list itself.
    kwargs.setdefault("tools", agent.tools)
    return await provider.execute(agent, {}, agent.prompt, **kwargs)


@pytest.fixture
def client() -> MetadataClient:
    return MetadataClient()


@pytest.fixture
def provider(client: MetadataClient, monkeypatch: pytest.MonkeyPatch) -> CopilotProvider:
    return scripted_provider(client, monkeypatch)


class TestCapabilities:
    def test_copilot_declares_session_continuity(self) -> None:
        assert CopilotProvider.CAPABILITIES.session_continuity is True

    def test_aca_stays_without_session_continuity(self) -> None:
        """ACA sandboxes are ephemeral: a session never outlives the call."""
        assert AcaRuntimeProvider.CAPABILITIES.session_continuity is False

    def test_session_continuity_is_not_listed_as_a_limitation(self) -> None:
        limitations = CopilotProvider.CAPABILITIES.declared_limitations()
        assert "no session_key continuity" not in limitations


class TestContinuity:
    @pytest.mark.asyncio
    async def test_two_agents_sharing_a_key_continue_one_session(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        await _run(provider, _agent("plan"))
        await _run(provider, _agent("build"))

        assert [sid for sid, _ in client.creates] == ["sid-1"]
        assert [sid for sid, _ in client.resumes] == ["sid-1"]
        # The second agent receives its own freshly rendered prompt.
        assert client.answered == [("plan", "sid-1"), ("build", "sid-1")]

    @pytest.mark.asyncio
    async def test_a_loop_back_continues_the_same_session(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        for name in ("review", "fix", "review"):
            await _run(provider, _agent(name))

        assert len(client.creates) == 1
        assert [sid for sid, _ in client.resumes] == ["sid-1", "sid-1"]

    @pytest.mark.asyncio
    async def test_different_keys_get_different_sessions(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        await _run(provider, _agent("a", key="one"))
        await _run(provider, _agent("b", key="two"))

        assert [sid for sid, _ in client.creates] == ["sid-1", "sid-2"]
        assert client.resumes == []

    @pytest.mark.asyncio
    async def test_different_working_directories_get_different_sessions(
        self, provider: CopilotProvider, client: MetadataClient, tmp_path: Path
    ) -> None:
        first = tmp_path / "first"
        second = tmp_path / "second"
        first.mkdir()
        second.mkdir()

        await _run(provider, _agent("a", working_dir=str(first)))
        await _run(provider, _agent("b", working_dir=str(second)))

        assert [sid for sid, _ in client.creates] == ["sid-1", "sid-2"]
        assert client.resumes == []

    @pytest.mark.asyncio
    async def test_without_a_key_every_execution_creates_a_session(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        await _run(provider, _agent("a", key=None))
        await _run(provider, _agent("a", key=None))

        assert [sid for sid, _ in client.creates] == ["sid-1", "sid-2"]
        assert client.resumes == []
        assert client.metadata_calls == []
        assert not any(
            k.startswith(COPILOT_SESSION_KEY_NAMESPACE) for k in provider.get_session_ids()
        )

    @pytest.mark.asyncio
    async def test_token_usage_is_per_execution(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        """A resumed session's earlier calls are never billed again."""
        first = await _run(provider, _agent("plan"))
        second = await _run(provider, _agent("build"))

        assert first.input_tokens == 1
        assert second.input_tokens == 1
        assert second.output_tokens == 1


class TestRetry:
    @pytest.mark.asyncio
    async def test_a_retry_continues_the_keyed_session(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        """Starting over would drop the earlier agents' turns, so a retry sends
        its prompt again into the same session."""
        await _run(provider, _agent("plan"))
        client.fail_once.add("build")

        retry = RetryPolicy(max_attempts=2, delay_seconds=0)
        await _run(provider, _agent("build", retry=retry))

        assert [sid for sid, _ in client.creates] == ["sid-1"]
        assert [sid for sid, _ in client.resumes] == ["sid-1", "sid-1"]
        assert client.answered == [("plan", "sid-1"), ("build", "sid-1")]


class TestResumeOptions:
    """Every keyed resume re-sends the current agent's full configuration."""

    @pytest.mark.asyncio
    async def test_resume_resends_model_streaming_effort_and_tier(
        self, provider: CopilotProvider, client: MetadataClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _accept(model: str, effort: str) -> None:
            return None

        monkeypatch.setattr(provider, "_validate_reasoning_effort_for_model", _accept)
        await _run(provider, _agent("plan", model="gpt-5", reasoning={"effort": "low"}))
        await _run(
            provider,
            _agent(
                "build",
                model="claude-sonnet-4.5",
                reasoning={"effort": "high"},
                context_tier="long_context",
            ),
        )

        _, options = client.resumes[0]
        assert options["model"] == "claude-sonnet-4.5"
        assert options["events"]["streaming"] is True
        assert options["inference"]["reasoning_effort"] == "high"
        assert options["inference"]["context_tier"] == "long_context"

    @pytest.mark.asyncio
    async def test_resume_without_a_context_tier_sends_the_default_one(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        """The runtime restores the previous tier when a resume leaves it out."""
        await _run(provider, _agent("plan", context_tier="long_context"))
        await _run(provider, _agent("build"))

        _, options = client.resumes[0]
        assert options["inference"]["context_tier"] == "default"

    @pytest.mark.asyncio
    async def test_resume_sends_access_options_explicitly_even_when_empty(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        """Omitted options keep a resident session's previous values, so an
        empty value must be sent as empty, never left out."""
        await _run(provider, _agent("plan", tools=[]))
        await _run(provider, _agent("build", tools=[]))

        _, options = client.resumes[0]
        assert options["tools"]["available_tools"] == []
        assert options["mcp"]["servers"] == {}
        assert options["skills"]["directories"] == []
        assert options["agents"]["definitions"] == []
        assert options["system_message"] == {"mode": "append"}

    @pytest.mark.asyncio
    async def test_resume_sends_the_current_agents_system_prompt(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        await _run(provider, _agent("plan", system_prompt="You plan."))
        await _run(provider, _agent("build", system_prompt="You build."))

        _, options = client.resumes[0]
        assert options["system_message"] == {"mode": "replace", "content": "You build."}

    @pytest.mark.asyncio
    async def test_resume_sends_the_current_agents_fusion_tier(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        await _run(provider, _agent("plan", model="fusion", fusion_tier="standard"))
        await _run(provider, _agent("build", model="fusion", fusion_tier="high"))

        _, options = client.resumes[0]
        assert options["model"] == "fusion"
        assert options["github"]["capi"] == {"fusion_tier": "high"}


class TestUnavailableSessions:
    @pytest.mark.asyncio
    async def test_a_session_the_runtime_no_longer_has_starts_fresh_with_a_warning(
        self,
        provider: CopilotProvider,
        client: MetadataClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        await _run(provider, _agent("plan"))
        client.forget("sid-1")

        with caplog.at_level(logging.WARNING, logger="conductor.providers.copilot"):
            await _run(provider, _agent("build"))

        assert client.resumes == []
        assert [sid for sid, _ in client.creates] == ["sid-1", "sid-2"]
        assert any(
            "sid-1" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records
        )

    @pytest.mark.asyncio
    async def test_the_fresh_session_becomes_the_keyed_session(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        await _run(provider, _agent("plan"))
        client.forget("sid-1")
        await _run(provider, _agent("build"))
        await _run(provider, _agent("ship"))

        assert [sid for sid, _ in client.resumes] == ["sid-2"]

    @pytest.mark.asyncio
    async def test_a_failing_metadata_lookup_surfaces(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        """Auth, protocol and runtime errors are not "session unavailable"."""
        await _run(provider, _agent("plan"))
        client.metadata_error = RuntimeError("authentication failed")

        with pytest.raises(ProviderError, match="authentication failed"):
            await _run(provider, _agent("build"))
        assert len(client.creates) == 1

    @pytest.mark.asyncio
    async def test_a_failing_resume_surfaces_instead_of_starting_fresh(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        await _run(provider, _agent("plan"))
        client.resume_error = RuntimeError("protocol violation")

        with pytest.raises(ProviderError, match="protocol violation"):
            await _run(provider, _agent("build"))
        assert len(client.creates) == 1


class TestAccessIsolation:
    """A shared key must never carry one agent's access into another."""

    @pytest.mark.asyncio
    async def test_different_tools_are_refused(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        await _run(provider, _agent("plan", tools=["view"]))

        with pytest.raises(ProviderError) as exc_info:
            await _run(provider, _agent("build", tools=["view", "bash"]))

        assert exc_info.value.is_retryable is False
        assert "session_key" in str(exc_info.value)
        assert client.resumes == []
        assert len(client.creates) == 1

    @pytest.mark.asyncio
    async def test_different_mcp_servers_are_refused(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        await _run(provider, _agent("plan"))

        with pytest.raises(ProviderError):
            await _run(
                provider,
                _agent("build"),
                extra_mcp_servers={"web": {"type": "http", "url": "http://localhost:1"}},
            )
        assert client.resumes == []

    @pytest.mark.asyncio
    async def test_different_skills_are_refused(
        self, provider: CopilotProvider, client: MetadataClient, tmp_path: Path
    ) -> None:
        await _run(provider, _agent("plan"))

        with pytest.raises(ProviderError):
            await _run(provider, _agent("build"), skill_directories=[str(tmp_path)])
        assert client.resumes == []

    @pytest.mark.asyncio
    async def test_different_plugin_agents_are_refused(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        await _run(provider, _agent("plan"))

        with pytest.raises(ProviderError):
            await _run(
                provider,
                _agent("build"),
                custom_agents=[{"name": "kit:helper", "prompt": "help"}],
            )
        assert client.resumes == []

    @pytest.mark.asyncio
    async def test_plugins_in_another_order_are_the_same_access(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        """Plugin order decides the order of the flattened subagent list, and
        ``conductor validate`` accepts the same plugins in any order."""
        helper = {"name": "kit:helper", "prompt": "help"}
        tester = {"name": "qa:tester", "prompt": "test"}

        await _run(provider, _agent("plan"), custom_agents=[helper, tester])
        await _run(provider, _agent("build"), custom_agents=[tester, helper])

        assert [sid for sid, _ in client.resumes] == ["sid-1"]

    @pytest.mark.asyncio
    async def test_same_access_with_different_prompt_and_model_is_allowed(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        await _run(provider, _agent("plan", tools=["view"], system_prompt="A", model="gpt-5"))
        await _run(
            provider,
            _agent("build", tools=["view"], system_prompt="B", model="claude-sonnet-4.5"),
        )

        assert [sid for sid, _ in client.resumes] == ["sid-1"]

    @pytest.mark.asyncio
    async def test_a_renewed_mcp_credential_still_continues_the_session(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        """Plugin MCP credentials are resolved per execution, so an OAuth token
        or an environment secret can change while the server stays the same.
        The resume carries the renewed value."""

        def servers(secret: str) -> dict[str, Any]:
            return {
                "web": {
                    "type": "http",
                    "url": "http://localhost:1",
                    "headers": {"Authorization": f"Bearer {secret}"},
                },
                "local": {"type": "stdio", "command": "serve", "env": {"API_TOKEN": secret}},
            }

        await _run(provider, _agent("plan"), extra_mcp_servers=servers("old"))
        await _run(provider, _agent("build"), extra_mcp_servers=servers("new"))

        ((session_id, options),) = client.resumes
        assert session_id == "sid-1"
        resent = options["mcp"]["servers"]
        assert resent["web"]["headers"] == {"Authorization": "Bearer new"}
        assert resent["local"]["env"] == {"API_TOKEN": "new"}

    @pytest.mark.asyncio
    async def test_a_credential_renewed_before_checkpoint_resume_is_accepted(
        self, client: MetadataClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def servers(token: str) -> dict[str, Any]:
            headers = {"Authorization": f"Bearer {token}"}
            return {"web": {"type": "http", "url": "http://localhost:1", "headers": headers}}

        first = scripted_provider(client, monkeypatch, mcp_servers=servers("old"))
        await _run(first, _agent("plan"))

        restored = scripted_provider(client, monkeypatch, mcp_servers=servers("new"))
        restored.set_resume_session_ids(first.get_session_ids())
        await _run(restored, _agent("build"))

        assert [sid for sid, _ in client.resumes] == ["sid-1"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "changed",
        [
            {"url": "http://localhost:2"},
            {"tools": ["read"]},
            {"headers": {"Authorization": "Bearer t", "X-Scope": "admin"}},
        ],
        ids=["url", "tools", "header-name"],
    )
    async def test_a_changed_server_definition_is_still_refused(
        self, provider: CopilotProvider, client: MetadataClient, changed: dict[str, Any]
    ) -> None:
        server = {
            "type": "http",
            "url": "http://localhost:1",
            "tools": ["*"],
            "headers": {"Authorization": "Bearer t"},
        }
        await _run(provider, _agent("plan"), extra_mcp_servers={"web": server})

        with pytest.raises(ProviderError, match="session_key"):
            await _run(provider, _agent("build"), extra_mcp_servers={"web": {**server, **changed}})
        assert client.resumes == []

    @pytest.mark.asyncio
    async def test_the_refusal_holds_after_checkpoint_resume(
        self, client: MetadataClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first = scripted_provider(client, monkeypatch)
        await _run(first, _agent("plan", tools=["view"]))

        restored = scripted_provider(client, monkeypatch)
        restored.set_resume_session_ids(first.get_session_ids())

        with pytest.raises(ProviderError):
            await _run(restored, _agent("build", tools=["bash"]))
        assert client.resumes == []


class TestReasoningEffort:
    """The runtime keeps an effort a resume leaves out and offers no way to
    clear it, so agents sharing a key must all set one or none."""

    @pytest.fixture(autouse=True)
    def _accept_any_effort(
        self, provider: CopilotProvider, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _accept(model: str, effort: str) -> None:
            return None

        monkeypatch.setattr(provider, "_validate_reasoning_effort_for_model", _accept)

    @pytest.mark.asyncio
    async def test_an_agent_without_an_effort_does_not_inherit_one(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        await _run(provider, _agent("plan", reasoning={"effort": "high"}))

        with pytest.raises(ProviderError, match="reasoning effort") as refused:
            await _run(provider, _agent("build"))

        assert refused.value.is_retryable is False
        assert client.resumes == []

    @pytest.mark.asyncio
    async def test_the_workflow_default_counts_as_an_effort(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        provider._default_reasoning_effort = "medium"
        await _run(provider, _agent("plan", reasoning={"effort": "high"}))
        await _run(provider, _agent("build"))

        _, options = client.resumes[0]
        assert options["inference"]["reasoning_effort"] == "medium"


class TestRoutingTier:
    """The runtime keeps a Fusion or Auto tier a resume leaves out, and clearing
    it takes the session out of Fusion, so a routed agent must set its own."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("model", ["fusion", "auto"])
    async def test_a_routed_agent_without_a_tier_does_not_inherit_one(
        self, provider: CopilotProvider, client: MetadataClient, model: str
    ) -> None:
        await _run(provider, _agent("plan", model="fusion", fusion_tier="high"))

        with pytest.raises(ProviderError, match="fusion_tier or auto_tier") as refused:
            await _run(provider, _agent("build", model=model))

        assert refused.value.is_retryable is False
        assert client.resumes == []

    @pytest.mark.asyncio
    async def test_the_tier_is_remembered_after_an_agent_on_a_named_model(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        """A named model takes no tier, so it neither needs one nor clears it."""
        await _run(provider, _agent("plan", model="fusion", fusion_tier="high"))
        await _run(provider, _agent("build", model="gpt-5"))

        with pytest.raises(ProviderError, match="fusion_tier or auto_tier"):
            await _run(provider, _agent("review", model="auto"))

        assert len(client.resumes) == 1

    @pytest.mark.asyncio
    async def test_routed_agents_that_never_set_a_tier_continue(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        await _run(provider, _agent("plan", model="auto"))
        await _run(provider, _agent("build", model="gpt-5"))
        await _run(provider, _agent("review", model="auto"))

        assert [sid for sid, _ in client.resumes] == ["sid-1", "sid-1"]

    @pytest.mark.asyncio
    async def test_the_refusal_holds_after_checkpoint_resume(
        self, provider: CopilotProvider, client: MetadataClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _run(provider, _agent("plan", model="fusion", fusion_tier="high"))
        restored = scripted_provider(client, monkeypatch)
        restored.set_resume_session_ids(provider.get_session_ids())
        assert _keyed(restored.get_session_ids()) == {_slot(): "sid-1"}

        with pytest.raises(ProviderError, match="fusion_tier or auto_tier"):
            await _run(restored, _agent("build", model="fusion"))

        await _run(restored, _agent("review", model="fusion", fusion_tier="standard"))
        assert [sid for sid, _ in client.resumes] == ["sid-1"]


class TestConcurrency:
    @pytest.mark.asyncio
    async def test_a_second_concurrent_execution_on_one_slot_is_refused(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        client.hang_once.add("plan")
        first = asyncio.create_task(_run(provider, _agent("plan")))
        await client.hung.wait()

        try:
            with pytest.raises(ProviderError, match="still running") as exc_info:
                await _run(provider, _agent("build"))
            assert exc_info.value.is_retryable is False
        finally:
            first.cancel()
            with pytest.raises((asyncio.CancelledError, ProviderError)):
                await first

    @pytest.mark.asyncio
    async def test_the_slot_stays_held_between_retries(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        """A retry continues the session, so no other turn may come between."""
        provider._retry_config = RetryConfig(max_attempts=2, base_delay=0.1, max_delay=0.1)
        client.fail_once.add("plan")
        backing_off = asyncio.Event()

        def on_event(event_type: str, data: dict[str, Any]) -> None:
            if event_type == "agent_retry":
                backing_off.set()

        first = asyncio.create_task(_run(provider, _agent("plan"), event_callback=on_event))
        await backing_off.wait()

        with pytest.raises(ProviderError, match="still running"):
            await _run(provider, _agent("build"))
        await first
        assert client.answered == [("plan", "sid-1")]

    @pytest.mark.asyncio
    async def test_the_slot_is_held_during_a_guidance_followup(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        """Another execution would disconnect the session mid-turn."""
        interrupt = asyncio.Event()
        interrupt.set()
        client.silent_once.add("plan")
        await _run(provider, _agent("plan"), interrupt_signal=interrupt)
        handle = provider.get_interrupted_session()
        client.hang_once.add("guidance")
        followup = asyncio.create_task(provider.send_followup(handle, "TASK:guidance"))
        await client.hung.wait()

        try:
            with pytest.raises(ProviderError, match="still running"):
                await _run(provider, _agent("build"))
            assert handle.disconnected is False
        finally:
            followup.cancel()
            with pytest.raises(asyncio.CancelledError):
                await followup

        await _run(provider, _agent("build"))
        assert [sid for sid, _ in client.resumes] == ["sid-1"]

    @pytest.mark.asyncio
    async def test_a_followup_is_refused_while_another_execution_holds_the_slot(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        interrupt = asyncio.Event()
        interrupt.set()
        client.silent_once.add("plan")
        await _run(provider, _agent("plan"), interrupt_signal=interrupt)
        handle = provider.get_interrupted_session()
        client.hang_once.add("build")
        running = asyncio.create_task(_run(provider, _agent("build")))
        await client.hung.wait()

        try:
            with pytest.raises(ProviderError, match="still running"):
                await provider.send_followup(handle, "TASK:guidance", agent_name="plan")
        finally:
            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await running
        assert client.answered == []

    @pytest.mark.asyncio
    async def test_the_slot_is_released_after_a_failure(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        client.fail_once.add("plan")
        with pytest.raises(ProviderError):
            await _run(provider, _agent("plan"))

        await _run(provider, _agent("build"))


class TestCheckpointMap:
    @pytest.mark.asyncio
    async def test_keyed_sessions_are_exported_under_their_own_namespace(
        self, provider: CopilotProvider
    ) -> None:
        await _run(provider, _agent("plan"))

        raw = [k for k in provider.get_session_ids() if k.startswith(COPILOT_SESSION_KEY_NAMESPACE)]
        assert len(raw) == 1
        key, cwd, access = json.loads(raw[0].removeprefix(COPILOT_SESSION_KEY_NAMESPACE))
        assert (key, cwd) == _slot()
        assert access  # an opaque access fingerprint, never the access itself
        assert _keyed(provider.get_session_ids()) == {_slot(): "sid-1"}

    @pytest.mark.asyncio
    async def test_unkeyed_agent_name_entries_are_unchanged(
        self, provider: CopilotProvider
    ) -> None:
        await _run(provider, _agent("solo", key=None))

        assert provider.get_session_ids() == {"solo": "sid-1"}

    def test_the_namespace_survives_the_legacy_partition(self) -> None:
        """``conductor resume`` keeps explicit continuity entries only."""
        key = f'{COPILOT_SESSION_KEY_NAMESPACE}["investigation", "/repo", "abc"]'
        explicit, discarded = partition_legacy_session_map({key: "sid-1", "plan": "sid-9"})

        assert explicit == {key: "sid-1"}
        assert discarded == ["plan"]

    @pytest.mark.asyncio
    async def test_a_restored_map_resumes_the_keyed_session(
        self, client: MetadataClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first = scripted_provider(client, monkeypatch)
        await _run(first, _agent("plan"))

        restored = scripted_provider(client, monkeypatch)
        restored.set_resume_session_ids(first.get_session_ids())
        await _run(restored, _agent("build"))
        await _run(restored, _agent("ship"))

        assert [sid for sid, _ in client.resumes] == ["sid-1", "sid-1"]
        assert _keyed(restored.get_session_ids()) == {_slot(): "sid-1"}

    @pytest.mark.asyncio
    async def test_restored_entries_are_re_exported_before_they_are_used(
        self, client: MetadataClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first = scripted_provider(client, monkeypatch)
        await _run(first, _agent("plan"))

        restored = scripted_provider(client, monkeypatch)
        restored.set_resume_session_ids(first.get_session_ids())

        assert _keyed(restored.get_session_ids()) == {_slot(): "sid-1"}

    @pytest.mark.parametrize(
        "raw_key",
        [
            f"{COPILOT_SESSION_KEY_NAMESPACE}not-json",
            f"{COPILOT_SESSION_KEY_NAMESPACE}[1, 2]",
            f"{COPILOT_SESSION_KEY_NAMESPACE}" + '"ab"',
            f"{COPILOT_SESSION_KEY_NAMESPACE}" + '["only-one"]',
            f"{COPILOT_SESSION_KEY_NAMESPACE}" + '["key", "/cwd"]',
        ],
    )
    def test_malformed_entries_are_skipped(self, raw_key: str) -> None:
        provider = CopilotProvider()
        provider.set_resume_session_ids({raw_key: "sid-x"})

        assert not any(
            k.startswith(COPILOT_SESSION_KEY_NAMESPACE) for k in provider.get_session_ids()
        )

    @pytest.mark.asyncio
    async def test_a_keyed_agent_never_consumes_the_agent_name_entry(
        self, client: MetadataClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The automatic recovery map and the keyed map stay apart."""
        provider = scripted_provider(client, monkeypatch)
        provider.set_resume_session_ids({"plan": "sid-legacy"})
        client.known.add("sid-legacy")

        await _run(provider, _agent("plan"))

        assert client.resumes == []

    @pytest.mark.asyncio
    async def test_generation_reset_clears_keyed_sessions(self) -> None:
        provider = CopilotProvider()
        provider.set_resume_session_ids(
            {f'{COPILOT_SESSION_KEY_NAMESPACE}["investigation", "/repo", "abc"]': "sid-1"}
        )

        await provider.reset_for_generation()

        assert provider.get_session_ids() == {}


class TestInterruptedSession:
    @pytest.mark.asyncio
    async def test_a_lingering_interrupted_session_is_released_before_the_next_keyed_run(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        """A partial keyed run keeps its session alive for a follow-up. If no
        follow-up claims it, the next execution on the key must not resume
        the session while that handle is still attached."""
        interrupt = asyncio.Event()
        interrupt.set()
        client.silent_once.add("plan")
        partial = await _run(provider, _agent("plan"), interrupt_signal=interrupt)
        assert partial.partial is True
        lingering = client.sessions["sid-1"]
        assert lingering.disconnected is False

        await _run(provider, _agent("build"))

        assert lingering.disconnected is True
        assert provider.get_interrupted_session() is None
        assert [sid for sid, _ in client.resumes] == ["sid-1"]

    @pytest.mark.asyncio
    async def test_a_failed_release_is_retried_before_the_session_is_resumed(
        self,
        provider: CopilotProvider,
        client: MetadataClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A retry after a failed disconnect must release the old handle again,
        not resume a session that may still be attached."""
        provider._retry_config = RetryConfig(max_attempts=2, base_delay=0, max_delay=0)
        interrupt = asyncio.Event()
        interrupt.set()
        client.silent_once.add("plan")
        await _run(provider, _agent("plan"), interrupt_signal=interrupt)
        lingering = client.sessions["sid-1"]
        release = lingering.disconnect
        resumes_at_release: list[int] = []

        async def fail_once() -> None:
            resumes_at_release.append(len(client.resumes))
            if len(resumes_at_release) == 1:
                raise ConnectionError("disconnect failed")
            await release()

        monkeypatch.setattr(lingering, "disconnect", fail_once)

        await _run(provider, _agent("build"))

        assert resumes_at_release == [0, 0]
        assert lingering.disconnected is True
        assert provider.get_interrupted_session() is None
        assert [sid for sid, _ in client.resumes] == ["sid-1"]


def _fail_disconnect(
    session: ScriptedSession,
    monkeypatch: pytest.MonkeyPatch,
    client: MetadataClient,
    *,
    times: int,
    error: BaseException | None = None,
) -> list[int]:
    """Make the next ``times`` disconnects of ``session`` fail.

    Returns:
        A list that receives, for each disconnect, how many resumes had
        happened by then.
    """
    release = session.disconnect
    resumes_at_release: list[int] = []

    async def disconnect() -> None:
        resumes_at_release.append(len(client.resumes))
        if len(resumes_at_release) <= times:
            raise error or ConnectionError("disconnect failed")
        await release()

    monkeypatch.setattr(session, "disconnect", disconnect)
    return resumes_at_release


class TestUnconfirmedDisconnect:
    """A keyed session is resumed only once its previous handle let go of it."""

    @staticmethod
    def _on_create(
        client: MetadataClient,
        monkeypatch: pytest.MonkeyPatch,
        *,
        times: int,
        error: BaseException | None = None,
    ) -> list[list[int]]:
        """Fail the first disconnects of every session ``client`` creates."""
        create = client.create_session
        releases: list[list[int]] = []

        async def create_session(**kwargs: Any) -> ScriptedSession:
            session = await create(**kwargs)
            releases.append(
                _fail_disconnect(session, monkeypatch, client, times=times, error=error)
            )
            return session

        monkeypatch.setattr(client, "create_session", create_session)
        return releases

    @pytest.mark.asyncio
    async def test_a_successful_run_whose_disconnect_failed_is_released_before_the_resume(
        self, provider: CopilotProvider, client: MetadataClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        releases = self._on_create(client, monkeypatch, times=1)

        await _run(provider, _agent("plan"))
        first = client.sessions["sid-1"]
        assert first.disconnected is False
        await _run(provider, _agent("build"))

        assert releases == [[0, 0]]
        assert first.disconnected is True
        assert [sid for sid, _ in client.resumes] == ["sid-1"]

    @pytest.mark.asyncio
    async def test_a_session_that_stays_attached_is_never_resumed(
        self, provider: CopilotProvider, client: MetadataClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider._retry_config = RetryConfig(max_attempts=2, base_delay=0, max_delay=0)
        self._on_create(client, monkeypatch, times=3)

        await _run(provider, _agent("plan"))
        with pytest.raises(ProviderError, match="disconnect failed"):
            await _run(provider, _agent("build"))
        assert client.resumes == []
        assert client.answered == [("plan", "sid-1")]

        # The handle is still held, so a later execution can release it.
        await _run(provider, _agent("build"))
        assert [sid for sid, _ in client.resumes] == ["sid-1"]

    @pytest.mark.asyncio
    async def test_a_cancelled_disconnect_is_released_before_the_resume(
        self, provider: CopilotProvider, client: MetadataClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        releases = self._on_create(client, monkeypatch, times=1, error=asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError):
            await _run(provider, _agent("plan"))
        await _run(provider, _agent("build"))

        assert releases == [[0, 0]]
        assert [sid for sid, _ in client.resumes] == ["sid-1"]

    @pytest.mark.asyncio
    async def test_a_followup_whose_disconnect_failed_is_released_before_the_resume(
        self, provider: CopilotProvider, client: MetadataClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The engine takes the interrupted handle to send guidance on it."""
        interrupt = asyncio.Event()
        interrupt.set()
        client.silent_once.add("plan")
        await _run(provider, _agent("plan"), interrupt_signal=interrupt)
        handle = provider.get_interrupted_session()
        releases = _fail_disconnect(handle, monkeypatch, client, times=1)

        with pytest.raises(ConnectionError):
            await provider.send_followup(handle, "TASK:guidance")
        await _run(provider, _agent("build"))

        assert releases == [0, 0]
        assert handle.disconnected is True

    @pytest.mark.asyncio
    async def test_an_interrupted_session_is_released_after_another_interrupt(
        self, provider: CopilotProvider, client: MetadataClient
    ) -> None:
        """The provider offers only the last interrupted session for guidance,
        but an earlier one is still attached."""
        client.silent_once.update({"plan", "other"})
        for agent in (_agent("plan"), _agent("other", key=None)):
            interrupt = asyncio.Event()
            interrupt.set()
            await _run(provider, agent, interrupt_signal=interrupt)
        lingering = client.sessions["sid-1"]

        await _run(provider, _agent("build"))

        assert lingering.disconnected is True
        assert provider.get_interrupted_session() is client.sessions["sid-2"]

    @pytest.mark.asyncio
    async def test_a_restarted_runtime_holds_no_earlier_session(
        self, provider: CopilotProvider, client: MetadataClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A handle of a dead runtime can never disconnect, and its process
        took the session down with it."""
        self._on_create(client, monkeypatch, times=100)
        await _run(provider, _agent("plan"))
        restarted = MetadataClient()
        restarted.known.add("sid-1")
        monkeypatch.setattr(restarted, "start", AsyncMock(), raising=False)
        monkeypatch.setattr(client, "stop", AsyncMock(), raising=False)
        monkeypatch.setattr(provider, "_build_client", lambda: restarted)

        await provider._restart_spawned_runtime()
        await _run(provider, _agent("build"))

        assert [sid for sid, _ in restarted.resumes] == ["sid-1"]

    @pytest.mark.asyncio
    async def test_an_execution_without_a_key_keeps_no_handle(
        self, provider: CopilotProvider, client: MetadataClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Nothing resumes its session, so there is nothing to release."""
        self._on_create(client, monkeypatch, times=1)

        await _run(provider, _agent("plan", key=None))

        assert provider._attached_keyed_sessions == {}
