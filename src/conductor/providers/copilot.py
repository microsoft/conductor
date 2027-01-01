# ruff: noqa: E501
"""GitHub Copilot SDK provider implementation.

This module provides the CopilotProvider class for executing agents
using the GitHub Copilot SDK.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import ipaddress
import json
import logging
import math
import os
import random
import subprocess
import threading
import time
import traceback
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, TypeGuard
from uuid import uuid4

from conductor import redaction
from conductor.config.schema import ProviderSettings, ToolOutputConfig
from conductor.exceptions import (
    ProviderError,
    ValidationError,
    classify_failure,
    failure_kind_of,
    suppress_failure_routing,
)
from conductor.execution.errors import ExecutionSpecError
from conductor.execution.types import ManagedWorkspaceContext, ProcessLaunchSpec
from conductor.executor.output import scan_json_payload, validate_output
from conductor.providers._event_format import (
    emit_parse_recovery_event,
    extract_tool_result_text,
    format_tool_arguments,
)
from conductor.providers._generation_reset import raise_reset_failures
from conductor.providers._output_shape import normalize_agent_output
from conductor.providers._recovery_prompt import build_parse_recovery_prompt
from conductor.providers._schema import SchemaDepthError, build_prompt_schema_properties
from conductor.providers.base import (
    AgentOutput,
    AgentProvider,
    EventCallback,
    ModelCapabilityInfo,
    match_model_id,
    refuse_mcp_server_clashes,
)
from conductor.providers.capabilities import ProviderCapabilities
from conductor.providers.context_tier import ContextTier, resolve_context_tier
from conductor.providers.copilot_decisions import (
    ERROR_NO_MODEL,
    ERROR_TIMEOUT,
    ERROR_UNAVAILABLE,
    ERROR_UPSTREAM_PROTOCOL,
    DecisionOutcome,
    PreparedDecision,
    build_ask_request,
    decision_failure,
    limit_violations,
    outcome_from_result,
    outcome_from_rpc_error,
    select_model_info,
)
from conductor.providers.copilot_routing import (
    COPILOT_FALLBACK_MODEL,
    RoutingPreference,
    RoutingPreferenceError,
    accepts_routing_tier,
    is_auto_model,
    is_composite_selector,
    is_routing_selector,
    resolve_routing_preference,
)
from conductor.providers.reasoning import ReasoningEffort, resolve_reasoning_effort
from conductor.session_resume import (
    COPILOT_SESSION_KEY_NAMESPACE,
    InvocationIdentity,
    RecoveryLedger,
    ResumeRecord,
    current_invocation,
    settings_mismatch,
)
from conductor.telemetry import guards

if TYPE_CHECKING:
    from copilot.session import PermissionInvocation

    from conductor.config.schema import (
        AgentDef,
        CopilotModelLimits,
        OutputField,
    )
    from conductor.engine.pricing import ModelPricing

logger = logging.getLogger(__name__)


@dataclass
class _ManagedCopilotInvocation:
    """Keep attempted startup and its actual owner until release is proven."""

    provider: CopilotProvider
    workspace: ManagedWorkspaceContext
    invocation_id: str
    cwd: str
    client: Any = None
    owner: asyncio.Task[Any] | None = None
    process: subprocess.Popen[bytes] | subprocess.Popen[str] | None = None
    readers: tuple[threading.Thread, ...] = ()
    stopping: bool = False

    def begin_teardown(self) -> None:
        self.stopping = True
        self.workspace.process_scopes.begin_teardown(self.invocation_id)


@dataclass(frozen=True)
class _ManagedCopilotSession:
    """Disk-session continuation identity, never a cached SDK client."""

    root: str
    incarnation: str
    session_id: str
    cwd: str
    resume_kwargs: dict[str, Any]


def _managed_cwd(workspace: ManagedWorkspaceContext, cwd: str | None) -> Path:
    """Return the directory a managed call runs in."""
    return Path(cwd) if cwd is not None else Path(workspace.root) / "work"


_MANAGED_COPILOT: ContextVar[_ManagedCopilotInvocation | None] = ContextVar(
    "managed_copilot_invocation", default=None
)

# GitHub Copilot bills token usage in "AI Credits". The SDK's per-model
# ``billing.token_prices`` are quoted in credits per batch of ``batch_size``
# tokens; converting to USD uses this observed rate (100 credits = $1). It is an
# *observed* rate, not a published one — kept as a single named constant so it's
# trivial to correct. When a model's ``token_prices`` are absent or malformed,
# ``get_model_pricing`` returns ``None`` and cost falls back to the static
# table rather than emitting a confident-wrong number. See #265.
_COPILOT_USD_PER_CREDIT: float = 0.01


# SDK 2.x requires an explicit client mode. ``coding-agent`` (renamed from the
# 1.x default ``copilot-cli``) keeps the CLI's built-in coding tools, which
# Conductor agents rely on unless their ``tools:`` allowlist narrows them.
_COPILOT_CLIENT_MODE = "coding-agent"

# Name of the single BYOK connection that ``runtime.provider`` custom routing
# registers. Must not contain "/" (SDK 2.x qualifies models as ``name/model``).
_BYOK_PROVIDER_NAME = "conductor"

# ``ProviderModelConfig`` budget fields carried by the internal
# ``byok_model_limits`` option onto the registered BYOK model entry.
_BYOK_MODEL_LIMIT_FIELDS = (
    "max_context_window_tokens",
    "max_prompt_tokens",
    "max_output_tokens",
)

# Conductor builds each session's options as one flat mapping, which managed
# continuations also store for a later resume. SDK 2.x groups most of them
# under nested keyword arguments, so they are translated only at the SDK
# boundary by ``_sdk_session_options``.
_SDK_SESSION_ROOT_OPTIONS = frozenset({"model", "working_directory", "system_message"})
_SDK_SESSION_GROUPED_OPTIONS: dict[str, tuple[str, str]] = {
    "on_permission_request": ("permissions", "on_request"),
    "streaming": ("events", "streaming"),
    "available_tools": ("tools", "available_tools"),
    "large_output": ("tools", "large_output"),
    "mcp_servers": ("mcp", "servers"),
    "skill_directories": ("skills", "directories"),
    "custom_agents": ("agents", "definitions"),
    "reasoning_effort": ("inference", "reasoning_effort"),
    "context_tier": ("inference", "context_tier"),
    "capi": ("github", "capi"),
    "github_token": ("github", "token"),
}


def _sdk_session_options(options: dict[str, Any]) -> dict[str, Any]:
    """Translate Conductor's flat session options to SDK 2.x keyword arguments.

    Used for every ``create_session`` and ``resume_session`` call. The singular
    1.x ``provider`` option no longer exists: custom routing becomes one named
    BYOK connection with Copilot API models disabled, and ``byok_model`` is
    registered on it under its own name and selected as ``conductor/<name>``.
    SDK 2.x would otherwise read a slash-containing name such as
    ``org/model`` as a provider prefix, or ``auto`` as Copilot routing.
    Resume needs the same registration to restore that selection.

    ``byok_model_limits`` carries the selected ``runtime.provider.model_limits``
    profile onto that model entry. The runtime does not persist model budgets
    across resume, so every create and resume must re-send them.

    Raises:
        ValueError: For an option this translation does not know, so a new
            session option cannot be silently dropped, or for model budgets
            with no registered BYOK model to carry them.
    """
    translated: dict[str, Any] = {}
    for key, value in options.items():
        if key in _SDK_SESSION_ROOT_OPTIONS:
            translated[key] = value
        elif key in _SDK_SESSION_GROUPED_OPTIONS:
            group, name = _SDK_SESSION_GROUPED_OPTIONS[key]
            translated.setdefault(group, {})[name] = value
        elif key not in ("provider", "byok_model", "byok_model_limits"):
            raise ValueError(f"Unsupported Copilot session option: {key!r}")
    provider = options.get("provider")
    limits = options.get("byok_model_limits")
    if limits is not None and (provider is None or not options.get("byok_model")):
        raise ValueError("Copilot model budgets require a registered BYOK model")
    if provider is not None:
        inference = translated.setdefault("inference", {})
        inference["providers"] = [{**provider, "name": _BYOK_PROVIDER_NAME}]
        inference["default_provider"] = _BYOK_PROVIDER_NAME
        if model := options.get("byok_model"):
            entry: dict[str, Any] = {"provider": _BYOK_PROVIDER_NAME, "id": model}
            if limits is not None:
                entry.update({field: limits[field] for field in _BYOK_MODEL_LIMIT_FIELDS})
            inference["models"] = [entry]
            if "model" in translated:
                translated["model"] = f"{_BYOK_PROVIDER_NAME}/{model}"
        github = translated.setdefault("github", {})
        github["capi"] = {**(github.get("capi") or {}), "enabled": False}
    return translated


_ROUTING_TIER_MARK = "+tier"
"""Suffix of a checkpointed access digest when the session has a routing tier."""


class _KeyedSession(NamedTuple):
    """The SDK session of one ``session_key`` slot."""

    session_id: str
    access: str
    """:func:`_access_fingerprint` of the execution that recorded it."""
    has_routing_tier: bool = False
    """Whether any execution set a Fusion or Auto tier, which the runtime keeps."""

    def checkpoint_access(self) -> str:
        """Return the third element of the checkpoint key."""
        return self.access + (_ROUTING_TIER_MARK if self.has_routing_tier else "")


def _mcp_server_identity(config: Any) -> Any:
    """Return an MCP server config with header and env values left out.

    Those values are resolved per run, or per execution for plugin servers, so
    an OAuth token or an environment secret can change while the server stays
    the same. Their names, and every other field, still identify the server.
    """
    if not isinstance(config, dict):
        return config
    return {
        field: sorted(value) if field in ("headers", "env") and value else value
        for field, value in config.items()
    }


def _access_fingerprint(session_kwargs: dict[str, Any]) -> str:
    """Digest of the access a session is created or resumed with.

    A tool allowlist of ``None`` (the CLI's default catalog) differs from ``[]``.
    Prompt, system prompt, model and tier are left out: they may differ between
    executions sharing a key, because every resume re-sends them. So may the
    effort's value, but not whether one is set: the runtime restores an effort
    the resume leaves out, and has no option that clears it.
    """
    tools = session_kwargs.get("available_tools")
    access = {
        "tools": None if tools is None else sorted(tools),
        "mcp_servers": {
            name: _mcp_server_identity(config)
            for name, config in (session_kwargs.get("mcp_servers") or {}).items()
        },
        "skill_directories": sorted(session_kwargs.get("skill_directories") or []),
        # Listed in plugin order, which grants nothing by itself.
        "custom_agents": sorted(
            session_kwargs.get("custom_agents") or [],
            key=lambda spec: json.dumps(spec, sort_keys=True, default=str),
        ),
        "sets_reasoning_effort": "reasoning_effort" in session_kwargs,
    }
    encoded = json.dumps(access, sort_keys=True, default=str).encode()
    return hashlib.sha256(encoded).hexdigest()[:16]


def _keyed_resume_options(session_kwargs: dict[str, Any]) -> dict[str, Any]:
    """Build the options a ``session_key`` resume sends.

    A warm resume keeps the previous value of any option left out, so the access
    options and the system message are sent even when empty, and an unset context
    tier as ``default`` (a cold resume restores that one too). ``available_tools``
    is left out only for the default catalog, which the access fingerprint has
    proved the session was created with.
    """
    options = dict(session_kwargs)
    options.setdefault("mcp_servers", {})
    options.setdefault("skill_directories", [])
    options.setdefault("custom_agents", [])
    options.setdefault("system_message", {"mode": "append"})
    options.setdefault("context_tier", "default")
    if "byok_model_limits" in options:
        options["byok_model_limits"] = dict(options["byok_model_limits"])
    if options.get("capi") is not None:
        options["capi"] = dict(options["capi"])
    return options


def _parse_keyed_entry(raw_key: str) -> tuple[str, str, str] | None:
    """Parse a ``copilot:["<key>", "<cwd>", "<access>"]`` checkpoint key."""
    try:
        parsed = json.loads(raw_key.removeprefix(COPILOT_SESSION_KEY_NAMESPACE))
    except (ValueError, TypeError):
        return None
    if not (
        isinstance(parsed, list)
        and len(parsed) == 3
        and all(isinstance(part, str) for part in parsed)
    ):
        return None
    key, cwd, access = parsed
    return key, cwd, access


def _parse_runtime_url(url: str) -> tuple[str, int]:
    """Split a ``runtime_url`` into the host and port SDK 2.x attaches to.

    Accepts the forms SDK 1.x's ``RuntimeConnection.for_uri`` did: ``port``,
    ``host:port``, ``[ipv6]:port`` and ``http://host:port``. The transport is
    plaintext TCP, so ``https://`` is refused rather than silently downgraded.

    Raises:
        ProviderError: If the value is not one of those forms.
    """

    def invalid(reason: str) -> ProviderError:
        return ProviderError(
            f"Invalid runtime_url {url!r}: {reason}",
            suggestion='Use "port", "host:port", "[ipv6]:port" or "http://host:port".',
            is_retryable=False,
        )

    if url.lower().startswith("https://"):
        raise invalid("the Copilot runtime connection is plaintext TCP, not TLS")
    address = url[len("http://") :] if url.lower().startswith("http://") else url
    host = "localhost"
    if address.isdigit():
        port_text = address
    elif address.startswith("["):
        host, separator, port_text = address[1:].partition("]:")
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise invalid("expected [ipv6]:port") from None
        if not separator:
            raise invalid("expected [ipv6]:port")
    else:
        parts = address.split(":")
        if len(parts) != 2:
            raise invalid("expected host:port")
        host = parts[0] or host
        port_text = parts[1]
    if not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
        raise invalid("the port must be a number from 1 through 65535")
    return host, int(port_text)


def _protocol_mismatch_error(exc: BaseException) -> ProviderError | None:
    """Explain a runtime whose SDK protocol this SDK cannot speak, else None.

    SDK 2.x speaks only protocol 4 (Copilot CLI 1.0.113 and later). An older
    CLI is reached only when ``COPILOT_CLI_PATH`` or ``runtime_url`` points at
    one; retrying cannot help, so the error is not retryable.
    """
    message = str(exc)
    if "protocol version mismatch" not in message.lower():
        return None
    return ProviderError(
        f"The Copilot runtime is incompatible with this Conductor: {message}",
        suggestion=(
            "Conductor uses Copilot SDK 2.x, which needs Copilot CLI 1.0.113 or "
            "later (SDK protocol 4). Update the CLI that COPILOT_CLI_PATH or "
            "runtime_url points at, or unset COPILOT_CLI_PATH so the SDK downloads "
            "a matching CLI."
        ),
        is_retryable=False,
    )


async def _start_sdk_client(client: Any) -> None:
    """Start an SDK client, turning a protocol mismatch into a clear error."""
    try:
        await client.start()
    except RuntimeError as exc:
        if (mismatch := _protocol_mismatch_error(exc)) is not None:
            raise mismatch from exc
        raise


def _build_client_telemetry() -> dict[str, Any] | None:
    # Provider registry lifetime is run-scoped; holding a registry across telemetry-state changes is not a supported embedding pattern.
    if not guards.is_telemetry_active():
        return None
    protocol = guards.current_otlp_protocol()
    if protocol not in {"http/protobuf", "http/json"}:
        return None
    return {
        "otlp_endpoint": guards.current_otlp_endpoint(),
        "otlp_protocol": protocol,
        "capture_content": guards.capture_span_content(),
    }


def _is_finite_nonneg(value: object) -> TypeGuard[float]:
    """Return True only for a finite, non-negative real number.

    Rejects ``None``, booleans, non-numeric types, ``NaN`` and ``inf`` — any of
    which would turn a malformed SDK price into a confident-wrong cost. Used to
    validate Copilot ``token_prices`` before deriving a :class:`ModelPricing`.
    Narrows the value to ``float`` for the caller on success. Never raises: a
    pathologically large ``int`` (unconvertible to ``float``) is rejected rather
    than allowed to raise ``OverflowError``.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value) and value >= 0.0
    except OverflowError:
        return False


# Events that should NOT reset the idle-detection clock. These are internal
# bookkeeping / lifecycle events that can fire continuously (e.g. during stuck
# MCP initialization) without reflecting real agent progress.
#   - pending_messages.modified: fires repeatedly while MCP messages are queued
#   - session.start: one-time lifecycle event at session setup
#   - session.info: one-time informational metadata at session setup
_IDLE_IGNORED_EVENTS: frozenset[str] = frozenset(
    {
        "pending_messages.modified",
        "session.start",
        "session.info",
    }
)

# Try to import the Copilot SDK (the ``microsoft-copilot-sdk`` distribution,
# imported as ``copilot``).
try:
    from copilot import CopilotClient
    from copilot.client import RuntimeConnection
    from copilot.session import (
        PermissionDecisionUserNotAvailable,
        PermissionHandler,
        PermissionNoResult,
    )

    COPILOT_SDK_AVAILABLE = True
except ImportError:
    COPILOT_SDK_AVAILABLE = False
    CopilotClient = None  # type: ignore[misc, assignment]
    RuntimeConnection = None  # type: ignore[misc, assignment]
    PermissionHandler = None  # type: ignore[misc, assignment]
    PermissionNoResult = None  # type: ignore[misc, assignment]
    PermissionDecisionUserNotAvailable = None  # type: ignore[misc, assignment]


@dataclass
class RetryConfig:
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
    max_parse_recovery_attempts: int = 5


# Cap on consecutive spawned-runtime restarts with no intervening successful
# SDK call (issue #483). This is a death-loop guard, not a per-agent budget:
# any successful agent-execution call resets the counter to 0 (see
# ``_execute_with_retry``), so a long-running workflow that legitimately
# restarts many times over hours is unaffected via that path — only a runtime
# that dies again before ever succeeding trips the cap. Auxiliary paths that
# also call ``_ensure_client_started`` (``validate_connection``,
# ``execute_dialog_turn``, ``get_max_prompt_tokens``, ``get_model_pricing``,
# ``list_models``, ``_validate_reasoning_effort_for_model``) can increment the
# counter without resetting it on success.
_MAX_CONSECUTIVE_RUNTIME_RESTARTS = 2

# Local bounds for a decision step. Startup covers a cold spawned runtime;
# the RPC itself is bounded by the step's own deadline (also sent to the
# runtime as ``timeoutMs``) plus a small transport grace.
_DECISION_STARTUP_TIMEOUT_SECONDS = 120.0
_DECISION_DISCOVERY_TIMEOUT_SECONDS = 30.0
_DECISION_RPC_GRACE_SECONDS = 2.0


