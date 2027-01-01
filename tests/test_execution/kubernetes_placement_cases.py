"""Real RWO affinity and two-node RWX simulation on the owned kind cluster."""

from __future__ import annotations

import os
import stat
from contextlib import AsyncExitStack, aclosing

from conductor.engine.kubernetes_api import connect
from conductor.execution.kubernetes import KubernetesRunnerBackend
from conductor.execution.kubernetes_client import Document, Resource
from conductor.execution.kubernetes_workspace import document
from conductor.execution.types import CommandSpec, KubernetesStepSpec, WorkspaceLease
from tests.test_execution.kubernetes_kind import KindCluster
from tests.test_execution.kubernetes_observe import (
    AttemptTap,
    ClientTap,
    attempt_uid,
    lease_location,
    observing,
)
from tests.test_execution.kubernetes_rbac_cases import check_access
from tests.test_execution.kubernetes_volumes import (
    admin_api,
    assert_workspace_inventory_empty,
    create_shared_volume,
    delete_claim,
    node_command,
    volume_cleanup,
)
from tests.test_execution.kubernetes_workspace_cases import (
    BackendCase,
    CommandOptions,
    RunOptions,
)

MAWK_IDENTITY = """
BEGIN {
  while ((getline line < "/proc/self/status") > 0) {
    if (line ~ /^Uid:/) { sub(/^Uid:/, "", line); split(line, a, " "); uid=a[1] }
    if (line ~ /^Gid:/) { sub(/^Gid:/, "", line); split(line, a, " "); gid=a[1] }
  }
"""


def mawk_command(case: BackendCase, program: str, label: str) -> CommandSpec:
    return CommandSpec(
        "/usr/bin/mawk",
        (program,),
        inherit_control_environment=False,
        attempt_id=label,
        kubernetes=KubernetesStepSpec(case.images.minimal),
    )


def placement_backend(
    taps: dict[str, AttemptTap], accepted: list[Document]
) -> KubernetesRunnerBackend:
    class PlacementTap(ClientTap):
        async def create(self, resource: Resource, body: Document) -> Document:
            result = await super().create(resource, body)
            if resource == "pods":
                # Defer assertions until the backend has recorded the UID for cleanup.
                accepted.append(result)
            return result

    async def factory(context: str, namespace: str) -> PlacementTap:
        return PlacementTap(await connect(context, namespace), taps)

    return KubernetesRunnerBackend(factory)


async def check_placement(
    cluster: KindCluster,
    lease: WorkspaceLease,
    accepted: list[Document],
    *,
    shared: str | None = None,
) -> None:
    roles = []
    for pod in accepted:
        labels = document(document(pod["metadata"])["labels"])
        roles.append(labels["io.conductor.role"])
        assert document(pod["spec"])["automountServiceAccountToken"] is False
    assert roles == ["stage", "script", "script"]

    name, uid = lease_location(lease)
    async with admin_api(cluster) as api:
        async with api.call_api(
            version="v1", namespace=cluster.namespace, url=f"persistentvolumeclaims/{name}"
        ) as response:
            claim = response.json()
        meta = claim["metadata"]
        assert (meta["namespace"], meta["name"], meta["uid"]) == (cluster.namespace, name, uid)
        assert not meta.get("deletionTimestamp") and claim["status"]["phase"] == "Bound"
        spec = claim["spec"]
        if shared is not None:
            assert spec["accessModes"] == ["ReadWriteMany"]
            assert spec["storageClassName"] == shared
        else:
            assert spec["accessModes"] == ["ReadWriteOnce"]
            assert spec["storageClassName"] == "standard"
            async with api.call_api(
                version="storage.k8s.io/v1", url="storageclasses/standard"
            ) as response:
                storage = response.json()
            assert storage["metadata"]["name"] == "standard"
            assert storage["provisioner"] == "rancher.io/local-path"
            assert storage["volumeBindingMode"] == "WaitForFirstConsumer"


async def finish_placement(
    cluster: KindCluster, backend: KubernetesRunnerBackend, lease: WorkspaceLease
) -> None:
    # Never let the admin fallback turn a backend cleanup regression green.
    async with AsyncExitStack() as fallback:
        fallback.push_async_callback(delete_claim, cluster, *lease_location(lease))
        await backend.finalize_run(lease, "succeeded")
        await assert_workspace_inventory_empty(cluster)
        fallback.pop_all()


