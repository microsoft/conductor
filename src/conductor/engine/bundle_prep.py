"""Prepare content-addressed run bundles for managed execution.

Bundle materialization is an execution preflight concern, not an execution
backend concern: this module may depend on ``conductor.bundle`` while the leaf
``conductor.execution`` package remains transport-neutral. Root preparation
includes statically known children that use remote shared workspaces or
retained local files. ``ExecutionResolverSession`` materializes a missing
bundle if it discovers a consumer only at child construction time.

Every resume reuses or republishes the content-addressed bundle. Ephemeral
workspaces prepare fresh leases; retained workspaces attach their prior leases.
The CLI builds its seeded resume ``workflow_started`` event before
``WorkflowEngine.resume()``, so that seeded event cannot contain the bundle
metadata prepared here. The engine's normal resume emit is suppressed.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from collections.abc import Callable, Iterator
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from conductor.bundle.collector import (
    MAX_SUBWORKFLOW_DEPTH,
    CollectedAgentDependencies,
    CollectedSkill,
    _Collector,
    collect_bundle,
)
from conductor.bundle.errors import BundleError
from conductor.bundle.importer import _components, _layout, _plain, _verify_entry, oci_store_path
from conductor.bundle.oci import parse_oci_reference
from conductor.bundle.store import publish_bundle
from conductor.config.environment import ResolvedEnvironment
from conductor.config.loader import ConfigLoader, load_config
from conductor.config.schema import (
    AgentDef,
    ExecutableStepBase,
    MCPStepDef,
    ScriptStepDef,
    WorkflowConfig,
    WorkflowStepDef,
)
from conductor.digest import canonical_json_digest
from conductor.engine.run_manifest import (
    BACKEND_CAPABILITY_PROVIDERS,
    BackendCapabilityProvider,
    ResolvedRunManifest,
    RunPreflight,
    effective_profile_name,
    executable_step_identity,
)
from conductor.exceptions import ConfigurationError
from conductor.execution import BundleRef
from conductor.execution.types import BundleSourcePaths
from conductor.filesystem import stat_or_none

if TYPE_CHECKING:
    from conductor.bundle.model import BundleManifest
    from conductor.bundle.oci_source import OciWorkflowFiles
    from conductor.config.schema import ProviderName

logger = logging.getLogger(__name__)

_PROGRAMMATIC_BUNDLE_ERROR = (
    "bundle-backed steps require a workflow file on disk for bundle collection; "
    "programmatic engine construction cannot collect a run bundle"
)
_CACHE_REMEDY = "run conductor plugin fetch / conductor bundle build to prime the cache"


def _executable_steps(config: WorkflowConfig) -> list[tuple[str, ExecutableStepBase]]:
    steps: list[tuple[str, ExecutableStepBase]] = []
    for step in config.agents:
        if isinstance(step, ExecutableStepBase):
            steps.append((executable_step_identity(step.name), step))
    for group in config.for_each:
        if isinstance(group.agent, ExecutableStepBase):
            steps.append(
                (
                    executable_step_identity(group.agent.name, for_each_group=group.name),
                    group.agent,
                )
            )
    return steps


def _workflow_steps(config: WorkflowConfig) -> list[WorkflowStepDef]:
    steps = [step for step in config.agents if isinstance(step, WorkflowStepDef)]
    steps.extend(
        group.agent for group in config.for_each if isinstance(group.agent, WorkflowStepDef)
    )
    return steps


def requires_remote_bundle(backend_name: str, provider: BackendCapabilityProvider | None) -> bool:
    """Local shares a workspace too, but only retained local consumers need a copy."""
    return (
        backend_name != "local"
        and provider is not None
        and provider.capabilities().shared_workspace
    )


def _remote_bundle_by_name(name: str) -> bool:
    return requires_remote_bundle(name, BACKEND_CAPABILITY_PROVIDERS.get(name))


def _step_requires_bundle(backend: str, step: ExecutableStepBase, retained_local: bool) -> bool:
    return _remote_bundle_by_name(backend) or (
        retained_local
        and backend == "local"
        and isinstance(step, (AgentDef, ScriptStepDef, MCPStepDef))
    )


def scan_subworkflow_docker_usage(
    workflow_path: Path,
    environment: ResolvedEnvironment,
) -> bool | None:
    """Compatibility wrapper for offline scans of remote shared-workspace consumers."""
    return scan_subworkflow_bundle_usage(workflow_path, environment)


def scan_subworkflow_bundle_usage(
    workflow_path: Path,
    environment: ResolvedEnvironment,
    *,
    retained_local: bool = False,
) -> bool | None:
    """Scan the closure once for remote shared-workspace or retained local consumers.

    Returns ``True`` when a consumer is found, ``False`` when the complete scanned
    closure needs no bundle, and ``None`` when usage cannot be determined, such as
    for a missing path, an unresolved sub-workflow reference, or the nesting-depth
    limit. Run preparation treats ``None`` as a reason to perform full collection,
    which surfaces the underlying error. For example, an unavailable offline
    reference may raise ``BundleUnfetchedError``.
    """
    root = Path(os.path.abspath(os.path.normpath(workflow_path.expanduser())))
    resolver = _Collector(root, environment, False, lambda message: logger.warning("%s", message))
    visited: set[tuple[int, int]] = set()

    def _scan(path: Path, depth: int) -> bool | None:
        info = stat_or_none(path)
        if info is None:
            return None
        identity = (info.st_dev, info.st_ino)
        if identity in visited:
            return False
        visited.add(identity)

        config = load_config(path)
        for key, step in _executable_steps(config):
            profile_name = effective_profile_name(
                step,
                key,
                config.workflow.defaults,
                environment,
            )
            profile = environment.document.profiles.get(profile_name)
            if profile is None:
                available = ", ".join(sorted(environment.document.profiles))
                raise ConfigurationError(
                    f"Step '{key}' names execution profile '{profile_name}', which is not "
                    f"defined in environment '{environment.name}' (defined profiles: "
                    f"{available}).",
                    suggestion="Define the profile in the environment document, or point the "
                    "step at one of the defined profiles.",
                )
            if _step_requires_bundle(profile.backend, step, retained_local):
                return True

        if depth >= MAX_SUBWORKFLOW_DEPTH and _workflow_steps(config):
            return None
        for step in _workflow_steps(config):
            try:
                child_path, _resolved = resolver._resolve_subworkflow(step.workflow, path.parent)
            except BundleError:
                return None
            result = _scan(child_path, depth + 1)
            if result is not False:
                return result
        return False

    return _scan(root, 0)


async def materialize_run_bundle(
    workflow_path: Path | None,
    environment: ResolvedEnvironment,
    *,
    on_topology: Callable[[tuple[CollectedAgentDependencies, ...]], None] | None = None,
    _preflight: RunPreflight | None = None,
) -> BundleRef:
    """Collect and publish one offline bundle, exposing run-local selections separately."""
    if workflow_path is None:
        raise ConfigurationError(_PROGRAMMATIC_BUNDLE_ERROR)

    def warning_sink(message: str) -> None:
        logger.warning("Bundle collection: %s", message)

    try:
        if _preflight is not None:
            collected = await asyncio.to_thread(_preflight.collect)
        else:
            collected = await asyncio.to_thread(
                collect_bundle,
                workflow_path,
                environment=environment,
                allow_network=False,
                on_warning=warning_sink,
            )
    except BundleError as exc:
        exc.suggestion = _CACHE_REMEDY
        raise

    if collected.descriptor.incomplete:
        details = ", ".join(collected.descriptor.incomplete)
        raise ConfigurationError(
            f"Run bundle closure is incomplete: {details}",
            suggestion=_CACHE_REMEDY,
        )

    store_path = await asyncio.to_thread(
        publish_bundle,
        collected.manifest,
        collected.files,
        collected.links,
        on_warning=warning_sink,
    )
    if on_topology is not None:
        on_topology(collected.agent_dependencies)
    return BundleRef(
        digest=collected.manifest.bundle_digest,
        store_path=str(store_path),
        root=collected.root,
        source_roots=collected.source_roots,
        agent_paths=collected.agent_paths,
    )


async def prepare_run_bundle(
    manifest: ResolvedRunManifest,
    workflow_path: Path | None,
    environment: ResolvedEnvironment,
    *,
    on_topology: Callable[[tuple[CollectedAgentDependencies, ...]], None] | None = None,
    oci_files: OciWorkflowFiles | None = None,
) -> BundleRef | None:
    """Prepare a bundle when the closure may use managed files.

    The first gate examines the already-resolved in-memory environment and is
    intentionally before every path probe or loader call. An environment with
    no remote shared workspace and no retention preserves the ordinary local
    path with zero bundle I/O. A workflow step's technical local placement is
    not a filesystem consumer; only its child's actual placement can opt in.
    """
    if oci_files is not None:
        return oci_bundle_ref(oci_files)

    retained_local = manifest.workspace is not None and manifest.workspace.persistence in {
        "durable",
        "on-failure",
    }
    if not retained_local and not any(
        _remote_bundle_by_name(profile.backend)
        for profile in environment.document.profiles.values()
    ):
        return None

    needs_bundle = any(
        _remote_bundle_by_name(profile.backend) for profile in manifest.profiles.values()
    )
    preflight = manifest._preflight
    if not needs_bundle:
        if workflow_path is None:
            raise ConfigurationError(_PROGRAMMATIC_BUNDLE_ERROR)
        if preflight is not None and preflight.collected is not None:
            for index, node in enumerate(preflight.nodes):
                active = preflight.config if index == 0 else node.config
                for key, step in _executable_steps(active):
                    name = effective_profile_name(step, key, active.workflow.defaults, environment)
                    backend = environment.document.profiles[name].backend
                    if _step_requires_bundle(backend, step, retained_local):
                        needs_bundle = True
        else:
            needs_bundle = (
                scan_subworkflow_bundle_usage(
                    workflow_path, environment, retained_local=retained_local
                )
                is not False
            )
    if not needs_bundle:
        return None
    return await materialize_run_bundle(
        workflow_path, environment, on_topology=on_topology, _preflight=preflight
    )


def oci_bundle_ref(files: OciWorkflowFiles) -> BundleRef:
    """Translate the existing verified CAS tree into the existing backend contract."""
    source = _oci_source_paths(
        files.declared.manifest, files.source.store_path, files.source.identity.entrypoint
    )
    return BundleRef(
        digest=files.source.identity.bundle_digest,
        store_path=source.store_path,
        root=source.root,
        source_roots=source.source_roots,
        agent_paths=source.agent_paths,
    )


def _oci_source_paths(manifest: BundleManifest, store: Path, entrypoint: str) -> BundleSourcePaths:
    from conductor.plugins.manifest import PLUGIN_MANIFESTS

    root = PurePosixPath(entrypoint).parent
    workflow_dirs = {
        PurePosixPath(entry.logical_path).parent
        for entry in manifest.entries
        if entry.origin_kind in {"workflow", "subworkflow", "subworkflow_registry"}
    }
    dependency_dirs = {
        PurePosixPath(entry.logical_path).parent
        for entry in manifest.entries
        if entry.origin_kind in {"skill", "plugin"} and entry.logical_path.endswith("/SKILL.md")
    }
    dependency_dirs.update(PurePosixPath(path).parent for path in manifest.skills_topology.values())
    dependency_dirs.update(
        PurePosixPath(path).parents[len(relative.parts) - 1]
        for path in manifest.plugins_topology.values()
        for relative in PLUGIN_MANIFESTS
        if path.endswith(f"/{relative.as_posix()}")
    )
    return BundleSourcePaths(
        store_path=str(store),
        root=root.relative_to("tree").as_posix(),
        source_roots=tuple(
            (str(store / directory), directory.relative_to("tree").as_posix())
            for directory in sorted(workflow_dirs)
        ),
        agent_paths=tuple(
            (str(store / directory), directory.relative_to("tree").as_posix())
            for directory in sorted(dependency_dirs)
        ),
        entries={entry.logical_path: entry.digest for entry in manifest.entries},
        skills_topology=dict(manifest.skills_topology),
        plugins_topology=dict(manifest.plugins_topology),
    )


def compose_oci_bundle(files: OciWorkflowFiles, destination: Path) -> BundleRef:
    """Populate an already-owned temporary directory from the verified closure."""

    identity = files.source.identity
    graph = files.source.composition
    assert graph is not None and identity.composition_digest is not None
    root_pin = parse_oci_reference(identity.pinned_ref)
    root_manifest = graph.manifests[root_pin.selector]
    if any(entry.logical_path.split("/")[1].casefold() == "oci" for entry in root_manifest.entries):
        raise BundleError("OCI composition root occupies the reserved tree/oci namespace.")
    sources: dict[str, BundleSourcePaths] = {}
    seen: set[str] = set()
    for pin in sorted(graph.receipts, key=lambda pin: (pin != root_pin, str(pin))):
        if pin.selector in seen:
            continue
        seen.add(pin.selector)
        receipt = graph.receipts[pin]
        prefix = "" if pin == root_pin else f"oci/{pin.selector.removeprefix('sha256:')}"
        manifest = graph.manifests[pin.selector]
        if prefix:
            for entry in manifest.entries:
                _components(f"tree/{prefix}/{entry.logical_path.removeprefix('tree/')}")
        store = oci_store_path(receipt.bundle_digest)
        source = _oci_source_paths(manifest, store, receipt.entrypoint)
        _stage_oci_source(manifest, store, destination / "tree" / prefix)
        sources[prefix] = source

    root = sources[""]
    return BundleRef(
        digest=identity.bundle_digest,
        store_path=root.store_path,
        root=root.root,
        source_roots=root.source_roots,
        agent_paths=root.agent_paths,
        projection_path=str(destination),
        workspace_digest=canonical_json_digest(
            {
                "version": 1,
                "source": identity.bundle_digest,
                "composition": identity.composition_digest,
            }
        ),
        sources=sources,
    )


def _stage_oci_source(manifest: BundleManifest, store: Path, target: Path) -> None:
    layout = _layout(manifest)
    try:
        for directory in sorted(layout.directories):
            _plain(store / directory, directory=True)
            (target / PurePosixPath(directory).relative_to("tree")).mkdir(
                parents=True, exist_ok=True
            )
        for logical, entry in layout.entries.items():
            path = target / PurePosixPath(logical).relative_to("tree")
            directory_link = logical in layout.directory_links
            if entry.link_target is not None:
                _verify_entry(store / logical, entry, directory_link=directory_link)
                path.symlink_to(
                    entry.link_target.replace("/", os.sep), target_is_directory=directory_link
                )
            else:
                source = store / logical
                original = _plain(source)
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
                with os.fdopen(os.open(source, flags), "rb") as reader:
                    opened = os.fstat(reader.fileno())
                    if (opened.st_dev, opened.st_ino) != (original.st_dev, original.st_ino):
                        raise BundleError("OCI workspace source changed while opening a file.")
                    with path.open("xb") as writer:
                        shutil.copyfileobj(reader, writer)
                if entry.executable:
                    path.chmod(0o755)
                _verify_entry(path, entry, directory_link=False)
    except OSError as exc:
        raise BundleError("Cannot materialize the verified OCI workspace source.") from exc


def packed_workflows(
    root: WorkflowConfig,
    path: Path,
    files: OciWorkflowFiles,
    *,
    effective_provider: ProviderName | None = None,
) -> Iterator[tuple[WorkflowConfig, Path, OciWorkflowFiles]]:
    """Walk declared children; explicit external registry nodes stay external."""
    if files.source.composition is not None:
        return _composed_workflows(
            root, path, files, effective_provider or root.workflow.runtime.provider.name
        )
    visited: set[Path] = set()

    def walk(
        config: WorkflowConfig, owner: Path, source: OciWorkflowFiles, depth: int
    ) -> Iterator[tuple[WorkflowConfig, Path, OciWorkflowFiles]]:
        if owner in visited:
            return
        visited.add(owner)
        yield config, owner, source
        if depth >= MAX_SUBWORKFLOW_DEPTH:
            return
        for step in _workflow_steps(config):
            child = source.child(owner, step.workflow)
            if child is not None:
                yield from walk(
                    ConfigLoader(oci_files=child.files).load(child.path),
                    child.path,
                    child.files,
                    depth + 1,
                )

    return walk(root, path, files, 0)


def _composed_workflows(
    root: WorkflowConfig, path: Path, files: OciWorkflowFiles, effective_provider: ProviderName
) -> Iterator[tuple[WorkflowConfig, Path, OciWorkflowFiles]]:
    from conductor.providers.capabilities import plugin_flavor_for

    active: set[tuple[str, str]] = set()
    completed: dict[tuple[str, str], int] = {}
    configs: dict[tuple[str, str], tuple[WorkflowConfig, tuple[bool, frozenset[int]]]] = {}
    declared_owners: set[tuple[str, str]] = set()

    def load(
        source: OciWorkflowFiles, owner: Path
    ) -> tuple[WorkflowConfig, tuple[bool, frozenset[int]]]:
        key = source.source.identity.pinned_ref, source.owner(owner)
        if key not in configs:
            loader = ConfigLoader(oci_files=source)
            configs[key] = loader.load(owner), loader.nonliteral_provider_selectors
        return configs[key]

    def walk(
        source: OciWorkflowFiles, owner: Path, depth: int
    ) -> Iterator[tuple[WorkflowConfig, Path, OciWorkflowFiles]]:
        pin, logical = key = source.source.identity.pinned_ref, source.owner(owner)
        if key in active:
            raise BundleError(f"Circular OCI sub-workflow reference at {pin} ({logical}).")
        previous = completed.get(key)
        if previous is not None and previous >= depth:
            return
        active.add(key)
        authored, (_, dynamic_steps) = load(source, owner)
        config = root if depth == 0 else authored
        steps = _workflow_steps(config)
        declared = {edge.ref for edge in source.source.children if edge.owner == logical}
        actual = {step.workflow for step in steps if step.workflow.startswith("oci://")}
        if declared != actual:
            raise BundleError(
                f"OCI child declarations disagree with {pin} ({logical}): "
                f"missing {sorted(actual - declared)!r}, unused {sorted(declared - actual)!r}."
            )
        if previous is None:
            declared_owners.update((pin, edge.owner) for edge in source.source.children)
            if depth and config.workflow.workspace is not None:
                raise ConfigurationError("Sub-workflow cannot override root workspace policy.")
            entrypoint, (dynamic_default, _) = load(source, source.entrypoint)
            default = entrypoint.workflow.runtime.provider.name
            runtime = config.workflow.runtime
            for index, step in enumerate((*config.agents, *(g.agent for g in config.for_each))):
                if not isinstance(step, AgentDef) or not (
                    (runtime.plugins if step.plugins is None else step.plugins)
                    or (runtime.skills if step.skills is None else step.skills)
                ):
                    continue
                if index in dynamic_steps or (step.provider is None and dynamic_default):
                    raise ConfigurationError(
                        f"OCI dependency provider for {step.name!r} in {logical} "
                        "must be authored as a literal.",
                        suggestion="Use a literal provider selector.",
                    )
                if plugin_flavor_for(step.provider or default) != plugin_flavor_for(
                    step.provider or effective_provider
                ):
                    raise ConfigurationError(
                        f"OCI provider override changes the dependency flavor for {step.name!r} "
                        f"in {logical}."
                    )
            yield config, owner, source
        for step in steps:
            if depth >= MAX_SUBWORKFLOW_DEPTH:
                raise BundleError(
                    f"OCI sub-workflow depth limit ({MAX_SUBWORKFLOW_DEPTH}) exceeded "
                    f"at {step.name!r} in {logical}."
                )
            if step.max_depth is not None and depth >= step.max_depth:
                raise BundleError(
                    f"OCI sub-workflow {step.name!r} max_depth ({step.max_depth}) exceeded "
                    f"in {logical}."
                )
            child = source.child(owner, step.workflow)
            if child is not None:
                yield from walk(child.files, child.path, depth + 1)
        active.remove(key)
        completed[key] = depth

    yield from walk(files, path, 0)
    if unused := declared_owners - completed.keys():
        raise BundleError(f"Unreachable OCI child declaration owners: {sorted(unused)!r}.")


def oci_local_dependencies(
    files: OciWorkflowFiles, config: WorkflowConfig, path: Path, default: ProviderName
) -> Iterator[CollectedAgentDependencies]:
    """Build the existing run-local selection from verified inputs, not from the workspace."""
    from conductor.plugins.registry import resolve_plugins
    from conductor.providers.capabilities import plugin_flavor_for
    from conductor.skills.frontmatter import read_skill_frontmatter
    from conductor.skills.registry import resolve_skill_plugin

    owner = files.owner(path)
    prefix = PurePosixPath(files.workspace_prefix)
    runtime = config.workflow.runtime
    steps: list[tuple[str | None, AgentDef]] = [
        (None, step) for step in config.agents if isinstance(step, AgentDef)
    ]
    steps.extend(
        (group.name, group.agent) for group in config.for_each if isinstance(group.agent, AgentDef)
    )
    for group_name, step in steps:
        if step.skills is None and runtime.skill_discovery.is_enabled:
            raise ConfigurationError(
                "OCI workflows cannot use project or personal skill discovery."
            )
        declared = files.skills(owner, runtime.skills if step.skills is None else step.skills)
        flavor = plugin_flavor_for(step.provider or default)
        plugins = resolve_plugins(
            runtime.plugins if step.plugins is None else step.plugins,
            manifest_reader=files.plugin_reader(owner, flavor),
        )
        selected = {skill.name: skill for skill in declared}
        for plugin in plugins:
            for skill in plugin.skills:
                selected.setdefault(skill.name, skill)
        skills: list[CollectedSkill] = []
        for skill in selected.values():
            owning_plugin = resolve_skill_plugin(skill.directory) if flavor == "claude" else None
            skills.append(
                CollectedSkill(
                    skill.name,
                    (prefix / files.owner(skill.directory).removeprefix("tree/")).as_posix(),
                    False,
                    read_skill_frontmatter(skill.directory).name,
                    (
                        prefix / files.owner(owning_plugin.plugin_root).removeprefix("tree/")
                    ).as_posix()
                    if owning_plugin is not None
                    else None,
                )
            )
        yield CollectedAgentDependencies(
            (prefix / owner.removeprefix("tree/")).as_posix(),
            step.name,
            tuple(skills),
            tuple(
                (
                    plugin.source,
                    (prefix / files.owner(plugin.root).removeprefix("tree/")).as_posix(),
                )
                for plugin in plugins
            ),
            group_name,
        )
