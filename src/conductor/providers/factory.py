"""Factory for creating agent providers.

This module provides the create_provider factory function for instantiating
the appropriate AgentProvider based on the requested provider type.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from conductor.config.schema import ProviderName, ToolOutputConfig
from conductor.exceptions import ProviderError, ValidationError, suppress_failure_routing
from conductor.install_hint import install_command
from conductor.providers.aca import AZURE_IDENTITY_AVAILABLE, AcaRuntimeProvider
from conductor.providers.antigravity import AntigravityProvider
from conductor.providers.base import AgentProvider
from conductor.providers.capabilities import get_capabilities
from conductor.providers.claude import ANTHROPIC_SDK_AVAILABLE, ClaudeProvider
from conductor.providers.claude_agent_sdk import (
    CLAUDE_AGENT_SDK_AVAILABLE,
    ClaudeAgentSdkProvider,
    ClaudeAuthMode,
    ClaudeNativeTools,
)
from conductor.providers.context_tier import ContextTier
from conductor.providers.copilot import CopilotProvider, IdleRecoveryConfig
from conductor.providers.cursor import CursorProvider
from conductor.providers.hermes import HERMES_SDK_AVAILABLE, HermesProvider
from conductor.providers.openai import OPENAI_SDK_AVAILABLE, OpenAIProvider
from conductor.providers.reasoning import ReasoningEffort

if TYPE_CHECKING:
    from conductor.config.schema import ProviderSettings


ProviderType = ProviderName


def _enforce_temperature(provider_type: str, temperature: float | None) -> None:
    """Raise if ``temperature`` exceeds the provider's declared ceiling."""
    if temperature is None:
        return
    try:
        caps = get_capabilities(provider_type)
    except (KeyError, AttributeError):
        return
    if caps.max_temperature is not None and temperature > caps.max_temperature:
        raise ValidationError(
            f"Provider {provider_type!r} only supports temperatures up to "
            f"{caps.max_temperature}; received {temperature!r}. "
            "Lower the temperature or use a provider that accepts higher values.",
            suggestion="Set `runtime.temperature` to a value within the provider's range.",
        )


