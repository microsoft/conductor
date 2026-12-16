"""Engine-to-runner path mapping for composed OCI agents."""

import json
from pathlib import Path

import pytest

from conductor.bundle.collector import collect_bundle
from conductor.bundle.importer import import_bundle, prepare_bundle_push
from conductor.bundle.oci_remote import PulledBundle
from conductor.bundle.oci_source import OciWorkflowFiles
from conductor.config.environment import (
    DockerProfileOptions,
    EnvironmentDocument,
    ProfileDefinition,
    ResolvedEnvironment,
)
from conductor.config.loader import ConfigLoader
from conductor.engine.execution_resolution import BACKEND_FACTORIES
from conductor.engine.workflow import WorkflowEngine
from conductor.execution.docker import DockerRunnerBackend
from tests.oci_handoff_fixture import Artifact, publish_composition
from tests.test_execution.test_docker_agent_realm import _rows


@pytest.mark.parametrize("child_first", [True, False], ids=["child", "root"])
async def test_first_docker_agent_uses_own_oci_files_and_shared_cwd(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    child_first: bool,
) -> None:
    # The first Docker dispatch must select the agent's artifact, even for the empty root prefix.
    backend, log, _ = fake_realm
    backend._cli_env.update(
        FAKE_DOCKER_CWD_REPLY='{"status":"selected","index":0}', FAKE_DOCKER_CWD_RC="0"
    )
    monkeypatch.setitem(BACKEND_FACTORIES, "docker", lambda: backend)
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "test-token")
    monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_URL", raising=False)
    environment = ResolvedEnvironment(
        document=EnvironmentDocument(
            default="local",
            profiles={
                "local": ProfileDefinition(backend="local"),
                "docker": ProfileDefinition(
                    backend="docker",
                    docker=DockerProfileOptions(image="alpine:test", runner_image="runner:test"),
                ),
            },
        ),
        name="test",
        source="builtin",
        path=None,
        digest="sha256:test",
    )
    root = "oci://registry.example/root:v1"
    child = "oci://registry.example/child:v1"
    native = (
        "  - name: native\n"
        "    prompt: '{{ workflow.file }}'\n"
        "    skills: [./review]\n"
        "    execution: {profile: docker}\n"
        "    routes: [{to: '$end'}]\n"
    )
    call = f"  - {{name: call, type: workflow, workflow: '{child}', routes: [{{to: '$end'}}]}}\n"
    artifacts: dict[str, Artifact] = {}
    for ref, name, digit in [(root, "root", "f"), (child, "child", "a")]:
        directory = tmp_path / name
        skill = directory / "review"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            f"---\nname: review\ndescription: Review {name}.\n---\nReview.\n", encoding="utf-8"
        )
        workflow = directory / f"{name}.yaml"
        entry = "call" if ref == root and child_first else "native"
        workflow.write_text(
            f"workflow: {{name: {name}, entry_point: {entry}}}\nagents:\n"
            + (call if ref == root else "")
            + native,
            encoding="utf-8",
        )
        collected = collect_bundle(
            workflow, environment=environment, allow_network=False, oci=True, on_warning=pytest.fail
        )
        with prepare_bundle_push(collected) as (config, _, layer):
            store = import_bundle(layer, config)
            artifacts[ref] = Artifact(
                PulledBundle("sha256:" + digit * 64, config, store / "bundle.tar.gz")
            )

    files = OciWorkflowFiles(publish_composition(root, artifacts))
    engine = WorkflowEngine(
        ConfigLoader(oci_files=files).load(files.entrypoint),
        workflow_path=files.entrypoint,
        oci_files=files,
        execution_environment=environment,
    )
    await engine.run({})
    (request,) = [
        json.loads(row["stdin"])
        for row in _rows(log)
        if row["argv"][-2:] == ["-m", "conductor.runner.bridge"]
    ]
    base = f"/workspace/oci/{'a' * 64}" if child_first else "/workspace"
    filename = "child.yaml" if child_first else "root.yaml"
    assert request["skill_directories"] == [f"{base}/skills/review"]
    assert request["agent"]["working_dir"] == "/workspace/main"
    assert request["rendered_prompt"] == f"{base}/main/{filename}"
