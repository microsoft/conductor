"""OpenAI provider implementation on the shared Pydantic AI runtime.

This module provides the ``OpenAIProvider`` class for executing agents via the
OpenAI API using the Pydantic AI agent loop shared with ``ClaudeProvider``. It
uses the same :mod:`~conductor.providers._pydantic_ai.runner` pipeline, the
same MCP toolset bridge, and the same retry/interrupt/event contracts.

Error Handling Strategy:
- ValidationError: Used for invalid inputs, schema violations, and parameter range
  errors. These are non-retryable and indicate user/configuration errors that
  should fail fast. Examples: temperature out of range, missing API key, invalid
  output schema.
- ProviderError: Used for API failures, network errors, and SDK exceptions. These
  may be retryable (connection errors, rate limits) or non-retryable (invalid API
  key).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import traceback
from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel

from conductor import redaction
from conductor.config.schema import AgentDef, ToolOutputConfig
from conductor.exceptions import ProviderError, ValidationError
from conductor.execution.types import ManagedWorkspaceContext
from conductor.mcp.manager import MCPManager
from conductor.providers._generation_reset import close_mcp_managers_for_generation
from conductor.providers._pydantic_ai.model_listing import (
    ModelTokenLimits,
    extract_model_token_limits,
)
from conductor.providers.base import (
    AgentOutput,
    AgentProvider,
    EventCallback,
    ModelCapabilityInfo,
    match_model_id,
)
from conductor.providers.capabilities import ProviderCapabilities
from conductor.providers.reasoning import ReasoningEffort, resolve_reasoning_effort

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pydantic_ai.messages import ModelMessage

    from conductor.engine.pricing import ModelPricing
    from conductor.providers._pydantic_ai.interrupt import _ManagedRun, _ManagedWorkspace


def _import_openai_sdk() -> tuple[bool, Any]:
    """Import the OpenAI SDK and return availability flag plus module reference."""
    try:
        import openai

        return True, openai
    except ImportError:
        return False, None


def _import_async_page() -> Any:
    """Import the SDK's paginator base class, or ``None`` when unavailable."""
    try:
        from openai.pagination import AsyncPage

        return AsyncPage
    except ImportError:
        return None


OPENAI_SDK_AVAILABLE, openai = _import_openai_sdk()
AsyncPage = _import_async_page()

if TYPE_CHECKING:
    from openai import AsyncOpenAI

logger = logging.getLogger(__name__)

# Upper bound on models drained from a listing paginator. A misbehaving proxy
# that paginates forever must not hang validate_connection/doctor/first execute.
MAX_MODEL_LISTING_ITEMS = 2_000

_OPENAI_REASONING_EFFORTS: tuple[str, ...] = ("low", "medium", "high")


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
    max_parse_recovery_attempts: int = 2


