"""Exercise source selection against real imported archives and persisted receipts."""

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Final

import pytest
from oras.container import Container
from oras.provider import Registry
from requests import Response
from urllib3.response import HTTPResponse

from conductor.bundle import oci_receipts, oci_remote, oci_source, store
from conductor.bundle.collector import collect_bundle
from conductor.bundle.errors import BundleError
from conductor.bundle.importer import import_bundle, prepare_bundle_push
from conductor.bundle.model import BundleEntry, BundleManifest, compute_bundle_digest
from conductor.bundle.oci import (
    CONFIG_MEDIA_TYPE,
    LAYER_MEDIA_TYPE,
    OciBinding,
    OciBindings,
    OciChild,
    OciConfig,
    OciDescriptor,
    OciFormatError,
    OciReference,
    encode_oci_manifest,
    parse_oci_config,
    parse_oci_manifest,
    parse_oci_reference,
    prepare_oci_config,
    projected_relative_path,
)
from conductor.bundle.oci_source import OciWorkflowFiles, resolve_oci_source, restore_oci_source
from conductor.bundle.store import bundle_store_base, publish_bundle
from conductor.config.loader import ConfigLoader
from conductor.config.schema import AgentDef
from conductor.exceptions import ConfigurationError
from conductor.executor.template import TemplateRenderer

TAG: Final = "oci://registry.example/team/run:Live"
ENTRY: Final = "tree/nonstandard/start.yaml"
REPO: Final = TAG.removesuffix(":Live")


def digest(raw: bytes) -> str:
    return f"sha256:{sha256(raw).hexdigest()}"


def test_published_sibling_plugin_resolves_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: republishing preserves a selected sibling plugin without weakening legacy lookup.
    producer = tmp_path / "producer"
    workflow = producer / "workflows" / "start.yaml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        "workflow: {name: sample, entry_point: step}\n"
        "agents:\n"
        "  - name: step\n"
        "    prompt: Sample\n"
        "    plugins: [../plugins/review]\n"
        "    routes: [{to: '$end'}]\n",
        encoding="utf-8",
    )
    manifest = producer / "plugins" / "review" / ".github" / "plugin" / "plugin.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"name":"review"}', encoding="utf-8")
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "publisher-store"))
    collected = collect_bundle(
        workflow, environment=None, allow_network=False, on_warning=lambda _: None, oci=True
    )

    reference = parse_oci_reference(TAG)
    with prepare_bundle_push(collected, reference=reference) as (_, raw, layer):
        layer_bytes = layer.read_bytes()
        manifest_bytes = encode_oci_manifest(
            OciDescriptor(mediaType=CONFIG_MEDIA_TYPE, digest=digest(raw), size=len(raw)),
            OciDescriptor(
                mediaType=LAYER_MEDIA_TYPE, digest=digest(layer_bytes), size=len(layer_bytes)
            ),
        )
        producer.rename(tmp_path / "unavailable-producer")
        monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "reader-store"))
        config = parse_oci_config(raw)
        import_bundle(layer, config)
        oci_receipts.record_receipt(reference, digest(manifest_bytes), config)

    files = OciWorkflowFiles(resolve_oci_source(TAG, offline=True))
    owner = files.owner(files.entrypoint)
    selected = files.plugin_reader(owner, "copilot")("../plugins/review", False)
    assert selected.name == "review"
    assert files.owner(selected.path) == "tree/plugins/review/.github/plugin/plugin.json"


@pytest.mark.parametrize(
    "snapshot",
    ["tree/registry/team/aaaaaaaaaaaa", "tree/registry/_adhoc/acme/flows/aaaaaaaaaaaa"],
)
def test_unbound_registry_address_stays_in_immutable_snapshot(snapshot: str) -> None:
    # Requirement: both registry layouts permit intra-snapshot parents, not sibling snapshots.
    owner = f"{snapshot}/nested/start.yaml"
    assert projected_relative_path(owner, "../steps.yaml") == f"{snapshot}/steps.yaml"
    assert projected_relative_path(owner, "../../bbbbbbbbbbbb/steps.yaml") is None


def artifact(
    owner: str, files: dict[str, bytes], bindings: OciBindings, links: dict[str, str]
) -> oci_remote.PulledBundle:
    entries = [
        BundleEntry(
            logical_path=path,
            kind="file",
            size=len(data),
            digest=digest(data),
            executable=False,
            link_target=None,
            origin_kind="workflow" if path == owner else "include",
            origin_detail="workflow:root" if path == owner else "fixture",
        )
        for path, data in files.items()
    ]
    entries.extend(
        BundleEntry.for_symlink(path, target, origin_kind="include", origin_detail="fixture")
        for path, target in links.items()
    )
    manifest = BundleManifest(
        version=1,
        bundle_digest=compute_bundle_digest(entries, {}, {}),
        entries=tuple(sorted(entries, key=lambda entry: entry.logical_path)),
        skills_topology={},
        plugins_topology={},
    )
    config, raw = prepare_oci_config(manifest, bindings)
    published = publish_bundle(manifest, files, links)
    return oci_remote.PulledBundle(digest(raw), config, published / "bundle.tar.gz")


