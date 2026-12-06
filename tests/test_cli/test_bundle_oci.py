"""Hermetic OCI CLI tests at the registry adapter boundary."""

import json
import re
import subprocess
import sys
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace as replace_ref
from hashlib import sha256
from pathlib import Path
from tarfile import open as open_tar
from typing import NoReturn

import pytest
from typer.testing import CliRunner

from conductor.bundle import oci_receipts, oci_remote
from conductor.bundle.collector import collect_bundle
from conductor.bundle.oci import (
    CONFIG_MEDIA_TYPE,
    LAYER_MEDIA_TYPE,
    OciConfig,
    OciDescriptor,
    OciReference,
    encode_oci_config,
    encode_oci_manifest,
    parse_oci_config,
    parse_oci_manifest,
    parse_oci_reference,
)
from conductor.bundle.store import bundle_store_path
from conductor.cli.app import app
from conductor.config.loader import ConfigLoader
from conductor.config.schema import WorkflowConfig
from conductor.registry import resolver
from conductor.registry.resolver import ResolvedRef

_TAG = "oci://registry.example/team/bundle:Live"
_REPO = _TAG.removesuffix(":Live")
_WORKFLOW = """\
workflow:
  name: oci-smoke
  entry_point: mark
agents:
  - name: mark
    type: set
    value: "42"
    routes:
      - to: $end
"""
_ENTRYPOINT = "tree/main/work[flow].yaml"
_M1 = "sha256:" + "1" * 64
_M2 = "sha256:" + "2" * 64
runner = CliRunner()


@pytest.fixture(autouse=True)
def isolated_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HOME", "USERPROFILE", "DOCKER_CONFIG"):
        monkeypatch.setenv(name, str(tmp_path / name))

    def unexpected(
        *args: str | urllib.request.Request | oci_remote.OciRemote | OciReference,
        **kwargs: float,
    ) -> NoReturn:
        pytest.fail(f"Unexpected real network/SDK access: {args!r}, {kwargs!r}")

    monkeypatch.setattr("urllib.request.urlopen", unexpected)
    monkeypatch.setattr(oci_remote.OciRemote, "__init__", unexpected)


@pytest.fixture
def workflow(tmp_path: Path) -> Path:
    path = tmp_path / "work[flow].yaml"
    path.write_text(_WORKFLOW, encoding="utf-8")
    return path


