"""Implementation of the 'conductor validate' command.

This module provides functionality to validate workflow YAML files
without executing them, displaying detailed error information.
"""

from __future__ import annotations

import os
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from conductor.config.loader import ConfigLoader, load_config
from conductor.console import MarkupFreeConsole, make_console, styled
from conductor.exceptions import ConductorError
from conductor.install_hint import install_command
from conductor.telemetry.guards import OTEL_SDK_AVAILABLE

if TYPE_CHECKING:
    from conductor.bundle.oci_source import OciWorkflowFiles
    from conductor.config.environment import ResolvedEnvironment
    from conductor.config.schema import StepSecretRef, WorkflowConfig
    from conductor.config.validator import _EnvironmentValidationContext
    from conductor.engine.run_manifest import ResolvedRunManifest, RunPreflight


def validate_workflow(
    workflow_path: Path,
    console: MarkupFreeConsole | None = None,
    *,
    environment: str | None = None,
    oci_files: OciWorkflowFiles | None = None,
) -> tuple[bool, WorkflowConfig | None]:
    """Validate a workflow YAML file.

    Attempts to load and validate the workflow configuration,
    reporting any errors encountered during the process.

    Args:
        workflow_path: Path to the workflow YAML file.
        console: Optional Rich console for output.
        environment: Optional execution environment name or path to an
            environment document. When set, execution-profile references are
            cross-checked against the resolved environment and the resolved
            run manifest is reported after successful validation.

    Returns:
        A tuple of (is_valid, config_or_none).
    """
    output_console = console if console is not None else make_console()

    try:
        config = (
            ConfigLoader(oci_files=oci_files).load(workflow_path)
            if oci_files is not None
            else load_config(workflow_path)
        )
    except ConductorError as e:
        # Display structured error
        display_validation_error(e, workflow_path, output_console)
        return False, None
    except Exception as e:
        # Unexpected error
        output_console.print(
            Panel(
                styled("[bold red]Unexpected Error[/bold red]\n\n{}", e),
                title=Text.from_markup("[red]Validation Failed[/red]"),
                border_style="red",
            )
        )
        return False, None

    resolved_environment = None
    manifest = None
    preflight = None
    collection_warnings: list[str] = []
    if environment is not None or oci_files is not None:
        try:
            from conductor.config.environment import builtin_local_environment, resolve_environment
            from conductor.engine.run_manifest import RunPreflight, compile_run_manifest

            resolved_environment = (
                resolve_environment(
                    environment,
                    workflow_dir=Path.cwd() if oci_files is not None else workflow_path.parent,
                )
                if environment is not None
                else builtin_local_environment()
            )
            if oci_files is None:
                preflight = RunPreflight(
                    config,
                    workflow_path,
                    resolved_environment,
                    on_warning=collection_warnings.append,
                )
            manifest = compile_run_manifest(
                config,
                workflow_path=workflow_path,
                environment=resolved_environment,
                _preflight=preflight,
                oci_files=oci_files,
            )
        except ConductorError as e:
            for warning in collection_warnings:
                output_console.print(styled("  [yellow]⚠[/yellow] {}", warning))
            display_validation_error(e, workflow_path, output_console)
            return False, None

    # Semantic validation: cross-field references, template refs, etc.
    try:
        from conductor.config.validator import _has_secret_references, validate_workflow_config

        environment_context: _EnvironmentValidationContext | None = None
        if resolved_environment is not None:
            environment_context = {
                "refs_found": False,
                "environments": {resolved_environment.name: resolved_environment},
                "explicit": True,
                "root_workflow_dir": Path.cwd() if oci_files is not None else workflow_path.parent,
                "warned_no_environments": False,
                "warned_no_secret_environments": False,
                "preflights": {resolved_environment.name: preflight} if preflight else {},
            }
        warnings = validate_workflow_config(
            config,
            workflow_path=workflow_path,
            _environment_context=environment_context,
            oci_files=oci_files,
        )
        if warnings:
            for warning in warnings:
                output_console.print(styled("  [yellow]⚠[/yellow] {}", warning))
    except ConductorError as e:
        for warning in collection_warnings:
            output_console.print(styled("  [yellow]⚠[/yellow] {}", warning))
        display_validation_error(e, workflow_path, output_console)
        return False, None

    try:
        if oci_files is None:
            _report_skill_discovery(
                config, workflow_path, output_console, already_reported=warnings
            )
        _report_plugins(config, workflow_path, output_console, oci_files=oci_files)
        if manifest is not None and resolved_environment is not None:
            _report_execution_resolution(
                manifest, resolved_environment, output_console, imported=oci_files is not None
            )
            if oci_files is not None:
                identity = oci_files.source.identity
                output_console.print(styled("[dim]Verified OCI pin:[/dim] {}", identity.pinned_ref))
                output_console.print(styled("[dim]Bundle digest:[/dim] {}", identity.bundle_digest))
            elif preflight is not None:
                _report_bundle_closure(preflight, output_console)
            collection_warnings.clear()
            if _has_secret_references(config):
                _report_secret_bindings(config, resolved_environment, output_console)
        _report_mcp(config, output_console)
        _report_telemetry_sdk(output_console)
    except ConductorError as e:
        for warning in collection_warnings:
            output_console.print(styled("  [yellow]⚠[/yellow] {}", warning))
        display_validation_error(
            e, preflight.path if preflight is not None else workflow_path, output_console
        )
        return False, None

    return True, config


