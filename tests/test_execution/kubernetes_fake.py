"""Test API with conditional mutations, real workspace bytes and a v5 peer."""

from __future__ import annotations

import json
import sys
from asyncio import CancelledError, Event, Queue, create_subprocess_exec, get_running_loop, timeout
from asyncio.subprocess import PIPE
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from copy import deepcopy
from pathlib import Path
from typing import Final, TypedDict

from conductor.execution import kubernetes_client as api
from conductor.execution.kubernetes_pod import RUN_COMMAND
from conductor.execution.types import (
    BundleRef,
    CommandSpec,
    KubernetesRunSpec,
    KubernetesStepSpec,
    RunSpec,
)
from tests.test_execution.test_kubernetes_stream import SUCCESS, Channel, Wire
from tests.test_execution.test_script_stream import frame


class Header(TypedDict):
    argv: list[str]
    env: dict[str, str]
    cwd: str
    has_stdin: bool
    stdin_bytes: int


class Record(TypedDict):
    kind: str
    metadata: dict[str, str | dict[str, str]]
    spec: dict[str, str | list[dict[str, str | dict[str, str]]] | dict[str, dict[str, str]]]
    status: api.Document


PVC: Final = "persistentvolumeclaims"
TARGET: Final = "sha256:" + "1" * 64
BOOT: Final = """
import sys
from pathlib import Path
from conductor.runner.workspace import _main
sys.exit(_main(Path(sys.argv.pop())))
"""


def run_spec(root: Path) -> RunSpec:
    tree = root / "tree/main"
    tree.mkdir(parents=True)
    (root / "bundle.json").write_text('{"entries": []}')
    (tree / "input").write_bytes(b"original")
    return RunSpec(
        "Root_ID",
        bundle=BundleRef("sha256:" + "a" * 64, str(root)),
        workspace_persistence="on-failure",
        kubernetes=KubernetesRunSpec("dev", "jobs", "runner", "1Gi"),
    )


def command(image: str = "first") -> CommandSpec:
    return CommandSpec(
        "tool", inherit_control_environment=False, kubernetes=KubernetesStepSpec(image)
    )


class Barrier:
    def __init__(self) -> None:
        self.entered = Event()
        self.resume = Event()
        self.finish_on_cancel = False

    async def hold(self) -> None:
        self.entered.set()
        try:
            await self.resume.wait()
        except CancelledError:
            if not self.finish_on_cancel:
                raise
            self.resume.set()


class Service:
    """Run the shipped receiver with a private test mount instead of a real PVC."""

    def __init__(self, cluster: Cluster, operation: str) -> None:
        self.cluster = cluster
        self.path = cluster.volume
        self.operation = operation
        self.data = bytearray()
        self.output: Queue[bytes | None] = Queue()

    async def send(self, message: bytes) -> None:
        if message != b"\xff\0":
            assert message[0] == 0
            self.data.extend(message[1:])
            return
        await self.cluster.hit("eof:" + self.operation)
        proc = await create_subprocess_exec(
            sys.executable,
            "-I",
            "-B",
            "-c",
            BOOT,
            self.operation,
            str(self.path),
            stdin=PIPE,
            stdout=PIPE,
            stderr=PIPE,
        )
        try:
            async with timeout(10):
                reply, error = await proc.communicate(bytes(self.data))
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if reply:
            self.output.put_nowait(b"\1" + reply)
        if error:
            self.output.put_nowait(b"\2" + error)
        self.output.put_nowait(SUCCESS if proc.returncode == 0 else b'\3{"status":"Failure"}')
        self.output.put_nowait(None)

    async def receive(self) -> bytes | None:
        return await self.output.get()


