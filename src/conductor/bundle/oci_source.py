"""Acquire or reopen an immutable, verified OCI workflow source."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Final

from conductor.bundle.errors import BundleError
from conductor.bundle.importer import oci_store_path
from conductor.bundle.oci import (
    OciFormatError,
    _root_entrypoint,
    parse_oci_reference,
    projected_relative_path,
)
from conductor.bundle.oci_receipts import (
    MAX_COMPOSITION_SELECTORS,
    OciReceiptError,
    OciReceiptMissing,
    OciSnapshot,
    publish_ready,
    read_ready,
    read_receipt,
    read_snapshot,
    record_alias,
    record_receipt,
    resolve_receipt,
    verify_receipt,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from conductor.bundle.model import BundleManifest
    from conductor.bundle.oci import OciBindings, OciConfig, OciReceipt, OciReference, _BindingKind
    from conductor.bundle.oci_remote import AuthBackend, VerifiedManifest
    from conductor.plugins.manifest import PluginFlavor, PluginManifest
    from conductor.skills.registry import ResolvedSkill

_MAX_COMPOSITION_PINS: Final = 1024
_MAX_COMPOSITION_BYTES: Final = 8 * 1024**3
_MAX_COMPOSITION_DEPTH: Final = 10


@dataclass(frozen=True, slots=True)
class OciWorkflowIdentity:
    """The portable identity needed for offline handoff and resume."""

    authored_ref: str
    pinned_ref: str
    bundle_digest: str
    entrypoint: str


@dataclass(frozen=True, slots=True)
class OciWorkflowSource:
    """Verified OCI content and the current machine's CAS location."""

    identity: OciWorkflowIdentity
    store_path: Path
    bindings: OciBindings