def _report_execution_resolution(
    manifest: ResolvedRunManifest,
    environment: ResolvedEnvironment,
    console: MarkupFreeConsole,
    *,
    imported: bool = False,
) -> None:
    console.print(Text.from_markup("\n[bold]Execution Resolution[/bold]"))

    details = Table(show_header=False, box=None, padding=(0, 2))
    details.add_column("Key", style="dim")
    details.add_column("Value")
    details.add_row("Environment", manifest.environment.name)
    details.add_row("Source", manifest.environment.source)
    details.add_row("Default profile", environment.document.default or "—")
    if manifest.workspace is not None:
        details.add_row("Workspace mode", manifest.workspace.mode)
        details.add_row("Workspace persistence", manifest.workspace.persistence)
        if (
            manifest.workspace.persistence != "ephemeral"
            and environment.document.kubernetes is None
        ):
            details.add_row(
                "File realms",
                "Retained local/Docker workspaces are independent; no filesystem "
                "synchronization. Context JSON outputs are shared unchanged.",
            )
    console.print(details)
    console.print(
        styled("  [dim]Path:[/dim] {}", environment.path if environment.path is not None else "—"),
        soft_wrap=True,
    )

    profiles = Table(show_header=True, header_style="bold", box=None)
    profiles.add_column("Step")
    profiles.add_column("Profile")
    profiles.add_column("Backend")
    for step, resolution in manifest.profiles.items():
        profiles.add_row(step, resolution.profile, resolution.backend)
    console.print(profiles)
    console.print(styled("  [dim]Audit: {}[/dim]", manifest.audit.classification))

    target = environment.document.kubernetes
    if target is not None:
        console.print(Text("\nKubernetes Target", style="bold"))
        cluster = Table(show_header=False, box=None, padding=(0, 2))
        cluster.add_column("Key", style="dim")
        cluster.add_column("Value")
        cluster.add_row("Context", Text(target.context))
        cluster.add_row("Namespace", Text(target.namespace))
        cluster.add_row("Runner image", Text(target.runner_image))
        cluster.add_row("Workspace size", Text(target.workspace.size))
        cluster.add_row("Access mode", Text(target.workspace.access_mode))
        cluster.add_row("Storage class", Text(target.workspace.storage_class or "Cluster default"))
        console.print(cluster)
        for name, profile in sorted(environment.document.profiles.items()):
            options = profile.kubernetes
            if options is None:
                continue
            console.print(styled("\n[bold]Kubernetes Profile: {}[/bold]", name))
            settings = Table(show_header=False, box=None, padding=(0, 2))
            settings.add_column("Key", style="dim")
            settings.add_column("Value")
            settings.add_row("Image", Text(options.image))
            resources = options.resources
            for label, quantities in (
                ("Requests", resources.requests if resources else None),
                ("Limits", resources.limits if resources else None),
            ):
                settings.add_row(
                    label,
                    styled(
                        "CPU: {}, memory: {}",
                        quantities.cpu if quantities and quantities.cpu else "—",
                        quantities.memory if quantities and quantities.memory else "—",
                    ),
                )
            console.print(settings)

    docker_profiles = {
        name: profile
        for name, profile in environment.document.profiles.items()
        if profile.backend == "docker"
    }
    if not docker_profiles:
        return

    if not imported:
        console.print(
            Text.from_markup(
                "  [dim]Docker runs require a complete bundle closure; "
                "conductor bundle build primes the cache.[/dim]"
            )
        )
    for name, profile in sorted(docker_profiles.items()):
        docker = profile.docker
        assert docker is not None
        resources = docker.resources
        console.print(styled("\n[bold]Docker Profile: {}[/bold]", name))
        profile_details = Table(show_header=False, box=None, padding=(0, 2))
        profile_details.add_column("Key", style="dim")
        profile_details.add_column("Value")
        profile_details.add_row("Image", docker.image)
        profile_details.add_row("Platform", docker.platform or "Docker default")
        profile_details.add_row("Network", docker.network or "Docker default")
        profile_details.add_row("User", docker.user or "Docker default")
        profile_details.add_row("Init", "true" if docker.init else "false")
        profile_details.add_row("Read-only", "true" if docker.read_only else "false")
        profile_details.add_row("Cap-drop-all", "true" if docker.cap_drop_all else "false")
        profile_details.add_row(
            "No-new-privileges", "true" if docker.no_new_privileges else "false"
        )
        profile_details.add_row(
            "Tmpfs",
            docker.tmpfs if isinstance(docker.tmpfs, str) else str(docker.tmpfs).lower(),
        )
        profile_details.add_row("CPU", str(resources.cpu) if resources.cpu is not None else "—")
        profile_details.add_row("Memory", resources.memory or "—")
        profile_details.add_row("PIDs", str(resources.pids) if resources.pids is not None else "—")
        console.print(profile_details)
        if "@sha256:" not in docker.image:
            console.print(
                Text.from_markup(
                    "  [dim]For reproducible CI, pin this image by digest "
                    "(for example, image@sha256:...).[/dim]"
                )
            )


