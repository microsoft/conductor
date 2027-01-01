"""Lexical addresses in a mounted run bundle, independent of the host filesystem."""

from __future__ import annotations

import os
import posixpath
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Final

from conductor.execution.errors import ExecutionSpecError
from conductor.execution.types import BundleRef

WORKSPACE: Final = "/workspace"


class MappedWorkingDir(str):
    """Final container spelling, including any significant whitespace."""


class VerifiedDirectory(MappedWorkingDir):
    """Directory translated from a verified OCI projection, not a live existence check."""


def workspace_source_paths(path: Path, bundle: BundleRef) -> tuple[str, ...]:
    """Translate a host source through declared roots, most specific first."""
    source = Path(os.path.abspath(path))
    candidates: dict[str, None] = {}
    for host, namespace in sorted(bundle.source_roots, key=lambda item: -len(item[0])):
        root = Path(os.path.abspath(host))
        if source.is_relative_to(root):
            relative = source.relative_to(root)
            candidates[posixpath.join(WORKSPACE, (Path(namespace) / relative).as_posix())] = None
    return tuple(candidates)


def map_workspace_directory(value: str | None, root: str) -> MappedWorkingDir:
    """Confine relative paths to the run base and absolute paths to the mount."""
    path = "." if value is None else value
    if not path.strip() or "\0" in path or "\\" in path or path.startswith(("//", "~")):
        raise ExecutionSpecError("working_dir must be a non-empty portable POSIX path.")
    base = PurePosixPath(root)
    if base.anchor or ".." in base.parts or "\\" in root or "\0" in root or not root:
        raise ExecutionSpecError("Invalid working_dir bundle root.")
    mount = PurePosixPath(WORKSPACE)
    relative = PurePosixPath(path)
    if relative.is_absolute():
        if not relative.is_relative_to(mount):
            raise ExecutionSpecError("Absolute working_dir must be inside /workspace.")
        relative = relative.relative_to(mount)
        base = PurePosixPath()
    # Check each component before normalization: ../main must not leave and re-enter main.
    parts: list[str] = []
    for part in relative.parts:
        if PureWindowsPath(part).drive:
            raise ExecutionSpecError("working_dir must not contain a Windows drive.")
        if part == "..":
            if not parts:
                raise ExecutionSpecError("working_dir escapes its workspace base.")
            parts.pop()
        else:
            parts.append(part)
    return MappedWorkingDir(mount.joinpath(base, *parts).as_posix())
