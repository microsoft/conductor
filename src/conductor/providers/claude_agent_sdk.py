"""Claude Agent SDK provider — delegates agentic loop to the claude-agent-sdk package."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import inspect
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import traceback
import types
import unicodedata
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, assert_never, cast, get_args
from uuid import uuid4

from conductor.billing import BillingMode
from conductor.exceptions import ProviderError, suppress_failure_routing
from conductor.execution.types import ManagedWorkspaceContext, ProcessLaunchSpec, ShutdownResult
from conductor.install_hint import install_command
from conductor.providers._schema import (
    SchemaDepthError,
    build_json_schema_field,
    build_json_schema_properties,
)
from conductor.providers.base import (
    AgentOutput,
    AgentProvider,
    EventCallback,
    ModelCapabilityInfo,
    refuse_mcp_server_clashes,
)
from conductor.providers.capabilities import ProviderCapabilities
from conductor.providers.reasoning import ReasoningEffort, resolve_reasoning_effort
from conductor.session_resume import CLAUDE_SESSION_KEY_NAMESPACE

if TYPE_CHECKING:
    from claude_agent_sdk import SdkPluginConfig  # ty: ignore[unresolved-import]

    from conductor.config.schema import AgentDef, OutputField
    from conductor.skills import SkillPlugin

try:
    # ``ClaudeSDKClient`` rather than the one-shot ``query()`` helper, and the
    # reason is cleanup rather than features. ``query()`` ends its own stream
    # from inside the ``__anext__`` the caller is awaiting -- on a parse error
    # or a read error its ``finally`` runs the whole SDK teardown there -- so
    # pre-empting a blocked read could cancel ``transport.close()`` half-way,
    # leaving the CLI running but discarded from the SDK's child registry with
    # no handle left to finish the job. The client exposes ``disconnect()``, so
    # shutdown becomes something this provider owns and can shield.
    from claude_agent_sdk import (  # ty: ignore[unresolved-import]
        AgentDefinition,
        ClaudeAgentOptions,
        ClaudeSDKClient,
    )

    class _OwnedClaudeClient(ClaudeSDKClient):
        """Begin custody teardown before every public native disconnect."""

        resource: _ManagedClaudeResource

        async def disconnect(self) -> None:
            match sys.exc_info()[1]:
                case (Exception() | asyncio.CancelledError()) as primary:
                    self.resource.primary_error = primary
                case BaseException() | None:
                    pass
                case unreachable:
                    assert_never(unreachable)
            self.resource.begin_teardown()
            await super().disconnect()

    _managed_client_type: type[_OwnedClaudeClient] | None = _OwnedClaudeClient
    CLAUDE_AGENT_SDK_AVAILABLE = True
except ImportError:
    CLAUDE_AGENT_SDK_AVAILABLE = False
    ClaudeSDKClient: Any = None
    _managed_client_type = None
    ClaudeAgentOptions: Any = None
    AgentDefinition: Any = None

try:
    # Separate try from the required symbols above so a missing lookup helper
    # degrades the session_key transcript guard rather than disabling the whole
    # provider. The minimum supported SDK exports both, and one import
    # statement binds both or neither. The
    # reachable failure is upstream moving ``project_key_for_directory``, which
    # is re-exported from ``_internal.session_store`` — hence the one-time
    # warning in ``__init__`` (see :func:`_warn_if_session_lookup_unavailable`),
    # without which continuity would silently never resume again.
    from claude_agent_sdk import (  # ty: ignore[unresolved-import]
        get_session_info,
        project_key_for_directory,
    )
except ImportError:  # pragma: no cover - both symbols exist at our SDK floor
    get_session_info: Any = None
    project_key_for_directory: Any = None

logger = logging.getLogger(__name__)

ClaudeAuthMode = Literal["auto", "subscription", "api_key"]
InferredClaudeAuthMode = Literal["subscription", "api_key"]


# Cloud-backend selectors. Inherited nonblank, they would route an explicit
# ``auth_mode`` to Bedrock/Vertex/Foundry instead of the requested credential,
# so both explicit modes refuse them (see ``_check_auth_readiness``) rather
# than blanking them silently. They stay in the pinned-blank set below as well,
# which covers a selector the parent sets only *after* the snapshot.
_CLOUD_BACKEND_SELECTORS: Final[tuple[str, ...]] = (
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
)

# Credential and backend selectors an explicit ``auth_mode`` pins blank in the
# child environment. Blank rather than absent: the SDK spreads
# ``ClaudeAgentOptions.env`` over a *live* copy of ``os.environ`` (0.2.87,
# ``_internal/transport/subprocess_cli.py``) and cannot delete an inherited
# key, so omitting a key would let the parent's value through; the bundled CLI
# treats an empty value as unset. Pinned unconditionally, not only when the
# snapshot carried them, so a variable set in the parent *after* the snapshot
# cannot reach the child either.
_EXPLICIT_MODE_NEUTRALIZED: Final[tuple[str, ...]] = (
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    *_CLOUD_BACKEND_SELECTORS,
)
_NEUTRALIZED_BY_MODE: Final[dict[str, tuple[str, ...]]] = {
    "auto": (),
    "subscription": ("ANTHROPIC_API_KEY", *_EXPLICIT_MODE_NEUTRALIZED),
    "api_key": _EXPLICIT_MODE_NEUTRALIZED,
}


@dataclasses.dataclass(frozen=True)
class EffectiveAuthContext:
    """Immutable authentication context captured once per provider operation.

    ``__post_init__`` copies ``env_snapshot`` and both source sequences into
    read-only containers, so the context is isolated from its caller and from
    later ``os.environ`` changes whatever mapping or sequence it was given.
    ``finalized_child_env`` is derived from the snapshot once, by applying the
    requested mode's neutralizations, and is the single environment both the
    ``claude auth status --json`` probe and ``ClaudeAgentOptions.env`` receive.
    ``setting_sources`` is likewise the single tier selection both receive, so
    the probe cannot be satisfied by a settings tier the session never loads.

    Both environment fields are excluded from ``repr`` because they hold
    credentials; nothing may log, serialize, or render them.

    Attributes:
        env_snapshot: Copy of the inherited environment at capture time.
        resolved_cwd: Working directory for the probe and the SDK session.
        setting_sources: Settings tiers this operation's probe and session
            load — the provider's tiers, or ``()`` for an agent that opted out
            with ``skills: []``.
        cli_path: CLI resolved without spawning it, or ``None`` if absent.
        auth_mode: Requested authentication mode.
        configured_setting_sources: The provider's configured tiers, before any
            per-agent opt-out. Explicit modes are refused on these, so a
            contradictory configuration fails for every agent rather than only
            for those that happen not to load a tier. Defaults to
            ``setting_sources``.
        finalized_child_env: ``env_snapshot`` with the mode's neutralizations.
    """

    env_snapshot: Mapping[str, str] = dataclasses.field(repr=False)
    resolved_cwd: str
    setting_sources: tuple[SettingSource, ...]
    cli_path: Path | None
    auth_mode: ClaudeAuthMode
    configured_setting_sources: tuple[SettingSource, ...] | None = None
    finalized_child_env: Mapping[str, str] = dataclasses.field(init=False, repr=False)

    def __post_init__(self) -> None:
        snapshot = dict(self.env_snapshot)
        finalized = dict(snapshot)
        for name in _NEUTRALIZED_BY_MODE[self.auth_mode]:
            finalized[name] = ""
        # Frozen dataclass: normalising a field in place needs object.__setattr__.
        object.__setattr__(self, "env_snapshot", types.MappingProxyType(snapshot))
        object.__setattr__(self, "setting_sources", tuple(self.setting_sources))
        configured = self.configured_setting_sources
        object.__setattr__(
            self,
            "configured_setting_sources",
            self.setting_sources if configured is None else tuple(configured),
        )
        object.__setattr__(self, "finalized_child_env", types.MappingProxyType(finalized))

    def inherited_cloud_selectors(self) -> list[str]:
        """Names (never values) of cloud-backend selectors inherited nonblank."""
        return [
            name for name in _CLOUD_BACKEND_SELECTORS if self.env_snapshot.get(name, "").strip()
        ]

    def overridden_credentials(self) -> list[str]:
        """Names (never values) of inherited, nonblank variables the mode blanks."""
        return [
            name
            for name in _NEUTRALIZED_BY_MODE[self.auth_mode]
            if self.env_snapshot.get(name, "").strip()
        ]


@dataclasses.dataclass(frozen=True)
class ClaudeAuthStatus:
    requested_mode: ClaudeAuthMode
    inferred_mode: InferredClaudeAuthMode
    ready: bool
    auth_method: str | None = None
    api_provider: str | None = None
    subscription_type: str | None = None
    api_key_source: str | None = None
    error: str | None = None


# Fixture-attested only (tests/test_cli/test_doctor.py:279); not measured against a live
# Claude CLI session. Live CLI integration coverage must confirm this value before it is
# trusted; if a live session reports something else, derivation degrades to "unknown", never
# silently wrong.
_FIRST_PARTY_API_PROVIDER: Final = "firstParty"


def _derive_billing(
    context: EffectiveAuthContext, status: ClaudeAuthStatus
) -> tuple[BillingMode, str]:
    """Return ``(billing_mode, reason)`` for one execution; ``reason`` is a fixed code.

    Evidence-based and conservative: a known mode is returned only when the child's actual
    environment, settings tiers, and probe fields all point one way. ``inferred_mode`` is
    used only to cross-check that this function and ``_check_auth_readiness`` still agree.
    ``apiProvider`` is used only to *exclude* a non-first-party backend; it never identifies
    how the CLI authenticated. Reads environment values for presence only; never returns,
    logs, or stores one.
    """
    if not status.ready:
        return "unknown", "not_ready"
    env = context.finalized_child_env  # what the child really receives

    def present(name: str) -> bool:
        return bool(env.get(name, "").strip())

    # Routes that bill somewhere Conductor cannot see.
    if any(present(name) for name in _CLOUD_BACKEND_SELECTORS):
        return "unknown", "cloud_backend_selector"
    if present("ANTHROPIC_AUTH_TOKEN"):
        return "unknown", "gateway_token"
    if present("ANTHROPIC_BASE_URL"):
        return "unknown", "custom_endpoint"
    # A settings tier can inject a credential or backend after the child env is built.
    if context.setting_sources:
        return "unknown", "settings_tier"

    if present("ANTHROPIC_API_KEY"):
        if present("CLAUDE_CODE_OAUTH_TOKEN"):
            return "unknown", "competing_credentials"  # CLI precedence not proven
        if status.inferred_mode != "api_key":
            return "unknown", "inferred_mode_mismatch"
        return "metered_api", "api_key"

    # No API key reaches the child: subscription only on positive login evidence.
    if status.inferred_mode != "subscription":
        return "unknown", "inferred_mode_mismatch"
    if status.api_key_source is not None:
        return "unknown", "api_key_source_reported"
    if status.api_provider is not None and status.api_provider != _FIRST_PARTY_API_PROVIDER:
        return "unknown", "non_first_party_backend"
    if not (status.subscription_type or "").strip():
        return "unknown", "no_subscription_evidence"  # e.g. a Console login
    return "subscription", "first_party_login"


_CLAUDE_AUTH_TIMEOUT: Final[float] = 5.0
_MODEL_LISTING_TIMEOUT: Final[float] = 10.0
_AUTH_STATUS_WHITELIST: Final[frozenset[str]] = frozenset(
    {"loggedIn", "authMethod", "apiProvider", "subscriptionType", "apiKeySource"}
)


def _read_usage(usage: dict[str, Any]) -> tuple[int, int, int, int, int | None]:
    """Split an Anthropic-shaped usage dict into cache-inclusive prompt buckets.

    Unlike Copilot and pydantic-ai, this SDK reports cached prompt tokens
    *outside* its own ``input_tokens``. The first element folds them back in so
    it honours the cross-provider ``AgentOutput.input_tokens`` contract ("total
    prompt, cache buckets included"), and the buckets are returned alongside so
    ``calculate_cost`` can subtract them back out and price each physical token
    exactly once.

    Parsing the three keys in one place is deliberate: reading them inline at
    each accumulation site is what let their ``.get()`` defaults drift apart
    and double-count the cache.

    Args:
        usage: Anthropic-shaped usage mapping from an SDK message.

    Returns:
        ``(prompt_tokens_inclusive, cache_read, cache_write, output_tokens, 1h_writes)``.
    """
    cache_read = usage.get("cache_read_input_tokens", 0)
    cache_write = usage.get("cache_creation_input_tokens", 0)
    prompt_inclusive = usage.get("input_tokens", 0) + cache_read + cache_write
    creation = usage.get("cache_creation")
    one_hour = creation.get("ephemeral_1h_input_tokens") if isinstance(creation, Mapping) else None
    if isinstance(one_hour, int) and not isinstance(one_hour, bool) and one_hour >= 0:
        one_hour = min(one_hour, cache_write)
    elif isinstance(creation, Mapping):
        five_minutes = creation.get("ephemeral_5m_input_tokens")
        if (
            isinstance(five_minutes, int)
            and not isinstance(five_minutes, bool)
            and 0 <= five_minutes <= cache_write
        ):
            one_hour = cache_write - five_minutes
        else:
            one_hour = None
    else:
        one_hour = None
    return prompt_inclusive, cache_read, cache_write, usage.get("output_tokens", 0), one_hour


def _model_listing_id(row: Mapping[str, Any]) -> str | None:
    """Prefer a canonical wire ID, never a display name or an unresolved alias."""
    for key in ("resolvedModel", "id", "value"):
        value = row.get(key)
        if (
            isinstance(value, str)
            and re.fullmatch(
                r"claude-(?:(?:opus|sonnet|haiku|fable|instant)(?:[.-][a-z0-9]+)+|"
                r"[0-9]+(?:[.-][a-z0-9]+)*)",
                value.strip(),
            )
            and re.search(r"\d", value)
        ):
            return value.strip()
    return None


def _model_token_limit(row: Mapping[str, Any], *keys: str) -> int | None:
    """Return an explicitly reported positive token limit."""
    for key in keys:
        value = row.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return None


def _build_sdk_agents(custom_agents: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    """Translate plugin subagent specs into SDK ``AgentDefinition`` objects.

    The specs arrive in the Copilot SDK's ``CustomAgentConfig`` shape —
    :class:`~conductor.plugins.agents.PluginAgent` renders one canonical
    form and each provider adapts it, rather than the plugin layer
    growing a per-provider renderer.

    ``AgentDefinition`` has no ``name`` field: the SDK keys the mapping
    by name instead. ``infer`` has no counterpart and is dropped — it is
    Copilot's switch for "may the model dispatch to this", which is
    unconditionally true for a plugin agent Conductor registered on
    purpose.

    Args:
        custom_agents: Specs from the executor, or ``None``.

    Returns:
        A name-keyed mapping for ``ClaudeAgentOptions.agents``, or
        ``None`` when there are none. ``None`` rather than ``{}``
        deliberately: unlike ``skills``, an empty mapping here has no
        opt-out meaning, so leaving the field at its default keeps the
        option out of the request entirely.
    """
    if not custom_agents:
        return None
    if AgentDefinition is None:
        raise ProviderError(
            "Plugin subagents were requested but the installed claude-agent-sdk "
            "does not provide AgentDefinition.",
            suggestion="Upgrade claude-agent-sdk, or run this agent on 'copilot'.",
            is_retryable=False,
        )
    agents: dict[str, Any] = {}
    for spec in custom_agents:
        name = spec["name"]
        if spec.get("tools") is not None:
            # A plugin's ``tools:`` frontmatter is written in its authoring
            # CLI's vocabulary. Copilot writes ``read`` / ``execute``; this
            # CLI's identifiers are ``Read`` / ``Bash``. Conductor searches
            # both CLIs' install roots and recognises both manifest
            # conventions, so a Copilot-authored plugin genuinely arrives
            # here — and forwarding its list unchanged hands the subagent a
            # tool set containing no valid identifier. Dropping the list
            # instead would silently widen the agent to the session default.
            # Both are wrong, and the same reasoning already refuses a
            # narrowing per-server MCP filter and the per-agent allowlist.
            raise ProviderError(
                f"Plugin subagent '{name}' declares tools={spec['tools']!r}, which "
                f"claude-agent-sdk cannot honour — a plugin's tool names are written "
                f"in its authoring CLI's vocabulary and do not translate to Claude CLI "
                f"tool IDs.",
                suggestion=(
                    f"Set 'agents: false' on the plugin shipping '{name}', remove the "
                    f"'tools:' line from its agent definition to inherit the session "
                    f"default, or run this agent on 'copilot'."
                ),
                is_retryable=False,
            )
        agents[name] = AgentDefinition(
            description=spec["description"],
            prompt=spec["prompt"],
        )
    return agents


def _build_field_schema(field: OutputField, depth: int = 0) -> dict[str, Any]:
    """Thin delegate to the shared JSON-Schema field builder.

    Keep this entry point intact because tests import it directly. Depth
    errors from the core are translated to the historical ProviderError
    message so downstream assertions stay stable.
    """
    try:
        return build_json_schema_field(field, depth=depth, max_depth=10)
    except SchemaDepthError as exc:
        # Pinned message: downstream tests assert the exact text.
        raise ProviderError("Output schema nesting exceeds 10 levels") from exc


def _build_properties(fields: dict[str, OutputField], depth: int = 0) -> dict[str, Any]:
    """Thin delegate to the shared JSON-Schema properties builder."""
    try:
        return build_json_schema_properties(fields, depth=depth, max_depth=10)
    except SchemaDepthError as exc:
        # Pinned message: downstream tests assert the exact text.
        raise ProviderError("Output schema nesting exceeds 10 levels") from exc


def _build_output_format(output: dict[str, OutputField]) -> dict[str, Any]:
    """Build the ``output_format`` payload passed to ``ClaudeAgentOptions``.

    The SDK expects a wrapping ``{"type": "json_schema", "schema": ...}`` object
    around the actual JSON-Schema document. All declared fields are marked
    required in the schema sent to the SDK. Conductor does not currently
    validate the SDK's returned content against this schema — a missing
    key produces a dict with that key absent rather than a hard failure.
    If schema validation is added later, revisit this default.
    """
    return {
        "type": "json_schema",
        "schema": {
            "type": "object",
            "properties": _build_properties(output),
            "required": list(output.keys()),
        },
    }


# Tool preset granted to an agent that omits `tools:` ONLY when the workflow
# opted in with ``runtime.provider.native_tools: claude_code``. This mirrors the
# SDK's `claude_code` preset (filesystem, bash, web, etc.) — the same behavior
# the user gets when running the `claude` CLI directly. It is selected from the
# RAW ``agent.tools is None`` signal, NOT from the executor's resolved list: for
# an agent that declares no `tools:`, the executor returns the workflow-tools
# copy, which is empty only when the workflow declares no `tools:`.
#
# The default is ``native_tools: none``, which grants no built-ins at all. An
# omitted ``tools:`` used to reach this preset implicitly; that made every
# agent on this provider a filesystem/shell/web agent without the workflow
# ever saying so.
_DEFAULT_TOOL_PRESET: dict[str, str] = {"type": "preset", "preset": "claude_code"}

# Built-in Claude Code tools granted to an agent that omits ``tools:``.
# ``"none"`` is the secure default; ``"claude_code"`` is the explicit opt-in.
ClaudeNativeTools = Literal["none", "claude_code"]

_NATIVE_TOOLS_VALUES: Final[frozenset[str]] = frozenset({"none", "claude_code"})

# Permission mode paired with an empty built-in tool set. "Deny anything not
# pre-approved by allow rules" (SDK ``query.py``), which is what makes an
# MCP-only agent workable without ``bypassPermissions``: the declared servers
# are pre-approved by name in ``allowed_tools`` and nothing else is. Present in
# the SDK's ``PermissionMode`` literal since 0.1.51, well below this project's
# minimum supported SDK version.
_DENY_UNAPPROVED_PERMISSION_MODE: Final[str] = "dontAsk"

# Native CLI tool that loads an enabled skill on demand. An explicit
# ``tools: []`` sends ``--tools ""`` (empty base tool set), which would leave a
# declared skill unreachable, so this one tool is granted back when skills are
# enabled.
_SKILL_TOOL: Final[str] = "Skill"

# Keys ``_translate_mcp_servers`` can carry onto the SDK's config shapes.
# ``tools`` and ``timeout`` are handled explicitly above (refused / warned),
# so they count as recognised even though they are not forwarded.
_STDIO_KEYS: Final[frozenset[str]] = frozenset(
    {"type", "command", "args", "env", "tools", "timeout"}
)
_REMOTE_KEYS: Final[frozenset[str]] = frozenset({"type", "url", "headers", "tools", "timeout"})

# Display-only previews for the verbose CLI pretty-printer (NOT surfaced
# in events — see ``_TOOL_RESULT_PREVIEW_LEN`` below for the on-the-wire
# truncation).
_VERBOSE_ARG_PREVIEW_LEN: Final[int] = 200
_VERBOSE_RESULT_PREVIEW_LEN: Final[int] = 200
_REASONING_PREVIEW_LEN: Final[int] = 150

# ``_TOOL_RESULT_PREVIEW_LEN`` is load-bearing: it is the upper limit the
# dashboard and JSONL stream observe for ``agent_tool_complete`` results.
# Changing it changes what every downstream consumer sees.
_TOOL_RESULT_PREVIEW_LEN: Final[int] = 500

# Default SDK-recognized model when neither the agent nor the workflow sets
# one. The string must match a model alias accepted by the upstream
# ``claude-agent-sdk`` package; revalidate when bumping the upstream pin
# in pyproject.toml.
_DEFAULT_MODEL: Final[str] = "claude-sonnet-4-6"

# The CLI reads this variable ahead of ``--effort``: a level set here replaces
# the flag's, and ``unset``/``auto`` suppresses effort entirely. Pinned to the
# resolved level whenever one is set (see ``_execute_session``).
_EFFORT_ENV_VAR: Final[str] = "CLAUDE_CODE_EFFORT_LEVEL"

_ALL_EFFORT_LEVELS: Final[tuple[ReasoningEffort, ...]] = get_args(ReasoningEffort)

# Models whose effort support the CLI hard-codes, keyed (family, major, minor).
# Transcribed from the CLI bundled with claude-agent-sdk 0.2.121 (Claude Code
# 2.1.212). The CLI never rejects an unsupported level: on these models it drops
# ``--effort`` entirely, and it downgrades an unsupported ``max`` or ``xhigh`` to
# ``high``. Claude 3.x models take no effort either; see
# ``_unsupported_effort_levels``. Re-check after an SDK bump.
_ClaudeModelKey = tuple[str, int, int]
_NO_EFFORT_MODELS: Final[frozenset[_ClaudeModelKey]] = frozenset(
    {("opus", 4, 0), ("opus", 4, 1), ("sonnet", 4, 0), ("sonnet", 4, 5), ("haiku", 4, 5)}
)
_NO_MAX_EFFORT_MODELS: Final[frozenset[_ClaudeModelKey]] = _NO_EFFORT_MODELS | {("opus", 4, 5)}
_NO_XHIGH_EFFORT_MODELS: Final[frozenset[_ClaudeModelKey]] = _NO_MAX_EFFORT_MODELS | {
    ("opus", 4, 6),
    ("sonnet", 4, 6),
}
# Searched, not matched, so provider-qualified ids (``us.anthropic.claude-…``,
# ``claude-…@20250929``) resolve too. The minor version is one or two digits
# not followed by another digit, so a dated id such as
# ``claude-opus-4-20250514`` reads as 4.0 rather than 4.20.
_CLAUDE_MODEL_VERSION: Final[re.Pattern[str]] = re.compile(
    r"claude-(opus|sonnet|haiku)-(\d+)(?:-(\d{1,2})(?!\d))?"
)


def _unsupported_effort_levels(model: str) -> frozenset[ReasoningEffort]:
    """Return the effort levels the ``claude`` CLI would not honor on ``model``.

    Empty for aliases (``sonnet``, ``opus``) and unrecognized ids: the CLI
    resolves those itself, possibly through ``ANTHROPIC_DEFAULT_*_MODEL``, so
    only explicit model ids can be checked here.
    """
    lowered = model.lower()
    if "claude-3-" in lowered:
        return frozenset(_ALL_EFFORT_LEVELS)
    match = _CLAUDE_MODEL_VERSION.search(lowered)
    if match is None:
        return frozenset()
    key = (match[1], int(match[2]), int(match[3] or 0))
    if key in _NO_EFFORT_MODELS:
        return frozenset(_ALL_EFFORT_LEVELS)
    unsupported: set[ReasoningEffort] = set()
    if key in _NO_MAX_EFFORT_MODELS:
        unsupported.add("max")
    if key in _NO_XHIGH_EFFORT_MODELS:
        unsupported.add("xhigh")
    return frozenset(unsupported)


def _refuse_unsupported_effort(agent: AgentDef, model: str, effort: ReasoningEffort | None) -> None:
    """Refuse an effort level the CLI would silently drop or downgrade on ``model``.

    Raises:
        ProviderError: Non-retryable, when ``effort`` is a known-unsupported
            level for ``model``.
    """
    if effort is None:
        return
    unsupported = _unsupported_effort_levels(model)
    if effort not in unsupported:
        return
    source = (
        "reasoning.effort" if agent.reasoning is not None else "runtime.default_reasoning_effort"
    )
    if len(unsupported) == len(_ALL_EFFORT_LEVELS):
        consequence = "that model takes no effort level, so the claude CLI would ignore it"
        suggestion = f"Remove {source} for this agent, or use a model that supports effort."
    else:
        supported = ", ".join(level for level in _ALL_EFFORT_LEVELS if level not in unsupported)
        consequence = (
            f"the claude CLI does not support {effort!r} on that model and would run it at "
            "'high' instead"
        )
        suggestion = f"Use one of {supported} with this model, or a model that supports {effort!r}."
    raise ProviderError(
        f"Agent '{agent.name}' resolves {source}={effort!r} on model {model!r}, but {consequence}.",
        suggestion=suggestion,
        is_retryable=False,
    )


# Claude Code settings tiers, mirroring the SDK's own `SettingSource`. Kept as
# a local alias rather than imported so the narrowing survives when the SDK is
# absent (the ImportError fallback binds its symbols to `Any`).
SettingSource = Literal["user", "project", "local"]

# Sentinel meaning "expose every tool this server offers" in
# ``MCPServerDef.tools``. Any other value is a narrowing filter the SDK has no
# way to express — see :func:`_translate_mcp_servers`.
_ALL_TOOLS: Final[str] = "*"

# Prefix for our entries in the checkpoint session map, a flat dict shared by
# every provider — see :meth:`ClaudeAgentSdkProvider.get_session_ids`. Shared
# with resume, which keeps these explicit entries and drops bare agent names.
_SESSION_KEY_NAMESPACE: Final[str] = CLAUDE_SESSION_KEY_NAMESPACE

# Message types whose ``session_id`` is the conversation's own. Hook and other
# auxiliary frames carry unrelated ids — see the capture site in ``execute``.
_SESSION_ID_MESSAGES: Final[frozenset[str]] = frozenset({"AssistantMessage", "ResultMessage"})

# One warning per process, not per provider construction — see
# :func:`_warn_if_session_lookup_unavailable`.
_SESSION_LOOKUP_WARNED = False


def _warn_if_session_lookup_unavailable() -> None:
    """Warn once when the SDK stops exporting the session-lookup symbols.

    Without them :meth:`ClaudeAgentSdkProvider._resolve_resume_session` can
    never verify a transcript, so it returns ``None`` on every call and each
    keyed execution silently starts a fresh session — the exact outcome
    ``session_key`` exists to prevent. A ``logger.debug`` there does not reach
    anyone: Conductor installs no logging handlers, so DEBUG is never printed.
    Warned at construction rather than per execution so a broken build is
    reported once, before the first agent runs.
    """
    global _SESSION_LOOKUP_WARNED
    if _SESSION_LOOKUP_WARNED:
        return
    _SESSION_LOOKUP_WARNED = True
    logger.warning(
        "The installed claude-agent-sdk does not export get_session_info / "
        "project_key_for_directory, so a session's transcript cannot be verified "
        "before resuming it. Agents declaring 'session_key' will start a fresh "
        "session on every execution instead of continuing one. Reinstall or pin "
        "'claude-agent-sdk>=0.2.140'."
    )


def _resolve_skill_filter(
    skill_names: list[str], setting_sources: Sequence[SettingSource]
) -> list[str] | Literal["all"]:
    """Value for ``ClaudeAgentOptions.skills`` — the name-level skill filter.

    Three cases, and the middle one is why this is not just ``skill_names``:

    * Skills named by the workflow -> that exact list. An explicit
      ``skills:``/``plugins:`` declaration is the allowlist; settings-tier
      discovery does not widen what the author asked for.
    * No named skills but a non-empty ``setting_sources`` -> ``"all"``. Skills
      the CLI discovers from the enabled tiers never appear in
      ``skill_names``, and ``[]`` sets the session's skill allowlist to empty
      — which hides them from the model's listing and has the ``Skill`` tool
      reject them. Enabling a tier would then load the repo's skills and hide
      every one of them. ``"all"`` omits the filter, leaving exactly what the
      enabled tiers discovered — the set enabling them asked for.
    * Neither -> ``[]``, an honest opt-out that enables nothing.

    Returns:
        ``skill_names``, the literal ``"all"``, or ``[]``.
    """
    if skill_names:
        return skill_names
    if setting_sources:
        return "all"
    return []


def _find_claude_cli() -> Path | None:
    """Return the resolved Claude CLI path, mirroring the SDK's lookup order.

    Bundled binary first, then ``shutil.which``, then the SDK's hardcoded
    fallback locations. Extracted from ``validate_connection`` so the auth
    readiness preflight resolves the same binary the SDK will actually spawn.

    Returns:
        The resolved path, or ``None`` when no CLI was found.
    """
    is_windows = sys.platform == "win32"

    # Bundled CLI takes precedence (matches the SDK's own resolution). The SDK names
    # the bundled binary per-platform — see _find_bundled_cli — so probing only
    # "claude" reports "no CLI" on Windows even when the bundled one is present.
    try:
        import claude_agent_sdk  # ty: ignore[unresolved-import]

        sdk_dir = Path(claude_agent_sdk.__file__).parent
        bundled_name = "claude.exe" if is_windows else "claude"
        candidate = sdk_dir / "_bundled" / bundled_name
        if candidate.exists() and candidate.is_file():
            return candidate
    except Exception:
        logger.debug("Bundled CLI probe failed", exc_info=True)

    # An earlier npm shim can hide claude.exe later on PATH. Check both hits:
    # PATHEXT can even resolve "claude.exe" to "claude.exe.cmd". Unlike the SDK
    # we also run an auth probe, so never return a batch script for it to launch.
    for name in ("claude", "claude.exe") if is_windows else ("claude",):
        path_hit = shutil.which(name)
        if path_hit and (not is_windows or Path(path_hit).suffix.lower() in {".exe", ".com"}):
            return Path(path_hit)

    # ``Path.home()`` raises when no home can be resolved — ``RuntimeError``
    # when every source is missing (Windows with no ``USERPROFILE`` /
    # ``HOMEDRIVE``, as under a cleared test environment), ``OSError`` from the
    # POSIX password-database lookup. Neither is a reason to fail discovery:
    # the home-anchored candidates below simply cannot exist, while the bundled
    # CLI and ``PATH`` above need no home at all. Skip them and let the caller
    # report the actionable "Claude CLI not found" result.
    try:
        home = Path.home()
    except (RuntimeError, OSError):
        logger.debug("Home directory unavailable; skipping home-anchored CLI paths")
        home = None

    if is_windows:
        # SDK 0.2.140 skips POSIX wrappers and the current-drive /usr/local path.
        if home is None:
            return None
        native = home / ".local/bin/claude.exe"
        return native if native.exists() and native.is_file() else None

    def _under_home(relative: str) -> Path | None:
        return None if home is None else home / relative

    # Order preserved from the SDK's own list; a ``None`` entry is one this
    # platform or this process cannot have, and is dropped rather than probed.
    candidates: tuple[Path | None, ...] = (
        _under_home(".npm-global/bin/claude"),
        Path("/usr/local/bin/claude"),
        _under_home(".local/bin/claude"),
        _under_home("node_modules/.bin/claude"),
        _under_home(".yarn/bin/claude"),
        _under_home(".claude/local/claude"),
    )
    fallbacks: tuple[Path, ...] = tuple(path for path in candidates if path is not None)
    for path in fallbacks:
        if path.exists() and path.is_file():
            return path
    return None


async def _run_auth_status_subprocess(
    cli_path: Path,
    child_env: Mapping[str, str],
    cwd: str,
    setting_sources: Sequence[SettingSource],
    *,
    on_teardown: Callable[[], None] | None = None,
) -> tuple[bytes, bytes, int]:
    """Run ``claude --setting-sources=<tiers> auth status --json`` with a hard timeout.

    ``child_env``, ``cwd`` and ``setting_sources`` are required rather than
    defaulting to the live process state: callers pass the
    :class:`EffectiveAuthContext` values the SDK session later receives, so the
    probe cannot observe a different environment from the one it vouches for.

    ``setting_sources`` is always sent, in the exact ``--setting-sources=<csv>``
    form the SDK derives from ``ClaudeAgentOptions.setting_sources`` (0.2.87,
    ``_internal/transport/subprocess_cli.py``) — including ``--setting-sources=``
    for no tiers, since omitting the flag makes the CLI load every ambient
    tier. It precedes the subcommand because the CLI's root parser uses
    positional options; the CLI applies it for every command, ``auth status``
    included, in ``eagerLoadSettings`` before command dispatch.

    ``create_subprocess_exec`` is spawned via a separate task and awaited
    through ``asyncio.shield`` rather than directly: a bare
    ``await asyncio.create_subprocess_exec(...)`` gives no way to recover the
    process handle if *this* coroutine is cancelled while still inside that
    await — the OS process has already been spawned by that point (subprocess
    creation happens synchronously inside the transport's construction; only
    the wait for ``connection_made`` is interruptible), but the ``Process``
    wrapper is never assigned because the ``await`` never returns to us.
    Without recovering it, the underlying process leaks as an orphan with
    nothing left in this coroutine able to reap it.

    Shielding the spawn task means our own cancellation does not cancel the
    spawn itself: the spawn task keeps running to completion in the
    background, and once cancelled we await it a second time (uninterrupted
    by a *further* cancellation, since only one ``Task.cancel()`` has been
    delivered) purely to retrieve the now-ready ``Process`` handle, which we
    then kill and reap before re-raising the original cancellation.
    """
    spawn_task: asyncio.Task[asyncio.subprocess.Process] = asyncio.ensure_future(
        asyncio.create_subprocess_exec(
            str(cli_path),
            f"--setting-sources={','.join(setting_sources)}",
            "auth",
            "status",
            "--json",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=dict(child_env),
            cwd=cwd,
        )
    )
    process: asyncio.subprocess.Process | None = None
    try:
        process = await asyncio.shield(spawn_task)
    except asyncio.CancelledError:
        if on_teardown is not None:
            on_teardown()
        # Our own await was cancelled, but the shielded spawn keeps running.
        # Recover the process handle (if the spawn itself did not also fail)
        # so it can be reaped instead of leaked, then re-raise.
        with contextlib.suppress(BaseException):
            process = await spawn_task
        if process is not None:
            with contextlib.suppress(Exception):
                process.kill()
            with contextlib.suppress(Exception):
                await process.wait()
        raise
    except BaseException:
        # The spawn itself failed (e.g. OSError) — nothing to reap.
        raise

    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            process.communicate(),
            timeout=_CLAUDE_AUTH_TIMEOUT,
        )
    except TimeoutError:
        if on_teardown is not None:
            on_teardown()
        process.kill()
        await process.wait()
        raise
    except BaseException:
        if on_teardown is not None:
            on_teardown()
        with contextlib.suppress(Exception):
            process.kill()
        with contextlib.suppress(Exception):
            await process.wait()
        raise
    assert process.returncode is not None
    return stdout_bytes, stderr_bytes, process.returncode


def _nonblank_env(name: str) -> str | None:
    """Return a stripped env var value, or ``None`` when unset/blank."""
    value = os.environ.get(name)
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _translate_mcp_servers(mcp_servers: dict[str, Any]) -> dict[str, Any]:
    """Translate Conductor MCP server configs into the SDK's config shapes.

    The input is the already-resolved mapping built by
    :func:`conductor.cli.run._build_mcp_servers` — ``env`` values have been
    expanded from the process environment and any OAuth ``Authorization``
    header has been fetched by the time it reaches us. Output matches the
    SDK's ``McpStdioServerConfig`` / ``McpHttpServerConfig`` /
    ``McpSSEServerConfig`` TypedDicts.

    Two Conductor fields have no SDK counterpart and are handled differently
    on purpose:

    * ``tools`` — a per-server allowlist. ``["*"]`` (the default) means "no
      filter" and is simply dropped. Any narrowing value is **refused**:
      ignoring it would hand the model more tools than the workflow declared,
      the same security regression that justifies refusing the per-agent
      ``tools:`` allowlist elsewhere in this provider.
    * ``timeout`` — dropped with a warning. Unlike a tool filter, losing a
      timeout cannot widen tool access, so it does not warrant a hard failure.

    Args:
        mcp_servers: Mapping of server name to resolved Conductor config.

    Returns:
        Mapping of server name to SDK-shaped config dict.

    Raises:
        ProviderError: If a server declares a narrowing ``tools`` filter,
            omits a field its type requires, or carries a type this provider
            cannot translate.
    """
    translated: dict[str, Any] = {}

    for name, config in mcp_servers.items():
        server_type = config.get("type") or "stdio"

        tools = config.get("tools")
        if tools is not None and list(tools) != [_ALL_TOOLS]:
            raise ProviderError(
                f"MCP server '{name}' declares a tool filter tools={list(tools)!r}, "
                "but claude-agent-sdk cannot enforce per-server tool filters "
                "(the SDK's MCP config has no equivalent field). Forwarding the "
                "server unfiltered would grant more tools than declared.",
                suggestion=(
                    f"Set 'tools: [\"*\"]' on MCP server '{name}' to accept every "
                    "tool it offers, or use the 'copilot' provider for agents that "
                    "need per-server tool filtering."
                ),
                # Config errors never become valid on a retry. Set explicitly:
                # the default heuristic sniffs the message for "timeout" /
                # "connection", which user-controlled server and tool names
                # could otherwise trip.
                is_retryable=False,
            )

        if config.get("timeout") is not None:
            logger.warning(
                "MCP server '%s' sets timeout=%s, which claude-agent-sdk does not "
                "support; the CLI's own default will apply instead.",
                name,
                config["timeout"],
            )

        # Fail closed on anything this translation cannot carry. The function
        # was written for ``MCPServerDef``'s closed field set; a plugin's
        # ``.mcp.json`` is arbitrary third-party JSON, and dropping a key it
        # declares starts a server configured differently from what its author
        # wrote — an ``oauth`` block silently becoming an unauthenticated
        # request, or ``disabled: true`` becoming a launched subprocess. Same
        # standard the narrowing ``tools:`` filter is held to just below.
        recognised = _STDIO_KEYS if server_type == "stdio" else _REMOTE_KEYS
        unknown = sorted(set(config) - recognised)
        if unknown:
            raise ProviderError(
                f"MCP server '{name}' declares key(s) {unknown!r} that claude-agent-sdk's "
                f"config has no equivalent for. Forwarding it without them would start a "
                f"server configured differently from what was declared.",
                suggestion=(
                    f"Set 'mcp: false' on the plugin shipping '{name}', declare the "
                    f"server in 'runtime.mcp_servers' where Conductor resolves it in "
                    f"full, or run this agent on 'copilot'."
                ),
                is_retryable=False,
            )

        if server_type == "stdio":
            command = config.get("command")
            if not command:
                raise ProviderError(
                    f"MCP server '{name}' is type 'stdio' but declares no 'command'.",
                    suggestion=f"Add a 'command:' to MCP server '{name}'.",
                    is_retryable=False,
                )
            entry: dict[str, Any] = {"type": "stdio", "command": command}
            if config.get("args"):
                entry["args"] = list(config["args"])
            if config.get("env"):
                entry["env"] = dict(config["env"])
        elif server_type in ("http", "sse"):
            url = config.get("url")
            if not url:
                raise ProviderError(
                    f"MCP server '{name}' is type '{server_type}' but declares no 'url'.",
                    suggestion=f"Add a 'url:' to MCP server '{name}'.",
                    is_retryable=False,
                )
            entry = {"type": server_type, "url": url}
            if config.get("headers"):
                entry["headers"] = dict(config["headers"])
        else:
            raise ProviderError(
                f"MCP server '{name}' has unsupported type '{server_type}' for "
                "claude-agent-sdk (expected 'stdio', 'http', or 'sse').",
                is_retryable=False,
            )

        translated[name] = entry

    return translated


def _write_mcp_config(servers: dict[str, Any]) -> str:
    """Write ``servers`` to a private temp file and return its path.

    The SDK serializes a ``mcp_servers`` *dict* straight into a
    ``--mcp-config <json>`` command-line argument, which would publish resolved
    stdio ``env`` values and http/sse ``Authorization`` headers to anyone who
    can read ``/proc/<pid>/cmdline``. Passing a path instead keeps those
    secrets in a file only the current user can read.

    ``tempfile.mkstemp`` creates the file with mode ``0600`` and ``O_EXCL``, so
    the secrets are never briefly world-readable.

    The payload uses the CLI's ``{"mcpServers": {...}}`` envelope — a bare
    mapping is rejected with "mcpServers: Invalid input: expected record,
    received undefined".

    Args:
        servers: Already-translated, SDK-shaped server configs.

    Returns:
        Absolute path to the config file. The caller owns its removal.
    """
    fd, path = tempfile.mkstemp(prefix="conductor-mcp-", suffix=".json")
    try:
        # os.fdopen takes ownership of fd only once it returns; close fd
        # ourselves if it raises, or the descriptor leaks.
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
        with handle:
            json.dump({"mcpServers": servers}, handle)
    except BaseException:
        # Includes KeyboardInterrupt mid-write: a partial secrets file is
        # worse than none.
        _remove_mcp_config(path)
        raise
    return path


def _remove_mcp_config(path: str) -> None:
    """Delete an MCP config file written by :func:`_write_mcp_config`.

    Best-effort: a cleanup failure must never mask the error that is already
    propagating, so removal problems are reported and swallowed.

    Args:
        path: Path returned by :func:`_write_mcp_config`.
    """
    try:
        os.unlink(path)
    except OSError:
        # WARNING, not DEBUG: this file holds resolved MCP credentials, and
        # the user is the only one who can clean it up. Conductor installs no
        # logging handlers, so DEBUG here would reach nobody.
        logger.warning(
            "Failed to remove MCP config file %s; it contains resolved MCP "
            "credentials and should be deleted manually.",
            path,
            exc_info=True,
        )


class _ReadOutcome:
    """Sentinel marking why a read ended without producing a message.

    A distinct object rather than ``None``: the SDK is free to yield anything,
    so only identity can tell an outcome apart from a message.
    """

    __slots__ = ("_label",)

    def __init__(self, label: str) -> None:
        self._label = label

    def __repr__(self) -> str:  # pragma: no cover - diagnostics only
        return f"<{self._label}>"


#: The interrupt signal was set, so the caller wants partial output.
_READ_INTERRUPTED: Final[_ReadOutcome] = _ReadOutcome("read interrupted")
#: The absolute session deadline passed.
_READ_TIMED_OUT: Final[_ReadOutcome] = _ReadOutcome("read timed out")
#: The SDK iterator is exhausted (``StopAsyncIteration``).
_READ_EXHAUSTED: Final[_ReadOutcome] = _ReadOutcome("read exhausted")


async def _reap_shielded(
    task: asyncio.Future[Any],
    current: asyncio.Task[Any] | None,
    observed: int,
    describe: str | None = None,
) -> tuple[asyncio.CancelledError | None, int]:
    """Await one owned task to completion without forwarding cancellation.

    Args:
        task: The owned task to reap. For cleanup it has already been
            cancelled; for a phase whose result the caller needs (connect,
            disconnect) it has not, and this simply waits it out uncancellably.
        current: The task running this cleanup, or ``None`` outside a task.
        observed: The caller's cancellation count as of the last check.
        describe: The phase name to log an unexpected failure under, or
            ``None`` when the caller inspects ``task.exception()`` itself.
            Passing a name here is what stops a teardown failure vanishing;
            passing ``None`` is what stops this helper swallowing a result the
            caller still has to act on.

    Returns:
        The first ``CancelledError`` that was aimed at *the caller* (``None``
        when there was none), and the updated cancellation count.
    """
    caller_cancelled: asyncio.CancelledError | None = None

    while True:
        try:
            # A fresh shield on every iteration: once a shield wrapper has
            # been cancelled it stays cancelled, so reusing it would spin.
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            current_count = current.cancelling() if current is not None else observed

            # Two independent questions. Asking only the second one -- "is the
            # child done?" -- cannot classify a turn in which the caller was
            # cancelled *and* the child finished, and would silently swallow
            # the caller's cancellation.
            #
            # Question 1: was the caller itself cancelled? ``cancelling()`` is
            # incremented synchronously by ``cancel()``, so it is true even
            # when the CancelledError we just caught came from the child.
            if current_count > observed:
                if caller_cancelled is None:
                    caller_cancelled = exc
                observed = current_count

            # Question 2: has the child finished?
            if task.done():
                break

            # The caller was cancelled but the shield kept the child running.
            # Keep waiting through a new wrapper.
            continue
        except Exception:
            # Teardown failures never replace the outcome, matching the
            # ``agen.aclose()`` cleanup in ``execute`` -- but they are not
            # dropped either. Silently discarding one hands the caller partial
            # output or a timeout with no sign that cleanup failed, which is
            # the one outcome indistinguishable from success.
            if describe is not None:
                logger.warning(
                    "claude-agent-sdk: %s cleanup failed; the outcome is unchanged",
                    describe,
                    exc_info=True,
                )
            break
        else:
            break

    return caller_cancelled, observed


async def _cancel_and_reap(
    tasks: Iterable[asyncio.Future[Any] | None],
    *,
    describe: str | None = None,
) -> None:
    """Cancel every owned task and await its teardown.

    Cancellation aimed at *this* task while the reap is in flight is absorbed
    and re-raised only once every child has finished, so a caller that gives
    up cannot cut short an SDK read that is still releasing its resources.

    Args:
        tasks: Owned tasks; ``None`` entries are ignored.
        describe: The phase these tasks belong to, used to log an unexpected
            teardown failure with context.

    Raises:
        asyncio.CancelledError: The first cancellation aimed at the caller
            *after* this call began, re-raised once every child is reaped.
    """
    owned = [task for task in tasks if task is not None]

    current = asyncio.current_task()
    # The cancellation that brought us here (if any) is part of the baseline:
    # cleanup only reacts to cancellations newer than this.
    observed = current.cancelling() if current is not None else 0

    # Cancel everything first, with no await in between, so no child is left
    # running while another is being reaped.
    for task in owned:
        if not task.done():
            task.cancel()

    caller_cancelled: asyncio.CancelledError | None = None

    for task in owned:
        exc, observed = await _reap_shielded(task, current, observed, describe)
        if exc is not None and caller_cancelled is None:
            caller_cancelled = exc

    if caller_cancelled is not None:
        raise caller_cancelled


async def _await_uncancellable(task: asyncio.Future[Any]) -> asyncio.CancelledError | None:
    """Wait for ``task`` without ever cancelling it.

    Used for the two phases whose cancellation would strand SDK resources:
    ``connect()``, which has no public cleanup handle until it returns, and
    ``disconnect()``, which *is* the cleanup. Caller cancellation is absorbed
    (repeatedly, each at a fresh shield boundary) and handed back for the
    caller to re-raise once the phase has finished.

    ``describe`` is deliberately ``None``: the caller needs ``task.exception()``
    itself -- a failed connect is the execution's primary error, not a cleanup
    failure to log and drop.
    """
    current = asyncio.current_task()
    observed = current.cancelling() if current is not None else 0
    caller_cancelled, _ = await _reap_shielded(task, current, observed, None)
    return caller_cancelled


def _task_failure(task: asyncio.Future[Any]) -> BaseException | None:
    """How ``task`` ended, or ``None`` if it returned normally."""
    if task.cancelled():
        return asyncio.CancelledError()
    return task.exception()


async def _shutdown_sdk_client(
    client: Any,
    *,
    agent_name: str,
    log_exception_type_only: bool = False,
) -> tuple[BaseException | None, asyncio.CancelledError | None]:
    """Shut the SDK session down as an owned, shielded task.

    ``disconnect()`` is the only public handle that reaches the transport, so
    it is never raced against a signal and never cancelled: an interrupt, an
    expired deadline or a caller that gave up must not be able to stop the CLI
    being closed. It is retried **once**, sequentially, when the first attempt
    did not return -- ``ClaudeSDKClient`` clears its ``_query`` only after
    ``close()`` completes, so an interrupted or failed attempt leaves the client
    re-enterable, and the pieces this provider uses are idempotent. (That is
    private SDK state, which is why a black-box test pins it against the real
    object rather than trusting the reading.)

    No duration is bounded here, and none is claimed: the SDK's own waits,
    including its final process wait, are not globally timeout-bounded.

    Args:
        client: SDK client whose transport is being shut down.
        agent_name: Agent name for execution logs, or a fixed listing label.
        log_exception_type_only: Suppress exception text and traceback for model
            diagnostics that may reach stderr without a configured handler.

    Returns:
        The failure from the last attempt (``None`` when shutdown was
        confirmed), and the first ``CancelledError`` aimed at the caller.
    """
    caller_cancelled: asyncio.CancelledError | None = None
    failure: BaseException | None = None

    for attempt in (1, 2):
        # A new task per attempt, started only once the previous one is done:
        # two overlapping closes would re-enter the SDK's teardown concurrently.
        task = asyncio.ensure_future(client.disconnect())
        exc = await _await_uncancellable(task)
        if exc is not None and caller_cancelled is None:
            caller_cancelled = exc

        failure = _task_failure(task)
        if failure is None:
            if attempt > 1:
                logger.info(
                    "claude-agent-sdk: agent %r confirmed SDK shutdown on retry",
                    agent_name,
                )
            return None, caller_cancelled

        level = logging.WARNING if attempt == 1 else logging.ERROR
        message = (
            "claude-agent-sdk: agent %r could not confirm SDK shutdown "
            "(phase=disconnect, attempt=%d of 2)"
        )
        if log_exception_type_only:
            logger.log(level, message + " (%s)", agent_name, attempt, type(failure).__name__)
        else:
            logger.log(level, message, agent_name, attempt, exc_info=failure)

    return failure, caller_cancelled


async def _listing_connect(
    client: Any, connect: asyncio.Task[Any], deadline: float
) -> tuple[bool, Any, asyncio.CancelledError | None]:
    """Bound the handshake once its Query exists; never interrupt the SDK spawn.

    The SDK publishes no cleanup handle until transport.connect() returns. Its
    version probe and process spawn are not fully bounded, so that window may
    exceed the handshake budget; after publication, disconnect can close it.
    """
    transport = None
    cancellation = None
    loop = asyncio.get_running_loop()
    while not connect.done():
        state = vars(client)
        transport = state.get("_transport") or transport
        if state.get("_query") is not None and (
            cancellation is not None or loop.time() >= deadline
        ):
            return False, transport, cancellation
        remaining = max(0.0, deadline - loop.time())
        try:
            await asyncio.wait({connect}, timeout=min(0.01, remaining) if remaining else 0.01)
        except asyncio.CancelledError as exc:
            if cancellation is None:
                cancellation = exc
            if state.get("_query") is not None:
                return False, transport, cancellation
    transport = vars(client).get("_transport") or transport
    return loop.time() < deadline, transport, cancellation


async def _close_listing_transport(
    transport: Any,
) -> tuple[bool, asyncio.CancelledError | None]:
    """Close a spawned transport if SDK disconnect had no Query to own it."""
    if transport is None:
        return True, None
    process = getattr(transport, "_process", None)
    if (
        not isinstance(getattr(process, "pid", None), int)
        or getattr(process, "returncode", None) is not None
    ):
        return True, None
    close = asyncio.create_task(transport.close())
    cancellation = await _await_uncancellable(close)
    if _task_failure(close) is not None:
        return False, cancellation
    return getattr(process, "returncode", None) is not None, cancellation


def _listing_transport_closed(transport: Any) -> bool:
    """Confirm SDK disconnect reached its transport, not just returned normally."""
    if transport is None:
        return False
    ready = getattr(transport, "is_ready", None)
    return callable(ready) and ready() is False


async def _race_signals(
    start: Callable[[], Awaitable[Any]],
    interrupt_signal: asyncio.Event | None,
    deadline: float | None,
    *,
    describe: str,
) -> object:
    """Run one cancellable phase against the interrupt and the absolute deadline.

    Shared by the two phases that are safe to cancel -- sending the prompt and
    reading a message -- because in both the SDK session already exists, so
    ``disconnect()`` still owns every resource afterwards. Connect is not one of
    them and never comes through here.

    Either signal has to be able to pre-empt work that is *already in flight*:
    the SDK can block for as long as the model takes, so checking only between
    phases would make both unenforceable.

    Args:
        start: Builds the awaitable for the phase. A factory rather than an
            awaitable so the short-circuits below never create work they would
            immediately abandon.
        interrupt_signal: Set by the caller to ask for partial output.
        deadline: Absolute ``time.monotonic()`` instant the session must not run
            past, or ``None`` for no limit.
        describe: Phase name, used when logging an unexpected teardown failure.

    Returns:
        The phase's own result, or ``_READ_INTERRUPTED`` / ``_READ_TIMED_OUT``.
        Typed ``object`` because only identity separates the two.
    """
    # Neither signal starts work it would immediately abandon. Interrupt is
    # checked first: when both are already true the caller's explicit request
    # for partial output wins, as it did between messages.
    if interrupt_signal is not None and interrupt_signal.is_set():
        return _READ_INTERRUPTED
    if deadline is not None and time.monotonic() > deadline:
        return _READ_TIMED_OUT

    # ``ensure_future`` rather than ``create_task``: ``anext`` returns a
    # general awaitable, which ``create_task`` does not accept.
    phase_task = asyncio.ensure_future(start())
    interrupt_task = (
        asyncio.ensure_future(interrupt_signal.wait()) if interrupt_signal is not None else None
    )
    waiters = [task for task in (phase_task, interrupt_task) if task is not None]

    try:
        done, _pending = await asyncio.wait(
            waiters,
            timeout=None if deadline is None else max(0.0, deadline - time.monotonic()),
            return_when=asyncio.FIRST_COMPLETED,
        )
    except asyncio.CancelledError:
        # The caller gave up. Reap what we own, then let the cancellation
        # through untranslated -- upstream unwinds on it.
        await _cancel_and_reap((phase_task, interrupt_task), describe=describe)
        raise

    if phase_task in done:
        await _cancel_and_reap((interrupt_task,), describe=describe)
        # A real SDK failure outranks every signal: it reaches ``execute``'s own
        # handling rather than being reported as an interrupt or a timeout. The
        # caller re-checks both signals for whatever it gets back, which is what
        # keeps the existing tie behavior.
        return phase_task.result()

    # Snapshot before cleanup: cancelling the waiters changes what ``done``
    # would say afterwards.
    interrupt_won = interrupt_task is not None and interrupt_task in done
    await _cancel_and_reap((phase_task, interrupt_task), describe=describe)
    return _READ_INTERRUPTED if interrupt_won else _READ_TIMED_OUT


async def _next_message_or_sentinel(
    agen: Any,
    interrupt_signal: asyncio.Event | None,
    deadline: float | None,
) -> object:
    """Read the next SDK message, racing it against interrupt and deadline.

    Returns:
        The next message, or one of the ``_READ_*`` sentinels. The loop body
        narrows the message itself, as it already did for the SDK iterator's
        own values.
    """
    try:
        return await _race_signals(
            lambda: anext(agen),
            interrupt_signal,
            deadline,
            describe="receive",
        )
    except StopAsyncIteration:
        return _READ_EXHAUSTED


def _session_timeout_error(
    agent_name: str,
    max_session_seconds: float | None,
    turn_count: int,
) -> ProviderError:
    """The one wording for an exceeded session deadline.

    Raised from four places -- before the session starts, after connect, after
    the send, and from the read loop -- which is exactly why it is built in one.

    ``max_session_seconds`` is typed optional because that is what every caller
    holds: a deadline exists only when a limit was configured, so it is never
    ``None`` on a path that reaches here. Taking the caller's type states that
    coupling once instead of forcing a narrowing assertion into four call sites.
    """
    limit = 0.0 if max_session_seconds is None else max_session_seconds
    return ProviderError(
        f"Agent '{agent_name}' exceeded maximum session "
        f"duration of {limit:.0f}s "
        f"after {turn_count} turn(s)",
        is_retryable=False,
    )


def _resolve_skill_plugins(
    skill_directories: list[str] | None,
) -> tuple[list[str], list[SdkPluginConfig]]:
    """Map resolved skill directories to SDK ``skills`` / ``plugins`` options.

    The SDK has no "skill directory" surface: a skill is enabled by name and
    discovered through the plugin that owns it. Each directory is therefore
    resolved back to its Claude Code plugin root, which is registered via
    ``plugins`` (``--plugin-dir``) and referenced by the plugin-qualified
    ``<plugin>:<skill>`` name.

    Args:
        skill_directories: Absolute skill directory paths from
            :class:`~conductor.executor.agent.AgentExecutor`, or ``None``
            when no skills are enabled.

    Returns:
        A ``(skill_names, plugin_configs)`` tuple. The lists are not
        index-parallel: two skills shipped by one plugin produce two names
        and a single plugin registration. Both are empty when no skills are
        enabled — and an empty ``skills`` list is meaningful to the SDK: it
        suppresses every skill rather than falling back to CLI discovery
        defaults.

    Raises:
        ProviderError: If a skill cannot be turned into a name the CLI will
            resolve — it lives under no plugin root, its plugin manifest is
            unusable, or two plugins claim the same qualified name. Each of
            those would otherwise hand the agent less than the workflow
            declared, silently.
    """
    if not skill_directories:
        return [], []

    from conductor.skills import SkillPluginError, resolve_skill_plugin

    plugins: list[SkillPlugin] = []
    for directory in skill_directories:
        try:
            plugin = resolve_skill_plugin(Path(directory))
        except SkillPluginError as exc:
            raise ProviderError(
                f"Skill directory {directory!r} belongs to a Claude Code plugin that "
                f"cannot be loaded: {exc}",
                suggestion=(
                    "Repair the plugin, or run this agent on a provider that loads "
                    "skill directories directly (copilot). A reinstall usually fixes "
                    "this for a built-in skill."
                ),
                is_retryable=False,
            ) from exc
        if plugin is None:
            raise ProviderError(
                f"Skill directory {directory!r} is not part of a Claude Code plugin "
                "(no .claude-plugin/plugin.json shipping it in the nearest parent "
                "directories), and claude-agent-sdk can only load skills that a "
                "plugin provides.",
                suggestion=(
                    "Package the skill as a plugin, or run this agent on a "
                    "provider that loads skill directories directly (copilot)."
                ),
                is_retryable=False,
            )
        plugins.append(plugin)

    # Two skills can ship from one plugin: register the root once but keep every
    # name. Dropping a name would under-serve the workflow, so a genuine clash --
    # two different roots claiming one qualified name -- is refused rather than
    # deduped away.
    claimed: dict[str, Path] = {}
    for plugin in plugins:
        prior = claimed.setdefault(plugin.qualified_name, plugin.plugin_root)
        if prior != plugin.plugin_root:
            raise ProviderError(
                f"Two different plugins both provide the skill "
                f"{plugin.qualified_name!r}: {prior} and {plugin.plugin_root}. The CLI "
                "cannot tell them apart, so one of the skills this workflow declared "
                "would be dropped.",
                suggestion=(
                    "Rename one of them in its .claude-plugin/plugin.json, or enable "
                    "only one of the two."
                ),
                is_retryable=False,
            )

    skill_names = list(claimed)
    plugin_paths = list(dict.fromkeys(str(p.plugin_root) for p in plugins))
    logger.debug("Enabling skills %s from plugin roots %s", skill_names, plugin_paths)
    return skill_names, [{"type": "local", "path": path} for path in plugin_paths]


class _ManagedSDKClient(Protocol):
    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...


class _ManagedSDKOptions(Protocol):
    cli_path: str | Path | None


class _ManagedClaudeResource:
    """Own one invocation's native operations through terminal process proof.

    Mutable state records attempted startup, not just successful connections.
    The native client owner is separate from the calling session so its release
    barrier never contains the task awaiting that barrier.
    """

    def __init__(self, workspace: ManagedWorkspaceContext) -> None:
        self.workspace = workspace
        self.invocation = "claude-sdk-" + uuid4().hex
        self.stop = asyncio.Event()
        self.ready = asyncio.Event()
        self.owner: asyncio.Future[None] | None = None
        self.connect_error: BaseException | None = None
        self.primary_error: Exception | asyncio.CancelledError | None = None
        self.cleanup_error: BaseException | None = None
        self.uncertain = False

    def begin_teardown(self) -> None:
        scopes = self.workspace.process_scopes
        scopes.begin_teardown(self.invocation, deadline=scopes.owners.deadline(self.invocation))
        self.stop.set()

    def register[T](self, operation: Awaitable[T]) -> asyncio.Future[T]:
        task = asyncio.ensure_future(operation)
        try:
            self.workspace.process_scopes.owners.register(self.invocation, task)
        except Exception:
            # Registration is synchronous: cancellation here precedes first spawn.
            task.cancel()
            raise
        return task

    async def observe[T](self, task: asyncio.Future[T]) -> T:
        """Observe a registered owner without waiting for cancellation acknowledgement."""
        scopes = self.workspace.process_scopes
        terminal = asyncio.create_task(scopes.owners.wait_terminal(self.invocation))
        try:
            try:
                await asyncio.wait({task, terminal}, return_when=asyncio.FIRST_COMPLETED)
                if not await scopes.owners.observe(self.invocation, task):
                    self.uncertain = True
                    raise ProviderError(
                        "Managed Claude SDK owner release is unconfirmed", is_retryable=False
                    )
                return task.result()
            except asyncio.CancelledError:
                self.begin_teardown()
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await scopes.owners.observe(self.invocation, task)
                raise
        finally:
            terminal.cancel()

    async def run[T](self, operation: Awaitable[T]) -> T:
        return await self.observe(self.register(operation))

    async def start_client(
        self, client: _ManagedSDKClient, options: _ManagedSDKOptions, auth: EffectiveAuthContext
    ) -> None:
        async def own_client() -> None:
            try:
                if auth.cli_path is None:
                    raise ProviderError(
                        "Managed Claude SDK requires a resolved CLI", is_retryable=False
                    )
                launch = await self.workspace.process_scopes.wrap_stdio(
                    self.invocation,
                    ProcessLaunchSpec(
                        (str(auth.cli_path),), auth.finalized_child_env, auth.resolved_cwd
                    ),
                )
                options.cli_path = launch.argv[0]
                await client.connect()
            except (Exception, asyncio.CancelledError) as exc:
                self.connect_error = exc
            finally:
                self.ready.set()
            try:
                if self.connect_error is None:
                    await self.stop.wait()
            finally:
                self.begin_teardown()
                try:
                    await client.disconnect()
                except (Exception, asyncio.CancelledError) as exc:
                    self.cleanup_error = exc
                    logger.warning(
                        "claude-agent-sdk: managed native disconnect failed (invocation=%s): %s",
                        self.invocation,
                        self.workspace.process_scopes.scrub(
                            "".join(traceback.format_exception(exc))
                        ),
                    )

        self.owner = self.register(own_client())
        await self.run(self.ready.wait())
        if self.connect_error is not None:
            raise self.connect_error

    async def race[T](
        self,
        operation: Awaitable[T],
        interrupt: asyncio.Event | None,
        deadline: float | None,
    ) -> T | _ReadOutcome:
        """Race execution signals while retaining the actual SDK operation owner."""
        task = self.register(operation)
        terminal = asyncio.create_task(
            self.workspace.process_scopes.owners.wait_terminal(self.invocation)
        )
        signal = asyncio.create_task(interrupt.wait()) if interrupt is not None else None
        watchers: set[asyncio.Future[T] | asyncio.Task[ShutdownResult] | asyncio.Task[bool]] = {
            task,
            terminal,
        }
        if signal is not None:
            watchers.add(signal)
        try:
            try:
                done, _ = await asyncio.wait(
                    watchers,
                    timeout=None if deadline is None else max(0.0, deadline - time.monotonic()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if task in done:
                    result = await self.observe(task)
                    if self.stop.is_set():
                        raise ProviderError(
                            "Managed Claude SDK invocation closed during execution",
                            is_retryable=False,
                        )
                    return result
                self.begin_teardown()
                task.cancel()
                if not await self.workspace.process_scopes.owners.observe(self.invocation, task):
                    self.uncertain = True
                    raise ProviderError(
                        "Managed Claude SDK operation did not join", is_retryable=False
                    )
                if not task.cancelled():
                    task.result()
                return _READ_INTERRUPTED if signal in done else _READ_TIMED_OUT
            except asyncio.CancelledError:
                self.begin_teardown()
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self.observe(task)
                raise
        finally:
            terminal.cancel()
            if signal is not None:
                signal.cancel()

    async def close(self) -> None:
        self.begin_teardown()
        scopes = self.workspace.process_scopes
        cancelled: asyncio.CancelledError | None = None
        if self.owner is not None:
            try:
                if not await scopes.owners.observe(self.invocation, self.owner):
                    self.uncertain = True
                else:
                    self.owner.result()
            except asyncio.CancelledError as exc:
                cancelled = exc
        try:
            result = await scopes.await_release(self.invocation)
        except asyncio.CancelledError as exc:
            cancelled = cancelled or exc
            # await_release only re-raises after the terminal event was observed.
            result = await scopes.owners.wait_terminal(self.invocation)
        if result.status != "released" or self.uncertain:
            self.uncertain = True
            if cancelled is not None:
                raise cancelled
            raise ProviderError("Managed Claude SDK release is unconfirmed", is_retryable=False)
        if cancelled is not None:
            raise cancelled


@dataclasses.dataclass(slots=True)
class _ManagedClaudeWorkspace:
    """Keep attempted resources and sticky release state for one incarnation."""

    context: ManagedWorkspaceContext
    resources: list[_ManagedClaudeResource] = dataclasses.field(default_factory=list)
    sealed: bool = False
    failed: bool = False

    def resource(self) -> _ManagedClaudeResource:
        resource = _ManagedClaudeResource(self.context)
        self.resources.append(resource)
        return resource


class ClaudeAgentSdkProvider(AgentProvider):
    """Claude Agent SDK provider.

    Uses the claude-agent-sdk package (async iterator API) to execute agents.
    The SDK manages the agentic loop, tool execution, and structured output
    extraction internally.
    """

    CAPABILITIES = ProviderCapabilities(
        tier="experimental",
        # Workflow-level ``runtime.mcp_servers`` are translated to the SDK's
        # own MCP config shapes and passed via ``ClaudeAgentOptions``. Only
        # declared servers attach: ``strict_mcp_config`` is always set, so
        # ambient project/user MCP config is ignored. A narrowing per-server
        # ``tools:`` filter has no SDK equivalent and is refused.
        mcp_tools=True,
        # Per-agent ``tools: []`` disables all *built-in* tools except the
        # ``Skill`` loader when skills are enabled. The SDK has no per-agent
        # MCP switch, so without an explicit guard declared MCP servers would
        # attach anyway; Conductor therefore rejects ``tools: []`` whenever
        # workflow or plugin MCP servers would attach — at ``conductor
        # validate`` and again at run time, before the MCP configuration is
        # written or the SDK is invoked. Per-agent ``tools: [<names>]`` is refused loudly
        # at execute time because workflow tool names do not translate to
        # Claude CLI tool IDs.
        # The capability records the strict end of that contract — when the
        # user declares a non-empty allowlist, the validator surfaces it as
        # an error before runtime hits the refusal.
        workflow_tools_passthrough=False,
        # The SDK yields messages incrementally via the async iterator —
        # ``agent_message`` / ``agent_tool_*`` events fire as they arrive.
        streaming_events=True,
        # ``ThinkingBlock`` content is forwarded as ``agent_reasoning``.
        agent_reasoning_events=True,
        # ``ClaudeAgentOptions.effort`` takes the same five discrete levels
        # as Conductor's own ``ReasoningEffort``, so ``execute`` forwards the
        # resolved value verbatim as ``--effort``. The CLI silently drops or
        # downgrades a level the model does not support, so
        # ``_refuse_unsupported_effort`` refuses the known combinations first,
        # and ``_execute_session`` pins ``CLAUDE_CODE_EFFORT_LEVEL`` so an
        # inherited value cannot replace the level. An alias or unknown model
        # id is resolved by the CLI and cannot be checked here. The field is
        # present at the ``upstream_pin`` floor declared below, so every
        # supported build has it and it needs no feature detection.
        reasoning_effort=("low", "medium", "high", "xhigh", "max"),
        # The SDK's ``output_format={"type": "json_schema", ...}`` plus
        # follow-on JSON parsing approximates native schema enforcement,
        # but the model still occasionally returns prose. Mark as
        # prompt-injection to keep the validator honest.
        structured_output="prompt_injection",
        # ``interrupt_signal`` pre-empts the prompt send and an in-flight
        # read, and triggers a partial-output return. Startup is the one phase
        # it cannot pre-empt: see ``_execute_session``'s S1.
        interrupt=True,
        # ``max_session_seconds`` is one absolute ``time.monotonic()``
        # deadline, raced against the send and the in-flight read rather than
        # only checked between messages. Shutdown is never raced against it.
        max_session_seconds=True,
        # False even though a ``session_key`` agent's session *is* restored on
        # resume: this flag is a blanket promise the startup banner reads out,
        # and agents without a key — the default — carry nothing across.
        # ``session_continuity`` below is the granular, honest claim.
        checkpoint_resume=False,
        # Token counts come from ``ResultMessage.usage``, which reports the
        # tokens of the execution that produced it — a resumed session bills
        # only its own turns, so continuity does not inflate later usage rows.
        usage_tracking=True,
        # Each call spawns an independent subprocess, and the ``session_key``
        # map is a plain dict mutated only from the event loop. Two executions
        # resuming one key concurrently is the unsafe case; ``conductor
        # validate`` rejects it statically, and the in-flight guard in
        # ``execute`` refuses it at run time — which is where a keyed agent
        # inside a concurrently fanned-out sub-workflow gets caught, since the
        # static check cannot see through a ``type: workflow`` step.
        concurrent_safe=True,
        # The engine-resolved working directory is forwarded to
        # ``ClaudeAgentOptions.cwd``, which the SDK applies as the ``claude``
        # subprocess's cwd. Stdio MCP servers inherit it from that subprocess
        # rather than being stamped individually as they are for Copilot:
        # the SDK's ``McpStdioServerConfig`` has no cwd field.
        working_dir=True,
        managed_local_workspace=True,
        # ``settings_dir`` reaches ``ClaudeAgentOptions.add_dirs``, the CLI's
        # ``--add-dir``. It is the only provider that has anywhere to put it.
        settings_dir=True,
        # Skills are loaded natively: the owning plugin is registered via
        # ``ClaudeAgentOptions.plugins`` and enabled by its qualified name
        # through ``skills``, so the model reads the frontmatter up front
        # and the body on demand. ``skills`` is also set (to ``[]``) when
        # the workflow declares none — see the option block in ``execute``
        # for why that empty list is what makes ``skills: []`` an opt-out.
        skills=True,
        # Whole plugins are supported by deconstruction: skills through the
        # plugin/qualified-name path below, subagents through
        # ``ClaudeAgentOptions.agents``, MCP through the same temp-file
        # config the workflow's own servers use.
        plugins=True,
        # Reads the Claude build's ``agents/*.md`` convention (issue #497).
        # Only breaks ties where a genuine choice exists — parsing always
        # follows whichever manifest convention actually matched.
        plugin_flavor="claude",
        # ``session_key`` is honored: executions sharing a key resume one
        # Claude session, and the map is persisted across ``conductor resume``.
        session_continuity=True,
        # ``reset_for_generation`` drops current and restored session maps so a
        # key never reconnects to a previous generation's session.
        generation_reset=True,
        max_temperature=1.0,
        upstream_pin="claude-agent-sdk>=0.2.140",
        maintainer="@lesandiz (best-effort)",
    )

    def __init__(
        self,
        model: str | None = None,
        max_turns: int | None = None,
        max_session_seconds: float | None = None,
        mcp_servers: dict[str, Any] | None = None,
        setting_sources: Sequence[SettingSource] | None = None,
        *,
        auth_mode: ClaudeAuthMode = "auto",
        native_tools: ClaudeNativeTools = "none",
        default_reasoning_effort: ReasoningEffort | None = None,
    ) -> None:
        if not CLAUDE_AGENT_SDK_AVAILABLE:
            raise ProviderError(
                "Claude Agent SDK not installed",
                suggestion=f"Install with: {install_command('claude-agent-sdk')}",
            )

        # Defensive: the schema constrains this field, but the provider is
        # constructible directly (the class docstring's own example does it)
        # and `create_provider` accepts `provider_settings=None`. An
        # unrecognised value must fail closed rather than fall through a
        # `== "claude_code"` test into the secure branch by accident and,
        # worse, read as if the caller's request had been honoured.
        if native_tools not in _NATIVE_TOOLS_VALUES:
            raise ProviderError(
                f"Unknown native_tools value {native_tools!r} for claude-agent-sdk.",
                suggestion=(
                    "Use 'none' (no built-in tools; the default) or 'claude_code' "
                    "(the full Claude Code preset)."
                ),
                is_retryable=False,
            )
        self._native_tools: ClaudeNativeTools = native_tools

        # ``None`` becomes ``[]`` — load nothing ambient. Not cosmetic: the SDK
        # re-defaults an unset ``setting_sources`` to ``["user", "project"]``
        # whenever ``skills`` is set, so the empty list must be sent explicitly.
        # See the option block in ``execute``.
        self._setting_sources: list[SettingSource] = list(setting_sources or [])
        if self._setting_sources:
            # Trust decision worth naming before the run rather than
            # discovering after it, in the same spirit as the validator's
            # dropped-component warnings: a tier brings its hooks, and those
            # run shell commands on tool events.
            logger.warning(
                "claude-agent-sdk: ambient settings tiers enabled (%s). Sessions on this "
                "provider load settings, instructions and HOOKS from those tiers -- "
                "'project' reads <working_dir>/.claude/settings.json, whose hooks run "
                "shell commands on tool events. This applies to every agent on the "
                "provider, each resolving the tier against its own working_dir (agents "
                "without one resolve against the directory `conductor run` was launched "
                "in). Enable only for repositories trusted as much as the workflow.",
                ", ".join(self._setting_sources),
            )
        self._default_model = model or _DEFAULT_MODEL
        self._default_max_turns = max_turns if max_turns is not None else 50
        # Workflow-wide floor for ``ClaudeAgentOptions.effort``; a per-agent
        # ``reasoning.effort`` overrides it in ``_execute_session``.
        self._default_reasoning_effort = default_reasoning_effort
        self._max_session_seconds = max_session_seconds
        self._auth_mode = auth_mode
        self._last_validation_error: str | None = None
        self._last_auth_status: ClaudeAuthStatus | None = None
        self._model_info: dict[str, dict[str, Any]] | None = None
        self._model_listing_attempted = False
        self._model_listing_error: str | None = None
        self._model_listing_lock = asyncio.Lock()
        # Translate once, here, rather than per execute() call. Providers are
        # constructed lazily, so an untranslatable server config surfaces when
        # the first agent on this provider runs — not at `conductor validate`.
        self._mcp_servers = _translate_mcp_servers(mcp_servers) if mcp_servers else {}
        # Claude session ids keyed by ``(session_key, cwd)`` — by the authored
        # key rather than agent name, since sharing a session between agents is
        # the point, and by cwd because the CLI stores transcripts per working
        # directory, so one key under two directories is two sessions.
        self._session_ids: dict[tuple[str, str], str] = {}
        # settings_dir values already warned about for having no `project`
        # tier, keyed by `(resolved directory, cause, built-in file tools)`:
        #
        # - The directory, not the agent name: the engine renames a for_each
        #   member per item (`<agent>[<key>]`, engine/workflow.py), so any
        #   name-bearing key emits one line per item -- the very case latching
        #   exists to prevent. All members of one loop share a directory and a
        #   cause, so they collapse to one line.
        # - Not a bare flag: `settings_dir` is Jinja-rendered per execution, so
        #   one agent can name several directories across loop-backs, and each
        #   is a distinct grant the operator needs told about.
        # - Plus the cause, because the remedy below depends on it: two agents
        #   can name the same directory for different reasons, and one line
        #   would prescribe a fix that is wrong for the other.
        # - Plus whether the session carries built-in file tools, because that
        #   decides whether the directory is still a filesystem grant or has no
        #   effect at all; one line would be false for the other agent. With
        #   the cause, bounded at four lines per directory.
        #
        # The residual cost, accepted: two agents naming the same directory
        # for the SAME reason under the SAME tool policy warn once, naming only
        # the first. The message is then identical for both, so the second
        # line would add nothing.
        #
        # Matches the `_warned` convention in claude.py and engine/workflow.py.
        self._settings_dir_tier_warned: set[tuple[str, bool, bool]] = set()
        self._resume_session_ids: dict[tuple[str, str], str] = {}
        # Slots currently executing, so a second execution cannot resume a
        # session the first still has open — see :meth:`_claim_session_slot`.
        self._in_flight_sessions: set[tuple[str, str]] = set()
        self._managed_workspaces: dict[str, _ManagedClaudeWorkspace] = {}
        if get_session_info is None or project_key_for_directory is None:
            _warn_if_session_lookup_unavailable()

    @property
    def supports_native_skills(self) -> bool:
        """Skills load through the SDK, not through prompt injection.

        :class:`~conductor.executor.agent.AgentExecutor` forwards the
        resolved skill directories on the :meth:`execute`
        ``skill_directories`` kwarg and skips eager preamble injection.
        Each directory is resolved to its owning Claude Code plugin, which
        is registered once and whose skills are enabled by name, so the CLI
        loads only the ``SKILL.md`` frontmatter up front and reads the body
        on demand.
        """
        return True

    @property
    def supports_native_plugins(self) -> bool:
        """Plugin subagents register as ``ClaudeAgentOptions.agents``.

        The SDK takes inline agent definitions keyed by name, so a
        plugin's subagents are registered individually rather than being
        inherited from the plugin root.

        That distinction matters because registering a root is *not*
        filterable: the SDK documents ``plugins`` as providing "custom
        commands, agents, skills, and hooks", with a ``skills`` filter and
        no equivalent for the rest. Conductor still has to register the
        root when a plugin's skills are enabled — the SDK has no bare
        skill-directory surface — so on this provider ``agents: false``
        cannot be honored alongside ``skills: true`` for the same plugin.
        :func:`conductor.config.validator.validate_workflow_config`
        refuses that combination rather than quietly granting more than
        the workflow declared.
        """
        return True

    @property
    def skills_require_plugin_root(self) -> bool:
        """This SDK has no bare skill-directory surface — see above."""
        return True

    @property
    def connection_error_hint(self) -> str | None:
        return self._last_validation_error

    @property
    def model_listing_error_hint(self) -> str | None:
        """Reason a model handshake could not supply usable metadata."""
        return self._model_listing_error

    async def list_models(self) -> list[str] | None:
        """Read resolved model IDs from the CLI's handshake without sending a prompt."""
        if self._model_info is not None:
            return list(self._model_info)
        async with self._model_listing_lock:
            try:
                return await self._list_models_locked()
            except asyncio.CancelledError:
                self._model_listing_attempted = False
                self._model_listing_error = None
                raise

    async def _list_models_locked(self) -> list[str] | None:
        """Perform one model-listing attempt while holding its per-provider lock."""
        if self._model_info is not None:
            return list(self._model_info)
        if self._model_listing_attempted:
            return None
        self._model_listing_attempted = True
        self._model_listing_error = None
        if not CLAUDE_AGENT_SDK_AVAILABLE or ClaudeSDKClient is None or ClaudeAgentOptions is None:
            self._model_listing_error = "Claude Agent SDK is not installed"
            return None
        try:
            context = self._capture_auth_context(os.getcwd())
            context = dataclasses.replace(
                context,
                setting_sources=tuple(t for t in context.setting_sources if t == "user"),
            )
            async with asyncio.timeout(_MODEL_LISTING_TIMEOUT):
                status = await self._check_auth_readiness(context=context)
            if not status.ready:
                self._model_listing_error = status.error or "Claude authentication is not ready"
                return None
            client = ClaudeSDKClient(
                ClaudeAgentOptions(
                    cwd=context.resolved_cwd,
                    cli_path=context.cli_path,
                    env=dict(context.finalized_child_env),
                    setting_sources=list(context.setting_sources),
                    tools=[],
                    permission_mode="dontAsk",
                    strict_mcp_config=True,
                    skills=[],
                )
            )
        except TimeoutError:
            self._model_listing_error = "Claude CLI model listing timed out during authentication"
            return None
        except Exception as exc:  # noqa: BLE001 - diagnostics must never raise
            logger.warning("Claude CLI model listing setup failed (%s)", type(exc).__name__)
            self._model_listing_error = "Could not prepare the Claude CLI model listing"
            return None

        connect = asyncio.create_task(client.connect())
        transport = None
        caller_cancelled = None
        models: dict[str, dict[str, Any]] | None = None
        try:
            deadline = asyncio.get_running_loop().time() + _MODEL_LISTING_TIMEOUT
            ready, transport, caller_cancelled = await _listing_connect(client, connect, deadline)
            if caller_cancelled is not None:
                raise caller_cancelled
            if not ready:
                raise TimeoutError
            await connect
            async with asyncio.timeout_at(deadline):
                info = client.get_server_info()
                if inspect.isawaitable(info):
                    info = await info
            if not isinstance(info, Mapping) or not isinstance(info.get("models"), list):
                self._model_listing_error = "Claude CLI handshake returned no model information"
                return None
            models = {}
            for row in info["models"]:
                if not isinstance(row, Mapping):
                    continue
                model = _model_listing_id(row)
                if model is None:
                    continue
                if model in models:
                    models[model].update({k: v for k, v in row.items() if v is not None})
                else:
                    models[model] = dict(row)
            if not models:
                self._model_listing_error = "Claude CLI handshake returned no usable model IDs"
                return None
        except TimeoutError:
            self._model_listing_error = "Claude CLI model listing timed out during the handshake"
            return None
        except Exception as exc:  # noqa: BLE001 - diagnostics must never raise
            logger.warning("Claude CLI model listing failed (%s)", type(exc).__name__)
            self._model_listing_error = (
                "Claude CLI model handshake failed; check CLI authentication and connectivity"
            )
            return None
        finally:
            query = vars(client).get("_query")
            if transport is None:
                transport = vars(client).get("_transport")
            if transport is None:
                transport = vars(client).get("_custom_transport")
            if transport is None and query is not None:
                transport = getattr(query, "transport", None)
            cleanup, cleanup_cancelled = await _shutdown_sdk_client(
                client, agent_name="model listing", log_exception_type_only=True
            )
            if caller_cancelled is None:
                caller_cancelled = cleanup_cancelled
            if not connect.done():
                if (
                    query is not None
                    and vars(client).get("_query") is None
                    and cleanup is None
                    and _listing_transport_closed(transport)
                ):
                    # The SDK has released its handle; cancellation can now end
                    # an unanswered initialize without touching the closed CLI.
                    try:
                        await _cancel_and_reap((connect,))
                    except asyncio.CancelledError as exc:
                        if caller_cancelled is None:
                            caller_cancelled = exc
                else:
                    connect_cancelled = await _await_uncancellable(connect)
                    if caller_cancelled is None:
                        caller_cancelled = connect_cancelled
            if not connect.cancelled():
                connect.exception()
            reaped, close_cancelled = await _close_listing_transport(transport)
            if caller_cancelled is None:
                caller_cancelled = close_cancelled
            if not reaped:
                cleanup = RuntimeError("Claude CLI model listing could not reap its transport")
                logger.warning("Claude CLI model listing cleanup could not reap its transport")
            if cleanup is not None:
                self._model_listing_error = "Claude CLI model listing cleanup failed"
            if caller_cancelled is not None:
                raise caller_cancelled
        if cleanup is not None or models is None:
            return None
        self._model_info = models
        return list(models)

    async def get_model_capabilities(self, model: str) -> ModelCapabilityInfo | None:
        """Read the effort levels and any explicit token limits from the handshake."""
        if self._model_info is None:
            await self.list_models()
        if self._model_info is None or model not in self._model_info:
            return None
        row = self._model_info[model]
        efforts = row.get("supportedEffortLevels")
        if row.get("supportsEffort") is False:
            efforts = []
        elif isinstance(efforts, list):
            efforts = [
                value for value in efforts if isinstance(value, str) and value in _ALL_EFFORT_LEVELS
            ]
        else:
            efforts = None
        max_prompt = _model_token_limit(row, "maxInputTokens", "maxPromptTokens")
        max_output = _model_token_limit(row, "maxOutputTokens")
        max_context = _model_token_limit(row, "contextWindow", "contextWindowSize")
        if efforts is None and max_prompt is None and max_output is None and max_context is None:
            return None
        return ModelCapabilityInfo(
            supported_reasoning_efforts=efforts,
            max_prompt_tokens=max_prompt,
            max_output_tokens=max_output,
            max_context_window_tokens=max_context,
        )

    @property
    def auth_status_diagnostic(self) -> dict[str, Any] | None:
        """Sanitized, doctor-facing view of the most recent auth readiness check.

        Duck-typed like :attr:`connection_error_hint` so ``diagnostics.py``
        can read it without importing this module; returns ``None`` until
        :meth:`validate_connection` has run at least once this instance.

        Shaped as two **separate groups**, per this ticket's diagnostics AC:
        Conductor's own inference (``conductor_inferred``: ``requested_mode``,
        ``inferred_mode``) is never merged with the SDK/CLI's own sanitized,
        as-observed fields (``sdk_observed``: ``authMethod``, ``apiProvider``, ``apiKeySource``,
        ``subscriptionType``) — a field absent from the CLI's status payload
        is omitted from ``sdk_observed`` entirely rather than back-filled
        from ``inferred_mode``. This distinction is load-bearing: measured
        against the bundled CLI, ``authMethod`` alone reports ``claude.ai``
        both for a subscription session and for an ambient
        ``ANTHROPIC_API_KEY``-backed one, so `authMethod` alone cannot
        distinguish those two rows of ``conductor doctor --check`` output —
        only the presence of ``apiKeySource`` (and ``subscriptionType``
        going null) can.

        Under ``auto``, ``conductor_inferred.inferred_mode`` is Conductor's
        non-authoritative guess, not a claim about the credential the SDK/CLI
        ultimately selects (``auto`` sends no override and defers entirely to
        inherited-environment precedence) — ``auto_note`` states that
        explicitly so no renderer is tempted to report ``auto`` as a
        deterministic subscription/API-key selection.
        """
        status = self._last_auth_status
        if status is None:
            return None
        observed: dict[str, str] = {}
        if status.auth_method:
            observed["authMethod"] = status.auth_method
        if status.api_provider:
            observed["apiProvider"] = status.api_provider
        if status.api_key_source:
            observed["apiKeySource"] = status.api_key_source
        if status.subscription_type:
            observed["subscriptionType"] = status.subscription_type
        diagnostic: dict[str, Any] = {
            "conductor_inferred": {
                "requested_mode": status.requested_mode,
                "inferred_mode": status.inferred_mode,
            },
            "sdk_observed": observed,
        }
        if status.requested_mode == "auto":
            diagnostic["auto_note"] = (
                "auto: the effective credential follows the SDK/CLI's "
                "inherited-environment precedence — Conductor does not "
                "select or claim a specific credential source in this mode."
            )
        return diagnostic

    def _effective_setting_sources(self, agent: AgentDef | None) -> list[SettingSource]:
        """Settings tiers a session for ``agent`` loads.

        ``skills: []`` is the documented per-agent opt-out, and it outranks a
        workflow-global settings tier: an agent that asked for no skills gets
        none, tier or not. ``agent.skills is None`` (omitted) is a different
        signal and keeps the tier — same raw tri-state ``_resolve_tool_config``
        reads off ``agent.tools``. With no agent (:meth:`validate_connection`)
        the provider's own tiers apply.
        """
        if agent is not None and agent.skills == []:
            return []
        return list(self._setting_sources)

    def _capture_auth_context(
        self, resolved_cwd: str, agent: AgentDef | None = None
    ) -> EffectiveAuthContext:
        """Snapshot everything one operation's authentication depends on.

        Called once at the start of :meth:`execute` and of
        :meth:`validate_connection`; the result is then the only source of
        environment, cwd, settings tiers, and CLI path for that operation.
        """
        return EffectiveAuthContext(
            env_snapshot=os.environ.copy(),
            resolved_cwd=resolved_cwd,
            setting_sources=tuple(self._effective_setting_sources(agent)),
            cli_path=_find_claude_cli(),
            auth_mode=self._auth_mode,
            configured_setting_sources=tuple(self._setting_sources),
        )

    async def _check_auth_readiness(
        self,
        context: EffectiveAuthContext | None = None,
        *,
        managed: _ManagedClaudeResource | None = None,
    ) -> ClaudeAuthStatus:
        """Return whether ``context``'s authentication path is ready.

        Every input — mode, environment, cwd, settings tiers, CLI path — is read
        from ``context``, never from live process state, so the verdict holds
        for the SDK session that is later started from the same context. With
        no ``context``, one is captured for the process cwd.
        """
        if context is None:
            context = self._capture_auth_context(os.getcwd())
        mode = context.auth_mode
        install_hint = (
            "Install the native Claude Code CLI (claude.exe) or use the bundled Windows wheel."
            if sys.platform == "win32"
            else "Install with: npm install -g @anthropic-ai/claude-code"
        )

        api_key = context.finalized_child_env.get("ANTHROPIC_API_KEY", "")
        api_key_present = bool(api_key.strip())

        # Checked before any success path: a settings tier can inject a
        # credential after the child environment is configured, so an explicit
        # mode cannot be honoured alongside one. Judged on the configured
        # tiers, not this agent's effective ones, so a per-agent ``skills: []``
        # cannot let a contradictory configuration through.
        configured_sources = context.configured_setting_sources or ()
        if mode != "auto" and configured_sources:
            from conductor.config.schema import explicit_auth_mode_setting_sources_error

            return ClaudeAuthStatus(
                requested_mode=mode,
                inferred_mode="subscription" if mode == "subscription" else "api_key",
                ready=False,
                error=explicit_auth_mode_setting_sources_error(mode, configured_sources),
            )

        # Also before any success path or probe: an inherited cloud selector
        # would send an explicit mode to a different backend. Refused rather
        # than blanked so the conflict is visible; names only, never values.
        cloud_selectors = context.inherited_cloud_selectors() if mode != "auto" else []
        if cloud_selectors:
            names = ", ".join(cloud_selectors)
            verb = "is" if len(cloud_selectors) == 1 else "are"
            return ClaudeAuthStatus(
                requested_mode=mode,
                inferred_mode="subscription" if mode == "subscription" else "api_key",
                ready=False,
                error=(
                    f"auth_mode '{mode}' cannot be used while {names} {verb} set in the "
                    "inherited environment: it selects a cloud backend (Bedrock, Vertex, "
                    "or Foundry) instead of the requested credential. Unset it, or use "
                    "auth_mode 'auto' to keep the inherited backend selection."
                ),
            )

        if mode == "api_key":
            # Non-spawning availability check only: api_key never runs
            # ``claude auth status``.
            if context.cli_path is None:
                return ClaudeAuthStatus(
                    requested_mode="api_key",
                    inferred_mode="api_key",
                    ready=False,
                    error=f"Claude CLI not found (required for api_key mode). {install_hint}",
                )
            if api_key_present:
                return ClaudeAuthStatus(
                    requested_mode="api_key",
                    inferred_mode="api_key",
                    ready=True,
                )
            return ClaudeAuthStatus(
                requested_mode="api_key",
                inferred_mode="api_key",
                ready=False,
                error="api_key mode requires ANTHROPIC_API_KEY to be set (non-blank)",
            )

        # auto with an API key needs no status probe, but still needs the CLI:
        # the SDK session *is* the ``claude`` binary. Non-spawning check only.
        if mode == "auto" and api_key_present:
            if context.cli_path is None:
                return ClaudeAuthStatus(
                    requested_mode="auto",
                    inferred_mode="api_key",
                    ready=False,
                    error=f"Claude CLI not found. {install_hint}",
                )
            return ClaudeAuthStatus(
                requested_mode="auto",
                inferred_mode="api_key",
                ready=True,
            )

        # Past here the inferred mode is subscription (explicit, or auto with no
        # API key), which is confirmed by running ``claude auth status``.
        cli_path = context.cli_path
        if cli_path is None:
            return ClaudeAuthStatus(
                requested_mode=mode,
                inferred_mode="subscription",
                ready=False,
                error=f"Claude CLI not found. {install_hint}",
            )

        try:
            if managed is None:
                stdout_bytes, stderr_bytes, returncode = await _run_auth_status_subprocess(
                    cli_path,
                    context.finalized_child_env,
                    context.resolved_cwd,
                    context.setting_sources,
                )
            else:

                async def own_auth() -> tuple[bytes, bytes, int]:
                    launch = await managed.workspace.process_scopes.wrap_stdio(
                        managed.invocation,
                        ProcessLaunchSpec(
                            (str(cli_path),), context.finalized_child_env, context.resolved_cwd
                        ),
                    )
                    return await _run_auth_status_subprocess(
                        Path(launch.argv[0]),
                        context.finalized_child_env,
                        context.resolved_cwd,
                        context.setting_sources,
                        on_teardown=managed.begin_teardown,
                    )

                try:
                    stdout_bytes, stderr_bytes, returncode = await managed.run(own_auth())
                finally:
                    await managed.close()
        except TimeoutError:
            return ClaudeAuthStatus(
                requested_mode=mode,
                inferred_mode="subscription",
                ready=False,
                error=(
                    "Authentication check timed out. Claude CLI may not be accessible "
                    "or credential store may be blocked."
                ),
            )
        except OSError as exc:
            # CLI path resolved but binary is missing, not executable, or otherwise
            # unreachable at the OS level.  Return a sanitised, non-retryable status
            # rather than letting a FileNotFoundError/PermissionError escape.
            return ClaudeAuthStatus(
                requested_mode=mode,
                inferred_mode="subscription",
                ready=False,
                error=(
                    f"Claude CLI could not be started ({type(exc).__name__}). "
                    "Check installation and permissions."
                ),
            )

        stderr_text = stderr_bytes.decode("utf-8", errors="replace").lower()

        # Parse stdout before looking at the exit code: a logged-out CLI can
        # print ``{"loggedIn": false}`` *and* exit nonzero, and that payload is
        # the specific, actionable answer. The exit code only explains a
        # response that is not JSON at all.
        try:
            payload = json.loads(stdout_bytes.decode("utf-8", errors="replace"))
        except Exception:
            # JSON parsing failed; use returncode to provide context.
            if returncode != 0:
                if any(
                    marker in stderr_text
                    for marker in ("keychain", "credential", "keyring", "secretservice", "vault")
                ):
                    error = (
                        "The process running Conductor cannot access the Claude Code login "
                        "context (keychain/credential store unavailable). Run Conductor in "
                        "the same user session as your Claude Code login."
                    )
                else:
                    error = (
                        "Authentication check failed. Claude CLI may not be accessible or "
                        "the login context is unavailable."
                    )
            else:
                error = "Authentication check returned an unreadable status response."
            return ClaudeAuthStatus(
                requested_mode=mode,
                inferred_mode="subscription",
                ready=False,
                error=error,
            )

        if not isinstance(payload, dict):
            return ClaudeAuthStatus(
                requested_mode=mode,
                inferred_mode="subscription",
                ready=False,
                error="Authentication check returned an unreadable status response.",
            )

        filtered = {key: payload.get(key) for key in _AUTH_STATUS_WHITELIST if key in payload}
        logged_in = filtered.get("loggedIn")
        auth_method = filtered.get("authMethod")
        api_provider = filtered.get("apiProvider")
        subscription_type = filtered.get("subscriptionType")
        api_key_source = filtered.get("apiKeySource")
        if logged_in is True and returncode != 0:
            # A success payload contradicted by a failing exit code: the CLI
            # did not complete successfully, so this is not readiness. Reported
            # generically — never echoing stdout, stderr, or any credential —
            # because there is no trustworthy specific cause to name.
            return ClaudeAuthStatus(
                requested_mode=mode,
                inferred_mode="subscription",
                ready=False,
                error="Authentication check returned an unreadable status response.",
            )
        if logged_in is True:
            return ClaudeAuthStatus(
                requested_mode=mode,
                inferred_mode="subscription",
                ready=True,
                auth_method=auth_method if isinstance(auth_method, str) else None,
                api_provider=api_provider if isinstance(api_provider, str) else None,
                subscription_type=subscription_type if isinstance(subscription_type, str) else None,
                api_key_source=api_key_source if isinstance(api_key_source, str) else None,
            )
        if logged_in is False:
            return ClaudeAuthStatus(
                requested_mode=mode,
                inferred_mode="subscription",
                ready=False,
                auth_method=auth_method if isinstance(auth_method, str) else None,
                api_provider=api_provider if isinstance(api_provider, str) else None,
                subscription_type=subscription_type if isinstance(subscription_type, str) else None,
                api_key_source=api_key_source if isinstance(api_key_source, str) else None,
                error="Not logged in to Claude Code. Run: claude auth login",
            )
        return ClaudeAuthStatus(
            requested_mode=mode,
            inferred_mode="subscription",
            ready=False,
            error="Authentication check returned an unreadable status response.",
        )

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
        """Run one agent, holding its ``session_key`` slot for the duration.

        A thin wrapper around :meth:`_execute_session` so the in-flight claim
        has a ``finally`` that covers *every* exit path, including the
        interrupt return and a ``ValidationError`` raised while assembling the
        output. ``context`` is unused — the executor renders the prompt before
        it reaches any provider. The SDK-availability check lives in
        :meth:`_execute_session`, alongside the symbols it guards.
        ``continuation_state`` is ignored: the CLI owns its transcripts, so
        ``supports_continuation`` is ``False``, this provider never populates
        ``AgentOutput.continuation_state``, and it is never handed one back.
        ``suppress_mcp_servers`` is honored (this provider declares
        ``mcp_tools``) -- see :meth:`_execute_session`.
        """
        del continuation_state  # No continuation surface (see docstring).
        # Resolved before anything else so the session slot is known: the slot
        # is ``(session_key, cwd)``, and a claim taken later would leave the
        # window it exists to close.
        resolved_cwd = self._resolve_session_cwd(agent)
        session_key = agent.session_key

        # Captured once, before readiness: the preflight and the SDK session
        # below both read this context and nothing else, so they cannot see
        # different environments, cwds, settings tiers, or CLI binaries. The
        # agent is passed so its ``skills: []`` opt-out shapes both.
        auth_context = self._capture_auth_context(resolved_cwd, agent)

        if managed_workspace is not None:
            workspace = self._managed_workspaces.get(managed_workspace.root)
            if workspace is None:
                workspace = _ManagedClaudeWorkspace(managed_workspace)
                self._managed_workspaces[managed_workspace.root] = workspace
            if (
                workspace.sealed
                or workspace.failed
                or any(resource.uncertain for resource in workspace.resources)
                or workspace.context.incarnation != managed_workspace.incarnation
                or workspace.context.process_scopes is not managed_workspace.process_scopes
            ):
                raise ProviderError("Stale or sealed managed Claude workspace", is_retryable=False)
            slot = (session_key, resolved_cwd) if session_key is not None else None
            if slot is not None:
                self._claim_session_slot(agent, slot)
            call = workspace.resource()
            session = workspace.resource()
            auth = workspace.resource()
            try:
                return await call.run(
                    self._execute_session(
                        agent=agent,
                        resolved_cwd=resolved_cwd,
                        rendered_prompt=rendered_prompt,
                        tools=tools,
                        interrupt_signal=interrupt_signal,
                        event_callback=event_callback,
                        skill_directories=skill_directories,
                        custom_agents=custom_agents,
                        extra_mcp_servers=extra_mcp_servers,
                        suppress_mcp_servers=suppress_mcp_servers,
                        auth_context=auth_context,
                        managed_session=session,
                        managed_auth=auth,
                    )
                )
            except ProviderError:
                if call.uncertain and session.primary_error is not None:
                    match session.primary_error:
                        case (ProviderError() | asyncio.CancelledError()) as error:
                            # Managed ownership is unconfirmed: never routable.
                            suppress_failure_routing(error)
                            raise error from error.__cause__
                        case Exception() as error:
                            raise ProviderError(
                                f"Claude Agent SDK execution error: {error}",
                                suggestion=_classify_error_suggestion(error),
                                is_retryable=_is_retryable_exception(error),
                            ) from error
                        case unreachable:
                            assert_never(unreachable)
                raise
            finally:
                try:
                    primary = sys.exc_info()[1]
                    try:
                        await call.close()
                    except ProviderError as error:
                        if primary is None:
                            raise
                        suppress_failure_routing(primary)
                        logger.warning(
                            "claude-agent-sdk: managed execution cleanup unconfirmed: %s",
                            call.workspace.process_scopes.scrub(
                                "".join(traceback.format_exception(error))
                            ),
                        )
                finally:
                    if slot is not None:
                        self._in_flight_sessions.discard(slot)

        if session_key is None:
            return await self._execute_session(
                agent=agent,
                resolved_cwd=resolved_cwd,
                rendered_prompt=rendered_prompt,
                tools=tools,
                interrupt_signal=interrupt_signal,
                event_callback=event_callback,
                skill_directories=skill_directories,
                custom_agents=custom_agents,
                extra_mcp_servers=extra_mcp_servers,
                suppress_mcp_servers=suppress_mcp_servers,
                auth_context=auth_context,
            )

        slot = (session_key, resolved_cwd)
        self._claim_session_slot(agent, slot)
        try:
            return await self._execute_session(
                agent=agent,
                resolved_cwd=resolved_cwd,
                rendered_prompt=rendered_prompt,
                tools=tools,
                interrupt_signal=interrupt_signal,
                event_callback=event_callback,
                skill_directories=skill_directories,
                custom_agents=custom_agents,
                extra_mcp_servers=extra_mcp_servers,
                suppress_mcp_servers=suppress_mcp_servers,
                auth_context=auth_context,
            )
        finally:
            self._in_flight_sessions.discard(slot)

    def _resolve_session_cwd(self, agent: AgentDef) -> str:
        """Resolve the working directory this execution runs in.

        ``os.getcwd()`` raises ``OSError`` when the process cwd has been
        deleted or an ancestor lost traversal permission. Handled here rather
        than by :meth:`_execute_session`'s generic arm, which would report a
        vanished cwd as a CLI installation problem and hand back a bare
        pathless errno.

        Raises:
            ProviderError: If no ``working_dir`` is declared and the process
                working directory cannot be read.
        """
        try:
            return agent.working_dir or os.getcwd()
        except OSError as exc:
            raise ProviderError(
                f"Agent '{agent.name}' declares no working_dir and the process working "
                f"directory could not be resolved: {exc}",
                suggestion=(
                    "The directory conductor was launched from has been deleted or is "
                    "no longer readable. Re-run from an existing directory, or set an "
                    "explicit working_dir on the agent or runtime."
                ),
                is_retryable=False,
            ) from exc

    def _claim_session_slot(self, agent: AgentDef, slot: tuple[str, str]) -> None:
        """Reserve ``(session_key, cwd)`` for this execution, or refuse.

        Two executions resuming one session leave the first orphaned and two
        ``claude`` processes appending to a single transcript.
        ``conductor validate`` rejects the statically visible shapes (two
        parallel members sharing a key, a keyed for-each agent with
        ``max_concurrent > 1``), but it cannot see through a ``type: workflow``
        step: a sub-workflow inherits the parent's ``ProviderRegistry`` — and
        so this very instance — so a concurrent for-each over a sub-workflow
        whose inner agent is keyed reaches here with the slot already taken.
        A ``workflow`` agent cannot itself carry a ``session_key``, so the
        static check never fires for it.

        Raises:
            ProviderError: If the slot is already held by a running execution.
        """
        if slot in self._in_flight_sessions:
            session_key, cwd = slot
            raise ProviderError(
                f"Agent '{agent.name}' declares session_key={session_key!r} under "
                f"working directory {cwd!r}, but another execution holding that key "
                f"is still running. Two executions cannot resume one Claude session: "
                f"the second would orphan the first and both would append to a "
                f"single transcript.",
                suggestion=(
                    "Give the concurrent executions distinct session_key values, run "
                    "them under different working_dir values, or serialise them "
                    "(set 'max_concurrent: 1' on the for_each, or move one agent out "
                    "of the parallel group). A sub-workflow shares its parent's "
                    "provider, so a keyed agent inside a 'type: workflow' step "
                    "counts as concurrent too."
                ),
                is_retryable=False,
            )
        self._in_flight_sessions.add(slot)

    async def _execute_session(
        self,
        agent: AgentDef,
        resolved_cwd: str,
        rendered_prompt: str,
        auth_context: EffectiveAuthContext,
        tools: list[str] | None = None,
        interrupt_signal: asyncio.Event | None = None,
        event_callback: EventCallback | None = None,
        skill_directories: list[str] | None = None,
        custom_agents: list[dict[str, Any]] | None = None,
        extra_mcp_servers: dict[str, Any] | None = None,
        suppress_mcp_servers: bool = False,
        managed_session: _ManagedClaudeResource | None = None,
        managed_auth: _ManagedClaudeResource | None = None,
    ) -> AgentOutput:
        if ClaudeSDKClient is None or ClaudeAgentOptions is None:
            raise ProviderError("Claude Agent SDK not available")

        # Resolved up front so an unloadable skill fails the run rather than
        # quietly handing the agent less than the workflow declared. Providers
        # are constructed lazily, so this surfaces when the first agent on this
        # provider runs, not at `conductor validate`.
        skill_names, skill_plugins = _resolve_skill_plugins(skill_directories)

        # Verbose / full-mode flags drive optional diagnostic output. They
        # live in the CLI layer, so importing them couples this provider
        # to the CLI. Wrap defensively so library users (no CLI installed)
        # still get a working provider — just without the verbose pretty-printer.
        try:
            from conductor.cli.app import is_full, is_verbose

            verbose_enabled = is_verbose()
            full_enabled = is_full()
        except ImportError:
            verbose_enabled = False
            full_enabled = False

        model = agent.model or self._default_model
        max_turns = (
            agent.max_agent_iterations
            if agent.max_agent_iterations is not None
            else self._default_max_turns
        )

        # Per-agent ``max_session_seconds`` overrides the provider default,
        # matching Copilot / Claude semantics. ``None`` means "no timeout".
        max_session_seconds = (
            agent.max_session_seconds
            if agent.max_session_seconds is not None
            else self._max_session_seconds
        )

        # Per-agent ``reasoning.effort`` wins over the workflow-wide
        # ``runtime.default_reasoning_effort``; the shared resolver also
        # refuses a ``{{ ... }}`` template that reached the provider
        # unrendered rather than casting it straight into the SDK.
        effort = resolve_reasoning_effort(agent, self._default_reasoning_effort)
        _refuse_unsupported_effort(agent, model, effort)

        # The tiers the readiness probe ran with (see
        # ``_effective_setting_sources`` for the ``skills: []`` opt-out), read
        # from the context rather than re-derived so the two cannot diverge.
        effective_sources: list[SettingSource] = list(auth_context.setting_sources)

        sdk_tools, permission_mode = self._resolve_tool_config(
            tools,
            agent,
            # Either route to a skill counts. ``skill_names`` covers the ones
            # Conductor resolved (``skills:``/``plugins:``/discovery); a
            # non-empty ``setting_sources`` means the CLI does its own
            # discovery from the session's settings tiers, and those skills
            # never pass through ``skill_names``. Granting on the union is what
            # stops the second route from being discovery without execution:
            # the model would be shown the skill and hold no tool to invoke it.
            skills_enabled=bool(skill_names) or bool(effective_sources),
            agents_enabled=bool(custom_agents),
            native_tools=self._native_tools,
        )

        self._warn_settings_dir_without_project_tier(
            agent,
            effective_sources,
            # Read off what is actually being sent, not re-derived from the
            # settings, so the wording cannot drift from the session. Only the
            # full preset carries built-in file tools; `[]` and `["Skill"]`
            # carry none.
            builtin_file_tools=sdk_tools == _DEFAULT_TOOL_PRESET,
        )

        session_key = agent.session_key
        if session_key and managed_session is not None:
            resume_session_id = await self._resolve_resume_session(
                session_key, resolved_cwd, managed=True
            )
        else:
            resume_session_id = (
                await self._resolve_resume_session(session_key, resolved_cwd)
                if session_key
                else None
            )

        content_parts: list[str] = []
        structured_output: Any = None
        total_input_tokens = 0
        total_output_tokens = 0
        total_cache_read_tokens = 0
        total_cache_write_tokens = 0
        total_cache_write_1h_tokens: int | None = None
        last_call_input_tokens: int | None = None
        result_model: str | None = model

        if managed_auth is not None:
            try:
                auth_status = await self._check_auth_readiness(
                    context=auth_context, managed=managed_auth
                )
            finally:
                await managed_auth.close()
        else:
            auth_task = asyncio.create_task(self._check_auth_readiness(context=auth_context))
            try:
                await auth_task
            except asyncio.CancelledError:
                # Outer task cancellation (Esc/Ctrl+G, workflow timeout, etc.) must
                # still terminate and reap the preflight subprocess rather than
                # leaking it — but the preflight is no longer raced against
                # interrupt_signal (see module docstring / ticket
                # TICKET-20260816-0002): interrupt-vs-preflight *ordering* is
                # deliberately out of scope here (TICKET-20260816-0004).
                auth_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await auth_task
                raise

            auth_status = auth_task.result()
        if not auth_status.ready:
            raise ProviderError(
                f"Agent '{agent.name}' authentication preflight failed: "
                f"{auth_status.error or 'unknown'}",
                is_retryable=False,
            )

        # Per-execution and immutable. A local, never instance state: one provider instance
        # serves concurrent parallel and for_each executions.
        billing_mode, billing_reason = _derive_billing(auth_context, auth_status)
        logger.debug(
            "claude-agent-sdk: agent %r billing_mode=%s (reason=%s)",
            agent.name,
            billing_mode,
            billing_reason,
        )

        overridden = auth_context.overridden_credentials()
        if overridden:
            logger.warning(
                "auth_mode=%s: blanking inherited %s for the Claude child process.",
                auth_context.auth_mode,
                ", ".join(overridden),
            )

        # The CLI ranks ``CLAUDE_CODE_EFFORT_LEVEL`` above ``--effort``, so a
        # requested level is pinned in two places. The child environment beats
        # an inherited value (including ``unset``, which would drop effort);
        # ``--settings`` env beats a settings tier's or ``~/.claude.json``'s
        # ``env`` block, which the CLI applies over the inherited environment.
        # Only managed policy settings still outrank it. Unset effort leaves
        # both alone so the ambient configuration applies. Not an auth input,
        # so the readiness probe's environment does not need it.
        child_env = dict(auth_context.finalized_child_env)
        effort_settings: str | None = None
        if effort is not None:
            inherited_effort = child_env.get(_EFFORT_ENV_VAR, "").strip()
            if inherited_effort and inherited_effort.lower() != effort:
                logger.warning(
                    "Agent %r: overriding inherited %s with reasoning effort %r for the "
                    "Claude child process.",
                    agent.name,
                    _EFFORT_ENV_VAR,
                    effort,
                )
            child_env[_EFFORT_ENV_VAR] = effort
            effort_settings = json.dumps({"env": {_EFFORT_ENV_VAR: effort}})

        options = ClaudeAgentOptions(
            model=model,
            # Conductor's ``ReasoningEffort`` and the SDK's ``EffortLevel`` are
            # the same five literals, so the resolved level goes through
            # unmapped. ``None`` is the SDK default and genuinely inert: the
            # transport appends ``--effort`` only when this is set, so a
            # workflow that configures nothing keeps the CLI's own default
            # rather than being pinned to one by Conductor.
            effort=effort,
            settings=effort_settings,
            system_prompt=agent.system_prompt,
            resume=resume_session_id,
            # Explicit though it matches the SDK default: forking would mint a
            # new session id and a new transcript on every execution, so the
            # key would chase a moving id and leave one-turn transcripts behind.
            fork_session=False,
            # Already resolved by ``WorkflowEngine._resolve_agent_working_dir``
            # (agent over runtime, rendered, absolutized, existence-checked),
            # so pass it through verbatim rather than re-resolving — that would
            # collapse the symlink aliases the engine preserves.
            cwd=auth_context.resolved_cwd,
            # The authored ``settings_dir`` and nothing else. Always passed
            # when ``settings_dir`` is set, but both of its effects are
            # conditional, and the first is easy to miss.
            #
            # (1) CONDITIONAL on the session having built-in file tools: per
            #     the SDK's own contract this is "additional directories
            #     Claude can access beyond the current working directory", so
            #     it widens the model's built-in Read/Edit/Bash to that tree
            #     with no settings tier enabled at all (measured) -- which
            #     today means an agent that omits ``tools:`` under
            #     ``native_tools: claude_code``. Under ``native_tools: none``
            #     or an explicit ``tools: []`` there is no built-in file tool
            #     to use the directory. It never widens what an MCP server
            #     permits.
            #
            # (2) CONDITIONAL on ``setting_sources`` enabling the ``project``
            #     tier: the directory's ``.claude/skills`` become listed and
            #     invocable with cwd elsewhere entirely, and only those — not
            #     CLAUDE.md, .claude/rules/*.md, .claude/settings.json (so no
            #     env and no hooks) or .claude/agents, which all stay with cwd.
            #     So it is the skills portion of a project tier rather than a
            #     cwd-independent way to load one.
            #
            # Do not extend this to the directory args of stdio MCP servers to
            # widen what those servers may read: it cannot work. A filesystem
            # MCP server uses its argv directories only when the client does
            # not support MCP Roots, and the CLI does support Roots —
            # advertising exactly one, its cwd — so the server discards its
            # argv directories and permits cwd alone. ``--add-dir`` takes no
            # part in that negotiation; it widens the CLI's own file tools,
            # never what a server permits. Measured: cwd alone is the
            # effective allowlist whether or not every declared root is also
            # passed here.
            add_dirs=[agent.settings_dir] if agent.settings_dir else [],
            output_format=_build_output_format(agent.output) if agent.output else None,
            max_turns=max_turns,
            permission_mode=permission_mode,
            tools=sdk_tools,
            # Unconditional, including when this workflow declares no servers:
            # the CLI would otherwise load project .mcp.json, user-global, and
            # plugin-provided servers, and permission_mode bypasses approval
            # for whatever they expose. Only declared servers may attach.
            strict_mcp_config=True,
            # The skills counterpart of strict_mcp_config, and empty by
            # DEFAULT for the same reason: left unset, the CLI loads user
            # settings (~/.claude/settings.json), project settings
            # (.claude/settings.json) and local settings — which between them
            # bring in ambient skills, CLAUDE.md, and hooks the workflow never
            # declared. Setting `skills` makes this doubly load-bearing: the
            # SDK re-defaults setting_sources to ["user", "project"] whenever
            # `skills` is set and this is None, so [] must be explicit.
            #
            # Opt back in per workflow with `runtime.provider.setting_sources`.
            # The case it exists for: an agent whose `working_dir` is a TARGET
            # repository that ships its own `.claude/skills`. The CLI has
            # `--plugin-dir` but no `--skill-dir`, so without this a repo must
            # package its skills as a Claude Code plugin to be reachable at
            # all. `["project"]` reads them straight from the repo — and the
            # repo's CLAUDE.md/AGENTS.md with them, which `--workspace-
            # instructions` cannot do per-step (it resolves one directory
            # before the first step runs).
            #
            # A tier brings everything it defines, hooks included, so this is
            # only for repositories trusted as much as the workflow itself.
            # `effective_sources`, not the provider field: an agent that
            # declared `skills: []` opts out of the tier entirely, hooks
            # included.
            setting_sources=effective_sources,
            # Load-bearing but invisible in argv: the SDK forwards an explicit
            # list in the `initialize` control request (_internal/query.py), and
            # only there does [] differ from None. None means "CLI defaults
            # apply", [] means "enable no skills" — which is what makes
            # `skills: []` an honest opt-out. Note this is a context filter, not
            # a sandbox: unlisted skills are hidden from the model's listing and
            # rejected by the Skill tool, but their files stay readable on disk.
            #
            # `"all"` when the workflow opted into settings-tier discovery and
            # named no skills itself. Skills discovered from a settings tier
            # never pass through `skill_names`, so sending `[]` alongside a
            # tier sets the session allowlist to empty and suppresses them from
            # the listing outright: the tier would load the repo's skills and
            # then hide every one of them. `"all"` omits the filter, leaving
            # exactly what the enabled tiers discovered. This is a SECOND gate,
            # distinct from the `Skill` tool grant in `_resolve_tool_config`: a
            # session can hold the tool and still have a call rejected by the
            # allowlist backstop if the model names a skill it was never shown.
            skills=_resolve_skill_filter(skill_names, effective_sources),
            # Unlike `skills`, [] is already this field's default and means
            # nothing special.
            plugins=skill_plugins,
            # Plugin subagents are registered inline rather than inherited
            # from a plugin root, so a plugin whose skills are disabled can
            # still contribute agents. The reverse is refused — reaching a
            # plugin's skills here means registering its root, which carries
            # the subagents with it, so `agents: false` alongside enabled
            # skills cannot be honoured. Keyed by the qualified
            # ``<plugin>:<agent>`` name so two plugins shipping a same-named
            # agent do not collide.
            agents=_build_sdk_agents(custom_agents),
            # The complete finalized environment the preflight above ran with,
            # not a sparse override. The SDK spreads this over a live copy of
            # ``os.environ`` (0.2.87, ``_internal/transport/subprocess_cli.py``),
            # so every key captured here wins over any later parent change;
            # only a key first set in the parent after capture can still pass
            # through, which is why explicit modes pin their neutralized keys
            # even when absent. ``os.environ`` itself is never written. Plus
            # the effort pin above, when a level is set.
            env=child_env,
            # The binary the preflight vouched for. ``None`` (no CLI found)
            # leaves the SDK's own lookup in place, as before.
            cli_path=auth_context.cli_path,
        )
        # Anthropic reports cached prompt tokens OUTSIDE its own
        # ``input_tokens`` counter, unlike Copilot and pydantic-ai. Track them
        # so ``total_input_tokens`` can be made cache-inclusive per the
        # contract on ``AgentOutput.input_tokens``.
        # Prompt size of the most recent AssistantMessage carrying usage — a
        # point-in-time context measurement for the dashboard bar (issue
        # #412), distinct from the cumulative total_input_tokens above.
        turn_count = 0
        # Track pending tool_use IDs so we can pair them with ToolResultBlocks
        pending_tools: dict[str, str] = {}
        session_start = time.monotonic()
        # One absolute deadline for the whole execution, computed once and
        # never recomputed: a long stream of messages must not be able to
        # push it back, and a blocked read is raced against it directly.
        deadline = None if max_session_seconds is None else session_start + max_session_seconds

        # Written inside the try below, never before it: the file holds
        # resolved MCP credentials, so every path out of this method must
        # reach the finally that reclaims it.
        mcp_config_path: str | None = None
        agen: Any = None
        client: Any = None
        # Hoisted so the inner ``finally`` can tell a shutdown that was
        # confirmed from one that was not: only the latter makes removing the
        # MCP config an ordering violation worth reporting.
        shutdown_failure: BaseException | None = None
        # Only a run that reached the end of the loop may be reported as a
        # success, so a shutdown that could not be confirmed has something to
        # override. Set on the fall-through path alone -- the ``return``
        # statements inside the try are the partial-output paths, which already
        # own their outcome.
        completed_normally = False

        try:
            # Plugin-contributed servers merge on top for this call only:
            # ``plugins:`` is a per-agent field while providers are cached per
            # type. They are translated here rather than in ``__init__`` for
            # the same reason. Note ``strict_mcp_config=True`` above suppresses
            # servers a registered plugin root would otherwise contribute, so
            # a plugin's servers reach the CLI only through this path — which
            # is what makes ``mcp: false`` mean something on this provider.
            # ``suppress_mcp_servers`` drops BOTH sources for this call: the
            # provider's workflow-level servers and the per-call plugin ones.
            # Only a synthetic, non-authored execution asks for this (today,
            # ``OutputValidator``'s grading agent, which requests ``tools: []``
            # and must not reach a tool). ``strict_mcp_config=True`` below is
            # untouched, so an empty set here means *no* MCP at all rather than
            # falling back to ambient discovery.
            session_servers: dict[str, Any] = (
                {} if suppress_mcp_servers else dict(self._mcp_servers)
            )
            if extra_mcp_servers and not suppress_mcp_servers:
                translated = _translate_mcp_servers(extra_mcp_servers)
                refuse_mcp_server_clashes(translated, session_servers)
                session_servers.update(translated)
            if session_servers:
                # Every refusal below happens BEFORE the secrets file exists
                # and before the SDK is invoked: a configuration that is going
                # to be refused must not first write resolved credentials to
                # disk, even though the finally would reclaim them.
                self._refuse_explicit_no_tools_with_mcp(agent, session_servers)
                # Pre-approve the declared servers when nothing else is.
                # ``dontAsk`` denies whatever no allow rule covers, and an MCP
                # tool is not a built-in, so without this an MCP-only agent
                # would attach its servers and then be refused every call.
                # Computed *here*, after the plugin merge, so a plugin's own
                # servers are covered by exactly the same rule shape as the
                # workflow's — and before the write, since it also validates
                # every server name.
                #
                # Not needed under ``bypassPermissions`` (everything is already
                # approved), and deliberately not added there: the narrower the
                # set of places that widen permissions, the better.
                mcp_rules = (
                    self._mcp_permission_rules(session_servers)
                    if permission_mode == _DENY_UNAPPROVED_PERMISSION_MODE
                    else None
                )
                mcp_config_path = _write_mcp_config(session_servers)
                options.mcp_servers = mcp_config_path
                if mcp_rules is not None:
                    # Assigned, not appended to: the SDK copies this list and
                    # appends its own ``Skill`` / ``Skill(<name>)`` grants
                    # (``_internal/transport/subprocess_cli.py``), so those
                    # survive. Conductor sets nothing else on this option.
                    options.allowed_tools = mcp_rules

            # Signal "awaiting model" before entering the SDK iterator: the
            # SDK is about to make the first model call. Dashboards use this
            # to show a "waiting for model" spinner.
            if event_callback:
                _safe_callback(
                    event_callback,
                    "agent_turn_start",
                    {"turn": "awaiting_model"},
                )

            def _partial_output() -> AgentOutput:
                """The interrupt return, shared by both places that take it."""
                return self._build_output(
                    content_parts,
                    structured_output,
                    agent,
                    result_model,
                    total_input_tokens,
                    total_output_tokens,
                    cache_read_tokens=total_cache_read_tokens,
                    cache_write_tokens=total_cache_write_tokens,
                    cache_write_1h_tokens=total_cache_write_1h_tokens,
                    last_call_input_tokens=last_call_input_tokens,
                    partial=True,
                    billing_mode=billing_mode,
                )

            # S0 -- pre-flight. Nothing is constructed and no process is
            # spawned, so there is nothing to shut down: a caller who has
            # already given up never starts a CLI at all. Interrupt is checked
            # before the deadline, so it wins when both are already true.
            if interrupt_signal is not None and interrupt_signal.is_set():
                return _partial_output()
            if deadline is not None and time.monotonic() > deadline:
                raise _session_timeout_error(agent.name, max_session_seconds, turn_count)

            if managed_session is not None:
                if _managed_client_type is None:
                    raise ProviderError("Managed Claude SDK client unavailable", is_retryable=False)
                client = _managed_client_type(options)
                client.resource = managed_session
            else:
                client = ClaudeSDKClient(options)

            # S1 -- connect. Never cancelled by a signal, and this is the one
            # place that asymmetry is load-bearing: the SDK adds the spawned
            # child to its registry only *after* the process exists, and builds
            # the ``Query`` that ``disconnect()`` closes through only after
            # ``connect()`` returns. A cancellation landing in that window would
            # leave a live CLI with no public handle to reach it. The cost is
            # that a signal raised during startup is honoured once the CLI has
            # finished starting, which the SDK does not bound.
            if managed_session is not None:
                await managed_session.start_client(client, options, auth_context)
                connect_cancelled = None
                connect_error = None
            else:
                connect_task = asyncio.ensure_future(client.connect())
                connect_cancelled = await _await_uncancellable(connect_task)
                connect_error = _task_failure(connect_task)

            if connect_cancelled is not None:
                # Outer cancellation outranks everything, including an SDK error
                # that landed in the same window -- but that error would
                # otherwise vanish, so it is recorded before being dropped.
                if connect_error is not None:
                    logger.warning(
                        "claude-agent-sdk: agent %r failed to connect while the "
                        "caller was cancelling (phase=connect)",
                        agent.name,
                        exc_info=connect_error,
                    )
                raise connect_cancelled
            if connect_error is not None:
                # An SDK error that has already happened beats a pending signal.
                raise connect_error

            # Re-checked now that startup is over: a signal raised during
            # connect has been waiting for exactly this point.
            if interrupt_signal is not None and interrupt_signal.is_set():
                return _partial_output()
            if deadline is not None and time.monotonic() > deadline:
                raise _session_timeout_error(agent.name, max_session_seconds, turn_count)

            # S2 -- send the prompt. Safe to cancel: the session exists now, so
            # ``disconnect()`` owns cleanup, and a half-written stdin line is
            # harmless once stdin is closed and the session abandoned.
            if managed_session is not None:
                sent = await managed_session.race(
                    client.query(rendered_prompt, session_id=""), interrupt_signal, deadline
                )
            else:
                sent = await _race_signals(
                    lambda: client.query(rendered_prompt, session_id=""),
                    interrupt_signal,
                    deadline,
                    describe="send",
                )
            if sent is _READ_INTERRUPTED:
                return _partial_output()
            if sent is _READ_TIMED_OUT:
                raise _session_timeout_error(agent.name, max_session_seconds, turn_count)

            # S3 -- receive. Cancelling a blocked read performs no SDK teardown,
            # so pre-empting one strands nothing.
            agen = client.receive_response()

            while True:
                # Reads the next message, pre-empting a blocked read when the
                # interrupt fires or the absolute deadline passes.
                if managed_session is not None:
                    message = await managed_session.race(
                        anext(agen, _READ_EXHAUSTED), interrupt_signal, deadline
                    )
                else:
                    message = await _next_message_or_sentinel(agen, interrupt_signal, deadline)
                if message is _READ_EXHAUSTED:
                    break
                if message is _READ_INTERRUPTED:
                    return _partial_output()
                if message is _READ_TIMED_OUT:
                    raise _session_timeout_error(agent.name, max_session_seconds, turn_count)
                # Record before the interrupt and timeout checks below, which
                # return: an agent cut short is worth resuming. Only
                # conversation messages are trusted — hook and other auxiliary
                # frames carry session ids of their own, and recording one
                # would shadow the real session with a transcript-less id.
                if session_key and type(message).__name__ in _SESSION_ID_MESSAGES:
                    message_session_id = getattr(message, "session_id", None)
                    if message_session_id:
                        self._session_ids[(session_key, resolved_cwd)] = message_session_id

                # Re-checked for the message just obtained: an interrupt that
                # arrived together with it still beats it.
                if interrupt_signal is not None and interrupt_signal.is_set():
                    return _partial_output()

                # Wall-clock session timeout, re-checked for the message just
                # obtained: a message that arrived at or after the deadline is
                # rejected rather than processed. The deadline itself is the
                # same absolute instant the read above raced against.
                if deadline is not None and time.monotonic() > deadline:
                    raise _session_timeout_error(agent.name, max_session_seconds, turn_count)

                msg_type = type(message).__name__

                if msg_type == "AssistantMessage":
                    msg = cast(Any, message)
                    # Iteration N begins when its assistant response arrives.
                    # Emit BEFORE processing blocks so per-parity rules the
                    # turn marker bounds the iteration's content events.
                    turn_count += 1
                    if event_callback:
                        _safe_callback(
                            event_callback,
                            "agent_turn_start",
                            {"turn": turn_count},
                        )

                    blocks = getattr(msg, "content", None)
                    has_tool_use = False
                    if blocks:
                        has_tool_use = any(
                            (getattr(b, "type", None) or type(b).__name__)
                            in ("tool_use", "ToolUseBlock")
                            for b in blocks
                        )
                        self._process_assistant_blocks(
                            blocks,
                            content_parts,
                            pending_tools,
                            event_callback,
                            verbose_enabled,
                            full_enabled,
                        )

                    if hasattr(msg, "model") and msg.model:
                        result_model = msg.model
                    if hasattr(msg, "usage") and msg.usage:
                        # The Anthropic-shaped usage dict reports cached prompt
                        # tokens separately from ``input_tokens``, so both the
                        # billing total and the context figure need them folded
                        # in — the bare ``input_tokens`` understates the prompt
                        # badly on a cached conversation.
                        prompt, cache_read, cache_write, output, one_hour = _read_usage(msg.usage)
                        total_input_tokens += prompt
                        total_output_tokens += output
                        total_cache_read_tokens += cache_read
                        total_cache_write_tokens += cache_write
                        if one_hour is not None:
                            total_cache_write_1h_tokens = (
                                total_cache_write_1h_tokens or 0
                            ) + one_hour
                        last_call_input_tokens = prompt

                    # If this turn requested tool calls, the SDK will run
                    # them and then make another model call. Signal
                    # "awaiting model" again so the spinner stays on
                    # through the tool roundtrip.
                    if has_tool_use and event_callback:
                        _safe_callback(
                            event_callback,
                            "agent_turn_start",
                            {"turn": "awaiting_model"},
                        )

                elif msg_type == "UserMessage":
                    msg_content = getattr(message, "content", None)
                    if msg_content:
                        self._process_tool_results(
                            msg_content,
                            pending_tools,
                            event_callback,
                            verbose_enabled,
                            full_enabled,
                        )

                elif msg_type == "ResultMessage":
                    msg = cast(Any, message)
                    if getattr(msg, "structured_output", None) is not None:
                        structured_output = msg.structured_output
                    elif getattr(msg, "result", None) and not content_parts:
                        content_parts.append(msg.result)
                    # ``ResultMessage.usage`` totals THIS execution — measured
                    # against the live CLI, a resumed session reports only the
                    # turns it just ran, not the whole transcript. (The
                    # "cumulative session" wording on ``ApiUsage.apiUsage``
                    # describes a context-window TypedDict, not this field.)
                    # Replace rather than add: it already covers every
                    # AssistantMessage in the call, whose running sum exists
                    # only as a fallback for when no ResultMessage arrives
                    # (e.g. mid-stream interrupt).
                    if hasattr(msg, "usage") and msg.usage:
                        # The three prompt figures are one snapshot: replace
                        # them together or not at all. Taking a fresh input
                        # total while keeping stale cache counters — or adding
                        # this dict's cache onto a running sum that already
                        # contains it — is what double-counts a cached token.
                        # ``usage`` is a bare dict with no guaranteed keys, so
                        # only the presence of ``input_tokens`` marks it as
                        # carrying a prompt figure worth trusting.
                        if "input_tokens" in msg.usage:
                            prompt, cache_read, cache_write, _, one_hour = _read_usage(msg.usage)
                            total_input_tokens = prompt
                            total_cache_read_tokens = cache_read
                            total_cache_write_tokens = cache_write
                            if one_hour is not None:
                                total_cache_write_1h_tokens = one_hour
                            elif total_cache_write_1h_tokens is not None:
                                total_cache_write_1h_tokens = min(
                                    total_cache_write_1h_tokens, cache_write
                                )
                        total_output_tokens = msg.usage.get("output_tokens", total_output_tokens)
                    if getattr(msg, "is_error", False):
                        raise ProviderError(
                            self._build_error_message(msg),
                            is_retryable=_is_retryable_result(msg),
                            failure_kind=_result_failure_kind(msg),
                        )

            completed_normally = True

        except ProviderError as exc:
            if managed_session is not None:
                managed_session.primary_error = exc
            raise
        except asyncio.CancelledError as exc:
            # Do NOT translate into ProviderError — upstream interrupt
            # handlers rely on CancelledError to unwind cleanly.
            if managed_session is not None:
                managed_session.primary_error = exc
            raise
        except Exception as e:
            error = ProviderError(
                f"Claude Agent SDK execution error: {e}",
                suggestion=_classify_error_suggestion(e),
                is_retryable=_is_retryable_exception(e),
            )
            if managed_session is not None:
                managed_session.primary_error = error
            raise error from e
        finally:
            # S4 then S5. The nesting is what makes the ordering a guarantee
            # rather than a happy path: the config file holds resolved MCP
            # credentials, so it is reclaimed even when shutdown re-raises the
            # caller cancellation it absorbed.
            try:
                # Close the iterator first, so the generator is finalized before
                # the session underneath it goes away. Abandoning it (the
                # interrupt path returns mid-loop) would otherwise defer that to
                # the GC.
                #
                # Not shielded, and it does not need to be: the SDK's
                # ``receive_*`` chain is async generators with no awaiting
                # finalizer, so closing them never suspends and a pending
                # cancellation therefore has no point at which to land and skip
                # the shutdown below.
                if agen is not None:
                    aclose = getattr(agen, "aclose", None)
                    if aclose is not None:
                        with contextlib.suppress(Exception):
                            await aclose()

                if client is not None:
                    if managed_session is not None:
                        primary = sys.exc_info()[1]
                        try:
                            await managed_session.close()
                        except ProviderError as error:
                            if primary is None:
                                raise
                            suppress_failure_routing(primary)
                            logger.warning(
                                "claude-agent-sdk: managed session cleanup unconfirmed: %s",
                                managed_session.workspace.process_scopes.scrub(
                                    "".join(traceback.format_exception(error))
                                ),
                            )
                        shutdown_cancelled = None
                    else:
                        shutdown_failure, shutdown_cancelled = await _shutdown_sdk_client(
                            client, agent_name=agent.name
                        )
                    if shutdown_failure is not None:
                        # The CLI may still be running: whatever failure is
                        # propagating stays primary but must not be routable.
                        suppress_failure_routing(sys.exc_info()[1])
                    if shutdown_cancelled is not None:
                        # Outer cancellation outranks every other outcome, but
                        # only now that the CLI has actually been shut down.
                        raise shutdown_cancelled
                    if shutdown_failure is not None and completed_normally:
                        # Never report success while the CLI may still be alive:
                        # the result is discarded instead. Non-retryable because
                        # a retry would spawn a second CLI beside the first.
                        raise ProviderError(
                            f"Agent '{agent.name}' completed but its Claude CLI session "
                            f"could not be confirmed shut down after two attempts; "
                            f"the result was discarded because the CLI may still be running",
                            is_retryable=False,
                        ) from shutdown_failure
            finally:
                # On a double shutdown failure this runs anyway: leaving
                # resolved credentials on disk indefinitely is worse than
                # removing a file the CLI only reads at startup. But that is a
                # trade-off, not the intended ordering, so it is stated rather
                # than left to be inferred from two earlier warnings.
                if mcp_config_path is not None:
                    if shutdown_failure is not None:
                        logger.error(
                            "claude-agent-sdk: agent %r could not confirm SDK shutdown "
                            "after 2 of 2 attempts (provider=claude-agent-sdk, "
                            "phase=disconnect); removing this execution's temporary MCP "
                            "configuration anyway, so the intended shutdown-before-"
                            "config-removal ordering could not be honored and the CLI "
                            "may still be running",
                            agent.name,
                            exc_info=shutdown_failure,
                        )
                    _remove_mcp_config(mcp_config_path)

        return self._build_output(
            content_parts,
            structured_output,
            agent,
            result_model,
            total_input_tokens,
            total_output_tokens,
            cache_read_tokens=total_cache_read_tokens,
            cache_write_tokens=total_cache_write_tokens,
            cache_write_1h_tokens=total_cache_write_1h_tokens,
            last_call_input_tokens=last_call_input_tokens,
            billing_mode=billing_mode,
        )

    async def validate_connection(self) -> bool:
        """Check that the SDK and configured auth path are ready."""
        if not CLAUDE_AGENT_SDK_AVAILABLE:
            self._last_validation_error = "Claude Agent SDK not installed"
            return False

        status = await self._check_auth_readiness(context=self._capture_auth_context(os.getcwd()))
        self._last_auth_status = status
        if not status.ready:
            self._last_validation_error = status.error
            return False

        self._last_validation_error = None
        return True

    async def close(self) -> None:
        pass

    async def reset_for_generation(self) -> None:
        """Forget every session id so the next generation starts fresh sessions.

        Clears the ``(session_key, cwd)`` map recorded this run, the map restored
        from a checkpoint and the per-directory ``settings_dir`` warning latch.
        Transcripts on disk belong to the user's CLI configuration and are kept;
        each execution already owns its CLI shutdown, so nothing else is closed.

        Raises:
            ProviderError: A session-keyed execution is still in flight.
        """
        if self._in_flight_sessions:
            raise ProviderError(
                "claude-agent-sdk cannot reset for a new workflow generation while a "
                "session-keyed execution is in flight",
                is_retryable=False,
            )
        self._session_ids.clear()
        self._resume_session_ids.clear()
        self._settings_dir_tier_warned.clear()

    async def release_workspace(self, workspace_root: str) -> None:
        """Release this provider's invocation resources, never the outer root barrier."""
        workspace = self._managed_workspaces.get(workspace_root)
        if workspace is None or workspace.failed:
            raise ProviderError(
                "Unknown or unconfirmed managed Claude workspace", is_retryable=False
            )
        workspace.sealed = True
        for resource in workspace.resources:
            resource.begin_teardown()
        try:
            for resource in workspace.resources:
                await resource.close()
        except (Exception, asyncio.CancelledError):
            workspace.failed = True
            raise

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
        """Run a fresh managed dialog in the caller's explicitly selected namespace.

        ``working_dir`` is the already-mapped native staged cwd, required for
        managed calls. The ownership context does not select a namespace.
        Legacy calls keep the original four positional arguments.
        """
        if managed_workspace is None:
            return await super().execute_dialog_turn(system_prompt, user_message, history, model)
        if not working_dir:
            raise ProviderError(
                "Managed Claude SDK dialog requires an explicit working_dir", is_retryable=False
            )
        from conductor.config.schema import AgentDef

        prompt = "\n".join(
            [*(f"{item['role']}: {item['content']}" for item in history or []), user_message]
        )
        output = await self.execute(
            AgentDef(
                name="dialog",
                prompt=prompt,
                system_prompt=system_prompt,
                model=model,
                working_dir=working_dir,
                timeout_seconds=None,
                max_session_seconds=None,
                max_agent_iterations=None,
            ),
            {},
            prompt,
            suppress_mcp_servers=True,
            managed_workspace=managed_workspace,
        )
        return str(output.content["response"])

    def get_session_ids(self) -> dict[str, str]:
        """Return the Claude session id recorded for each session.

        Mirrors the Copilot hook of the same name; the engine calls it
        (duck-typed) when writing a checkpoint. Keys are namespaced and carry
        their cwd because the engine merges every provider's map into one flat
        field, and our authored keys collide with Copilot's agent names —
        ``session_key: investigate`` on an agent named ``investigate``.

        Restored entries are re-exported alongside ones recorded this run, so a
        checkpoint taken before the keyed agent runs again does not drop them.

        Returns:
            Mapping of namespaced ``[session_key, cwd]`` to Claude session id.
        """
        merged = {**self._resume_session_ids, **self._session_ids}
        return {
            f"{_SESSION_KEY_NAMESPACE}{json.dumps([key, cwd])}": sid
            for (key, cwd), sid in merged.items()
        }

    def set_resume_session_ids(self, ids: dict[str, str]) -> None:
        """Seed session ids restored from a checkpoint.

        Entries that are not ours — another provider's, or malformed — are
        skipped rather than raising: one unreadable slice of a shared field
        must not fail the whole restore.

        Args:
            ids: Merged provider session map from the checkpoint, as written
                by :meth:`get_session_ids`.
        """
        restored: dict[tuple[str, str], str] = {}
        for raw_key, sid in ids.items():
            if not raw_key.startswith(_SESSION_KEY_NAMESPACE):
                continue
            try:
                parsed = json.loads(raw_key.removeprefix(_SESSION_KEY_NAMESPACE))
            except (ValueError, TypeError):
                logger.debug("Ignoring unreadable session map entry %r", raw_key)
                continue
            # Shape-checked before unpacking, not after: valid JSON with the
            # wrong shape either raises (``[["x"],["y"]]`` is unhashable) or
            # silently stores a key nothing can ever match — ``[1, 2]`` keeps
            # ints, ``"ab"`` unpacks two characters, ``{"a": 1, "b": 2}``
            # unpacks dict keys — and each of those then re-exports cleanly
            # from :meth:`get_session_ids` into every later checkpoint.
            if not (
                isinstance(parsed, list)
                and len(parsed) == 2
                and all(isinstance(part, str) for part in parsed)
            ):
                logger.debug("Ignoring malformed session map entry %r", raw_key)
                continue
            key, cwd = parsed
            restored[(key, cwd)] = sid
        self._resume_session_ids = restored

    async def _resolve_resume_session(
        self, session_key: str, cwd: str, *, managed: bool = False
    ) -> str | None:
        """Return the session id to resume for ``session_key``, if usable.

        A session recorded this run takes precedence over one restored from a
        checkpoint. The id is returned only once its transcript is confirmed
        present: ``--resume`` for a session the CLI cannot find aborts it
        *before running the agent*, so an ordinary first iteration or a pruned
        transcript would otherwise become a hard failure.

        Args:
            session_key: The agent's workflow-authored session key.
            cwd: Resolved working directory for this execution.

        Returns:
            A resumable session id, or ``None`` to start a fresh session.
        """
        session_id = self._session_ids.get((session_key, cwd)) or self._resume_session_ids.get(
            (session_key, cwd)
        )
        if session_id is None:
            return None
        if get_session_info is None and project_key_for_directory is None:
            # The SDK stopped exporting both lookup symbols (warned about once
            # at construction). Never hand the id over unverified — a fresh
            # session is the safer degradation.
            logger.debug(
                "Session lookup unavailable in this claude-agent-sdk build; "
                "starting a fresh session for session_key '%s'.",
                session_key,
            )
            return None

        # Off the event loop: on a miss ``get_session_info`` falls through to
        # a `git worktree list` subprocess (5s timeout), which would otherwise
        # stall every concurrently running agent.
        if managed:
            # The SDK fallback may run an unowned `git worktree list` process.
            # Managed sessions require the exact same-cwd transcript instead.
            exists = self._session_transcript_exists(session_id, cwd, exact_only=True)
        else:
            exists = await asyncio.to_thread(self._session_transcript_exists, session_id, cwd)
        if not exists:
            logger.warning(
                "Claude session %s for session_key '%s' could not be found under %s "
                "(the CLI prunes transcripts on its own schedule); starting a fresh session.",
                session_id,
                session_key,
                cwd,
            )
            return None

        logger.info(
            "Resuming Claude session %s for session_key '%s' under %s.",
            session_id,
            session_key,
            cwd,
        )
        return session_id

    @staticmethod
    def _session_transcript_exists(session_id: str, cwd: str, *, exact_only: bool = False) -> bool:
        """Report whether ``session_id`` has a transcript resumable from ``cwd``.

        Checks the exact on-disk path the CLI uses,
        ``<config>/projects/<project key for cwd>/<id>.jsonl``, rather than
        trusting ``get_session_info``, which derives a *summary* and returns
        ``None`` when it cannot, so a resumable session can look absent. It
        also resolves through sibling git worktrees and a global project scan,
        which is wider than the ``(session_key, cwd)`` scoping we promise
        authors, so its answer is accepted only when the ``cwd`` it recorded
        matches ours. It is still consulted as a fallback, since it tolerates
        a hash mismatch for very long paths the exact check cannot model.
        """
        try:
            if project_key_for_directory is not None:
                config_dir = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
                projects = Path(unicodedata.normalize("NFC", config_dir)) / "projects"
                transcript = projects / project_key_for_directory(cwd) / f"{session_id}.jsonl"
                if transcript.is_file():
                    return True

            if exact_only or get_session_info is None:
                return False
            info = get_session_info(session_id, directory=cwd)
            if info is None:
                return False
            recorded_cwd = getattr(info, "cwd", None)
            if recorded_cwd is None:
                return False
            return os.path.realpath(recorded_cwd) == os.path.realpath(cwd)
        except Exception:
            # A lookup that errors must not take the run down; the caller
            # simply starts a fresh session.
            logger.debug("Session lookup failed for %s under %s", session_id, cwd, exc_info=True)
            return False

    def _warn_settings_dir_without_project_tier(
        self,
        agent: AgentDef,
        effective_sources: Sequence[SettingSource],
        *,
        builtin_file_tools: bool,
    ) -> None:
        """Warn that a ``settings_dir`` discovers no skills, and say what it does do.

        A settings_dir whose ``project`` tier is not enabled discovers no
        skills. ``conductor validate`` warns about this, but ``conductor run``
        never calls the static validator, so without this the run is silent
        about a no-op the author is relying on. Warned rather than raised,
        matching validate's own choice: the workflow is not wrong, just
        ineffective.

        What the directory *still* does depends on the agent's tool policy.
        ``add_dirs`` widens the CLI's built-in file tools, so under the
        ``claude_code`` preset the filesystem grant is the one effect the
        author did not ask for and the only one they get. With no built-in
        tools — ``native_tools: none``, or the agent's own ``tools: []`` —
        there is no file tool for the grant to widen, and claiming otherwise
        would send the author to remove a grant that has no effect.

        Args:
            agent: The agent being executed.
            effective_sources: The session's settings tiers.
            builtin_file_tools: Whether the session's tool set is the
                ``claude_code`` preset, the only one carrying file tools.
        """
        if agent.settings_dir is None or "project" in effective_sources:
            return
        opted_out = agent.skills == []
        key = (agent.settings_dir, opted_out, builtin_file_tools)
        if key in self._settings_dir_tier_warned:
            return
        self._settings_dir_tier_warned.add(key)
        # The remedy depends on the cause, as it does in config/validator.py:
        # telling an author to add 'project' when their own `skills: []` is
        # what zeroed the tier sends them to add a value that is already
        # there, and the warning keeps firing.
        #
        # The other arm covers two of validator.py's causes at once -- a
        # missing tier, and a per-agent provider override, where the tier
        # cannot be enabled at all because the schema accepts
        # `setting_sources` only when `runtime.provider` is
        # 'claude-agent-sdk'. The provider does not know the workflow-level
        # provider name, so the wording names the requirement rather than
        # prescribing an edit that would be refused on that path.
        remedy = (
            "This agent's own 'skills: []' opts it out of the settings tiers "
            "entirely; remove it to let the tier apply"
            if opted_out
            else "Enable the 'project' tier via runtime.provider.setting_sources, "
            "which requires runtime.provider itself to be 'claude-agent-sdk'"
        )
        if builtin_file_tools:
            logger.warning(
                "Agent '%s' sets settings_dir=%r but its session does not enable the "
                "'project' settings tier, so no skills are discovered from that "
                "directory. The directory is still granted to the model's built-in "
                "file tools (native_tools: claude_code). %s, or remove settings_dir "
                "if the filesystem grant was not intended.",
                agent.name,
                agent.settings_dir,
                remedy,
            )
            return
        # Fixed literals chosen by code, never a runtime value: `logger` does
        # no markup parsing, and this keeps the message shape stable anyway.
        policy = "its explicit 'tools: []'" if agent.tools == [] else "'native_tools: none'"
        logger.warning(
            "Agent '%s' sets settings_dir=%r but its session does not enable the "
            "'project' settings tier, so no skills are discovered from that "
            "directory. Under %s the agent has no built-in file tool that could "
            "use the directory either, so settings_dir currently has no effect. "
            "%s, or remove settings_dir.",
            agent.name,
            agent.settings_dir,
            policy,
            remedy,
        )

    @staticmethod
    def _refuse_explicit_no_tools_with_mcp(
        agent: AgentDef, session_servers: Mapping[str, Any]
    ) -> None:
        """Refuse an explicit ``tools: []`` on an agent that would get MCP servers.

        The run-time half of ``config/validator.py::_check_agent_tools``, which
        rejects the same combination at ``conductor validate`` — but
        ``conductor run`` never calls the validator, and without this the
        provider would attach every server and, under ``dontAsk``, pre-approve
        it: exactly the tools the agent declared it does not have.

        Checked against the *merged* map, so a plugin's servers count as well
        as the workflow's, and under either ``native_tools`` value: an explicit
        opt-out is the agent's own statement and no workflow setting widens it.
        An omitted ``tools:`` is not refused — under ``native_tools: none``
        that is the supported MCP-only configuration.

        Raises:
            ProviderError: If ``agent.tools == []`` and ``session_servers`` is
                non-empty.
        """
        if agent.tools != [] or not session_servers:
            return
        names = ", ".join(repr(name) for name in session_servers)
        raise ProviderError(
            f"Agent '{agent.name}' sets 'tools: []' (no tools), but MCP servers "
            f"would still attach to its session ({names}). This provider has no "
            f"per-agent switch for MCP servers, so the agent would run with tools "
            f"it declared it does not have.",
            suggestion=(
                "Remove 'tools: []' so the agent omits 'tools:' (under the default "
                "'native_tools: none' it then gets the MCP servers and no built-in "
                "tools), or remove the MCP servers — from 'runtime.mcp_servers', or "
                "with 'mcp: false' on the plugin that ships them."
            ),
            is_retryable=False,
        )

    @staticmethod
    def _mcp_permission_rules(server_names: Iterable[str]) -> list[str]:
        """Server-scoped ``allowed_tools`` rules for the declared MCP servers.

        With no built-in tools the session runs under ``dontAsk``, which denies
        anything not pre-approved. MCP tools are not built-ins and would be
        denied too, so each *declared* server is pre-approved by name —
        ``mcp__<server>__*``, the CLI's own server-scoped rule shape. Nothing
        broader is ever produced: there is no ``*``, no ``mcp__*``, and no rule
        that is not anchored to one literal server name, so a server the
        workflow did not declare cannot be reached even if the CLI somehow
        attached it (``strict_mcp_config=True`` already stops that).

        The name is validated rather than escaped. ``__`` is the rule's own
        field delimiter and ``,`` joins rules into one ``--allowedTools``
        value, so a name carrying either would silently split into extra
        rules — ``a__*,Bash`` would add a rule of its own, and ``a__b`` would
        read as server ``a``. :data:`~conductor.plugins.manifest.MCP_PERMISSION_SAFE_NAME`
        is the repository's plugin/skill ``SAFE_NAME`` charset tightened for
        this rule's delimiter; the validator uses the same pattern, so
        ``conductor validate`` and ``conductor run`` refuse the same names. A
        name outside it fails closed: normalising it silently would mean the
        rule no longer names the server the workflow declared.

        Args:
            server_names: Keys of the merged workflow + plugin MCP server map.

        Returns:
            One ``mcp__<server>__*`` rule per server, in input order.

        Raises:
            ProviderError: If a server name cannot form an unambiguous rule.
        """
        from conductor.plugins.manifest import MCP_PERMISSION_SAFE_NAME

        rules: list[str] = []
        for name in server_names:
            if not MCP_PERMISSION_SAFE_NAME.match(name):
                raise ProviderError(
                    f"MCP server name {name!r} cannot be granted a permission rule "
                    f"on claude-agent-sdk. With no built-in tools each declared "
                    f"server is pre-approved as 'mcp__<server>__*', and these rules "
                    f"are delimited by '__' and joined with ',', so this name could "
                    f"split into a rule naming a different server or granting tools "
                    f"the workflow never declared.",
                    suggestion=(
                        "Rename the server using only letters, digits, '-' and "
                        "single '_' characters, not starting or ending with '_'. A "
                        "'.' is not allowed: the CLI rewrites it to '_' when it "
                        "builds tool names, so a dotted rule would never match. The "
                        "name is declared in 'runtime.mcp_servers' or by a plugin "
                        "that ships it."
                    ),
                    is_retryable=False,
                )
            rules.append(f"mcp__{name}__*")
        return rules

    @staticmethod
    def _resolve_tool_config(
        tools: list[str] | None,
        agent: AgentDef,
        *,
        skills_enabled: bool,
        agents_enabled: bool = False,
        native_tools: ClaudeNativeTools = "none",
    ) -> tuple[Any, str | None]:
        """Resolve the SDK ``tools`` and ``permission_mode`` for an agent.

        Conductor's ``tools:`` allowlist contains workflow-tool names that
        resolve through ``runtime.tools`` — they are NOT Claude CLI tool
        identifiers. We therefore refuse to forward a non-empty allowlist
        to the SDK rather than silently grant the wrong native tools.

        The ``tools`` argument is the executor's *resolved* list from
        :func:`conductor.executor.agent.resolve_agent_tools`. That function
        erases the distinction between an omitted ``tools:`` and an explicit
        ``tools: []``: both arrive here as an empty list whenever the
        workflow declares no workflow-level ``tools:`` (``config.tools`` is
        empty; a non-empty list makes an omitted agent resolve non-empty). We
        therefore consult the RAW ``agent.tools`` field — the only place the
        omitted-vs-explicit signal survives — to pick the default.

        Semantics:

        * ``tools`` empty (``[]`` or ``None``) and ``agent.tools is None`` —
          the agent omitted ``tools:``. What that grants is the workflow's
          choice, not a default of this provider: ``native_tools="none"``
          (the default) grants no built-ins, exactly as an explicit
          ``tools: []`` does; ``native_tools="claude_code"`` grants the full
          preset (filesystem, bash, web) and bypasses permissions, matching
          what the user gets from the bare ``claude`` CLI. The preset used to
          be unconditional here, which made every agent on this provider a
          filesystem/shell/web agent without the workflow ever saying so.
        * ``tools`` empty and ``agent.tools == []`` — explicit "no tools"
          request. Pass an empty list to the SDK so all tools are disabled,
          regardless of ``native_tools``: an explicit opt-out outranks a
          workflow-level grant. When skills are enabled, grant the ``Skill``
          tool back: an empty base tool set would otherwise leave the declared
          skill unreachable, silently ignoring the ``skills:`` the workflow
          asked for.

        Both no-built-ins paths return ``"dontAsk"`` rather than ``None``.
        ``None`` leaves the CLI on its ``default`` mode, which *prompts* for
        anything unapproved — and a workflow run is non-interactive, so a
        prompt is a hang rather than a question. ``"dontAsk"`` denies instead,
        and the declared MCP servers are pre-approved by name through
        ``allowed_tools`` (see :meth:`_mcp_permission_rules`), which is what
        keeps an MCP-driven agent working with no built-in tools at all.
        * ``tools`` non-empty — raise ``ProviderError``. Workflow tool
          name → CLI tool ID translation is not implemented (tracked as
          a follow-up). Silently dropping the allowlist would be a
          security regression; silently passing it through could grant
          the wrong native tool. Refuse loudly.

        Args:
            tools: The executor-resolved ``tools:`` allowlist for this agent.
            agent: The agent definition. ``agent.tools`` carries the raw
                omitted-vs-explicit-empty signal; ``agent.name`` is used in
                the error message.
            skills_enabled: Whether this agent can reach a skill by any
                route — resolved by Conductor (``skills:``/``plugins:``) *or*
                discovered by the CLI itself from a non-empty
                ``setting_sources`` (an agent's own ``skills: []`` opts out
                of the tier and so out of this too). Adds the ``Skill`` tool
                to an explicit ``tools: []`` as its one carve-out. Without the
                tool the CLI shows the model no skill listing at all, so a
                tier would discover skills that can never be reached.
            agents_enabled: Whether this agent's plugins ship subagents. With
                no built-in tools there is no dispatch tool to reach them, so
                this is refused rather than silently registering unreachable
                subagents.
            native_tools: ``runtime.provider.native_tools``. Governs the
                omitted-``tools:`` case only.

        Returns:
            A ``(sdk_tools, permission_mode)`` tuple suitable for
            ``ClaudeAgentOptions``.

        Raises:
            ProviderError: If ``tools`` is a non-empty list, or if the agent
                would end up with no dispatch tool for its plugin subagents.
        """
        if not tools:
            # The executor passes [] for BOTH "omitted (no workflow tools to
            # inherit)" and explicit "tools: []". Disambiguate via the raw
            # per-agent field, which the executor's resolution erased.
            if agent.tools is None and native_tools == "claude_code":
                # Explicitly opted in -> claude_code preset (filesystem/bash/
                # web) with permissions auto-approved.
                return _DEFAULT_TOOL_PRESET, "bypassPermissions"
            # Everything else -> no built-in tools. Either the agent asked for
            # that with `tools: []`, or the workflow left `native_tools` at
            # its secure default. The Skill tool is the one exception, and
            # only when skills are on: it loads declared skill content and
            # grants nothing else. The SDK auto-allows it via `Skill(<name>)`
            # in allowed_tools, so it needs no permission bypass.
            explicit_opt_out = agent.tools is not None
            if agents_enabled:
                # `--tools ""` leaves the model no tool to dispatch with, so
                # the registered subagents would be unreachable — the same
                # failure the Skill carve-out above exists to prevent. Unlike
                # `Skill`, this SDK exposes no verifiable identifier for the
                # dispatch tool, so there is nothing to grant back; guessing
                # a name is what this provider refuses to do elsewhere.
                #
                # Reached from two directions now, and the remedy differs:
                # an explicit `tools: []` is the agent's own opt-out, while
                # the default `native_tools: none` is workflow-level. Naming
                # the wrong one sends the author to a setting that is not
                # what is denying them.
                cause = (
                    "sets 'tools: []'"
                    if explicit_opt_out
                    else "runs under 'native_tools: none' (the default)"
                )
                remedy = (
                    "Remove 'tools: []' from the agent and set "
                    "'runtime.provider.native_tools: claude_code'"
                    if explicit_opt_out
                    else "Set 'runtime.provider.native_tools: claude_code'"
                )
                raise ProviderError(
                    f"Agent '{agent.name}' {cause} while its plugins ship subagents. "
                    f"An empty built-in tool set leaves the model no way to dispatch "
                    f"to them, so they would be registered and unreachable.",
                    # `agents: false` alone is not enough on this provider:
                    # reaching a plugin's skills means registering its root,
                    # which exposes its subagents again (the carve-out
                    # config/validator.py refuses). So the remedy names both
                    # switches rather than one that would be rejected next.
                    suggestion=(
                        f"{remedy} to grant the full claude_code preset; or disable "
                        "the plugin's subagents with 'agents: false' and, if that "
                        "plugin's skills are enabled, 'skills: false' as well "
                        "(registering the plugin root for its skills exposes its "
                        "subagents again); or run this agent on 'copilot'."
                    ),
                    is_retryable=False,
                )
            if skills_enabled:
                return [_SKILL_TOOL], _DENY_UNAPPROVED_PERMISSION_MODE
            return [], _DENY_UNAPPROVED_PERMISSION_MODE
        raise ProviderError(
            f"Agent '{agent.name}' resolves to tools={tools!r} (declared on "
            "the agent or inherited from the workflow-level 'tools:' list), "
            "but claude-agent-sdk does not support workflow tool allowlists "
            "(workflow tool names do not translate to Claude CLI tool IDs).",
            suggestion=(
                "Remove both the per-agent and workflow-level 'tools:'. Built-in "
                "tools are selected by 'runtime.provider.native_tools' "
                "('none' by default, 'claude_code' for the full preset), and "
                "'tools: []' disables every built-in tool (bar the Skill loader "
                "when the agent declares skills)."
            ),
        )

    @staticmethod
    def _process_assistant_blocks(
        blocks: list[Any],
        content_parts: list[str],
        pending_tools: dict[str, str],
        event_callback: EventCallback | None,
        verbose: bool = False,
        full_mode: bool = False,
    ) -> None:
        """Dispatch the content blocks of an ``AssistantMessage``.

        Appends text blocks to ``content_parts`` (the final-output buffer),
        forwards thinking blocks via ``agent_reasoning``, and registers
        tool_use blocks in ``pending_tools`` for later pairing with their
        results in :meth:`_process_tool_results`.

        Args:
            blocks: The ``AssistantMessage.content`` list.
            content_parts: Mutable list of text fragments accumulated so far.
            pending_tools: Mutable mapping of tool_use_id → tool_name.
            event_callback: Optional event forwarder.
            verbose: When True, also write to the verbose console.
            full_mode: When True, include argument / result previews.
        """
        for block in blocks:
            # Some SDK versions report block kind via a ``type`` string field
            # (snake_case), others rely on the dataclass class name (CamelCase).
            # Match both so we are robust to either packaging.
            block_type = getattr(block, "type", None) or type(block).__name__

            if block_type in ("text", "TextBlock"):
                text = getattr(block, "text", "")
                if text:
                    content_parts.append(text)
                    if event_callback:
                        _safe_callback(event_callback, "agent_message", {"content": text})

            elif block_type in ("thinking", "ThinkingBlock"):
                thinking = getattr(block, "thinking", "")
                if thinking:
                    if event_callback:
                        _safe_callback(
                            event_callback,
                            "agent_reasoning",
                            {"content": thinking},
                        )
                    if verbose:
                        _log_event_verbose("agent_reasoning", {"content": thinking}, full_mode)

            elif block_type in ("tool_use", "ToolUseBlock"):
                tool_name = getattr(block, "name", "unknown")
                tool_id = getattr(block, "id", "")
                tool_input = getattr(block, "input", {})
                pending_tools[tool_id] = tool_name
                data = {"tool_name": tool_name, "arguments": tool_input}
                if event_callback:
                    _safe_callback(event_callback, "agent_tool_start", data)
                if verbose:
                    _log_event_verbose("agent_tool_start", data, full_mode)

    @staticmethod
    def _process_tool_results(
        blocks: list[Any],
        pending_tools: dict[str, str],
        event_callback: EventCallback | None,
        verbose: bool = False,
        full_mode: bool = False,
    ) -> None:
        """Pair ``ToolResultBlock`` entries with their pending tool_use IDs.

        Emits ``agent_tool_complete`` for every result, looking up the
        original tool_name from ``pending_tools`` by ``tool_use_id``. If
        the SDK ever delivers a result without a matching pending entry
        (recovered session, races, etc.), the tool_name falls back to
        ``"unknown"`` rather than dropping the event.

        Args:
            blocks: The ``UserMessage.content`` list (a mix of tool results
                and prose).
            pending_tools: Mapping of tool_use_id → tool_name; entries are
                consumed (popped) as their results arrive.
            event_callback: Optional event forwarder.
            verbose: When True, also write to the verbose console.
            full_mode: When True, include result preview.
        """
        for block in blocks:
            block_type = getattr(block, "type", None) or type(block).__name__
            if block_type not in ("tool_result", "ToolResultBlock"):
                continue

            tool_use_id = getattr(block, "tool_use_id", "")
            tool_name = pending_tools.pop(tool_use_id, "unknown")
            content = getattr(block, "content", "")
            result_str = str(content)[:_TOOL_RESULT_PREVIEW_LEN] if content else None
            data = {"tool_name": tool_name, "result": result_str}

            if event_callback:
                _safe_callback(event_callback, "agent_tool_complete", data)
            if verbose:
                _log_event_verbose("agent_tool_complete", data, full_mode)

    @staticmethod
    def _build_error_message(message: Any) -> str:
        parts: list[str] = []

        errors = getattr(message, "errors", None)
        if errors:
            parts.append("; ".join(str(e) for e in errors))

        result = getattr(message, "result", None)
        if result:
            parts.append(str(result))

        stop_reason = getattr(message, "stop_reason", None)
        if stop_reason:
            parts.append(f"stop_reason={stop_reason}")

        num_turns = getattr(message, "num_turns", None)
        if num_turns is not None:
            parts.append(f"after {num_turns} turns")

        if parts:
            return f"Claude Agent SDK execution failed: {', '.join(parts)}"
        return "Claude Agent SDK execution failed (no details available)"

    @staticmethod
    def _build_output(
        content_parts: list[str],
        structured_output: Any,
        agent: AgentDef,
        model: str | None,
        input_tokens: int,
        output_tokens: int,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        last_call_input_tokens: int | None = None,
        partial: bool = False,
        *,
        billing_mode: BillingMode,
        cache_write_1h_tokens: int | None = None,
    ) -> AgentOutput:
        """Assemble the final ``AgentOutput`` from accumulated execution state.

        Resolution order for ``content``:

        1. SDK-provided ``structured_output`` (preferred — already parsed by
           the SDK from a JSON-Schema response).
        2. JSON-parsed concatenation of text blocks (when ``agent.output`` is
           declared — fails loudly with ``ValidationError`` on parse error
           unless this is partial output, in which case the raw text is
           wrapped under ``{"response": ...}``).
        3. Bare ``{"response": ...}`` wrapper (when no schema declared).

        Args:
            content_parts: Text fragments captured from AssistantMessages.
            structured_output: SDK ``ResultMessage.structured_output`` value.
            agent: Agent definition (used for schema awareness and error msg).
            model: SDK-reported model identifier.
            input_tokens: Cumulative input tokens, inclusive of the cache
                counts below (see ``AgentOutput.input_tokens``).
            output_tokens: Cumulative output tokens.
            cache_read_tokens: Cumulative tokens read from the prompt cache.
            cache_write_tokens: Cumulative tokens written to the prompt cache.
            cache_write_1h_tokens: Known one-hour writes within that total.
            last_call_input_tokens: Prompt tokens of the most recent single
                API call (issue #412), or ``None`` when unavailable.
            partial: True when the output is from a mid-stream interrupt.
                Disables strict schema enforcement so partial best-effort
                output is preferred over hard failure.

        Returns:
            Populated ``AgentOutput`` ready to return from :meth:`execute`.

        Raises:
            ValidationError: If ``agent.output`` is declared, this is not
                a partial output, and the response cannot be parsed as JSON.
        """
        from conductor.exceptions import ValidationError

        if structured_output is not None:
            if isinstance(structured_output, dict):
                content = structured_output
            elif isinstance(structured_output, str):
                try:
                    content = json.loads(structured_output)
                except json.JSONDecodeError as e:
                    # If the agent declared a schema, a non-JSON
                    # structured_output value is a contract violation —
                    # downstream routes/templates assume the schema holds.
                    # Tolerate only on partial output (interrupt) where
                    # we'd rather surface what we have than nothing.
                    if agent.output and not partial:
                        raise ValidationError(
                            f"Agent '{agent.name}' declared an output schema "
                            f"but returned non-JSON structured_output: "
                            f"{structured_output[:200]!r}",
                            suggestion=(
                                "Ensure the prompt instructs the model to "
                                "emit JSON matching the declared `output:` "
                                "fields, or remove the `output:` schema."
                            ),
                            failure_kind="parse_error",
                        ) from e
                    content = {"response": structured_output}
            else:
                # The SDK returned ``structured_output`` of a shape the
                # provider does not understand (not a dict, not a str —
                # likely an SDK version drift). If the agent declared an
                # output schema, silently coercing to ``{"response": ...}``
                # would violate the schema contract; downstream routes /
                # templates that key off declared fields would then fail
                # with confusing KeyError / UndefinedError in unrelated
                # parts of the workflow.
                # SDK wire drift, not a malformed model answer: unclassified.
                if agent.output and not partial:
                    raise ValidationError(
                        f"Agent '{agent.name}' declared an output schema but "
                        f"the SDK returned structured_output of unexpected "
                        f"type {type(structured_output).__name__}: "
                        f"{str(structured_output)[:200]!r}",
                        suggestion=(
                            "Pin or upgrade claude-agent-sdk to a compatible "
                            "version, or remove the `output:` schema."
                        ),
                    )
                content = {"response": str(structured_output)}
        elif agent.output:
            combined = "\n".join(content_parts)
            try:
                content = json.loads(combined)
            except json.JSONDecodeError as e:
                if not partial:
                    raise ValidationError(
                        f"Agent '{agent.name}' declared an output schema but "
                        f"returned non-JSON text: {combined[:200]!r}",
                        suggestion=(
                            "Ensure the prompt instructs the model to emit "
                            "JSON matching the declared `output:` fields, "
                            "or remove the `output:` schema."
                        ),
                        failure_kind="parse_error",
                    ) from e
                content = {"response": combined}
        else:
            content = {"response": "\n".join(content_parts)}

        total = input_tokens + output_tokens
        return AgentOutput(
            content=content,
            raw_response=structured_output or "\n".join(content_parts),
            tokens_used=total if total else None,
            input_tokens=input_tokens or None,
            output_tokens=output_tokens or None,
            cache_read_tokens=cache_read_tokens or None,
            cache_write_tokens=cache_write_tokens or None,
            cache_write_1h_tokens=cache_write_1h_tokens,
            last_call_input_tokens=last_call_input_tokens,
            model=model,
            partial=partial,
            billing_mode=billing_mode,
        )


def _log_event_verbose(event_type: str, data: dict[str, Any], full_mode: bool) -> None:
    """Pretty-print an SDK event to the verbose console (stderr) and log file.

    ``execute()`` only calls this helper when its own CLI import succeeded,
    so the ``try/except ImportError`` around ``_file_console`` is belt-and-
    braces — kept in case a caller invokes the helper directly without
    going through ``execute()``.
    """
    from rich.text import Text

    from conductor.console import make_console

    try:
        from conductor.cli.run import _file_console
    except ImportError:
        _file_console = None

    console = make_console(stderr=True, highlight=False)

    def _print(renderable: Any) -> None:
        console.print(renderable)
        if _file_console is not None:
            _file_console.print(renderable)

    if event_type == "agent_tool_start":
        tool_name = data.get("tool_name", "unknown")
        text = Text()
        text.append("    ├─ ", style="dim")
        text.append("🔧 ", style="")
        text.append(str(tool_name), style="cyan bold")
        _print(text)

        if full_mode:
            args = data.get("arguments")
            if args:
                args_str = str(args)
                args_preview = (
                    args_str[:_VERBOSE_ARG_PREVIEW_LEN] + "..."
                    if len(args_str) > _VERBOSE_ARG_PREVIEW_LEN
                    else args_str
                )
                arg_text = Text()
                arg_text.append("    │     ", style="dim")
                arg_text.append("args: ", style="dim italic")
                arg_text.append(args_preview, style="dim")
                _print(arg_text)

    elif event_type == "agent_tool_complete":
        tool_name = data.get("tool_name")
        if tool_name:
            text = Text()
            text.append("    │  ", style="dim")
            text.append("✓ ", style="green")
            text.append(str(tool_name), style="dim")
            _print(text)

        if full_mode:
            result = data.get("result")
            if result:
                result_str = str(result)
                result_preview = (
                    result_str[:_VERBOSE_RESULT_PREVIEW_LEN] + "..."
                    if len(result_str) > _VERBOSE_RESULT_PREVIEW_LEN
                    else result_str
                )
                result_text = Text()
                result_text.append("    │     ", style="dim")
                result_text.append("result: ", style="dim italic")
                result_text.append(result_preview, style="dim")
                _print(result_text)

    elif event_type == "agent_reasoning":
        if full_mode:
            reasoning = data.get("content", "")
            if reasoning:
                display = (
                    reasoning[:_REASONING_PREVIEW_LEN] + "..."
                    if len(reasoning) > _REASONING_PREVIEW_LEN
                    else reasoning
                )
                text = Text()
                text.append("    │  ", style="dim")
                text.append("💭 ", style="")
                text.append(display.replace("\n", " "), style="italic dim")
                _print(text)


def _safe_callback(callback: EventCallback, event_type: str, data: dict[str, Any]) -> None:
    try:
        callback(event_type, data)
    except Exception:
        logger.debug("Error in event_callback for %s", event_type, exc_info=True)


def _classify_startup_failure(msg: str) -> str | None:
    """Return a launch-failure hint for a ``CLIConnectionError`` message.

    The SDK reuses ``CLIConnectionError`` for failures to *spawn* the CLI, not
    just to talk to a running one. A missing working directory gets a dedicated
    message; ``ENOTDIR`` (the path is a file) and ``EACCES`` arrive through the
    generic "Failed to start Claude Code: <errno>" arm instead. The generic
    connection advice sends users to check firewalls for what is a bad path.

    Matching on upstream free text was audited against ``claude-agent-sdk``
    0.2.87: CLI stderr never reaches a ``CLIConnectionError`` message (a
    non-zero exit becomes ``ProcessError``, which this function never sees), so
    a tool emitting "permission denied" cannot be misfiled as a launch failure.

    Args:
        msg: Lower-cased exception message.

    Returns:
        A tailored hint, or ``None`` when the message is not a launch failure
        and the generic connection advice applies.
    """
    if "working directory does not exist" in msg:
        return (
            "The working directory disappeared between the engine's existence "
            "check and the CLI launch — the agent's working_dir, or the process "
            "cwd when none is set. Check whether an earlier step (e.g. a script "
            "agent) deletes or moves it mid-run."
        )
    if "not a directory" in msg or "permission denied" in msg:
        # The offending path may be the working directory or the CLI binary --
        # the errno text does not say which -- so name both.
        return (
            "The `claude` CLI could not be started. Check that the agent's "
            "working_dir points at an existing, readable directory and that "
            "the `claude` binary is executable."
        )
    return None


def _classify_error_suggestion(exc: BaseException) -> str:
    """Build a remediation hint tailored to the kind of failure observed.

    Inspects the exception class hierarchy and message text to provide an
    actionable hint per failure mode (CLI missing, auth, rate limit,
    network, parse, generic). A single generic suggestion would be
    actively misleading for most failures.
    """
    cls = type(exc).__name__
    msg = str(exc).lower()

    if cls == "CLINotFoundError":
        return (
            "The `claude` CLI is not installed or not on PATH. Install it from "
            "https://docs.anthropic.com/claude/docs/claude-code and verify with `claude --version`."
        )
    if cls == "CLIConnectionError":
        startup_hint = _classify_startup_failure(msg)
        if startup_hint is not None:
            return startup_hint
        return (
            "Could not connect to the `claude` CLI. Check that the binary is "
            "executable and that no firewall is blocking its spawned subprocess."
        )
    if cls in ("CLIJSONDecodeError", "MessageParseError"):
        return (
            "The Claude Agent SDK returned a malformed response. This usually "
            "indicates an SDK version mismatch — try upgrading "
            "`claude-agent-sdk` and the `claude` CLI to compatible versions."
        )
    if cls == "ProcessError":
        # Authentication and rate-limit failures surface as ProcessError with
        # a non-zero exit code; differentiate by stderr content where possible.
        if "auth" in msg or "api key" in msg or "unauthorized" in msg or "401" in msg:
            return (
                "Authentication failed. Verify `ANTHROPIC_API_KEY` is set and "
                "valid, or run `claude login` to refresh credentials."
            )
        if "rate" in msg or "429" in msg or "quota" in msg:
            return (
                "Rate-limited or quota exceeded. Retry after the cooldown, or "
                "lower the workflow's concurrency / iteration count."
            )
        if "network" in msg or "connection" in msg or "timeout" in msg:
            return (
                "Network connectivity issue reaching the Anthropic API. Check "
                "your internet connection and any proxy / firewall settings."
            )
        return (
            "The `claude` CLI subprocess failed. Inspect the error output "
            "above for the underlying cause."
        )

    # Generic fallback — only reached for non-SDK exception classes that
    # somehow propagated up. Keep the original advice as a last resort.
    return "Check that the `claude` CLI is installed and accessible."


def _is_retryable_exception(exc: BaseException) -> bool:
    """Classify an SDK exception as retryable based on type and message.

    Retryable conditions (transient, may succeed on a second attempt):
    network failures, rate limits, server-side 5xx, connection drops.

    Non-retryable: auth (401/403), bad request (400), malformed responses,
    missing CLI, unrecognized errors.
    """
    cls = type(exc).__name__
    msg = str(exc).lower()

    if cls in ("CLIJSONDecodeError", "MessageParseError", "CLINotFoundError"):
        return False

    if cls == "CLIConnectionError":
        # A failure to *launch* the CLI (bad working_dir, non-executable
        # binary) is deterministic — a retry lands on the same path. Only
        # genuine connection drops to a running subprocess are transient.
        return _classify_startup_failure(msg) is None

    if cls == "ProcessError":
        if "auth" in msg or "401" in msg or "403" in msg or "unauthorized" in msg:
            return False
        if "rate" in msg or "429" in msg or "quota" in msg or "overload" in msg:
            return True
        if "500" in msg or "502" in msg or "503" in msg or "504" in msg:
            return True
        return bool("network" in msg or "connection" in msg or "timeout" in msg)

    return False


# ``stop_reason`` values naming a failure the model API itself reported.
_API_FAILURE_STOP_REASONS = frozenset({"rate_limit", "overloaded", "overload", "server_error"})


def _result_failure_kind(message: Any) -> Literal["provider_error", "timeout"] | None:
    """Classify a ``ResultMessage(is_error=True)`` that reports a model API failure.

    Only an explicit API status or an API failure ``stop_reason`` counts;
    turn limits, tool errors and free-form error text stay unclassified.
    """
    status = getattr(message, "api_error_status", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return "timeout" if status == 408 else "provider_error"
    stop_reason = getattr(message, "stop_reason", None)
    if isinstance(stop_reason, str) and stop_reason.lower() in _API_FAILURE_STOP_REASONS:
        return "provider_error"
    return None


def _is_retryable_result(message: Any) -> bool:
    """Classify a ResultMessage(is_error=True) as retryable.

    Inspects ``stop_reason``, ``api_error_status``, and the accumulated
    error text. Mirrors :func:`_is_retryable_exception` semantics:
    rate limits and 5xx are retryable; auth and bad requests are not.
    """
    status = getattr(message, "api_error_status", None)
    if isinstance(status, int):
        if status in (401, 403, 400):
            return False
        if status == 429 or 500 <= status < 600:
            return True

    stop_reason = getattr(message, "stop_reason", None)
    if isinstance(stop_reason, str):
        sr = stop_reason.lower()
        if sr in ("rate_limit", "overloaded", "overload", "server_error"):
            return True
        if sr in ("max_tokens", "max_turns", "stop_sequence", "tool_use", "end_turn"):
            # These are normal completion signals, not transient errors.
            # If is_error=True with one of these stop reasons, it's a logic
            # error in the agent — retry won't help.
            return False

    # Fall back to string inspection of the accumulated error text.
    text = " ".join(
        str(p)
        for p in (
            getattr(message, "errors", None) or [],
            getattr(message, "result", None) or "",
            stop_reason or "",
        )
        if p
    ).lower()
    if "rate" in text or "429" in text or "quota" in text or "overload" in text:
        return True
    if "500" in text or "502" in text or "503" in text or "504" in text:
        return True
    return bool("network" in text or "connection" in text or "timeout" in text)