def _report_bundle_closure(
    preflight: RunPreflight,
    console: MarkupFreeConsole,
) -> None:
    """Report the invocation's offline bundle closure.

    Args:
        preflight: The snapshot shared with compilation and semantic validation.
        console: Rich console for output.

    Raises:
        BundleError: If the closure cannot be collected.
    """
    collected = preflight.collect()

    console.print(Text.from_markup("\n[bold]Bundle Closure[/bold]"))
    descriptor = collected.descriptor
    if descriptor.incomplete:
        console.print(styled("  [yellow]Status:[/yellow] incomplete"))
        for dependency in descriptor.incomplete:
            console.print(styled("  [yellow]⚠[/yellow] Missing from cache: {}", dependency))
        for warning in descriptor.warnings:
            console.print(styled("  [yellow]⚠[/yellow] {}", warning))
        return

    console.print(styled("  [green]Status:[/green] complete"))
    console.print(styled("  [dim]Bundle digest:[/dim] {}", descriptor.bundle_digest))

    counts = Counter(entry.origin_kind for entry in collected.entries)
    origins = Table(show_header=True, header_style="bold", box=None)
    origins.add_column("Origin")
    origins.add_column("Entries", justify="right")
    for origin_kind, count in sorted(counts.items()):
        origins.add_row(origin_kind, str(count))
    console.print(origins)

    total_size = sum(entry.size for entry in collected.entries)
    roots = sorted({_bundle_entry_root(entry.logical_path) for entry in collected.entries})
    console.print(styled("  [dim]Total size:[/dim] {} bytes", total_size))
    console.print(styled("  [dim]Roots:[/dim] {}", ", ".join(roots)))

    git = descriptor.provenance.git
    if git is None:
        console.print(Text.from_markup("  [dim]Dirty: unavailable (not a git work tree)[/dim]"))
    elif git.dirty:
        console.print(styled("  [yellow]Dirty:[/yellow] {}", ", ".join(git.dirty)))
    else:
        console.print(Text.from_markup("  [dim]Dirty: clean[/dim]"))

    for warning in descriptor.warnings:
        console.print(styled("  [yellow]⚠[/yellow] {}", warning))


