"""Exercise source selection against real imported archives and persisted receipts."""

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Final

import pytest

from conductor.bundle import oci_receipts, oci_remote, store
from conductor.bundle.collector import collect_bundle
from conductor.bundle.errors import BundleError
from conductor.bundle.importer import import_bundle, prepare_bundle_push
from conductor.bundle.model import BundleEntry, BundleManifest, compute_bundle_digest
from conductor.bundle.oci import (
    CONFIG_MEDIA_TYPE,
    LAYER_MEDIA_TYPE,
    OciBinding,
    OciBindings,
    OciConfig,
    OciDescriptor,
    OciFormatError,
    OciReference,
    encode_oci_manifest,
    parse_oci_config,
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

    @contextmanager
    def pull(self: oci_remote.OciRemote) -> Iterator[oci_remote.PulledBundle]:
        assert calls[-1] in (TAG, f"{REPO}@{a.manifest_digest}")
        yield a

    monkeypatch.setattr(oci_remote.OciRemote, "__init__", connect)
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
    def fail_pull(self: oci_remote.OciRemote) -> Iterator[oci_remote.PulledBundle]:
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
