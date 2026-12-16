"""Validate OCI RunBundle layers and publish them into the ordinary bundle store."""

from __future__ import annotations

import gzip
import hashlib
import os
import re
import shutil
import stat
import sys
import tarfile
import tempfile
import zlib
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import IO, TYPE_CHECKING, Final, NamedTuple, assert_never

from conductor.bundle import store
from conductor.bundle.errors import BundleError
from conductor.bundle.model import BundleEntry, BundleManifest
from conductor.bundle.oci import (
    MAX_INNER_MANIFEST_BYTES,
    MAX_LAYER_BYTES,
    MAX_PATH_BYTES,
    MAX_TAR_BYTES,
    OciBindings,
    OciChildren,
    OciConfig,
    OciFormatError,
    OciReference,
    _load,
    _manifest_input,
    binding_wire,
    check_receipt_size,
    encode_oci_config,
    prepare_oci_config,
    projected_relative_path,
)
from conductor.filesystem import stat_or_none

if TYPE_CHECKING:
    from conductor.bundle.collector import CollectedBundle

_MANIFEST: Final = store._STORE_MANIFEST_COPY.as_posix()
_CHUNK: Final = 64 * 1024
_BLOCK: Final = tarfile.BLOCKSIZE
_DEVICE: Final = re.compile(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]", re.I)
_INVALID: Final = re.compile(r'[\x00-\x1f<>:"\\|?*]')
_PLUGIN_MANIFEST_SUFFIXES: Final = ("/.claude-plugin/plugin.json", "/.github/plugin/plugin.json")
_WORKFLOW_ORIGINS: Final = frozenset({"workflow", "subworkflow", "subworkflow_registry"})


class BundleImportError(BundleError):
    """An unsafe layer, corrupt CAS entry or failed filesystem operation."""


class _Tree(NamedTuple):
    entries: dict[str, BundleEntry]
    directories: set[str]
    directory_links: set[str]
    resolved_links: dict[str, str]


def _components(path: str, *, link: bool = False) -> list[str]:
    parts = path.split("/")
    if len(path.encode("utf-8")) > MAX_PATH_BYTES or not parts[0]:
        raise BundleImportError(f"Invalid bundle path: {path!r}")
    for part in parts:
        if link and part in ("", ".", ".."):
            continue
        if (
            not part
            or part.endswith((".", " "))
            or _INVALID.search(part)
            or _DEVICE.fullmatch(part.partition(".")[0].rstrip(" "))
        ):
            raise BundleImportError(f"Non-portable bundle path: {path!r}")
    return parts


def _layout(manifest: BundleManifest) -> _Tree:
    entries = {entry.logical_path: entry for entry in manifest.entries}
    directories: set[str] = set()
    links: dict[str, list[str]] = {}
    for path, entry in entries.items():
        parts = _components(path)
        if len(parts) < 2 or parts[0] != "tree":
            raise BundleImportError(f"Bundle payload is outside tree/: {path!r}")
        directories.update("/".join(parts[:i]) for i in range(1, len(parts)))
        if (target := entry.link_target) is not None:
            if entry.size or entry.executable or _digest(target.encode("utf-8")) != entry.digest:
                raise BundleImportError(f"Invalid manifest symlink: {path!r}")
            links[path] = _components(target, link=True)
    nodes = directories | entries.keys()
    if directories & entries.keys() or len({p.casefold() for p in nodes}) != (
        len(directories) + len(entries)
    ):
        raise BundleImportError("Colliding bundle paths")
    resolved: dict[str, str] = {}
    for path in links:
        _resolve_link(path, links, nodes, directories, resolved)
    # Recursive walks follow both ordinary children and aliases to resolved directories.
    graph: TopologicalSorter[str] = TopologicalSorter()
    for directory in sorted(directories - {"tree"}):
        graph.add(directory.rpartition("/")[0], directory)
    directory_links: set[str] = set()
    for path, target in resolved.items():
        if target in directories:
            graph.add(path.rpartition("/")[0], target)
            directory_links.add(path)
    try:
        graph.prepare()
    except CycleError as exc:
        raise BundleImportError("Cycle in bundle directory topology") from exc
    for topology, basename in (
        (manifest.skills_topology, "SKILL.md"),
        (manifest.plugins_topology, "plugin.json"),
    ):
        for path in topology.values():
            parts = _components(path)
            if len(parts) < 2 or parts[0] != "tree" or parts[-1] != basename:
                raise BundleImportError(f"Invalid bundle topology path: {path!r}")
            # The discovery name belongs to the alias, not necessarily its target.
            current = "tree"
            for part in parts[1:]:
                if current not in directories:
                    raise BundleImportError(f"Invalid bundle topology traversal: {path!r}")
                current = f"{current}/{part}"
                current = resolved.get(current, current)
            if current not in entries or entries[current].kind != "file":
                raise BundleImportError(f"Bundle topology does not name a declared file: {path!r}")
    return _Tree(entries, directories, directory_links, resolved)


