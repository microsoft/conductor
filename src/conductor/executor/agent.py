"""Agent execution orchestration for Conductor.

This module provides the AgentExecutor class for executing a single agent
with prompt rendering and output validation.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict, get_args
from uuid import uuid4

from conductor.exceptions import (
    ConfigurationError,
    ExecutionError,
    ValidationError,
    classify_failure,
)
from conductor.execution import (
    AgentResult,
    AgentSpec,
    LocalRunnerBackend,
    ResolvedExecutionSpec,
    RunnerBackend,
    WorkspaceLease,
)
from conductor.execution.types import LocalWorkspaceBinding, ManagedWorkspaceContext
from conductor.executor.output import parse_json_output, validate_output
from conductor.executor.template import TemplateRenderer
from conductor.mcp_auth import resolve_mcp_servers
from conductor.providers.base import AgentOutput, EventCallback
from conductor.providers.capabilities import provider_name_for_class
from conductor.providers.context_tier import ContextTier
from conductor.providers.copilot_routing import (
    FUSION_TIERS,
    RoutingPreferenceError,
    check_preference_compatibility,
    resolve_routing_preference,
)
from conductor.providers.reasoning import ReasoningEffort, resolve_reasoning_effort
from conductor.session_resume import InvocationIdentity, invocation_scope
from conductor.skills import BYTES_PER_TOKEN_ESTIMATE
from conductor.telemetry.guards import current_run_id
from conductor.templating import is_jinja_template

logger = logging.getLogger(__name__)


class _ManagedKwargs(TypedDict, total=False):
    managed_workspace: ManagedWorkspaceContext


def _capture_trace_context() -> dict[str, str] | None:
    """Capture only the current run's W3C trace context, never baggage."""
    run_id = current_run_id()
    if run_id is None:
        return None

    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    carrier: dict[str, str] = {}
    TraceContextTextMapPropagator().inject(carrier)
    if "traceparent" not in carrier:
        return None
    carrier["run_id"] = run_id
    return carrier


def _verbose_log(message: str, style: str = "dim") -> None:
    """Lazy import wrapper for verbose_log to avoid circular imports."""
    from conductor.cli.run import verbose_log

    verbose_log(message, style)


def _verbose_log_section(title: str, content: str) -> None:
    """Lazy import wrapper for verbose_log_section to avoid circular imports."""
    from conductor.cli.run import verbose_log_section

    verbose_log_section(title, content)


if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from conductor.bundle.collector import CollectedAgentDependencies
    from conductor.bundle.oci_source import OciWorkflowFiles
    from conductor.config.schema import (
        AgentDef,
        PluginDef,
        ProviderName,
        RuntimeConfig,
        SkillDiscoveryConfig,
        SkillInjectionConfig,
    )
    from conductor.execution.backend import AgentValidationCycle
    from conductor.plugins.marketplace import Marketplace
    from conductor.plugins.registry import ResolvedPlugin
    from conductor.providers.base import AgentProvider
    from conductor.providers.capabilities import ProviderCapabilities
    from conductor.skills import ResolvedSkill


def _merge_skills(
    declared: list[ResolvedSkill],
    from_plugins: list[ResolvedSkill],
    on_warning: Callable[[str], None] | None = None,
) -> list[ResolvedSkill]:
    """Combine a name-collision between explicit skills and plugin skills.

    Both reach the provider through one ``skill_directories`` list, so a
    name claimed twice has to be resolved here. Deduplication is by skill
    **name**, not directory, because every downstream consumer is
    name-keyed — the eager preamble emits ``<skill name="...">`` per skill
    and both CLIs resolve by name, so two directories claiming one name
    would silently shadow each other.

    Precedence follows how much the author said, not which list a skill
    arrived in:

    * A skill **declared** in ``skills:`` beats a plugin's copy. Both were
      written down; the more specific statement wins. This is the common
      case — installing Conductor's plugin puts a second ``conductor``
      skill on the machine.
    * A **named plugin's** skill beats a **discovered** one. Discovery is
      ambient and varies per machine; a plugin entry was typed by the
      author. Letting a stray directory in ``~/.copilot/skills`` displace
      a component of a plugin someone asked for by name would invert the
      whole resolution-versus-discovery distinction this feature rests on.

    Only these collisions reach here — two *plugins* claiming one skill
    name is refused outright by
    :func:`~conductor.plugins.registry.resolve_plugins`, since neither
    entry is more authoritative than the other.

    Args:
        declared: The agent's effective skills — entries from ``skills:``
            / ``runtime.skills`` **plus** anything ``skill_discovery``
            turned up. ``ResolvedSkill.discovered`` distinguishes them.
        from_plugins: Skills contributed by enabled plugins.
        on_warning: Sink for the shadowing notice. Reported rather than
            logged, because Conductor installs no logging handlers, so a
            dropped skill would otherwise be invisible.

    Returns:
        One entry per skill name, explicit entries first in their original
        order, then the plugin skills that survived.
    """
    merged = list(declared)
    claimed = {skill.name: skill for skill in declared}
    for skill in from_plugins:
        shadowing = claimed.get(skill.name)
        if shadowing is None:
            claimed[skill.name] = skill
            merged.append(skill)
            continue
        if shadowing.directory == skill.directory:
            # The same directory reached twice — a plugin skill also named
            # by path. Nothing is lost, so nothing to report.
            continue
        if shadowing.discovered:
            # Ambient loses to something the author named. ``source`` on a
            # discovered skill is the scanned root, so name it as such.
            merged[merged.index(shadowing)] = skill
            claimed[skill.name] = skill
            if on_warning is not None:
                on_warning(
                    f"skill {skill.name!r} discovered in {shadowing.source!r} was "
                    f"superseded by the copy from plugin {skill.source!r}, which this "
                    f"workflow names explicitly."
                )
            continue
        if on_warning is not None:
            on_warning(
                f"skill {skill.name!r} from plugin {skill.source!r} is shadowed by "
                f"the declared skill {shadowing.source!r} and was not enabled."
            )
    return merged


def resolve_agent_tools(
    agent_tools: list[str] | None,
    workflow_tools: list[str],
) -> list[str]:
    """Resolve which tools an agent should have access to.

    The resolution follows these rules:
    - agent_tools=None (omitted): Agent gets ALL workflow tools
    - agent_tools=[] (empty list): Agent gets NO tools
    - agent_tools=[list]: Agent gets only specified tools (must be subset of workflow)

    Args:
        agent_tools: Agent's tool specification (None=all, []=none, [list]=subset)
        workflow_tools: Tools defined at workflow level

    Returns:
        List of tool names for this agent

    Raises:
        ValidationError: If agent specifies tools not in workflow tools
    """
    if agent_tools is None:
        # None means all workflow tools
        return workflow_tools.copy()

    if not agent_tools:
        # Empty list means no tools
        return []

    # Validate subset
    invalid = set(agent_tools) - set(workflow_tools)
    if invalid:
        sorted_invalid = sorted(invalid)
        sorted_available = sorted(workflow_tools)
        raise ValidationError(
            f"Agent specifies unknown tools: {sorted_invalid}",
            suggestion=f"Available workflow tools: {sorted_available}",
        )

    return agent_tools.copy()


