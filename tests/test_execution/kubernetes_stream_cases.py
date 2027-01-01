"""Independent observations of disposable stream Pods and their raw v5 traffic."""

from __future__ import annotations

import json
import platform
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from typing import Final, TypedDict
from uuid import uuid4
from zipfile import ZipFile

import anyio
import pytest
from anyio.to_thread import run_sync

from conductor.engine.kubernetes_api import _Socket
from conductor.execution.kubernetes_client import Exec, KubernetesClient, Socket
from conductor.execution.kubernetes_pod import RUN_COMMAND, script_pod
from conductor.execution.kubernetes_stream import V5, exec_script
from conductor.execution.script_stream import Admission, ScriptOutcome, ScriptRequest
from tests.test_execution.kubernetes_images import Images
from tests.test_execution.kubernetes_kind import KindCluster

CANARY: Final = uuid4().hex
PROBE: Final = """
import hashlib,json,os,sys
from pathlib import Path
script = Path('/opt/conductor-exec/script.py')
assert os.statvfs(script).f_flag & os.ST_RDONLY
assert os.getcwd() == '/workspace'
with Path('write-probe').open('a') as probe:
    probe.write('ok')
assert not Path('/var/run/secrets/kubernetes.io/serviceaccount/token').exists()
marker = Path('started')
print(json.dumps([os.uname().machine, os.getuid(), os.getgid(),
                  hashlib.sha256(script.read_bytes()).hexdigest(),
                  marker.read_text() if marker.exists() else '', sys.version.split()[0]]))
"""


def private(text: str) -> None:
    if CANARY in text:
        pytest.fail("Step data escaped the script stream")


def exact(actual: bytes, expected: bytes) -> None:
    digest = sha256(actual).hexdigest()
    assert (len(actual), digest) == (len(expected), sha256(expected).hexdigest())
    assert actual == expected
    print("bytes", len(actual), digest)


class Tap:
    """Accumulate channel bytes without adding a reader or decoding the payload."""

    def __init__(self, cut: bool) -> None:
        self.cut = cut
        self.raw = bytearray()
        self.upload = bytearray()
        self.grants = self.eofs = self.requests = 0
        self.socket: _Socket

    @asynccontextmanager
    async def observe(self, client: KubernetesClient, name: str) -> AsyncIterator[Socket]:
        async with client.exec(Exec(name, "script", RUN_COMMAND)) as socket:
            assert isinstance(socket, _Socket) and socket.ws.subprotocol == V5
            self.socket = socket
            yield self

    async def send(self, message: bytes) -> None:
        await self.socket.send(message)
        if message.startswith(b"\0I"):
            self.upload.extend(message[6:])
        self.grants += message.startswith(b"\0G")
        self.requests += message.startswith(b"\0Q")
        self.eofs += message == b"\xff\0"

    async def receive(self) -> bytes | None:
        packet = await self.socket.receive()
        if packet and packet[0] == 1:
            self.raw.extend(packet[1:])
            if self.cut and self.raw.endswith(b"O\0\0\0\x07started"):
                await self.socket.ws.close()
                raise BrokenPipeError
        return packet

    def outputs(self) -> tuple[bytes, bytes]:
        streams = {b"O": bytearray(), b"E": bytearray()}
        pos = 0
        while pos < len(self.raw):
            tag = bytes(self.raw[pos : pos + 1])
            end = pos + 5 + int.from_bytes(self.raw[pos + 1 : pos + 5])
            assert end <= len(self.raw)
            if tag in streams:
                streams[tag].extend(self.raw[pos + 5 : end])
            pos = end
        return bytes(streams[b"O"]), bytes(streams[b"E"])