def _bundle_entry_root(logical_path: str) -> str:
    """Return the materialization root represented by a logical bundle path."""
    parts = logical_path.split("/")
    if len(parts) < 3:
        return logical_path
    if parts[1] == "registry" and len(parts) >= 4:
        return "/".join(parts[:4])
    return "/".join(parts[:3])


def _secret_delivery_label(secret: StepSecretRef) -> str:
    """Render a secret's delivery as ``env: NAME`` / ``header: NAME``.

    The delivery name is authored in the workflow file itself, so it is safe
    to print — unlike the environment document's ``source.env`` variable
    name, which this report never discloses.
    """
    if secret.delivery.env is not None:
        return f"env: {secret.delivery.env}"
    assert secret.delivery.header is not None
    return f"header: {secret.delivery.header}"


def _report_secret_bindings(
    config: WorkflowConfig,
    environment: ResolvedEnvironment,
    console: MarkupFreeConsole,
) -> None:
    """Print the secret bindings and consumers in effect under ``--environment``.

    Two tables: the environment's declared bindings (name, source kind, allow
    list) and the workflow's consumers (consumer, ref, scope, delivery). The
    report deliberately prints **no secret values and no source variable
    names** — a binding whose source variable is unset on this machine is
    marked ``(unset)`` instead, mirroring the validator's warning. Presence
    checks use ``os.environ.get(...) is None`` only; no resolver or redactor
    is ever instantiated on the validate path.

    The caller gates this report on ``_has_secret_references`` — a workflow
    with no secret references gets no section at all (the lazy-gate
    precedent: bare validate must produce zero new output and zero new I/O
    for secret-free workflows).

    Args:
        config: The validated workflow configuration.
        environment: The resolved environment the manifest compiled against.
        console: Rich console for output.
    """
    from conductor.config.validator import _secret_step_consumers

    console.print(Text.from_markup("\n[bold]Secret Bindings[/bold]"))

    bindings = environment.document.secrets or {}
    binding_table = Table(show_header=True, header_style="bold", box=None)
    binding_table.add_column("Name")
    binding_table.add_column("Source")
    binding_table.add_column("Allow")
    for name, binding in sorted(bindings.items()):
        env_var = binding.source.env
        source_kind = "env" if env_var is not None else "other"
        if env_var is not None and os.environ.get(env_var) is None:
            source_kind = "env (unset)"
        if binding.allow is None:
            allow = "all"
        else:
            allow = ", ".join(binding.allow) if binding.allow else "none"
        binding_table.add_row(name, source_kind, allow)
    console.print(binding_table)

    consumers_table = Table(show_header=True, header_style="bold", box=None)
    consumers_table.add_column("Consumer")
    consumers_table.add_column("Ref")
    consumers_table.add_column("Scope")
    consumers_table.add_column("Delivery")
    for key, step in _secret_step_consumers(config):
        assert step.execution is not None
        for secret in step.execution.secrets:
            consumers_table.add_row(key, secret.ref, secret.scope, _secret_delivery_label(secret))
    for server_name in sorted(config.workflow.runtime.mcp_servers):
        server = config.workflow.runtime.mcp_servers[server_name]
        for secret in server.secrets:
            consumers_table.add_row(
                f"mcp:{server_name}", secret.ref, secret.scope, _secret_delivery_label(secret)
            )
    console.print(consumers_table)


