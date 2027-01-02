"""Unit tests for the AgentProvider ABC and AgentOutput dataclass."""

import pytest

from conductor.providers.base import AgentOutput, ModelCapabilityInfo, match_model_id


async def test_workspace_release_is_explicitly_unsupported_by_default() -> None:
    # Requirement: an unimplemented release hook never certifies an empty workspace.
    from conductor.exceptions import ProviderError
    from conductor.providers.base import AgentProvider

    class LegacyProvider(AgentProvider, abstract=True):
        async def execute(self, *args, **kwargs) -> AgentOutput:
            return AgentOutput(content={}, raw_response=None)

        async def validate_connection(self) -> bool:
            return True

        async def close(self) -> None:
            raise AssertionError("targeted release must not call close")

    with pytest.raises(ProviderError) as caught:
        await LegacyProvider().release_workspace("/workspace")
    assert caught.value.is_retryable is False


@pytest.mark.parametrize("method", ["execute", "execute_dialog_turn"])
def test_base_managed_context_is_optional_and_keyword_only(method: str) -> None:
    # Requirement: execution and dialog expose an additive explicit ownership context.
    import inspect

    from conductor.providers.base import AgentProvider

    parameter = inspect.signature(getattr(AgentProvider, method)).parameters["managed_workspace"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is None
    assert parameter.annotation == "ManagedWorkspaceContext | None"


class TestAgentOutput:
    """Tests for the AgentOutput dataclass."""

    def test_agent_output_creation(self) -> None:
        """Test creating an AgentOutput with all fields."""
        output = AgentOutput(
            content={"result": "test"},
            raw_response={"raw": "data"},
            tokens_used=100,
            model="gpt-4",
        )
        assert output.content == {"result": "test"}
        assert output.raw_response == {"raw": "data"}
        assert output.tokens_used == 100
        assert output.model == "gpt-4"

    def test_agent_output_minimal(self) -> None:
        """Test creating an AgentOutput with minimal required fields."""
        output = AgentOutput(
            content={"result": "test"},
            raw_response=None,
        )
        assert output.content == {"result": "test"}
        assert output.raw_response is None
        assert output.tokens_used is None
        assert output.input_tokens is None
        assert output.output_tokens is None
        assert output.cache_read_tokens is None
        assert output.cache_write_tokens is None
        assert output.model is None

    def test_agent_output_with_token_breakdown(self) -> None:
        """Test AgentOutput with detailed token breakdown."""
        output = AgentOutput(
            content={"result": "test"},
            raw_response={"raw": "data"},
            tokens_used=1500,
            input_tokens=1000,
            output_tokens=500,
            cache_read_tokens=100,
            cache_write_tokens=50,
            model="claude-sonnet-4",
        )
        assert output.tokens_used == 1500
        assert output.input_tokens == 1000
        assert output.output_tokens == 500
        assert output.cache_read_tokens == 100
        assert output.cache_write_tokens == 50

    def test_agent_output_with_complex_content(self) -> None:
        """Test AgentOutput with nested content structure."""
        output = AgentOutput(
            content={
                "analysis": {
                    "score": 8.5,
                    "issues": ["minor", "cosmetic"],
                    "approved": True,
                }
            },
            raw_response={"id": "123"},
        )
        assert output.content["analysis"]["score"] == 8.5
        assert output.content["analysis"]["issues"] == ["minor", "cosmetic"]
        assert output.content["analysis"]["approved"] is True


class TestMatchModelId:
    """Unit tests for the alias-aware model ID matcher."""

    def test_exact_match(self) -> None:
        assert match_model_id("gpt-4o", ["gpt-4o", "gpt-4.1"]) == "gpt-4o"

    def test_returns_none_when_no_known_ids(self) -> None:
        assert match_model_id("gpt-4o", []) is None

    def test_returns_none_for_unrelated_name(self) -> None:
        assert match_model_id("totally-different", ["gpt-4o"]) is None

    def test_versioned_suffix_matches_base(self) -> None:
        # Requested name has a dated suffix; SDK lists the base name.
        assert (
            match_model_id("claude-3-5-sonnet-20241022", ["claude-3-5-sonnet"])
            == "claude-3-5-sonnet"
        )

    def test_base_matches_versioned_sdk_id(self) -> None:
        # Requested name is the base; SDK lists a dated/aliased variant.
        assert (
            match_model_id("claude-3-5-sonnet", ["claude-3-5-sonnet-20241022"])
            == "claude-3-5-sonnet-20241022"
        )

    def test_latest_alias_strips_and_matches(self) -> None:
        assert (
            match_model_id("claude-3-5-sonnet-latest", ["claude-3-5-sonnet-20241022"])
            == "claude-3-5-sonnet-20241022"
        )

    def test_preview_alias_strips_and_matches(self) -> None:
        assert match_model_id("gemini-3.1-pro-preview", ["gemini-3.1-pro"]) == "gemini-3.1-pro"

    def test_longest_match_wins(self) -> None:
        # "o1-mini-20240101" must match "o1-mini" (longer), not "o1".
        assert match_model_id("o1-mini-20240101", ["o1", "o1-mini"]) == "o1-mini"

    def test_boundary_check_prevents_cross_family_match(self) -> None:
        # "claude-opus-4.7" must NOT match "claude-opus-4" (different family).
        # No valid match -> None.
        assert match_model_id("claude-opus-4.7", ["claude-opus-4"]) is None

    def test_boundary_check_prevents_cross_family_with_suffix(self) -> None:
        assert match_model_id("claude-opus-4.7-high", ["claude-opus-4"]) is None

    def test_unknown_after_suffix_strip_returns_none(self) -> None:
        assert match_model_id("totally-different-latest", ["gpt-4o"]) is None


class TestGetModelPricingDefault:
    """The base AgentProvider.get_model_pricing default returns None (#265)."""

    @pytest.mark.asyncio
    async def test_base_default_returns_none(self) -> None:
        """Providers that don't override the hook fall through to the table."""
        from conductor.providers.base import AgentProvider

        class _Fake(AgentProvider, abstract=True):
            async def execute(self, *args: object, **kwargs: object) -> AgentOutput:
                raise NotImplementedError

            async def validate_connection(self) -> bool:
                return True

            async def close(self) -> None:
                return None

        assert await _Fake().get_model_pricing("any-model") is None


class TestGetModelCapabilitiesDefault:
    """The base AgentProvider.get_model_capabilities default returns None (#301)."""

    @pytest.mark.asyncio
    async def test_base_default_returns_none(self) -> None:
        """Providers that don't override the hook render every column as n/a."""
        from conductor.providers.base import AgentProvider

        class _Fake(AgentProvider, abstract=True):
            async def execute(self, *args: object, **kwargs: object) -> AgentOutput:
                raise NotImplementedError

            async def validate_connection(self) -> bool:
                return True

            async def close(self) -> None:
                return None

        assert await _Fake().get_model_capabilities("any-model") is None


class TestValidateModelDefault:
    """The base AgentProvider.validate_model preflight accepts every model (#603)."""

    @pytest.mark.parametrize("model", [None, "any-model", "{{ not rendered }}"])
    def test_base_default_accepts_without_io(self, model: str | None) -> None:
        from conductor.providers.base import AgentProvider

        class _Fake(AgentProvider, abstract=True):
            async def execute(self, *args: object, **kwargs: object) -> AgentOutput:
                raise NotImplementedError

            async def validate_connection(self) -> bool:
                raise AssertionError("preflight must not connect")

            async def close(self) -> None:
                return None

        assert _Fake().validate_model(model) is None


class TestModelCapabilityInfo:
    """Tests for the ModelCapabilityInfo dataclass's to_dict()."""

    def test_to_dict_all_fields(self) -> None:
        info = ModelCapabilityInfo(
            supported_reasoning_efforts=["low", "medium"],
            default_reasoning_effort="low",
            max_prompt_tokens=128_000,
            max_output_tokens=8_192,
            max_context_window_tokens=136_192,
        )
        assert info.to_dict() == {
            "supported_reasoning_efforts": ["low", "medium"],
            "default_reasoning_effort": "low",
            "max_prompt_tokens": 128_000,
            "max_output_tokens": 8_192,
            "max_context_window_tokens": 136_192,
        }

    def test_to_dict_all_none_defaults(self) -> None:
        assert ModelCapabilityInfo().to_dict() == {
            "supported_reasoning_efforts": None,
            "default_reasoning_effort": None,
            "max_prompt_tokens": None,
            "max_output_tokens": None,
            "max_context_window_tokens": None,
        }

    def test_empty_reasoning_efforts_list_is_distinct_from_none(self) -> None:
        """An empty list means 'known to support none', distinct from unknown."""
        info = ModelCapabilityInfo(supported_reasoning_efforts=[])
        assert info.supported_reasoning_efforts == []
        assert info.to_dict()["supported_reasoning_efforts"] == []


class TestSuppressMcpServersContract:
    """``execute(suppress_mcp_servers=...)`` is part of the base contract.

    ``OutputValidator`` passes it on whatever provider the graded agent uses,
    so every provider must at least accept it, and every provider that
    declares ``mcp_tools`` must actually honor it — otherwise the grading call
    silently regains the workflow's tools on that provider. A provider without
    an MCP surface may ignore it.
    """

    _PROVIDERS = (
        ("copilot", "conductor.providers.copilot", "CopilotProvider"),
        ("claude", "conductor.providers.claude", "ClaudeProvider"),
        ("openai", "conductor.providers.openai", "OpenAIProvider"),
        ("claude-agent-sdk", "conductor.providers.claude_agent_sdk", "ClaudeAgentSdkProvider"),
        ("hermes", "conductor.providers.hermes", "HermesProvider"),
        ("aca", "conductor.providers.aca", "AcaRuntimeProvider"),
        ("apple", "conductor.providers.apple", "AppleProvider"),
        ("cursor", "conductor.providers.cursor", "CursorProvider"),
        ("antigravity", "conductor.providers.antigravity", "AntigravityProvider"),
    )

    @pytest.mark.parametrize(("name", "module", "cls_name"), _PROVIDERS)
    def test_every_provider_accepts_the_signal(self, name: str, module: str, cls_name: str) -> None:
        import importlib
        import inspect

        cls = getattr(importlib.import_module(module), cls_name)
        param = inspect.signature(cls.execute).parameters.get("suppress_mcp_servers")

        assert param is not None, f"{cls_name}.execute must accept suppress_mcp_servers"
        assert param.kind is inspect.Parameter.KEYWORD_ONLY
        # Default False: every authored call keeps its existing behavior, and
        # only an explicit opt-in suppresses anything.
        assert param.default is False

    def test_the_base_declaration_matches_the_abstract_signature(self) -> None:
        import inspect

        from conductor.providers.base import AgentProvider

        param = inspect.signature(AgentProvider.execute).parameters["suppress_mcp_servers"]
        assert param.default is False

    def test_copilot_honours_it(self) -> None:
        """Copilot declares ``mcp_tools``, so it must drop both server sources."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock, patch

        from conductor.config.schema import AgentDef, OutputField
        from conductor.exceptions import ProviderError
        from conductor.providers.copilot import CopilotProvider

        def session_kwargs(**execute_kwargs: object) -> dict:
            provider = CopilotProvider(
                mcp_servers={"workflow-srv": {"type": "stdio", "command": "wf"}}
            )
            captured: dict = {}

            async def fake_create_session(**kwargs: object):
                captured.update(kwargs)
                raise RuntimeError("stop after session construction")

            client = MagicMock()
            client.create_session = AsyncMock(side_effect=fake_create_session)
            provider._client = client
            provider._started = True
            agent = AgentDef(
                name="a",
                model="m",
                prompt="hi",
                output={"result": OutputField(type="string")},
                retry={"max_attempts": 1},
            )
            with (
                patch.object(provider, "_ensure_client_started", new=AsyncMock()),
                pytest.raises(ProviderError),
            ):
                asyncio.run(provider.execute(agent, {}, "hi", **execute_kwargs))
            return captured

        plugin = {"plugin-srv": {"type": "stdio", "command": "pl"}}

        # Control: both sources reach the session by default.
        default = session_kwargs(extra_mcp_servers=plugin)
        assert set(default["mcp"]["servers"]) == {"workflow-srv", "plugin-srv"}

        # Suppressed: neither does.
        suppressed = session_kwargs(extra_mcp_servers=plugin, suppress_mcp_servers=True)
        assert not suppressed.get("mcp", {}).get("servers")
