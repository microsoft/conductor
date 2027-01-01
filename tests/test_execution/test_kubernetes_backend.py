"""Batch command observations across real codecs and an isolated namespaced API."""

import json
from asyncio import create_task, timeout
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Literal

import pytest

from conductor.config.schema import ScriptStepDef
from conductor.exceptions import ExecutionError
from conductor.execution.errors import ExecutionSpecError, WorkspaceAttachError
from conductor.execution.kubernetes import KubernetesRunnerBackend
from conductor.execution.kubernetes_client import ApiError, Conflict, Forbidden, UncertainWrite
from conductor.execution.types import (
    AgentSpec,
    KubernetesStepSpec,
    McpServerSpec,
    WorkspaceIdentity,
    WorkspaceLease,
)
from conductor.executor.script import ScriptExecutor
from tests.test_execution.kubernetes_fake import PVC, TARGET, Cluster, Service, command, run_spec
from tests.test_execution.test_kubernetes_stream import SUCCESS


def identity(lease: WorkspaceLease) -> WorkspaceIdentity:
    return WorkspaceIdentity(lease.backend, lease.lease_id, lease.incarnation, lease.location)


async def test_batch_only(tmp_path: Path) -> None:
    # Requirement: unsupported workloads and incomplete requests never allocate resources.
    api = Cluster(tmp_path)
    backend = KubernetesRunnerBackend(api.connect)
    run = run_spec(tmp_path)
    with pytest.raises(ExecutionSpecError):
        await backend.run_agent(AgentSpec("step", "id", "model", None, "prompt"), None)
    with pytest.raises(ExecutionSpecError):
        await backend.open_mcp_stdio(McpServerSpec("server", ("tool",), {}), None)
    with pytest.raises(ExecutionSpecError):
        await backend.prepare_run(replace(run, kubernetes=None))
    with pytest.raises(ExecutionSpecError):
        await backend.prepare_run(replace(run, bundle=None))
    with pytest.raises(ExecutionSpecError):
        await backend.run_command(command(), None)
    assert not api.log


@pytest.mark.parametrize("rwo", [True, False])
async def test_profiles_share_edits_across_resume(tmp_path: Path, rwo: bool) -> None:
    # Requirement: one upload, concurrent profiles, one verified tree and one conditional deletion.
    api = Cluster(tmp_path)
    run = run_spec(tmp_path)
    assert run.kubernetes
    if not rwo:
        run = replace(run, kubernetes=replace(run.kubernetes, access_mode="ReadWriteMany"))
    backend = KubernetesRunnerBackend(api.connect)
    lease = await backend.prepare_run(run)
    name = "conductor-ws-r-" + sha256(run.run_id.encode()).hexdigest()[:40]
    assert lease.location and json.loads(lease.location) == {
        "v": 1,
        "target": TARGET,
        "namespace": "jobs",
        "pvc": name,
        "uid": "uid-1",
    }
    assert "storageClassName" not in api.creates[0]["spec"]
    gate = api.block("first:G")
    async with timeout(15):
        first = create_task(backend.run_command(command(), lease))
        await gate.entered.wait()
        try:
            result = await backend.run_command(command("second"), lease)
            assert result.exit_code == 3 and not first.done()
        finally:
            gate.resume.set()
        assert (await first).exit_code == 3
    assert [r.command[-1] for r in api.execs] == ["stage", "run", "run"]
    service, *workers = json.loads(json.dumps(api.creates[1:]))
    assert service["spec"]["containers"][0]["volumeMounts"] == [
        {"name": "workspace", "mountPath": "/volume"}
    ]
    for pod in [service, *workers]:
        spec = pod["spec"]
        assert spec["terminationGracePeriodSeconds"] == 2
        assert spec["automountServiceAccountToken"] is spec["enableServiceLinks"] is False
        assert "nodeName" not in spec
        affinity = spec["affinity"]["nodeAffinity"][
            "requiredDuringSchedulingIgnoredDuringExecution"
        ]
        (term,) = affinity["nodeSelectorTerms"]
        assert term.get("matchFields") == (
            [{"key": "metadata.name", "operator": "In", "values": ["worker-a"]}]
            if rwo and pod is not service
            else None
        )
    saved = api.volume / "tree/main/input"
    assert saved.read_bytes() == b"original"
    saved.write_bytes(b"edited")
    await backend.finalize_run(lease, "failed", retain=True)
    api.objects[name]["spec"]["resources"] = {"requests": {"storage": "1024Mi"}}
    other = KubernetesRunnerBackend(api.connect)
    current = await other.attach_run(run, identity(lease), expect_staged=True)
    assert current == lease and current is not lease
    with pytest.raises(ExecutionSpecError):
        await other.run_command(command(), lease)
    await other.finalize_run(lease, "succeeded")
    assert (await other.run_command(command(), current)).exit_code == 3
    assert saved.read_bytes() == b"edited"
    assert [r.command[-1] for r in api.execs[3:]] == ["verify", "run"]
    await other.finalize_run(current, "succeeded")
    await other.finalize_run(current, "succeeded")
    assert not api.objects
    assert [d[:2] for d in api.deletes if d[0] == name] == [(name, "uid-1")]