class OpenAIProvider(AgentProvider):
    """OpenAI API provider built on the shared Pydantic AI runtime.

    Translates Conductor agent definitions into Pydantic AI/OpenAI API calls and
    normalizes responses into :class:`~conductor.providers.base.AgentOutput`.
    Supports incremental event streaming, structured output via tool use, retry
    logic, interrupts, and workflow-level MCP servers.

    Example:
        >>> provider = OpenAIProvider(api_key="sk-...")
        >>> await provider.validate_connection()
        True
        >>> await provider.close()
    """

    CAPABILITIES = ProviderCapabilities(
        tier="stable",
        # ``runtime.mcp_servers`` are forwarded via the Pydantic AI MCP toolset bridge.
        mcp_tools=True,
        # Per-agent ``tools:`` allowlists are passed through to the Pydantic AI agent.
        workflow_tools_passthrough=True,
        streaming_events=True,
        native_otel_spans=True,
        # Chat Completions never returns reasoning content from api.openai.com; only
        # third-party proxies echoing ``reasoning_content`` would surface it. This
        # becomes ``True`` only on an OpenAIResponsesModel backend.
        agent_reasoning_events=False,
        # OpenAI's reasoning models accept low/medium/high. ``xhigh`` arrived with the
        # GPT-5.1-Codex-Max generation and upstream support is unverified for arbitrary
        # endpoints, so declare the narrower tuple.
        reasoning_effort=("low", "medium", "high"),
        # Tool-based structured output: the schema is enforced via a forced tool call.
        structured_output="native",
        # ``interrupt_signal`` is monitored by the shared Pydantic AI interrupt helper.
        interrupt=True,
        # ``max_session_seconds`` is enforced by the shared Pydantic AI interrupt helper.
        max_session_seconds=True,
        # OpenAI's API is stateless per-request — no session state to persist across
        # ``conductor resume``.
        checkpoint_resume=False,
        # ``reset_for_generation`` clears diagnostics and strictly closes the per-cwd MCP
        # pool while keeping the HTTP client.
        generation_reset=True,
        # Token counts and model identifier are populated on every AgentOutput.
        usage_tracking=True,
        # No global mutable state — safe to run N parallel agents.
        concurrent_safe=True,
        # The resolved ``working_dir`` selects the MCPManager pool key and is forwarded
        # to stdio MCP server ``cwd``.
        working_dir=True,
        managed_local_workspace=True,
        # Skill content is eagerly injected into the rendered prompt by
        # :class:`~conductor.executor.agent.AgentExecutor` (OpenAI's Responses/Chat
        # Completions API has no native skill-directory surface).
        skills=True,
        # No plugin support: there is no subagent or MCP surface native to the OpenAI
        # API that Conductor can deconstruct into.
        plugins=False,
        upstream_pin=None,
        maintainer="@microsoft/conductor",
    )

    @property
    def supports_native_skills(self) -> bool:
        """OpenAI has no native skill-directory surface; rely on eager injection."""
        return False

    @property
    def supports_native_plugins(self) -> bool:
        """OpenAI has no native plugin/subagent surface."""
        return False

    @property
    def supports_continuation(self) -> bool:
        """Pydantic AI message history resumes a completed run in memory."""
        return True

    def __init__(
        self,
        api_key: str | None = None,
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
        headers: dict[str, str] | None = None,
        *,
        resolve_environment: bool = True,
    ) -> None:
        """Initialize the OpenAI provider.

        Args:
            api_key: OpenAI API key. If ``None`` and no custom ``base_url`` is set,
                falls back to ``OPENAI_API_KEY``. A custom ``base_url`` requires an
                explicit ``api_key`` because Conductor will not forward an ambient
                ``OPENAI_API_KEY`` to a non-OpenAI endpoint.
            base_url: Optional custom API endpoint. Resolves from ``OPENAI_BASE_URL``
                when not passed explicitly. When set, ``api_key`` must also be provided
                explicitly.
            model: Default model to use. Defaults to ``gpt-5.6-terra``.
            temperature: Default temperature (0.0-2.0).
            max_tokens: Maximum output tokens. Omitted from the request when
                unset, so the server applies the model's own default; the
                compaction output reserve assumes 16384 in that case.
            timeout: Request timeout in seconds. Defaults to 600s.
            retry_config: Optional retry configuration. Uses default if not provided.
            mcp_servers: Optional MCP server configurations for tool support.
                Each server config should have: command, args, env (optional).
            max_agent_iterations: Maximum tool-use iterations per agent execution.
                Defaults to 50 if not specified.
            max_session_seconds: Maximum wall-clock duration for agent sessions.
                Defaults to None (unlimited).
            default_reasoning_effort: Workflow-wide default reasoning effort applied
                when an agent does not declare its own ``reasoning`` config. Mapped to
                OpenAI's ``reasoning_effort`` parameter on supported models.
            tool_output: MCP tool result output-size configuration.
            headers: Extra HTTP headers sent with every request, as the SDK
                client's ``default_headers``.
            resolve_environment: Resolve missing credentials and endpoint from
                the environment. False preserves host-effective settings.

        Raises:
            ProviderError: If the OpenAI SDK is not installed.
            ValidationError: If no API key is available or parameters are out of range.
        """
        if not OPENAI_SDK_AVAILABLE:
            raise ProviderError(
                "OpenAI SDK not installed",
                suggestion="Install with: uv add 'openai>=3.26.0,<4'",
            )

        self._client: AsyncOpenAI | None = None
        self._owned_client: AsyncOpenAI | None = None
        self._close_tasks: dict[int, asyncio.Task[None]] = {}
        self._api_key = api_key
        self._resolve_environment = resolve_environment
        self._base_url = base_url
        self._headers = dict(headers) if headers else None
        self._model_user_configured = model is not None
        self._default_model = model or "gpt-5.6-terra"

        if temperature is not None:
            self._validate_temperature(temperature)
        self._default_temperature = temperature

        # Validate and store max_tokens (enforce schema bounds at instantiation)
        self._max_tokens_user_configured = max_tokens is not None
        if max_tokens is not None:
            self._validate_max_tokens(max_tokens)
        self._default_max_tokens = max_tokens

        self._timeout = timeout
        self._sdk_version: str | None = None
        self._retry_config = retry_config or RetryConfig()
        self._retry_history: list[dict[str, Any]] = []
        self._default_max_agent_iterations = (
            max_agent_iterations if max_agent_iterations is not None else 50
        )
        self._default_max_session_seconds = max_session_seconds
        self._default_reasoning_effort: ReasoningEffort | None = default_reasoning_effort
        self._tool_output_config = tool_output or ToolOutputConfig()

        self._mcp_servers_config = mcp_servers
        self._mcp_managers: dict[str, MCPManager] = {}
        self._mcp_manager_locks: dict[str, asyncio.Lock] = {}
        self._managed_workspaces: dict[str, _ManagedWorkspace] = {}

        if self._base_url is None and resolve_environment:
            self._base_url = os.environ.get("OPENAI_BASE_URL")

        # Set when validate_connection()'s models.list() probe is inconclusive
        # (see _connection_probe_verdict) rather than a confirmed success.
        # diagnostics.py surfaces this note instead of silently claiming "connected".
        self._connection_probe_note: str | None = None
        self._model_listing_unavailable = False
        self._model_listing_unavailable_warned = False

        # Cache of model_id -> max_input_tokens / max_output_tokens populated
        # lazily on first get_max_prompt_tokens/get_max_output_tokens call.
        # Guarded by an asyncio.Lock to avoid racing concurrent first-callers
        # and emitting duplicate models.list() requests.
        self._model_limits_cache: dict[str, ModelTokenLimits] | None = None
        self._model_cache_lock = asyncio.Lock()

        self._initialize_client()

    def _initialize_client(self) -> None:
        """Initialize the OpenAI client and log SDK version.

        Model verification is deferred to :meth:`validate_connection` to keep
        initialization synchronous.
        """
        if not OPENAI_SDK_AVAILABLE or openai is None:
            return

        from openai import AsyncOpenAI

        client_kwargs: dict[str, Any] = {"timeout": self._timeout, "max_retries": 0}

        # A custom base_url must be paired with an explicit api_key. Conductor does not
        # forward an ambient OPENAI_API_KEY to a non-OpenAI endpoint.
        if self._base_url is not None and self._api_key is None:
            raise ValidationError(
                "A custom base_url requires an explicit api_key.",
                suggestion="Pass api_key in the provider config; Conductor will not forward "
                "an ambient OPENAI_API_KEY to a non-OpenAI endpoint.",
            )

        if self._api_key is not None:
            client_kwargs["api_key"] = self._api_key
        else:
            # Only fall back to the ambient key when no custom base_url was requested.
            effective_api_key = (
                os.environ.get("OPENAI_API_KEY") if self._resolve_environment else None
            )
            if not effective_api_key:
                raise ValidationError(
                    "OPENAI_API_KEY environment variable is not set and no api_key was provided",
                    suggestion="Set OPENAI_API_KEY or pass api_key to the provider.",
                )
            client_kwargs["api_key"] = effective_api_key

        if self._base_url is not None:
            client_kwargs["base_url"] = self._base_url
        elif not self._resolve_environment:
            client_kwargs["base_url"] = "https://api.openai.com/v1"

        if self._headers:
            client_kwargs["default_headers"] = dict(self._headers)

        self._client = AsyncOpenAI(**client_kwargs)
        self._owned_client = self._client

        if openai is not None:
            self._sdk_version = getattr(openai, "__version__", "unknown")
            logger.info(f"Initialized OpenAI provider with SDK version {self._sdk_version}")

    def _validate_temperature(self, temperature: float) -> None:
        """Validate temperature parameter is in the OpenAI-acceptable range.

        Args:
            temperature: Temperature value to validate.

        Raises:
            ValidationError: If temperature is out of range (0.0-2.0).
        """
        if not (0.0 <= temperature <= 2.0):
            raise ValidationError(
                f"Temperature must be between 0.0 and 2.0 (OpenAI range), got {temperature}",
                suggestion="Adjust temperature to be within the valid range",
            )

    def _validate_max_tokens(self, max_tokens: int) -> None:
        """Validate max_tokens parameter is in an acceptable range.

        Args:
            max_tokens: Max tokens value to validate.

        Raises:
            ValidationError: If max_tokens is out of range (1-200000).
        """
        if not (1 <= max_tokens <= 200000):
            raise ValidationError(
                f"max_tokens must be between 1 and 200000, got {max_tokens}",
                suggestion="Adjust max_tokens to be within the valid range",
            )

    def get_retry_history(self) -> list[dict[str, Any]]:
        """Get the retry history for debugging purposes.

        Returns:
            List of dictionaries containing retry attempt details.
        """
        return self._retry_history.copy()

    async def validate_connection(self) -> bool:
        """Verify the provider can connect to the OpenAI API.

        ``models.list()`` is not implemented by every OpenAI-compatible endpoint
        (Ollama returns 404, some LiteLLM/Databricks gateways return other non-auth
        status codes while ``/v1/chat/completions`` works), so a non-connection,
        non-credential HTTP failure from this probe is treated as inconclusive
        rather than fatal: the workflow proceeds and credentials are verified at
        the first agent execution instead. Only an unreachable host, rejected
        credentials (401/403), or a non-HTTP error still fail startup.

        Returns:
            True if connection successful (or probe inconclusive), False otherwise.
        """
        if self._client is None:
            return False

        try:
            models_page = await self._client.models.list()
            self._report_available_models(models_page)
            self._connection_probe_note = None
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
            False when the failure indicates an unreachable host, rejected credentials,
            or a non-HTTP error. True when the endpoint returned some other HTTP status
            (it likely doesn't implement model listing) — startup proceeds and
            credentials are verified on the first agent call.
        """
        if isinstance(exc, openai.APIConnectionError):
            logger.error(f"Connection validation failed: {exc}")
            return False

        if isinstance(exc, openai.APIStatusError):
            # APIStatusError exposes status_code as a typed attribute.
            status_code: int | None = getattr(exc, "status_code", None)
        else:
            # Fall back for a duck-typed error (e.g. a gateway-layer httpx.HTTPStatusError)
            # that carries a status code without being an APIStatusError itself.
            status_code = getattr(exc, "status_code", None)
            if status_code is None:
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
            # A duck-typed status_code may be a non-int (e.g. a stringified "401" from
            # a proxy wrapper) or an auto-created Mock attribute; neither is usable for
            # the 401/403 check below, so route it into the fail-closed arm. `bool` is
            # excluded explicitly since ``isinstance(True, int)`` is ``True``.
            if not isinstance(status_code, int) or isinstance(status_code, bool):
                status_code = None

        if status_code is None:
            logger.error(f"Connection validation failed: {exc}")
            return False

        if status_code in (401, 403):
            logger.error(f"Connection validation failed: {exc}")
            return False

        logger.warning(
            f"Could not verify connection via models.list() (HTTP {status_code}): {exc}. "
            "This endpoint may not implement /v1/models. Continuing startup; credentials "
            "will be verified on the first agent call."
        )
        self._connection_probe_note = f"unverified (HTTP {status_code})"
        self._model_listing_unavailable = True
        self._model_listing_unavailable_warned = False
        return True

    def _report_available_models(self, models_page: Any) -> None:
        """Log available models and seed the token-limits cache.

        Seeds ``_model_limits_cache`` so the first call to
        :meth:`get_max_prompt_tokens` / :meth:`get_max_output_tokens`
        doesn't pay for an extra round-trip, and warns when an explicitly
        requested model is absent from the listing.

        Args:
            models_page: The result of ``client.models.list()``.
        """
        available_models = [model.id for model in models_page.data]
        logger.info(f"Available OpenAI models: {', '.join(available_models)}")

        if self._model_user_configured:
            self._warn_if_requested_model_missing(available_models)

        if not available_models:
            # An empty probe page must not install an empty cache — that would
            # mark token limits as resolved for the process lifetime.
            logger.warning(
                "Model listing returned no models; context-window limits "
                "remain unresolved and the next lookup will retry."
            )
            return

        self._install_model_limits_cache(list(models_page.data))

    def _warn_if_requested_model_missing(self, available_models: list[str]) -> None:
        """Warn when an explicitly requested model is absent from the listing.

        The hardcoded fallback default is never warned about: per-agent
        ``model:`` overrides may make it unused, so a mismatch would be a
        false positive on endpoints (e.g. proxies) that don't list it.
        """
        if self._default_model in available_models:
            logger.debug(f"Requested model '{self._default_model}' verified in available models")
            return
        logger.warning(
            f"Requested model '{self._default_model}' is not in the list of "
            f"available models. API calls may fail. Available: {available_models}"
        )

    def _install_model_limits_cache(self, models_data: list[Any]) -> None:
        """Replace the model token-limits cache with a fresh mapping."""
        self._model_limits_cache = {
            info.id: extract_model_token_limits(info) for info in models_data
        }

    def _resolve_model_limits(self, model: str) -> ModelTokenLimits | None:
        """Resolve ``model`` against the cached token limits using alias matching.

        Returns ``None`` when the cache is empty or no alias matches.
        """
        cache = self._model_limits_cache
        if cache is None:
            return None
        matched_id = match_model_id(model, cache.keys())
        if matched_id is None:
            return None
        return cache.get(matched_id)

    async def _fetch_model_infos(self) -> list[Any]:
        """Return every model metadata item emitted by the OpenAI SDK paginator.

        ``client.models.list()`` returns an awaitable paginator. ``AsyncPage``
        declares a ``data`` attribute, so checking for ``data`` first would
        return only the first page and never drain a real paginator — every
        model past page one would silently not exist for context-window
        resolution on paginating gateways (OpenRouter/LiteLLM/vLLM). A real
        paginator (``isinstance`` against the SDK's ``AsyncPage`` — duck checks
        are unreliable since a bare ``MagicMock`` auto-creates every attribute)
        is drained with ``async for``, bounded by :data:`MAX_MODEL_LISTING_ITEMS`
        so a proxy that paginates forever cannot hang the caller. The ``data``
        shortcut remains for legacy single-page mocks only.
        """
        assert self._client is not None
        result = self._client.models.list()
        page: Any = await result if inspect.isawaitable(result) else result
        if AsyncPage is None or not isinstance(page, AsyncPage):
            data: Any = getattr(page, "data", None)
            if data is not None:
                return list(data)
            models: list[Any] = []
            async for model in page:
                models.append(model)
            return models
        models = []
        async for model in page:
            models.append(model)
            if len(models) >= MAX_MODEL_LISTING_ITEMS:
                logger.warning(
                    "Model listing exceeded %d items and was truncated; "
                    "the endpoint paginates beyond the supported bound.",
                    MAX_MODEL_LISTING_ITEMS,
                )
                break
        return models

    async def _ensure_model_limits_cache(self) -> None:
        """Populate model token-limits cache if not already filled.

        Uses the double-checked locking pattern: the cache is re-verified
        after acquiring the lock, so concurrent first-callers issue exactly
        one ``client.models.list()`` round-trip.
        """
        if self._model_limits_cache is not None:
            return

        if self._client is None:
            return

        async with self._model_cache_lock:
            if self._model_limits_cache is not None:
                return
            try:
                models = await self._fetch_model_infos()
            except Exception as e:  # noqa: BLE001 - best-effort; don't poison the cache
                # Don't cache the failure — let the next call retry.
                logger.debug("Failed to list OpenAI models: %s", e)
                return
            if not models:
                # Don't cache an empty listing as resolved — a proxy may return an
                # empty page transiently; leave the cache unset so the next call retries.
                logger.warning(
                    "Model listing returned no models; context-window limits "
                    "remain unresolved and the next lookup will retry."
                )
                return
            self._install_model_limits_cache(models)

    def _log_model_listing_unavailable(self) -> None:
        """Log that model listing is unavailable, once at warning then at debug.

        Called by ``get_max_prompt_tokens`` / ``get_max_output_tokens`` / ``list_models``
        when ``_model_listing_unavailable`` is set so repeated calls don't each
        re-attempt a guaranteed-failing ``models.list()`` round-trip.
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
        """Return the maximum prompt tokens advertised for ``model``.

        On first call, populates a per-instance cache by calling
        ``client.models.list()``; subsequent calls are dictionary lookups.
        ``validate_connection()`` already populates the cache when the probe
        succeeds. Alias resolution uses :func:`match_model_id` so ``-latest``
        and dated suffixes resolve to the cached entry.

        Returns ``None`` when the SDK is unavailable, the model can't be
        resolved, the listing call fails, or the API reports no input cap
        for the model. Context-window metadata is best-effort and must never
        block workflow execution.
        """
        if not OPENAI_SDK_AVAILABLE or self._client is None:
            return None

        if self._model_listing_unavailable:
            self._log_model_listing_unavailable()
            return None

        await self._ensure_model_limits_cache()
        limits = self._resolve_model_limits(model)
        return limits.max_input_tokens if limits is not None else None

    async def get_max_output_tokens(self, model: str) -> int | None:
        """Return the maximum output tokens advertised for ``model``.

        On first call, populates a per-instance cache by calling
        ``client.models.list()``; subsequent calls are dictionary lookups.
        ``validate_connection()`` already populates the cache when the probe
        succeeds. Alias resolution uses :func:`match_model_id`.

        Returns ``None`` when the SDK is unavailable, the model can't be
        resolved, the listing call fails, or the API reports no output cap
        for the model. Output metadata is best-effort and must never block
        workflow execution.
        """
        if not OPENAI_SDK_AVAILABLE or self._client is None:
            return None

        if self._model_listing_unavailable:
            self._log_model_listing_unavailable()
            return None

        await self._ensure_model_limits_cache()
        limits = self._resolve_model_limits(model)
        return limits.max_output_tokens if limits is not None else None

    async def list_models(self) -> list[str] | None:
        """Return the model ids advertised by the OpenAI API.

        Returns ``None`` when the client is unavailable or the listing call fails.
        """
        if not OPENAI_SDK_AVAILABLE or self._client is None:
            return None
        if self._model_listing_unavailable:
            self._log_model_listing_unavailable()
            return None
        try:
            models = await self._fetch_model_infos()
        except Exception as e:  # noqa: BLE001 - diagnostics must never raise
            logger.debug("Failed to list OpenAI models: %s", e)
            return None
        return [model.id for model in models]

    async def get_model_capabilities(self, model: str) -> ModelCapabilityInfo | None:
        """Return reasoning-effort support and prompt-token limits for ``model``.

        OpenAI does not expose token limits through its model listing, so only
        reasoning-effort capability is inferred from the pydantic-ai model profile.
        Returns ``None`` when the profile cannot be queried.
        """
        from conductor.providers._pydantic_ai.agent_builder import (
            _openai_model_supports_reasoning,
        )

        supports_reasoning = _openai_model_supports_reasoning(model, self._base_url)
        if supports_reasoning is None:
            return None
        supported = list(_OPENAI_REASONING_EFFORTS) if supports_reasoning else []
        return ModelCapabilityInfo(
            supported_reasoning_efforts=supported,
            default_reasoning_effort=None,
            max_prompt_tokens=None,
            max_output_tokens=None,
            max_context_window_tokens=None,
        )

    async def get_model_pricing(self, model: str) -> ModelPricing | None:
        """OpenAI pricing is not provided by the SDK; return None."""
        del model
        return None

    def pricing_host(self) -> str | None:
        """OpenAI's API by default; a custom ``base_url`` names its own host."""
        from conductor.engine.pricing import pricing_host_for_base_url

        return pricing_host_for_base_url(self._base_url, default="openai")

    async def _get_mcp_manager_for_cwd(self, resolved_cwd: str) -> MCPManager | None:
        """Return the pooled MCPManager for ``resolved_cwd``, connecting on first use.

        Mirrors :meth:`ClaudeProvider._get_mcp_manager_for_cwd` exactly.
        """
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

        lock = self._mcp_manager_locks.get(resolved_cwd)
        if lock is None:
            lock = asyncio.Lock()
            self._mcp_manager_locks[resolved_cwd] = lock

        async with lock:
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
                else:
                    logger.warning(
                        f"MCP server '{name}' has unsupported type '{server_type}' "
                        "(OpenAI provider only supports 'stdio')"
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
        self._close_tasks = {
            key: task
            for key, task in self._close_tasks.items()
            if task.cancelled() or task.exception() is not None
        }
        self._model_limits_cache = None
        self._model_listing_unavailable = False
        self._model_listing_unavailable_warned = False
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
            "openai", self._mcp_managers, self._mcp_manager_locks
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
        """Execute a single dialog turn using a Pydantic AI OpenAI agent.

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
        from pydantic_ai.models.openai import OpenAIChatModelSettings

        from conductor.providers._pydantic_ai.agent_builder import (
            _openai_model_supports_reasoning,
            _resolve_openai_model,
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

        model_settings: OpenAIChatModelSettings = OpenAIChatModelSettings()
        max_tokens = 4096
        model_settings["max_tokens"] = max_tokens

        if self._default_reasoning_effort is not None:
            assert self.CAPABILITIES is not None
            supported = self.CAPABILITIES.reasoning_effort
            if supported is None or self._default_reasoning_effort not in supported:
                supported_list = sorted(supported) if supported else []
                raise ValidationError(
                    f"Default reasoning effort {self._default_reasoning_effort!r} is not supported "
                    f"by the OpenAI provider. Supported efforts: {supported_list}.",
                    suggestion=(
                        "Choose a supported reasoning effort level, or use the "
                        "Copilot or Claude provider for 'max'."
                    ),
                )
            supports_reasoning = _openai_model_supports_reasoning(resolved_model, self._base_url)
            if supports_reasoning is False:
                raise ValidationError(
                    f"Model {resolved_model!r} does not support reasoning.effort, but "
                    f"default_reasoning_effort={self._default_reasoning_effort!r} was requested.",
                    suggestion=(
                        "Use a reasoning-capable model (e.g. o-series, gpt-5.6-terra) or "
                        "remove the reasoning config."
                    ),
                )
            model_settings["openai_reasoning_effort"] = self._default_reasoning_effort

        try:
            dummy_agent = AgentDef(
                name="dialog_agent",
                model=resolved_model,
                prompt="",
                timeout_seconds=None,
                max_session_seconds=None,
                max_agent_iterations=None,
            )
            pydantic_model = _resolve_openai_model(
                agent=dummy_agent,
                default_model=self._default_model,
                api_key=self._api_key,
                base_url=self._base_url,
                headers=self._headers,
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
                    "Managed OpenAIProvider cannot honor settings, "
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
        """Execute an agent using the shared Pydantic AI pipeline.

        Args:
            agent: Agent definition from workflow config.
            context: Accumulated workflow context.
            rendered_prompt: Jinja2-rendered user prompt.
            tools: List of tool names available to this agent. ``None`` grants all
                MCP tools, ``[]`` grants none.
            interrupt_signal: Optional event for mid-agent interrupt signaling.
            event_callback: Optional callback for streaming SDK events.
            skill_directories: Ignored. OpenAI has no native skill surface; the
                executor has already eager-injected skill content into the prompt.
            custom_agents: Ignored. ``plugins=False``.
            extra_mcp_servers: Ignored. ``plugins=False``.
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
        del skill_directories, custom_agents, extra_mcp_servers

        effort = resolve_reasoning_effort(agent, self._default_reasoning_effort)
        if effort is not None:
            assert self.CAPABILITIES is not None
            supported = self.CAPABILITIES.reasoning_effort
            if supported is None or effort not in supported:
                raise ValidationError(
                    f"Agent {agent.name!r} resolves to reasoning.effort={effort!r}, "
                    f"but the OpenAI provider supports only "
                    f"{sorted(supported) if supported else []}.",
                    suggestion=(
                        "Choose a supported reasoning effort level, or use the "
                        "Copilot or Claude provider for 'max'."
                    ),
                )

        from conductor.providers._pydantic_ai.agent_builder import build_agent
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
        window = await resolve_compaction_window(
            provider=self,
            model=effective_model,
            has_custom_base_url=self._base_url is not None,
        )
        if managed_run is not None:
            managed_run.check_dispatch()
        agent_max_tokens = getattr(agent, "max_tokens", None)
        output_limit = await resolve_output_limit(
            provider=self,
            model=effective_model,
            effective_max_tokens=(
                agent_max_tokens if agent_max_tokens is not None else self._default_max_tokens
            ),
            user_configured=agent_max_tokens is not None or self._max_tokens_user_configured,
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
                base_url=self._base_url,
                headers=self._headers,
                timeout=self._timeout,
                resolve_environment=self._resolve_environment,
                toolsets=toolsets,
                backend="openai",
                http_client=None,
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