@pytest.fixture
def registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[oci_remote.PulledBundle, oci_remote.PulledBundle, list[str]]:
    # Requirement: root refresh resolves the requested tag once, then transfers its exact M.
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "producer"))
    a, b = (
        artifact(
            ENTRY,
            {ENTRY: b"name: sample\n"},
            (
                OciBinding(
                    kind="workflow", owner=ENTRY, ref_digest=digest(marker), targets=(ENTRY,)
                ),
            ),
            {},
        )
        for marker in (b"a", b"b")
    )
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "consumer"))
    calls: list[str] = []

    def connect(
        self: oci_remote.OciRemote, reference: OciReference, auth: oci_remote.AuthBackend
    ) -> None:
        calls.append(str(reference))

    def resolve(self: oci_remote.OciRemote) -> oci_remote.VerifiedManifest:
        wire = encode_oci_manifest(
            OciDescriptor(mediaType=CONFIG_MEDIA_TYPE, digest=a.manifest_digest, size=1),
            OciDescriptor(mediaType=LAYER_MEDIA_TYPE, digest=b.manifest_digest, size=1),
        )
        return oci_remote.VerifiedManifest(
            parse_oci_reference(f"{REPO}@{a.manifest_digest}"), parse_oci_manifest(wire)
        )

    @contextmanager
    def pull(
        self: oci_remote.OciRemote, verified: oci_remote.VerifiedManifest | None = None
    ) -> Iterator[oci_remote.PulledBundle]:
        assert calls[-1] in (TAG, f"{REPO}@{a.manifest_digest}")
        if verified is not None:
            assert verified.pin.selector == a.manifest_digest
        yield a

    monkeypatch.setattr(oci_remote.OciRemote, "__init__", connect)
    monkeypatch.setattr(oci_remote.OciRemote, "resolve", resolve)
    monkeypatch.setattr(oci_remote.OciRemote, "pull", pull)
    return a, b, calls


type RegistryFixture = tuple[oci_remote.PulledBundle, oci_remote.PulledBundle, list[str]]


@pytest.mark.parametrize("symlinked", [False, True], ids=["relative", "symlinked"])
def test_oci_source_uses_canonical_home_throughout(
    registry: RegistryFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    symlinked: bool,
) -> None:
    # Requirement: acquire, open and restore the same CAS entry through either home spelling.
    bundle, _, calls = registry
    home = tmp_path / "consumer"
    monkeypatch.chdir(tmp_path)
    if symlinked:
        alias = tmp_path / "home-alias"
        home.mkdir()
        try:
            alias.symlink_to(home, target_is_directory=True)
        except OSError as exc:
            if sys.platform == "win32" and exc.winerror == 1314:
                pytest.skip("Windows symlink creation privilege is unavailable")
            raise
        monkeypatch.setenv("CONDUCTOR_HOME", str(alias))
    else:
        monkeypatch.setenv("CONDUCTOR_HOME", "./consumer")

    acquired = resolve_oci_source(TAG)
    reopened = resolve_oci_source(acquired.identity.pinned_ref, offline=True)
    restored = restore_oci_source(acquired.identity)

    key = f"sha256-{bundle.config.bundle_digest.removeprefix('sha256:')}"
    expected = home.resolve() / "cache" / "bundles" / key
    for source in (acquired, reopened, restored):
        assert source.store_path == expected
        assert OciWorkflowFiles(source).entrypoint.read_bytes() == b"name: sample\n"
    assert calls == [TAG]