@pytest.mark.parametrize(
    "fault",
    [
        "target",
        "uid",
        "namespace",
        "extra",
        "version",
        "name",
        "size",
        "class",
        "mode",
        "foreign",
        "inventory",
    ],
)
async def test_bad_attach_is_read_only(tmp_path: Path, fault: str) -> None:
    # Requirement: neither a checkpoint nor a matching name can authorize a different volume.
    api = Cluster(tmp_path)
    run = run_spec(tmp_path)
    backend = KubernetesRunnerBackend(api.connect)
    lease = await backend.prepare_run(run)
    await backend.finalize_run(lease, "failed", retain=True)
    assert lease.location and run.kubernetes
    loc = json.loads(lease.location)
    name = loc["pvc"]
    if fault == "foreign":
        api.objects["other"] = json.loads(
            json.dumps(
                {
                    "kind": "Pod",
                    "metadata": {"deletionTimestamp": "pending"},
                    "spec": {"volumes": [{"persistentVolumeClaim": {"claimName": name}}]},
                }
            )
        )
    elif fault == "inventory":
        api.errors["list"] = Forbidden()
    elif fault == "size":
        run = replace(run, kubernetes=replace(run.kubernetes, workspace_size="2Gi"))
    elif fault == "class":
        run = replace(run, kubernetes=replace(run.kubernetes, storage_class="other"))
    elif fault == "mode":
        run = replace(run, kubernetes=replace(run.kubernetes, access_mode="ReadWriteMany"))
    else:
        loc[{"version": "v", "name": "pvc"}.get(fault, fault)] = (
            True if fault == "version" else "other"
        )
    before = len(api.log)
    with pytest.raises(WorkspaceAttachError):
        await backend.attach_run(run, replace(identity(lease), location=json.dumps(loc)))
    assert all(op in {"list", "get", "close"} for op, _ in api.log[before:])
    assert name in api.objects and not api.execs


@pytest.mark.parametrize(
    "mode,expected,count",
    [
        ("three", "completed", 1),
        ("spawn", "start_failed", 1),
        ("before", "start_failed", 0),
        ("after", "outcome_unknown", 1),
        ("hash", "outcome_unknown", 1),
        ("only", "outcome_unknown", 1),
        ("loss", "outcome_unknown", 1),
    ],
)
async def test_dispatch_boundary(tmp_path: Path, mode: str, expected: str, count: int) -> None:
    # Requirement: after G, no replay or partial output; only proven spawn failure is refused.
    api = Cluster(tmp_path)
    api.modes["first"] = mode
    backend = KubernetesRunnerBackend(api.connect)
    lease = await backend.prepare_run(run_spec(tmp_path))
    calls: list[int] = []
    result = await backend.run_command(command(), lease, on_dispatch=lambda: calls.append(1))
    assert result.outcome == expected
    assert len(calls) == len(api.starts) == count
    assert len(api.execs) == 2 and len(api.objects) == 1
    assert (result.exit_code, result.stdout, result.stderr) == (
        (3, "done", "warn") if expected == "completed" else (None, "", "")
    )
    assert (result.start_error.kind if result.start_error else None) == (
        "os_error" if expected == "start_failed" else None
    )
    await backend.finalize_run(lease, "succeeded")
    assert not api.objects