async def test_placement_rwo(backend_case: BackendCase) -> None:
    # Requirement: RWO keeps both images on one node and preserves scratch's effective 65532:0.
    case = backend_case
    async with aclosing(await connect(case.cluster.app_context, case.cluster.namespace)) as client:
        await check_access(client, "workspace")
    taps = {"first": AttemptTap("first"), "second": AttemptTap("second")}
    accepted: list[Document] = []
    backend = placement_backend(taps, accepted)
    async with volume_cleanup() as cleanup:
        lease = await backend.prepare_run(case.run(RunOptions(explicit_identity=False)))
        cleanup.push_async_callback(finish_placement, case.cluster, backend, lease)
        async with observing(case.cluster) as observer:
            first = await backend.run_command(
                mawk_command(
                    case,
                    MAWK_IDENTITY + '  print "first" > "shared.txt"; printf "%s:%s\\n",uid,gid\n}',
                    "first",
                ),
                lease,
            )
            assert (first.outcome, first.stdout) == ("completed", "65532:0\n")
            second = await backend.run_command(
                mawk_command(
                    case,
                    MAWK_IDENTITY
                    + '  print "second" >> "shared.txt"; close("shared.txt")\n'
                    + '  while ((getline line < "shared.txt") > 0) print line\n'
                    + '  printf "%s:%s\\n",uid,gid\n}',
                    "second",
                ),
                lease,
            )
            assert (second.outcome, second.stdout) == (
                "completed",
                "first\nsecond\n65532:0\n",
            )
            one = await observer.running(attempt_uid(taps["first"]))
            two = await observer.running(attempt_uid(taps["second"]))
            assert one.node == two.node
            assert one.node in {f"{case.cluster.name}-worker", f"{case.cluster.name}-worker2"}
            for tap in taps.values():
                spec = document(tap.pod_body["spec"])
                assert "securityContext" not in spec
                assert spec["automountServiceAccountToken"] is False
            await check_placement(case.cluster, lease, accepted)


async def prepare_mount(cluster: KindCluster, cleanup: AsyncExitStack) -> None:
    """Only hand the empty pytest bind mount to the workspace identity."""
    cluster.verify_active()
    path = cluster.rwx_path
    assert path and path.resolve(strict=True) == path and path.parent == cluster.root.parent
    assert path.name.startswith("rwx-shared") and path.is_dir() and not any(path.iterdir())
    info = path.stat()
    assert info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700
    worker = f"{cluster.name}-worker"
    for node in (worker, worker + "2"):
        observed = await node_command(cluster, node, "stat", "-c", "%d:%i", "--", str(path))
        assert observed.strip() == f"{info.st_dev}:{info.st_ino}"

    async def restore() -> None:
        # Staging creates private directories too. Never follow links or chown files.
        assert os.path.samestat(info, path.lstat())
        directories = ("find", str(path), "-xdev", "-type", "d", "-uid", "65532")
        owner = f"{info.st_uid}:{info.st_gid}"
        await node_command(cluster, worker, *directories, "-exec", "chown", "-h", owner, "{}", "+")
        restored = path.stat()
        assert (restored.st_uid, restored.st_gid) == (info.st_uid, info.st_gid)
        assert stat.S_IMODE(restored.st_mode) == 0o700

    cleanup.push_async_callback(restore)
    await node_command(cluster, worker, "chown", "-h", "65532:65532", "--", str(path))
    owned = path.stat()
    assert (owned.st_uid, owned.st_gid) == (65532, 65532)


async def test_placement_rwx(backend_case: BackendCase) -> None:
    # Requirement: a shared test mount is read and appended on genuinely different workers.
    case = backend_case
    first_node = f"{case.cluster.name}-worker"
    second_node = f"{case.cluster.name}-worker2"

    async def schedule(action: str, node: str) -> None:
        await node_command(
            case.cluster,
            f"{case.cluster.name}-control-plane",
            "kubectl",
            "--kubeconfig=/etc/kubernetes/admin.conf",
            action,
            node,
        )

    taps = {"first": AttemptTap("first"), "second": AttemptTap("second")}
    accepted: list[Document] = []
    backend = placement_backend(taps, accepted)
    async with volume_cleanup() as cleanup:
        await prepare_mount(case.cluster, cleanup)
        storage_class = await create_shared_volume(case.cluster, cleanup)
        cleanup.push_async_callback(schedule, "uncordon", second_node)
        await schedule("cordon", second_node)
        lease = await backend.prepare_run(
            case.run(RunOptions(access_mode="ReadWriteMany", storage_class=storage_class))
        )
        cleanup.push_async_callback(finish_placement, case.cluster, backend, lease)
        async with observing(case.cluster) as observer:
            first = await backend.run_command(
                case.command(
                    CommandOptions(
                        case.images.regular,
                        "from pathlib import Path; Path('shared.txt').write_bytes(b'first\\n')",
                        "first",
                    )
                ),
                lease,
            )
            assert (first.outcome, first.exit_code) == ("completed", 0)
            one = await observer.running(attempt_uid(taps["first"]))
            assert one.node == first_node
            await schedule("uncordon", second_node)
            cleanup.push_async_callback(schedule, "uncordon", first_node)
            await schedule("cordon", first_node)
            second = await backend.run_command(
                mawk_command(
                    case,
                    'BEGIN { print "second" >> "shared.txt"; close("shared.txt"); '
                    'while ((getline line < "shared.txt") > 0) print line }',
                    "second",
                ),
                lease,
            )
            assert (second.outcome, second.stdout) == ("completed", "first\nsecond\n")
            two = await observer.running(attempt_uid(taps["second"]))
            assert two.node == second_node
            await check_placement(case.cluster, lease, accepted, shared=storage_class)
