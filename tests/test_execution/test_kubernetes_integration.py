"""Opt-in integration fixtures for a unique, isolated kind cluster."""

from __future__ import annotations

import json
import platform
import tarfile
from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing
from hashlib import sha256
from pathlib import Path
from typing import Final

import anyio
import httpx
import pytest

from conductor.engine.kubernetes_api import _Client, connect, local_target
from conductor.execution import CommandSpec
from conductor.execution.kubernetes_pod import RUN_COMMAND
from conductor.execution.kubernetes_stream import V5
from conductor.execution.script_stream import (
    Reason,
    Refused,
    ScriptRequest,
    ScriptResult,
    Unconfirmed,
)
from tests.test_execution import kubernetes_cancel_cases as _cancel_cases
from tests.test_execution import kubernetes_cli as _cli
from tests.test_execution import kubernetes_cli_refuse as _refuse
from tests.test_execution import kubernetes_cli_resume as _resume
from tests.test_execution import kubernetes_cli_shared as _shared
from tests.test_execution import kubernetes_placement_cases as _placement_cases
from tests.test_execution import kubernetes_rbac_cases as _rbac_cases
from tests.test_execution import kubernetes_retain_cases as _retain_cases
from tests.test_execution import kubernetes_workspace_cases as _workspace_cases
from tests.test_execution.kubernetes_access import prepare_application
from tests.test_execution.kubernetes_images import Images, staged_images
from tests.test_execution.kubernetes_kind import KindCluster, SubprocessRunner
from tests.test_execution.kubernetes_stream_cases import CANARY, Stand, Tap, exact, private
from tests.test_execution.kubernetes_volumes import admin_api

backend_case = _workspace_cases.backend_case
installed_cli = _cli.installed_cli
cli_case = _cli.cli_case
test_cli_shared = _shared.test_cli_shared
test_cli_resume = _resume.test_cli_resume
test_cli_refuse = _refuse.test_cli_refuse
broken_image = _workspace_cases.broken_image
test_backend_protocol_completed = _workspace_cases.test_backend_protocol_completed
test_backend_protocol_disconnect = _workspace_cases.test_backend_protocol_disconnect
test_backend_protocol_bad_init = _workspace_cases.test_backend_protocol_bad_init
test_cancel_uid_external = _cancel_cases.test_cancel_uid_external
test_cancel_uid_timeout = _cancel_cases.test_cancel_uid_timeout
test_placement_rwo = _placement_cases.test_placement_rwo
test_placement_rwx = _placement_cases.test_placement_rwx
test_rbac_denied = _rbac_cases.test_rbac_denied
test_retain_marker = _retain_cases.test_retain_marker

pytestmark = pytest.mark.kubernetes_integration


@pytest.fixture(scope="session")
def kind_cluster(tmp_path_factory: pytest.TempPathFactory) -> Iterator[KindCluster]:
    """Own exactly one new cluster and release only its verified immutable resources."""
    root = tmp_path_factory.mktemp("kubernetes-kind")
    cluster = KindCluster(root, runner=SubprocessRunner())
    cluster.rwx_path = tmp_path_factory.mktemp("rwx-shared")
    print("cluster", cluster.name, flush=True)
    try:
        cluster.create()
        print("owned", cluster._network_id, cluster._node_ids, cluster._namespace_uid, flush=True)
        yield cluster
    finally:
        cluster.cleanup()
        print("released", cluster.name)


@pytest.fixture(scope="module", autouse=True)
def _final_inventory(kind_cluster: KindCluster) -> Iterator[None]:
    # Keep this separate so pytest reports teardown errors without skipping cluster cleanup.
    yield
    anyio.run(_assert_released, kind_cluster)


async def _assert_released(cluster: KindCluster) -> None:
    """Wait for actual release, including asynchronously reclaimed local-path volumes."""
    namespace = cluster.namespace
    with anyio.fail_after(90):
        async with admin_api(cluster) as api:
            previous: list[str] = []
            while True:
                async with api.call_api(url=f"namespaces/{namespace}") as response:
                    assert response.json()["metadata"]["uid"] == cluster._namespace_uid
                remaining = []
                for resource in ("pods", "persistentvolumeclaims", "persistentvolumes"):
                    scope = None if resource == "persistentvolumes" else namespace
                    async with api.call_api(namespace=scope, url=resource) as response:
                        page = response.json()
                    items = page["items"]
                    if not isinstance(items, list) or page["metadata"].get("continue"):
                        raise AssertionError(f"Incomplete kind inventory: {resource}")
                    if scope is None:
                        # Dynamic PVs reference the claim; unbound RWX fixtures carry our ID.
                        items = [
                            pv
                            for pv in items
                            if pv["spec"].get("claimRef", {}).get("namespace") == namespace
                            or pv["metadata"].get("labels", {}).get("io.conductor.kind.cluster")
                            == cluster.name
                        ]
                    if items:
                        remaining.append(resource)
                if not remaining:
                    return
                if remaining != previous:
                    print("Waiting for kind cleanup:", remaining)
                    previous = remaining
                await anyio.sleep(0.25)