class Script(Channel):
    def __init__(self, cluster: Cluster, image: str) -> None:
        super().__init__(Wire(cluster.modes.get(image, "three")))
        self.cluster = cluster
        self.image = image
        self.p.queue.put_nowait(b"\1" + self.p.incoming.pop())

    async def send(self, message: bytes) -> None:
        if message.startswith(b"\0Q"):
            self.cluster.headers.append(json.loads(message[6:]))
        if message.startswith(b"\0G"):
            self.cluster.starts.append(self.image)
        await self.cluster.hit(self.image + ":" + message[1:2].decode())
        if message == b"\xff\0" and self.p.mode == "quiet":
            self.p.queue.put_nowait(b"\1" + self.p.control(b"S"))
            return
        if message == b"\xff\0" and self.p.mode.startswith("rc:"):
            self.p.queue.put_nowait(
                b"\1"
                + self.p.control(b"S")
                + frame(b"O", b"done")
                + self.p.proof(int(self.p.mode[3:]))
            )
            self.p.queue.put_nowait(SUCCESS)
            self.p.queue.put_nowait(None)
            return
        if message.startswith(b"\0Q") and self.p.mode == "missing-tool":
            self.p.nonce = json.loads(message[6:])["nonce"]
            self.p.queue.put_nowait(
                b"\1" + self.p.control(b"F", stage="prepare", reason="not_found")
            )
            self.p.queue.put_nowait(SUCCESS)
            self.p.queue.put_nowait(None)
            return
        await super().send(message)

    async def receive(self) -> bytes | None:
        if (
            self.p.mode == "quiet"
            and self.p.nonce
            and self.p.queue.empty()
            and self.image in self.cluster.starts
        ):
            # Yield after S is queued so the codec can remove its preparation deadline.
            turn = Event()
            self.p.loop.call_soon(turn.set)
            await turn.wait()
            await self.cluster.hit("quiet")
            self.p.queue.put_nowait(b"\1" + frame(b"O", b"done") + self.p.proof())
            self.p.queue.put_nowait(SUCCESS)
            self.p.queue.put_nowait(None)
        return await super().receive()


