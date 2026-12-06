"""Local OCI selectors for RunBundles already verified in the CAS."""

from __future__ import annotations

import os
import stat
from contextlib import ExitStack, suppress
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING

from conductor.bundle import store
from conductor.bundle.errors import BundleError
from conductor.bundle.importer import verify_bundle
from conductor.bundle.oci import (
    _OFFLINE_LIMIT,
    OciConfig,
    OciReference,
    _load,
    _root_entrypoint,
    _Selector,
    receipt_bytes,
)
from conductor.bundle.oci import (
    OciReceipt as OciReceipt,
)

if TYPE_CHECKING:
    from conductor.bundle.oci_remote import AuthBackend


class OciReceiptError(BundleError):
    """The local OCI selector could not be recorded or verified."""


class OciReceiptMissing(OciReceiptError):
    """The selector record does not exist, rather than failing verification."""


class _TagPointer(_Selector):
    manifest_digest: str


def _directory(*, create: bool = False) -> Path:
    directory = store._checked_store_base(create=create) / "oci-receipts"
    if create:
        with suppress(FileExistsError):
            directory.mkdir()
    if not stat.S_ISDIR(store._plain_stat(directory).st_mode):
        raise OciReceiptError("OCI receipt directory is not a directory")
    return directory


def _key(directory: Path, ref: str) -> Path:
    return directory / f"{sha256(ref.encode('utf-8')).hexdigest()}.json"


def _read[T: _Selector](directory: Path, ref: str, model: type[T]) -> T:
    path = _key(directory, ref)
    try:
        info = store._plain_stat(path)
    except FileNotFoundError:
        raise _missing(ref) from None
    if not stat.S_ISREG(info.st_mode):
        raise OciReceiptError("OCI selector is not a regular file")
    with path.open("rb") as contents:
        result = model.model_validate(_load(contents.read(_OFFLINE_LIMIT + 1), _OFFLINE_LIMIT))
    if result.ref != ref:
        raise OciReceiptError("OCI selector reference does not match its key")
    return result


def _missing(ref: str) -> OciReceiptMissing:
    pull_ref = f'"{ref}"' if ref.startswith("oci://[") else ref
    return OciReceiptMissing(
        f"No local OCI receipt for {ref}. Run conductor bundle pull {pull_ref} without --offline."
    )


def _write(directory: Path, selector: _Selector, raw: bytes) -> None:
    # Close the file before replacement on Windows and clean up on interruption.
    with ExitStack() as cleanup:
        with NamedTemporaryFile(dir=directory, delete=False) as temporary:
            path = Path(temporary.name)
            cleanup.callback(path.unlink, missing_ok=True)
            temporary.write(raw)
        os.replace(path, _key(directory, selector.ref))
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
    raw = receipt_bytes(receipt)
    try:
        directory = _directory(create=True)
        _write(directory, receipt, raw)
    except (OSError, OciReceiptError) as exc:
        # Quote IPv6 brackets in the command, not in the standalone reference.
        pull_ref = f'"{immutable}"' if reference.authority.startswith("[") else immutable
        auth_option = " --auth basic" if auth == "basic" else ""
        raise OciReceiptError(
            f"The verified OCI transfer succeeded, but the local immutable receipt "
            f"could not be recorded: {exc}\n"
            f"Immutable reference:\n{immutable}\n"
            f"Fix local receipt storage, then run this online pull to record the receipt:\n"
            f"conductor bundle pull {pull_ref}{auth_option}"
        ) from exc
    if not reference.is_digest:
        pointer = _TagPointer(version=1, ref=str(reference), manifest_digest=manifest_digest)
        try:
            _write(directory, pointer, pointer.model_dump_json().encode("utf-8"))
        except OSError as exc:
            raise OciReceiptError(
                f"Could not update the local tag pointer: {exc}\n"
                f"The verified bundle remains available offline as:\n{immutable}"
            ) from exc
    return receipt


def resolve_receipt(reference: OciReference) -> OciReceipt:
    """Resolve a local selector and verify its existing CAS without repairing it."""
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

    manifest = verify_bundle(
        receipt.bundle_digest, bindings=receipt.bindings, children=receipt.children
    )
    if receipt.entrypoint != _root_entrypoint(manifest):
        raise OciReceiptError("OCI receipt entrypoint does not match the verified bundle")
    return receipt
