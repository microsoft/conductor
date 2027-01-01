"""Tests for checkpoint payload secret redaction (secrets-contract, sinks I).

Covers ``CheckpointManager.save_checkpoint(..., redactor=...)``: registered
secret values must be scrubbed from the persisted checkpoint file while the
live ``WorkflowContext`` and the caller's ``inputs`` mapping keep the original
values, and a ``None``/inactive redactor must preserve byte-for-byte the
pre-change output.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from conductor.engine.checkpoint import CheckpointManager
from conductor.engine.context import WorkflowContext
from conductor.engine.limits import LimitEnforcer
from conductor.exceptions import CheckpointError
from conductor.execution.kubernetes_workspace import reservation_name
from conductor.redaction import REDACTED_MARKER, RunRedactor


def test_oci_periodic_trigger_redaction_refuses_save_and_keeps_predecessor(tmp_path: Path) -> None:
    # Requirement: a scrubbed OCI trigger cannot create a misclassified recovery point.
    from conductor.bundle.oci_source import OciWorkflowIdentity

    entry = _write_workflow(tmp_path)
    identity = OciWorkflowIdentity(
        "oci://registry.example/repo:live",
        "oci://registry.example/repo@sha256:" + "a" * 64,
        "sha256:" + "b" * 64,
        "tree/main/start.yaml",
    )
    contract = {
        "workflow_digest": CheckpointManager.compute_workflow_hash(entry),
        "bundle_digest": identity.bundle_digest,
        "manifest_digest": "manifest",
        "environment_digest": "environment",
        "environment_name": "local/default",
        "environment_source": "builtin",
        "environment_path": None,
        "provider_override": None,
    }
    redactor = RunRedactor()

    def save() -> Path | None:
        return CheckpointManager.save_checkpoint(
            entry,
            _make_context(),
            _make_limits(),
            "step",
            None,
            {},
            trigger="periodic",
            workflow_source=identity,
            resume_contract=contract,
            redactor=redactor,
        )

    predecessor = save()
    assert predecessor is not None
    redactor.register(["periodic"])

    assert save() is None
    assert set(predecessor.parent.iterdir()) == {predecessor}
    assert CheckpointManager.load_checkpoint(predecessor).trigger == "periodic"


# ---------------------------------------------------------------------------
# Helpers (mirroring tests/test_engine/test_checkpoint.py conventions)
# ---------------------------------------------------------------------------


def _make_context(
    inputs: dict[str, Any] | None = None,
    agents: dict[str, dict[str, Any]] | None = None,
) -> WorkflowContext:
    """Build a WorkflowContext with optional inputs and agent outputs."""
    ctx = WorkflowContext()
    if inputs:
        ctx.set_workflow_inputs(inputs)
    if agents:
        for name, output in agents.items():
            ctx.store(name, output)
    return ctx


def _make_limits(
    iterations: int = 0,
    max_iter: int = 10,
    history: list[str] | None = None,
) -> LimitEnforcer:
    """Build a LimitEnforcer with iteration state."""
    enforcer = LimitEnforcer(max_iterations=max_iter, timeout_seconds=300)
    enforcer.start()
    enforcer.current_iteration = iterations
    enforcer.execution_history = list(history or [])
    return enforcer


def _write_workflow(tmp_path: Path, content: str = "name: test-workflow\n") -> Path:
    """Write a dummy workflow YAML and return its path."""
    wf = tmp_path / "workflow.yaml"
    wf.write_text(content)
    return wf


def _save(tmp_path: Path, *, redactor: RunRedactor | None = None, **overrides: Any) -> Path:
    """Save a checkpoint into *tmp_path* with sensible defaults plus overrides."""
    wf = overrides.pop("workflow_path", _write_workflow(tmp_path))
    ctx = overrides.pop("context", _make_context({"q": "hi"}, {"agent_a": {"answer": "yes"}}))
    limits = overrides.pop("limits", _make_limits(1, 10, ["agent_a"]))
    error = overrides.pop("error", RuntimeError("boom"))
    inputs = overrides.pop("inputs", {"q": "hi"})
    system_metadata = overrides.pop("system_metadata", None)
    instructions_preamble = overrides.pop("instructions_preamble", None)

    with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
        path = CheckpointManager.save_checkpoint(
            wf,
            ctx,
            limits,
            overrides.pop("current_agent", "agent_b"),
            error,
            inputs,
            system_metadata=system_metadata,
            instructions_preamble=instructions_preamble,
            redactor=redactor,
            **overrides,
        )
    assert path is not None
    return path


# ---------------------------------------------------------------------------
# save_checkpoint redaction tests
# ---------------------------------------------------------------------------


class TestSaveCheckpointRedaction:
    """Requirement: registered secrets are scrubbed from the checkpoint file
    only — the live engine context and caller inputs keep the raw values."""

    def test_context_output_secret_scrubbed_in_file_but_live_context_keeps_value(
        self, tmp_path: Path
    ) -> None:
        # Requirement: a registered value inside a context agent output appears
        # as the marker in the file while the live WorkflowContext still holds it.
        secret = "ctx-secret-token"
        ctx = _make_context(
            {"question": "plain"},
            {"agent_a": {"answer": f"the answer uses {secret}"}},
        )
        redactor = RunRedactor()
        redactor.register([secret])

        path = _save(tmp_path, context=ctx, redactor=redactor)

        raw = path.read_text()
        assert secret not in raw
        assert REDACTED_MARKER in raw
        # Live context is not mutated: the raw value is still there.
        assert ctx.agent_outputs["agent_a"]["answer"] == f"the answer uses {secret}"

        data = json.loads(raw)
        assert data["context"]["agent_outputs"]["agent_a"]["answer"] == (
            f"the answer uses {REDACTED_MARKER}"
        )

    def test_inputs_secret_scrubbed_in_file_but_live_inputs_kept(self, tmp_path: Path) -> None:
        # Requirement: a registered value inside the top-level inputs payload is
        # scrubbed in the file while the caller's inputs dict keeps the raw value.
        secret = "input-secret-token"
        inputs = {"api_key": secret, "question": "plain"}
        redactor = RunRedactor()
        redactor.register([secret])

        path = _save(tmp_path, inputs=inputs, redactor=redactor)

        raw = path.read_text()
        assert secret not in raw
        assert json.loads(raw)["inputs"]["api_key"] == REDACTED_MARKER
        # The caller's mapping is not mutated.
        assert inputs["api_key"] == secret

    def test_failure_message_secret_scrubbed(self, tmp_path: Path) -> None:
        # Requirement: a registered value inside failure.message is scrubbed in
        # the file while the exception object itself is untouched.
        secret = "failure-secret-token"
        error = RuntimeError(f"provider exploded with {secret}")
        redactor = RunRedactor()
        redactor.register([secret])

        path = _save(tmp_path, error=error, redactor=redactor)

        data = json.loads(path.read_text())
        assert data["failure"]["message"] == f"provider exploded with {REDACTED_MARKER}"
        assert str(error) == f"provider exploded with {secret}"

    def test_system_metadata_and_instructions_preamble_scrubbed(self, tmp_path: Path) -> None:
        # Requirement: secrets inside system metadata and the instructions
        # preamble are scrubbed from the persisted payload.
        secret = "preamble-secret-token"
        redactor = RunRedactor()
        redactor.register([secret])

        path = _save(
            tmp_path,
            system_metadata={"env_note": f"token was {secret}"},
            instructions_preamble=f"# Workspace rules\nUse {secret} carefully.\n",
            redactor=redactor,
        )

        data = json.loads(path.read_text())
        assert data["system"]["env_note"] == f"token was {REDACTED_MARKER}"
        assert data["instructions_preamble"] == (
            f"# Workspace rules\nUse {REDACTED_MARKER} carefully.\n"
        )

    def test_scrubbed_checkpoint_still_loads(self, tmp_path: Path) -> None:
        # Requirement: a redacted checkpoint remains a valid checkpoint the
        # loader accepts (key set unchanged — only string values replaced).
        secret = "loadable-secret-token"
        redactor = RunRedactor()
        redactor.register([secret])

        path = _save(
            tmp_path,
            context=_make_context({"api_key": secret}, {"agent_a": {"answer": secret}}),
            inputs={"api_key": secret},
            error=RuntimeError(f"boom {secret}"),
            redactor=redactor,
        )

        loaded = CheckpointManager.load_checkpoint(path)
        assert loaded.inputs["api_key"] == REDACTED_MARKER
        assert loaded.context["agent_outputs"]["agent_a"]["answer"] == REDACTED_MARKER
        assert loaded.failure["message"] == f"boom {REDACTED_MARKER}"

    def test_inactive_redactor_output_byte_identical_to_no_redactor(self, tmp_path: Path) -> None:
        # Requirement: with no secrets registered the redactor performs zero
        # work — the file is byte-identical to a save without any redactor.
        secret = "idle-secret-token"
        payload = {
            "context": _make_context({"api_key": secret}, {"agent_a": {"answer": secret}}),
            "inputs": {"api_key": secret},
            "error": RuntimeError(f"boom {secret}"),
            "system_metadata": {"note": f"uses {secret}"},
            "instructions_preamble": f"preamble {secret}",
        }

        # Pin every entropy/timestamp source so two saves are byte-comparable.
        # The two saves must still land in distinct files: on Windows rename()
        # does not overwrite an existing destination, so reusing one filename
        # would make the second save fail-open to None. The filename suffix is
        # not part of the serialized payload, so byte parity is unaffected.
        fixed_now = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

        class _FixedDatetime(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return fixed_now

        with (
            patch("secrets.token_hex", side_effect=["aabbccdd", "eeff0011"]),
            patch("time.strftime", return_value="20260101-000000"),
            patch("conductor.engine.checkpoint.datetime", _FixedDatetime),
        ):
            path_none = _save(tmp_path, redactor=None, **payload)
            bytes_none = path_none.read_bytes()

            inactive = RunRedactor()
            path_inactive = _save(tmp_path, redactor=inactive, **payload)
            bytes_inactive = path_inactive.read_bytes()

        assert bytes_none == bytes_inactive
        # And the raw secret is present: no scrubbing happened at all.
        assert secret.encode() in bytes_none

    def test_secret_named_workflow_preserves_protocol_keys_and_path(self, tmp_path: Path) -> None:
        # Requirement (review b5): a registered secret equal to "workflow"
        # must not rename protocol keys — scrubbing ``workflow_path`` would
        # make the checkpoint unloadable while the save still reported
        # success. Keys survive verbatim; the path value (which does not
        # contain the secret) survives; a value equal to the secret is
        # scrubbed.
        secret = "workflow"
        # The workflow file lives outside tmp_path (whose pytest-generated
        # directory name contains the secret) so the path VALUE itself stays
        # secret-free and the field can be asserted verbatim.
        wf = tmp_path.parent / "app-run" / "app.yaml"
        wf.parent.mkdir(exist_ok=True)
        wf.write_text("name: app\n", encoding="utf-8")
        ctx = _make_context({"q": "hi"}, {"agent_a": {"answer": "yes"}})
        redactor = RunRedactor()
        redactor.register([secret, "working_dir_base"])
        # Requirement: a secret equal to the base key cannot rename it or trim its value.
        base = wf.parent / "literal space "

        path = _save(
            tmp_path,
            workflow_path=wf,
            context=ctx,
            inputs={"q": "hi"},
            error=RuntimeError("boom"),
            redactor=redactor,
            working_dir_base=base,
        )

        data = json.loads(path.read_text())
        assert "workflow_path" in data
        assert data["workflow_path"] == str(wf.resolve())
        assert "agent_outputs" in data["context"]
        loaded = CheckpointManager.load_checkpoint(path)
        assert loaded.working_dir_base == str(base)
        assert loaded.workflow_path == str(wf.resolve())
        assert loaded.context["agent_outputs"]["agent_a"]["answer"] == "yes"

    def test_secret_named_iteration_preserves_counters_and_limits(self, tmp_path: Path) -> None:
        # Requirement (review b5): a registered secret equal to "iteration"
        # must not rename the iteration-related keys — the deserializer would
        # otherwise silently reset restored counters and limits to defaults.
        # Keys survive; counter values survive; a string value CONTAINING the
        # secret is scrubbed; restore keeps the counters.
        secret = "iteration"
        ctx = _make_context({"q": "hi"}, {"agent_a": {"answer": f"ran at {secret} 3"}})
        ctx.current_iteration = 4
        limits = _make_limits(4, 25, ["agent_a"])
        redactor = RunRedactor()
        redactor.register([secret])

        path = _save(tmp_path, context=ctx, limits=limits, redactor=redactor)

        data = json.loads(path.read_text())
        assert data["failure"]["iteration"] == 4
        assert data["limits"]["current_iteration"] == 4
        assert data["limits"]["max_iterations"] == 25
        assert data["context"]["current_iteration"] == 4
        assert data["context"]["agent_outputs"]["agent_a"]["answer"] == (
            f"ran at {REDACTED_MARKER} 3"
        )

        loaded = CheckpointManager.load_checkpoint(path)
        restored_ctx = WorkflowContext.from_dict(loaded.context)
        assert restored_ctx.current_iteration == 4
        restored_limits = LimitEnforcer.from_dict(
            loaded.limits,
            timeout_seconds=300,
            budget_usd=None,
            budget_mode="audit",
        )
        assert restored_limits.current_iteration == 4
        assert restored_limits.max_iterations == 25

    def test_execution_manifest_structure_survives_secret_named_like_its_keys(
        self, tmp_path: Path
    ) -> None:
        # Requirement (review b5, oracle round): inside
        # ``system.execution_manifest`` the ENTIRE key set is the fixed
        # ResolvedRunManifest schema — including the dynamic profile identity
        # keys (executable step names) and the secret audit rows. A
        # registered secret equal to one of those key names (``profile``,
        # ``environment``, ``ref``, ``scope``) or to a step name must not
        # rename any key: the persisted audit manifest must stay
        # structurally valid and re-parse.
        from conductor.config.environment import (
            EnvironmentDocument,
            ProfileDefinition,
            ResolvedEnvironment,
            SecretBinding,
            SecretBindingSource,
        )
        from conductor.config.schema import (
            RouteDef,
            ScriptStepDef,
            SecretDelivery,
            StepExecutionConfig,
            StepSecretRef,
            WorkflowConfig,
            WorkflowDef,
        )
        from conductor.engine.run_manifest import ResolvedRunManifest, compile_run_manifest

        environment = ResolvedEnvironment(
            document=EnvironmentDocument(
                default="default",
                profiles={"default": ProfileDefinition(backend="local")},
                secrets={"alpha": SecretBinding(source=SecretBindingSource(env="SRC_ALPHA"))},
            ),
            name="test-env",
            source="path",
            path=None,
            digest="sha256:test",
        )
        config = WorkflowConfig(
            workflow=WorkflowDef(name="audit-manifest", entry_point="worker"),
            agents=[
                ScriptStepDef(
                    name="worker",
                    command="echo",
                    execution=StepExecutionConfig(
                        secrets=[
                            StepSecretRef(
                                ref="alpha",
                                scope="script",
                                delivery=SecretDelivery(env="TOKEN"),
                            )
                        ]
                    ),
                    routes=[RouteDef(to="$end")],
                )
            ],
        )
        manifest = compile_run_manifest(config, workflow_path=None, environment=environment)
        redactor = RunRedactor()
        redactor.register(["profile", "environment", "ref", "scope", "worker"])

        path = _save(
            tmp_path,
            system_metadata={"execution_manifest": manifest.model_dump(mode="json")},
            redactor=redactor,
        )

        data = json.loads(path.read_text())
        parsed = ResolvedRunManifest.model_validate(data["system"]["execution_manifest"])
        # Dynamic profile identity key (the step name) survived.
        assert "worker" in parsed.profiles
        assert parsed.profiles["worker"].profile == "default"
        # The secret audit row kept its fixed key names.
        (use,) = parsed.secrets
        assert use.ref == "alpha"
        assert use.scope == "script"
        assert use.delivery_kind == "env"
        assert use.delivery_name == "TOKEN"
        # The environment block kept its key names.
        assert parsed.environment.name == "test-env"

    def test_none_redactor_leaves_raw_secret_in_file(self, tmp_path: Path) -> None:
        # Requirement: the default (redactor=None) keeps the pre-change behavior —
        # registered-or-not, nothing is scrubbed without an attached redactor.
        secret = "raw-secret-token"
        path = _save(
            tmp_path,
            context=_make_context({"api_key": secret}),
            redactor=None,
        )
        data = json.loads(path.read_text())
        assert data["context"]["workflow_inputs"]["api_key"] == secret


class TestLifecycleProtocolKeysRedaction:
    @pytest.mark.parametrize("field", ["run_id", "target", "reservation", "uid", "history"])
    def test_kubernetes_control_redaction_keeps_previous_checkpoint(
        self, tmp_path: Path, field: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Requirement: never publish a masked reservation, owner identity or execution history.
        run_id = "Root-X"
        target = "sha256:" + "b" * 64
        name = reservation_name(run_id)
        uid = "volume-uid"
        workspace = {
            "policy": "durable",
            "kubernetes_target": target,
            "kubernetes_reservation": name,
            "identities": {
                "kubernetes": {
                    "backend": "kubernetes",
                    "lease_id": run_id,
                    "incarnation": "original",
                    "location": json.dumps({"uid": uid}),
                }
            },
            "executed_backends": ["kubernetes"],
        }
        if field == "run_id":
            workspace.update(identities={}, executed_backends=[])
        redactor = RunRedactor()
        entry = _write_workflow(tmp_path)

        def save() -> Path | None:
            return CheckpointManager.save_checkpoint(
                entry,
                _make_context(),
                _make_limits(),
                "step",
                None,
                {},
                run_id=run_id,
                workspace=workspace,
                resume_contract={
                    "workflow_digest": "source",
                    "environment_digest": "env",
                    "environment_name": "dev",
                    "manifest_digest": "manifest",
                },
                trigger="periodic",
                redactor=redactor,
            )

        previous = save()
        assert previous is not None
        before = previous.read_bytes()
        values = {
            "run_id": run_id,
            "target": target,
            "reservation": name,
            "uid": uid,
            "history": "kubernetes",
        }
        redactor.register([values[field]])
        assert save() is None
        assert "redaction" in caplog.text
        assert list(previous.parent.iterdir()) == [previous]
        assert previous.read_bytes() == before
        assert CheckpointManager.load_checkpoint(previous).workspace == workspace

    @pytest.mark.parametrize(
        ("key", "invalid"),
        [
            ("kubernetes_target", "sha256:" + "a" * 63),
            ("kubernetes_target", 7),
            ("kubernetes_reservation", None),
            ("kubernetes_create_unconfirmed", 1),
            ("kubernetes_create_unconfirmed", "false"),
        ],
    )
    def test_kubernetes_malformed_control_rejected(
        self, tmp_path: Path, key: str, invalid: str | int | None
    ) -> None:
        # Requirement: malformed optional controls must not be interpreted as absent or false.
        path = _save(tmp_path, workspace={key: invalid})
        with pytest.raises(CheckpointError, match=key):
            CheckpointManager.load_checkpoint(path)

    def test_lifecycle_key_names_survive_while_values_are_scrubbed(self, tmp_path: Path) -> None:
        # Requirement: lifecycle envelope keys survive secrets matching their names;
        # secret values in those blocks are scrubbed without changing digests.
        redactor = RunRedactor()
        redactor.register(["workspace", "resume_contract", "interrupted_step"])
        wf = _write_workflow(tmp_path)
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
            path = CheckpointManager.save_checkpoint(
                wf,
                _make_context(),
                _make_limits(),
                "build",
                RuntimeError("stopped"),
                {},
                workspace={
                    "policy": "ephemeral",
                    "identities": {},
                    "executed_backends": [],
                    "note": "workspace",
                },
                resume_contract={
                    "workflow_digest": "sha256:abc",
                    "environment_name": "dev",
                    "environment_digest": "sha256:def",
                    "manifest_digest": "sha256:ghi",
                    "bundle_digest": None,
                    "note": "resume_contract",
                },
                interrupted_step={
                    "name": "build",
                    "status": "unknown",
                    "attempt_id": "one",
                    "note": "interrupted_step",
                },
                redactor=redactor,
            )
        assert path is not None
        data = json.loads(path.read_text())
        for key in ("workspace", "resume_contract", "interrupted_step"):
            assert data[key]["note"] == REDACTED_MARKER
        assert data["resume_contract"]["workflow_digest"] == "sha256:abc"
        assert data["resume_contract"]["manifest_digest"] == "sha256:ghi"
        loaded = CheckpointManager.load_checkpoint(path)
        assert loaded.interrupted_step is not None
        assert loaded.interrupted_step["status"] == "unknown"

    def test_digest_valued_secret_scrubs_values_but_preserves_lifecycle_keys(
        self, tmp_path: Path
    ) -> None:
        # Requirement: digest-valued secrets scrub values, not lifecycle keys.
        secret = "sha256:abc123secret"
        redactor = RunRedactor()
        redactor.register([secret])
        wf = _write_workflow(tmp_path)
        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
            path = CheckpointManager.save_checkpoint(
                wf,
                _make_context({"digest": secret}),
                _make_limits(),
                "build",
                RuntimeError("stopped"),
                {"digest": secret},
                workspace={
                    "policy": "durable",
                    "identities": {
                        "docker": {
                            "backend": "docker",
                            "lease_id": "run",
                            "incarnation": secret,
                        }
                    },
                    "executed_backends": [],
                },
                resume_contract={
                    "workflow_digest": secret,
                    "environment_name": "dev",
                    "environment_digest": "sha256:environment",
                    "manifest_digest": "sha256:manifest",
                    "bundle_digest": None,
                },
                interrupted_step={"name": "build", "status": "unknown", "attempt_id": secret},
                redactor=redactor,
            )
        assert path is not None
        data = json.loads(path.read_text())
        assert {"workspace", "resume_contract", "interrupted_step"} <= data.keys()
        assert data["resume_contract"]["workflow_digest"] == REDACTED_MARKER
        assert data["workspace"]["identities"]["docker"]["incarnation"] == REDACTED_MARKER
        assert data["interrupted_step"]["attempt_id"] == REDACTED_MARKER
        assert data["context"]["workflow_inputs"]["digest"] == REDACTED_MARKER
        assert secret not in path.read_text()


class TestContinuationRedaction:
    """New continuation protocol keys survive key scrubbing (#669)."""

    def test_original_inputs_and_accounting_keys_preserved(self, tmp_path: Path) -> None:
        from conductor.engine.checkpoint import ACCOUNTING_VERSION
        from conductor.engine.usage import AgentUsage, UsageTracker

        redactor = RunRedactor()
        redactor.register(["generation", "accounting", "lifetime", "s3cr3t-value"])
        ctx = _make_context({"token": "s3cr3t-value"})
        ctx.set_original_inputs({"token": "s3cr3t-value"})
        ctx.generation = 2
        tracker = UsageTracker()
        tracker._agents.append(AgentUsage("agent_a", "m", 1, 1, 0, 0, None, 1.0))
        accounting = {
            "version": ACCOUNTING_VERSION,
            "usage": tracker.to_dict(),
            "limits": {"budget_last_emitted_usd": None},
        }
        limits = _make_limits()
        limits.lifetime_iterations = 4
        path = _save(
            tmp_path,
            redactor=redactor,
            context=ctx,
            limits=limits,
            generation=2,
            accounting=accounting,
        )
        raw = path.read_text()
        assert "s3cr3t-value" not in raw
        cp = CheckpointManager.load_checkpoint(path)
        assert cp.generation == 2
        assert cp.accounting is not None
        assert set(cp.accounting["usage"]["lifetime"]) == set(tracker.to_dict()["lifetime"])
        assert cp.original_inputs == {"token": REDACTED_MARKER}
        assert cp.limits["lifetime_iterations"] == 4
        # Live state is never mutated by the scrub.
        assert ctx.original_inputs == {"token": "s3cr3t-value"}


class TestActiveGateRedaction:
    """The timed-gate ``active_gate`` block (issue #700)."""

    @staticmethod
    def _state(feedback: str) -> dict[str, Any]:
        return {
            "activation_id": "abc123",
            "step_kind": "human_gate",
            "step_name": "review",
            "deadline": 1_700_000_300.0,
            "after_seconds": 300.0,
            "fallback_choose": "changes",
            "fallback_input": {"feedback": feedback},
            "selected": {
                "resolved_by": "web",
                "selected_value": "changes",
                "selected_label": "Request changes",
                "selected_input": {"feedback": feedback},
                "selected_target": None,
                "accepted_at": 1_700_000_100.0,
            },
        }

    def test_protocol_keys_survive_and_text_values_are_scrubbed(self, tmp_path: Path) -> None:
        secret = "hunter2-token"
        redactor = RunRedactor()
        # Secrets equal to protocol key names must not rename them.
        redactor.register(
            [secret, "active_gate", "deadline", "selected", "fallback_input", "step_name"]
        )

        path = _save(
            tmp_path,
            redactor=redactor,
            current_agent="review",
            active_gate=self._state(f"leaked {secret}"),
        )

        data = json.loads(path.read_text())
        gate = data["active_gate"]
        assert set(gate) == set(self._state("x"))
        assert gate["deadline"] == 1_700_000_300.0
        assert secret not in json.dumps(gate)
        assert gate["fallback_input"]["feedback"] != f"leaked {secret}"
        loaded = CheckpointManager.load_checkpoint(path)
        assert loaded.active_gate is not None
        assert loaded.active_gate["selected"]["selected_value"] == "changes"

    def test_inactive_redactor_keeps_values(self, tmp_path: Path) -> None:
        path = _save(tmp_path, current_agent="review", active_gate=self._state("fine"))

        loaded = CheckpointManager.load_checkpoint(path)

        assert loaded.active_gate == self._state("fine")


class TestHandledFailureRedaction:
    """The additive ``agent_errors`` block is scrubbed but stays loadable (issue #698)."""

    def test_handled_failure_message_is_scrubbed(self, tmp_path: Path) -> None:
        secret = "err-secret-token"
        ctx = _make_context({"q": "hi"})
        ctx.store_failure("agent_a", "provider_error", f"upstream echoed {secret}")
        redactor = RunRedactor()
        redactor.register([secret])

        path = _save(tmp_path, context=ctx, redactor=redactor)

        raw = path.read_text()
        assert secret not in raw
        data = json.loads(raw)
        assert data["context"]["agent_errors"]["agent_a"]["message"] == (
            f"upstream echoed {REDACTED_MARKER}"
        )
        assert ctx.agent_errors["agent_a"]["message"] == f"upstream echoed {secret}"

    def test_secret_named_like_block_keys_preserves_them(self, tmp_path: Path) -> None:
        # Secrets equal to the block's key names (or substrings of them) must
        # not rename protocol keys and make the checkpoint unloadable.
        wf = tmp_path.parent / "app-run" / "app.yaml"
        wf.parent.mkdir(exist_ok=True)
        wf.write_text("name: app\n", encoding="utf-8")
        ctx = _make_context({"q": "hi"})
        ctx.store_failure("agent_a", "timeout", "slow request")
        redactor = RunRedactor()
        redactor.register(["errors", "kind"])

        path = _save(tmp_path, workflow_path=wf, context=ctx, redactor=redactor)

        data = json.loads(path.read_text())
        assert data["context"]["agent_errors"]["agent_a"] == {
            "kind": "timeout",
            "message": "slow request",
        }
        loaded = CheckpointManager.load_checkpoint(path)
        restored = WorkflowContext.from_dict(loaded.context)
        assert restored.agent_errors == {"agent_a": {"kind": "timeout", "message": "slow request"}}

    def test_malformed_block_is_refused_on_load(self, tmp_path: Path) -> None:
        import pytest

        from conductor.exceptions import CheckpointError

        ctx = _make_context({"q": "hi"})
        ctx.store_failure("agent_a", "timeout", "slow")
        path = _save(tmp_path, context=ctx)
        data = json.loads(path.read_text())
        data["context"]["agent_errors"]["agent_a"]["kind"] = "bogus"
        path.write_text(json.dumps(data))
        with pytest.raises(CheckpointError, match="agent_errors"):
            CheckpointManager.load_checkpoint(path)

    @pytest.mark.parametrize(
        ("kind", "secret"),
        [("timeout", "timeout"), ("provider_error", "error")],
    )
    def test_kind_redaction_refuses_save_and_preserves_previous_checkpoint(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, kind: str, secret: str
    ) -> None:
        ctx = _make_context({"q": "hi"})
        ctx.store_failure("agent_a", kind, "upstream failure")
        previous = _save(tmp_path, context=ctx)
        previous_bytes = previous.read_bytes()
        checkpoint_files = set(tmp_path.glob("*.json"))
        redactor = RunRedactor()
        redactor.register([secret])

        with patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path):
            saved = CheckpointManager.save_checkpoint(
                tmp_path / "workflow.yaml",
                ctx,
                _make_limits(),
                "handler",
                None,
                {},
                redactor=redactor,
            )

        assert saved is None
        assert "Failed to save checkpoint" in caplog.text
        assert "agent_errors is malformed" in caplog.text
        assert set(tmp_path.glob("*.json")) == checkpoint_files
        assert not list(tmp_path.glob("*.tmp"))
        assert previous.read_bytes() == previous_bytes
        loaded = CheckpointManager.load_checkpoint(previous)
        restored = WorkflowContext.from_dict(loaded.context)
        assert restored.agent_errors["agent_a"]["kind"] == kind
        assert ctx.agent_errors["agent_a"]["kind"] == kind