class OciWorkflowFiles:
    """One run's declared file addresses, with per-manifest dependency bindings."""

    def __init__(self, source: OciWorkflowSource) -> None:
        from conductor.bundle.importer import OciDeclaredFiles, verify_bundle

        if source.store_path != oci_store_path(source.identity.bundle_digest):
            raise OciFormatError("OCI source path does not match the recorded bundle digest")
        self.source = source
        manifest = verify_bundle(source.identity.bundle_digest, bindings=source.bindings)
        if source.identity.entrypoint != _root_entrypoint(manifest):
            raise BundleError("OCI source entrypoint does not match the verified bundle.")
        self.declared = OciDeclaredFiles(source.store_path, manifest)
        self._bindings = {binding.key: binding.targets for binding in source.bindings}

    @property
    def entrypoint(self) -> Path:
        return self.source.store_path / self.source.identity.entrypoint

    def owner(self, physical: Path) -> str:
        """Get the logical owner for a file already opened in this source."""
        try:
            return physical.relative_to(self.source.store_path).as_posix()
        except ValueError as exc:
            raise BundleError("OCI file is outside the verified source.") from exc

    def targets(
        self,
        kind: _BindingKind,
        owner: str,
        reference: str,
        *,
        flavor: PluginFlavor | None = None,
    ) -> tuple[str, ...]:
        digest = f"sha256:{hashlib.sha256(reference.encode('utf-8')).hexdigest()}"
        return self._bindings.get((kind, owner, digest, flavor), ())

    def relative_file(
        self, kind: _BindingKind, owner: str, reference: str, *, anchor: str | None = None
    ) -> str:
        """Use an exact binding or the ordinary, portable relative address."""
        if targets := self.targets(kind, owner, reference):
            return targets[0]
        if (target := projected_relative_path(owner, reference, anchor=anchor)) is not None:
            return target
        raise BundleError(
            f"Cannot prove an OCI {kind} target for {reference!r} in {owner}; "
            "use an explicit relative file or republish the workflow from source."
        )

    @staticmethod
    def external_child(reference: str) -> bool:
        return "@" in reference and not reference.startswith(("./", "../", "/", "oci://"))

    def child(self, workflow_path: Path, reference: str) -> Path | None:
        """None is an explicit registry reference, never a failed file lookup."""
        if reference.startswith("oci://"):
            raise BundleError(f"Nested OCI workflow references are unsupported: {reference!r}")
        if self.external_child(reference):
            return None
        owner = self.owner(workflow_path)
        try:
            target = self.relative_file("workflow", owner, reference)
            path, entry = self.declared.file(target)
            if entry.origin_kind not in {"workflow", "subworkflow", "subworkflow_registry"}:
                raise BundleError(f"{target!r} is not a declared OCI workflow")
        except BundleError as exc:
            raise BundleError(
                f"Cannot prove OCI child {reference!r} from {owner}: {exc}",
                suggestion="Use an explicit file path, qualify a registry ref as name@ or "
                "name@#ref, or republish the workflow from source.",
            ) from exc
        bound = bool(self.targets("workflow", owner, reference))
        if not bound and (workflow_path.parent / reference).resolve() != path:
            raise BundleError(f"Cannot preserve OCI workflow route for {reference!r} from {owner}")
        return path

    def plugin_reader(
        self, owner: str, flavor: PluginFlavor | None
    ) -> Callable[[str, bool], PluginManifest]:
        """Return the manifest reader for one workflow/provider source selection."""
        from conductor.plugins.manifest import (
            PLUGIN_MANIFESTS,
            find_manifest,
            read_plugin_manifest,
        )
        from conductor.skills.registry import is_path_entry

        def read(reference: str, want_mcp: bool) -> PluginManifest:
            if targets := self.targets("plugin", owner, reference, flavor=flavor):
                logical = targets[0]
                manifest = self.source.store_path / logical
                root = next(
                    manifest.parents[len(relative.parts) - 1]
                    for relative in PLUGIN_MANIFESTS
                    if logical.endswith(f"/{relative.as_posix()}")
                )
            elif is_path_entry(reference):
                root = self.source.store_path / self.relative_file("plugin", owner, reference)
                manifest = find_manifest(root, prefer=flavor)
                if manifest is None:
                    raise BundleError(f"Cannot prove an OCI plugin target for {reference!r}")
                logical = self.owner(manifest)
            else:
                raise BundleError(
                    f"No verified OCI plugin binding for {reference!r} in {owner}; "
                    "republish the workflow from source."
                )
            _, entry = self.declared.file(logical)
            if entry.origin_kind != "plugin":
                raise BundleError(f"{logical!r} is not a declared OCI plugin manifest")

            def mcp_source(declaration: str) -> Path:
                target = self.relative_file(
                    "plugin_mcp", logical, declaration, anchor=self.owner(root)
                )
                path, _ = self.declared.file(target)
                return path

            return read_plugin_manifest(
                root, exact_manifest=manifest, declared_mcp_source=mcp_source, load_mcp=want_mcp
            )

        return read

    def skills(self, owner: str, entries: Sequence[str]) -> list[ResolvedSkill]:
        """Resolve exactly selected skill directories in authored order."""
        from conductor.skills.registry import is_path_entry, resolve_skills

        authored: dict[str, str] = {}
        for reference in entries:
            targets = self.targets("skill", owner, reference)
            if not targets:
                if not is_path_entry(reference):
                    raise BundleError(
                        f"No verified OCI skill binding for {reference!r} in {owner}; "
                        "republish the workflow from source."
                    )
                targets = (f"{self.relative_file('skill', owner, reference)}/SKILL.md",)
            for target in targets:
                _, entry = self.declared.file(target)
                if entry.origin_kind not in {"skill", "plugin"}:
                    raise BundleError(f"{target!r} is not a declared OCI skill")
                directory = (self.source.store_path / target).parent
                authored.setdefault(str(directory), reference)
        return [
            replace(skill, source=authored[skill.source])
            for skill in resolve_skills(list(authored))
        ]


def pull_oci_bundle(reference: OciReference, *, auth: AuthBackend) -> tuple[OciReceipt, Path]:
    """Transfer and import once, returning the receipt from that exact operation."""
    from conductor.bundle.importer import import_bundle
    from conductor.bundle.oci_remote import OciRemote

    with OciRemote(reference, auth).pull() as pulled:
        path = import_bundle(pulled.layer_path, pulled.config)
    receipt = record_receipt(reference, pulled.manifest_digest, pulled.config, auth=auth)
    return receipt, path


def _source(authored_ref: str, receipt: OciReceipt, path: Path) -> OciWorkflowSource:
    identity = OciWorkflowIdentity(
        authored_ref, receipt.ref, receipt.bundle_digest, receipt.entrypoint
    )
    return OciWorkflowSource(identity, path, receipt.bindings)


