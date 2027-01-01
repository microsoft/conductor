"""Tests for the public ``list_models()`` provider method (issue #274).

Covers the base default (``None``) plus the Copilot and Claude overrides,
including their never-raise behavior at the SDK boundary.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from conductor.providers.base import AgentProvider
from conductor.providers.claude import ClaudeProvider
from conductor.providers.claude_agent_sdk import ClaudeAgentSdkProvider, SettingSource
from conductor.providers.copilot import CopilotProvider


class _StubProvider(AgentProvider, abstract=True):
    """Minimal concrete provider to exercise the base ``list_models`` default."""

    async def execute(self, *args: Any, **kwargs: Any) -> Any:  # noqa: D102
        raise NotImplementedError

    async def validate_connection(self) -> bool:  # noqa: D102
        return True

    async def close(self) -> None:  # noqa: D102
        return None


class TestBaseListModels:
    """The base implementation returns ``None`` (no enumeration)."""

    async def test_default_returns_none(self) -> None:
        provider = _StubProvider()
        assert await provider.list_models() is None


class TestCopilotListModels:
    """Copilot enumerates model ids via ``client.list_models()``."""

    async def test_returns_model_ids(self) -> None:
        provider = CopilotProvider()
        provider._ensure_client_started = AsyncMock()  # type: ignore[method-assign]
        fake_client = SimpleNamespace(
            list_models=AsyncMock(
                return_value=[SimpleNamespace(id="gpt-5"), SimpleNamespace(id="claude-x")]
            )
        )
        provider._client = fake_client  # type: ignore[assignment]

        assert await provider.list_models() == ["gpt-5", "claude-x"]

    async def test_mock_handler_mode_returns_none(self) -> None:
        provider = CopilotProvider(mock_handler=lambda *a, **k: {})
        assert await provider.list_models() is None

    async def test_sdk_unavailable_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", False)
        provider = CopilotProvider()
        assert await provider.list_models() is None

    async def test_sdk_error_returns_none(self) -> None:
        provider = CopilotProvider()
        provider._ensure_client_started = AsyncMock()  # type: ignore[method-assign]
        fake_client = SimpleNamespace(list_models=AsyncMock(side_effect=RuntimeError("boom")))
        provider._client = fake_client  # type: ignore[assignment]

        assert await provider.list_models() is None


class TestClaudeListModels:
    """Claude enumerates model ids via ``client.models.list()``."""

    async def test_returns_model_ids(self) -> None:
        provider = ClaudeProvider(api_key="test-key")
        page = SimpleNamespace(
            data=[SimpleNamespace(id="claude-a"), SimpleNamespace(id="claude-b")]
        )
        provider._client = SimpleNamespace(  # type: ignore[assignment]
            models=SimpleNamespace(list=AsyncMock(return_value=page))
        )

        assert await provider.list_models() == ["claude-a", "claude-b"]

    async def test_client_none_returns_none(self) -> None:
        provider = ClaudeProvider(api_key="test-key")
        provider._client = None
        assert await provider.list_models() is None


class TestClaudeAgentSdkModelHandshake:
    async def test_resolved_ids_capabilities_and_no_tools_or_project_settings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "conductor.providers.claude_agent_sdk._find_claude_cli", lambda: Path("fake-cli")
        )
        monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-secret")
        monkeypatch.setenv("FAKE_SETTING", "forwarded")
        client = Mock()
        client.connect = AsyncMock()
        client.disconnect = AsyncMock()
        client.get_server_info = AsyncMock(
            return_value={
                "models": [
                    {
                        "value": "default",
                        "resolvedModel": "claude-opus-5-6",
                        "supportedEffortLevels": ["low", "high", "max"],
                    },
                    {"value": "claude-opus-5-6", "displayName": "duplicate"},
                    {"value": "sonnet", "displayName": "not an id"},
                    {"value": "claude-haiku-4-5", "supportsEffort": False},
                    {"displayName": "no id"},
                    {"value": ""},
                    {"value": "claude-sonnet-5-6", "supportsEffort": True},
                ]
            }
        )
        factory = Mock(return_value=client)
        monkeypatch.setattr("conductor.providers.claude_agent_sdk.ClaudeSDKClient", factory)
        provider = ClaudeAgentSdkProvider(auth_mode="subscription", setting_sources=[])
        assert await provider.list_models() == [
            "claude-opus-5-6",
            "claude-haiku-4-5",
            "claude-sonnet-5-6",
        ]
        caps = await provider.get_model_capabilities("claude-opus-5-6")
        assert caps is not None and caps.supported_reasoning_efforts == ["low", "high", "max"]
        caps = await provider.get_model_capabilities("claude-haiku-4-5")
        assert caps is not None and caps.supported_reasoning_efforts == []
        assert await provider.get_model_capabilities("claude-sonnet-5-6") is None
        assert await provider.get_model_capabilities("missing") is None
        client.connect.assert_awaited_once()
        client.disconnect.assert_awaited_once()
        client.query.assert_not_called()
        options = factory.call_args.args[0]
        assert options.tools == [] and options.permission_mode == "dontAsk"
        assert options.setting_sources == [] and options.skills == []
        assert options.strict_mcp_config is True and options.mcp_servers == {}
        assert options.env["ANTHROPIC_API_KEY"] == ""
        assert options.env["FAKE_SETTING"] == "forwarded"

    @pytest.mark.claude_auth_readiness_mocked
    async def test_auto_mode_retains_only_configured_user_tier(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "conductor.providers.claude_agent_sdk._find_claude_cli", lambda: Path("fake-cli")
        )
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        probe = AsyncMock(return_value=(b'{"loggedIn": true}', b"", 0))
        monkeypatch.setattr(
            "conductor.providers.claude_agent_sdk._run_auth_status_subprocess", probe
        )
        configurations: list[tuple[list[SettingSource], list[SettingSource]]] = [
            (["project"], []),
            (["project", "user"], ["user"]),
        ]
        for configured, expected in configurations:
            client = Mock()
            client.connect = AsyncMock()
            client.disconnect = AsyncMock()
            client.get_server_info = AsyncMock(
                return_value={"models": [{"value": "claude-sonnet-5-6"}]}
            )
            factory = Mock(return_value=client)
            monkeypatch.setattr("conductor.providers.claude_agent_sdk.ClaudeSDKClient", factory)
            provider = ClaudeAgentSdkProvider(setting_sources=configured)
            assert await provider.list_models() == ["claude-sonnet-5-6"]
            assert factory.call_args.args[0].setting_sources == expected
            client.query.assert_not_called()
        assert [call.args[3] for call in probe.await_args_list] == [(), ("user",)]

    @pytest.mark.parametrize("phase", ["connect", "info"])
    async def test_handshake_failure_and_hang_close_client(
        self, monkeypatch: pytest.MonkeyPatch, phase: str
    ) -> None:
        monkeypatch.setattr("conductor.providers.claude_agent_sdk._MODEL_LISTING_TIMEOUT", 0.02)
        for hang in (False, True):
            client = Mock()

            async def fail(should_hang: bool = hang) -> None:
                if should_hang:
                    await asyncio.Event().wait()
                else:
                    raise RuntimeError("fake-key-raw-response")

            client.connect = AsyncMock(side_effect=fail if phase == "connect" else None)
            client.get_server_info = AsyncMock(
                side_effect=fail if phase == "info" else None,
                return_value={"models": []},
            )
            client.disconnect = AsyncMock()
            monkeypatch.setattr(
                "conductor.providers.claude_agent_sdk.ClaudeSDKClient", Mock(return_value=client)
            )
            provider = ClaudeAgentSdkProvider()
            assert await provider.list_models() is None
            assert provider.model_listing_error_hint
            assert ("timed out" if hang else "failed") in provider.model_listing_error_hint
            assert "fake-key-raw-response" not in provider.model_listing_error_hint
            client.disconnect.assert_awaited_once()
            client.query.assert_not_called()

    async def test_missing_ids_and_empty_handshake_are_explained(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for info in (None, {}, {"models": []}, {"models": [{"displayName": "missing"}]}):
            client = Mock()
            client.connect = AsyncMock()
            client.disconnect = AsyncMock()
            client.get_server_info = AsyncMock(return_value=info)
            monkeypatch.setattr(
                "conductor.providers.claude_agent_sdk.ClaudeSDKClient", Mock(return_value=client)
            )
            provider = ClaudeAgentSdkProvider()
            assert await provider.list_models() is None
            assert "model" in (provider.model_listing_error_hint or "")
            client.disconnect.assert_awaited_once()

    async def test_sdk_error_returns_none(self) -> None:
        # A transport failure (connection/timeout) still resolves to None.
        from anthropic import APIConnectionError

        provider = ClaudeProvider(api_key="test-key")
        provider._client = SimpleNamespace(  # type: ignore[assignment]
            models=SimpleNamespace(
                list=AsyncMock(side_effect=APIConnectionError(request=None))  # type: ignore[arg-type]
            )
        )
        assert await provider.list_models() is None

    async def test_unexpected_sdk_error_raises(self) -> None:
        # A non-transport SDK error (e.g. a parser bug) must surface, not be
        # swallowed as an indistinguishable diagnostic debug line.
        provider = ClaudeProvider(api_key="test-key")
        provider._client = SimpleNamespace(  # type: ignore[assignment]
            models=SimpleNamespace(list=AsyncMock(side_effect=RuntimeError("boom")))
        )
        with pytest.raises(RuntimeError, match="boom"):
            await provider.list_models()

    async def test_sdk_unavailable_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        provider = ClaudeProvider(api_key="test-key")
        monkeypatch.setattr("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", False)
        assert await provider.list_models() is None