class AgentExecutor:
    """Executes a single agent with prompt rendering and output validation.

    The AgentExecutor handles the complete lifecycle of executing an agent:
    1. Render the prompt template with the provided context
    2. Resolve which tools the agent has access to
    3. Execute the agent via the provider
    4. Validate the output against the agent's schema (if defined)

    Example:
        >>> from conductor.providers.copilot import CopilotProvider
        >>> provider = CopilotProvider()
        >>> executor = AgentExecutor(provider, workflow_tools=["web_search"])
        >>> output = await executor.execute(agent, context)
    """

    def __init__(
        self,
        provider: AgentProvider | None,
        workflow_tools: list[str] | None = None,
        instructions_preamble: str | None = None,
        workflow_skills: list[str] | None = None,
        workflow_dir: Path | None = None,
        skill_injection: SkillInjectionConfig | None = None,
        skill_discovery: SkillDiscoveryConfig | None = None,
        workflow_plugins: list[PluginDef] | None = None,
        plugin_marketplaces: Mapping[str, Marketplace] | None = None,
        declared_plugin_sources: Iterable[str] | None = None,
        remote_provider_type: ProviderName | None = None,
        remote_runtime: RuntimeConfig | None = None,
        remote_mcp_servers: dict[str, Any] | None = None,
        managed_binding: LocalWorkspaceBinding | None = None,
        managed_dependencies: CollectedAgentDependencies | None = None,
        oci_renderer: TemplateRenderer | None = None,
        oci_files: OciWorkflowFiles | None = None,
        oci_owner: str | None = None,
        unavailable_oci_marketplaces: frozenset[str] = frozenset(),
        oci_work_root: Path | None = None,
        oci_fresh_docker_skills: bool = False,
    ) -> None:
        """Initialize the AgentExecutor.

        Args:
            provider: Local agent provider; None when a remote provider is described statically.
            remote_provider_type: Provider identity resolved before dispatch into a remote realm.
            remote_runtime: Effective runtime used to configure the remote provider.
            remote_mcp_servers: MCP servers the registry would give that provider locally.
            managed_binding: Runtime-only binding from the original prepared local lease.
            managed_dependencies: Exact frozen workflow/step/group selection for this executor.
            workflow_tools: Tools defined at workflow level. Defaults to empty list.
            instructions_preamble: Optional workspace instructions text to prepend
                to every agent's rendered prompt.
            workflow_skills: Workflow-level default skills (from
                ``runtime.skills``). Agents inherit this list unless they
                set their own ``skills:`` field — ``[]`` opts out
                explicitly, ``[name, ...]`` overrides the default.
            workflow_dir: Directory of the workflow file, used as the base
                for relative skill paths (consistent with ``working_dir``).
                Falls back to the process working directory.
            skill_injection: Size limits for eager skill-content injection
                (from ``runtime.skill_injection``). Defaults apply when
                omitted.
            skill_discovery: Which categories of installed skill to pick up
                (from ``runtime.skill_discovery``). Applies only to agents
                that inherit the workflow-level list, so it is part of the
                default set rather than a separate axis. Disabled when
                omitted.
            workflow_plugins: Workflow-level default plugins (from
                ``runtime.plugins``). Inherited on the same tri-state as
                ``workflow_skills``.
            plugin_marketplaces: Marketplaces already resolved from
                ``runtime.plugin_sources``, keyed by the name a
                ``plugin@marketplace`` entry references. Acquisition
                happens once at run start rather than here, so an agent
                never blocks on a network round trip mid-run.
            declared_plugin_sources: Every name in
                ``runtime.plugin_sources``, whether or not it resolved,
                so a reference to one that failed to fetch is told to
                fetch rather than told the marketplace does not exist.
        """
        if provider is None and (remote_provider_type is None or remote_runtime is None):
            raise ValueError("Remote executor requires provider identity and runtime configuration")
        self.provider = provider
        self._oci_files = oci_files
        self._oci_owner = oci_owner
        self._unavailable_oci_marketplaces = unavailable_oci_marketplaces
        self._oci_work_root = oci_work_root
        self._oci_fresh_docker_skills = oci_fresh_docker_skills
        self._managed_binding = managed_binding
        self._managed_dependencies = managed_dependencies
        if (managed_binding is None) != (managed_dependencies is None):
            raise ConfigurationError("Managed agents require both binding and frozen selection.")
        self._remote_provider_type = remote_provider_type
        self._remote_runtime = remote_runtime
        self._remote_mcp_servers = remote_mcp_servers
        self._remote_capabilities: ProviderCapabilities | None = None
        self._remote_native_skills: bool | None = None
        self._remote_plugin_root: bool | None = None
        if remote_provider_type is not None:
            from conductor.providers.capabilities import (
                get_capabilities,
                requires_plugin_root_for_skills,
                uses_native_skills,
            )

            self._remote_capabilities = get_capabilities(remote_provider_type)
            self._remote_native_skills = uses_native_skills(remote_provider_type)
            self._remote_plugin_root = requires_plugin_root_for_skills(remote_provider_type)
            if self._remote_native_skills is None or self._remote_plugin_root is None:
                raise ConfigurationError(
                    f"Provider '{remote_provider_type}' has no statically resolvable skill surface."
                )
        self.workflow_tools = workflow_tools or []
        self.instructions_preamble = instructions_preamble
        self._workflow_skills: list[str] = list(workflow_skills or [])
        self._workflow_dir = workflow_dir
        if skill_injection is None:
            from conductor.config.schema import SkillInjectionConfig

            skill_injection = SkillInjectionConfig()
        self._skill_injection = skill_injection
        if skill_discovery is None:
            from conductor.config.schema import SkillDiscoveryConfig

            skill_discovery = SkillDiscoveryConfig()
        self._skill_discovery = skill_discovery
        # Keyed by (entries, sources, exclude): discovery globs the
        # filesystem and resolution runs once per agent per call.
        self._skill_cache: dict[
            tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]], list[ResolvedSkill]
        ] = {}
        self._workflow_plugins: list[PluginDef] = list(workflow_plugins or [])
        self._plugin_marketplaces: dict[str, Marketplace] = dict(plugin_marketplaces or {})
        self._declared_plugin_sources: frozenset[str] = frozenset(declared_plugin_sources or ())
        # Keyed by the entries *and* the marketplace table: two agents
        # resolving the same entry names against different tables must
        # not share a cached answer. Deliberately *not* also keyed by
        # plugin flavor: flavor is derived once from ``self.provider`` (see
        # ``_resolve_plugins``) and is therefore constant for the lifetime
        # of this executor instance — the engine builds a fresh
        # ``AgentExecutor`` per agent in registry mode (multiple providers
        # per run), and single-provider mode has exactly one flavor
        # throughout, so no two calls into one executor's cache can ever
        # disagree on flavor. A future change letting one executor serve
        # more than one provider would need to add flavor to this key.
        self._plugin_cache: dict[
            tuple[tuple[tuple[str, bool, bool, bool], ...], tuple[tuple[str, str], ...]],
            list[ResolvedPlugin],
        ] = {}
        self.renderer = oci_renderer if oci_renderer is not None else TemplateRenderer()

    @property
    def _capabilities(self) -> ProviderCapabilities | None:
        if self._remote_provider_type is not None:
            return self._remote_capabilities
        return getattr(type(self.provider), "CAPABILITIES", None)

    @property
    def _native_skills(self) -> bool:
        if self._remote_provider_type is not None:
            return self._remote_native_skills is True
        return bool(getattr(self.provider, "supports_native_skills", False))

    @property
    def _plugin_root(self) -> bool:
        if self._remote_provider_type is not None:
            return self._remote_plugin_root is True
        assert self.provider is not None
        return self.provider.skills_require_plugin_root

    @property
    def _provider_label(self) -> str:
        if self._remote_provider_type is not None:
            return self._remote_provider_type
        return type(self.provider).__name__

    def set_plugin_marketplaces(self, marketplaces: Mapping[str, Marketplace]) -> None:
        """Replace the marketplace table plugin entries resolve against.

        Exists for the engine, which builds this executor in its
        constructor but may only resolve ``runtime.plugin_sources`` once
        ``run()`` is awaited — acquisition shells out to ``git``, which
        has no business happening in a constructor.

        Clears the plugin cache: entries resolved against the previous
        table would otherwise be served from it, which is the one thing
        the table being part of the cache key exists to prevent.
        """
        self._plugin_marketplaces = dict(marketplaces)
        self._plugin_cache.clear()

    def _render_enum_field(
        self,
        *,
        value: str,
        context: dict[str, Any],
        allowed: tuple[str, ...],
        field_name: str,
        agent_name: str,
    ) -> str:
        """Render a templated enum field and validate the resolved literal.

        Mirrors the ``model`` rendering above: a ``{{ ... }}`` value is
        rendered with the full agent context, stripped (the renderer keeps
        trailing newlines), and checked against ``allowed``. Raises a
        :class:`~conductor.exceptions.ValidationError` when the resolved
        value is not one of the permitted literals so the failure is actionable
        at execute time rather than silently forwarded to the provider/SDK.
        """
        resolved = self.renderer.render(value, context).strip()
        if resolved not in allowed:
            if not resolved:
                # An empty resolution is almost always a conditional template
                # (``{% if ... %}``) with no matching branch. Fail closed — the
                # same way a non-empty invalid value (below) and the
                # provider-side resolver guards do — rather than silently
                # treating empty as "unset": to fall back to the runtime
                # default, omit the field or add an else-branch emitting the
                # desired literal.
                raise ValidationError(
                    f"Agent '{agent_name}': {field_name} template resolved to an empty value.",
                    suggestion=(
                        f"A conditional template with no matching branch "
                        f"produced nothing. Emit one of {list(allowed)}, add an "
                        f"else-branch, or omit {field_name} to use the runtime "
                        f"default."
                    ),
                )
            raise ValidationError(
                f"Agent '{agent_name}': {field_name} template resolved to "
                f"{resolved!r}, which is not a valid value.",
                suggestion=f"Resolved value must be one of {list(allowed)}.",
            )
        return resolved

    async def execute(
        self,
        agent: AgentDef,
        context: dict[str, Any],
        *,
        guidance_section: str | None = None,
        interrupt_signal: asyncio.Event | None = None,
        event_callback: EventCallback | None = None,
        continuation_state: object | None = None,
        execution_backend: RunnerBackend | None = None,
        workspace_lease: WorkspaceLease | None = None,
        resolved_execution: ResolvedExecutionSpec | None = None,
        agent_env_overlay: Mapping[str, str] | None = None,
        realm_credential_resolver: Callable[[str], Mapping[str, Any] | None] | None = None,
        on_dispatch: Callable[[], None] | None = None,
        validation_cycle: AgentValidationCycle | None = None,
        continue_remote: bool = False,
        on_task_prompt: Callable[[str], None] | None = None,
        recovery_invocation: InvocationIdentity | None = None,
    ) -> AgentOutput:
        """Execute an agent with the given context.

        This method:
        1. Renders the agent's prompt template with context — unless
           ``continuation_state`` is set, in which case the provider already
           holds the rendered conversation and rendering is skipped entirely
        2. Resolves which tools the agent has access to
        3. Calls the provider to execute the agent
        4. Validates output against the agent's schema (if defined)

        Args:
            agent: Agent definition from workflow config.
            context: Context for prompt rendering, built by WorkflowContext.
            guidance_section: Optional user guidance section. Without
                ``continuation_state`` it is appended after the rendered
                prompt text. With ``continuation_state`` it *is* the prompt —
                the sole new user turn appended to the provider's existing
                conversation.
            interrupt_signal: Optional event for mid-agent interrupt signaling.
                Forwarded to the provider's execute method.
            event_callback: Optional callback for streaming SDK events upstream.
                When provided, the executor emits an ``agent_prompt_rendered``
                event with the rendered prompt, then forwards the callback
                to the provider for SDK-level streaming events.
            on_dispatch: Callback at the dispatch boundary, owned by the backend
                when there is one, otherwise invoked just before the provider call.
            on_task_prompt: Receives the task prompt after successful execution,
                excluding feedback-only continuation turns.
            continuation_state: Optional provider-specific state from a
                completed run. When not ``None``, the prompt template, the
                workspace-instructions preamble, and the eager skill
                injection are all skipped — they are already present in the
                provider-held conversation. Only accepted from a provider
                that declares :attr:`AgentProvider.supports_continuation`;
                anything else raises ``ExecutionError`` before the prompt is
                discarded.
            recovery_invocation: Engine-internal identity of this invocation
                for checkpoint session recovery. Bound only around the
                provider call and never rendered into the prompt.

        Returns:
            Validated agent output.

        Raises:
            TemplateError: If prompt rendering fails.
            ProviderError: If agent execution fails.
            ValidationError: If output doesn't match schema or tools are invalid.
            ExecutionError: If the agent declares a capability its provider
                does not support (``session_key``, ``skills``, ``plugins``),
                or the continuation state comes from a provider that cannot
                resume it.
        """
        # Checked before any work: a declaration the provider cannot honour is
        # decided by the agent and the provider alone, so there is nothing to
        # learn from rendering a prompt or calling a model first.
        self._reject_unsupported_session_key(agent)
        self._reject_unsupported_settings_dir(agent)
        if self._managed_binding is not None:
            if (
                not isinstance(execution_backend, LocalRunnerBackend)
                or workspace_lease is None
                or execution_backend.local_workspace_binding(workspace_lease)
                is not self._managed_binding
            ):
                raise ConfigurationError(
                    "Managed agent requires its original prepared local lease."
                )
            capabilities = self._capabilities
            if (
                capabilities is None
                or not capabilities.working_dir
                or not capabilities.managed_local_workspace
            ):
                raise ConfigurationError(
                    "Managed local agents require working_dir and managed_local_workspace support."
                )
            self._managed_binding.runtime_context.process_scopes.check_admission()
            # Resolve before prompt construction, including on continuation calls.
            # No managed resolution is memoized: topology and live files can change
            # independently of the host executor's immutable resolution caches.
            _ = self._resolve_skills_for_agent(agent)

        # Render model field if it contains template expressions
        if is_jinja_template(agent.model):
            rendered_model = self.renderer.render(agent.model, context)
            agent = agent.model_copy(update={"model": rendered_model})

        # #262: resolve templated reasoning.effort / context_tier the same
        # way model is handled above. These fields are strict ``Literal``
        # aliases that the schema deliberately accepts as templates (deferring
        # literal validation to here); render the value with full context, then
        # validate the resolved literal so the provider sees a concrete value.
        # ``is_jinja_template`` both detects templates and narrows the widened
        # ``ReasoningEffort | str`` / ``ContextTier | str | None`` field types
        # to ``str`` for the type checker before the value reaches
        # ``_render_enum_field``. (``ReasoningEffort`` and ``ContextTier`` are
        # ``Literal`` aliases, not ``Enum`` types — hence the ``get_args``
        # calls below.)
        effort = agent.reasoning.effort if agent.reasoning is not None else None
        if is_jinja_template(effort):
            resolved_effort = self._render_enum_field(
                value=effort,
                context=context,
                allowed=get_args(ReasoningEffort),
                field_name="reasoning.effort",
                agent_name=agent.name,
            )
            # ``agent.reasoning`` is not None here (effort came from it).
            assert agent.reasoning is not None
            agent = agent.model_copy(
                update={"reasoning": agent.reasoning.model_copy(update={"effort": resolved_effort})}
            )

        tier = agent.context_tier
        if is_jinja_template(tier):
            resolved_tier = self._render_enum_field(
                value=tier,
                context=context,
                allowed=get_args(ContextTier),
                field_name="context_tier",
                agent_name=agent.name,
            )
            agent = agent.model_copy(update={"context_tier": resolved_tier})

        agent = self._render_routing_preference(agent, context)
        self._reject_unsupported_routing_preference(agent)

        # Render a new task or add one user turn to provider-owned state.
        if continue_remote:
            if validation_cycle is None:
                raise ExecutionError("Remote continuation requires an active validation cycle.")
            rendered_prompt = guidance_section or ""
        elif continuation_state is not None:
            # Discarding the rendered prompt is only safe when the provider
            # actually holds the completed conversation: the task, the
            # workspace-instructions preamble, and the eager skill injection
            # all live in that state, so this run sends only the follow-up
            # turn. A provider that hands back state it cannot resume would
            # otherwise reduce the model's input to the bare follow-up text.
            if self.provider is None or not self.provider.supports_continuation:
                raise ExecutionError(
                    f"Agent '{agent.name}': provider "
                    f"'{self._provider_label}' returned continuation state "
                    f"it cannot resume (supports_continuation=False). Continuing "
                    f"would send the model only the follow-up turn, without the "
                    f"original task prompt.",
                    agent_name=agent.name,
                    suggestion=(
                        "A provider that cannot continue a completed run must "
                        "leave AgentOutput.continuation_state unset."
                    ),
                )
            rendered_prompt = guidance_section or ""
        else:
            rendered_prompt = self.renderer.render(agent.prompt, context)
            prefix = self._build_prompt_prefix(agent, event_callback)
            if prefix:
                rendered_prompt = prefix + rendered_prompt
            if guidance_section:
                rendered_prompt = rendered_prompt + guidance_section

        def emit_prompt() -> None:
            if event_callback is not None:
                with contextlib.suppress(Exception):
                    event_callback(
                        "agent_prompt_rendered",
                        {
                            "rendered_prompt": rendered_prompt,
                            "context_keys": list(context),
                            "continuation": continue_remote or continuation_state is not None,
                        },
                    )

        # A runner can reject continuation before dispatch. Do not publish a
        # follow-up prompt that would then be replaced by a fresh correction.
        prompt_pending = continue_remote
        if not prompt_pending:
            emit_prompt()

        # Verbose: Log rendered prompt
        _verbose_log_section(
            f"Prompt for '{agent.name}'",
            rendered_prompt,
        )

        # Render system prompt if present and update the agent so that providers
        # which forward `agent.system_prompt` (e.g., the Copilot provider) see
        # the rendered text instead of the raw template with unfilled `{{ }}`
        # placeholders. Without this, agents whose instructions live in
        # `system_prompt` send unrendered Jinja to the model, which then
        # correctly reports "the prompt template contains unfilled variables"
        # and refuses to do useful work.
        if agent.system_prompt:
            rendered_system_prompt = self.renderer.render(agent.system_prompt, context)
            agent = agent.model_copy(update={"system_prompt": rendered_system_prompt})

        # Resolve tools for this agent
        resolved_tools = resolve_agent_tools(agent.tools, self.workflow_tools)

        # Verbose: Log resolved tools
        if resolved_tools:
            _verbose_log(f"  Tools: {resolved_tools}")

        # Resolve the agent's effective plugins. Each is deconstructed:
        # its skills join the same ``skill_directories`` channel that
        # ``skills:`` entries use, its subagents and MCP servers travel
        # their own kwargs. Resolved before skills so a plugin skill and a
        # declared skill can be checked against each other.
        plugins = self._resolve_plugins_for_agent(agent)
        plugin_skills = [skill for plugin in plugins for skill in plugin.skills]
        custom_agents: list[dict[str, Any]] | None = None
        extra_mcp_servers: dict[str, Any] | None = None
        if plugins:
            agent_specs = [
                spec.to_custom_agent_config() for plugin in plugins for spec in plugin.agents
            ]
            custom_agents = agent_specs or None
            servers = {
                name: config for plugin in plugins for name, config in plugin.mcp_servers.items()
            }
            # Plugin servers get the same treatment workflow-declared ones do:
            # ``${VAR}`` expanded, OAuth discovered. Skipping it handed the SDK
            # a literal placeholder or an unauthenticated URL, so the server
            # attached and then did not work — silently.
            extra_mcp_servers = await resolve_mcp_servers(servers) if servers else None

        # Resolve skill directories for providers with native skill support
        # (Copilot passes these on session_kwargs, claude-agent-sdk maps them
        # to plugin + skill-name options; providers without native support
        # have already had the skill content eager-injected into
        # rendered_prompt above and ignore this).
        skill_dirs: list[str] | None = None
        effective_skills: list[ResolvedSkill] = []
        if self._native_skills:
            effective_skills = self._merge_skills_and_plugin_skills(agent, plugin_skills)
            if effective_skills:
                skill_dirs = [
                    self._oci_skill_directory(item, agent, plugins) for item in effective_skills
                ]
                _verbose_log(f"  Skills: {[item.name for item in effective_skills]}")

        if plugins:
            # Counted from what is actually being forwarded, not from what the
            # plugins ship. This line is what a user checks to confirm a plugin
            # loaded, so a count that overstates delivery is worse than none —
            # hence by directory: a plugin skill shadowed by a declared one of
            # the same name keeps the name in ``effective_skills`` but is not
            # itself forwarded.
            forwarded = {item.directory for item in effective_skills} & {
                item.directory for item in plugin_skills
            }
            _verbose_log(
                f"  Plugins: {len(plugins)} enabled — "
                f"{len(forwarded)} skill(s), "
                f"{len(custom_agents or [])} agent(s), "
                f"{len(extra_mcp_servers or {})} MCP server(s) forwarded"
            )

        # No profile keeps the direct provider call and builds no transport spec.
        if (
            execution_backend is not None
            and type(execution_backend) is not LocalRunnerBackend
            and not execution_backend.capabilities().agent
        ):
            raise ConfigurationError(
                f"Execution backend {type(execution_backend).__name__!r} cannot run agents.",
                suggestion="Select an agent-capable execution profile.",
            )

        managed_kwargs: _ManagedKwargs = {}
        if self._managed_binding is not None:
            managed_kwargs["managed_workspace"] = self._managed_binding.runtime_context

        async def execute_provider() -> AgentOutput:
            if self.provider is None:
                raise ConfigurationError("Remote executor cannot execute an agent on the host.")
            if execution_backend is None and on_dispatch is not None:
                on_dispatch()
            with invocation_scope(recovery_invocation):
                return await self.provider.execute(
                    agent=agent,
                    context=context,
                    rendered_prompt=rendered_prompt,
                    tools=resolved_tools,
                    interrupt_signal=interrupt_signal,
                    event_callback=event_callback,
                    skill_directories=skill_dirs,
                    custom_agents=custom_agents,
                    extra_mcp_servers=extra_mcp_servers,
                    continuation_state=continuation_state,
                    **managed_kwargs,
                )

        if execution_backend is None:
            output = await execute_provider()
        elif type(execution_backend) is LocalRunnerBackend:
            local_output: AgentOutput | None = None

            async def execute_local() -> AgentResult:
                nonlocal local_output
                local_output = await execute_provider()
                return AgentResult(
                    content=local_output.content,
                    model=local_output.model,
                    input_tokens=local_output.input_tokens,
                    output_tokens=local_output.output_tokens,
                    cache_read_tokens=local_output.cache_read_tokens,
                    cache_write_tokens=local_output.cache_write_tokens,
                    cache_write_1h_tokens=local_output.cache_write_1h_tokens,
                    last_call_input_tokens=local_output.last_call_input_tokens,
                    session_seconds=local_output.session_seconds,
                    partial=local_output.partial,
                    raw_response=local_output.raw_response,
                    continuation_state=local_output.continuation_state,
                )

            await execution_backend.run_agent(
                AgentSpec(
                    name=agent.name,
                    execution_id=uuid4().hex,
                    model_provider=agent.provider
                    or type(self.provider).__module__.rsplit(".", 1)[-1],
                    model=agent.model,
                    rendered_prompt=rendered_prompt,
                ),
                workspace_lease,
                on_event=event_callback,
                interrupt_signal=interrupt_signal,
                execute_local=execute_local,
                on_dispatch=on_dispatch,
            )
            assert local_output is not None
            output = local_output
        else:
            spec = self.build_realm_spec(
                agent,
                rendered_prompt,
                context,
                tools=resolved_tools,
                skill_directories=skill_dirs,
                custom_agents=custom_agents,
                extra_mcp_servers=extra_mcp_servers,
                execution=resolved_execution,
                env_overlay=agent_env_overlay,
                credential_resolver=realm_credential_resolver,
                backend_name=workspace_lease.backend if workspace_lease is not None else None,
            )

            def on_event(event_type: str, data: Mapping[str, Any]) -> None:
                nonlocal prompt_pending
                if prompt_pending:
                    prompt_pending = False
                    emit_prompt()
                if event_callback is not None:
                    event_callback(event_type, dict(data))

            dispatch = (
                validation_cycle.run_agent
                if validation_cycle is not None
                else execution_backend.run_agent
            )
            result = await dispatch(
                dataclasses.replace(spec, continue_conversation=True) if continue_remote else spec,
                workspace_lease,
                on_event=on_event if event_callback is not None else None,
                interrupt_signal=interrupt_signal,
                on_dispatch=on_dispatch,
            )
            if prompt_pending:
                emit_prompt()
            output = self.output_from_realm_result(result)

        # Ensure output.content is a dict
        if not isinstance(output.content, dict):
            # Try to parse raw response as JSON if content is not a dict
            if output.raw_response and isinstance(output.raw_response, str):
                try:
                    content = parse_json_output(output.raw_response)
                except ValidationError as exc:
                    # The final model response is unparseable: a failure an
                    # on_failure handler may receive. Partial output is not final.
                    if not output.partial:
                        classify_failure(exc, "parse_error")
                    raise
                output = dataclasses.replace(output, content=content)
            else:
                # Wrap the content in a dict
                output = dataclasses.replace(output, content={"result": output.content})

        # Validate output against schema (skip for partial output from interrupts)
        if agent.output and not output.partial:
            try:
                validate_output(output.content, agent.output, warn_undeclared_keys=True)
            except ValidationError as exc:
                classify_failure(exc, "schema_error")
                raise

        if on_task_prompt is not None and continuation_state is None and not continue_remote:
            on_task_prompt(rendered_prompt)
        return output

    @staticmethod
    def output_from_realm_result(result: AgentResult) -> AgentOutput:
        """Convert a remote result without restoring provider-owned state."""
        return AgentOutput(
            content=dict(result.content),
            raw_response=None,
            tokens_used=(
                result.input_tokens + result.output_tokens
                if result.input_tokens is not None and result.output_tokens is not None
                else None
            ),
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            cache_read_tokens=result.cache_read_tokens,
            cache_write_tokens=result.cache_write_tokens,
            cache_write_1h_tokens=result.cache_write_1h_tokens,
            last_call_input_tokens=result.last_call_input_tokens,
            model=result.model,
            session_seconds=result.session_seconds,
            partial=result.partial,
            continuation_state=None,
        )

    def build_realm_spec(
        self,
        agent: AgentDef,
        rendered_prompt: str,
        context: dict[str, Any],
        *,
        tools: list[str] | None = None,
        skill_directories: list[str] | None = None,
        custom_agents: list[dict[str, Any]] | None = None,
        extra_mcp_servers: dict[str, Any] | None = None,
        execution: ResolvedExecutionSpec | None = None,
        env_overlay: Mapping[str, str] | None = None,
        credential_resolver: Callable[[str], Mapping[str, Any] | None] | None = None,
        backend_name: str | None = None,
    ) -> AgentSpec:
        """Build one transport-neutral invocation from effective provider values."""
        if (
            self._remote_provider_type == "apple"
            or agent.provider == "apple"
            or provider_name_for_class(type(self.provider)) == "apple"
        ):
            raise ConfigurationError("The 'apple' provider requires ordinary local execution.")
        if (
            backend_name == "aca"
            and agent.sandbox is not None
            and agent.sandbox.identifier_scope is not None
        ):
            raise ConfigurationError(
                "sandbox.identifier_scope is not supported on an ACA execution profile; "
                "set it on the profile's aca block"
            )
        if self._remote_provider_type is not None:
            if agent.provider is not None and agent.provider != self._remote_provider_type:
                raise ConfigurationError(
                    f"Agent '{agent.name}' provider '{agent.provider}' differs from its "
                    f"resolved remote provider '{self._remote_provider_type}'."
                )
            assert self._remote_runtime is not None
            provider_name = self._remote_provider_type
            servers = self._remote_mcp_servers or {}
            runtime = self._remote_runtime
            default_model = runtime.default_model
            default_effort = runtime.default_reasoning_effort
            temperature = runtime.temperature
            if temperature is not None and self._remote_capabilities is not None:
                ceiling = self._remote_capabilities.max_temperature
                if ceiling is not None and temperature > ceiling:
                    raise ValidationError(
                        f"Provider '{provider_name}' only supports temperatures up to "
                        f"{ceiling}; received {temperature!r}."
                    )
            if provider_name == "copilot" and runtime.max_tokens is not None:
                raise ConfigurationError(
                    "Remote copilot does not support runtime.max_tokens; remove the output "
                    "token limit or use a provider that enforces it."
                )
            max_tokens = runtime.max_tokens if provider_name != "copilot" else None
            default_iterations = runtime.max_agent_iterations
            default_seconds = runtime.max_session_seconds
            default_tier = runtime.default_context_tier if provider_name == "copilot" else None
            default_fusion_tier = (
                runtime.default_fusion_tier if provider_name == "copilot" else None
            )
            default_auto_tier = runtime.default_auto_tier if provider_name == "copilot" else None
            tool_output = runtime.tool_output
        else:
            assert self.provider is not None
            provider_name = agent.provider or type(self.provider).__module__.rsplit(".", 1)[-1]
            servers = (
                getattr(self.provider, "_mcp_servers", None)
                or getattr(self.provider, "_mcp_servers_config", None)
                or {}
            )
            tool_output = getattr(self.provider, "_tool_output_config", None)
            default_seconds = getattr(self.provider, "_default_max_session_seconds", None)
            if default_seconds is None:
                idle_config = getattr(self.provider, "_idle_recovery_config", None)
                default_seconds = getattr(idle_config, "max_session_seconds", None)
            default_model = getattr(self.provider, "_default_model", None)
            default_effort = getattr(self.provider, "_default_reasoning_effort", None)
            temperature = getattr(
                self.provider, "_default_temperature", getattr(self.provider, "_temperature", None)
            )
            max_tokens = getattr(self.provider, "_default_max_tokens", None)
            default_iterations = getattr(self.provider, "_default_max_agent_iterations", None)
            default_tier = getattr(self.provider, "_default_context_tier", None)
            default_fusion_tier = getattr(self.provider, "_default_fusion_tier", None)
            default_auto_tier = getattr(self.provider, "_default_auto_tier", None)
        merged_servers = {**servers, **(extra_mcp_servers or {})}
        model = agent.model or default_model
        try:
            routing = resolve_routing_preference(
                model=model,
                agent_fusion_tier=agent.fusion_tier,
                agent_auto_tier=agent.auto_tier,
                default_fusion_tier=default_fusion_tier,
                default_auto_tier=default_auto_tier,
                subject=f"Agent '{agent.name}'",
            )
        except RoutingPreferenceError as exc:
            raise ValidationError(str(exc)) from exc
        return AgentSpec(
            name=agent.name,
            execution_id=uuid4().hex,
            model_provider=provider_name,
            model=model,
            rendered_prompt=rendered_prompt,
            system_prompt=agent.system_prompt,
            output_schema=(
                {
                    name: field.model_dump(mode="json", exclude_none=True, exclude_defaults=True)
                    for name, field in agent.output.items()
                }
                if agent.output
                else None
            ),
            tools=tuple(tools) if tools is not None else None,
            declared_tools=tuple(agent.tools) if agent.tools is not None else None,
            mcp_servers=(
                {
                    name: cfg.model_dump(mode="json") if hasattr(cfg, "model_dump") else cfg
                    for name, cfg in merged_servers.items()
                }
                or None
            ),
            context=context,
            skill_directories=tuple(skill_directories or ()),
            custom_agents=tuple(custom_agents or ()),
            env_overlay=env_overlay,
            provider_credentials=(
                credential_resolver(provider_name) if credential_resolver else None
            ),
            tool_output=tool_output.model_dump(mode="json") if tool_output else None,
            reasoning_effort=resolve_reasoning_effort(agent, default_effort),
            temperature=temperature,
            max_tokens=max_tokens,
            max_agent_iterations=agent.max_agent_iterations or default_iterations,
            max_session_seconds=agent.max_session_seconds or default_seconds,
            working_dir=(agent.sandbox.working_dir if agent.sandbox is not None else None)
            if backend_name == "aca"
            else agent.working_dir,
            retry=agent.retry.model_dump(mode="json") if agent.retry else None,
            context_tier=agent.context_tier or default_tier,
            execution=execution,
            fusion_tier=routing.fusion_tier,
            auto_tier=routing.auto_tier,
            trace_context=_capture_trace_context() if backend_name == "docker" else None,
            workspace_prefix=(
                self._oci_files.workspace_prefix
                if backend_name == "docker"
                and self._oci_files is not None
                and self._oci_files.source.composition is not None
                else None
            ),
        )

    def render_prompt(self, agent: AgentDef, context: dict[str, Any]) -> str:
        """Render an agent's prompt template including workspace instructions.

        This is useful for debugging or dry-run mode.

        No ``event_callback``: the only caller is the ``validator:`` block's
        re-render of the primary prompt, and the agent's own ``execute`` has
        already emitted any ``skill_injection_warning`` for the same content.
        The warning still reaches the log from here; only the duplicate event
        is suppressed.

        Args:
            agent: Agent definition from workflow config.
            context: Context for prompt rendering.

        Returns:
            Rendered prompt string with workspace instructions and optional
            skill content prepended if configured.

        Raises:
            TemplateError: If prompt rendering fails.
            SkillNotFoundError: If an enabled skill entry cannot be resolved.
            SkillManifestError: If a resolved skill's ``SKILL.md`` is missing,
                unparseable, or incomplete.
            ExecutionError: If the provider does not support skills, or the
                eagerly injected content exceeds ``runtime.skill_injection``.
        """
        rendered = self.renderer.render(agent.prompt, context)
        prefix = self._build_prompt_prefix(agent)
        if prefix:
            rendered = prefix + rendered
        return rendered

    def _resolve_skills_for_agent(self, agent: AgentDef) -> list[ResolvedSkill]:
        """Resolve the effective, on-disk skills for an agent.

        Resolution order:
        - If the agent explicitly sets ``skills`` (including ``[]``),
          that value wins and discovery does not apply. An agent that
          names its skills has said which ones it wants.
        - Otherwise it inherits the workflow-level default
          (``runtime.skills``) *plus* anything ``runtime.skill_discovery``
          turns up. Discovery joins the default set rather than forming a
          second axis, so ``skills: []`` remains the one opt-out.

        Note the inherited case can produce skills from an *empty*
        ``runtime.skills``: discovery alone is enough to enable them.

        Returns an empty list when no skills are enabled, or when the
        agent is not a provider-backed type (script / wait / set /
        terminate / human_gate / workflow — schema rejects ``skills``
        on these so this is defensive only).

        The ``capabilities.skills`` check lives here rather than in
        :meth:`_build_prompt_prefix` so it covers **both** delivery paths.
        Native providers never reach the eager-injection branch, so a
        provider that declared ``skills=False`` while supporting native
        loading would otherwise skip the check entirely.

        Raises:
            ExecutionError: If skills are enabled for an agent whose
                provider declares ``capabilities.skills=False``, or if
                discovery is enabled for a provider with no native skill
                surface.
            SkillNotFoundError: If an explicit entry cannot be resolved.
            SkillManifestError: If an explicit entry's ``SKILL.md`` is
                missing, unparseable, or incomplete.
        """
        overridden = agent.skills is not None
        # Repeat the ``is not None`` rather than reusing ``overridden``: the
        # type checker does not narrow through an intermediate boolean.
        entries = list(agent.skills) if agent.skills is not None else list(self._workflow_skills)
        discovery = (
            self._skill_discovery if not overridden and self._skill_discovery.is_enabled else None
        )
        if not entries and discovery is None and self._managed_dependencies is None:
            return []
        self._reject_unsupported_skills(agent, entries, discovery is not None)
        if self._oci_files is not None and self._oci_owner is not None:
            if discovery is not None:
                raise ConfigurationError(
                    "OCI workflows cannot use project or personal skill discovery."
                )
            return self._oci_files.skills(self._oci_owner, entries)
        if discovery is not None:
            self._reject_discovery_without_native_skills(agent, discovery)
        if self._managed_dependencies is not None:
            from conductor.skills.frontmatter import read_skill_frontmatter
            from conductor.skills.registry import ResolvedSkill, resolve_skill_plugin

            resolved: list[ResolvedSkill] = []
            for selected in self._managed_dependencies.skills:
                directory = self._managed_directory(selected.directory)
                manifest = read_skill_frontmatter(directory)
                if manifest.name != selected.frontmatter_name or directory.name != selected.name:
                    raise ConfigurationError("Managed skill no longer matches its frozen name.")
                if self._plugin_root:
                    owner = (
                        self._managed_directory(selected.owner_root)
                        if selected.owner_root is not None
                        else None
                    )
                    plugin = resolve_skill_plugin(directory)
                    if plugin is None or plugin.plugin_root != owner:
                        raise ConfigurationError("Managed skill has no matching selected owner.")
                    if selected.owner_root is not None and selected.owner_root.startswith(
                        "skills/"
                    ):
                        # A private projection cannot alias a sibling's full plugin.
                        assert self._managed_binding is not None
                        if owner != Path(self._managed_binding.work_root) / selected.owner_root:
                            raise ConfigurationError("Managed skill owner projection was replaced.")
                        from conductor.plugins.manifest import find_manifest

                        assert owner is not None
                        manifest_path = find_manifest(owner)
                        assert manifest_path is not None
                        if json.loads(manifest_path.read_text(encoding="utf-8")) != {
                            "name": plugin.plugin_name
                        }:
                            raise ConfigurationError("Managed skill owner is not identity-only.")
                        for path in owner.rglob("*"):
                            if (
                                path != manifest_path
                                and not path.is_relative_to(directory)
                                and path not in directory.parents
                                and path not in manifest_path.parents
                            ):
                                raise ConfigurationError(
                                    "Managed skill owner exposes extra components."
                                )
                resolved.append(
                    ResolvedSkill(selected.name, directory, selected.directory, selected.discovered)
                )
            return resolved
        return self._resolve_skills(entries, discovery)

    def _merge_skills_and_plugin_skills(
        self, agent: AgentDef, plugin_skills: list[ResolvedSkill]
    ) -> list[ResolvedSkill]:
        """The agent's declared skills plus the ones its plugins ship.

        Both reach the provider through one ``skill_directories`` list,
        so the two sets are combined here — see :func:`_merge_skills` for
        how a name claimed by both is resolved.
        """
        if self._managed_dependencies is not None and self._oci_files is None:
            # The collector already froze declared > plugin > discovered precedence.
            return self._resolve_skills_for_agent(agent)
        return _merge_skills(
            self._resolve_skills_for_agent(agent),
            plugin_skills,
            on_warning=lambda message: _verbose_log(f"  Plugins: {message}", style="yellow"),
        )

    def _resolve_plugins_for_agent(self, agent: AgentDef) -> list[ResolvedPlugin]:
        """Resolve the effective, on-disk plugins for an agent.

        Tri-state resolution mirrors :meth:`_resolve_skills_for_agent`:
        an agent that sets ``plugins`` (including ``[]``) overrides the
        workflow default, otherwise it inherits ``runtime.plugins``.
        Discovery has no plugin equivalent by design — a plugin can
        launch MCP subprocesses with the user's credentials, so it is
        loaded only because a workflow named it.

        Returns an empty list when no plugins are enabled, or when the
        agent is not a provider-backed type (the schema rejects
        ``plugins`` on those, so that arm is defensive only).

        Raises:
            ExecutionError: If plugins are enabled for an agent whose
                provider cannot load them. Checked here as well as in
                :func:`conductor.config.validator.validate_workflow_config`
                because ``conductor run`` never invokes the static
                validator — the same reason
                :meth:`_reject_unsupported_skills` exists.
            PluginError: If an entry cannot be resolved, or a resolved
                plugin is unusable.
        """
        entries = list(agent.plugins) if agent.plugins is not None else list(self._workflow_plugins)
        if not entries:
            return []
        self._reject_unsupported_plugins(agent, entries)
        self._reject_unfilterable_agents(agent, entries)
        if self._oci_files is not None and self._oci_owner is not None:
            from conductor.plugins.registry import resolve_plugins

            if (
                self._oci_files.source.composition is not None
                and self._managed_dependencies is not None
            ):
                for _, directory in self._managed_dependencies.plugins:
                    self._managed_directory(directory)
            capabilities = self._capabilities
            flavor = capabilities.plugin_flavor if capabilities is not None else None
            resolved = resolve_plugins(
                entries,
                manifest_reader=self._oci_files.plugin_reader(self._oci_owner, flavor),
                on_warning=lambda message: _verbose_log(f"  Plugins: {message}", style="yellow"),
            )
            self._report_dropped(resolved)
            return resolved
        if self._managed_dependencies is not None:
            from conductor.plugins.registry import resolve_plugins

            assert self._managed_binding is not None
            selected = dict(self._managed_dependencies.plugins)
            if set(selected) != {entry.name for entry in entries}:
                raise ConfigurationError("Managed plugins do not match their frozen selection.")
            capabilities = self._capabilities
            flavor = capabilities.plugin_flavor if capabilities is not None else None
            work = Path(self._managed_binding.work_root).resolve(strict=True)

            def map_mcp_source(root: Path, source: Path) -> Path:
                # Only the manifest's typed config-file path is translated.
                # Command, argv, env and tool strings remain opaque authored data.
                assert self._managed_binding is not None
                if not source.is_relative_to(work):
                    namespace = root.relative_to(work).as_posix()
                    origins = [
                        host
                        for host, staged in self._managed_binding.bundle.agent_paths
                        if staged == namespace
                    ]
                    if len(origins) != 1:
                        raise ConfigurationError("Managed plugin has no unique source translation.")
                    try:
                        source = root / os.path.relpath(source, origins[0])
                    except ValueError as exc:
                        raise ConfigurationError(
                            "Managed plugin MCP source cannot be translated."
                        ) from exc
                candidate = Path(os.path.abspath(source))
                if not candidate.is_relative_to(work):
                    raise ConfigurationError("Managed plugin MCP source escapes its work tree.")
                try:
                    resolved_source = candidate.resolve(strict=True)
                    if not resolved_source.is_relative_to(work) or not stat.S_ISREG(
                        resolved_source.stat().st_mode
                    ):
                        raise ConfigurationError("Managed plugin MCP source is not a staged file.")
                except (OSError, ValueError, RuntimeError) as exc:
                    raise ConfigurationError("Managed plugin MCP source is unavailable.") from exc
                return resolved_source

            staged = [
                entry.model_copy(
                    update={"name": str(self._managed_directory(selected[entry.name]))}
                )
                for entry in entries
            ]
            resolved = resolve_plugins(
                staged,
                home=Path(self._managed_binding.work_root),
                flavor=flavor,
                mcp_source_mapper=map_mcp_source,
                on_warning=lambda message: _verbose_log(f"  Plugins: {message}", style="yellow"),
            )
            self._report_dropped(resolved)
            return resolved
        resolved = self._resolve_plugins(entries)
        # Reported here rather than inside the memoized resolve, so a second
        # agent naming the same plugin is told about its dropped components too.
        self._report_dropped(resolved)
        return resolved

    def _oci_skill_directory(
        self, skill: ResolvedSkill, agent: AgentDef, plugins: list[ResolvedPlugin]
    ) -> str:
        """Never pass a mutable unverified skill projection to a local provider."""
        if self._oci_files is None:
            return str(skill.directory)
        if self._remote_provider_type is not None:
            # The existing Docker stage proves the first independent consumer's
            # tree, not bytes in an attached or concurrently mutable volume.
            if not self._oci_fresh_docker_skills:
                raise ConfigurationError(
                    "Cannot verify OCI native skills in this Docker workspace: the "
                    "staged tree is proven only for the first Docker consumer of a "
                    "fresh volume — not an attached one, not one with configured "
                    "concurrency, and not one an earlier Docker step already used.",
                    suggestion=(
                        "Make the native-skills agent the first Docker step of a fresh "
                        "sequential run, or use a verified local projection."
                    ),
                )
            return str(skill.directory)
        from conductor.skills.registry import resolve_skill_plugin

        work = self._oci_work_root
        if work is None:
            raise ConfigurationError("OCI native skill has no writable work projection.")
        files = self._oci_files
        if files.source.composition is not None:
            from pathlib import PurePosixPath

            from conductor.engine.local_workspace import checked_live_directory

            prefix = files.workspace_prefix
            logical = PurePosixPath(prefix) / files.owner(skill.directory).removeprefix("tree/")
            checked_live_directory(work, logical, prefix=prefix)
            work = work / prefix
        if self._plugin_root:
            owning = resolve_skill_plugin(skill.directory)
            if owning is None:
                raise ConfigurationError("OCI native skill has no verified owning plugin.")
            aliases = {plugin.source for plugin in plugins if plugin.root == owning.plugin_root}
            entries = self._workflow_plugins if agent.plugins is None else agent.plugins
            if any(entry.name in aliases and not entry.mcp for entry in entries):
                raise ConfigurationError("OCI native plugin root cannot honor disabled MCP.")
            files.declared.verify_projection(work, files.owner(owning.plugin_root))
        return str(files.declared.verify_projection(work, files.owner(skill.directory)))

    def _managed_directory(self, namespace: str) -> Path:
        """Check selected directories and every live descendant before readers run."""
        from pathlib import PurePosixPath

        from conductor.engine.local_workspace import (
            LocalWorkspacePathMapper,
            check_oci_scope,
            checked_live_directory,
        )

        assert self._managed_binding is not None
        prefix = (
            self._oci_files.workspace_prefix
            if self._oci_files is not None and self._oci_files.source.composition is not None
            else None
        )
        live = Path(self._managed_binding.work_root)
        directory = Path(
            checked_live_directory(live, PurePosixPath(namespace), prefix=prefix)
            if prefix is not None
            else LocalWorkspacePathMapper(self._managed_binding).map_selected_directory(namespace)
        )
        work = live.resolve(strict=True)
        try:
            pending = [directory]
            checked: set[Path] = set()
            while pending:
                path = pending.pop().resolve(strict=True)
                if not path.is_relative_to(work):
                    raise ConfigurationError("Managed dependency escapes its work tree.")
                check_oci_scope(PurePosixPath(path.relative_to(work).as_posix()), prefix)
                if path in checked:
                    continue
                checked.add(path)
                mode = path.stat().st_mode
                if stat.S_ISDIR(mode):
                    pending.extend(path.iterdir())
                elif not stat.S_ISREG(mode):
                    raise ConfigurationError(
                        "Managed dependency is not a regular file or directory."
                    )
        except (OSError, RuntimeError) as exc:
            raise ConfigurationError("Managed dependency is missing or unreadable.") from exc
        return directory

    def _reject_unfilterable_agents(self, agent: AgentDef, entries: list[PluginDef]) -> None:
        """Refuse ``agents: false`` where the provider cannot honour it.

        On a provider whose only skill surface is registering the plugin
        root, that registration also contributes every subagent the
        plugin ships. Running anyway would grant *more* than the workflow
        declared, which is worse than the silent drop this feature
        removes — so it is refused, matching the same check in
        :func:`conductor.config.validator.validate_workflow_config`.

        Duplicated here for the reason
        :meth:`_reject_unsupported_plugins` is: ``conductor run`` never
        invokes the static validator.

        Raises:
            ExecutionError: If a plugin disables agents while enabling
                skills on such a provider.
        """
        if not self._plugin_root:
            return
        for entry in entries:
            if entry.skills and not entry.agents:
                raise ExecutionError(
                    f"Agent '{agent.name}': plugin {entry.name!r} sets 'agents: false' "
                    f"with skills enabled, which provider "
                    f"'{self._provider_label}' cannot honour — its only skill "
                    f"surface is registering the plugin root, which also contributes "
                    f"every subagent the plugin ships.",
                    agent_name=agent.name,
                    suggestion=(
                        "Set 'skills: false' as well, drop 'agents: false', or run "
                        "this agent on 'copilot', which registers each component "
                        "individually."
                    ),
                )

    def _reject_unsupported_plugins(self, agent: AgentDef, entries: list[PluginDef]) -> None:
        """Refuse plugins on a provider that cannot load them.

        Unlike skills, there is no provider-agnostic fallback: the
        executor can inject a skill's text into a prompt, but it cannot
        produce a subagent the model can dispatch to or an MCP server it
        can call. Loading only the skills would be the partial load this
        feature exists to remove, so the combination is refused.

        Raises:
            ExecutionError: If the provider declares
                ``capabilities.plugins=False``, does not declare
                capabilities at all, or declares plugin support it cannot
                deliver.
        """
        provider = self._provider_label
        capabilities = self._capabilities
        supported = getattr(capabilities, "plugins", False) if capabilities is not None else False
        if not supported:
            named = ", ".join(repr(entry.name) for entry in entries)
            # Fails *closed*, unlike the skills equivalent: a provider with
            # no capability declaration cannot be assumed to honour three
            # kwargs, and skills have an eager-injection fallback where
            # plugins have none.
            raise ExecutionError(
                f"Agent '{agent.name}': provider '{provider}' cannot load plugins, but "
                f"plugins are enabled ({named}). A plugin's subagents and MCP servers "
                f"have no equivalent on this provider, so it would run with only part "
                f"of what the plugin ships.",
                agent_name=agent.name,
                suggestion=(
                    "Reference the plugin's skills directly with 'skills:' (by path), "
                    "or run this agent on a provider that loads plugins (copilot, "
                    "claude-agent-sdk)."
                ),
            )

        # A provider may only declare plugin support if it can carry every
        # component. Without this the skills half is dropped on the floor by
        # the ``supports_native_skills`` gate below while agents and MCP are
        # still forwarded, and the run reports success.
        if not self._native_skills:
            raise ExecutionError(
                f"Agent '{agent.name}': provider '{provider}' declares "
                f"capabilities.plugins=True but has no native skill surface, so the "
                f"skills its plugins ship cannot be registered.",
                agent_name=agent.name,
                suggestion=(
                    "This is a provider declaration bug — a provider may only declare "
                    "plugins=True if it honours skill_directories, custom_agents and "
                    "extra_mcp_servers."
                ),
            )

    def _resolve_plugins(self, entries: list[PluginDef]) -> list[ResolvedPlugin]:
        """Resolve plugin entries against the workflow file's directory.

        Memoized per entry list, because resolving a plugin walks its
        ``skills/`` tree and parses every agent definition it ships, and
        this runs once per agent per call.

        Each marketplace's *name and root* are part of the key, not just
        its name: two tables can register one name from different
        checkouts, and keying on names alone would serve one table's
        answer to the other.
        """
        from conductor.plugins.registry import resolve_plugins

        key = (
            tuple((e.name, e.skills, e.agents, e.mcp) for e in entries),
            tuple(sorted((name, str(m.root)) for name, m in self._plugin_marketplaces.items())),
        )
        cached = self._plugin_cache.get(key)
        if cached is not None:
            return list(cached)

        # Derived from the provider's capability descriptor, not stored
        # separately — see the ``_plugin_cache`` docstring in ``__init__``
        # for why this is safe to omit from the cache key.
        capabilities = self._capabilities
        flavor = getattr(capabilities, "plugin_flavor", None) if capabilities is not None else None

        resolved = resolve_plugins(
            entries,
            base_dir=self._workflow_dir,
            marketplaces=self._plugin_marketplaces,
            declared_sources=self._declared_plugin_sources,
            on_warning=lambda message: _verbose_log(f"  Plugins: {message}", style="yellow"),
            flavor=flavor,
            unavailable_inherited=self._unavailable_oci_marketplaces,
        )
        self._plugin_cache[key] = list(resolved)
        return resolved

    def _report_dropped(self, plugins: list[ResolvedPlugin]) -> None:
        """Warn about components a plugin ships that Conductor does not load."""
        from conductor.plugins.registry import describe_dropped_components

        for plugin in plugins:
            message = describe_dropped_components(
                plugin,
                root_is_registered=bool(plugin.skills) and self._plugin_root,
            )
            if message is not None:
                _verbose_log(f"  Plugins: {message}", style="yellow")

    def _reject_discovery_without_native_skills(
        self, agent: AgentDef, discovery: SkillDiscoveryConfig
    ) -> None:
        """Refuse discovery on a provider that eagerly injects skill bodies.

        Mirrors the same check in
        :func:`conductor.config.validator.validate_workflow_config`.
        ``conductor validate`` rejects the combination, but ``conductor
        run`` never invokes the static validator — so without this the
        refusal holds in one command while the other quietly injects the
        whole ambient set into every prompt. ``runtime.skill_injection``
        is not a backstop: it only fires above ``max_bytes``, so a set
        under the limit passes silently and a set over it reports a budget
        problem rather than the real one.

        Raises:
            ExecutionError: If discovery is enabled for this agent and the
                provider has no native skill surface.
        """
        if self._native_skills:
            return
        raise ExecutionError(
            f"Agent '{agent.name}': provider '{self._provider_label}' has no "
            f"native skill surface, but 'runtime.skill_discovery' is enabled "
            f"(sources={list(discovery.sources)!r}). Discovered skills would be injected "
            f"in full into every prompt, and the discovered set varies by machine, so "
            f"its size cannot be bounded.",
            agent_name=agent.name,
            suggestion=(
                "Name the skills you want in 'runtime.skills' (or this agent's "
                "'skills:'), or run this agent on a provider with progressive "
                "disclosure (copilot, claude-agent-sdk)."
            ),
        )

    def _resolve_skills(
        self, entries: list[str], discovery: SkillDiscoveryConfig | None
    ) -> list[ResolvedSkill]:
        """Resolve entries and discovery against the workflow file's directory.

        Both delivery paths — native ``skill_directories`` and eager
        preamble injection — go through here so names, paths,
        ``skills/`` roots and discovered skills behave identically
        regardless of provider.

        The result is memoized per ``(entries, discovery)`` because
        discovery globs the filesystem and this runs once per agent.
        """
        from conductor.skills import resolve_effective_skills

        sources = tuple(discovery.sources) if discovery else ()
        exclude = tuple(discovery.exclude) if discovery else ()
        key = (tuple(entries), sources, exclude)
        cached = self._skill_cache.get(key)
        if cached is not None:
            return list(cached)

        resolved = resolve_effective_skills(
            entries,
            sources=sources,
            exclude=exclude,
            base_dir=self._workflow_dir,
            on_warning=lambda message: _verbose_log(f"  Skills: {message}", style="yellow"),
        )
        if sources:
            _verbose_log(
                f"  Skills: discovery enabled ({', '.join(sources)}) — "
                f"{len(resolved)} skill(s) in effect: "
                f"{', '.join(item.name for item in resolved) or '(none)'}",
                style="dim",
            )
        self._skill_cache[key] = list(resolved)
        return resolved

    def _enforce_injection_budget(
        self,
        agent: AgentDef,
        resolved: list[ResolvedSkill],
        content: str,
        event_callback: EventCallback | None = None,
    ) -> None:
        """Apply ``runtime.skill_injection`` limits to eager skill content.

        Measured against the exact string being prepended, so the number
        reported is the number actually paid — on every call to this
        agent and on every retry. (A ``validator:`` block's own grading
        call bypasses prompt rendering and embeds only a truncated
        excerpt, so it does not re-pay this.)

        Args:
            agent: The agent the content is being injected for.
            resolved: The skills that produced the content, used to give
                a per-skill breakdown when a limit is hit.
            content: The rendered skill preamble.
            event_callback: Optional sink for ``skill_injection_warning``
                when the content exceeds ``warn_bytes``. The warning is
                also logged, but Conductor installs no logging handlers,
                so this is the channel that actually reaches the user.

        Raises:
            ExecutionError: If the content exceeds ``max_bytes``.
        """
        limits = self._skill_injection
        size = len(content.encode("utf-8"))
        approx_tokens = size // BYTES_PER_TOKEN_ESTIMATE
        provider = self._provider_label
        if limits.max_bytes is not None and size > limits.max_bytes:
            raise ExecutionError(
                f"Agent '{agent.name}': eagerly injected skill content is "
                f"{size:,} bytes (~{approx_tokens:,} tokens), over the "
                f"runtime.skill_injection.max_bytes limit of {limits.max_bytes:,}. "
                f"Provider '{provider}' has no native skill surface, so "
                f"this is prepended to every call and every retry.\n"
                f"{self._skill_size_breakdown(resolved)}",
                agent_name=agent.name,
                suggestion=(
                    "Enable fewer skills on this agent, trim the skills' "
                    "references/ trees, run it on a provider with progressive "
                    "disclosure (copilot, claude-agent-sdk), or raise "
                    "runtime.skill_injection.max_bytes."
                ),
            )
        if limits.warn_bytes is not None and size > limits.warn_bytes:
            breakdown = self._skill_size_breakdown(resolved)
            logger.warning(
                "Agent %r: eagerly injecting %s bytes (~%s tokens) of skill content "
                "on every call — provider %r has no progressive disclosure. %s",
                agent.name,
                f"{size:,}",
                f"{approx_tokens:,}",
                provider,
                breakdown,
            )
            # The log alone reaches nobody: Conductor installs no logging
            # handlers, so this surfaces via logging.lastResort as an
            # unattributed line on stderr, interleaved with console output and
            # absent from the JSONL log and the dashboard. Since the defaults
            # trip this for the bundled skill on every eager-provider call, it
            # has to travel the event channel too — same both-halves pattern as
            # ``checkpoint_save_failed`` in engine/workflow.py.
            if event_callback is not None:
                event_callback(
                    "skill_injection_warning",
                    {
                        "agent_name": agent.name,
                        "bytes": size,
                        "approx_tokens": approx_tokens,
                        "warn_bytes": limits.warn_bytes,
                        "provider": provider,
                        "breakdown": breakdown,
                    },
                )

    @staticmethod
    def _skill_size_breakdown(resolved: list[ResolvedSkill]) -> str:
        """Summarise each skill's on-disk injected size, largest first.

        Sizes are raw file bytes, so they total slightly below the measured
        rendered size, which also carries the ``<skills>`` envelope and one
        ``<skill>`` tag per entry.
        """
        sizes: list[tuple[str, int]] = []
        for item in resolved:
            total = 0
            for path in (
                item.directory / "SKILL.md",
                *sorted((item.directory / "references").glob("*.md")),
            ):
                with contextlib.suppress(OSError):
                    total += path.stat().st_size
            sizes.append((item.name, total))
        sizes.sort(key=lambda pair: pair[1], reverse=True)
        return "Per skill: " + ", ".join(f"{name} {size:,}B" for name, size in sizes)

    def _build_prompt_prefix(
        self, agent: AgentDef, event_callback: EventCallback | None = None
    ) -> str:
        """Build the prefix to prepend before an agent's rendered prompt.

        Combines workspace instructions and (on providers that lack
        native skill support) eager skill-content injection into a
        single prefix string. Shared by :meth:`execute` and
        :meth:`render_prompt` so the rendered prompts match the prompts
        sent to the provider.

        On providers that support native skill loading
        (:attr:`AgentProvider.supports_native_skills`), the skill
        directories are passed to the SDK on the provider side and we
        skip preamble injection to avoid double-loading.

        Raises:
            ExecutionError: If the injected content exceeds
                ``runtime.skill_injection``, or (via
                :meth:`_resolve_skills_for_agent`) if the provider
                declares it does not support skills.
        """
        parts: list[str] = []
        if self.instructions_preamble:
            parts.append(self.instructions_preamble)
        if not self._native_skills:
            resolved = self._resolve_skills_for_agent(agent)
            if resolved:
                from conductor.skills import load_skill_content

                content = load_skill_content(
                    [(item.name, item.directory) for item in resolved],
                    cache=self._managed_binding is None,
                )
                if content:
                    self._enforce_injection_budget(agent, resolved, content, event_callback)
                    parts.append(content)
        return "".join(parts)

    def _reject_unsupported_skills(
        self, agent: AgentDef, skill_entries: list[str], discovery_on: bool = False
    ) -> None:
        """Refuse skills on a provider that declares it does not support them.

        Mirrors the ``capabilities.skills`` check in
        :func:`conductor.config.validator.validate_workflow_config`.
        ``conductor validate`` already rejects the combination, but
        ``conductor run`` never invokes the static validator — so without
        this the declaration holds in one command and is silently
        contradicted in the other.

        A provider with no ``CAPABILITIES`` is left alone. That set is
        exactly the abstract ones: ``AgentProvider.__init_subclass__``
        raises at import time unless a subclass either declares
        ``CAPABILITIES`` or opts out with ``abstract=True``, so a real
        provider cannot reach this branch by forgetting to declare one.

        Args:
            agent: The agent whose skills are enabled.
            skill_entries: The declared entries, which may be empty when
                discovery alone enabled skills.
            discovery_on: Whether discovery contributed. Changes the
                message, because reporting ``skills=[]`` would name the
                documented *opt-out* syntax as the cause and suggest a
                remedy that is already in effect.

        Raises:
            ExecutionError: If the provider declares
                ``capabilities.skills=False``.
        """
        capabilities = self._capabilities
        if capabilities is None or capabilities.skills:
            return
        if skill_entries:
            cause = f"declares skills={skill_entries!r}"
            remedy = "Remove the skills, opt out with 'skills: []', or override the "
        else:
            cause = "has skills enabled via 'runtime.skill_discovery'"
            remedy = "Disable runtime.skill_discovery, or override the "
        raise ExecutionError(
            f"Agent '{agent.name}' {cause} but provider "
            f"'{self._provider_label}' does not support skills "
            f"(capabilities.skills=False).",
            agent_name=agent.name,
            suggestion=(
                f"{remedy}agent to a skill-aware provider. 'conductor validate' "
                "reports this before a run starts."
            ),
        )

    def _render_routing_preference(self, agent: AgentDef, context: dict[str, Any]) -> AgentDef:
        """Render templated ``fusion_tier`` / ``auto_tier`` on a copy of ``agent``.

        A Fusion tier must resolve to one of its literals. An Auto tier is an
        extensible identifier, so it only has to resolve to a nonblank value.
        """
        fusion_tier = agent.fusion_tier
        if is_jinja_template(fusion_tier):
            resolved = self._render_enum_field(
                value=fusion_tier,
                context=context,
                allowed=FUSION_TIERS,
                field_name="fusion_tier",
                agent_name=agent.name,
            )
            agent = agent.model_copy(update={"fusion_tier": resolved})
        auto_tier = agent.auto_tier
        if is_jinja_template(auto_tier):
            resolved = self.renderer.render(auto_tier, context).strip()
            if not resolved:
                raise ValidationError(
                    f"Agent '{agent.name}': auto_tier template resolved to an empty value.",
                    suggestion=(
                        "Emit a tier identifier, add an else-branch, or omit auto_tier "
                        "to use the runtime default."
                    ),
                )
            agent = agent.model_copy(update={"auto_tier": resolved})
        return agent

    def _routing_default_model(self) -> str | None:
        """Return the model an agent without ``model:`` runs on."""
        if self._remote_runtime is not None and self._remote_provider_type is not None:
            return self._remote_runtime.default_model
        return getattr(self.provider, "_default_model", None)

    def _reject_unsupported_routing_preference(self, agent: AgentDef) -> None:
        """Refuse an explicit ``fusion_tier`` / ``auto_tier`` that cannot be honored.

        Mirrors the static validator for ``conductor run``: the provider must
        declare ``capabilities.native_routing_preferences`` and the effective
        model must be ``fusion`` / ``auto`` as the preference requires. A
        provider without ``CAPABILITIES`` is left alone, like the other checks.

        Raises:
            ExecutionError: If the provider cannot forward routing preferences.
            ValidationError: If the preference does not suit the agent's model.
        """
        if agent.fusion_tier is None and agent.auto_tier is None:
            return
        capabilities = self._capabilities
        if capabilities is None:
            return
        if not capabilities.native_routing_preferences:
            raise ExecutionError(
                f"Agent '{agent.name}' sets a Copilot routing preference "
                f"(fusion_tier/auto_tier) but provider '{self._provider_label}' cannot "
                f"honor it (capabilities.native_routing_preferences=False).",
                agent_name=agent.name,
                suggestion="Use the copilot provider or remove fusion_tier/auto_tier.",
            )
        try:
            check_preference_compatibility(
                model=agent.model or self._routing_default_model(),
                fusion_tier=agent.fusion_tier,
                auto_tier=agent.auto_tier,
                subject=f"Agent '{agent.name}'",
            )
        except RoutingPreferenceError as exc:
            raise ValidationError(
                str(exc),
                suggestion=(
                    "Use fusion_tier with model 'fusion' and auto_tier with model 'auto', "
                    "or remove the routing preference."
                ),
            ) from exc

    def _reject_unsupported_session_key(self, agent: AgentDef) -> None:
        """Refuse ``session_key`` on a provider that cannot continue a session.

        Mirrors the ``capabilities.session_continuity`` check in
        :func:`conductor.config.validator.validate_workflow_config`.
        ``conductor validate`` already rejects the combination, but
        ``conductor run`` never invokes the static validator — so without
        this the declaration holds in one command and is silently
        contradicted in the other, with every execution starting the fresh
        session the key was written to avoid. Nothing downstream notices: the
        agent still answers, just without the context of the pass before.

        A provider with no ``CAPABILITIES`` is left alone, for the reason
        given in :meth:`_reject_unsupported_skills`.

        Args:
            agent: The agent whose ``session_key`` is being checked. Agents
                that declare none return immediately.

        Raises:
            ExecutionError: If the provider declares
                ``capabilities.session_continuity=False``.
        """
        if agent.session_key is None:
            return
        capabilities = self._capabilities
        if capabilities is None or capabilities.session_continuity:
            return
        raise ExecutionError(
            f"Agent '{agent.name}' declares session_key={agent.session_key!r} but "
            f"provider '{self._provider_label}' does not support session "
            f"continuity (capabilities.session_continuity=False), so every "
            f"execution would start a fresh session.",
            agent_name=agent.name,
            suggestion=(
                "Remove the session_key, or override the agent to a provider that "
                "continues sessions (claude-agent-sdk). 'conductor validate' "
                "reports this before a run starts."
            ),
        )

    def _reject_unsupported_settings_dir(self, agent: AgentDef) -> None:
        """Refuse ``settings_dir`` on a provider that cannot apply it.

        Mirrors the ``capabilities.settings_dir`` check in
        :func:`conductor.config.validator.validate_workflow_config`.
        ``conductor validate`` already rejects the combination, but
        ``conductor run`` never invokes the static validator — and the
        engine renders, absolutizes and existence-checks the directory for
        *every* provider, so an author sees the field processed and then
        handed to a provider that never reads it. The agent answers from
        whatever conventions its cwd happened to supply and the run exits 0,
        which is the silent-wrong-answer case the capability exists to stop.

        A provider with no ``CAPABILITIES`` is left alone, for the reason
        given in :meth:`_reject_unsupported_skills`.

        Args:
            agent: The agent whose ``settings_dir`` is being checked. Agents
                that declare none return immediately.

        Raises:
            ExecutionError: If the provider declares
                ``capabilities.settings_dir=False``.
        """
        if agent.settings_dir is None:
            return
        capabilities = self._capabilities
        if capabilities is None or capabilities.settings_dir:
            return
        raise ExecutionError(
            f"Agent '{agent.name}' sets settings_dir={agent.settings_dir!r} but "
            f"provider '{self._provider_label}' does not apply it "
            f"(capabilities.settings_dir=False), so the agent would load "
            f"whatever conventions its working directory supplies instead.",
            agent_name=agent.name,
            suggestion=(
                "Use working_dir, or override the agent to a provider that "
                "applies it (claude-agent-sdk). 'conductor validate' reports "
                "this before a run starts."
            ),
        )
