"""Tests for the Fleet Manager's launch primitives (``conductor.fleet.launch``,
Fleet Manager E12).

Covers:

- ``resolve_workflow``: both file and registry-reference forms (E12-T1),
  including a nonexistent file and a broken registry reference surfacing a
  ``LaunchError`` rather than a raw exception.
- ``coerce_input_value`` / ``build_launch_inputs``: type coercion for all
  five ``InputDef`` types, required-field rejection, default pre-filling,
  and a bad value for each type surfacing a ``LaunchError`` rather than
  raising the underlying ``ValueError``/``json.JSONDecodeError``.
- ``launch_workflow``: builds the right ``launch_background()`` kwargs
  (never a subprocess argv -- E12-T2 explicitly forbids re-implementing
  detached spawning), and any failure from ``launch_background()`` --
  including the D2 run-record-poll timeout -- is wrapped in a
  ``LaunchError`` carrying a plain message, not a traceback.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from conductor.config.schema import InputDef
from conductor.fleet.launch import (
    LaunchError,
    ResolvedWorkflow,
    build_launch_inputs,
    coerce_input_value,
    launch_resume,
    launch_workflow,
    resolve_workflow,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_WORKFLOW_YAML = """\
workflow:
  name: test-workflow
  description: A minimal workflow for launch tests
  entry_point: helper
  input:
    question:
      type: string
      required: true
      description: The question to answer
    verbose:
      type: boolean
      required: false
      default: false
      description: Enable verbose output
    retries:
      type: number
      required: false
      default: 3

agents:
  - name: helper
    model: copilot
    prompt: Say hello
