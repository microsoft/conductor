"""Anthropic Claude SDK provider implementation.

This module provides the ClaudeProvider class for executing agents
using the Anthropic Claude SDK with tool-based structured output.

Error Handling Strategy:
- ValidationError: Used for invalid inputs, schema violations, and parameter range errors.
  These are non-retryable and indicate user/configuration errors that should fail fast.
  Examples: temperature out of range, invalid output schema, malformed prompt.

- ProviderError: Used for API failures, network errors, and SDK exceptions.
  These may be retryable (connection errors, rate limits) or non-retryable (invalid API key).
  The error includes metadata (status_code, is_retryable) to guide retry logic.
  Examples: HTTP 500 errors, rate limits, authentication failures.

This distinction ensures clear error classification and appropriate retry behavior.
Startup connection validation is deliberately advisory for non-credential HTTP failures from
``models.list()`` (e.g. a 404 on a gateway that doesn't implement model listing) — see
``validate_connection()``.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import traceback
from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any, cast, get_args

from packaging.version import InvalidVersion, Version
from pydantic import BaseModel

from conductor import redaction
from conductor.config.schema import AgentDef, ToolOutputConfig
from conductor.exceptions import ProviderError, ValidationError
from conductor.execution.types import ManagedWorkspaceContext
from conductor.mcp.manager import MCPManager
from conductor.providers._generation_reset import close_mcp_managers_for_generation
from conductor.providers._pydantic_ai.anthropic_client import build_anthropic_client_kwargs
from conductor.providers._pydantic_ai.compaction_window import DEFAULT_MAX_TOKENS
from conductor.providers.base import (
    AgentOutput,
    AgentProvider,
    EventCallback,
    ModelCapabilityInfo,
    match_model_id,
)
from conductor.providers.capabilities import ProviderCapabilities
from conductor.providers.reasoning import (
    ReasoningEffort,
    effort_to_budget_tokens,
    is_claude_thinking_model,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pydantic_ai.messages import ModelMessage

    from conductor.providers._pydantic_ai.interrupt import _ManagedRun, _ManagedWorkspace

# Try to import the Anthropic SDK
try:
    import anthropic
    from anthropic import APIConnectionError, APIStatusError, AsyncAnthropic
    from anthropic.pagination import AsyncPage

    ANTHROPIC_SDK_AVAILABLE = True
except ImportError:
    ANTHROPIC_SDK_AVAILABLE = False
    AsyncAnthropic = None  # type: ignore[misc, assignment]
    AsyncPage = None  # type: ignore[misc, assignment]
    anthropic = None  # type: ignore[assignment]

    class _SDKUnavailableError(Exception):
        """Sentinel that never matches a real exception when the SDK is absent."""

    APIConnectionError = _SDKUnavailableError  # type: ignore[misc, assignment]
    APIStatusError = _SDKUnavailableError  # type: ignore[misc, assignment]

logger = logging.getLogger(__name__)

# Upper bound on how many entries a models.list() paginator drain accepts. An
# Anthropic-compatible proxy that ignores ``after_id`` or always reports
# ``has_more`` would otherwise make the ``async for`` drain loop forever,
# hanging ``validate_connection()`` and diagnostics on a pathological endpoint.
MAX_MODEL_LISTING_ITEMS = 2_000


def _model_listing_failure(cause: Exception) -> str:
    """Describe a partial paginator failure without exposing endpoint response text."""
    detail = type(cause).__name__
    status = getattr(cause, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        detail += f" (HTTP {status})"
    return detail


class _PartialModelListingError(Exception):
    """Carry models retrieved before an Anthropic paginator failed.

    Deliberately not an OSError: this is internal control flow for a
    partially-successful API listing, not an operating-system I/O failure.
    """

    def __init__(self, models: list[Any], cause: Exception) -> None:
        self.models = models
        self.cause = cause
        super().__init__(str(cause))


class RetryConfig(BaseModel):
    """Configuration for retry behavior.

    Attributes:
        max_attempts: Maximum number of retry attempts (including first attempt).
        base_delay: Base delay in seconds before first retry.
        max_delay: Maximum delay in seconds between retries.
        jitter: Maximum random jitter to add to delay (0.0 to 1.0 fraction of delay).
        backoff: Backoff strategy: "exponential" or "fixed".
        retry_on: Error categories that trigger a retry ("provider_error", "timeout").
        max_parse_recovery_attempts: Maximum number of in-session recovery attempts
            for JSON parse failures. When parsing fails, a follow-up message is sent
            to the same session asking the model to correct its response format.
    """

    max_attempts: int = 3
    base_delay: float = 1.0
    max_delay: float = 30.0
    jitter: float = 0.25
    backoff: str = "exponential"
    retry_on: list[str] | None = None
    max_parse_recovery_attempts: int = 2  # Claude: 2 attempts (less than Copilot's 5)


class ClaudeProvider(AgentProvider):
    """Anthropic Claude SDK provider.

    Translates Conductor agent definitions into Claude SDK calls and
    normalizes responses into AgentOutput format. Uses tool-based
    structured output extraction for reliable JSON responses.

    Supports incremental event streaming with error handling, retry logic,
    and temperature validation.

    Example:
        >>> provider = ClaudeProvider(api_key="sk-...")
        >>> await provider.validate_connection()
        True
        >>> await provider.close()
    """

    CAPABILITIES = ProviderCapabilities(
        tier="stable",
        # Claude provider accepts ``runtime.mcp_servers`` (stdio only —
        # see provider parity notes in comparison.md).
        mcp_tools=True,
        # Per-agent ``tools:`` allowlists are forwarded to the SDK.
        workflow_tools_passthrough=True,
        streaming_events=True,
        native_otel_spans=True,
        # ``agent_reasoning`` events fire for extended-thinking content
        # when the model returns it.
        agent_reasoning_events=True,
        # Extended-thinking effort mapped to Anthropic budgets (low=2048,
        # medium=8192, high=16384, xhigh=32768, max=59904 tokens — see
        # providers/reasoning.py).
        reasoning_effort=("low", "medium", "high", "xhigh", "max"),
        # Tool-based structured output: schema is enforced via a forced
        # tool call rather than prompt injection.
        structured_output="native",
        # ``interrupt_signal`` is monitored by the Pydantic AI interrupt helper
        # and triggers a partial output request.
        interrupt=True,
        # ``max_session_seconds`` is enforced by the Pydantic AI interrupt helper.
        max_session_seconds=True,
        # Anthropic's API is stateless per-request — no session state to
        # persist across ``conductor resume``.
        checkpoint_resume=False,
        # ``reset_for_generation`` clears diagnostics and strictly closes the
        # per-cwd MCP pool while keeping the HTTP client.
        generation_reset=True,
        # Token counts and model identifier populated on every AgentOutput.
        usage_tracking=True,
        # No global mutable state — safe to run N parallel agents.
        concurrent_safe=True,
        # The resolved ``working_dir`` selects the MCPManager pool key and is
        # forwarded to ``StdioServerParameters(cwd=...)`` for each stdio MCP
        # server the agent connects.
        working_dir=True,
        managed_local_workspace=True,
        # Skill content is eagerly injected into the rendered prompt by
        # AgentExecutor (Claude's Messages API has no server-side skill
        # surface without adopting the container/code-execution beta).
        skills=True,
        # No plugin support: eager injection can carry a skill's text
        # into the prompt but cannot produce a subagent the model can
        # dispatch to, and a plugin that loaded only its skills would be
        # exactly the partial load ``plugins:`` exists to prevent.
        plugins=False,
        max_temperature=1.0,
        upstream_pin=None,
        maintainer="@microsoft/conductor",
    )

    @property
    def supports_continuation(self) -> bool:
        """Pydantic AI message history resumes a completed run in memory."""
        return True

    def __init__(
        self,
        api_key: str | None = None,
        auth_token: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        timeout: float = 600.0,
        retry_config: RetryConfig | None = None,
        mcp_servers: dict[str, Any] | None = None,
        max_agent_iterations: int | None = None,
        max_session_seconds: float | None = None,
        default_reasoning_effort: ReasoningEffort | None = None,
        tool_output: ToolOutputConfig | None = None,
        *,
        resolve_environment: bool = True,
    ) -> None:
        """Initialize the Claude provider.

        Args:
            api_key: Anthropic API key. If None, uses ANTHROPIC_API_KEY env var.
            auth_token: Bearer token for OAuth / gateway authentication. Sent as
                ``Authorization: Bearer <token>`` instead of ``x-api-key``.
                If None, falls back to ANTHROPIC_AUTH_TOKEN env var (SDK-native).
                Use this for Databricks AI Gateway, LiteLLM, or any proxy that
                expects a bearer token rather than a raw API key.
            base_url: Custom API endpoint (e.g. Databricks gateway URL).
                If None, falls back to ANTHROPIC_BASE_URL env var then the
                default Anthropic API endpoint.
            model: Default model to use. Defaults to "claude-sonnet-4-6"
                (Anthropic retired the previous default, claude-3-5-sonnet-latest).
            temperature: Default temperature (0.0-1.0). SDK enforces range.
            max_tokens: Maximum output tokens. Defaults to 16384 when not
                configured, applied uniformly across Claude and OpenAI providers.
            timeout: Request timeout in seconds. Defaults to 600s.
            retry_config: Optional retry configuration. Uses default if not provided.
            mcp_servers: Optional MCP server configurations for tool support.
                Each server config should have: command, args, env (optional).
            max_agent_iterations: Maximum tool-use iterations per agent execution.
                Defaults to 50 if not specified.
            max_session_seconds: Maximum wall-clock duration for agent sessions.
                Defaults to None (unlimited).
            default_reasoning_effort: Workflow-wide default reasoning effort
                applied when an agent does not declare its own ``reasoning``
                config. Mapped to a Claude extended-thinking ``budget_tokens``
                value. Only valid on extended-thinking models — a per-agent
                model that does not support thinking will raise
                ``ValidationError`` at execute time.
            tool_output: MCP tool result output-size configuration. Defines the
                per-result character limit and spill-to-file behavior for MCP
                tool outputs. ``None`` means the default configuration is used.
            resolve_environment: Resolve missing credentials and endpoint from
                the environment. False preserves host-effective settings.

        Raises:
            ProviderError: If SDK is not installed.
        """
        if not ANTHROPIC_SDK_AVAILABLE:
            raise ProviderError(
                "Anthropic SDK not installed",
                suggestion="Install with: uv add 'anthropic>=1.12.1,<3'",
            )

        self._client: AsyncAnthropic | None = None
        self._owned_client: AsyncAnthropic | None = None
        self._close_tasks: dict[int, asyncio.Task[None]] = {}
        self._api_key = api_key
        self._auth_token = auth_token
        self._resolve_environment = resolve_environment
        self._credential_present = False
        self._credential_from_environment = False
        # Fold the env fallback into the attribute (mirroring openai.py) so
        # downstream consumers (e.g. resolve_compaction_window's
        # has_custom_base_url) see a proxy endpoint even when it came from
        # ANTHROPIC_BASE_URL rather than an explicit argument.
        self._base_url = base_url
        if self._base_url is None and resolve_environment:
            self._base_url = os.environ.get("ANTHROPIC_BASE_URL")
        self._model_user_configured = model is not None
        self._default_model = model or "claude-sonnet-4-6"

        # Validate and store temperature (enforce schema bounds at instantiation)
        if temperature is not None:
            self._validate_temperature(temperature)
        self._default_temperature = temperature

        # Validate and store max_tokens (enforce schema bounds at instantiation)
        self._max_tokens_user_configured = max_tokens is not None
        if max_tokens is not None:
            self._validate_max_tokens(max_tokens)
        self._default_max_tokens = max_tokens or DEFAULT_MAX_TOKENS

        self._timeout = timeout
        self._sdk_version: str | None = None
        self._retry_config = retry_config or RetryConfig()
        self._retry_history: list[dict[str, Any]] = []  # For testing/debugging retries
        self._max_schema_depth = 10  # Max nesting depth for recursive schema building
        self._default_max_agent_iterations = (
            max_agent_iterations if max_agent_iterations is not None else 50
        )
        self._default_max_session_seconds = max_session_seconds
        self._default_reasoning_effort: ReasoningEffort | None = default_reasoning_effort
        self._tool_output_config = tool_output or ToolOutputConfig()

        # MCP server configuration for tool support.
        # Managers are pooled by resolved working directory: each distinct
        # cwd gets its own MCPManager because stdio MCP servers are spawned
        # with the manager's cwd. The pool lifecycle is bounded by the
        # provider lifetime — close() shuts down every pooled manager. v1
        # intentionally has no eviction/LRU: the number of distinct cwds in
        # a workflow run is expected to be small, and evicting a live
        # manager would kill in-flight tool calls.
        self._mcp_servers_config = mcp_servers
        self._mcp_managers: dict[str, MCPManager] = {}
        self._mcp_manager_locks: dict[str, asyncio.Lock] = {}
        self._managed_workspaces: dict[str, _ManagedWorkspace] = {}

        # Cache of model_id -> max_input_tokens populated lazily on first
        # get_max_prompt_tokens() call, and model_id -> max_tokens populated
        # lazily on first get_max_output_tokens() call. Guarded by an
        # asyncio.Lock to avoid racing concurrent first-callers and emitting
        # duplicate models.list() requests.
        self._max_input_cache: dict[str, int | None] | None = None
        self._max_output_cache: dict[str, int | None] | None = None
        self._model_cache_lock = asyncio.Lock()

        # Set when validate_connection()'s models.list() probe is inconclusive
        # (see _connection_probe_verdict) rather than a confirmed success.
        # connection_note carries a human-readable reason for diagnostics
        # (cli/doctor.py, providers/diagnostics.py) to surface instead of
        # silently claiming "connected". model_listing_unavailable short-
        # circuits get_max_prompt_tokens()/list_models() so an endpoint that
        # doesn't implement /v1/models isn't re-probed on every call.
        self._connection_probe_note: str | None = None
        self._model_listing_unavailable = False
        self._model_listing_unavailable_warned = False
        self._last_connection_error: str | None = None

        # Initialize the client (sync initialization)
        self._initialize_client()

    @property
    def connection_error_hint(self) -> str | None:
        """Sanitized, actionable result of the most recent connection probe."""
        return self._last_connection_error

    def _has_credentials(self) -> bool:
        """Check presence without reading, logging or returning credential values."""
        if self._credential_present:
            return True
        client = self._client
        if client is None:
            return False
        sdk_credentials = getattr(client, "credentials", None)
        return sdk_credentials is not None and type(sdk_credentials).__module__.startswith(
            "anthropic."
        )

    def _initialize_client(self) -> None:
        """Initialize the Anthropic client and log SDK version.

        Note: Model verification is deferred to validate_connection() to keep
        initialization synchronous and avoid async operations in __init__.
        """
        if not ANTHROPIC_SDK_AVAILABLE or AsyncAnthropic is None:
            return

        client_kwargs: dict[str, Any] = {"timeout": self._timeout}
        if (
            not self._resolve_environment
            or self._api_key is not None
            or self._auth_token is not None
        ):
            effective_api_key = self._api_key
            effective_auth_token = self._auth_token
        else:
            effective_api_key = os.environ.get("ANTHROPIC_API_KEY")
            effective_auth_token = os.environ.get("ANTHROPIC_AUTH_TOKEN")
            self._credential_from_environment = bool(effective_api_key or effective_auth_token)
        self._credential_present = bool(effective_api_key or effective_auth_token)
        if not self._resolve_environment:
            effective_api_key = effective_api_key or ""
            effective_auth_token = effective_auth_token or ""
        client_kwargs.update(build_anthropic_client_kwargs(effective_api_key, effective_auth_token))
        if self._base_url is not None:
            client_kwargs["base_url"] = self._base_url
        if not self._resolve_environment:
            client_kwargs["base_url"] = self._base_url or "https://api.anthropic.com"
        if effective_api_key and effective_auth_token:
            logger.warning(
                "Both api_key and auth_token are set; the Anthropic SDK sends both "
                "X-Api-Key and Authorization: Bearer headers on every request, so "
                "the api_key reaches whatever base_url points at. Set exactly one."
            )
        self._client = AsyncAnthropic(**client_kwargs)
        self._owned_client = self._client

        # Log SDK version
        if anthropic is not None:
            self._sdk_version = getattr(anthropic, "__version__", "unknown")
            logger.info(f"Initialized Claude provider with SDK version {self._sdk_version}")

            # Warn if version is outside expected range
            if self._sdk_version is not None and self._sdk_version != "unknown":
                try:
                    sdk_version = Version(self._sdk_version)
                except InvalidVersion:
                    logger.debug(f"Could not parse SDK version: {self._sdk_version}")
                else:
                    if sdk_version < Version("1.12.1"):
                        logger.warning(
                            f"Anthropic SDK version {self._sdk_version} is older than 1.12.1. "
                            "Some features may not work correctly."
                        )
                    elif sdk_version >= Version("3.0.0"):
                        logger.warning(
                            f"Anthropic SDK version {self._sdk_version} is >= 3.0.0. "
                            "This provider supports versions >=1.12.1,<3.0.0. "
                            "Compatibility issues may occur."
                        )

    def _validate_temperature(self, temperature: float) -> None:
        """Validate temperature parameter is in acceptable range.

        Enforces schema.py validation bounds (0.0-1.0) at provider instantiation
        to fail fast before workflow execution. SDK also enforces this range.

        Args:
            temperature: Temperature value to validate.

        Raises:
            ValidationError: If temperature is out of range (0.0-1.0).
        """
        if not (0.0 <= temperature <= 1.0):
            raise ValidationError(
                f"Temperature must be between 0.0 and 1.0 (schema validation), got {temperature}",
                suggestion="Adjust temperature to be within the valid range",
            )

    def _validate_max_tokens(self, max_tokens: int) -> None:
        """Validate max_tokens parameter is in acceptable range.

        Enforces schema.py validation bounds (1-200000) at provider instantiation
        to fail fast before workflow execution.

        Args:
            max_tokens: Max tokens value to validate.

        Raises:
            ValidationError: If max_tokens is out of range (1-200000).
        """
        if not (1 <= max_tokens <= 200000):
            raise ValidationError(
                f"max_tokens must be between 1 and 200000 (schema validation), got {max_tokens}",
                suggestion="Adjust max_tokens to be within the valid range",
            )

    def get_retry_history(self) -> list[dict[str, Any]]:
        """Get the retry history for debugging purposes.

        Returns:
            List of dictionaries containing retry attempt details.
        """
        return self._retry_history.copy()

    async def validate_connection(self) -> bool:
        """Verify the provider can connect to the Claude API.

        This method serves dual purposes:
        1. Validates API connectivity and credentials
        2. Performs async model verification (deferred from __init__)

        ``models.list()`` is not implemented by every Anthropic-compatible endpoint
        (Azure AI Foundry, some LiteLLM/Databricks gateways answer it with a 404 while
        ``/v1/messages`` works fine), so a non-connection, non-credential HTTP failure from
        this probe is treated as inconclusive rather than fatal: the workflow proceeds and
        credentials are verified at the first agent execution instead. Only an unreachable
        host, rejected credentials (401/403), or a non-HTTP error still fail startup.

        Returns:
            True if connection successful (or the probe was inconclusive), False otherwise.
        """
        if self._client is None:
            self._last_connection_error = "Anthropic client unavailable; check SDK installation"
            return False

        try:
            # Test: list models to verify API key works and perform model verification
            models = await self._fetch_all_model_infos()
            # Log available models for debugging
            self._report_available_models(models)
            self._connection_probe_note = None
            self._last_connection_error = None
            self._model_listing_unavailable = False
            self._model_listing_unavailable_warned = False
            return True
        except _PartialModelListingError as e:
            logger.warning(
                "Could not retrieve every page from models.list(); using %d model(s) "
                "from completed pages: %s",
                len(e.models),
                _model_listing_failure(e.cause),
            )
            self._report_available_models(e.models)
            self._connection_probe_note = None
            self._last_connection_error = None
            self._model_listing_unavailable = False
            self._model_listing_unavailable_warned = False
            return True
        except Exception as e:
            return self._connection_probe_verdict(e)

    def _connection_probe_verdict(self, exc: Exception) -> bool:
        """Classify a ``models.list()`` failure as fatal or merely inconclusive.

        Args:
            exc: The exception raised by ``client.models.list()``.

        Returns:
            False when the failure indicates an unreachable host, rejected credentials, or
            a non-HTTP error. True when the endpoint returned some other HTTP status (the
            endpoint likely doesn't implement model listing) — startup proceeds and
            credentials are verified at the first agent execution instead.
        """
        if isinstance(exc, APIConnectionError):
            self._set_connection_failure(exc)
            return False

        if isinstance(exc, APIStatusError):
            status_code = exc.status_code
        else:
            # Fall back for a duck-typed error (e.g. a gateway-layer httpx.HTTPStatusError)
            # that carries a status code without being an APIStatusError itself.
            status_code = getattr(exc, "status_code", None)
            if status_code is None:
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
            # A duck-typed status_code may be a non-int (e.g. a stringified "401"
            # from a proxy wrapper) or an auto-created Mock attribute; neither is
            # usable for the 401/403 check below, so route it into the fail-CLOSED
            # arm rather than let it silently pass through as inconclusive. `bool`
            # is excluded explicitly since `isinstance(True, int)` is `True`.
            if not isinstance(status_code, int) or isinstance(status_code, bool):
                status_code = None

        if status_code is None:
            self._set_connection_failure(exc)
            return False

        if status_code in (401, 403):
            self._set_connection_failure(exc, status_code=status_code)
            return False

        logger.warning(
            f"Could not verify connection via models.list() (HTTP {status_code}). "
            "This endpoint may not implement /v1/models. Continuing startup; credentials "
            "will be verified on the first agent call."
        )
        self._last_connection_error = None
        self._connection_probe_note = f"unverified (HTTP {status_code})"
        self._model_listing_unavailable = True
        self._model_listing_unavailable_warned = False
        return True

    def _set_connection_failure(self, exc: Exception, *, status_code: int | None = None) -> None:
        """Record only fixed, actionable text; exceptions may contain secrets or bodies."""
        cause: BaseException | None = exc
        timeout = False
        while cause is not None:
            if isinstance(cause, TimeoutError) or "timeout" in type(cause).__name__.lower():
                timeout = True
                break
            cause = cause.__cause__
        if status_code in (401, 403):
            if status_code == 403:
                self._last_connection_error = (
                    "Anthropic denied access (HTTP 403); check the configured endpoint, "
                    "credential and permissions"
                )
            elif not self._has_credentials():
                self._last_connection_error = (
                    "No Anthropic credential configured; configure an API key or auth token"
                )
            else:
                self._last_connection_error = "Anthropic rejected the credential (HTTP 401); "
                if self._credential_from_environment:
                    self._last_connection_error += (
                        "check or replace ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN"
                    )
                else:
                    self._last_connection_error += "check the configured credential"
            if self._credential_from_environment and status_code == 403:
                self._last_connection_error += "; check ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN"
            if self.pricing_host() == "anthropic":
                self._last_connection_error += (
                    ". For a Claude plan, use claude-agent-sdk with auth_mode: subscription."
                )
        elif timeout:
            self._last_connection_error = (
                "Anthropic connection timed out; check network access and retry"
            )
        elif isinstance(exc, APIConnectionError):
            self._last_connection_error = (
                "Cannot reach the Anthropic endpoint; check network access, DNS and the base URL"
            )
        elif not self._has_credentials():
            self._last_connection_error = (
                "No Anthropic credential configured; configure an API key or auth token"
            )
            if self.pricing_host() == "anthropic":
                self._last_connection_error += (
                    ". For a Claude plan, use claude-agent-sdk with auth_mode: subscription."
                )
        else:
            self._last_connection_error = (
                "Claude connection failed; check the endpoint and credentials"
            )
        logger.error("Connection validation failed: %s", self._last_connection_error)

    def _report_available_models(self, models: list[Any]) -> None:
        """Log available models and seed the metadata caches.

        Seeds ``_max_input_cache`` / ``_max_output_cache`` so the first call
        to :meth:`get_max_prompt_tokens` / :meth:`get_max_output_tokens`
        doesn't pay for an extra round-trip, and warns when an explicitly
        requested model is absent from the listing.

        Args:
            models: All metadata returned by ``client.models.list()``.
        """
        available_models = [model.id for model in models]
        logger.info(f"Available Claude models: {', '.join(available_models)}")

        if self._model_user_configured:
            self._warn_if_requested_model_missing(available_models)

        # Seed the metadata caches so get_max_prompt_tokens() and
        # get_max_output_tokens() are pure lookups.
        self._install_model_cache(models)

    def _warn_if_requested_model_missing(self, available_models: list[str]) -> None:
        """Warn when an explicitly requested model is absent from the listing.

        Aliases like ``-latest`` are stripped via :func:`match_model_id`.
        The hardcoded fallback default is never warned about: per-agent
        ``model:`` overrides may make it unused, so a mismatch would be a
        false positive on endpoints (e.g. gateways) that don't list it.
        """
        if match_model_id(self._default_model, available_models) is not None:
            logger.debug(f"Requested model '{self._default_model}' verified in available models")
            return
        logger.warning(
            f"Requested model '{self._default_model}' is not in the list of "
            f"available models. API calls may fail. Available: {available_models}"
        )

    def _install_model_cache(self, models_data: list[Any]) -> None:
        """Replace both model metadata caches with fresh mappings."""
        self._max_input_cache = {
            info.id: getattr(info, "max_input_tokens", None) for info in models_data
        }
        self._max_output_cache = {
            info.id: getattr(info, "max_tokens", None) for info in models_data
        }

    def _resolve_model_cache_value(
        self,
        model: str,
        cache: dict[str, int | None] | None,
    ) -> int | None:
        """Resolve ``model`` against ``cache`` using alias matching.

        Returns ``None`` when the cache is empty or no alias matches.
        """
        if cache is None:
            return None
        matched_id = match_model_id(model, cache.keys())
        if matched_id is None:
            return None
        return cache.get(matched_id)

    async def _fetch_all_model_infos(self) -> list[Any]:
        """Return every model metadata item emitted by the Anthropic paginator.

        The SDK returns an awaitable paginator, whereas existing tests and
        compatible clients may return an awaitable object with ``data``. The
        latter remains a single-page response.

        Raises:
            _PartialModelListingError: A later paginator page failed after at
                least one model was retrieved.
        """
        assert self._client is not None
        result = self._client.models.list(limit=100)
        page: Any = await result if inspect.isawaitable(result) else result
        if AsyncPage is None or not isinstance(page, AsyncPage):
            return self._single_page_model_infos(page)

        models: list[Any] = []
        try:
            async for model in page:
                models.append(model)
                if len(models) >= MAX_MODEL_LISTING_ITEMS:
                    logger.warning(
                        "models.list() exceeded %d entries; truncating the listing.",
                        MAX_MODEL_LISTING_ITEMS,
                    )
                    break
        except Exception as e:
            if models:
                raise _PartialModelListingError(models, e) from e
            raise
        return models

    def _single_page_model_infos(self, page: Any) -> list[Any]:
        """Read the model metadata from a legacy single-page response."""
        return list(page.data)

    async def _ensure_model_cache(self) -> None:
        """Populate model metadata caches if not already filled.

        Uses the double-checked locking pattern: the caches are re-verified
        after acquiring the lock, so concurrent first-callers issue exactly
        one ``client.models.list()`` round-trip.
        """
        if self._max_input_cache is not None or self._max_output_cache is not None:
            return

        if self._client is None:
            return

        async with self._model_cache_lock:
            if self._max_input_cache is not None or self._max_output_cache is not None:
                return
            try:
                models = await self._fetch_all_model_infos()
            except _PartialModelListingError as e:
                logger.warning(
                    "Anthropic model listing incomplete (%s); using %d model(s) "
                    "from completed pages",
                    _model_listing_failure(e.cause),
                    len(e.models),
                )
                self._install_model_cache(e.models)
                return
            except (APIConnectionError, APIStatusError, TimeoutError) as e:
                # Transport failures only: don't cache them — let the next call
                # retry. Anything else (e.g. an AttributeError/TypeError parser
                # bug) surfaces rather than being swallowed as a debug line.
                logger.debug("Failed to list Anthropic models: %s", e)
                return
            if not models:
                # An empty successful listing is not a resolved answer: leave the
                # caches unset so a later call retries instead of permanently
                # reporting "no models".
                logger.warning(
                    "Anthropic models.list() returned no models; metadata remains unresolved."
                )
                return
            self._install_model_cache(models)

    def _log_model_listing_unavailable(self) -> None:
        """Log that model listing is unavailable, once at warning then at debug.

        Called by ``get_max_prompt_tokens``/``list_models`` when
        ``_model_listing_unavailable`` is set (an inconclusive
        ``validate_connection()`` probe) so repeated calls don't each re-attempt
        a guaranteed-failing ``models.list()`` round-trip.
        """
        if not self._model_listing_unavailable_warned:
            logger.warning(
                "Model listing is unavailable for this endpoint; context-window "
                "reporting disabled for this endpoint."
            )
            self._model_listing_unavailable_warned = True
        else:
            logger.debug("Model listing remains unavailable for this endpoint.")

    async def get_max_prompt_tokens(self, model: str) -> int | None:
        """Return the Anthropic SDK's ``max_input_tokens`` for ``model``.

        On first call, populates a per-instance cache by enumerating
        ``client.models.list()``; subsequent calls are dictionary lookups.
        ``validate_connection()`` already populates the cache, so callers
        that go through normal connection setup never pay for an extra
        round-trip — unless the probe was inconclusive (see
        ``_connection_probe_verdict``), in which case the cache is never seeded
        and this method short-circuits instead of re-attempting the call.

        Resolves aliases (``-latest``, dated suffixes, base/versioned name
        mismatches) via :func:`match_model_id`. Returns ``None`` when the
        SDK is unavailable, the model can't be resolved, or the listing
        call fails — context-window metadata must never block workflow
        execution.

        Note: the value reflects the API's *default* input window. Claude
        models with a 1M-context beta require an explicit beta header,
        which Conductor does not set today; for those models the API still
        reports the default window.
        """
        if not ANTHROPIC_SDK_AVAILABLE or self._client is None:
            return None

        if self._model_listing_unavailable:
            self._log_model_listing_unavailable()
            return None

        await self._ensure_model_cache()
        return self._resolve_model_cache_value(model, self._max_input_cache)

    async def get_max_output_tokens(self, model: str) -> int | None:
        """Return the Anthropic SDK's ``max_tokens`` for ``model``.

        On first call, populates a per-instance cache by enumerating
        ``client.models.list()``; subsequent calls are dictionary lookups.
        ``validate_connection()`` already populates the cache when the
        probe succeeds. Alias resolution uses :func:`match_model_id` so
        ``-latest`` and dated suffixes resolve to the cached entry.

        Returns ``None`` when the SDK is unavailable, the model can't be
        resolved, the listing call fails, or the API reports no output cap
        for the model. Output metadata is best-effort and must never block
        workflow execution.
        """
        if not ANTHROPIC_SDK_AVAILABLE or self._client is None:
            return None

        if self._model_listing_unavailable:
            self._log_model_listing_unavailable()
            return None

        await self._ensure_model_cache()
        return self._resolve_model_cache_value(model, self._max_output_cache)

    def pricing_host(self) -> str | None:
        """Anthropic's API by default; a custom ``base_url`` names its own host."""
        from conductor.engine.pricing import pricing_host_for_base_url

        return pricing_host_for_base_url(self._base_url, default="anthropic")

    async def list_models(self) -> list[str] | None:
        """Return the model ids advertised by the Anthropic API.

        Enumerates ``client.models.list()`` and returns each entry's ``id``.
        Used by ``conductor doctor --models``.

        Returns ``None`` when the SDK is unavailable, the client has not been
        constructed, or the listing call fails — diagnostics must never raise.
        """
        if not ANTHROPIC_SDK_AVAILABLE or self._client is None:
            return None
        if self._model_listing_unavailable:
            self._log_model_listing_unavailable()
            return None
        try:
            models = await self._fetch_all_model_infos()
        except _PartialModelListingError as e:
            logger.warning(
                "Anthropic model listing incomplete (%s); using %d model(s) from completed pages",
                _model_listing_failure(e.cause),
                len(e.models),
            )
            models = e.models
        except (APIConnectionError, APIStatusError, TimeoutError) as e:
            # Transport failures only — anything else (e.g. a parser bug) must
            # surface rather than be swallowed as a diagnostic debug line.
            logger.debug("Failed to list Anthropic models: %s", e)
            return None
        if not models:
            logger.warning(
                "Anthropic models.list() returned no models; metadata remains unresolved."
            )
            return None
        return [model.id for model in models]

    async def get_model_capabilities(self, model: str) -> ModelCapabilityInfo | None:
        """Return reasoning-effort support and prompt-token limits for ``model``.

        Implements the :meth:`AgentProvider.get_model_capabilities` hook (see
        #301).

        Reasoning-effort support is derived from the same static heuristic
        used to gate extended thinking (:func:`is_claude_thinking_model`):
        thinking-capable models (Claude 3.7+ / 4.x / 5) advertise all five
        :data:`ReasoningEffort` levels; other models advertise an empty list
        — a definitive "supports none", not "unknown". Anthropic has no
        notion of a model-specific *default* effort (unlike the Copilot SDK),
        so ``default_reasoning_effort`` is always ``None``.

        ``max_prompt_tokens`` reuses :meth:`get_max_prompt_tokens` (the
        Anthropic SDK's ``max_input_tokens``). ``max_output_tokens`` reuses
        :meth:`get_max_output_tokens` (the Anthropic SDK's ``max_tokens``),
        when available. ``max_context_window_tokens`` is always ``None``.

        Each field is resolved behind its own guard, so a failure in one
        degrades only that field rather than the whole result or the caller.
        The reasoning-effort fields are populated even when the SDK is
        unavailable, ``model`` can't be resolved, or the token-limit lookup
        fails (the heuristic is a pure name match independent of the SDK
        call), so this never returns ``None`` outright.
        """
        try:
            supported_reasoning_efforts = (
                list(get_args(ReasoningEffort)) if is_claude_thinking_model(model) else []
            )
        except Exception as e:  # noqa: BLE001 - diagnostics must never raise
            logger.debug("Failed to resolve reasoning-effort support for %r: %s", model, e)
            supported_reasoning_efforts = None
        try:
            max_prompt_tokens = await self.get_max_prompt_tokens(model)
        except Exception as e:  # noqa: BLE001 - diagnostics must never raise
            logger.debug("Failed to resolve max_prompt_tokens for %r: %s", model, e)
            max_prompt_tokens = None
        try:
            max_output_tokens = await self.get_max_output_tokens(model)
        except Exception as e:  # noqa: BLE001 - diagnostics must never raise
            logger.debug("Failed to resolve max_output_tokens for %r: %s", model, e)
            max_output_tokens = None
        return ModelCapabilityInfo(
            supported_reasoning_efforts=supported_reasoning_efforts,
            default_reasoning_effort=None,
            max_prompt_tokens=max_prompt_tokens,
            max_output_tokens=max_output_tokens,
            max_context_window_tokens=None,
        )

    async def _get_mcp_manager_for_cwd(self, resolved_cwd: str) -> MCPManager | None:
        """Return the pooled MCPManager for ``resolved_cwd``, connecting on first use.

        Each distinct working directory gets its own MCPManager so stdio MCP
        servers are spawned with that directory as their ``cwd``. The lazy
        connect is guarded by a per-cwd ``asyncio.Lock`` so parallel agents
        resolving the same cwd observe exactly one manager (no duplicate
        spawns), while agents with different cwds proceed concurrently.

        Per-server connect is fail-open: a server that fails to connect is
        logged and skipped, and the manager is still pooled as long as at
        least one server connected. When NO servers connect the manager is
        returned but not pooled, so the next agent for the same cwd retries
        the connect (a transient spawn failure does not become permanent).

        Pool lifecycle is bounded by the provider lifetime — ``close()``
        shuts down every pooled manager. v1 intentionally has no
        eviction/LRU.

        Args:
            resolved_cwd: Absolute, normalized working directory that keys
                the pool (``agent.working_dir or os.getcwd()`` at the call
                site; the engine has already resolved ``agent.working_dir``
                to an absolute normpath).

        Returns:
            The pooled manager, or None when no MCP servers are configured
            or the MCP SDK is not installed.
        """
        # Fast path: already pooled.
        if resolved_cwd in self._mcp_managers:
            return self._mcp_managers[resolved_cwd]
        if not self._mcp_servers_config:
            return None

        from conductor.mcp.manager import MCP_SDK_AVAILABLE, MCPManager

        if not MCP_SDK_AVAILABLE:
            logger.warning(
                "MCP servers configured but MCP SDK not installed. "
                "Install with: uv add 'mcp>=2.4.0,<3'"
            )
            return None

        # No guard needed around lock creation: there is no await between the
        # fast-path check above and the per-cwd lock acquisition below, so
        # concurrent coroutines cannot interleave here.
        lock = self._mcp_manager_locks.get(resolved_cwd)
        if lock is None:
            lock = asyncio.Lock()
            self._mcp_manager_locks[resolved_cwd] = lock

        async with lock:
            # Re-check under the per-cwd lock: a concurrent agent may have
            # connected while we were waiting.
            if resolved_cwd in self._mcp_managers:
                return self._mcp_managers[resolved_cwd]

            manager = MCPManager(tool_output=self._tool_output_config)
            for name, config in self._mcp_servers_config.items():
                server_type = config.get("type", "stdio")
                if server_type == "stdio":
                    try:
                        await manager.connect_server(
                            name=name,
                            command=config["command"],
                            args=config.get("args", []),
                            env=config.get("env"),
                            timeout=config.get("timeout"),
                            cwd=resolved_cwd,
                        )
                        logger.info(f"Connected to MCP server '{name}' (cwd={resolved_cwd})")
                    except Exception as e:
                        logger.error(f"Failed to connect to MCP server '{name}': {e}")
                        # Continue with other servers (fail-open per server)
                else:
                    logger.warning(
                        f"MCP server '{name}' has unsupported type '{server_type}' "
                        "(Claude provider only supports 'stdio')"
                    )

            if manager.has_servers():
                self._mcp_managers[resolved_cwd] = manager
            else:
                logger.warning(
                    "No MCP servers connected for cwd=%s; manager not pooled so "
                    "the next agent for this cwd will retry the connect.",
                    resolved_cwd,
                )
            return manager

    async def close(self) -> None:
        """Attempt independent cleanup without losing failures or caller cancellation."""
        workspaces = tuple(self._managed_workspaces.values())
        scrubbers = tuple(workspace.context.process_scopes.scrub for workspace in workspaces)
        ambient_redactor = redaction.current()
        client = self._owned_client

        def start(key: int, operation: Callable[[], Coroutine[None, None, None]]) -> None:
            if key not in self._close_tasks:
                self._close_tasks[key] = asyncio.create_task(operation())

        for workspace in workspaces:
            start(id(workspace), workspace.release)
        for manager in self._mcp_managers.values():
            start(id(manager), manager.close)
        cancelled: asyncio.CancelledError | None = None
        while True:
            http_in_use = any(
                not task.done()
                for workspace in workspaces
                for run in workspace.runs
                for task in run.tasks
            )
            if client is not None and not http_in_use:
                # Invalidate only our own handle, before close can yield.
                if self._client is client:
                    self._client = None
                start(id(client), client.close)
            pending = {task for task in self._close_tasks.values() if not task.done()}
            if not pending:
                break
            try:
                # The enclosing registry owns its deadline; managed releases
                # retain their original native budget. Never cancel siblings.
                await asyncio.wait(pending)
            except asyncio.CancelledError as error:
                cancelled = cancelled or error
        errors: list[Exception] = []
        for task in self._close_tasks.values():
            try:
                task.result()
            except asyncio.CancelledError:
                errors.append(
                    ProviderError(
                        "Provider cleanup is unconfirmed: "
                        "a resource cleanup operation was cancelled",
                        is_retryable=False,
                    )
                )
            except Exception as error:
                errors.append(error)
        if client is not None and http_in_use:
            logger.warning(
                "Provider HTTP cleanup deferred: managed resource owners are still alive"
            )
            if not errors:
                errors.append(
                    ProviderError("Provider HTTP cleanup is unconfirmed", is_retryable=False)
                )
        for cwd, manager in tuple(self._mcp_managers.items()):
            task = self._close_tasks[id(manager)]
            if not task.cancelled() and task.exception() is None:
                del self._mcp_managers[cwd]
                self._mcp_manager_locks.pop(cwd, None)
        if client is not None and not http_in_use:
            task = self._close_tasks[id(client)]
            if not task.cancelled() and task.exception() is None:
                self._owned_client = None
                self._max_input_cache = None
                self._max_output_cache = None
                self._model_listing_unavailable = False
                self._model_listing_unavailable_warned = False
        self._close_tasks = {
            key: task
            for key, task in self._close_tasks.items()
            if task.cancelled() or task.exception() is not None
        }
        for error in errors:
            message = "".join(traceback.format_exception(error))
            for scrub in scrubbers:
                message = scrub(message)
            if ambient_redactor is not None:
                message = ambient_redactor.scrub(message)
            logger.warning("Provider cleanup failed: %s", message)
        if cancelled is not None:
            raise cancelled
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup("Provider cleanup failed", errors)

    async def execute_dialog_turn(
        self,
        system_prompt: str,
        user_message: str,
        history: list[dict[str, str]] | None = None,
        model: str | None = None,
        *,
        managed_workspace: ManagedWorkspaceContext | None = None,
        working_dir: str | None = None,
    ) -> str:
        """Run an HTTP-only dialog with an explicit cwd for managed ownership."""
        from conductor.providers._pydantic_ai.interrupt import _ManagedWorkspace

        async def run(managed_run: _ManagedRun | None = None) -> str:
            return await self._execute_dialog_turn(
                system_prompt,
                user_message,
                history,
                model,
                **({"managed_run": managed_run} if managed_run is not None else {}),
            )

        if managed_workspace is not None:
            workspace = _ManagedWorkspace.for_context(self._managed_workspaces, managed_workspace)
            return await workspace.call(working_dir, run)
        return await run()

    async def release_workspace(self, workspace_root: str) -> None:
        """Release attempted managed resources without closing HTTP or other roots."""
        workspace = self._managed_workspaces.get(workspace_root)
        if workspace is None:
            raise ProviderError("Unknown managed Pydantic AI workspace", is_retryable=False)
        await workspace.release()

    async def reset_for_generation(self) -> None:
        """Clear generation-local diagnostics and the per-cwd MCP pool.

        The HTTP client, model caches and configuration are kept; retained
        managed workspaces are not released.

        Raises:
            ProviderError: An MCP connect is in flight or a manager failed to close.
        """
        self._retry_history.clear()
        await close_mcp_managers_for_generation(
            "claude", self._mcp_managers, self._mcp_manager_locks
        )

    async def _execute_dialog_turn(
        self,
        system_prompt: str,
        user_message: str,
        history: list[dict[str, str]] | None = None,
        model: str | None = None,
        *,
        managed_run: _ManagedRun | None = None,
    ) -> str:
        """Execute a single dialog turn using a Pydantic AI agent.

        Args:
            system_prompt: System prompt providing dialog context.
            user_message: The latest user message.
            history: Optional prior conversation history.
            model: Optional model override. Falls back to provider default.

        Returns:
            The agent's response text.

        Raises:
            ProviderError: If the dialog turn fails.
        """
        from pydantic_ai import Agent
        from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
        from pydantic_ai.models.anthropic import AnthropicModelSettings

        from conductor.config.schema import AgentDef
        from conductor.providers._pydantic_ai.agent_builder import (
            _apply_anthropic_reasoning,
            _coerce_for_thinking,
            _resolve_anthropic_model,
        )

        resolved_model = model or self._default_model

        pydantic_history: list[ModelRequest | ModelResponse] = []
        for msg in history or []:
            if msg["role"] == "user":
                pydantic_history.append(
                    ModelRequest(parts=[UserPromptPart(content=msg["content"])])
                )
            elif msg["role"] == "assistant":
                pydantic_history.append(ModelResponse(parts=[TextPart(content=msg["content"])]))

        model_settings = AnthropicModelSettings()
        max_tokens = 4096

        if self._default_reasoning_effort is not None:
            if not is_claude_thinking_model(resolved_model):
                raise ValidationError(
                    f"Model {resolved_model!r} does not support extended thinking, "
                    f"but default_reasoning_effort={self._default_reasoning_effort!r} "
                    "was configured.",
                    suggestion=(
                        "Use a model that supports extended thinking with budget_tokens, "
                        "or remove the reasoning config."
                    ),
                )
            budget = effort_to_budget_tokens(self._default_reasoning_effort)
            _, coerced_max = _coerce_for_thinking(
                temperature=None,
                max_tokens=max_tokens,
                thinking={"type": "enabled", "budget_tokens": budget},
                model=resolved_model,
            )
            coerced_max = coerced_max or max_tokens
            model_settings["max_tokens"] = coerced_max
            _apply_anthropic_reasoning(
                model_settings, self._default_reasoning_effort, resolved_model
            )
        else:
            model_settings["max_tokens"] = max_tokens

        try:
            dummy_agent = AgentDef(
                name="dialog_agent",
                model=resolved_model,
                prompt="",
                timeout_seconds=None,
                max_session_seconds=None,
                max_agent_iterations=None,
            )
            pydantic_model = _resolve_anthropic_model(
                agent=dummy_agent,
                default_model=self._default_model,
                api_key=self._api_key,
                base_url=self._base_url,
                auth_token=self._auth_token,
                timeout=self._timeout,
                resolve_environment=self._resolve_environment,
            )

            pydantic_agent = Agent(
                model=pydantic_model,
                output_type=str,
                system_prompt=system_prompt,
                model_settings=model_settings,
                retries=0,
            )
            if managed_run is not None:
                managed_run.check_dispatch()
            result = await pydantic_agent.run(
                user_prompt=user_message,
                message_history=pydantic_history,
            )
            if managed_run is not None:
                managed_run.check_dispatch()
            return str(result.output)
        except ValidationError:
            raise
        except Exception as exc:
            raise ProviderError(
                f"Dialog turn failed: {exc}",
                is_retryable=False,
            ) from exc

    async def execute(
        self,
        agent: AgentDef,
        context: dict[str, Any],
        rendered_prompt: str,
        *,
        tools: list[str] | None = None,
        interrupt_signal: asyncio.Event | None = None,
        event_callback: EventCallback | None = None,
        skill_directories: list[str] | None = None,
        custom_agents: list[dict[str, Any]] | None = None,
        extra_mcp_servers: dict[str, Any] | None = None,
        continuation_state: object | None = None,
        suppress_mcp_servers: bool = False,
        managed_workspace: ManagedWorkspaceContext | None = None,
    ) -> AgentOutput:
        """Execute with explicit managed ownership, or the unchanged legacy pipeline."""
        from conductor.providers._pydantic_ai.interrupt import _ManagedWorkspace

        async def run(managed_run: _ManagedRun | None = None) -> AgentOutput:
            return await self._execute(
                agent,
                context,
                rendered_prompt,
                tools=tools,
                interrupt_signal=interrupt_signal,
                event_callback=event_callback,
                skill_directories=skill_directories,
                custom_agents=custom_agents,
                extra_mcp_servers=extra_mcp_servers,
                continuation_state=continuation_state,
                suppress_mcp_servers=suppress_mcp_servers,
                **({"managed_run": managed_run} if managed_run is not None else {}),
            )

        if managed_workspace is not None:
            if agent.settings_dir or agent.session_key or custom_agents or extra_mcp_servers:
                raise ProviderError(
                    "Managed ClaudeProvider cannot honor settings, "
                    "native sessions or plugin components",
                    is_retryable=False,
                )
            workspace = _ManagedWorkspace.for_context(self._managed_workspaces, managed_workspace)
            return await workspace.call(agent.working_dir, run)
        return await run()

    async def _execute(
        self,
        agent: AgentDef,
        context: dict[str, Any],
        rendered_prompt: str,
        *,
        tools: list[str] | None = None,
        interrupt_signal: asyncio.Event | None = None,
        event_callback: EventCallback | None = None,
        skill_directories: list[str] | None = None,
        custom_agents: list[dict[str, Any]] | None = None,
        extra_mcp_servers: dict[str, Any] | None = None,
        continuation_state: object | None = None,
        suppress_mcp_servers: bool = False,
        managed_run: _ManagedRun | None = None,
    ) -> AgentOutput:
        """Execute an agent using the Pydantic AI pipeline.

        Args:
            agent: Agent definition from workflow config.
            context: Accumulated workflow context.
            rendered_prompt: Jinja2-rendered user prompt.
            tools: List of tool names available to this agent. ``None`` grants
                all MCP tools, ``[]`` grants none, and a list filters to the
                named tools.
            interrupt_signal: Optional event for mid-agent interrupt signaling.
                When set during the agentic loop, the agent is asked for a
                partial result and the output is returned with ``partial=True``.
            skill_directories: Ignored. Claude has no server-side skill
                surface without adopting the container/code-execution
                beta, so :class:`AgentExecutor` has already eager-injected
                the skill content into ``rendered_prompt`` for this
                provider (see :attr:`AgentProvider.supports_native_skills`).
            custom_agents: Ignored. Declares ``plugins=False``, so
                :class:`AgentExecutor` refuses ``plugins:`` on this
                provider before reaching here and this is always ``None``.
            extra_mcp_servers: Ignored, for the same reason.
            continuation_state: Optional Pydantic AI message history from a
                completed run on this provider. When provided, the run
                continues that conversation with ``rendered_prompt`` as the
                next user turn (``supports_continuation`` is ``True``).

        Returns:
            Normalized AgentOutput with structured content.

        Raises:
            ProviderError: If SDK execution fails.
            ValidationError: If output doesn't match schema.
        """
        del skill_directories  # Claude relies on eager preamble injection (see docstring).
        from conductor.providers._pydantic_ai.agent_builder import (
            build_agent,
            resolve_anthropic_effective_max_tokens,
        )
        from conductor.providers._pydantic_ai.compaction import CompactionConfig
        from conductor.providers._pydantic_ai.compaction_window import (
            resolve_compaction_plan,
            resolve_compaction_window,
            resolve_output_limit,
            tool_buffer_tokens,
        )
        from conductor.providers._pydantic_ai.events import emit_compaction_config
        from conductor.providers._pydantic_ai.retry import RetryConfig as PydanticRetryConfig
        from conductor.providers._pydantic_ai.runner import run_agent_pipeline

        if managed_run is not None:
            managed_run.check_dispatch()
            event_callback = managed_run.callback(event_callback)
        resolved_cwd = (
            managed_run.cwd if managed_run is not None else agent.working_dir or os.getcwd()
        )
        # A synthetic, tool-free execution (OutputValidator's grader) runs
        # with no MCP toolset at all rather than the workflow's servers.
        if suppress_mcp_servers:
            manager = None
        elif managed_run is not None:
            manager = await managed_run.workspace.manager_for(
                managed_run, self._mcp_servers_config, self._tool_output_config
            )
        else:
            manager = await self._get_mcp_manager_for_cwd(resolved_cwd)

        effective_model = agent.model or self._default_model
        effective_max_tokens = resolve_anthropic_effective_max_tokens(
            agent,
            default_max_tokens=self._default_max_tokens,
            default_reasoning_effort=self._default_reasoning_effort,
            default_model=self._default_model,
        )
        window = await resolve_compaction_window(
            provider=self,
            model=effective_model,
            has_custom_base_url=self._base_url is not None,
        )
        if managed_run is not None:
            managed_run.check_dispatch()
        output_limit = await resolve_output_limit(
            provider=self,
            model=effective_model,
            effective_max_tokens=effective_max_tokens,
            user_configured=(
                getattr(agent, "max_tokens", None) is not None or self._max_tokens_user_configured
            ),
        )
        if managed_run is not None:
            managed_run.check_dispatch()
        tool_buffer = tool_buffer_tokens(self._tool_output_config)
        plan = resolve_compaction_plan(
            window=window.tokens,
            output_limit=output_limit.tokens,
            tool_buffer=tool_buffer,
        )
        if plan.enabled:
            assert plan.trigger_tokens is not None  # guaranteed by resolve_compaction_plan
            assert plan.target_tokens is not None
            compaction_cfg: CompactionConfig | None = CompactionConfig(
                window_tokens=window.tokens,
                window_source=window.source,
                output_limit_tokens=output_limit.tokens,
                output_limit_source=output_limit.source,
                trigger_tokens=plan.trigger_tokens,
                target_tokens=plan.target_tokens,
                event_callback=event_callback,
                agent_name=agent.name,
                model_name=effective_model,
            )
        else:
            compaction_cfg = None
        emit_compaction_config(
            event_callback,
            agent_name=agent.name,
            model=effective_model,
            context_window=window.tokens,
            context_window_source=window.source,
            output_limit=output_limit.tokens,
            output_limit_source=output_limit.source,
            enabled=plan.enabled,
            disabled_reason=plan.disabled_reason,
            trigger_tokens=plan.trigger_tokens,
            target_tokens=plan.target_tokens,
            tool_buffer=tool_buffer,
            effective_tool_buffer=plan.effective_tool_buffer,
        )

        def build_agent_fn(
            toolsets: list[Any], *, max_parse_recovery_attempts: int, compaction: Any | None = None
        ) -> Any:
            if managed_run is not None:
                managed_run.check_dispatch()
            return build_agent(
                agent=agent,
                system_prompt=agent.system_prompt or "",
                rendered_prompt=rendered_prompt,
                default_model=self._default_model,
                default_temperature=self._default_temperature,
                default_max_tokens=self._default_max_tokens,
                default_reasoning_effort=self._default_reasoning_effort,
                max_parse_recovery_attempts=max_parse_recovery_attempts,
                api_key=self._api_key,
                auth_token=self._auth_token,
                base_url=self._base_url,
                timeout=self._timeout,
                resolve_environment=self._resolve_environment,
                toolsets=toolsets,
                compaction=compaction,
            )

        retry_config = PydanticRetryConfig(
            max_attempts=self._retry_config.max_attempts,
            base_delay=self._retry_config.base_delay,
            max_delay=self._retry_config.max_delay,
            jitter=self._retry_config.jitter,
            backoff=self._retry_config.backoff,
            retry_on=(
                list(self._retry_config.retry_on)
                if self._retry_config.retry_on is not None
                else None
            ),
            max_parse_recovery_attempts=self._retry_config.max_parse_recovery_attempts,
        )

        max_iterations = (
            agent.max_agent_iterations
            if agent.max_agent_iterations is not None
            else self._default_max_agent_iterations
        )
        max_session = (
            agent.max_session_seconds
            if agent.max_session_seconds is not None
            else self._default_max_session_seconds
        )

        self._retry_history.clear()

        # continuation_state is ``object`` at the AgentOutput boundary because
        # the value is provider-opaque; on this provider it can only be the
        # ``all_messages()`` list a prior execute() produced.
        message_history = cast("Sequence[ModelMessage] | None", continuation_state)

        return await run_agent_pipeline(
            agent=agent,
            rendered_prompt=rendered_prompt,
            mcp_manager=manager,
            tools=tools,
            tool_output_config=self._tool_output_config,
            retry_config=retry_config,
            interrupt_signal=interrupt_signal,
            event_callback=event_callback,
            max_agent_iterations=max_iterations,
            max_session_seconds=max_session,
            default_model=self._default_model,
            retry_history=self._retry_history,
            build_agent_fn=build_agent_fn,
            message_history=message_history,
            compaction=compaction_cfg,
            **({"managed_run": managed_run} if managed_run is not None else {}),
        )