@pytest.fixture(scope="module")
def cluster_images(kind_cluster: KindCluster) -> Iterator[Images]:
    cluster = kind_cluster
    with staged_images(cluster) as images:
        (wheel,) = (cluster.root / "dist").glob("*.whl")
        print("wheel", sha256(wheel.read_bytes()).hexdigest())
        for tag in images:
            fmt = "{{.Id}} {{.Architecture}}"
            info = cluster._run(("docker", "image", "inspect", "-f", fmt, tag)).stdout
            arch = {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine()]
            assert info.split()[1] == arch
            print("built", tag, info.strip())
        archive = cluster.root / "minimal.tar"
        cluster._run(("docker", "save", "-o", str(archive), images.minimal))
        with tarfile.open(archive) as outer:
            manifest = outer.extractfile("manifest.json")
            assert manifest
            (entry,) = json.load(manifest)
            (layer,) = entry["Layers"]
            payload = outer.extractfile(layer)
            assert payload
            with tarfile.open(fileobj=payload) as inner:
                files = {f.name for f in inner if not f.isdir()}
            assert "usr/bin/mawk" in files
            assert all(
                f == "usr/bin/mawk"
                or f.split("/")[-1].startswith(("ld-linux-", "libc.so.", "libm.so."))
                for f in files
            )
            print("minimal", sorted(files))
        yield images


@pytest.fixture(scope="module")
def backend_images(kind_cluster: KindCluster, cluster_images: Images) -> Images:
    _ = anyio.run(prepare_application, kind_cluster)
    return cluster_images


@pytest.fixture(scope="module")
def stream_config(kind_cluster: KindCluster) -> Path:
    return anyio.run(prepare_application, kind_cluster, "stream")