"""


@pytest.fixture()
def workflow_file(tmp_path: Path) -> Path:
    path = tmp_path / "workflow.yaml"
    path.write_text(_WORKFLOW_YAML)
    return path


def _registry_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "conductor_home"
    home.mkdir()
    monkeypatch.setenv("CONDUCTOR_HOME", str(home))
    return home


def _write_registry(tmp_path: Path) -> Path:
    from ruamel.yaml import YAML

    registry_dir = tmp_path / "registry"
    registry_dir.mkdir(parents=True, exist_ok=True)
    (registry_dir / "workflow.yaml").write_text(_WORKFLOW_YAML)

    yaml = YAML()
    index_data = {
        "workflows": {
            "test-workflow": {"description": "A test workflow", "path": "workflow.yaml"},
        }
    }
    with open(registry_dir / "index.yaml", "w") as f:
        yaml.dump(index_data, f)
    return registry_dir


def _configure_registry(registry_dir: Path, *, name: str = "my-reg") -> None:
    from conductor.registry.config import RegistryType, add_registry

    add_registry(name, str(registry_dir), registry_type=RegistryType.path, set_default=True)


# ---------------------------------------------------------------------------
# resolve_workflow (E12-T1)
# ---------------------------------------------------------------------------


class TestResolveWorkflowFile:
    def test_resolves_existing_file(self, workflow_file: Path) -> None:
        resolved = resolve_workflow(str(workflow_file))

        assert isinstance(resolved, ResolvedWorkflow)
        assert resolved.path == workflow_file
        assert resolved.name == "test-workflow"
        assert resolved.description == "A minimal workflow for launch tests"
        assert set(resolved.inputs) == {"question", "verbose", "retries"}
        assert resolved.inputs["question"].type == "string"
        assert resolved.inputs["question"].required is True
        assert resolved.inputs["verbose"].default is False

    def test_resolved_path_is_absolute(self, workflow_file: Path) -> None:
        """Issue #477: ``launch_background`` puts ``str(workflow_path)``
        straight into a detached child's argv, so a relative path would
        resolve against whatever cwd that child happens to inherit rather
        than the directory it was actually typed against."""
        resolved = resolve_workflow(str(workflow_file))

        assert resolved.path.is_absolute()

    def test_nonexistent_file_raises_launch_error(self, tmp_path: Path) -> None:
        missing = tmp_path / "does-not-exist.yaml"

        with pytest.raises(LaunchError, match="not found"):
            resolve_workflow(str(missing))

    def test_malformed_workflow_raises_launch_error(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.yaml"
        bad.write_text("not: [valid, workflow")

        with pytest.raises(LaunchError, match="Failed to parse"):
            resolve_workflow(str(bad))


class TestResolveWorkflowBaseDir:
    """``base_dir`` (issue #477): the Fleet Manager's launch directory a
    relative *file* reference resolves against, instead of the process cwd."""

    def test_relative_reference_resolves_against_base_dir(self, tmp_path: Path) -> None:
        base_dir = tmp_path / "project"
        base_dir.mkdir()
        (base_dir / "workflow.yaml").write_text(_WORKFLOW_YAML)

        resolved = resolve_workflow("workflow.yaml", base_dir=base_dir)

        assert resolved.path == Path(os.path.abspath(base_dir / "workflow.yaml"))
        assert resolved.path.is_absolute()
        assert resolved.name == "test-workflow"

    def test_relative_reference_with_base_dir_none_uses_process_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``base_dir=None`` preserves the prior behaviour: relative to the
        process's current working directory."""
        (tmp_path / "workflow.yaml").write_text(_WORKFLOW_YAML)
        monkeypatch.chdir(tmp_path)

        resolved = resolve_workflow("workflow.yaml")

        assert resolved.path == Path(os.path.abspath(tmp_path / "workflow.yaml"))
        assert resolved.path.is_absolute()

    def test_absolute_reference_ignores_base_dir(self, workflow_file: Path, tmp_path: Path) -> None:
        unrelated_base = tmp_path / "unrelated"
        unrelated_base.mkdir()

        resolved = resolve_workflow(str(workflow_file), base_dir=unrelated_base)

        assert resolved.path == workflow_file

    def test_relative_reference_missing_under_base_dir_raises_launch_error(
        self, tmp_path: Path
    ) -> None:
        base_dir = tmp_path / "project"
        base_dir.mkdir()

        with pytest.raises(LaunchError, match="not found"):
            resolve_workflow("does-not-exist.yaml", base_dir=base_dir)

    def test_absolute_missing_reference_with_base_dir_does_not_claim_it_was_resolved(
        self, tmp_path: Path
    ) -> None:
        """Recommendation 5 (issue #477 review): an absolute reference is
        never joined onto ``base_dir`` (``workflow_path.is_absolute()`` is
        ``True``), so the not-found error must not claim it was resolved
        against it."""
        base_dir = tmp_path / "project"
        base_dir.mkdir()
        missing_absolute = tmp_path / "nope" / "missing.yaml"

        with pytest.raises(LaunchError, match="not found") as exc_info:
            resolve_workflow(str(missing_absolute), base_dir=base_dir)

        assert str(base_dir) not in str(exc_info.value)

    def test_registry_reference_ignores_base_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _registry_env(tmp_path, monkeypatch)
        _configure_registry(_write_registry(tmp_path), name="my-reg")
        unrelated_base = tmp_path / "unrelated"
        unrelated_base.mkdir()

        resolved = resolve_workflow("test-workflow@my-reg", base_dir=unrelated_base)

        assert resolved.name == "test-workflow"


class TestResolveWorkflowRegistry:
    def test_resolves_registry_reference(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _registry_env(tmp_path, monkeypatch)
        _configure_registry(_write_registry(tmp_path), name="my-reg")

        resolved = resolve_workflow("test-workflow@my-reg")

        assert resolved.name == "test-workflow"
        assert resolved.path.name == "workflow.yaml"
        assert set(resolved.inputs) == {"question", "verbose", "retries"}

    def test_unknown_registry_raises_launch_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _registry_env(tmp_path, monkeypatch)

        with pytest.raises(LaunchError):
            resolve_workflow("some-workflow@no-such-registry")

    def test_unknown_workflow_in_registry_raises_launch_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _registry_env(tmp_path, monkeypatch)
        _configure_registry(_write_registry(tmp_path), name="my-reg")

        with pytest.raises(LaunchError):
            resolve_workflow("no-such-workflow@my-reg")


# ---------------------------------------------------------------------------
# coerce_input_value (E12-T3's type coercion requirement)
# ---------------------------------------------------------------------------


class TestCoerceInputValue:
    def test_string_passthrough(self) -> None:
        input_def = InputDef(type="string")
        assert coerce_input_value("hello", input_def) == "hello"

    @pytest.mark.parametrize("raw", ["true", "True", "1", "yes"])
    def test_boolean_true_variants(self, raw: str) -> None:
        input_def = InputDef(type="boolean")
        assert coerce_input_value(raw, input_def) is True

    @pytest.mark.parametrize("raw", ["false", "False", "0", "no"])
    def test_boolean_false_variants(self, raw: str) -> None:
        input_def = InputDef(type="boolean")
        assert coerce_input_value(raw, input_def) is False

    def test_boolean_invalid_raises_launch_error(self) -> None:
        input_def = InputDef(type="boolean")
        with pytest.raises(LaunchError, match="boolean"):
            coerce_input_value("maybe", input_def)

    def test_number_int(self) -> None:
        input_def = InputDef(type="number")
        assert coerce_input_value("42", input_def) == 42
        assert isinstance(coerce_input_value("42", input_def), int)

    def test_number_float(self) -> None:
        input_def = InputDef(type="number")
        assert coerce_input_value("3.14", input_def) == 3.14

    def test_number_invalid_raises_launch_error(self) -> None:
        input_def = InputDef(type="number")
        with pytest.raises(LaunchError, match="number"):
            coerce_input_value("not-a-number", input_def)

    def test_array_valid_json(self) -> None:
        input_def = InputDef(type="array")
        assert coerce_input_value("[1, 2, 3]", input_def) == [1, 2, 3]

    def test_array_invalid_json_raises_launch_error(self) -> None:
        input_def = InputDef(type="array")
        with pytest.raises(LaunchError, match="array"):
            coerce_input_value("not json", input_def)

    def test_array_wrong_json_shape_raises_launch_error(self) -> None:
        input_def = InputDef(type="array")
        with pytest.raises(LaunchError):
            coerce_input_value('{"a": 1}', input_def)

    def test_object_valid_json(self) -> None:
        input_def = InputDef(type="object")
        assert coerce_input_value('{"a": 1}', input_def) == {"a": 1}

    def test_object_wrong_json_shape_raises_launch_error(self) -> None:
        input_def = InputDef(type="object")
        with pytest.raises(LaunchError):
            coerce_input_value("[1, 2]", input_def)


# ---------------------------------------------------------------------------
# build_launch_inputs (required-field enforcement + defaults, E12-T3)
# ---------------------------------------------------------------------------


class TestBuildLaunchInputs:
    def test_coerces_all_provided_values(self) -> None:
        input_defs = {
            "question": InputDef(type="string", required=True),
            "verbose": InputDef(type="boolean", required=False, default=False),
        }
        raw_values = {"question": "What is Python?", "verbose": "true"}

        result = build_launch_inputs(raw_values, input_defs)

        assert result == {"question": "What is Python?", "verbose": True}

    def test_missing_required_field_raises_launch_error(self) -> None:
        input_defs = {"question": InputDef(type="string", required=True)}

        with pytest.raises(LaunchError, match="question"):
            build_launch_inputs({"question": ""}, input_defs)

    def test_missing_required_field_absent_key_raises_launch_error(self) -> None:
        input_defs = {"question": InputDef(type="string", required=True)}

        with pytest.raises(LaunchError, match="question"):
            build_launch_inputs({}, input_defs)

    def test_blank_optional_field_falls_back_to_default(self) -> None:
        input_defs = {"verbose": InputDef(type="boolean", required=False, default=True)}

        result = build_launch_inputs({"verbose": ""}, input_defs)

        assert result == {"verbose": True}

    def test_blank_optional_field_without_default_is_omitted(self) -> None:
        input_defs = {"note": InputDef(type="string", required=False)}

        result = build_launch_inputs({"note": ""}, input_defs)

        assert result == {}

    def test_bad_value_for_declared_type_raises_launch_error(self) -> None:
        input_defs = {"retries": InputDef(type="number", required=False, default=3)}

        with pytest.raises(LaunchError):
            build_launch_inputs({"retries": "not-a-number"}, input_defs)


# ---------------------------------------------------------------------------
# launch_workflow (E12-T2)
# ---------------------------------------------------------------------------


class TestLaunchWorkflow:
    def test_oci_launch_does_not_resolve_the_form_selector_again(self) -> None:
        # Requirement: the form's verified A supplies the background launch identity after B.
        from tests.oci_handoff_fixture import TAG, publish_artifact

        a = publish_artifact("form-a").select()
        with patch("conductor.bundle.oci_source.resolve_oci_source", return_value=a) as resolve:
            form = resolve_workflow(TAG)
            publish_artifact("moved-b", questions=False).select()
            with patch("conductor.cli.bg_runner.launch_background") as fork:
                launch_workflow(form.path, {}, form.inputs, oci_source=form.oci_source)
        assert form.name == "form-a"
        resolve.assert_called_once_with(TAG)
        assert fork.call_args.kwargs["oci_identity"] == a.identity

    def test_composed_oci_launch_publishes_only_the_form_pin(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Requirement: launching a resolved form binds its original pin after the tag moves.
        from hashlib import sha256

        from oras.provider import Registry
        from requests import Response

        from conductor.bundle.oci import parse_oci_reference
        from conductor.bundle.oci_receipts import read_ready, read_snapshot
        from conductor.bundle.oci_source import acquire_oci_composition, restore_oci_source
        from conductor.bundle.store import bundle_store_base
        from tests.oci_handoff_fixture import TAG
        from tests.test_bundle.test_oci_source import CompositionRegistry

        registry = CompositionRegistry()
        child = "oci://registry.example/fleet/child:Live"
        selected_child = registry.add(
            child, _WORKFLOW_YAML.replace("test-workflow", "selected-child")
        )
        selected_root = registry.add(
            TAG,
            "workflow: {name: form-a, entry_point: step}\n"
            f"agents: [{{name: step, type: workflow, workflow: '{child}'}}]\n",
            (child,),
        )
        manifests: list[str] = []

        def manifest(
            _: Registry, url: str, method: str, *, headers: dict[str, str], stream: bool
        ) -> Response:
            assert method == "GET" and stream
            host, path = url.removeprefix("https://").split("/v2/", 1)
            repo, selector = path.rsplit("/manifests/", 1)
            manifests.append(f"{repo}/manifests/{selector}")
            return registry.response(registry.manifests[f"{host}/{repo}", selector])

        monkeypatch.setattr("oras.auth.TokenAuth.load_configs", lambda *_: None)
        monkeypatch.setattr(
            "requests.sessions.Session.request", lambda *_a, **_kw: pytest.fail("HTTP")
        )
        monkeypatch.setattr(Registry, "do_request", manifest)
        monkeypatch.setattr(
            Registry,
            "get_blob",
            lambda _, _container, key, *, stream: registry.response(registry.blobs[key]),
        )

        form = resolve_workflow(TAG)
        assert form.name == "form-a"
        assert manifests == ["fleet/handoff/manifests/Live"]
        assert read_ready(selected_root) is None

        tag = parse_oci_reference(TAG)
        moved = registry.add(TAG, _WORKFLOW_YAML.replace("test-workflow", "moved-b"))
        moved_receipt, _ = acquire_oci_composition(tag, auth="token")
        assert moved_receipt.ref == str(moved)
        filename = sha256(str(tag).encode()).hexdigest() + ".json"
        records = [
            bundle_store_base() / directory / filename
            for directory in ("oci-receipts", "oci-ready")
        ]
        before = [path.read_bytes() for path in records]
        manifests.clear()

        with patch("conductor.cli.bg_runner.launch_background") as fork:
            launch_workflow(form.path, {}, form.inputs, oci_source=form.oci_source)
        assert manifests == ["fleet/child/manifests/Live"]
        assert [path.read_bytes() for path in records] == before
        identity = fork.call_args.kwargs["oci_identity"]
        assert (identity.authored_ref, identity.pinned_ref) == (TAG, str(selected_root))
        pin_ready = read_ready(selected_root)
        assert pin_ready is not None and pin_ready.snapshot_digest is not None
        assert identity.composition_digest == pin_ready.snapshot_digest
        snapshot = read_snapshot(pin_ready.snapshot_digest)
        assert snapshot.root == str(selected_root) and snapshot.resolutions == {
            child: str(selected_child)
        }
        assert restore_oci_source(identity).store_path / identity.entrypoint == form.path

    def test_calls_launch_background_with_coerced_inputs(self, workflow_file: Path) -> None:
        input_defs = {
            "question": InputDef(type="string", required=True),
            "verbose": InputDef(type="boolean", required=False, default=False),
        }
        raw_values = {"question": "What is Python?", "verbose": "true"}

        fake_result = object()
        with patch("conductor.cli.bg_runner.launch_background", return_value=fake_result) as fake:
            result = launch_workflow(workflow_file, raw_values, input_defs)

        assert result is fake_result
        fake.assert_called_once()
        _args, kwargs = fake.call_args
        assert kwargs["workflow_path"] == workflow_file
        assert kwargs["inputs"] == {"question": "What is Python?", "verbose": True}

    def test_never_spawns_a_subprocess_directly(self, workflow_file: Path) -> None:
        """E12-T2: launch_workflow must delegate to launch_background() --
        it must never construct or spawn its own ``conductor`` subprocess
        (which would duplicate cli/bg_runner.py's detached-spawn logic)."""
        input_defs: dict[str, InputDef] = {}
        with (
            patch("conductor.cli.bg_runner.launch_background") as fake_launch,
            patch("subprocess.Popen") as fake_popen,
        ):
            launch_workflow(workflow_file, {}, input_defs)

        fake_launch.assert_called_once()
        fake_popen.assert_not_called()

    def test_forwards_optional_kwargs(self, workflow_file: Path) -> None:
        input_defs: dict[str, InputDef] = {}
        with patch("conductor.cli.bg_runner.launch_background") as fake_launch:
            launch_workflow(
                workflow_file,
                {},
                input_defs,
                provider_override="claude",
                skip_gates=True,
                metadata={"source": "fleet-tui"},
            )

        _args, kwargs = fake_launch.call_args
        assert kwargs["provider_override"] == "claude"
        assert kwargs["skip_gates"] is True
        assert kwargs["metadata"] == {"source": "fleet-tui"}

    def test_forwards_cwd(self, workflow_file: Path, tmp_path: Path) -> None:
        """Issue #477: the Fleet Manager's launch directory reaches
        ``launch_background`` as ``cwd``."""
        launch_dir = tmp_path / "launch-dir"
        launch_dir.mkdir()
        with patch("conductor.cli.bg_runner.launch_background") as fake_launch:
            launch_workflow(workflow_file, {}, {}, cwd=launch_dir)

        _args, kwargs = fake_launch.call_args
        assert kwargs["cwd"] == launch_dir

    def test_cwd_defaults_to_none(self, workflow_file: Path) -> None:
        with patch("conductor.cli.bg_runner.launch_background") as fake_launch:
            launch_workflow(workflow_file, {}, {})

        _args, kwargs = fake_launch.call_args
        assert kwargs["cwd"] is None

    def test_required_field_rejected_before_launch_background_is_called(
        self, workflow_file: Path
    ) -> None:
        input_defs = {"question": InputDef(type="string", required=True)}
        with (
            patch("conductor.cli.bg_runner.launch_background") as fake_launch,
            pytest.raises(LaunchError, match="question"),
        ):
            launch_workflow(workflow_file, {}, input_defs)

        fake_launch.assert_not_called()

    def test_launch_background_failure_surfaces_as_launch_error(self, workflow_file: Path) -> None:
        """Any launch_background() failure -- a child dying early, the
        dashboard never starting, or (D2) the child never writing a
        matching run record within the timeout -- must surface as a
        LaunchError with the original message, not propagate the raw
        RuntimeError/traceback."""
        with (
            patch(
                "conductor.cli.bg_runner.launch_background",
                side_effect=RuntimeError(
                    "Background process did not report a run record within 15 seconds "
                    "(run_id=abc123). The background process was terminated."
                ),
            ),
            pytest.raises(LaunchError, match="run record within 15 seconds"),
        ):
            launch_workflow(workflow_file, {}, {})


# ---------------------------------------------------------------------------
# launch_resume (issue #460)
# ---------------------------------------------------------------------------


class TestLaunchResume:
    def test_calls_launch_background_resume_with_workflow_path_none(self, tmp_path: Path) -> None:
        checkpoint_path = tmp_path / "checkpoint.json"
        fake_result = object()
        with patch(
            "conductor.cli.bg_runner.launch_background_resume", return_value=fake_result
        ) as fake:
            result = launch_resume(checkpoint_path)

        assert result is fake_result
        fake.assert_called_once()
        _args, kwargs = fake.call_args
        assert kwargs["workflow_path"] is None
        assert kwargs["checkpoint_path"] == checkpoint_path

    def test_never_spawns_a_subprocess_directly(self, tmp_path: Path) -> None:
        """Mirrors ``TestLaunchWorkflow::test_never_spawns_a_subprocess_directly``
        -- ``launch_resume`` must delegate to ``launch_background_resume()``
        rather than construct its own detached ``conductor`` subprocess."""
        checkpoint_path = tmp_path / "checkpoint.json"
        with (
            patch("conductor.cli.bg_runner.launch_background_resume") as fake_launch,
            patch("subprocess.Popen") as fake_popen,
        ):
            launch_resume(checkpoint_path)

        fake_launch.assert_called_once()
        fake_popen.assert_not_called()

    def test_forwards_optional_kwargs(self, tmp_path: Path) -> None:
        checkpoint_path = tmp_path / "checkpoint.json"
        with patch("conductor.cli.bg_runner.launch_background_resume") as fake_launch:
            launch_resume(
                checkpoint_path,
                provider_override="claude",
                skip_gates=True,
                metadata={"source": "fleet-tui"},
            )

        _args, kwargs = fake_launch.call_args
        assert kwargs["provider_override"] == "claude"
        assert kwargs["skip_gates"] is True
        assert kwargs["metadata"] == {"source": "fleet-tui"}

    def test_forwards_cwd(self, tmp_path: Path) -> None:
        """Issue #477: the Fleet Manager's launch directory reaches
        ``launch_background_resume`` as ``cwd``."""
        checkpoint_path = tmp_path / "checkpoint.json"
        launch_dir = tmp_path / "launch-dir"
        launch_dir.mkdir()
        with patch("conductor.cli.bg_runner.launch_background_resume") as fake_launch:
            launch_resume(checkpoint_path, cwd=launch_dir)

        _args, kwargs = fake_launch.call_args
        assert kwargs["cwd"] == launch_dir

    def test_cwd_defaults_to_none(self, tmp_path: Path) -> None:
        checkpoint_path = tmp_path / "checkpoint.json"
        with patch("conductor.cli.bg_runner.launch_background_resume") as fake_launch:
            launch_resume(checkpoint_path)

        _args, kwargs = fake_launch.call_args
        assert kwargs["cwd"] is None

    def test_launch_background_resume_failure_surfaces_as_launch_error(
        self, tmp_path: Path
    ) -> None:
        checkpoint_path = tmp_path / "checkpoint.json"
        with (
            patch(
                "conductor.cli.bg_runner.launch_background_resume",
                side_effect=RuntimeError(
                    "Background process did not report a run record within 15 seconds "
                    "(run_id=abc123). The background process was terminated."
                ),
            ),
            pytest.raises(LaunchError, match="run record within 15 seconds"),
        ):
            launch_resume(checkpoint_path)


# ---------------------------------------------------------------------------
# Type-preserving transport across the launch_background CLI boundary
# ---------------------------------------------------------------------------
#
# ``build_launch_inputs`` coerces raw form strings to each InputDef's
# declared type, but that typed value must still survive the round trip
# through ``launch_background``'s ``--input`` CLI argument and back through
# the child's own ``cli/run.py::coerce_value`` parsing. A declared
# "string"-typed value like "true"/"42"/"null"/"[1]" must come back out as
# that same string, not be reinterpreted as bool/int/None/list.


class TestLaunchBoundaryTypePreservation:
    @pytest.mark.parametrize(
        "raw_value",
        ["true", "false", "42", "3.14", "null", "[1]", '{"a": 1}'],
    )
    def test_string_typed_value_round_trips_through_the_cli_boundary(self, raw_value: str) -> None:
        """A declared ``string`` input whose value happens to look like
        another type must still be a plain string after being serialized
        for ``launch_background``'s hidden, strictly-typed ``--input-json``
        flag and re-parsed by the child's ``coerce_typed_value`` -- not
        silently reinterpreted. (The public ``--input``/``coerce_value``
        heuristic is untouched and not part of this transport -- see
        ``test_cli/test_run.py::TestCoerceValue`` for its unchanged
        contract.)"""
        from conductor.cli.bg_runner import _serialize_input_value
        from conductor.cli.run import coerce_typed_value

        input_def = InputDef(type="string", required=True)
        coerced = coerce_input_value(raw_value, input_def)
        assert coerced == raw_value

        serialized = _serialize_input_value(coerced)
        round_tripped = coerce_typed_value(serialized)

        assert round_tripped == raw_value
        assert isinstance(round_tripped, str)

    @pytest.mark.parametrize(
        ("input_def", "raw_value", "expected"),
        [
            (InputDef(type="boolean", required=True), "true", True),
            (InputDef(type="number", required=True), "42", 42),
            (InputDef(type="number", required=True), "3.14", 3.14),
            (InputDef(type="array", required=True), "[1, 2]", [1, 2]),
            (InputDef(type="object", required=True), '{"a": 1}', {"a": 1}),
        ],
    )
    def test_non_string_typed_value_round_trips_through_the_cli_boundary(
        self, input_def: InputDef, raw_value: str, expected: object
    ) -> None:
        """Non-string declared types must also survive the boundary
        unchanged -- the fix must not regress the already-correct cases."""
        from conductor.cli.bg_runner import _serialize_input_value
        from conductor.cli.run import coerce_typed_value

        coerced = coerce_input_value(raw_value, input_def)
        serialized = _serialize_input_value(coerced)
        round_tripped = coerce_typed_value(serialized)

        assert round_tripped == expected
        assert type(round_tripped) is type(expected)
