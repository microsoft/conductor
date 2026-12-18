"""Build a Pydantic AI Agent from a Conductor ``AgentDef``.

This module provides the factory that maps Conductor agent configuration
(model, system prompt, output schema, tools, temperature, reasoning, etc.)
to a Pydantic AI ``Agent``.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final, Literal

from anthropic import NOT_GIVEN as ANTHROPIC_NOT_GIVEN
from anthropic import AsyncAnthropic
from anthropic.types.beta.beta_thinking_config_adaptive_param import (
    BetaThinkingConfigAdaptiveParam,
)
from anthropic.types.beta.beta_thinking_config_enabled_param import (
    BetaThinkingConfigEnabledParam,
)
from openai import AsyncOpenAI
from pydantic_ai import Agent, AgentRetries, InstrumentationSettings
from pydantic_ai.models.anthropic import AnthropicModel, AnthropicModelSettings
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIChatModelSettings
from pydantic_ai.output import ToolOutput
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.providers.openai import OpenAIProvider

from conductor.exceptions import ValidationError
from conductor.providers._pydantic_ai.anthropic_client import build_anthropic_client_kwargs
from conductor.providers._pydantic_ai.compaction import (
    CompactionConfig,
    build_tiered_compaction,
)
from conductor.providers._pydantic_ai.converters import (
    _sanitize_json_schema,
    output_schema_to_pydantic_model,
)
from conductor.providers.reasoning import (
    ReasoningEffort,
    effort_to_budget_tokens,
    is_claude_adaptive_thinking_model,
    is_claude_thinking_model,
    needs_explicit_adaptive_thinking,
    resolve_reasoning_effort,
)
from conductor.telemetry import guards

if TYPE_CHECKING:
    import httpx2
    from pydantic_ai import AgentToolset

    from conductor.config.schema import AgentDef

logger = logging.getLogger(__name__)


# Used when neither the agent nor the workflow sets a model. Anthropic retired
# ``claude-3-5-sonnet-latest``, the previous default, so requests without an
# explicit model failed.
DEFAULT_ANTHROPIC_MODEL: str = "claude-sonnet-4-6"
_FINAL_RESULT_TOOL_DESCRIPTION: Final[str] = (
    "Call this tool to return the final structured result and end the conversation. "
    "You must call this tool before finishing; plain text responses are not accepted."
)

# Default OpenAI model used when the agent and runtime fail to declare one.
DEFAULT_OPENAI_MODEL: str = "gpt-5.6-terra"

# Default cap for total output tokens when Anthropic extended thinking is
# enabled. This matches CLAUDE_EXTENDED_THINKING_OUTPUT_CAP in reasoning.py
# and is used by the temperature/max_tokens coercion helper.
_ANTHROPIC_THINKING_OUTPUT_CAP: int = 64_000

# Headroom above the thinking budget required by the Anthropic API:
# ``max_tokens > budget_tokens``. Matches CLAUDE_ANSWER_HEADROOM_TOKENS.
_ANTHROPIC_THINKING_HEADROOM: int = 4_096

# Pydantic AI v2 splits the ``Agent(retries=...)`` budget into tool retries and
# output retries. Tool retries must stay at 0 because Conductor's
# ``execute_with_retry`` is the sole retry layer for API and tool failures.
# Output retries, however, must be > 0 so that structured-output agents recover
# when the model answers with plain text instead of calling the output tool.
# This value matches the legacy ``RetryConfig.max_parse_recovery_attempts=2``
# default used by ClaudeProvider.
_OUTPUT_RECOVERY_RETRIES: int = 2


def _resolve_openai_model(
    agent: AgentDef,
    default_model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    http_client: httpx2.AsyncClient | None = None,
    timeout: float | None = None,
    headers: dict[str, str] | None = None,
    *,
    resolve_environment: bool = True,
) -> OpenAIChatModel:
    """Build a Pydantic AI ``OpenAIChatModel`` from the agent definition.

    Resolves the model identifier, API key, optional base URL, custom HTTP
    client, and timeout. Unlike the Anthropic branch, an explicit custom
    ``base_url`` without an explicit ``api_key`` is rejected because Conductor
    does not want to rely on ambient ``OPENAI_API_KEY`` for authenticated custom
    endpoints — custom routing must be explicitly provided in full.

    Args:
        agent: The Conductor agent definition.
        default_model: Fallback model identifier when ``agent.model`` is unset.
        api_key: OpenAI API key. When passed explicitly it is used directly.
            Otherwise ``OPENAI_API_KEY`` is read from the environment.
        base_url: Optional custom API endpoint.
        http_client: Optional ``httpx2.AsyncClient`` to share across requests.
        timeout: Request timeout in seconds. ``None`` lets the OpenAI SDK apply
            its own default.
        headers: Extra HTTP headers sent with every request, as the client's
            ``default_headers``.
        resolve_environment: Allow ambient credentials and endpoint fallback.

    Returns:
        A configured Pydantic AI ``OpenAIChatModel`` instance.

    Raises:
        ValidationError: If no API key is available, or if a custom base_url is
            provided without an explicit api_key.
    """
    effective_api_key = api_key
    if effective_api_key is None and resolve_environment:
        effective_api_key = os.environ.get("OPENAI_API_KEY")

    if base_url is not None and api_key is None:
        raise ValidationError(
            "Custom base_url requires an explicit api_key for the openai backend.",
            suggestion="Pass api_key in the provider config or set OPENAI_API_KEY.",
        )

    if not effective_api_key:
        raise ValidationError(
            "OPENAI_API_KEY environment variable is not set and no api_key was provided",
            suggestion="Set OPENAI_API_KEY or pass api_key to the provider.",
        )

    model_name = (agent.model or default_model) or DEFAULT_OPENAI_MODEL

    openai_client = AsyncOpenAI(
        api_key=effective_api_key,
        base_url=base_url if resolve_environment else base_url or "https://api.openai.com/v1",
        timeout=timeout,
        max_retries=0,
        http_client=http_client,
        default_headers=dict(headers) if headers else None,
    )
    provider = OpenAIProvider(openai_client=openai_client)
    return OpenAIChatModel(model_name=model_name, provider=provider)


def _resolve_anthropic_model(
    agent: AgentDef,
    default_model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    auth_token: str | None = None,
    timeout: float | None = None,
    *,
    resolve_environment: bool = True,
) -> AnthropicModel:
    """Build a Pydantic AI ``AnthropicModel`` from the agent definition.

    Resolves the model identifier, API key, optional base URL, auth token, and
    timeout, mirroring the client construction semantics of ``ClaudeProvider``.
    Transport-level retries are explicitly disabled because Conductor's own
    retry layer is the sole retry mechanism.

    Args:
        agent: The Conductor agent definition.
        default_model: Fallback model identifier when ``agent.model`` is unset.
        api_key: Anthropic API key. When either credential is passed
            explicitly, neither ``ANTHROPIC_API_KEY`` nor
            ``ANTHROPIC_AUTH_TOKEN`` is consulted (SDK unit semantics).
        base_url: Optional custom API endpoint.
        auth_token: Optional bearer-auth token for gateway / LiteLLM
            endpoints. Falls back to ``ANTHROPIC_AUTH_TOKEN`` env var only
            when no credential is passed explicitly.
        timeout: Request timeout in seconds. ``None`` lets the Anthropic SDK
            apply its own default.
        resolve_environment: Allow ambient credentials and endpoint fallback.

    Returns:
        A configured Pydantic AI ``AnthropicModel`` instance.

    Raises:
        ValidationError: If no API key or auth token is available.
    """
    # The Anthropic SDK resolves credentials as a unit: passing either
    # credential explicitly disables env-var resolution for both. Mirror that
    # here so an explicit credential never mixes with an ambient env
    # credential — otherwise e.g. a YAML auth_token plus an ambient
    # ANTHROPIC_API_KEY would send both headers to whatever base_url points
    # at, leaking the user's Anthropic key to a gateway.
    if not resolve_environment or api_key is not None or auth_token is not None:
        effective_api_key = api_key
        effective_auth_token = auth_token
    else:
        effective_api_key = os.environ.get("ANTHROPIC_API_KEY")
        effective_auth_token = os.environ.get("ANTHROPIC_AUTH_TOKEN")

    if effective_api_key and effective_auth_token:
        logger.warning(
            "Both api_key and auth_token are set; the Anthropic SDK sends both "
            "X-Api-Key and Authorization: Bearer headers on every request, so "
            "the api_key reaches whatever base_url points at. Set exactly one."
        )

    if not effective_api_key and not effective_auth_token:
        raise ValidationError(
            "ANTHROPIC_API_KEY/ANTHROPIC_AUTH_TOKEN environment variables are not set "
            "and no api_key or auth_token was provided",
            suggestion="Set ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN, "
            "or pass api_key/auth_token to the provider.",
        )

    model_name = (agent.model or default_model) or DEFAULT_ANTHROPIC_MODEL

    # Disable transport-level retries; Conductor's execute_with_retry is the
    # only retry layer allowed by the provider plan (Must-NOT-Have double retry).
    client_kwargs = build_anthropic_client_kwargs(
        effective_api_key if resolve_environment else effective_api_key or "",
        effective_auth_token if resolve_environment else effective_auth_token or "",
    )
    anthropic_client = AsyncAnthropic(
        **client_kwargs,
        base_url=base_url if resolve_environment else base_url or "https://api.anthropic.com",
        timeout=timeout if timeout is not None else ANTHROPIC_NOT_GIVEN,
        max_retries=0,
    )
    provider = AnthropicProvider(anthropic_client=anthropic_client)
    return AnthropicModel(model_name=model_name, provider=provider)


def _build_output_type(
    agent: AgentDef,
) -> type[Any] | ToolOutput[Any] | None:
    """Translate the agent's ``output`` schema into a Pydantic AI output spec.

    An empty or missing schema means plain text output (``None`` is returned
    so callers fall back to the default ``str`` output). Otherwise, the schema
    is converted to a dynamic Pydantic model and wrapped in ``ToolOutput`` to
    request tool-based structured output as required by the provider plan.

    Args:
        agent: The Conductor agent definition.

    Returns:
        A ``ToolOutput`` wrapping the dynamic model, or ``None`` for text output.
    """
    dynamic_model = output_schema_to_pydantic_model(
        f"{agent.name}Output",
        agent.output,
    )
    if dynamic_model is None:
        return None
    return ToolOutput(dynamic_model, description=_FINAL_RESULT_TOOL_DESCRIPTION)


def _resolve_anthropic_thinking(
    agent: AgentDef,
    model: str,
    default_reasoning_effort: ReasoningEffort | None,
) -> dict[str, Any] | None:
    """Resolve extended-thinking kwargs for AnthropicModelSettings.

    Combines the per-agent ``reasoning.effort`` with the workflow-wide default,
    validates that the model supports extended thinking, and returns the raw
    ``anthropic_thinking`` dict that Pydantic AI forwards to the Anthropic SDK.

    Args:
        agent: The Conductor agent definition.
        model: Resolved model identifier.
        default_reasoning_effort: Workflow-wide default reasoning effort.

    Returns:
        ``{"type": "enabled", "budget_tokens": N}`` when reasoning is requested,
        or ``None`` when no reasoning effort is configured. The budget sizes
        ``max_tokens``; :func:`_apply_anthropic_reasoning` decides what is sent.

    Raises:
        ValidationError: If reasoning effort is requested for a model that does
            not support extended thinking.
    """
    effort = resolve_reasoning_effort(agent, default_reasoning_effort)
    if effort is None:
        return None
    if not is_claude_thinking_model(model):
        raise ValidationError(
            f"Model {model!r} does not support extended thinking, but "
            f"reasoning.effort={effort!r} was requested for agent "
            f"{agent.name!r}.",
            suggestion=(
                "Use a model that supports extended thinking with budget_tokens, "
                "or remove the reasoning config."
            ),
        )
    return {"type": "enabled", "budget_tokens": effort_to_budget_tokens(effort)}


def _coerce_for_thinking(
    temperature: float | None,
    max_tokens: int | None,
    thinking: dict[str, Any] | None,
    model: str,
) -> tuple[float | None, int | None]:
    """Adjust temperature and max_tokens to satisfy Anthropic thinking constraints.

    When extended thinking is enabled, the Anthropic API requires
    ``temperature == 1.0`` (or omitted) and ``max_tokens > budget_tokens``.
    This helper mirrors ``ClaudeProvider._coerce_for_thinking`` by forcing the
    temperature to 1.0 and bumping ``max_tokens`` to at least the thinking
    budget plus headroom, clamped to the extended-thinking output cap.

    Args:
        temperature: User-configured temperature (may be ``None``).
        max_tokens: User-configured max output tokens (may be ``None``).
        thinking: Resolved ``anthropic_thinking`` dict or ``None``.
        model: Resolved model identifier (used only for log messages).

    Returns:
        Tuple of ``(effective_temperature, effective_max_tokens)``.

    Raises:
        ValidationError: If the per-model cap cannot satisfy the thinking budget.
    """
    if thinking is None:
        return temperature, max_tokens

    budget = int(thinking.get("budget_tokens", 0))
    effective_max_tokens = max_tokens if max_tokens is not None else 0
    required = budget + _ANTHROPIC_THINKING_HEADROOM
    effective_max_tokens = max(effective_max_tokens, required)
    if effective_max_tokens > _ANTHROPIC_THINKING_OUTPUT_CAP:
        logger.info(
            "Clamping max_tokens %s to %s for extended thinking on model %s "
            "(Anthropic API per-model cap)",
            effective_max_tokens,
            _ANTHROPIC_THINKING_OUTPUT_CAP,
            model,
        )
        effective_max_tokens = _ANTHROPIC_THINKING_OUTPUT_CAP
    if effective_max_tokens <= budget:
        raise ValidationError(
            f"Cannot satisfy thinking budget_tokens={budget} on model "
            f"{model!r}: per-model cap {_ANTHROPIC_THINKING_OUTPUT_CAP} is not greater "
            f"than the requested budget.",
            suggestion="Lower reasoning.effort or use a model with a higher cap.",
        )

    if temperature is not None and temperature != 1.0:
        logger.info(
            "Coercing temperature %s to 1.0 for extended thinking on model %s "
            "(Anthropic API requirement)",
            temperature,
            model,
        )

    return 1.0, effective_max_tokens


def _apply_anthropic_reasoning(
    settings: AnthropicModelSettings,
    effort: ReasoningEffort,
    model: str,
) -> None:
    """Write the reasoning settings ``model`` accepts for ``effort``.

    Adaptive-thinking models get ``anthropic_effort`` (plus an explicit
    adaptive config where thinking is off by default). Older thinking models
    get a ``budget_tokens`` config.

    Args:
        settings: Anthropic model settings, updated in place.
        effort: Resolved reasoning effort.
        model: Resolved model identifier.
    """
    if not is_claude_adaptive_thinking_model(model):
        settings["anthropic_thinking"] = BetaThinkingConfigEnabledParam(
            type="enabled",
            budget_tokens=effort_to_budget_tokens(effort),
        )
        return
    settings["anthropic_effort"] = effort
    if needs_explicit_adaptive_thinking(model):
        settings["anthropic_thinking"] = BetaThinkingConfigAdaptiveParam(type="adaptive")


_OPENAI_DEFAULT_ENDPOINTS = ("https://api.openai.com", "https://api.openai.com/v1")

# Closed families of legacy OpenAI chat models that never accept reasoning effort.
_OPENAI_NON_REASONING_PREFIXES = ("gpt-4", "gpt-3.5", "chatgpt-4o")


def _openai_model_supports_reasoning(model_name: str, base_url: str | None = None) -> bool | None:
    """Return whether ``model_name`` supports OpenAI ``reasoning_effort``.

    The result is tri-state. pydantic-ai's profile is closed-world (any name it
    does not recognise reads as ``False``), so ``False`` is only reported on the
    default OpenAI endpoint for the legacy non-reasoning families. Everything
    else that the profile does not positively identify is ``None`` (unknown),
    including any custom ``base_url`` (Azure deployments, local servers).

    Returns:
        ``True`` if the profile says the model supports reasoning, ``False`` for
        a known non-reasoning model on the default endpoint, otherwise ``None``.
    """
    from pydantic_ai.profiles.openai import openai_model_profile

    if base_url is not None and base_url.rstrip("/") not in _OPENAI_DEFAULT_ENDPOINTS:
        return None
    try:
        profile = openai_model_profile(model_name)
    except Exception:  # noqa: BLE001 - profile lookup is a best-effort capability probe
        return None
    # pydantic-ai >= 2.28 returns the profile as a mapping; older versions used attributes.
    if isinstance(profile, Mapping):
        flag = profile.get("openai_supports_reasoning")
    else:
        flag = getattr(profile, "openai_supports_reasoning", None)
    if flag:
        return True
    if flag is None:
        return None
    if model_name.rsplit("/", 1)[-1].lower().startswith(_OPENAI_NON_REASONING_PREFIXES):
        return False
    return None


def _build_openai_model_settings(
    agent: AgentDef,
    default_temperature: float | None,
    default_max_tokens: int | None,
    default_reasoning_effort: ReasoningEffort | None,
    default_model: str | None = None,
    timeout: float | None = None,
    base_url: str | None = None,
) -> OpenAIChatModelSettings:
    """Build ``OpenAIChatModelSettings`` from the agent and runtime defaults.

    OpenAI reasoning effort is forwarded directly as the
    ``openai_reasoning_effort`` field; unlike Anthropic extended thinking it
    does not require coercion of temperature or max_tokens. When reasoning is
    requested, the model is checked via pydantic-ai's profile so a non-reasoning
    model fails fast instead of producing a 400 at runtime.
    """
    effort = resolve_reasoning_effort(agent, default_reasoning_effort)

    agent_temperature = getattr(agent, "temperature", None)
    temperature = agent_temperature if agent_temperature is not None else default_temperature
    agent_max_tokens = getattr(agent, "max_tokens", None)
    max_tokens = agent_max_tokens if agent_max_tokens is not None else default_max_tokens

    if effort is not None:
        model_name = (agent.model or default_model) or DEFAULT_OPENAI_MODEL
        supports_reasoning = _openai_model_supports_reasoning(model_name, base_url)
        if supports_reasoning is False:
            raise ValidationError(
                f"Model {model_name!r} does not support reasoning.effort, but "
                f"reasoning.effort={effort!r} was requested for agent {agent.name!r}.",
                suggestion=(
                    "Use a reasoning-capable model (e.g. o-series, gpt-5.6-terra) or "
                    "remove the reasoning config."
                ),
            )

    settings: OpenAIChatModelSettings = OpenAIChatModelSettings()
    if temperature is not None:
        settings["temperature"] = temperature
    if max_tokens is not None:
        settings["max_tokens"] = max_tokens
    if timeout is not None:
        settings["timeout"] = timeout
    if effort is not None:
        settings["openai_reasoning_effort"] = effort
    return settings


def resolve_anthropic_effective_max_tokens(
    agent: AgentDef,
    *,
    default_max_tokens: int | None,
    default_reasoning_effort: ReasoningEffort | None,
    default_model: str | None,
) -> int | None:
    """Return the effective ``max_tokens`` for an Anthropic agent.

    Resolves the agent's own ``max_tokens`` (when present) over the workflow
    default, then applies the same coercion logic used to build Anthropic model
    settings: when extended thinking is enabled, ``max_tokens`` is bumped to at
    least ``budget_tokens + _ANTHROPIC_THINKING_HEADROOM`` and clamped to
    ``_ANTHROPIC_THINKING_OUTPUT_CAP``.

    Args:
        agent: The Conductor agent definition.
        default_max_tokens: Workflow-level default ``max_tokens``.
        default_reasoning_effort: Workflow-wide default reasoning effort.
        default_model: Fallback model identifier when ``agent.model`` is unset.
            Used for the thinking-support check so it matches the model the run
            will actually use instead of the hardcoded library default.

    Returns:
        The effective ``max_tokens`` value, or ``None`` when neither the agent
        nor the workflow default supplies one and thinking is disabled.
    """
    model_name = (agent.model or default_model) or DEFAULT_ANTHROPIC_MODEL

    thinking = _resolve_anthropic_thinking(
        agent,
        model_name,
        default_reasoning_effort,
    )

    agent_max_tokens = getattr(agent, "max_tokens", None)
    max_tokens = agent_max_tokens if agent_max_tokens is not None else default_max_tokens

    _, effective_max_tokens = _coerce_for_thinking(
        None,
        max_tokens,
        thinking,
        model_name,
    )
    return effective_max_tokens


def _build_anthropic_model_settings(
    agent: AgentDef,
    default_temperature: float | None,
    default_max_tokens: int | None,
    default_reasoning_effort: ReasoningEffort | None,
    default_model: str | None = None,
    timeout: float | None = None,
) -> AnthropicModelSettings:
    """Build ``AnthropicModelSettings`` from the agent and runtime defaults.

    Args:
        agent: The Conductor agent definition.
        default_temperature: Workflow-level default temperature.
        default_max_tokens: Workflow-level default ``max_tokens``.
        default_reasoning_effort: Workflow-wide default reasoning effort.
        default_model: Fallback model identifier when ``agent.model`` is unset.
            Used for the thinking-support check so it matches the model the run
            will actually use instead of the hardcoded library default.
        timeout: Optional per-request timeout in seconds. When set, it is
            forwarded to the model settings so individual model calls are
            bounded even when the caller does not wrap the run in its own
            timeout.

    Returns:
        A TypedDict of Anthropic-specific settings ready for ``Agent``.
    """
    model_name = (agent.model or default_model) or DEFAULT_ANTHROPIC_MODEL

    thinking = _resolve_anthropic_thinking(
        agent,
        model_name,
        default_reasoning_effort,
    )

    agent_temperature = getattr(agent, "temperature", None)
    temperature = agent_temperature if agent_temperature is not None else default_temperature

    effective_max_tokens = resolve_anthropic_effective_max_tokens(
        agent,
        default_max_tokens=default_max_tokens,
        default_reasoning_effort=default_reasoning_effort,
        default_model=default_model,
    )

    if thinking is not None and is_claude_adaptive_thinking_model(model_name):
        # These models reject non-default sampling parameters, so send none.
        if temperature is not None:
            logger.warning(
                "Agent '%s' sets temperature=%s, which is ignored for adaptive thinking "
                "on model '%s'; remove the temperature setting or choose a model that "
                "supports it.",
                agent.name,
                temperature,
                model_name,
            )
        effective_temperature = None
    else:
        effective_temperature, _ = _coerce_for_thinking(
            temperature,
            effective_max_tokens,
            thinking,
            model_name,
        )

    settings: AnthropicModelSettings = AnthropicModelSettings()
    if effective_temperature is not None:
        settings["temperature"] = effective_temperature
    if effective_max_tokens is not None:
        settings["max_tokens"] = effective_max_tokens
    if timeout is not None:
        settings["timeout"] = timeout
    effort = resolve_reasoning_effort(agent, default_reasoning_effort)
    if effort is not None:
        _apply_anthropic_reasoning(settings, effort, model_name)
    return settings


def build_agent(
    agent: AgentDef,
    system_prompt: str,
    rendered_prompt: str,
    default_model: str | None = None,
    default_temperature: float | None = None,
    default_max_tokens: int | None = None,
    default_reasoning_effort: ReasoningEffort | None = None,
    max_parse_recovery_attempts: int = _OUTPUT_RECOVERY_RETRIES,
    api_key: str | None = None,
    auth_token: str | None = None,
    base_url: str | None = None,
    timeout: float | None = None,
    toolsets: list[AgentToolset[Any]] | None = None,
    tools: list[Any] | None = None,
    backend: Literal["anthropic", "openai"] = "anthropic",
    http_client: httpx2.AsyncClient | None = None,
    compaction: CompactionConfig | None = None,
    headers: dict[str, str] | None = None,
    *,
    resolve_environment: bool = True,
) -> Agent[Any, Any]:
    """Build a Pydantic AI Agent from a Conductor agent definition.

    Args:
        agent: The Conductor agent definition.
        system_prompt: The rendered system prompt/instructions.
        rendered_prompt: The rendered user prompt (used as the initial task).
        default_model: Fallback model identifier when ``agent.model`` is unset.
        default_temperature: Workflow-level default temperature.
        default_max_tokens: Workflow-level default ``max_tokens``.
        default_reasoning_effort: Workflow-level default reasoning effort.
        max_parse_recovery_attempts: Output correction retries handled inside
            the Pydantic AI agent.
        api_key: API key. Falls back to the backend-specific env var.
        auth_token: Anthropic bearer-auth token for gateway / LiteLLM endpoints
            (anthropic backend only).
        base_url: Optional custom API endpoint.
        timeout: Request timeout in seconds. ``None`` lets the SDK use its own
            default.
        toolsets: Optional Pydantic AI toolsets to register (e.g. the MCP tool
            bridge).
        tools: Optional plain Pydantic AI tools to register.
        backend: Which LLM backend to build the agent for.
        http_client: Optional ``httpx2.AsyncClient`` shared across model requests
            (openai backend only).
        compaction: Optional resolved compaction config. When provided, a
            tiered compaction capability is attached to the agent.
        headers: Extra HTTP headers sent with every request (openai backend
            only).
        resolve_environment: Allow ambient credentials and endpoint fallback.

    Returns:
        A configured Pydantic AI ``Agent`` ready to run.
    """
    if backend == "openai":
        model = _resolve_openai_model(
            agent,
            default_model,
            api_key,
            base_url,
            http_client=http_client,
            timeout=timeout,
            headers=headers,
            resolve_environment=resolve_environment,
        )
        model_settings = _build_openai_model_settings(
            agent,
            default_temperature,
            default_max_tokens,
            default_reasoning_effort,
            default_model=default_model,
            timeout=timeout,
            base_url=base_url,
        )
    else:
        model = _resolve_anthropic_model(
            agent,
            default_model,
            api_key,
            base_url,
            auth_token=auth_token,
            timeout=timeout,
            resolve_environment=resolve_environment,
        )
        model_settings = _build_anthropic_model_settings(
            agent,
            default_temperature,
            default_max_tokens,
            default_reasoning_effort,
            default_model=default_model,
            timeout=timeout,
        )

    output_type = _build_output_type(agent)
    if output_type is None:
        output_type = str

    capabilities: list[Any] = []
    if compaction is not None:
        try:
            capabilities.append(build_tiered_compaction(compaction))
        except Exception as exc:  # noqa: BLE001
            error_type = type(exc).__name__
            message = str(exc)
            logger.warning(
                "Failed to build tiered compaction capability for agent %s: %s: %s",
                agent.name,
                error_type,
                message,
            )
            if compaction.event_callback is not None:
                try:
                    compaction.event_callback(
                        "agent_compaction_complete",
                        {
                            "agent_name": compaction.agent_name,
                            "strategy": "tiered",
                            "model": compaction.model_name,
                            "errored": True,
                            "error_type": error_type,
                            "message": message,
                        },
                    )
                except Exception:  # noqa: BLE001
                    logger.debug("Error emitting agent_compaction_complete", exc_info=True)

    pydantic_agent: Agent[Any, Any] = Agent(
        model=model,
        output_type=output_type,
        system_prompt=system_prompt,
        name=agent.name,
        description=agent.description,
        model_settings=model_settings,
        retries=AgentRetries(tools=0, output=max_parse_recovery_attempts),
        toolsets=toolsets or [],
        tools=tools or [],
        capabilities=capabilities,
    )

    if guards.is_telemetry_active():
        pydantic_agent.instrument = InstrumentationSettings(
            tracer_provider=guards.current_tracer_provider(),
            include_content=guards.capture_span_content(),
        )
    elif guards.in_runner_trace_scope():
        pydantic_agent.instrument = False

    if isinstance(pydantic_agent.output_type, ToolOutput):
        toolset = pydantic_agent._output_schema.toolset
        if toolset is not None:
            for tool_def in toolset._tool_defs:
                _sanitize_json_schema(tool_def.parameters_json_schema)

    return pydantic_agent
