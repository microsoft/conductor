"""Tests for the persisted OCI selector identity."""

from hashlib import sha256
from pathlib import Path
from typing import Literal

import pytest

from conductor.bundle import oci_receipts
from conductor.bundle.model import BundleEntry, BundleManifest, compute_bundle_digest
from conductor.bundle.oci import (
    OciBinding,
    OciConfig,
    encode_oci_config,
    parse_oci_config,
    parse_oci_reference,
    prepare_oci_config,
)
from conductor.bundle.oci_receipts import OciReceiptError, record_receipt, resolve_receipt
from conductor.bundle.oci_source import open_oci_composition
from conductor.bundle.store import bundle_store_base, publish_bundle

_DIGEST = "sha256:" + "a" * 64
_REF = f"oci://registry.example/team/bundle@{_DIGEST}"
_OLD_DIGEST = "sha256:" + "b" * 64
_OLD_REF = f"oci://registry.example/team/bundle@{_OLD_DIGEST}"
_TAG = "oci://registry.example/team/bundle:v1"


@pytest.mark.parametrize(
    ("payload", "diagnostic"),
    [
        (
            f'{{"version":true,"ref":"{_REF}",'
            f'"bundle_digest":"{_DIGEST}","entrypoint":"tree/w.yaml"}}',
            "Cannot read",
        ),
        (
            f'{{"version":1,"version":1,"ref":"{_REF}",'
            f'"bundle_digest":"{_DIGEST}","entrypoint":"tree/w.yaml"}}',
            "Cannot read",
        ),
        (
            f'{{"version":1,"ref":"{_REF.replace("registry", "REGISTRY")}",'
            f'"bundle_digest":"{_DIGEST}","entrypoint":"tree/w.yaml"}}',
            "reference does not match",
        ),
        (
            f'{{"version":1,"ref":"{_REF}",'
            '"bundle_digest":"../outside","entrypoint":"tree/w.yaml"}',
            "Cannot read",
        ),
    ],
)
def test_digest_receipt_rejects_malformed_or_miskeyed_records(
    payload: str, diagnostic: str
) -> None:
    # Requirement: offline rejects corrupted records rather than trusting the filename hash.
    directory = bundle_store_base() / "oci-receipts"
    directory.mkdir(parents=True)
    (directory / f"{sha256(_REF.encode()).hexdigest()}.json").write_text(payload, encoding="utf-8")

    with pytest.raises(OciReceiptError, match=diagnostic):
        resolve_receipt(parse_oci_reference(_REF))


@pytest.fixture
def verified_config() -> OciConfig:
    entrypoint = "tree/w.yaml"
    payload = b"name: example\n"
    entries = (
        BundleEntry(
            logical_path=entrypoint,
            kind="file",
            size=len(payload),
            digest=f"sha256:{sha256(payload).hexdigest()}",
            executable=False,
            link_target=None,
            origin_kind="workflow",
            origin_detail="workflow:root",
        ),
    )
    manifest = BundleManifest(
        version=1,
        bundle_digest=compute_bundle_digest(entries, {}, {}),
        entries=entries,
        skills_topology={},
        plugins_topology={},
    )
    publish_bundle(manifest, {entrypoint: payload}, {})
    return parse_oci_config(encode_oci_config(manifest))


def test_immutable_receipts_keep_different_bindings_for_one_cas(
    verified_config: OciConfig,
) -> None:
    # Requirement: replacing a tag leaves the old M binding and legacy v1 receipt readable.
    tag = parse_oci_reference(_TAG)
    legacy = record_receipt(tag, "sha256:" + "0" * 64, verified_config)
    expected: dict[str, OciBinding] = {}
    for manifest_digest, reference in ((_OLD_DIGEST, "./old"), (_DIGEST, "./new")):
        binding = OciBinding(
            kind="workflow",
            owner=verified_config.entrypoint,
            ref_digest=f"sha256:{sha256(reference.encode()).hexdigest()}",
            targets=(verified_config.entrypoint,),
        )
        config, _ = prepare_oci_config(verified_config.manifest, (binding,))
        receipt = record_receipt(tag, manifest_digest, config)
        expected[receipt.ref] = binding

    for pin, binding in expected.items():
        resolved = resolve_receipt(parse_oci_reference(pin))
        assert resolved.bindings == (binding,)
        assert resolved.bundle_digest == verified_config.bundle_digest
    assert resolve_receipt(tag).ref == _REF
    assert resolve_receipt(parse_oci_reference(legacy.ref)).bindings == ()


