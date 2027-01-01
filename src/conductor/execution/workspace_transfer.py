"""Private workspace transfer protocol."""

import hashlib
import json
import os
import re
import stat
import tarfile
import tempfile
from collections.abc import Generator, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import Final, Literal, TypedDict

from conductor.execution import BundleRef, ExecutionSpecError, WorkspaceAttachError

CHUNK: Final = 65536
MAX_LINE: Final = 4096
type Operation = Literal["stage", "verify"]
type _Record = dict[str, str | int]


class _Entry(TypedDict):
    executable: bool
    logical_path: str


class _Manifest(TypedDict):
    entries: list[_Entry]


def line(**fields: str | int) -> bytes:
    return json.dumps({"version": 1, **fields}).encode() + b"\n"


def _unique(pairs: list[tuple[str, str | int]]) -> Mapping[str, str | int]:
    fields = dict(pairs)
    if len(fields) != len(pairs) or any(type(v) not in (str, int) for v in fields.values()):
        raise ExecutionSpecError("Invalid workspace fields")
    return fields


def parse_line(data: bytes) -> Mapping[str, str | int]:
    """Accept one bounded, flat JSON record; booleans are not protocol integers."""
    if len(data) > MAX_LINE or not data.endswith(b"\n") or b"\n" in data[:-1]:
        raise ExecutionSpecError("Invalid workspace record")
    fields: _Record | list[str] | str | float | None = json.loads(
        data.decode(), object_pairs_hook=_unique
    )
    if not isinstance(fields, dict) or fields.get("version") != 1:
        raise ExecutionSpecError("Incompatible workspace version; rebuild runner_image.")
    digest = fields.get("staging_digest")
    if not isinstance(digest, str) or not re.fullmatch("sha256:[0-9a-f]{64}", digest):
        raise ExecutionSpecError("Invalid workspace identity")
    return fields


def _windows_executables(bundle: BundleRef) -> set[str]:
    """Windows stat loses the executable bit; read only that metadata from each source."""
    stores = {prefix: source.store_path for prefix, source in bundle.sources.items()}
    paths: set[str] = set()
    for prefix, store in (stores or {"": bundle.store_path}).items():
        manifest = Path(store) / "bundle.json"
        if not stat.S_ISREG(manifest.lstat().st_mode):
            raise ExecutionSpecError("Invalid bundle manifest")
        content: _Manifest = json.loads(manifest.read_bytes())
        for entry in content["entries"]:
            if entry["executable"] is True:
                paths.add((Path(prefix) / entry["logical_path"].removeprefix("tree/")).as_posix())
    return paths


def _pack(bundle: BundleRef, path: Path) -> None:
    tree = Path(bundle.projection_path or bundle.store_path) / "tree"
    if not stat.S_ISDIR(tree.lstat().st_mode) or tree.is_junction():
        raise ExecutionSpecError("Expected a workspace directory")
    executables = _windows_executables(bundle) if os.name == "nt" else None
    with tarfile.open(path, "w") as archive:
        pending = [tree]
        while pending:
            for child in sorted(pending.pop().iterdir()):
                name = child.relative_to(tree).as_posix()
                info = child.lstat()
                member = tarfile.TarInfo(name)
                if stat.S_ISLNK(info.st_mode):
                    member.type = tarfile.SYMTYPE
                    member.linkname = os.readlink(child).replace(os.sep, "/")
                elif stat.S_ISDIR(info.st_mode) and not child.is_junction():
                    pending.append(child)
                    member.type = tarfile.DIRTYPE
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    member.mode = info.st_mode & 0o777
                    if executables is not None:
                        member.mode = 0o700 if name in executables else 0o600
                    member.size = info.st_size
                    with child.open("rb") as source:
                        if not os.path.samestat(info, os.fstat(source.fileno())):
                            raise ExecutionSpecError("Workspace changed during transfer")
                        archive.addfile(member, source)
                    continue
                else:
                    raise ExecutionSpecError("Unsupported workspace entry")
                archive.addfile(member)


@dataclass(frozen=True, slots=True)
class WorkspaceRequest:
    """One service exec, independent of the script bootstrap and transport."""

    operation: Operation
    bundle: BundleRef

    @property
    def command(self) -> tuple[str, ...]:
        return ("python", "-I", "-m", "conductor.runner.workspace", self.operation)

    @contextmanager
    def chunks(self) -> Generator[Iterator[bytes]]:
        """Keep the private spool alive only for the duration of one upload."""
        digest = self.bundle.staging_digest
        if self.operation == "verify":
            yield iter((line(staging_digest=digest),))
            return
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "workspace.tar"
            _pack(self.bundle, path)
            with path.open("rb") as stream:
                checksum = hashlib.file_digest(stream, "sha256").hexdigest()
            header = line(staging_digest=digest, length=path.stat().st_size, sha256=checksum)
            with path.open("rb") as stream:
                yield chain((header,), iter(lambda: stream.read(CHUNK), b""))

    def confirm(self, stdout: bytes, success: bool) -> None:
        """Only a matching receipt plus clean external completion proves readiness."""
        try:
            if success is True and parse_line(stdout) == {
                "version": 1,
                "staging_digest": self.bundle.staging_digest,
                "operation": self.operation,
            }:
                return
        except (ValueError, RecursionError):
            raise WorkspaceAttachError("Invalid workspace reply; rebuild runner_image.") from None
        raise WorkspaceAttachError(
            "Workspace not confirmed; check volume and rebuild runner_image."
        )