def resolve_oci_source(
    authored_ref: str, *, offline: bool = False, auth: AuthBackend = "token"
) -> OciWorkflowSource:
    """Open locally, or acquire a fresh tag or a digest with no local receipt."""
    reference = parse_oci_reference(authored_ref)
    if offline or reference.is_digest:
        try:
            receipt = resolve_receipt(reference)
        except OciReceiptMissing:
            if offline:
                raise
        else:
            return _source(authored_ref, receipt, oci_store_path(receipt.bundle_digest))
    receipt, path = pull_oci_bundle(reference, auth=auth)
    return _source(authored_ref, receipt, path)


def restore_oci_source(identity: OciWorkflowIdentity) -> OciWorkflowSource:
    """Verify a recorded identity locally; never follow its authored tag."""
    pin = parse_oci_reference(identity.pinned_ref)
    if not pin.is_digest:
        raise OciFormatError("OCI restore requires an immutable manifest reference")
    authored = parse_oci_reference(identity.authored_ref)
    if (authored.authority, authored.repository) != (pin.authority, pin.repository) or (
        authored.is_digest and authored.selector != pin.selector
    ):
        raise OciReceiptError("Recorded OCI source and pin do not match")
    receipt = resolve_receipt(pin)
    if (receipt.ref, receipt.bundle_digest, receipt.entrypoint) != (
        identity.pinned_ref,
        identity.bundle_digest,
        identity.entrypoint,
    ):
        raise OciReceiptError("Recorded OCI identity does not match the verified local receipt")
    return OciWorkflowSource(identity, oci_store_path(receipt.bundle_digest), receipt.bindings)


class _CompositionWalk:
    """Track resolution, verification and budgets for one root-first DFS."""

    def __init__(
        self,
        root: OciReference,
        *,
        auth: AuthBackend | None = None,
        snapshot: OciSnapshot | None = None,
    ) -> None:
        self.root = root
        self.auth: AuthBackend | None = auth
        self.snapshot = snapshot
        self.active: set[OciReference] = set()
        self.completed: dict[OciReference, tuple[OciReceipt, int]] = {}
        self.verified: dict[str, tuple[OciReceipt, int]] = {}
        self.pins: dict[OciReference, OciReference] = {}
        self.resolutions: dict[str, str] = {}
        self.payload_bytes = 0

    def resolve(self, selector: OciReference) -> tuple[OciReference, VerifiedManifest | None]:
        from conductor.bundle.oci_remote import OciRemote

        if selector in self.pins:
            return self.pins[selector], None
        if len(self.pins) >= MAX_COMPOSITION_SELECTORS:
            raise OciReceiptError("OCI composition exceeds its selector limit")
        verified = None
        if self.snapshot is not None:
            exact = self.snapshot.resolutions.get(str(selector))
            if exact is None:
                raise OciReceiptError(f"Missing OCI snapshot resolution for {selector}")
            pin = parse_oci_reference(exact)
        elif selector.is_digest:
            pin = selector
        elif selector.authority != self.root.authority:
            ready = read_ready(selector)
            if ready is None:
                raise _prime_required(selector)
            pin = replace(selector, selector=ready.manifest_digest)
        else:
            assert self.auth is not None
            verified = OciRemote(selector, self.auth).resolve()
            pin = verified.pin
        self.pins[selector] = pin
        return pin, verified

    def _account(self, size: int) -> None:
        self.payload_bytes += size
        if self.payload_bytes > _MAX_COMPOSITION_BYTES:
            raise OciReceiptError("OCI composition exceeds its regular payload byte limit")

    def _load(self, pin: OciReference, verified: VerifiedManifest | None) -> OciReceipt:
        previous = self.verified.get(pin.selector)
        try:
            receipt = read_receipt(pin)
        except OciReceiptMissing:
            if self.auth is None:
                raise
            if pin.authority != self.root.authority:
                raise _prime_required(pin) from None
            from conductor.bundle.importer import import_bundle
            from conductor.bundle.oci_remote import OciRemote

            if previous is not None:
                self._account(previous[1])
                if verified is None:
                    OciRemote(pin, self.auth).resolve()
                return record_alias(pin, previous[0], auth=self.auth)

            size = 0

            def check_config(config: OciConfig) -> None:
                nonlocal size
                size = _regular_payload(config.manifest)
                self._account(size)

            with OciRemote(pin, self.auth).pull(verified, check_config=check_config) as pulled:
                import_bundle(pulled.layer_path, pulled.config)
            receipt = record_receipt(pin, pin.selector, pulled.config, auth=self.auth)
        else:
            if previous is not None:
                first, size = previous
                if (
                    receipt.bundle_digest,
                    receipt.entrypoint,
                    receipt.bindings,
                    receipt.children,
                ) != (first.bundle_digest, first.entrypoint, first.bindings, first.children):
                    raise OciReceiptError(f"Inconsistent OCI receipts for manifest {pin.selector}")
            else:
                size = _regular_payload(verify_receipt(receipt))
            self._account(size)
        self.verified.setdefault(pin.selector, (receipt, size))
        return receipt

    def visit(
        self, pin: OciReference, depth: int, verified: VerifiedManifest | None = None
    ) -> tuple[OciReceipt, int]:
        if pin in self.active:
            raise OciReceiptError(f"OCI composition cycle at {pin}")
        if pin in self.completed:
            receipt, height = self.completed[pin]
            _check_depth(depth + height)
            return receipt, height
        if len(self.active) + len(self.completed) >= _MAX_COMPOSITION_PINS:
            raise OciReceiptError("OCI composition exceeds its artifact limit")
        self.active.add(pin)
        receipt = self._load(pin, verified)
        height = 0
        for child in receipt.children:
            _check_depth(depth + 1)
            selector = parse_oci_reference(child.ref)
            child_pin, child_manifest = self.resolve(selector)
            self.resolutions[str(selector)] = str(child_pin)
            _, child_height = self.visit(child_pin, depth + 1, child_manifest)
            height = max(height, child_height + 1)
        self.active.remove(pin)
        self.completed[pin] = receipt, height
        return receipt, height