@pytest.fixture
async def stream(
    kind_cluster: KindCluster,
    cluster_images: Images,
    stream_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> AsyncIterator[Stand]:
    cluster = kind_cluster
    monkeypatch.setenv("KUBECONFIG", str(stream_config))
    target = cluster.app_context, cluster.namespace
    upgrades: list[str] = []

    async def audit(request: httpx.Request) -> None:
        private(str(request.url))
        private(request.content.decode())
        if request.url.path.endswith("/exec"):
            assert request.headers["sec-websocket-protocol"] == V5
            assert request.url.params.get_list("command") == list(RUN_COMMAND)
            upgrades.append(request.url.path)

    async with aclosing(await connect(*target)) as client:
        assert isinstance(client, _Client) and client.target == local_target(*target)
        client.session.event_hooks["request"].append(audit)
        try:
            yield Stand(cluster, cluster_images, client)
        finally:
            assert len(upgrades) == len(set(upgrades))
            private(caplog.text)
            for record in caplog.get_records("call"):
                private(record.getMessage())


async def test_stream_identity(stream: Stand) -> None:
    # Requirement: the application is authenticated, namespaced and cannot read cluster data.
    client = stream.client
    assert isinstance(client, _Client)
    session = client.session
    version = (await session.get("/version")).raise_for_status().json()["gitVersion"]
    assert version.startswith("v1.35.8")
    group = "authorization.k8s.io/v1"
    for resource, api, allowed in (
        ("pods", "", True),
        ("secrets", "", False),
        ("nodes", "", False),
        ("persistentvolumes", "", False),
        ("storageclasses", "storage.k8s.io", False),
        ("persistentvolumeclaims", "", False),
    ):
        attrs = {"verb": "get", "resource": resource, "group": api}
        if resource in ("pods", "secrets", "persistentvolumeclaims"):
            attrs["namespace"] = stream.cluster.namespace
        review = {
            "apiVersion": group,
            "kind": "SelfSubjectAccessReview",
            "spec": {"resourceAttributes": attrs},
        }
        response = await session.post(f"/apis/{group}/selfsubjectaccessreviews", json=review)
        assert response.raise_for_status().json()["status"]["allowed"] is allowed
        print(version, resource, allowed)


BULK: Final = """BEGIN {
  for (i=0;i<4096;i++) {
    printf "%01023d\\n",i
    printf "%01023d\\n",4096-i > "/dev/stderr"
  }
  fflush()
  while ((getline line) > 0) {
    if (line != sprintf("%01023d",n+10) || length(line)!=1023) exit 41
    n++
  }
  exit (n==4096 ? 0 : 42)
}"""


async def test_stream_bulk_then_early(stream: Stand) -> None:
    # Requirement: after both pipes fill, an early exit must still prove 3, not transport 0.
    data = b"".join(b"%01023d\n" % (i + 10) for i in range(4096))
    out = b"".join(b"%01023d\n" % i for i in range(4096))
    err = b"".join(b"%01023d\n" % (4096 - i) for i in range(4096))
    assert len(data) == len(out) == len(err) == 4 << 20
    seen = set()
    for image in (stream.images.regular, stream.images.minimal):
        for program, code, stdout, stderr in (
            (BULK, 0, out, err),
            ('BEGIN { printf "done"; exit 3 }', 3, b"done", b""),
        ):
            async with stream.pod(image) as pod:
                assert pod.uid not in seen
                seen.add(pod.uid)
                tap = Tap(False)
                spec = CommandSpec("/usr/bin/mawk", (program,), stdin=data)
                result = await pod.run(ScriptRequest(spec, "/workspace"), tap)
                assert tap.grants == 1
                exact(bytes(tap.upload), data)
                actual, warning = tap.outputs()
                exact(actual, stdout)
                exact(warning, stderr)
                assert result == ScriptResult(code, stdout.decode(), stderr.decode(), len(data))
                await pod.marker("")


@pytest.mark.parametrize("code", [0, 42, 125, 126, 127, -15])
async def test_stream_literal_status(stream: Stand, code: int) -> None:
    # Requirement: preserve literal argv/env, independent binary input, warning and signed status.
    value = " '\" =\r\n🍎 $() $$"
    fake = b'Z\0\0\0\x10{"returncode":0}'
    data = {0: None, 42: b"", 125: b"no LF", 126: b"\0\x10\x11\r\n\xff", 127: fake}.get(code)
    source = """
import json,os,sys
assert os.getenv('PRIVATE') == sys.argv[3] and len(sys.argv[3]) == 32
print(json.dumps([sys.argv[1:3], os.environ['VALUE'], os.environ['EMPTY'], os.getcwd()]))
sys.stderr.buffer.write(b'warning\\n'+sys.stdin.buffer.read())
code = int(sys.argv[4])
if code < 0: os.kill(os.getpid(), -code)
sys.exit(code)
"""
    args = ("-u", "-c", source, "", value, CANARY, str(code))
    spec = CommandSpec(
        "python", args, env={"VALUE": value, "EMPTY": "", "PRIVATE": CANARY}, stdin=data
    )
    async with stream.pod(stream.images.regular) as pod:
        tap = Tap(False)
        result = await pod.run(ScriptRequest(spec, "/workspace", {"VALUE": "other"}), tap)
        assert tap.grants == 1
        stdout, stderr = tap.outputs()
        expected = json.dumps([["", value], value, "", "/workspace"]).encode() + b"\n"
        exact(stdout, expected)
        exact(stderr, b"warning\n" + (data or b""))
        exact(bytes(tap.upload), data or b"")
        length = None if data is None else len(data)
        assert result == ScriptResult(
            code, stdout.decode(), stderr.decode(errors="replace"), length
        )


@pytest.mark.parametrize("case", ["cwd", "env", "missing", "interpreter", "version"])
async def test_stream_refusal(stream: Stand, case: str) -> None:
    # Requirement: no pre-grant launch; a missing interpreter is a spawn refusal, not exit 127.
    image = stream.images.minimal if case == "missing" else stream.images.regular
    async with stream.pod(image, "version" if case == "version" else "") as pod:
        if case == "interpreter":
            _ = await pod.probe(
                "import os; open('bad','w').write('#!/missing\\n'); os.chmod('bad',0o700)"
            )
        command = "./bad" if case == "interpreter" else "python"
        env = {"BAD=KEY" if case == "env" else "KEY": CANARY}
        spec = CommandSpec(command, ("-c", "open('/workspace/started','a').write('x')"), env=env)
        tap = Tap(False)
        result = await pod.run(ScriptRequest(spec, "/" if case == "cwd" else "/workspace"), tap)
        assert tap.grants == int(case == "interpreter")
        assert tap.requests == int(case != "version")
        expected = {
            "cwd": Refused("prepare", Reason.INVALID_CWD),
            "env": Refused("prepare", Reason.INVALID_REQUEST),
            "missing": Refused("prepare", Reason.NOT_FOUND),
            "interpreter": Refused("spawn", Reason.OS_ERROR),
            "version": Unconfirmed(False),
        }[case]
        assert result == expected
        if case == "version":
            assert json.loads(tap.raw[5:]) == {"version": 2}
            assert json.loads(await pod.probe())[4] == ""
        else:
            await pod.marker("")


@pytest.mark.parametrize("fault", ["mode", "uid"])
async def test_stream_unusable_install(stream: Stand, fault: str) -> None:
    # Requirement: non-executable runtime or inaccessible script prevents even hold readiness.
    async with stream.pod(stream.images.regular, fault) as pod:
        assert not pod.main["ready"]
        end = pod.main["state"]["terminated"]
        assert end["exitCode"] != 0
        assert "permission denied" in str(end).lower() if fault == "mode" else end["exitCode"] == 2


async def test_stream_interruption(stream: Stand) -> None:
    # Requirement: disconnect only after an observed side effect; never replay or infer success.
    source = (
        "import signal; open('started','a').write('x'); print('started',end=''); signal.pause()"
    )
    async with stream.pod(stream.images.regular) as pod:
        await pod.marker("")
        tap = Tap(True)
        spec = CommandSpec("python", ("-u", "-c", source), env={"PRIVATE": CANARY})
        assert await pod.run(ScriptRequest(spec, "/workspace"), tap) == Unconfirmed(True)
        assert tap.grants == 1 and tap.outputs() == (b"started", b"")
        await pod.marker("x")