class TestProviderResumeSessionsRedaction:
    """Structured provider resume records (#722)."""

    @staticmethod
    def _record(model: str = "gpt-5", session: str = "sid-1") -> dict[str, Any]:
        return {
            "provider": "copilot",
            "identity": {
                "workflow": "wf",
                "generation": 1,
                "step": "agent_b",
                "iteration": 1,
                "member": None,
                "item_key": None,
                "item_index": None,
                "phase": "primary",
            },
            "session": session,
            "settings": {
                "cwd": "/repo",
                "model": model,
                "reasoning_effort": None,
                "context_tier": None,
            },
        }

    def test_protocol_keys_survive_secrets_named_like_them(self, tmp_path: Path) -> None:
        redactor = RunRedactor()
        redactor.register(
            [
                "provider_resume_sessions",
                "provider",
                "identity",
                "session",
                "settings",
                "member",
                "item_key",
                "item_index",
                "phase",
                "reasoning_effort",
                "context_tier",
            ]
        )

        # The base is explicit: the ambient cwd may contain a registered word.
        path = _save(
            tmp_path,
            redactor=redactor,
            working_dir_base=tmp_path,
            provider_resume_sessions=[self._record()],
        )

        loaded = CheckpointManager.load_checkpoint(path)
        (record,) = loaded.provider_resume_sessions
        assert set(record) == set(self._record())
        assert set(record["identity"]) == set(self._record()["identity"])
        assert set(record["settings"]) == set(self._record()["settings"])

    @pytest.mark.parametrize("secret", ["gpt-5-secret", "sid-secret"])
    def test_scrubbed_values_never_authorize_reuse(self, tmp_path: Path, secret: str) -> None:
        from conductor.config.schema import AgentDef, WorkflowConfig, WorkflowDef
        from conductor.engine.workflow import WorkflowEngine

        redactor = RunRedactor()
        redactor.register([secret])
        record = self._record(model="gpt-5-secret", session="sid-secret")

        path = _save(tmp_path, redactor=redactor, provider_resume_sessions=[record])

        data = json.loads(path.read_text())
        assert secret not in json.dumps(data["provider_resume_sessions"])
        loaded = CheckpointManager.load_checkpoint(path)

        class _Provider:
            restored: list[Any] | None = None

            def restore_resume_records(self, records: Any) -> None:
                self.restored = list(records)

        provider = _Provider()
        config = WorkflowConfig(
            workflow=WorkflowDef(name="wf", entry_point="agent_b"),
            agents=[AgentDef(name="agent_b", prompt="p")],
        )
        engine = WorkflowEngine(config, provider, workflow_path=tmp_path / "wf.yaml")  # type: ignore[arg-type]
        engine.set_context(WorkflowContext.from_dict(loaded.context))
        engine._restore_resume_records(loaded, "agent_b")

        assert provider.restored == []