@pytest.mark.parametrize(
    "projection",
    [
        "tree/main",
        "tree/roots/00",
        "tree/registry/team/aaaaaaaaaaaa",
        "tree/registry/_adhoc/acme/flows/aaaaaaaaaaaa",
        "tree/plugins/example",
    ],
    ids=["main", "additional", "named-registry", "adhoc-registry", "unproven"],
)
@pytest.mark.parametrize(
    ("route", "expected"),
    [
        ("'optional.md' ignore missing", "before--after"),
        ("['optional.md', 'fallback.md']", "before-selected-after"),
        ("'optional.md'", None),
        ("'nested/optional.md' ignore missing", "before--after"),
    ],
    ids=["ignore-missing", "fallback", "required", "nested-missing"],
)
def test_oci_jinja_lookup_is_scoped_to_the_prompt_projection(
    projection: str, route: str, expected: str | None
) -> None:
    # Requirement: only the prompt's proven projection can establish Jinja absence.
    owner = "tree/main/start.yaml"
    prompt_path = f"{projection}/prompts/root.md"
    files = {
        owner: (
            b"workflow: {name: sample, entry_point: step}\n"
            b"agents:\n"
            b"  - name: step\n"
            b"    prompt: !file prompts/root.md\n"
            b"    routes: [{to: '$end'}]\n"
        ),
        prompt_path: f"before-{{% include {route} %}}-after".encode(),
        f"{projection}/prompts/fallback.md": b"selected",
        f"{projection}/prompts/nested/keep.md": b"nested directory is declared",
        "tree/roots/01/prompts/optional.md": b"unrelated",
    }
    binding = OciBinding(
        kind="file", owner=owner, ref_digest=digest(b"prompts/root.md"), targets=(prompt_path,)
    )
    pulled = artifact(owner, files, (binding,) if projection != "tree/main" else (), {})
    import_bundle(pulled.layer_path, pulled.config)
    oci_receipts.record_receipt(parse_oci_reference(TAG), pulled.manifest_digest, pulled.config)
    oci_files = OciWorkflowFiles(resolve_oci_source(TAG, offline=True))
    loader = ConfigLoader(oci_files=oci_files)

    if projection == "tree/plugins/example" or (
        projection != "tree/main" and route.startswith("'nested/")
    ):
        with pytest.raises(BundleError, match="Cannot prove an OCI Jinja template"):
            loader.load(oci_files.entrypoint)
        return
    if expected is None:
        with pytest.raises(ConfigurationError, match="has no declared target"):
            loader.load(oci_files.entrypoint)
        return
    config = loader.load(oci_files.entrypoint)
    step = config.agents[0]
    assert isinstance(step, AgentDef)
    prompt = step.prompt
    assert isinstance(prompt, str)
    assert TemplateRenderer(oci_files=oci_files).render(prompt, {}) == expected


