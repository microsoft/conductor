"""Provider capability descriptors and validator/runtime cross-check primitives.

Every :class:`~conductor.providers.base.AgentProvider` subclass declares a
class-level :class:`ProviderCapabilities` descriptor so that ``conductor
validate`` can statically cross-check workflow features against what the
provider actually supports. See issue #241 for design rationale.

The schema is intentionally **declarative and provider-agnostic** — no
top-level imports of provider SDK modules or heavy engine modules here, so
it can be referenced from anywhere without risking circular imports at
module load time. The one exception is :data:`ReasoningEffortLevel`, which
re-exports :data:`conductor.providers.reasoning.ReasoningEffort` as the
single source of truth for the reasoning-effort vocabulary (#299) —
``reasoning`` is a narrow leaf module (it depends only on
``conductor.templating``) so importing it here introduces no cycle. The
lazy :func:`get_capabilities` resolver performs deferred ``importlib``
imports of provider modules so callers don't need to instantiate providers
(i.e. no API keys required for ``validate``).
"""

from __future__ import annotations

import inspect
import logging
import os
from typing import TYPE_CHECKING, Final, Literal

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from conductor.plugins.manifest import PluginFlavor
from conductor.providers.reasoning import ReasoningEffort
from conductor.telemetry import guards

if TYPE_CHECKING:
    from conductor.config.schema import ProviderSettings
    from conductor.providers.base import AgentProvider

logger = logging.getLogger(__name__)


# Stable / experimental are the only tiers for v1. Promotion criteria for
# experimental → stable are documented in docs/providers/experimental.md.
ProviderTier = Literal["stable", "experimental"]

# How a provider enforces an agent's declared ``output:`` schema.
#
# - ``native`` — the SDK has first-class structured-output support
#   (e.g. JSON Schema / Tool Use that the model is constrained to follow).
# - ``prompt_injection`` — the schema is appended to the prompt and the
#   model is asked to comply. Works but may produce malformed JSON.
# - ``none`` — the provider has no schema enforcement at all; declaring
#   ``output:`` on an agent that uses such a provider is an error.
StructuredOutputMode = Literal["native", "prompt_injection", "none"]

# Vocabulary of reasoning effort levels recognized across providers. The
# capability descriptor lists which subset the provider supports; ``None``
# means the provider has no reasoning-effort concept at all. Re-exported
# from ``providers.reasoning`` (rather than re-declared) so the two Literals
# can never drift out of sync — see the module docstring above.
ReasoningEffortLevel = ReasoningEffort


