"""Local OCI selectors for RunBundles already verified in the CAS."""

from __future__ import annotations

import os
import stat
from contextlib import ExitStack, suppress
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Annotated, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from conductor.bundle import store
from conductor.bundle.errors import BundleError
from conductor.bundle.importer import verify_bundle
from conductor.bundle.oci import (
    _OFFLINE_LIMIT,
    _SHA256,
    OciConfig,
    OciReference,
    _load,
    _root_entrypoint,
    _Selector,
    parse_oci_reference,
    receipt_bytes,
)
from conductor.bundle.oci import (
    OciReceipt as OciReceipt,
)
from conductor.digest import canonical_json, canonical_json_digest

if TYPE_CHECKING:
    from conductor.bundle.model import BundleManifest
    from conductor.bundle.oci_remote import AuthBackend

MAX_COMPOSITION_SELECTORS: Final = 1024
_SNAPSHOT_LIMIT: Final = 64 * 1024**2
type _Digest = Annotated[str, Field(pattern=rf"^{_SHA256}$")]


class OciReceiptError(BundleError):
    """The local OCI selector could not be recorded or verified."""


class OciReceiptMissing(OciReceiptError):
    """The selector record does not exist, rather than failing verification."""


class _TagPointer(_Selector):
    manifest_digest: str


class OciReady(_TagPointer):
    """Success marker for one explicitly requested selector."""

    manifest_digest: _Digest
    snapshot_digest: _Digest | None = None

    @model_validator(mode="after")
    def _omit_leaf_digest(self) -> Self:
        if self.snapshot_digest is None and "snapshot_digest" in self.model_fields_set:
            raise OciReceiptError("OCI readiness must omit the snapshot digest for a leaf")
        return self