async def create_provider(
    provider_type: ProviderType = "copilot",
    validate: bool = True,
    mcp_servers: dict[str, Any] | None = None,
    default_model: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    timeout: float | None = None,
    max_session_seconds: float | None = None,
    max_agent_iterations: int | None = None,
    idle_timeout_seconds: float | None = None,
    max_idle_recovery_attempts: int | None = None,
    default_reasoning_effort: ReasoningEffort | None = None,
    default_context_tier: ContextTier | None = None,
    provider_settings: ProviderSettings | None = None,
    tool_output: ToolOutputConfig | None = None,
    default_fusion_tier: str | None = None,
    default_auto_tier: str | None = None,
) -> AgentProvider:
    """Factory function to create the appropriate provider.

    Creates and optionally validates an AgentProvider instance based on
    the requested provider type. Validation ensures the provider can
    connect to its backend before returning.

    Args:
        provider_type: Which registered provider to use.
        validate: Whether to validate connection on creation. If True,
            calls validate_connection() and raises ProviderError on failure.
        mcp_servers: MCP server configurations to pass to the provider.
            Both Copilot and Claude providers support MCP servers.
        default_model: Default model to use for agents that don't specify one.
        temperature: Default temperature for generation (0.0-1.0).
        max_tokens: Maximum output tokens.
        timeout: Request timeout in seconds.
        max_session_seconds: Maximum wall-clock duration for agent sessions.
        max_agent_iterations: Maximum tool-use iterations per agent execution.
        idle_timeout_seconds: Time without SDK events before a Copilot session
            is treated as idle. Copilot only; ``None`` uses the provider's
            built-in default (90s).
        max_idle_recovery_attempts: Maximum number of "please continue"
            prompts sent to an idle Copilot session before failing. Copilot
            only; ``None`` uses the provider's built-in default (5).
        default_reasoning_effort: Workflow-wide default reasoning effort
            (``low`` / ``medium`` / ``high`` / ``xhigh`` / ``max``) applied
            when an agent does not specify its own ``reasoning.effort``.
        default_context_tier: Workflow-wide default context-window tier
            (``default`` / ``long_context``) applied when an agent does not
            specify its own ``context_tier``. Only the Copilot provider
            forwards this; ignored for all other providers.
        provider_settings: Structured ``runtime.provider`` settings for custom
            model routing and/or an external runtime connection. Forwarded only
            to the matching provider type.
        tool_output: MCP tool result output-size configuration. Defines the
            per-result character limit and spill-to-file behavior for MCP
            tool outputs. ``None`` means the provider uses its defaults.
        default_fusion_tier: Workflow-wide Copilot Fusion tier for agents whose
            model is ``fusion``. Forwarded to Copilot and to the ``aca``
            compatibility provider (which runs Copilot remotely); other
            providers have no native routing preferences and ignore it.
        default_auto_tier: Workflow-wide Copilot Auto routing preference for
            agents whose model is ``auto``. Forwarded like
            ``default_fusion_tier``.

    Returns:
        Configured AgentProvider instance.

    Raises:
        ProviderError: If provider type is unknown or connection validation fails.

    Example:
        >>> provider = await create_provider("copilot")
        >>> # Use provider for agent execution
        >>> await provider.close()
    """
    _enforce_temperature(provider_type, temperature)

    # Model budgets register on a Copilot BYOK model entry; no other provider
    # has that surface, so refuse rather than run with the budgets dropped.
    if provider_type != "copilot" and getattr(provider_settings, "model_limits", None):
        raise ProviderError(
            f"runtime.provider.model_limits is only supported by the 'copilot' provider; "
            f"it cannot be applied to provider {provider_type!r}.",
            suggestion="Remove model_limits or run these agents on the copilot provider.",
            provider_name=provider_type,
            is_retryable=False,
        )

    match provider_type:
        case "copilot":
            idle_recovery_overrides: dict[str, Any] = {
                k: v
                for k, v in (
                    ("idle_timeout_seconds", idle_timeout_seconds),
                    ("max_recovery_attempts", max_idle_recovery_attempts),
                    ("max_session_seconds", max_session_seconds),
                )
                if v is not None
            }
            idle_recovery_config = (
                IdleRecoveryConfig(**idle_recovery_overrides) if idle_recovery_overrides else None
            )
            provider = CopilotProvider(
                mcp_servers=mcp_servers,
                model=default_model,
                temperature=temperature,
                idle_recovery_config=idle_recovery_config,
                max_agent_iterations=max_agent_iterations,
                default_reasoning_effort=default_reasoning_effort,
                default_context_tier=default_context_tier,
                provider_settings=provider_settings,
                tool_output=tool_output,
                default_fusion_tier=default_fusion_tier,
                default_auto_tier=default_auto_tier,
            )
        case "openai":
            if not OPENAI_SDK_AVAILABLE:
                raise ProviderError(
                    "OpenAI provider requires the openai package",
                    suggestion="Install with: uv add 'openai>=3.26.0,<4'",
                )
            openai_api_key: str | None = None
            openai_base_url: str | None = None
            if provider_settings is not None and provider_settings.name == "openai":
                if provider_settings.api_key is not None:
                    openai_api_key = provider_settings.api_key.get_secret_value()
                openai_base_url = provider_settings.base_url
            provider = OpenAIProvider(
                api_key=openai_api_key,
                base_url=openai_base_url,
                model=default_model,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout=timeout if timeout is not None else 600.0,
                mcp_servers=mcp_servers,
                max_agent_iterations=max_agent_iterations,
                max_session_seconds=max_session_seconds,
                default_reasoning_effort=default_reasoning_effort,
                tool_output=tool_output,
            )

        case "claude":
            if not ANTHROPIC_SDK_AVAILABLE:
                raise ProviderError(
                    "Claude provider requires anthropic SDK",
                    suggestion="Install with: uv add 'anthropic>=1.12.1,<3'",
                )
            claude_auth_token: str | None = None
            claude_base_url: str | None = None
            claude_api_key: str | None = None
            if provider_settings is not None and provider_settings.name == "claude":
                if provider_settings.auth_token is not None:
                    claude_auth_token = provider_settings.auth_token.get_secret_value()
                if provider_settings.api_key is not None:
                    claude_api_key = provider_settings.api_key.get_secret_value()
                claude_base_url = provider_settings.base_url
            provider = ClaudeProvider(
                api_key=claude_api_key,
                model=default_model,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout=timeout if timeout is not None else 600.0,
                mcp_servers=mcp_servers,
                max_agent_iterations=max_agent_iterations,
                max_session_seconds=max_session_seconds,
                default_reasoning_effort=default_reasoning_effort,
                auth_token=claude_auth_token,
                base_url=claude_base_url,
                tool_output=tool_output,
            )
        case "apple":
            from conductor.providers.apple import AppleProvider

            if (
                provider_settings is not None
                and provider_settings.name == "apple"
                and provider_settings.has_structured_config()
            ):
                raise ValidationError("The on-device 'apple' provider accepts only 'name'.")
            provider = AppleProvider(
                model=default_model,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout=timeout if timeout is not None else 600.0,
                mcp_servers=mcp_servers,
                max_agent_iterations=max_agent_iterations,
                max_session_seconds=max_session_seconds,
                default_reasoning_effort=default_reasoning_effort,
                tool_output=tool_output,
            )
        case "hermes":
            if not HERMES_SDK_AVAILABLE:
                raise ProviderError(
                    "Hermes provider requires the hermes-agent package",
                    suggestion="Install with: pip install hermes-agent",
                )
            hermes_base_url: str | None = None
            hermes_api_key: str | None = None
            hermes_home: str | None = None
            hermes_toolsets: list[str] | None = None
            hermes_skip_memory: bool | None = None
            hermes_skip_context_files: bool | None = None
            if provider_settings is not None and provider_settings.name == "hermes":
                hermes_base_url = provider_settings.base_url
                if provider_settings.api_key is not None:
                    hermes_api_key = provider_settings.api_key.get_secret_value()
                hermes_home = provider_settings.hermes_home
                hermes_toolsets = provider_settings.hermes_toolsets
                hermes_skip_memory = provider_settings.hermes_skip_memory
                hermes_skip_context_files = provider_settings.hermes_skip_context_files
            provider = HermesProvider(
                model=default_model,
                max_tokens=max_tokens,
                temperature=temperature,
                base_url=hermes_base_url,
                api_key=hermes_api_key,
                hermes_home=hermes_home,
                hermes_toolsets=hermes_toolsets,
                skip_memory=hermes_skip_memory,
                skip_context_files=hermes_skip_context_files,
                max_agent_iterations=max_agent_iterations,
                max_session_seconds=max_session_seconds,
                default_reasoning_effort=default_reasoning_effort,
            )
        case "claude-agent-sdk":
            if not CLAUDE_AGENT_SDK_AVAILABLE:
                raise ProviderError(
                    "Claude Agent SDK provider requires claude-agent-sdk package",
                    suggestion=f"Install with: {install_command('claude-agent-sdk')}",
                )
            # claude-agent-sdk delegates the agentic loop to the underlying
            # `claude` CLI, which exposes no hooks for sampling temperature or
            # token caps. Silently dropping either would quietly violate user
            # intent, so refuse loudly until proper plumbing exists.
            if temperature is not None:
                raise ProviderError(
                    f"claude-agent-sdk does not support `temperature` (received {temperature!r}).",
                    suggestion=(
                        "Remove `runtime.temperature` for workflows that use claude-agent-sdk."
                    ),
                )
            if max_tokens is not None:
                raise ProviderError(
                    f"claude-agent-sdk does not support `max_tokens` (received {max_tokens!r}).",
                    suggestion=(
                        "Remove `runtime.max_tokens` for workflows that use claude-agent-sdk."
                    ),
                )
            auth_mode: ClaudeAuthMode = "auto"
            if (
                provider_settings is not None
                and provider_settings.name == "claude-agent-sdk"
                and provider_settings.auth_mode is not None
            ):
                auth_mode = provider_settings.auth_mode
            # "none" is the fallback, not merely the schema's default: this
            # branch is reachable with `provider_settings=None` (a bare
            # `--provider claude-agent-sdk` override, or a directly built
            # RuntimeConfig), and the secure value has to hold there too.
            native_tools: ClaudeNativeTools = "none"
            if (
                provider_settings is not None
                and provider_settings.name == "claude-agent-sdk"
                and provider_settings.native_tools is not None
            ):
                native_tools = provider_settings.native_tools
            provider = ClaudeAgentSdkProvider(
                model=default_model,
                max_turns=max_agent_iterations,
                max_session_seconds=max_session_seconds,
                mcp_servers=mcp_servers,
                default_reasoning_effort=default_reasoning_effort,
                setting_sources=(
                    provider_settings.setting_sources
                    if provider_settings is not None
                    and provider_settings.name == "claude-agent-sdk"
                    else None
                ),
                auth_mode=auth_mode,
                native_tools=native_tools,
            )
        case "aca":
            if not AZURE_IDENTITY_AVAILABLE:
                raise ProviderError(
                    "aca provider requires the azure-identity package",
                    suggestion=f"Install with: {install_command('aca')}",
                )
            if provider_settings is None or provider_settings.name != "aca":
                raise ProviderError(
                    "aca provider requires structured `runtime.provider` settings",
                    suggestion=(
                        "Set `runtime.provider: {name: aca, pool_endpoint: <pool-endpoint>}` "
                        "in the workflow YAML."
                    ),
                )
            provider = AcaRuntimeProvider(
                provider_settings=provider_settings,
                mcp_servers=mcp_servers,
                default_model=default_model,
                max_agent_iterations=max_agent_iterations,
                default_reasoning_effort=default_reasoning_effort,
                max_session_seconds=max_session_seconds,
                tool_output=tool_output,
                default_fusion_tier=default_fusion_tier,
                default_auto_tier=default_auto_tier,
            )
        case "cursor":
            if temperature is not None:
                raise ProviderError(
                    f"cursor does not support `temperature` (received {temperature!r}).",
                    suggestion="Remove `runtime.temperature` for workflows that use cursor.",
                    provider_name="cursor",
                    is_retryable=False,
                )
            if max_tokens is not None:
                raise ProviderError(
                    f"cursor does not support `max_tokens` (received {max_tokens!r}).",
                    suggestion="Remove `runtime.max_tokens` for workflows that use cursor.",
                    provider_name="cursor",
                    is_retryable=False,
                )
            cursor_api_key: str | None = None
            cursor_base_url: str | None = None
            cursor_cli_path: str | None = None
            cursor_mode = None
            cursor_force = None
            cursor_sandbox = None
            cursor_trust = None
            cursor_approve_mcps = None
            if provider_settings is not None and provider_settings.name == "cursor":
                if provider_settings.api_key is not None:
                    cursor_api_key = provider_settings.api_key.get_secret_value()
                cursor_base_url = provider_settings.base_url
                cursor_cli_path = provider_settings.cli_path
                cursor_mode = provider_settings.cursor_mode
                cursor_force = provider_settings.cursor_force
                cursor_sandbox = provider_settings.cursor_sandbox
                cursor_trust = provider_settings.cursor_trust
                cursor_approve_mcps = provider_settings.cursor_approve_mcps
            provider = CursorProvider(
                model=default_model,
                api_key=cursor_api_key,
                base_url=cursor_base_url,
                cli_path=cursor_cli_path,
                cursor_mode=cursor_mode,
                cursor_force=cursor_force,
                cursor_sandbox=cursor_sandbox,
                cursor_trust=cursor_trust,
                cursor_approve_mcps=cursor_approve_mcps,
                max_session_seconds=max_session_seconds,
            )
        case "antigravity":
            if temperature is not None:
                raise ProviderError(
                    f"antigravity does not support `temperature` (received {temperature!r}).",
                    suggestion="Remove `runtime.temperature` for workflows that use antigravity.",
                    provider_name="antigravity",
                    is_retryable=False,
                )
            if max_tokens is not None:
                raise ProviderError(
                    f"antigravity does not support `max_tokens` (received {max_tokens!r}).",
                    suggestion="Remove `runtime.max_tokens` for workflows that use antigravity.",
                    provider_name="antigravity",
                    is_retryable=False,
                )
            agy_cli_path: str | None = None
            agy_mode = None
            agy_sandbox = None
            agy_skip_permissions = None
            agy_disable_slash_commands = None
            if provider_settings is not None and provider_settings.name == "antigravity":
                agy_cli_path = provider_settings.cli_path
                agy_mode = provider_settings.agy_mode
                agy_sandbox = provider_settings.agy_sandbox
                agy_skip_permissions = provider_settings.agy_skip_permissions
                agy_disable_slash_commands = provider_settings.agy_disable_slash_commands
            provider = AntigravityProvider(
                model=default_model,
                cli_path=agy_cli_path,
                agy_mode=agy_mode,
                agy_sandbox=agy_sandbox,
                agy_skip_permissions=agy_skip_permissions,
                agy_disable_slash_commands=agy_disable_slash_commands,
                max_session_seconds=max_session_seconds,
                default_reasoning_effort=default_reasoning_effort,
            )
        case _:
            raise ProviderError(
                f"Unknown provider: {provider_type}",
                suggestion=(
                    "Valid providers are: copilot, openai, claude, claude-agent-sdk, "
                    "hermes, aca, apple, cursor, antigravity"
                ),
            )

    if validate and provider_type == "apple":
        # A readiness probe may start a helper. The registry cannot close it
        # until the factory returns and transfers ownership.
        try:
            if not await provider.validate_connection():
                hint = provider.connection_error_hint
                raise ProviderError(
                    "Apple Foundation Models is unavailable" + (f": {hint}" if hint else ""),
                    suggestion="Run `conductor doctor --provider apple --check`.",
                    provider_name="apple",
                    is_retryable=False,
                )
        except BaseException as exc:
            try:
                await provider.close()
            except Exception as cleanup:
                suppress_failure_routing(exc)
                exc.add_note(f"Apple readiness cleanup failed: {cleanup}")
            raise
    elif validate and not await provider.validate_connection():
        hint = provider.connection_error_hint
        raise ProviderError(
            f"Failed to connect to {provider_type} provider" + (f": {hint}" if hint else ""),
            suggestion="Check your credentials and network connection",
        )

    return provider


