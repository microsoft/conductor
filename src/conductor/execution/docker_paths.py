"""Map Docker agent dependencies and lexical working directory candidates."""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

from conductor.exceptions import ConfigurationError
from conductor.execution.types import AgentSpec, BundleRef, BundleSourcePaths

_REMEDY = (
    "Declare the path under workflow.bundle.additional_roots or include the skill/plugin "
    "in the workflow bundle before running the agent in Docker."
)


class MappedDockerWorkingDir(str):
    """Container cwd whose final spelling is ready for Docker argv."""


class VerifiedDockerDirectory(MappedDockerWorkingDir):
    """Container cwd already checked against a verified OCI tree on the host."""


@dataclass(frozen=True, slots=True)
class DockerAgentPathMapping:
    """Invocation with bundled skills and ordered candidates for live cwd selection."""

    spec: AgentSpec
    working_dir_candidates: tuple[str, ...]


def _matches_file(source: Path, logical: str, layout: BundleSourcePaths) -> bool:
    if not source.is_file() or logical not in layout.entries:
        return False
    if source.is_symlink():
        staged = Path(layout.store_path) / logical
        return staged.is_file() and source.read_bytes() == staged.read_bytes()
    digest = "sha256:" + hashlib.sha256(source.read_bytes()).hexdigest()
    return digest == layout.entries[logical]


def _map_skill(directory: str, layout: BundleSourcePaths, prefix: str | None) -> str:
    source = Path(os.path.abspath(directory))
    paths = {
        os.path.normcase(os.path.abspath(host)): namespace for host, namespace in layout.agent_paths
    }
    namespace = paths.get(os.path.normcase(str(source)))
    if namespace is not None and ".." not in namespace.split("/"):
        topology = "tree/" + namespace + "/SKILL.md"
        staged = (PurePosixPath("/workspace") / (prefix or "") / namespace).as_posix()
        # A composed source's indexed entries were checked while creating its owned tree.
        # Only the legacy bundle needs to compare external host paths with that tree.
        if (
            topology in layout.entries
            and topology in layout.skills_topology.values()
            and (prefix is not None or _matches_file(source / "SKILL.md", topology, layout))
        ):
            if namespace.startswith("skills/"):
                return staged
            if namespace.startswith("plugins/"):
                plugin_name = namespace.split("/")[1]
                plugin_manifest = layout.plugins_topology.get(plugin_name)
                if (
                    isinstance(plugin_manifest, str)
                    and plugin_manifest in layout.entries
                    and plugin_manifest.startswith(f"tree/plugins/{plugin_name}/")
                    and ".." not in plugin_manifest.split("/")
                ):
                    relative = plugin_manifest.removeprefix(f"tree/plugins/{plugin_name}/")
                    plugin_root = next(
                        (
                            Path(host)
                            for host, mapped in layout.agent_paths
                            if mapped == f"plugins/{plugin_name}"
                        ),
                        None,
                    )
                    if plugin_root is not None and (
                        prefix is not None
                        or _matches_file(plugin_root / relative, plugin_manifest, layout)
                    ):
                        return staged
    raise ConfigurationError(
        f"Agent skill directory {directory!r} is not present in the staged bundle topology.",
        suggestion=_REMEDY,
    )


def docker_source_paths(path: Path, bundle: BundleRef) -> tuple[str, ...]:
    """Translate a host source through declared roots, most specific first."""
    source = Path(os.path.abspath(path))
    candidates: dict[str, None] = {}
    for host, namespace in sorted(bundle.source_roots, key=lambda item: -len(item[0])):
        root = Path(os.path.abspath(host))
        if source.is_relative_to(root):
            relative = source.relative_to(root)
            candidates[posixpath.join("/workspace", (Path(namespace) / relative).as_posix())] = None
    return tuple(candidates)


def _working_dir_candidates(value: str | None, bundle: BundleRef) -> tuple[str, ...]:
    if value is None:
        return ()
    if "\0" in value:
        raise ConfigurationError(f"Agent working_dir {value!r} contains a NUL character.")
    if isinstance(value, VerifiedDockerDirectory):
        return (value,)
    if value == "/workspace" or value.startswith("/workspace/"):
        candidate = posixpath.normpath(value)
        if candidate.startswith("/workspace/"):
            return (candidate,)
        if candidate != "/workspace":
            raise ConfigurationError(
                f"Agent working_dir {value!r} escapes the staged bundle", suggestion=_REMEDY
            )
        raise ConfigurationError(
            f"Agent working_dir {value!r} is outside the staged Docker bundle.",
            suggestion=_REMEDY,
        )
    if value.startswith("~") or os.path.isabs(value):
        candidates = docker_source_paths(Path(value).expanduser(), bundle)
        if candidates:
            return candidates
    else:
        parts = Path(os.path.normpath(value)).parts
        base = posixpath.normpath(posixpath.join("/workspace", bundle.root))
        candidate = posixpath.normpath(posixpath.join(base, *parts))
        if candidate == base or candidate.startswith(base + "/"):
            return (candidate,)
        raise ConfigurationError(
            f"Agent working_dir {value!r} escapes the staged bundle", suggestion=_REMEDY
        )
    raise ConfigurationError(
        f"Agent working_dir {value!r} is outside the staged Docker bundle.",
        suggestion=_REMEDY,
    )


def map_agent_paths(spec: AgentSpec, bundle: BundleRef | None) -> DockerAgentPathMapping:
    """Map host agent paths onto their published Docker workspace locations.

    Args:
        spec: Agent invocation with host-side skill and working directories.
        bundle: Published bundle containing the staged files and path mapping.

    Returns:
        The invocation with staged skill directories and candidates to check in the runner.

    Raises:
        ConfigurationError: If the bundle topology is unreadable or a required
            host component is missing from the published bundle.
    """
    if bundle is None:
        raise ConfigurationError("Docker agent realm requires a published run bundle")
    prefix = spec.workspace_prefix
    if prefix is not None or bundle.sources:
        layout = bundle.sources.get(prefix) if prefix is not None else None
        if layout is None:
            raise ConfigurationError("Docker agent has no matching OCI workspace source.")
        assert prefix is not None
        candidates = _working_dir_candidates(
            spec.working_dir if spec.working_dir is not None else ".", bundle
        )
    else:
        layout = _legacy_source_paths(bundle)
        candidates = _working_dir_candidates(spec.working_dir, bundle)
    return DockerAgentPathMapping(
        spec=replace(
            spec,
            skill_directories=tuple(
                _map_skill(path, layout, prefix) for path in spec.skill_directories
            ),
        ),
        working_dir_candidates=candidates,
    )


def _legacy_source_paths(bundle: BundleRef) -> BundleSourcePaths:
    try:
        manifest = json.loads((Path(bundle.store_path) / "bundle.json").read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or not all(
            isinstance(manifest.get(name), dict) for name in ("skills_topology", "plugins_topology")
        ):
            raise ValueError("invalid bundle topology")
        entries = {entry["logical_path"]: entry["digest"] for entry in manifest["entries"]}
    except (OSError, KeyError, ValueError, TypeError) as exc:
        raise ConfigurationError("Docker agent bundle has no readable topology") from exc
    return BundleSourcePaths(
        bundle.store_path,
        bundle.root,
        bundle.source_roots,
        bundle.agent_paths,
        entries,
        manifest["skills_topology"],
        manifest["plugins_topology"],
    )