class OciSnapshot(BaseModel):
    """Content-addressed OCI root and exact resolutions of its child selectors."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    version: Annotated[int, Field(ge=1, le=1)]
    root: str
    resolutions: Annotated[
        dict[str, str], Field(min_length=1, max_length=MAX_COMPOSITION_SELECTORS)
    ]

    @model_validator(mode="after")
    def _canonical_pins(self) -> Self:
        root = parse_oci_reference(self.root)
        if not root.is_digest or str(root) != self.root:
            raise OciReceiptError("OCI snapshot root is not a canonical pin")
        for ref, exact in self.resolutions.items():
            selector, pin = parse_oci_reference(ref), parse_oci_reference(exact)
            if (
                str(selector) != ref
                or not pin.is_digest
                or str(pin) != exact
                or replace(selector, selector=pin.selector) != pin
                or (selector.is_digest and selector != pin)
            ):
                raise OciReceiptError("OCI snapshot contains an invalid child resolution")
        return self


def _directory(
    name: Literal["oci-receipts", "oci-ready", "oci-snapshots"] = "oci-receipts",
    *,
    create: bool = False,
) -> Path:
    directory = store._checked_store_base(create=create) / name
    if create:
        with suppress(FileExistsError):
            directory.mkdir()
    if not stat.S_ISDIR(store._plain_stat(directory).st_mode):
        raise OciReceiptError("OCI metadata directory is not a directory")
    return directory


def _key(directory: Path, ref: str) -> Path:
    return directory / f"{sha256(ref.encode('utf-8')).hexdigest()}.json"


def _read_record(path: Path, key: str, limit: int) -> bytes:
    try:
        info = store._plain_stat(path)
    except FileNotFoundError:
        raise _missing(key) from None
    if not stat.S_ISREG(info.st_mode):
        raise OciReceiptError("OCI selector is not a regular file")
    with path.open("rb") as contents:
        return contents.read(limit + 1)


def _read[T: _Selector](directory: Path, ref: str, model: type[T]) -> T:
    result = model.model_validate(
        _load(_read_record(_key(directory, ref), ref, _OFFLINE_LIMIT), _OFFLINE_LIMIT)
    )
    if result.ref != ref:
        raise OciReceiptError("OCI selector reference does not match its key")
    return result


def _missing(ref: str) -> OciReceiptMissing:
    pull_ref = f'"{ref}"' if ref.startswith("oci://[") else ref
    return OciReceiptMissing(
        f"No local OCI receipt for {ref}. Run conductor bundle pull {pull_ref} without --offline."
    )


def _write(directory: Path, selector: _Selector, raw: bytes) -> None:
    _write_record(_key(directory, selector.ref), raw)


def _write_record(destination: Path, raw: bytes) -> None:
    # Close the file before replacement on Windows and clean up on interruption.
    with ExitStack() as cleanup:
        with NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
            path = Path(temporary.name)
            cleanup.callback(path.unlink, missing_ok=True)
            temporary.write(raw)
        os.replace(path, destination)
        cleanup.pop_all()


def record_receipt(
    reference: OciReference,
    manifest_digest: str,
    config: OciConfig,
    *,
    auth: AuthBackend = "token",
) -> OciReceipt:
    """Record a successful transfer only after the caller verifies its CAS entry."""
    store.bundle_store_key(manifest_digest)
    if reference.is_digest and reference.selector != manifest_digest:
        raise OciReceiptError("OCI receipt digest does not match the requested digest")
    immutable = str(replace(reference, selector=manifest_digest))
    receipt = OciReceipt(
        version=1,
        ref=immutable,
        bundle_digest=config.bundle_digest,
        entrypoint=config.entrypoint,
        bindings=config.bindings,
        **({"children": config.children} if config.children else {}),
    )
    _record_exact(receipt, auth=auth)
    if not reference.is_digest:
        record_tag_pointer(reference, manifest_digest, retry_auth=auth if config.children else None)
    return receipt


def record_alias(pin: OciReference, verified: OciReceipt, *, auth: AuthBackend) -> OciReceipt:
    """Record a repository alias whose exact manifest was independently verified."""
    receipt = verified.model_copy(update={"ref": str(pin)})
    _record_exact(receipt, auth=auth)
    return receipt


def _record_exact(receipt: OciReceipt, *, auth: AuthBackend) -> None:
    raw = receipt_bytes(receipt)
    try:
        _write(_directory(create=True), receipt, raw)
    except (OSError, OciReceiptError) as exc:
        # Quote IPv6 brackets in the command, not in the standalone reference.
        immutable = receipt.ref
        pull_ref = f'"{immutable}"' if immutable.startswith("oci://[") else immutable
        auth_option = " --auth basic" if auth == "basic" else ""
        raise OciReceiptError(
            f"The verified OCI transfer succeeded, but the local immutable receipt "
            f"could not be recorded: {exc}\n"
            f"Immutable reference:\n{immutable}\n"
            f"Fix local receipt storage, then run this online pull to record the receipt:\n"
            f"conductor bundle pull {pull_ref}{auth_option}"
        ) from exc


def record_tag_pointer(
    reference: OciReference, digest: str, *, retry_auth: AuthBackend | None
) -> None:
    """Update the ordinary tag independently of requested-selector readiness."""
    pointer = _TagPointer(version=1, ref=str(reference), manifest_digest=digest)
    try:
        _write(_directory(create=True), pointer, pointer.model_dump_json().encode("utf-8"))
    except (OSError, OciReceiptError) as exc:
        # A composition needs selector-specific readiness, not just the immutable receipt.
        if retry_auth is not None:
            target = f'"{reference}"' if reference.authority.startswith("[") else str(reference)
            auth_option = " --auth basic" if retry_auth == "basic" else ""
            raise OciReceiptError(
                f"Could not update the local tag pointer: {exc}\n"
                "Fix local metadata storage, then retry the original tag online:\n"
                f"conductor bundle pull {target}{auth_option}"
            ) from exc
        immutable = replace(reference, selector=digest)
        raise OciReceiptError(
            f"Could not update the local tag pointer: {exc}\n"
            f"The verified bundle remains available offline as:\n{immutable}"
        ) from exc


def read_receipt(reference: OciReference) -> OciReceipt:
    """Read the exact receipt selected locally, without reading its CAS."""
    immutable = str(reference)
    try:
        try:
            directory = _directory()
        except FileNotFoundError:
            raise _missing(immutable) from None
        if not reference.is_digest:
            pointer = _read(directory, immutable, _TagPointer)
            store.bundle_store_key(pointer.manifest_digest)
            immutable = str(replace(reference, selector=pointer.manifest_digest))
        receipt = _read(directory, immutable, OciReceipt)
        store.bundle_store_key(receipt.bundle_digest)
    except ValueError:
        raise OciReceiptError(
            f"Cannot read local OCI receipt for {reference}: invalid record"
        ) from None
    except OSError as exc:
        raise OciReceiptError(f"Cannot read local OCI receipt for {reference}: {exc}") from exc

    return receipt


def verify_receipt(receipt: OciReceipt) -> BundleManifest:
    """Verify the receipt's existing CAS without repairing it."""
    manifest = verify_bundle(
        receipt.bundle_digest, bindings=receipt.bindings, children=receipt.children
    )
    if receipt.entrypoint != _root_entrypoint(manifest):
        raise OciReceiptError("OCI receipt entrypoint does not match the verified bundle")
    return manifest


