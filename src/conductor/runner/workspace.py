"""Service-side workspace transfer."""

import ctypes
import hashlib
import os
import re
import shutil
import stat
import sys
import tarfile
import tempfile
from collections.abc import Mapping
from graphlib import TopologicalSorter
from pathlib import Path
from typing import IO, Final

from conductor.execution import ExecutionSpecError
from conductor.execution.workspace_transfer import CHUNK, MAX_LINE, line, parse_line

_MARKER: Final = ".conductor-staged"
_DEVICE: Final = re.compile(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]", re.I)


def _require(condition: bool) -> None:
    if not condition:
        raise ExecutionSpecError("Invalid workspace transfer or volume")


def _parts(name: str, *, link: bool = False) -> list[str]:
    """Mirror portable bundle components without importing the collector or its SDKs."""
    parts = name.split("/")
    _require(bool(parts[0]) and len(name.encode()) <= 1024)
    for part in parts:
        if link and part in ("", ".", ".."):
            continue
        _require(
            bool(part)
            and not part.endswith((".", " "))
            and not re.search(r'[\x00-\x1f<>:"\\|?*]', part)
            and not _DEVICE.fullmatch(part.partition(".")[0].rstrip(" "))
        )
    return parts


def _layout(archive: tarfile.TarFile) -> set[str]:
    """Walk link targets against declared nodes only, expanding aliases before '..'."""
    seen: set[str] = set()
    directories = {""}
    leaves: set[str] = set()
    links: dict[str, list[str]] = {}
    for member in archive:
        name = member.name
        parts = _parts(name)
        _require(name not in seen and parts[0].casefold() != _MARKER)
        seen.add(name)
        _require(member.size >= 0 and not member.issparse())
        _require(set(member.pax_headers) <= {"path", "linkpath", "size"})
        directories.update("/".join(parts[:i]) for i in range(1, len(parts)))
        if member.isdir():
            _require(member.size == 0)
            directories.add(name)
        else:
            leaves.add(name)
            if member.issym():
                _require(member.size == 0)
                links[name] = _parts(member.linkname, link=True)
            else:
                _require(member.type in (tarfile.REGTYPE, tarfile.AREGTYPE))
    nodes = leaves | directories
    _require(bool(leaves) and not leaves.intersection(directories))
    _require(len({node.casefold() for node in nodes}) == len(nodes))
    graph = TopologicalSorter[str]()
    for directory in directories - {""}:
        graph.add(directory.rpartition("/")[0], directory)
    directory_links: set[str] = set()
    for name, parts in links.items():
        current = name.rpartition("/")[0]
        pending = list(reversed(parts))
        hops = 1
        while pending:
            step = pending.pop()
            _require(current in directories)
            if step == "..":
                _require(bool(current))
                current = current.rpartition("/")[0]
            elif step not in ("", "."):
                node = f"{current}/{step}" if current else step
                _require(node in nodes)
                if node in links:
                    hops += 1
                    _require(hops <= 40)  # Linux pathname resolution limit.
                    pending.extend(reversed(links[node]))
                else:
                    current = node
        if current in directories:
            directory_links.add(name)
            graph.add(name.rpartition("/")[0], current)
    graph.prepare()
    return directory_links


def _unpack(spool: IO[bytes], tree: Path) -> None:
    _ = spool.seek(0)
    with tarfile.open(fileobj=spool, mode="r:") as archive:
        directory_links = _layout(archive)
        # tarfile can silently stop on a bad header or the first zero block.
        _ = spool.seek(archive.offset)
        _require(spool.read(1024) == bytes(1024))
        while chunk := spool.read(CHUNK):
            _require(not any(chunk))
        tree.mkdir(mode=0o700)
        for member in archive.getmembers():
            path = tree / member.name
            path.parent.mkdir(parents=True, exist_ok=True)
            if member.isdir():
                path.mkdir(exist_ok=True)
            elif member.isreg():
                source = archive.extractfile(member)
                if source is None:
                    raise tarfile.ReadError
                flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
                with source, os.fdopen(os.open(path, flags, member.mode & 0o700), "wb") as target:
                    shutil.copyfileobj(source, target, CHUNK)
        for member in archive.getmembers():
            if member.issym():
                (tree / member.name).symlink_to(
                    member.linkname, target_is_directory=member.name in directory_links
                )


def _publish(source: Path, target: Path) -> None:
    """Never replace even an empty directory racing the initial volume scan."""
    if sys.platform == "linux":
        rename = ctypes.CDLL(None, use_errno=True).renameat2
        # AT_FDCWD, RENAME_NOREPLACE; no fallback to clobbering POSIX rename.
        if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1):
            raise OSError(ctypes.get_errno(), "Workspace publication failed")
    elif os.name == "nt":
        _ = source.rename(target)
    else:
        raise ExecutionSpecError("Workspace publication requires Linux")


def _stage(volume: Path, request: Mapping[str, str | int]) -> None:
    """Receive into a fresh private area and publish only a completely validated tree."""
    length, checksum = request.get("length"), request.get("sha256")
    if len(request) != 4 or type(length) is not int or not isinstance(checksum, str):
        raise ExecutionSpecError("Invalid archive header")
    _require(length > 0 and length % 512 == 0)
    for entry in volume.iterdir():
        _require(entry.name == "lost+found" and stat.S_ISDIR(entry.lstat().st_mode))
    with tempfile.TemporaryDirectory(dir=volume) as directory:
        tree = Path(directory) / "tree"
        with tempfile.TemporaryFile(dir=directory) as spool:
            hashed = hashlib.sha256()
            while length:
                chunk = sys.stdin.buffer.read(min(length, CHUNK))
                _require(bool(chunk))
                hashed.update(chunk)
                _ = spool.write(chunk)
                length -= len(chunk)
            _require(not sys.stdin.buffer.read(1) and hashed.hexdigest() == checksum)
            _unpack(spool, tree)
        _publish(tree, volume / "tree")
        pending = Path(directory) / _MARKER
        _ = pending.write_bytes(line(staging_digest=request["staging_digest"]))
        _publish(pending, volume / _MARKER)


def _main(volume: Path) -> int:
    """The physical mount is injectable only by internal process tests."""
    try:
        _require(len(sys.argv) == 2 and sys.argv[1] in ("stage", "verify"))
        operation = sys.argv[1]
        request = parse_line(sys.stdin.buffer.readline(MAX_LINE + 1))
        digest = request["staging_digest"]
        _require(stat.S_ISDIR(volume.lstat().st_mode))
        if operation == "stage":
            _stage(volume, request)
        else:
            _require(len(request) == 2 and not sys.stdin.buffer.read(1))
            _require(stat.S_ISDIR((volume / "tree").lstat().st_mode))
            marker = volume / _MARKER
            info = marker.lstat()
            _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
            with marker.open("rb") as stream:
                _require(parse_line(stream.read(MAX_LINE + 1)) == request)
        _ = sys.stdout.buffer.write(line(staging_digest=digest, operation=operation))
        _ = sys.stdout.buffer.flush()
        return 0
    except (OSError, ValueError, tarfile.TarError, EOFError, RecursionError, OverflowError):
        print("Workspace operation failed; check volume and rebuild runner_image.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(_main(Path("/volume")))