@dataclass(frozen=True, slots=True)
class Stand:
    cluster: KindCluster
    images: Images
    client: KubernetesClient

    async def node(self, role: str, *args: str) -> str:
        """Address only a verified node from this cluster."""
        node = f"{self.cluster.name}-{role}"
        identity = await run_sync(self.cluster._run, ("docker", "inspect", "-f", "{{.Id}}", node))
        full = identity.stdout.strip()
        assert full in self.cluster._node_ids
        result = await run_sync(self.cluster._run, ("docker", "exec", full, *args))
        return result.stdout.strip()

    async def admin(self, *args: str) -> str:
        return await self.node(
            "control-plane",
            "kubectl",
            "--kubeconfig=/etc/kubernetes/admin.conf",
            "-n",
            self.cluster.namespace,
            *args,
        )

    @asynccontextmanager
    async def pod(self, image: str, fault: str = "") -> AsyncIterator[Attempt]:
        name = "stream-" + uuid4().hex
        # CRI can resolve the numeric scratch USER without its group (GID 0).
        user = 65532 if image == self.images.minimal else 65531
        body = json.loads(
            json.dumps(
                script_pod(
                    name=name,
                    image=image,
                    runner_image=self.images.runner,
                    run_as_user=user,
                    run_as_group=user,
                )
            )
        )
        spec = body["spec"]
        spec["terminationGracePeriodSeconds"] = 2
        if fault:
            # Damage only this Pod's disposable copy, never the wheel or runner image.
            setup = """
import runpy
from pathlib import Path
runpy.run_path('/opt/conductor/install.py', run_name='__main__')
root = Path('/opt/conductor-exec')
script = root / 'script.py'
"""
            damage = {
                "version": "script.write_text(script.read_text().replace('version=1','version=2'))",
                "mode": "(root / 'python/bin/python3').chmod(0o644)",
                "uid": "script.chmod(0o600)",
            }
            init = spec["initContainers"][0]
            init["command"] = ["python", "-I", "-B", "-S", "-c", setup + damage[fault]]
            if fault == "uid":
                init["securityContext"]["runAsUser"] = 65532
        created = json.loads(json.dumps(await self.client.create("pods", body)))
        uid = created["metadata"]["uid"]
        assert uid and created["metadata"]["name"] == name
        print("created", name, uid, image, fault, flush=True)
        workers = {f"{self.cluster.name}-{role}": role for role in ("worker", "worker2")}
        cleanup_nodes = tuple(workers.values())
        try:
            with anyio.fail_after(120):
                while True:
                    raw = await self.admin("get", "pod", name, "-o", "json")
                    private(raw)
                    pod = json.loads(raw)
                    assert pod["metadata"]["uid"] == uid
                    status = pod["status"]
                    main = status.get("containerStatuses", [{}])[0]
                    if main.get("ready") or status["phase"] in ("Failed", "Succeeded"):
                        break
                    await anyio.sleep(0.4)
            assert pod["spec"]["automountServiceAccountToken"] is False
            node = pod["spec"]["nodeName"]
            assert node in workers
            worker = workers[node]
            cleanup_nodes = (worker,)
            install = status["initContainerStatuses"][0]
            assert install["state"]["terminated"]["exitCode"] == 0
            assert install["restartCount"] == main["restartCount"] == 0
            for container, tag in ((install, self.images.runner), (main, image)):
                info = json.loads(await self.node(worker, "crictl", "inspecti", tag))
                labels = info["info"]["imageSpec"]["config"]["Labels"]
                assert labels["io.conductor.kind.cluster"] == self.cluster.name
                digest = container["imageID"].split("@")[-1].removeprefix("containerd://")
                assert digest in [
                    info["status"]["id"],
                    *(d.split("@")[-1] for d in info["status"]["repoDigests"]),
                ]
                print("image", tag, digest)
            yield Attempt(self, name, uid, main, worker)
            private(await self.admin("get", "events", "-o", "json"))
            for target in ("install", "script"):
                if target == "install" or fault != "mode":
                    private(await self.admin("logs", name, "-c", target))
        finally:
            with anyio.fail_after(30, shield=True):
                await self.client.delete("pods", name, uid=uid)
                query = ("get", "pod", name, "--ignore-not-found", "-ojson")
                while listing := await self.admin(*query):
                    assert json.loads(listing)["metadata"]["uid"] == uid
                    await anyio.sleep(0.3)
                # If readiness failed before placement was known, check both workers.
                for role in cleanup_nodes:
                    running = await self.node(
                        role, "crictl", "ps", "-q", "--label", f"io.kubernetes.pod.uid={uid}"
                    )
                    assert not running
                print("stopped", uid, flush=True)


class Container(TypedDict):
    containerID: str
    ready: bool
    image: str
    state: dict[str, dict[str, str | int]]


@dataclass(frozen=True, slots=True)
class Attempt:
    stand: Stand
    name: str
    uid: str
    main: Container
    worker: str

    async def probe(self, code: str = PROBE) -> str:
        cid = self.main["containerID"].removeprefix("containerd://")
        assert re.fullmatch("[a-f0-9]{64}", cid)
        return await self.stand.node(
            self.worker, "crictl", "exec", cid, *RUN_COMMAND[:4], "-c", code
        )

    async def check(self) -> bool:
        pod = json.loads(json.dumps(await self.stand.client.get("pods", self.name)))
        assert pod["metadata"]["uid"] == self.uid and "deletionTimestamp" not in pod["metadata"]
        (main,) = pod["status"]["containerStatuses"]
        assert main["containerID"] == self.main["containerID"]
        assert main["ready"] and not main["restartCount"]
        return True

    async def run(self, request: ScriptRequest, tap: Tap) -> ScriptOutcome:
        assert await self.check()
        count = 0

        def dispatch() -> None:
            nonlocal count
            count += 1

        with anyio.fail_after(120):
            result = await exec_script(
                tap.observe(self.stand.client, self.name), request, Admission(self.check, dispatch)
            )
        assert hasattr(tap, "socket")
        assert count == tap.grants == tap.eofs
        private(repr(result))
        print("v5", self.uid, count, result)
        return result

    async def marker(self, expected: str) -> None:
        observed = json.loads(await self.probe())
        private(json.dumps(observed))
        (wheel,) = (self.stand.cluster.root / "dist").glob("*.whl")
        with ZipFile(wheel) as package:
            digest = sha256(package.read("conductor/runner/script.py")).hexdigest()
        user = 65532 if self.main["image"].endswith("-minimal") else 65531
        assert observed == [platform.machine(), user, user, digest, expected, "3.12.16"]
        print("probe", self.uid, observed)