@pytest.mark.parametrize("data", [None, b"", b"\0\xff"])
async def test_private_request(tmp_path: Path, data: bytes | None) -> None:
    # Requirement: only Q carries literal step values, including distinct absent and empty stdin.
    api = Cluster(tmp_path)
    backend = KubernetesRunnerBackend(api.connect)
    lease = await backend.prepare_run(run_spec(tmp_path))
    private = "synthetic\n'$(value) $$ 雪"
    step = KubernetesStepSpec("first", {"X": "profile", "Y": "base"})
    spec = replace(command(), args=(private,), env={"X": private}, stdin=data, kubernetes=step)
    result = await backend.run_command(spec, lease)
    (header,) = api.headers
    assert header["env"] == {"X": private, "Y": "base"}
    assert header["argv"] == ["tool", private] and header["cwd"] == "/workspace/main"
    assert header["has_stdin"] == (data is not None)
    assert header["stdin_bytes"] == len(data or b"")
    assert "synthetic" not in repr((api.creates, api.execs, api.log, result))
    await backend.finalize_run(lease, "succeeded")


@pytest.mark.parametrize("failure", [Conflict, Forbidden, UncertainWrite])
async def test_no_second_reservation(tmp_path: Path, failure: type[ApiError]) -> None:
    # Requirement: a conflict or lost create receipt never licenses adoption or a second POST.
    api = Cluster(tmp_path)
    backend = KubernetesRunnerBackend(api.connect)
    api.errors["post:" + PVC] = failure()
    with pytest.raises(ExecutionSpecError):
        await backend.prepare_run(run_spec(tmp_path))
    assert len(api.creates) == 1 and not api.deletes and not api.execs


@pytest.mark.parametrize("rc", [0, 42, 125, 126, 127, -9])
async def test_real_child_status(tmp_path: Path, rc: int) -> None:
    # Requirement: even a shell-like exit or a signal is routable after full proof.
    api = Cluster(tmp_path)
    api.modes["first"] = f"rc:{rc}"
    backend = KubernetesRunnerBackend(api.connect)
    lease = await backend.prepare_run(run_spec(tmp_path))
    result = await backend.run_command(command(), lease)
    assert (result.outcome, result.exit_code, result.stdout) == ("completed", rc, "done")
    await backend.finalize_run(lease, "succeeded")


@pytest.mark.parametrize("mode", ["bad-init", "bad-main", "missing-tool"])
async def test_failure_before_dispatch(tmp_path: Path, mode: str) -> None:
    # Requirement: init, main and a proved missing program are distinguishable without dispatch.
    api = Cluster(tmp_path)
    api.modes[mode] = mode
    backend = KubernetesRunnerBackend(api.connect)
    lease = await backend.prepare_run(run_spec(tmp_path))
    events: list[str] = []
    result = await backend.run_command(
        command(mode), lease, on_dispatch=lambda: events.append(mode)
    )
    assert result.start_error and not events and not api.starts
    if mode == "missing-tool":
        assert (result.outcome, result.start_error.kind) == ("command_not_found", "file_not_found")
    else:
        assert mode.split("-")[1] in result.start_error.message.lower()
        assert result.outcome == "start_failed" and result.start_error.kind == "os_error"
    await backend.finalize_run(lease, "failed")
    assert not api.objects


@pytest.mark.parametrize("missing_module", [False, True], ids=["version", "missing"])
async def test_workspace_failure_suggests_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing_module: bool
) -> None:
    # Requirement: incompatible replies and missing modules need safe advice before dispatch.
    api = Cluster(tmp_path)
    backend = KubernetesRunnerBackend(api.connect)
    run = run_spec(tmp_path)
    lease = await backend.prepare_run(run)

    async def send(service: Service, message: bytes) -> None:
        if message != b"\xff\0":
            return
        if missing_module:
            service.output.put_nowait(b"\2No module named conductor.runner.workspace")
        else:
            assert run.bundle
            ack = {"version": 2, "operation": "stage", "staging_digest": run.bundle.staging_digest}
            service.output.put_nowait(b"\1" + json.dumps(ack).encode() + b"\n")
            service.output.put_nowait(SUCCESS)
        service.output.put_nowait(None)

    monkeypatch.setattr(Service, "send", send)
    with pytest.raises(ExecutionError) as caught:
        await ScriptExecutor(backend).execute(
            ScriptStepDef(name="build", command="tool"),
            {},
            lease=lease,
            kubernetes=KubernetesStepSpec("first"),
            inherit_control_environment=False,
        )
    with pytest.raises(ExecutionSpecError):
        await backend.finalize_run(lease, "failed")
    assert [request.command[-1] for request in api.execs] == ["stage"]
    assert not api.starts
    assert "No module named" not in str(caught.value)
    assert "rebuild runner_image" in str(caught.value)