def test_push_uses_fresh_verified_archive(workflow: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Requirement: push uploads freshly collected bytes, after the CAS is ready.
    uploaded_layers: list[Path] = []

    def upload(self: oci_remote.OciRemote, config_bytes: bytes, layer: Path) -> str:
        manifest = parse_oci_config(config_bytes).manifest
        assert config_bytes == encode_oci_config(manifest)
        assert layer != bundle_store_path(manifest.bundle_digest) / "bundle.tar.gz"
        assert (bundle_store_path(manifest.bundle_digest) / _ENTRYPOINT).read_bytes() == (
            workflow.read_bytes()
        )
        with open_tar(layer, "r:gz") as archive:
            assert (member := archive.extractfile(_ENTRYPOINT)) is not None
            assert member.read() == workflow.read_bytes()
        uploaded_layers.append(layer)
        return f"sha256:{sha256(layer.read_bytes()).hexdigest()}"

    def setup(self: oci_remote.OciRemote, ref: OciReference, auth: oci_remote.AuthBackend) -> None:
        assert str(ref) == _TAG
        assert auth == "basic"

    monkeypatch.setattr(oci_remote.OciRemote, "__init__", setup)
    monkeypatch.setattr(oci_remote.OciRemote, "push", upload)
    pushed = runner.invoke(app, ["bundle", "push", str(workflow), "--to", _TAG, "--auth", "basic"])
    assert pushed.exit_code == 0, pushed.output
    (uploaded_layer,) = uploaded_layers
    assert not uploaded_layer.parent.exists()
    resolved = runner.invoke(app, ["bundle", "pull", _TAG, "--offline"])
    assert resolved.exit_code == 0, resolved.output
    assert resolved.stdout == pushed.stdout
    assert f"Entrypoint: {_ENTRYPOINT}" in resolved.stdout


def test_push_declares_oci_children_without_child_access(
    workflow: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: push preserves only authored workflow edges in config and exact receipt.
    ordinary = "oci://Missing.Invalid:443/team/ordinary:Live"
    inline = f"oci://[2001:0DB8::1]:443/team/inline@{_M2}"
    asset = "oci://missing.invalid/not-a-child:Latest"
    tag = "oci://127.0.0.1:5000/parent:latest"
    child = workflow.with_name("local.yaml")
    asset_path = workflow.with_name("asset.txt")
    asset_path.write_text(asset, encoding="utf-8")
    source = f"""\
workflow:
  name: composition
  entry_point: ordinary
  bundle:
    assets: [asset.txt]
agents:
  - name: ordinary
    type: workflow
    workflow: "{ordinary}"
    routes: [{{to: batch}}]
  - name: prompt
    prompt: "{asset}"
    routes: [{{to: '$end'}}]
for_each:
  - name: batch
    type: for_each
    source: workflow.input.items
    as: item
    agent:
      name: nested
      type: workflow
      workflow: "{inline}"
    routes: [{{to: prompt}}]
"""
    child.write_text(source, encoding="utf-8")
    workflow.write_text(
        source.replace("entry_point: ordinary", "entry_point: file").replace(
            "agents:\n",
            "agents:\n"
            "  - name: file\n"
            "    type: workflow\n"
            "    workflow: ./local.yaml\n"
            "    routes: [{to: ordinary}]\n",
        ),
        encoding="utf-8",
    )
    expected = [
        {"owner": owner, "ref": ref}
        for owner in sorted((_ENTRYPOINT, "tree/main/local.yaml"))
        for ref in sorted((ordinary, inline))
    ]
    uploads: list[tuple[bytes, Path]] = []

    def setup(self: oci_remote.OciRemote, ref: OciReference, auth: oci_remote.AuthBackend) -> None:
        assert str(ref) == tag

    def upload(self: oci_remote.OciRemote, config_bytes: bytes, layer: Path) -> str:
        config = parse_oci_config(config_bytes)
        assert json.loads(config_bytes)["children"] == expected
        assert not config.bindings
        with open_tar(layer, "r:gz") as archive:
            assert {name for name in archive.getnames() if name.startswith("tree/")} == {
                _ENTRYPOINT,
                "tree/main/local.yaml",
                "tree/main/asset.txt",
            }
        uploads.append((config_bytes, layer))
        return _M1

    def unexpected_receipt(ref: OciReference) -> NoReturn:
        pytest.fail(f"Unexpected receipt read during push: {ref}")

    load = ConfigLoader.load
    resolve = resolver.resolve_ref

    def guarded_load(self: ConfigLoader, path: str | Path) -> WorkflowConfig:
        assert Path(path) in {workflow, child}
        return load(self, path)

    def guarded_resolve(ref: str) -> ResolvedRef:
        assert ref == str(workflow)
        return resolve(ref)

    monkeypatch.delenv("TARGET_REGION", raising=False)
    monkeypatch.setattr(oci_remote.OciRemote, "__init__", setup)
    monkeypatch.setattr(oci_remote.OciRemote, "push", upload)
    with monkeypatch.context() as push_scope:
        push_scope.setattr(oci_receipts, "resolve_receipt", unexpected_receipt)
        push_scope.setattr(ConfigLoader, "load", guarded_load)
        push_scope.setattr(resolver, "resolve_ref", guarded_resolve)
        pushed = runner.invoke(app, ["bundle", "push", str(workflow), "--to", tag])
    assert pushed.exit_code == 0, pushed.output
    ((raw, layer),) = uploads
    assert not layer.parent.exists()
    immutable = f"{tag.removesuffix(':latest')}@{_M1}"
    receipt = oci_receipts.resolve_receipt(parse_oci_reference(immutable))
    assert receipt.children == parse_oci_config(raw).children
    receipt_path = (
        bundle_store_path(receipt.bundle_digest).parent
        / "oci-receipts"
        / f"{sha256(immutable.encode()).hexdigest()}.json"
    )
    assert json.loads(receipt_path.read_bytes())["children"] == expected


def test_push_receipt_failure_preserves_basic_auth(
    workflow: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: after one successful upload, a receipt failure gives a usable Basic pull.
    tag = _TAG.replace("registry.example", "[::1]:5000")
    immutable = f"{tag.removesuffix(':Live')}@{_M1}"
    uploads = 0

    def upload(self: oci_remote.OciRemote, config_bytes: bytes, layer: Path) -> str:
        nonlocal uploads
        uploads += 1
        return _M1

    replace_file = oci_receipts.os.replace

    def fail_receipt_replace(source: Path, target: Path) -> None:
        if target.parent.name == "oci-receipts":
            raise PermissionError("injected receipt write failure")
        replace_file(source, target)

    monkeypatch.setattr(oci_remote.OciRemote, "__init__", lambda self, ref, auth: None)
    monkeypatch.setattr(oci_remote.OciRemote, "push", upload)
    monkeypatch.setattr(oci_receipts.os, "replace", fail_receipt_replace)
    pushed = runner.invoke(app, ["bundle", "push", str(workflow), "--to", tag, "--auth", "basic"])

    assert pushed.exit_code == 1, pushed.output
    assert not pushed.stdout
    assert uploads == 1
    assert immutable in pushed.stderr.splitlines()
    assert f'conductor bundle pull "{immutable}" --auth basic' in pushed.stderr.splitlines()


def test_push_refuses_a_corrupt_local_cas_before_registry_setup(
    workflow: Path,
) -> None:
    # Requirement: a parse-only cache hit cannot bypass pre-upload verification.
    built = runner.invoke(app, ["bundle", "build", str(workflow)])
    assert built.exit_code == 0, built.output
    match = re.search(r"sha256:[0-9a-f]{64}", "".join(built.stdout.split()))
    assert match is not None
    stored_workflow = bundle_store_path(match.group()) / _ENTRYPOINT
    stored_workflow.write_text("corrupt", encoding="utf-8")

    pushed = runner.invoke(app, ["bundle", "push", str(workflow), "--to", _TAG])

    assert pushed.exit_code == 1, pushed.output
    assert "mismatch" in pushed.stderr
    assert stored_workflow.read_text(encoding="utf-8") == "corrupt"


@pytest.mark.parametrize(
    ("args", "diagnostic"),
    [
        (["pull", "oci://registry.example/team/bundle", "--offline"], "Expected oci://"),
        (["push", "missing.yaml", "--to", f"{_REPO}@{_M1}"], "requires a tag"),
    ],
)
def test_cli_rejects_invalid_selectors_before_work(args: list[str], diagnostic: str) -> None:
    # Requirement: selectors are explicit, and push accepts only a mutable tag.
    result = runner.invoke(app, ["bundle", *args])

    assert result.exit_code == 1
    assert diagnostic in result.stderr


def test_cold_terminal_offline_miss_does_not_check_for_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requirement: offline fails with a recovery instruction even in a cold terminal.
    from conductor.cli.app import console

    args = ["--quiet", "bundle", "pull", _TAG, "--offline", "--auth", "basic"]
    monkeypatch.setattr(sys, "argv", ["conductor", *args])
    monkeypatch.setattr(console, "_force_terminal", True)
    monkeypatch.delenv("CONDUCTOR_NO_UPDATE_CHECK", raising=False)

    result = runner.invoke(app, args)

    assert result.exit_code == 1, result.output
    assert not result.stdout
    assert _TAG in result.stderr
    assert "without --offline" in result.stderr


@pytest.fixture
def offline_bundle(workflow: Path) -> Path:
    built = runner.invoke(app, ["bundle", "build", str(workflow)])
    assert built.exit_code == 0, built.output
    collected = collect_bundle(
        workflow, environment=None, allow_network=False, on_warning=pytest.fail
    )
    config = parse_oci_config(encode_oci_config(collected.manifest))
    oci_receipts.record_receipt(parse_oci_reference(_TAG), _M1, config)
    return bundle_store_path(config.bundle_digest)


@pytest.mark.parametrize(
    ("node", "diagnostic"),
    [
        (_ENTRYPOINT, "entry mismatch"),
        ("bundle.tar.gz", "Not a gzipped file"),
        ("receipt", "entrypoint"),
    ],
)
def test_offline_refuses_corruption_without_repair(
    offline_bundle: Path, monkeypatch: pytest.MonkeyPatch, node: str, diagnostic: str
) -> None:
    # Requirement: offline CLI verifies content and receipt identity, with no side effects.
    from conductor.cli import update
    from conductor.cli.app import console

    args = ["bundle", "pull", _TAG, "--offline", "--auth", "basic"]
    monkeypatch.setattr(sys, "argv", ["conductor", *args])
    monkeypatch.setattr(console, "_force_terminal", True)
    monkeypatch.setattr(update, "check_for_update_hint", lambda _: pytest.fail("Update access"))
    damaged = offline_bundle / node
    marker = b"corrupt"
    if node == "receipt":
        name = f"{sha256(f'{_REPO}@{_M1}'.encode()).hexdigest()}.json"
        damaged = offline_bundle.parent / "oci-receipts" / name
        receipt = json.loads(damaged.read_bytes())
        receipt["entrypoint"] = "tree/main/another.yaml"
        marker = json.dumps(receipt).encode()
    damaged.write_bytes(marker)

    result = runner.invoke(app, args)

    assert result.exit_code == 1, result.output
    assert not result.stdout
    assert diagnostic in result.stderr
    assert damaged.read_bytes() == marker


def test_offline_success_does_not_import_oras_in_fresh_process(offline_bundle: Path) -> None:
    # Requirement: even in a fresh interpreter, a successful offline pull never loads ORAS.
    script = """\
import sys

class NoOras:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] == "oras":
            raise AssertionError("Offline pull attempted to import ORAS")

def no_network(event, args):
    if event in ("socket.connect", "socket.getaddrinfo"):
        raise AssertionError("Offline pull attempted network access")

assert "oras" not in sys.modules
sys.meta_path.insert(0, NoOras())
sys.addaudithook(no_network)
from conductor.cli.app import app
app()
"""
    result = subprocess.run(
        [sys.executable, "-c", script, "bundle", "pull", _TAG, "--offline"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert f"OCI manifest: {_REPO}@{_M1}" in result.stdout
    assert f"Bundle digest: {offline_bundle.name.replace('sha256-', 'sha256:', 1)}" in result.stdout


def test_terminal_bundle_build_still_checks_for_updates(
    workflow: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: the offline exception does not disable normal bundle startup hints.
    from conductor.cli import update
    from conductor.cli.app import console

    args = ["bundle", "build", str(workflow)]
    seen: list[bool] = []
    monkeypatch.setattr(sys, "argv", ["conductor", *args])
    monkeypatch.setattr(console, "_force_terminal", True)
    monkeypatch.setattr(
        update, "check_for_update_hint", lambda target: seen.append(target.is_terminal)
    )

    result = runner.invoke(app, args)

    assert result.exit_code == 0, result.output
    assert seen == [True]


def test_failed_online_pull_never_falls_back_and_pointer_failure_keeps_both_digests(
    workflow: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: registry errors never fall back, and cached leaf pins still update the tag.
    monkeypatch.setenv("CONDUCTOR_HOME", str(workflow.parent / "[cas]"))
    built = runner.invoke(app, ["bundle", "build", str(workflow)])
    assert built.exit_code == 0, built.output
    collected = collect_bundle(
        workflow, environment=None, allow_network=False, on_warning=pytest.fail
    )
    config = parse_oci_config(encode_oci_config(collected.manifest))
    layer = bundle_store_path(config.bundle_digest) / "bundle.tar.gz"

    def resolve(self: oci_remote.OciRemote) -> oci_remote.VerifiedManifest:
        if digest is None:
            raise oci_remote.OciRemoteError("Registry unavailable")
        wire = encode_oci_manifest(
            OciDescriptor(mediaType=CONFIG_MEDIA_TYPE, digest=_M1, size=1),
            OciDescriptor(mediaType=LAYER_MEDIA_TYPE, digest=_M2, size=1),
        )
        return oci_remote.VerifiedManifest(
            replace_ref(parse_oci_reference(_TAG), selector=digest), parse_oci_manifest(wire)
        )

    @contextmanager
    def download(
        self: oci_remote.OciRemote,
        verified: oci_remote.VerifiedManifest,
        *,
        check_config: Callable[[OciConfig], None],
    ) -> Iterator[oci_remote.PulledBundle]:
        assert verified.pin.selector == _M1, "The cached second leaf must not download blobs"
        check_config(config)
        yield oci_remote.PulledBundle(_M1, config, layer)

    monkeypatch.setattr(oci_remote.OciRemote, "__init__", lambda self, ref, auth: None)
    monkeypatch.setattr(oci_remote.OciRemote, "resolve", resolve)
    monkeypatch.setattr(oci_remote.OciRemote, "pull", download)
    digest: str | None = _M1
    args = ["bundle", "pull", _TAG]
    authored = _TAG.replace("registry.example", "REGISTRY.example:443")
    first = runner.invoke(app, ["bundle", "pull", authored])
    assert first.exit_code == 0, first.output
    assert f"{_REPO}@{_M1}" in first.stdout
    # Requirement: only online pull prints the literal path to the verified CAS.
    assert first.stdout.splitlines()[-1] == f"Store: {layer.parent}"

    digest = None
    unavailable = runner.invoke(app, args)
    assert unavailable.exit_code == 1
    assert not unavailable.stdout
    assert _M1 not in unavailable.stderr

    digest = _M2
    oci_receipts.record_receipt(parse_oci_reference(f"{_REPO}@{_M2}"), _M2, config)
    pointer_name = f"{sha256(_TAG.encode()).hexdigest()}.json"
    replace = oci_receipts.os.replace

    def fail_pointer(source: Path, destination: Path) -> None:
        if destination.name == pointer_name:
            raise PermissionError("Injected pointer replace failure")
        replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(oci_receipts.os, "replace", fail_pointer)
        failed = runner.invoke(app, args)
    assert failed.exit_code == 1
    assert not failed.stdout
    assert f"{_REPO}@{_M2}" in failed.stderr.splitlines()

    old = runner.invoke(app, [*args, "--offline"])
    new = runner.invoke(app, ["bundle", "pull", f"{_REPO}@{_M2}", "--offline"])
    assert old.exit_code == new.exit_code == 0
    assert f"{_REPO}@{_M1}" in old.stdout
    assert f"{_REPO}@{_M2}" in new.stdout
    for result in (old, new):
        assert f"Bundle digest: {config.bundle_digest}" in result.stdout
        assert "Store:" not in result.stdout
    receipt_dir = layer.parent.parent / "oci-receipts"
    expected_refs = (_TAG, f"{_REPO}@{_M1}", f"{_REPO}@{_M2}")
    assert {path.name for path in receipt_dir.iterdir()} == {
        f"{sha256(ref.encode()).hexdigest()}.json" for ref in expected_refs
    }
    assert runner.invoke(app, args).exit_code == 0
    moved = runner.invoke(app, [*args, "--offline"])
    assert moved.exit_code == 0
    assert f"{_REPO}@{_M2}" in moved.stdout