class ProviderFactory:
    """Factory class for creating agent providers.

    This class provides a static method interface for provider creation,
    maintaining backward compatibility with tests that use the class-based API.

    Example:
        >>> provider = await ProviderFactory.create_provider(runtime_config)
        >>> await provider.close()
    """

    @staticmethod
    async def create_provider(
        runtime_config: Any,
        validate: bool = True,
    ) -> AgentProvider:
        """Create a provider from a RuntimeConfig object.

        Args:
            runtime_config: RuntimeConfig object containing provider settings.
            validate: Whether to validate connection on creation.

        Returns:
            Configured AgentProvider instance.

        Raises:
            ProviderError: If provider creation or validation fails.
        """
        provider_settings = getattr(runtime_config, "provider", None)
        provider_type: ProviderType
        # Support both the new ProviderSettings object and any legacy
        # string-typed mock that test code might still pass in.
        if provider_settings is not None and hasattr(provider_settings, "name"):
            provider_type = provider_settings.name
        elif isinstance(provider_settings, str):
            provider_type = provider_settings
            provider_settings = None
        else:
            provider_type = "copilot"
            provider_settings = None

        default_model = getattr(runtime_config, "model", None)
        if provider_type == "apple":
            default_model = getattr(runtime_config, "default_model", default_model)
        temperature = getattr(runtime_config, "temperature", None)
        max_tokens = getattr(runtime_config, "max_tokens", None)
        timeout = getattr(runtime_config, "timeout", None)
        max_session_seconds = getattr(runtime_config, "max_session_seconds", None)
        max_agent_iterations = getattr(runtime_config, "max_agent_iterations", None)
        idle_timeout_seconds = getattr(runtime_config, "idle_timeout_seconds", None)
        max_idle_recovery_attempts = getattr(runtime_config, "max_idle_recovery_attempts", None)
        default_reasoning_effort = getattr(runtime_config, "default_reasoning_effort", None)
        default_context_tier = getattr(runtime_config, "default_context_tier", None)
        default_fusion_tier = getattr(runtime_config, "default_fusion_tier", None)
        default_auto_tier = getattr(runtime_config, "default_auto_tier", None)
        tool_output = getattr(runtime_config, "tool_output", None)

        _enforce_temperature(provider_type, temperature)

        return await create_provider(
            provider_type=provider_type,
            validate=validate,
            default_model=default_model,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
            max_session_seconds=max_session_seconds,
            max_agent_iterations=max_agent_iterations,
            idle_timeout_seconds=idle_timeout_seconds,
            max_idle_recovery_attempts=max_idle_recovery_attempts,
            default_reasoning_effort=default_reasoning_effort,
            default_context_tier=default_context_tier,
            provider_settings=provider_settings,
            tool_output=tool_output,
            default_fusion_tier=default_fusion_tier,
            default_auto_tier=default_auto_tier,
        )
