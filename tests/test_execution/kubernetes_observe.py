"""Real API watches and narrow exec taps for disposable kind tests."""

from __future__ import annotations

import json
import re
import subprocess
from asyncio import Condition, Event, Task, create_subprocess_exec, create_task, timeout
from asyncio.streams import StreamReader
from asyncio.subprocess import Process
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Literal, assert_never

from anyio.to_thread import run_sync

from conductor.engine.kubernetes_api import _Socket, connect
from conductor.execution.kubernetes_client import (
    ApiError,
    Document,
    Exec,
    KubernetesClient,
    Resource,
    Socket,
)
from conductor.execution.kubernetes_pod import RUN_COMMAND
from conductor.execution.types import WorkspaceLease
from tests.test_execution.kubernetes_kind import KindCluster, KindSafetyError


@dataclass(frozen=True, slots=True)
class PodEvent:
    type: str
    name: str
    uid: str
    node: str
    phase: str
    container_id: str
    effective_uid: str
    effective_gid: str


class PodObserver:
    """Keep watch history so a test subscribes before triggering its workload."""

    def __init__(self, cluster: KindCluster) -> None:
        self.cluster = cluster
        self.events: dict[str, list[PodEvent]] = {}
        self.condition = Condition()
        self.process: Process | None = None
        self.task: Task[None] | None = None
        self.closing = False

    async def start(self) -> None:
        self.cluster.verify_active()
        name = f"{self.cluster.name}-control-plane"
        result = await run_sync(self.cluster._run, ("docker", "inspect", "-f", "{{.Id}}", name))
        node = result.stdout.strip()
        assert node in self.cluster._node_ids
        fields = (
            "{.type}",
            "{.object.metadata.name}",
            "{.object.metadata.uid}",
            "{.object.spec.nodeName}",
            "{.object.status.phase}",
            "{.object.status.containerStatuses[*].containerID}",
            "{.object.status.containerStatuses[*].user.linux.uid}",
            "{.object.status.containerStatuses[*].user.linux.gid}",
        )
        argv = (
            "docker",
            "exec",
            node,
            "kubectl",
            "--kubeconfig=/etc/kubernetes/admin.conf",
            "-n",
            self.cluster.namespace,
            "get",
            "pods",
            "--watch",
            "--output-watch-events",
            "-o",
            "jsonpath=" + "|".join(fields) + '{"\\n"}',
        )
        process = await create_subprocess_exec(
            *argv,
            env=self.cluster._environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self.process = process
        assert isinstance(process.stdout, StreamReader)
        self.task = create_task(self._pump(process.stdout))

    async def _pump(self, output: StreamReader) -> None:
        while line := await output.readline():
            values = line.decode().rstrip("\n").split("|")
            if len(values) != 8:
                raise KindSafetyError("Malformed owned Pod watch event")
            event = PodEvent(*values)
            async with self.condition:
                self.events.setdefault(event.uid, []).append(event)
                self.condition.notify_all()
        if self.process and self.process.returncode and not self.closing:
            raise KindSafetyError("The owned Pod watch failed")

    async def wait(self, uid: str, predicate: Callable[[PodEvent], bool]) -> PodEvent:
        def matching() -> bool:
            return any(predicate(event) for event in self.events.get(uid, []))

        async with timeout(120):
            async with self.condition:
                await self.condition.wait_for(matching)
        return next(event for event in self.events[uid] if predicate(event))

    async def running(self, uid: str) -> PodEvent:
        return await self.wait(
            uid, lambda event: event.phase == "Running" and bool(event.container_id)
        )

    async def deleted(self, uid: str) -> PodEvent:
        return await self.wait(uid, lambda event: event.type == "DELETED")

    async def _cri(self, uid: str, running: bool) -> PodEvent:
        event = await self.running(uid)
        assert re.fullmatch(r"containerd://[0-9a-f]{64}", event.container_id)
        node = await run_sync(self.cluster._run, ("docker", "inspect", "-f", "{{.Id}}", event.node))
        node_id = node.stdout.strip()
        assert node_id in self.cluster._node_ids
        container_id = event.container_id.removeprefix("containerd://")
        for argv in (
            ("crictl", "ps", "-q", "--label", f"io.kubernetes.pod.uid={uid}"),
            ("crictl", "ps", "-q", "--id", container_id),
        ):
            result = await run_sync(self.cluster._run, ("docker", "exec", node_id, *argv))
            assert bool(result.stdout.strip()) is running
        return event

    async def active(self, uid: str) -> PodEvent:
        return await self._cri(uid, True)

    async def stopped(self, uid: str) -> PodEvent:
        await self.deleted(uid)
        return await self._cri(uid, False)

    async def close(self) -> None:
        if self.process is None or self.task is None:
            return
        self.closing = True
        if self.process.returncode is None:
            self.process.terminate()
            try:
                async with timeout(10):
                    await self.process.wait()
            except TimeoutError:
                self.process.kill()
                await self.process.wait()
        await self.task


@asynccontextmanager
async def observing(cluster: KindCluster) -> AsyncIterator[PodObserver]:
    observer = PodObserver(cluster)
    await observer.start()
    try:
        yield observer
    finally:
        await observer.close()


@dataclass(slots=True, eq=False)
class AttemptTap:
    """Mutable observations for one real attempt; events replace timing delays."""

    label: str
    mode: Literal["observe", "disconnect"] = "observe"
    started: Event = field(default_factory=Event)
    pod_name: str = ""
    pod_uid: str = ""
    pod_body: Document = field(default_factory=dict)
    raw: bytearray = field(default_factory=bytearray)
    execs: int = 0
    grants: int = 0


class SocketTap:
    def __init__(self, socket: Socket, attempt: AttemptTap) -> None:
        self.socket = socket
        self.attempt = attempt

    async def send(self, message: bytes) -> None:
        await self.socket.send(message)
        self.attempt.grants += message.startswith(b"\0G")

    async def receive(self) -> bytes | None:
        packet = await self.socket.receive()
        if packet and packet[0] == 1 and not self.attempt.started.is_set():
            self.attempt.raw.extend(packet[1:])
            if f"started-{self.attempt.label}".encode() in self.attempt.raw:
                self.attempt.started.set()
                if self.attempt.mode == "disconnect":
                    assert isinstance(self.socket, _Socket)
                    await self.socket.ws.close()
                    raise ApiError("Synthetic post-start disconnect")
        return packet


@dataclass(slots=True)
class VerifyTap:
    """Record a workspace exchange separately from script attempts."""

    socket: Socket
    sent: list[bytes] = field(default_factory=list)
    stdout: bytearray = field(default_factory=bytearray)
    stderr: bytearray = field(default_factory=bytearray)
    status: bytearray = field(default_factory=bytearray)
    closed: bool = False
    completed: bool = False

    async def send(self, message: bytes) -> None:
        await self.socket.send(message)
        self.sent.append(message)

    async def receive(self) -> bytes | None:
        packet = await self.socket.receive()
        if packet is None:
            self.closed = True
        elif packet not in (b"\xff\1", b"\xff\2", b"\xff\3"):
            assert packet and packet[0] in (1, 2, 3)
            (self.stdout, self.stderr, self.status)[packet[0] - 1].extend(packet[1:])
        return packet


class ClientTap:
    def __init__(self, client: KubernetesClient, attempts: Mapping[str, AttemptTap]) -> None:
        self.client = client
        self.attempts = dict(attempts)
        self.by_pod: dict[str, AttemptTap] = {}
        self.verifications: list[VerifyTap] | None = None

    @property
    def target(self) -> str:
        return self.client.target

    async def get(self, resource: Resource, name: str) -> Document:
        return await self.client.get(resource, name)

    async def create(self, resource: Resource, body: Document) -> Document:
        result = await self.client.create(resource, body)
        match resource, body.get("metadata"):
            case "pods", {"annotations": {"io.conductor.attempt_id": str() as label}} as meta:
                if label in self.attempts:
                    match meta, result.get("metadata"):
                        case {"name": str() as name}, {"uid": str() as uid}:
                            attempt = self.by_pod[name] = self.attempts[label]
                            attempt.pod_name = name
                            attempt.pod_body = body
                            attempt.pod_uid = uid
                        case _:
                            raise AssertionError("Missing or invalid attempt Pod name or UID")
        return result

    async def patch(self, resource: Resource, name: str, changes: Sequence[Document]) -> Document:
        return await self.client.patch(resource, name, changes)

    async def delete(
        self, resource: Resource, name: str, *, uid: str, resource_version: str | None = None
    ) -> Document:
        return await self.client.delete(resource, name, uid=uid, resource_version=resource_version)

    async def list_pods(self) -> list[Document]:
        return await self.client.list_pods()

    @asynccontextmanager
    async def exec(self, request: Exec) -> AsyncIterator[Socket]:
        if (
            self.verifications is not None
            and request.container == "workspace"
            and request.command == ("python", "-I", "-m", "conductor.runner.workspace", "verify")
        ):
            async with self.client.exec(request) as socket:
                verify = VerifyTap(socket)
                self.verifications.append(verify)
                yield verify
                # The backend stops reading at stderr. Require the peer's final status and EOF.
                async with timeout(10):
                    while not verify.closed:
                        await verify.receive()
            verify.completed = True
            return
        attempt = self.by_pod.get(request.pod)
        if attempt is not None:
            attempt.execs += request.command == RUN_COMMAND
        async with self.client.exec(request) as socket:
            if attempt is None:
                yield socket
            else:
                yield SocketTap(socket, attempt)

    async def aclose(self) -> None:
        await self.client.aclose()


class TapFactory:
    def __init__(self, attempts: Mapping[str, AttemptTap]) -> None:
        self.attempts = attempts
        self.verifications: list[VerifyTap] | None = None

    async def connect(self, context: str, namespace: str) -> KubernetesClient:
        client = ClientTap(await connect(context, namespace), self.attempts)
        client.verifications = self.verifications
        return client


def lease_location(lease: WorkspaceLease) -> tuple[str, str]:
    assert lease.location
    location = json.loads(lease.location)
    assert location["v"] == 1
    return location["pvc"], location["uid"]


def marker_source(label: str, *, hold: Literal["signal", "fifo"]) -> str:
    match hold:
        case "signal":
            wait = "signal.pause()"
            prepare = ""
        case "fifo":
            wait = "open('release', 'rb').read(1)"
            prepare = "os.mkfifo('release'); "
        case unreachable:
            assert_never(unreachable)
    return (
        "import os,signal; "
        + f"open('/workspace/main/{label}.once','x').write('x'); "
        + prepare
        + f"print('started-{label}', end='', flush=True); {wait}"
    )


def attempt_uid(tap: AttemptTap) -> str:
    assert tap.pod_uid
    return tap.pod_uid
