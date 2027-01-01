"""Kubernetes run and resume through the engine, replacing only the cluster API."""

from __future__ import annotations

import json
import os
import sys
from asyncio import CancelledError, create_task, timeout
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from copy import deepcopy
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Final

import anyio
import pytest

from conductor.bundle.oci_source import OciWorkflowFiles
from conductor.config.environment import resolve_environment
from conductor.config.loader import ConfigLoader
from conductor.engine import kubernetes_api
from conductor.engine.checkpoint import CheckpointData, CheckpointManager
from conductor.engine.workflow import RunContext, WorkflowEngine
from conductor.engine.workspace_claim import (
    WorkspaceClaimError,
    acquire_workspace_claim,
    workspace_claim_path,
)
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.exceptions import (
    CheckpointError,
    ConfigurationError,
    ExecutionError,
    TemplateError,
    WorkflowTerminated,
)
from conductor.execution import kubernetes_client as api
from conductor.execution.errors import ExecutionSpecError, WorkspaceAttachError
from conductor.execution.kubernetes_workspace import reservation_name
from tests.oci_handoff_fixture import publish_artifact, publish_composition
from tests.test_execution.kubernetes_fake import PVC, Barrier, Cluster, Header, Record, Script
from tests.test_execution.test_kubernetes_stream import SUCCESS
from tests.test_execution.test_script_stream import frame
from tests.test_execution.test_workspace_retention import restore

ENVIRONMENT: Final = """default: host
profiles:
  host: {backend: local}
  remote: {backend: kubernetes, kubernetes: {image: first}}
  other: {backend: kubernetes, kubernetes: {image: second}}
kubernetes:
  context: dev
  namespace: jobs
  runner_image: runner
  workspace: {size: 1Gi}
"""


def kubeconfig(path: Path, server: str = "https://a.invalid") -> None:
    path.write_text(
        "contexts: [{name: dev, context: {cluster: unit}}]\n"
        f"clusters: [{{name: unit, cluster: {{server: {server}}}}}]\n",
        encoding="utf-8",
    )


class ProcessSocket:
    """A v5 peer executing fixture commands in the staged tree, with optional reply loss."""

    def __init__(self, socket: Script, cluster: WorkflowCluster) -> None:
        self.socket = socket
        self.cluster = cluster
        self.header: Header | None = None

    async def receive(self) -> bytes | None:
        return await self.socket.receive()

    async def send(self, message: bytes) -> None:
        if message != b"\xff\0":
            await self.socket.send(message)
            if message.startswith(b"\0Q"):
                self.header = self.cluster.headers[-1]
            return
        assert self.header is not None
        argv = self.header["argv"]
        assert argv[:2] == [sys.executable, "-I"] and not self.header["has_stdin"]
        cwd = PurePosixPath(self.header["cwd"]).relative_to("/workspace")
        assert ".." not in cwd.parts
        if self.cluster.pair:
            if len(self.cluster.starts) == 2:
                self.cluster.both.set()
            with anyio.fail_after(10):
                await self.cluster.both.wait()
        with anyio.fail_after(10):
            result = await anyio.run_process(
                argv, cwd=self.cluster.volume / "tree" / cwd, env=self.header["env"], check=False
            )
        out, err = result.stdout, result.stderr
        peer = self.socket.p
        packet = peer.control(b"S")
        if out:
            packet += frame(b"O", out)
        if err:
            packet += frame(b"E", err)
        if argv[-1] not in self.cluster.lose:
            packet += peer.control(
                b"Z",
                returncode=result.returncode,
                stdout_bytes=len(out),
                stdout_sha256=sha256(out).hexdigest(),
                stderr_bytes=len(err),
                stderr_sha256=sha256(err).hexdigest(),
            )
        peer.queue.put_nowait(b"\1" + packet)
        peer.queue.put_nowait(SUCCESS)
        peer.queue.put_nowait(None)


class WorkflowCluster(Cluster):
    """Keep API resources and observable file effects across fresh engine instances."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.target = kubernetes_api.local_target("dev", "jobs")
        self.lose: set[str] = set()
        self.pair = False
        self.both = anyio.Event()
        self.connections = 0

    async def connect(self, context: str, namespace: str) -> api.KubernetesClient:
        self.connections += 1
        return await super().connect(context, namespace)

    @asynccontextmanager
    async def exec(self, request: api.Exec) -> AsyncIterator[api.Socket]:
        async with super().exec(request) as socket:
            yield ProcessSocket(socket, self) if isinstance(socket, Script) else socket

    @property
    def operations(self) -> list[str]:
        return [r.command[-1] for r in self.execs]


@pytest.fixture
async def cluster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WorkflowCluster:
    path = tmp_path / "cluster.yaml"
    kubeconfig(path)
    monkeypatch.setenv("KUBECONFIG", str(path))
    client = WorkflowCluster(tmp_path)
    monkeypatch.setattr(kubernetes_api, "connect", client.connect)
    return client


class Run:
    """Build independent engines over the same files; keep each event stream separate."""

    def __init__(self, root: Path, environment: str = ENVIRONMENT) -> None:
        self.path = root / "workflow.yaml"
        self.environment = root / "env.yaml"
        self.environment.write_text(environment, encoding="utf-8")
        self.events: list[WorkflowEvent] = []

    def engine(
        self, run_id: str = "Workflow_1", files: OciWorkflowFiles | None = None
    ) -> WorkflowEngine:
        emitter = WorkflowEventEmitter()
        self.events = []
        emitter.subscribe(self.events.append)
        path = files.entrypoint if files else self.path
        return WorkflowEngine(
            ConfigLoader(oci_files=files).load(path),
            workflow_path=path,
            execution_environment=resolve_environment(
                str(self.environment), workflow_dir=path.parent
            ),
            event_emitter=emitter,
            run_context=RunContext(run_id=run_id),
            oci_files=files,
        )

    def event(self, kind: str) -> WorkflowEvent:
        (event,) = [e for e in self.events if e.type == kind]
        return event

    def checkpoint(self) -> CheckpointData:
        return CheckpointManager.load_checkpoint(Path(self.event("checkpoint_saved").data["path"]))


def script(program: str, arg: str = "one", profile: str = "remote") -> str:
    return (
        "- name: step\n  type: script\n"
        f"  execution: {{profile: {profile}}}\n  command: {json.dumps(sys.executable)}\n"
        f"  args: {json.dumps(['-I', '-c', program, arg])}\n"
        "  routes: [{to: $end}]\n"
    )


def root_yaml(policy: str = "on-failure", restart: str = "rerun") -> str:
    return (
        "workflow:\n  name: root\n  entry_point: step\n"
        f"  workspace: {{persistence: {policy}}}\n  defaults: {{restart: {{mode: {restart}}}}}\n"
        "agents:\n"
    )


@pytest.fixture
def late_child(monkeypatch: pytest.MonkeyPatch) -> None:
    hide_child_placement(monkeypatch)


def hide_child_placement(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hide child placement only; collect the real closure and retain its digest."""
    from conductor.bundle.collector import _WorkflowNode
    from conductor.engine.run_manifest import RunPreflight

    nodes = RunPreflight.nodes

    def root_only(snapshot: RunPreflight) -> tuple[_WorkflowNode, ...]:
        return nodes.__get__(snapshot)[:1]

    monkeypatch.setattr(RunPreflight, "nodes", property(root_only))