class Cluster:
    """Each request sees a snapshot; barriers can interleave competing clients."""

    def __init__(self, root: Path) -> None:
        self.target = TARGET
        self.volume = root / "volume"
        self.volume.mkdir()
        self.objects: dict[str, Record] = {}
        self.log: list[tuple[str, str]] = []
        self.creates: list[Record] = []
        self.deletes: list[tuple[str, str, str | None]] = []
        self.execs: list[api.Exec] = []
        self.headers: list[Header] = []
        self.starts: list[str] = []
        self.barriers: dict[str, Barrier] = {}
        self.errors: dict[str, api.ApiError] = {}
        self.modes: dict[str, str] = {}
        self.version = 0
        self.now = get_running_loop().time()
        self.closed = Event()

    async def connect(self, context: str, namespace: str) -> api.KubernetesClient:
        assert (context, namespace) == ("dev", "jobs")
        return self

    async def aclose(self) -> None:
        self.log.append(("close", ""))
        self.closed.set()

    def block(self, point: str) -> Barrier:
        self.barriers[point] = Barrier()
        return self.barriers[point]

    async def hit(self, point: str) -> None:
        if barrier := self.barriers.pop(point, None):
            await barrier.hold()
        if error := self.errors.pop(point, None):
            raise error

    async def get(self, resource: api.Resource, name: str) -> api.Document:
        self.log.append(("get", name))
        await self.hit("get:" + resource)
        if name not in self.objects:
            raise api.NotFound
        item = self.objects[name]
        if item["metadata"].get("deletionTimestamp"):
            await self.hit("terminating:" + resource)
        await self.hit("read:" + name)
        return deepcopy(item)

    async def list_pods(self) -> list[api.Document]:
        self.log.append(("list", ""))
        await self.hit("list")
        return [deepcopy(o) for o in self.objects.values() if o["kind"] == "Pod"]

    async def create(self, resource: api.Resource, body: api.Document) -> api.Document:
        doc = json.loads(json.dumps(body))
        self.creates.append(deepcopy(doc))
        meta, spec = doc["metadata"], doc["spec"]
        name = meta["name"]
        self.log.append(("post", name))
        await self.hit("post:" + resource)
        if name in self.objects:
            raise api.Conflict
        self.version += 1
        meta.update(namespace="jobs", uid=f"uid-{self.version}", resourceVersion=str(self.version))
        if resource == PVC:
            spec.setdefault("storageClassName", "default")
            doc["status"] = {"phase": "Pending"}
        else:
            (claim,) = [
                v["persistentVolumeClaim"]["claimName"]
                for v in spec["volumes"]
                if "persistentVolumeClaim" in v
            ]
            self.objects[claim]["status"] = {"phase": "Bound"}
            spec["nodeName"] = "worker-a"
            (main,) = spec["containers"]
            status = {
                "name": main["name"],
                "ready": True,
                "restartCount": 0,
                "containerID": "cri://" + name,
                "state": {"running": {}},
            }
            doc["status"] = {
                "phase": "Running",
                "containerStatuses": [status],
                "conditions": [{"type": "Ready", "status": "True"}],
            }
            if "initContainers" in spec:
                doc["status"]["initContainerStatuses"] = [
                    {"name": "install", "restartCount": 0, "state": {"terminated": {"exitCode": 0}}}
                ]
            if main["image"] == "bad-init":
                doc["status"]["initContainerStatuses"][0]["state"]["terminated"]["exitCode"] = 1
                doc["status"]["phase"] = "Failed"
            if main["image"] == "bad-main":
                status.update(ready=False, state={"waiting": {"reason": "ErrImagePull"}})
            if main["image"] == "pending":
                doc["status"] = {"phase": "Pending"}
        self.objects[name] = doc
        await self.hit("receipt:" + resource)
        return deepcopy(doc)

    async def patch(
        self, resource: api.Resource, name: str, changes: Sequence[api.Document]
    ) -> api.Document:
        self.log.append(("patch", name))
        await self.hit("patch")
        doc = json.loads(json.dumps(self.objects[name]))
        for change in changes:
            path = change["path"]
            assert isinstance(path, str)
            *parents, key = path[1:].replace("~1", "\0").split("/")
            node = doc
            for parent in parents:
                node = node[parent]
            key = key.replace("\0", "/")
            if change["op"] == "test":
                if node[key] != change["value"]:
                    raise api.Conflict
            else:
                assert change["op"] == "add" or (change["op"] == "replace" and key in node)
                node[key] = change["value"]
        self.version += 1
        doc["metadata"]["resourceVersion"] = str(self.version)
        self.objects[name] = doc
        await self.hit("patched")
        return deepcopy(doc)

    async def delete(
        self, resource: api.Resource, name: str, *, uid: str, resource_version: str | None = None
    ) -> api.Document:
        self.log.append(("delete", name))
        self.deletes.append((name, uid, resource_version))
        await self.hit("delete:" + resource)
        meta = self.objects[name]["metadata"]
        if uid != meta["uid"] or (resource == PVC and resource_version != meta["resourceVersion"]):
            raise api.Conflict
        meta["deletionTimestamp"] = "pending"
        if self.modes.get("terminating") != resource:
            del self.objects[name]
        await self.hit("deleted:" + resource)
        return {"status": "Success"}

    @asynccontextmanager
    async def exec(self, request: api.Exec) -> AsyncIterator[api.Socket]:
        self.execs.append(request)
        (main,) = json.loads(json.dumps(self.objects[request.pod]))["spec"]["containers"]
        assert request.container == main["name"]
        await self.hit("exec:" + request.command[-1])
        if request.command == RUN_COMMAND:
            yield Script(self, main["image"])
        else:
            assert request.command[:-1] == ("python", "-I", "-m", "conductor.runner.workspace")
            yield Service(self, request.command[-1])