@pytest.mark.parametrize("damage", ["lost-marker", "changed-marker", "lost-tree", "denied"])
async def test_no_repair(tmp_path: Path, damage: str) -> None:
    # Requirement: a retained edit must survive failed verification even without recorded dispatch.
    api = Cluster(tmp_path)
    backend = KubernetesRunnerBackend(api.connect)
    run = run_spec(tmp_path)
    lease = await backend.prepare_run(run)
    assert (await backend.run_command(command(), lease)).exit_code == 3
    await backend.finalize_run(lease, "failed", retain=True)
    marker = api.volume / ".conductor-staged"
    tree = api.volume / "tree"
    if damage == "lost-marker":
        marker.rename(api.volume / "saved-marker")
    if damage == "changed-marker":
        marker.write_bytes(b"not a marker")
    if damage == "lost-tree":
        tree = tree.rename(api.volume / "saved-tree")
    if damage == "denied":
        api.errors["exec:verify"] = Forbidden()
    edited = tree / "main/input"
    edited.write_bytes(b"private edits")
    attached = await backend.attach_run(run, identity(lease))
    result = await backend.run_command(command(), attached)
    assert result.outcome == "start_failed" and edited.read_bytes() == b"private edits"
    assert [r.command[-1] for r in api.execs] == ["stage", "run", "verify"]
    with pytest.raises(ExecutionSpecError):
        await backend.finalize_run(attached, "failed")
    assert len(api.objects) == 1


@pytest.mark.parametrize("policy", [None, "durable", "on-failure"])
async def test_reservation_scope(
    tmp_path: Path, policy: Literal["durable", "on-failure"] | None
) -> None:
    # Requirement: only retained policies share a run key, never over a different incarnation.
    api = Cluster(tmp_path)
    run = replace(run_spec(tmp_path), workspace_persistence=policy)
    backend = KubernetesRunnerBackend(api.connect)
    a = await backend.prepare_run(run)
    if policy is None:
        b = await backend.prepare_run(run)
        names = list(api.objects)
        assert len(set(names)) == 2 and all(n.startswith("conductor-ws-e-") for n in names)
        await backend.finalize_run(a, "failed", retain=True)
        await backend.finalize_run(b, "succeeded")
        assert not api.objects
    else:
        await backend.finalize_run(a, "failed", retain=True)
        with pytest.raises(ExecutionSpecError):
            await backend.prepare_run(run)
        assert len(api.creates) == 1 and not api.deletes
        b = await backend.attach_run(run, identity(a))
        assert (await backend.run_command(command(), b)).exit_code == 3
        assert (api.volume / "tree/main/input").read_bytes() == b"original"
        await backend.finalize_run(b, "succeeded", retain=True)
        assert len(api.objects) == 1


@pytest.mark.parametrize("expected", [True, False])
async def test_missing_publication_never_authorizes_restage(tmp_path: Path, expected: bool) -> None:
    # Requirement: loss of a publication annotation is not proof of an unused volume.
    api = Cluster(tmp_path)
    run = run_spec(tmp_path)
    backend = KubernetesRunnerBackend(api.connect)
    lease = await backend.prepare_run(run)
    assert (await backend.run_command(command(), lease)).exit_code == 3
    await backend.finalize_run(lease, "failed", retain=True)
    (claim,) = api.objects.values()
    annotations = claim["metadata"]["annotations"]
    assert isinstance(annotations, dict)
    annotations.pop("io.conductor.staged")
    edited = api.volume / "tree/main/input"
    edited.write_bytes(b"not replaceable")
    current = await backend.attach_run(run, identity(lease), expect_staged=expected)
    result = await backend.run_command(command(), current)
    assert [r.command[-1] for r in api.execs] == ["stage", "run", "verify", "run"]
    assert result.exit_code == 3 and edited.read_bytes() == b"not replaceable"
    await backend.finalize_run(current, "succeeded")


