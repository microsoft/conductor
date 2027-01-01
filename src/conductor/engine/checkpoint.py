"""Checkpoint management for workflow resume after failure.

This module provides the CheckpointManager class for saving, loading,
listing, and cleaning up workflow checkpoint files. Checkpoints capture
workflow state on failure so execution can be resumed later.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from conductor.engine.context import WorkflowContext, load_agent_errors
from conductor.engine.limits import LimitEnforcer
from conductor.exceptions import CheckpointError
from conductor.redaction import REDACTED_MARKER, RunRedactor
from conductor.run_id import is_valid_run_id
from conductor.service.metadata import service_metadata_snapshot

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping

    from pydantic import JsonValue

    from conductor.bundle.oci_source import OciWorkflowIdentity

logger = logging.getLogger(__name__)

# Fixed protocol keys of the checkpoint payload: the envelope, the
# ``failure`` / ``limits`` blocks, ``WorkflowContext.to_dict()``, the
# ``system`` metadata mapping, and the ``execution_history`` entry shape.
# Scrubbing must never rename these — a registered secret equal to one of
# them would otherwise corrupt the schema (a secret named ``workflow``
# rewriting ``workflow_path`` and making the checkpoint unloadable; a secret
# named ``iteration`` deserializing counters and limits back to defaults).
# Values under protocol keys are still scrubbed; user-controlled keys
# (input names, agent-output field names) are scrubbed key and value, which
# accepts that a user key exactly equal to a registered secret is renamed in
# the on-disk copy while its value is always scrubbed.
_CHECKPOINT_PROTOCOL_KEYS: frozenset[str] = frozenset(
    {
        # Envelope
        "version",
        "workflow_path",
        "working_dir_base",
        "workflow_hash",
        "created_at",
        "trigger",
        "failure",
        "inputs",
        "current_agent",
        "context",
        "limits",
        "copilot_session_ids",
        "copilot_session_cwds",
        "provider_resume_sessions",
        "system",
        "instructions_preamble",
        "run_id",
        "event_log_path",
        "service_metadata",
        "workspace",
        "resume_contract",
        "interrupted_step",
        "generation",
        "accounting",
        # ``active_gate`` block (timed gate activation)
        "active_gate",
        "activation_id",
        "step_kind",
        "step_name",
        "deadline",
        "fallback_choose",
        "fallback_input",
        "after_seconds",
        "selected",
        "selected_value",
        "selected_label",
        "selected_input",
        "selected_target",
        "selected_question",
        "resolved_by",
        "accepted_at",
        # ``WorkflowContext.to_dict()`` continuation keys
        "original_inputs",
        # ``WorkflowContext.to_dict()`` handled-failure block
        # (``{agent: {"kind": ..., "message": ...}}``)
        "agent_errors",
        "kind",
        # ``failure`` block
        "error_type",
        "message",
        "agent",
        "iteration",
        # ``WorkflowContext.to_dict()`` block
        "workflow_inputs",
        "agent_outputs",
        "execution_history",
        "user_guidance",
        # ``LimitEnforcer.to_dict()`` block (``current_iteration`` is listed
        # even though ``context.to_dict()`` also emits it: key scrubbing is
        # substring-based, so a secret equal to a protocol key's substring —
        # e.g. ``iteration`` inside ``current_iteration`` — renames any key
        # not explicitly preserved)
        "current_iteration",
        "max_iterations",
        "lifetime_iterations",
        # ``system`` metadata keys
        "pid",
        "platform",
        "python_version",
        "conductor_version",
        "cwd",
        "started_at",
        "log_file",
        "bg_mode",
        "execution_manifest",
        "dashboard_port",
        "dashboard_url",
        "parent_pid",
        "bg_stderr_log",
        "bg_stdout_log",
        # ``execution_history`` entry
        "agent_name",
    }
)


# Paths whose ENTIRE key set is protocol- or provider-defined rather than
# user content: inside them no key is ever renamed — only values are
# scrubbed. ``system.execution_manifest`` pins the fixed
# ``ResolvedRunManifest`` schema, including the dynamic profile identity
# keys (executable step names) and the secret audit rows, so a registered
# secret equal to one of its key names (``profile``, ``environment``,
# ``ref``, ``scope``, ...) or to a step name must not corrupt the persisted
# audit manifest. The session maps key provider session ids by agent name,
# which resume reads back verbatim; provider resume records hold structured
# invocation identities and setting names that resume matches exactly.
_PRESERVE_ALL_KEYS_PATHS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("system", "execution_manifest"),
        ("copilot_session_ids",),
        ("copilot_session_cwds",),
        ("provider_resume_sessions",),
        ("workspace",),
        ("resume_contract",),
        ("interrupted_step",),
        ("accounting",),
        ("service_metadata",),
    }
)

_OCI_CONTROL_FIELDS = (
    "workflow_source",
    "workflow_hash",
    "resume_contract",
    "current_agent",
    "trigger",
    "created_at",
    "run_id",
    "event_log_path",
    "interrupted_step",
    "workspace",
)


def _scrub_checkpoint_payload(
    redactor: RunRedactor, payload: dict[str, Any], *, oci: bool = False
) -> dict[str, Any]:
    """Scrub a checkpoint payload, preserving fixed protocol keys.

    Values are scrubbed everywhere. Dictionary keys are scrubbed except when
    the key names a checkpoint protocol field (``_CHECKPOINT_PROTOCOL_KEYS``)
    or the key sits under a preserve-all path (``_PRESERVE_ALL_KEYS_PATHS``):
    renaming those would break loading, silently reset restored counters and
    limits, or corrupt the persisted audit manifest — even though the save
    reported success.
    """

    def _walk(obj: Any, path: tuple[str, ...]) -> Any:
        if isinstance(obj, (str, bytes)):
            return redactor.scrub(obj)
        if isinstance(obj, dict):
            # The zone covers its whole subtree (audit rows arrive through
            # lists, which pass the path through unchanged to their items).
            preserve = (oci and path[:1] == ("workflow_source",)) or any(
                path[: len(zone)] == zone for zone in _PRESERVE_ALL_KEYS_PATHS
            )
            return {
                (
                    key
                    if preserve
                    or key in _CHECKPOINT_PROTOCOL_KEYS
                    or (oci and not path and key == "workflow_source")
                    else redactor.scrub(key)
                ): _walk(value, path + (key,) if isinstance(key, str) else path)
                for key, value in obj.items()
            }
        if isinstance(obj, list):
            return [_walk(item, path) for item in obj]
        if isinstance(obj, tuple):
            return tuple(_walk(item, path) for item in obj)
        return obj

    return _walk(payload, ())


CheckpointTrigger = Literal["failure", "periodic", "continuation"]
"""What caused a checkpoint to be written.

