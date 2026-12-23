"""Cross-field validators for workflow configuration.

This module provides additional validation beyond Pydantic schema validation,
including semantic checks for agent references, input dependencies, and
tool references.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, NotRequired, TypedDict, TypeGuard

import jinja2
from jinja2 import Environment, meta, nodes

from conductor.config.schema import (
    AgentDef,
    DecisionBooleanQuestion,
    DecisionChoiceQuestion,
    DecisionStepDef,
    ExecutableStepBase,
    HumanGateStepDef,
    MCPStepDef,
    QuestionsStepDef,
    RoutableStepBase,
    ScriptStepDef,
    StepSecretRef,
    TerminateStepDef,
    WorkflowStepDef,
    gate_timeout_is_literal_enabled,
    on_failure_errors,
)
from conductor.exceptions import ConfigurationError
from conductor.plugins.errors import PluginError, PluginSourceUnavailableError
from conductor.plugins.manifest import PluginFlavor
from conductor.plugins.registry import describe_dropped_components, resolve_plugins
from conductor.providers.capabilities import (
    ProviderCapabilities,
    generation_reset_supported,
    get_capabilities,
    requires_plugin_root_for_skills,
    uses_native_skills,
)
from conductor.providers.copilot_routing import (
    COPILOT_FALLBACK_MODEL,
    RoutingPreferenceError,
    accepts_routing_tier,
    check_preference_compatibility,
    is_auto_model,
    is_fusion_model,
)
from conductor.providers.resolution import (
    effective_mcp_consumer_providers,
    format_claude_agent_sdk_remote_env_error,
    format_remote_mcp_stdio_only_error,
    iter_provider_backed_agents,
    provider_type_for_agent,
)
from conductor.skills import (
    BYTES_PER_TOKEN_ESTIMATE,
    SkillError,
    SkillPluginError,
    is_path_entry,
    load_skill_content,
    resolve_effective_skills,
    resolve_skill_plugin,
)
from conductor.templating import is_jinja_template

if TYPE_CHECKING:
    from collections.abc import Iterable

    from conductor.bundle.oci_source import OciWorkflowFiles
    from conductor.config.environment import ResolvedEnvironment
    from conductor.config.schema import ProviderName, RuntimeConfig, StepDef, WorkflowConfig
    from conductor.engine.run_manifest import RunPreflight
    from conductor.plugins.registry import ResolvedPlugin
    from conductor.skills import ResolvedSkill


class _EnvironmentValidationContext(TypedDict):
    refs_found: bool
    environments: dict[str, ResolvedEnvironment | None] | None
    explicit: bool
    root_workflow_dir: Path | None
    warned_no_environments: bool
    warned_no_secret_environments: bool
    preflights: NotRequired[dict[str, RunPreflight]]
    continuation_root: NotRequired[bool]
    packed_configs: NotRequired[dict[tuple[str, str], WorkflowConfig]]
    packed_warnings: NotRequired[dict[tuple[str, str, int, frozenset[str]], list[str]]]
    external_visits: NotRequired[int]


# Shared Jinja2 environment used purely for AST parsing of template strings.
# We never render with this env; we only ask it to produce an AST so we can
# walk Getattr chains and find undeclared variables. Using Jinja2's own parser
# (rather than regex) gives us scope-aware tracking — `{% for x in y %}`,
# `{% set x = ... %}`, macro params — and string-literal awareness for free.
#
# `meta.find_undeclared_variables` runs Jinja2's compiler over the AST, which
# fails on unknown filters/tests (e.g. conductor's `| json` filter is registered
# at render time on a different env). We don't want validation to choke on that,
# so we install tolerant `filters`/`tests` mappings that pretend every name is
# defined and return identity. Render-time validation will surface real errors.


def _identity_filter(value: object, *_args: object, **_kwargs: object) -> object:
    return value


class _TolerantNameMap(dict):
    """A dict that pretends every key exists, returning an identity function.

    Used for Jinja2 ``Environment.filters`` / ``Environment.tests`` during
    validation so that workflow-specific filters (registered only at render
    time) don't cause the AST walk to raise ``TemplateAssertionError``.
    """

    def __contains__(self, key: object) -> bool:
        return True

    def __getitem__(self, key: str) -> object:
        try:
            return dict.__getitem__(self, key)
        except KeyError:
            return _identity_filter

    def get(self, key: str, default: object = None) -> object:
        return dict.get(self, key, _identity_filter)


_JINJA_ENV = Environment(autoescape=False)
_JINJA_ENV.filters = _TolerantNameMap(_JINJA_ENV.filters)
_JINJA_ENV.tests = _TolerantNameMap(_JINJA_ENV.tests)

_BUILTIN_NAMES = frozenset({"workflow", "context", "item", "_index", "_key", "loop"})

# Attribute names that mark a Getattr chain as an "output reference":
#   agent.output.field, group.outputs.member, group.errors.member
_OUTPUT_ATTRS = frozenset({"output", "outputs", "errors"})

# Attribute names that look like fields on an output but are actually built-in
# dict methods. We avoid emitting field-precision warnings for these because
# templates like ``{% for k, v in a.output.items() %}`` are valid uses of the
# whole output object — even though ``items`` lexically resembles a field.
# Note: the Call-vs-Getattr filter handles the common method-call case more
# precisely; this set is a belt-and-suspenders fallback for code paths that
# reference these names without calling them (e.g., assigning the method to a
# variable, which is rare in practice).
_DICT_METHOD_NAMES = frozenset({"items", "keys", "values", "get"})

# Fields of the failure namespace (``<agent>.error.<field>``).
_ERROR_FIELDS = frozenset({"kind", "message"})

# DFS path cap: larger workflows may get partial coverage analysis
_MAX_ENUMERATED_PATHS = 100

# Pattern for input references:
# - agent.output[.field[.subfield...]]
# - parallel_group.outputs|errors[.agent[.field]]  (parallel depth unchanged)
# - workflow.input.param
# - agent.field[.subfield...]  (shorthand; excludes workflow.*)
# - agent.error[.kind|.message]  (failure namespace of an ``on_failure`` source;
#   for any other agent it keeps its shorthand meaning, agent.output.error[...])
# All with optional ? suffix
INPUT_REF_PATTERN = re.compile(
    r"^(?:"
    r"(?P<agent>[a-zA-Z_][a-zA-Z0-9_]*)\.output(?:\.(?P<field>[a-zA-Z_][a-zA-Z0-9_]*)(?:\.[a-zA-Z_][a-zA-Z0-9_]*)*)?|"
    r"(?P<parallel>[a-zA-Z_][a-zA-Z0-9_]*)\.(?P<pg_kind>outputs|errors)(?:\.(?P<pg_agent>[a-zA-Z_][a-zA-Z0-9_]*)(?:\.(?P<pg_field>[a-zA-Z_][a-zA-Z0-9_]*))?)?|"
    r"workflow\.input\.(?P<input>[a-zA-Z_][a-zA-Z0-9_]*)|"
    r"(?!workflow\b)(?P<err_agent>[a-zA-Z_][a-zA-Z0-9_]*)\.error(?:\.(?P<err_field>kind|message))?(?=\??$)|"
    r"(?!workflow\b)(?![a-zA-Z_][a-zA-Z0-9_]*\.(?:outputs|errors)(?:\.|$))"
    r"(?P<shorthand>[a-zA-Z_][a-zA-Z0-9_]*)\.(?P<sh_field>[a-zA-Z_][a-zA-Z0-9_]*)(?:\.[a-zA-Z_][a-zA-Z0-9_]*)*"
    r")(?P<optional>\?)?$"
)


class _InputRef(NamedTuple):
    """One input declaration resolved against the workflow's ``on_failure`` sources.

    Attributes:
        agent: Root of an agent-output reference, or ``None``.
        field: First-level output field (``None`` for the whole output).
        error_agent: Root of an error-namespace reference, or ``None``.
        error_field: ``kind``/``message`` projection (``None`` for the whole error).
    """

    agent: str | None
    field: str | None
    error_agent: str | None
    error_field: str | None


def _resolve_input_ref(match: re.Match[str], error_sources: frozenset[str]) -> _InputRef:
    """Resolve an ``INPUT_REF_PATTERN`` match into its output or error namespace.

    ``a.error`` names the failure namespace only for agents that declare
    ``on_failure``; for every other agent it keeps its existing shorthand
    meaning, ``a.output.error``.
    """
    err_agent = match.group("err_agent")
    if err_agent is not None:
        if err_agent in error_sources:
            return _InputRef(None, None, err_agent, match.group("err_field"))
        return _InputRef(err_agent, "error", None, None)
    if match.group("agent"):
        return _InputRef(match.group("agent"), match.group("field"), None, None)
    if match.group("shorthand"):
        return _InputRef(match.group("shorthand"), match.group("sh_field"), None, None)
    return _InputRef(None, None, None, None)


@dataclass(frozen=True)
class _DeferredPluginCheck:
    """A plugin check that could not run without network access.

    Distinct from the cached-failure ``str`` in the same slot, because
    the two mean opposite things: a ``str`` is "this workflow is wrong",
    this is "this machine has not fetched yet, and the run will".
    """

    reason: str


def _resolve_declared_sources(
    config: WorkflowConfig, base_dir: Path | None
) -> tuple[dict[str, Any], list[str], list[str], set[str]]:
    """Resolve ``runtime.plugin_sources`` from cache, never over the network.

    ``conductor validate`` must not clone. A git source that has never
    been fetched on this machine is therefore reported as a *warning*
    naming ``conductor plugin fetch``: the workflow is not wrong, the
    machine simply has not fetched yet, and ``conductor run`` heals it
    automatically.

    A source that is *itself* wrong — a path that does not exist, a
    ``path:`` that escapes the checkout, a catalog that will not parse —
    is an **error**. No amount of fetching fixes it, and reporting it as
    a warning blamed the network for the author's typo and then
    prescribed a command that fails on the same input.

    Sources are resolved **one at a time**. Resolving them as a batch
    meant a single unfetched source discarded the whole table, so every
    other declared source — including a local directory sitting on disk —
    was reported as "has not been acquired". That also emptied the table
    for the per-agent checks, silently skipping the MCP-clash and
    dropped-component reporting this feature exists to provide.

    A source that is declared but never referenced is dead config and is
    reported too — it is the kind of thing that survives a refactor and
    then quietly pins a repository nobody reads any more.

    Returns:
        ``(marketplaces, warnings, errors, declared_names, unusable)``.
        The marketplace table holds every source that resolved.
        ``declared_names`` covers every source the workflow declared but
        that is not in the table, so a reference to one is told it was
        declared-but-unavailable rather than the false "neither declared
        nor installed". ``unusable`` is the subset that is broken rather
        than merely unfetched, so the caller can suppress a second,
        misleading "run conductor plugin fetch" line for it.
    """
    declared = config.workflow.runtime.plugin_sources
    if not declared:
        return {}, [], [], set()

    from conductor.plugins.errors import PluginError, PluginFetchError
    from conductor.plugins.resolution import marketplaces_from, resolve_plugin_sources

    warnings: list[str] = []
    errors: list[str] = []
    deferred: set[str] = set()
    unusable: set[str] = set()
    marketplaces: dict[str, Any] = {}

    referenced = _referenced_marketplaces(config)
    for name in sorted(set(declared) - referenced):
        warnings.append(
            f"Plugin source {name!r} is declared in 'runtime.plugin_sources' but no "
            f"'plugins:' entry references it. Reference it as '<plugin>@{name}', or "
            "remove the source."
        )

    for name, entry in declared.items():
        try:
            resolved = resolve_plugin_sources(
                {name: entry},
                base_dir=base_dir,
                allow_network=False,
                on_warning=warnings.append,
            )
        except PluginFetchError as exc:
            deferred.add(name)
            warnings.append(
                f"Plugin source {name!r} has not been fetched on this machine: {exc} "
                "('conductor validate' never fetches; 'conductor run' will.)"
            )
        except (PluginError, OSError) as exc:
            # OSError is caught alongside: resolution stats the filesystem
            # (``find_manifest``, ``is_plugin_root``), so an unreadable
            # checkout would otherwise escape as a bare traceback.
            unusable.add(name)
            errors.append(f"Plugin source {name!r} is unusable: {exc}")
        else:
            marketplaces.update(marketplaces_from(resolved))
            for source_name, source in resolved.items():
                if not source.marketplace.plugins:
                    warnings.append(
                        f"Plugin source {source_name!r} resolved to a marketplace "
                        f"listing no usable plugins ({source.source.describe()})."
                    )
    return marketplaces, warnings, errors, deferred | unusable


def _referenced_marketplaces(config: WorkflowConfig) -> set[str]:
    """Collect every marketplace named after an ``@`` in a plugins entry.

    Covers the workflow default and every agent's own list, including
    for_each inline agents, so a source used by exactly one agent is not
    reported as dead.
    """
    from conductor.config.schema import _split_marketplace
    from conductor.skills import is_path_entry

    def _names(entries: Any) -> set[str]:
        found: set[str] = set()
        for entry in entries or []:
            if is_path_entry(entry.name):
                continue
            _, marketplace = _split_marketplace(entry.name)
            if marketplace:
                found.add(marketplace)
        return found

    referenced = _names(config.workflow.runtime.plugins)
    for agent in config.agents:
        if _is_llm_agent(agent):
            referenced |= _names(agent.plugins)
    for group in config.for_each:
        if _is_llm_agent(group.agent):
            referenced |= _names(group.agent.plugins)
    return referenced


def validate_workflow_config(
    config: WorkflowConfig,
    workflow_path: Path | None = None,
    *,
    _visited_subworkflows: frozenset[tuple[int, int] | tuple[str, str]] | None = None,
    _subworkflow_depth: int = 0,
    _environment_context: _EnvironmentValidationContext | None = None,
    _root_runtime: RuntimeConfig | None = None,
    oci_files: OciWorkflowFiles | None = None,
    _oci_provider: ProviderName | None = None,
    _inherited_oci_marketplaces: frozenset[str] = frozenset(),
) -> list[str]:
    """Perform comprehensive validation of a workflow configuration.

    This function performs semantic validation beyond what Pydantic can check,
    including cross-field references, consistency checks, and Jinja2 template
    reference validation.

    Args:
        config: The WorkflowConfig to validate.
        workflow_path: Optional path to the workflow file (for !file resolution).
        _visited_subworkflows: Internal — set of canonical (st_dev, st_ino)
            tuples for sub-workflow files already on the validation stack,
            used for cycle detection in recursive sub-workflow validation.
            External callers should leave this as ``None``.
        _subworkflow_depth: Internal — current recursion depth for
            sub-workflow validation. External callers should leave this as 0.
        _environment_context: Internal shared cache for lazy environment
            discovery across recursive sub-workflow validation.
        _root_runtime: Internal — the root workflow's runtime. Sub-workflows
            share the root's provider instances, so provider settings and the
            default model are checked against it. External callers should
            leave this as ``None``.

    Returns:
        A list of warning messages (non-fatal issues).

    Raises:
        ConfigurationError: If any validation errors are found.
    """
    errors: list[str] = []
    warnings: list[str] = []
    if _root_runtime is None:
        _root_runtime = config.workflow.runtime
    own_sources = frozenset(config.workflow.runtime.plugin_sources)
    if oci_files is not None:
        workflow_path = workflow_path if workflow_path is not None else oci_files.entrypoint
        _oci_provider = _oci_provider or config.workflow.runtime.provider.name
        oci_marketplaces = _inherited_oci_marketplaces | own_sources
    else:
        oci_marketplaces = _inherited_oci_marketplaces - own_sources
    if _environment_context is None:
        _environment_context = {
            "refs_found": False,
            "environments": None,
            "explicit": False,
            "root_workflow_dir": workflow_path.parent if workflow_path is not None else None,
            "warned_no_environments": False,
            "warned_no_secret_environments": False,
        }

    if _subworkflow_depth == 0 and config.uses_continuation:
        # Children validated below inherit the root's local-only restriction.
        _environment_context["continuation_root"] = True

    if _environment_context["explicit"] and _subworkflow_depth == 0:
        preflights = _environment_context.setdefault("preflights", {})
        for name, preflight in preflights.items():
            environment = (_environment_context["environments"] or {}).get(name)
            if (
                environment is None
                or workflow_path is None
                or preflight.path
                != Path(os.path.abspath(os.path.normpath(workflow_path.expanduser())))
            ):
                raise ConfigurationError("Run preflight does not match the validation root.")
            preflight.require_matches(config, workflow_path, environment)

    profile_errors, profile_warnings = _validate_profile_references(
        config,
        _environment_context,
    )
    errors.extend(profile_errors)
    warnings.extend(profile_warnings)

    docker_errors, docker_warnings = _validate_docker_profiles(
        config,
        _environment_context,
        _root_runtime,
    )
    errors.extend(docker_errors)
    warnings.extend(docker_warnings)

    if _subworkflow_depth and config.workflow.workspace is not None:
        errors.append(
            "Sub-workflow declares workflow.workspace; workspace policy is inherited "
            "from the root workflow and cannot be overridden."
        )
    else:
        workspace_errors, workspace_warnings = _validate_workspace_policy(
            config, _environment_context, workflow_path, oci_files=oci_files
        )
        errors.extend(workspace_errors)
        warnings.extend(workspace_warnings)

    if _has_secret_references(config):
        secret_errors, secret_warnings = _validate_secret_references(
            config,
            _environment_context,
        )
        errors.extend(secret_errors)
        warnings.extend(secret_warnings)

    # Build index of all addressable node names
    agent_names = {agent.name for agent in config.agents}
    parallel_names = {pg.name for pg in config.parallel}
    for_each_names = {fe.name for fe in config.for_each}
    all_names = agent_names | parallel_names | for_each_names

    # Validate entry_point exists (already done by Pydantic, but good to have explicit)
    if config.workflow.entry_point not in all_names:
        errors.append(
            f"entry_point '{config.workflow.entry_point}' not found in agents or parallel groups. "
            f"Available: {', '.join(sorted(all_names))}"
        )

    # on_failure targets and placement; the engine enforces the same rules in
    # run() and resume().
    errors.extend(on_failure_errors(config))
    error_sources = frozenset(config.failure_routes)

    # Validate each agent
    for agent in config.agents:
        # Validate route targets - allow routing to agents and parallel groups
        agent_routes = agent.routes if isinstance(agent, RoutableStepBase) else []
        agent_errors = _validate_agent_routes(agent.name, agent_routes, all_names)
        errors.extend(agent_errors)

        # Validate human_gate has options
        if isinstance(agent, HumanGateStepDef):
            if not agent.options:
                errors.append(f"Agent '{agent.name}' is a human_gate but has no options defined")
            else:
                # Validate gate option routes - allow routing to agents and parallel groups
                for i, option in enumerate(agent.options):
                    if option.route != "$end" and option.route not in all_names:
                        errors.append(
                            f"Agent '{agent.name}' gate option {i} ('{option.label}') "
                            f"routes to unknown agent or parallel group '{option.route}'"
                        )

        if isinstance(agent, QuestionsStepDef) and agent.timeout is not None:
            timeout_errors, timeout_warnings = _validate_questions_timeout(agent)
            errors.extend(timeout_errors)
            warnings.extend(timeout_warnings)

        # Validate the questions abort route. It is a real graph edge taken
        # only after the human has worked through the node, so an unknown
        # target must not wait until then to surface.
        if (
            isinstance(agent, QuestionsStepDef)
            and agent.abort_route is not None
            and agent.abort_route != "$end"
            and agent.abort_route not in all_names
        ):
            errors.append(
                f"Agent '{agent.name}' abort_route targets unknown agent or "
                f"parallel group '{agent.abort_route}'"
            )

        # Validate input references
        input_errors, input_warnings = _validate_input_references(
            agent.name,
            agent.input,
            agent_names,
            parallel_names,
            set(config.workflow.input.keys()),
            for_each_names,
            error_sources,
        )
        errors.extend(input_errors)
        warnings.extend(input_warnings)

        # Validate tool references (skip for script, set, and wait agents — they don't use tools)
        agent_tools = getattr(agent, "tools", None)
        if agent_tools and agent.type not in ("script", "set", "wait"):
            tool_errors = _validate_tool_references(agent.name, agent_tools, set(config.tools))
            errors.extend(tool_errors)

        # Warn when an LLM agent has system_prompt but no (non-empty) prompt.
        # Omitting `prompt:` leaves the user-authored task prompt empty, which
        # almost always means dynamic, must-execute content belongs in `prompt:`
        # alongside the persona/methodology in `system_prompt:`.
        if _is_llm_agent(agent) and agent.system_prompt and not agent.prompt.strip():
            warnings.append(
                f"Agent '{agent.name}' defines `system_prompt` but no `prompt` "
                "(or only whitespace). "
                "The user-authored task prompt is empty, which almost always "
                "indicates a latent authoring mistake. Move "
                "the dynamic, must-execute content (input references, instructions) "
                "into a `prompt:` block; keep the persona and static methodology "
                "in `system_prompt:`."
            )

    # Validate parallel groups
    if config.parallel:
        parallel_errors = _validate_parallel_groups(config)
        errors.extend(parallel_errors)

    # Validate for_each groups: reject step types that can't be used inline
    for for_each_group in config.for_each:
        inline_agent = for_each_group.agent
        if inline_agent.type == "script":
            errors.append(
                f"For-each group '{for_each_group.name}' uses a script step as its "
                "inline agent. Script steps cannot be used in for_each groups."
            )
        if inline_agent.type == "wait":
            errors.append(
                f"For-each group '{for_each_group.name}' uses a wait step as its "
                "inline agent. Wait steps cannot be used in for_each groups."
            )
        if inline_agent.type == "terminate":
            errors.append(
                f"For-each group '{for_each_group.name}' uses a terminate step as its "
                "inline agent. Terminate steps cannot run inside a for_each iteration; "
                "route to a terminate step from the for_each group's routes instead."
            )
        if inline_agent.type == "questions":
            errors.append(
                f"For-each group '{for_each_group.name}' uses a questions step as its "
                "inline agent. Concurrent iterations would compete for one terminal and "
                "one dashboard prompt slot; route to a questions step from the for_each "
                "group's routes instead."
            )
        if isinstance(inline_agent, HumanGateStepDef):
            errors.append(
                f"For-each group '{for_each_group.name}' uses a human gate as its "
                "inline agent. Concurrent iterations would compete for one interactive "
                "gate channel; route to a human gate from the for_each group's routes "
                "instead."
            )

    # Validate sub-workflow references (local paths and registry refs).
    # Skipped when workflow_path is not provided — relative paths cannot be
    # resolved without knowing the file's location.
    if workflow_path is not None:
        if (
            oci_files is not None
            and oci_files.source.composition is not None
            and _subworkflow_depth == 0
        ):
            from conductor.engine.bundle_prep import packed_workflows
            from conductor.engine.run_manifest import compile_run_manifest

            packed = tuple(
                packed_workflows(config, workflow_path, oci_files, effective_provider=_oci_provider)
            )
            _environment_context["packed_configs"] = {
                (files.source.identity.pinned_ref, files.owner(path)): node
                for node, path, files in packed
            }
            for environment in (_environment_context["environments"] or {}).values():
                if environment is None:
                    continue
                try:
                    for node, path, files in packed:
                        compile_run_manifest(
                            node,
                            workflow_path=path,
                            environment=environment,
                            root_provider_settings=config.workflow.runtime.provider,
                            oci_files=files,
                            _oci_root_workspace=config.workflow.workspace,
                        )
                except ConfigurationError as exc:
                    errors.append(str(exc))
            _environment_context["packed_warnings"] = {}
            _environment_context["external_visits"] = 0
            _visited_subworkflows = frozenset(
                {(oci_files.source.identity.pinned_ref, oci_files.owner(workflow_path))}
            )
        sub_errors, sub_warnings = _validate_subworkflow_refs(
            config,
            workflow_path,
            _visited=_visited_subworkflows,
            _depth=_subworkflow_depth,
            _environment_context=_environment_context,
            _root_runtime=_root_runtime,
            oci_files=oci_files,
            _oci_provider=_oci_provider,
            _oci_marketplaces=oci_marketplaces,
        )
        errors.extend(sub_errors)
        warnings.extend(sub_warnings)

    # Validate workflow output references
    output_errors = _validate_output_references(
        config.output,
        agent_names | parallel_names | for_each_names,
        set(config.workflow.input.keys()),
    )
    errors.extend(output_errors)

    # Check output templates against conditional execution paths (warnings only)
    warnings.extend(_validate_output_path_coverage(config))

    # Validate Jinja2 template references across all agents
    tmpl_errors, tmpl_warnings = _validate_template_references(config, workflow_path)
    errors.extend(tmpl_errors)
    warnings.extend(tmpl_warnings)

    # Decision steps run on the effective root provider (inherited by
    # sub-workflows). The engine enforces the same rule at run time.
    errors.extend(_validate_decision_steps(config, _root_runtime))

    # Continue-as-new routes: carried inputs, scope, and placement. The engine
    # enforces the scope rules again at run time.
    cont_errors, cont_warnings = _validate_continuation(
        config, _environment_context, _subworkflow_depth, _root_runtime
    )
    errors.extend(cont_errors)
    warnings.extend(cont_warnings)

    # Cross-check workflow features against each provider's declared
    # ProviderCapabilities (issue #241). Surfaces silent capability
    # mismatches at validate time rather than at runtime.
    cap_errors, cap_warnings = _validate_provider_capabilities(
        config,
        workflow_path,
        oci_files=oci_files,
        oci_provider=_oci_provider,
        unavailable_oci_marketplaces=oci_marketplaces if oci_files is None else frozenset(),
    )
    errors.extend(cap_errors)
    warnings.extend(cap_warnings)

    limit_errors, limit_warnings = _validate_model_limit_coverage(
        config, _root_runtime, is_subworkflow=_subworkflow_depth > 0
    )
    errors.extend(limit_errors)
    warnings.extend(limit_warnings)

    # Cross-check the workflow against the MCP exposure ladder (DD4, E6).
    # Unconditional: default-on exposure means every workflow is a candidate.
    errors.extend(_validate_mcp_exposure(config))

    # Static half of the ``type: mcp`` step checks. ``conductor run`` never
    # calls this validator, so the same rules (plus actual tool existence on
    # the server) are enforced again at runtime; this is early off-network
    # diagnostics for ``conductor validate`` only.
    errors.extend(_validate_mcp_steps(config))

    # Remote MCP transports consumed by stdio-only providers (Claude, OpenAI)
    # are rejected regardless of secret references — the restriction is a
    # property of the transport, not of secret delivery. Mirrors the manifest
    # compiler's server-level check.
    errors.extend(_validate_remote_mcp_provider_support(config))

    if errors:
        raise ConfigurationError(
            "Workflow configuration validation failed:\n  - " + "\n  - ".join(errors),
            suggestion="Fix the validation errors listed above and try again.",
        )

    return warnings


def _validate_agent_routes(
    agent_name: str,
    routes: list,
    valid_targets: set[str],
) -> list[str]:
    """Validate that all route targets exist.

    Args:
        agent_name: Name of the agent whose routes are being validated.
        routes: List of RouteDef objects.
        valid_targets: Set of valid target names (agents, parallel groups, and for-each groups).

    Returns:
        List of error messages.
    """
    errors: list[str] = []

    for i, route in enumerate(routes):
        if route.to not in ("$end", "$continue") and route.to not in valid_targets:
            errors.append(
                f"Agent '{agent_name}' route {i} targets unknown agent, "
                f"parallel group, or for-each group '{route.to}'. "
                f"Use '$end' to terminate, '$continue' to start a new generation, "
                f"or one of: {', '.join(sorted(valid_targets))}"
            )

    return errors


def _decision_steps(config: WorkflowConfig) -> list[DecisionStepDef]:
    """Every decision step, including for-each inline steps."""
    steps = [step for step in config.agents if isinstance(step, DecisionStepDef)]
    steps.extend(
        group.agent for group in config.for_each if isinstance(group.agent, DecisionStepDef)
    )
    return steps


def _validate_decision_steps(config: WorkflowConfig, root_runtime: RuntimeConfig) -> list[str]:
    """Require a Copilot root provider without custom routing for decision steps.

    Decision steps always run on the root workflow's provider, which
    sub-workflows inherit, so the check uses ``root_runtime`` rather than this
    workflow's own runtime. Per-agent ``provider:`` overrides are unaffected.

    Args:
        config: The workflow configuration.
        root_runtime: The root workflow's runtime.

    Returns:
        Error messages.
    """
    steps = _decision_steps(config)
    if not steps:
        return []
    names = ", ".join(f"'{step.name}'" for step in steps)
    settings = root_runtime.provider
    if settings.name != "copilot":
        return [
            f"Decision step(s) {names} require the root workflow's provider to be 'copilot' "
            f"(it is '{settings.name}'). Decision models are a Copilot runtime feature; "
            "agents can still use other providers through 'provider:'."
        ]
    if settings.has_custom_routing():
        return [
            f"Decision step(s) {names} cannot run with custom BYOK routing on the root "
            "Copilot provider: the sessionless decisions API cannot use the configured "
            "endpoint, so context would bypass it."
        ]
    return []


def _validate_continuation(
    config: WorkflowConfig,
    environment_context: _EnvironmentValidationContext | None,
    subworkflow_depth: int,
    root_runtime: RuntimeConfig | None = None,
) -> tuple[list[str], list[str]]:
    """Validate ``$continue`` routes and the scope that may use them.

    Carried names must be declared inputs when the workflow declares any, and
    carry templates may only reference known steps and declared inputs. A
    sub-workflow may never continue, and a continuing root may not retain
    workspaces or place steps on Docker/ACA. Continuation is not a final-output
    path, so it never contributes to output-coverage analysis.

    Args:
        config: The workflow configuration.
        environment_context: Shared environment-discovery context of the root.
        subworkflow_depth: Recursion depth (0 for the root).

    Returns:
        Tuple of (error messages, warning messages).
    """
    errors: list[str] = []
    warnings: list[str] = []
    routes = config.continuation_routes
    if subworkflow_depth and routes:
        sources = ", ".join(sorted({source for source, _ in routes}))
        errors.append(
            f"Sub-workflow routes to '$continue' from {sources}; continue-as-new is "
            "supported only in the root workflow"
        )
        return errors, warnings
    if subworkflow_depth and environment_context is not None:
        if environment_context.get("continuation_root"):
            errors.extend(
                _continuation_placement_errors(
                    config, environment_context, child=True, root_runtime=root_runtime
                )
            )
        return errors, warnings
    if not routes:
        return errors, warnings

    declared = config.workflow.input
    all_names = (
        {a.name for a in config.agents}
        | {p.name for p in config.parallel}
        | {f.name for f in config.for_each}
    )
    for source, route in routes:
        for key, value in (route.with_ or {}).items():
            label = f"'{source}' route to '$continue' carried input '{key}'"
            if declared and key not in declared:
                errors.append(
                    f"{label} is not a declared workflow input. "
                    f"Declared: {', '.join(sorted(declared)) or '(none)'}"
                )
            for location, template in _collect_argument_strings(label, {key: value}):
                refs = _extract_template_refs(template)
                for ref in sorted(refs.agent_output_fields) + sorted(refs.group_error_refs):
                    if ref not in all_names:
                        errors.append(f"{location} references unknown agent '{ref}'")
                for name in sorted(refs.workflow_inputs):
                    if declared and name not in declared:
                        errors.append(f"{location} references undeclared input '{name}'")
    errors.extend(
        _continuation_placement_errors(
            config, environment_context, child=False, root_runtime=root_runtime
        )
    )
    return errors, warnings


def _continuation_placement_errors(
    config: WorkflowConfig,
    environment_context: _EnvironmentValidationContext | None,
    *,
    child: bool,
    root_runtime: RuntimeConfig | None = None,
) -> list[str]:
    """Report retained workspaces and non-local placements in a continuing run."""
    prefix = "Sub-workflow of a continuing workflow" if child else "Workflow routes to '$continue'"
    errors: list[str] = []
    if not child and config.workflow.workspace is not None:
        errors.append(
            f"{prefix} but declares workflow.workspace; retained workspaces cannot be combined "
            "with continue-as-new"
        )
    environments = (environment_context or {}).get("environments") or {}
    workflow_profile = (
        config.workflow.defaults.execution.profile
        if config.workflow.defaults.execution is not None
        else None
    )
    for environment_name in sorted(environments):
        environment = environments[environment_name]
        if environment is None:
            continue
        for key, step in _executable_steps(config):
            step_profile = step.execution.profile if step.execution is not None else None
            profile_name = step_profile or workflow_profile or environment.document.default
            if profile_name is None:
                continue
            definition = environment.document.profiles.get(profile_name)
            if definition is not None and definition.backend != "local":
                errors.append(
                    f"{prefix} but step '{key}' resolves to the '{definition.backend}' "
                    f"backend in environment '{environment_name}'; continue-as-new requires "
                    "ordinary local execution"
                )
    settings = config.workflow.runtime.provider
    for agent in iter_provider_backed_agents(config):
        provider = provider_type_for_agent(agent, settings.name)
        if not generation_reset_supported(provider, settings):
            provider_label = (
                "the remote 'aca' provider" if provider == "aca" else f"provider '{provider}'"
            )
            errors.append(
                f"{prefix} but agent '{agent.name}' uses {provider_label}, which cannot "
                "reset its sessions for a new generation; "
                "continue-as-new requires ordinary local execution"
            )
    decision_steps = _decision_steps(config)
    root_settings = (root_runtime or config.workflow.runtime).provider
    if decision_steps and not generation_reset_supported(root_settings.name, root_settings):
        names = ", ".join(f"'{step.name}'" for step in decision_steps)
        errors.append(
            f"{prefix} but decision step(s) {names} use the root provider "
            f"'{root_settings.name}', which cannot reset its sessions for a new generation; "
            "continue-as-new requires ordinary local execution"
        )
    return errors


def _validate_input_references(
    agent_name: str,
    inputs: list[str],
    agent_names: set[str],
    parallel_names: set[str],
    workflow_inputs: set[str],
    for_each_names: set[str] | None = None,
    error_sources: frozenset[str] = frozenset(),
) -> tuple[list[str], list[str]]:
    """Validate input reference formats and targets.

    Args:
        agent_name: Name of the agent whose inputs are being validated.
        inputs: List of input reference strings.
        agent_names: Set of valid agent names.
        parallel_names: Set of valid parallel group names.
        workflow_inputs: Set of valid workflow input parameter names.
        for_each_names: Set of valid for-each group names.
        error_sources: Agents declaring ``on_failure``, whose ``.error``
            references name the failure namespace.

    Returns:
        Tuple of (error messages, warning messages).
    """
    errors: list[str] = []
    warnings: list[str] = []
    group_names = parallel_names | (for_each_names or set())

    for input_ref in inputs:
        match = INPUT_REF_PATTERN.match(input_ref)

        if not match:
            errors.append(
                f"Agent '{agent_name}' has invalid input reference '{input_ref}'. "
                "Expected formats: 'agent_name.output', "
                "'agent_name.output.field[.subfield...]', "
                "'agent_name.field[.subfield...]' (shorthand), "
                "'parallel_group.outputs[.agent_name[.field]]', "
                "'parallel_group.errors[.agent_name]', "
                "'agent_name.error[.kind|.message]' (agents with on_failure), "
                "or 'workflow.input.param_name' (append '?' for optional)"
            )
            continue

        resolved = _resolve_input_ref(match, error_sources)
        if (
            match.group("shorthand") in error_sources
            and match.group("sh_field") == "error"
            and resolved.agent is not None
        ):
            errors.append(
                f"Agent '{agent_name}' has invalid input reference '{input_ref}': "
                f"'{resolved.agent}.error' exposes only 'kind' and 'message'. "
                f"Use '{resolved.agent}.output.error...' to read an output field named 'error'"
            )
            continue

        # Check if referencing another agent's output (or failure)
        ref_agent = resolved.agent or resolved.error_agent
        if ref_agent and ref_agent not in agent_names:
            is_optional = match.group("optional") == "?"
            if is_optional:
                warnings.append(
                    f"Agent '{agent_name}' has optional reference to unknown agent '{ref_agent}'"
                )
            else:
                errors.append(
                    f"Agent '{agent_name}' references unknown agent '{ref_agent}' in input"
                )

        # Check if referencing parallel/for-each group output
        ref_parallel = match.group("parallel")
        if ref_parallel and ref_parallel not in group_names:
            is_optional = match.group("optional") == "?"
            if is_optional:
                warnings.append(
                    f"Agent '{agent_name}' has optional reference to "
                    f"unknown parallel group '{ref_parallel}'"
                )
            else:
                errors.append(
                    f"Agent '{agent_name}' references unknown parallel group "
                    f"'{ref_parallel}' in input"
                )
        # Note: We cannot validate the specific agent within the parallel group here
        # as that would require knowing which agents are in which parallel groups
        # That validation happens in _validate_parallel_groups

        # Check if referencing workflow input
        workflow_input = match.group("input")
        if workflow_input and workflow_input not in workflow_inputs:
            is_optional = match.group("optional") == "?"
            if is_optional:
                warnings.append(
                    f"Agent '{agent_name}' has optional reference to unknown "
                    f"workflow input '{workflow_input}'"
                )
            else:
                errors.append(
                    f"Agent '{agent_name}' references unknown workflow input "
                    f"'{workflow_input}'. Available: {', '.join(sorted(workflow_inputs))}"
                )

    return errors, warnings


def _validate_tool_references(
    agent_name: str,
    agent_tools: list[str],
    workflow_tools: set[str],
) -> list[str]:
    """Validate that agent tools are defined at workflow level.

    Args:
        agent_name: Name of the agent whose tools are being validated.
        agent_tools: List of tool names the agent wants to use.
        workflow_tools: Set of tools defined at workflow level.

    Returns:
        List of error messages.
    """
    errors: list[str] = []

    for tool in agent_tools:
        if tool not in workflow_tools:
            errors.append(
                f"Agent '{agent_name}' references unknown tool '{tool}'. "
                f"Available tools: {', '.join(sorted(workflow_tools))}"
            )

    return errors


# The reserved parameter the MCP tool generator (E7) injects into every
# generated tool's inputSchema (FR5). A workflow input of this name would be
# silently shadowed by it, so it is rejected here rather than at build time.
MCP_RESERVED_WAIT_SECONDS_INPUT = "_wait_seconds"

# MCP `2026-07-28` recommends tool names 1-128 characters drawn from
# `A-Za-z0-9_-.`. This matches every character *not* in that set.
_MCP_TOOL_NAME_DISALLOWED_CHARS = re.compile(r"[^a-z0-9_.\-]")

_MCP_TOOL_NAME_MIN_LENGTH = 1
_MCP_TOOL_NAME_MAX_LENGTH = 128


def slugify_workflow_name(name: str) -> str:
    """Slugify a workflow name into the MCP tool-name charset.

    Mirrors the tool generator's rule
    (``docs/projects/mcp-server/conductor-mcp.design.md``, API Contracts →
    Workflow tool): lowercase the name, map every character outside
    ``A-Za-z0-9_-.`` to ``_``, then additionally fold ``-`` to ``_`` so the
    result matches Conductor's own snake_case convention. Substitution
    replaces one character with one character, so the slug's length never
    exceeds the source name's length after lowercasing (Unicode lowercasing
    can itself expand a string's length, e.g. ``"İ"`` -> ``"i̇"``); see
    :func:`_validate_mcp_exposure` for how that bounds the slug's length
    check against the source name.
    """
    lowered = name.lower()
    replaced = _MCP_TOOL_NAME_DISALLOWED_CHARS.sub("_", lowered)
    return replaced.replace("-", "_")


def _validate_mcp_exposure(config: WorkflowConfig) -> list[str]:
    """Cross-check the workflow against the always-on MCP exposure ladder (DD4).

    Both checks fire regardless of whether the workflow declares an ``mcp:``
    block: default-on exposure means every workflow is a candidate for
    ``conductor mcp serve``, so a workflow that would fail at tool-generation
    time must fail here first.

    Returns:
        List of error messages.
    """
    errors: list[str] = []

    if MCP_RESERVED_WAIT_SECONDS_INPUT in config.workflow.input:
        errors.append(
            f"Workflow input '{MCP_RESERVED_WAIT_SECONDS_INPUT}' collides with "
            "the reserved parameter the MCP tool generator injects into every "
            "generated tool's schema (FR5). Rename this input."
        )

    slug = slugify_workflow_name(config.workflow.name)
    if not _MCP_TOOL_NAME_MIN_LENGTH <= len(slug) <= _MCP_TOOL_NAME_MAX_LENGTH:
        errors.append(
            f"Workflow name {config.workflow.name!r} cannot be slugified into a "
            f"legal MCP tool name ({_MCP_TOOL_NAME_MIN_LENGTH}-"
            f"{_MCP_TOOL_NAME_MAX_LENGTH} characters drawn from 'A-Za-z0-9_-.'); "
            "rename the workflow."
        )

    return errors


def _validate_mcp_steps(config: WorkflowConfig) -> list[str]:
    """Validate ``type: mcp`` step server/tool references.

    Checks that each mcp step's ``server`` is declared in
    ``workflow.runtime.mcp_servers``, that the server's ``tools`` filter
    allows the step's ``tool``, and that the server is a stdio server
    (http/sse support is not implemented yet). Inline for-each agents are
    walked explicitly since they are absent from ``config.agents``;
    parallel-group members are names into ``config.agents`` and covered by
    that list. This is the static half of the checks only — ``conductor
    run`` never calls this validator, so the engine repeats them at runtime
    (plus actual tool existence on the server).

    Returns:
        List of error messages.
    """
    errors: list[str] = []
    servers = config.workflow.runtime.mcp_servers

    from conductor.config.schema import MCPStepDef

    mcp_agents: list[tuple[MCPStepDef, str | None]] = [
        (agent, None) for agent in config.agents if isinstance(agent, MCPStepDef)
    ]
    mcp_agents.extend(
        (fe.agent, fe.name) for fe in config.for_each if isinstance(fe.agent, MCPStepDef)
    )

    for agent, for_each_group in mcp_agents:
        label = (
            f"Agent '{agent.name}'"
            if for_each_group is None
            else f"Agent '{agent.name}' in for-each group '{for_each_group}'"
        )
        server_def = servers.get(agent.server)
        if server_def is None:
            available = ", ".join(sorted(servers)) or "(none declared)"
            errors.append(
                f"{label} references unknown MCP server '{agent.server}'. "
                f"Available servers: {available}"
            )
            continue
        if "*" not in server_def.tools and agent.tool not in server_def.tools:
            errors.append(
                f"{label} uses tool '{agent.tool}' which is not allowed by "
                f"server '{agent.server}' tools filter "
                f"({', '.join(server_def.tools)}). Add the tool to the server's "
                'tools list or use ["*"] to allow all tools.'
            )
        if server_def.type != "stdio":
            errors.append(
                f"{label}: type: mcp supports stdio servers only "
                f"(got '{server_def.type}'); http/sse support is not implemented yet"
            )

        # Syntax-check every argument template explicitly. Reference
        # analysis (_extract_template_refs) deliberately swallows
        # TemplateSyntaxError (semantic validation must not hard-fail on
        # templates render-time would report), so without this pass a
        # malformed nested argument like '{{ workflow.input.foo' would pass
        # `conductor validate` and only fail at execution.
        for source_label, template_str in _collect_argument_strings(
            f"{label} arguments", agent.arguments
        ):
            try:
                _JINJA_ENV.parse(template_str)
            except jinja2.TemplateSyntaxError as exc:
                errors.append(
                    f"{source_label}: invalid Jinja2 template syntax: {exc.message} "
                    f"(line {exc.lineno})"
                )

    return errors


def _validate_remote_mcp_provider_support(config: WorkflowConfig) -> list[str]:
    """Reject remote MCP servers consumed by stdio-only providers.

    Claude and OpenAI forward only stdio servers to their SDKs, so an
    http/sse server consumed by either provider would be silently skipped at
    runtime. This runs on every ``conductor validate``, with or without
    secret references, and mirrors the manifest compiler's server-level
    check so ``conductor run`` fails identically.

    Returns:
        List of error messages.
    """
    stdio_only = effective_mcp_consumer_providers(config) & {"claude", "openai"}
    if not stdio_only:
        return []
    errors: list[str] = []
    for server_name in sorted(config.workflow.runtime.mcp_servers):
        server = config.workflow.runtime.mcp_servers[server_name]
        if server.type in ("http", "sse"):
            errors.append(format_remote_mcp_stdio_only_error(server_name, server.type, stdio_only))
    return errors


def _validate_output_references(
    output: dict[str, str],
    valid_names: set[str],
    workflow_inputs: set[str],
) -> list[str]:
    """Validate that output template references are valid.

    This performs a basic check for obvious references in Jinja2 templates.
    Full validation happens at render time.

    Args:
        output: Dict of output field names to template expressions.
        valid_names: Set of valid agent, parallel group, and for-each group names.
        workflow_inputs: Set of valid workflow input parameter names.

    Returns:
        List of error messages.
    """
    # This is a basic check - full validation happens at render time
    # We just check for obvious issues in the template patterns
    errors: list[str] = []

    # Pattern to find potential agent references in templates
    agent_ref_pattern = re.compile(r"\{\{\s*(\w+)\.output")

    for field, template in output.items():
        matches = agent_ref_pattern.findall(template)
        for ref in matches:
            if ref not in valid_names and ref not in ("workflow", "context"):
                errors.append(f"Workflow output '{field}' references unknown agent '{ref}'")

    return errors


def _validate_parallel_groups(config: WorkflowConfig) -> list[str]:
    """Validate parallel group configurations.

    This function validates:
    - Parallel agent references exist
    - Parallel agents have no routes
    - No cross-agent dependencies within parallel group
    - Unique names between parallel groups and agents
    - No nested parallel groups
    - No human gates in parallel groups

    Args:
        config: The WorkflowConfig to validate.

    Returns:
        List of error messages.
    """
    errors: list[str] = []

    # Build indices
    agent_names = {agent.name for agent in config.agents}
    parallel_names = {pg.name for pg in config.parallel}
    agents_by_name = {agent.name: agent for agent in config.agents}

    # PE-2.5: Validate unique names (parallel groups vs agents)
    name_conflicts = agent_names & parallel_names
    if name_conflicts:
        conflicts_str = ", ".join(sorted(name_conflicts))
        errors.append(
            f"Duplicate names found between agents and parallel groups: {conflicts_str}. "
            "Parallel group names must be unique from agent names."
        )

    # Validate each parallel group
    for pg in config.parallel:
        # PE-2.2: Validate parallel agent references exist
        for agent_name in pg.agents:
            if agent_name not in agent_names:
                errors.append(
                    f"Parallel group '{pg.name}' references unknown agent '{agent_name}'. "
                    f"Available agents: {', '.join(sorted(agent_names))}"
                )
                continue  # Skip further validation for this agent

            agent = agents_by_name[agent_name]

            # PE-2.3: Validate parallel agents have no routes
            routes = getattr(agent, "routes", [])
            if routes:
                errors.append(
                    f"Agent '{agent_name}' in parallel group '{pg.name}' cannot have routes. "
                    "Agents within parallel groups must not define their own routing logic."
                )

            # PE-2.7: Validate no human gates in parallel groups
            if agent.type == "human_gate":
                errors.append(
                    f"Agent '{agent_name}' in parallel group '{pg.name}' is a human gate. "
                    "Human gates cannot be used in parallel groups."
                )

            # Validate no questions steps in parallel groups. Concurrent
            # prompts would compete for one terminal and one dashboard gate
            # slot, for the same reason human gates are refused above.
            if agent.type == "questions":
                errors.append(
                    f"Agent '{agent_name}' in parallel group '{pg.name}' is a questions step. "
                    "Questions steps cannot be used in parallel groups."
                )

            # Validate no script steps in parallel groups
            if agent.type == "script":
                errors.append(
                    f"Agent '{agent_name}' in parallel group '{pg.name}' is a script step. "
                    "Script steps cannot be used in parallel groups."
                )

            # Validate no wait steps in parallel groups
            if agent.type == "wait":
                errors.append(
                    f"Agent '{agent_name}' in parallel group '{pg.name}' is a wait step. "
                    "Wait steps cannot be used in parallel groups."
                )

            # Validate no workflow steps in parallel groups
            if agent.type == "workflow":
                errors.append(
                    f"Agent '{agent_name}' in parallel group '{pg.name}' is a workflow step. "
                    "Workflow steps cannot be used in parallel groups."
                )

            # Validate no terminate steps in parallel groups
            if agent.type == "terminate":
                errors.append(
                    f"Agent '{agent_name}' in parallel group '{pg.name}' is a terminate step. "
                    "Terminate steps cannot run inside a parallel branch; route to a "
                    "terminate step from the parallel group's routes instead."
                )

        # PE-6.2: Validate parallel group route targets
        for_each_names = {fe.name for fe in config.for_each}
        all_names = agent_names | parallel_names | for_each_names
        route_errors = _validate_agent_routes(pg.name, pg.routes, all_names)
        errors.extend(route_errors)

        # PE-2.4: Validate no cross-agent dependencies within parallel group
        # Check if any agent in the parallel group references another agent in the same group
        pg_agents_set = set(pg.agents)
        for agent_name in pg.agents:
            if agent_name not in agents_by_name:
                continue  # Already reported as unknown

            agent = agents_by_name[agent_name]
            for input_ref in agent.input:
                # Parse input reference to extract agent name
                match = INPUT_REF_PATTERN.match(input_ref)
                if match:
                    ref_agent = match.group("agent")
                    if ref_agent and ref_agent in pg_agents_set and ref_agent != agent_name:
                        errors.append(
                            f"Agent '{agent_name}' in parallel group '{pg.name}' references "
                            f"another agent '{ref_agent}' in the same parallel group. "
                            "Agents within the same parallel group cannot have dependencies "
                            "on each other."
                        )

            # For 'set', 'mcp' and 'decision' steps, also walk their
            # value/values.* (resp. arguments.*, context/questions) templates —
            # they can reference siblings directly without declaring them in
            # input:.
            # Parallel execution uses a pre-group snapshot, so any reference
            # to a same-group member would silently miss its output.
            if agent.type in ("set", "mcp", "decision"):
                for source_label, template_str in _collect_template_strings(agent):
                    refs = _extract_template_refs(template_str)
                    cross_refs = refs.agent_refs & pg_agents_set
                    cross_refs.discard(agent_name)
                    for ref_agent in sorted(cross_refs):
                        errors.append(
                            f"{source_label} references "
                            f"another agent '{ref_agent}' in the same parallel group "
                            f"'{pg.name}'. Agents within the same parallel group cannot "
                            "have dependencies on each other."
                        )

        # PE-2.6: Validate no nested parallel groups
        # This means checking if any agent name in pg.agents is actually a parallel group name
        nested_groups = pg_agents_set & parallel_names
        if nested_groups:
            nested_str = ", ".join(sorted(nested_groups))
            errors.append(
                f"Parallel group '{pg.name}' contains nested parallel groups: {nested_str}. "
                "Nested parallel groups are not supported."
            )

    return errors


def _validate_questions_timeout(agent: QuestionsStepDef) -> tuple[list[str], list[str]]:
    """Check a questions timeout fallback that can be decided statically.

    Execution remains authoritative: ``source:`` questions are only known at
    run time, and a templated ``after`` may render empty (disabled). A literal
    enabled policy over inline questions is an error when it cannot apply; a
    templated one is a warning.

    Returns:
        ``(errors, warnings)``.
    """
    errors: list[str] = []
    warnings: list[str] = []
    timeout = agent.timeout
    if timeout is None or not agent.questions:
        return errors, warnings
    if gate_timeout_is_literal_enabled(timeout.after):
        report = errors
    elif isinstance(timeout.after, str) and is_jinja_template(timeout.after):
        report = warnings
    else:
        return errors, warnings
    questions = list(agent.questions)
    if timeout.choose == "recommended":
        missing = [q.id or f"q{i + 1}" for i, q in enumerate(questions) if q.default is None]
        if missing:
            report.append(
                f"Agent '{agent.name}' timeout chooses 'recommended' but question(s) "
                f"{missing} declare no 'default'; every question needs an explicit default "
                "(choice order and labels are never used as one)"
            )
    else:
        blocking = [
            q.id or f"q{i + 1}" for i, q in enumerate(questions) if q.required and q.default is None
        ]
        if blocking:
            report.append(
                f"Agent '{agent.name}' timeout chooses 'skip_all' but required question(s) "
                f"{blocking} have no 'default' and cannot be skipped"
            )
    return errors, warnings


def _terminate_agent_names(config: WorkflowConfig) -> set[str]:
    """Names of agents whose ``type`` is ``terminate``.

    Terminate steps end the workflow when reached and behave like ``$end`` for
    path-enumeration purposes (no outbound edges, sink in the routing graph).
    """
    return {agent.name for agent in config.agents if agent.type == "terminate"}


def _failed_visit(name: str) -> str:
    """Path marker for a visit to ``name`` that failed and took its ``on_failure`` route.

    Not a valid step name, so it never collides with a node. A failed visit
    leaves no output for ``name``.
    """
    return f"{name}!failed"


def _build_routing_graph(config: WorkflowConfig) -> dict[str, list[tuple[str, bool]]]:
    """Build adjacency list from workflow config for path analysis.

    An agent declaring ``on_failure`` gets a conditional edge to a synthetic
    ``_failed_visit`` node whose single edge leads to the handler, so a path
    through the failure records that the agent's output does not exist.

    Args:
        config: The WorkflowConfig to analyze.

    Returns:
        Dict mapping node names to list of (target, is_conditional) tuples.
    """
    graph: dict[str, list[tuple[str, bool]]] = {}
    for agent in config.agents:
        # Terminate steps end the workflow; treat them as sinks with no edges.
        if isinstance(agent, TerminateStepDef):
            graph[agent.name] = []
            continue
        edges: list[tuple[str, bool]] = []
        if isinstance(agent, RoutableStepBase) and agent.routes:
            for route in agent.routes:
                edges.append((route.to, route.when is not None))
        elif isinstance(agent, HumanGateStepDef) and agent.options:
            for option in agent.options:
                edges.append((option.route, True))
        # An abort route is a conditional edge like any other; without it an
        # agent reachable only via abort is invisible to path analysis.
        if isinstance(agent, QuestionsStepDef) and agent.allow_abort:
            edges.append((agent.abort_route or "$end", True))
        if isinstance(agent, AgentDef) and agent.on_failure is not None:
            failed = _failed_visit(agent.name)
            edges.append((failed, True))
            graph[failed] = [(agent.on_failure.to, False)]
        graph[agent.name] = edges
    for pg in config.parallel:
        graph[pg.name] = [(r.to, r.when is not None) for r in pg.routes]
    for fe in config.for_each:
        graph[fe.name] = [(r.to, r.when is not None) for r in fe.routes]
    return graph


def _enumerate_paths_to_end(
    start: str,
    graph: dict[str, list[tuple[str, bool]]],
    max_depth: int = 50,
    terminal_nodes: frozenset[str] = frozenset(),
) -> list[list[str]]:
    """Enumerate paths from start to a terminal node via DFS.

    Args:
        start: Entry point node name.
        graph: Adjacency list from _build_routing_graph.
        max_depth: Maximum path depth (prevents infinite exploration).
        terminal_nodes: Set of node names that terminate the workflow in
            addition to the implicit ``$end`` sentinel (e.g., ``type: terminate``
            steps).

    Returns:
        List of paths (up to _MAX_ENUMERATED_PATHS), where each path is a list
        of node names. If the graph has more paths than the cap, returns the
        first ones found. Callers should treat results as best-effort for
        highly branchy workflows.
    """
    paths: list[list[str]] = []

    def dfs(current: str, path: list[str], visited: set[str]) -> None:
        if len(paths) >= _MAX_ENUMERATED_PATHS or len(path) > max_depth:
            return
        if current == "$end":
            paths.append(list(path))
            return
        if current in terminal_nodes:
            # Terminal node (e.g., terminate step) — record it as part of the
            # path so callers can inspect the terminating step.
            paths.append(list(path) + [current])
            return
        if current not in graph or current in visited:
            return
        visited.add(current)
        path.append(current)
        for target, _ in graph[current]:
            dfs(target, path, visited)
        path.pop()
        visited.discard(current)

    dfs(start, [], set())
    return paths


class TemplateRefs(NamedTuple):
    """Structured references extracted from a Jinja2 template.

    Provides both flat root-name sets (preserves the original API contract for
    "unknown agent/workflow input" checks) and per-reference field detail
    (enables explicit-mode field-precision warnings).

    Attributes:
        agent_refs: Root names referenced via ``<name>.output``,
            ``<name>.outputs``, or ``<name>.errors`` (deduped). Used for
            unknown-agent checks and undeclared-agent warnings.
        workflow_inputs: Names referenced via ``workflow.input.<name>``.
        agent_output_fields: Maps each agent name to the set of fields that
            were referenced via ``<name>.output.<field>``. The sentinel value
            ``None`` in the set means "bare ``<name>.output`` was referenced"
            (i.e., the whole-output object) — this distinguishes
            ``{{ a.output }}`` from ``{{ a.output.foo }}`` for field-precision
            analysis. Absence from this dict means no ``<name>.output*`` ref
            was seen (only ``.outputs`` / ``.errors`` perhaps).
        group_member_fields: Maps each ``(group, member)`` pair to the set of
            fields referenced via ``<group>.outputs.<member>.<field>``.
            ``None`` in the set indicates a bare
            ``<group>.outputs.<member>`` reference (whole member). The
            sentinel key ``(group, None)`` means the template referenced
            ``<group>.outputs`` with no member — all members are referenced
            implicitly.
        group_error_refs: Group names referenced via ``<group>.errors``. Kept
            separate from output refs because the engine's runtime semantics
            for ``.errors`` always copy the whole errors dict and never field-
            slice, so field-precision checks must not be applied to them.
        agent_error_fields: Maps each name referenced via the singular
            ``<name>.error[.<field>]`` failure namespace to the referenced
            fields (``None`` for the whole error). Not included in
            ``agent_refs``: an error is set only on the failure path.
    """

    agent_refs: set[str]
    workflow_inputs: set[str]
    agent_output_fields: dict[str, set[str | None]]
    group_member_fields: dict[tuple[str, str | None], set[str | None]]
    group_error_refs: set[str]
    agent_error_fields: dict[str, set[str | None]]


def _extract_template_refs(template: str) -> TemplateRefs:
    """Extract agent/group and workflow-input references from a Jinja2 template.

    Uses Jinja2's own parser, so:
      - Loop variables are excluded: ``{% for x in y %}{{ x.output }}{% endfor %}``
        does not produce a spurious reference to ``x``.
      - ``{% set x = ... %}`` bindings and macro parameters are excluded.
      - String literals are excluded: ``{{ x | replace("foo.output", "y") }}``
        does not produce a reference to ``foo``.
      - Method calls on outputs are detected: ``{{ a.output.items() }}`` does
        not emit a field ref to ``items`` (the ``items`` Getattr is the callee
        of a Call node and is treated as a method invocation, not a field
        access).

    A name is reported as an output reference when it appears as the root of a
    Getattr chain whose first attribute is one of ``output``/``outputs``/``errors``
    (e.g. ``agent.output.field``, ``group.outputs.member``, ``group.errors``).

    A name is reported as a workflow-input reference when the chain matches
    ``workflow.input.<name>``.

    Built-in namespaces (``workflow``, ``context``, ``item``, ``_index``, ``_key``,
    ``loop``) and any name bound by a Jinja2 scope are filtered out.

    Limitations (documented intentionally):
      - Bracket access (``a.output["bar"]``) is not detected. Detecting it
        would require walking ``Getitem`` nodes with constant string keys.
      - Dynamic field access (``a.output[var]``) is not detected.
      - Method-call detection is local to each chain — if a method like
        ``items`` is referenced without being called, it is still treated as
        a field for the unknown-agent check, but is filtered from field-
        precision checks via ``_DICT_METHOD_NAMES`` as a safety net.

    Args:
        template: A Jinja2 template string (may contain no template tags).

    Returns:
        A :class:`TemplateRefs` instance with flat and structured reference
        information. All fields are empty when the template has no
        recognizable references or contains a syntax error we cannot parse —
        semantic validation should not fail on malformed templates; render-
        time will raise the precise error.
    """
    empty = TemplateRefs(
        agent_refs=set(),
        workflow_inputs=set(),
        agent_output_fields={},
        group_member_fields={},
        group_error_refs=set(),
        agent_error_fields={},
    )

    if not template or ("{{" not in template and "{%" not in template):
        return empty

    try:
        ast = _JINJA_ENV.parse(template)
    except jinja2.TemplateSyntaxError:
        return empty

    # ``meta.find_undeclared_variables`` runs Jinja2's compiler over the AST
    # and can raise ``TemplateAssertionError`` for semantic issues that
    # ``parse()`` accepts (e.g. duplicate ``{% block %}`` names). Validation
    # should not hard-fail on such templates — render-time will produce the
    # precise error if the workflow actually runs.
    try:
        undeclared = meta.find_undeclared_variables(ast)
    except jinja2.TemplateAssertionError:
        return empty

    # Pre-pass: identify Getattr nodes that are the callee of a Call so we can
    # treat ``a.output.items()`` as a method invocation rather than a field
    # access. Also identify Getattr nodes that are the ``.node`` of another
    # Getattr — those are inner links in a chain (e.g. ``a.output`` from
    # within ``a.output.bar``) and would otherwise emit spurious
    # whole-output references. Using ``id()`` for identity comparison is safe
    # within a single AST; we never store these IDs beyond this function.
    callee_ids: set[int] = set()
    for call in ast.find_all(nodes.Call):
        if isinstance(call.node, nodes.Getattr):
            callee_ids.add(id(call.node))
    inner_link_ids: set[int] = set()
    for ga in ast.find_all(nodes.Getattr):
        if isinstance(ga.node, nodes.Getattr):
            inner_link_ids.add(id(ga.node))

    # workflow.input.<name> chains; collected directly into the result.
    workflow_inputs: set[str] = set()
    # group.errors chains; collected directly into the result.
    group_error_refs: set[str] = set()
    # Output / outputs chains, accumulated as the structured maps directly.
    agent_output_fields: dict[str, set[str | None]] = {}
    group_member_fields: dict[tuple[str, str | None], set[str | None]] = {}
    agent_error_fields: dict[str, set[str | None]] = {}
    agent_refs: set[str] = set()

    for node in ast.find_all(nodes.Getattr):
        is_callee = id(node) in callee_ids
        is_inner_link = id(node) in inner_link_ids
        # Only top-level Getattrs are the entry point for a chain. Inner-link
        # Getattrs are walked transitively when we process their enclosing
        # outer Getattr (or, if the outer is the callee of a Call, when we
        # process the callee itself).
        if is_inner_link and not is_callee:
            continue

        # Walk down the Getattr chain to its root Name, collecting attributes.
        attrs: list[str] = []
        cur: nodes.Node = node
        while isinstance(cur, nodes.Getattr):
            attrs.insert(0, cur.attr)
            cur = cur.node
        if not isinstance(cur, nodes.Name):
            continue
        # Skip names bound by an enclosing scope (loop var, macro param, set).
        if cur.name not in undeclared:
            continue

        # If this is a method call (e.g. ``a.output.items()``), the trailing
        # attribute is the method name, not a field. Trim it so the chain
        # reduces to the receiver — yielding a whole-output ref rather than
        # a spurious field ref to the method name.
        if is_callee and attrs:
            attrs = attrs[:-1]
            if not attrs:
                continue

        root = cur.name

        # workflow.input.<name>
        if root == "workflow" and len(attrs) >= 2 and attrs[0] == "input":
            workflow_inputs.add(attrs[1])
            continue

        # Other built-in namespaces and bare names are ignored.
        if root in _BUILTIN_NAMES or not attrs:
            continue

        kind = attrs[0]
        if kind == "error":
            # Singular failure namespace of an ``on_failure`` source.
            agent_error_fields.setdefault(root, set()).add(attrs[1] if len(attrs) >= 2 else None)
            continue
        if kind not in _OUTPUT_ATTRS:
            continue

        # Errors are handled separately and never get field-precision treatment.
        if kind == "errors":
            group_error_refs.add(root)
            agent_refs.add(root)
            continue

        agent_refs.add(root)
        if kind == "output":
            # attrs is ["output"] or ["output", "<field>", ...]
            # Keep first-level precision only: deeper chains like
            # a.output.foo.bar intentionally record field="foo" so advisory
            # checks compare declared first-level fields.
            field: str | None = attrs[1] if len(attrs) >= 2 else None
            agent_output_fields.setdefault(root, set()).add(field)
        else:  # kind == "outputs"
            # attrs is ["outputs"] or ["outputs", "<member>", ...]
            if len(attrs) == 1:
                # Bare group.outputs — record under sentinel member=None.
                group_member_fields.setdefault((root, None), set()).add(None)
            else:
                member = attrs[1]
                field = attrs[2] if len(attrs) >= 3 else None
                group_member_fields.setdefault((root, member), set()).add(field)

    return TemplateRefs(
        agent_refs=agent_refs,
        workflow_inputs=workflow_inputs,
        agent_output_fields=agent_output_fields,
        group_member_fields=group_member_fields,
        group_error_refs=group_error_refs,
        agent_error_fields=agent_error_fields,
    )


def _extract_output_template_refs(output: dict[str, str]) -> set[str]:
    """Extract agent/group names referenced across all workflow output templates.

    Args:
        output: Dict of output field names to template expressions.

    Returns:
        Set of referenced agent/group names.
    """
    refs: set[str] = set()
    for template in output.values():
        refs.update(_extract_template_refs(template).agent_refs)
    return refs


def _name_on_path(name: str, path: list[str], config: WorkflowConfig) -> bool:
    """Check if an agent/group output exists at the end of a given execution path.

    Checks both direct presence and membership in a parallel group on the path.
    A visit whose last occurrence failed into its ``on_failure`` route does not
    count: a failed agent has no output.
    Note: for-each inline agents are not checked here because users reference
    the group name (e.g., analyzers.outputs), not the inner agent name directly.

    Args:
        name: Agent or group name to check.
        path: List of node names representing an execution path.
        config: The WorkflowConfig for parallel group membership lookup.

    Returns:
        True if the name is on the path (directly or via parallel group).
    """
    if name in path:
        last = len(path) - 1 - path[::-1].index(name)
        return last + 1 >= len(path) or path[last + 1] != _failed_visit(name)
    return any(pg.name in path and name in pg.agents for pg in config.parallel)


def _validate_output_path_coverage(config: WorkflowConfig) -> list[str]:
    """Validate that output template references are reachable on all paths.

    Emits warnings (not errors) for output template references to agents/groups
    that don't appear on every possible execution path from entry_point to a
    terminal node (``$end`` or a ``type: terminate`` step). Paths that end on a
    terminate step whose ``output_template`` is set are excluded from coverage
    because that step supplies its own final output dict and bypasses the
    workflow-level ``output:``.

    Args:
        config: The WorkflowConfig to validate.

    Returns:
        List of warning messages.
    """
    if not config.output:
        return []

    graph = _build_routing_graph(config)
    node_count = len(config.agents) + len(config.parallel) + len(config.for_each)
    max_depth = max(config.workflow.limits.max_iterations, node_count)
    terminate_names = _terminate_agent_names(config)
    paths = _enumerate_paths_to_end(
        config.workflow.entry_point,
        graph,
        max_depth,
        terminal_nodes=frozenset(terminate_names),
    )

    if not paths:
        return []

    # Drop paths that terminate via a `type: terminate` step whose
    # `output_template` overrides the workflow-level `output:`. Those paths do
    # not consume the workflow `output:` mapping and would produce spurious
    # "not reached" warnings.
    overriding_terminators = {
        a.name
        for a in config.agents
        if isinstance(a, TerminateStepDef) and a.output_template is not None
    }
    paths = [p for p in paths if not p or p[-1] not in overriding_terminators]

    if not paths:
        return []

    refs = _extract_output_template_refs(config.output)
    if not refs:
        return []

    warnings: list[str] = []
    for ref in sorted(refs):
        missing_paths = [p for p in paths if not _name_on_path(ref, p, config)]
        if missing_paths:
            # Pick the shortest example path for the warning message
            missing_paths.sort(key=len)
            example = missing_paths[0]
            # If the path ended on a terminate step, show that explicitly;
            # otherwise append the implicit "$end" marker.
            tail = "$end" if not example or example[-1] not in terminate_names else ""
            display = [
                f"{node[: -len('!failed')]} (failed)" if node.endswith("!failed") else node
                for node in example
            ] + ([tail] if tail else [])
            display = [
                node
                for i, node in enumerate(display)
                if i + 1 >= len(display) or display[i + 1] != f"{node} (failed)"
            ]
            path_str = " \u2192 ".join(display)
            warnings.append(
                f"Output template references '{ref}' which may not run on all paths. "
                f"Example path where it is skipped: {path_str}. "
                f"Consider wrapping with {{% if {ref} is defined %}} to handle "
                f"cases where this agent/group does not execute."
            )

    return warnings


def _collect_argument_strings(label: str, value: Any) -> list[tuple[str, str]]:
    """Recursively collect string leaves of an ``arguments`` value.

    Dict keys extend the dot-joined label (``arguments.<key>``); list items
    use index labels (``arguments.<key>[<i>]``). Non-string scalars pass
    through untouched — only rendered strings can carry template references.
    """
    collected: list[tuple[str, str]] = []
    if isinstance(value, dict):
        for key, item in value.items():
            collected.extend(_collect_argument_strings(f"{label}.{key}", item))
    elif isinstance(value, list):
        for i, item in enumerate(value):
            collected.extend(_collect_argument_strings(f"{label}[{i}]", item))
    elif isinstance(value, str):
        collected.append((label, value))
    return collected


def _collect_template_strings(agent: StepDef) -> list[tuple[str, str]]:
    """Collect all Jinja2 template strings from an agent definition.

    Returns:
        List of (source_label, template_string) tuples for error reporting.
    """
    templates: list[tuple[str, str]] = []

    prompt = getattr(agent, "prompt", None)
    if prompt:
        templates.append((f"agent '{agent.name}' prompt", prompt))
    system_prompt = getattr(agent, "system_prompt", None)
    if system_prompt:
        templates.append((f"agent '{agent.name}' system_prompt", system_prompt))
    command = getattr(agent, "command", None)
    if command:
        templates.append((f"agent '{agent.name}' command", command))
    for i, arg in enumerate(getattr(agent, "args", [])):
        templates.append((f"agent '{agent.name}' args[{i}]", arg))
    working_dir = getattr(agent, "working_dir", None)
    if working_dir:
        templates.append((f"agent '{agent.name}' working_dir", working_dir))
    # getattr for the same reason the 'set' bindings below use it: duck-typed
    # test fixtures predate this field and would raise on direct access.
    settings_dir = getattr(agent, "settings_dir", None)
    if settings_dir:
        templates.append((f"agent '{agent.name}' settings_dir", settings_dir))

    # 'set' step bindings — value: single expression, values: named expressions.
    # Use getattr so duck-typed test fixtures without these attributes still
    # work (matches the input_mapping pattern below).
    value: str | None = getattr(agent, "value", None)
    if value is not None:
        templates.append((f"agent '{agent.name}' value", value))
    values: dict[str, str] | None = getattr(agent, "values", None)
    if values:
        for key, expr in values.items():
            templates.append((f"agent '{agent.name}' values.{key}", expr))

    # 'mcp' step arguments — values are Jinja2-rendered at runtime, including
    # string leaves nested in dicts/lists, so collect them recursively to
    # catch stale references at validate-time like every other rendered field.
    arguments: dict[str, Any] | None = getattr(agent, "arguments", None)
    if arguments:
        templates.extend(_collect_argument_strings(f"agent '{agent.name}' arguments", arguments))

    # input_mapping is on AgentDef in main (added by #109 closing #101) but may not
    # exist on the schema in branches that haven't merged that yet. getattr keeps
    # this forward-compatible without coupling validate semantics to schema timing.
    input_mapping: dict[str, str] | None = getattr(agent, "input_mapping", None)
    if input_mapping:
        for key, expr in input_mapping.items():
            templates.append((f"agent '{agent.name}' input_mapping.{key}", expr))

    # Terminate steps: validate `reason` and `output_template` like other
    # Jinja2-rendered fields so bad refs fail at validate-time, not runtime.
    # Use a runtime-imported `AgentDef` isinstance check (NOT `getattr`) so a
    # future rename of `AgentDef.type` / `.reason` / `.output_template`
    # surfaces as an `AttributeError` here instead of silently skipping
    # template validation. Duck-typed agent objects (the only callers using
    # `SimpleNamespace`-style stubs are forward-compat tests like
    # `TestInputMappingTemplateCollection`) never set `type="terminate"`, so
    # they don't enter this branch and don't need the `getattr` fallback.
    from conductor.config.schema import TerminateStepDef

    if isinstance(agent, TerminateStepDef):
        templates.append((f"agent '{agent.name}' reason", agent.reason))
        if agent.output_template:
            for key, expr in agent.output_template.items():
                templates.append((f"agent '{agent.name}' output_template.{key}", expr))

    # Questions steps: text/hint/choices are Jinja2-rendered by the engine, so
    # bad refs must fail at validate-time like every other rendered field.
    # Narrowed to QuestionsStepDef: a decision step's ``questions`` is a
    # mapping of typed questions, collected separately below.
    questions = agent.questions if isinstance(agent, QuestionsStepDef) else None
    if questions:
        for i, question in enumerate(questions):
            templates.append((f"agent '{agent.name}' questions[{i}].text", question.text))
            if question.hint:
                templates.append((f"agent '{agent.name}' questions[{i}].hint", question.hint))
            for j, choice in enumerate(question.choices or []):
                templates.append((f"agent '{agent.name}' questions[{i}].choices[{j}]", choice))

    if isinstance(agent, DecisionStepDef):
        templates.extend(_collect_decision_template_strings(agent))

    # Gate timeouts: ``after`` and fallback text are rendered when the gate opens.
    if isinstance(agent, (HumanGateStepDef, QuestionsStepDef)) and agent.timeout is not None:
        if isinstance(agent.timeout.after, str):
            templates.append((f"agent '{agent.name}' timeout.after", agent.timeout.after))
        if isinstance(agent, HumanGateStepDef):
            for key, text in (agent.timeout.additional_input or {}).items():
                templates.append((f"agent '{agent.name}' timeout.additional_input.{key}", text))

    return templates


def _collect_decision_template_strings(step: DecisionStepDef) -> list[tuple[str, str]]:
    """Collect every rendered field of a decision step.

    Context (text, or string leaves of a structured context), model,
    instructions and every description are rendered at run time. Option
    values and level labels are identifiers and are never rendered.
    """
    prefix = f"agent '{step.name}'"
    templates: list[tuple[str, str]] = []
    if isinstance(step.context, str):
        templates.append((f"{prefix} context", step.context))
    else:
        templates.extend(_collect_argument_strings(f"{prefix} context", step.context))
    if step.model is not None:
        templates.append((f"{prefix} model", step.model))
    for name, question in step.questions.items():
        where = f"{prefix} questions.{name}"
        templates.append((f"{where}.instructions", question.instructions))
        if isinstance(question, DecisionBooleanQuestion):
            if question.when_true:
                templates.append((f"{where}.when_true", question.when_true))
            if question.when_false:
                templates.append((f"{where}.when_false", question.when_false))
        elif isinstance(question, DecisionChoiceQuestion):
            for value, description in question.options.items():
                templates.append((f"{where}.options.{value}", description))
        else:
            for index, level in enumerate(question.levels):
                templates.append((f"{where}.levels[{index}].description", level.description))
    return templates


def _profile_references(config: WorkflowConfig) -> set[str]:
    references: set[str] = set()
    workflow_execution = config.workflow.defaults.execution
    if workflow_execution is not None and workflow_execution.profile is not None:
        references.add(workflow_execution.profile)

    for step in config.agents:
        if (
            isinstance(step, ExecutableStepBase)
            and step.execution is not None
            and step.execution.profile is not None
        ):
            references.add(step.execution.profile)
    for group in config.for_each:
        step = group.agent
        if (
            isinstance(step, ExecutableStepBase)
            and step.execution is not None
            and step.execution.profile is not None
        ):
            references.add(step.execution.profile)
    return references


def _has_secret_references(config: WorkflowConfig) -> bool:
    """Whether the workflow declares any secret references at all.

    This is the lazy gate for both validation and the ``conductor validate``
    report: a workflow with no secret references pays zero secret-related
    validation, output, and environment discovery.
    """
    for step in config.agents:
        if (
            isinstance(step, ExecutableStepBase)
            and step.execution is not None
            and step.execution.secrets
        ):
            return True
    for group in config.for_each:
        step = group.agent
        if (
            isinstance(step, ExecutableStepBase)
            and step.execution is not None
            and step.execution.secrets
        ):
            return True
    return any(server.secrets for server in config.workflow.runtime.mcp_servers.values())


def _secret_step_consumers(
    config: WorkflowConfig,
) -> list[tuple[str, ExecutableStepBase]]:
    """Collect ``(consumer_label, step)`` for executable steps declaring secrets.

    Labels match the manifest's executable-step identity keys, so a validator
    message and the compiled run manifest name the same step identically.
    """
    consumers: list[tuple[str, ExecutableStepBase]] = []
    for step in config.agents:
        if (
            isinstance(step, ExecutableStepBase)
            and step.execution is not None
            and step.execution.secrets
        ):
            consumers.append((step.name, step))
    for group in config.for_each:
        step = group.agent
        if (
            isinstance(step, ExecutableStepBase)
            and step.execution is not None
            and step.execution.secrets
        ):
            consumers.append((f"for_each.{group.name}.agent", step))
    return consumers


def _delivery_collision_errors(
    consumer: str,
    *,
    literal_env: Iterable[str],
    literal_headers: Iterable[str],
    secrets: Iterable[StepSecretRef],
) -> list[str]:
    """Check that secret delivery names collide with nothing within one consumer.

    Literal declarations (``env:`` on a script step or MCP server,
    ``headers:`` on a server) and secret bindings share one delivery namespace
    per consumer, so a collision is an error regardless of which side declared
    first. Environment variable names are case-insensitive on Windows and
    case-sensitive elsewhere; HTTP header names are always case-insensitive
    (RFC 9110).
    """
    errors: list[str] = []
    env_names = {name.casefold() if os.name == "nt" else name for name in literal_env}
    header_names = {name.casefold() for name in literal_headers}
    for secret in secrets:
        delivery = secret.delivery
        if delivery.env is not None:
            key = delivery.env.casefold() if os.name == "nt" else delivery.env
            if key in env_names:
                errors.append(
                    f"Secret delivery name '{delivery.env}' collides within consumer "
                    f"'{consumer}' (environment variable names must be unique)."
                )
            env_names.add(key)
        else:
            assert delivery.header is not None
            key = delivery.header.casefold()
            if key in header_names:
                errors.append(
                    f"Secret delivery name '{delivery.header}' collides within consumer "
                    f"'{consumer}' (HTTP header names are case-insensitive and must be unique)."
                )
            header_names.add(key)
    return errors


def _validate_secret_references(
    config: WorkflowConfig,
    context: _EnvironmentValidationContext,
) -> tuple[list[str], list[str]]:
    """Validate secret use-sites without resolving any secret value.

    Structural checks (scope vs. use-site position, delivery transport,
    delivery-name collisions) mirror the compile-time choke in
    ``engine.run_manifest`` with identical message wording, so the same
    mistake reads the same whether it surfaces at ``conductor validate`` or
    at manifest compilation. Environment-dependent checks are three-level:
    an explicit ``--environment`` is authoritative (allow-list violations are
    errors; unset sources warn, because the validation machine is not
    necessarily the run machine), ambient discovery is advisory (a reference
    unknown to every authored environment is an error, one missing from only
    some is a warning), and a machine with no authored environments yields a
    single pointer at ``--environment`` — the built-in ``local/default``
    environment is never treated as an authored one.
    """
    errors: list[str] = []
    warnings: list[str] = []
    # Only structurally valid use-sites feed the environment checks — a secret
    # that already failed a structural check is not re-reported against the
    # environment, mirroring the manifest compiler's fail-fast order.
    references: list[tuple[str, str, str]] = []
    consumers = effective_mcp_consumer_providers(config)
    from conductor.engine.run_manifest import (
        LOCAL_AGENT_SCOPE_ERROR,
        agent_has_stdio_mcp,
        agent_scope_stdio_error,
        agent_secret_name_error,
    )

    environment = (
        next(
            (item for item in (context["environments"] or {}).values() if item is not None),
            None,
        )
        if context["explicit"]
        else None
    )
    workflow_profile = (
        config.workflow.defaults.execution.profile
        if config.workflow.defaults.execution is not None
        else None
    )

    def backend_for(key: str, step: ExecutableStepBase) -> str | None:
        if environment is None:
            return None
        name = (
            (step.execution.profile if step.execution is not None else None)
            or workflow_profile
            or environment.document.default
        )
        definition = environment.document.profiles.get(name) if name is not None else None
        return definition.backend if definition is not None else None

    local_mcp_consumer = any(
        isinstance(step, AgentDef)
        and step.tools != []
        and provider_type_for_agent(step, config.workflow.runtime.provider.name) != "hermes"
        and backend_for(key, step) == "local"
        for key, step in _executable_steps(config)
    )

    for key, step in _secret_step_consumers(config):
        assert step.execution is not None
        secrets = step.execution.secrets
        for secret in secrets:
            if isinstance(step, AgentDef):
                if secret.scope != "agent":
                    errors.append(
                        f"Agent step '{key}' cannot consume secret '{secret.ref}' with scope "
                        f"'{secret.scope}'; this position requires scope 'agent'."
                    )
                    continue
                if secret.delivery.env is not None and (
                    error := agent_secret_name_error(secret.delivery.env)
                ):
                    errors.append(error)
                    continue
                backend = backend_for(key, step)
                if backend == "local":
                    errors.append(f"Agent step '{key}': {LOCAL_AGENT_SCOPE_ERROR}.")
                    continue
                if secret.delivery.env is None:
                    errors.append(
                        f"Agent step '{key}' requires delivery.env for secret '{secret.ref}': "
                        "env_overlay reaches the spawn-env of in-realm stdio MCP processes "
                        "per call, never the model SDK environment."
                    )
                    continue
                if backend is None:
                    warnings.append(
                        f"Agent step '{key}' agent-scope delivery requires a remote execution "
                        "profile; run conductor validate --environment <name> "
                        "for the full cross-check"
                    )
                elif not agent_has_stdio_mcp(config, step):
                    errors.append(agent_scope_stdio_error(key))
                    continue
                references.append((secret.ref, secret.scope, key))
                continue
            if not isinstance(step, ScriptStepDef):
                errors.append(
                    f"Step '{key}' does not support secret delivery; use an agent or script step."
                )
                continue
            if secret.scope == "agent":
                errors.append(
                    f"Script step '{key}' cannot consume secret '{secret.ref}' with scope "
                    "'agent'; this position requires scope 'script'."
                )
                continue
            if secret.delivery.header is not None:
                errors.append(
                    f"Script step '{key}' requests header delivery for secret "
                    f"'{secret.ref}', but header delivery is MCP-only."
                )
                continue
            if secret.scope != "script":
                errors.append(
                    f"Script step '{key}' cannot consume secret '{secret.ref}' with scope "
                    f"'{secret.scope}'; this position requires scope 'script'."
                )
                continue
            references.append((secret.ref, secret.scope, key))
        errors.extend(
            _delivery_collision_errors(
                key,
                literal_env=step.env if isinstance(step, ScriptStepDef) else (),
                literal_headers=(),
                secrets=secrets,
            )
        )

    for server_name in sorted(config.workflow.runtime.mcp_servers):
        server = config.workflow.runtime.mcp_servers[server_name]
        consumer = f"mcp:{server_name}"
        if server.type in ("http", "sse"):
            stdio_only = consumers & {"claude", "openai"}
            if stdio_only:
                # Already reported by the unconditional remote-transport
                # check; skip to mirror the compiler's fail-fast order.
                continue
        for secret in server.secrets:
            if secret.scope == "agent":
                if secret.delivery.env is not None and (
                    error := agent_secret_name_error(secret.delivery.env)
                ):
                    errors.append(error)
                    continue
                if local_mcp_consumer:
                    errors.append(f"MCP server '{server_name}': {LOCAL_AGENT_SCOPE_ERROR}.")
                    continue
                if secret.delivery.env is None or server.type != "stdio":
                    errors.append(
                        f"MCP server '{server_name}' requires stdio and delivery.env for "
                        f"agent-scope secret '{secret.ref}': env_overlay reaches the spawn-env "
                        "of in-realm stdio MCP processes per call, never the model SDK "
                        "environment."
                    )
                    continue
                if environment is None:
                    warnings.append(
                        f"MCP server '{server_name}' agent-scope delivery requires all consuming "
                        "agents in remote realms; run conductor validate --environment <name> "
                        "for the full cross-check"
                    )
                references.append((secret.ref, secret.scope, consumer))
                continue
            if secret.scope != "mcp":
                errors.append(
                    f"MCP server '{server_name}' cannot consume secret '{secret.ref}' with "
                    f"scope '{secret.scope}'; this position requires scope 'mcp'."
                )
                continue
            if secret.delivery.header is not None and server.type == "stdio":
                errors.append(
                    f"MCP server '{server_name}' uses transport 'stdio', which cannot "
                    f"deliver secret '{secret.ref}' through an HTTP header."
                )
                continue
            if (
                secret.delivery.env is not None
                and server.type in ("http", "sse")
                and "claude-agent-sdk" in consumers
            ):
                errors.append(
                    format_claude_agent_sdk_remote_env_error(
                        server_name,
                        server.type,
                        secret.ref,
                    )
                )
                continue
            references.append((secret.ref, secret.scope, consumer))
        errors.extend(
            _delivery_collision_errors(
                consumer,
                literal_env=server.env,
                literal_headers=server.headers,
                secrets=server.secrets,
            )
        )

    agent_server_secrets = [
        secret
        for server in config.workflow.runtime.mcp_servers.values()
        for secret in server.secrets
        if secret.scope == "agent"
    ]
    literal_mcp_env = {
        name
        for server in config.workflow.runtime.mcp_servers.values()
        if server.type == "stdio"
        for name in server.env
    }
    for key, step in _executable_steps(config):
        if (
            isinstance(step, AgentDef)
            and step.tools != []
            and provider_type_for_agent(step, config.workflow.runtime.provider.name) != "hermes"
        ):
            step_secrets = (
                [secret for secret in step.execution.secrets if secret.scope == "agent"]
                if step.execution is not None
                else []
            )
            if step_secrets or agent_server_secrets:
                errors.extend(
                    _delivery_collision_errors(
                        key,
                        literal_env=literal_mcp_env,
                        literal_headers=(),
                        secrets=[*step_secrets, *agent_server_secrets],
                    )
                )
                for server in config.workflow.runtime.mcp_servers.values():
                    if server.type == "stdio":
                        errors.extend(
                            _delivery_collision_errors(
                                key,
                                literal_env=(
                                    secret.delivery.env
                                    for secret in server.secrets
                                    if secret.scope == "mcp" and secret.delivery.env is not None
                                ),
                                literal_headers=(),
                                secrets=[*step_secrets, *agent_server_secrets],
                            )
                        )

    context["refs_found"] = True
    if context["explicit"]:
        # The explicitly resolved environment is authoritative. Unknown refs
        # are reported here (not assumed to have failed compilation): only
        # the root manifest is compiled before this validator recursively
        # re-runs on child workflows, so a child reference has no compilation
        # choke point above it. The allow list — which the compiler does not
        # check — and unset sources are likewise reported here.
        environments = context["environments"] or {}
        environment = next((item for item in environments.values() if item is not None), None)
        if environment is None:
            return errors, warnings
        bindings = environment.document.secrets or {}
        for reference, scope, consumer in references:
            binding = bindings.get(reference)
            if binding is None:
                # Only the root manifest is compiled before this validator
                # recursively re-runs on child workflows (which no manifest
                # compilation covered), so an unknown reference is reported
                # here rather than assumed to have been rejected already.
                errors.append(
                    f"Secret reference '{reference}' used by '{consumer}' is not defined "
                    f"in environment '{environment.name}'."
                )
                continue
            if binding.allow is not None and scope not in binding.allow:
                allowed = ", ".join(binding.allow) if binding.allow else "none"
                errors.append(
                    f"Secret '{reference}' cannot be used by {scope} consumer "
                    f"'{consumer}': binding allow list is [{allowed}]."
                )
        for name, binding in sorted(bindings.items()):
            env_var = binding.source.env
            if env_var is not None and os.environ.get(env_var) is None:
                warnings.append(
                    f"secret binding '{name}' uses an environment source that is unset on "
                    "this validation machine"
                )
        return errors, warnings

    if context["environments"] is None:
        root_workflow_dir = context["root_workflow_dir"]
        if root_workflow_dir is not None:
            from conductor.config.environment import discover_all_environments

            malformed_environment_names: set[str] = set()

            def record_discovery_warning(message: str) -> None:
                warnings.append(message)
                match = re.search(r"environment document (.+?\.ya?ml):", message)
                if match is not None:
                    malformed_environment_names.add(Path(match.group(1)).stem)

            discovered = discover_all_environments(
                root_workflow_dir,
                on_warning=record_discovery_warning,
            )
            context["environments"] = {
                **discovered,
                **dict.fromkeys(malformed_environment_names),
            }

    environments = context["environments"] or {}
    # The built-in ``local/default`` environment is never an authored one:
    # even if a future discovery change surfaced it here, it must not count
    # toward the ambient cross-check (Metis RISK-4).
    authored = {
        name: environment
        for name, environment in environments.items()
        if environment is None or environment.source != "builtin"
    }
    if not authored:
        if not context["warned_no_secret_environments"]:
            warnings.append(
                "secret references could not be checked against any authored environment; "
                "run conductor validate --environment <name> for the full cross-check"
            )
            context["warned_no_secret_environments"] = True
        return errors, warnings

    environment_names = sorted(authored)
    for reference in sorted({reference for reference, _, _ in references}):
        missing: list[str] = []
        for name in environment_names:
            environment = authored[name]
            if environment is None or reference not in (environment.document.secrets or {}):
                missing.append(name)
        if len(missing) == len(environment_names):
            errors.append(
                f"secret reference '{reference}' is not defined in any discovered authored "
                f"environment ({', '.join(environment_names)})"
            )
        elif missing:
            warnings.append(
                f"secret reference '{reference}' is absent from environment(s): "
                f"{', '.join(missing)}"
            )
    return errors, warnings


def _validate_profile_references(
    config: WorkflowConfig,
    context: _EnvironmentValidationContext,
) -> tuple[list[str], list[str]]:
    if context["explicit"]:
        return [], []

    references = _profile_references(config)
    if not references:
        return [], []

    context["refs_found"] = True
    warnings: list[str] = []
    if context["environments"] is None:
        root_workflow_dir = context["root_workflow_dir"]
        if root_workflow_dir is None:
            if not context["warned_no_environments"]:
                warnings.append(
                    "profile references could not be checked against any environment; "
                    "run conductor validate --environment <name> for the full cross-check"
                )
                context["warned_no_environments"] = True
            return [], warnings

        from conductor.config.environment import discover_all_environments

        malformed_environment_names: set[str] = set()

        def record_discovery_warning(message: str) -> None:
            warnings.append(message)
            match = re.search(r"environment document (.+?\.ya?ml):", message)
            if match is not None:
                malformed_environment_names.add(Path(match.group(1)).stem)

        discovered = discover_all_environments(
            root_workflow_dir,
            on_warning=record_discovery_warning,
        )
        context["environments"] = {
            **discovered,
            **dict.fromkeys(malformed_environment_names),
        }

    environments = context["environments"]
    if not environments:
        if not context["warned_no_environments"]:
            warnings.append(
                "profile references could not be checked against any environment; "
                "run conductor validate --environment <name> for the full cross-check"
            )
            context["warned_no_environments"] = True
        return [], warnings

    errors: list[str] = []
    environment_names = sorted(environments)
    for reference in sorted(references):
        missing: list[str] = []
        for name in environment_names:
            environment = environments[name]
            if environment is None or reference not in environment.document.profiles:
                missing.append(name)
        if len(missing) == len(environment_names):
            errors.append(
                f"execution profile '{reference}' is not defined in any discovered environment "
                f"({', '.join(environment_names)})"
            )
        elif missing:
            warnings.append(
                f"execution profile '{reference}' is absent from environment(s): "
                f"{', '.join(missing)}"
            )
    return errors, warnings


def _executable_steps(config: WorkflowConfig) -> list[tuple[str, ExecutableStepBase]]:
    steps: list[tuple[str, ExecutableStepBase]] = []
    for step in config.agents:
        if isinstance(step, ExecutableStepBase):
            steps.append((step.name, step))
    for group in config.for_each:
        if isinstance(group.agent, ExecutableStepBase):
            steps.append((f"for_each.{group.name}.agent", group.agent))
    return steps


def _validate_workspace_policy(
    config: WorkflowConfig,
    context: _EnvironmentValidationContext,
    workflow_path: Path | None = None,
    *,
    oci_files: OciWorkflowFiles | None = None,
) -> tuple[list[str], list[str]]:
    """Check reserved modes and resolved backend retention without contacting a daemon."""
    errors: list[str] = []
    warnings: list[str] = []
    workspace = config.workflow.workspace
    if workspace is not None and workspace.mode == "isolated":
        errors.append(
            "workspace.mode: isolated is reserved until the isolated workspace follow-up."
        )
    defaults_restart = config.workflow.defaults.restart
    if defaults_restart is not None and defaults_restart.mode == "reuse":
        errors.append(
            "workflow.defaults.restart.mode: reuse is reserved until the restart follow-up."
        )
    for key, step in _executable_steps(config):
        if step.restart is not None and step.restart.mode == "reuse":
            errors.append(
                f"Step '{key}' restart.mode: reuse is reserved until the restart follow-up."
            )

    if workspace is None or workspace.persistence == "ephemeral":
        return errors, warnings
    if not context["explicit"]:
        warnings.append(
            "workspace persistence capability cross-check requires "
            "conductor validate --environment <name>"
        )
        return errors, warnings

    # Import after config initialization; the engine package imports the config loader.
    from conductor.engine.run_manifest import (
        BACKEND_CAPABILITY_PROVIDERS,
        RunPreflight,
        _require_local_agent_runtime_ownership,
        _require_managed_local_consumer,
        compile_run_manifest,
    )

    for environment_name, environment in sorted((context["environments"] or {}).items()):
        if environment is None:
            continue
        default_execution = config.workflow.defaults.execution
        default_profile = default_execution.profile if default_execution is not None else None
        has_local = False
        local_checks_passed = True
        for key, step in _executable_steps(config):
            profile = step.execution.profile if step.execution is not None else None
            profile_name = profile or default_profile or environment.document.default
            definition = environment.document.profiles.get(profile_name) if profile_name else None
            if definition is None:
                continue  # Profile resolution already reports the missing profile.
            if not isinstance(step, (AgentDef, ScriptStepDef, MCPStepDef, WorkflowStepDef)):
                continue
            if definition.backend == "local":
                has_local = True
                if oci_files is None:
                    try:
                        _require_local_agent_runtime_ownership(key, step, config)
                        _require_managed_local_consumer(key, step, config)
                    except ConfigurationError as exc:
                        local_checks_passed = False
                        errors.append(str(exc))
                        continue
            if not isinstance(step, (AgentDef, ScriptStepDef, MCPStepDef)):
                continue
            provider = BACKEND_CAPABILITY_PROVIDERS.get(definition.backend)
            if provider is not None and not provider.capabilities().retained_workspace:
                errors.append(
                    f"Step '{key}': {definition.backend} backend does not support retained "
                    "workspaces; choose a retaining backend or drop persistence."
                )
        if has_local and local_checks_passed and workflow_path is not None:
            if oci_files is not None:
                if oci_files.source.composition is not None:
                    continue  # The composed graph is compiled regardless of retention.
                from conductor.engine.bundle_prep import packed_workflows

                try:
                    for packed, path, files in packed_workflows(config, workflow_path, oci_files):
                        compile_run_manifest(
                            packed,
                            workflow_path=path,
                            environment=environment,
                            root_provider_settings=config.workflow.runtime.provider,
                            oci_files=files,
                            _oci_root_workspace=workspace,
                        )
                except ConfigurationError as exc:
                    errors.append(str(exc))
                continue
            preflights = context.setdefault("preflights", {})
            preflight = preflights.get(environment_name)
            if preflight is None:
                preflight = RunPreflight(config, workflow_path, environment)
                preflights[environment_name] = preflight
            try:
                preflight.require_matches(config, workflow_path, environment)
                preflight.validate_local()
            except ConfigurationError as exc:
                errors.append(str(exc))
    return errors, warnings


def _validate_docker_profiles(
    config: WorkflowConfig,
    context: _EnvironmentValidationContext,
    root_runtime: RuntimeConfig | None = None,
) -> tuple[list[str], list[str]]:
    from conductor.engine.run_manifest import (
        _require_agent_backend_capability,
        _require_mcp_backend_capability,
        _validate_docker_step_environment,
    )

    if not context["explicit"] and not _profile_references(config):
        return [], []

    environments = context["environments"] or {}
    if not environments:
        return [], []

    errors: list[str] = []
    warnings: list[str] = []
    steps = _executable_steps(config)
    workflow_profile = (
        config.workflow.defaults.execution.profile
        if config.workflow.defaults.execution is not None
        else None
    )

    for environment_name in sorted(environments):
        environment = environments[environment_name]
        if environment is None:
            continue

        resolved: list[tuple[str, ExecutableStepBase, str, str]] = []
        for key, step in steps:
            step_profile = step.execution.profile if step.execution is not None else None
            profile_name = step_profile or workflow_profile or environment.document.default
            if profile_name is None:
                continue
            definition = environment.document.profiles.get(profile_name)
            if definition is None:
                continue
            resolved.append((key, step, profile_name, definition.backend))
            if isinstance(step, AgentDef):
                try:
                    _require_agent_backend_capability(
                        key,
                        definition.backend,
                        definition,
                        agent=step,
                        runtime=config.workflow.runtime,
                        root_provider_settings=(
                            root_runtime.provider if root_runtime is not None else None
                        ),
                    )
                except ConfigurationError as exc:
                    errors.append(f"environment '{environment_name}': {exc}")
            elif isinstance(step, MCPStepDef):
                try:
                    _require_mcp_backend_capability(key, definition.backend)
                except ConfigurationError as exc:
                    errors.append(f"environment '{environment_name}': {exc}")
            elif definition.backend != "local" and not isinstance(step, ScriptStepDef):
                errors.append(
                    f"Step '{key}' resolves to backend '{definition.backend}' in environment "
                    f"'{environment_name}', but this step requires the local backend."
                )
            if definition.docker is not None and isinstance(
                step, (AgentDef, MCPStepDef, ScriptStepDef)
            ):
                try:
                    _validate_docker_step_environment(definition.docker.env, step, config)
                except ConfigurationError as exc:
                    errors.append(f"Step '{key}' in environment '{environment_name}': {exc}")

        retained = config.workflow.workspace is not None and (
            config.workflow.workspace.persistence != "ephemeral"
        )
        consumer_types = (AgentDef, ScriptStepDef, MCPStepDef) if retained else (ScriptStepDef,)
        script_backends = {
            backend for _, step, _, backend in resolved if isinstance(step, consumer_types)
        }
        if "local" in script_backends and "docker" in script_backends:
            assignments = ", ".join(
                f"{key} ({backend})"
                for key, step, _, backend in resolved
                if isinstance(step, consumer_types) and backend in {"local", "docker"}
            )
            warnings.append(
                (
                    f"environment '{environment_name}' declares independent local/Docker "
                    f"file consumers: {assignments}. There is no filesystem synchronization "
                    "between realms; context JSON outputs are shared unchanged."
                )
                if retained
                else (
                    f"environment '{environment_name}' mixes local and docker script backends: "
                    f"{assignments}. Docker steps see the bundle snapshot collected "
                    "before the run, "
                    "not host filesystem mutations made by local steps."
                )
            )

        used_docker_profiles = {
            profile_name for _, _, profile_name, backend in resolved if backend == "docker"
        }
        explicit_users = {
            profile_name: docker.user
            for profile_name in sorted(used_docker_profiles)
            if (docker := environment.document.profiles[profile_name].docker) is not None
            and docker.user is not None
        }
        if len(set(explicit_users.values())) > 1:
            assignments = ", ".join(
                f"{profile_name} ({user})" for profile_name, user in explicit_users.items()
            )
            warnings.append(
                f"environment '{environment_name}' uses docker profiles with incompatible "
                f"explicit users: {assignments}. The workspace volume is staged once under "
                "the first resolved user, so later profile users may not be able to write it; "
                "align user across docker profiles or split them across runs or environments."
            )
        for profile_name in sorted(used_docker_profiles):
            definition = environment.document.profiles[profile_name]
            docker = definition.docker
            assert docker is not None
            prefix = f"docker profile '{profile_name}' in environment '{environment_name}'"
            if definition.inherit_control_environment is True:
                warnings.append(
                    f"{prefix} sets inherit_control_environment: true, forwarding the whole host "
                    "environment into container metadata visible to Docker daemon administrators; "
                    "remove the field or set it to false."
                )
            if docker.read_only and docker.tmpfs is False:
                warnings.append(
                    f"{prefix} sets read_only: true without tmpfs, which often breaks software "
                    "that writes temporary files; set tmpfs: true if the workload needs /tmp."
                )
            if docker.network == "host":
                warnings.append(
                    f"{prefix} uses network: host, which removes container network isolation and "
                    "is not portable to Docker Desktop or remote Docker daemons."
                )

    return errors, warnings


# Maximum depth for recursive sub-workflow validation to prevent infinite loops.
_MAX_SUBWORKFLOW_VALIDATION_DEPTH = 10


def _validate_subworkflow_refs(
    config: WorkflowConfig,
    workflow_path: Path | None,
    _visited: frozenset[tuple[int, int] | tuple[str, str]] | None = None,
    _depth: int = 0,
    _environment_context: _EnvironmentValidationContext | None = None,
    _root_runtime: RuntimeConfig | None = None,
    oci_files: OciWorkflowFiles | None = None,
    _oci_provider: ProviderName | None = None,
    _oci_marketplaces: frozenset[str] = frozenset(),
) -> tuple[list[str], list[str]]:
    """Validate all ``type: workflow`` agent references in *config*.

    For local paths, checks that the file exists. For registry references,
    fetches the workflow to the local cache and recursively validates the
    full composition tree. Cycle detection uses inode identity so that the
    same file referenced via different cases (on case-insensitive
    filesystems like macOS/Windows) or via symlinks resolves to the same
    canonical key.

    Args:
        config: The workflow configuration to validate.
        workflow_path: Path of the workflow file being validated (used as the
            base directory for relative sub-workflow paths).
        _visited: Set of already-visited canonical (st_dev, st_ino) tuples
            for cycle detection. Callers should leave this as ``None``; it is
            threaded through recursive calls.
        _depth: Current recursion depth (internal). When the depth reaches
            :data:`_MAX_SUBWORKFLOW_VALIDATION_DEPTH`, recursion stops and a
            warning is emitted so callers know the validation tree was
            truncated.
        _environment_context: Shared lazy environment-discovery cache from
            the root validation call.
        _root_runtime: The root workflow's runtime, whose provider settings
            and default model sub-workflow agents share at run time.
            Defaults to ``config``'s own runtime.

    Returns:
        Tuple of (error messages, warning messages).
    """
    if _visited is None:
        _visited = frozenset()
    if _root_runtime is None:
        _root_runtime = config.workflow.runtime

    errors: list[str] = []
    warnings: list[str] = []

    composed = oci_files is not None and oci_files.source.composition is not None
    if not composed and _depth >= _MAX_SUBWORKFLOW_VALIDATION_DEPTH:
        warnings.append(
            f"Sub-workflow validation depth limit "
            f"({_MAX_SUBWORKFLOW_VALIDATION_DEPTH}) reached; "
            "deeper sub-workflows were not validated. "
            "Reduce nesting or check for unintended cycles."
        )
        return errors, warnings

    base_dir = workflow_path.resolve().parent if workflow_path is not None else Path.cwd()

    # Collect the reference, diagnostic label, and inline invocation flag.
    candidates: list[tuple[str, str, bool]] = []
    for agent in config.agents:
        if isinstance(agent, WorkflowStepDef) and agent.workflow:
            candidates.append((agent.workflow, f"agent '{agent.name}'", False))
    for fe in config.for_each:
        agent = fe.agent
        if isinstance(agent, WorkflowStepDef) and agent.workflow:
            candidates.append(
                (agent.workflow, f"for_each group '{fe.name}' agent '{agent.name}'", True)
            )

    for workflow_ref, label, inline in candidates:
        child_files = None
        file_ref = False
        if oci_files is not None and workflow_path is not None:
            try:
                child = oci_files.child(workflow_path, workflow_ref)
            except ConfigurationError as exc:
                errors.append(f"{label}: {exc}")
                continue
            ref_errors = []
            if child is None:
                if composed and _environment_context is not None:
                    _environment_context["external_visits"] = (
                        _environment_context.get("external_visits", 0) + 1
                    )
                sub_path, file_ref, ref_errors = _resolve_subworkflow_ref_for_validation(
                    workflow_ref, label, base_dir, oci_external=True
                )
            else:
                sub_path, child_files = child.path, child.files
        else:
            sub_path, file_ref, ref_errors = _resolve_subworkflow_ref_for_validation(
                workflow_ref, label, base_dir
            )
        errors.extend(ref_errors)
        if sub_path is None:
            continue

        # Use inode identity (st_dev, st_ino) for cycle detection so that the
        # same file referenced via different cases (case-insensitive
        # filesystems) or different relative paths resolves to one key.
        packed_key = None
        canonical: tuple[int, int] | tuple[str, str]
        if composed and child_files is not None:
            packed_key = child_files.source.identity.pinned_ref, child_files.owner(sub_path)
            canonical = packed_key
        else:
            try:
                stat = sub_path.stat()
                canonical = (stat.st_dev, stat.st_ino)
            except OSError as exc:
                errors.append(f"{label}: cannot stat sub-workflow file '{sub_path}': {exc}")
                continue

        if canonical in _visited:
            errors.append(
                f"{label}: circular sub-workflow reference detected "
                f"('{workflow_ref}' → '{sub_path}' is already in the validation chain)"
            )
            continue

        warning_cache = (
            _environment_context.get("packed_warnings")
            if _environment_context is not None and packed_key is not None
            else None
        )
        cache_key = (*packed_key, _depth + 1, _oci_marketplaces) if packed_key is not None else None
        if warning_cache is not None and cache_key is not None and cache_key in warning_cache:
            warnings.extend(
                f"{label} → sub-workflow '{sub_path.name}': {w}" for w in warning_cache[cache_key]
            )
            continue
        external_before = (
            _environment_context.get("external_visits")
            if _environment_context is not None
            else None
        )

        # Recursively validate the sub-workflow.
        try:
            from conductor.config.loader import ConfigLoader, load_config

            sub_config = (
                _environment_context.get("packed_configs", {}).get(packed_key)
                if packed_key is not None and _environment_context is not None
                else None
            )
            if sub_config is None:
                sub_config = next(
                    (
                        node.config
                        for preflight in (
                            (_environment_context or {}).get("preflights", {}).values()
                        )
                        if preflight.collected is not None
                        for node in preflight.nodes
                        if node.path == sub_path or node.path.resolve() == sub_path
                    ),
                    None,
                )
            if sub_config is None:
                sub_config = (
                    ConfigLoader(oci_files=child_files).load(sub_path)
                    if child_files is not None
                    else load_config(sub_path)
                )
        except Exception as exc:
            errors.append(f"{label}: failed to load sub-workflow '{sub_path}': {exc}")
            continue

        try:
            # Thread _visited and _depth through validate_workflow_config so
            # nested sub-workflow validation also gets cycle detection.
            sub_warnings = validate_workflow_config(
                sub_config,
                workflow_path=sub_path,
                _visited_subworkflows=_visited | {canonical},
                _subworkflow_depth=_depth + 1,
                _environment_context=_environment_context,
                _root_runtime=_root_runtime,
                oci_files=child_files,
                _oci_provider=_oci_provider if child_files is not None else None,
                _inherited_oci_marketplaces=_oci_marketplaces
                if not inline or oci_files is not None or file_ref
                else frozenset(),
            )
            warnings.extend(f"{label} → sub-workflow '{sub_path.name}': {w}" for w in sub_warnings)
            if (
                warning_cache is not None
                and cache_key is not None
                and _environment_context is not None
                and _environment_context.get("external_visits") == external_before
            ):
                warning_cache[cache_key] = sub_warnings
        except ConfigurationError as exc:
            errors.append(f"{label}: sub-workflow '{sub_path.name}' failed validation: {exc}")

    return errors, warnings


def _validate_model_limit_coverage(
    config: WorkflowConfig,
    root_runtime: RuntimeConfig,
    *,
    is_subworkflow: bool,
) -> tuple[list[str], list[str]]:
    """Require a ``model_limits`` entry for every literal Copilot model selection.

    ``runtime.provider.model_limits`` is exhaustive when set: primary agents,
    validator graders and dialog turns (including for-each inline agents) on
    the Copilot provider configured by ``root_runtime`` must each select a
    listed model. Sub-workflows share the root's provider instance, so they
    are checked against the root's settings and default model. Templated
    selections are deferred to the run-time check in the Copilot provider.
    Extra entries are allowed, since dynamic and nested selections may use
    them.
    """
    errors: list[str] = []
    warnings: list[str] = []
    own = config.workflow.runtime.provider
    settings = root_runtime.provider
    if (
        is_subworkflow
        and own.model_limits is not None
        and own.model_limits != (settings.model_limits if settings.name == own.name else None)
    ):
        warnings.append(
            "runtime.provider.model_limits in a sub-workflow is ignored: sub-workflow agents "
            "share the root workflow's provider and use its runtime.provider.model_limits."
        )
    limits = settings.model_limits if settings.name == "copilot" else None
    if limits is None:
        return errors, warnings

    # Same fallback chain as the shared provider instance the registry builds.
    default_model = root_runtime.default_model or COPILOT_FALLBACK_MODEL
    uses: dict[str, list[str]] = {}
    agents = [a for a in config.agents if _is_llm_agent(a)] + [
        fe.agent for fe in config.for_each if _is_llm_agent(fe.agent)
    ]
    for agent in agents:
        if provider_type_for_agent(agent, settings.name) != "copilot":
            continue
        selections = [("agent", agent.model or default_model)]
        if agent.validator is not None:
            selections.append(("validator", agent.validator.model or agent.model or default_model))
        if agent.dialog is not None:
            selections.append(("dialog", agent.model or default_model))
        for role, model in selections:
            label = f"Agent '{agent.name}' {role}" if role != "agent" else f"Agent '{agent.name}'"
            if not is_jinja_template(model) and model not in limits:
                uses.setdefault(model, []).append(label)

    listed = ", ".join(sorted(limits))
    for model, labels in uses.items():
        errors.append(
            f"Copilot model '{model}' (used by {'; '.join(labels)}) has no entry in "
            f"runtime.provider.model_limits; when model_limits is set, every selected model "
            f"must be listed by exact ID (listed: {listed})."
        )
    return errors, warnings


def _resolve_subworkflow_ref_for_validation(
    workflow_ref: str,
    label: str,
    base_dir: Path,
    *,
    oci_external: bool = False,
) -> tuple[Path | None, bool, list[str]]:
    """Resolve a ``workflow:`` field value to a local path for validation.

    Mirrors the engine's ``_resolve_subworkflow_path`` but is synchronous and
    returns errors as a list rather than raising.

    Args:
        workflow_ref: The raw ``workflow:`` field value.
        label: Human-readable context for error messages.
        base_dir: Base directory for relative path resolution.
        oci_external: Skip file and sibling lookup for an explicit registry
            child of an OCI workflow; registry acquisition is unchanged.

    Returns:
        Resolved path (or None), whether a file reference selected it, and errors.
    """
    from conductor.registry.cache import auto_fetch_relative_workflow, resolve_and_fetch
    from conductor.registry.errors import RegistryError
    from conductor.registry.resolver import resolve_ref

    errors: list[str] = []

    # Step 1: check for an existing file beside the parent workflow first.
    candidate = base_dir / workflow_ref
    if not oci_external:
        candidate = candidate.resolve()
        if candidate.is_file():
            return candidate, True, errors

    # Step 1b: when the parent workflow lives inside a registry SHA cache,
    # try to auto-fetch a sibling workflow from the same registry. Mirrors
    # the engine's ``_resolve_subworkflow_path`` step 1b so that
    # ``conductor validate`` succeeds for the same cross-workflow refs
    # (e.g. ``../document-review/workflow.yaml``) that succeed at runtime.
    # Only attempts when the candidate looks like a file path (has
    # separators or a YAML extension) AND is not a registry ref
    # ('@' indicates named or ad-hoc registry syntax handled below).
    looks_like_file = "@" not in workflow_ref and (
        "/" in workflow_ref or "\\" in workflow_ref or candidate.suffix.lower() in {".yaml", ".yml"}
    )
    if looks_like_file and not oci_external:
        try:
            auto_fetched = auto_fetch_relative_workflow(candidate)
        except RegistryError as exc:
            errors.append(f"{label}: failed to auto-fetch sub-workflow '{workflow_ref}': {exc}")
            return None, False, errors
        if auto_fetched is not None and auto_fetched.is_file():
            return auto_fetched, True, errors

    try:
        resolved = resolve_ref(workflow_ref)
    except RegistryError as exc:
        errors.append(f"{label}: invalid sub-workflow reference '{workflow_ref}': {exc}")
        return None, False, errors

    if resolved.kind == "file":
        # File-path syntax but file does not exist.
        errors.append(f"{label}: sub-workflow file not found: '{candidate}'")
        return None, False, errors

    # Named registry or ad-hoc reference: fetch (uses cache; makes network
    # request on first access).
    try:
        sub_path = resolve_and_fetch(resolved)
    except RegistryError as exc:
        errors.append(f"{label}: failed to fetch sub-workflow '{workflow_ref}': {exc}")
        return None, False, errors

    return sub_path, False, errors


def _validate_template_references(
    config: WorkflowConfig,
    workflow_path: Path | None = None,
) -> tuple[list[str], list[str]]:
    """Validate Jinja2 template references across all agents and workflow output.

    Checks that:
    - ``{{ X.output.Y }}`` (and ``X.outputs``/``X.errors``) references resolve to a
      known agent, parallel group, or for-each group.
    - ``{{ workflow.input.X }}`` references resolve to a declared workflow input.
    - In explicit context mode, agents only reference inputs they have declared
      in their ``input:`` list (warning, not error).

    Uses Jinja2's AST so loop variables, ``{% set %}`` bindings, macro params, and
    string literals do not produce false positives.

    Args:
        config: The WorkflowConfig to validate.
        workflow_path: Optional path to the workflow file (currently unused;
            reserved for future ``!file`` cross-file scanning).

    Returns:
        Tuple of (error messages, warning messages).
    """
    del workflow_path  # reserved for future cross-file resolution

    errors: list[str] = []
    warnings: list[str] = []

    agent_names = {a.name for a in config.agents}
    parallel_names = {pg.name for pg in config.parallel}
    for_each_names = {fe.name for fe in config.for_each}
    all_names = agent_names | parallel_names | for_each_names
    workflow_input_names = set(config.workflow.input.keys())
    is_explicit = config.workflow.context.mode == "explicit"
    error_sources = frozenset(config.failure_routes)

    # Collect all agents including for-each inline agents.
    all_agents: list[tuple[StepDef, set[str]]] = []
    for agent in config.agents:
        all_agents.append((agent, all_names))
    for fe in config.for_each:
        all_agents.append((fe.agent, all_names))

    for agent, valid_names in all_agents:
        templates = _collect_template_strings(agent)

        # Extract declared input references for explicit-mode advisory checks,
        # tracking the namespace (agent ``.output``, group ``.outputs``, group
        # ``.errors``) separately. The same declaration set cannot suppress
        # warnings for a different namespace — declaring ``pg.errors`` must
        # not silence warnings about ``pg.outputs.*`` references and
        # vice-versa, because the engine only populates the declared
        # namespace into the agent's ctx (see ``_add_parallel_group_input``).
        #
        # Field-precision tracking (Gap A): ``set[str | None]`` values mean:
        #   - ``None`` in the set => the whole namespace was declared
        #     (e.g. ``a.output`` or ``g.outputs`` or ``g.outputs.m``). Any
        #     field/member reference on that root is allowed at runtime.
        #   - One or more strings => only those specific fields were declared
        #     (e.g. ``a.output.foo``); referencing a different field will
        #     fail at runtime.
        declared_workflow_inputs: set[str] = set()
        declared_agent_output_fields: dict[str, set[str | None]] = {}
        # Per (group, member) — only populated for ``.outputs`` declarations.
        # Member is ``None`` for the bare-group form ``g.outputs``.
        declared_group_output_member_fields: dict[tuple[str, str | None], set[str | None]] = {}
        # Group names that have ANY ``.outputs`` declaration (whole-group,
        # whole-member, or specific-field). Used for the "undeclared outputs"
        # warning so we don't recompute the set per template iteration.
        declared_groups_with_outputs: set[str] = set()
        # Set of group names with errors declared. The engine copies the
        # whole errors dict regardless of ``.member`` or ``.field`` suffixes
        # (see ``_add_parallel_group_input`` errors branch), so no field-
        # precision tracking is needed for errors.
        declared_group_errors: set[str] = set()
        # ``a.error[.kind|.message]`` declarations of on_failure sources;
        # ``None`` in the set means the whole error was declared.
        declared_agent_errors: dict[str, set[str | None]] = {}
        for ref in agent.input:
            match = INPUT_REF_PATTERN.match(ref.rstrip("?"))
            if not match:
                continue
            resolved = _resolve_input_ref(match, error_sources)
            if resolved.error_agent:
                declared_agent_errors.setdefault(resolved.error_agent, set()).add(
                    resolved.error_field
                )
            ref_agent = resolved.agent
            if ref_agent:
                # For explicit refs, ``field`` is the first component after
                # ``.output`` (or None for bare ``a.output``). For shorthand
                # refs it is the first component after the agent name.
                # Nested paths intentionally degrade to first-level advisory
                # precision.
                declared_agent_output_fields.setdefault(ref_agent, set()).add(resolved.field)
            ref_parallel = match.group("parallel")
            if ref_parallel:
                pg_kind = match.group("pg_kind")
                if pg_kind == "outputs":
                    pg_agent = match.group("pg_agent")
                    pg_field = match.group("pg_field")
                    # pg_agent is None for bare ``g.outputs``;
                    # pg_field is None for ``g.outputs.member`` (whole member).
                    declared_group_output_member_fields.setdefault(
                        (ref_parallel, pg_agent), set()
                    ).add(pg_field)
                    declared_groups_with_outputs.add(ref_parallel)
                else:  # pg_kind == "errors"
                    declared_group_errors.add(ref_parallel)
            ref_input = match.group("input")
            if ref_input:
                declared_workflow_inputs.add(ref_input)

        for source, template in templates:
            refs = _extract_template_refs(template)

            # Explicit-mode exclusions:
            # - human_gate and questions prompts render with the full
            #   accumulated context (engine uses
            #   ``WorkflowContext.get_for_template()`` which forces
            #   ``mode="accumulate"``), so they're never subject to
            #   explicit-mode warnings.
            # - script and workflow (sub-workflow) agents are excluded only for
            #   ``workflow.input`` references because the engine's
            #   ``_LOCAL_RENDER_AGENT_TYPES`` carve-out populates
            #   ``workflow.input`` for them regardless of context mode.
            #   Their ``agent.output`` references still require declaration —
            #   the engine raises ``KeyError`` via ``_add_explicit_input`` if
            #   an undeclared agent output is accessed.
            agent_output_warning_allowed = is_explicit and agent.type not in (
                "human_gate",
                "questions",
            )

            # --- Agent-output references (``a.output[.field]``) ---
            for ref_root, ref_fields in refs.agent_output_fields.items():
                if ref_root not in valid_names:
                    errors.append(
                        f"{source} references unknown agent '{ref_root}'. "
                        f"Available: {', '.join(sorted(valid_names))}"
                    )
                    continue
                if agent_output_warning_allowed and ref_root not in declared_agent_output_fields:
                    warnings.append(
                        f"{source} references '{ref_root}.output' but "
                        f"agent '{agent.name}' does not declare '{ref_root}.output' "
                        f"in its input: list (explicit context mode)"
                    )
                    continue
                # Field-precision (Gap A): warn when the template references a
                # field that wasn't declared. Skip the check entirely when the
                # declaration was for the whole output (``None`` in set).
                if not agent_output_warning_allowed:
                    continue
                declared_fields = declared_agent_output_fields[ref_root]
                if None in declared_fields:
                    continue
                declared_field_names = sorted(f for f in declared_fields if f)
                declared_list = ", ".join(f"{ref_root}.output.{f}" for f in declared_field_names)
                for ref_field in ref_fields:
                    if ref_field is None:
                        # Bare ``ref_root.output`` reference but only specific
                        # fields were declared — at runtime the engine only
                        # copies the declared fields into ctx, so the
                        # whole-output access will only see a partial dict.
                        warnings.append(
                            f"{source} references the whole '{ref_root}.output' "
                            f"object but agent '{agent.name}' only declares "
                            f"specific fields ({', '.join(declared_field_names)}) "
                            f"in its input: list. Declare '{ref_root}.output' (without "
                            f"a field) to access the whole output (explicit context mode)"
                        )
                        continue
                    if ref_field in _DICT_METHOD_NAMES:
                        continue
                    if ref_field not in declared_fields:
                        warnings.append(
                            f"{source} references '{ref_root}.output.{ref_field}' but "
                            f"agent '{agent.name}' only declares "
                            f"{declared_list} "
                            f"in its input: list (explicit context mode)"
                        )

            # --- Group-output references (``g.outputs[.member[.field]]``) ---
            # Skip the field-precision check for for-each groups because the
            # engine's ``_add_parallel_group_input`` copies the whole member
            # dict for dict-keyed for-each groups regardless of the declared
            # ``.field`` suffix (see context.py:
            # ``elif is_for_each_dict or len(remaining_parts) == 2``), so
            # field-precision warnings would be false positives.
            for (group, member), ref_fields in refs.group_member_fields.items():
                if group not in valid_names:
                    errors.append(
                        f"{source} references unknown agent '{group}'. "
                        f"Available: {', '.join(sorted(valid_names))}"
                    )
                    continue
                if agent_output_warning_allowed and group not in declared_groups_with_outputs:
                    warnings.append(
                        f"{source} references '{group}.outputs' but "
                        f"agent '{agent.name}' does not declare '{group}.outputs' "
                        f"in its input: list (explicit context mode)"
                    )
                    continue
                if not agent_output_warning_allowed:
                    continue
                if member is None or group in for_each_names:
                    continue
                # Skip if the whole group's outputs are declared (bare
                # ``g.outputs`` covers all members).
                if declared_group_output_member_fields.get((group, None)) is not None:
                    continue
                declared_fields = declared_group_output_member_fields.get((group, member))
                if declared_fields is None or None in declared_fields:
                    # Either the member isn't declared at all (will be
                    # surfaced by the undeclared warning) or the whole
                    # member is declared (any field is OK).
                    continue
                declared_field_names = sorted(f for f in declared_fields if f)
                declared_list = ", ".join(
                    f"{group}.outputs.{member}.{f}" for f in declared_field_names
                )
                for ref_field in ref_fields:
                    if ref_field is None or ref_field in _DICT_METHOD_NAMES:
                        continue
                    if ref_field not in declared_fields:
                        warnings.append(
                            f"{source} references "
                            f"'{group}.outputs.{member}.{ref_field}' but "
                            f"agent '{agent.name}' only declares "
                            f"{declared_list} "
                            f"in its input: list (explicit context mode)"
                        )

            # --- Group-error references (``g.errors``) ---
            for group in refs.group_error_refs:
                if group not in valid_names:
                    errors.append(
                        f"{source} references unknown agent '{group}'. "
                        f"Available: {', '.join(sorted(valid_names))}"
                    )
                    continue
                if agent_output_warning_allowed and group not in declared_group_errors:
                    warnings.append(
                        f"{source} references '{group}.errors' but "
                        f"agent '{agent.name}' does not declare '{group}.errors' "
                        f"in its input: list (explicit context mode)"
                    )

            # --- Failure references (``a.error[.kind|.message]``) ---
            for ref_root, ref_fields in refs.agent_error_fields.items():
                if ref_root not in valid_names:
                    # Not a step: a loop variable or other runtime-injected
                    # name whose ``error`` field is ordinary data.
                    continue
                if ref_root not in error_sources:
                    warnings.append(
                        f"{source} references '{ref_root}.error', but '{ref_root}' does not "
                        f"declare on_failure, so '{ref_root}.error' is never set. Use "
                        f"'{ref_root}.output.error' to read an output field named 'error'"
                    )
                    continue
                unknown = sorted(f for f in ref_fields if f is not None and f not in _ERROR_FIELDS)
                for ref_field in unknown:
                    warnings.append(
                        f"{source} references '{ref_root}.error.{ref_field}', but a failure "
                        "exposes only 'kind' and 'message'"
                    )
                if not agent_output_warning_allowed:
                    continue
                declared = declared_agent_errors.get(ref_root)
                if declared is None:
                    warnings.append(
                        f"{source} references '{ref_root}.error' but agent '{agent.name}' does "
                        f"not declare '{ref_root}.error' in its input: list (explicit context "
                        "mode)"
                    )
                    continue
                if None in declared:
                    continue
                for ref_field in sorted(ref_fields, key=lambda f: f or ""):
                    undeclared_field = ref_field in _ERROR_FIELDS and ref_field not in declared
                    if ref_field is None or undeclared_field:
                        shown = f"{ref_root}.error" + (f".{ref_field}" if ref_field else "")
                        warnings.append(
                            f"{source} references '{shown}' but agent '{agent.name}' only "
                            "declares "
                            + ", ".join(
                                f"{ref_root}.error.{f}" for f in sorted(f for f in declared if f)
                            )
                            + " in its input: list (explicit context mode)"
                        )

            for input_name in refs.workflow_inputs:
                if workflow_input_names and input_name not in workflow_input_names:
                    # Only error when inputs ARE declared — workflows without
                    # input: blocks may use workflow.input conditionally.
                    errors.append(
                        f"{source} references unknown workflow input '{input_name}'. "
                        f"Declared inputs: {', '.join(sorted(workflow_input_names))}"
                    )
                elif (
                    is_explicit
                    and agent.type
                    not in (
                        "script",
                        "set",
                        "workflow",
                        "human_gate",
                        "questions",
                        "wait",
                        "mcp",
                        "decision",
                    )
                    and input_name not in declared_workflow_inputs
                ):
                    warnings.append(
                        f"{source} references 'workflow.input.{input_name}' but "
                        f"agent '{agent.name}' does not declare "
                        f"'workflow.input.{input_name}' in its input: list "
                        f"(explicit context mode)"
                    )

    # Check workflow output templates.
    if config.output:
        for field, template in config.output.items():
            refs = _extract_template_refs(template)
            for ref_name in refs.agent_refs:
                if ref_name not in all_names:
                    errors.append(
                        f"Workflow output '{field}' references unknown agent '{ref_name}'"
                    )
            for ref_name in sorted(set(refs.agent_error_fields) & all_names - error_sources):
                warnings.append(
                    f"Workflow output '{field}' references '{ref_name}.error', but "
                    f"'{ref_name}' does not declare on_failure, so '{ref_name}.error' is "
                    "never set"
                )
            for input_name in refs.workflow_inputs:
                if workflow_input_names and input_name not in workflow_input_names:
                    errors.append(
                        f"Workflow output '{field}' references unknown "
                        f"workflow input '{input_name}'"
                    )

    return errors, warnings


# ---------------------------------------------------------------------------
# Provider capability cross-checks (issue #241)
# ---------------------------------------------------------------------------


def _is_llm_agent(agent: StepDef) -> TypeGuard[AgentDef]:
    return isinstance(agent, AgentDef)


def _project_tier_enabled(config: WorkflowConfig, agent: AgentDef) -> bool:
    """True iff this agent's session will enable the ``project`` settings tier.

    ``settings_dir`` feeds the ``project`` tier and nothing else, so any tier
    is not enough: ``user`` reads ``~/.claude`` and ``local`` is cwd-bound, so
    neither can make a ``settings_dir``'s skills discoverable. A per-agent
    ``skills: []`` opts the agent out of the tiers entirely
    (``claude_agent_sdk.py::execute`` computes ``effective_sources`` that way),
    so the check is per agent rather than per workflow.

    ``runtime.provider`` is either the bare string shorthand (no tiers, by
    definition) or a ``ProviderSettings`` carrying ``setting_sources``.
    """
    if agent.skills == []:
        return False
    provider = config.workflow.runtime.provider
    return "project" in (getattr(provider, "setting_sources", None) or [])


def _claude_agent_sdk_native_tools(config: WorkflowConfig) -> str:
    """The ``native_tools`` a ``claude-agent-sdk`` agent will actually run under.

    Mirrors ``ProviderRegistry``: the workflow-level ``runtime.provider``
    settings reach a provider only when that provider *is* the workflow
    default, so an agent that overrides onto ``claude-agent-sdk`` gets no
    settings and therefore the secure fallback — ``"none"``, the same value
    ``create_provider`` uses when ``provider_settings`` is ``None``.
    """
    provider = config.workflow.runtime.provider
    if provider.name == "claude-agent-sdk" and provider.native_tools is not None:
        return provider.native_tools
    return "none"


def _claude_agent_sdk_denies_unapproved(config: WorkflowConfig, agent: AgentDef) -> bool:
    """True iff this claude-agent-sdk agent runs with no built-in tools.

    Mirrors ``ClaudeAgentSdkProvider._resolve_tool_config``: an explicit
    ``tools: []``, or an omitted ``tools:`` under ``native_tools: none``,
    yields an empty built-in set under ``dontAsk`` — the one mode in which
    declared MCP servers are pre-approved by name. A non-empty allowlist is
    refused elsewhere and is not this predicate's concern.
    """
    if agent.tools == []:
        return True
    return agent.tools is None and _claude_agent_sdk_native_tools(config) == "none"


def _resolved_provider_name(agent: AgentDef, default: str) -> str:
    """The provider name an agent will actually use at runtime.

    Honors the per-agent ``provider:`` override and falls back to the
    workflow-level default.
    """
    return provider_type_for_agent(agent, default)


def _references_loop_variable(template: str, loop_var: str) -> bool:
    """Whether ``template`` actually reads a for-each loop variable.

    Parsed rather than substring-matched, because both halves of a substring
    scan are wrong in opposite directions. ``_index`` and ``_key`` occur inside
    ordinary path segments — ``/var/lib/search_index``, ``/srv/api_key`` — so a
    bare scan reports per-item variation that is not there; and a literal
    ``{{ item`` scan matches only the spacings it enumerates, missing
    ``{{- item }}`` while still matching an unrelated expression that merely
    mentions the name, such as ``{{ workflow.input.api_key }}``.

    Args:
        template: The raw (unrendered) string to inspect.
        loop_var: The group's ``as:`` name, e.g. ``item``.

    Returns:
        True when the template reads ``loop_var``, ``_index`` or ``_key``.
    """
    if "{{" not in template and "{%" not in template:
        return False
    try:
        undeclared = meta.find_undeclared_variables(_JINJA_ENV.parse(template))
    except (jinja2.TemplateSyntaxError, jinja2.TemplateAssertionError):
        # A template that will not parse cannot be shown to vary per item, and
        # this feeds a safety check — so report "no", the conservative answer.
        # The malformed template itself is reported elsewhere, at render time.
        return False
    return bool(undeclared & {loop_var, "_index", "_key"})


def _effective_working_dir(agent: AgentDef, config: WorkflowConfig) -> str | None:
    """Return the (unrendered) working directory ``agent`` runs in, if declared."""
    return agent.working_dir or config.workflow.runtime.working_dir


def _copilot_session_key_access_errors(config: WorkflowConfig, default_provider: str) -> list[str]:
    """Refuse a Copilot ``session_key`` shared by agents with different access.

    A continued Copilot session can keep the tools, MCP servers and skills it
    was created with, so every agent sharing one ``(session_key, working_dir)``
    must declare the same tools, skills and plugins. Prompt, system prompt and
    model may differ: each resume re-sends them. A resume cannot clear the
    reasoning effort, so either all of them set one or none does, nor a Fusion or
    Auto tier, so once one agent sets a tier every routed agent must. The provider
    enforces the same rules at run time, where sub-workflows are visible too.

    Args:
        config: The workflow being validated.
        default_provider: Provider of agents that do not override it.

    Returns:
        One error per difference from the first agent on the same session.
    """
    errors: list[str] = []
    runtime = config.workflow.runtime
    first_by_slot: dict[tuple[str, str | None], tuple[str, object]] = {}
    effort_by_slot: dict[tuple[str, str | None], tuple[str, bool]] = {}
    tiered_by_slot: dict[tuple[str, str | None], str] = {}
    untiered: list[tuple[tuple[str, str | None], str]] = []
    for agent in [*config.agents, *(fe.agent for fe in config.for_each)]:
        if not _is_llm_agent(agent) or agent.session_key is None:
            continue
        if _resolved_provider_name(agent, default_provider) != "copilot":
            continue
        tools = agent.tools if agent.tools is not None else config.tools
        skills = agent.skills if agent.skills is not None else runtime.skills
        plugins = agent.plugins if agent.plugins is not None else runtime.plugins
        access = (
            # ``None`` is the CLI's default catalog, distinct from ``[]``.
            None if agent.tools is None and not config.tools else sorted(tools),
            sorted(skills),
            sorted(plugin.model_dump_json() for plugin in plugins),
        )
        slot = (agent.session_key, _effective_working_dir(agent, config))
        first_name, first_access = first_by_slot.setdefault(slot, (agent.name, access))
        if first_access != access:
            errors.append(
                f"Agent '{agent.name}' shares session_key '{agent.session_key}' with "
                f"agent '{first_name}' on the copilot provider, but their tools, skills or "
                f"plugins differ. A continued Copilot session can keep the access it was "
                f"created with, so agents sharing a key must declare the same tools, "
                f"skills and plugins (prompt, system prompt and model may differ). Align "
                f"them, or give the agents different session_key values."
            )
        sets_effort = agent.reasoning is not None or runtime.default_reasoning_effort is not None
        first_name, first_sets_effort = effort_by_slot.setdefault(slot, (agent.name, sets_effort))
        if first_sets_effort != sets_effort:
            errors.append(
                f"Agent '{agent.name}' shares session_key '{agent.session_key}' with "
                f"agent '{first_name}' on the copilot provider, but only one of them sets "
                f"reasoning.effort. A continued Copilot session keeps the effort of the "
                f"earlier agent when the next one sets none. Set reasoning.effort on both "
                f"or on neither, or give the agents different session_key values."
            )
        model = agent.model or runtime.default_model
        default_tier = (runtime.default_fusion_tier and is_fusion_model(model)) or (
            runtime.default_auto_tier and is_auto_model(model)
        )
        if agent.fusion_tier or agent.auto_tier or default_tier:
            tiered_by_slot.setdefault(slot, agent.name)
        elif accepts_routing_tier(model):
            untiered.append((slot, agent.name))
    errors.extend(
        f"Agent '{name}' shares session_key '{slot[0]}' with agent '{tiered_by_slot[slot]}' "
        f"on the copilot provider, but sets no fusion_tier or auto_tier while the other "
        f"agent sets one. A continued Copilot session keeps that tier. Set a tier on both, "
        f"or give the agents different session_key values."
        for slot, name in untiered
        if slot in tiered_by_slot
    )
    return errors


def _validate_provider_capabilities(
    config: WorkflowConfig,
    workflow_path: Path | None = None,
    *,
    oci_files: OciWorkflowFiles | None = None,
    oci_provider: ProviderName | None = None,
    unavailable_oci_marketplaces: frozenset[str] = frozenset(),
) -> tuple[list[str], list[str]]:
    """Cross-check workflow features against each provider's declared capabilities.

    Returns a ``(errors, warnings)`` tuple. Errors block ``conductor validate``;
    warnings print but don't fail. The matrix is documented in
    ``docs/providers/experimental.md`` (see also #241 for design rationale):

    * Silently-dropped features (mcp_servers, tools allowlist,
      reasoning effort, structured output, max_session_seconds) → **error**.
    * Concurrency unsafety in a parallel group → **error**. Same in a
      ``for_each`` group ONLY when its ``max_concurrent > 1`` (a serial
      ``for_each`` is effectively sequential).
    * Experimental + ``structured_output: "prompt_injection"`` + declared
      ``output:`` schema → **warning** (works, may be flaky).
    * Stable providers with ``prompt_injection`` do NOT trigger the warning;
      they are assumed to have earned that behavior through tests and docs.

    Capabilities are resolved lazily without instantiating providers so this
    runs cleanly in environments without API keys / network.

    Args:
        config: The workflow configuration to check.
        workflow_path: Path of the workflow file, used as the base directory
            for relative skill paths. When ``None``, checks needing the
            filesystem are skipped with a warning rather than falling back to
            ``Path.cwd()`` as ``_validate_subworkflow_refs`` does — resolving
            a skill path against an arbitrary working directory would report
            failures that say nothing about the workflow.
    """
    errors: list[str] = []
    warnings: list[str] = []

    default_provider = oci_provider or config.workflow.runtime.provider.name
    oci_owner = (
        oci_files.owner(workflow_path)
        if oci_files is not None and workflow_path is not None
        else None
    )
    workflow_mcp_servers = config.workflow.runtime.mcp_servers
    # Workflow-wide reasoning-effort / session-timeout defaults. Bound at the
    # top of the function — above the nested helpers that consume them — so
    # ``_check_agent_capabilities`` (which reads ``runtime_default_effort`` as a
    # closure free-variable) can never be invoked before the name is assigned,
    # no matter where future call sites are added.
    runtime_default_effort = config.workflow.runtime.default_reasoning_effort
    runtime_default_model = config.workflow.runtime.default_model
    runtime_max_session_seconds = config.workflow.runtime.max_session_seconds
    runtime_idle_timeout_seconds = config.workflow.runtime.idle_timeout_seconds
    runtime_max_idle_recovery_attempts = config.workflow.runtime.max_idle_recovery_attempts
    runtime_working_dir = config.workflow.runtime.working_dir
    runtime_skills = config.workflow.runtime.skills
    skill_limits = config.workflow.runtime.skill_injection
    discovery = config.workflow.runtime.skill_discovery
    runtime_temperature = config.workflow.runtime.temperature
    skill_base_dir = workflow_path.resolve().parent if workflow_path is not None else None
    # Keyed by (entries, discovery sources, discovery excludes), so agents
    # sharing a skill list resolve once but an agent that overrides the list
    # (and so opts out of discovery) cannot collide with one that inherits it.
    # A ``str`` value is a cached resolution failure.
    skill_cache: dict[
        tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]], list[ResolvedSkill] | str
    ] = {}
    runtime_plugins = config.workflow.runtime.plugins
    # Keyed by the entries themselves (name plus the three component
    # switches) *and* the requesting provider's plugin flavor: resolving a
    # plugin walks its skills tree and parses every agent definition it
    # ships, and two agents on different providers naming the same entry
    # list can resolve to different builds (issue #497) — sharing one
    # cache slot between them served the first agent's provider's answer
    # to the second. A ``str`` value is a cached failure.
    plugin_cache: dict[
        tuple[tuple[tuple[str, bool, bool, bool], ...], PluginFlavor | None],
        list[ResolvedPlugin] | str | _DeferredPluginCheck,
    ] = {}
    (
        plugin_marketplaces,
        plugin_source_problems,
        plugin_source_errors,
        unavailable_sources,
    ) = (
        _resolve_declared_sources(config, skill_base_dir)
        if oci_files is None
        else ({}, [], [], set())
    )
    warnings.extend(plugin_source_problems)
    errors.extend(plugin_source_errors)

    # Cache per provider name so we don't re-resolve for every agent.
    cache: dict[str, ProviderCapabilities] = {}

    def _caps_for(name: str) -> ProviderCapabilities | None:
        if name not in cache:
            try:
                cache[name] = get_capabilities(name)
            except (KeyError, AttributeError) as exc:
                # The provider is unknown to the resolver OR declares no
                # CAPABILITIES. Surface as an error so the user knows
                # capability cross-checks were skipped for this provider.
                errors.append(
                    f"Provider '{name}' has no declared ProviderCapabilities "
                    f"(see issue #241): {exc}"
                )
                cache[name] = None  # type: ignore[assignment]
        return cache.get(name)

    def _check_agent_tools(agent: AgentDef, provider_name: str, caps: ProviderCapabilities) -> None:
        """Tools-capability cross-check shared by top-level and for_each agents.

        Three failure modes against a non-passthrough provider:

        * Explicit non-empty ``tools:`` — a declared allowlist the provider
          cannot honor; silently granting different tools is a security
          regression.
        * Explicit ``tools: []`` against a provider that still forwards the
          full workflow-level MCP server set regardless of the per-agent list
          (``capabilities.mcp_tools=True`` alongside
          ``workflow_tools_passthrough=False`` — ``aca``, whose in-container
          runner attaches every configured MCP server unconditionally, and
          ``claude-agent-sdk``, where ``tools: []`` disables only the built-in
          CLI tools — bar the ``Skill`` loader when the agent declares
          skills). There is no allowlist value, empty or not, those
          providers can honor, so ``tools: []`` would misleadingly pass
          validation while every MCP tool stays attached. This only applies
          when the workflow actually declares ``mcp_servers``: with nothing to
          forward, ``tools: []`` genuinely disables all tools and stays valid
          regardless of ``mcp_tools``.
        * Omitted ``tools:`` + non-empty workflow-level ``tools:`` — the agent
          inherits that list at runtime (``resolve_agent_tools`` returns a copy)
          and hits the same refusal mid-run (now a ``resolves to tools=[...]``
          ``ProviderError``) rather than failing fast at validate.
        """
        if agent.tools is not None and not caps.workflow_tools_passthrough:
            if agent.tools:
                errors.append(
                    f"Agent '{agent.name}' declares tools={agent.tools!r} but provider "
                    f"'{provider_name}' does not honor per-agent tool allowlists "
                    f"(capabilities.workflow_tools_passthrough=False). Silently "
                    f"granting different tools than declared is a security regression."
                )
            elif caps.mcp_tools and workflow_mcp_servers:
                errors.append(
                    f"Agent '{agent.name}' declares 'tools: []' to disable all tools, but "
                    f"provider '{provider_name}' forwards the full configured MCP server "
                    f"set unconditionally (capabilities.mcp_tools=True, "
                    f"workflow_tools_passthrough=False) — there is no way to disable "
                    f"tools for this provider yet. Remove 'tools: []' or the workflow's "
                    f"'mcp_servers:' entirely."
                )
        elif agent.tools is None and config.tools and not caps.workflow_tools_passthrough:
            errors.append(
                f"Agent '{agent.name}' omits 'tools:' and would inherit the "
                f"workflow-level tools={config.tools!r}, but provider "
                f"'{provider_name}' does not honor tool allowlists "
                f"(capabilities.workflow_tools_passthrough=False). Remove the "
                f"workflow-level 'tools:' so omitting 'tools:' falls back to the "
                f"provider's own built-in tool policy, or set this agent's "
                f"'tools: []' to disable the built-in tools."
            )

        if provider_name == "claude-agent-sdk" and workflow_mcp_servers:
            _check_mcp_permission_names(agent, workflow_mcp_servers, "runtime.mcp_servers")

    def _check_mcp_permission_names(
        agent: AgentDef, server_names: Iterable[str], origin: str
    ) -> None:
        """Refuse MCP server names that cannot form an unambiguous permission rule.

        The static half of ``ClaudeAgentSdkProvider._mcp_permission_rules``,
        which refuses the same names at run time. Only relevant when the agent
        runs with no built-in tools: that is the one mode in which each
        declared server is pre-approved as ``mcp__<server>__*``, and those
        rules are ``__``-delimited and ``,``-joined into one ``--allowedTools``
        value, so a name carrying a delimiter would split into extra rules.
        Under ``native_tools: claude_code`` no rule is built, and the name is
        harmless to permissions.
        """
        if not _claude_agent_sdk_denies_unapproved(config, agent):
            return
        from conductor.plugins.manifest import MCP_PERMISSION_SAFE_NAME

        for name in server_names:
            if not MCP_PERMISSION_SAFE_NAME.match(name):
                errors.append(
                    f"Agent '{agent.name}': MCP server name {name!r} (from {origin}) "
                    f"cannot be granted a permission rule on claude-agent-sdk. With no "
                    f"built-in tools each declared server is pre-approved as "
                    f"'mcp__<server>__*', and these rules are delimited by '__' and "
                    f"joined with ',', so this name could split into a rule naming a "
                    f"different server or granting tools the workflow never declared. "
                    f"Rename it using only letters, digits, '-' and single '_' "
                    f"characters, not starting or ending with '_'. A '.' is not "
                    f"allowed: the CLI rewrites it to '_' when it builds tool names, "
                    f"so a dotted rule would never match."
                )

    def _check_agent_skills(
        agent: AgentDef, provider_name: str, caps: ProviderCapabilities
    ) -> None:
        """Resolve an agent's effective skills and check them against its provider.

        Three failure classes, all of which otherwise leave the agent running
        without the knowledge its author asked for:

        * The entry does not resolve — unknown built-in name, missing path, or
          a directory holding no ``SKILL.md``.
        * The resolved ``SKILL.md`` has broken or incomplete frontmatter. Both
          Copilot and Claude Code skip such a skill *silently*, so this is the
          only place a user finds out.
        * The provider cannot deliver it: ``claude-agent-sdk`` has no bare
          skill-directory surface, so a skill outside a Claude Code plugin is
          unreachable there even though Copilot loads it fine.

        Eager-injection providers additionally get the ``runtime.skill_injection``
        budget applied here, so an oversized preamble is reported before a run
        starts rather than on first execution.

        Discovered skills are held to a laxer standard than declared ones: a
        skill the author never named should not fail their workflow, so one
        ``claude-agent-sdk`` cannot load is a warning and a skip. The one
        exception is a provider with no native skill surface at all
        (``claude``, ``hermes``) — skipping there would drop the entire
        discovered set, so the combination is refused outright below. That
        asymmetry is the same one :mod:`conductor.skills.discovery` applies to
        broken manifests.
        """
        overridden = agent.skills is not None
        # Repeat the ``is not None`` rather than reusing ``overridden``: the
        # type checker does not narrow through an intermediate boolean.
        entries = list(agent.skills) if agent.skills is not None else list(runtime_skills)
        # Discovery joins the workflow-level default set, so an agent that
        # declares its own ``skills:`` overrides it along with runtime.skills.
        discovery_on = discovery.is_enabled and not overridden
        # A provider that declares skills=False already produced an error
        # above; re-reporting resolution failures for it would be noise.
        if (not entries and not discovery_on) or not caps.skills:
            return

        if discovery_on and oci_files is not None:
            errors.append(
                f"Agent '{agent.name}': OCI does not support project or personal discovery."
            )
            return

        if discovery_on and uses_native_skills(provider_name) is False:
            # Eager injection prepends every skill body to every call, and a
            # discovered set is unbounded and machine-dependent — the measured
            # set on a developer machine is several times the default budget.
            # There is no limit to tune that makes this work, so refuse the
            # combination rather than fail on first execution.
            errors.append(
                f"Agent '{agent.name}' uses provider '{provider_name}', which has no "
                f"native skill surface, but 'runtime.skill_discovery' is enabled "
                f"(sources={discovery.sources!r}). Discovered skills would be "
                f"injected in full into every prompt, and the discovered set varies "
                f"by machine, so its size cannot be bounded. Name the skills you "
                f"want in 'runtime.skills' (or this agent's 'skills:'), or run this "
                f"agent on a provider with progressive disclosure (copilot, "
                f"claude-agent-sdk)."
            )
            return

        # Only *relative* entries need a base directory. ``~/skills`` becomes
        # absolute under expanduser(), so it is checkable too — narrowing here
        # rather than on is_path_entry() keeps absolute entries validated
        # instead of silently waved through.
        unresolvable = [
            entry
            for entry in entries
            if is_path_entry(entry) and not Path(entry).expanduser().is_absolute()
        ]
        if skill_base_dir is None and unresolvable:
            # Every other skip in this function has a second reporting path;
            # this one has none, so say so rather than returning mute. Same
            # don't-return-mute pattern as ``_caps_for``, at warning severity
            # rather than error because the skill is still resolved at run time.
            warnings.append(
                f"Agent '{agent.name}': relative skill path(s) {sorted(unresolvable)!r} "
                "were not checked because no workflow file path was supplied, so there "
                "is no base directory to resolve them against. They are still resolved "
                "at run time."
            )
            return

        sources = tuple(discovery.sources) if discovery_on else ()
        exclude = tuple(discovery.exclude) if discovery_on else ()
        key = (tuple(entries), sources, exclude)
        if key not in skill_cache:
            try:
                skill_cache[key] = (
                    oci_files.skills(oci_owner, entries)
                    if oci_files is not None and oci_owner is not None
                    else resolve_effective_skills(
                        list(entries),
                        sources=sources,
                        exclude=exclude,
                        base_dir=skill_base_dir,
                        on_warning=warnings.append,
                    )
                )
            except (SkillError, ConfigurationError) as exc:
                skill_cache[key] = str(exc)
        resolved = skill_cache[key]
        if isinstance(resolved, str):
            errors.append(f"Agent '{agent.name}': {resolved}")
            return

        if provider_name == "claude-agent-sdk":
            for item in resolved:
                _check_claude_agent_sdk_skill(agent, item)

        # Only the eager-injection providers reach this; the claude-agent-sdk
        # drops above cannot affect it, since that provider is native.
        if uses_native_skills(provider_name) is False:
            _check_skill_injection_budget(agent, provider_name, resolved)

    def _check_agent_plugins(
        agent: AgentDef, provider_name: str, caps: ProviderCapabilities
    ) -> None:
        """Resolve an agent's effective plugins and check them against its provider.

        Plugins are strict throughout — there is no discovered counterpart to
        be lenient about. Every entry was written by the author, so a plugin
        that is missing, ambiguous, or broken is an error rather than a skip.

        Two provider-shaped failures are reported here rather than at run
        time, when the agent would already be mid-flight:

        * The provider cannot load plugins at all. Unlike skills there is no
          eager-injection fallback, so the plugin would arrive with only the
          component that happens to work.
        * ``claude-agent-sdk`` cannot honour ``agents: false`` for a plugin
          whose skills are enabled. Its only skill surface is registering the
          plugin root, which the SDK documents as also providing "custom
          commands, agents, skills, and hooks" — with a filter for skills and
          none for the rest. Granting more than the workflow declared is the
          same regression that justifies refusing a narrowed per-server
          ``tools:`` filter on that provider, so the combination is refused.
        """
        entries = list(agent.plugins) if agent.plugins is not None else list(runtime_plugins)
        if not entries:
            return

        if not caps.plugins:
            named = ", ".join(repr(entry.name) for entry in entries)
            errors.append(
                f"Agent '{agent.name}' declares plugins ({named}) but provider "
                f"'{provider_name}' cannot load them (capabilities.plugins=False). "
                f"A plugin's subagents and MCP servers have no equivalent there, so "
                f"it would run with only part of what the plugin ships. Reference "
                f"the plugin's skills directly with 'skills:' (by path), opt out "
                f"with 'plugins: []', or override the agent to 'copilot' or "
                f"'claude-agent-sdk'."
            )
            return

        if requires_plugin_root_for_skills(provider_name):
            for entry in entries:
                if entry.skills and not entry.agents:
                    errors.append(
                        f"Agent '{agent.name}': plugin {entry.name!r} sets "
                        f"'agents: false' with skills enabled, which provider "
                        f"'claude-agent-sdk' cannot honour — its only skill surface "
                        f"is registering the plugin root, which also contributes "
                        f"every subagent the plugin ships. Set 'skills: false' as "
                        f"well, drop 'agents: false', or run this agent on 'copilot'."
                    )

        if skill_base_dir is None:
            relative = [
                entry.name
                for entry in entries
                if is_path_entry(entry.name) and not Path(entry.name).expanduser().is_absolute()
            ]
            if relative:
                warnings.append(
                    f"Agent '{agent.name}': relative plugin path(s) {sorted(relative)!r} "
                    "were not checked because no workflow file path was supplied, so "
                    "there is no base directory to resolve them against. They are still "
                    "resolved at run time."
                )
                # Drop only the entries that cannot be resolved and check the
                # rest. Returning here let one un-anchorable relative path
                # silence the MCP-clash and dropped-component checks for every
                # other plugin the agent named.
                entries = [entry for entry in entries if entry.name not in set(relative)]
                if not entries:
                    return

        flavor = caps.plugin_flavor
        key = (tuple((e.name, e.skills, e.agents, e.mcp) for e in entries), flavor)
        if key not in plugin_cache:
            try:
                plugin_cache[key] = resolve_plugins(
                    entries,
                    base_dir=skill_base_dir,
                    marketplaces=plugin_marketplaces,
                    # Only the *deferred* sources, not every declared name. A
                    # source that failed because it is broken must report as
                    # broken; telling the user to fetch it would prescribe a
                    # command that fails on the same input.
                    declared_sources=unavailable_sources,
                    on_warning=warnings.append,
                    flavor=flavor,
                    manifest_reader=oci_files.plugin_reader(oci_owner, flavor)
                    if oci_files is not None and oci_owner is not None
                    else None,
                    unavailable_inherited=unavailable_oci_marketplaces,
                )
            except PluginSourceUnavailableError as exc:
                # The one plugin failure that is not a problem with the
                # workflow: the source is declared and well-formed, and
                # ``conductor run`` will fetch it. Erroring here would make
                # ``conductor validate`` fail on a freshly cloned repository
                # for a workflow that runs perfectly. Kept as a *deferred*
                # marker rather than a plain warning so the message can say
                # which checks were skipped — reporting "valid" when whole
                # categories of check never ran would be the worse lie.
                plugin_cache[key] = _DeferredPluginCheck(str(exc))
            except (PluginError, SkillError, ConfigurationError) as exc:
                plugin_cache[key] = str(exc)
        resolved = plugin_cache[key]
        if isinstance(resolved, _DeferredPluginCheck):
            warnings.append(
                f"Agent '{agent.name}': {resolved.reason} Its plugins were not "
                "checked here, so MCP server name clashes and dropped components "
                "will surface at run time instead."
            )
            return
        if isinstance(resolved, str):
            errors.append(f"Agent '{agent.name}': {resolved}")
            return

        for plugin in resolved:
            _report_dropped_components(agent, plugin, provider_name)
            for server in plugin.mcp_servers:
                if server in config.workflow.runtime.mcp_servers:
                    errors.append(
                        f"Agent '{agent.name}': plugin {plugin.source!r} declares an "
                        f"MCP server named {server!r}, which the workflow also "
                        f"declares in 'runtime.mcp_servers'. The server name prefixes "
                        f"the tool names the model sees, so it must be unique. Rename "
                        f"the workflow's server, or set 'mcp: false' on the plugin."
                    )

        if provider_name == "claude-agent-sdk":
            plugin_servers = [server for plugin in resolved for server in plugin.mcp_servers]
            # The plugin half of `_check_agent_tools`' `tools: []` + MCP rule,
            # which only sees `runtime.mcp_servers`. The provider refuses the
            # merged map at run time; without this, validate would pass a
            # config `conductor run` then rejects. Skipped when the workflow
            # rule already fired, so one mistake is reported once.
            if agent.tools == [] and plugin_servers and not workflow_mcp_servers:
                errors.append(
                    f"Agent '{agent.name}' declares 'tools: []' to disable all tools, "
                    f"but its plugins ship MCP servers ({sorted(plugin_servers)!r}) that "
                    f"would still attach — provider 'claude-agent-sdk' has no per-agent "
                    f"switch for them. Remove 'tools: []' (under the default "
                    f"'native_tools: none' the agent then gets the MCP servers and no "
                    f"built-in tools), or set 'mcp: false' on those plugins."
                )
            if any(plugin.agents for plugin in resolved):
                _check_claude_agent_sdk_subagent_dispatch(agent, resolved)
            for plugin in resolved:
                _check_mcp_permission_names(agent, plugin.mcp_servers, f"plugin {plugin.source!r}")

    def _check_claude_agent_sdk_subagent_dispatch(
        agent: AgentDef, resolved: list[ResolvedPlugin]
    ) -> None:
        """Refuse plugin subagents an agent would have no tool to dispatch to.

        Mirrors ``ClaudeAgentSdkProvider._resolve_tool_config``, which refuses
        the same combination at run time — this is the half that
        ``conductor validate`` sees, since ``conductor run`` never calls it.

        With no built-in tools the model has no dispatch tool, so the
        subagents would be registered and unreachable. The SDK exposes no
        verified identifier for that tool to grant back on its own (unlike
        ``Skill``), and quietly enabling the full preset instead would widen
        the agent far beyond what the workflow declared. Two ways in, with
        different remedies: the agent's own ``tools: []``, or the
        workflow-level ``native_tools: none`` default reaching an agent that
        omits ``tools:``.

        The disable-the-subagents remedy is spelled out per plugin, because
        ``agents: false`` alone is not always accepted here: reaching a
        plugin's skills registers its root, which exposes its subagents again,
        so ``agents: false`` with ``skills`` still on is itself refused (see
        the carve-out above). A plugin whose skills are enabled needs
        ``skills: false`` too — this is the validator, so it can say which.
        """
        if agent.tools is not None and agent.tools:
            # A non-empty allowlist is refused by `_check_agent_tools`
            # already; one error per mistake is enough.
            return
        if agent.tools == []:
            cause = "sets 'tools: []'"
            grant = "Remove 'tools: []' and set 'runtime.provider.native_tools: claude_code'"
        elif _claude_agent_sdk_native_tools(config) == "none":
            cause = "runs under 'native_tools: none' (the claude-agent-sdk default)"
            grant = "Set 'runtime.provider.native_tools: claude_code'"
        else:
            return
        disable = "; ".join(
            f"'agents: false' and 'skills: false' on plugin {plugin.source!r} "
            f"(its skills are enabled, and registering its root for them exposes "
            f"its subagents again)"
            if plugin.skills
            else f"'agents: false' on plugin {plugin.source!r}"
            for plugin in resolved
            if plugin.agents
        )
        errors.append(
            f"Agent '{agent.name}' {cause} while its plugins ship subagents. With "
            f"no built-in tools the model has no way to dispatch to them, so they "
            f"would be registered and unreachable. {grant} to grant the full "
            f"preset; or disable the subagents with {disable}; or run this agent "
            f"on 'copilot'."
        )

    def _report_dropped_components(
        agent: AgentDef, plugin: ResolvedPlugin, provider_name: str
    ) -> None:
        """Warn about plugin components Conductor does not load.

        ``hooks/`` is arbitrary shell run on tool events and ``commands/`` is
        a CLI-only surface; neither has anything in Conductor's model to map
        onto, and neither SDK offers a per-item filter. Reporting them is the
        point — a plugin that behaves differently inside a workflow than it
        does in the CLI is exactly the silent divergence this feature exists
        to remove, so the difference is named before the run rather than
        discovered after it.

        The phrasing is shared with ``AgentExecutor`` rather than duplicated,
        so the two commands cannot describe one plugin two ways.
        """
        message = describe_dropped_components(
            plugin,
            root_is_registered=bool(plugin.skills)
            and bool(requires_plugin_root_for_skills(provider_name)),
        )
        if message is not None:
            warnings.append(f"Agent '{agent.name}': {message}")

    def _check_claude_agent_sdk_skill(agent: AgentDef, item: ResolvedSkill) -> None:
        """Check one resolved skill against ``claude-agent-sdk``'s plugin-only surface.

        That provider has no bare skill-directory option, so a skill only
        reaches it through the Claude Code plugin that owns it. A skill the
        author named is an error; a discovered one is a warning and a skip,
        the same asymmetry the rest of skill handling applies.
        """
        try:
            plugin = resolve_skill_plugin(item.directory)
        except SkillPluginError as exc:
            if item.discovered:
                warnings.append(
                    f"Agent '{agent.name}': discovered skill {item.name!r} at "
                    f"{item.directory} was skipped — its Claude Code plugin "
                    f"cannot be loaded: {exc}"
                )
            else:
                errors.append(
                    f"Agent '{agent.name}': skill {item.source!r} resolves to "
                    f"{item.directory}, whose Claude Code plugin cannot be "
                    f"loaded: {exc}"
                )
            return

        if plugin is None:
            if item.discovered:
                warnings.append(
                    f"Agent '{agent.name}': discovered skill {item.name!r} at "
                    f"{item.directory} (found in {item.source}) was skipped — "
                    f"provider 'claude-agent-sdk' can only load a skill that "
                    f"lives inside a Claude Code plugin. The same skill works "
                    f"on 'copilot'. Add it to "
                    f"runtime.skill_discovery.exclude to silence this."
                )
            else:
                errors.append(
                    f"Agent '{agent.name}': skill {item.source!r} resolves to "
                    f"{item.directory}, which is not inside a Claude Code "
                    f"plugin. Provider 'claude-agent-sdk' can only enable a "
                    f"skill through the plugin that owns it — it has no "
                    f"skill-directory option. Package the skill as a plugin "
                    f"(add ../.claude-plugin/plugin.json and move the skill "
                    f"under <plugin>/skills/), or run this agent on 'copilot', "
                    f"which loads skill directories directly."
                )

    def _check_skill_injection_budget(
        agent: AgentDef, provider_name: str, resolved: list[ResolvedSkill]
    ) -> None:
        """Apply ``runtime.skill_injection`` limits statically.

        Measures the exact string ``AgentExecutor`` would prepend, so the
        numbers reported here match the ones enforced at run time.
        """
        # Reading the content can fail on an unreadable ``references/*.md``,
        # which ``read_skill_frontmatter`` never opens and so cannot have
        # caught upstream. Collect it like any other validation failure —
        # letting it escape prints a traceback out of ``conductor validate``.
        try:
            content = load_skill_content([(item.name, item.directory) for item in resolved])
        except SkillError as exc:
            errors.append(f"Agent '{agent.name}': {exc}")
            return
        if not content:
            return
        size = len(content.encode("utf-8"))
        approx_tokens = size // BYTES_PER_TOKEN_ESTIMATE
        detail = (
            f"Agent '{agent.name}' eagerly injects {size:,} bytes "
            f"(~{approx_tokens:,} tokens) of skill content on every call: provider "
            f"'{provider_name}' has no progressive disclosure, so this is paid "
            f"again on every retry."
        )
        if skill_limits.max_bytes is not None and size > skill_limits.max_bytes:
            errors.append(
                f"{detail} That is over the runtime.skill_injection.max_bytes "
                f"limit of {skill_limits.max_bytes:,}. Enable fewer skills, trim "
                f"their references/ trees, run the agent on a provider with "
                f"progressive disclosure (copilot, claude-agent-sdk), or raise "
                f"the limit."
            )
        elif skill_limits.warn_bytes is not None and size > skill_limits.warn_bytes:
            warnings.append(
                f"{detail} That is over the runtime.skill_injection.warn_bytes "
                f"threshold of {skill_limits.warn_bytes:,}."
            )

    def _check_agent_capabilities(
        agent: AgentDef, provider_name: str, caps: ProviderCapabilities
    ) -> None:
        """Full per-agent capability cross-check shared by top-level and for_each agents.

        Runs every per-agent capability check against the agent's resolved
        provider: per-agent MCP provider-override, tools allowlist (via
        :func:`_check_agent_tools`), reasoning effort (per-agent override OR the
        inherited workflow-wide default), structured output schema, and an
        explicit ``max_session_seconds``. Shared so a ``for_each`` group's inline
        ``AgentDef`` — which is not in ``config.agents`` but runs identically at
        runtime — gets the same treatment as a top-level agent (#270).

        Reads the workflow-wide ``runtime_default_effort`` from the enclosing
        scope; it is bound at the top of the function, so every call site is safe.
        """
        # Per-agent override against workflow-level mcp_servers: if the
        # workflow declared mcp_servers but this agent's resolved provider
        # is different from the default, the override skips MCP entirely.
        # (The workflow-level MCP check below only flags agents that resolve to
        # the DEFAULT provider, so inherit vs. override never double-report.)
        if workflow_mcp_servers and provider_name != default_provider and not caps.mcp_tools:
            errors.append(
                f"Agent '{agent.name}' overrides provider to '{provider_name}', which "
                f"does not support the workflow's declared MCP servers "
                f"(capabilities.mcp_tools=False)."
            )

        # tools allowlist (explicit non-empty list) and the omitted-tools
        # inheritance footgun against non-passthrough providers.
        _check_agent_tools(agent, provider_name, caps)

        # reasoning.effort: validate per-agent override OR workflow-wide
        # default against the supported levels tuple. Per-agent override
        # takes precedence — if it's set, the default doesn't apply.
        effective_effort = (
            agent.reasoning.effort
            if (agent.reasoning is not None and agent.reasoning.effort is not None)
            else runtime_default_effort
        )
        if effective_effort is not None:
            requested = effective_effort
            supported = caps.reasoning_effort
            source = (
                "reasoning.effort"
                if (agent.reasoning is not None and agent.reasoning.effort is not None)
                else "runtime.default_reasoning_effort"
            )
            # #262: whether the provider supports reasoning effort AT ALL is a
            # value-INDEPENDENT fact known at validate time, so reject even a
            # templated effort here — no resolved value could ever be valid on
            # a provider that declares reasoning_effort=None. No in-tree
            # provider does today — claude-agent-sdk was the last one and now
            # forwards ``ClaudeAgentOptions.effort`` — but this is the
            # capability contract rather than a per-provider special case, and
            # a provider with no reasoning concept stays a legal declaration.
            # Only the membership check (is the resolved literal in the
            # supported subset?) is
            # value-dependent and must be deferred for templates; providers
            # that support reasoning re-validate the resolved value at runtime
            # (copilot._validate_reasoning_effort_for_model / claude thinking).
            if supported is None:
                errors.append(
                    f"Agent '{agent.name}' resolves to {source}={requested!r} "
                    f"but provider '{provider_name}' does not support reasoning "
                    f"effort (capabilities.reasoning_effort=None)."
                )
            elif is_jinja_template(requested):
                pass
            elif requested not in supported:
                errors.append(
                    f"Agent '{agent.name}' resolves to {source}={requested!r} "
                    f"but provider '{provider_name}' supports only {list(supported)!r}."
                )

        # Structured output: hard error when no support, warning when
        # experimental + prompt injection (stable prompt-injection providers
        # like Copilot are silent — they've earned the behavior).
        if agent.output:
            if caps.structured_output == "none":
                errors.append(
                    f"Agent '{agent.name}' declares an output schema but provider "
                    f"'{provider_name}' does not support structured output "
                    f"(capabilities.structured_output='none')."
                )
            elif caps.structured_output == "prompt_injection" and caps.is_experimental:
                warnings.append(
                    f"Agent '{agent.name}' declares an output schema; provider "
                    f"'{provider_name}' enforces it via prompt injection (may be "
                    f"flaky on edge cases)."
                )

        # max_session_seconds: silently ignoring an explicit timeout is a
        # safety/operational regression — caller is asking for a bound.
        if agent.max_session_seconds is not None and not caps.max_session_seconds:
            errors.append(
                f"Agent '{agent.name}' sets max_session_seconds={agent.max_session_seconds!r} "
                f"but provider '{provider_name}' does not enforce session timeouts "
                f"(capabilities.max_session_seconds=False)."
            )

        # working_dir: a provider that cannot apply the directory would
        # silently run the agent (and its MCP servers) in the wrong cwd —
        # the same class of silently-dropped operational intent as
        # max_session_seconds.
        if agent.working_dir is not None and not caps.working_dir:
            errors.append(
                f"Agent '{agent.name}' sets working_dir={agent.working_dir!r} "
                f"but provider '{provider_name}' does not apply agent working "
                f"directories (capabilities.working_dir=False)."
            )

        # settings_dir: same class as working_dir. A provider with nowhere to
        # put the directory would load the wrong repository's conventions and
        # report success, so this is an error rather than a dropped field.
        if agent.settings_dir is not None and not caps.settings_dir:
            errors.append(
                f"Agent '{agent.name}' sets settings_dir={agent.settings_dir!r} "
                f"but provider '{provider_name}' does not apply it "
                f"(capabilities.settings_dir=False). Only 'claude-agent-sdk' "
                f"has a surface for it; use working_dir, or move this agent to "
                f"that provider."
            )
        elif agent.settings_dir is not None and not _project_tier_enabled(config, agent):
            # A warning, not an error: the workflow is not broken, but the
            # skill discovery settings_dir is normally set for is a no-op
            # without the project tier enabled, and a green validate would
            # imply otherwise.
            #
            # What the directory still does depends on the tool policy, and
            # the message must say which: under the `claude_code` preset
            # add_dirs widens the built-in file tools to that tree; with no
            # built-in tools (`native_tools: none`, or the agent's own
            # `tools: []`) there is no file tool for it to widen, so the
            # directory has no effect at all. Mirrors the provider's run-time
            # warning, which reads the same fact off the session it builds.
            grant_active = (
                agent.tools is None and _claude_agent_sdk_native_tools(config) == "claude_code"
            )
            policy = "its explicit 'tools: []'" if agent.tools == [] else "'native_tools: none'"
            effect = (
                "The directory is still granted to the model's built-in file tools "
                "(native_tools: claude_code)."
                if grant_active
                else f"Under {policy} the agent has no built-in file tool that could "
                f"use the directory either, so settings_dir currently has no effect."
            )
            common = (
                f"Agent '{agent.name}' sets settings_dir={agent.settings_dir!r} but "
                f"its session will not enable the 'project' settings tier, so no "
                f"skills will be discovered from that directory. {effect}"
            )
            # Three distinct causes, each with a different remedy (or none), so
            # the message branches rather than prescribing one fix that may be
            # impossible to apply.
            if agent.skills == []:
                tail = (
                    "or remove settings_dir if the filesystem grant was not intended."
                    if grant_active
                    else "or remove settings_dir."
                )
                warnings.append(
                    f"{common} The agent's own 'skills: []' opts it out of the "
                    f"settings tiers entirely. Remove it to let the tier apply, {tail}"
                )
            elif provider_name != default_provider:
                # setting_sources lives on the single workflow-level
                # ProviderSettings and the schema rejects it unless that
                # provider is claude-agent-sdk, so telling this author to add
                # it would produce a ValidationError. The same rule means an
                # overriding agent also receives no `native_tools`, so it
                # always runs with no built-in tools here: there is no
                # filesystem grant to keep settings_dir for.
                warnings.append(
                    f"{common} The settings tier is workflow-scoped "
                    f"(runtime.provider.setting_sources) and cannot be enabled for "
                    f"an agent that overrides its provider, since the schema "
                    f"accepts setting_sources only when runtime.provider is "
                    f"'claude-agent-sdk' (it is {default_provider!r}). Move "
                    f"the provider to runtime.provider to enable the tier, or "
                    f"remove settings_dir."
                )
            else:
                warnings.append(
                    f"{common} Add 'project' to runtime.provider.setting_sources to "
                    f"load that repository's skills."
                )

        # session_key: a provider that ignores it starts a fresh session every
        # execution, silently discarding the context the author asked to keep.
        if agent.session_key is not None and not caps.session_continuity:
            errors.append(
                f"Agent '{agent.name}' sets session_key={agent.session_key!r} but "
                f"provider '{provider_name}' does not support session continuity "
                f"(capabilities.session_continuity=False). Remove the session_key, "
                f"or override the agent to a provider that supports it."
            )

        # skills: a provider that cannot surface skill content would drop it
        # silently — the agent still runs, just without the knowledge the
        # author asked for. An empty list is an explicit opt-out, so only a
        # non-empty list is an error.
        if agent.skills and not caps.skills:
            errors.append(
                f"Agent '{agent.name}' declares skills={agent.skills!r} but provider "
                f"'{provider_name}' does not support skills "
                f"(capabilities.skills=False). Remove the skills, opt out with "
                f"'skills: []', or override the agent to a skill-aware provider."
            )

        _check_agent_skills(agent, provider_name, caps)
        _check_agent_plugins(agent, provider_name, caps)
        _check_agent_routing(agent, provider_name, caps)

    def _check_agent_routing(
        agent: AgentDef, provider_name: str, caps: ProviderCapabilities
    ) -> None:
        """Check an explicit ``fusion_tier`` / ``auto_tier`` against provider and model.

        Statically resolvable combinations only: a templated tier or model is
        rechecked by the executor and provider once rendered.
        """
        if agent.fusion_tier is None and agent.auto_tier is None:
            return
        field = "fusion_tier" if agent.fusion_tier is not None else "auto_tier"
        if not caps.native_routing_preferences:
            errors.append(
                f"Agent '{agent.name}' sets {field} but provider '{provider_name}' cannot "
                f"honor Copilot routing preferences "
                f"(capabilities.native_routing_preferences=False). Use the copilot "
                f"provider or remove {field}."
            )
            return
        reason = _routing_transport_conflict(provider_name)
        if reason is not None:
            errors.append(f"Agent '{agent.name}' sets {field} but {reason}.")
            return
        model = agent.model or runtime_default_model
        if is_jinja_template(model) or is_jinja_template(agent.fusion_tier or agent.auto_tier):
            return
        try:
            check_preference_compatibility(
                model=model,
                fusion_tier=agent.fusion_tier,
                auto_tier=agent.auto_tier,
                subject=f"Agent '{agent.name}'",
            )
        except RoutingPreferenceError as exc:
            errors.append(f"{exc}.")

    def _routing_transport_conflict(provider_name: str) -> str | None:
        """Describe why a routing-capable provider cannot reach the Copilot router."""
        settings = config.workflow.runtime.provider
        if provider_name != default_provider:
            # Structured runtime.provider settings apply to the default provider only.
            return None
        if provider_name == "copilot" and settings.has_custom_routing():
            return (
                "runtime.provider configures BYOK custom routing (base_url / type), "
                "whose endpoint cannot route Copilot Fusion or Auto tiers"
            )
        if provider_name == "aca" and (settings.inner_provider or "copilot") != "copilot":
            return (
                f"the aca inner provider is {settings.inner_provider!r}, which cannot honor "
                "Copilot routing preferences"
            )
        return None

    # All provider-backed agents that run at workflow scope: top-level agents
    # PLUS for_each inline agents (``ForEachDef.agent``), which inherit the
    # workflow-level ``mcp_servers`` / ``max_session_seconds`` and run with
    # ``workflow_tools`` exactly like top-level agents. The workflow-level
    # inheritance checks below iterate this combined list so an inline agent on
    # an incapable default provider can't silently escape them (#270). (The
    # workflow-wide default reasoning effort is inherited too, but it is checked
    # per-agent inside ``_check_agent_capabilities``, not via this list.)
    all_llm_agents = [a for a in config.agents if _is_llm_agent(a)] + [
        fe.agent for fe in config.for_each if _is_llm_agent(fe.agent)
    ]

    # ----- Workflow-level: MCP servers -----
    # An mcp_servers block applies only to provider-backed agents that
    # actually resolve to a provider lacking MCP support. If every LLM
    # agent overrides to an MCP-capable provider, the workflow-level
    # mcp_servers block is fine even when the default provider lacks MCP.
    if workflow_mcp_servers:
        agents_using_default = [
            a
            for a in all_llm_agents
            if _resolved_provider_name(a, default_provider) == default_provider
        ]
        if agents_using_default:
            default_caps = _caps_for(default_provider)
            if default_caps is not None and not default_caps.mcp_tools:
                errors.append(
                    f"Workflow declares 'runtime.mcp_servers' "
                    f"({sorted(workflow_mcp_servers)!r}) but the default provider "
                    f"'{default_provider}' does not support MCP servers "
                    f"(capabilities.mcp_tools=False) and is used by agent(s): "
                    f"{sorted(a.name for a in agents_using_default)!r}. "
                    f"Remove mcp_servers, override these agents to a provider with "
                    f"MCP support, or use an MCP-capable default provider."
                )

    # ----- Workflow-level: max_session_seconds -----
    # When the workflow sets a default session timeout, every LLM agent
    # inherits it. A provider that ignores max_session_seconds would
    # silently violate the operator's intent, just like the mcp_servers
    # case above. Check against every resolved provider in use.
    if runtime_max_session_seconds is not None:
        providers_using_default_timeout: dict[str, list[str]] = {}
        for agent in all_llm_agents:
            # If the agent overrides max_session_seconds explicitly, the
            # workflow-level value does not reach the provider for this
            # agent — its per-agent override is handled by
            # ``_check_agent_capabilities`` instead.
            if agent.max_session_seconds is not None:
                continue
            pname = _resolved_provider_name(agent, default_provider)
            providers_using_default_timeout.setdefault(pname, []).append(agent.name)
        for pname, agent_names in providers_using_default_timeout.items():
            pcaps = _caps_for(pname)
            if pcaps is not None and not pcaps.max_session_seconds:
                errors.append(
                    f"Workflow declares 'runtime.max_session_seconds'="
                    f"{runtime_max_session_seconds!r} but provider '{pname}' "
                    f"does not enforce session timeouts "
                    f"(capabilities.max_session_seconds=False) and is used by "
                    f"agent(s): {sorted(agent_names)!r}. Override these agents "
                    f"to a timeout-aware provider, or remove the workflow-level "
                    f"max_session_seconds."
                )

    # ----- Workflow-level: Copilot routing defaults -----
    # runtime.default_fusion_tier / default_auto_tier apply only to agents on a
    # routing-capable provider whose model is fusion / auto. BYOK routing can
    # never honor them; a default no agent can receive is a warning.
    routing_defaults = [
        (name, value, matches)
        for name, value, matches in (
            ("default_fusion_tier", config.workflow.runtime.default_fusion_tier, is_fusion_model),
            ("default_auto_tier", config.workflow.runtime.default_auto_tier, is_auto_model),
        )
        if value is not None
    ]
    for name, _value, matches in routing_defaults:
        if default_provider == "copilot" and config.workflow.runtime.provider.has_custom_routing():
            errors.append(
                f"Workflow declares 'runtime.{name}' but runtime.provider configures BYOK "
                f"custom routing (base_url / type), whose endpoint cannot route Copilot "
                f"Fusion or Auto tiers. Remove one of them."
            )
            continue
        receivers = []
        for agent in all_llm_agents:
            if agent.fusion_tier is not None or agent.auto_tier is not None:
                continue
            pcaps = _caps_for(_resolved_provider_name(agent, default_provider))
            if pcaps is None or not pcaps.native_routing_preferences:
                continue
            model = agent.model or runtime_default_model
            if is_jinja_template(model) or matches(model):
                receivers.append(agent.name)
        if not receivers:
            target = "fusion" if name == "default_fusion_tier" else "auto"
            warnings.append(
                f"Workflow declares 'runtime.{name}' but no agent runs model '{target}' on a "
                f"provider that supports Copilot routing preferences without its own "
                f"fusion_tier/auto_tier, so the default has no effect."
            )

    # ----- Workflow-level: idle_recovery tuning knobs -----
    # runtime.idle_timeout_seconds / runtime.max_idle_recovery_attempts are
    # Copilot-only tuning knobs (#488). Unlike max_session_seconds, these are
    # not safety bounds — a provider that ignores them just runs its own
    # idle-detection defaults (or none at all) rather than violating an
    # operational guarantee — so a mismatch is a warning, not an error.
    if runtime_idle_timeout_seconds is not None or runtime_max_idle_recovery_attempts is not None:
        providers_using_idle_recovery: dict[str, list[str]] = {}
        for agent in all_llm_agents:
            pname = _resolved_provider_name(agent, default_provider)
            providers_using_idle_recovery.setdefault(pname, []).append(agent.name)
        for pname, agent_names in providers_using_idle_recovery.items():
            pcaps = _caps_for(pname)
            if pcaps is not None and not pcaps.idle_recovery:
                set_fields = [
                    name
                    for name, value in (
                        ("idle_timeout_seconds", runtime_idle_timeout_seconds),
                        ("max_idle_recovery_attempts", runtime_max_idle_recovery_attempts),
                    )
                    if value is not None
                ]
                warnings.append(
                    f"Workflow declares 'runtime.{'/'.join(set_fields)}' but provider "
                    f"'{pname}' does not support idle-recovery tuning "
                    f"(capabilities.idle_recovery=False) and is used by agent(s): "
                    f"{sorted(agent_names)!r}. The setting will be silently ignored "
                    f"for these agents."
                )

    # ----- Workflow-level: working_dir -----
    # A runtime-wide working_dir is inherited by every LLM agent that does
    # not set its own. A provider that cannot apply it would silently run
    # those agents in the wrong directory — error against every resolved
    # provider that actually receives the setting.
    if runtime_working_dir is not None:
        providers_inheriting_working_dir: dict[str, list[str]] = {}
        for agent in all_llm_agents:
            # A per-agent working_dir overrides the runtime default; that
            # case is checked in ``_check_agent_capabilities`` instead.
            if agent.working_dir is not None:
                continue
            pname = _resolved_provider_name(agent, default_provider)
            providers_inheriting_working_dir.setdefault(pname, []).append(agent.name)
        for pname, agent_names in providers_inheriting_working_dir.items():
            pcaps = _caps_for(pname)
            if pcaps is not None and not pcaps.working_dir:
                errors.append(
                    f"Workflow declares 'runtime.working_dir'={runtime_working_dir!r} "
                    f"but provider '{pname}' does not apply agent working directories "
                    f"(capabilities.working_dir=False) and is used by agent(s): "
                    f"{sorted(agent_names)!r}. Override these agents to a provider "
                    f"with working-directory support, or remove the workflow-level "
                    f"working_dir."
                )

    # ----- Workflow-level: skills -----
    # A runtime-wide skills list is inherited by every LLM agent that does not
    # declare its own (``skills: []`` is an explicit opt-out and counts as an
    # override). A provider that cannot surface skill content would drop it
    # silently, so error against every resolved provider that actually
    # receives the setting.
    if runtime_skills or discovery.is_enabled:
        providers_inheriting_skills: dict[str, list[str]] = {}
        for agent in all_llm_agents:
            # Any per-agent ``skills:`` — including the empty-list opt-out —
            # replaces the runtime default; that case is checked in
            # ``_check_agent_capabilities`` instead.
            if agent.skills is not None:
                continue
            pname = _resolved_provider_name(agent, default_provider)
            providers_inheriting_skills.setdefault(pname, []).append(agent.name)
        for pname, agent_names in providers_inheriting_skills.items():
            pcaps = _caps_for(pname)
            if pcaps is not None and not pcaps.skills:
                declared = (
                    f"'runtime.skills'={sorted(runtime_skills)!r}"
                    if runtime_skills
                    else f"'runtime.skill_discovery.sources'={discovery.sources!r}"
                )
                errors.append(
                    f"Workflow declares {declared} "
                    f"but provider '{pname}' does not support skills "
                    f"(capabilities.skills=False) and is used by agent(s): "
                    f"{sorted(agent_names)!r}. Override these agents to a "
                    f"skill-aware provider, opt out per-agent with 'skills: []', "
                    f"or remove the workflow-level skills."
                )

    if runtime_temperature is not None:
        providers_over_ceiling: dict[str, list[str]] = {}
        for agent in all_llm_agents:
            pname = _resolved_provider_name(agent, default_provider)
            pcaps = _caps_for(pname)
            if pcaps is None or pcaps.max_temperature is None:
                continue
            if runtime_temperature > pcaps.max_temperature:
                providers_over_ceiling.setdefault(pname, []).append(agent.name)
        for pname, agent_names in providers_over_ceiling.items():
            pcaps = _caps_for(pname)
            ceiling = pcaps.max_temperature if pcaps is not None else 1.0
            errors.append(
                f"Workflow declares 'runtime.temperature'={runtime_temperature!r} "
                f"but provider '{pname}' only supports temperatures up to {ceiling!r} "
                f"and is used by agent(s): {sorted(agent_names)!r}. "
                f"Override these agents to a provider with a higher temperature ceiling, "
                f"lower the temperature, or remove the workflow-level temperature."
            )

    # ----- Per-agent checks -----
    for agent in config.agents:
        if not _is_llm_agent(agent):
            continue

        provider_name = _resolved_provider_name(agent, default_provider)
        caps = _caps_for(provider_name)
        if caps is None:
            continue  # error already recorded by _caps_for

        _check_agent_capabilities(agent, provider_name, caps)

    # ----- For-each inline agents: full per-agent capability cross-check -----
    # A for_each group carries an INLINE ``AgentDef`` (not in ``config.agents``)
    # that runs with ``workflow_tools=config.tools``, exactly like a top-level
    # agent. The per-agent loop above skips it, so re-run the SAME capability
    # checks here (#270) — per-agent MCP override, tools allowlist, reasoning
    # effort, structured output, and explicit max_session_seconds. Otherwise an
    # inline agent could request a capability its provider lacks, slip past
    # ``validate``, and fail or silently degrade mid-iteration.
    for fe in config.for_each:
        inline_agent = fe.agent
        if not _is_llm_agent(inline_agent):
            continue
        inline_provider = _resolved_provider_name(inline_agent, default_provider)
        inline_caps = _caps_for(inline_provider)
        if inline_caps is None:
            continue  # error already recorded by _caps_for
        _check_agent_capabilities(inline_agent, inline_provider, inline_caps)

    # ----- Concurrency safety in parallel / for_each groups -----
    agent_by_name = {a.name: a for a in config.agents}
    for pg in config.parallel:
        for member_name in pg.agents:
            member = agent_by_name.get(member_name)
            if member is None or not _is_llm_agent(member):
                continue
            member_provider = _resolved_provider_name(member, default_provider)
            member_caps = _caps_for(member_provider)
            if member_caps is None or member_caps.concurrent_safe:
                continue
            errors.append(
                f"Parallel group '{pg.name}' includes agent '{member_name}' which "
                f"uses provider '{member_provider}' (capabilities.concurrent_safe=False). "
                f"This provider is not safe to run in parallel."
            )

    # ----- A Copilot session_key must not carry access between agents -----
    errors.extend(_copilot_session_key_access_errors(config, default_provider))

    # ----- Concurrent executions must not share a session -----
    # Two executions resuming one session leaves two CLI processes appending to
    # one transcript. Each provider scopes sessions to (session_key, working
    # directory), so different providers or directories are already distinct
    # sessions and are not flagged — that is what makes multi-worktree fan-out legal.
    for pg in config.parallel:
        # (provider, session_key, effective working_dir) -> first agent claiming it
        claimed: dict[tuple[str, str, str | None], str] = {}
        for member_name in pg.agents:
            member = agent_by_name.get(member_name)
            if member is None or not _is_llm_agent(member) or member.session_key is None:
                continue
            slot = (
                _resolved_provider_name(member, default_provider),
                member.session_key,
                _effective_working_dir(member, config),
            )
            first = claimed.get(slot)
            if first is not None:
                errors.append(
                    f"Parallel group '{pg.name}' runs agents '{first}' and "
                    f"'{member_name}' concurrently, but both declare "
                    f"session_key: '{member.session_key}' with the same working "
                    f"directory. Concurrent executions cannot share a session — "
                    f"give them distinct keys, run them under different "
                    f"working_dir values, or move one out of the group."
                )
            else:
                claimed[slot] = member_name

    for fe in config.for_each:
        session_key = getattr(fe.agent, "session_key", None)
        if fe.max_concurrent <= 1 or session_key is None:
            continue
        # A per-item working_dir gives each iteration its own session, so only
        # a directory shared by every iteration is unsafe.
        if not _is_llm_agent(fe.agent):
            continue
        working_dir = _effective_working_dir(fe.agent, config) or ""
        if _references_loop_variable(working_dir, fe.as_):
            continue
        errors.append(
            f"For-each group '{fe.name}' has max_concurrent={fe.max_concurrent} "
            f"and declares session_key: '{session_key}' without a "
            f"per-item working_dir. Every iteration would resume one session "
            f"concurrently — set max_concurrent: 1, remove the session_key, or "
            f"give each item its own working_dir."
        )

    for fe in config.for_each:
        # A serial for_each (max_concurrent == 1) does not actually run
        # concurrent provider instances, so concurrent_safe=False providers
        # are allowed there.
        if fe.max_concurrent <= 1:
            continue
        inline_agent = fe.agent
        if not _is_llm_agent(inline_agent):
            continue
        provider_name = _resolved_provider_name(inline_agent, default_provider)
        caps = _caps_for(provider_name)
        if caps is None or caps.concurrent_safe:
            continue
        errors.append(
            f"For-each group '{fe.name}' has max_concurrent={fe.max_concurrent} "
            f"and uses provider '{provider_name}' (capabilities.concurrent_safe=False). "
            f"Set max_concurrent: 1 to run serially, or choose a concurrent-safe provider."
        )

    return errors, warnings
