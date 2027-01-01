"""Script paths for a second mounted bundle consumer, without a live runner."""

import json
from pathlib import Path

import pytest

from conductor.bundle.oci_source import OciWorkflowFiles
from conductor.config.loader import ConfigLoader, load_config
from conductor.engine.execution_resolution import ExecutionResolverSession
from conductor.engine.workflow import WorkflowEngine
from conductor.exceptions import ConfigurationError
from conductor.execution import BundleRef
from conductor.execution.docker import _map_working_dir
from tests.oci_handoff_fixture import publish_artifact, publish_composition
from tests.test_engine.test_bundle_prep import StubBackend, _register_worker


def _steps(cwd: str | None) -> str:
    directory = "" if cwd is None else f"  working_dir: {json.dumps(cwd)}\n"
    return (
        "- name: step\n  type: script\n  command: probe\n  execution: {profile: worker}\n"
        "  args: ['{{ workflow.file }}', '{{ workflow.dir }}', '/host/literal']\n"
        f"{directory}  routes: [{{to: '$end'}}]\n"
    )


def _flow(path: Path, cwd: str | None) -> None:
    path.write_text(
        "workflow: {name: leaf, entry_point: step}\nagents:\n" + _steps(cwd), encoding="utf-8"
    )


@pytest.mark.parametrize(
    ("cwd", "expected"),
    [(None, ""), (".", ""), ("{{ workflow.dir }}", "/nested"), (" generated ", "/ generated ")],
    ids=["default", "dot", "template", "generated"],
)
async def test_nested_source_keeps_run_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cwd: str | None, expected: str
) -> None:
    # Requirement: only explicit workflow.dir selects the child's own directory.
    backend = StubBackend("mounted")
    environment = _register_worker(monkeypatch, backend)
    root = tmp_path / "root.yaml"
    root.write_text(
        "workflow: {name: root, entry_point: child}\nagents:\n"
        "- {name: child, type: workflow, workflow: nested/child.yaml, routes: [{to: '$end'}]}\n",
        encoding="utf-8",
    )
    (tmp_path / "nested").mkdir()
    _flow(tmp_path / "nested/child.yaml", cwd)
    engine = WorkflowEngine(
        load_config(root), workflow_path=root, execution_environment=environment
    )

    await engine.run({})

    (spec,) = backend.run_calls
    assert spec.working_dir == "/workspace/main" + expected
    assert spec.args == (
        "/workspace/main/nested/child.yaml",
        "/workspace/main/nested",
        "/host/literal",
    )


@pytest.mark.parametrize("cwd", ["generated", "{{ workflow.dir }}"], ids=["base", "prefix"])
async def test_composed_source_uses_verified_projection(
    monkeypatch: pytest.MonkeyPatch, cwd: str
) -> None:
    # Requirement: a child OCI artifact shares the root cwd, not the root file identity.
    backend = StubBackend("mounted")
    environment = _register_worker(monkeypatch, backend)
    root, child = "oci://registry.example/root:v1", "oci://registry.example/child:v1"
    parent = publish_artifact(
        "root",
        authored_steps=(
            f"- {{name: step, type: workflow, workflow: '{child}', routes: [{{to: '$end'}}]}}\n"
        ),
        children=(child,),
    )
    leaf = publish_artifact("child", authored_steps=_steps(cwd))
    files = OciWorkflowFiles(publish_composition(root, {root: parent, child: leaf}))
    engine = WorkflowEngine(
        ConfigLoader(oci_files=files).load(files.entrypoint),
        workflow_path=files.entrypoint,
        oci_files=files,
        execution_environment=environment,
    )

    await engine.run({})

    (spec,) = backend.run_calls
    prefix = leaf.pulled.manifest_digest.removeprefix("sha256:")
    directory = f"/workspace/oci/{prefix}/main"
    assert spec.args == (f"{directory}/start.yaml", directory, "/host/literal")
    assert spec.working_dir == ("/workspace/main/generated" if cwd == "generated" else directory)


@pytest.mark.parametrize(
    "cwd",
    [
        "{{ '' }}",
        "a\0b",
        "D:dir",
        "//host/share",
        r"a/b\c",
        "/app",
        "/workspace-more",
        "../main",
        "/workspace/../workspace",
    ],
    ids=[
        "empty",
        "nul",
        "drive",
        "unc",
        "mixed",
        "absolute",
        "component",
        "relative-up",
        "absolute-up",
    ],
)
async def test_reject_unsafe_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cwd: str) -> None:
    # Requirement: reject ambiguous or escaping paths before dispatch, even on a round trip.
    backend = StubBackend("mounted")
    environment = _register_worker(monkeypatch, backend)
    root = tmp_path / "root.yaml"
    _flow(root, cwd)
    engine = WorkflowEngine(
        load_config(root), workflow_path=root, execution_environment=environment
    )

    with pytest.raises(ConfigurationError, match="working_dir"):
        await engine.run({})
    assert not backend.run_calls


@pytest.mark.parametrize("missing", [True, False], ids=["missing", "unmapped"])
async def test_no_host_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: bool
) -> None:
    # Requirement: a missing bundle or an unmapped source cannot expose host template paths.
    backend = StubBackend("mounted")
    environment = _register_worker(monkeypatch, backend)
    root = tmp_path / "root.yaml"
    _flow(root, None)
    engine = WorkflowEngine(
        load_config(root), workflow_path=root, execution_environment=environment
    )
    bundle = None if missing else BundleRef("sha256:test", str(tmp_path))
    monkeypatch.setattr(ExecutionResolverSession, "run_bundle", property(lambda _: bundle))

    with pytest.raises(ConfigurationError, match="bundle"):
        await engine.run({})
    assert not backend.run_calls


def test_docker_keeps_absolute_paths() -> None:
    # Requirement: Docker can still select a directory supplied by the image.
    assert _map_working_dir(" /app/../bin ") == "/app/../bin"