class ProviderCapabilities(BaseModel):
    """Declarative summary of what a provider does and does not support.

    Attached to each :class:`AgentProvider` subclass as a class-level
    ``CAPABILITIES`` attribute. The validator reads these declarations
    statically (without instantiating the provider) to surface workflow ↔
    provider mismatches at ``conductor validate`` time.

    Capability values are **contracts**: the provider MUST honor what it
    declares. Lying in the descriptor undermines the whole framework — if
    a capability claim cannot be honored under all conditions, declare the
    weaker value. ``docs/providers/experimental.md`` lists which carve-outs
    are permitted for experimental providers, the promotion criteria, and the
    stability disclaimer; ``docs/development/providers.md`` holds the shared
    parity rules.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    tier: ProviderTier
    """Stability tier. ``experimental`` allows specific parity carve-outs
    (see ``docs/providers/experimental.md``); ``stable`` may not."""

    mcp_tools: bool
    """``True`` when the provider forwards workflow-level ``mcp_servers``
    to the underlying SDK. Workflows that declare ``runtime.mcp_servers``
    against a provider with ``mcp_tools=False`` fail validation."""

    workflow_tools_passthrough: bool
    """``True`` when an agent's ``tools:`` allowlist is honored by the
    provider. Workflows that set ``tools:`` against a provider with
    ``workflow_tools_passthrough=False`` fail validation — silently
    dropping the allowlist is a security regression."""

    empty_tools_supported: bool = True
    """Whether authored ``tools: []`` genuinely disables tools. Independent of
    allowlist passthrough: read-only CLI modes may retain built-in tools."""

    streaming_events: bool
    """``True`` when the provider emits ``agent_message`` / ``agent_tool_*``
    events incrementally during execution (vs. only at completion)."""

    native_otel_spans: bool = False
    """``True`` when the provider's SDK emits OpenTelemetry spans for agent
    operations, including tools, without Conductor creating duplicates."""

    agent_reasoning_events: bool
    """``True`` when the provider emits ``agent_reasoning`` events for
    thinking / chain-of-thought content."""

    reasoning_effort: tuple[ReasoningEffortLevel, ...] | None
    """Supported reasoning-effort levels. ``None`` means the provider has
    no reasoning-effort concept at all. An agent declaring
    ``reasoning.effort: X`` against a provider whose tuple does not
    include ``X`` fails validation. Empty tuple is invalid — use ``None``."""

    structured_output: StructuredOutputMode
    """How the provider enforces an agent's ``output:`` schema. See
    :data:`StructuredOutputMode`."""

    interrupt: bool
    """``True`` when the provider monitors ``interrupt_signal`` and can
    return partial output mid-execution (Esc / Ctrl+G in the CLI)."""

    max_session_seconds: bool
    """``True`` when the provider enforces the workflow's
    ``max_session_seconds`` wall-clock timeout. False means the setting
    is silently ignored — workflows that set it fail validation."""

    checkpoint_resume: bool
    """``True`` when provider session state survives ``conductor resume``
    cleanly (re-establishes session_id, tool state, etc.)."""

    usage_tracking: bool
    """``True`` when the provider reports ``input_tokens`` /
    ``output_tokens`` / ``model`` on every :class:`AgentOutput`. Required
    for budget enforcement and cost reporting."""

    concurrent_safe: bool
    """``True`` when N copies of the provider can run in parallel safely
    (no shared mutable state, no file-system contention). An agent that
    uses a ``concurrent_safe=False`` provider may not appear in a
    :class:`ParallelGroup`, and may only appear in a :class:`ForEachDef`
    whose ``max_concurrent`` is 1."""

    working_dir: bool = False
    """``True`` when the provider applies an agent's resolved ``working_dir``
    to the SDK session cwd and the agent's stdio MCP servers. Workflows that
    set ``working_dir`` (per-agent or via ``runtime.working_dir``) against a
    provider with ``working_dir=False`` fail validation — silently ignoring
    the directory would run the agent in the wrong repository. Defaults to
    ``False`` (conservative)."""

    managed_local_workspace: bool = False
    """``True`` only when managed execution and targeted release are implemented.

    Requires staged cwd, pre-start resource accounting (including failed startup),
    process custody and joined owners. Ordinary cwd support alone is insufficient.
    """

    settings_dir: bool = False
    """``True`` when the provider applies an agent's resolved ``settings_dir``.

    Workflows that set ``settings_dir`` against a provider with
    ``settings_dir=False`` are refused twice -- by ``conductor validate`` and
    again at run time by
    :meth:`conductor.executor.agent.AgentExecutor._reject_unsupported_settings_dir`,
    because ``conductor run`` never invokes the static validator. Both are
    needed for the same reason: the field selects which repository's
    conventions the agent loads -- and, when the session carries built-in file
    tools (``native_tools: claude_code`` on ``claude-agent-sdk``), widens them
    to that tree -- so silently ignoring it would run the agent against the
    wrong conventions while reporting success. Distinct from ``working_dir`` because the two are
    deliberately independent axes -- cwd is the sole root a filesystem MCP
    server gets, while this only adds a directory. Defaults to ``False``
    (conservative)."""

    skills: bool = False
    """``True`` when the provider exposes :mod:`conductor.skills` content
    to the agent. The user-facing contract is the same regardless of
    mechanism — *"the agent has access to the named skill"* — but how
    the content reaches the model is selected by
    :attr:`AgentProvider.supports_native_skills`:

    * ``supports_native_skills=True`` — resolved skill directories are
      passed on the ``skill_directories`` kwarg of
      :meth:`AgentProvider.execute` and the provider forwards them to
      its SDK in whatever shape that SDK accepts (Copilot registers the
      directories as-is; claude-agent-sdk maps them to plugin roots and
      qualified skill names). The SDK then loads skill content itself
      (progressive disclosure via ``SKILL.md`` frontmatter).
    * ``supports_native_skills=False`` — :class:`AgentExecutor` reads
      every enabled skill's ``SKILL.md`` plus ``references/*.md`` and
      eagerly prepends them to ``rendered_prompt`` inside
      ``<skills><skill name="...">...</skill></skills>`` tags.

    Workflows that declare ``runtime.skills`` or per-agent ``skills:``
    against a provider with ``skills=False`` fail validation. Defaults
    to ``False`` so providers that have not been audited for skills
    surface the mismatch loudly."""

    plugins: bool = False
    """``True`` when the provider can load a whole plugin — its skills,
    its ``agents/*.agent.md`` subagents, and the MCP servers it declares.

    Conductor **deconstructs** a plugin rather than registering its root,
    so this is not a single SDK surface: skills travel the
    ``skill_directories`` path :attr:`skills` describes, MCP servers the
    ``extra_mcp_servers`` kwarg, and subagents the ``custom_agents``
    kwarg. A provider reaches ``plugins=True`` only when it honors all
    three.

    Unlike :attr:`skills`, there is no provider-agnostic fallback:
    :class:`AgentExecutor` can inject a skill's text into a prompt, but
    it cannot conjure a subagent the model can dispatch to or an MCP
    server it can call. So a provider without a native subagent surface
    declares ``False`` and workflows that name plugins against it fail
    validation, rather than loading the one component that happens to
    work — which is the partial-loading failure plugins exist to fix.

    Workflows that declare ``runtime.plugins`` or per-agent ``plugins:``
    against a provider with ``plugins=False`` fail validation. Defaults
    to ``False``."""

    plugin_flavor: PluginFlavor | None = None
    """Which build a plugin-capable provider expects — see
    :class:`conductor.plugins.manifest.PluginFlavor`.

    Required (non-``None``) whenever :attr:`plugins` is ``True``, enforced
    by the model validator below: a provider that can load plugins always
    has an opinion about which build it wants, since ``copilot`` and
    ``claude-agent-sdk`` read structurally different ``agents/`` file
    conventions (see :mod:`conductor.plugins.agents`). ``None`` is only
    valid alongside ``plugins=False``, where there is no flavor to have an
    opinion about.

    This governs *tie-breaking only* — which build wins when a genuine
    choice exists (a dual-catalog marketplace, or an installed name shared
    by one marketplace directory) — never whether a plugin can be read at
    all. Parsing a plugin's ``agents/`` always follows the manifest
    convention that actually matched
    (:attr:`conductor.plugins.manifest.PluginManifest.flavor`), so a
    provider handed the "wrong" build still gets every subagent that
    build ships; issue #497 is exactly a provider that used to get none
    of them because the candidate-file rule was hardcoded to one flavor
    regardless of which convention the resolved plugin used."""

    session_continuity: bool = False
    """``True`` when the provider supports per-agent ``session_key``."""

    generation_reset: bool = False
    """``True`` when the provider implements
    :meth:`~conductor.providers.base.AgentProvider.reset_for_generation`.

    A root ``$continue`` route starts a new generation of the same run; every
    provider the run may use must clear its generation-local state (sessions,
    restored resume maps, diagnostics, per-cwd MCP managers) at that boundary.
    Distinct from ``supports_continuation`` (in-memory validator retry),
    ``checkpoint_resume`` and ``session_continuity``. Defaults to ``False``
    (conservative): a provider that cannot honor the reset refuses it."""

    idle_recovery: bool = False
    """``True`` when the provider honors ``runtime.idle_timeout_seconds`` /
    ``runtime.max_idle_recovery_attempts`` (#488). These are Copilot-only
    tuning knobs for its SDK-event-driven idle watchdog; other providers
    have no equivalent mechanism and silently ignore both fields. Unlike
    ``max_session_seconds``, this is a tuning knob rather than a safety
    bound, so a mismatch is a validate-time **warning**, not an error.
    Defaults to ``False``."""

    native_routing_preferences: bool = False
    """``True`` when the provider forwards Copilot routing preferences.

    Covers per-agent ``fusion_tier`` / ``auto_tier`` and the workflow-wide
    ``runtime.default_fusion_tier`` / ``runtime.default_auto_tier``, which the
    Copilot runtime applies to ``model: fusion`` / ``model: auto`` sessions.
    An explicit agent preference on a provider that declares ``False`` is a
    validate-time error and is refused at run time; a runtime default simply
    does not apply. Defaults to ``False``."""

    max_temperature: float | None = None
    """Highest temperature the provider accepts.

    ``None`` means no provider-specific cap (the schema bound ``0..2``
    applies). The validator enforces this statically; ``create_provider``
    enforces it at construction so ``run`` / ``resume`` are covered too.
    """

    upstream_pin: str | None = None
    """Upstream package pin surfaced in the experimental banner, e.g.
    ``"claude-agent-sdk>=0.1.0"``. ``None`` for providers that have no
    explicit upstream pin (typically stable providers)."""

    maintainer: str | None = None
    """Free-form maintainer attribution surfaced in the experimental
    banner, e.g. ``"@external-contributor (best-effort)"``. ``None`` for
    providers maintained by the core team."""

    @property
    def is_experimental(self) -> bool:
        """Shorthand: ``True`` iff ``tier == "experimental"``."""
        return self.tier == "experimental"

    @field_validator("reasoning_effort")
    @classmethod
    def _reasoning_effort_nonempty(
        cls, v: tuple[ReasoningEffortLevel, ...] | None
    ) -> tuple[ReasoningEffortLevel, ...] | None:
        """Reject empty tuples — meaningless and an easy authoring error.

        ``None`` means "provider has no reasoning-effort concept"; a tuple
        means "supports these levels". The empty tuple is neither, and
        would silently pass every per-level membership check in the
        validator (``"high" not in ()`` is always True → error fires for
        every requested level). Force the author to choose ``None``.
        """
        if v is not None and len(v) == 0:
            raise ValueError(
                "reasoning_effort=() is meaningless — use None to declare "
                "no reasoning-effort support, or a non-empty tuple of "
                "supported levels."
            )
        return v

    @model_validator(mode="after")
    def _plugin_flavor_required_when_plugins_supported(self) -> ProviderCapabilities:
        """A plugin-capable provider must declare which build it expects.

        Catches the mistake a future plugin-capable provider could
        otherwise make silently: declaring ``plugins=True`` without
        picking a flavor would leave :func:`plugin_flavor_for` returning
        ``None`` for it, which every caller treats as "no preference" —
        exactly the untagged state that let issue #497 happen in the
        first place, just moved from ``agents.py``'s hardcoded suffix to
        a new provider's missing declaration.
        """
        if self.plugins and self.plugin_flavor is None:
            raise ValueError(
                "plugin_flavor is required when plugins=True — a plugin-capable "
                "provider must declare which build (PluginFlavor) it expects."
            )
        return self

    def declared_limitations(self) -> list[str]:
        """Human-readable list of capability fields that read as ``false`` / ``None``.

        Used by the experimental banner to auto-generate the limitations
        line so the operator can see at a glance what's missing without
        cross-referencing the docs.
        """
        items: list[str] = []
        if not self.mcp_tools:
            items.append("no MCP servers")
        if not self.workflow_tools_passthrough:
            items.append("no per-agent tools allowlist")
        if not self.empty_tools_supported:
            items.append("tools: [] retains built-in tools")
        if not self.streaming_events:
            items.append("no streaming events")
        if not self.agent_reasoning_events:
            items.append("no reasoning events")
        if self.reasoning_effort is None:
            items.append("reasoning_effort ignored")
        if self.structured_output == "none":
            items.append("no structured output")
        elif self.structured_output == "prompt_injection":
            items.append("structured output via prompt injection")
        if not self.interrupt:
            items.append("no mid-stream interrupt")
        if not self.max_session_seconds:
            items.append("max_session_seconds ignored")
        if not self.checkpoint_resume:
            items.append("no checkpoint resume")
        if not self.usage_tracking:
            items.append("no usage tracking")
        if not self.concurrent_safe:
            items.append("not safe to run in parallel")
        if not self.working_dir:
            items.append("working_dir ignored")
        if not self.skills:
            items.append("no skills support")
        if not self.session_continuity:
            items.append("no session_key continuity")
        if not self.idle_recovery:
            items.append("idle_timeout_seconds/max_idle_recovery_attempts ignored")
        return items


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------

# Maps a provider name (as it appears in YAML / ``ProviderType``) to the
# fully-qualified import path of its provider class. Used by the resolver
# so that ``conductor validate`` can read capabilities without instantiating
# the provider (instantiation can require API keys / network).
_PROVIDER_CLASS_PATHS: Final[dict[str, str]] = {
    "copilot": "conductor.providers.copilot:CopilotProvider",
    "openai": "conductor.providers.openai:OpenAIProvider",
    "claude": "conductor.providers.claude:ClaudeProvider",
    "claude-agent-sdk": "conductor.providers.claude_agent_sdk:ClaudeAgentSdkProvider",
    "hermes": "conductor.providers.hermes:HermesProvider",
    "aca": "conductor.providers.aca:AcaRuntimeProvider",
    "apple": "conductor.providers.apple:AppleProvider",
    "cursor": "conductor.providers.cursor:CursorProvider",
    "antigravity": "conductor.providers.antigravity:AntigravityProvider",
}

# Provider names that appear in the schema / factory but are not yet
# implemented. The resolver returns a permissive placeholder for these so
# the validator does NOT pre-empt the factory's "not yet implemented"
# error — the workflow author should see one clear failure at run time,
# not a misleading "no capabilities declared" error at validate time.
_NOT_YET_IMPLEMENTED_PROVIDERS: Final[frozenset[str]] = frozenset()


def _build_unimplemented_placeholder() -> ProviderCapabilities:
    """Permissive capability set used for known-but-unimplemented providers.

    All fields read as supported so the validator never produces a
    capability-mismatch error — the factory's "not yet implemented" error
    at runtime is the authoritative failure for these names.

    Note: ``tier='experimental'`` means the experimental banner WILL fire
    at run time for these provider names before the factory raises
    NotImplementedError. That's intentional — the banner tells the user
    "this is a placeholder" so the eventual factory error is unsurprising.
    """
    return ProviderCapabilities(
        tier="experimental",
        mcp_tools=True,
        workflow_tools_passthrough=True,
        streaming_events=True,
        agent_reasoning_events=True,
        reasoning_effort=("low", "medium", "high", "xhigh", "max"),
        structured_output="native",
        interrupt=True,
        max_session_seconds=True,
        checkpoint_resume=True,
        usage_tracking=True,
        concurrent_safe=True,
        working_dir=True,
        skills=True,
        upstream_pin=None,
        maintainer="(not yet implemented)",
    )


def get_capabilities(provider_type: str) -> ProviderCapabilities:
    """Resolve the :class:`ProviderCapabilities` for a provider name.

    Imports the provider's module lazily — never instantiates the provider —
    so this is safe to call from ``conductor validate`` without any
    API keys or network access.

    Args:
        provider_type: Provider name as it appears in workflow YAML, e.g.
            ``"copilot"`` or ``"claude-agent-sdk"``.

    Returns:
        The provider class's declared ``CAPABILITIES`` descriptor.

    Raises:
        KeyError: If ``provider_type`` is not a known provider name.
        AttributeError: If the resolved provider class is missing the
            required class-level ``CAPABILITIES`` attribute. Every
            production provider must declare one.
    """
    if provider_type in _NOT_YET_IMPLEMENTED_PROVIDERS:
        # Permissive placeholder so the validator does not pre-empt the
        # factory's "not yet implemented" error at validate time.
        return _build_unimplemented_placeholder()
    try:
        dotted_path = _PROVIDER_CLASS_PATHS[provider_type]
    except KeyError as e:
        raise KeyError(
            f"Unknown provider {provider_type!r}. Known providers: "
            f"{sorted(set(_PROVIDER_CLASS_PATHS) | _NOT_YET_IMPLEMENTED_PROVIDERS)}"
        ) from e

    module_path, _, class_name = dotted_path.partition(":")
    import importlib

    module = importlib.import_module(module_path)
    provider_cls: type[AgentProvider] = getattr(module, class_name)

    capabilities = getattr(provider_cls, "CAPABILITIES", None)
    if not isinstance(capabilities, ProviderCapabilities):
        raise AttributeError(
            f"Provider class {provider_cls.__module__}.{provider_cls.__name__} "
            f"does not declare a class-level CAPABILITIES: ProviderCapabilities "
            f"attribute. Every production provider must declare one. "
            f"See conductor.providers.capabilities for the schema."
        )
    return capabilities


def provider_name_for_class(provider_cls: type) -> str | None:
    """Return the YAML provider name registered for ``provider_cls``, if any.

    Args:
        provider_cls: A provider class.

    Returns:
        The name from ``_PROVIDER_CLASS_PATHS``, or ``None`` for unregistered
        classes such as test fakes.
    """
    dotted = f"{provider_cls.__module__}:{provider_cls.__qualname__}"
    for name, path in _PROVIDER_CLASS_PATHS.items():
        if path == dotted:
            return name
    return None


def known_provider_names() -> tuple[str, ...]:
    """Tuple of all provider names the resolver knows about.

    Includes both implemented providers and known-but-unimplemented names
    (e.g. ``openai-agents``) for which the resolver returns a permissive
    placeholder. Useful for validator helpers that need to iterate the
    full set without producing spurious "unknown provider" warnings.
    """
    return tuple(_PROVIDER_CLASS_PATHS) + tuple(_NOT_YET_IMPLEMENTED_PROVIDERS)


def _resolve_static_flag(provider_type: str, attribute: str) -> bool | None:
    """Read a boolean provider property without constructing the provider.

    Shared by :func:`uses_native_skills` and :func:`uses_native_plugins`.
    Providers declare these as instance ``property`` objects, so this
    reads the descriptor off the class and evaluates its getter with no
    instance.

    Returns:
        The declared boolean, or ``None`` when it cannot be determined —
        the property consults instance state, the provider is unknown or
        not yet implemented, or the declaration cannot be read without
        side effects. Callers should skip mechanism-specific static
        checks on ``None`` rather than assume either branch.
    """
    if provider_type in _NOT_YET_IMPLEMENTED_PROVIDERS:
        return None
    dotted_path = _PROVIDER_CLASS_PATHS.get(provider_type)
    if dotted_path is None:
        return None

    module_path, _, class_name = dotted_path.partition(":")
    import importlib

    try:
        provider_cls = getattr(importlib.import_module(module_path), class_name)
    except (ImportError, AttributeError):
        return None

    declared = inspect.getattr_static(provider_cls, attribute, None)
    if isinstance(declared, bool):
        return declared
    if isinstance(declared, property) and declared.fget is not None:
        try:
            return bool(declared.fget(None))
        except (AttributeError, TypeError):
            # The property dereferences ``self``, so the only honest answer is
            # "ask a real instance". Split from the broader handler below so
            # this expected case stays silent while a genuine bug inside the
            # property is still logged rather than vanishing into "undetermined".
            return None
        except Exception:
            logger.warning(
                "Provider %r raised while resolving %s statically; treating the "
                "mechanism as undetermined.",
                provider_type,
                attribute,
                exc_info=True,
            )
            return None
    return None


def uses_native_skills(provider_type: str) -> bool | None:
    """Whether a provider loads skills natively, resolved without instantiating.

    Mirrors :func:`get_capabilities`' lazy-import approach so it is safe to
    call from ``conductor validate``.

    Args:
        provider_type: Provider name as it appears in workflow YAML.

    Returns:
        ``True`` when the provider forwards skill directories to its SDK,
        ``False`` when :class:`~conductor.executor.agent.AgentExecutor`
        eagerly injects skill content instead, or ``None`` when the answer
        cannot be determined without constructing the provider.
    """
    return _resolve_static_flag(provider_type, "supports_native_skills")


def has_native_otel_spans(provider_type: str) -> bool | None:
    """Whether a provider's SDK emits the tool spans Conductor would duplicate.

    Returns ``None`` when the provider cannot be resolved; callers retain
    Conductor spans in that case.
    """
    try:
        return get_capabilities(provider_type).native_otel_spans
    except (AttributeError, ImportError, KeyError):
        return None


def native_otel_spans_active(
    provider_name: str,
    provider_settings: ProviderSettings | None,
    *,
    telemetry_protocol: str | None,
) -> bool:
    """Return whether the resolved provider can emit native OTEL spans for this run."""
    # Native instrumentation is only ever wired when this run actually
    # initialized tracing — a static capability alone says nothing about a
    # run with no endpoint configured, tracing disabled, or a failed init.
    # Keep the static answer in has_native_otel_spans(); this function is
    # about the active run.
    if not guards.is_telemetry_active():
        return False
    try:
        native_otel_spans = get_capabilities(provider_name).native_otel_spans
    except (AttributeError, ImportError, KeyError):
        return False

    if not native_otel_spans:
        return False
    if provider_name != "copilot":
        return True
    if telemetry_protocol not in {"http/protobuf", "http/json"}:
        return False
    if guards.current_otlp_endpoint() is None:
        return False

    settings = (
        provider_settings
        if provider_settings is not None and provider_settings.name == provider_name
        else None
    )
    runtime_url = settings.runtime_url if settings is not None else None
    return not (runtime_url or os.environ.get("COPILOT_PROVIDER_RUNTIME_URL"))


def generation_reset_supported(
    provider_name: str,
    provider_settings: ProviderSettings | None,
    *,
    resolve_environment: bool = True,
) -> bool:
    """Return whether a provider can reset for continue-as-new under these settings.

    Starts from ``CAPABILITIES.generation_reset`` and narrows it for settings
    that make the reset refuse at run time: a Copilot provider attached to an
    external runtime (``runtime_url`` or ``COPILOT_PROVIDER_RUNTIME_URL``) does
    not own its native sessions. Never instantiates the provider; an unknown or
    unresolvable provider reads as unsupported.

    Args:
        provider_name: Provider name as it appears in workflow YAML.
        provider_settings: Structured settings the provider is built with, or
            ``None``. Settings naming another provider are ignored.
        resolve_environment: Whether the provider falls back to environment
            variables (the registry builds providers with ``True``).

    Returns:
        ``True`` only when the reset is expected to succeed.
    """
    try:
        if not get_capabilities(provider_name).generation_reset:
            return False
    except (AttributeError, ImportError, KeyError):
        return False
    if provider_name != "copilot":
        return True
    settings = (
        provider_settings
        if provider_settings is not None and provider_settings.name == provider_name
        else None
    )
    runtime_url = settings.runtime_url if settings is not None else None
    if not runtime_url and resolve_environment:
        runtime_url = os.environ.get("COPILOT_PROVIDER_RUNTIME_URL")
    return not runtime_url


def uses_native_plugins(provider_type: str) -> bool | None:
    """Whether a provider can register a plugin's subagents.

    Args:
        provider_type: Provider name as it appears in workflow YAML.

    Returns:
        ``True`` when the provider honors the ``custom_agents`` kwarg of
        :meth:`~conductor.providers.base.AgentProvider.execute`, ``False``
        when it has no subagent surface, or ``None`` when the answer
        cannot be determined without constructing the provider.
    """
    return _resolve_static_flag(provider_type, "supports_native_plugins")


def plugin_flavor_for(provider_type: str) -> PluginFlavor | None:
    """Which plugin build a provider expects, resolved without instantiating.

    Args:
        provider_type: Provider name as it appears in workflow YAML.

    Returns:
        :attr:`ProviderCapabilities.plugin_flavor` for the resolved
        provider, or ``None`` when the provider declares no plugin
        support, is unknown, or its capabilities cannot be resolved
        without constructing it (mirroring :func:`get_capabilities`'s
        error modes, but returning ``None`` instead of raising — callers
        here want a flavor to break a tie with, not a hard failure).
    """
    try:
        capabilities = get_capabilities(provider_type)
    except (KeyError, AttributeError):
        return None
    return capabilities.plugin_flavor


def requires_plugin_root_for_skills(provider_type: str) -> bool | None:
    """Whether reaching a skill means registering its whole plugin root.

    Args:
        provider_type: Provider name as it appears in workflow YAML.

    Returns:
        ``True`` when the provider has no bare skill-directory surface —
        so enabling a plugin's skills also contributes its subagents and
        exposes its hooks — ``False`` when each component is registered
        independently, or ``None`` when the answer cannot be determined
        without constructing the provider.
    """
    return _resolve_static_flag(provider_type, "skills_require_plugin_root")


__all__ = [
    "ProviderCapabilities",
    "ProviderTier",
    "ReasoningEffortLevel",
    "StructuredOutputMode",
    "generation_reset_supported",
    "get_capabilities",
    "has_native_otel_spans",
    "known_provider_names",
    "native_otel_spans_active",
    "plugin_flavor_for",
    "provider_name_for_class",
    "requires_plugin_root_for_skills",
    "uses_native_plugins",
    "uses_native_skills",
]
