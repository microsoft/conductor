#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
# ─── How to run ───
# In the init container: python -I -B -S /opt/conductor/install.py
# The step must mount the same volume read-only.
"""Install the runner payload into the init container's empty volume."""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path


def _validate_link(root: Path, path: Path) -> None:
    """Reject even a link that leaves the runtime and then returns to it."""
    parent = path.parent
    pending = [path.name]
    remaining = 40  # Linux pathname resolution limit
    while pending:
        part = pending.pop()
        if part == "..":
            if parent == root:
                raise OSError("Runtime link escapes the Python tree")
            parent = parent.parent
            continue
        entry = parent / part
        if stat.S_ISLNK(entry.lstat().st_mode):
            link = entry.readlink()
            if link.is_absolute() or not remaining:
                raise OSError("Absolute or cyclic runtime link")
            remaining -= 1
            pending.extend(reversed(link.parts))
        else:
            parent = entry
    path.stat()


def _validate_tree(root: Path, directory: Path) -> None:
    """Check every entry of the immutable image before writing to the volume."""
    for path in directory.iterdir():
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            _validate_tree(root, path)
        elif stat.S_ISLNK(mode):
            _validate_link(root, path)
        elif not stat.S_ISREG(mode):
            raise OSError("Unexpected special file in Python runtime")


def _copy_file(source: Path, destination: Path) -> None:
    """Preserve executable status without inheriting privileged bits or a restrictive umask."""
    with source.open("rb") as reader, destination.open("xb") as writer:
        shutil.copyfileobj(reader, writer)
        os.fchmod(writer.fileno(), 0o755 if os.fstat(reader.fileno()).st_mode & 0o111 else 0o644)


def _copy_tree(source: Path, target: Path) -> None:
    """Copy only payload data, not image ownership, ACLs or extended attributes."""
    target.mkdir()
    target.chmod(0o755)
    for path in source.iterdir():
        destination = target / path.name
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            destination.symlink_to(os.readlink(path))
        elif stat.S_ISDIR(mode):
            _copy_tree(path, destination)
        else:
            _copy_file(path, destination)


def install(source: Path, target: Path) -> None:
    """Populate an exclusive emptyDir, never merging an earlier attempt."""
    runtime = source / "python"
    script = source / "script.py"
    for directory in (target, source, runtime):
        if not stat.S_ISDIR(directory.lstat().st_mode):
            raise NotADirectoryError("Expected a real runner directory")
    if any(target.iterdir()):
        raise FileExistsError("Runner volume must be empty")
    if not stat.S_ISREG(script.lstat().st_mode) or not script.stat().st_size:
        raise OSError("Missing or invalid runner script")
    _validate_tree(runtime, runtime)
    binary = runtime / "bin/python3"
    if not binary.is_file() or not os.access(binary, os.X_OK) or not binary.stat().st_size:
        raise OSError("Missing or invalid Python executable")
    _copy_tree(runtime, target / "python")
    _copy_file(script, target / "script.py")


if __name__ == "__main__":
    try:
        install(Path("/opt/conductor"), Path("/opt/conductor-exec"))
    except OSError as error:
        raise SystemExit(f"Runner installation failed: {error}") from None