- ``"failure"``: the engine caught an exception, cancellation, or
  ``KeyboardInterrupt`` and saved recoverable state.
- ``"periodic"``: an opt-in milestone / time-based save at a step boundary
  (issue #244).
- ``"continuation"``: a mandatory clean boundary written before a new
  generation of a continue-as-new run executes its entry point. Nothing is
  in flight; resuming starts the generation from its entry point.
"""

_KNOWN_TRIGGERS: frozenset[str] = frozenset({"failure", "periodic", "continuation"})

ACCOUNTING_VERSION = 1
"""Version of the additive checkpoint ``accounting`` block."""


def parse_working_dir_base(value: str | None) -> Path:
    """Parse the host working base without stripping meaningful whitespace."""
    if (
        not isinstance(value, str)
        or "\0" in value
        or REDACTED_MARKER in value
        or not Path(value).is_absolute()
    ):
        raise CheckpointError("Checkpoint working_dir_base must be a native absolute path.")
    return Path(value)


def require_checkpoint_version(version: int, path: Path) -> None:
    """Reject formats that cannot safely be used for execution."""
    expected = CheckpointManager.CHECKPOINT_VERSION
    if type(version) is not int or version != expected:
        raise CheckpointError(
            f"Unsupported checkpoint version: {version} (expected {expected})",
            suggestion=(
                "This checkpoint was created by a different version of Conductor. "
                "Re-run the workflow to create a new checkpoint."
            ),
            checkpoint_path=str(path),
        )


def _make_json_serializable(obj: Any) -> Any:
    """Recursively convert non-JSON-serializable types to strings.

    Handles bytes, datetime, Path, and arbitrary objects by falling
    back to ``str()``. Used by ``save_checkpoint()`` to prevent
    serialization failures from masking the original error.

    Args:
        obj: The object to convert.

    Returns:
        A JSON-serializable equivalent of *obj*.
    """
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, bytes):
        try:
            return obj.decode("utf-8")
        except UnicodeDecodeError:
            return f"<bytes len={len(obj)}>"
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, dict):
        return {str(k): _make_json_serializable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_make_json_serializable(item) for item in obj]
    if isinstance(obj, set):
        return [_make_json_serializable(item) for item in sorted(obj, key=str)]
    # Fallback for any other type
    try:
        return str(obj)
    except Exception:
        return "<unserializable>"


@dataclass
class CheckpointData:
    """Parsed checkpoint file contents.

    Attributes:
        version: Checkpoint format version.
        workflow_path: Absolute path to the workflow YAML file.
        workflow_hash: SHA-256 hash of the workflow file (``sha256:<hex>``).
        created_at: ISO-8601 timestamp of checkpoint creation.
        failure: Failure metadata (error_type, message, agent, iteration).
            For non-failure triggers (e.g. ``"periodic"``) ``error_type`` and
            ``message`` are ``None``.
        inputs: Workflow inputs at the time the checkpoint was taken.
        current_agent: Name of the step that was executing (failure) or about
            to run (periodic) when the checkpoint was taken.
        context: Serialized ``WorkflowContext`` state.
        limits: Serialized ``LimitEnforcer`` state.
        copilot_session_ids: Compatibility session map carrying explicit
            ``claude-agent-sdk`` continuity under namespaced keys
            ``claude-agent-sdk:["<key>", "<cwd>"]``. Per-agent-name Copilot
            and Hermes maps are low-level compatibility hooks, not automatic
            checkpoint recovery state.
        copilot_session_cwds: Compatibility mapping of agent names to Copilot
            session working directories. Automatic checkpoint recovery uses
            ``provider_resume_sessions`` records, not this map.
        provider_resume_sessions: Serialized
            :class:`conductor.session_resume.ResumeRecord` mappings, one per
            unfinished provider invocation of the checkpoint's current step.
            Validated when resumed, not here; a malformed field loads empty.
        file_path: Path where the checkpoint file is stored.
        instructions_preamble: Workspace instructions preamble that was
            active during the original run, or ``None``.
        run_id: Original run identifier from the ``EventLogSubscriber``.
            Empty string when the checkpoint was written by a version
            of Conductor that predated this field.
        event_log_path: Filesystem path to the original JSONL event log.
            Used by the CLI resume path to seed the web dashboard with
            the original timeline and to append further events to the
            same log. Empty string when the checkpoint was written by a
            version of Conductor that predated this field or when the
            log file was unavailable at checkpoint time.
        trigger: What caused the checkpoint — ``"failure"`` or ``"periodic"``.
            Defaults to ``"failure"`` for checkpoints written before this
            field existed.
    """

    version: int
    workflow_path: str
    workflow_hash: str
    created_at: str
    failure: dict[str, Any]
    inputs: dict[str, Any]
    current_agent: str
    context: dict[str, Any]
    limits: dict[str, Any]
    copilot_session_ids: dict[str, str] = field(default_factory=dict)
    copilot_session_cwds: dict[str, str] = field(default_factory=dict)
    provider_resume_sessions: list[dict[str, Any]] = field(default_factory=list)
    file_path: Path = field(default_factory=lambda: Path())
    instructions_preamble: str | None = None
    """Workspace instructions preamble that was active during the original run."""
    run_id: str = ""
    """Original run identifier from ``EventLogSubscriber``. Empty for
    checkpoints written before this field was introduced."""
    event_log_path: str = ""
    """Filesystem path to the original JSONL event log. Empty for
    checkpoints written before this field was introduced, or when the
    log file was unavailable at checkpoint time."""
    trigger: CheckpointTrigger = "failure"
    """What caused this checkpoint: ``"failure"`` (engine caught an
    exception/cancellation) or ``"periodic"`` (milestone/time-based save at a
    step boundary). Defaults to ``"failure"`` for checkpoints written before
    this field was introduced, and for any unrecognized on-disk value."""
    workspace: dict[str, Any] | None = None
    """Workspace state: {policy, identities: {backend: WorkspaceIdentity-dict},
    executed_backends: list[str]} plus optional Kubernetes target, reservation
    and unconfirmed create flag; absent in legacy checkpoints."""
    resume_contract: dict[str, Any] | None = None
    """Resume contract: {workflow_digest, environment_name, environment_digest,
    manifest_digest, bundle_digest (nullable)}; absent in legacy checkpoints."""
    interrupted_step: dict[str, Any] | None = None
    """Interrupted step: {name, status: "unknown", attempt_id}; absent in
    legacy checkpoints. attempt_id may be null."""
    workflow_source: OciWorkflowIdentity | None = None
    """Portable identity of a root OCI workflow, never a path into the CAS."""

    generation: int = 1
    """Generation of a continue-as-new run the checkpoint belongs to; 1 for
    legacy checkpoints and runs that never continued."""
    accounting: dict[str, Any] | None = None
    """Cumulative accounting of a continuation-enabled run:
    ``{version, usage, limits}``. ``None`` for legacy checkpoints, whose resume
    keeps the fresh-window defaults."""
    active_gate: dict[str, Any] | None = None
    """Timed gate activation open when the checkpoint was taken:
    ``{activation_id, step_kind, step_name, deadline, after_seconds,
    fallback_choose, fallback_input, selected}``. ``None`` when no timed gate
    was waiting (and for legacy checkpoints). Validated when resumed, not here.
    """
    service_metadata: dict[str, str] = field(default_factory=dict)
    """Reserved service ownership and occurrence tags, independent of the event log."""
    working_dir_base: str | None = None
    """Original host base; absent only in metadata read from v1."""

    @property
    def original_inputs(self) -> dict[str, Any] | None:
        """The run's original inputs (continuation-enabled checkpoints only)."""
        value = self.context.get("original_inputs")
        return value if isinstance(value, dict) else None


def _load_provider_resume_sessions(data: dict[str, Any], path: Path) -> list[dict[str, Any]]:
    """Return the optional resume records, or none when the field is unusable.

    The field only lets a resumed step continue a session; it never decides
    whether the checkpoint can be resumed. A malformed value is dropped with a
    warning so the step starts fresh instead of refusing the checkpoint.
    """
    raw = data.get("provider_resume_sessions")
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        logger.warning(
            "Checkpoint %s has malformed provider_resume_sessions; resumed agents "
            "start fresh provider sessions",
            path,
        )
        return []
    return raw


def _validate_agent_errors(checkpoint: dict[str, Any]) -> None:
    """Reject a malformed additive ``context.agent_errors`` block before resume."""
    context = checkpoint.get("context")
    if not isinstance(context, dict) or "agent_errors" not in context:
        return
    try:
        load_agent_errors(context["agent_errors"])
    except ValueError as exc:
        raise CheckpointError(f"corrupt: context.agent_errors is malformed ({exc})") from exc


def _validate_continuation_blocks(checkpoint: dict[str, Any]) -> None:
    """Reject malformed continuation state rather than silently resetting safeguards."""
    if "generation" in checkpoint:
        generation = checkpoint["generation"]
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
            raise CheckpointError("corrupt: generation must be a positive integer")
    context = checkpoint.get("context")
    if isinstance(context, dict):
        if "generation" in context:
            value = context["generation"]
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise CheckpointError("corrupt: context.generation must be a positive integer")
            if "generation" in checkpoint and checkpoint["generation"] != value:
                raise CheckpointError("corrupt: generation disagrees with context.generation")
        if "original_inputs" in context and not (
            context["original_inputs"] is None or isinstance(context["original_inputs"], dict)
        ):
            raise CheckpointError("corrupt: context.original_inputs must be an object")
    limits = checkpoint.get("limits")
    if isinstance(limits, dict) and "lifetime_iterations" in limits:
        value = limits["lifetime_iterations"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise CheckpointError("corrupt: limits.lifetime_iterations must be non-negative")
    if "accounting" not in checkpoint:
        return
    accounting = checkpoint["accounting"]
    if not isinstance(accounting, dict):
        raise CheckpointError("corrupt: accounting must be an object")
    if type(accounting.get("version")) is not int or accounting["version"] != ACCOUNTING_VERSION:
        version = accounting.get("version")
        raise CheckpointError(f"corrupt: unsupported accounting version {version!r}")
    from conductor.engine.usage import UsageTracker

    try:
        UsageTracker().restore(accounting.get("usage"))
        LimitEnforcer().restore_accounting_state(accounting.get("limits"))
    except ValueError as exc:
        raise CheckpointError(f"corrupt: accounting {exc}") from exc


def _load_oci_identity(data: dict[str, Any]) -> OciWorkflowIdentity | None:
    """Parse the OCI-only envelope without interpreting it as a legacy workflow path."""
    contract = data.get("resume_contract")
    if "workflow_source" not in data:
        oci_fields = {"provider_override", "environment_source", "environment_path"}
        if isinstance(contract, dict) and oci_fields.intersection(contract):
            raise CheckpointError("Corrupt OCI checkpoint: missing workflow_source.")
        return None

    from conductor.bundle.oci_source import OciWorkflowIdentity

    try:
        identity = OciWorkflowIdentity.from_dict(data["workflow_source"])
    except ValueError as exc:
        raise CheckpointError("Corrupt OCI checkpoint workflow_source.") from exc

    if not isinstance(contract, dict) or contract.get("bundle_digest") != identity.bundle_digest:
        raise CheckpointError("Corrupt OCI checkpoint resume_contract.")
    if "provider_override" not in contract or (
        contract["provider_override"] is not None
        and (
            not isinstance(contract["provider_override"], str) or not contract["provider_override"]
        )
    ):
        raise CheckpointError("Corrupt OCI checkpoint provider_override.")
    source = contract.get("environment_source")
    path = contract.get("environment_path")
    if not (
        (source == "builtin" and "environment_path" in contract and path is None)
        or (
            source in ("path", "project", "user")
            and isinstance(path, str)
            and Path(path).is_absolute()
        )
    ):
        raise CheckpointError("Corrupt OCI checkpoint environment selection.")
    trigger = data.get("trigger")
    if not isinstance(trigger, str) or trigger not in _KNOWN_TRIGGERS or "workflow_path" in data:
        raise CheckpointError("Corrupt OCI checkpoint control fields.")
    return identity


def _validate_kubernetes_fields(workspace: Mapping[str, JsonValue]) -> None:
    target = workspace.get("kubernetes_target")
    if target is not None and (
        not isinstance(target, str) or not re.fullmatch("sha256:[0-9a-f]{64}", target)
    ):
        raise CheckpointError("corrupt: invalid workspace.kubernetes_target")
    if "kubernetes_reservation" in workspace and not isinstance(
        workspace["kubernetes_reservation"], str
    ):
        raise CheckpointError("corrupt: invalid workspace.kubernetes_reservation")
    if not isinstance(workspace.get("kubernetes_create_unconfirmed", False), bool):
        raise CheckpointError("corrupt: invalid workspace.kubernetes_create_unconfirmed")


def validate_kubernetes_reservation(checkpoint: CheckpointData) -> None:
    """Require the original retained root before choosing a log or claiming a workspace."""
    from conductor.execution.kubernetes_workspace import reservation_name

    run_id = checkpoint.run_id
    if not isinstance(run_id, str) or not is_valid_run_id(run_id):
        raise CheckpointError("Retained Kubernetes resume requires a valid original run_id.")
    workspace = checkpoint.workspace
    if not isinstance(workspace, dict):
        raise CheckpointError("Missing Kubernetes workspace reservation.")
    _validate_kubernetes_fields(workspace)
    if workspace.get("kubernetes_create_unconfirmed"):
        raise CheckpointError(
            "Kubernetes PVC creation is unconfirmed; verify requests and ownership manually."
        )
    if workspace.get("kubernetes_reservation") != reservation_name(run_id):
        raise CheckpointError("Kubernetes reservation missing or mismatched for this run_id.")


def _validate_lifecycle_blocks(checkpoint: dict[str, Any]) -> None:
    """Reject incomplete lifecycle metadata before constructing a checkpoint."""
    contract = checkpoint.get("resume_contract")
    if "resume_contract" in checkpoint:
        required = (
            "workflow_digest",
            "environment_name",
            "environment_digest",
            "manifest_digest",
        )
        if not isinstance(contract, dict):
            raise CheckpointError("corrupt: partial lifecycle block resume_contract")
        for name in required:
            if not isinstance(contract.get(name), str) or not contract[name]:
                raise CheckpointError(f"corrupt: partial lifecycle block resume_contract.{name}")
        bundle_digest = contract.get("bundle_digest")
        if bundle_digest is not None and (not isinstance(bundle_digest, str) or not bundle_digest):
            raise CheckpointError("corrupt: partial lifecycle block resume_contract.bundle_digest")

    workspace = checkpoint.get("workspace")
    if "workspace" in checkpoint:
        if not isinstance(workspace, dict):
            raise CheckpointError("corrupt: partial lifecycle block workspace")
        _validate_kubernetes_fields(workspace)
        identities = workspace.get("identities", {})
        if not isinstance(identities, dict):
            raise CheckpointError("corrupt: partial lifecycle block workspace.identities")
        if identities and "resume_contract" not in checkpoint:
            raise CheckpointError("corrupt: partial lifecycle block workspace.identities")
        if "executed_backends" in workspace:
            history = workspace["executed_backends"]
            if not isinstance(history, list) or any(
                not isinstance(name, str) or not name.strip() for name in history
            ):
                raise CheckpointError(
                    "corrupt: partial lifecycle block workspace.executed_backends"
                )

    step = checkpoint.get("interrupted_step")
    if "interrupted_step" in checkpoint:
        if not isinstance(step, dict):
            raise CheckpointError("corrupt: partial lifecycle block interrupted_step")
        if not isinstance(step.get("name"), str):
            raise CheckpointError("corrupt: partial lifecycle block interrupted_step.name")
        if step.get("status") != "unknown":
            raise CheckpointError("corrupt: partial lifecycle block interrupted_step.status")
        if "attempt_id" not in step or not (
            step["attempt_id"] is None or isinstance(step["attempt_id"], str)
        ):
            raise CheckpointError("corrupt: partial lifecycle block interrupted_step.attempt_id")


class CheckpointManager:
    """Manages checkpoint file I/O for workflow resume.

    All methods are static — the manager carries no instance state.
    Checkpoint files are written to ``$TMPDIR/conductor/checkpoints/``.
    """

    CHECKPOINT_VERSION = 2

    @staticmethod
    def get_checkpoints_dir() -> Path:
        """Return the checkpoints directory, creating it if needed.

        Returns:
            Path to ``$TMPDIR/conductor/checkpoints/``.
        """
        path = Path(tempfile.gettempdir()) / "conductor" / "checkpoints"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @staticmethod
    def compute_workflow_hash(workflow_path: Path) -> str:
        """Compute SHA-256 hash of a workflow file.

        Args:
            workflow_path: Path to the workflow YAML file.

        Returns:
            Hash string in the format ``sha256:<hex_digest>``.
        """
        content = workflow_path.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        return f"sha256:{digest}"

    @staticmethod
    def save_checkpoint(
        workflow_path: Path,
        context: WorkflowContext,
        limits: LimitEnforcer,
        current_agent: str,
        error: BaseException | None,
        inputs: dict[str, Any],
        copilot_session_ids: dict[str, str] | None = None,
        copilot_session_cwds: dict[str, str] | None = None,
        system_metadata: dict[str, Any] | None = None,
        instructions_preamble: str | None = None,
        run_id: str = "",
        event_log_path: str = "",
        trigger: CheckpointTrigger = "failure",
        *,
        working_dir_base: Path | None = None,
        redactor: RunRedactor | None = None,
        workspace: dict[str, Any] | None = None,
        resume_contract: dict[str, Any] | None = None,
        interrupted_step: dict[str, Any] | None = None,
        generation: int | None = None,
        accounting: dict[str, Any] | None = None,
        workflow_source: OciWorkflowIdentity | None = None,
        active_gate: dict[str, Any] | None = None,
        service_metadata: dict[str, Any] | None = None,
        provider_resume_sessions: list[dict[str, Any]] | None = None,
    ) -> Path | None:
        """Serialize workflow state to a checkpoint file.

        Writes the checkpoint atomically (write to ``.tmp``, then rename)
        and sets file permissions to ``0o600``.

        This method **never raises** — on failure it logs a warning and
        returns ``None`` so the original error (or running workflow) is not
        disrupted.

        Args:
            workflow_path: Path to the workflow YAML file.
            context: Current workflow context.
            limits: Current limit enforcer state.
            current_agent: Name of the step executing (failure) or about to
                execute (periodic) when the checkpoint was taken.
            error: The exception that triggered the checkpoint, or ``None``
                for a periodic / non-failure checkpoint.
            inputs: Workflow inputs.
            copilot_session_ids: Optional compatibility session map for explicit
                session continuity, not automatic checkpoint recovery; see
                :class:`CheckpointData`.
            copilot_session_cwds: Optional compatibility mapping of agent names
                to Copilot session working directories. Automatic checkpoint
                recovery uses ``ResumeRecord`` entries in ``provider_resume_sessions``.
            system_metadata: Optional system metadata captured at workflow start.
            instructions_preamble: Optional workspace instructions preamble to persist.
            run_id: Original run identifier (from ``EventLogSubscriber``).
                Persisted so resume can keep run-correlation stable and so
                periodic checkpoints can be rotated per run.
            event_log_path: Filesystem path to the original JSONL event log.
                Persisted so resume can replay prior events into the
                dashboard and append further events to the same log.
            trigger: What caused this checkpoint — ``"failure"`` (default,
                saved when the engine catches an exception or cancellation) or
                ``"periodic"`` (milestone/time-based save at a step boundary).
                Persisted under the top-level ``"trigger"`` key and used by
                ``conductor checkpoint list`` and rotation.
            redactor: Optional run-scoped secret redactor. When provided and
                :attr:`RunRedactor.active`, the assembled checkpoint payload
                (``inputs``, ``context``, ``failure.message``, ``system``,
                ``instructions_preamble``, and every other serialized value)
                is scrubbed as a *copy* before serialization, so registered
                secret values never reach the file. The live ``WorkflowContext``
                and the caller's ``inputs`` mapping are never mutated. When
                ``None`` or inactive, output is byte-identical to an
                unredacted save.
            workspace: Optional workspace policy, backend identities, and executed backends.
            resume_contract: Optional workflow, environment, manifest, and bundle digests.
            interrupted_step: Optional step name, unknown status, and attempt ID.
            working_dir_base: Captured host base; defaults to the caller's current directory.
            generation: Generation of a continuation-enabled run; omitted for
                legacy runs so their payload is unchanged.
            accounting: Cumulative usage and budget state of a
                continuation-enabled run (``{version, usage, limits}``).
            workflow_source: Portable identity of a root OCI workflow.
            active_gate: State of a timed gate activation that is waiting (or
                whose winner is not yet committed); omitted when ``None``.
            service_metadata: Metadata whose reserved service string tags are persisted.
            provider_resume_sessions: Serialized provider resume records of
                the current step's unfinished invocations; omitted when empty.

        Returns:
            Path to the saved checkpoint file, or ``None`` if saving failed.
        """
        try:
            base = str(Path.cwd() if working_dir_base is None else working_dir_base)
            parse_working_dir_base(base)
            checkpoints_dir = CheckpointManager.get_checkpoints_dir()

            # A failed read cannot produce a recoverable OCI checkpoint.
            try:
                workflow_hash = CheckpointManager.compute_workflow_hash(workflow_path)
            except OSError:
                if workflow_source is not None:
                    logger.warning("Failed to read verified OCI workflow for checkpoint")
                    return None
                workflow_hash = "sha256:unknown"

            # Build checkpoint dict
            import secrets

            timestamp = time.strftime("%Y%m%d-%H%M%S")
            # Append random suffix to avoid filename collisions
            # when multiple runs start in the same second
            suffix = secrets.token_hex(4)
            timestamp = f"{timestamp}-{suffix}"
            created_at = datetime.now(UTC).isoformat()
            workflow_name = (
                "oci-" + hashlib.sha256(workflow_source.pinned_ref.encode()).hexdigest()
                if workflow_source is not None
                else workflow_path.stem
            )

            checkpoint = {
                "version": CheckpointManager.CHECKPOINT_VERSION,
                "working_dir_base": base,
                **(
                    {"workflow_source": workflow_source.to_dict()}
                    if workflow_source is not None
                    else {"workflow_path": str(workflow_path.resolve())}
                ),
                "workflow_hash": workflow_hash,
                "created_at": created_at,
                "trigger": trigger,
                "failure": {
                    "error_type": type(error).__name__ if error is not None else None,
                    "message": str(error).split("\n")[0] if error is not None else None,
                    "agent": current_agent,
                    "iteration": limits.current_iteration,
                },
                "inputs": _make_json_serializable(inputs),
                "current_agent": current_agent,
                "context": _make_json_serializable(context.to_dict()),
                "limits": _make_json_serializable(limits.to_dict()),
                "copilot_session_ids": copilot_session_ids or {},
                "copilot_session_cwds": copilot_session_cwds or {},
                "system": system_metadata or {},
                "instructions_preamble": instructions_preamble,
                "run_id": run_id,
                "event_log_path": event_log_path,
            }
            if workspace is not None:
                checkpoint["workspace"] = _make_json_serializable(workspace)
            if resume_contract is not None:
                checkpoint["resume_contract"] = _make_json_serializable(resume_contract)
            if interrupted_step is not None:
                checkpoint["interrupted_step"] = _make_json_serializable(interrupted_step)
            if generation is not None:
                checkpoint["generation"] = generation
            if accounting is not None:
                checkpoint["accounting"] = _make_json_serializable(accounting)
            if active_gate is not None:
                checkpoint["active_gate"] = _make_json_serializable(active_gate)
            if provider_resume_sessions:
                checkpoint["provider_resume_sessions"] = _make_json_serializable(
                    provider_resume_sessions
                )
            service_snapshot = service_metadata_snapshot(service_metadata)
            if service_snapshot:
                checkpoint["service_metadata"] = service_snapshot

            # Scrub registered secrets from the payload as a copy before
            # serialization — fixed protocol keys keep their names (only
            # string values inside are replaced) and the live engine context
            # is never mutated. Zero work when no redactor is set or none
            # are registered, preserving byte parity with unredacted saves.
            if redactor is not None and redactor.active:
                scrubbed = _scrub_checkpoint_payload(
                    redactor, checkpoint, oci=workflow_source is not None
                )
                if scrubbed["working_dir_base"] != base:
                    logger.warning("Checkpoint save refused: redaction changes working_dir_base")
                    return None
                if (
                    workspace is not None
                    and "kubernetes_reservation" in workspace
                    and (
                        scrubbed["run_id"] != run_id
                        or scrubbed["workspace"] != checkpoint["workspace"]
                    )
                ):
                    logger.warning(
                        "Checkpoint save refused: redaction changes Kubernetes workspace controls"
                    )
                    return None
                if workflow_source is not None and any(
                    scrubbed.get(key) != checkpoint.get(key) for key in _OCI_CONTROL_FIELDS
                ):
                    logger.warning("OCI checkpoint save refused: redaction changes a control field")
                    return None
                checkpoint = scrubbed

            _validate_agent_errors(checkpoint)

            # Serialize to JSON
            json_data = json.dumps(checkpoint, indent=2)

            # Write atomically: .tmp then rename
            checkpoint_path = checkpoints_dir / f"{workflow_name}-{timestamp}.json"
            tmp_path = checkpoint_path.with_suffix(".tmp")

            tmp_path.write_text(json_data, encoding="utf-8")
            os.chmod(tmp_path, 0o600)
            tmp_path.rename(checkpoint_path)

            # Warn if checkpoint is large
            size_bytes = checkpoint_path.stat().st_size
            if size_bytes > 10 * 1024 * 1024:  # 10MB
                logger.warning(
                    "Checkpoint file is large (%d MB): %s",
                    size_bytes // (1024 * 1024),
                    checkpoint_path,
                )

            return checkpoint_path

        except Exception as exc:
            logger.warning("Failed to save checkpoint (%s: %s)", type(exc).__name__, exc)
            logger.debug("Checkpoint save traceback", exc_info=True)
            return None

    @staticmethod
    def load_checkpoint(checkpoint_path: Path) -> CheckpointData:
        """Load and validate a checkpoint file.

        Args:
            checkpoint_path: Path to the checkpoint JSON file.

        Returns:
            Parsed ``CheckpointData``.

        Raises:
            CheckpointError: If the file is not found, contains invalid JSON,
                or has an unsupported version.
        """
        return CheckpointManager._read_checkpoint(checkpoint_path)

    @staticmethod
    def _read_checkpoint(checkpoint_path: Path, *, include_v1: bool = False) -> CheckpointData:
        if not checkpoint_path.exists():
            raise CheckpointError(
                f"Checkpoint file not found: {checkpoint_path}",
                suggestion="Check the file path and try again",
                checkpoint_path=str(checkpoint_path),
            )

        try:
            raw = checkpoint_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as e:
            raise CheckpointError(
                f"Cannot read checkpoint file: {e}",
                checkpoint_path=str(checkpoint_path),
            ) from e

        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, RecursionError) as e:
            raise CheckpointError(
                f"Invalid JSON in checkpoint file: {e}",
                suggestion="The checkpoint file may be corrupted",
                checkpoint_path=str(checkpoint_path),
            ) from e

        if not isinstance(data, dict):
            raise CheckpointError("Checkpoint file must contain a JSON object.")

        # Validate version
        version = data.get("version")
        if version is None:
            raise CheckpointError(
                "Checkpoint file missing 'version' field",
                suggestion="This file may not be a valid Conductor checkpoint",
                checkpoint_path=str(checkpoint_path),
            )
        base = None
        if not (include_v1 and type(version) is int and version == 1):
            require_checkpoint_version(version, checkpoint_path)
            base = data.get("working_dir_base")
            parse_working_dir_base(base)

        # Validate required fields
        required_fields = [
            "workflow_source" if "workflow_source" in data else "workflow_path",
            "workflow_hash",
            "created_at",
            "failure",
            "current_agent",
            "context",
            "limits",
        ]
        for field_name in required_fields:
            if field_name not in data:
                raise CheckpointError(
                    f"Checkpoint file missing required field: '{field_name}'",
                    suggestion="The checkpoint file may be corrupted or incomplete",
                    checkpoint_path=str(checkpoint_path),
                )
        _validate_lifecycle_blocks(data)
        _validate_continuation_blocks(data)
        _validate_agent_errors(data)
        context_generation = (
            data["context"].get("generation", 1) if isinstance(data["context"], dict) else 1
        )
        generation = data.get("generation", context_generation)
        if isinstance(data["context"], dict) and (
            "generation" in data or "generation" in data["context"]
        ):
            data["context"]["generation"] = generation
        workflow_source = _load_oci_identity(data)
        trigger: CheckpointTrigger
        match data.get("trigger"):
            case "periodic":
                trigger = "periodic"
            case "continuation":
                trigger = "continuation"
            case _:
                # Legacy records may have no trigger or a trigger from a newer release.
                trigger = "failure"

        return CheckpointData(
            version=data["version"],
            working_dir_base=base,
            workflow_path=data["workflow_path"] if workflow_source is None else "",
            workflow_hash=data["workflow_hash"],
            created_at=data["created_at"],
            failure=data["failure"],
            inputs=data.get("inputs", {}),
            current_agent=data["current_agent"],
            context=data["context"],
            limits=data["limits"],
            copilot_session_ids=data.get("copilot_session_ids", {}),
            # Backward compatible: pre-cwd checkpoints have no such key and
            # load with an empty mapping (legacy resume-by-id behavior).
            copilot_session_cwds=data.get("copilot_session_cwds", {}),
            provider_resume_sessions=_load_provider_resume_sessions(data, checkpoint_path),
            file_path=checkpoint_path,
            instructions_preamble=data.get("instructions_preamble"),
            run_id=data.get("run_id", "") or "",
            event_log_path=data.get("event_log_path", "") or "",
            service_metadata=service_metadata_snapshot(data.get("service_metadata")),
            trigger=trigger,
            workspace=data.get("workspace"),
            resume_contract=data.get("resume_contract"),
            interrupted_step=data.get("interrupted_step"),
            generation=generation,
            accounting=data.get("accounting"),
            workflow_source=workflow_source,
            active_gate=data.get("active_gate"),
        )

    @staticmethod
    def find_latest_checkpoint(workflow_path: Path, *, run_id: str | None = None) -> Path | None:
        """Find the most recent checkpoint for a workflow.

        Returns the checkpoint with the latest ``created_at`` timestamp
        (microsecond precision), consistent with :meth:`list_checkpoints` and
        rotation. Filename timestamps are only second-granular with a random
        tiebreaker, so with periodic checkpoints (which can write several per
        second) sorting by ``created_at`` avoids resuming from a stale
        same-second checkpoint and re-running already-completed steps. Legacy
        checkpoints participate in selection; callers must strictly load the
        selected path before executing it.

        Args:
            workflow_path: Path to the workflow YAML file.
            run_id: Restrict selection to this exact run, if supplied.

        Returns:
            Path to the most recent checkpoint, or ``None`` if none exist.
        """
        checkpoints = CheckpointManager.list_checkpoint_metadata(workflow_path, run_id=run_id)
        if not checkpoints:
            return None
        # list_checkpoints sorts by created_at descending (newest first).
        return checkpoints[0].file_path

    @staticmethod
    def list_checkpoints(
        workflow_path: Path | None = None, *, oci_ref: str | None = None
    ) -> list[CheckpointData]:
        """List current-format checkpoints using the maintenance filename scope.

        Args:
            workflow_path: If provided, restrict local files by workflow stem.

        Returns:
            List of ``CheckpointData`` sorted by ``created_at`` descending.
        """
        directory = CheckpointManager.get_checkpoints_dir()
        # Maintenance must also find canonical files whose stored path was redacted.
        files = directory.glob(f"{workflow_path.stem}-*.json" if workflow_path else "*.json")
        checkpoints = CheckpointManager._read_checkpoints(files, oci_ref=oci_ref)
        if workflow_path is not None:
            checkpoints = (cp for cp in checkpoints if cp.workflow_source is None)
        return sorted(checkpoints, key=lambda cp: cp.created_at, reverse=True)

    @staticmethod
    def list_checkpoint_metadata(
        workflow_path: Path | None = None, *, oci_ref: str | None = None, run_id: str | None = None
    ) -> list[CheckpointData]:
        """List v1 and v2 for display and selection only, not for execution."""
        files = CheckpointManager.get_checkpoints_dir().glob("*.json")
        checkpoints = CheckpointManager._read_checkpoints(files, oci_ref=oci_ref, include_v1=True)
        if run_id is not None:
            checkpoints = (cp for cp in checkpoints if cp.run_id and cp.run_id == run_id)
        if workflow_path is not None:
            workflow_identity = workflow_path.resolve()
            checkpoints = (
                cp
                for cp in checkpoints
                if cp.workflow_source is None
                and isinstance(cp.workflow_path, str)
                and Path(cp.workflow_path).is_absolute()
                and Path(os.path.normpath(cp.workflow_path)) == workflow_identity
            )
        return sorted(checkpoints, key=lambda cp: cp.created_at, reverse=True)

    @staticmethod
    def _read_checkpoints(
        files: Iterable[Path], *, oci_ref: str | None, include_v1: bool = False
    ) -> Iterator[CheckpointData]:
        for f in files:
            try:
                cp = CheckpointManager._read_checkpoint(f, include_v1=include_v1)
                if oci_ref is not None and (
                    cp.workflow_source is None
                    or oci_ref
                    not in (cp.workflow_source.authored_ref, cp.workflow_source.pinned_ref)
                ):
                    continue
                yield cp
            except CheckpointError:
                # Skip invalid checkpoint files
                logger.warning("Skipping invalid checkpoint file: %s", f)
                continue

    @staticmethod
    def cleanup(checkpoint_path: Path) -> None:
        """Delete a checkpoint file.

        Idempotent — a missing file is not an error (logged at debug, since
        callers such as resume + on-success cleanup legitimately race to
        delete the same file).

        Args:
            checkpoint_path: Path to the checkpoint file to delete.
        """
        try:
            checkpoint_path.unlink()
        except FileNotFoundError:
            logger.debug("Checkpoint file already deleted: %s", checkpoint_path)
        except OSError as e:
            logger.warning("Failed to delete checkpoint file %s: %s", checkpoint_path, e)

    @staticmethod
    def _periodic_checkpoints_for_run(
        workflow_path: Path, run_id: str, *, oci_pin: str | None = None
    ) -> list[CheckpointData]:
        """Return this run's periodic checkpoints, newest first.

        Filters by ``trigger == "periodic"`` and an exact ``run_id`` match so
        failure checkpoints and other runs' files are never included. An empty
        ``run_id`` matches only other empty-``run_id`` checkpoints.

        Args:
            workflow_path: Path to the workflow YAML file.
            run_id: Run identifier to scope to.

        Returns:
            Matching checkpoints sorted by ``created_at`` descending.
        """
        candidates = (
            CheckpointManager.list_checkpoints(oci_ref=oci_pin)
            if oci_pin is not None
            else CheckpointManager.list_checkpoints(workflow_path)
        )
        return [
            cp
            for cp in candidates
            if cp.trigger == "periodic"
            and cp.run_id == run_id
            and (cp.workflow_source is None or cp.workflow_source.pinned_ref == oci_pin)
        ]

    @staticmethod
    def _delete_periodic_checkpoints(
        workflow_path: Path, run_id: str, *, keep_last: int, action: str, oci_pin: str | None = None
    ) -> None:
        """Delete this run's periodic checkpoints beyond the newest *keep_last*.

        ``keep_last=0`` deletes them all. Only ``trigger == "periodic"``
        checkpoints with a matching ``run_id`` are touched; failure checkpoints
        and other runs' files are never deleted. Best-effort — never raises.

        Args:
            workflow_path: Path to the workflow YAML file.
            run_id: Run identifier to scope to.
            keep_last: Number of most-recent periodic checkpoints to retain.
            action: Label used in the failure log (``"rotation"`` / ``"cleanup"``).
        """
        try:
            candidates = CheckpointManager._periodic_checkpoints_for_run(
                workflow_path, run_id, oci_pin=oci_pin
            )
        except Exception as exc:
            logger.warning(
                "Failed to list checkpoints for %s (run_id=%s, workflow=%s) (%s: %s)",
                action,
                run_id,
                workflow_path,
                type(exc).__name__,
                exc,
            )
            logger.debug("Checkpoint listing traceback", exc_info=True)
            return
        # list_checkpoints sorts newest-first, so anything past keep_last is old.
        for cp in candidates[keep_last:]:
            CheckpointManager.cleanup(cp.file_path)

    @staticmethod
    def rotate_periodic_checkpoints(
        workflow_path: Path, run_id: str, keep_last: int, *, oci_pin: str | None = None
    ) -> None:
        """Delete old periodic checkpoints for a run, keeping the newest *keep_last*.

        Only checkpoints with ``trigger == "periodic"`` and a matching
        ``run_id`` are considered. Failure checkpoints and checkpoints from
        other runs are never touched. Best-effort — never raises.

        Args:
            workflow_path: Path to the workflow YAML file.
            run_id: Run identifier to scope rotation to.
            keep_last: Number of most-recent periodic checkpoints to retain.
        """
        # Guard against keep_last < 1 producing a negative slice (``candidates[-n:]``),
        # which would wrongly RETAIN the newest n instead of deleting the old.
        if keep_last < 1:
            return
        CheckpointManager._delete_periodic_checkpoints(
            workflow_path, run_id, keep_last=keep_last, action="rotation", oci_pin=oci_pin
        )

    @staticmethod
    def cleanup_periodic_for_run(
        workflow_path: Path, run_id: str, *, oci_pin: str | None = None
    ) -> None:
        """Delete all periodic checkpoints for a terminated run.

        Called once a run reaches a terminal, non-resumable outcome (clean
        completion or explicit failed terminate) — periodic checkpoints are
        stale recovery points at that point. Failure checkpoints and other
        runs' files are never touched. Best-effort — never raises.

        Args:
            workflow_path: Path to the workflow YAML file.
            run_id: Run identifier to scope cleanup to.
        """
        CheckpointManager._delete_periodic_checkpoints(
            workflow_path, run_id, keep_last=0, action="cleanup", oci_pin=oci_pin
        )

    @staticmethod
    def _checkpoints_for_run(
        workflow_path: Path, run_id: str, triggers: frozenset[str], *, oci_pin: str | None = None
    ) -> list[CheckpointData]:
        """Return this run's checkpoints with one of *triggers*, newest first.

        Requires a non-empty ``run_id``: an empty id cannot prove ownership, so
        nothing is returned rather than risk touching another run's files.
        """
        if not run_id:
            return []
        candidates = (
            CheckpointManager.list_checkpoints(oci_ref=oci_pin)
            if oci_pin is not None
            else CheckpointManager.list_checkpoints(workflow_path)
        )
        return [
            cp
            for cp in candidates
            if cp.trigger in triggers
            and cp.run_id == run_id
            and (cp.workflow_source is None or cp.workflow_source.pinned_ref == oci_pin)
        ]

    @staticmethod
    def retain_latest_continuation(
        workflow_path: Path, run_id: str, keep: Path, *, oci_pin: str | None = None
    ) -> None:
        """Delete this run's older continuation checkpoints, keeping *keep*.

        Only ``trigger == "continuation"`` checkpoints with this exact,
        non-empty ``run_id`` are touched; failure and periodic checkpoints and
        other runs' files never are. Best-effort — never raises.

        Args:
            workflow_path: Path to the workflow YAML file.
            run_id: Run identifier to scope to.
            keep: The continuation checkpoint just written.
            oci_pin: Exact manifest pin for an OCI workflow.
        """
        try:
            candidates = CheckpointManager._checkpoints_for_run(
                workflow_path, run_id, frozenset({"continuation"}), oci_pin=oci_pin
            )
        except Exception as exc:
            logger.warning(
                "Failed to list continuation checkpoints for run %s (%s: %s)",
                run_id,
                type(exc).__name__,
                exc,
            )
            return
        for cp in candidates:
            if cp.file_path != keep:
                CheckpointManager.cleanup(cp.file_path)

    @staticmethod
    def cleanup_recovery_for_run(
        workflow_path: Path, run_id: str, *, oci_pin: str | None = None
    ) -> None:
        """Delete this run's continuation and periodic checkpoints at a terminal end.

        Failure checkpoints are never touched (they are not rotated or removed
        here), nor are other runs' files. Best-effort — never raises.

        Args:
            workflow_path: Path to the workflow YAML file.
            run_id: Run identifier to scope cleanup to.
            oci_pin: Exact manifest pin for an OCI workflow.
        """
        try:
            candidates = CheckpointManager._checkpoints_for_run(
                workflow_path, run_id, frozenset({"continuation", "periodic"}), oci_pin=oci_pin
            )
        except Exception as exc:
            logger.warning(
                "Failed to list recovery checkpoints for run %s (%s: %s)",
                run_id,
                type(exc).__name__,
                exc,
            )
            return
        for cp in candidates:
            CheckpointManager.cleanup(cp.file_path)