def test_online_tag_keeps_its_pin_after_pointer_moves(
    registry: RegistryFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: an online attempt owns its returned M, even when B is shared.
    a, b, calls = registry
    original = oci_receipts.record_receipt

    def move_tag(
        reference: OciReference,
        manifest_digest: str,
        config: OciConfig,
        *,
        auth: oci_remote.AuthBackend,
    ) -> oci_receipts.OciReceipt:
        result = original(reference, manifest_digest, config, auth=auth)
        original(reference, b.manifest_digest, b.config, auth=auth)
        return result

    monkeypatch.setattr("conductor.bundle.oci_source.record_receipt", move_tag)
    authored = TAG.replace("registry.example", "REGISTRY.example:443")
    source = resolve_oci_source(authored)
    assert source.identity.authored_ref == authored
    assert source.identity.pinned_ref == f"{REPO}@{a.manifest_digest}"
    assert source.identity.bundle_digest == a.config.bundle_digest
    assert source.identity.entrypoint == ENTRY
    assert (source.store_path / ENTRY).read_bytes() == b"name: sample\n"
    assert resolve_oci_source(TAG, offline=True).bindings == b.config.bindings
    assert restore_oci_source(source.identity) == source
    assert source.bindings == a.config.bindings
    assert calls == [TAG]

    @contextmanager
    def fail_pull(
        self: oci_remote.OciRemote, verified: oci_remote.VerifiedManifest | None = None
    ) -> Iterator[oci_remote.PulledBundle]:
        yield from ()
        raise oci_remote.OciRemoteError("Registry unavailable")

    monkeypatch.setattr(oci_remote.OciRemote, "pull", fail_pull)
    with pytest.raises(oci_remote.OciRemoteError, match="Registry unavailable"):
        resolve_oci_source(TAG)
    assert calls == [TAG, TAG]


@pytest.mark.parametrize("directory_exists", [False, True])
def test_fresh_digest_pulls_only_on_receipt_absence(
    registry: RegistryFixture, directory_exists: bool
) -> None:
    # Requirement: an offline miss advises the exact pin; a fresh digest fetches it once.
    a, _, calls = registry
    if directory_exists:
        (bundle_store_base() / "oci-receipts").mkdir(parents=True)
    pin = f"{REPO}@{a.manifest_digest}"
    with pytest.raises(oci_receipts.OciReceiptMissing, match="bundle pull") as failure:
        resolve_oci_source(pin, offline=True)
    assert pin in str(failure.value)
    assert calls == []
    source = resolve_oci_source(pin)
    assert source.identity.pinned_ref == pin
    assert source.identity.entrypoint == ENTRY
    assert resolve_oci_source(pin) == source
    assert calls == [pin]


@pytest.mark.parametrize("damage", ["malformed", "wrong-m", "vanished", "missing-cas", "bad-cas"])
def test_existing_receipt_failure_never_pulls(
    registry: RegistryFixture, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    # Requirement: damage after the record lookup is not a cache miss the network may repair.
    _, _, calls = registry
    source = resolve_oci_source(TAG)
    pin = source.identity.pinned_ref
    receipt = bundle_store_base() / "oci-receipts" / f"{sha256(pin.encode()).hexdigest()}.json"
    if damage == "malformed":
        receipt.write_bytes(b'{"version":"synthetic secret","ref":42}')
    if damage == "wrong-m":
        receipt.write_text(
            receipt.read_text(encoding="utf-8").replace(pin, f"{REPO}@{digest(b'wrong')}"),
            encoding="utf-8",
        )
    if damage == "vanished":
        plain_stat = store._plain_stat

        def race(path: Path) -> os.stat_result:
            info = plain_stat(path)
            if path == receipt:
                path.rename(path.with_suffix(".during-open"))
            return info

        monkeypatch.setattr(store, "_plain_stat", race)
    if damage == "missing-cas":
        source.store_path.rename(source.store_path.with_name("moved"))
    if damage == "bad-cas":
        (source.store_path / ENTRY).write_bytes(b"damaged")
    actions = [lambda: resolve_oci_source(pin)]
    if damage != "vanished":
        actions.append(lambda: restore_oci_source(source.identity))
    for action in actions:
        with pytest.raises(BundleError) as failure:
            action()
        assert not isinstance(failure.value, oci_receipts.OciReceiptMissing)
        assert "synthetic secret" not in str(failure.value)
    assert calls == [TAG]


def test_strict_restore_refuses_identity_mismatch_without_network(
    registry: RegistryFixture,
) -> None:
    # Requirement: checkpoint identity is a constraint, never a hint to reacquire the source.
    _, _, calls = registry
    source = resolve_oci_source(TAG)
    identity = source.identity
    for changed in (
        replace(identity, bundle_digest=digest(b"wrong B")),
        replace(identity, entrypoint="tree/unrelated.yaml"),
        replace(identity, authored_ref=f"{REPO}@{digest(b'wrong M')}"),
    ):
        with pytest.raises(oci_receipts.OciReceiptError, match="do not match|does not match"):
            restore_oci_source(changed)
    with pytest.raises(OciFormatError, match="immutable"):
        restore_oci_source(replace(identity, pinned_ref=TAG))
    absent_pin = f"{REPO}@{digest(b'absent M')}"
    with pytest.raises(oci_receipts.OciReceiptMissing, match="bundle pull") as failure:
        restore_oci_source(replace(identity, pinned_ref=absent_pin))
    assert absent_pin in str(failure.value)
    assert calls == [TAG]


@pytest.mark.parametrize(
    ("reference", "bound", "expected"),
    [
        ("../steps.yaml", False, "ordinary"),
        ("../../roots/00/steps.yaml", True, "selected"),
        ("../../roots/00/steps.yaml", False, None),
        ("../../main/steps.yaml", False, None),
        pytest.param(
            "../alias.yaml",
            False,
            "selected",
            marks=pytest.mark.skipif(os.name == "nt", reason="Requires POSIX symlink privileges"),
        ),
    ],
)
def test_yaml_include_requires_a_preserved_projection_or_binding(
    monkeypatch: pytest.MonkeyPatch, reference: str, bound: bool, expected: str | None
) -> None:
    # Requirement: parse the selected YAML only, refusing ambiguous paths before include reads.
    owner = "tree/main/nested/start.yaml"
    selected = "tree/roots/01/steps.yaml"
    files = {
        path: f"- {{name: step, type: set, value: {value}, routes: [{{to: '$end'}}]}}\n".encode()
        for path, value in (
            ("tree/main/steps.yaml", "ordinary"),
            ("tree/roots/00/steps.yaml", "unrelated"),
            (selected, "selected"),
        )
    }
    files[owner] = (
        f"workflow: {{name: sample, entry_point: step}}\nagents: !yamlfile {reference}\n"
    ).encode()
    binding = OciBinding(
        kind="yamlfile", owner=owner, ref_digest=digest(reference.encode()), targets=(selected,)
    )
    alias = "tree/main/alias.yaml"
    links = {alias: "../roots/01/steps.yaml"} if reference == "../alias.yaml" else {}
    pulled = artifact(owner, files, (binding,) if bound else (), links=links)
    oci_receipts.record_receipt(parse_oci_reference(TAG), pulled.manifest_digest, pulled.config)
    oci_files = OciWorkflowFiles(resolve_oci_source(TAG, offline=True))
    loader = ConfigLoader(oci_files=oci_files)
    if expected is not None:
        assert loader.load(oci_files.entrypoint).agents[0].model_dump()["value"] == expected
        return

    read_bytes = Path.read_bytes

    def read_workflow_only(path: Path) -> bytes:
        assert path == oci_files.entrypoint, f"Unexpected include read: {path.name}"
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", read_workflow_only)
    with pytest.raises(BundleError, match="republish"):
        loader.load(oci_files.entrypoint)


class CompositionRegistry:
    """Synthetic registry at the SDK boundary, with real OCI bytes and local stores."""

    def __init__(self) -> None:
        self.manifests: dict[tuple[str, str], bytes] = {}
        self.blobs: dict[str, bytes] = {}
        self.requests: list[tuple[str, str, str]] = []
        self.credentials: list[str] = []

    def add(self, tag: str, payload: str, children: tuple[str, ...] = ()) -> OciReference:
        base = artifact(ENTRY, {ENTRY: payload.encode()}, (), {})
        _, raw = prepare_oci_config(
            base.config.manifest,
            children=tuple(OciChild(owner=ENTRY, ref=ref) for ref in sorted(children)),
        )
        layer = base.layer_path.read_bytes()
        config_digest, layer_digest = digest(raw), digest(layer)
        wire = encode_oci_manifest(
            OciDescriptor(mediaType=CONFIG_MEDIA_TYPE, digest=config_digest, size=len(raw)),
            OciDescriptor(mediaType=LAYER_MEDIA_TYPE, digest=layer_digest, size=len(layer)),
        )
        ref = parse_oci_reference(tag)
        repo = f"{ref.authority}/{ref.repository}"
        pin = replace(ref, selector=digest(wire))
        self.manifests[repo, ref.selector] = self.manifests[repo, pin.selector] = wire
        self.blobs.update({config_digest: raw, layer_digest: layer})
        return pin

    def alias(self, tag: str, pin: OciReference) -> OciReference:
        ref = parse_oci_reference(tag)
        repo = f"{ref.authority}/{ref.repository}"
        original = self.manifests[f"{pin.authority}/{pin.repository}", pin.selector]
        self.manifests[repo, ref.selector] = self.manifests[repo, pin.selector] = original
        return replace(ref, selector=pin.selector)

    @staticmethod
    def response(raw: bytes) -> Response:
        result = Response()
        result.status_code = 200
        result.raw = HTTPResponse(body=BytesIO(raw), preload_content=False)
        return result


@pytest.fixture
def composition_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CompositionRegistry:
    # Requirement: exercise real transport verification with no ambient HTTP or credentials.
    fixture = CompositionRegistry()
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "consumer"))

    def load_credentials(_: Registry, container: Container) -> None:
        fixture.credentials.append(container.registry)

    def get_manifest(
        _: Registry, url: str, method: str, *, headers: dict[str, str], stream: bool
    ) -> Response:
        assert method == "GET" and stream
        host, path = url.removeprefix("https://").split("/v2/", 1)
        repo, selector = path.rsplit("/manifests/", 1)
        address = f"{host}/{repo}"
        fixture.requests.append(("manifest", address, selector))
        payload = fixture.manifests.get((address, selector))
        response = fixture.response(payload or b"")
        if payload is None:
            response.status_code = 404
        return response

    def get_blob(_: Registry, container: Container, key: str, *, stream: bool) -> Response:
        assert stream
        fixture.requests.append(("blob", f"{container.registry}/{container.api_prefix}", key))
        return fixture.response(fixture.blobs[key])

    monkeypatch.setattr("oras.auth.TokenAuth.load_configs", load_credentials)
    monkeypatch.setattr("requests.sessions.Session.request", lambda *_a, **_kw: pytest.fail("HTTP"))
    monkeypatch.setattr(Registry, "do_request", get_manifest)
    monkeypatch.setattr(Registry, "get_blob", get_blob)
    monkeypatch.setattr(ConfigLoader, "load", lambda *_: pytest.fail("ConfigLoader"))
    return fixture