@pytest.mark.parametrize("stage", ["mkdir", "not-directory", "immutable", "pointer"])
def test_record_receipt_reports_recovery_for_local_failure(
    stage: Literal["mkdir", "not-directory", "immutable", "pointer"],
    verified_config: OciConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requirement: only a committed immutable receipt makes the new ref available offline.
    tag = parse_oci_reference(_TAG)
    directory = bundle_store_base() / "oci-receipts"
    if stage in ("immutable", "pointer"):
        record_receipt(tag, _OLD_DIGEST, verified_config)
        failed_ref = _REF if stage == "immutable" else _TAG
        destination = directory / f"{sha256(failed_ref.encode()).hexdigest()}.json"
        replace_file = oci_receipts.os.replace

        def fail_selected_replace(source: Path, target: Path) -> None:
            if target == destination:
                raise PermissionError("injected replacement failure")
            replace_file(source, target)

        monkeypatch.setattr(oci_receipts.os, "replace", fail_selected_replace)
    elif stage == "not-directory":
        directory.touch()
    else:
        mkdir = Path.mkdir

        def fail_receipt_mkdir(
            path: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False
        ) -> None:
            if path == directory:
                raise PermissionError("injected directory creation failure")
            mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

        monkeypatch.setattr(Path, "mkdir", fail_receipt_mkdir)

    with pytest.raises(OciReceiptError) as failure:
        record_receipt(tag, _DIGEST, verified_config)

    diagnostic = str(failure.value)
    assert _REF in diagnostic.splitlines()
    if stage == "pointer":
        assert "available offline" in diagnostic
        receipt = resolve_receipt(parse_oci_reference(_REF))
        assert receipt.bundle_digest == verified_config.bundle_digest
    else:
        assert "transfer succeeded" in diagnostic
        assert "Fix local receipt storage" in diagnostic
        assert f"conductor bundle pull {_REF}" in diagnostic.splitlines()
        assert "--offline" not in diagnostic
        with pytest.raises(OciReceiptError):
            resolve_receipt(parse_oci_reference(_REF))
    if stage in ("immutable", "pointer"):
        assert resolve_receipt(tag).ref == _OLD_REF


@pytest.mark.parametrize("damage", ["digest", "duplicate", "oversize", "missing", "ready"])
def test_snapshot_open_does_not_fall_back_on_corrupt_ready_closure(
    damage: str, verified_config: OciConfig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Requirement: invalid readiness and snapshot bytes cannot fall back to a valid leaf pointer.
    selector = parse_oci_reference(_TAG)
    pin = parse_oci_reference(_REF)
    peer = _REF.replace("/bundle@", "/peer@")
    snapshot = oci_receipts.OciSnapshot(version=1, root=_REF, resolutions={peer: peer})
    snapshot_id = oci_receipts.publish_ready(selector, pin, snapshot)
    assert snapshot_id is not None
    record_receipt(selector, _OLD_DIGEST, verified_config)
    path = bundle_store_base() / "oci-snapshots" / f"{snapshot_id.replace(':', '-')}.json"
    raw = path.read_bytes()
    if damage == "digest":
        path.write_bytes(raw.replace(peer.encode(), peer.replace("/peer@", "/swap@").encode()))
    elif damage == "duplicate":
        path.write_bytes(raw.replace(b'"version":1', b'"version":1,"version":1'))
    elif damage == "oversize":
        monkeypatch.setattr(oci_receipts, "_SNAPSHOT_LIMIT", len(raw) - 1)
    elif damage == "missing":
        path.rename(tmp_path / "missing.json")
    else:
        ready = bundle_store_base() / "oci-ready" / f"{sha256(_TAG.encode()).hexdigest()}.json"
        ready.write_bytes(b'{"ref":"bad","secret":"synthetic secret"}')
    expected = "read OCI readiness" if damage == "ready" else "snapshot"
    with pytest.raises(OciReceiptError, match=expected) as failure:
        open_oci_composition(selector)
    assert "synthetic secret" not in str(failure.value)
    assert resolve_receipt(selector).ref == _OLD_REF