def _regular_payload(manifest: BundleManifest) -> int:
    return sum(entry.size for entry in manifest.entries if entry.kind == "file")


def _check_depth(depth: int) -> None:
    if depth > _MAX_COMPOSITION_DEPTH:
        raise OciReceiptError("OCI composition exceeds its depth limit")


def _prime_required(reference: OciReference) -> OciReceiptError:
    ref = f'"{reference}"' if reference.authority.startswith("[") else str(reference)
    return OciReceiptError(
        f"Cross-authority OCI child {reference} is not ready locally. "
        f"Run conductor bundle pull {ref} separately on that registry."
    )


def acquire_oci_composition(
    reference: OciReference, *, auth: AuthBackend
) -> tuple[OciReceipt, str | None]:
    """Acquire the graph and publish readiness for this selector alone."""
    walk = _CompositionWalk(reference, auth=auth)
    pin, verified = walk.resolve(reference)
    receipt, _ = walk.visit(pin, 0, verified)
    snapshot = (
        OciSnapshot(version=1, root=str(pin), resolutions=walk.resolutions)
        if walk.resolutions
        else None
    )
    return receipt, publish_ready(reference, pin, snapshot)


def open_oci_composition(reference: OciReference) -> tuple[OciReceipt, str | None]:
    """Verify the exact ready closure, or use the legacy selector only for a leaf."""
    ready = read_ready(reference)
    if ready is None or ready.snapshot_digest is None:
        receipt = resolve_receipt(reference)
        if receipt.children:
            ref = f'"{reference}"' if reference.authority.startswith("[") else str(reference)
            raise OciReceiptError(
                f"No ready OCI composition for {reference}. "
                f"Run conductor bundle pull {ref} without --offline."
            )
        return receipt, None

    digest = ready.snapshot_digest
    pin = replace(reference, selector=ready.manifest_digest)
    snapshot = read_snapshot(digest)
    if snapshot.root != str(pin):
        raise OciReceiptError("OCI composition snapshot root does not match readiness")
    walk = _CompositionWalk(reference, snapshot=snapshot)
    walk.pins[reference] = pin
    receipt, _ = walk.visit(pin, 0)
    if walk.resolutions != snapshot.resolutions:
        raise OciReceiptError("OCI snapshot resolutions do not exactly cover the graph")
    return receipt, digest