def _report_telemetry_sdk(console: MarkupFreeConsole) -> None:
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    traces_endpoint = os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "").strip()
    if (endpoint or traces_endpoint) and not OTEL_SDK_AVAILABLE:
        console.print(
            styled(
                "  [yellow]⚠[/yellow] An OTLP endpoint is set but the telemetry extra is "
                "not installed. Install it with: {}",
                install_command("telemetry"),
            )
        )


def _report_plugins(
    config: WorkflowConfig,
    workflow_path: Path,
    console: MarkupFreeConsole,
    *,
    oci_files: OciWorkflowFiles | None = None,
) -> None:
    """Print what each enabled plugin actually contributes.

    A plugin name in the YAML says nothing about how much it brings — the
    installed plugins on one machine range from a single skill to seven
    subagents plus an MCP server that authenticates with the user's own
    credentials. Printing the component counts is what turns "I enabled
    ``prs``" into something the author can review, and makes a change in
    what a plugin ships visible on the next validate rather than at run
    time.

    Reports the workflow-level set only. Per-agent ``plugins:`` overrides
    are resolved and *checked* by the validator, which knows each agent's
    provider; repeating them here without that context would list
    components a given agent never receives.

    Never fatal, but not because the failure was already reported: the
    validator resolves plugins per agent, so a workflow whose agents all
    override ``plugins:`` (including with ``[]``) never resolves the
    workflow-level list at all, and a failure surfaces here first. A
    summary is still the wrong place to fail a workflow that is otherwise
    valid — nothing inherits the list — so it degrades to a warning.

    Args:
        config: The validated workflow configuration.
        workflow_path: Path to the workflow file, anchoring relative
            plugin paths.
        console: Rich console for output.
    """
    entries = config.workflow.runtime.plugins
    if not entries:
        return

    from conductor.plugins.errors import PluginError, PluginFetchError
    from conductor.plugins.registry import resolve_plugins
    from conductor.plugins.resolution import marketplaces_from, resolve_plugin_sources
    from conductor.providers.capabilities import plugin_flavor_for
    from conductor.skills import SkillError

    base_dir = workflow_path.resolve().parent
    declared = config.workflow.runtime.plugin_sources
    sources: dict[str, Any] = {}
    # The workflow-level default provider's flavor, since this reports the
    # workflow-level ``runtime.plugins`` list only (see the docstring) —
    # there is no single per-agent flavor to prefer here.
    flavor = plugin_flavor_for(config.workflow.runtime.provider.name)
    if declared and oci_files is None:
        # Cache-only, like everything else in ``conductor validate``: this
        # is a summary, and a summary must not clone. Resolved one at a
        # time so a single unfetched source degrades to one line rather
        # than discarding the summary for every healthy source beside it.
        for name, entry in declared.items():
            try:
                sources.update(
                    resolve_plugin_sources({name: entry}, base_dir=base_dir, allow_network=False)
                )
            except PluginFetchError:
                # Merely unfetched. Not reported here — the plugin lines
                # below already name ``conductor plugin fetch`` for the
                # entries that need it, and the validator said it once.
                continue
            except (PluginError, SkillError, OSError) as exc:
                console.print(
                    styled("  [yellow]⚠[/yellow] Plugin source {!r} is unusable: {}", name, exc)
                )

    # Printed before resolution is attempted: what a source resolved to is
    # worth seeing even when an entry referencing a *different* source
    # cannot be resolved, and this listing is the only place the resolved
    # commit appears.
    if sources:
        console.print(styled("  [dim]Plugin sources: {} declared[/dim]", len(sources)))
        for name, entry in sources.items():
            detail = entry.source.describe()
            if entry.sha:
                detail = f"{detail} @ {entry.sha[:12]}"
            if entry.stale:
                detail = f"{detail} (cached; ref not re-checked)"
            console.print(styled("    [dim]• {} — {}[/dim]", name, detail))

    # Resolved one entry at a time, for the same reason the sources above
    # are: ``resolve_plugins`` is all-or-nothing, so one entry whose source
    # is unfetched would erase the component counts for every healthy
    # plugin beside it — the listing this function exists to print.
    manifest_reader = (
        oci_files.plugin_reader(oci_files.owner(workflow_path), flavor)
        if oci_files is not None
        else None
    )
    resolved = []
    for entry in entries:
        try:
            resolved.extend(
                resolve_plugins(
                    [entry],
                    base_dir=base_dir,
                    marketplaces=marketplaces_from(sources),
                    declared_sources=set(declared) - set(sources),
                    on_warning=lambda message: console.print(
                        styled("  [yellow]⚠[/yellow] {}", message)
                    ),
                    flavor=flavor,
                    manifest_reader=manifest_reader,
                )
            )
        except (ConductorError, PluginError, SkillError, OSError) as exc:
            # Narrow: a genuine bug in the plugin layer (AttributeError,
            # KeyError) should surface as a crash, not as a soft yellow line
            # the reader scrolls past. This arm is reachable through ordinary
            # configuration — see the docstring — so it is not merely
            # defensive.
            console.print(styled("  [yellow]⚠[/yellow] Plugin {!r}: {}", entry.name, exc))

    console.print(styled("  [dim]Plugins: {} enabled[/dim]", len(resolved)))
    for plugin in resolved:
        parts = [
            f"{len(plugin.skills)} skill(s)",
            f"{len(plugin.agents)} agent(s)",
            f"{len(plugin.mcp_servers)} MCP server(s)",
        ]
        console.print(
            styled("    [dim]• {} — {} — {}[/dim]", plugin.name, ", ".join(parts), plugin.root)
        )
        if plugin.agents:
            names = ", ".join(item.qualified_name for item in plugin.agents)
            console.print(styled("      [dim]agents: {}[/dim]", names))
        if plugin.mcp_servers:
            console.print(styled("      [dim]mcp: {}[/dim]", ", ".join(sorted(plugin.mcp_servers))))
        if plugin.disabled:
            console.print(
                styled("      [dim]disabled by this workflow: {}[/dim]", ", ".join(plugin.disabled))
            )