def _binding_file(tree: _Tree, path: str) -> BundleEntry:
    parts = _components(path)
    if len(parts) < 2 or parts[0] != "tree":
        raise BundleImportError(f"OCI binding path is outside tree/: {path!r}")
    current = "tree"
    for part in parts[1:]:
        if current not in tree.directories:
            raise BundleImportError(f"Invalid OCI binding traversal: {path!r}")
        current = f"{current}/{part}"
        current = tree.resolved_links.get(current, current)
    entry = tree.entries.get(current)
    if entry is None or entry.kind != "file":
        raise BundleImportError(f"OCI binding does not name a declared file: {path!r}")
    return entry


class OciDeclaredFiles:
    """Resolve file aliases against the same declared layout as the importer."""

    def __init__(self, store_path: Path, manifest: BundleManifest) -> None:
        self.store_path = store_path
        self.manifest = manifest
        self._tree = _layout(manifest)

    def file(self, logical_path: str) -> tuple[Path, BundleEntry]:
        """Check the declared and physical targets before a consumer reads the file."""
        entry = _binding_file(self._tree, logical_path)
        physical = self.store_path / entry.logical_path
        with _diagnose():
            if (self.store_path / logical_path).resolve(strict=True) != physical:
                raise BundleImportError(
                    f"OCI file no longer maps to its declared target: {logical_path!r}"
                )
            _plain(physical)
        return physical, entry

    def plain_template(self, logical_path: str, *, search_root: str) -> Path | None:
        """Check the prompt's projected address; other roots are not Jinja search paths."""
        path = self.store_path / logical_path
        with _diagnose():
            if path.resolve() != path:
                raise BundleImportError(f"Cannot preserve Jinja route for {logical_path!r}")
            if logical_path in self._tree.entries:
                return self.file(logical_path)[0]
            if logical_path not in self._tree.directories:
                parent, _, name = logical_path.rpartition("/")
                if (
                    parent == search_root
                    and parent in self._tree.directories
                    and projected_relative_path(logical_path, name) == logical_path
                ):
                    _components(logical_path)
                    _plain(path.parent, directory=True)
                    try:
                        path.lstat()
                    except FileNotFoundError:
                        return None
                elif (
                    parent != search_root
                    and (search_root == "tree/main" or search_root.startswith("tree/main/"))
                    and logical_path.startswith(f"{search_root}/")
                    and stat_or_none(path) is None
                ):
                    # Preserve existing nested lookups in the main projection.
                    return None
        raise BundleImportError(f"Cannot prove an OCI Jinja template: {logical_path!r}")

    def verify_projection(self, work: Path, logical: str) -> Path:
        """Verify only the subtree a native provider will receive, not the live work tree."""
        root = work / logical.removeprefix("tree/")
        if logical not in self._tree.directories:
            raise BundleImportError(f"OCI provider directory is not declared: {logical!r}")
        prefix = f"{logical}/"
        expected = {
            path
            for path in self._tree.directories | self._tree.entries.keys()
            if path.startswith(prefix)
        }
        with _diagnose():
            resolved_work = work.resolve(strict=True)
            if root.resolve(strict=True) != resolved_work / logical.removeprefix("tree/"):
                raise BundleImportError("OCI provider directory no longer has its selected mapping")
            pending = [(root, logical)]
            while pending:
                directory, name = pending.pop()
                _plain(directory, directory=True)
                for child in directory.iterdir():
                    address = f"{name}/{child.name}"
                    if address not in expected:
                        raise BundleImportError("OCI provider projection contains undeclared nodes")
                    expected.remove(address)
                    if address in self._tree.directories:
                        pending.append((child, address))
                    else:
                        entry = self._tree.entries[address]
                        _verify_entry(
                            child, entry, directory_link=address in self._tree.directory_links
                        )
                        if entry.kind == "symlink" and not child.resolve(
                            strict=True
                        ).is_relative_to(root):
                            raise BundleImportError("OCI provider projection has an escaping link")
            if expected:
                raise BundleImportError("OCI provider projection is missing selected nodes")
        return root