def _is_broken_pipe_error(exc: BaseException) -> bool:
    """Return True if ``exc`` or any exception in its cause/context chain is a
    ``BrokenPipeError`` or ``ConnectionResetError``.

    The Copilot SDK's JSON-RPC write path can wrap the underlying OS error in
    another exception type depending on the transport mode, so a bare
    ``isinstance`` check on the top-level exception is not sufficient — the
    chain must be walked. Module-level and pure so it is unit-testable
    without constructing a provider.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, (BrokenPipeError, ConnectionResetError)):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


@dataclass
class IdleRecoveryConfig:
    """Configuration for idle detection and recovery behavior.

    When a Copilot SDK session stops sending events for too long, this config
    controls how we detect the idle state and attempt to recover by sending
    a prompt asking the agent to continue.

    Attributes:
        idle_timeout_seconds: Time without any SDK events before considering session idle.
            Settable via ``runtime.idle_timeout_seconds`` in workflow YAML (Copilot only).
            The clock is suppressed entirely while a tool call is in flight (#488). The
            SDK does not guarantee any events during a tool call — ``tool.execution_progress``
            and ``tool.execution_partial_result`` exist in the SDK schema but are opt-in
            per tool, so for most tool calls nothing arrives between
            ``tool.execution_start`` and ``tool.execution_complete``. A stale clock in
            that window therefore means the tool is still running, not that the session
            is stuck. ``max_session_seconds`` is the sole backstop for a genuinely
            wedged tool.
        max_recovery_attempts: Maximum number of "continue" messages to send before failing.
            Settable via ``runtime.max_idle_recovery_attempts`` in workflow YAML
            (Copilot only).
        max_session_seconds: Hard wall-clock limit on total session duration. Prevents
            sessions from hanging indefinitely even if non-idle events keep flowing.
        recovery_prompt: Template for the recovery message sent to stuck sessions.
            Use {last_activity} placeholder for context about what was happening.
    """

    idle_timeout_seconds: float = 90.0  # 90 seconds
    max_recovery_attempts: int = 5
    max_session_seconds: float = 1800.0  # 30 minutes
    recovery_prompt: str = (
        "It appears you may have gotten stuck or stopped responding. "
        "Your last activity was: {last_activity}. "
        "Please continue with your task from where you left off."
    )

    def __post_init__(self) -> None:
        """Validate fields on direct construction.

        The Pydantic bounds on the corresponding ``runtime.*`` schema fields
        only guard the YAML path; ``CopilotProvider(idle_recovery_config=...)``
        is a documented, directly-constructible path (used throughout the
        test suite) that bypasses them entirely. Without this, an invalid
        value like ``idle_timeout_seconds=0`` turns the new
        tool-in-flight-suppression branch into an unbounded busy-wait for
        the full ``max_session_seconds``.
        """
        if self.idle_timeout_seconds <= 0:
            raise ValueError(f"idle_timeout_seconds must be > 0, got {self.idle_timeout_seconds}")
        if self.max_recovery_attempts < 0:
            raise ValueError(
                f"max_recovery_attempts must be >= 0, got {self.max_recovery_attempts}"
            )
        if self.max_session_seconds <= 0:
            raise ValueError(f"max_session_seconds must be > 0, got {self.max_session_seconds}")


@dataclass
class SDKResponse:
    """Response from a Copilot SDK call with usage data.

    Attributes:
        content: The response content string.
        input_tokens: Number of input tokens used (from assistant.usage event).
        output_tokens: Number of output tokens generated (from assistant.usage event).
        cache_read_tokens: Tokens read from cache (if available).
        cache_write_tokens: Tokens written to cache (if available).
        last_call_input_tokens: Prompt tokens of the most recent assistant.usage
            event, distinct from input_tokens which sums every call for billing.
        partial: Whether this response is partial (from a mid-agent interrupt).
        resolved_model: Model name the SDK reported in the assistant.usage event's
            model field. None when that event is absent (error or interrupt paths)
            or carries no usable model name (the model field is missing or empty).
        models: Every distinct model named by an assistant.usage event, in
            first-seen order. More than one means the usage cannot be priced
            at any single model's rates.
        fusion: Whether the turn was a Copilot Fusion turn, either requested
            (a Fusion tier) or reported (any Fusion event).
    """

    content: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    last_call_input_tokens: int | None = None
    partial: bool = False
    resolved_model: str | None = None
    models: tuple[str, ...] = ()
    fusion: bool = False

    @property
    def composite(self) -> bool:
        """Whether usage spans several constituent models or a Fusion turn."""
        return self.fusion or len(self.models) > 1


def _merge_models(*groups: Iterable[str]) -> tuple[str, ...]:
    """Combine model lists, keeping first-seen order and dropping duplicates."""
    merged: list[str] = []
    for group in groups:
        for name in group:
            if name and name not in merged:
                merged.append(name)
    return tuple(merged)


def copilot_tool_allowlist(
    agent_tools: list[str] | None,
    resolved_tools: list[str] | None,
    mcp_server_names: Iterable[str],
) -> list[str] | None:
    """Translate an agent's resolved ``tools:`` into the SDK's ``available_tools``.

    Explicit agent tool lists, including ``tools: []``, are enforced. When agent
    tools are omitted, a non-empty workflow tool list is inherited; an empty
    workflow list retains the SDK's default tools, signalled by returning ``None``.

    Conductor names MCP tools ``server__tool``, but the Copilot runtime registers
    them as ``server-tool``, so a name passed through unchanged matches nothing
    and the tool is hidden. Names whose prefix is a configured MCP server are
    therefore rewritten to the SDK's source-qualified ``mcp:server-tool``; every
    other name (built-in tools) is forwarded unchanged. Server names are matched
    longest first, so a server whose own name contains ``__`` still resolves.

    Args:
        agent_tools: The agent's declared ``tools:`` (``None`` when omitted).
        resolved_tools: The list the executor resolved for this agent.
        mcp_server_names: Names of the MCP servers attached to this session.

    Returns:
        The ``available_tools`` list, or ``None`` to keep the default catalog.
    """
    if agent_tools is None and not resolved_tools:
        return None
    servers = sorted(set(mcp_server_names), key=len, reverse=True)
    allowlist: list[str] = []
    for name in resolved_tools or []:
        server = next((s for s in servers if name.startswith(f"{s}__")), None)
        if server is not None and len(name) > len(server) + 2:
            allowlist.append(f"mcp:{server}-{name[len(server) + 2 :]}")
        else:
            allowlist.append(name)
    return allowlist


class CopilotProvider(AgentProvider):
    """GitHub Copilot SDK provider.

    Translates Conductor agent definitions into Copilot SDK calls and
    normalizes responses into AgentOutput format.

    For testing purposes, this provider supports a mock_handler that can
    be used to simulate agent responses without requiring the actual SDK.

    Example:
        >>> provider = CopilotProvider()
        >>> await provider.validate_connection()
        True
        >>> await provider.close()

        # Using mock handler for testing
        >>> def mock_handler(agent, prompt, context):
        ...     return {"answer": "Mocked response"}
        >>> provider = CopilotProvider(mock_handler=mock_handler)
        >>> output = await provider.execute(agent, {}, "prompt")
        >>> output.content["answer"]
        'Mocked response'
    """

    CAPABILITIES = ProviderCapabilities(
        tier="stable",
        # Copilot honors workflow-level ``runtime.mcp_servers`` and forwards
        # them to the SDK session.
        mcp_tools=True,
        # Per-agent ``tools:`` allowlist is enforced — the executor passes
        # the resolved subset down into ``execute()`` and the SDK respects it.
        workflow_tools_passthrough=True,
        # Streaming events (``agent_message``, ``agent_tool_*``) fire
        # incrementally during execution.
        streaming_events=True,
        # Per-run activation is carried by the ``native_otel_spans_active`` start-event field.
        native_otel_spans=True,
        # ``agent_reasoning`` is emitted for thinking-equivalent content
        # from models that expose it (GPT-5 / o1 series).
        agent_reasoning_events=True,
        # Copilot accepts the full reasoning-effort vocabulary; the SDK
        # validates per-model support against ``supported_reasoning_efforts``
        # at session creation and raises a clear error for unsupported levels.
        reasoning_effort=("low", "medium", "high", "xhigh", "max"),
        # Copilot has no native JSON-mode; structured ``output:`` schemas
        # are appended to the prompt and the model is asked to comply.
        # Stable providers using prompt_injection do not trigger the
        # tier-gated validation warning (see #241).
        structured_output="prompt_injection",
        # ``interrupt_signal`` is checked between tool iterations; mid-turn
        # interrupts return partial output.
        interrupt=True,
        # ``max_session_seconds`` is enforced via ``IdleRecoveryConfig``.
        max_session_seconds=True,
        # Copilot session IDs are persisted in checkpoints and re-applied
        # at ``conductor resume`` via ``set_resume_session_ids``.
        checkpoint_resume=True,
        # Executions sharing a ``session_key`` and working directory continue
        # one SDK session (``_keyed_sessions``), separate from the
        # invocation-scoped checkpoint recovery above.
        session_continuity=True,
        # ``reset_for_generation`` clears session maps and stops the owned
        # spawned runtime; an external ``runtime_url`` or injected client is
        # refused (see ``generation_reset_supported``).
        generation_reset=True,
        # Token counts / model / usage are populated on every AgentOutput
        # (with the documented mock_handler exception in test contexts).
        usage_tracking=True,
        # Safe to run N parallel agents: shared maps change only on the event
        # loop, and ``_claim_keyed_slot`` refuses two executions on one
        # ``(session_key, cwd)``.
        concurrent_safe=True,
        # The resolved ``working_dir`` is applied to the SDK session's
        # ``working_directory`` and stamped onto each stdio MCP server
        # config per execution (no shared-dict mutation).
        working_dir=True,
        # Each managed call owns its stdio client and proves invocation release.
        managed_local_workspace=True,
        # Skill directories are registered on the SDK session via
        # ``session_kwargs["skill_directories"]`` and the agent discovers
        # skill content natively (progressive disclosure).
        skills=True,
        # Whole plugins are supported by deconstruction: ``skill_directories``
        # for skills, ``custom_agents`` for subagents, and the session's own
        # ``mcp_servers`` for MCP. The SDK's ``plugin_directories`` is
        # deliberately unused — see conductor.plugins for why.
        plugins=True,
        # Reads the Copilot build's ``agents/*.agent.md`` convention (issue
        # #497). Only breaks ties where a genuine choice exists — parsing
        # always follows whichever manifest convention actually matched.
        plugin_flavor="copilot",
        # ``runtime.idle_timeout_seconds`` / ``runtime.max_idle_recovery_attempts``
        # tune the IdleRecoveryConfig-backed watchdog (#488).
        idle_recovery=True,
        # ``fusion_tier`` / ``auto_tier`` (and the runtime defaults) are
        # forwarded as the SDK's ``capi`` session options on create, resume
        # and dialog sessions; the runtime owns routing and validation.
        native_routing_preferences=True,
        max_temperature=1.0,
        upstream_pin=None,
        maintainer="@microsoft/conductor",
    )

    @property
    def supports_native_skills(self) -> bool:
        """Copilot SDK loads skills natively via ``skill_directories``.

        When :class:`AgentExecutor` resolves an agent's effective
        skills, it forwards the resolved directories on the
        :meth:`execute` ``skill_directories`` kwarg and skips eager
        preamble injection — the SDK is expected to discover skills via
        their ``SKILL.md`` frontmatter (progressive disclosure).
        """
        return True

    @property
    def supports_native_plugins(self) -> bool:
        """Plugin subagents register as SDK ``custom_agents``.

        Verified against a live session: a ``custom_agents`` entry named
        ``myplug:quokka`` appears among the agent types the model can
        launch, so a plugin's ``<plugin>:<agent>`` namespacing survives
        deconstruction and two plugins shipping a same-named agent do not
        collide.
        """
        return True

    def __init__(
        self,
        mock_handler: Callable[[AgentDef, str, dict[str, Any]], dict[str, Any]] | None = None,
        retry_config: RetryConfig | None = None,
        model: str | None = None,
        mcp_servers: dict[str, Any] | None = None,
        idle_recovery_config: IdleRecoveryConfig | None = None,
        temperature: float | None = None,
        max_agent_iterations: int | None = None,
        default_reasoning_effort: ReasoningEffort | None = None,
        default_context_tier: ContextTier | None = None,
        provider_settings: ProviderSettings | None = None,
        tool_output: ToolOutputConfig | None = None,
        github_token: str | None = None,
        *,
        resolve_environment: bool = True,
        runner_spawn: bool = False,
        default_fusion_tier: str | None = None,
        default_auto_tier: str | None = None,
    ) -> None:
        """Initialize the Copilot provider.

        Args:
            mock_handler: Optional function that receives (agent, prompt, context)
                         and returns a dict output. Used for testing.
            retry_config: Optional retry configuration. Uses default if not provided.
            model: Default model to use if not specified in agent. Defaults to "gpt-4o".
            mcp_servers: MCP server configurations to pass to the SDK.
                Note: The Copilot CLI has a bug where 'env' vars in MCP server
                configs are not passed to MCP server subprocesses.
                See: https://github.com/github/copilot-sdk/issues/163
            idle_recovery_config: Optional idle detection and recovery configuration.
                                  Uses default if not provided.
            temperature: Default temperature for generation (0.0-1.0). Optional.
            max_agent_iterations: Maximum tool-use iterations per agent execution.
                None means no iteration limit (only wall-clock timeout applies).
            default_reasoning_effort: Workflow-wide default ``reasoning_effort``
                applied to ``create_session`` when an agent does not specify
                its own ``reasoning.effort``. One of ``low``, ``medium``,
                ``high``, ``xhigh``, ``max``, or ``None`` to send no value.
            default_context_tier: Workflow-wide default ``context_tier`` applied
                to ``create_session`` when an agent does not specify its own
                ``context_tier``. One of ``default``, ``long_context``, or
                ``None`` to send no value.
            provider_settings: Optional structured provider settings from
                ``runtime.provider``. When ``has_custom_routing()`` is True,
                the resolved provider config is attached to every
                ``create_session`` call (both agent execution and dialog
                turns) as the session's named BYOK connection, enabling custom
                OpenAI-compatible / Azure / Anthropic
                endpoints. ``runtime_url`` instead selects an existing Copilot
                CLI process and can be combined with that routing. Env-var fallbacks
                (``COPILOT_PROVIDER_BASE_URL`` → ``OPENAI_BASE_URL``,
                ``COPILOT_PROVIDER_API_KEY`` → ``OPENAI_API_KEY``,
                ``COPILOT_PROVIDER_BEARER_TOKEN``) fill missing fields once
                custom routing is activated; ambient OpenAI env vars never
                activate custom routing on their own.
            tool_output: MCP tool result output-size configuration. Defines the
                per-result character limit and spill-to-file behavior for MCP
                tool outputs. ``None`` means the default configuration is used.
            github_token: GitHub token used to authenticate each session with
                the Copilot SDK in memory, via the session-scoped
                ``github.token`` option on ``create_session`` /
                ``resume_session`` (sent over the RPC channel),
                so the runtime uses GitHub Copilot's own model routing
                (Copilot capacity) rather than a custom endpoint. This is
                deliberately *not* passed to the ``CopilotClient`` constructor:
                the SDK forwards a client-level ``github.token`` to the
                spawned runtime as a ``COPILOT_SDK_AUTH_TOKEN`` environment
                variable, which is not the in-memory delivery this provider
                requires. Applied to every session-creation call site (main
                agent execution, resume, and dialog turns) except when
                connecting to an existing runtime via ``runtime_url`` — that
                path authenticates via the external runtime's own connection
                instead. ``None`` preserves the existing default behavior
                (the SDK's own credential resolution, e.g. a logged-in
                ``copilot`` CLI session).
            resolve_environment: Fill missing routing and runtime settings from
                environment variables. False preserves host-effective settings.
            runner_spawn: Disable native telemetry for a runner-owned stdio child.
            default_fusion_tier: Workflow-wide Copilot Fusion tier sent as
                ``capi.fusion_tier`` for ``model: fusion`` sessions whose agent
                sets no routing preference of its own. ``None`` sends nothing.
            default_auto_tier: Workflow-wide Auto routing preference sent as
                ``capi.auto_tier`` for ``model: auto`` sessions whose agent
                sets no routing preference of its own. ``None`` sends nothing.

        Raises:
            ValueError: If both routing defaults are set.
        """
        if default_fusion_tier is not None and default_auto_tier is not None:
            raise ValueError("default_fusion_tier and default_auto_tier are mutually exclusive")
        self._client: Any = None  # Will hold Copilot SDK client
        self._owned_legacy_client: Any = None
        self._managed_invocations: dict[str, list[_ManagedCopilotInvocation]] = {}
        self._managed_sealed_roots: set[str] = set()
        self._mock_handler = mock_handler
        self._call_history: list[dict[str, Any]] = []
        self._retry_config = retry_config or RetryConfig()
        self._retry_history: list[dict[str, Any]] = []  # For testing retries
        # Track whether the caller actually supplied a default model so the
        # custom-routing warning can fire reliably without depending on the
        # value of the sentinel default below.
        self._default_model_explicit = model is not None
        self._default_model = model or COPILOT_FALLBACK_MODEL
        self._mcp_servers = mcp_servers or {}
        self._started = False
        self._start_lock = asyncio.Lock()
        # Consecutive spawned-runtime restarts with no intervening successful
        # SDK call. Reset to 0 on every successful call in
        # ``_execute_with_retry``; see ``_MAX_CONSECUTIVE_RUNTIME_RESTARTS``.
        self._consecutive_runtime_restarts = 0
        # Guards a one-time warning when a spawned, started client has no
        # ``_cli_process`` handle (see ``_spawned_runtime_process``).
        self._warned_missing_runtime_handle = False
        self._idle_recovery_config = idle_recovery_config or IdleRecoveryConfig()
        self._temperature = temperature
        self._default_max_agent_iterations = max_agent_iterations
        self._default_reasoning_effort = default_reasoning_effort
        self._default_context_tier = default_context_tier
        self._default_fusion_tier = default_fusion_tier
        self._default_auto_tier = default_auto_tier
        self._max_schema_depth = 10  # Max nesting depth for recursive schema building
        self._session_ids: dict[str, str] = {}
        # Sessions created with a Fusion tier, so a follow-up turn on an
        # interrupted session keeps conservative composite attribution.
        self._fusion_session_ids: set[str] = set()
        self._resume_session_ids: dict[str, str] = {}
        self._session_cwds: dict[str, str] = {}
        self._resume_session_cwds: dict[str, str] = {}
        # Invocation-scoped checkpoint recovery (one-shot, never by agent name).
        self._recovery = RecoveryLedger("copilot")
        # Explicit ``session_key`` continuity, keyed by ``(session_key, cwd)``
        # and never by agent name.
        self._keyed_sessions: dict[tuple[str, str], _KeyedSession] = {}
        self._keyed_resume_sessions: dict[tuple[str, str], _KeyedSession] = {}
        self._in_flight_keyed_slots: set[tuple[str, str]] = set()
        # Keyed SDK handles by session id, each kept until its disconnect
        # succeeds, so a session still attached is never resumed. Managed calls
        # are left out: their runtime ends with the call.
        self._attached_keyed_sessions: dict[str, Any] = {}
        self._interrupted_session: Any = None
        self._abort_supported: bool | None = None
        self._provider_settings = provider_settings
        self._model_limits: dict[str, CopilotModelLimits] | None = None
        if provider_settings is not None and provider_settings.model_limits is not None:
            self._model_limits = ProviderSettings.model_validate(
                provider_settings.model_dump()
            ).model_limits
        self._resolve_environment = resolve_environment
        self._runner_spawn = runner_spawn
        self._tool_output_config = tool_output or ToolOutputConfig()
        self._github_token = github_token
        # Warn-once latch for extended idle-recovery suppression while a
        # tool call is in flight (#488) — mirrors the
        # `_pricing_hook_failed_warned` / `_context_window_anomaly_warned`
        # pattern in engine/workflow.py: "a debug-only record would never
        # reach an operator."
        self._tool_suppression_warned = False
        # Decision-model catalog discovered on ``_decision_catalog_client``;
        # only a non-empty catalog is cached, and it is dropped whenever the
        # client is replaced, closed or reset (see ``_invalidate_decision_catalog``).
        self._decision_catalog: list[Any] | None = None
        self._decision_catalog_client: Any = None
        self._decision_discovery_lock = asyncio.Lock()
        self._warn_custom_routing_default_model()

    @staticmethod
    def _default_permission_handler(
        request: Any,
        invocation: PermissionInvocation,
    ) -> Any:
        """Approve tool permission requests, or decline them explicitly.

        The SDK requires a permission handler on session creation. In
        orchestration mode the workflow author controls which tools each agent
        gets, so an ordinary request is approved.

        ``approve_all`` does not always approve. It abstains with
        ``PermissionNoResult`` when the request carries
        ``managed_approval_required``, a flag the runtime sets rather than
        anything Conductor configures. That sentinel exists so a second
        connected client can answer instead, and Conductor is the only client:
        returning it leaves the request unanswered, the CLI blocked, and the
        run dying minutes later against an idle timeout that blames the
        network. Decline explicitly instead — never approve, because managed
        approval is a deliberate policy control and overriding it here would
        turn a hang into a bypass.

        ``approve_all`` also raises when ``invocation["managed_settings_enabled"]``
        is set. That flag comes from the ``enable_managed_settings`` opt-in on
        ``create_session``, which Conductor never passes; the guard is here
        because the SDK swallows exceptions raised by this callback and
        answers ``PermissionDecisionUserNotAvailable`` on its own logger, so
        an unguarded raise would surface as every tool being denied for no
        stated reason.

        Args:
            request: The SDK's permission request for a single tool call.
            invocation: The SDK's ``PermissionInvocation`` for this session.

        Returns:
            A ``PermissionRequestResult`` from the SDK. Always a concrete
            decision, never an abstention.
        """
        try:
            result = PermissionHandler.approve_all(request, invocation)
        except RuntimeError:
            logger.error(
                "Copilot rejected blanket tool approval for session %s because "
                "managed settings are enabled. Conductor runs unattended and "
                "cannot answer a managed permission prompt, so tool calls will "
                "be declined. Run this workflow through an interactive Copilot "
                "client instead.",
                invocation.get("session_id", "<unknown>"),
            )
            return PermissionDecisionUserNotAvailable()

        if isinstance(result, PermissionNoResult):
            logger.error(
                "Copilot requires managed approval for tool %r in session %s. "
                "Conductor runs unattended and has no one to ask, so the call "
                "is being declined rather than left pending. Run this workflow "
                "through an interactive Copilot client, or ask an administrator "
                "to relax the managed-approval policy for this tool.",
                getattr(request, "tool_name", None) or "<unknown>",
                invocation.get("session_id", "<unknown>"),
            )
            return PermissionDecisionUserNotAvailable()

        logger.debug("auto-approved permission request: %s", request)
        return result

    def _large_output_config(self) -> dict[str, Any]:
        """Build the SDK ``large_output`` config for session creation.

        The Copilot SDK enables ``large_output`` by default. Conductor therefore
        forwards ``enabled=False`` explicitly when the provider's tool output
        limiter is disabled, so the user's config is honored instead of being
        silently overridden by the SDK default.

        When enabled, the value is forwarded to the SDK as-is. The Copilot SDK
        expects ``max_size_bytes``; Conductor forwards ``ToolOutputConfig.max_chars``
        as bytes on a 1:1 basis by design. This means multibyte UTF-8 characters
        (CJK, emoji, etc.) will be cut off by the SDK earlier than
        ``max_chars`` characters of text. Conductor intentionally does not perform
        its own truncation for Copilot because the SDK owns the tool loop.

        The SDK has no "truncate in-place without spilling" mode. Therefore
        ``spill_to_file=False`` is mapped to ``{"enabled": False}``, which
        disables large-output handling entirely for the session — unlike the
        Claude provider, where the same setting still truncates to
        ``max_chars`` and only skips the file write.

        ``output_directory`` is only included when ``spill_dir`` is explicitly
        configured; otherwise the SDK uses its own OS-level temporary
        directory.
        """
        if not self._tool_output_config.enabled:
            return {"enabled": False}
        if self._tool_output_config.spill_to_file is False:
            logger.warning(
                "Copilot: spill_to_file=False disables tool output size limiting "
                "entirely (the SDK has no truncate-without-spill mode); tool "
                "output will not be capped at max_chars=%d.",
                self._tool_output_config.max_chars,
            )
            return {"enabled": False}
        cfg: dict[str, Any] = {
            "enabled": True,
            "max_size_bytes": self._tool_output_config.max_chars,
        }
        if self._tool_output_config.spill_dir is not None:
            cfg["output_directory"] = self._tool_output_config.spill_dir
        return cfg

    def _warn_custom_routing_default_model(self) -> None:
        """Warn if custom routing is active but no default model is set.

        Custom endpoints (Ollama, vLLM, Azure deployments) rarely expose
        the SDK's built-in default model. Surface this early so users
        don't get a confusing 404 on the first ``create_session``.

        Uses ``_default_model_explicit`` (captured in ``__init__``) so
        the heuristic does not depend on the value of the sentinel
        fallback — a future change to the fallback model name would not
        break this warning, and a user who deliberately picks the same
        model name as the fallback does not get a false positive.
        """
        settings = self._provider_settings
        if settings is None or not settings.has_custom_routing():
            return
        if not self._default_model_explicit:
            logger.warning(
                "Custom Copilot provider routing is active (base_url=%s) but no "
                "runtime.default_model is set. The SDK fallback %r is unlikely "
                "to exist on the custom endpoint; configure runtime.default_model.",
                settings.base_url or "<from env>",
                self._default_model,
            )

    def _resolve_sdk_provider_config(self) -> dict[str, Any] | None:
        """Build the custom-routing provider config to forward, or ``None``.

        The result is the connection half of an SDK ``NamedProviderConfig``;
        ``_sdk_session_options`` names it and makes it the session default.

        Returns ``None`` when no structured ``runtime.provider`` was
        configured, or when the configured object did not activate custom
        routing (i.e. only ``name`` was set). When custom routing is
        active, fills missing fields from environment variables in this
        precedence order:

        - ``base_url``: ``COPILOT_PROVIDER_BASE_URL`` → ``OPENAI_BASE_URL``
        - ``api_key``: ``COPILOT_PROVIDER_API_KEY`` (only)
        - ``bearer_token``: ``COPILOT_PROVIDER_BEARER_TOKEN`` (only)

        Ambient ``OPENAI_API_KEY`` is intentionally NOT used as an
        implicit fallback for ``api_key`` — that would silently send an
        OpenAI credential to whatever ``base_url`` points at, which is
        a real credential-leak risk in dev shells. Users who want
        OpenAI-environment-style behavior should opt in explicitly via
        ``api_key: ${OPENAI_API_KEY}`` interpolation in YAML.

        ``type`` defaults to ``"openai"`` when ``base_url`` is set but
        ``type`` is not — OpenAI-compatible endpoints (Ollama, vLLM, LM
        Studio) are the dominant use case.

        When both ``api_key`` and ``bearer_token`` resolve (from any
        combination of YAML and env vars), both are forwarded; the
        Copilot SDK silently prefers ``bearer_token`` and a warning is
        emitted.

        Raises ``ProviderError`` when custom routing is activated but
        every routing field resolves to a falsy value (e.g. all
        intended env vars are unset). Silently returning ``None`` in
        that case would mask user misconfiguration as default behavior.
        """
        settings = self._provider_settings
        if settings is None or not settings.has_custom_routing():
            return None

        base_url = settings.base_url
        api_key = settings.api_key.get_secret_value() if settings.api_key is not None else None
        bearer_token = (
            settings.bearer_token.get_secret_value() if settings.bearer_token is not None else None
        )
        if self._resolve_environment:
            base_url = (
                base_url
                or os.environ.get("COPILOT_PROVIDER_BASE_URL")
                or os.environ.get("OPENAI_BASE_URL")
            )
            if api_key is None:
                api_key = os.environ.get("COPILOT_PROVIDER_API_KEY")
            if bearer_token is None:
                bearer_token = os.environ.get("COPILOT_PROVIDER_BEARER_TOKEN")

        # Operate on the resolved locals so the warning also fires when
        # one credential comes from YAML and the other from an env var.
        if api_key and bearer_token:
            logger.warning(
                "Both api_key and bearer_token resolved (possibly from different sources, "
                "YAML and/or env vars); the Copilot SDK silently prefers bearer_token."
            )

        provider_type: str | None = settings.type
        if provider_type is None and base_url:
            provider_type = "openai"

        cfg: dict[str, Any] = {}
        if provider_type:
            cfg["type"] = provider_type
        if settings.wire_api:
            cfg["wire_api"] = settings.wire_api
        if base_url:
            cfg["base_url"] = base_url
        if api_key:
            cfg["api_key"] = api_key
        if bearer_token:
            cfg["bearer_token"] = bearer_token
        if settings.headers:
            cfg["headers"] = dict(settings.headers)
        # Always emit the azure block when the settings carry one — the
        # schema validator already requires at least ``api_version`` to
        # be set, so this never produces an empty sub-dict.
        if settings.azure is not None:
            azure_cfg: dict[str, Any] = {}
            if settings.azure.api_version is not None:
                azure_cfg["api_version"] = settings.azure.api_version
            cfg["azure"] = azure_cfg

        if not cfg:
            raise ProviderError(
                "runtime.provider opted into custom routing but no usable fields "
                "resolved. Set base_url / api_key / bearer_token in YAML or via the "
                "COPILOT_PROVIDER_* environment variables.",
                suggestion=(
                    "Check that any ${VAR} interpolations in runtime.provider resolved "
                    "to non-empty values and that the intended COPILOT_PROVIDER_* env "
                    "vars are exported in the current shell."
                ),
                is_retryable=False,
            )

        return cfg

    def _selected_model_limits(self, model: str | None) -> CopilotModelLimits | None:
        """Select an exact-ID budget profile from the provider-owned snapshot.

        ``None`` selects the provider default. Unconfigured budgets return ``None``.

        Raises:
            ProviderError: Non-retryable, when ``model_limits`` is configured
                but has no entry for the selected model.
        """
        configured = self._model_limits
        if configured is None:
            return None
        selected = model or self._default_model
        profile = configured.get(selected)
        if profile is None:
            raise ProviderError(
                f"Copilot model {selected!r} has no entry in runtime.provider.model_limits. "
                "When model_limits is configured, every model selected for this provider "
                "(agents, validator graders, dialog turns and sub-workflow agents) must "
                "have an exact-ID entry.",
                suggestion=(
                    f"Add a model_limits entry for {selected!r} with max_context_window_tokens, "
                    "max_prompt_tokens and max_output_tokens, or select a listed model "
                    f"({', '.join(sorted(configured))})."
                ),
                provider_name="copilot",
                is_retryable=False,
            )
        return profile

    def _configured_limits_for(self, model: str) -> tuple[bool, CopilotModelLimits | None]:
        """Look up ``model`` in ``model_limits`` without raising.

        Returns ``(configured, profile)``: ``configured`` is whether
        ``model_limits`` is set at all, and ``profile`` is the exact-ID entry
        or ``None``. Used by metadata hooks, which must never raise.
        """
        configured = self._model_limits
        if configured is None:
            return False, None
        return True, configured.get(model)

    def validate_model(self, model: str | None) -> None:
        """Refuse a model with no ``runtime.provider.model_limits`` entry.

        Local configuration check only; no runtime is started.

        Raises:
            ProviderError: Non-retryable, when ``model_limits`` is configured
                and does not list the selected model.
        """
        self._selected_model_limits(model)

    def _apply_provider_config(self, session_kwargs: dict[str, Any], model: str) -> None:
        """Attach the resolved SDK provider config to ``session_kwargs``.

        Called from every ``create_session`` / ``resume_session`` site (main
        agent execution and dialog turns) so all sessions for this provider
        instance hit the same endpoint. ``model`` is the session's model, which
        custom routing registers on the connection (see
        ``_sdk_session_options``); resume carries it because a resumed session
        must find its registered model again. The model's configured budgets
        travel with it as ``byok_model_limits``, a fresh mapping per call.

        Raises:
            ProviderError: When ``model_limits`` does not list ``model``.
        """
        limits = self._selected_model_limits(model)
        provider_cfg = self._resolve_sdk_provider_config()
        if provider_cfg is not None:
            session_kwargs["provider"] = provider_cfg
            session_kwargs["byok_model"] = model
            if limits is not None:
                session_kwargs["byok_model_limits"] = limits.to_sdk_fields()

    def _apply_github_token(self, session_kwargs: dict[str, Any]) -> None:
        """Attach the forwarded GitHub token to a session-creation call.

        Sets ``session_kwargs["github_token"]``, which reaches the SDK as the
        session's ``github.token`` option in the in-memory ``create_session`` /
        ``resume_session`` RPC payload — per-session authentication that
        never touches the spawned runtime's environment. Called from every
        session-creation site (main agent execution, resume, and dialog
        turns) so all sessions for this provider instance authenticate the
        same way.

        No-op when no token was supplied, or when connecting to an existing
        runtime via ``runtime_url``: that runtime is already authenticated by
        its own out-of-band connection and this provider does not own its
        credentials.
        """
        if not self._github_token:
            return
        if self._resolve_runtime_connection() is not None:
            return
        session_kwargs["github_token"] = self._github_token

    def _routing_preference(self, model: str, agent: AgentDef | None) -> RoutingPreference:
        """Resolve the ``capi`` routing preference for one session.

        An agent's own ``fusion_tier`` / ``auto_tier`` replaces the runtime
        defaults and must suit ``model``; a default applies only to a matching
        routed model. ``agent=None`` (dialog turns) applies defaults only.
        Native routing preferences are refused with BYOK custom routing, whose
        endpoint is not the Copilot router. ``runtime_url`` only changes the
        transport to the Copilot runtime, so it does not affect this.

        Raises:
            ValidationError: If the preference cannot be honored as declared.
        """
        subject = f"Agent '{agent.name}'" if agent is not None else "Dialog turn"
        try:
            preference = resolve_routing_preference(
                model=model,
                agent_fusion_tier=agent.fusion_tier if agent is not None else None,
                agent_auto_tier=agent.auto_tier if agent is not None else None,
                default_fusion_tier=self._default_fusion_tier,
                default_auto_tier=self._default_auto_tier,
                subject=subject,
            )
        except RoutingPreferenceError as exc:
            raise ValidationError(
                str(exc),
                suggestion=(
                    "Use fusion_tier with model 'fusion' and auto_tier with model 'auto', "
                    "or remove the routing preference."
                ),
            ) from exc
        settings = self._provider_settings
        if preference and settings is not None and settings.has_custom_routing():
            field = "fusion_tier" if preference.is_fusion else "auto_tier"
            origin = "runtime default" if preference.source == "default" else "setting"
            raise ValidationError(
                f"{subject}: {field} {origin} is a native Copilot routing preference and "
                "cannot be honored with BYOK custom routing (runtime.provider base_url / "
                "type), whose endpoint does not route Fusion or Auto.",
                suggestion="Remove the routing preference or the custom provider routing.",
            )
        return preference

    def _attributed_model(self, agent_model: str | None, response: SDKResponse | None) -> str:
        """Choose the model name usage and cost are attributed to.

        Composite usage (a Fusion turn, a deprecated HydraFusion selector, or
        calls to more than one model) keeps the configured selector label: the
        aggregate tokens have no single model's rates, so pricing them at the
        last constituent's rate would fabricate a cost. Such a label is
        unpriced unless the workflow's ``cost.pricing`` names it. Plain Auto
        (or an unset model) reports the concrete model when usage names
        exactly one.
        """
        configured = agent_model or self._default_model
        if response is None or response.composite or is_composite_selector(configured):
            return configured
        if (agent_model is None or is_auto_model(agent_model)) and response.resolved_model:
            return response.resolved_model
        return configured

    def _resolve_runtime_connection(self) -> tuple[str, str | None] | None:
        """Resolve whether to connect to an already-running Copilot runtime.

        Returns ``(url, connection_token)`` when Conductor should connect to
        an external runtime instead of spawning its own child process, or
        ``None`` for the default (spawn) behavior.

        Resolution order for each field is YAML (``runtime.provider``) first,
        then a namespaced environment variable:

        - ``url``: ``runtime_url`` → ``COPILOT_PROVIDER_RUNTIME_URL``
        - ``token``: ``runtime_token`` → ``COPILOT_PROVIDER_RUNTIME_TOKEN``

        The environment variables activate the connection on their own (no
        YAML required), which is the intended zero-config path for external
        orchestrators: they launch one authenticated
        ``copilot --headless`` process and export these two variables. The
        variables are namespaced (``COPILOT_PROVIDER_*``) specifically so
        unrelated ambient shell state cannot silently divert default Copilot
        traffic.
        """
        settings = self._provider_settings

        url = settings.runtime_url if settings is not None else None
        if self._resolve_environment:
            url = url or os.environ.get("COPILOT_PROVIDER_RUNTIME_URL")

        token: str | None = None
        if settings is not None and settings.runtime_token is not None:
            token = settings.runtime_token.get_secret_value()
        if token is None and self._resolve_environment:
            token = os.environ.get("COPILOT_PROVIDER_RUNTIME_TOKEN")

        # Values resolved from environment variables are not validated by the
        # schema, so normalize/validate them here to mirror the YAML rules and
        # avoid silently falling through to a nested spawn on a typo/unset env.
        if url is not None:
            url = url.strip()
            if not url:
                raise ProviderError(
                    "'runtime_url' is empty; remove it or supply a value.",
                    suggestion=(
                        "Set runtime.provider.runtime_url or COPILOT_PROVIDER_RUNTIME_URL "
                        "to a valid port, host:port, or full URL."
                    ),
                    is_retryable=False,
                )
        # An empty token is the legitimate no-auth / tokenless-runtime case;
        # normalize it to None rather than erroring.
        if token is not None:
            token = token.strip() or None
        if token is not None and url is None:
            raise ProviderError(
                "'runtime_token' requires 'runtime_url' to also be set",
                suggestion=(
                    "Set COPILOT_PROVIDER_RUNTIME_URL alongside "
                    "COPILOT_PROVIDER_RUNTIME_TOKEN, or remove the token."
                ),
                is_retryable=False,
            )

        if url is None:
            return None
        return (url, token)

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
        """Execute an agent using the Copilot SDK.

        If a mock_handler is configured, it will be used instead of
        the actual SDK. This is useful for testing.

        Args:
            agent: Agent definition from workflow config.
            context: Accumulated workflow context.
            rendered_prompt: Jinja2-rendered user prompt.
            tools: List of tool names available to this agent.
            interrupt_signal: Optional event for mid-agent interrupt signaling.
                When set during execution, the provider will attempt to abort
                the current session and return partial output.
            event_callback: Optional callback for streaming SDK events upstream.
            skill_directories: Optional directories to register as
                ``skill_directories`` on the SDK session so the Copilot
                agent can discover and load skills natively (progressive
                disclosure).
            custom_agents: Optional subagent definitions from the agent's
                effective ``plugins:``, registered as the session's
                ``custom_agents`` so the model can dispatch to them by
                their ``<plugin>:<agent>`` name.
            extra_mcp_servers: Optional MCP servers contributed by the
                agent's effective ``plugins:``, merged on top of the
                workflow's own ``runtime.mcp_servers`` for this call.
            continuation_state: Ignored. Copilot has no in-memory
                continuation surface (``supports_continuation`` is
                ``False``), so it never populates
                ``AgentOutput.continuation_state`` and is never handed one
                back.
            managed_workspace: Explicit owned local context. Each call uses a
                fresh stdio client and proves invocation release before returning.

        Returns:
            Normalized AgentOutput with structured content.

        Raises:
            ProviderError: If execution fails after all retry attempts.
        """
        del continuation_state  # No continuation surface (see docstring).
        # Record the call for testing purposes
        self._call_history.append(
            {
                "agent_name": agent.name,
                "prompt": rendered_prompt,
                "context": context,
                "tools": tools,
                "model": agent.model,
            }
        )

        model_name = agent.model or self._default_model
        # Deterministic configuration error: refuse before retries or a
        # managed runtime start.
        self.validate_model(model_name)
        logger.info(f"Executing agent '{agent.name}' with model {model_name}")
        logger.debug(f"Prompt length: {len(rendered_prompt)} chars, Tools: {tools}")

        claim: contextlib.AbstractContextManager[None] = contextlib.nullcontext()
        if agent.session_key is not None and self._mock_handler is None:
            cwd = (
                str(_managed_cwd(managed_workspace, agent.working_dir))
                if managed_workspace is not None
                else self._session_cwd(agent)
            )
            claim = self._claim_keyed_slot(agent.name, (agent.session_key, cwd))

        # Use retry logic for both mock and real SDK calls. The claim spans the
        # retries and their backoff, since a retry continues the keyed session,
        # and the teardown of a managed runtime.
        with claim:
            return await self._execute_with_retry(
                agent,
                context,
                rendered_prompt,
                tools,
                interrupt_signal=interrupt_signal,
                event_callback=event_callback,
                skill_directories=skill_directories,
                custom_agents=custom_agents,
                extra_mcp_servers=extra_mcp_servers,
                suppress_mcp_servers=suppress_mcp_servers,
                managed_workspace=managed_workspace,
            )

    def _resolve_retry_config(self, agent: AgentDef) -> RetryConfig:
        """Resolve the retry config for an agent.

        If the agent has a per-agent retry policy, build a RetryConfig from it.
        Otherwise, fall back to the provider-level default.

        Args:
            agent: Agent definition that may contain a retry policy.

        Returns:
            RetryConfig to use for this agent's execution.
        """
        from conductor.config.schema import RetryPolicy

        retry = getattr(agent, "retry", None)
        if not isinstance(retry, RetryPolicy):
            return self._retry_config

        return RetryConfig(
            max_attempts=retry.max_attempts,
            base_delay=retry.delay_seconds,
            # A user who writes delay_seconds: 60 must not have it silently
            # clamped to the 30s provider default. The cap becomes their
            # stated value, so exponential growth is clamped to it rather
            # than below it. Issue #454.
            max_delay=max(self._retry_config.max_delay, retry.delay_seconds),
            jitter=self._retry_config.jitter,
            backoff=retry.backoff,
            retry_on=list(retry.retry_on),
            max_parse_recovery_attempts=(
                retry.max_parse_recovery_attempts
                if retry.max_parse_recovery_attempts is not None
                else self._retry_config.max_parse_recovery_attempts
            ),
        )

    async def _execute_with_retry(
        self,
        agent: AgentDef,
        context: dict[str, Any],
        rendered_prompt: str,
        tools: list[str] | None = None,
        interrupt_signal: asyncio.Event | None = None,
        event_callback: EventCallback | None = None,
        skill_directories: list[str] | None = None,
        custom_agents: list[dict[str, Any]] | None = None,
        extra_mcp_servers: dict[str, Any] | None = None,
        suppress_mcp_servers: bool = False,
        managed_workspace: ManagedWorkspaceContext | None = None,
    ) -> AgentOutput:
        """Execute with exponential backoff retry logic.

        Uses the per-agent retry policy if configured on the agent, otherwise
        falls back to the provider-level retry config.

        Args:
            agent: Agent definition from workflow config.
            context: Accumulated workflow context.
            rendered_prompt: Jinja2-rendered user prompt.
            tools: List of tool names available to this agent.
            interrupt_signal: Optional event for mid-agent interrupt signaling.
            event_callback: Optional callback for streaming SDK events upstream.
            skill_directories: Optional skill directories forwarded to the
                SDK session for native skill discovery.
            custom_agents: Optional plugin subagent definitions forwarded
                to the SDK session.
            extra_mcp_servers: Optional plugin MCP servers merged into the
                session's server set for this call.

        Returns:
            Normalized AgentOutput with structured content.

        Raises:
            ProviderError: If execution fails after all retry attempts.
        """
        last_error: Exception | None = None
        config = self._resolve_retry_config(agent)

        attempt_started = False

        async def execute_attempt() -> AgentOutput:
            nonlocal attempt_started
            attempt_started = True
            content, sdk_response = await self._execute_sdk_call(
                agent,
                rendered_prompt,
                context,
                tools,
                interrupt_signal=interrupt_signal,
                event_callback=event_callback,
                retry_config=config,
                skill_directories=skill_directories,
                custom_agents=custom_agents,
                extra_mcp_servers=extra_mcp_servers,
                suppress_mcp_servers=suppress_mcp_servers,
            )
            self._check_managed_mutations()
            # A successful SDK call resets the consecutive-restart budget
            # (issue #483, Q2): the counter only bounds a death loop where
            # the runtime dies again before ever succeeding, not restarts
            # spread across a long, otherwise-healthy run.
            self._consecutive_runtime_restarts = 0
            # Extract usage data from SDK response if available
            input_tokens = sdk_response.input_tokens if sdk_response else None
            output_tokens = sdk_response.output_tokens if sdk_response else None
            cache_read = sdk_response.cache_read_tokens if sdk_response else None
            cache_write = sdk_response.cache_write_tokens if sdk_response else None
            last_call_input_tokens = sdk_response.last_call_input_tokens if sdk_response else None
            tokens_used = None
            if input_tokens is not None and output_tokens is not None:
                tokens_used = input_tokens + output_tokens

            # Detect partial result from mid-agent interrupt
            is_partial = sdk_response.partial if sdk_response else False
            self._report_model_mismatch(agent.name, agent.model, sdk_response, event_callback)

            return AgentOutput(
                content=content,
                raw_response=json.dumps(content),
                tokens_used=tokens_used,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cache_read,
                cache_write_tokens=cache_write,
                last_call_input_tokens=last_call_input_tokens,
                model=self._attributed_model(agent.model, sdk_response),
                partial=is_partial,
            )

        for attempt in range(1, config.max_attempts + 1):
            attempt_started = False
            try:
                if managed_workspace is not None:
                    output = await self._managed_call(
                        managed_workspace, agent.working_dir, execute_attempt
                    )
                else:
                    output = await execute_attempt()
                if not output.partial and (scope := current_invocation()) is not None:
                    self._recovery.complete(scope)
                return output
            except ProviderError as e:
                if getattr(e, "_copilot_disconnect_unconfirmed", False):
                    raise
                if managed_workspace is not None and (
                    not attempt_started or managed_workspace.root in self._managed_sealed_roots
                ):
                    if managed_workspace.root in self._managed_sealed_roots:
                        suppress_failure_routing(e)
                    raise
                last_error = e
                self._retry_history.append(
                    {
                        "attempt": attempt,
                        "agent_name": agent.name,
                        "error": str(e),
                        "error_type": type(e).__name__,
                        "is_retryable": e.is_retryable,
                    }
                )

                logger.warning(
                    f"Agent '{agent.name}' attempt {attempt}/{config.max_attempts} failed: {e}. "
                    f"Retryable: {e.is_retryable}"
                )

                # Don't retry non-retryable errors
                if not e.is_retryable:
                    raise

                # Check retry_on filter if per-agent retry is configured
                if config.retry_on is not None:
                    error_category = self._classify_error(e)
                    if error_category not in config.retry_on:
                        raise

                # Don't retry if this was the last attempt
                if attempt >= config.max_attempts:
                    break

                # Calculate delay with backoff
                delay = self._calculate_delay(attempt, config)

                logger.debug(f"Retrying agent '{agent.name}' in {delay:.2f}s")

                # Log retry attempt (for testing visibility)
                self._retry_history[-1]["delay"] = delay

                # Emit agent_retry event
                if event_callback is not None:
                    with contextlib.suppress(Exception):
                        event_callback(
                            "agent_retry",
                            {
                                "agent_name": agent.name,
                                "attempt": attempt,
                                "max_attempts": config.max_attempts,
                                "error": str(e),
                                "error_type": type(e).__name__,
                                "delay": delay,
                            },
                        )

                await asyncio.sleep(delay)

            except ValidationError:
                # Configuration / capability errors are deterministic and
                # never recoverable by retrying. Surface them unwrapped so
                # the workflow engine can present the original message.
                raise
            except Exception as e:
                if getattr(e, "_copilot_disconnect_unconfirmed", False):
                    raise
                if managed_workspace is not None and (
                    not attempt_started or managed_workspace.root in self._managed_sealed_roots
                ):
                    raise
                # Wrap unexpected errors as retryable
                last_error = e
                logger.error(f"Unexpected error in agent '{agent.name}': {type(e).__name__}: {e}")
                self._retry_history.append(
                    {
                        "attempt": attempt,
                        "agent_name": agent.name,
                        "error": str(e),
                        "error_type": type(e).__name__,
                        "is_retryable": True,
                    }
                )

                if attempt >= config.max_attempts:
                    break

                delay = self._calculate_delay(attempt, config)
                self._retry_history[-1]["delay"] = delay

                # Emit agent_retry event for unexpected errors too
                if event_callback is not None:
                    with contextlib.suppress(Exception):
                        event_callback(
                            "agent_retry",
                            {
                                "agent_name": agent.name,
                                "attempt": attempt,
                                "max_attempts": config.max_attempts,
                                "error": str(e),
                                "error_type": type(e).__name__,
                                "delay": delay,
                            },
                        )

                await asyncio.sleep(delay)

        # All retries exhausted
        raise ProviderError(
            f"SDK call failed after {config.max_attempts} attempts: {last_error}",
            suggestion=f"Check provider configuration and connectivity. Last error: {last_error}",
            status_code=last_error.status_code if isinstance(last_error, ProviderError) else None,
            is_retryable=False,
            failure_kind=failure_kind_of(last_error),
        ) from last_error

    @contextlib.contextmanager
    def _claim_keyed_slot(self, agent_name: str | None, slot: tuple[str, str]) -> Iterator[None]:
        """Hold a ``session_key`` slot, so its session has one user at a time.

        Two executions resuming one session would interleave turns in a single
        conversation, or disconnect it under each other. ``conductor validate``
        rejects the statically visible shapes, but not a keyed agent inside a
        concurrent ``type: workflow`` step, which shares this provider instance;
        the claim covers that.

        Raises:
            ProviderError: If another execution holds the same slot.
        """
        if slot in self._in_flight_keyed_slots:
            raise ProviderError(
                f"Agent '{agent_name}' declares session_key={slot[0]!r} under "
                f"working directory {slot[1]!r}, but another execution holding that key "
                f"is still running. Two executions cannot continue one Copilot session.",
                suggestion=(
                    "Give the concurrent executions distinct session_key values, run them "
                    "under different working_dir values, or serialise them. A sub-workflow "
                    "shares its parent's provider, so a keyed agent inside a 'type: "
                    "workflow' step counts as concurrent too."
                ),
                is_retryable=False,
            )
        self._in_flight_keyed_slots.add(slot)
        try:
            yield
        finally:
            self._in_flight_keyed_slots.discard(slot)

    def _session_cwd(self, agent: AgentDef) -> str:
        """Return the working directory an SDK session for ``agent`` runs in."""
        invocation = self._managed_invocation()
        return invocation.cwd if invocation is not None else agent.working_dir or os.getcwd()

    async def _execute_sdk_call(
        self,
        agent: AgentDef,
        rendered_prompt: str,
        context: dict[str, Any],
        tools: list[str] | None = None,
        interrupt_signal: asyncio.Event | None = None,
        event_callback: EventCallback | None = None,
        retry_config: RetryConfig | None = None,
        skill_directories: list[str] | None = None,
        custom_agents: list[dict[str, Any]] | None = None,
        extra_mcp_servers: dict[str, Any] | None = None,
        suppress_mcp_servers: bool = False,
    ) -> tuple[dict[str, Any], SDKResponse | None]:
        """Execute the actual SDK call or mock handler.

        Args:
            agent: Agent definition from workflow config.
            rendered_prompt: Jinja2-rendered user prompt.
            context: Accumulated workflow context.
            tools: List of tool names available to this agent.
            interrupt_signal: Optional event for mid-agent interrupt signaling.
            event_callback: Optional callback for streaming SDK events upstream.
            retry_config: Resolved per-agent retry config (used for parse recovery limit).
            skill_directories: Optional skill directories registered on the
                SDK session via ``session_kwargs["skill_directories"]`` so
                the Copilot agent can discover and load bundled skills
                natively (progressive disclosure via ``SKILL.md``
                frontmatter).
            custom_agents: Optional plugin subagent definitions registered
                on the SDK session via ``session_kwargs["custom_agents"]``
                so the model can dispatch to them by their
                ``<plugin>:<agent>`` name.
            extra_mcp_servers: Optional plugin MCP servers merged on top of
                the workflow's own for this session.

        Returns:
            Tuple of (content dict, SDKResponse with usage data or None for mock).

        Raises:
            ProviderError: If the SDK call fails.
        """
        if self._mock_handler is not None:
            # Mock handler for testing - no usage data available
            return self._mock_handler(agent, rendered_prompt, context), None

        # Use the real Copilot SDK
        if not COPILOT_SDK_AVAILABLE:
            raise ProviderError(
                "Copilot SDK (microsoft-copilot-sdk) is not installed",
                suggestion="Install with: pip install microsoft-copilot-sdk",
                is_retryable=False,
            )

        model = agent.model or self._default_model
        # Deterministic configuration error: refuse before starting a runtime.
        routing = self._routing_preference(model, agent)

        # Ensure client is started; lock serializes concurrent first calls
        await self._ensure_client_started()

        full_prompt = rendered_prompt

        # Build schema description for output schema (used in prompt and recovery)
        schema_for_prompt: dict[str, Any] | None = None
        output_schema = agent.effective_output_schema()
        if output_schema is not None:
            schema_for_prompt = self._build_prompt_schema(output_schema)
            schema_desc = json.dumps(schema_for_prompt, indent=2)
            full_prompt += (
                f"\n\n**IMPORTANT: You MUST respond with a JSON object matching this schema:**\n"
                f"```json\n{schema_desc}\n```\n"
                f"Return ONLY the JSON object, no other text."
            )

        # Set when the session could not be confirmed disconnected; such a
        # failure must never become a routable workflow transition.
        disconnect_unconfirmed = False
        try:
            # Resolve the session working directory: the engine resolves
            # ``agent.working_dir`` (Jinja render, absolutize, is_dir check)
            # before dispatching to the provider; ``None`` keeps the legacy
            # process-cwd behavior.
            resolved_cwd = self._session_cwd(agent)

            # Build session kwargs for the SDK.
            #
            # ``streaming=True`` is required: in non-streaming mode the model
            # must emit its entire turn (text + tool_use blocks + arguments)
            # under a single per-turn output budget. For agents that issue
            # large tool-call arguments (e.g., ``create`` with multi-KB
            # ``file_text``), that budget is exhausted mid-JSON and the CLI
            # silently executes the partial tool call (e.g. ``{"path": "..."}``
            # with ``file_text`` missing). The model sees the tool succeed
            # with no content, retries the same broken call, and loops until
            # the wall-clock session limit fires. The interactive ``copilot``
            # CLI defaults to streaming, which is why the same model + tool
            # combination works there but not via the SDK without this flag.
            session_kwargs: dict[str, Any] = {
                "model": model,
                "on_permission_request": self._default_permission_handler,
                "working_directory": resolved_cwd,
                "streaming": True,
            }
            # One allowlist for both the new-session and the resume path, so the
            # two cannot drift apart. ``None`` keeps the CLI's default catalog.
            allowlist = copilot_tool_allowlist(
                agent.tools, tools, {*(self._mcp_servers or {}), *(extra_mcp_servers or {})}
            )
            if allowlist is not None:
                session_kwargs["available_tools"] = list(allowlist)
            if agent.system_prompt:
                session_kwargs["system_message"] = {
                    "mode": "replace",
                    "content": agent.system_prompt,
                }

            # Note: Copilot SDK >=0.2.0 does not support temperature as a
            # session parameter. If a temperature was configured, log a warning
            # so the user knows it's being ignored (provider parity with Claude).
            if self._temperature is not None:
                logger.warning(
                    "Copilot SDK does not support 'temperature' as a session parameter; "
                    "ignoring configured value %.2f",
                    self._temperature,
                )

            # Add MCP servers if configured. Stdio/local servers get a
            # per-execution copy stamped with the resolved working directory;
            # the shared ``self._mcp_servers`` mapping is never mutated and
            # remote (http/sse) servers are left untouched.
            # Plugin-contributed servers merge on top for this call only:
            # ``plugins:`` is a per-agent field while providers are cached
            # per type, so they cannot live on ``self._mcp_servers``.
            # A synthetic, tool-free execution (OutputValidator's grader)
            # gets no MCP servers from either source.
            merged_servers = (
                {}
                if suppress_mcp_servers
                else self._merge_mcp_servers(resolved_cwd, extra_mcp_servers)
            )
            if merged_servers:
                session_kwargs["mcp_servers"] = merged_servers

            # Register skill directories so the SDK agent can discover
            # bundled skills (progressive disclosure via SKILL.md frontmatter).
            if skill_directories:
                session_kwargs["skill_directories"] = list(skill_directories)

            # Register plugin subagents. The SDK accepts the qualified
            # ``<plugin>:<agent>`` name verbatim, so a plugin's namespace
            # survives deconstruction and two plugins shipping a same-named
            # agent do not collide.
            if custom_agents:
                session_kwargs["custom_agents"] = [dict(spec) for spec in custom_agents]

            # Apply custom provider routing (Ollama / vLLM / Azure / etc.)
            # when runtime.provider opted into it.
            self._apply_provider_config(session_kwargs, model)

            # Forward a GitHub token in memory (create_session's github_token
            # param) so the session authenticates against Copilot's own
            # model routing when one was supplied (ACA sandbox auth, E9).
            self._apply_github_token(session_kwargs)

            # Forward large-output handling configuration to the SDK.
            session_kwargs["large_output"] = self._large_output_config()

            # Resolve reasoning effort: per-agent override wins over runtime default.
            # When set, validate against the model's advertised capabilities
            # before forwarding to the SDK.
            effort = resolve_reasoning_effort(agent, self._default_reasoning_effort)
            if effort is not None:
                await self._validate_reasoning_effort_for_model(model, effort)
                session_kwargs["reasoning_effort"] = effort
                logger.debug(
                    "Setting reasoning_effort=%s for agent %r (model=%s)",
                    effort,
                    agent.name,
                    model,
                )

            # Resolve context tier: per-agent override wins over runtime default.
            # Unlike reasoning effort (validated against the model's advertised
            # supported_reasoning_efforts first), the tier is forwarded as-is:
            # there is no advertised supported_context_tiers, so the SDK is the
            # sole authority and validates it at session creation.
            tier = resolve_context_tier(agent, self._default_context_tier)
            if tier is not None:
                session_kwargs["context_tier"] = tier
                logger.debug(
                    "Setting context_tier=%s for agent %r (model=%s)",
                    tier,
                    agent.name,
                    model,
                )

            # Native routing preference (Fusion / Auto tier). Omitted when
            # unset so the runtime default, or the tier persisted with a
            # resumed session, stays in effect.
            capi = routing.to_capi()
            if capi is not None:
                session_kwargs["capi"] = capi
                logger.debug("Setting capi=%s for agent %r (model=%s)", capi, agent.name, model)

            # Resume a checkpointed session only for the exact interrupted
            # invocation, consumed once and only with unchanged settings.
            # Keyed agents never take part: their session is chosen by
            # ``(session_key, cwd)`` alone, so the two paths cannot cross.
            keyed_slot = (
                (agent.session_key, resolved_cwd) if agent.session_key is not None else None
            )
            scope = current_invocation() if keyed_slot is None else None
            recovery_settings: dict[str, str | None] = {
                "cwd": resolved_cwd,
                "model": model,
                "reasoning_effort": effort,
                "context_tier": tier,
            }
            session: Any = None
            resume_sid: str | None = None
            if keyed_slot is not None:
                session = await self._resume_keyed_session(agent, keyed_slot, session_kwargs)
            else:
                resume_sid = self._take_resume_session(agent, scope, recovery_settings)
            if resume_sid is not None:
                if scope is not None:
                    self._recovery.track(
                        ResumeRecord("copilot", scope, resume_sid, recovery_settings)
                    )
                try:
                    # Re-send resolved options without relying on runtime persistence.
                    resume_kwargs = dict(session_kwargs)
                    if "byok_model_limits" in resume_kwargs:
                        resume_kwargs["byok_model_limits"] = dict(
                            resume_kwargs["byok_model_limits"]
                        )
                    if capi is not None:
                        resume_kwargs["capi"] = dict(capi)
                    session = await self._session_client().resume_session(
                        resume_sid, **_sdk_session_options(resume_kwargs)
                    )
                    logger.info(f"Resumed Copilot session {resume_sid} for agent '{agent.name}'")
                except Exception as exc:
                    if scope is not None:
                        self._recovery.complete(scope)
                    logger.warning(
                        f"Could not resume session {resume_sid} for agent "
                        f"'{agent.name}': {exc}. Falling back to new session."
                    )
                    session = None

            # Fall back to creating a new session
            if session is None:
                session = await self._session_client().create_session(
                    **_sdk_session_options(session_kwargs)
                )

            # Track session ID and resolved cwd for checkpoint persistence
            sid = getattr(session, "session_id", None)
            if sid is not None:
                self._check_managed_mutations()
                self._session_ids[agent.name] = sid
                self._session_cwds[agent.name] = resolved_cwd
                if keyed_slot is not None:
                    previous = self._keyed_entry(keyed_slot)
                    self._keyed_sessions[keyed_slot] = _KeyedSession(
                        sid,
                        _access_fingerprint(session_kwargs),
                        capi is not None or (previous is not None and previous.has_routing_tier),
                    )
                    if self._managed_invocation() is None:
                        self._attached_keyed_sessions[sid] = session
                if scope is not None:
                    # Recorded before the first send, so a call cancelled or
                    # failed from here on is still recoverable.
                    self._recovery.track(
                        ResumeRecord(
                            provider="copilot",
                            identity=scope,
                            session=sid,
                            settings=recovery_settings,
                        )
                    )

            # Capture verbose state before callback (contextvars don't propagate to sync callbacks)
            from conductor.cli.app import is_full, is_verbose

            verbose_enabled = is_verbose()
            full_enabled = is_full()

            # Resolve per-agent max_session_seconds override
            effective_max_session = (
                agent.max_session_seconds or self._idle_recovery_config.max_session_seconds
            )

            # Resolve per-agent max_agent_iterations override
            effective_max_iterations = (
                agent.max_agent_iterations
                if agent.max_agent_iterations is not None
                else self._default_max_agent_iterations
            )

            session_destroyed = False
            try:
                # Send initial prompt and get response
                sdk_response = await self._send_and_wait(
                    session,
                    full_prompt,
                    verbose_enabled,
                    full_enabled,
                    interrupt_signal=interrupt_signal,
                    event_callback=event_callback,
                    max_session_seconds=effective_max_session,
                    max_agent_iterations=effective_max_iterations,
                    agent_name=agent.name,
                    routing_preference=routing,
                )
                response_content = sdk_response.content

                # Handle mid-agent interrupt: return partial content
                # and keep session alive for follow-up
                if sdk_response.partial:
                    invocation = self._managed_invocation()
                    self._check_managed_mutations()
                    if invocation is None:
                        self._interrupted_session = session
                        session_destroyed = True  # Keep the legacy live session.
                    else:
                        resume_options = dict(session_kwargs)
                        resume_options.pop("model", None)
                        resume_options.pop("streaming", None)
                        # The runtime does not persist model budgets, so the
                        # continuation's resume must re-register its own copy.
                        if "byok_model_limits" in resume_options:
                            resume_options["byok_model_limits"] = dict(
                                resume_options["byok_model_limits"]
                            )
                        self._interrupted_session = _ManagedCopilotSession(
                            invocation.workspace.root,
                            invocation.workspace.incarnation,
                            session.session_id,
                            invocation.cwd,
                            resume_options,
                        )
                    partial_content: dict[str, Any]
                    try:
                        extracted = self._extract_json(response_content)
                    except (json.JSONDecodeError, ValueError):
                        extracted = None
                    # Partial output skips validation and has no recovery loop,
                    # so a non-object here would reach the engine as a scalar
                    # ``AgentOutput.content`` and fail downstream.
                    if isinstance(extracted, dict):
                        partial_content = extracted
                    else:
                        partial_content = {"result": response_content}
                    partial_usage = SDKResponse(
                        content=response_content,
                        input_tokens=sdk_response.input_tokens,
                        output_tokens=sdk_response.output_tokens,
                        cache_read_tokens=sdk_response.cache_read_tokens,
                        cache_write_tokens=sdk_response.cache_write_tokens,
                        last_call_input_tokens=sdk_response.last_call_input_tokens,
                        partial=True,
                        resolved_model=sdk_response.resolved_model,
                        models=sdk_response.models,
                        fusion=sdk_response.fusion or routing.is_fusion,
                    )
                    return partial_content, partial_usage

                # Track cumulative usage across potential recovery calls
                total_input_tokens = sdk_response.input_tokens
                total_output_tokens = sdk_response.output_tokens
                cache_read_tokens = sdk_response.cache_read_tokens
                cache_write_tokens = sdk_response.cache_write_tokens
                # The most recent single call's prompt size (context-window
                # measurement, issue #412), replaced (not accumulated) by
                # each recovery call below.
                last_call = sdk_response.last_call_input_tokens
                current_resolved_model = sdk_response.resolved_model
                # Recovery calls run in the same session, so their models and
                # Fusion evidence join the turn's attribution.
                models_seen = sdk_response.models
                fusion_seen = sdk_response.fusion or routing.is_fusion

                # If no output schema (or output_mode is raw), we're done
                if output_schema is None:
                    final_usage = SDKResponse(
                        content=response_content,
                        input_tokens=total_input_tokens,
                        output_tokens=total_output_tokens,
                        cache_read_tokens=cache_read_tokens,
                        cache_write_tokens=cache_write_tokens,
                        last_call_input_tokens=last_call,
                        resolved_model=current_resolved_model,
                        models=models_seen,
                        fusion=fusion_seen,
                    )
                    return {"result": response_content}, final_usage

                # Try to parse the response as JSON with recovery loop
                max_recovery = (retry_config or self._retry_config).max_parse_recovery_attempts
                last_failure: Exception | None = None

                for recovery_attempt in range(max_recovery + 1):  # +1 for initial attempt
                    try:
                        parsed_content = self._extract_json(response_content)
                        parsed_content = normalize_agent_output(parsed_content, output_schema)
                        validate_output(parsed_content, output_schema, warn_undeclared_keys=True)
                        final_usage = SDKResponse(
                            content=response_content,
                            input_tokens=total_input_tokens,
                            output_tokens=total_output_tokens,
                            cache_read_tokens=cache_read_tokens,
                            cache_write_tokens=cache_write_tokens,
                            last_call_input_tokens=last_call,
                            resolved_model=current_resolved_model,
                            models=models_seen,
                            fusion=fusion_seen,
                        )
                        return parsed_content, final_usage
                    except (json.JSONDecodeError, ValueError, ValidationError) as e:
                        last_failure = e
                        is_schema_failure = isinstance(e, ValidationError)

                        # If this was the last recovery attempt, break and raise
                        if recovery_attempt >= max_recovery:
                            break

                        # Rendered by ConsoleEventSubscriber under --verbose,
                        # so no separate console write here.
                        emit_parse_recovery_event(
                            event_callback,
                            attempt=recovery_attempt + 1,
                            max_attempts=max_recovery,
                            is_schema_failure=is_schema_failure,
                            error=str(e),
                        )

                        # Build recovery prompt and send to same session
                        recovery_prompt = build_parse_recovery_prompt(
                            parse_error=str(e),
                            original_response=response_content,
                            schema=schema_for_prompt,  # type: ignore[arg-type]
                            is_schema_failure=is_schema_failure,
                        )

                        # Send recovery prompt and get new response
                        recovery_response = await self._send_and_wait(
                            session,
                            recovery_prompt,
                            verbose_enabled,
                            full_enabled,
                            agent_name=agent.name,
                            event_callback=event_callback,
                            routing_preference=routing,
                        )
                        response_content = recovery_response.content

                        # Accumulate usage from recovery calls (all four
                        # billing counters follow one rule).
                        if recovery_response.input_tokens is not None:
                            total_input_tokens = (
                                total_input_tokens or 0
                            ) + recovery_response.input_tokens
                        if recovery_response.output_tokens is not None:
                            total_output_tokens = (
                                total_output_tokens or 0
                            ) + recovery_response.output_tokens
                        if recovery_response.cache_read_tokens is not None:
                            cache_read_tokens = (
                                cache_read_tokens or 0
                            ) + recovery_response.cache_read_tokens
                        if recovery_response.cache_write_tokens is not None:
                            cache_write_tokens = (
                                cache_write_tokens or 0
                            ) + recovery_response.cache_write_tokens
                        # The recovery call is now the most recent call, so
                        # its prompt size replaces (not accumulates) the
                        # context-window figure.
                        if recovery_response.last_call_input_tokens is not None:
                            last_call = recovery_response.last_call_input_tokens
                        # Keep the latest resolved model (recovery uses the same session/model)
                        if recovery_response.resolved_model:
                            current_resolved_model = recovery_response.resolved_model
                        models_seen = _merge_models(models_seen, recovery_response.models)
                        fusion_seen = fusion_seen or recovery_response.fusion

                # All recovery attempts exhausted. A schema-shape failure keeps
                # its own error: it names the offending field and type, which a
                # generic parse error would discard.
                expected_fields = list(output_schema.keys())
                if isinstance(last_failure, ValidationError):
                    logger.error(
                        "Agent '%s': parse recovery exhausted after %d attempts "
                        "(schema failure). Expected fields: %s. Response started with: %s",
                        agent.name,
                        max_recovery,
                        expected_fields,
                        response_content[:500],
                    )
                    raise classify_failure(last_failure, "schema_error")

                raise ProviderError(
                    f"Failed to parse structured output from agent response: {last_failure}",
                    suggestion=(
                        f"Agent was expected to return JSON with fields: {expected_fields}. "
                        f"Response started with: {response_content[:500]}... "
                        "Tip: if this agent produces large or free-form output, "
                        "add 'output_mode: raw' to skip JSON extraction."
                    ),
                    is_retryable=False,
                    failure_kind="parse_error",
                )

            finally:
                # Disconnect session unless it was kept alive for follow-up
                if not session_destroyed:
                    if (invocation := self._managed_invocation()) is not None:
                        invocation.begin_teardown()
                    try:
                        await self._disconnect_session(session)
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:
                        disconnect_unconfirmed = True
                        if invocation is not None:
                            logger.warning(
                                "Failed to disconnect managed Copilot session during cleanup: %s",
                                invocation.workspace.process_scopes.scrub(
                                    "".join(traceback.format_exception(error))
                                ),
                            )
                        else:
                            logger.warning(
                                "Failed to disconnect Copilot session for agent '%s' during "
                                "cleanup; continuing.",
                                agent.name,
                                exc_info=True,
                            )

        except Exception as e:
            if disconnect_unconfirmed:
                suppress_failure_routing(e)
                e._copilot_disconnect_unconfirmed = True
                raise
            if isinstance(e, ProviderError):
                if e.is_retryable and self._runtime_is_dead():
                    raise self._runtime_unavailable_error(e) from e
                raise
            if isinstance(e, ValidationError):
                # Configuration and exhausted schema recovery cannot improve on retry.
                raise
            if isinstance(e, (BrokenPipeError, ConnectionResetError)) or _is_broken_pipe_error(e):
                raise self._runtime_unavailable_error(e) from e
            raise ProviderError(
                f"Copilot SDK call failed: {e}",
                suggestion="Check that copilot CLI is installed and authenticated",
                is_retryable=True,
            ) from e

    @staticmethod
    def _session_error(data: Any, *, label: str, retryable: bool) -> ProviderError:
        """Preserve the SDK error identifiers without guessing a server delay."""
        message = getattr(data, "message", str(data))
        raw_status = getattr(data, "status_code", None)
        status = raw_status if type(raw_status) is int else None
        details = [] if status is None else [f"HTTP {status}"]
        for field in ("error_code", "provider_error_code"):
            code = getattr(data, field, None)
            if isinstance(code, str) and code:
                details.append(f"{field}={code}")
        suffix = f" ({', '.join(details)})" if details else ""
        return ProviderError(
            f"{label}{suffix}: {message}",
            status_code=status,
            suggestion="Check the provider's rate limit before trying again."
            if status == 429
            else None,
            is_retryable=retryable,
            failure_kind=("timeout" if status == 408 else "provider_error")
            if status is not None and 400 <= status <= 599
            else None,
        )

    async def _send_and_wait(
        self,
        session: Any,
        prompt: str,
        verbose_enabled: bool,
        full_enabled: bool,
        interrupt_signal: asyncio.Event | None = None,
        event_callback: EventCallback | None = None,
        max_session_seconds: float | None = None,
        max_agent_iterations: int | None = None,
        agent_name: str | None = None,
        routing_preference: RoutingPreference | None = None,
    ) -> SDKResponse:
        """Send a prompt to the session and wait for response.

        Args:
            session: The Copilot SDK session.
            prompt: The prompt to send.
            verbose_enabled: Whether verbose logging is enabled.
            full_enabled: Whether full logging mode is enabled.
            interrupt_signal: Optional event for mid-agent interrupt signaling.
                When set, the method will attempt to abort the session and
                return partial content with ``partial=True``.
            event_callback: Optional callback for streaming SDK events upstream.
            max_session_seconds: Per-agent wall-clock session limit override.
                If None, uses the provider-level IdleRecoveryConfig default.
            max_agent_iterations: Maximum tool-use iterations for this session.
                None means no iteration limit.
            agent_name: Optional agent identifier (e.g., ``"processor[item_a]"``)
                used to tag verbose log output so concurrent parallel/for-each
                iterations can be distinguished. When ``None``, no tag is
                emitted. The Copilot provider's ``_execute_sdk_call`` always
                passes ``agent.name`` here, so sequential agents are also
                tagged with their plain name.
            routing_preference: Explicitly requested tier, if any.

        Returns:
            SDKResponse with content and usage data. Usage is summed across
            every ``assistant.usage`` event seen for the turn's API calls
            (issue #412); ``last_call_input_tokens`` is the final call's
            prompt size, a point-in-time context measurement. If interrupted,
            ``SDKResponse.partial`` will be True.

        Raises:
            ProviderError: If an error occurs during the SDK call or session gets stuck.
        """
        response_content = ""
        done = asyncio.Event()
        session_error: ProviderError | None = None
        routing_error: str | None = None
        routing_confirmation: bool | None = None

        # Mutable container for last activity: [event_type, tool_call, timestamp]
        # Using a list so the nested callback can mutate it
        last_activity_ref: list[Any] = [None, None, time.monotonic()]

        # Mutable container for accumulated usage data (billing totals):
        # [input_tokens, output_tokens, cache_read, cache_write]
        usage_ref: list[int | None] = [None, None, None, None]

        # Mutable container for the most recent single call's prompt size
        # (context-window measurement, issue #412), distinct from the
        # accumulated usage_ref[0].
        last_call_ref: list[int | None] = [None]

        # api_call_id values already folded into usage_ref, so a repeated
        # event for the same call isn't double-counted.
        seen_call_ids: set[str] = set()

        # Mutable container for the resolved model name (from assistant.usage event)
        resolved_model_ref: list[str | None] = [None]

        # Every distinct model named by assistant.usage, so a turn whose calls
        # went to several models is never priced as the last one alone.
        models_seen: list[str] = []

        # Copilot Fusion evidence: [any fusion event seen, aggregate usage
        # from session.fusion_completed as (input, output, cache_read,
        # cache_write)]. The aggregate is only a fallback for a turn that
        # produced no assistant.usage events; it is never added to them, as
        # it covers the same calls.
        fusion_ref: list[Any] = [False, None]

        # Mutable container for tool iteration counting
        tool_iteration_ref: list[int] = [0]

        # In-flight tool calls, keyed by tool_call_id (falling back to the
        # tool name when no id is available). A non-empty dict here means a
        # tool is genuinely still running, not that the session is stuck
        # (#488) — see IdleRecoveryConfig.idle_timeout_seconds docstring for
        # why a stale clock isn't reliable here.
        active_tools: dict[str, str] = {}
        invocation = self._managed_invocation()

        def on_event(event: Any) -> None:
            nonlocal response_content, session_error, routing_error, routing_confirmation
            if (
                invocation is not None
                and not invocation.workspace.process_scopes.owners.mutations_allowed(
                    invocation.invocation_id
                )
            ):
                return
            event_type = event.type.value if hasattr(event.type, "value") else str(event.type)

            # Log every SDK event for debugging stalls (visible via --log-file)
            if logger.isEnabledFor(logging.DEBUG):
                tool_info = ""
                if (
                    event_type == "tool.execution_start"
                    and hasattr(event, "data")
                    and event.data is not None
                ):
                    tn = getattr(event.data, "tool_name", None) or getattr(event.data, "name", "?")
                    tool_info = f" tool={tn}"
                agent_info = f" agent={agent_name}" if agent_name else ""
                logger.debug("sdk_event:%s %s%s", agent_info, event_type, tool_info)

            # Only update the idle clock for events that indicate real agent
            # work. Bookkeeping/lifecycle events are excluded via the
            # module-level _IDLE_IGNORED_EVENTS constant.
            if event_type not in _IDLE_IGNORED_EVENTS:
                last_activity_ref[0] = event_type
                last_activity_ref[2] = time.monotonic()

            if event_type == "assistant.message":
                response_content = event.data.content
            elif event_type == "session.auto_tier_switch_failed":
                routing_error = self._routing_rejection_message(event)
                if routing_preference:
                    done.set()
            elif event_type in ("session.start", "session.resume", "session.model_change"):
                model_field = (
                    "new_model" if event_type == "session.model_change" else "selected_model"
                )
                selected_model = getattr(event.data, model_field, None)
                if isinstance(selected_model, str):
                    if is_composite_selector(selected_model):
                        routing_confirmation = True
                    elif selected_model.strip().lower() == "auto" and routing_preference:
                        auto_tier = getattr(event.data, "auto_tier", None)
                        auto_tier = getattr(auto_tier, "value", auto_tier)
                        if auto_tier is not None and auto_tier == routing_preference.auto_tier:
                            routing_confirmation = False
            elif event_type == "assistant.usage":
                # Capture token usage from the assistant.usage event. One
                # event is emitted per API call, so accumulate across calls
                # for billing (issue #412) rather than overwriting — a
                # multi-turn tool-calling agent otherwise bills only its
                # final call. A repeated event for the same call (matched by
                # api_call_id, falling back to provider_call_id then
                # service_request_id when the SDK omits it) is skipped so
                # it isn't double-counted. All three id fields are optional
                # per the SDK schema; if none are present, dedup cannot be
                # applied and the event is treated as a new call.
                call_id = (
                    getattr(event.data, "api_call_id", None)
                    or getattr(event.data, "provider_call_id", None)
                    or getattr(event.data, "service_request_id", None)
                )
                already_seen = isinstance(call_id, str) and call_id and call_id in seen_call_ids
                if isinstance(call_id, str) and call_id:
                    seen_call_ids.add(call_id)
                input_tokens = getattr(event.data, "input_tokens", None)
                output_tokens = getattr(event.data, "output_tokens", None)
                cache_read = getattr(event.data, "cache_read_tokens", None)
                cache_write = getattr(event.data, "cache_write_tokens", None)
                # Convert floats to ints if needed (SDK sometimes returns floats)
                if not already_seen:
                    if input_tokens is not None:
                        usage_ref[0] = (usage_ref[0] or 0) + int(input_tokens)
                    if output_tokens is not None:
                        usage_ref[1] = (usage_ref[1] or 0) + int(output_tokens)
                    if cache_read is not None:
                        usage_ref[2] = (usage_ref[2] or 0) + int(cache_read)
                    if cache_write is not None:
                        usage_ref[3] = (usage_ref[3] or 0) + int(cache_write)
                    if input_tokens is not None:
                        # The most recent single call's prompt size — a
                        # point-in-time context measurement, unlike the
                        # accumulated usage_ref[0] used for billing.
                        last_call_ref[0] = int(input_tokens)
                # Capture the actual model resolved by the SDK (e.g., when model="auto")
                sdk_model = getattr(event.data, "model", None)
                if sdk_model:
                    resolved_model_ref[0] = sdk_model
                    if isinstance(sdk_model, str) and sdk_model not in models_seen:
                        models_seen.append(sdk_model)
            elif isinstance(event_type, str) and event_type.startswith(
                ("session.fusion_", "assistant.fusion_")
            ):
                fusion_ref[0] = True
                self._note_fusion_event(event_type, event, agent_name, fusion_ref, event_callback)
            elif event_type == "session.idle":
                done.set()
            elif event_type == "error" or event_type == "session.error":
                session_error = self._session_error(
                    event.data, label="Copilot SDK error", retryable=True
                )
                done.set()
            elif event_type == "tool.execution_start":
                # Track which tool is executing for better recovery context
                tool_name = getattr(event.data, "tool_name", None) or getattr(
                    event.data, "name", "unknown"
                )
                last_activity_ref[1] = tool_name
                # Count tool-use iterations
                tool_iteration_ref[0] += 1
                # Record the in-flight call so idle detection can tell "the
                # tool is still running" from "the session is stuck" (#488).
                # tool_call_id is a required field on real SDK events, but
                # tests exercise this with Mock objects where getattr always
                # succeeds without returning a string — guard with isinstance
                # rather than trusting the attribute is present and usable.
                tool_call_id = getattr(event.data, "tool_call_id", None)
                key = tool_call_id if isinstance(tool_call_id, str) else str(tool_name)
                active_tools[key] = str(tool_name)
            elif event_type == "tool.execution_complete":
                tool_call_id = getattr(event.data, "tool_call_id", None)
                key = tool_call_id if isinstance(tool_call_id, str) else None
                if key is not None and key in active_tools:
                    active_tools.pop(key, None)
                elif isinstance(tool_call_id, str):
                    # Unrecognized tool_call_id (duplicate or unmatched
                    # completion event — this SDK re-delivers events, see
                    # seen_call_ids above). Do NOT guess which in-flight
                    # entry to evict: popping the wrong one would re-arm the
                    # idle watchdog while a different tool is still running,
                    # reproducing #488. Leaving a stale entry is safe because
                    # max_session_seconds backstops it.
                    logger.debug(
                        "tool.execution_complete for untracked tool_call_id %r — "
                        "ignoring; in-flight: %s",
                        tool_call_id,
                        sorted(active_tools),
                    )
                last_activity_ref[1] = next(iter(active_tools.values()), None)

            # Forward structured events upstream via event_callback
            if event_callback is not None:
                self._forward_event(event_type, event, event_callback)

            # Verbose logging for intermediate progress
            if verbose_enabled:
                self._log_event_verbose(event_type, event, full_enabled, agent_name=agent_name)

        session.on(on_event)

        # Signal that we're about to call the SDK — this marks the start
        # of the "dead zone" where we're waiting for the model's response
        if event_callback is not None:
            event_callback("agent_turn_start", {"turn": "awaiting_model"})

        await session.send(prompt)

        # If interrupt_signal is provided, race between done and interrupt,
        # while also running idle detection. If no interrupt_signal, just
        # run idle detection alone.
        was_interrupted = await self._wait_with_idle_detection(
            done,
            session,
            verbose_enabled,
            full_enabled,
            last_activity_ref,
            max_session_seconds=max_session_seconds,
            tool_iteration_ref=tool_iteration_ref,
            max_agent_iterations=max_agent_iterations,
            interrupt_signal=interrupt_signal,
            agent_name=agent_name,
            active_tools_ref=active_tools,
        )
        if routing_error is not None and routing_preference:
            raise ProviderError(routing_error, is_retryable=False)
        sid = getattr(session, "session_id", None)
        if isinstance(sid, str) and routing_error is None and routing_preference:
            self._check_managed_mutations()
            if routing_preference.is_fusion or routing_confirmation is True:
                self._fusion_session_ids.add(sid)
            elif routing_confirmation is False:
                self._fusion_session_ids.discard(sid)
        fusion_ref[0] = fusion_ref[0] or sid in self._fusion_session_ids
        aggregate = fusion_ref[1]
        if aggregate is not None and all(value is None for value in usage_ref):
            usage_ref[:] = list(aggregate)

        if was_interrupted:
            # Return partial content even if the SDK also reported an error.
            return SDKResponse(
                content=response_content,
                input_tokens=usage_ref[0],
                output_tokens=usage_ref[1],
                cache_read_tokens=usage_ref[2],
                cache_write_tokens=usage_ref[3],
                last_call_input_tokens=last_call_ref[0],
                partial=True,
                resolved_model=resolved_model_ref[0],
                models=tuple(models_seen),
                fusion=bool(fusion_ref[0]),
            )

        if session_error is not None:
            raise session_error

        return SDKResponse(
            content=response_content,
            input_tokens=usage_ref[0],
            output_tokens=usage_ref[1],
            cache_read_tokens=usage_ref[2],
            cache_write_tokens=usage_ref[3],
            last_call_input_tokens=last_call_ref[0],
            resolved_model=resolved_model_ref[0],
            models=tuple(models_seen),
            fusion=bool(fusion_ref[0]),
        )

    @staticmethod
    def _routing_rejection_message(event: Any) -> str:
        data = getattr(event, "data", None)
        values = [
            getattr(data, name, None)
            for name in ("reason", "requested_auto_tier", "effective_auto_tier")
        ]
        reason, requested, effective = [getattr(value, "value", value) for value in values]
        return (
            f"Copilot routing preference rejected: {reason}; "
            f"requested_auto_tier={requested!r}, effective_auto_tier={effective!r}"
        )

    @staticmethod
    def _note_fusion_event(
        event_type: str,
        event: Any,
        agent_name: str | None,
        fusion_ref: list[Any],
        event_callback: EventCallback | None = None,
    ) -> None:
        """Record fallback aggregate usage and warn about degraded Fusion routing."""
        data = getattr(event, "data", None)
        label = f"agent '{agent_name}'" if agent_name else "a Copilot session"
        message = None
        reason = None
        fallback = None
        if event_type == "session.fusion_completed":
            counts = [
                getattr(data, name, None)
                for name in ("input_tokens", "output_tokens", "cached_tokens", "cache_write_tokens")
            ]
            if any(isinstance(value, int | float) for value in counts):
                fusion_ref[1] = tuple(
                    int(value) if isinstance(value, int | float) else None for value in counts
                )
            reason = getattr(data, "degraded_reason", None)
            if isinstance(reason, str) and reason:
                message = f"Copilot Fusion turn for {label} completed degraded: {reason}"
        elif event_type == "session.fusion_route_failed":
            reason = getattr(data, "reason", None)
            fallback = getattr(data, "fallback_model", None)
            reason = reason if isinstance(reason, str) and reason else "no reason given"
            fallback = fallback if isinstance(fallback, str) and fallback else "another model"
            message = (
                f"Copilot Fusion routing failed for {label} ({reason}); "
                f"the runtime fell back to {fallback}"
            )
        if message is not None:
            logger.warning("%s", message)
            if event_callback is not None:
                try:
                    event_callback(
                        "agent_routing_warning",
                        {
                            "agent_name": agent_name,
                            "message": message,
                            "reason": reason,
                            "fallback_model": fallback,
                            "source_event": event_type,
                        },
                    )
                except Exception:
                    logger.warning("Could not deliver Copilot routing warning", exc_info=True)

    async def _abort_session(self, session: Any, done: asyncio.Event) -> None:
        """Attempt to abort a Copilot SDK session.

        Tries ``session.abort()`` first, then falls back to a raw RPC
        call. After aborting, waits up to 5 seconds for a post-abort
        event (session.idle or error).

        Args:
            session: The Copilot SDK session to abort.
            done: Event that signals session completion (may be set by
                post-abort events).
        """
        # Skip abort if previously determined to be unsupported
        if self._abort_supported is False:
            logger.debug("Skipping abort — previously detected as unsupported")
            return

        abort_called = False

        # Try method-based abort first
        if hasattr(session, "abort") and callable(session.abort):
            try:
                await session.abort()
                abort_called = True
                logger.debug("Session aborted via session.abort()")
            except Exception as exc:
                logger.warning(f"session.abort() failed: {exc}")

        # Fallback to raw RPC if abort method not available or failed
        if not abort_called and hasattr(session, "rpc"):
            try:
                await session.rpc("session/abort", {})
                abort_called = True
                logger.debug("Session aborted via raw RPC")
            except Exception as exc:
                logger.warning(f"RPC abort failed: {exc}")

        if not abort_called:
            logger.warning("Could not abort session — abort capability not available")
            self._abort_supported = False
            return

        self._abort_supported = True

        # Wait briefly for post-abort event (idle or error)
        try:
            await asyncio.wait_for(done.wait(), timeout=5.0)
        except TimeoutError:
            logger.debug("Post-abort wait timed out after 5s")

    async def send_followup(
        self,
        session: Any,
        guidance: str,
        agent_name: str | None = None,
        agent_model: str | None = None,
        *,
        managed_workspace: ManagedWorkspaceContext | None = None,
        event_callback: EventCallback | None = None,
    ) -> AgentOutput:
        """Send follow-up guidance to an interrupted session.

        After a mid-agent interrupt, the session is kept alive so that
        the user's guidance can be sent as a follow-up message. This
        method sends the guidance, waits for the response, and then
        disconnects the session.

        Args:
            session: The Copilot SDK session handle (kept alive after interrupt).
            guidance: User-provided guidance text to send as follow-up.
            agent_name: Optional agent identifier forwarded to verbose log
                output for this follow-up turn. Defaults to ``None``. Today
                interrupts only fire on sequential agents (for-each iterations
                do not forward ``interrupt_signal`` to the executor), so the
                tag, when supplied, is the unqualified agent name.
            agent_model: Optional configured model for the interrupted agent,
                used when the follow-up response does not report a resolved model.
            managed_workspace: Required for a managed interrupted session; resumes
                its disk SID in a fresh owned runtime with the original cwd.
            event_callback: Optional callback that receives a model mismatch
                warning for the follow-up response.

        Returns:
            AgentOutput with the follow-up response content.

        Raises:
            ProviderError: If another execution holds the session's
                ``session_key`` slot.
        """
        session_id = getattr(session, "session_id", None)
        slot = next(
            (
                slot
                for slot, entry in self._keyed_sessions.items()
                if entry.session_id == session_id
            ),
            None,
        )
        claim = (
            self._claim_keyed_slot(agent_name, slot)
            if slot is not None
            else contextlib.nullcontext()
        )
        with claim:
            return await self._send_claimed_followup(
                session,
                guidance,
                agent_name,
                agent_model,
                managed_workspace=managed_workspace,
                event_callback=event_callback,
            )

    async def _send_claimed_followup(
        self,
        session: Any,
        guidance: str,
        agent_name: str | None,
        agent_model: str | None,
        *,
        managed_workspace: ManagedWorkspaceContext | None = None,
        event_callback: EventCallback | None = None,
        routing_preference: RoutingPreference | None = None,
    ) -> AgentOutput:
        """Send the follow-up of :meth:`send_followup`, which holds the slot.

        ``routing_preference`` is the retained tier a managed resume reapplies.
        """
        if managed_workspace is not None:
            if not isinstance(session, _ManagedCopilotSession) or (
                session.root != managed_workspace.root
                or session.incarnation != managed_workspace.incarnation
            ):
                raise ProviderError(
                    "Managed Copilot continuation identity mismatch", is_retryable=False
                )

            async def resume() -> AgentOutput:
                resumed = await self._session_client().resume_session(
                    session.session_id, **_sdk_session_options(session.resume_kwargs)
                )
                return await self._send_claimed_followup(
                    resumed,
                    guidance,
                    agent_name,
                    agent_model,
                    event_callback=event_callback,
                    routing_preference=RoutingPreference(
                        **(session.resume_kwargs.get("capi") or {})
                    ),
                )

            return await self._managed_call(managed_workspace, session.cwd, resume)
        if isinstance(session, _ManagedCopilotSession):
            raise ProviderError(
                "Managed Copilot continuation requires its workspace", is_retryable=False
            )
        from conductor.cli.app import is_full, is_verbose

        verbose_enabled = is_verbose()
        full_enabled = is_full()

        try:
            sdk_response = await self._send_and_wait(
                session,
                guidance,
                verbose_enabled,
                full_enabled,
                agent_name=agent_name,
                routing_preference=routing_preference,
            )
            if getattr(session, "session_id", None) in self._fusion_session_ids:
                sdk_response = dataclasses.replace(sdk_response, fusion=True)

            self._report_model_mismatch(agent_name, agent_model, sdk_response, event_callback)

            try:
                extracted = self._extract_json(sdk_response.content)
            except (json.JSONDecodeError, ValueError):
                extracted = None
            # As with partial output, nothing validates a follow-up, so a
            # non-object must not reach the engine as ``AgentOutput.content``.
            content: dict[str, Any] = (
                extracted if isinstance(extracted, dict) else {"result": sdk_response.content}
            )

            tokens_used = None
            if sdk_response.input_tokens is not None and sdk_response.output_tokens is not None:
                tokens_used = sdk_response.input_tokens + sdk_response.output_tokens

            return AgentOutput(
                content=content,
                raw_response=sdk_response.content,
                tokens_used=tokens_used,
                input_tokens=sdk_response.input_tokens,
                output_tokens=sdk_response.output_tokens,
                cache_read_tokens=sdk_response.cache_read_tokens,
                cache_write_tokens=sdk_response.cache_write_tokens,
                last_call_input_tokens=sdk_response.last_call_input_tokens,
                model=self._attributed_model(agent_model, sdk_response),
            )
        finally:
            if (invocation := self._managed_invocation()) is not None:
                invocation.begin_teardown()
            await self._disconnect_session(session)

    def _extract_json(self, content: str) -> dict[str, Any]:
        """Extract JSON from response content.

        Handles responses that may have markdown code blocks or extra text.

        Args:
            content: The response content string.

        Returns:
            Parsed JSON as dict.

        Raises:
            ValueError: If no valid JSON found.
        """
        import re

        text = re.sub(
            r"^(?:\s*<think>.*?</think>\s*)+",
            "",
            content.strip(),
            flags=re.DOTALL | re.IGNORECASE,
        )

        # Try direct parse first
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

        # Two-stage strategy (kept in parity with executor.output.parse_json_output):
        # 1. Non-greedy findall + try-parse each candidate. First valid JSON
        #    wins. Handles multiple fenced blocks in one response (e.g. an
        #    initial answer followed by a revised answer).
        # 2. Greedy single capture as fallback. Handles literal ``` inside a
        #    JSON string field, which breaks non-greedy matching at the inner
        #    fence but is recovered by closing at the LAST fence.
        candidates = re.findall(r"```(?:json)?\s*\n?(.*?)\n?```", text, re.DOTALL)
        for candidate in candidates:
            try:
                return json.loads(candidate.strip())
            except json.JSONDecodeError:
                continue
        json_match = re.search(r"```(?:json)?\s*\n?(.*)\n?```", text, re.DOTALL)
        if json_match:
            try:
                return json.loads(json_match.group(1).strip())
            except json.JSONDecodeError:
                pass

        try:
            return scan_json_payload(text)
        except json.JSONDecodeError as e:
            raise ValueError(f"Could not extract JSON from response: {content[:500]}...") from e

    def _build_prompt_schema(
        self, schema: dict[str, OutputField], depth: int = 0
    ) -> dict[str, Any]:
        """Build a prompt-facing schema description from OutputField definitions."""
        try:
            return build_prompt_schema_properties(
                schema,
                depth=depth,
                max_depth=self._max_schema_depth,
            )
        except SchemaDepthError as exc:
            raise ValidationError(
                f"Schema nesting depth exceeds maximum of {self._max_schema_depth} levels",
                suggestion="Simplify your output schema to reduce nesting depth",
            ) from exc

    def _log_event_verbose(
        self,
        event_type: str,
        event: Any,
        full_mode: bool,
        agent_name: str | None = None,
    ) -> None:
        """Log SDK events in verbose mode for progress visibility.

        Note: Caller must check is_verbose() before calling - contextvars
        don't propagate to sync callbacks from the SDK.

        Args:
            event_type: The event type string.
            event: The event object.
            full_mode: If True, show full details (args, results, reasoning).
            agent_name: Optional agent identifier (e.g.,
                ``"processor[item_a]"``). When set, every rendered line is
                tagged with ``[agent_name]`` between the tree prefix and the
                event icon so concurrent parallel/for-each iterations can be
                distinguished in interleaved logs.
        """
        from rich.text import Text

        from conductor.cli.run import _file_console
        from conductor.console import make_console

        console = make_console(stderr=True, highlight=False)

        def _print(renderable: Any) -> None:
            console.print(renderable)
            if _file_console is not None:
                _file_console.print(renderable)

        def _append_tag(text: Text) -> None:
            """Append the optional [agent_name] tag to a Rich Text line."""
            if agent_name:
                text.append(f"[{agent_name}] ", style="magenta")

        # Log interesting events with Rich styling
        if event_type == "tool.execution_start":
            tool_name = (
                getattr(event.data, "tool_name", None)
                or getattr(event.data, "name", None)
                or "unknown"
            )

            text = Text()
            text.append("    ├─ ", style="dim")
            _append_tag(text)
            text.append("🔧 ", style="")
            text.append(str(tool_name), style="cyan bold")
            _print(text)

            # In full mode, try to show arguments
            if full_mode:
                args = getattr(event.data, "arguments", None) or getattr(event.data, "args", None)
                if args:
                    args_preview = format_tool_arguments(args, max_length=200) or ""
                    arg_text = Text()
                    arg_text.append("    │     ", style="dim")
                    _append_tag(arg_text)
                    arg_text.append("args: ", style="dim italic")
                    arg_text.append(args_preview, style="dim")
                    _print(arg_text)

        elif event_type == "tool.execution_complete":
            # tool.execution_complete may not have tool name, just acknowledge completion
            tool_name = getattr(event.data, "tool_name", None) or getattr(event.data, "name", None)
            if tool_name:
                text = Text()
                text.append("    │  ", style="dim")
                _append_tag(text)
                text.append("✓ ", style="green")
                text.append(str(tool_name), style="dim")
                _print(text)

            # In full mode, try to show result preview
            if full_mode:
                result = getattr(event.data, "result", None) or getattr(event.data, "output", None)
                if result:
                    result_preview = extract_tool_result_text(result, max_length=200) or ""
                    result_text = Text()
                    result_text.append("    │     ", style="dim")
                    _append_tag(result_text)
                    result_text.append("result: ", style="dim italic")
                    result_text.append(result_preview, style="dim")
                    _print(result_text)

        elif event_type == "assistant.reasoning":
            # Only show reasoning in full mode
            if full_mode:
                reasoning = getattr(event.data, "content", "")
                if reasoning:
                    # Truncate long reasoning for readability
                    if len(reasoning) > 150:
                        display_reasoning = reasoning[:150] + "..."
                    else:
                        display_reasoning = reasoning
                    text = Text()
                    text.append("    │  ", style="dim")
                    _append_tag(text)
                    text.append("💭 ", style="")
                    text.append(display_reasoning.replace("\n", " "), style="italic dim")
                    _print(text)

        elif event_type == "subagent.started":
            subagent_name = getattr(event.data, "name", None) or "unknown"
            text = Text()
            text.append("    ├─ ", style="dim")
            _append_tag(text)
            text.append("🤖 ", style="")
            text.append("Sub-agent: ", style="dim")
            text.append(str(subagent_name), style="magenta bold")
            _print(text)

        elif event_type == "subagent.completed":
            subagent_name = getattr(event.data, "name", None) or "unknown"
            text = Text()
            text.append("    │  ", style="dim")
            _append_tag(text)
            text.append("✓ ", style="green")
            text.append(f"Sub-agent done: {subagent_name}", style="dim")
            _print(text)

        elif event_type == "assistant.turn_start":
            # Only show processing indicator in full mode
            if full_mode:
                turn = getattr(event.data, "turn_id", None)
                turn_info = f" (turn {turn})" if turn else ""
                text = Text()
                text.append("    │  ", style="dim")
                _append_tag(text)
                text.append("⏳ ", style="yellow")
                text.append(f"Processing{turn_info}...", style="dim italic")
                _print(text)

    @staticmethod
    def _forward_event(event_type: str, event: Any, callback: EventCallback) -> None:
        """Forward an SDK event to an upstream callback as a structured dict.

        Maps SDK event types to Conductor streaming event types and extracts
        relevant data from each event.

        Args:
            event_type: The raw SDK event type string.
            event: The SDK event object.
            callback: The upstream callback to invoke with (event_type, data).
        """
        try:
            if event_type == "assistant.reasoning":
                content = getattr(event.data, "content", "")
                if content:
                    callback("agent_reasoning", {"content": content})

            elif event_type == "tool.execution_start":
                tool_name = (
                    getattr(event.data, "tool_name", None)
                    or getattr(event.data, "name", None)
                    or "unknown"
                )
                arguments = getattr(event.data, "arguments", None) or getattr(
                    event.data, "args", None
                )
                callback(
                    "agent_tool_start",
                    {
                        "tool_name": str(tool_name),
                        "arguments": format_tool_arguments(arguments),
                    },
                )

            elif event_type == "tool.execution_complete":
                tool_name = getattr(event.data, "tool_name", None) or getattr(
                    event.data, "name", None
                )
                result = getattr(event.data, "result", None) or getattr(event.data, "output", None)
                callback(
                    "agent_tool_complete",
                    {
                        "tool_name": str(tool_name) if tool_name else None,
                        "result": extract_tool_result_text(result),
                    },
                )

            elif event_type == "assistant.turn_start":
                turn = getattr(event.data, "turn_id", None)
                callback("agent_turn_start", {"turn": turn})

            elif event_type == "assistant.message":
                content = getattr(event.data, "content", "")
                if content:
                    callback("agent_message", {"content": content})

        except Exception:
            # Never let callback errors break the SDK event loop
            logger.debug("Error forwarding event %s to callback", event_type, exc_info=True)

    def _build_recovery_prompt(
        self,
        last_event_type: str | None,
        last_tool_call: str | None,
    ) -> str:
        """Build a recovery prompt based on last activity.

        Args:
            last_event_type: The type of the last event received.
            last_tool_call: The name of the last tool that was executing.

        Returns:
            A formatted recovery prompt to send to the stuck session.
        """
        if last_tool_call:
            last_activity = f"executing tool '{last_tool_call}'"
        elif last_event_type:
            activity_map = {
                "tool.execution_start": "starting a tool call",
                "tool.execution_complete": "finishing a tool call",
                "assistant.reasoning": "reasoning about the problem",
                "assistant.turn_start": "beginning a response",
                "assistant.message": "sending a message",
            }
            last_activity = activity_map.get(last_event_type, f"'{last_event_type}' event")
        else:
            last_activity = "unknown (no events received)"

        return self._idle_recovery_config.recovery_prompt.format(last_activity=last_activity)

    def _build_stuck_info(
        self,
        last_event_type: str | None,
        last_tool_call: str | None,
    ) -> str:
        """Build a descriptive string about where the session got stuck.

        Args:
            last_event_type: The type of the last event received.
            last_tool_call: The name of the last tool that was executing.

        Returns:
            A human-readable description of the last activity.
        """
        if last_tool_call:
            return f"Last activity: tool '{last_tool_call}' was executing."
        elif last_event_type:
            return f"Last activity: '{last_event_type}' event."
        else:
            return "Last activity: unknown (no events received)."

    def _log_recovery_attempt(
        self,
        attempt: int,
        last_event_type: str | None,
        last_tool_call: str | None,
        agent_name: str | None = None,
    ) -> None:
        """Log a recovery attempt in verbose mode.

        Args:
            attempt: Current recovery attempt number (1-based).
            last_event_type: The type of the last event received.
            last_tool_call: The name of the last tool that was executing.
            agent_name: Optional agent identifier used to attribute the
                recovery message to a specific concurrent agent.
        """
        from rich.text import Text

        from conductor.console import make_console

        console = make_console(stderr=True, highlight=False)

        text = Text()
        text.append("    ├─ ", style="dim")
        if agent_name:
            text.append(f"[{agent_name}] ", style="magenta")
        text.append("⚠️ ", style="yellow")
        text.append(
            f"Idle Recovery {attempt}/{self._idle_recovery_config.max_recovery_attempts}",
            style="yellow bold",
        )

        if last_tool_call:
            text.append(f" - last: tool '{last_tool_call}'", style="dim italic")
        elif last_event_type:
            text.append(f" - last: {last_event_type}", style="dim italic")

        console.print(text)

    def _log_tool_suppression_warning(
        self,
        in_flight_tools: str,
        elapsed: float,
        max_session: float,
        agent_name: str | None = None,
    ) -> None:
        """Log the first occurrence of idle-recovery suppression to the console.

        Mirrors ``_log_recovery_attempt``'s console output, but distinct from
        it: this fires once per provider lifetime (see
        ``_tool_suppression_warned``) rather than per recovery attempt, since
        a genuinely long tool call can suppress idle recovery for many idle
        windows in a row and a repeated console line would just be noise.

        Args:
            in_flight_tools: Comma-joined names of the currently in-flight tools.
            elapsed: Seconds the session has been running so far.
            max_session: The wall-clock session limit that still applies.
            agent_name: Optional agent identifier for attribution.
        """
        from rich.text import Text

        from conductor.console import make_console

        console = make_console(stderr=True, highlight=False)

        text = Text()
        text.append("    ├─ ", style="dim")
        if agent_name:
            text.append(f"[{agent_name}] ", style="magenta")
        text.append("⚠️ ", style="yellow")
        text.append("Idle recovery suppressed", style="yellow bold")
        text.append(
            f" - tool(s) in flight: '{in_flight_tools}', running {elapsed:.0f}s, "
            f"will hard-fail at max_session_seconds={max_session:.0f}s",
            style="dim italic",
        )

        console.print(text)

    async def _wait_with_idle_detection(
        self,
        done: asyncio.Event,
        session: Any,
        verbose_enabled: bool,
        full_enabled: bool,
        last_activity_ref: list[Any],
        max_session_seconds: float | None = None,
        tool_iteration_ref: list[int] | None = None,
        max_agent_iterations: int | None = None,
        interrupt_signal: asyncio.Event | None = None,
        agent_name: str | None = None,
        active_tools_ref: dict[str, str] | None = None,
    ) -> bool:
        """Wait for session completion with idle detection, recovery, and optional interrupt.

        Combines idle detection (sending recovery prompts to stuck sessions)
        with interrupt support (aborting on user request). When the model is
        actively working (SDK events flowing), the idle timer continuously
        resets — so stuck-detection is suppressed while the model is actively
        working. It is also suppressed while any tool call is in flight
        (``active_tools_ref`` non-empty): a stale idle clock during a
        long-running tool call means the tool is still running, not that the
        session is stuck (#488; see ``IdleRecoveryConfig.idle_timeout_seconds``
        docstring for why events can't be relied on during a tool call). The
        interrupt signal, however, is always raced regardless of activity.

        Args:
            done: Event that signals session completion.
            session: The Copilot SDK session (for sending recovery messages).
            verbose_enabled: Whether verbose logging is enabled.
            full_enabled: Whether full logging mode is enabled.
            last_activity_ref: Mutable [last_event_type, last_tool_call, timestamp]
                              for tracking last activity.
            max_session_seconds: Per-agent wall-clock session limit override.
                If None, uses the provider-level IdleRecoveryConfig default.
            tool_iteration_ref: Mutable [count] tracking tool execution starts.
            max_agent_iterations: Maximum tool-use iterations allowed.
                None means no iteration limit.
            interrupt_signal: Optional event that signals user interrupt/revive.
                When set, aborts the session and returns True.
            agent_name: Optional agent identifier forwarded to verbose recovery
                logging so that idle-recovery messages emitted from concurrent
                for-each or parallel iterations can be attributed to a specific
                agent. ``None`` means no attribution tag.
            active_tools_ref: Mutable dict of in-flight tool calls (id -> tool
                name). A non-empty dict suppresses idle recovery entirely
                (see ``IdleRecoveryConfig.idle_timeout_seconds`` docstring).
                ``None`` (the default) preserves the pre-#488 behaviour of
                every existing caller.

        Returns:
            True if interrupted, False if completed normally.

        Raises:
            ProviderError: If all recovery attempts are exhausted, if the
                session exceeds max_session_seconds wall-clock duration, or
                if max_agent_iterations is exceeded.
        """
        recovery_attempts = 0
        idle_timeout = self._idle_recovery_config.idle_timeout_seconds
        session_start = time.monotonic()
        max_session = max_session_seconds or self._idle_recovery_config.max_session_seconds

        while True:
            # Check if done was already set (avoids race where session.idle
            # arrived between a previous done.clear() and the next wait).
            if done.is_set():
                return False

            # Hard wall-clock limit — prevents sessions from hanging
            # indefinitely even if events keep flowing (e.g. repeated
            # pending_messages.modified during stuck MCP initialization).
            # Note: this check runs at idle_timeout_seconds granularity, so
            # actual max duration is approximately max_session + idle_timeout.
            elapsed = time.monotonic() - session_start
            if elapsed > max_session:
                last_event_type = last_activity_ref[0]
                last_tool_call = last_activity_ref[1]
                time_since_last = time.monotonic() - last_activity_ref[2]
                stuck_info = self._build_stuck_info(last_event_type, last_tool_call)
                raise ProviderError(
                    f"Session exceeded maximum duration of {max_session:.0f}s. "
                    f"{stuck_info} Last real event {time_since_last:.0f}s ago.",
                    suggestion=(
                        f"The session ran for {elapsed:.0f}s without completing. "
                        "This may indicate a stuck MCP server, infinite tool loop, "
                        "or provider issue. Enable --log-file to capture full debug output."
                    ),
                    is_retryable=False,  # Don't retry — same root cause will recur
                )

            # Check tool-use iteration limit
            if (
                max_agent_iterations is not None
                and tool_iteration_ref is not None
                and tool_iteration_ref[0] > max_agent_iterations
            ):
                raise ProviderError(
                    f"Agent exceeded maximum tool-use iterations ({max_agent_iterations})",
                    suggestion=(
                        "The agent performed too many tool calls. "
                        "Increase max_agent_iterations in runtime config or per-agent "
                        "settings if the agent legitimately needs more iterations."
                    ),
                    is_retryable=False,
                )

            try:
                # Wait for done with idle timeout, also racing interrupt signal
                if interrupt_signal is not None:
                    done_waiter = asyncio.create_task(done.wait())
                    interrupt_waiter = asyncio.create_task(interrupt_signal.wait())
                    try:
                        finished, pending = await asyncio.wait(
                            {done_waiter, interrupt_waiter},
                            timeout=idle_timeout,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for t in pending:
                            t.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await t
                    except Exception:
                        for t in (done_waiter, interrupt_waiter):
                            if not t.done():
                                t.cancel()
                                with contextlib.suppress(asyncio.CancelledError):
                                    await t
                        raise

                    if interrupt_waiter in finished:
                        logger.info("Mid-agent interrupt received, attempting session abort")
                        interrupt_signal.clear()
                        await self._abort_session(session, done)
                        return True

                    if done_waiter in finished:
                        return False  # Completed successfully

                    # Neither finished → idle timeout (fall through to idle check)
                    raise TimeoutError()
                else:
                    await asyncio.wait_for(
                        done.wait(),
                        timeout=idle_timeout,
                    )
                    return False  # Completed successfully

            except TimeoutError as e:
                # Timeout fired — but check if a tool call is still in
                # flight first. The SDK does not guarantee any events during
                # a tool call — tool.execution_progress and
                # tool.execution_partial_result exist in the schema but are
                # opt-in per tool, so for most tool calls nothing arrives
                # between start and complete (see IdleRecoveryConfig
                # docstring). A stale idle clock here therefore means the
                # tool is still running (#488), not that the session is
                # stuck. max_session_seconds (checked at the top of this
                # loop) is the sole backstop for a genuinely wedged tool —
                # max_agent_iterations cannot help, since its counter only
                # advances on a new tool.execution_start and is frozen for
                # the entire duration of a wedge.
                if active_tools_ref:
                    logger.debug(
                        "Idle timeout reached while tool(s) in flight%s: %s — suppressing "
                        "idle recovery",
                        f" agent={agent_name}" if agent_name else "",
                        ", ".join(active_tools_ref.values()),
                    )
                    if not self._tool_suppression_warned:
                        self._tool_suppression_warned = True
                        logger.warning(
                            "Idle recovery suppressed while tool(s) in flight%s: %s. "
                            "Suppression has been in effect for %.0fs; if the tool(s) "
                            "are genuinely stuck, the session will hard-fail once "
                            "max_session_seconds (%.0fs) is exceeded. Further "
                            "occurrences are logged at debug level.",
                            f" agent={agent_name}" if agent_name else "",
                            ", ".join(active_tools_ref.values()),
                            elapsed,
                            max_session,
                        )
                        if verbose_enabled:
                            self._log_tool_suppression_warning(
                                in_flight_tools=", ".join(active_tools_ref.values()),
                                elapsed=elapsed,
                                max_session=max_session,
                                agent_name=agent_name,
                            )
                    recovery_attempts = 0
                    if not done.is_set():
                        done.clear()
                    continue

                # Timeout fired — but check if events were recently received.
                # The agent may be actively working (tool calls, reasoning) without
                # having reached session.idle yet. Only consider it stuck if no
                # events at all arrived within the idle timeout window.
                last_event_time = last_activity_ref[2]
                time_since_last_event = time.monotonic() - last_event_time

                if time_since_last_event < idle_timeout:
                    # Events are still flowing — the agent is actively working,
                    # just hasn't finished yet. Reset recovery counter (new task)
                    # and keep waiting.
                    recovery_attempts = 0
                    # Only clear if done hasn't been set in the meantime
                    # (prevents race where session.idle arrives right as we
                    # check time_since_last_event).
                    if not done.is_set():
                        done.clear()
                    continue

                # Genuinely idle — no events for the full timeout period
                recovery_attempts += 1

                last_event_type = last_activity_ref[0]
                last_tool_call = last_activity_ref[1]

                if recovery_attempts > self._idle_recovery_config.max_recovery_attempts:
                    # All recovery attempts exhausted
                    stuck_info = self._build_stuck_info(last_event_type, last_tool_call)
                    raise ProviderError(
                        f"Session appears stuck after {recovery_attempts - 1} recovery attempts. "
                        f"{stuck_info}",
                        suggestion=(
                            f"The agent did not respond for "
                            f"{idle_timeout}s "
                            "despite recovery prompts. This may indicate a persistent issue "
                            "with the SDK, network connection, or the agent's ability to "
                            "complete the task. Enable --log-file to capture full debug output."
                        ),
                        is_retryable=False,  # Don't retry at provider level
                    ) from e

                # Log recovery attempt
                if verbose_enabled:
                    self._log_recovery_attempt(
                        recovery_attempts,
                        last_event_type,
                        last_tool_call,
                        agent_name=agent_name,
                    )

                # Send recovery message
                recovery_prompt = self._build_recovery_prompt(last_event_type, last_tool_call)
                if self._runtime_is_dead():
                    # The runtime died between the last activity and this
                    # recovery attempt (issue #483 root cause #3): without
                    # this check the dead process would burn every recovery
                    # attempt and eventually be reported as a stuck *agent*
                    # rather than a dead *process*.
                    raise self._runtime_unavailable_error(
                        RuntimeError("Copilot runtime process is not running")
                    ) from None
                await session.send(recovery_prompt)

                # Reset the done event to wait again — but only if it hasn't
                # been set since the recovery prompt was sent.
                if not done.is_set():
                    done.clear()

    async def _ensure_client_started(self) -> None:
        """Ensure the Copilot client is started.

        Uses a lock to prevent concurrent agents (parallel groups or
        for-each iterations) from racing to start the same client
        subprocess multiple times.

        Also detects a spawned runtime that has died (issue #483) and
        rebuilds the client before returning. This check runs inside the
        lock, so it double-checks correctly under concurrency: the first
        waiter to observe a dead runtime rebuilds it, and any waiter that
        arrives after that rebuild sees a live child and does nothing.
        """
        if (invocation := self._managed_invocation()) is not None:
            self._check_managed_mutations()
            if invocation.stopping:
                raise ProviderError("Managed Copilot invocation is sealed", is_retryable=False)
            return
        async with self._start_lock:
            if self._client is None:
                self._client = self._build_client()
                self._owned_legacy_client = self._client
            if not self._started:
                await _start_sdk_client(self._client)
                self._started = True

                # Ensure subprocess pipes are in blocking mode to prevent
                # BlockingIOError on large payloads. The asyncio event loop
                # may set O_NONBLOCK on inherited file descriptors.
                self._fix_pipe_blocking_mode()
            elif self._runtime_is_dead():
                await self._restart_spawned_runtime()

    def _spawned_runtime_process(self) -> subprocess.Popen[bytes] | None:
        """Return the subprocess this provider owns and spawned, else None.

        Returns ``None`` (rather than guessing) for every mode where this
        provider does not own the runtime's lifecycle:

        - An externally-owned runtime (``runtime_url`` /
          ``COPILOT_PROVIDER_RUNTIME_URL``) — Conductor's own authoritative
          gate, preferred over the SDK-private ``_is_external_server``.
        - No client constructed yet.
        - The SDK's in-process FFI runtime mode, which has no OS child
          process (``_cli_process`` absent, or not a real
          ``subprocess.Popen``). The ``isinstance`` check also protects test
          doubles that stand in for the client without a real subprocess —
          only a genuine spawned-runtime handle is ever treated as live.
        """
        if self._resolve_runtime_connection() is not None:
            return None
        if self._client is None:
            return None
        # ``_cli_process`` is the spawned-child handle (a real OS process,
        # None for URI and FFI connections). This is deliberately distinct
        # from ``_fix_pipe_blocking_mode``'s ``_process``, which is the
        # transport handle instead (a ``SocketWrapper`` in TCP mode, an
        # ``_FfiProcessAdapter`` with its own ``poll()`` in FFI mode) --
        # unifying the two reads onto ``_process`` would make FFI mode look
        # like a killable child process.
        process = getattr(self._client, "_cli_process", None)
        if not isinstance(process, subprocess.Popen):
            # We spawned something (not external, client built and started),
            # so a handle should exist. The one benign explanation is FFI
            # in-process mode, which has no OS child process at all; anything
            # else here is a capability regression (e.g. an SDK rename of
            # ``_cli_process``) that would otherwise silently disable
            # dead-runtime recovery with no diagnostic.
            if self._started and not self._warned_missing_runtime_handle:
                self._warned_missing_runtime_handle = True
                logger.warning(
                    "Spawned Copilot runtime has no usable _cli_process handle. "
                    "This is expected in FFI in-process mode; otherwise it may "
                    "indicate an incompatible Copilot SDK version, which would "
                    "silently disable dead-runtime restart recovery (issue #483)."
                )
            return None
        return process

    def _runtime_is_dead(self) -> bool:
        """Return True only when a spawned runtime's child process has exited.

        Returns False ("not known dead") for external runtimes, in-process
        FFI mode, and a client that has not started yet, so no non-spawned
        mode can ever trigger a restart.
        """
        if self._managed_invocation() is not None:
            return False  # Managed transport failure is reported by SDK/custody, not private PIDs.
        process = self._spawned_runtime_process()
        return process is not None and process.poll() is not None

    def _runtime_unavailable_error(self, exc: BaseException) -> ProviderError:
        """Build the error for a dead/unreachable Copilot runtime.

        Forks on whether this provider connects to an externally-owned
        runtime or spawns its own (issue #483, Q1): a broken connection to
        an external runtime is never retried or respawned here — the
        orchestrator that owns it is responsible for health checks and
        restarts (docs/configuration.md). A broken connection to a runtime
        this provider spawned is retryable: the next attempt's
        ``_ensure_client_started`` will rebuild it.
        """
        connection = self._resolve_runtime_connection()
        if connection is not None:
            url, _token = connection
            return ProviderError(
                f"The external Copilot runtime at {url} is unreachable (broken connection).",
                suggestion=(
                    "This runtime is owned by an external orchestrator, which is "
                    "responsible for its health checks and restarts. Verify the "
                    "runtime process is still running and reachable at that address."
                ),
                is_retryable=False,
            )

        process = (
            None if self._managed_invocation() is not None else self._spawned_runtime_process()
        )
        exit_code = process.poll() if process is not None else None
        if exit_code is not None:
            return ProviderError(
                f"The Copilot runtime process died (exit code {exit_code}): {exc}",
                suggestion=(
                    "The nested Copilot runtime will be restarted automatically on the "
                    "next attempt. If this recurs, it may indicate the runtime process "
                    "is running out of memory; try setting "
                    'NODE_OPTIONS="--max-old-space-size=8192" in the environment running '
                    "conductor."
                ),
                is_retryable=True,
            )

        return ProviderError(
            f"The connection to the Copilot runtime broke: {exc}",
            suggestion=(
                "The runtime process is still running, so this was a transport "
                "failure rather than a crash. The connection will be re-established "
                "automatically on the next attempt."
            ),
            is_retryable=True,
        )

    async def _restart_spawned_runtime(self) -> None:
        """Rebuild the Copilot client after detecting a dead spawned runtime.

        Must be called while holding ``self._start_lock``. Checks the
        consecutive-restart cap (reset on any successful SDK call, see
        ``_execute_with_retry``) before incrementing it and fails fast if a
        runtime keeps dying before ever succeeding, rather than looping
        forever.
        """
        if self._consecutive_runtime_restarts >= _MAX_CONSECUTIVE_RUNTIME_RESTARTS:
            raise ProviderError(
                "The Copilot runtime process died and was restarted "
                f"{_MAX_CONSECUTIVE_RUNTIME_RESTARTS} times in a row without a "
                "single successful call. Giving up rather than restarting again.",
                suggestion=(
                    "Check the runtime for a crash loop (e.g. persistent OOM). Try "
                    'setting NODE_OPTIONS="--max-old-space-size=8192" in the '
                    "environment running conductor."
                ),
                is_retryable=False,
            )

        self._consecutive_runtime_restarts += 1

        old_process = self._spawned_runtime_process()
        old_exit_code = old_process.poll() if old_process is not None else None
        logger.warning(
            "Copilot runtime process died (exit code %s); restarting it "
            "(consecutive restart %d/%d).",
            old_exit_code,
            self._consecutive_runtime_restarts,
            _MAX_CONSECUTIVE_RUNTIME_RESTARTS,
        )

        # Best-effort teardown of the dead client. stop() attempts a graceful
        # RPC shutdown plus process-exit waits against a corpse, so it is
        # bounded rather than allowed to hang recovery. Failures are logged
        # rather than silently swallowed: a StopError here means a runtime
        # child survived both terminate and kill, i.e. a leaked process.
        try:
            await asyncio.wait_for(self._client.stop(), timeout=10.0)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "Teardown of the dead Copilot client failed; continuing with the "
                "restart. A runtime child process may have been leaked.",
                exc_info=True,
            )

        # Invalidate the old client before rebuilding: if the new client's
        # start() raises (e.g. OOM at spawn), we must not be left believing
        # a never-started client is started, which would silently skip
        # recovery on the next call.
        self._client = None
        self._started = False
        # The dead process held these sessions; their handles cannot disconnect.
        self._attached_keyed_sessions.clear()
        self._invalidate_decision_catalog()

        new_client = self._build_client()
        await _start_sdk_client(new_client)
        self._client = new_client
        self._owned_legacy_client = new_client
        self._started = True
        self._fix_pipe_blocking_mode()

    def _build_client(self) -> Any:
        """Construct the Copilot SDK client.

        When a runtime connection is resolved (via ``runtime_url`` /
        ``COPILOT_PROVIDER_RUNTIME_URL``), attach to that already-running
        runtime over TCP instead of spawning a nested ``copilot`` child
        process. The SDK's ``start()`` skips process spawning for attached
        connections and its ``stop()`` leaves the externally-owned server
        running, so Conductor reuses the authenticated runtime process while
        creating a separate SDK session for each agent.

        Otherwise a nested runtime is spawned with
        ``RuntimeConnection.for_spawned_stdio()`` and optional HTTP OTLP
        telemetry. SDK 2.x would host the runtime in this process by default;
        Conductor keeps it in a child process on purpose, because dead-runtime
        recovery, managed workspaces and crash isolation all depend on owning
        that process, and the child inherits this process's environment
        (``COPILOT_CLI_PATH``, CAPI and integration-id variables) as before.
        A ``github_token`` supplied at construction is deliberately *not*
        passed here: the SDK's client-level ``github.token`` is exported to the
        spawned runtime as a ``COPILOT_SDK_AUTH_TOKEN`` environment variable,
        not delivered in-memory. Instead, the token is forwarded per-session
        via ``_apply_github_token`` on each ``create_session`` /
        ``resume_session`` call, which sends it as the session's in-memory
        ``github.token`` RPC option so the runtime authenticates with it and,
        with no ``base_url`` configured, uses Copilot's own model routing
        (Copilot capacity) rather than a BYOK endpoint.
        """
        assert CopilotClient is not None and RuntimeConnection is not None
        connection = self._resolve_runtime_connection()
        if connection is None:
            if self._runner_spawn:
                # The SDK replaces rather than merges the child's environment.
                child_env = {
                    key: value
                    for key, value in os.environ.items()
                    if not key.upper().startswith(("OTEL_", "COPILOT_OTEL_"))
                }
                child_env["COPILOT_OTEL_ENABLED"] = "false"
                return CopilotClient(
                    mode=_COPILOT_CLIENT_MODE,
                    runtime=RuntimeConnection.for_spawned_stdio(env=child_env),
                )
            options: dict[str, Any] = {
                "mode": _COPILOT_CLIENT_MODE,
                "runtime": RuntimeConnection.for_spawned_stdio(),
            }
            telemetry = _build_client_telemetry()
            if telemetry is not None:
                options["observability"] = {
                    "telemetry": {
                        "otlp_endpoint": telemetry["otlp_endpoint"],
                        "otlp_protocol": telemetry["otlp_protocol"],
                        "capture_content": telemetry["capture_content"],
                    }
                }
            elif guards.is_telemetry_active() and guards.warn_copilot_grpc_once():
                logger.warning(
                    "Copilot native OpenTelemetry spans require HTTP OTLP; set "
                    "OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf."
                )
            return CopilotClient(**options)

        url, token = connection
        host, port = _parse_runtime_url(url)
        logger.info(
            "Connecting to existing Copilot runtime at %s (no nested runtime spawned)",
            url,
        )
        return CopilotClient(
            mode=_COPILOT_CLIENT_MODE,
            runtime=RuntimeConnection.for_tcp(host, port, connection_token=token),
        )

    def _managed_invocation(self) -> _ManagedCopilotInvocation | None:
        invocation = _MANAGED_COPILOT.get()
        return invocation if invocation is not None and invocation.provider is self else None

    def _session_client(self) -> Any:
        invocation = self._managed_invocation()
        return invocation.client if invocation is not None else self._client

    def _check_managed_mutations(self) -> None:
        invocation = self._managed_invocation()
        if (
            invocation is not None
            and not invocation.workspace.process_scopes.owners.mutations_allowed(
                invocation.invocation_id
            )
        ):
            raise ProviderError(
                "Managed Copilot owner no longer permits mutations", is_retryable=False
            )

    async def _managed_call[T](
        self,
        workspace: ManagedWorkspaceContext,
        cwd: str | None,
        operation: Callable[[], Awaitable[T]],
    ) -> T:
        """Own one fresh native client; the outer root alone owns its root barrier."""
        if self._resolve_runtime_connection() is not None or (
            self._client is not None and self._client is not self._owned_legacy_client
        ):
            raise ProviderError(
                "Managed Copilot requires an owned stdio client, not an external runtime/client",
                is_retryable=False,
            )
        if not COPILOT_SDK_AVAILABLE or RuntimeConnection is None:
            raise ProviderError(
                "Managed Copilot requires the stdio RuntimeConnection API", is_retryable=False
            )
        if self._mock_handler is not None:
            raise ProviderError(
                "Managed Copilot requires the native SDK runtime", is_retryable=False
            )
        previous = self._managed_invocations.get(workspace.root, [])
        workspace.process_scopes.check_admission()
        if workspace.root in self._managed_sealed_roots or any(
            entry.workspace.incarnation != workspace.incarnation
            or entry.workspace.process_scopes is not workspace.process_scopes
            for entry in previous
        ):
            raise ProviderError("Managed Copilot workspace is sealed or stale", is_retryable=False)
        directory = _managed_cwd(workspace, cwd)
        work_root = (Path(workspace.root) / "work").resolve()
        if (
            not directory.is_absolute()
            or not directory.resolve().is_relative_to(work_root)
            or not directory.is_dir()
        ):
            raise ProviderError(
                "Managed Copilot cwd must exist inside the workspace work tree", is_retryable=False
            )
        invocation = _ManagedCopilotInvocation(self, workspace, uuid4().hex, str(directory))
        self._managed_invocations.setdefault(workspace.root, []).append(invocation)
        scopes = workspace.process_scopes
        pipes_closed: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        scopes.owners.register(invocation.invocation_id, pipes_closed)

        async def run() -> T:
            token = _MANAGED_COPILOT.set(invocation)
            try:
                assert RuntimeConnection is not None and CopilotClient is not None
                connection = RuntimeConnection.for_spawned_stdio(working_directory=invocation.cwd)
                telemetry = _build_client_telemetry()
                options: dict[str, Any] = {
                    "mode": _COPILOT_CLIENT_MODE,
                    "runtime": connection,
                }
                if telemetry is not None:
                    options["observability"] = {"telemetry": telemetry}
                elif guards.is_telemetry_active() and guards.warn_copilot_grpc_once():
                    logger.warning(
                        "Copilot native OpenTelemetry spans require HTTP OTLP; set OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf."
                    )
                # The unstarted public constructor resolves connection.path. It
                # must see the original target, never the installed facade.
                invocation.client = CopilotClient(**options)
                target = connection.path
                if not target:
                    raise ProviderError(
                        "Copilot SDK did not resolve a stdio target", is_retryable=False
                    )
                argv = ("node", target) if target.endswith(".js") else (target,)
                launch = await scopes.wrap_stdio(
                    invocation.invocation_id,
                    ProcessLaunchSpec(argv, dict(os.environ), invocation.cwd),
                )
                connection.path = launch.argv[0]
                start_stdio = invocation.client._start_cli_server

                async def start_owned_stdio() -> None:
                    try:
                        await start_stdio()
                    finally:
                        process = invocation.client._cli_process
                        if (
                            isinstance(process, subprocess.Popen)
                            and isinstance(process.args, list)
                            and process.args[0] == launch.argv[0]
                        ):
                            invocation.process = process

                invocation.client._start_cli_server = start_owned_stdio
                await _start_sdk_client(invocation.client)
                return await operation()
            finally:
                # stop() discards the exact JSON-RPC reader references, even
                # when start() failed before creating any successful session.
                if invocation.client is not None:
                    transport = invocation.client._client
                    if transport is not None:
                        invocation.readers = tuple(
                            thread
                            for thread in (transport._read_thread, transport._stderr_thread)
                            if thread is not None
                        )
                invocation.begin_teardown()
                try:
                    if invocation.client is not None:
                        try:
                            await invocation.client.stop()
                        except Exception as error:
                            logger.warning(
                                "Managed Copilot native stop failed; release still requires "
                                "process and owner proofs: %s",
                                scopes.scrub("".join(traceback.format_exception(error))),
                            )
                finally:
                    try:
                        process = invocation.process
                        if process is not None:
                            # SDK stop reaps the facade but does not close its
                            # FileIO pipes. Join its exact readers before close,
                            # using only the original invocation budget.
                            deadline = scopes.owners.deadline(invocation.invocation_id)
                            assert deadline is not None
                            for thread in invocation.readers:
                                await asyncio.to_thread(
                                    thread.join, max(0.0, deadline - time.monotonic())
                                )
                            if process.poll() is None or any(
                                thread.is_alive() for thread in invocation.readers
                            ):
                                raise ProviderError(
                                    "Managed Copilot stdio owners did not join",
                                    is_retryable=False,
                                )
                            for stream in (process.stdin, process.stdout, process.stderr):
                                if stream is not None:
                                    stream.close()
                        pipes_closed.set_result(None)
                    except (OSError, ProviderError) as error:
                        # The registered unfinished owner keeps the original
                        # barrier fail-closed without replacing startup failure.
                        logger.warning(
                            "Managed Copilot stdio close is unconfirmed: %s",
                            scopes.scrub("".join(traceback.format_exception(error))),
                        )
                    finally:
                        _MANAGED_COPILOT.reset(token)

        owner = asyncio.create_task(run())
        invocation.owner = owner
        try:
            scopes.owners.register(invocation.invocation_id, owner)
        except BaseException:
            owner.cancel()
            raise
        try:
            await self._join_managed(invocation)
        except ProviderError:
            # Preserve the primary error, but never retry over an unconfirmed join
            # and never let it become a routable failure.
            self._managed_sealed_roots.add(workspace.root)
            if owner.done():
                if not owner.cancelled():
                    suppress_failure_routing(owner.exception())
                owner.result()
            raise
        try:
            scopes.check_admission()
        except ExecutionSpecError:
            self._managed_sealed_roots.add(workspace.root)
            if owner.done() and not owner.cancelled():
                suppress_failure_routing(owner.exception())
            owner.result()
            raise
        return owner.result()

    async def _join_managed(self, invocation: _ManagedCopilotInvocation) -> None:
        """Observe completion and native proof under the first absolute deadline."""
        scopes = invocation.workspace.process_scopes
        assert invocation.owner is not None
        observed = asyncio.create_task(
            scopes.owners.observe(invocation.invocation_id, invocation.owner)
        )
        cancelled: asyncio.CancelledError | None = None
        cancel_requested = False
        try:
            while not observed.done():
                try:
                    await asyncio.wait({observed})
                except asyncio.CancelledError as error:
                    cancelled = cancelled or error
                    was_stopping = invocation.stopping
                    invocation.begin_teardown()
                    if not cancel_requested and not was_stopping:
                        invocation.owner.cancel()
                        cancel_requested = True
            joined = observed.result()
            invocation.begin_teardown()
            while True:
                try:
                    proof = await scopes.await_release(invocation.invocation_id)
                    break
                except asyncio.CancelledError as error:
                    cancelled = cancelled or error
            if not joined or proof.status != "released":
                logger.warning(
                    "Managed Copilot cleanup is unconfirmed for invocation %s: %s; proofs=%s",
                    invocation.invocation_id,
                    proof.reasons,
                    tuple(
                        item
                        for item in scopes.proofs
                        if item.invocation_id == invocation.invocation_id
                    ),
                )
                if cancelled is not None:
                    raise cancelled
                raise ProviderError("Managed Copilot cleanup is unconfirmed", is_retryable=False)
            if cancelled is not None:
                raise cancelled
        finally:
            observed.cancel()

    async def release_workspace(self, workspace_root: str) -> None:
        """Release attempted invocations only, never the root controller/provider."""
        invocations = self._managed_invocations.get(workspace_root)
        if invocations is None:
            raise ProviderError("Unknown managed Copilot workspace", is_retryable=False)
        self._managed_sealed_roots.add(workspace_root)
        for invocation in invocations:
            was_stopping = invocation.stopping
            invocation.begin_teardown()
            if invocation.owner is not None and not invocation.owner.done() and not was_stopping:
                invocation.owner.cancel()
        errors: list[Exception] = []
        for invocation in invocations:
            try:
                await self._join_managed(invocation)
            except ProviderError as error:
                errors.append(error)
        if errors:
            raise ExceptionGroup("Managed Copilot workspace release failed", errors)

    def _fix_pipe_blocking_mode(self) -> None:
        """Clear O_NONBLOCK on the Copilot CLI subprocess pipes.

        Large JSON-RPC messages (e.g., prompts with many gathered articles)
        can exceed the OS pipe buffer. When O_NONBLOCK is set, writes raise
        BlockingIOError instead of blocking until the reader drains the pipe.
        Since the SDK already runs writes in a thread-pool executor, blocking
        is safe and correct here.

        Skipped on Windows where O_NONBLOCK does not exist and pipes are
        always blocking.
        """
        import sys

        if sys.platform == "win32":
            return

        import fcntl
        import os

        process = getattr(self._client, "_process", None)
        if not process:
            return

        for name, stream in [("stdin", process.stdin), ("stdout", process.stdout)]:
            if stream is None:
                continue
            try:
                fd = stream.fileno()
                flags = fcntl.fcntl(fd, fcntl.F_GETFL)
                if flags & os.O_NONBLOCK:
                    fcntl.fcntl(fd, fcntl.F_SETFL, flags & ~os.O_NONBLOCK)
                    logger.debug(f"Cleared O_NONBLOCK on Copilot CLI {name}")
            except (OSError, ValueError):
                pass  # fd may already be closed or invalid

    def _calculate_delay(self, attempt: int, config: RetryConfig) -> float:
        """Calculate delay with backoff and jitter.

        Supports both exponential and fixed backoff strategies.

        Args:
            attempt: Current attempt number (1-indexed).
            config: Retry configuration.

        Returns:
            Delay in seconds before next retry.
        """
        if config.backoff == "fixed":
            delay = config.base_delay
        else:
            # Exponential backoff: base * 2^(attempt-1)
            delay = config.base_delay * (2 ** (attempt - 1))

        # Cap at max delay
        delay = min(delay, config.max_delay)

        # Add jitter (random fraction of delay)
        if config.jitter > 0:
            jitter_amount = delay * config.jitter * random.random()
            delay += jitter_amount

        return delay

    @staticmethod
    def _classify_error(error: Exception) -> str:
        """Classify an error into a retry category.

        Maps exception types to the retry_on categories used in per-agent
        retry policies.

        Args:
            error: The exception to classify.

        Returns:
            Error category string: "provider_error" or "timeout".
        """
        from conductor.exceptions import TimeoutError as ConductorTimeoutError

        if isinstance(error, (ConductorTimeoutError, asyncio.TimeoutError)):
            return "timeout"
        if isinstance(error, ProviderError):
            if error.status_code == 408:
                return "timeout"
            if error.status_code == 429:
                return "provider_error"
            if "timeout" in str(error).lower():
                return "timeout"
        return "provider_error"

    def _generate_stub_output(self, agent: AgentDef) -> dict[str, Any]:
        """Generate stub output based on agent's output schema.

        Args:
            agent: Agent definition with output schema.

        Returns:
            Dict with stub values matching the schema.
        """
        if not agent.output:
            return {"result": "stub response"}

        result: dict[str, Any] = {}
        for field_name, field_def in agent.output.items():
            result[field_name] = self._generate_stub_value(field_def.type)

        return result

    def _generate_stub_value(self, field_type: str) -> Any:
        """Generate a stub value for a given type.

        Args:
            field_type: The type string (string, number, boolean, array, object).

        Returns:
            A stub value of the appropriate type.
        """
        type_defaults: dict[str, Any] = {
            "string": "stub",
            "number": 0,
            "boolean": True,
            "array": [],
            "object": {},
        }
        return type_defaults.get(field_type, "stub")

    async def validate_connection(self) -> bool:
        """Verify Copilot SDK connection.

        Returns:
            True if connection is valid, False otherwise.

        Raises:
            ProviderError: If SDK is not available or connection fails.
        """
        if self._mock_handler is not None:
            return True

        if not COPILOT_SDK_AVAILABLE:
            raise ProviderError(
                "Copilot SDK (microsoft-copilot-sdk) is not installed",
                suggestion="Install with: pip install microsoft-copilot-sdk",
                is_retryable=False,
            )

        external_runtime = False
        try:
            external_runtime = self._resolve_runtime_connection() is not None
            await self._ensure_client_started()
            return True
        except ProviderError:
            raise
        except Exception as e:
            if external_runtime:
                suggestion = (
                    "Verify the external Copilot runtime is running and reachable at "
                    "runtime.provider.runtime_url / COPILOT_PROVIDER_RUNTIME_URL, and that "
                    "COPILOT_PROVIDER_RUNTIME_TOKEN matches COPILOT_CONNECTION_TOKEN."
                )
            else:
                suggestion = (
                    "Ensure the Copilot CLI is installed and you have an active "
                    "GitHub Copilot subscription. Install CLI: "
                    "https://docs.github.com/en/copilot/how-tos/set-up/install-copilot-cli"
                )
            raise ProviderError(
                f"Failed to connect to Copilot SDK: {e}",
                suggestion=suggestion,
                is_retryable=False,
            ) from e

    async def execute_dialog_turn(
        self,
        system_prompt: str,
        user_message: str,
        history: list[dict[str, str]] | None = None,
        model: str | None = None,
        *,
        managed_workspace: ManagedWorkspaceContext | None = None,
        working_dir: str | None = None,
        event_callback: EventCallback | None = None,
    ) -> str:
        """Execute a single dialog turn using a lightweight Copilot session.

        Creates a fresh session for the dialog, sends the conversation
        context, and returns the agent's response. The session is destroyed
        after the turn completes.

        Args:
            system_prompt: System prompt providing dialog context.
            user_message: The latest user message.
            history: Optional prior conversation history.
            model: Optional model override. Falls back to provider default.
            managed_workspace: Optional owned context; uses its staged work tree
                and a fresh client rather than the provider's legacy runtime.
            working_dir: Explicit resolved staged cwd, required with
                managed_workspace. Omitted on legacy calls.
            event_callback: Optional callback for routing warnings.

        Returns:
            The agent's response text.

        Raises:
            ProviderError: If the dialog turn fails.
        """
        # Deterministic configuration error: refuse before any runtime start.
        self.validate_model(model)
        if managed_workspace is not None:
            if working_dir is None:
                raise ProviderError(
                    "Managed Copilot dialog requires an explicit staged working_dir",
                    is_retryable=False,
                )
            return await self._managed_call(
                managed_workspace,
                working_dir,
                lambda: self.execute_dialog_turn(
                    system_prompt, user_message, history, model, event_callback=event_callback
                ),
            )
        await self._ensure_client_started()

        # Build the full prompt from history + current message
        # System prompt is passed via create_session's system_message parameter
        # to replace the SDK's default identity instructions.
        parts = []
        for msg in history or []:
            role_label = "User" if msg["role"] == "user" else "Assistant"
            parts.append(f"{role_label}: {msg['content']}")
        parts.append(f"User: {user_message}")
        full_prompt = "\n\n".join(parts)

        session = None
        try:
            dialog_kwargs: dict[str, Any] = {
                "model": model or self._default_model,
                "on_permission_request": self._default_permission_handler,
                "system_message": {"mode": "replace", "content": system_prompt},
            }
            if (invocation := self._managed_invocation()) is not None:
                dialog_kwargs["working_directory"] = invocation.cwd

            # Honor the same custom provider routing as agent sessions so
            # dialog turns hit the same endpoint as agent execution.
            self._apply_provider_config(dialog_kwargs, dialog_kwargs["model"])

            # Forward a GitHub token in memory, same as agent sessions (E9).
            self._apply_github_token(dialog_kwargs)

            # Forward large-output handling configuration to the SDK.
            dialog_kwargs["large_output"] = self._large_output_config()

            # Dialog turns honor the workflow-wide default reasoning effort
            # only — there's no agent-scoped override at this layer.
            effort = self._default_reasoning_effort
            if effort is not None:
                await self._validate_reasoning_effort_for_model(dialog_kwargs["model"], effort)
                dialog_kwargs["reasoning_effort"] = effort
                logger.debug(
                    "Setting reasoning_effort=%s for dialog turn (model=%s)",
                    effort,
                    dialog_kwargs["model"],
                )

            # Dialog turns likewise honor only the workflow-wide default
            # context tier (no agent-scoped override at this layer).
            tier = self._default_context_tier
            if tier is not None:
                dialog_kwargs["context_tier"] = tier
                logger.debug(
                    "Setting context_tier=%s for dialog turn (model=%s)",
                    tier,
                    dialog_kwargs["model"],
                )

            # Dialog turns honor only the workflow-wide routing defaults, and
            # only for a matching routed model, like the settings above.
            capi = self._routing_preference(dialog_kwargs["model"], None).to_capi()
            if capi is not None:
                dialog_kwargs["capi"] = capi
                logger.debug(
                    "Setting capi=%s for dialog turn (model=%s)", capi, dialog_kwargs["model"]
                )

            session = await self._session_client().create_session(
                **_sdk_session_options(dialog_kwargs)
            )

            response_content = ""
            done = asyncio.Event()
            session_error: ProviderError | None = None
            routing_error: str | None = None
            fusion_ref: list[Any] = [False, None]
            invocation = self._managed_invocation()

            def on_event(event: Any) -> None:
                nonlocal response_content, session_error, routing_error
                if (
                    invocation is not None
                    and not invocation.workspace.process_scopes.owners.mutations_allowed(
                        invocation.invocation_id
                    )
                ):
                    return
                event_type = event.type.value if hasattr(event.type, "value") else str(event.type)
                if event_type == "assistant.message":
                    response_content = event.data.content
                elif event_type == "session.auto_tier_switch_failed" and capi is not None:
                    routing_error = self._routing_rejection_message(event)
                    done.set()
                elif event_type.startswith(("session.fusion_", "assistant.fusion_")):
                    self._note_fusion_event(event_type, event, None, fusion_ref, event_callback)
                elif event_type == "session.idle":
                    done.set()
                elif event_type in ("error", "session.error"):
                    session_error = self._session_error(
                        event.data, label="Dialog turn error", retryable=False
                    )
                    done.set()

            session.on(on_event)
            await session.send(full_prompt)

            try:
                await asyncio.wait_for(done.wait(), timeout=120.0)
            except TimeoutError as exc:
                raise ProviderError(
                    "Dialog turn timed out after 120s",
                    is_retryable=False,
                ) from exc

            if routing_error is not None:
                raise ProviderError(routing_error, is_retryable=False)

            if session_error is not None:
                raise session_error

            return response_content

        except ProviderError:
            raise
        except ValidationError:
            raise
        except Exception as exc:
            raise ProviderError(
                f"Dialog turn failed: {exc}",
                is_retryable=False,
            ) from exc
        finally:
            if (invocation := self._managed_invocation()) is not None:
                invocation.begin_teardown()
            if session is not None:
                with contextlib.suppress(Exception):
                    await session.destroy()

    # ------------------------------------------------------------------
    # Decision models (``type: decision``)
    # ------------------------------------------------------------------

    def decision_refusal(self) -> str | None:
        """Return why this provider cannot run decision steps, without I/O.

        Custom BYOK routing is refused: ``decisions.ask`` is sessionless and
        cannot honor the per-session BYOK endpoint, so context would otherwise
        reach Copilot's own backend instead of the configured endpoint.
        """
        settings = self._provider_settings
        if settings is not None and settings.has_custom_routing():
            return (
                "Decision steps cannot run with custom BYOK routing "
                "(runtime.provider base_url/api_key/...): the sessionless decisions API "
                "cannot use the configured endpoint. Remove the decision steps or the "
                "custom routing."
            )
        return None

    def _decision_github_token(self) -> str | None:
        """The in-memory GitHub credential, forwarded exactly as for sessions."""
        if not self._github_token or self._resolve_runtime_connection() is not None:
            return None
        return self._github_token

    def _invalidate_decision_catalog(self) -> None:
        self._decision_catalog = None
        self._decision_catalog_client = None

    async def _discover_decision_models(self, client: Any, token: str | None) -> list[Any] | None:
        """Return the decision-model catalog, or ``None`` when it is unknown.

        A non-empty catalog is cached for ``client``; an absent or empty one,
        and any discovery failure, is never cached so a later step re-asks.
        Missing metadata is not proof that the feature is off, so a failure
        here leaves the runtime's ``decisions.ask`` answer authoritative.
        """
        if self._decision_catalog is not None and self._decision_catalog_client is client:
            return self._decision_catalog
        from copilot.rpc import ModelsListRequest

        try:
            async with asyncio.timeout(_DECISION_DISCOVERY_TIMEOUT_SECONDS):
                async with self._decision_discovery_lock:
                    if (
                        self._decision_catalog is not None
                        and self._decision_catalog_client is client
                    ):
                        return self._decision_catalog
                    listing = await client.rpc.models.list(
                        ModelsListRequest(git_hub_token=token),
                        timeout=_DECISION_DISCOVERY_TIMEOUT_SECONDS,
                    )
                    catalog = getattr(listing, "decision_models", None)
                    if catalog is None:
                        return None
                    catalog = list(catalog)
                    if catalog and client is self._session_client():
                        self._decision_catalog = catalog
                        self._decision_catalog_client = client
                    return catalog
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - discovery is advisory
            detail = str(exc)
            if (redactor := redaction.current()) is not None:
                detail = redactor.scrub(detail)
            logger.debug("Copilot decision-model discovery failed: %s", detail)
            return None

    async def ask_decisions(self, request: PreparedDecision) -> DecisionOutcome:
        """Answer one decision request through the sessionless decisions RPC.

        Reuses the provider's owned or attached client; no session is created
        and nothing is retried. Startup, discovery and invocation are bounded
        locally, and the step deadline is also sent as ``timeoutMs``.
        Operational failures are returned as ``ok: false`` outcomes.
        Cancellation propagates unchanged.

        Raises:
            ProviderError: Custom BYOK routing is configured (checked before I/O).
        """
        if (refusal := self.decision_refusal()) is not None:
            raise ProviderError(refusal, is_retryable=False)
        if self._mock_handler is not None or not COPILOT_SDK_AVAILABLE:
            return decision_failure(
                request,
                ERROR_UNAVAILABLE,
                "The Copilot SDK client is not available (mock or missing SDK).",
            )
        try:
            async with asyncio.timeout(_DECISION_STARTUP_TIMEOUT_SECONDS) as startup:
                await self._ensure_client_started()
        except TimeoutError as exc:
            # Outer deadlines arrive here as cancellation, so a timeout is
            # either this startup bound or one raised by startup itself.
            detail = (
                f"The Copilot runtime did not start within {_DECISION_STARTUP_TIMEOUT_SECONDS:g}s."
                if startup.expired()
                else f"The Copilot runtime could not start: {exc or 'timed out'}"
            )
            return decision_failure(request, ERROR_UNAVAILABLE, detail)
        except Exception as exc:  # noqa: BLE001 - startup failure is routable
            return decision_failure(
                request, ERROR_UNAVAILABLE, f"The Copilot runtime could not start: {exc}"
            )

        from copilot import JsonRpcError

        client = self._session_client()
        token = self._decision_github_token()
        ask_request = build_ask_request(request, github_token=token)
        catalog = await self._discover_decision_models(client, token)
        if catalog is not None:
            if not catalog:
                return decision_failure(
                    request,
                    ERROR_NO_MODEL,
                    "The runtime advertises no decision models for this account.",
                )
            info = select_model_info(catalog, request.model)
            if request.model is not None and info is None:
                return decision_failure(
                    request,
                    ERROR_NO_MODEL,
                    f"Model {request.model!r} is not in the runtime's decision-model catalog.",
                )
            if info is not None:
                violated = limit_violations(request, ask_request, info.limits)
                if violated is not None:
                    kind, violations = violated
                    return decision_failure(
                        request,
                        kind,
                        f"Model {info.id!r}: {'; '.join(violations)}.",
                        model=info.id if request.model is not None else None,
                    )

        deadline = request.timeout_ms / 1000 + _DECISION_RPC_GRACE_SECONDS
        try:
            async with asyncio.timeout(deadline):
                result = await client.rpc.decisions.ask(ask_request, timeout=deadline)
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            return decision_failure(
                request,
                ERROR_TIMEOUT,
                f"No response within {request.timeout_ms} ms (local bound {deadline:g}s).",
            )
        except JsonRpcError as exc:
            return outcome_from_rpc_error(request, exc)
        except (ValueError, TypeError, KeyError, AssertionError) as exc:
            # The SDK parses the result eagerly; a malformed payload lands here.
            return decision_failure(
                request,
                ERROR_UPSTREAM_PROTOCOL,
                f"The result could not be parsed ({type(exc).__name__}).",
            )
        except Exception as exc:  # noqa: BLE001 - transport failure is routable
            return decision_failure(
                request,
                ERROR_UNAVAILABLE,
                f"The Copilot runtime connection failed ({type(exc).__name__}).",
            )
        self._consecutive_runtime_restarts = 0
        return outcome_from_result(request, result)

    async def close(self) -> None:
        """Close Copilot SDK client.

        Releases any resources held by the SDK client.
        """
        if self._client is not None and self._started:
            with contextlib.suppress(Exception):
                await self._client.stop()
        self._client = None
        self._started = False
        self._attached_keyed_sessions.clear()
        self._consecutive_runtime_restarts = 0
        self._invalidate_decision_catalog()
        self._call_history.clear()
        self._retry_history.clear()

    async def reset_for_generation(self) -> None:
        """Forget every session and stop the owned runtime for a new generation.

        Clears the call and retry histories, current and restored session and
        cwd maps, checkpoint recovery records, Fusion session tracking and any
        interrupted session. A runtime
        this provider spawned is stopped strictly (a stop failure raises) so its
        native session state is not retained; the next call spawns a fresh one
        lazily. Configuration and ``mock_handler`` are kept, and managed
        retained-workspace invocations are not touched.

        Raises:
            ProviderError: The runtime is externally owned (``runtime_url``,
                ``COPILOT_PROVIDER_RUNTIME_URL`` or an injected client), so its
                session state cannot be proven reset; or stopping the owned
                runtime failed.
        """
        if (refusal := self.generation_reset_refusal()) is not None:
            raise ProviderError(refusal, is_retryable=False)
        async with self._start_lock:
            if (refusal := self.generation_reset_refusal()) is not None:
                raise ProviderError(refusal, is_retryable=False)
            errors: list[BaseException] = []
            if self._client is not None:
                if self._started:
                    try:
                        await self._client.stop()
                    except Exception as error:
                        errors.append(error)
                if not errors:
                    # Invalidate only after a confirmed stop; a failed stop
                    # keeps the handle so terminal close() still owns it.
                    self._client = None
                    self._owned_legacy_client = None
                    self._started = False
                    self._consecutive_runtime_restarts = 0
            self._call_history.clear()
            self._retry_history.clear()
            self._session_ids.clear()
            self._resume_session_ids.clear()
            self._keyed_sessions.clear()
            self._keyed_resume_sessions.clear()
            self._session_cwds.clear()
            self._resume_session_cwds.clear()
            self._recovery.clear()
            self._fusion_session_ids.clear()
            self._invalidate_decision_catalog()
            # The live SDK sessions (if any) were closed by client.stop() above.
            self._interrupted_session = None
            self._attached_keyed_sessions.clear()
            raise_reset_failures("copilot", "stopping the owned Copilot runtime failed", errors)

    def generation_reset_refusal(self) -> str | None:
        """Refuse a reset when this provider does not own its Copilot runtime.

        Returns:
            A reason for an external runtime (``runtime_url`` or
            ``COPILOT_PROVIDER_RUNTIME_URL``) or an injected SDK client, whose
            native session state this provider cannot prove reset; else ``None``.
        """
        if self._resolve_runtime_connection() is not None:
            return (
                "provider 'copilot' cannot reset for a new workflow generation: it is "
                "attached to an external Copilot runtime (runtime_url) whose sessions it "
                "does not own; use a spawned runtime for workflows that use $continue"
            )
        if self._client is not None and self._client is not self._owned_legacy_client:
            return (
                "provider 'copilot' cannot reset for a new workflow generation: its SDK "
                "client was injected rather than spawned by this provider"
            )
        return super().generation_reset_refusal()

    async def get_max_prompt_tokens(self, model: str) -> int | None:
        """Return the Copilot SDK's ``max_prompt_tokens`` for ``model``.

        Queries ``client.list_models()`` (cached internally by the SDK),
        resolves any aliases (e.g. ``-latest``, dated suffixes, base-name
        vs versioned-name) via :func:`match_model_id`, and returns
        ``capabilities.limits.max_prompt_tokens`` for the matched entry.

        Returns ``None`` in mock-handler mode, when the SDK is unavailable,
        when no match is found, or when the SDK call fails — context-window
        metadata must never block workflow execution.

        Catches ``Exception`` (not ``BaseException``) at the SDK boundary so
        ``asyncio.CancelledError``/``KeyboardInterrupt``/``SystemExit`` still
        propagate. The broad catch is required because Copilot SDK >=0.3.0
        eagerly parses every entry in the ``models.list`` response with
        dataclass ``from_dict`` helpers that raise ``ValueError`` on any
        missing required field — e.g. ``ModelBilling`` requires ``multiplier``,
        and certain models (such as ``claude-opus-4.7-1m-internal``) ship a
        ``billing`` object without one, which kills the entire listing.

        A configured ``runtime.provider.model_limits`` takes precedence and is
        matched by exact model ID without consulting the catalog, whose
        same-named entry describes a different model. Under that exhaustive
        configuration an unlisted model returns ``None``; execution, not this
        metadata lookup, refuses it.
        """
        configured, limits = self._configured_limits_for(model)
        if configured:
            return limits.max_prompt_tokens if limits is not None else None
        if self._mock_handler is not None or not COPILOT_SDK_AVAILABLE:
            return None
        # A routing selector has no single context window; reporting one would
        # turn a constituent model's prompt size into a fabricated percentage.
        if is_routing_selector(model):
            return None
        try:
            await self._ensure_client_started()
            models = await self._session_client().list_models()
        except Exception as e:
            logger.debug("Failed to list Copilot models for %r: %s", model, e)
            return None
        by_id = {info.id: info for info in models}
        matched_id = match_model_id(model, by_id.keys())
        if matched_id is None:
            return None
        info = by_id[matched_id]
        limits = getattr(info.capabilities, "limits", None)
        return getattr(limits, "max_prompt_tokens", None)

    async def get_max_output_tokens(self, model: str) -> int | None:
        """Return the Copilot SDK's ``max_output_tokens`` for ``model``.

        Implements the :meth:`AgentProvider.get_max_output_tokens` hook by
        delegating to :meth:`get_model_capabilities`, which reads
        ``capabilities.limits.max_output_tokens`` off the same
        ``client.list_models()`` entry. Compaction uses this to reserve
        headroom for the model's own answer.

        Returns ``None`` in mock-handler mode, when the SDK is unavailable,
        when no match is found, or when the SDK call fails — context-window
        metadata must never block workflow execution.

        A configured ``runtime.provider.model_limits`` takes precedence exactly
        as in :meth:`get_max_prompt_tokens`.
        """
        configured, limits = self._configured_limits_for(model)
        if configured:
            return limits.max_output_tokens if limits is not None else None
        capabilities = await self.get_model_capabilities(model)
        if capabilities is None:
            return None
        return capabilities.max_output_tokens

    async def get_model_pricing(self, model: str) -> ModelPricing | None:
        """Derive per-token USD pricing for ``model`` from the SDK billing data.

        Implements the :meth:`AgentProvider.get_model_pricing` hook (see #265).
        Queries ``client.list_models()`` (cached internally by the SDK), resolves
        aliases via :func:`match_model_id`, and converts the matched model's
        ``billing.token_prices`` — quoted in AI Credits per batch of
        ``batch_size`` tokens — into a :class:`ModelPricing` (USD per million
        tokens) using the :data:`_COPILOT_USD_PER_CREDIT` rate.

        Returns ``None`` (so cost falls back to the static table) in mock-handler
        mode, when the SDK is unavailable, when the model can't be matched, when
        the model carries no usable ``token_prices`` (missing ``batch_size`` /
        input / output price, or a negative / non-finite price), or when the SDK
        call fails. Never raises — pricing metadata must not interrupt workflow
        execution.

        Uses the model's default-tier ``token_prices`` only: the
        ``long_context`` tier rate and the per-request ``billing.multiplier``
        are intentionally ignored, because token cost is billed per token via
        ``token_prices`` and ``output.model`` is identical across context tiers.
        A long-context request is therefore priced at the default per-token rate.

        Catches ``Exception`` (not ``BaseException``) at the SDK boundary so
        ``asyncio.CancelledError`` / ``KeyboardInterrupt`` / ``SystemExit`` still
        propagate. The broad catch is required because Copilot SDK >=0.3.0
        eagerly parses every entry in the ``models.list`` response with dataclass
        ``from_dict`` helpers that raise ``ValueError`` on any missing required
        field (see :meth:`get_max_prompt_tokens`).
        """
        if self._mock_handler is not None or not COPILOT_SDK_AVAILABLE:
            return None
        # A routing selector (``auto`` / ``fusion`` / HydraFusion) is not a
        # model with one rate; only a workflow ``cost.pricing`` entry prices it.
        if is_routing_selector(model):
            return None
        try:
            await self._ensure_client_started()
            models = await self._session_client().list_models()
            by_id = {info.id: info for info in models}
        except Exception as e:
            logger.debug("Failed to list Copilot models for pricing of %r: %s", model, e)
            return None
        matched_id = match_model_id(model, by_id.keys())
        if matched_id is None:
            return None
        # getattr chains never raise, so the derivation below honors the
        # never-raises contract without a second try/except.
        token_prices = getattr(getattr(by_id[matched_id], "billing", None), "token_prices", None)
        if token_prices is None:
            return None
        batch_size = getattr(token_prices, "batch_size", None)
        input_price = getattr(token_prices, "input_price", None)
        output_price = getattr(token_prices, "output_price", None)
        # ``cache_price`` is the original single cached-token rate. Copilot SDK
        # >=1.0.9 deprecates it in favour of separate read and write rates, so
        # prefer those and keep the old field as the fallback — a model that
        # ships only the new fields would otherwise price cache reads at $0.00,
        # which is the same silent-wrong-number failure as #386 one field over.
        cache_read_price = getattr(token_prices, "cache_read_price", None)
        if not _is_finite_nonneg(cache_read_price):
            cache_read_price = getattr(token_prices, "cache_price", None)
        cache_write_price = getattr(token_prices, "cache_write_price", None)
        # Require a positive batch size and finite, non-negative input/output
        # prices. Missing or malformed values (None / negative / NaN / inf) mean
        # we can't produce a trustworthy cost, so fall back to the static table
        # rather than emitting a confident-wrong number. A genuine 0.0 rate is a
        # legitimately-free model and passes (ModelPricing(0, 0) encodes "free").
        if not isinstance(batch_size, int) or isinstance(batch_size, bool) or batch_size <= 0:
            return None
        if not _is_finite_nonneg(input_price):
            return None
        if not _is_finite_nonneg(output_price):
            return None

        from conductor.engine.pricing import ModelPricing

        def _per_mtok(credits_per_batch: float) -> float:
            # credits/batch → credits/token → credits/Mtok → USD/Mtok
            # (the code applies ``* 1_000_000`` then ``* USD_PER_CREDIT``).
            return (credits_per_batch / batch_size) * 1_000_000 * _COPILOT_USD_PER_CREDIT

        return ModelPricing(
            input_per_mtok=_per_mtok(input_price),
            output_per_mtok=_per_mtok(output_price),
            cache_read_per_mtok=(
                _per_mtok(cache_read_price) if _is_finite_nonneg(cache_read_price) else 0.0
            ),
            cache_write_per_mtok=(
                _per_mtok(cache_write_price) if _is_finite_nonneg(cache_write_price) else 0.0
            ),
        )

    async def list_models(self) -> list[str] | None:
        """Return the model ids advertised by the Copilot SDK.

        Queries ``client.list_models()`` and returns the ``id`` of every
        entry. Used by ``conductor doctor --models``.

        Returns ``None`` in mock-handler mode, when the SDK is unavailable,
        or when the SDK call fails — diagnostics must never raise.

        Catches ``Exception`` (not ``BaseException``) at the SDK boundary so
        ``asyncio.CancelledError``/``KeyboardInterrupt``/``SystemExit`` still
        propagate, mirroring :meth:`get_max_prompt_tokens`.
        """
        if self._mock_handler is not None or not COPILOT_SDK_AVAILABLE:
            return None
        try:
            await self._ensure_client_started()
            models = await self._session_client().list_models()
        except Exception as e:
            logger.debug("Failed to list Copilot models: %s", e)
            return None
        return [info.id for info in models]

    async def _validate_reasoning_effort_for_model(
        self, model: str, effort: ReasoningEffort
    ) -> None:
        """Validate ``effort`` against the model's advertised capabilities.

        Looks up the model via ``client.list_models()`` (resolving aliases via
        :func:`match_model_id`) and inspects the matched ``Model``'s
        ``supported_reasoning_efforts`` (a top-level field on ``Model``, not
        nested under ``capabilities`` — see :meth:`get_model_capabilities`).
        When that list is present and ``effort`` is not in it, raises
        :class:`ValidationError`.

        When the field is missing/``None`` (capability unknown), or when the
        model can't be matched, or when listing fails, validation is skipped
        — capability metadata must never block a workflow that the SDK might
        otherwise accept.

        Catches ``Exception`` (not ``BaseException``) at the SDK boundary so
        ``asyncio.CancelledError``/``KeyboardInterrupt``/``SystemExit`` still
        propagate. The broad catch is required because Copilot SDK >=0.3.0
        eagerly parses every entry in the ``models.list`` response with
        dataclass ``from_dict`` helpers that raise ``ValueError`` on any
        missing required field — e.g. ``ModelBilling`` requires ``multiplier``,
        and certain models (such as ``claude-opus-4.7-1m-internal``) ship a
        ``billing`` object without one, which kills the entire listing.

        Skipped entirely in mock-handler mode and when the SDK is not
        installed.
        """
        if self._mock_handler is not None or not COPILOT_SDK_AVAILABLE:
            return
        try:
            await self._ensure_client_started()
            models = await self._session_client().list_models()
        except Exception as e:
            logger.debug(
                "Failed to list Copilot models for reasoning_effort validation of %r: %s",
                model,
                e,
            )
            return
        by_id = {info.id: info for info in models}
        matched_id = match_model_id(model, by_id.keys())
        if matched_id is None:
            return
        info = by_id[matched_id]
        supported = getattr(info, "supported_reasoning_efforts", None)
        if supported is None:
            return
        if effort not in supported:
            raise ValidationError(
                f"Model {model!r} does not support reasoning_effort={effort!r}; "
                f"supported values: {sorted(supported)}",
                suggestion=(
                    "Choose an effort listed in the model's capabilities, "
                    "or pick a different model."
                ),
            )

    async def get_model_capabilities(self, model: str) -> ModelCapabilityInfo | None:
        """Return reasoning-effort support and context-window limits for ``model``.

        Implements the :meth:`AgentProvider.get_model_capabilities` hook (see
        #301). Queries ``client.list_models()`` (cached internally by the SDK),
        resolves aliases via :func:`match_model_id`, and reads:

        * ``supported_reasoning_efforts`` / ``default_reasoning_effort`` — both
          top-level fields on the matched ``Model`` (not nested under
          ``capabilities`` — see the fix in
          :meth:`_validate_reasoning_effort_for_model`).
        * ``capabilities.limits.max_prompt_tokens`` / ``max_output_tokens`` /
          ``max_context_window_tokens``.

        Returns ``None`` in mock-handler mode, when the SDK is unavailable,
        when no match is found, or when the SDK call fails — capability
        metadata must never block ``doctor`` or workflow execution.

        Catches ``Exception`` (not ``BaseException``) at the SDK boundary so
        ``asyncio.CancelledError``/``KeyboardInterrupt``/``SystemExit`` still
        propagate, mirroring :meth:`get_max_prompt_tokens`.
        """
        if self._mock_handler is not None or not COPILOT_SDK_AVAILABLE:
            return None
        try:
            await self._ensure_client_started()
            models = await self._session_client().list_models()
        except Exception as e:
            logger.debug("Failed to list Copilot models for capabilities of %r: %s", model, e)
            return None
        by_id = {info.id: info for info in models}
        matched_id = match_model_id(model, by_id.keys())
        if matched_id is None:
            return None
        info = by_id[matched_id]
        limits = getattr(info.capabilities, "limits", None)
        return ModelCapabilityInfo(
            supported_reasoning_efforts=getattr(info, "supported_reasoning_efforts", None),
            default_reasoning_effort=getattr(info, "default_reasoning_effort", None),
            max_prompt_tokens=getattr(limits, "max_prompt_tokens", None),
            max_output_tokens=getattr(limits, "max_output_tokens", None),
            max_context_window_tokens=getattr(limits, "max_context_window_tokens", None),
        )

    def _merge_mcp_servers(self, resolved_cwd: str, extra: dict[str, Any] | None) -> dict[str, Any]:
        """Combine workflow-declared and plugin-contributed MCP servers.

        Both go through :meth:`_stamp_cwd`'s rules, so a plugin's stdio
        server picks up the agent's working directory exactly as a
        workflow-declared one does. A name collision is refused rather
        than resolved by precedence — see
        :func:`~conductor.providers.base.refuse_mcp_server_clashes`.

        Args:
            resolved_cwd: Absolute working directory resolved by the engine.
            extra: Plugin-contributed servers for this call, or ``None``.

        Returns:
            A new mapping of server name to config dict, empty when
            neither source contributes anything.

        Raises:
            ProviderError: If a plugin server and a workflow server share
                a name.
        """
        if not extra:
            return self._mcp_servers_for_cwd(resolved_cwd)
        refuse_mcp_server_clashes(extra, self._mcp_servers)
        # Order is immaterial once clashes are refused: no key is overwritten.
        return self._stamp_cwd({**extra, **self._mcp_servers}, resolved_cwd)

    @staticmethod
    def _stamp_cwd(servers: dict[str, Any], resolved_cwd: str) -> dict[str, Any]:
        """Stamp ``working_directory`` onto every stdio server in ``servers``.

        Split out of :meth:`_mcp_servers_for_cwd` so plugin-contributed
        servers are stamped by the same rule rather than a second copy of
        it. Never mutates the input or its nested dicts, so parallel
        agents with different cwds cannot race each other.
        """
        stamped: dict[str, Any] = {}
        for name, config in servers.items():
            if isinstance(config, dict) and config.get("type") in ("stdio", "local", None):
                server_copy = dict(config)
                server_copy["working_directory"] = resolved_cwd
                stamped[name] = server_copy
            else:
                stamped[name] = config
        return stamped

    def _mcp_servers_for_cwd(self, resolved_cwd: str) -> dict[str, Any]:
        """Build a per-execution MCP server mapping stamped with ``resolved_cwd``.

        Stdio/local servers get a shallow-copied config with
        ``working_directory`` set (the SDK translates it to the spawned
        server's cwd). Remote (``http``/``sse``) servers are returned as-is —
        a working directory is meaningless for a remote process. The shared
        ``self._mcp_servers`` mapping and its nested dicts are never mutated,
        so parallel agents with different cwds cannot race each other.

        Args:
            resolved_cwd: Absolute working directory resolved by the engine
                (or ``os.getcwd()`` when the agent declares no working_dir).

        Returns:
            A new mapping of server name to config dict.
        """
        return self._stamp_cwd(self._mcp_servers, resolved_cwd)

    def _take_resume_session(
        self,
        agent: AgentDef,
        scope: InvocationIdentity | None,
        settings: dict[str, str | None],
    ) -> str | None:
        """Consume the session id this call may resume, if any.

        A scoped call (an engine invocation) consumes only the checkpoint
        record restored for exactly that invocation, and only resumes it when
        the recorded cwd, model, reasoning effort and context tier equal the
        current ones; unrecorded settings count as changed. An unscoped call
        uses the low-level :meth:`set_resume_session_ids` hook, once.

        The candidate is consumed before any await, so a later invocation can
        never reuse it, even when this call starts a fresh session.
        """
        if scope is None:
            return self._take_legacy_resume_session(agent, settings["cwd"])
        candidate = self._recovery.take(scope)
        if candidate is None:
            return None
        reason = settings_mismatch(candidate.settings, settings)
        if reason is None:
            return candidate.session
        if candidate.settings.get("cwd", settings["cwd"]) != settings["cwd"]:
            reason = (
                f"working directory changed from {candidate.settings.get('cwd')} "
                f"to {settings['cwd']}"
            )
        logger.warning(
            "Skipping resume of Copilot session %s for agent '%s' (%s): %s. "
            "Creating a new session.",
            candidate.session,
            agent.name,
            scope.describe(),
            reason,
        )
        return None

    def _take_legacy_resume_session(self, agent: AgentDef, resolved_cwd: str | None) -> str | None:
        """Consume a session id set by :meth:`set_resume_session_ids`, once."""
        resume_sid = self._resume_session_ids.pop(agent.name, None)
        recorded_cwd = self._resume_session_cwds.pop(agent.name, None)
        if resume_sid is None:
            return None
        # Resume is only valid when the session was originally created with
        # the same working directory: the SDK bakes cwd into the session's
        # workspace, so resuming under a different cwd would silently run
        # the agent in the wrong directory.
        if recorded_cwd is None:
            logger.info(
                "Resuming Copilot session %s for agent '%s' without a "
                "recorded working directory; checkpoint predates "
                "working_dir tracking, preserving legacy resume-by-id "
                "behavior with resolved cwd %s.",
                resume_sid,
                agent.name,
                resolved_cwd,
            )
        elif recorded_cwd != resolved_cwd:
            logger.warning(
                "Skipping resume of Copilot session %s for agent '%s': "
                "working directory changed from %s to %s. Creating a new session.",
                resume_sid,
                agent.name,
                recorded_cwd,
                resolved_cwd,
            )
            return None
        return resume_sid

    def restore_resume_records(self, records: Iterable[ResumeRecord]) -> None:
        """Restore checkpoint records of interrupted invocations.

        Each record can be consumed once, by the invocation it names.

        Args:
            records: Restored records; ones for other providers are ignored.
        """
        self._recovery.restore(records)

    def get_resume_records(self) -> list[ResumeRecord]:
        """Return sessions of unfinished invocations and unconsumed restored records.

        The engine keeps only the ones belonging to the checkpoint's current
        step; a call that returned a complete result is never included.
        """
        return self._recovery.export()

    def _report_model_mismatch(
        self,
        agent_name: str | None,
        agent_model: str | None,
        response: SDKResponse | None,
        event_callback: EventCallback | None,
    ) -> None:
        """Warn when a concrete configured model was not the model that answered.

        Routing selectors (Auto, Fusion) and composite turns legitimately
        answer with other models and are never reported. Attribution is
        unchanged: usage stays priced as :meth:`_attributed_model` decides.
        """
        configured = agent_model or self._default_model
        if (
            response is None
            or not configured
            or response.composite
            or is_routing_selector(configured)
            or is_composite_selector(configured)
        ):
            return
        observed = [name for name in response.models or (response.resolved_model,) if name]
        if not observed:
            return
        byok_prefix = f"{_BYOK_PROVIDER_NAME}/"

        def normalized(name: str) -> str:
            return name.removeprefix(byok_prefix).strip().casefold()

        if any(normalized(name) == normalized(configured) for name in observed):
            return
        label = f"agent '{agent_name}'" if agent_name else "a Copilot session"
        message = (
            f"Copilot answered {label} with model {', '.join(observed)}, "
            f"not the configured model {configured}"
        )
        logger.warning("%s", message)
        if event_callback is None:
            return
        try:
            event_callback(
                "agent_routing_warning",
                {
                    "agent_name": agent_name,
                    "message": message,
                    "reason": "model_mismatch",
                    "configured_model": configured,
                    "observed_models": observed,
                    "fallback_model": None,
                    "source_event": "assistant.usage",
                },
            )
        except Exception:
            logger.warning("Could not deliver Copilot model mismatch warning", exc_info=True)

    async def _resume_keyed_session(
        self, agent: AgentDef, slot: tuple[str, str], session_kwargs: dict[str, Any]
    ) -> Any | None:
        """Resume the session of a ``session_key`` slot with this agent's options.

        Unlike checkpoint recovery, a failed resume propagates: starting over
        silently would drop the context the key was written to keep.

        Returns:
            The resumed SDK session, or ``None`` when a new one must be created.

        Raises:
            ProviderError: If the slot's session was created with other access,
                or keeps a routing tier this agent would inherit.
        """
        self._refuse_inherited_routing_tier(agent, slot, session_kwargs)
        session_id = await self._take_keyed_session(
            agent, slot, _access_fingerprint(session_kwargs)
        )
        if session_id is None:
            return None
        session = await self._session_client().resume_session(
            session_id, **_sdk_session_options(_keyed_resume_options(session_kwargs))
        )
        logger.info(
            "Resumed Copilot session %s for session_key '%s' (agent '%s')",
            session_id,
            slot[0],
            agent.name,
        )
        return session

    def _keyed_entry(self, slot: tuple[str, str]) -> _KeyedSession | None:
        """Return the slot's session: this run's, else one from a checkpoint."""
        return self._keyed_sessions.get(slot) or self._keyed_resume_sessions.get(slot)

    def _refuse_inherited_routing_tier(
        self, agent: AgentDef, slot: tuple[str, str], session_kwargs: dict[str, Any]
    ) -> None:
        """Refuse a routed agent that would run on an earlier agent's tier.

        The runtime restores a Fusion or Auto tier the resume leaves out, and
        clearing it takes the session out of Fusion.

        Raises:
            ProviderError: If the session has a tier and this agent sets none.
        """
        entry = self._keyed_entry(slot)
        if (
            entry is None
            or not entry.has_routing_tier
            or session_kwargs.get("capi") is not None
            or not accepts_routing_tier(session_kwargs.get("model"))
        ):
            return
        raise ProviderError(
            f"Agent '{agent.name}' shares session_key={slot[0]!r} with an earlier execution "
            f"that set a Fusion or Auto tier, but sets no fusion_tier or auto_tier itself. A "
            f"continued Copilot session would keep the earlier tier, so it is not resumed.",
            suggestion=(
                "Set the tier on every agent sharing the key whose model is 'fusion' or "
                "'auto', or use a different session_key."
            ),
            is_retryable=False,
        )

    async def _take_keyed_session(
        self, agent: AgentDef, slot: tuple[str, str], access: str
    ) -> str | None:
        """Return the session id to resume for a ``session_key`` slot, if usable.

        A session recorded this run takes precedence over one restored from a
        checkpoint. The current execution's access must equal the access the
        session was created with. A session the runtime reports as missing
        (``get_session_metadata`` returns ``None``) is dropped with a warning
        and a fresh session starts; any other lookup failure propagates.

        Raises:
            ProviderError: If the access fingerprints differ.
        """
        entry = self._keyed_entry(slot)
        if entry is None:
            return None
        session_id = entry.session_id
        if entry.access != access:
            raise ProviderError(
                f"Agent '{agent.name}' shares session_key={slot[0]!r} under working "
                f"directory {slot[1]!r} with an earlier execution whose tools, MCP "
                f"servers, skills or plugins differ, or only one of the two sets a "
                f"reasoning effort. A continued Copilot session could keep the earlier "
                f"execution's access or effort, so it is not resumed.",
                suggestion=(
                    "Give agents that share a session_key the same tools, MCP servers, "
                    "skills and plugins, and set reasoning.effort on all of them or on "
                    "none, or use a different session_key. 'conductor validate' reports "
                    "agents that differ in tools, skills, plugins or a missing effort."
                ),
                is_retryable=False,
            )
        await self._release_attached_session(session_id)
        metadata = await self._session_client().get_session_metadata(session_id)
        if metadata is None:
            logger.warning(
                "Copilot session %s for session_key '%s' could not be found under %s; "
                "starting a fresh session.",
                session_id,
                slot[0],
                slot[1],
            )
            self._keyed_sessions.pop(slot, None)
            self._keyed_resume_sessions.pop(slot, None)
            return None
        return session_id

    async def _release_attached_session(self, session_id: str) -> None:
        """Disconnect the handle still attached to ``session_id``, if any.

        One is left when an earlier disconnect failed or was cancelled, or when
        a partial execution kept its session for a guidance follow-up that never
        came. Its tools and MCP servers may still be running, so a failure
        propagates and the session is not resumed. The handle is then kept, and
        the next attempt releases it again.
        """
        held = self._attached_keyed_sessions.get(session_id)
        if held is None:
            return
        await self._disconnect_session(held)
        if self._interrupted_session is held:
            self._interrupted_session = None

    async def _disconnect_session(self, session: Any) -> None:
        """Disconnect ``session`` and forget its keyed handle once that succeeds."""
        await session.disconnect()
        session_id = getattr(session, "session_id", None)
        if session_id is not None and self._attached_keyed_sessions.get(session_id) is session:
            del self._attached_keyed_sessions[session_id]

    def get_session_ids(self) -> dict[str, str]:
        """Return a copy of the compatibility map of agent names to session IDs.

        Automatic checkpoint recovery uses :class:`ResumeRecord`, not this map.
        Explicit ``session_key`` sessions are added under
        ``copilot:["<key>", "<cwd>", "<access>"]``, restored entries included,
        so a checkpoint taken before a keyed agent runs again keeps them.
        """
        ids = self._session_ids.copy()
        for (key, cwd), entry in {**self._keyed_resume_sessions, **self._keyed_sessions}.items():
            access = entry.checkpoint_access()
            raw_key = f"{COPILOT_SESSION_KEY_NAMESPACE}{json.dumps([key, cwd, access])}"
            ids[raw_key] = entry.session_id
        return ids

    def set_resume_session_ids(self, ids: dict[str, str]) -> None:
        """Install one-shot compatibility candidates for unscoped calls.

        Scoped automatic recovery uses :meth:`restore_resume_records` instead.
        Namespaced ``session_key`` entries seed the keyed map; malformed ones
        are skipped rather than raising, since the field is shared.
        """
        legacy: dict[str, str] = {}
        keyed: dict[tuple[str, str], _KeyedSession] = {}
        for raw_key, session_id in ids.items():
            if not raw_key.startswith(COPILOT_SESSION_KEY_NAMESPACE):
                legacy[raw_key] = session_id
                continue
            parsed = _parse_keyed_entry(raw_key)
            if parsed is None or not isinstance(session_id, str):
                logger.debug("Ignoring malformed Copilot session map entry %r", raw_key)
                continue
            key, cwd, access = parsed
            keyed[(key, cwd)] = _KeyedSession(
                session_id,
                access.removesuffix(_ROUTING_TIER_MARK),
                access.endswith(_ROUTING_TIER_MARK),
            )
        self._resume_session_ids = legacy
        self._keyed_resume_sessions = keyed

    def get_session_cwds(self) -> dict[str, str]:
        """Return a copy of the compatibility map of agent names to directories.

        Automatic checkpoint recovery stores directories in :class:`ResumeRecord`.
        """
        return self._session_cwds.copy()

    def set_resume_session_cwds(self, cwds: dict[str, str]) -> None:
        """Install directory guards for one-shot unscoped compatibility candidates.

        Missing directories permit resume by ID; automatic recovery instead
        validates the settings in :class:`ResumeRecord`.
        """
        self._resume_session_cwds = dict(cwds)

    def get_interrupted_session(self) -> Any | None:
        """Get the session handle kept alive after a mid-agent interrupt.

        Returns:
            The Copilot SDK session if one was interrupted, None otherwise.
            The session handle is cleared after retrieval.
        """
        session = self._interrupted_session
        self._interrupted_session = None
        return session

    def get_call_history(self) -> list[dict[str, Any]]:
        """Get the history of execute calls.

        This is useful for testing to verify that agents were
        called with the expected parameters.

        Returns:
            List of call records with agent_name, prompt, context, tools, model.
        """
        return self._call_history.copy()

    def get_retry_history(self) -> list[dict[str, Any]]:
        """Get the history of retry attempts.

        This is useful for testing retry behavior.

        Returns:
            List of retry records with attempt, agent_name, error, is_retryable, delay.
        """
        return self._retry_history.copy()

    def clear_call_history(self) -> None:
        """Clear the call history."""
        self._call_history.clear()

    def clear_retry_history(self) -> None:
        """Clear the retry history."""
        self._retry_history.clear()

    def set_retry_config(self, config: RetryConfig) -> None:
        """Update the retry configuration.

        Args:
            config: New retry configuration.
        """
        self._retry_config = config