@pytest.mark.usefixtures("late_child")
async def test_concurrent_late_children_keep_only_known_output(
    tmp_path: Path, cluster: WorkflowCluster
) -> None:
    # Requirement: two concurrent children share one PVC; a lost reply only fails its own key.
    run = Run(tmp_path)
    run.path.write_text(
        """workflow:
  name: root
  entry_point: batch
  workspace: {persistence: on-failure}
  input: {items: {type: array}}
agents: []
for_each:
- name: batch
  type: for_each
  source: workflow.input.items
  as: item
  key_by: id
  failure_mode: continue_on_error
  agent:
    name: each
    type: workflow
    workflow: ./nested/child.yaml
    input_mapping: {key: '{{ item.id }}'}
  routes: [{to: $end}]
output: {winner: '{{ batch.outputs.good.key }}'}
""",
        encoding="utf-8",
    )
    child = tmp_path / "nested/child.yaml"
    child.parent.mkdir()
    child.write_text(
        "workflow: {name: child, entry_point: step, input: {key: {type: string}}}\nagents:\n"
        + script(
            "import pathlib,sys; k=sys.argv[-1]; pathlib.Path(k).write_text(k); print(k)",
            "{{ workflow.input.key }}",
        )
        + "output: {key: '{{ step.output.stdout | trim }}'}\n",
        encoding="utf-8",
    )
    cluster.pair = True
    cluster.lose.add("lost")
    engine = run.engine()
    result = await engine.run({"items": [{"id": "lost"}, {"id": "good"}]})
    assert result == {"winner": "good"}
    group = engine.context.agent_outputs["batch"]
    assert group["outputs"] == {"good": {"key": "good"}}
    assert list(group["errors"]) == ["lost"]
    error = group["errors"]["lost"]
    assert set(error) == {"item_key", "exception_type", "message", "suggestion"}
    assert error["item_key"] == "lost" and "may have run" in error["message"]
    assert cluster.both.is_set() and cluster.operations == ["stage", "run", "run"]
    assert cluster.starts == ["first", "first"]
    assert (cluster.volume / "tree/main/lost").read_text() == "lost"
    assert [item["kind"] for item in cluster.creates].count("PersistentVolumeClaim") == 1
    assert cluster.deletes[-1][1] == "uid-1" and not cluster.objects


async def test_composed_oci_uses_projected_child_and_root_base(
    tmp_path: Path, cluster: WorkflowCluster
) -> None:
    # Requirement: child file paths point into its artifact, but cwd uses the root run base.
    root, child = "oci://registry.example/root:v1", "oci://registry.example/child:v1"
    parent = publish_artifact(
        "parent",
        authored_steps=(
            f"- {{name: step, type: workflow, workflow: '{child}', routes: [{{to: $end}}]}}\n"
        ),
        children=(child,),
    )
    leaf = publish_artifact(
        "leaf",
        authored_steps=script(
            "import pathlib; print(pathlib.Path('start.yaml').read_text())", "{{ workflow.file }}"
        ),
    )
    files = OciWorkflowFiles(publish_composition(root, {root: parent, child: leaf}))
    run = Run(tmp_path)
    engine = run.engine(files=files)
    assert await engine.run({}) == {"branch": "parent"}
    (header,) = cluster.headers
    assert header["cwd"] == "/workspace/main"
    prefix = leaf.pulled.manifest_digest.removeprefix("sha256:")
    assert header["argv"][-1] == f"/workspace/oci/{prefix}/main/start.yaml"
    assert "parent" in run.event("script_completed").data["stdout"]
    assert engine._run_bundle and engine._run_bundle.digest == files.source.identity.bundle_digest
    assert cluster.operations == ["stage", "run"] and not cluster.objects


async def test_oci_external_child_refused_before_cluster(
    tmp_path: Path, cluster: WorkflowCluster
) -> None:
    # Requirement: a path registry outside the verified projection cannot use the root PVC.
    from conductor.registry.config import add_registry

    add_registry("external", str(tmp_path))
    (tmp_path / "index.yaml").write_text("workflows: {leaf: {path: child.yaml}}", encoding="utf-8")
    (tmp_path / "child.yaml").write_text(
        "workflow: {name: leaf, entry_point: step}\nagents:\n" + script("print(1)"),
        encoding="utf-8",
    )
    artifact = publish_artifact(
        "parent",
        authored_steps=(
            "- {name: step, type: workflow, workflow: 'leaf@external', routes: [{to: $end}]}\n"
        ),
    )
    engine = Run(tmp_path).engine(files=OciWorkflowFiles(artifact.select()))
    with pytest.raises(
        (ConfigurationError, ExecutionError), match="cannot map into the OCI workspace"
    ):
        await engine.run({})
    assert cluster.connections == 0 and not cluster.log