@pytest.mark.parametrize(
    "fault",
    [
        "deleting",
        "lost",
        "active",
        "mode",
        "missing",
        "malformed",
        "duplicate",
        "incarnation",
        "policy",
        "run",
        "backend",
    ],
)
async def test_untrusted_resume(tmp_path: Path, fault: str) -> None:
    # Requirement: malformed checkpoint or PVC state cannot be repaired, adopted or deleted.
    api = Cluster(tmp_path)
    run = run_spec(tmp_path)
    backend = KubernetesRunnerBackend(api.connect)
    lease = await backend.prepare_run(run)
    if fault != "active":
        await backend.finalize_run(lease, "failed", retain=True)
    saved = identity(lease)
    (name,) = api.objects
    pvc = api.objects[name]
    if fault == "deleting":
        pvc["metadata"]["deletionTimestamp"] = "pending"
    if fault == "lost":
        pvc["status"] = {"phase": "Lost"}
    if fault == "mode":
        pvc["spec"]["volumeMode"] = "Block"
    if fault == "missing":
        api.objects.pop(name)
    if fault == "malformed":
        saved = replace(saved, location="../../synthetic")
    if fault == "duplicate":
        assert saved.location
        saved = replace(saved, location='{"v": 1,' + saved.location[1:])
    if fault == "incarnation":
        saved = replace(saved, incarnation="0" * 32)
    if fault == "policy":
        run = replace(run, workspace_persistence="durable")
    if fault == "run":
        run = replace(run, run_id=run.run_id.lower())
    if fault == "backend":
        saved = replace(saved, backend="docker")
    before = len(api.log)
    with pytest.raises(WorkspaceAttachError) as caught:
        await backend.attach_run(run, saved)
    assert "synthetic" not in str(caught.value)
    assert all(op in ("get", "list", "close") for op, _ in api.log[before:])


async def test_unbound_volume_cannot_dispatch(tmp_path: Path) -> None:
    # Requirement: Ready alone cannot prove that the claimed workspace is actually bound.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run_spec(tmp_path))
    (name,) = api.objects
    gate = api.block("exec:run")
    async with timeout(10):
        task = create_task(owner.run_command(command(), lease))
        await gate.entered.wait()
        api.objects[name]["status"] = {"phase": "Pending"}
        gate.resume.set()
        assert (await task).outcome == "start_failed"
    assert not api.headers and not api.starts
    with pytest.raises(ExecutionSpecError):
        await owner.finalize_run(lease, "failed")


@pytest.mark.parametrize("size", ["0Mi", "1.5Gi", "10GB", "-1Mi"])
async def test_bad_request_never_posts(tmp_path: Path, size: str) -> None:
    # Requirement: a malformed direct storage request cannot leave a volume behind.
    api = Cluster(tmp_path)
    run = run_spec(tmp_path)
    assert run.kubernetes
    bad = replace(run, kubernetes=replace(run.kubernetes, workspace_size=size))
    with pytest.raises(ExecutionSpecError):
        await KubernetesRunnerBackend(api.connect).prepare_run(bad)
    assert not api.creates


async def test_retained_lookup_denied(tmp_path: Path) -> None:
    # Requirement: an inaccessible name is not a missing name, and errors reveal no API payload.
    api = Cluster(tmp_path)
    api.errors["get:" + PVC] = Forbidden("synthetic-secret")
    with pytest.raises(ExecutionSpecError) as caught:
        await KubernetesRunnerBackend(api.connect).prepare_run(run_spec(tmp_path))
    assert "synthetic" not in str(caught.value) and not api.creates


async def test_incomplete_receipt(tmp_path: Path) -> None:
    # Requirement: a response cannot claim a different size and rely on allocation capacity.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    run = run_spec(tmp_path)
    gate = api.block("receipt:" + PVC)
    async with timeout(10):
        pending = create_task(owner.prepare_run(run))
        await gate.entered.wait()
        (pvc,) = api.objects.values()
        pvc["spec"]["resources"] = {"requests": {"storage": "2Gi"}}
        pvc["status"] = {"capacity": {"storage": "1Gi"}}
        gate.resume.set()
        with pytest.raises(ExecutionSpecError):
            await pending
    assert len(api.creates) == 1 and not api.deletes
