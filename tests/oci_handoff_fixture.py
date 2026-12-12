"""Local OCI artifacts for testing detached handoff without a registry."""

from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

from conductor.bundle import oci_remote
from conductor.bundle.model import BundleEntry, BundleManifest, compute_bundle_digest
from conductor.bundle.oci import OciBinding, OciChild, parse_oci_reference, prepare_oci_config
from conductor.bundle.oci_receipts import OciSnapshot, publish_ready, record_receipt
from conductor.bundle.oci_source import OciWorkflowSource, resolve_oci_source
from conductor.bundle.store import publish_bundle
from conductor.engine.checkpoint import CheckpointManager
from conductor.engine.context import WorkflowContext
from conductor.engine.limits import LimitEnforcer

TAG = "oci://registry.example/fleet/handoff:Live"
ENTRY = "tree/main/start.yaml"
INCLUDE = "fixture-only/steps.yaml"
STEPS = "tree/assets/steps.yaml"


def _digest(data: bytes) -> str:
    return f"sha256:{sha256(data).hexdigest()}"


@dataclass(frozen=True, slots=True)
class Artifact:
    """Local content and its separate manifest identity."""

    pulled: oci_remote.PulledBundle

    def select(self) -> OciWorkflowSource:
        """Move the local tag pointer as a successful verified transfer would."""
        record_receipt(parse_oci_reference(TAG), self.pulled.manifest_digest, self.pulled.config)
        return resolve_oci_source(TAG, offline=True)


def publish_artifact(
    name: str,
    *,
    questions: bool = True,
    provider_probe: bool = False,
    authored_root: str | None = None,
    authored_steps: str | None = None,
    children: tuple[str, ...] = (),
    packed: dict[str, str] | None = None,
    packed_children: tuple[OciChild, ...] = (),
    packed_include: str = STEPS,
) -> Artifact:
    """Publish a root whose included steps require the portable binding."""
    root = authored_root or (
        f"workflow: {{name: {name}, entry_point: step}}\n"
        f"agents: !yamlfile {INCLUDE}\n"
        f"output: {{branch: '{name}'}}\n"
    )
    steps = authored_steps
    if steps is None:
        steps = (
            "- name: step\n"
            "  type: questions\n"
            "  questions: [{id: inquiry, text: 'Choose [branch] literally?', "
            "choices: [continue]}]\n"
            f"  routes: [{{to: {'probe' if provider_probe else '$end'}}}]\n"
            if questions
            else "- {name: step, type: set, value: done, routes: [{to: '$end'}]}\n"
        )
    if provider_probe:
        steps += (
            "- name: probe\n"
            "  prompt: 'Portable OCI fixture [literal]'\n"
            "  output: {result: {type: string}}\n"
            "  routes: [{to: '$end'}]\n"
        )
    files = {ENTRY: root.encode(), packed_include: steps.encode()}
    files.update(
        {f"tree/main/{path}": content.encode() for path, content in (packed or {}).items()}
    )
    entries = tuple(
        BundleEntry(
            logical_path=path,
            kind="file",
            size=len(data),
            digest=_digest(data),
            executable=False,
            link_target=None,
            origin_kind=(
                "workflow"
                if path == ENTRY
                else "include"
                if path == packed_include
                else "subworkflow"
            ),
            origin_detail="workflow:root" if path == ENTRY else "fixture",
        )
        for path, data in files.items()
    )
    manifest = BundleManifest(
        version=1,
        bundle_digest=compute_bundle_digest(entries, {}, {}),
        entries=entries,
        skills_topology={},
        plugins_topology={},
    )
    binding = OciBinding(
        kind="yamlfile",
        owner=ENTRY,
        ref_digest=_digest(INCLUDE.encode()),
        targets=(packed_include,),
    )
    config, raw = prepare_oci_config(
        manifest,
        (binding,),
        children=tuple(
            sorted(
                (*(OciChild(owner=ENTRY, ref=ref) for ref in children), *packed_children),
                key=lambda edge: (edge.owner, edge.ref),
            )
        ),
    )
    path = publish_bundle(manifest, files, {})
    return Artifact(oci_remote.PulledBundle(_digest(raw), config, path / "bundle.tar.gz"))


def publish_composition(root: str, artifacts: dict[str, Artifact]) -> OciWorkflowSource:
    """Prime the exact root pin and authored child selections without a remote."""
    resolutions: dict[str, str] = {}
    for selector, artifact in artifacts.items():
        ref = parse_oci_reference(selector)
        pulled = artifact.pulled
        record_receipt(ref, pulled.manifest_digest, pulled.config)
        resolutions[str(ref)] = str(replace(ref, selector=pulled.manifest_digest))
    pin = parse_oci_reference(resolutions.pop(root))
    publish_ready(pin, pin, OciSnapshot(version=1, root=str(pin), resolutions=resolutions))
    return resolve_oci_source(str(pin), offline=True)


def save_checkpoint(source: OciWorkflowSource, event_log: Path, run_id: str) -> Path:
    """Write a structurally valid OCI checkpoint for a join or advisory probe."""
    cp = CheckpointManager.save_checkpoint(
        source.store_path / source.identity.entrypoint,
        WorkflowContext(),
        LimitEnforcer(),
        "step",
        None,
        {},
        event_log_path=str(event_log),
        run_id=run_id,
        workflow_source=source.identity,
        resume_contract={
            "bundle_digest": source.identity.bundle_digest,
            "workflow_digest": source.identity.bundle_digest,
            "environment_name": "local",
            "environment_digest": source.identity.bundle_digest,
            "manifest_digest": source.identity.bundle_digest,
            "environment_source": "builtin",
            "environment_path": None,
            "provider_override": None,
        },
    )
    assert cp is not None
    return cp