@pytest.mark.parametrize("reuse", [False, True])
async def test_new_generation_without_consumer_never_allocates(
    tmp_path: Path, cluster: WorkflowCluster, reuse: bool
) -> None:
    # Requirement: a backend registered by an earlier generation is not a consumer or history.
    run = Run(tmp_path)
    run.path.write_text(root_yaml() + script("print(1)"), encoding="utf-8")
    engine = run.engine()
    await engine.run({})
    assert cluster.starts == ["first"] and not cluster.objects
    run.path.write_text(
        root_yaml() + "- {name: step, type: set, value: '{{ missing }}'}\n", encoding="utf-8"
    )
    if reuse:
        new = ConfigLoader().load(run.path)
        engine.config.agents[:] = new.agents
    else:
        engine = run.engine()
    before = cluster.connections
    with pytest.raises(TemplateError):
        await engine.run({})
    saved = run.checkpoint()
    assert saved.workspace and saved.workspace["executed_backends"] == []
    assert (
        saved.workspace["identities"] == {}
        and saved.workspace["kubernetes_target"] == cluster.target
    )
    assert cluster.connections == before and not cluster.objects


EFFECT: Final = (
    "from pathlib import Path; import sys; f=Path('effect'); "
    "old=f.read_text() if f.exists() else 'empty'; "
    "print(old); f.write_text(old+'!') if sys.argv[-1]=='write' else None"
)


@pytest.mark.parametrize("arg", ["write", "read"])
@pytest.mark.parametrize("restart", ["rerun", "fail"])
async def test_lost_reply_is_unknown_until_explicit_resume(
    cluster: WorkflowCluster, arg: str, restart: str, caplog: pytest.LogCaptureFixture
) -> None:
    # Requirement: losing Z after G must not route partial output or automatically repeat effects.
    run = Run(cluster.volume.parent)
    run.path.write_text(
        root_yaml(restart=restart)
        + script(EFFECT, arg)
        + "output: {prior: '{{ step.output.stdout | trim }}'}\n",
        encoding="utf-8",
    )
    cluster.lose.add(arg)
    engine = run.engine()
    with pytest.raises(ExecutionError, match="step.*may have run") as raised:
        await engine.run({})
    assert raised.value.suggestion and "before retrying" in raised.value.suggestion
    failed = run.event("script_failed")
    assert "may have run" in failed.data["message"]
    assert not {"exit_code", "stdout", "stderr"}.intersection(failed.data)
    assert not any(
        e.type in {"script_completed", "route_taken", "workflow_completed"} for e in run.events
    )
    assert run.event("workflow_failed").data["agent_name"] == "step"
    cp = run.checkpoint()
    assert cp.trigger == "failure" and cp.current_agent == "step"
    assert "step" not in cp.context["agent_outputs"]
    assert cp.workspace and cp.workspace["executed_backends"] == ["kubernetes"]
    assert cp.workspace["kubernetes_target"] == cluster.target
    assert cp.resume_contract and cp.resume_contract["bundle_digest"]
    (pvc,) = cluster.objects
    assert cp.workspace["kubernetes_reservation"] == pvc
    identity = cp.workspace["identities"]["kubernetes"]
    assert json.loads(identity["location"])["uid"] == cluster.objects[pvc]["metadata"]["uid"]
    assert cluster.operations == ["stage", "run"] and cluster.starts == ["first"]
    annotations = cluster.creates[-1]["metadata"]["annotations"]
    assert isinstance(annotations, dict)
    attempt = annotations["io.conductor.attempt_id"]
    assert cp.interrupted_step == {"name": "step", "status": "unknown", "attempt_id": attempt}
    effect = cluster.volume / "tree/main/effect"
    assert effect.exists() is (arg == "write")
    prior = "empty!" if arg == "write" else "empty"
    if effect.exists():
        assert effect.read_text() == prior
    cluster.lose.clear()
    resumed = run.engine()
    restore(resumed, cp)
    before = cluster.connections
    if restart == "fail":
        with pytest.raises(CheckpointError, match="restart.mode: fail"):
            await resumed.resume(cp.current_agent, checkpoint=cp)
        assert cluster.connections == before and cluster.starts == ["first"]
        assert list(cluster.objects) == [pvc]
    else:
        with caplog.at_level("INFO"):
            assert await resumed.resume(cp.current_agent, checkpoint=cp) == {"prior": prior}
        assert "Resuming interrupted step 'step' at least once" in caplog.text
        assert "legacy current_agent" not in caplog.text
        assert cluster.operations == ["stage", "run", "verify", "run"]
        assert cluster.starts == ["first", "first"] and not cluster.objects
        again = cluster.creates[-1]["metadata"]["annotations"]
        assert isinstance(again, dict) and again["io.conductor.attempt_id"] != attempt
        assert run.event("script_completed").data["exit_code"] == 0
        assert run.event("workflow_started").data["run_id"] == cp.run_id


async def test_not_found_before_go_hides_command_and_directory(cluster: WorkflowCluster) -> None:
    # Requirement: pre-G refusal gives image guidance, not a local start failure or dispatch.
    cluster.modes["first"] = "missing-tool"
    run = Run(cluster.volume.parent)
    run.path.write_text(
        root_yaml()
        + """- name: step
  type: script
  execution: {profile: remote}
  command: private-command
  working_dir: private-directory
  routes: [{to: $end}]
""",
        encoding="utf-8",
    )
    with pytest.raises(ExecutionError, match="step.*image") as raised:
        await run.engine().run({})
    exc = raised.value
    assert exc.suggestion and "PATH" in exc.suggestion and "image" in exc.suggestion
    assert exc.__cause__ is None
    message = f"{exc} {exc.suggestion} {run.event('script_failed').data}"
    assert all(
        value not in message for value in ("private-command", "private-directory", "Windows")
    )
    cp = run.checkpoint()
    assert cp.workspace and cp.workspace["executed_backends"] == []
    assert not cluster.starts and cluster.operations == ["stage", "run"]