def _check_dependencies(tree: _Tree, bindings: OciBindings, children: OciChildren) -> None:
    for child in children:
        if _binding_file(tree, child.owner).origin_kind not in _WORKFLOW_ORIGINS:
            raise BundleImportError("Wrong owner kind for OCI child")
    for binding in bindings:
        owner = _binding_file(tree, binding.owner)
        match binding.kind:
            case "plugin_mcp":
                owner_ok = owner.origin_kind == "plugin" and binding.owner.endswith(
                    _PLUGIN_MANIFEST_SUFFIXES
                )
            case "file" | "yamlfile":
                owner_ok = owner.origin_kind in _WORKFLOW_ORIGINS | {"include"}
            case "workflow" | "plugin" | "skill":
                owner_ok = owner.origin_kind in _WORKFLOW_ORIGINS
            case unreachable:
                assert_never(unreachable)
        if not owner_ok:
            raise BundleImportError(f"Wrong owner kind for OCI {binding.kind} binding")
        for path in binding.targets:
            target = _binding_file(tree, path)
            match binding.kind:
                case "file" | "yamlfile":
                    target_ok = True  # Tags may read any regular file.
                case "workflow":
                    target_ok = target.origin_kind in _WORKFLOW_ORIGINS
                case "plugin":
                    target_ok = target.origin_kind == "plugin" and path.endswith(
                        _PLUGIN_MANIFEST_SUFFIXES
                    )
                case "plugin_mcp":
                    target_ok = target.origin_kind == "plugin" and not path.endswith(
                        (*_PLUGIN_MANIFEST_SUFFIXES, "/SKILL.md")
                    )
                case "skill":
                    target_ok = target.origin_kind in {"skill", "plugin"} and path.endswith(
                        "/SKILL.md"
                    )
                case unreachable:
                    assert_never(unreachable)
            if not target_ok:
                raise BundleImportError(f"Wrong target kind for OCI {binding.kind} binding")


def _resolve_link(
    path: str,
    links: dict[str, list[str]],
    nodes: set[str],
    directories: set[str],
    resolved: dict[str, str],
) -> None:
    """Resolve POSIX link walks against declared nodes, without filesystem access."""
    if path in resolved:
        return
    stack: list[tuple[str, Iterator[str]]] = [(path, iter(links[path]))]
    active = {path}
    current = path.rpartition("/")[0]
    while stack:
        owner, parts = stack[-1]
        part = next(parts, None)
        if part is None:
            resolved[owner] = current
            active.remove(owner)
            stack.pop()
            continue
        if current not in directories or (part == ".." and current == "tree"):
            raise BundleImportError(f"Invalid traversal in bundle symlink: {path!r}")
        if part == "..":
            current = current.rpartition("/")[0]
        elif part not in ("", "."):
            current = f"{current}/{part}"
            if current not in nodes or current in active:
                raise BundleImportError(f"Missing target or cycle in bundle symlink: {path!r}")
            if current in resolved:
                current = resolved[current]
            elif current in links:
                active.add(current)
                stack.append((current, iter(links[current])))
                current = current.rpartition("/")[0]


