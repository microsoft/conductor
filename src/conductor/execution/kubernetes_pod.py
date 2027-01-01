"""Kubernetes script Pod construction without client or configuration dependencies."""

from collections.abc import Mapping
from typing import Final, TypeGuard

from conductor.execution.errors import ExecutionSpecError
from conductor.execution.kubernetes_client import Document
from conductor.execution.types import KubernetesRunSpec

_EXEC: Final = "/opt/conductor-exec"
_SCRIPT: Final = (f"{_EXEC}/python/bin/python3", "-I", "-B", "-S", f"{_EXEC}/script.py")
RUN_COMMAND: Final = (*_SCRIPT, "run")


def _placement(node: str | None) -> dict[str, object]:
    term = {
        "matchExpressions": [
            {"key": "kubernetes.io/os", "operator": "In", "values": ["linux"]},
            {"key": "kubernetes.io/arch", "operator": "In", "values": ["amd64", "arm64"]},
        ]
    }
    if node is not None:
        # Separate selector terms are ORed, so RWO must narrow this same term.
        term["matchFields"] = [{"key": "metadata.name", "operator": "In", "values": [node]}]
    return {
        "nodeAffinity": {
            "requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [term]}
        }
    }


def script_pod(
    *,
    name: str,
    image: str,
    runner_image: str,
    pvc: str | None = None,
    node: str | None = None,
    run_as_user: int | None = None,
    run_as_group: int | None = None,
    requests: Mapping[str, str] | None = None,
    limits: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Build the script Pod; the caller adds ownership metadata before creation."""
    if any(not value or value.split() != [value] for value in (name, image, runner_image)):
        raise ExecutionSpecError("Expected a Pod name and two image references")
    if any(value is not None and not value.strip() for value in (node, pvc)):
        raise ExecutionSpecError("Expected a non-empty node or claim name")
    workspace = {"name": "workspace", "mountPath": "/workspace"}
    volume: dict[str, object] = {"name": "workspace"}
    if pvc is None:
        volume["emptyDir"] = {}
    else:
        volume["persistentVolumeClaim"] = {"claimName": pvc}
        workspace["subPath"] = "tree"

    executor = {"name": "executor", "mountPath": _EXEC}
    security = {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}}
    init = {
        "name": "install",
        "image": runner_image,
        "command": ["python", "-I", "-B", "-S", "/opt/conductor/install.py"],
        "securityContext": security,
        "volumeMounts": [executor],
    }
    main: dict[str, object] = {
        "name": "script",
        "image": image,
        "command": [*_SCRIPT, "hold"],
        "workingDir": "/workspace",
        "securityContext": security,
        "volumeMounts": [{**executor, "readOnly": True}, workspace],
    }
    resources = {}
    for key, values in (("requests", requests), ("limits", limits)):
        if values:
            if values.keys() - {"cpu", "memory"}:
                raise ExecutionSpecError("Unsupported script resource")
            resources[key] = dict(values)
    if resources:
        main["resources"] = resources

    spec = _pod(node, (run_as_user, run_as_group))
    spec["volumes"] = [{"name": "executor", "emptyDir": {}}, volume]
    spec["initContainers"] = [init]
    spec["containers"] = [main]
    return _document(name, spec)


def _pod(node: str | None, identity: tuple[int | None, int | None]) -> dict[str, object]:
    run_as_user, run_as_group = identity
    spec: dict[str, object] = {
        "restartPolicy": "Never",
        "terminationGracePeriodSeconds": 2,
        "automountServiceAccountToken": False,
        "enableServiceLinks": False,
        "affinity": _placement(node),
    }
    if run_as_user is not None or run_as_group is not None:
        for value in (run_as_user, run_as_group):
            if type(value) is not int or not 1 <= value < 2**31:
                raise ExecutionSpecError("Expected a positive UID and GID pair")
        spec["securityContext"] = {
            "runAsUser": run_as_user,
            "runAsGroup": run_as_group,
            "fsGroup": run_as_group,
            "fsGroupChangePolicy": "OnRootMismatch",
        }
    return spec


def _document(name: str, spec: Mapping[str, object]) -> dict[str, object]:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name},
        "spec": spec,
    }


def workspace_pod(name: str, pvc: str, options: KubernetesRunSpec) -> dict[str, object]:
    """Hold the whole volume for one workspace operation, never a user script."""
    spec = _pod(None, (options.run_as_user, options.run_as_group))
    spec["volumes"] = [{"name": "workspace", "persistentVolumeClaim": {"claimName": pvc}}]
    spec["containers"] = [
        {
            "name": "workspace",
            "image": options.runner_image,
            "command": [
                "python",
                "-I",
                "-c",
                "import signal,sys; "
                "signal.signal(signal.SIGTERM,lambda *_:sys.exit()); signal.pause()",
            ],
            "workingDir": "/",
            "securityContext": {
                "allowPrivilegeEscalation": False,
                "capabilities": {"drop": ["ALL"]},
            },
            "volumeMounts": [{"name": "workspace", "mountPath": "/volume"}],
        }
    ]
    return _document(name, spec)


def is_document(value: object) -> TypeGuard[Document]:
    """Kubernetes JSON objects always have string keys."""
    return isinstance(value, dict) and all(isinstance(key, str) for key in value)


class InitFailure(ExecutionSpecError):
    """The installer failed before the script holder became available."""


class MainFailure(ExecutionSpecError):
    """The main container failed before dispatch."""


def _status(status: Document, field: str, name: str) -> Document:
    records = status.get(field, [])
    if records == []:
        return {}
    if isinstance(records, list) and len(records) == 1:
        row = records[0]
        if is_document(row) and row.get("name") == name:
            return row
    raise MainFailure


def _container_state(row: Document, failure: type[ExecutionSpecError]) -> Document:
    state = row.get("state", {})
    if not is_document(state) or row.get("restartCount", 0) != 0:
        raise failure
    waiting = state.get("waiting", {})
    if not is_document(waiting) or waiting.get("reason") in {
        "ErrImagePull",
        "ImagePullBackOff",
        "InvalidImageName",
        "CreateContainerConfigError",
        "CreateContainerError",
        "RunContainerError",
        "CrashLoopBackOff",
    }:
        raise failure
    return state


def ready_container(status: Document, name: str) -> str | None:
    """Return a verifiable running container ID, or None while scheduling."""
    if name == "script":
        init = _status(status, "initContainerStatuses", "install")
        result = _container_state(init, InitFailure).get("terminated")
        if result is None:
            if status.get("phase") in ("Failed", "Succeeded", "Unknown"):
                raise InitFailure
            return None
        if (
            not is_document(result)
            or type(result.get("exitCode")) is not int
            or result["exitCode"] != 0
            or init.get("restartCount") != 0
        ):
            raise InitFailure
    main = _status(status, "containerStatuses", name)
    state = _container_state(main, MainFailure)
    if "terminated" in state or status.get("phase") in ("Failed", "Succeeded", "Unknown"):
        raise MainFailure
    conditions = status.get("conditions", [])
    if (
        status.get("phase") != "Running"
        or main.get("ready") is not True
        or not isinstance(state.get("running"), dict)
        or main.get("restartCount") != 0
        or not isinstance(conditions, list)
        or not any(
            is_document(c) and c.get("type") == "Ready" and c.get("status") == "True"
            for c in conditions
        )
    ):
        return None
    identifier = main.get("containerID")
    if not isinstance(identifier, str) or not identifier.strip():
        raise MainFailure
    return identifier