@pytest.mark.parametrize("damage", ["uid", "marker", "identity", "environment", "source"])
async def test_stale_resume_never_replaces_files(cluster: WorkflowCluster, damage: str) -> None:
    # Requirement: stale identity, content or publication cannot authorize a second stage.
    run = Run(cluster.volume.parent)
    asset = run.path.with_name("data.txt")
    asset.write_text("original", encoding="utf-8")
    run.path.write_text(
        root_yaml().replace("agents:", "  bundle: {assets: [data.txt]}\nagents:")
        + script(EFFECT, "write"),
        encoding="utf-8",
    )
    cluster.lose.add("write")
    with pytest.raises(ExecutionError, match="may have run"):
        await run.engine().run({})
    cp = run.checkpoint()
    assert cp.workspace
    (pvc,) = cluster.objects
    if damage == "uid":
        cluster.objects[pvc]["metadata"]["uid"] = "replacement"
    if damage == "identity":
        cp.workspace["identities"].clear()
    if damage == "marker":
        (cluster.volume / ".conductor-staged").rename(cluster.volume / "previous")
    if damage == "environment":
        run.environment.write_text(ENVIRONMENT.replace("1Gi", "2Gi"), encoding="utf-8")
    if damage == "source":
        asset.write_text("changed", encoding="utf-8")
    before = list(cluster.log)
    resumed = run.engine()
    restore(resumed, cp)
    reason = {
        "identity": "missing an identity",
        "source": "bundle_digest mismatch",
        "environment": "environment_digest mismatch",
        "uid": "verify ownership",
        "marker": "workspace|ownership",
    }[damage]
    with pytest.raises(
        (CheckpointError, WorkspaceAttachError, ConfigurationError, ExecutionError), match=reason
    ):
        await resumed.resume(cp.current_agent, checkpoint=cp)
    assert (cluster.volume / "tree/main/effect").read_text() == "empty!"
    assert cluster.starts == ["first"] and list(cluster.objects) == [pvc]
    assert cluster.operations == ["stage", "run"] + (["verify"] if damage == "marker" else [])
    if damage != "marker":
        assert all(op in {"get", "close", "list"} for op, _ in cluster.log[len(before) :])
    if damage not in {"uid", "marker"}:
        assert cluster.log == before


async def test_exit_three_routes_json_and_shares_workspace(cluster: WorkflowCluster) -> None:
    # Requirement: stderr stays separate, and a second profile reads the first one's new file.
    run = Run(cluster.volume.parent)
    first = script(
        "import pathlib,sys; pathlib.Path('result').write_text('kept'); "
        "print('{\"ok\": true}'); sys.stderr.buffer.write(b'[red]warning\\n'); sys.exit(3)"
    )
    first = first.replace("[{to: $end}]", "[{to: read, when: 'exit_code == 3 and ok'}, {to: $end}]")
    second = script("from pathlib import Path; print(Path('result').read_text())", profile="other")
    run.path.write_text(
        root_yaml("durable")
        + first
        + second.replace("name: step", "name: read")
        + "output: {result: '{{ read.output.stdout | trim }}'}\n",
        encoding="utf-8",
    )
    engine = run.engine()
    assert await engine.run({}) == {"result": "kept"}
    output = engine.context.agent_outputs["step"]
    assert (
        output["ok"] is True and output["exit_code"] == 3 and output["stderr"] == "[red]warning\n"
    )
    assert cluster.operations == ["stage", "run", "run"] and cluster.starts == ["first", "second"]
    (pvc,) = cluster.objects.values()
    annotations = pvc["metadata"]["annotations"]
    assert isinstance(annotations, dict) and annotations["io.conductor.state"] == "idle"
    system = run.event("workflow_started").data["system"]
    assert engine._run_bundle and system["bundle"]["digest"] == engine._run_bundle.digest


async def test_ephemeral_replaces_storage_on_resume(cluster: WorkflowCluster) -> None:
    # Requirement: ephemeral resume uses new storage, not a retained lease or stale bytes.
    run = Run(cluster.volume.parent)
    run.path.write_text(
        root_yaml("ephemeral")
        + script(EFFECT, "write")
        + "output: {prior: '{{ step.output.stdout | trim }}'}\n",
        encoding="utf-8",
    )
    cluster.lose.add("write")
    with pytest.raises(ExecutionError, match="may have run"):
        await run.engine().run({})
    cp = run.checkpoint()
    assert cp.workspace is None and not cluster.objects
    old = cluster.volume.rename(cluster.volume.with_name("retired"))
    cluster.volume.mkdir()
    cluster.lose.clear()
    resumed = run.engine()
    restore(resumed, cp)
    assert await resumed.resume(cp.current_agent, checkpoint=cp) == {"prior": "empty"}
    assert (old / "tree/main/effect").read_text() == "empty!"
    assert cluster.operations == ["stage", "run", "stage", "run"]
    first, second = [
        r["metadata"]["name"] for r in cluster.creates if r["kind"] == "PersistentVolumeClaim"
    ]
    assert first != second and not cluster.objects


async def test_explicit_failure_removes_on_failure_storage(cluster: WorkflowCluster) -> None:
    # Requirement: terminate: failed is not resumable and cannot retain on-failure storage.
    run = Run(cluster.volume.parent)
    run.path.write_text(
        root_yaml()
        + script("print(1)").replace("$end", "stop")
        + "- {name: stop, type: terminate, status: failed, reason: stopped}\n",
        encoding="utf-8",
    )
    with pytest.raises(WorkflowTerminated):
        await run.engine().run({})
    assert run.event("workflow_failed").data["is_explicit"]
    assert not any(e.type == "checkpoint_saved" for e in run.events)
    assert cluster.starts == ["first"] and not cluster.objects


async def cancel_at_dispatch(engine: WorkflowEngine, gate: Barrier) -> None:
    """Cancel the owner after G, before the peer can return a result."""
    async with timeout(15):
        task = create_task(engine.run({}))
        try:
            await gate.entered.wait()
        finally:
            task.cancel()
            with pytest.raises(CancelledError):
                await task


