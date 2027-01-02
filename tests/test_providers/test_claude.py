"""Unit tests for the ClaudeProvider implementation.

Tests cover:
- Provider initialization with SDK version verification
- Connection validation
- Basic message execution via the Pydantic AI seam
- Structured output extraction via the Pydantic AI seam
- Temperature validation
- Error handling and wrapping via the Pydantic AI seam
- Dialog turn execution via the Pydantic AI seam
- Concurrent execution
- Model capability / max prompt token lookups
- MCP manager pooling

Obsolete tests that exercised deleted legacy internals
(multi-turn parse recovery, SDK retry delay calculations,
Anthropic block parsing, tool schema generation, etc.) were removed
in the Pydantic AI migration; equivalent behavior is covered by the
``test_pydantic_ai_*.py`` suites.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import anthropic
import httpx2
import pytest
from anthropic.pagination import AsyncPage
from pydantic import BaseModel, PrivateAttr
from pydantic_ai import Agent
from pydantic_ai.messages import ModelRequest, ModelResponse
from pydantic_ai.models.test import TestModel

from conductor.config.schema import AgentDef, OutputField
from conductor.exceptions import ProviderError, ValidationError
from conductor.providers._pydantic_ai.compaction_window import WindowResolution
from conductor.providers.claude import (
    MAX_MODEL_LISTING_ITEMS,
    ClaudeProvider,
    _PartialModelListingError,
)


@pytest.fixture(autouse=True)
def _ensure_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide a dummy API key so ClaudeProvider construction succeeds."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")


def _build_text_agent(text: str) -> Agent[Any, str]:
    """Build a Pydantic AI text agent backed by TestModel."""
    return Agent(model=TestModel(custom_output_text=text), output_type=str)


def _build_structured_agent(model_cls: type[BaseModel], data: dict[str, Any]) -> Agent[Any, Any]:
    """Build a Pydantic AI structured-output agent backed by TestModel."""
    return Agent(
        model=TestModel(custom_output_args=data),
        output_type=model_cls,
    )


def _make_status_error(error_cls: type[Exception], status_code: int) -> Exception:
    """Build a real ``anthropic.APIStatusError`` (or subclass) for a given HTTP status."""
    request = httpx2.Request("GET", "https://example.com/v1/models")
    response = httpx2.Response(status_code, request=request)
    return error_cls(f"error {status_code}", response=response, body=None)  # type: ignore[call-arg]


class _ModelsPaginator(AsyncPage[Any]):
    """AsyncPage test double that yields model metadata from every page."""

    _pages: list[list[Any]] = PrivateAttr(default_factory=list)

    async def __aiter__(self) -> AsyncIterator[Any]:
        for page in self._pages:
            for model in page:
                yield model


class _LaterPageFailurePaginator(_ModelsPaginator):
    """AsyncPage test double that fails after the first page."""

    _failure: Exception = PrivateAttr(
        default_factory=lambda: RuntimeError("next model page failed")
    )

    async def __aiter__(self) -> AsyncIterator[Any]:
        for model in self.data:
            yield model
        raise self._failure


class _EndlessModelsPaginator(_ModelsPaginator):
    """AsyncPage test double for a proxy that never completes pagination."""

    async def __aiter__(self) -> AsyncIterator[Any]:
        for _ in range(MAX_MODEL_LISTING_ITEMS + 1):
            yield self.data[0]
        raise AssertionError("model listing was not bounded")


def _make_models_paginator(*pages: list[Any]) -> _ModelsPaginator:
    """Build an AsyncPage instance that streams the supplied pages."""
    paginator = _ModelsPaginator(data=pages[0], has_more=len(pages) > 1)
    paginator._pages = list(pages)
    return paginator


class TestClaudeProviderInitialization:
    """Tests for ClaudeProvider initialization."""

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", False)
    def test_init_raises_when_sdk_not_installed(self) -> None:
        """Test that initialization raises ProviderError when SDK not available."""
        with pytest.raises(ProviderError, match="Anthropic SDK not installed"):
            ClaudeProvider()

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    def test_init_with_default_parameters(
        self, mock_anthropic_module: Mock, mock_anthropic_class: Mock
    ) -> None:
        """Test initialization with default parameters."""
        mock_anthropic_module.__version__ = "1.15.0"
        mock_client = Mock()
        mock_client.models.list = AsyncMock(return_value=Mock(data=[]))
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()

        assert provider._default_model == "claude-sonnet-4-6"
        assert provider._default_max_tokens == 16_384
        assert provider._max_tokens_user_configured is False
        assert provider._timeout == 600.0
        assert provider._sdk_version == "1.15.0"
        mock_anthropic_class.assert_called_once()

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    def test_init_with_custom_parameters(
        self, mock_anthropic_module: Mock, mock_anthropic_class: Mock
    ) -> None:
        """Test initialization with custom parameters."""
        mock_anthropic_module.__version__ = "1.15.0"
        mock_client = Mock()
        mock_client.models.list = AsyncMock(return_value=Mock(data=[]))
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider(
            api_key="test-key",
            model="claude-3-opus-20240229",
            temperature=0.5,
            max_tokens=4096,
            timeout=300.0,
        )

        assert provider._api_key == "test-key"
        assert provider._default_model == "claude-3-opus-20240229"
        assert provider._default_temperature == 0.5
        assert provider._default_max_tokens == 4096
        assert provider._max_tokens_user_configured is True
        assert provider._timeout == 300.0

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    def test_init_with_both_credentials_warns(
        self,
        mock_anthropic_module: Mock,
        mock_anthropic_class: Mock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Both api_key and auth_token must log a both-headers-sent warning."""
        # Requirement: when both credentials reach the SDK client, Conductor
        # warns instead of silently shipping X-Api-Key + Authorization: Bearer
        # on every request (parity with the Copilot provider warning).
        mock_anthropic_module.__version__ = "1.15.0"
        mock_client = Mock()
        mock_client.models.list = AsyncMock(return_value=Mock(data=[]))
        mock_anthropic_class.return_value = mock_client

        with caplog.at_level("WARNING"):
            ClaudeProvider(api_key="sk-key", auth_token="bearer-token")

        assert any("Both api_key and auth_token" in r.message for r in caplog.records)

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    def test_init_with_both_env_credentials_warns(
        self,
        mock_anthropic_module: Mock,
        mock_anthropic_class: Mock,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Both credentials from the environment alone must also warn."""
        # Requirement: the SDK resolves env credentials internally, so an
        # env-only dual setup would otherwise send both headers before any
        # agent execution warning could fire.
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-env")
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "env-token")
        mock_anthropic_module.__version__ = "1.15.0"
        mock_client = Mock()
        mock_client.models.list = AsyncMock(return_value=Mock(data=[]))
        mock_anthropic_class.return_value = mock_client

        with caplog.at_level("WARNING"):
            ClaudeProvider()

        assert any("Both api_key and auth_token" in r.message for r in caplog.records)

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @patch("conductor.providers.claude.logger")
    def test_sdk_version_warning_old_version(
        self,
        mock_logger: Mock,
        mock_anthropic_module: Mock,
        mock_anthropic_class: Mock,
    ) -> None:
        """Versions below 1.12.1 warn about unsupported SDK behavior."""
        mock_anthropic_module.__version__ = "1.12.0"
        mock_client = Mock()
        mock_client.models.list = AsyncMock(return_value=Mock(data=[]))
        mock_anthropic_class.return_value = mock_client

        ClaudeProvider()

        warning_calls = [call[0][0] for call in mock_logger.warning.call_args_list]
        assert any("1.12.0" in call and "older than 1.12.1" in call for call in warning_calls)

    @pytest.mark.parametrize("version", ["1.12.1", "1.15.0", "2.0.0"])
    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @patch("conductor.providers.claude.logger")
    def test_sdk_version_supported_range_does_not_warn(
        self,
        mock_logger: Mock,
        mock_anthropic_module: Mock,
        mock_anthropic_class: Mock,
        monkeypatch: pytest.MonkeyPatch,
        version: str,
    ) -> None:
        # Requirement: every SDK version in >=1.12.1,<3 initializes without a range warning.
        monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
        mock_anthropic_module.__version__ = version
        mock_client = Mock()
        mock_client.models.list = AsyncMock(return_value=Mock(data=[]))
        mock_anthropic_class.return_value = mock_client

        ClaudeProvider()

        mock_logger.warning.assert_not_called()

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @patch("conductor.providers.claude.logger")
    def test_sdk_version_warning_future_version(
        self,
        mock_logger: Mock,
        mock_anthropic_module: Mock,
        mock_anthropic_class: Mock,
    ) -> None:
        """SDK 3.0.0 warns that it exceeds the supported range."""
        mock_anthropic_module.__version__ = "3.0.0"
        mock_client = Mock()
        mock_client.models.list = AsyncMock(return_value=Mock(data=[]))
        mock_anthropic_class.return_value = mock_client

        ClaudeProvider()

        warning_calls = [call[0][0] for call in mock_logger.warning.call_args_list]
        assert any("3.0.0" in call and ">= 3.0.0" in call for call in warning_calls)

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @patch("conductor.providers.claude.logger")
    def test_sdk_version_unparseable_logs_debug_without_warning(
        self,
        mock_logger: Mock,
        mock_anthropic_module: Mock,
        mock_anthropic_class: Mock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Requirement: malformed SDK metadata remains non-fatal and is visible at debug level.
        monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
        mock_anthropic_module.__version__ = "not-a-version"
        mock_client = Mock()
        mock_client.models.list = AsyncMock(return_value=Mock(data=[]))
        mock_anthropic_class.return_value = mock_client

        ClaudeProvider()

        mock_logger.warning.assert_not_called()
        debug_calls = [call[0][0] for call in mock_logger.debug.call_args_list]
        assert any("Could not parse SDK version: not-a-version" in call for call in debug_calls)


class TestModelVerification:
    """Tests for model availability verification."""

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @patch("conductor.providers.claude.logger")
    @pytest.mark.asyncio
    async def test_model_verification_lists_available_models(
        self,
        mock_logger: Mock,
        mock_anthropic_module: Mock,
        mock_anthropic_class: Mock,
    ) -> None:
        """Test that available models are listed and logged."""
        mock_anthropic_module.__version__ = "1.15.0"
        mock_client = Mock()

        mock_model1 = Mock()
        mock_model1.id = "claude-3-5-sonnet-latest"
        mock_model2 = Mock()
        mock_model2.id = "claude-3-opus-20240229"
        mock_client.models.list = AsyncMock(return_value=Mock(data=[mock_model1, mock_model2]))
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        await provider.validate_connection()

        assert mock_client.models.list.call_count == 1

        info_calls = [call[0][0] for call in mock_logger.info.call_args_list]
        assert any("Available Claude models" in call for call in info_calls)

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @patch("conductor.providers.claude.logger")
    @pytest.mark.asyncio
    async def test_model_verification_warns_unavailable_model(
        self,
        mock_logger: Mock,
        mock_anthropic_module: Mock,
        mock_anthropic_class: Mock,
    ) -> None:
        """Requirement: an explicitly requested model missing from the listing warns."""
        mock_anthropic_module.__version__ = "1.15.0"
        mock_client = Mock()

        mock_model = Mock()
        mock_model.id = "claude-3-opus-20240229"
        mock_client.models.list = AsyncMock(return_value=Mock(data=[mock_model]))
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider(model="claude-sonnet-4-20250514")
        await provider.validate_connection()

        mock_logger.warning.assert_called()
        warning_calls = [call[0][0] for call in mock_logger.warning.call_args_list]
        assert any("not in the list of available models" in call for call in warning_calls)

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @patch("conductor.providers.claude.logger")
    @pytest.mark.asyncio
    async def test_model_verification_does_not_warn_for_fallback_default(
        self,
        mock_logger: Mock,
        mock_anthropic_module: Mock,
        mock_anthropic_class: Mock,
    ) -> None:
        """Requirement: a hardcoded default missing from the listing never warns.

        Per-agent ``model:`` overrides may make the provider default unused,
        so warning about it (e.g. on a gateway whose listing omits it) is a
        false positive.
        """
        mock_anthropic_module.__version__ = "1.15.0"
        mock_client = Mock()

        mock_model = Mock()
        mock_model.id = "claude-3-opus-20240229"
        mock_client.models.list = AsyncMock(return_value=Mock(data=[mock_model]))
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        await provider.validate_connection()

        warning_calls = [call[0][0] for call in mock_logger.warning.call_args_list]
        assert not any("not in the list of available models" in call for call in warning_calls)


class TestConnectionValidation:
    """Tests for connection validation."""

    async def test_sanitized_hints_for_rejected_key_no_key_network_and_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = "sk-ant-fake-secret-never-print"
        monkeypatch.setenv("ANTHROPIC_API_KEY", fake)
        provider = ClaudeProvider()
        request = httpx2.Request(
            "GET", "https://example.com/v1/models", headers={"x-api-key": fake}
        )
        response = httpx2.Response(401, request=request, json={"error": fake})
        failure = anthropic.AuthenticationError(fake, response=response, body={"error": fake})
        monkeypatch.setattr(provider, "_fetch_all_model_infos", AsyncMock(side_effect=failure))
        assert await provider.validate_connection() is False
        hint = provider.connection_error_hint
        assert hint is not None
        assert "rejected" in hint
        assert "auth_mode: subscription" in hint
        assert fake not in hint
        monkeypatch.delenv("ANTHROPIC_API_KEY")
        monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
        assert await provider.validate_connection() is False
        hint = provider.connection_error_hint
        assert hint is not None and "rejected" in hint
        assert "ANTHROPIC_API_KEY" in hint
        missing = ClaudeProvider(resolve_environment=False)
        monkeypatch.setattr(missing, "_fetch_all_model_infos", AsyncMock(side_effect=failure))
        assert await missing.validate_connection() is False
        assert "No Anthropic credential" in (missing.connection_error_hint or "")
        assert "ANTHROPIC_API_KEY" not in (missing.connection_error_hint or "")
        monkeypatch.setattr(
            provider, "_fetch_all_model_infos", AsyncMock(side_effect=TimeoutError(fake))
        )
        assert await provider.validate_connection() is False
        hint = provider.connection_error_hint
        assert hint is not None and "timed out" in hint
        assert fake not in hint
        monkeypatch.setattr(
            provider,
            "_fetch_all_model_infos",
            AsyncMock(side_effect=anthropic.APIConnectionError(request=request)),
        )
        assert await provider.validate_connection() is False
        hint = provider.connection_error_hint
        assert hint is not None and "network" in hint
        assert fake not in hint
        monkeypatch.setattr(provider, "_fetch_all_model_infos", AsyncMock(return_value=[]))
        assert await provider.validate_connection() is True
        assert provider.connection_error_hint is None

    async def test_explicit_and_gateway_403_advice_is_scoped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = "private-credential"
        monkeypatch.setenv("ANTHROPIC_API_KEY", fake)
        request = httpx2.Request("GET", "https://gateway.invalid/v1/models")
        response = httpx2.Response(403, request=request, json={"error": fake})
        failure = anthropic.PermissionDeniedError(fake, response=response, body={"error": fake})
        for kwargs in ({"api_key": fake}, {"base_url": "https://gateway.invalid"}):
            provider = ClaudeProvider(**kwargs)
            monkeypatch.setattr(provider, "_fetch_all_model_infos", AsyncMock(side_effect=failure))
            assert await provider.validate_connection() is False
            hint = provider.connection_error_hint
            assert hint is not None and "permissions" in hint
            assert "rejected" not in hint
            assert fake not in hint and "gateway.invalid" not in hint
            assert ("ANTHROPIC_API_KEY" in hint) is ("base_url" in kwargs)
            assert ("auth_mode: subscription" in hint) is ("base_url" not in kwargs)

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @pytest.mark.asyncio
    async def test_validate_connection_success(
        self, mock_anthropic_module: Mock, mock_anthropic_class: Mock
    ) -> None:
        """Test successful connection validation."""
        mock_anthropic_module.__version__ = "1.15.0"
        mock_client = Mock()
        mock_client.models.list = AsyncMock(return_value=Mock(data=[]))
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        result = await provider.validate_connection()

        assert result is True

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @pytest.mark.asyncio
    async def test_validate_connection_failure(
        self, mock_anthropic_module: Mock, mock_anthropic_class: Mock
    ) -> None:
        """A bare non-HTTP exception (no status_code, not a connection error) still fails
        startup — there is no positive evidence the endpoint merely lacks /v1/models."""
        mock_anthropic_module.__version__ = "1.15.0"
        mock_client = Mock()
        mock_client.models.list = AsyncMock(side_effect=Exception("API key invalid"))
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        result = await provider.validate_connection()

        assert result is False

    @pytest.mark.asyncio
    async def test_validate_connection_no_client_returns_false(self) -> None:
        """No client at all (e.g. SDK unavailable at construction) fails immediately."""
        with (
            patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True),
            patch("conductor.providers.claude.AsyncAnthropic"),
            patch("conductor.providers.claude.anthropic") as mock_anthropic_module,
        ):
            mock_anthropic_module.__version__ = "1.15.0"
            provider = ClaudeProvider()
        provider._client = None

        assert await provider.validate_connection() is False

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @patch("conductor.providers.claude.logger")
    @pytest.mark.asyncio
    async def test_validate_connection_404_is_inconclusive_not_fatal(
        self, mock_logger: Mock, mock_anthropic_module: Mock, mock_anthropic_class: Mock
    ) -> None:
        """404 from models.list() (Azure AI Foundry, issue #455) doesn't fail startup."""
        mock_anthropic_module.__version__ = "1.15.0"
        mock_client = Mock()
        mock_client.models.list = AsyncMock(
            side_effect=_make_status_error(anthropic.NotFoundError, 404)
        )
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        result = await provider.validate_connection()

        assert result is True
        assert mock_logger.warning.called
        warning_calls = [call[0][0] for call in mock_logger.warning.call_args_list]
        assert any("404" in call and "/v1/models" in call for call in warning_calls)

    @pytest.mark.parametrize(
        ("error_cls", "status_code"),
        [
            (anthropic.BadRequestError, 400),
            (anthropic.RateLimitError, 429),
            (anthropic.APIStatusError, 500),
            (anthropic.APIStatusError, 501),
            (anthropic.APIStatusError, 405),
        ],
    )
    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @pytest.mark.asyncio
    async def test_validate_connection_other_http_status_is_inconclusive(
        self,
        mock_anthropic_module: Mock,
        mock_anthropic_class: Mock,
        error_cls: type[Exception],
        status_code: int,
    ) -> None:
        """Any HTTP status other than 401/403 from models.list() is inconclusive, not fatal."""
        mock_anthropic_module.__version__ = "1.15.0"
        mock_client = Mock()
        mock_client.models.list = AsyncMock(side_effect=_make_status_error(error_cls, status_code))
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        assert await provider.validate_connection() is True

    @pytest.mark.parametrize(
        ("error_cls", "status_code"),
        [
            (anthropic.AuthenticationError, 401),
            (anthropic.PermissionDeniedError, 403),
        ],
    )
    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @pytest.mark.asyncio
    async def test_validate_connection_rejected_credentials_fails(
        self,
        mock_anthropic_module: Mock,
        mock_anthropic_class: Mock,
        error_cls: type[Exception],
        status_code: int,
    ) -> None:
        """Rejected credentials (401/403) from models.list() still fail startup."""
        mock_anthropic_module.__version__ = "1.15.0"
        mock_client = Mock()
        mock_client.models.list = AsyncMock(side_effect=_make_status_error(error_cls, status_code))
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        assert await provider.validate_connection() is False

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @pytest.mark.asyncio
    async def test_validate_connection_unreachable_host_fails(
        self, mock_anthropic_module: Mock, mock_anthropic_class: Mock
    ) -> None:
        """An unreachable host (APIConnectionError, no status code) still fails startup."""
        mock_anthropic_module.__version__ = "1.15.0"
        mock_client = Mock()
        mock_client.models.list = AsyncMock(
            side_effect=anthropic.APIConnectionError(
                request=httpx2.Request("GET", "https://example.invalid/v1/models")
            )
        )
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        assert await provider.validate_connection() is False

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @pytest.mark.asyncio
    async def test_validate_connection_duck_typed_gateway_status_is_inconclusive(
        self, mock_anthropic_module: Mock, mock_anthropic_class: Mock
    ) -> None:
        """A gateway wrapper exposing only `.response.status_code` is still classified
        (e.g. an httpx2.HTTPStatusError raised by a proxy layer in front of the SDK)."""
        mock_anthropic_module.__version__ = "1.15.0"

        class _GatewayError(Exception):
            def __init__(self) -> None:
                super().__init__("upstream returned 404")
                self.response = Mock(status_code=404)

        mock_client = Mock()
        mock_client.models.list = AsyncMock(side_effect=_GatewayError())
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        assert await provider.validate_connection() is True

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @pytest.mark.asyncio
    async def test_validate_connection_duck_typed_string_status_fails_closed(
        self, mock_anthropic_module: Mock, mock_anthropic_class: Mock
    ) -> None:
        """A stringified status_code (e.g. "401" from a proxy wrapper) must not fail open.

        `"401" in (401, 403)` is `False`, so without narrowing to `int` this would
        be misclassified as inconclusive and return `True` for a rejected credential.
        """
        mock_anthropic_module.__version__ = "1.15.0"

        class _StringStatusError(Exception):
            def __init__(self) -> None:
                super().__init__("unauthorized")
                self.response = Mock(status_code="401")

        mock_client = Mock()
        mock_client.models.list = AsyncMock(side_effect=_StringStatusError())
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        assert await provider.validate_connection() is False

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @pytest.mark.asyncio
    async def test_validate_connection_duck_typed_status_code_attribute_401_fails_closed(
        self, mock_anthropic_module: Mock, mock_anthropic_class: Mock
    ) -> None:
        """A duck-typed integer status_code set directly on the exception (no
        `.response`) must still be checked against the 401/403 rule."""
        mock_anthropic_module.__version__ = "1.15.0"

        class _DirectStatusError(Exception):
            def __init__(self) -> None:
                super().__init__("unauthorized")
                self.status_code = 401

        mock_client = Mock()
        mock_client.models.list = AsyncMock(side_effect=_DirectStatusError())
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        assert await provider.validate_connection() is False


class TestCloseMethod:
    """Tests for resource cleanup."""

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @pytest.mark.asyncio
    async def test_close_clears_client(
        self, mock_anthropic_module: Mock, mock_anthropic_class: Mock
    ) -> None:
        """Test that close() clears the client reference."""
        mock_anthropic_module.__version__ = "1.15.0"
        mock_client = Mock()
        mock_client.models.list = AsyncMock(return_value=Mock(data=[]))
        mock_client.close = AsyncMock()
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        assert provider._client is not None
        provider._model_listing_unavailable = True
        provider._model_listing_unavailable_warned = True

        await provider.close()
        assert provider._client is None
        # Requirement: closing resets unavailable-listing state for a later reinitialization.
        assert provider._model_listing_unavailable is False
        assert provider._model_listing_unavailable_warned is False


class TestBasicExecution:
    """Tests for basic message execution via the Pydantic AI seam."""

    @pytest.mark.asyncio
    async def test_execute_simple_message(self) -> None:
        """execute() returns text output from a TestModel-backed agent."""
        provider = ClaudeProvider(api_key="test-key")

        with (
            patch.object(provider, "_get_mcp_manager_for_cwd", return_value=None),
            patch(
                "conductor.providers._pydantic_ai.agent_builder.build_agent",
                return_value=_build_text_agent("Hello, world!"),
            ) as mock_build_agent,
        ):
            agent = AgentDef(name="test", prompt="Say hello")
            result = await provider.execute(
                agent=agent,
                context={},
                rendered_prompt="Say hello",
            )

        assert result.content == {"result": "Hello, world!"}
        assert result.partial is False
        assert result.model == "test"
        assert result.tokens_used is not None
        assert result.input_tokens is not None
        assert result.output_tokens is not None
        assert mock_build_agent.call_args.kwargs["agent"] is agent
        assert mock_build_agent.call_args.kwargs["rendered_prompt"] == "Say hello"

    @pytest.mark.asyncio
    async def test_execute_with_agent_model(self) -> None:
        """Agent-level model overrides the provider default in build_agent."""
        provider = ClaudeProvider(api_key="test-key")

        with (
            patch.object(provider, "_get_mcp_manager_for_cwd", return_value=None),
            patch(
                "conductor.providers._pydantic_ai.agent_builder.build_agent",
                return_value=_build_text_agent("Response"),
            ) as mock_build_agent,
        ):
            agent = AgentDef(
                name="test",
                prompt="Test",
                model="claude-3-opus-20240229",
            )
            result = await provider.execute(
                agent=agent,
                context={},
                rendered_prompt="Test",
            )

        assert result.model == "test"
        assert mock_build_agent.call_args.kwargs["agent"].model == "claude-3-opus-20240229"

    @pytest.mark.asyncio
    async def test_execute_with_temperature(self) -> None:
        """Provider temperature is forwarded to build_agent defaults."""
        provider = ClaudeProvider(api_key="test-key", temperature=0.7)

        with (
            patch.object(provider, "_get_mcp_manager_for_cwd", return_value=None),
            patch(
                "conductor.providers._pydantic_ai.agent_builder.build_agent",
                return_value=_build_text_agent("Response"),
            ) as mock_build_agent,
        ):
            agent = AgentDef(name="test", prompt="Test")
            await provider.execute(
                agent=agent,
                context={},
                rendered_prompt="Test",
            )

        assert mock_build_agent.call_args.kwargs["default_temperature"] == 0.7


class TestStructuredOutput:
    """Tests for structured output via the Pydantic AI seam."""

    @pytest.mark.asyncio
    async def test_execute_with_structured_output(self) -> None:
        """execute() returns validated structured output from a Pydantic model."""
        provider = ClaudeProvider(api_key="test-key")

        class AnswerModel(BaseModel):
            answer: str
            confidence: float

        with (
            patch.object(provider, "_get_mcp_manager_for_cwd", return_value=None),
            patch(
                "conductor.providers._pydantic_ai.agent_builder.build_agent",
                return_value=_build_structured_agent(
                    AnswerModel, {"answer": "42", "confidence": 0.95}
                ),
            ),
        ):
            agent = AgentDef(
                name="test",
                prompt="Answer question",
                output={
                    "answer": OutputField(type="string"),
                    "confidence": OutputField(type="number"),
                },
            )
            result = await provider.execute(
                agent=agent,
                context={},
                rendered_prompt="What is the answer?",
            )

        assert result.content == {"answer": "42", "confidence": 0.95}
        assert result.partial is False

    @pytest.mark.asyncio
    async def test_execute_with_json_fallback(self) -> None:
        """execute() falls back to JSON parsing when the model returns text."""
        provider = ClaudeProvider(api_key="test-key")

        text_response = '```json\n{"answer": "Paris", "country": "France"}\n```'

        with (
            patch.object(provider, "_get_mcp_manager_for_cwd", return_value=None),
            patch(
                "conductor.providers._pydantic_ai.agent_builder.build_agent",
                return_value=_build_text_agent(text_response),
            ),
        ):
            agent = AgentDef(
                name="test",
                prompt="Answer",
                output={
                    "answer": OutputField(type="string"),
                    "country": OutputField(type="string"),
                },
            )
            result = await provider.execute(
                agent=agent,
                context={},
                rendered_prompt="What is the capital of France?",
            )

        assert result.content == {"answer": "Paris", "country": "France"}


class TestTemperatureValidation:
    """Tests for temperature validation behavior."""

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @pytest.mark.asyncio
    async def test_temperature_above_1_0_raises_validation_error(
        self, mock_anthropic_module: Mock, mock_anthropic_class: Mock
    ) -> None:
        """Test that provider raises ValidationError for temperature > 1.0."""
        mock_anthropic_module.__version__ = "1.15.0"
        mock_client = Mock()
        mock_client.models.list = AsyncMock(return_value=Mock(data=[]))
        mock_anthropic_class.return_value = mock_client

        with pytest.raises(ValidationError) as exc_info:
            ClaudeProvider(temperature=1.5)

        assert "between 0.0 and 1.0" in str(exc_info.value)


class TestErrorHandling:
    """Tests for error handling and wrapping via the Pydantic AI seam."""

    @pytest.mark.asyncio
    async def test_api_error_wrapped_as_provider_error(self) -> None:
        """Test that API errors are wrapped as ProviderError."""
        provider = ClaudeProvider(api_key="test-key")

        async def failing_run(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("API error")

        with (
            patch.object(provider, "_get_mcp_manager_for_cwd", return_value=None),
            patch(
                "conductor.providers._pydantic_ai.agent_builder.build_agent",
                return_value=_build_text_agent("never"),
            ),
            patch(
                "conductor.providers._pydantic_ai.interrupt.run_with_interrupt",
                side_effect=failing_run,
            ),
        ):
            agent = AgentDef(name="test", prompt="Test")
            with pytest.raises(ProviderError) as exc_info:
                await provider.execute(
                    agent=agent,
                    context={},
                    rendered_prompt="Test",
                )

        assert "API error" in str(exc_info.value)
        assert exc_info.value.is_retryable is False

    @pytest.mark.asyncio
    async def test_validation_error_for_missing_output_fields(self) -> None:
        """Test that missing output fields raise ValidationError."""
        provider = ClaudeProvider(api_key="test-key")

        class AnswerModel(BaseModel):
            answer: str

        with (
            patch.object(provider, "_get_mcp_manager_for_cwd", return_value=None),
            patch(
                "conductor.providers._pydantic_ai.agent_builder.build_agent",
                return_value=_build_structured_agent(AnswerModel, {"answer": "42"}),
            ),
        ):
            agent = AgentDef(
                name="test",
                prompt="Test",
                output={
                    "answer": OutputField(type="string"),
                    "confidence": OutputField(type="number"),
                },
            )
            with pytest.raises(ValidationError) as exc_info:
                await provider.execute(
                    agent=agent,
                    context={},
                    rendered_prompt="Test",
                )

        assert "Missing required output field: confidence" in str(exc_info.value)


class TestConcurrentExecution:
    """Tests for concurrent execution scenarios."""

    @pytest.mark.asyncio
    async def test_concurrent_execute_calls(self) -> None:
        """Multiple concurrent execute() calls complete independently."""
        provider = ClaudeProvider(api_key="test-key")

        with patch.object(provider, "_get_mcp_manager_for_cwd", return_value=None):
            agent1 = AgentDef(name="test1", prompt="Hello 1")
            agent2 = AgentDef(name="test2", prompt="Hello 2")
            agent3 = AgentDef(name="test3", prompt="Hello 3")

            call_count = 0

            def make_agent(**kwargs: Any) -> Agent[Any, str]:
                nonlocal call_count
                call_count += 1
                return _build_text_agent(f"Response {call_count}")

            with patch(
                "conductor.providers._pydantic_ai.agent_builder.build_agent",
                side_effect=make_agent,
            ):
                results = await asyncio.gather(
                    provider.execute(agent=agent1, context={}, rendered_prompt="Hello 1"),
                    provider.execute(agent=agent2, context={}, rendered_prompt="Hello 2"),
                    provider.execute(agent=agent3, context={}, rendered_prompt="Hello 3"),
                )

        assert len(results) == 3
        assert {r.content["result"] for r in results} == {"Response 1", "Response 2", "Response 3"}
        assert all(r.tokens_used is not None for r in results)
        assert call_count == 3


class TestClaudeExecuteDialogTurn:
    """Tests for Claude provider dialog-turn API via the Pydantic AI seam."""

    @pytest.mark.asyncio
    async def test_dialog_turn_keeps_4096_output_cap(self) -> None:
        """Requirement: dialog turns retain their dedicated 4096-token output cap."""
        provider = ClaudeProvider(api_key="test-key")

        async def fake_run(*args: Any, **kwargs: Any) -> Any:
            class FakeResult:
                output = "the reply"
                usage = None

            return FakeResult()

        with (
            patch("conductor.providers._pydantic_ai.agent_builder._resolve_anthropic_model"),
            patch("pydantic_ai.Agent") as mock_agent_cls,
        ):
            mock_agent_cls.return_value.run = AsyncMock(side_effect=fake_run)
            await provider.execute_dialog_turn("system", "hello")

        model_settings = mock_agent_cls.call_args.kwargs["model_settings"]
        assert model_settings["max_tokens"] == 4096

    @pytest.mark.asyncio
    async def test_dialog_turn_empty_history_sends_only_current_message(self) -> None:
        """Empty history -> run is called with only the current user message."""
        provider = ClaudeProvider(api_key="test-key")

        async def fake_run(*args: Any, **kwargs: Any) -> Any:
            class FakeResult:
                output = "the reply"
                usage = None

            return FakeResult()

        with (
            patch(
                "conductor.providers._pydantic_ai.agent_builder._resolve_anthropic_model"
            ) as mock_resolve_model,
            patch("pydantic_ai.Agent") as mock_agent_cls,
        ):
            mock_agent = mock_agent_cls.return_value
            mock_agent.run = AsyncMock(side_effect=fake_run)
            result = await provider.execute_dialog_turn(
                system_prompt="be a helpful assistant",
                user_message="hello",
                history=[],
            )

        assert result == "the reply"
        kwargs = mock_agent.run.call_args.kwargs
        assert kwargs["user_prompt"] == "hello"
        assert kwargs.get("message_history") == []
        assert mock_resolve_model.call_args.kwargs["agent"].model == "claude-sonnet-4-6"

    @pytest.mark.asyncio
    async def test_dialog_turn_multi_turn_history_preserved_in_order(self) -> None:
        """Multi-turn history is appended in order, with current message last."""
        provider = ClaudeProvider(api_key="test-key")

        async def fake_run(*args: Any, **kwargs: Any) -> Any:
            class FakeResult:
                output = "ack"
                usage = None

            return FakeResult()

        with (
            patch(
                "conductor.providers._pydantic_ai.agent_builder._resolve_anthropic_model"
            ) as mock_resolve_model,
            patch("pydantic_ai.Agent") as mock_agent_cls,
        ):
            mock_agent = mock_agent_cls.return_value
            mock_agent.run = AsyncMock(side_effect=fake_run)
            await provider.execute_dialog_turn(
                system_prompt="sys",
                user_message="third user msg",
                history=[
                    {"role": "user", "content": "first"},
                    {"role": "assistant", "content": "second"},
                ],
            )

        history = mock_agent.run.call_args.kwargs["message_history"]
        assert len(history) == 2
        assert isinstance(history[0], ModelRequest)
        assert history[0].parts[0].content == "first"
        assert isinstance(history[1], ModelResponse)
        assert history[1].parts[0].content == "second"
        assert mock_resolve_model.call_args.kwargs["agent"].model == "claude-sonnet-4-6"

    @pytest.mark.asyncio
    async def test_dialog_turn_model_override_used(self) -> None:
        """model arg overrides the provider default."""
        provider = ClaudeProvider(api_key="test-key")

        captured_model: Any = None

        async def fake_run(*args: Any, **kwargs: Any) -> Any:
            class FakeResult:
                output = "x"
                usage = None

            return FakeResult()

        def capture_model(*args: Any, **kwargs: Any) -> Any:
            nonlocal captured_model
            captured_model = args[0] if args else kwargs.get("agent")
            return Mock()

        with (
            patch(
                "conductor.providers._pydantic_ai.agent_builder._resolve_anthropic_model",
                side_effect=capture_model,
            ),
            patch("pydantic_ai.Agent") as mock_agent_cls,
        ):
            mock_agent = mock_agent_cls.return_value
            mock_agent.run = fake_run
            await provider.execute_dialog_turn(
                system_prompt="sys",
                user_message="hi",
                history=None,
                model="claude-3-opus-20240229",
            )

        assert captured_model.model == "claude-3-opus-20240229"

    @pytest.mark.asyncio
    async def test_dialog_turn_error_wrapped_as_provider_error(self) -> None:
        """SDK errors propagate as ProviderError, not bare exceptions."""
        provider = ClaudeProvider(api_key="test-key")

        with (
            patch("conductor.providers._pydantic_ai.agent_builder._resolve_anthropic_model"),
            patch("pydantic_ai.Agent") as mock_agent_cls,
        ):
            mock_agent = mock_agent_cls.return_value
            mock_agent.run = AsyncMock(side_effect=RuntimeError("api down"))
            with pytest.raises(ProviderError, match="api down"):
                await provider.execute_dialog_turn(
                    system_prompt="sys",
                    user_message="hi",
                    history=[],
                )

    @pytest.mark.asyncio
    async def test_dialog_turn_rejects_non_thinking_model_with_reasoning(self) -> None:
        """execute_dialog_turn() raises ValidationError for reasoning on non-thinking models."""
        provider = ClaudeProvider(api_key="test-key", default_reasoning_effort="medium")

        with (
            patch("conductor.providers._pydantic_ai.agent_builder._resolve_anthropic_model"),
            patch("pydantic_ai.Agent") as mock_agent_cls,
        ):
            mock_agent = mock_agent_cls.return_value
            mock_agent.run = AsyncMock(return_value=Mock(output="x"))
            with pytest.raises(ValidationError, match="extended thinking"):
                await provider.execute_dialog_turn(
                    system_prompt="sys",
                    user_message="hi",
                    model="claude-3-5-sonnet-latest",
                )

            mock_agent.run.assert_not_awaited()


@patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
@patch("conductor.providers.claude.AsyncAnthropic")
class TestClaudeModelsPagination:
    """Model-listing consumers read all pages emitted by the Anthropic SDK."""

    @pytest.mark.parametrize("status_code", [None, 503, "503", True])
    async def test_fleet_partial_model_logs_only_type_and_integer_status(
        self, mock_anthropic_class: Mock, caplog: pytest.LogCaptureFixture, status_code: Any
    ) -> None:
        from conductor.providers import diagnostics

        sentinel = "private-model-response-never-print"
        failure = RuntimeError(sentinel)
        if status_code is not None:
            failure.status_code = status_code  # type: ignore[attr-defined]
        model = Mock(id="claude-haiku-4-5", max_input_tokens=200_000, max_tokens=8_192)
        page = _LaterPageFailurePaginator(data=[model], has_more=True)
        page._failure = failure
        client = Mock()
        client.models.list = AsyncMock(return_value=page)
        mock_anthropic_class.return_value = client

        with caplog.at_level(logging.WARNING):
            diag = await diagnostics.gather_provider("claude", check=True, list_models=True)
        assert diag.connection_ok is True
        assert diag.models is not None and [item.id for item in diag.models] == [model.id]
        assert sentinel not in str(diag)
        assert sentinel not in caplog.text
        records = [record for record in caplog.records if "from completed pages" in record.message]
        assert len(records) == 2
        assert all(
            "RuntimeError" in record.message and "1 model(s)" in record.message
            for record in records
        )
        assert all(("503" in record.message) is (type(status_code) is int) for record in records)
        assert all(record.exc_info is None for record in records)

    @pytest.mark.parametrize("status_code", [None, 503])
    async def test_lazy_model_cache_partial_failure_logs_only_type_and_integer_status(
        self, mock_anthropic_class: Mock, caplog: pytest.LogCaptureFixture, status_code: int | None
    ) -> None:
        sentinel = "private-cache-response-never-print"
        failure = RuntimeError(sentinel)
        if status_code is not None:
            failure.status_code = status_code  # type: ignore[attr-defined]
        model = Mock(id="claude-haiku-4-5", max_input_tokens=200_000, max_tokens=8_192)
        page = _LaterPageFailurePaginator(data=[model], has_more=True)
        page._failure = failure
        client = Mock()
        client.models.list = AsyncMock(return_value=page)
        mock_anthropic_class.return_value = client

        with caplog.at_level(logging.WARNING):
            assert await ClaudeProvider().get_max_prompt_tokens(model.id) == 200_000
        assert sentinel not in caplog.text
        records = [
            record for record in caplog.records if "model listing incomplete" in record.message
        ]
        assert len(records) == 1
        assert "RuntimeError" in records[0].message and "1 model(s)" in records[0].message
        assert ("503" in records[0].message) is (status_code is not None)
        assert records[0].exc_info is None

    @pytest.mark.asyncio
    async def test_validate_connection_caches_model_metadata_from_later_page(
        self, mock_anthropic_class: Mock
    ) -> None:
        # Requirement: connection validation uses model limits from every API page.
        first_page_model = Mock(id="claude-haiku-4-5", max_input_tokens=200_000, max_tokens=8_192)
        later_page_model = Mock(
            id="claude-sonnet-4-5",
            max_input_tokens=1_000_000,
            max_tokens=64_000,
        )
        mock_client = Mock()
        mock_client.models.list = AsyncMock(
            return_value=_make_models_paginator([first_page_model], [later_page_model])
        )
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()

        assert await provider.validate_connection() is True
        assert await provider.get_max_prompt_tokens("claude-sonnet-4-5") == 1_000_000
        assert await provider.get_max_output_tokens("claude-sonnet-4-5") == 64_000
        mock_client.models.list.assert_awaited_once_with(limit=100)

    @pytest.mark.asyncio
    async def test_model_cache_uses_metadata_from_later_page(
        self, mock_anthropic_class: Mock
    ) -> None:
        # Requirement: lazy limit caching retains a model returned on the second API page.
        first_page_model = Mock(id="claude-haiku-4-5", max_input_tokens=200_000, max_tokens=8_192)
        later_page_model = Mock(id="claude-opus-4-5", max_input_tokens=1_000_000, max_tokens=32_000)
        mock_client = Mock()
        mock_client.models.list = AsyncMock(
            return_value=_make_models_paginator([first_page_model], [later_page_model])
        )
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()

        assert await provider.get_max_prompt_tokens("claude-opus-4-5") == 1_000_000
        assert await provider.get_max_output_tokens("claude-opus-4-5") == 32_000
        mock_client.models.list.assert_awaited_once_with(limit=100)

    @pytest.mark.asyncio
    async def test_list_models_returns_ids_from_all_pages(self, mock_anthropic_class: Mock) -> None:
        # Requirement: diagnostic model listing contains IDs from every API page.
        first_page_model = Mock(id="claude-haiku-4-5")
        later_page_model = Mock(id="claude-sonnet-4-5")
        mock_client = Mock()
        mock_client.models.list = AsyncMock(
            return_value=_make_models_paginator([first_page_model], [later_page_model])
        )
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()

        assert await provider.list_models() == ["claude-haiku-4-5", "claude-sonnet-4-5"]
        mock_client.models.list.assert_awaited_once_with(limit=100)

    @pytest.mark.asyncio
    @patch("conductor.providers.claude.logger")
    async def test_validate_connection_keeps_partial_result_after_later_page_failure(
        self, mock_logger: Mock, mock_anthropic_class: Mock
    ) -> None:
        # Requirement: a later paginator failure warns without discarding the first page.
        first_page_model = Mock(id="claude-haiku-4-5", max_input_tokens=200_000, max_tokens=8_192)
        mock_client = Mock()
        mock_client.models.list = AsyncMock(
            return_value=_LaterPageFailurePaginator(data=[first_page_model], has_more=True)
        )
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()

        assert await provider.validate_connection() is True
        assert await provider.get_max_prompt_tokens("claude-haiku-4-5") == 200_000
        assert mock_logger.warning.called

    @pytest.mark.asyncio
    async def test_model_cache_discards_partial_result_after_later_page_failure(
        self, mock_anthropic_class: Mock, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Requirement: lazy caching retains models from completed paginator pages after an error.
        first_page_model = Mock(id="claude-haiku-4-5", max_input_tokens=200_000, max_tokens=8_192)
        mock_client = Mock()
        mock_client.models.list = AsyncMock(
            return_value=_LaterPageFailurePaginator(data=[first_page_model], has_more=True)
        )
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()

        with caplog.at_level("WARNING"):
            assert await provider.get_max_prompt_tokens("claude-haiku-4-5") == 200_000

        assert provider._max_input_cache == {"claude-haiku-4-5": 200_000}
        assert provider._max_output_cache == {"claude-haiku-4-5": 8_192}
        assert any("model listing incomplete" in record.message for record in caplog.records)

    @pytest.mark.asyncio
    async def test_list_models_stops_at_listing_item_limit(
        self, mock_anthropic_class: Mock, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Requirement: a proxy that never advances paginator pages cannot loop diagnostics forever.
        model = Mock(id="claude-haiku-4-5")
        mock_client = Mock()
        mock_client.models.list = AsyncMock(
            return_value=_EndlessModelsPaginator(data=[model], has_more=True)
        )
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()

        with caplog.at_level("WARNING"):
            models = await provider.list_models()

        assert models == ["claude-haiku-4-5"] * MAX_MODEL_LISTING_ITEMS
        assert any("exceeded" in record.message for record in caplog.records)

    @pytest.mark.asyncio
    async def test_empty_listing_is_not_cached_and_retries(
        self, mock_anthropic_class: Mock, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Requirement: an empty successful listing leaves metadata unresolved so a lookup retries.
        model = Mock(id="claude-sonnet-4-5", max_input_tokens=200_000, max_tokens=8_192)
        mock_client = Mock()
        mock_client.models.list = AsyncMock(side_effect=[Mock(data=[]), Mock(data=[model])])
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()

        with caplog.at_level("WARNING"):
            assert await provider.get_max_prompt_tokens("claude-sonnet-4-5") is None

        assert provider._max_input_cache is None
        assert provider._max_output_cache is None
        assert await provider.get_max_prompt_tokens("claude-sonnet-4-5") == 200_000
        assert mock_client.models.list.await_count == 2
        assert sum("returned no models" in record.message for record in caplog.records) == 1

    def test_partial_listing_error_is_not_an_os_error(self, mock_anthropic_class: Mock) -> None:
        # Requirement: partial-page control flow cannot be mistaken for an operating-system failure.
        assert not issubclass(_PartialModelListingError, OSError)


@patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
@patch("conductor.providers.claude.AsyncAnthropic")
class TestClaudeGetMaxPromptTokens:
    """Tests for ClaudeProvider.get_max_prompt_tokens."""

    @pytest.mark.asyncio
    async def test_returns_max_input_tokens_for_known_model(
        self, mock_anthropic_class: Mock
    ) -> None:
        mock_client = Mock()
        mock_client.models.list = AsyncMock(
            return_value=Mock(
                data=[
                    Mock(id="claude-sonnet-4-5", max_input_tokens=200_000),
                    Mock(id="claude-opus-4-5", max_input_tokens=200_000),
                ]
            )
        )
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        assert await provider.get_max_prompt_tokens("claude-sonnet-4-5") == 200_000

    @pytest.mark.asyncio
    async def test_returns_none_for_unknown_model(self, mock_anthropic_class: Mock) -> None:
        mock_client = Mock()
        mock_client.models.list = AsyncMock(return_value=Mock(data=[]))
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        assert await provider.get_max_prompt_tokens("unknown-x") is None

    @pytest.mark.asyncio
    async def test_sdk_failure_returns_none_and_does_not_cache(
        self, mock_anthropic_class: Mock
    ) -> None:
        from anthropic import APIConnectionError

        err = APIConnectionError(request=Mock())

        mock_client = Mock()
        mock_client.models.list = AsyncMock(
            side_effect=[
                err,
                Mock(data=[Mock(id="claude-sonnet-4-5", max_input_tokens=200_000)]),
            ]
        )
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        assert await provider.get_max_prompt_tokens("claude-sonnet-4-5") is None
        assert await provider.get_max_prompt_tokens("claude-sonnet-4-5") == 200_000
        assert mock_client.models.list.await_count == 2

    @pytest.mark.asyncio
    async def test_parser_error_surfaces_without_poisoning_cache(
        self, mock_anthropic_class: Mock
    ) -> None:
        """Unexpected parser errors surface instead of being swallowed as transport failures."""
        # Requirement: a parser failure remains visible and leaves the metadata cache retryable.
        mock_client = Mock()
        mock_client.models.list = AsyncMock(
            side_effect=[
                TypeError("invalid model shape"),
                Mock(data=[Mock(id="claude-sonnet-4-5", max_input_tokens=200_000)]),
            ]
        )
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()

        with pytest.raises(TypeError, match="invalid model shape"):
            await provider.get_max_prompt_tokens("claude-sonnet-4-5")

        assert provider._max_input_cache is None
        assert await provider.get_max_prompt_tokens("claude-sonnet-4-5") == 200_000
        assert mock_client.models.list.await_count == 2

    @pytest.mark.asyncio
    async def test_alias_resolves_via_match_model_id(self, mock_anthropic_class: Mock) -> None:
        mock_client = Mock()
        mock_client.models.list = AsyncMock(
            return_value=Mock(
                data=[
                    Mock(id="claude-3-5-sonnet-20241022", max_input_tokens=200_000),
                ]
            )
        )
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        assert await provider.get_max_prompt_tokens("claude-3-5-sonnet-latest") == 200_000
        assert await provider.get_max_prompt_tokens("claude-3-5-sonnet") == 200_000

    @pytest.mark.asyncio
    async def test_caches_after_first_call(self, mock_anthropic_class: Mock) -> None:
        mock_client = Mock()
        mock_client.models.list = AsyncMock(
            return_value=Mock(data=[Mock(id="claude-sonnet-4-5", max_input_tokens=200_000)])
        )
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        await provider.get_max_prompt_tokens("claude-sonnet-4-5")
        await provider.get_max_prompt_tokens("claude-sonnet-4-5")
        await provider.get_max_prompt_tokens("anything-else")

        assert mock_client.models.list.await_count == 1

    @pytest.mark.asyncio
    async def test_validate_connection_seeds_cache(self, mock_anthropic_class: Mock) -> None:
        mock_client = Mock()
        mock_client.models.list = AsyncMock(
            return_value=Mock(data=[Mock(id="claude-sonnet-4-5", max_input_tokens=200_000)])
        )
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        assert await provider.validate_connection() is True
        before = mock_client.models.list.await_count
        assert await provider.get_max_prompt_tokens("claude-sonnet-4-5") == 200_000
        assert mock_client.models.list.await_count == before

    @pytest.mark.asyncio
    async def test_concurrent_first_callers_issue_single_listing(
        self, mock_anthropic_class: Mock
    ) -> None:
        """Requirement: concurrent cache-miss calls share one models.list() round-trip."""
        mock_client = Mock()
        mock_client.models.list = AsyncMock(
            return_value=Mock(data=[Mock(id="claude-sonnet-4-5", max_input_tokens=200_000)])
        )
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        results = await asyncio.gather(
            provider.get_max_prompt_tokens("claude-sonnet-4-5"),
            provider.get_max_prompt_tokens("claude-sonnet-4-5"),
        )

        assert results == [200_000, 200_000]
        assert mock_client.models.list.await_count == 1

    @pytest.mark.asyncio
    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", False)
    async def test_returns_none_when_sdk_unavailable(self, mock_anthropic_class: Mock) -> None:
        with patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True):
            provider = ClaudeProvider()

        with patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", False):
            assert await provider.get_max_prompt_tokens("claude-sonnet-4-5") is None


@patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
@patch("conductor.providers.claude.AsyncAnthropic")
class TestClaudeGetModelCapabilities:
    """Tests for ClaudeProvider.get_model_capabilities (#301)."""

    @pytest.mark.asyncio
    async def test_thinking_model_reports_all_five_levels(self, mock_anthropic_class: Mock) -> None:
        mock_client = Mock()
        mock_client.models.list = AsyncMock(
            return_value=Mock(
                data=[Mock(id="claude-sonnet-4-5", max_input_tokens=200_000, max_tokens=None)]
            )
        )
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        caps = await provider.get_model_capabilities("claude-sonnet-4-5")
        assert caps is not None
        assert caps.supported_reasoning_efforts == ["low", "medium", "high", "xhigh", "max"]
        assert caps.default_reasoning_effort is None
        assert caps.max_prompt_tokens == 200_000
        assert caps.max_output_tokens is None
        assert caps.max_context_window_tokens is None

    @pytest.mark.asyncio
    async def test_non_thinking_model_reports_empty_list(self, mock_anthropic_class: Mock) -> None:
        mock_client = Mock()
        mock_client.models.list = AsyncMock(
            return_value=Mock(
                data=[Mock(id="claude-3-5-sonnet-20241022", max_input_tokens=200_000)]
            )
        )
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        caps = await provider.get_model_capabilities("claude-3-5-sonnet-20241022")
        assert caps is not None
        assert caps.supported_reasoning_efforts == []
        assert caps.max_prompt_tokens == 200_000

    @pytest.mark.asyncio
    async def test_reasoning_fields_populated_even_when_prompt_tokens_unknown(
        self, mock_anthropic_class: Mock
    ) -> None:
        mock_client = Mock()
        mock_client.models.list = AsyncMock(return_value=Mock(data=[]))
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        caps = await provider.get_model_capabilities("claude-opus-4-20250514")
        assert caps is not None
        assert caps.supported_reasoning_efforts == ["low", "medium", "high", "xhigh", "max"]
        assert caps.max_prompt_tokens is None

    @pytest.mark.asyncio
    async def test_reasoning_fields_populated_when_sdk_call_fails(
        self, mock_anthropic_class: Mock
    ) -> None:
        mock_client = Mock()
        mock_client.models.list = AsyncMock(side_effect=RuntimeError("boom"))
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        caps = await provider.get_model_capabilities("claude-3-opus-20240229")
        assert caps is not None
        assert caps.supported_reasoning_efforts == []
        assert caps.max_prompt_tokens is None

    @pytest.mark.asyncio
    async def test_reasoning_fields_populated_when_sdk_unavailable(
        self, mock_anthropic_class: Mock
    ) -> None:
        mock_client = Mock()
        mock_client.models.list = AsyncMock(return_value=Mock(data=[]))
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        with patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", False):
            caps = await provider.get_model_capabilities("claude-sonnet-4-5")
        assert caps is not None
        assert caps.supported_reasoning_efforts == ["low", "medium", "high", "xhigh", "max"]
        assert caps.max_prompt_tokens is None

    @pytest.mark.asyncio
    async def test_never_raises_for_non_string_model(self, mock_anthropic_class: Mock) -> None:
        mock_client = Mock()
        mock_client.models.list = AsyncMock(return_value=Mock(data=[]))
        mock_anthropic_class.return_value = mock_client

        provider = ClaudeProvider()
        caps = await provider.get_model_capabilities(12345)  # type: ignore[arg-type]
        assert caps is not None
        assert caps.supported_reasoning_efforts is None


class TestClaudeMCPManagerPool:
    """Requirement: agents with different working_dirs get isolated MCP servers."""

    @staticmethod
    def _build_provider(
        mock_anthropic_module: Mock,
        mock_anthropic_class: Mock,
        mcp_servers: dict[str, dict[str, str]],
    ) -> ClaudeProvider:
        mock_anthropic_module.__version__ = "1.15.0"
        mock_client = Mock()
        mock_client.models.list = AsyncMock(return_value=Mock(data=[]))
        mock_client.messages.create = AsyncMock(return_value=Mock(content=[]))
        mock_client.close = AsyncMock()
        mock_anthropic_class.return_value = mock_client
        return ClaudeProvider(mcp_servers=mcp_servers)

    @staticmethod
    def _manager_factory(instances: list[Mock]) -> type:
        class _FakeMCPManager:
            def __init__(self, tool_output: Any | None = None) -> None:
                self.connected: list[dict[str, object]] = []
                self.closed = False
                instances.append(self)

            async def connect_server(self, **kwargs: object) -> list[dict[str, object]]:
                await asyncio.sleep(0)
                self.connected.append(kwargs)
                return []

            def has_servers(self) -> bool:
                return len(self.connected) > 0

            def get_all_tools(self) -> list[dict[str, object]]:
                return []

            async def call_tool(self, name: str, arguments: dict[str, object]) -> str:
                return "ok"

            async def close(self) -> None:
                self.closed = True

        return _FakeMCPManager

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @pytest.mark.asyncio
    async def test_mcp_pool_two_cwds_create_two_managers(
        self, mock_anthropic_module: Mock, mock_anthropic_class: Mock
    ) -> None:
        servers = {"fs": {"command": "npx", "args": []}}
        provider = self._build_provider(mock_anthropic_module, mock_anthropic_class, servers)

        instances: list[Mock] = []
        fake_cls = self._manager_factory(instances)
        with (
            patch("conductor.mcp.manager.MCP_SDK_AVAILABLE", True),
            patch("conductor.mcp.manager.MCPManager", fake_cls),
        ):
            manager_a = await provider._get_mcp_manager_for_cwd("/repo/a")
            manager_b = await provider._get_mcp_manager_for_cwd("/repo/b")

        assert manager_a is not manager_b
        assert len(instances) == 2
        assert instances[0].connected[0]["cwd"] == "/repo/a"
        assert instances[1].connected[0]["cwd"] == "/repo/b"

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @pytest.mark.asyncio
    async def test_mcp_pool_repeated_cwd_reuses_manager(
        self, mock_anthropic_module: Mock, mock_anthropic_class: Mock
    ) -> None:
        servers = {"fs": {"command": "npx", "args": []}}
        provider = self._build_provider(mock_anthropic_module, mock_anthropic_class, servers)

        instances: list[Mock] = []
        fake_cls = self._manager_factory(instances)
        with (
            patch("conductor.mcp.manager.MCP_SDK_AVAILABLE", True),
            patch("conductor.mcp.manager.MCPManager", fake_cls),
        ):
            first = await provider._get_mcp_manager_for_cwd("/repo/a")
            second = await provider._get_mcp_manager_for_cwd("/repo/a")

        assert first is second
        assert len(instances) == 1
        assert len(instances[0].connected) == 1

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @pytest.mark.asyncio
    async def test_mcp_pool_close_closes_all_managers(
        self, mock_anthropic_module: Mock, mock_anthropic_class: Mock
    ) -> None:
        servers = {"fs": {"command": "npx", "args": []}}
        provider = self._build_provider(mock_anthropic_module, mock_anthropic_class, servers)

        instances: list[Mock] = []
        fake_cls = self._manager_factory(instances)
        with (
            patch("conductor.mcp.manager.MCP_SDK_AVAILABLE", True),
            patch("conductor.mcp.manager.MCPManager", fake_cls),
        ):
            await provider._get_mcp_manager_for_cwd("/repo/a")
            await provider._get_mcp_manager_for_cwd("/repo/b")
            await provider.close()
            await provider.close()

        assert len(instances) == 2
        assert all(inst.closed for inst in instances)

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @pytest.mark.asyncio
    async def test_mcp_pool_parallel_agents_no_race(
        self, mock_anthropic_module: Mock, mock_anthropic_class: Mock
    ) -> None:
        servers = {"fs": {"command": "npx", "args": []}}
        provider = self._build_provider(mock_anthropic_module, mock_anthropic_class, servers)

        instances: list[Mock] = []
        fake_cls = self._manager_factory(instances)
        with (
            patch("conductor.mcp.manager.MCP_SDK_AVAILABLE", True),
            patch("conductor.mcp.manager.MCPManager", fake_cls),
        ):
            results = await asyncio.gather(
                provider._get_mcp_manager_for_cwd("/repo/a"),
                provider._get_mcp_manager_for_cwd("/repo/b"),
                provider._get_mcp_manager_for_cwd("/repo/a"),
                provider._get_mcp_manager_for_cwd("/repo/b"),
            )

        assert len(instances) == 2
        assert results[0] is results[2]
        assert results[1] is results[3]
        assert results[0] is not results[1]
        per_cwd_connects = sorted(kwargs["cwd"] for i in instances for kwargs in i.connected)
        assert per_cwd_connects == ["/repo/a", "/repo/b"]

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @pytest.mark.asyncio
    async def test_mcp_pool_connect_failure_fail_open_per_cwd(
        self, mock_anthropic_module: Mock, mock_anthropic_class: Mock
    ) -> None:
        servers = {"fs": {"command": "npx", "args": []}}
        provider = self._build_provider(mock_anthropic_module, mock_anthropic_class, servers)

        instances: list[Mock] = []
        fake_cls = self._manager_factory(instances)
        attempts: dict[str, int] = {}

        async def failing_connect(self: Mock, **kwargs: object) -> list[dict[str, object]]:
            cwd = kwargs.get("cwd")
            assert isinstance(cwd, str)
            attempts[cwd] = attempts.get(cwd, 0) + 1
            if cwd == "/repo/bad" and attempts[cwd] == 1:
                raise RuntimeError("spawn failed")
            self.connected.append(kwargs)
            return []

        with (
            patch("conductor.mcp.manager.MCP_SDK_AVAILABLE", True),
            patch("conductor.mcp.manager.MCPManager", fake_cls),
            patch.object(fake_cls, "connect_server", failing_connect),
        ):
            manager_bad = await provider._get_mcp_manager_for_cwd("/repo/bad")
            manager_good = await provider._get_mcp_manager_for_cwd("/repo/good")
            manager_bad_retry = await provider._get_mcp_manager_for_cwd("/repo/bad")

        assert manager_bad is not manager_good
        assert instances[0].connected == []
        assert instances[1].connected[0]["cwd"] == "/repo/good"
        assert manager_bad_retry is not manager_bad
        assert len(instances) == 3
        assert instances[2].connected[0]["cwd"] == "/repo/bad"
        assert attempts["/repo/bad"] == 2

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @pytest.mark.asyncio
    async def test_mcp_pool_no_config_returns_none(
        self, mock_anthropic_module: Mock, mock_anthropic_class: Mock
    ) -> None:
        provider = self._build_provider(mock_anthropic_module, mock_anthropic_class, {})

        with patch("conductor.mcp.manager.MCP_SDK_AVAILABLE", True):
            result = await provider._get_mcp_manager_for_cwd("/repo/a")

        assert result is None

    @patch("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
    @patch("conductor.providers.claude.AsyncAnthropic")
    @patch("conductor.providers.claude.anthropic")
    @pytest.mark.asyncio
    async def test_mcp_pool_agent_without_working_dir_uses_process_cwd(
        self,
        mock_anthropic_module: Mock,
        mock_anthropic_class: Mock,
        tmp_path: object,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        workdir = str(tmp_path)
        monkeypatch.chdir(workdir)

        servers = {"fs": {"command": "npx", "args": []}}
        provider = self._build_provider(mock_anthropic_module, mock_anthropic_class, servers)

        instances: list[Mock] = []
        fake_cls = self._manager_factory(instances)
        with (
            patch("conductor.mcp.manager.MCP_SDK_AVAILABLE", True),
            patch("conductor.mcp.manager.MCPManager", fake_cls),
        ):
            agent = AgentDef(name="a", prompt="p")
            resolved_cwd = agent.working_dir or os.getcwd()
            manager = await provider._get_mcp_manager_for_cwd(resolved_cwd)

        assert manager is not None
        assert instances[0].connected[0]["cwd"] == os.getcwd()


class TestCompactionOutputLimitPerAgent:
    """Requirement: per-agent ``max_tokens`` marks the compaction output limit
    as user-configured (``source="settings"``).

    ``AgentDef`` does not declare ``max_tokens`` yet (issue #471 groundwork);
    ``resolve_anthropic_effective_max_tokens`` already reads it via ``getattr``
    for the numeric value, and the ``user_configured`` flag must treat an
    agent-level value the same as a runtime-level one.
    """

    @pytest.mark.asyncio
    async def test_agent_max_tokens_marks_output_limit_as_settings(self) -> None:
        """An agent carrying ``max_tokens=4096`` resolves output_limit=4096 with
        source ``settings`` in the emitted ``agent_compaction_config`` payload."""
        provider = ClaudeProvider(api_key="test-key")

        events: list[tuple[str, dict[str, Any]]] = []

        def callback(event_type: str, data: dict[str, Any]) -> None:
            events.append((event_type, data))

        agent = AgentDef(name="test", prompt="Say hello")
        object.__setattr__(agent, "max_tokens", 4096)

        with (
            patch.object(provider, "_get_mcp_manager_for_cwd", return_value=None),
            patch(
                "conductor.providers._pydantic_ai.agent_builder.build_agent",
                return_value=_build_text_agent("Hello, world!"),
            ),
            patch.object(
                ClaudeProvider,
                "get_max_prompt_tokens",
                new=AsyncMock(return_value=None),
            ),
            patch.object(
                ClaudeProvider,
                "get_max_output_tokens",
                new=AsyncMock(return_value=None),
            ),
        ):
            await provider.execute(
                agent=agent,
                context={},
                rendered_prompt="Say hello",
                event_callback=callback,
            )

        config_events = [e for e in events if e[0] == "agent_compaction_config"]
        assert len(config_events) == 1
        payload = config_events[0][1]
        assert payload["output_limit"] == 4096
        assert payload["output_limit_source"] == "settings"

    @pytest.mark.asyncio
    async def test_agent_without_max_tokens_keeps_default_source(self) -> None:
        """Without an agent-level value the output limit falls back to the
        provider default with source ``default`` (no spurious ``settings``)."""
        provider = ClaudeProvider(api_key="test-key")

        events: list[tuple[str, dict[str, Any]]] = []

        def callback(event_type: str, data: dict[str, Any]) -> None:
            events.append((event_type, data))

        agent = AgentDef(name="test", prompt="Say hello")

        with (
            patch.object(provider, "_get_mcp_manager_for_cwd", return_value=None),
            patch(
                "conductor.providers._pydantic_ai.agent_builder.build_agent",
                return_value=_build_text_agent("Hello, world!"),
            ),
            patch.object(
                ClaudeProvider,
                "get_max_prompt_tokens",
                new=AsyncMock(return_value=None),
            ),
            patch.object(
                ClaudeProvider,
                "get_max_output_tokens",
                new=AsyncMock(return_value=None),
            ),
        ):
            await provider.execute(
                agent=agent,
                context={},
                rendered_prompt="Say hello",
                event_callback=callback,
            )

        config_events = [e for e in events if e[0] == "agent_compaction_config"]
        assert len(config_events) == 1
        payload = config_events[0][1]
        assert payload["output_limit"] == 16_384
        assert payload["output_limit_source"] == "default"

    @pytest.mark.asyncio
    async def test_env_base_url_marks_compaction_window_as_custom(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Requirement: ANTHROPIC_BASE_URL skips the public-registry compaction lookup for proxies.
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://proxy.example/v1")
        provider = ClaudeProvider(api_key="test-key")
        agent = AgentDef(name="test", prompt="Say hello")

        with (
            patch.object(provider, "_get_mcp_manager_for_cwd", return_value=None),
            patch(
                "conductor.providers._pydantic_ai.agent_builder.build_agent",
                return_value=_build_text_agent("Hello, world!"),
            ),
            patch.object(
                ClaudeProvider,
                "get_max_prompt_tokens",
                new=AsyncMock(return_value=None),
            ),
            patch.object(
                ClaudeProvider,
                "get_max_output_tokens",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "conductor.providers._pydantic_ai.compaction_window.resolve_compaction_window",
                return_value=WindowResolution(tokens=128_000, source="fallback"),
            ) as mock_resolve_window,
        ):
            await provider.execute(agent=agent, context={}, rendered_prompt="Say hello")

        assert mock_resolve_window.await_args.kwargs["has_custom_base_url"] is True