def _digest(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _file_digest(data: IO[bytes]) -> str:
    hashed = hashlib.sha256()
    while chunk := data.read(_CHUNK):
        hashed.update(chunk)
    return f"sha256:{hashed.hexdigest()}"


def _parse_manifest(raw: bytes) -> BundleManifest:
    parsed = _manifest_input(_load(raw, MAX_INNER_MANIFEST_BYTES))
    return BundleManifest.model_validate(parsed, strict=True)


@contextmanager
def _read_archive(layer: Path, manifest: BundleManifest, tree: _Tree) -> Generator[tarfile.TarFile]:
    with layer.open("rb") as source, tempfile.TemporaryFile() as decoded:
        if os.fstat(source.fileno()).st_size > MAX_LAYER_BYTES:
            raise BundleImportError("Compressed bundle layer exceeds its byte limit")
        with gzip.GzipFile(fileobj=source) as compressed:
            total = 0
            while chunk := compressed.read(_CHUNK):
                total += len(chunk)
                if total > MAX_TAR_BYTES:
                    raise BundleImportError("Decoded bundle tar exceeds its byte limit")
                decoded.write(chunk)
        decoded.seek(0)
        with tarfile.open(fileobj=decoded, mode="r:") as tar:
            seen: set[str] = set()
            end = 0
            for member in tar:
                name = member.name
                if name in seen or (name != _MANIFEST and name not in tree.entries):
                    raise BundleImportError(f"Unexpected or duplicate bundle member: {name!r}")
                sparse_pax = any(k.startswith("GNU.sparse.") for k in member.pax_headers)
                if member.issparse() or sparse_pax:
                    raise BundleImportError(f"Sparse bundle member: {name!r}")
                seen.add(name)
                _check_member(tar, member, tree.entries.get(name) or manifest)
                end = tar.offset
            if seen != tree.entries.keys() | {_MANIFEST}:
                raise BundleImportError("Missing bundle archive entries")
            # tarfile may stop at the first zero block or silently at a bad header.
            decoded.seek(end)
            if total % _BLOCK or decoded.read(2 * _BLOCK) != bytes(2 * _BLOCK):
                raise BundleImportError("Invalid bundle tar terminator")
            while chunk := decoded.read(_CHUNK):
                if chunk != bytes(len(chunk)):
                    raise BundleImportError("Nonzero data after bundle tar terminator")
            yield tar


def _check_member(
    tar: tarfile.TarFile, member: tarfile.TarInfo, expected: BundleManifest | BundleEntry
) -> None:
    name = member.name
    regular = member.type in (tarfile.REGTYPE, tarfile.AREGTYPE)
    if isinstance(expected, BundleManifest):
        if regular and 0 <= member.size <= MAX_INNER_MANIFEST_BYTES:
            with _member_file(tar, member) as data:
                if _parse_manifest(data.read()) == expected:
                    return
    else:
        match expected.kind:
            case "file":
                executable = bool(member.mode & 0o111)
                if regular and member.size == expected.size and executable == expected.executable:
                    with _member_file(tar, member) as data:
                        if _file_digest(data) == expected.digest:
                            return
            case "symlink":
                if member.issym() and member.size == 0 and member.linkname == expected.link_target:
                    return
            case unreachable:
                assert_never(unreachable)
    raise BundleImportError(f"Archive member does not match manifest: {name!r}")


def _member_file(tar: tarfile.TarFile, member: tarfile.TarInfo) -> IO[bytes]:
    data = tar.extractfile(member)
    if data is None:
        raise BundleImportError(f"No file payload for {member.name!r}")
    return data


def _plain(path: Path, *, directory: bool = False) -> os.stat_result:
    info = store._plain_stat(path)
    kind_matches = (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode)
    if not kind_matches or (not directory and info.st_nlink != 1):
        raise BundleImportError(f"Unsafe bundle store node: {path}")
    return info


def _verify(root: Path, manifest: BundleManifest, tree: _Tree) -> None:
    _plain(root, directory=True)
    _plain(root / ".bundle", directory=True)
    for name in (store._SENTINEL_NAME, _MANIFEST):
        path = root / name
        _plain(path)
        with path.open("rb") as data:
            if _parse_manifest(data.read(MAX_INNER_MANIFEST_BYTES + 1)) != manifest:
                raise BundleImportError(f"Bundle store manifest mismatch: {path}")
    pending = ["tree"]
    seen: set[str] = set()
    while pending:
        directory = pending.pop()
        _plain(root / directory, directory=True)
        for child in (root / directory).iterdir():
            path = f"{directory}/{child.name}"
            if path in tree.directories:
                pending.append(path)
            elif (entry := tree.entries.get(path)) is not None:
                _verify_entry(child, entry, directory_link=path in tree.directory_links)
            else:
                raise BundleImportError(f"Unexpected bundle store entry: {path!r}")
            seen.add(path)
    if seen != (tree.directories | tree.entries.keys()) - {"tree"}:
        raise BundleImportError("Missing bundle store entries")
    archive = root / store._ARCHIVE_NAME
    _plain(archive)
    with _read_archive(archive, manifest, tree):
        return


def _verify_entry(path: Path, entry: BundleEntry, *, directory_link: bool) -> None:
    match entry.kind:
        case "file":
            info = _plain(path)
            mode_matches = sys.platform == "win32" or bool(info.st_mode & 0o111) == entry.executable
            if info.st_size == entry.size and mode_matches:
                with path.open("rb") as data:
                    if _file_digest(data) == entry.digest:
                        return
        case "symlink":
            # readlink inspects the node itself even when lstat could traverse a reparse point.
            if os.readlink(path).split(os.sep) != (entry.link_target or "").split("/"):
                raise BundleImportError(f"Bundle store link target mismatch: {path}")
            info = path.lstat()
            if sys.platform == "win32" and (
                info.st_reparse_tag != stat.IO_REPARSE_TAG_SYMLINK
                or bool(info.st_file_attributes & stat.FILE_ATTRIBUTE_DIRECTORY) != directory_link
            ):
                raise BundleImportError(f"Bundle store link type mismatch: {path}")
            if stat.S_ISLNK(info.st_mode):
                return
        case unreachable:
            assert_never(unreachable)
    raise BundleImportError(f"Bundle store entry mismatch: {path}")


@contextmanager
def _diagnose() -> Generator[None]:
    try:
        yield
    except (
        OSError,
        ValueError,
        tarfile.TarError,
        EOFError,
        zlib.error,
        RecursionError,
        OverflowError,
    ) as exc:
        raise BundleImportError(f"Cannot verify or publish RunBundle: {exc}") from exc


def import_bundle(layer: Path, config: OciConfig) -> Path:
    """Check a layer against a parsed OCI config, then publish or verify its CAS entry."""
    with _diagnose():
        # A frozen config can still contain mutable topology dictionaries.
        snapshot = OciConfig.model_validate(
            {
                **config.model_dump(mode="python", exclude={"bindings"}),
                "bindings": binding_wire(config.bindings),
            },
            strict=True,
        )
        manifest = snapshot.manifest
        tree = _layout(manifest)
        _check_dependencies(tree, snapshot.bindings, snapshot.children)
        check_receipt_size(snapshot)
        return _import_checked(layer, manifest, tree)


def _import_checked(layer: Path, manifest: BundleManifest, tree: _Tree) -> Path:
    """Import against a detached manifest already checked by the caller."""
    with _read_archive(layer, manifest, tree) as tar:

        def stage(root: Path) -> None:
            for member in tar.getmembers():
                if member.name in tree.entries and member.isreg():
                    path = root / member.name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with _member_file(tar, member) as source, path.open("xb") as target:
                        shutil.copyfileobj(source, target)
                    path.chmod(0o755 if tree.entries[member.name].executable else 0o644)
            for name, entry in tree.entries.items():
                if (link := entry.link_target) is not None:
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    # Win32 keeps '/' verbatim in relative symlink targets.
                    path.symlink_to(
                        link.replace("/", os.sep),
                        target_is_directory=name in tree.directory_links,
                    )

        return store._publish_import(manifest, stage, lambda root: _verify(root, manifest, tree))


@contextmanager
def prepare_bundle_push(
    collected: CollectedBundle, *, reference: OciReference | None = None
) -> Generator[tuple[OciConfig, bytes, Path]]:
    """Yield a fresh upload only after its content and local CAS entry are verified."""
    if collected.descriptor.incomplete:
        incomplete = ", ".join(collected.descriptor.incomplete)
        raise OciFormatError(f"Cannot push an incomplete bundle: {incomplete}")
    config, raw = prepare_oci_config(
        collected.manifest, collected.oci_bindings, children=collected.oci_children
    )
    check_receipt_size(config, reference)
    with tempfile.TemporaryDirectory() as directory:
        artifact = Path(directory) / "artifact"
        layer = artifact / store._ARCHIVE_NAME
        with _diagnose():
            manifest = config.manifest
            tree = _layout(manifest)
            _check_dependencies(tree, config.bindings, config.children)
            store._stage_and_publish(
                artifact,
                manifest,
                lambda root: store._stage_tree(
                    root, collected.files, collected.links, tree.entries
                ),
                posix_links=False,
            )
            _import_checked(layer, manifest, tree)
        yield config, raw, layer


def oci_store_path(digest: str) -> Path:
    """Locate an existing OCI entry without following redirected store descendants."""
    with _diagnose():
        root = store._checked_store_path(digest)
        _plain(root, directory=True)
        return root


def verify_bundle(
    digest: str, *, bindings: OciBindings = (), children: OciChildren = ()
) -> BundleManifest:
    """Verify the local CAS read-only, without a registry or the original OCI layer."""
    with _diagnose():
        root = oci_store_path(digest)
        sentinel = root / store._SENTINEL_NAME
        _plain(sentinel)
        with sentinel.open("rb") as data:
            manifest = _parse_manifest(data.read(MAX_INNER_MANIFEST_BYTES + 1))
        if manifest.bundle_digest != digest:
            raise BundleImportError("Bundle store digest mismatch")
        encode_oci_config(manifest)  # Recompute B and apply the same resource limits as online.
        tree = _layout(manifest)
        _check_dependencies(tree, bindings, children)
        _verify(root, manifest, tree)
        return manifest