@pytest.mark.parametrize("writable", [False, True])
async def test_dashboard_stop_preserves_owner_or_warns(
    cluster: WorkflowCluster, caplog: pytest.LogCaptureFixture, writable: bool
) -> None:
    # Requirement: repeated Stop after dispatch retains the original owner or gives safe guidance.
    run = Run(cluster.volume.parent)
    run.path.write_text(root_yaml() + script("print(1)"), encoding="utf-8")
    engine = run.engine()
    await cancel_at_dispatch(engine, cluster.block("first:G"))
    if not writable:
        directory = cluster.volume.parent / "conductor/checkpoints"
        directory.parent.mkdir(exist_ok=True)
        directory.touch(exist_ok=False)
    path = engine.handle_dashboard_stop("Stopped")
    assert engine.handle_dashboard_stop("Stopped") == path
    failed = run.event("workflow_failed").data
    assert failed["stopped_by_user"] and cluster.starts == ["first"]
    (pvc,) = cluster.objects.values()
    if writable:
        cp = run.checkpoint()
        assert path and cp.workspace and cp.workspace["executed_backends"] == ["kubernetes"]
        identity = cp.workspace["identities"]["kubernetes"]
        assert identity["backend"] == "kubernetes" and identity["lease_id"] == cp.run_id
        assert (
            identity["incarnation"]
            and json.loads(identity["location"])["uid"] == pvc["metadata"]["uid"]
        )
    else:
        assert path is None and failed["checkpoint_unavailable_reason"]
        assert (
            "Kubernetes" in caplog.text
            and "owner" in caplog.text
            and "docker volume rm" not in caplog.text
        )


@pytest.mark.parametrize("cleanup_error", [False, True])
async def test_mixed_child_shares_json_not_files(
    cluster: WorkflowCluster, caplog: pytest.LogCaptureFixture, cleanup_error: bool
) -> None:
    # Requirement: mixed workspaces warn; failed coordinated release is terminal.
    run = Run(cluster.volume.parent)
    run.path.write_text(
        root_yaml()
        + script(
            "from pathlib import Path; Path('private').touch(); print('shared')", profile="host"
        ).replace("$end", "call")
        + """- name: call
  type: workflow
  workflow: ./child.yaml
  input_mapping: {value: '{{ step.output.stdout | trim }}'}
  routes: [{to: $end}]
output: {observed: '{{ call.output.observed }}'}
""",
        encoding="utf-8",
    )
    run.path.with_name("child.yaml").write_text(
        "workflow: {name: child, entry_point: step, input: {value: {type: string}}}\nagents:\n"
        + script(
            "import sys,pathlib; print(sys.argv[-1], pathlib.Path('private').exists())",
            "{{ workflow.input.value }}",
        )
        + "output: {observed: '{{ step.output.stdout | trim }}'}\n",
        encoding="utf-8",
    )
    if cleanup_error:
        cluster.errors["delete:persistentvolumeclaims"] = api.UncertainWrite()
        with pytest.raises(ExecutionError, match="cleanup is unconfirmed"):
            await run.engine().run({})
        assert run.event("workflow_failed").data["error_type"] == "ExecutionError"
        assert len(cluster.objects) == 1
    else:
        assert await run.engine().run({}) == {"observed": "shared False"}
        assert not cluster.objects
    assert "local/Kubernetes" in caplog.text and "no filesystem synchronization" in caplog.text
    assert cluster.starts == ["first"]


async def test_offline_unused_profile_and_missing_extra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: no kubeconfig or SDK is needed until a real Kubernetes consumer is reached.
    from importlib.util import find_spec

    monkeypatch.setenv("KUBECONFIG", str(tmp_path / "absent"))
    run = Run(tmp_path)
    run.path.write_text(
        root_yaml()
        + script("print('local')", profile="host")
        + "output: {value: '{{ step.output.stdout | trim }}'}\n",
        encoding="utf-8",
    )
    assert await run.engine().run({}) == {"value": "local"}
    if find_spec("kr8s") is None:
        run.path.write_text(root_yaml("ephemeral") + script("print(1)"), encoding="utf-8")
        with pytest.raises((ConfigurationError, ExecutionSpecError), match="Install Kubernetes"):
            await run.engine().run({})


SECRET_ENV: Final = (
    ENVIRONMENT + "secrets: {key: {source: {env: FIXTURE_INPUT}, allow: [script]}}\n"
)
DELIVERY: Final = "{profile: remote, secrets: [{ref: key, scope: script, delivery: {env: DEST}}]}"


