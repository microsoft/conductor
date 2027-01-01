"""Kubernetes placement at the static and run-time boundaries."""

import os
import sys
from pathlib import Path

import pytest

from conductor.config.environment import ResolvedEnvironment, resolve_environment
from conductor.config.schema import WorkflowConfig
from conductor.config.validator import validate_workflow_config
from conductor.engine.run_manifest import RunPreflight, compile_run_manifest
from conductor.exceptions import ConfigurationError
from conductor.execution.types import KubernetesStepSpec


@pytest.fixture
def environment(tmp_path: Path) -> ResolvedEnvironment:
    path = tmp_path / "cluster.yaml"
    path.write_text(
        """\
default: small
kubernetes:
  context: lab
  namespace: batch
  runner_image: runner
  workspace: {size: 5Gi}
profiles:
  host: {backend: local}
  small: {backend: kubernetes, kubernetes: {image: minimal}}
  large:
    backend: kubernetes
    kubernetes:
      image: builder
      env: {ProfileKey: '{{ literal }}'}
      resources: {requests: {cpu: 125m}, limits: {memory: 3Gi}}
secrets:
  input: {source: {env: TEST_BATCH_INPUT}, allow: [script]}
  restricted: {source: {env: TEST_BATCH_OTHER}, allow: [mcp]}
""",
        encoding="utf-8",
    )
    return resolve_environment(str(path), workflow_dir=tmp_path)


def _validate(config: WorkflowConfig, environment: ResolvedEnvironment) -> list[str]:
    return validate_workflow_config(
        config,
        _environment_context={
            "explicit": True,
            "environments": {environment.name: environment},
            "refs_found": False,
            "root_workflow_dir": None,
            "warned_no_environments": False,
            "warned_no_secret_environments": False,
        },
    )


def test_kubernetes_script_placement(environment: ResolvedEnvironment) -> None:
    # Requirement: workflow and step overrides select independent, literal batch payloads.
    config = WorkflowConfig.model_validate(
        {
            "workflow": {
                "name": "build",
                "entry_point": "prepare",
                "defaults": {"execution": {"profile": "large"}},
                "workspace": {"persistence": "durable"},
            },
            "agents": [
                {"name": "prepare", "type": "script", "command": "build"},
                {
                    "name": "check",
                    "type": "script",
                    "command": "check",
                    "execution": {"profile": "small"},
                },
            ],
        }
    )
    manifest = compile_run_manifest(config, workflow_path=None, environment=environment)
    assert manifest.profiles["prepare"].kubernetes == KubernetesStepSpec(
        "builder", {"ProfileKey": "{{ literal }}"}, {"cpu": "125m"}, {"memory": "3Gi"}
    )
    assert manifest.profiles["check"].kubernetes == KubernetesStepSpec("minimal")
    assert "{{ literal }}" not in repr(manifest)
    for profile in manifest.profiles.values():
        assert profile.execution is None
        assert profile.inherit_control_environment is False


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        ("mcp", "mcp_stdio"),
        ("agent", "without agent capability"),
        ("workflow", "requires the local backend"),
    ],
)
def test_inherited_kubernetes_refuses_non_scripts(
    environment: ResolvedEnvironment, kind: str, reason: str
) -> None:
    # Requirement: the environment default cannot silently route unsupported steps locally.
    fields = {
        "mcp": {"server": "tools", "tool": "read"},
        "agent": {"prompt": "work"},
        "workflow": {"workflow": "child.yaml"},
    }
    config = WorkflowConfig.model_validate(
        {
            "workflow": {
                "name": "parent",
                "entry_point": "task",
                "runtime": {"mcp_servers": {"tools": {"command": "tools"}}},
            },
            "agents": [{"name": "task", "type": kind, **fields[kind]}],
        }
    )
    for check in (_validate, _compile):
        with pytest.raises(ConfigurationError, match=f"task.*kubernetes.*{reason}"):
            check(config, environment)


def _compile(config: WorkflowConfig, environment: ResolvedEnvironment) -> None:
    compile_run_manifest(config, workflow_path=None, environment=environment)


@pytest.mark.parametrize(
    ("delivery", "reason"),
    [
        ("ProfileKey", "kubernetes.env collides"),
        ("PROFILEKEY", "kubernetes.env collides"),
        ("STEPKEY", "collides within consumer"),
        ("OTHER", "cannot be used by script"),
    ],
)
def test_kubernetes_secret_policy(
    environment: ResolvedEnvironment, delivery: str, reason: str
) -> None:
    # Requirement: no secret may shadow profile or script literals, or bypass allow.
    ref = "restricted" if delivery == "OTHER" else "input"
    config = WorkflowConfig.model_validate(
        {
            "workflow": {
                "name": "build",
                "entry_point": "task",
                "defaults": {"execution": {"profile": "large"}},
            },
            "agents": [
                {
                    "name": "task",
                    "type": "script",
                    "command": "build",
                    "env": {"StepKey": "plain"},
                    "execution": {
                        "secrets": [{"ref": ref, "scope": "script", "delivery": {"env": delivery}}]
                    },
                }
            ],
        }
    )
    with pytest.MonkeyPatch.context() as patch:
        if delivery in {"PROFILEKEY", "STEPKEY"}:
            patch.setattr(sys, "platform", "win32")
            patch.setattr(os, "name", "nt")
        for check in (_validate, _compile):
            with pytest.raises(ConfigurationError, match=reason) as failure:
                check(config, environment)
            assert "{{ literal }}" not in str(failure.value)
            assert "TEST_BATCH_" not in str(failure.value)


def test_stale_kubernetes_preflight(environment: ResolvedEnvironment, tmp_path: Path) -> None:
    # Requirement: an old resolution cannot authorize a different effective profile.
    config = WorkflowConfig.model_validate(
        {
            "workflow": {"name": "build", "entry_point": "task"},
            "agents": [{"name": "task", "type": "script", "command": "build"}],
        }
    )
    path = tmp_path / "workflow.yaml"
    preflight = RunPreflight(config, path, environment)
    environment.document.default = "large"
    with pytest.raises(ConfigurationError, match="preflight does not match"):
        compile_run_manifest(
            config, workflow_path=path, environment=environment, _preflight=preflight
        )
