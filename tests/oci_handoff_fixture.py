"""Local OCI artifacts for testing detached handoff without a registry."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from conductor.bundle import oci_remote
from conductor.bundle.model import BundleEntry, BundleManifest, compute_bundle_digest
from conductor.bundle.oci import OciBinding, parse_oci_reference, prepare_oci_config
from conductor.bundle.oci_receipts import record_receipt
from conductor.bundle.oci_source import OciWorkflowSource, resolve_oci_source
from conductor.bundle.store import publish_bundle
from conductor.engine.checkpoint import CheckpointManager
from conductor.engine.context import WorkflowContext
from conductor.engine.limits import LimitEnforcer

TAG = "oci://registry.example/fleet/handoff:Live"
ENTRY = "tree/app/start.yaml"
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
    name: str, *, questions: bool = True, provider_probe: bool = False
) -> Artifact:
    """Publish a root whose included steps require the portable binding."""
    root = (
        f"workflow: {{name: {name}, entry_point: step}}\n"
        f"agents: !yamlfile {INCLUDE}\n"
        f"output: {{branch: '{name}'}}\n"
    )
    steps = (
        "- name: step\n"
        "  type: questions\n"
        "  questions: [{id: inquiry, text: 'Choose [branch] literally?', choices: [continue]}]\n"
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
    files = {ENTRY: root.encode(), STEPS: steps.encode()}
    entries = tuple(
        BundleEntry(
            logical_path=path,
            kind="file",
            size=len(data),
            digest=_digest(data),
            executable=False,
            link_target=None,
            origin_kind="workflow" if path == ENTRY else "include",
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
        kind="yamlfile", owner=ENTRY, ref_digest=_digest(INCLUDE.encode()), targets=(STEPS,)
    )
    config, raw = prepare_oci_config(manifest, (binding,))
    path = publish_bundle(manifest, files, {})
    return Artifact(oci_remote.PulledBundle(_digest(raw), config, path / "bundle.tar.gz"))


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