@pytest.mark.parametrize("bad", ["profile", "allow", "missing", "profile-env", "step-env"])
async def test_invalid_profile_or_delivery_never_connects(
    cluster: WorkflowCluster, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    # Requirement: refused delivery or placement must not even open the API client.
    monkeypatch.setenv("FIXTURE_INPUT", os.urandom(16).hex())
    env = SECRET_ENV
    step = script("print(1)").replace("{profile: remote}", DELIVERY)
    if bad == "profile":
        step = step.replace("profile: remote", "profile: absent")
    if bad == "allow":
        env = env.replace("[script]", "[mcp]")
    if bad == "missing":
        monkeypatch.delenv("FIXTURE_INPUT")
    if bad == "profile-env":
        env = env.replace("image: first", "image: first, env: {DEST: duplicate}")
    if bad == "step-env":
        step += "  env: {DEST: duplicate}\n"
    run = Run(cluster.volume.parent, env)
    run.path.write_text(root_yaml() + step, encoding="utf-8")
    with pytest.raises(ConfigurationError, match="(?i)secret|profile|delivery"):
        await run.engine().run({})
    assert cluster.connections == 0 and not cluster.log


async def test_only_declared_delivery_reaches_script(
    cluster: WorkflowCluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: literal env, no inherited CLI variables, secret redaction through failure sinks.
    value = os.urandom(24).hex()
    monkeypatch.setenv("FIXTURE_INPUT", value)
    env = SECRET_ENV.replace("image: first", "image: first, env: {LITERAL: '{{ untouched }}'}")
    run = Run(cluster.volume.parent, env)
    step = script("import os; print(os.environ['DEST'])").replace("{profile: remote}", DELIVERY)
    step = step.replace("$end", "fail")
    run.path.write_text(
        root_yaml() + step + "- {name: fail, type: set, value: '{{ missing }}'}\n", encoding="utf-8"
    )
    with pytest.raises(TemplateError):
        await run.engine().run({})
    (header,) = cluster.headers
    assert header["env"] == {"DEST": value, "LITERAL": "{{ untouched }}"}
    assert value not in repr(cluster.creates) + repr(run.events)
    assert value not in Path(run.event("checkpoint_saved").data["path"]).read_text(encoding="utf-8")
    assert value not in (cluster.volume / ".conductor-staged").read_text(encoding="utf-8")


async def test_dashboard_stop_scrubs_completed_secret_output(
    cluster: WorkflowCluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: cancellation cleanup must not unmask previously completed script output.
    secret = os.urandom(24).hex()
    monkeypatch.setenv("FIXTURE_INPUT", secret)
    run = Run(cluster.volume.parent, SECRET_ENV)
    step = script("import os; print(os.environ['DEST'])").replace("{profile: remote}", DELIVERY)
    run.path.write_text(
        root_yaml()
        + step.replace("$end", "waiter")
        + script("print(0)", profile="other").replace("name: step", "name: waiter"),
        encoding="utf-8",
    )
    engine = run.engine()
    await cancel_at_dispatch(engine, cluster.block("second:G"))
    path = engine.handle_dashboard_stop("Stopped")
    assert path and secret not in path.read_text(encoding="utf-8")
    assert secret not in repr(run.events)
    assert run.checkpoint().current_agent == "waiter"


async def test_known_child_without_secret_never_connects(
    cluster: WorkflowCluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: a known child with an undeliverable secret cannot allocate a root PVC.
    monkeypatch.delenv("FIXTURE_INPUT", raising=False)
    run = Run(cluster.volume.parent, SECRET_ENV)
    run.path.write_text(
        root_yaml() + "- {name: step, type: workflow, workflow: ./child.yaml}\n", encoding="utf-8"
    )
    run.path.with_name("child.yaml").write_text(
        "workflow: {name: child, entry_point: step}\nagents:\n"
        + script("print(0)").replace("{profile: remote}", DELIVERY),
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="FIXTURE_INPUT"):
        await run.engine().run({})
    assert cluster.connections == 0 and not cluster.log


@pytest.mark.parametrize("resume", [False, True], ids=["run", "resume"])
@pytest.mark.parametrize(
    "case",
    [
        (script("print(0)", profile="unknownprofile"), "unknownprofile"),
        ("- {name: step, prompt: hi, execution: {profile: remote}}\n", "without agent capability"),
        (script("print(0)").replace("{profile: remote}", DELIVERY), "FIXTURE_INPUT"),
    ],
    ids=["profile", "agent", "delivery"],
)
async def test_invalid_known_child_blocks_ephemeral_parent(
    cluster: WorkflowCluster, case: tuple[str, str], resume: bool
) -> None:
    # Requirement: reject known child placement and delivery before the parent's first API call.
    child, reason = case
    run = Run(cluster.volume.parent, SECRET_ENV)
    run.path.with_name("child.yaml").write_text(
        "workflow: {name: child, entry_point: step}\nagents:\n" + child, encoding="utf-8"
    )
    run.path.write_text(
        root_yaml("ephemeral")
        .replace("entry_point: step", "entry_point: start")
        .replace("agents:", "  runtime: {checkpoint: {every_agent: true}}\nagents:")
        + "- {name: start, type: set, value: ready, routes: [{to: step}]}\n"
        + script(EFFECT, "write").replace("$end", "call")
        + "- {name: call, type: workflow, workflow: ./child.yaml}\n",
        encoding="utf-8",
    )
    with pytest.MonkeyPatch.context() as env:
        env.delenv("FIXTURE_INPUT", raising=False)
        if resume:
            # Only the seed sees a late child. Resume sees the same bytes and full inventory.
            with env.context() as seed:
                hide_child_placement(seed)
                seed_root = cluster.volume.with_name("seed")
                seed_root.mkdir()
                previous = WorkflowCluster(seed_root)
                seed.setattr(kubernetes_api, "connect", previous.connect)
                await cancel_at_dispatch(run.engine(), previous.block("first:G"))
            cp = CheckpointManager.load_checkpoint(saved(run, "periodic", "step"))
            assert cp.context["agent_outputs"] == {"start": "ready"}
            engine = run.engine()
            restore(engine, cp)
            entry = engine.resume(cp.current_agent, checkpoint=cp)
        else:
            entry = run.engine().run({})
        with pytest.raises(ConfigurationError, match=reason):
            await entry
    assert cluster.connections == 0 and not cluster.log
    assert not cluster.execs and not cluster.starts
    assert not (cluster.volume / "tree/main/effect").exists()


@pytest.fixture
def late(
    cluster: WorkflowCluster, late_child: None, monkeypatch: pytest.MonkeyPatch
) -> WorkflowCluster:
    monkeypatch.setenv("KB_FIRST", "go")
    monkeypatch.setenv("KB_NEXT", "finish")
    return cluster


def late_run(client: WorkflowCluster, policy: str = "durable") -> Run:
    run = Run(client.volume.parent)
    run.path.with_name("data.txt").write_text("original", encoding="utf-8")
    run.path.write_text(
        root_yaml(policy).replace(
            "agents:",
            "  runtime: {checkpoint: {every_agent: true, keep_last: 20}}\n"
            "  bundle: {assets: [data.txt]}\nagents:",
        )
        + """- {name: step, type: set, value: ready, routes: [{to: guard}]}
- {name: guard, type: set, value: '${KB_FIRST}', routes: [{to: call}]}
- name: call
  type: workflow
  workflow: ./child.yaml
  routes: [{to: decide, when: "prior == 'empty'"}, {to: $end}]
- name: decide
  type: set
  values: {action: '${KB_NEXT}'}
  routes: [{to: call, when: "action == 'again'"}, {to: $end}]
output: {prior: '{{ call.output.prior }}'}
""",
        encoding="utf-8",
    )
    run.path.with_name("child.yaml").write_text(
        "workflow: {name: child, entry_point: step}\nagents:\n"
        + script(EFFECT, "write")
        + "output: {prior: '{{ step.output.stdout | trim }}'}\n",
        encoding="utf-8",
    )
    return run


def saved(run: Run, trigger: str, step: str = "call") -> Path:
    (path,) = [
        Path(e.data["path"])
        for e in run.events
        if e.type == "checkpoint_saved"
        and e.data["trigger"] == trigger
        and e.data["agent_name"] == step
    ]
    return path


async def recover(run: Run, path: Path, root: str = "Workflow_1") -> str:
    cp = CheckpointManager.load_checkpoint(path)
    engine = run.engine(root)
    restore(engine, cp)
    result = await engine.resume(cp.current_agent, checkpoint=cp)
    return result["prior"]


@pytest.fixture(params=["on-failure", "durable"])
def retained_run(
    late: WorkflowCluster, request: pytest.FixtureRequest
) -> tuple[WorkflowCluster, str]:
    return late, request.param


@pytest.mark.parametrize("route", ["again", "finish", "changed"])
async def test_late_resume_retained(
    retained_run: tuple[WorkflowCluster, str], monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    # Requirement: even a second interruption before re-entry preserves the original workspace.
    late, policy = retained_run
    run = late_run(late, policy)
    monkeypatch.setenv("KB_NEXT", "{{ missing }}")
    with pytest.raises(TemplateError):
        await run.engine().run({})
    first = saved(run, "failure", "decide")
    cp = CheckpointManager.load_checkpoint(first)
    assert cp.workspace and cp.workspace["executed_backends"] == ["kubernetes"]
    assert cp.resume_contract and cp.resume_contract["bundle_digest"]
    name = cp.workspace["kubernetes_reservation"]
    identity = cp.workspace["identities"]["kubernetes"]
    uid = json.loads(identity["location"])["uid"]
    assert late.objects[name]["metadata"]["uid"] == uid
    marker = late.volume / ".conductor-staged"
    original = marker.read_bytes()
    effect = late.volume / "tree/main/effect"
    assert effect.read_text() == "empty!"
    with pytest.raises(TemplateError):
        await recover(run, first)
    second = saved(run, "failure", "decide")
    assert first != second
    for path in (saved(run, "periodic", "decide"), second):
        new = CheckpointManager.load_checkpoint(path)
        assert new.workspace == cp.workspace and new.resume_contract == cp.resume_contract
    monkeypatch.setenv("KB_NEXT", route)
    if route == "changed":
        run.path.with_name("data.txt").write_text("different", encoding="utf-8")
        before = deepcopy(late.objects), list(late.log)
        with pytest.raises(CheckpointError, match="bundle_digest"):
            await recover(run, second)
        assert (late.objects, late.log) == before
    else:
        assert await recover(run, second) == ("empty!" if route == "again" else "empty")
    assert late.operations == ["stage", "run"] + (["verify", "run"] if route == "again" else [])
    assert [o["kind"] for o in late.creates].count("PersistentVolumeClaim") == 1
    assert marker.read_bytes() == original
    assert effect.read_text() == ("empty!!" if route == "again" else "empty!")
    if policy == "on-failure" and route != "changed":
        assert not late.objects and late.deletes[-1][:2] == (name, uid)
    else:
        (pvc,) = late.objects.values()
        assert pvc["metadata"]["uid"] == uid
        annotations = pvc["metadata"]["annotations"]
        assert isinstance(annotations, dict) and annotations["io.conductor.state"] == "idle"
    assert not workspace_claim_path(cp.run_id).exists()


def early_file(run: Run, target: str | None) -> Path:
    path = saved(run, "periodic", "guard")
    early = CheckpointManager.load_checkpoint(path)
    assert early.trigger == "periodic" and early.current_agent == "guard"
    assert early.context["agent_outputs"] == {"step": "ready"}
    assert early.run_id == "Workflow_1"
    assert early.resume_contract and early.resume_contract["bundle_digest"] is None
    assert early.workspace and early.workspace["kubernetes_target"] == target
    assert early.workspace["kubernetes_reservation"] == reservation_name(early.run_id)
    assert early.workspace["identities"] == {} and early.workspace["executed_backends"] == []
    return path


@pytest.mark.parametrize("case", ["empty", "active", "idle", "redirect", "null", "absent"])
async def test_late_resume_before_first_lease(
    retained_run: tuple[WorkflowCluster, str], monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # Requirement: a pre-lease periodic save never authorizes adoption or target substitution.
    late, policy = retained_run
    run = late_run(late, policy)
    original_config = os.environ["KUBECONFIG"]
    snapshot: dict[str, Record] = {}

    # Keep the API state before finalization, but let the real engine release its local claim.
    def capture(event: WorkflowEvent) -> None:
        if event.type == "checkpoint_saved" and event.data["agent_name"] == "decide":
            snapshot.update(deepcopy(late.objects))

    if case in {"empty", "null"}:
        monkeypatch.setenv("KB_FIRST", "{{ missing }}")
    if case == "null":
        monkeypatch.setenv("KUBECONFIG", str(run.path.with_name("absent")))
    monkeypatch.setenv("KB_NEXT", "{{ missing }}")
    engine = run.engine()
    assert engine._event_emitter
    engine._event_emitter.subscribe(capture)
    with pytest.raises(TemplateError):
        await engine.run({})
    pin = None if case == "null" else late.target
    early = early_file(run, pin)
    assert not workspace_claim_path("Workflow_1").exists()
    monkeypatch.setenv("KB_FIRST", "go")
    monkeypatch.setenv("KB_NEXT", "finish")
    monkeypatch.setenv("KUBECONFIG", original_config)
    if case == "empty":
        assert not late.log and await recover(run, early) == "empty"
        assert late.operations == ["stage", "run"] and late.starts == ["first"]
        assert late.log.count(("post", reservation_name("Workflow_1"))) == 1
        return
    if case == "absent":
        raw = json.loads(early.read_bytes())
        del raw["workspace"]["kubernetes_target"]
        early = run.path.with_name("legacy.json")
        early.write_text(json.dumps(raw), encoding="utf-8")
        pin = None
    if case != "null":
        (active,) = snapshot.values()
        attrs = active["metadata"]["annotations"]
        assert isinstance(attrs, dict) and attrs["io.conductor.state"] == "active"
        assert late.starts == ["first"] and late.operations == ["stage", "run"]
        if case != "idle":
            late.objects = snapshot
    second = None
    if case == "redirect":
        other = run.path.parent / "other"
        other.mkdir()
        kubeconfig(other / "b.yaml", "https://b.invalid")
        monkeypatch.setenv("KUBECONFIG", str(other / "b.yaml"))
        second = WorkflowCluster(other)
        assert second.target != late.target
        monkeypatch.setattr(kubernetes_api, "connect", second.connect)
    inventory, offset, operations = deepcopy(late.objects), len(late.log), late.operations
    marker = late.volume / ".conductor-staged"
    original = marker.read_bytes() if case != "null" else None
    occupied = case in {"active", "idle"}
    for _ in range(2):
        with pytest.raises(WorkspaceAttachError if occupied else ConfigurationError):
            await recover(run, early)
        early = saved(run, "periodic", "call")
        repeated = CheckpointManager.load_checkpoint(early)
        assert repeated.workspace and repeated.workspace["kubernetes_target"] == pin
        assert repeated.workspace["identities"] == {}
        assert repeated.workspace["executed_backends"] == []
    assert late.objects == inventory and late.operations == operations
    assert all(op in {"get", "close"} for op, _ in late.log[offset:])
    if occupied:
        assert ("get", reservation_name("Workflow_1")) in late.log[offset:]
    else:
        assert not late.log[offset:]
    if second is not None:
        assert not second.objects and not second.log and not second.execs
    if original is not None:
        assert marker.read_bytes() == original
        assert (late.volume / "tree/main/effect").read_text() == "empty!"


@pytest.mark.parametrize("source", ["periodic", "failure", "changed"])
async def test_late_resume_bundle_without_lease(late: WorkflowCluster, source: str) -> None:
    # Requirement: a definitive denial retains the late bundle, not a lease or dispatch.
    run = late_run(late)
    late.errors["post:" + PVC] = api.Forbidden()
    with pytest.raises(WorkspaceAttachError):
        await run.engine().run({})
    assert len(late.creates) == 1 and not late.objects and not late.execs
    assert late.log.count(("post", reservation_name("Workflow_1"))) == 1
    early = early_file(run, late.target)
    failure = saved(run, "failure")
    failed = CheckpointManager.load_checkpoint(failure)
    assert failed.resume_contract and failed.resume_contract["bundle_digest"]
    assert failed.workspace == CheckpointManager.load_checkpoint(early).workspace
    assert not workspace_claim_path(failed.run_id).exists()
    before = list(late.log)
    if source == "changed":
        run.path.with_name("data.txt").write_text("different", encoding="utf-8")
        with pytest.raises(CheckpointError, match="bundle_digest"):
            await recover(run, failure)
        assert late.log == before and not late.execs
    else:
        assert await recover(run, early if source == "periodic" else failure) == "empty"
        (name,) = late.objects
        assert late.log[len(before) :].count(("post", name)) == 1
        assert late.starts == ["first"] and late.operations == ["stage", "run"]
        assert (late.volume / "tree/main/data.txt").read_text() == "original"


def checkpoint_bytes(path: Path) -> set[tuple[Path, bytes]]:
    return {(p, p.read_bytes()) for p in path.parent.glob("*.json")}


async def test_late_resume_unconfirmed(
    late: WorkflowCluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: a lost response fences both saves even after owner death and a current 404.
    class Disconnected(WorkflowCluster):
        """The server keeps processing the original POST after the client disconnects."""

        async def create(self, resource: api.Resource, body: api.Document) -> api.Document:
            group.start_soon(super().create, resource, body)
            await pending.entered.wait()
            raise api.UncertainWrite

    client = Disconnected(late.volume)
    monkeypatch.setattr(kubernetes_api, "connect", client.connect)
    run = late_run(client)
    name = reservation_name("Workflow_1")
    pending = client.block("post:" + PVC)
    with anyio.fail_after(20):
        async with anyio.create_task_group() as group:
            with pytest.raises(WorkspaceAttachError):
                await run.engine().run({})
            early = early_file(run, client.target)
            failure = saved(run, "failure")
            cp = CheckpointManager.load_checkpoint(failure)
            assert cp.workspace and cp.workspace["kubernetes_create_unconfirmed"] is True
            assert not cp.workspace["identities"] and not cp.workspace["executed_backends"]
            claim = workspace_claim_path(cp.run_id)
            data = json.loads(claim.read_bytes())
            assert data["pending_kubernetes_create"] == {"target": client.target, "name": name}
            proc = await anyio.run_process(
                [sys.executable, "-I", "-c", "import os;print(os.getpid())"]
            )
            data["pid"] = int(proc.stdout)
            claim.write_text(json.dumps(data), encoding="utf-8")
            with pytest.raises(api.NotFound):
                await client.get(PVC, name)
            before = checkpoint_bytes(early)
            with pytest.raises(WorkspaceClaimError, match="unconfirmed"):
                await recover(run, early)
            assert json.loads(claim.read_bytes()) == data
            claim.rename(claim.with_suffix(".held"))
            with pytest.raises(CheckpointError, match="unconfirmed"):
                await recover(run, failure)
            assert checkpoint_bytes(early) == before
            assert not claim.exists() and not client.objects
            pending.resume.set()
    assert list(client.objects) == [name] and len(client.creates) == 1
    assert not client.deletes and not client.execs
    assert not any(op == "patch" for op, _ in client.log)


@pytest.mark.parametrize("damage", ["missing", "empty", "invalid", "replaced", "root", "key"])
async def test_late_resume_original_run_id(
    late: WorkflowCluster, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    # Requirement: invalid recovery metadata must fail before even trying an occupied claim.
    run = late_run(late)
    monkeypatch.setenv("KB_FIRST", "{{ missing }}")
    with pytest.raises(TemplateError):
        await run.engine().run({})
    monkeypatch.setenv("KB_FIRST", "go")
    early = early_file(run, late.target)
    raw = json.loads(early.read_bytes())
    root = "workflow_1" if damage in {"root", "replaced"} else "Workflow_1"
    if damage == "missing":
        del raw["run_id"]
    if damage == "key":
        del raw["workspace"]["kubernetes_reservation"]
    if damage in {"empty", "invalid", "replaced"}:
        raw["run_id"] = {"empty": "", "invalid": "[red]id[/red]", "replaced": root}[damage]
    copy = early.with_name("damaged.json")
    copy.write_text(json.dumps(raw), encoding="utf-8")
    before = checkpoint_bytes(copy)
    claim = acquire_workspace_claim(root)
    owner = claim.path.read_bytes()
    try:
        with pytest.raises(CheckpointError, match="run_id|reservation"):
            await recover(run, copy, root)
        assert claim.path.read_bytes() == owner and checkpoint_bytes(copy) == before
        assert not run.events and not late.connections and not late.log and not late.execs
    finally:
        claim.release()