def test_composition_full_pins_share_one_cas_check_but_require_exact_receipts(
    composition_registry: CompositionRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: aliases prove their own repository and reuse only identical metadata for M.
    registry = composition_registry
    leaf = registry.add("oci://registry.example/a:Leaf", "leaf")
    alias = registry.alias("oci://registry.example/b:Alias", leaf)
    root = registry.add(TAG, "root", (str(leaf), str(alias)))
    request = parse_oci_reference(TAG)
    oci_source.acquire_oci_composition(leaf, auth="token")
    registry.requests.clear()
    verified_cas: list[str] = []
    verify = oci_source.verify_receipt

    def count_cas(receipt: oci_receipts.OciReceipt) -> BundleManifest:
        verified_cas.append(receipt.ref)
        return verify(receipt)

    monkeypatch.setattr(oci_source, "verify_receipt", count_cas)
    receipt, snapshot = oci_source.acquire_oci_composition(request, auth="token")
    assert receipt.ref == str(root)
    assert snapshot is not None
    document = oci_receipts.read_snapshot(snapshot)
    assert document.resolutions == {str(pin): str(pin) for pin in (leaf, alias)}
    assert verified_cas == [str(leaf)]
    assert [row for row in registry.requests if row[1] == "registry.example/b"] == [
        ("manifest", "registry.example/b", alias.selector)
    ]
    assert oci_receipts.read_ready(root) is None

    registry.requests.clear()
    verified_cas.clear()
    assert oci_source.open_oci_composition(request) == (receipt, snapshot)
    assert verified_cas == [str(root), str(leaf)]
    assert not registry.requests
    assert oci_source.acquire_oci_composition(root, auth="token")[1] == snapshot

    directory = bundle_store_base() / "oci-receipts"
    record = directory / f"{sha256(str(alias).encode()).hexdigest()}.json"
    raw = record.read_text(encoding="utf-8")
    leaf_receipt = oci_receipts.read_receipt(leaf)
    record.write_text(
        raw.replace(leaf_receipt.bundle_digest, receipt.bundle_digest), encoding="utf-8"
    )
    verified_cas.clear()
    registry.requests.clear()
    with pytest.raises(BundleError, match="Inconsistent OCI receipts"):
        oci_source.open_oci_composition(request)
    assert verified_cas == [str(root), str(leaf)]
    assert not registry.requests


def test_fresh_composition_restores_the_original_child_after_ready_changes(
    composition_registry: CompositionRegistry, tmp_path: Path
) -> None:
    # Requirement: cold/warm runs own the exact child source; restore ignores newer readiness.
    from conductor.engine.checkpoint import CheckpointManager
    from tests.oci_handoff_fixture import save_checkpoint

    registry = composition_registry
    requested = parse_oci_reference(TAG)
    child_ref = "oci://registry.example/child:Live"
    first = registry.add(child_ref, "old child")
    root = registry.add(TAG, "root", (child_ref,))
    examined = resolve_oci_source(TAG)
    assert str(root) == examined.identity.pinned_ref
    with pytest.raises(oci_receipts.OciReceiptMissing):
        oci_receipts.read_receipt(requested)
    with pytest.raises(BundleError, match="bundle pull") as failure:
        oci_source.prepare_oci_source(examined, request=TAG, acquire=False)
    assert TAG in str(failure.value)
    assert all(row[1] != "registry.example/child" for row in registry.requests)

    cold = oci_source.prepare_oci_source(examined, request=TAG)
    checkpoint = save_checkpoint(cold, tmp_path / "events.jsonl", "composition-test")
    files = OciWorkflowFiles(cold)
    selected = files.child(files.entrypoint, child_ref)
    assert selected is not None
    assert selected.path.read_text(encoding="utf-8") == "old child"
    assert selected.files.source.identity.pinned_ref == str(first)
    assert selected.workspace_prefix == f"oci/{first.selector.removeprefix('sha256:')}"
    with pytest.raises(BundleError, match="No verified OCI child"):
        files.child(files.entrypoint, str(first))

    registry.add(child_ref, "new child")
    registry.requests.clear()
    warm = oci_source.prepare_oci_source(resolve_oci_source(TAG), request=TAG)
    assert warm.identity == cold.identity
    assert registry.requests == [("manifest", "registry.example/team/run", "Live")]
    assert oci_receipts.read_ready(root) is None

    _, latest = oci_source.acquire_oci_composition(requested, auth="token")
    assert latest != cold.identity.composition_digest
    other_ref = "oci://registry.example/team/run:Other"
    registry.add(other_ref, "different root", (child_ref,))
    _, wrong_root = oci_source.acquire_oci_composition(parse_oci_reference(other_ref), auth="token")
    assert wrong_root is not None
    registry.requests.clear()
    recorded = CheckpointManager.load_checkpoint(checkpoint).workflow_source
    assert recorded is not None
    with pytest.raises(BundleError, match="snapshot root does not match"):
        restore_oci_source(replace(recorded, composition_digest=wrong_root))
    restored = OciWorkflowFiles(restore_oci_source(recorded))
    selected = restored.child(restored.entrypoint, child_ref)
    assert selected is not None and selected.path.read_text(encoding="utf-8") == "old child"
    old_digest = cold.identity.composition_digest
    assert old_digest is not None
    snapshot_file = (
        bundle_store_base() / "oci-snapshots" / f"{store.bundle_store_key(old_digest)}.json"
    )
    saved = snapshot_file.with_suffix(".away")
    snapshot_file.rename(saved)
    with pytest.raises(BundleError, match="Missing OCI composition"):
        restore_oci_source(recorded)
    assert latest is not None
    latest_path = bundle_store_base() / "oci-snapshots" / f"{store.bundle_store_key(latest)}.json"
    snapshot_file.write_bytes(latest_path.read_bytes())
    with pytest.raises(BundleError, match="snapshot digest mismatch"):
        restore_oci_source(recorded)
    with pytest.raises(BundleError, match="missing its composition snapshot"):
        restore_oci_source(examined.identity)
    assert not registry.requests


@pytest.mark.parametrize(
    "flags",
    [("--web", "--web-bg"), ("--input", "invalid"), ("--metadata", "invalid"), ()],
)
def test_fresh_cli_keeps_leaf_ready_when_a_moved_root_cannot_launch(
    composition_registry: CompositionRegistry, flags: tuple[str, ...]
) -> None:
    # Requirement: bad flags never acquire children; a failed child cannot move either pointer.
    from typer.testing import CliRunner

    from conductor.cli.app import app

    registry = composition_registry
    request = parse_oci_reference(TAG)
    leaf = registry.add(TAG, "old")
    oci_source.acquire_oci_composition(request, auth="token")
    child_ref = "oci://registry.example/absent:latest"
    moved = registry.add(TAG, "new", (child_ref,))
    address = sha256(TAG.encode()).hexdigest() + ".json"
    pointers = tuple(
        bundle_store_base() / directory / address for directory in ("oci-receipts", "oci-ready")
    )
    before = tuple(pointer.read_bytes() for pointer in pointers)
    registry.requests.clear()
    result = CliRunner().invoke(app, ["run", TAG, *flags])
    assert result.exit_code == (2 if flags else 1), result.output
    assert tuple(pointer.read_bytes() for pointer in pointers) == before
    assert oci_receipts.read_receipt(request).ref == str(leaf)
    assert oci_receipts.read_receipt(moved).ref == str(moved)
    assert [row for row in registry.requests if row[0] == "manifest"] == [
        ("manifest", "registry.example/team/run", "Live"),
        *([] if flags else [("manifest", "registry.example/absent", "latest")]),
    ]


@pytest.mark.parametrize("limit", ["pins", "selectors", "bytes", "snapshot", "depth", "cycle"])
def test_composition_refuses_over_budget_before_disallowed_work(
    composition_registry: CompositionRegistry, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    # Requirement: exceeded budgets and cycles do not publish or advance either root pointer.
    registry = composition_registry
    root_ref = parse_oci_reference(TAG)
    old = registry.add(TAG, "old")
    oci_source.acquire_oci_composition(root_ref, auth="token")
    ready = oci_receipts.read_ready(root_ref)
    a = "oci://registry.example/a:X"
    b = "oci://registry.example/b:X"
    leaf = registry.add(b, "leaf")
    registry.alias(a, leaf)
    children = (a, b)
    if limit == "pins":
        monkeypatch.setattr(oci_source, "_MAX_COMPOSITION_PINS", 1)
    elif limit == "selectors":
        monkeypatch.setattr(oci_source, "MAX_COMPOSITION_SELECTORS", 2)
    elif limit == "bytes":
        monkeypatch.setattr(oci_source, "_MAX_COMPOSITION_BYTES", 3)
    elif limit == "snapshot":
        monkeypatch.setattr(oci_receipts, "_SNAPSHOT_LIMIT", 4)
    elif limit == "depth":
        monkeypatch.setattr(oci_source, "_MAX_COMPOSITION_DEPTH", 2)
        registry.add(a, "a", (b,))
        c = "oci://registry.example/c:X"
        registry.add(c, "c", (a,))
        children = (a, c)
    else:
        children = (TAG,)
    root = registry.add(TAG, "new", children)
    registry.requests.clear()
    message = {"pins": "artifact", "bytes": "payload"}.get(limit, limit.removesuffix("s"))
    with pytest.raises(BundleError, match=message):
        oci_source.acquire_oci_composition(root_ref, auth="token")
    assert oci_receipts.read_ready(root_ref) == ready
    assert oci_receipts.resolve_receipt(root_ref).ref == str(old)
    requests = registry.requests
    if limit in ("pins", "selectors"):
        assert not any(repo == "registry.example/b" for _, repo, _ in requests)
    if limit == "bytes":
        assert [kind for kind, _, _ in requests] == ["manifest", "blob", "blob", "manifest", "blob"]
        with pytest.raises(oci_receipts.OciReceiptMissing):
            oci_receipts.read_receipt(replace(leaf, repository="a"))
        assert oci_receipts.read_receipt(root).ref == str(root)
    if limit == "depth":
        assert len([r for r in requests if r[0] == "manifest" and r[1].endswith("/a")]) == 1
    if limit == "cycle":
        assert len([r for r in requests if r[0] == "manifest"]) == 1


def test_composition_cross_authority_uses_primed_selector_not_its_snapshot(
    composition_registry: CompositionRegistry, tmp_path: Path
) -> None:
    # Requirement: foreign tags need explicit readiness; that authority is never contacted.
    registry = composition_registry
    foreign_selector = "oci://outside.example/child:X"
    local_leaf = registry.add("oci://outside.example/y:X", "leaf")
    alias = registry.alias("oci://outside.example/z:X", local_leaf)
    foreign = registry.add(foreign_selector, "foreign", (str(local_leaf), str(alias)))
    root = parse_oci_reference(TAG)
    registry.add(TAG, "root", (foreign_selector,))
    oci_source.pull_oci_bundle(parse_oci_reference(foreign_selector), auth="token")
    assert oci_receipts.resolve_receipt(parse_oci_reference(foreign_selector)).ref == str(foreign)
    assert oci_receipts.read_ready(parse_oci_reference(foreign_selector)) is None

    registry.requests.clear()
    registry.credentials.clear()
    with pytest.raises(BundleError, match="Cross-authority.*child:X"):
        oci_source.acquire_oci_composition(root, auth="token")
    assert set(registry.credentials) == {"registry.example"}

    # Foreign priming is a separate root request; its snapshot need not be present.
    _, foreign_snapshot = oci_source.acquire_oci_composition(
        parse_oci_reference(foreign_selector), auth="token"
    )
    assert foreign_snapshot is not None
    stored = (
        bundle_store_base() / "oci-snapshots" / f"{store.bundle_store_key(foreign_snapshot)}.json"
    )
    stored.rename(tmp_path / "unavailable-snapshot.json")
    alias_record = (
        bundle_store_base() / "oci-receipts" / f"{sha256(str(alias).encode()).hexdigest()}.json"
    )
    saved_alias = tmp_path / "alias-receipt.json"
    alias_record.rename(saved_alias)
    registry.credentials.clear()
    with pytest.raises(BundleError, match="Cross-authority.*outside.example/z@"):
        oci_source.acquire_oci_composition(root, auth="token")
    assert set(registry.credentials) == {"registry.example"}
    assert oci_receipts.read_ready(root) is None

    saved_alias.rename(alias_record)
    registry.credentials.clear()
    receipt, snapshot = oci_source.acquire_oci_composition(root, auth="token")
    assert snapshot is not None
    assert set(registry.credentials) == {"registry.example"}
    registry.credentials.clear()
    assert oci_source.open_oci_composition(root) == (receipt, snapshot)
    assert not registry.credentials


def test_first_composed_tag_pointer_failure_requires_online_retry(
    composition_registry: CompositionRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A receipt alone cannot open a composition by pin after the first tag update fails.
    child = "oci://registry.example/child:X"
    pin = composition_registry.add(TAG, "root", (child,))
    composition_registry.add(child, "child")
    selector = parse_oci_reference(TAG)
    pointer = bundle_store_base() / "oci-receipts" / f"{sha256(TAG.encode()).hexdigest()}.json"
    replace_file = os.replace

    def fail_pointer(source: Path, target: Path) -> None:
        if target == pointer:
            raise PermissionError("injected pointer failure")
        replace_file(source, target)

    monkeypatch.setattr("oras.auth.BasicAuth.load_configs", lambda *_: None)
    with monkeypatch.context() as interrupted:
        interrupted.setattr(os, "replace", fail_pointer)
        with pytest.raises(BundleError, match="injected pointer failure") as failure:
            oci_source.acquire_oci_composition(selector, auth="basic")
    with pytest.raises(BundleError, match="No ready OCI composition"):
        oci_source.open_oci_composition(pin)
    diagnostic = str(failure.value)
    assert "available offline" not in diagnostic
    assert f"conductor bundle pull {TAG} --auth basic" in diagnostic.splitlines()
    retried = oci_source.acquire_oci_composition(selector, auth="basic")
    assert oci_source.open_oci_composition(selector) == retried


def test_composition_reacquires_moved_tag_and_keeps_old_ready_on_publish_failure(
    composition_registry: CompositionRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: ready is the final write; offline ignores a moved ordinary pointer.
    registry = composition_registry
    child = "oci://registry.example/child:X"
    selector = parse_oci_reference(TAG)
    root = registry.add(TAG, "root", (child,))
    registry.add(child, "old")
    initial = oci_source.acquire_oci_composition(selector, auth="token")
    new_child = registry.add(child, "new")
    oci_source.acquire_oci_composition(new_child, auth="token")
    new_root = registry.add(TAG, "new root", (child,))
    ready = bundle_store_base() / "oci-ready" / f"{sha256(TAG.encode()).hexdigest()}.json"
    before = ready.read_bytes()
    replace_file = os.replace

    def fail_ready(source: Path, target: Path) -> None:
        if target == ready:
            assert oci_receipts.resolve_receipt(selector).ref == str(new_root)
            raise PermissionError("injected ready failure")
        replace_file(source, target)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(os, "replace", fail_ready)
        with pytest.raises(BundleError, match="injected ready failure"):
            oci_source.acquire_oci_composition(selector, auth="token")
    assert ready.read_bytes() == before
    assert oci_source.open_oci_composition(selector) == initial
    assert initial[0].ref == str(root)

    registry.requests.clear()
    current = oci_source.acquire_oci_composition(selector, auth="token")
    assert current[1] is not None and current[1] != initial[1]
    assert current[0].ref == str(new_root)
    assert registry.requests == [
        ("manifest", "registry.example/team/run", "Live"),
        ("manifest", "registry.example/child", "X"),
    ]
    assert oci_source.open_oci_composition(selector) == current