def resolve_receipt(reference: OciReference) -> OciReceipt:
    """Resolve a local selector and verify its existing CAS without repairing it."""
    receipt = read_receipt(reference)
    verify_receipt(receipt)
    return receipt


def read_ready(reference: OciReference) -> OciReady | None:
    """Read only the requested selector's ready marker, distinguishing damage from absence."""
    try:
        try:
            directory = _directory("oci-ready")
        except FileNotFoundError:
            return None
        ready = _read(directory, str(reference), OciReady)
    except OciReceiptMissing:
        return None
    except (ValueError, OSError):
        raise OciReceiptError(
            f"Cannot read OCI readiness for {reference}: invalid record"
        ) from None
    if reference.is_digest and reference.selector != ready.manifest_digest:
        raise OciReceiptError("OCI ready manifest digest does not match the selector")
    return ready


def read_snapshot(digest: str) -> OciSnapshot:
    """Load a bounded snapshot and check its canonical content ID before use."""
    try:
        key = store.bundle_store_key(digest)
        directory = _directory("oci-snapshots")
        raw = _read_record(directory / f"{key}.json", digest, _SNAPSHOT_LIMIT)
        data = _load(raw, _SNAPSHOT_LIMIT)
        snapshot = OciSnapshot.model_validate(data)
        if canonical_json_digest(snapshot.model_dump(mode="json")) != digest:
            raise OciReceiptError("OCI composition snapshot digest mismatch")
        return snapshot
    except (FileNotFoundError, OciReceiptMissing):
        raise OciReceiptError(f"Missing OCI composition snapshot: {digest}") from None
    except (OSError, ValueError):
        raise OciReceiptError(f"Invalid OCI composition snapshot: {digest}") from None


def publish_ready(
    reference: OciReference,
    pin: OciReference,
    snapshot: OciSnapshot | None,
    *,
    auth: AuthBackend = "token",
) -> str | None:
    """Publish snapshot, then ordinary root pointer, then the only ready marker."""
    digest = None
    if snapshot is not None:
        payload = snapshot.model_dump(mode="json")
        raw = canonical_json(payload).encode("utf-8")
        if len(raw) > _SNAPSHOT_LIMIT:
            raise OciReceiptError("OCI composition snapshot exceeds its byte limit")
        digest = canonical_json_digest(payload)
        directory = _directory("oci-snapshots", create=True)
        destination = directory / f"{store.bundle_store_key(digest)}.json"
        try:
            store._plain_stat(destination)
        except FileNotFoundError:
            _write_record(destination, raw)
        else:
            read_snapshot(digest)
    if not reference.is_digest:
        record_tag_pointer(reference, pin.selector, retry_auth=auth if snapshot else None)
    ready = OciReady(
        version=1,
        ref=str(reference),
        manifest_digest=pin.selector,
        **({"snapshot_digest": digest} if digest is not None else {}),
    )
    try:
        _write(
            _directory("oci-ready", create=True),
            ready,
            ready.model_dump_json(exclude_none=True).encode("utf-8"),
        )
    except (OSError, OciReceiptError) as exc:
        raise OciReceiptError(f"Could not publish OCI readiness for {reference}: {exc}") from exc
    return digest
