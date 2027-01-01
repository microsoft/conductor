"""Wire contracts for script Pods, independent of any Kubernetes SDK."""

import json

import pytest

from conductor.execution.errors import ExecutionSpecError
from conductor.execution.kubernetes_pod import RUN_COMMAND, script_pod


# Requirement: the stream fixture needs a writable workspace without a pre-existing tree.
def test_stream_pod_isolates_install_and_holds_without_step_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KUBECONFIG", "synthetic-control-value")
    pod = script_pod(name="attempt", image="minimal", runner_image="runner")
    spec = json.loads(json.dumps(pod))["spec"]
    assert spec["volumes"] == [
        {"name": "executor", "emptyDir": {}},
        {"name": "workspace", "emptyDir": {}},
    ]
    (init,) = spec["initContainers"]
    (main,) = spec["containers"]
    mount = {"name": "executor", "mountPath": "/opt/conductor-exec"}
    assert init["name"] == "install" and init["image"] == "runner"
    assert init["volumeMounts"] == [mount]
    assert init["command"] == ["python", "-I", "-B", "-S", "/opt/conductor/install.py"]
    assert main["image"] == "minimal"
    assert main["volumeMounts"] == [
        {**mount, "readOnly": True},
        {"name": "workspace", "mountPath": "/workspace"},
    ]
    command = [
        "/opt/conductor-exec/python/bin/python3",
        "-I",
        "-B",
        "-S",
        "/opt/conductor-exec/script.py",
    ]
    assert main["command"] == [*command, "hold"]
    assert list(RUN_COMMAND) == [*command, "run"]
    assert spec["restartPolicy"] == "Never"
    # Requirement: leave time for UID confirmation inside the common cleanup budget.
    assert spec["terminationGracePeriodSeconds"] == 2
    assert spec["automountServiceAccountToken"] is spec["enableServiceLinks"] is False
    assert "securityContext" not in spec
    assert "synthetic-control-value" not in json.dumps(pod)
    for container in (init, main):
        assert container["securityContext"] == {
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
        }
        assert not {"env", "envFrom", "args", "resources", "restartPolicy"} & container.keys()


@pytest.mark.parametrize("node", [None, "worker-a"])
# Requirement: PVC scripts see only tree; RWO adds a node constraint to the same Linux term.
def test_pvc_placement_and_step_resources(node: str | None) -> None:
    requests = {"cpu": "10m"}
    pod = script_pod(
        name="attempt",
        image="regular",
        runner_image="runner",
        pvc="claim",
        node=node,
        run_as_user=123,
        run_as_group=456,
        requests=requests,
        limits={"memory": "1Gi"},
    )
    requests.clear()
    spec = json.loads(json.dumps(pod))["spec"]
    assert spec["securityContext"] == {
        "runAsUser": 123,
        "runAsGroup": 456,
        "fsGroup": 456,
        "fsGroupChangePolicy": "OnRootMismatch",
    }
    assert spec["volumes"][1] == {
        "name": "workspace",
        "persistentVolumeClaim": {"claimName": "claim"},
    }
    (main,) = spec["containers"]
    (init,) = spec["initContainers"]
    assert main["volumeMounts"][1] == {
        "name": "workspace",
        "mountPath": "/workspace",
        "subPath": "tree",
    }
    assert main["resources"] == {"requests": {"cpu": "10m"}, "limits": {"memory": "1Gi"}}
    assert "resources" not in init and len(init["volumeMounts"]) == 1
    assert "nodeName" not in spec
    affinity = spec["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
    (term,) = affinity["nodeSelectorTerms"]
    assert term["matchExpressions"] == [
        {"key": "kubernetes.io/os", "operator": "In", "values": ["linux"]},
        {"key": "kubernetes.io/arch", "operator": "In", "values": ["amd64", "arm64"]},
    ]
    assert term.get("matchFields") == (
        [{"key": "metadata.name", "operator": "In", "values": [node]}] if node else None
    )


@pytest.mark.parametrize("uid,gid", [(1, None), (None, 1), (0, 1), (1, True), (2**31, 1)])
# Requirement: incomplete or invalid identities must not silently run as the image user.
def test_invalid_identity(uid: int | None, gid: int | None) -> None:
    with pytest.raises(ExecutionSpecError):
        script_pod(
            name="attempt", image="step", runner_image="runner", run_as_user=uid, run_as_group=gid
        )


# Requirement: an empty claim must never silently select ephemeral storage.
def test_empty_claim() -> None:
    with pytest.raises(ExecutionSpecError):
        script_pod(name="attempt", image="step", runner_image="runner", pvc="")