def _report_mcp(
    config: WorkflowConfig,
    console: MarkupFreeConsole,
) -> None:
    """Print the effective ``mcp:`` block and the tool name it would publish.

    Unlike ``_report_plugins``/``_report_skill_discovery``, this always
    prints: default-on exposure (DD4) means every workflow is a candidate for
    ``conductor mcp serve``, so there is no "nothing enabled" case to skip.
    Making the generated tool name inspectable without attaching an MCP host
    at all is the point (FR11) — a rename that silently changes (or breaks)
    the published name should be visible at ``conductor validate`` time.

    Args:
        config: The validated workflow configuration.
        console: Rich console for output.
    """
    from conductor.config.validator import slugify_workflow_name

    mcp = config.workflow.mcp
    tool_name = slugify_workflow_name(config.workflow.name)

    console.print(styled("  [dim]MCP: tool name would be '{}'[/dim]", tool_name))
    detail = [
        f"expose={mcp.expose}",
        f"mode={mcp.mode}",
        f"read_only={mcp.read_only}",
        f"destructive={mcp.destructive}",
        f"estimated_minutes={mcp.estimated_minutes}",
    ]
    console.print(styled("    [dim]{}[/dim]", ", ".join(detail)))


def _report_skill_discovery(
    config: WorkflowConfig,
    workflow_path: Path,
    console: MarkupFreeConsole,
    already_reported: list[str],
) -> None:
    """Print what ``runtime.skill_discovery`` puts in effect on this machine.

    Discovery's one real cost is that the same YAML picks up a different
    skill set on a different machine or in CI. That is only defensible if
    the author can see the set, so listing it is part of the feature
    rather than a debugging aid.

    Resolves rather than merely scanning, so the listing is the set an
    inheriting agent actually gets: a skill with broken frontmatter or a
    name already claimed in ``skills:`` is excluded here exactly as it is
    at run time. Skills an individual provider then declines to load
    (``claude-agent-sdk`` outside a plugin) are per-agent and reported as
    warnings by the validator instead.

    Diagnostics are forwarded unless the validator already printed them.
    They cannot simply be discarded: the validator only resolves skills
    for agents that *inherit* the workflow list, so a workflow whose
    agents all declare their own ``skills:`` never runs discovery there,
    and this becomes the only place a broken ambient location is ever
    mentioned.

    Never fatal — turning a summary into a second source of validation
    errors would be worse than an incomplete summary.

    Args:
        config: The validated workflow configuration.
        workflow_path: Path to the workflow file, anchoring ``project``.
        console: Rich console for output.
        already_reported: Warnings the validator has printed, so the same
            line is not shown twice.
    """
    discovery = config.workflow.runtime.skill_discovery
    if not discovery.is_enabled:
        return

    from conductor.skills import (
        BYTES_PER_TOKEN_ESTIMATE,
        load_skill_content,
        resolve_effective_skills,
    )

    seen = set(already_reported)

    def _forward(message: str) -> None:
        if message in seen:
            return
        seen.add(message)
        console.print(styled("  [yellow]⚠[/yellow] {}", message))

    try:
        resolved = resolve_effective_skills(
            list(config.workflow.runtime.skills),
            sources=discovery.sources,
            exclude=discovery.exclude,
            base_dir=workflow_path.resolve().parent,
            on_warning=_forward,
        )
    except Exception as exc:  # pragma: no cover - defensive; a report must not crash
        console.print(
            styled("  [yellow]⚠[/yellow] Skill discovery could not be summarized: {}", exc)
        )
        return

    found = [skill for skill in resolved if skill.discovered]
    sources = ", ".join(discovery.sources)
    if not found:
        console.print(styled("  [dim]Skill discovery ({}): no skills found[/dim]", sources))
        return

    console.print(styled("  [dim]Skill discovery ({}): {} skill(s)[/dim]", sources, len(found)))
    for skill in found:
        console.print(styled("    [dim]• {} — {}[/dim]", skill.name, skill.source))

    try:
        content = load_skill_content([(skill.name, skill.directory) for skill in resolved])
    except Exception as exc:
        console.print(styled("  [yellow]⚠[/yellow] Skill content could not be measured: {}", exc))
        return
    size = len(content.encode("utf-8"))
    # Covers declared skills too, since an eager-injection provider would
    # be sent the whole set — the budget it is compared against is total.
    console.print(
        styled(
            "    [dim]Total if eagerly injected: {:,} bytes (~{:,} tokens)[/dim]",
            size,
            size // BYTES_PER_TOKEN_ESTIMATE,
        )
    )


def display_validation_error(
    error: ConductorError,
    workflow_path: Path,
    console: MarkupFreeConsole,
) -> None:
    """Display a validation error with Rich formatting.

    Args:
        error: The ConductorError that occurred.
        workflow_path: Path to the workflow file.
        console: Rich console for output.
    """
    error_type = type(error).__name__
    error_msg = str(error.__cause__) if error.__cause__ else str(error)

    # Remove the suggestion from the main message (it's added in __str__)
    if error.suggestion:
        error_msg = error_msg.replace(f"\n\n💡 Suggestion: {error.suggestion}", "")

    content = styled("[bold red]{}[/bold red]\n\n", error_type)
    content += styled("[dim]File:[/dim] {}\n\n", workflow_path)
    content += f"{error_msg}"

    if error.suggestion:
        content += styled("\n\n[yellow]💡 Suggestion:[/yellow] {}", error.suggestion)

    console.print(
        Panel(
            content,
            title=Text.from_markup("[red]Validation Failed[/red]"),
            border_style="red",
        )
    )


def display_validation_success(
    config: WorkflowConfig,
    workflow_path: Path,
    console: MarkupFreeConsole,
) -> None:
    """Display validation success with workflow summary.

    Args:
        config: The validated workflow configuration.
        workflow_path: Path to the workflow file.
        console: Rich console for output.
    """
    # Build summary info
    agent_count = len(config.agents)
    human_gate_count = sum(1 for a in config.agents if a.type == "human_gate")
    questions_count = sum(1 for a in config.agents if a.type == "questions")
    parallel_group_count = len(config.parallel)
    for_each_group_count = len(config.for_each)

    # Count conditional routes
    conditional_route_count = sum(
        1 for a in config.agents for r in getattr(a, "routes", []) if r.when
    )

    # Determine workflow patterns
    patterns = []
    if conditional_route_count > 0:
        patterns.append("conditional routing")

    # Check for loop-back patterns (agent routes to earlier agent)
    agent_names = [a.name for a in config.agents]
    has_loop = False
    for i, agent in enumerate(config.agents):
        for route in getattr(agent, "routes", []):
            if route.to in agent_names:
                target_idx = agent_names.index(route.to)
                if target_idx <= i:
                    has_loop = True
                    break
        if has_loop:
            break

    if has_loop:
        patterns.append("loop-back")

    if human_gate_count > 0:
        patterns.append("human gates")

    if questions_count > 0:
        patterns.append("questions")

    if config.tools:
        patterns.append("tools")

    # Workflow info table
    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_column("Key", style="dim")
    table.add_column("Value")

    table.add_row("Name", config.workflow.name)
    if config.workflow.description:
        table.add_row("Description", config.workflow.description)
    table.add_row("Entry Point", config.workflow.entry_point)
    table.add_row("Agents", str(agent_count))
    if human_gate_count > 0:
        table.add_row("Human Gates", str(human_gate_count))
    if questions_count > 0:
        table.add_row("Questions", str(questions_count))
    if parallel_group_count > 0:
        table.add_row("Parallel Groups", str(parallel_group_count))
    if for_each_group_count > 0:
        table.add_row("For-each Groups", str(for_each_group_count))
    table.add_row("Max Iterations", str(config.workflow.limits.max_iterations))
    timeout_val = config.workflow.limits.timeout_seconds
    table.add_row("Timeout", f"{timeout_val}s" if timeout_val else "unlimited")
    if patterns:
        table.add_row("Patterns", ", ".join(patterns))

    console.print(
        Panel(
            table,
            title=Text.from_markup("[green]Validation Successful[/green]"),
            border_style="green",
        )
    )

    # Show agent summary
    if agent_count > 0:
        agent_table = Table(title="Agents", show_lines=True)
        agent_table.add_column("Name", style="cyan")
        agent_table.add_column("Type", width=12)
        agent_table.add_column("Model", width=20)
        agent_table.add_column("Routes")

        for agent in config.agents:
            agent_type = agent.type or "agent"
            model = (
                getattr(agent, "model", None)
                or config.workflow.runtime.default_model
                or Text.from_markup("[dim]default[/dim]")
            )

            routes = getattr(agent, "routes", [])
            if routes:
                route_targets = [r.to for r in routes]
                routes_str = ", ".join(route_targets[:3])
                if len(route_targets) > 3:
                    routes_str += f" (+{len(route_targets) - 3} more)"
            else:
                routes_str = Text.from_markup("[dim]none[/dim]")
            on_failure = getattr(agent, "on_failure", None)
            if on_failure is not None:
                failure_text = Text(f"on_failure: {on_failure.to}")
                if isinstance(routes_str, Text):
                    routes_str = failure_text
                else:
                    routes_str = Text(routes_str).append("; ").append_text(failure_text)

            agent_table.add_row(agent.name, agent_type, model, routes_str)

        console.print(agent_table)
