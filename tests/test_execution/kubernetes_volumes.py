"""Admin-only storage fixtures and independent observations for kind."""

from __future__ import annotations

import sys
from asyncio import create_task
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

import anyio
import httpx
from anyio.to_thread import run_sync

from conductor.execution.kubernetes import join
from conductor.execution.kubernetes_workspace import OWNER, STATE
from tests.test_execution.kubernetes_kind import KindCluster
from tests.test_execution.kubernetes_observe import lease_location

if TYPE_CHECKING:
    from kr8s.asyncio import Api

    from conductor.execution.types import WorkspaceLease


@asynccontextmanager
async def admin_api(cluster: KindCluster) -> AsyncIterator[Api]:
    import kr8s

    cluster.verify_active()
    with anyio.fail_after(60):
        api = await kr8s.asyncio.api(
            kubeconfig=str(cluster.kubeconfig),
            context=f"kind-{cluster.name}",
            namespace=cluster.namespace,
            serviceaccount="",
        )
    try:
        yield api
    finally:
        if api._session is not None:
            await api._session.aclose()


@asynccontextmanager
async def volume_cleanup() -> AsyncIterator[AsyncExitStack]:
    """Drain independent UID-bound callbacks even if the caller is cancelled twice."""
    import kr8s

    stack = AsyncExitStack()
    try:
        yield stack
    finally:
        primary = sys.exception()
        try:
            with anyio.CancelScope(shield=True):
                await join(create_task(stack.aclose()))
        except (
            AssertionError,
            LookupError,
            OSError,
            RuntimeError,
            ValueError,
            httpx.HTTPError,
            kr8s.ServerError,
            kr8s.APITimeoutError,
        ) as error:
            if primary is not None:
                raise primary from error
            raise


async def create_shared_volume(cluster: KindCluster, cleanup: AsyncExitStack) -> str:
    assert cluster.rwx_path is not None
    token = uuid4().hex
    name = "conductor-rwx-" + token
    labels = {"io.conductor.kind.cluster": cluster.name, "omo.temporary": "true"}
    async with admin_api(cluster) as api:
        async with api.call_api(
            "POST",
            version="storage.k8s.io/v1",
            url="storageclasses",
            json={
                "apiVersion": "storage.k8s.io/v1",
                "kind": "StorageClass",
                "metadata": {"name": name, "labels": labels},
                "provisioner": "kubernetes.io/no-provisioner",
                "reclaimPolicy": "Retain",
                "volumeBindingMode": "Immediate",
            },
        ) as response:
            cleanup.push_async_callback(
                delete_owned, cluster, f"storageclasses/{name}", response.json()["metadata"]["uid"]
            )
        async with api.call_api(
            "POST",
            version="v1",
            url="persistentvolumes",
            json={
                "apiVersion": "v1",
                "kind": "PersistentVolume",
                "metadata": {"name": name, "labels": labels},
                "spec": {
                    "capacity": {"storage": "64Mi"},
                    "accessModes": ["ReadWriteMany"],
                    "volumeMode": "Filesystem",
                    "persistentVolumeReclaimPolicy": "Retain",
                    "storageClassName": name,
                    "hostPath": {"path": str(cluster.rwx_path)},
                },
            },
        ) as response:
            pv_uid = response.json()["metadata"]["uid"]
            cleanup.push_async_callback(delete_owned, cluster, f"persistentvolumes/{name}", pv_uid)
    return name


@dataclass(frozen=True, slots=True)
class LocalVolume:
    path: Path
    node: str


async def local_volume(cluster: KindCluster, lease: WorkspaceLease) -> LocalVolume:
    name, uid = lease_location(lease)
    async with admin_api(cluster) as api:
        async with api.call_api(
            version="v1", namespace=cluster.namespace, url=f"persistentvolumeclaims/{name}"
        ) as response:
            claim = response.json()
        meta = claim["metadata"]
        assert meta["uid"] == uid and meta["name"] == name
        assert meta["namespace"] == cluster.namespace and not meta.get("deletionTimestamp")
        assert claim["status"]["phase"] == "Bound"
        pv = claim["spec"]["volumeName"]
        assert pv == f"pvc-{uid}"
        async with api.call_api(version="v1", url=f"persistentvolumes/{pv}") as response:
            volume = response.json()
        async with api.call_api(version="v1", url="nodes") as response:
            nodes = response.json()["items"]
    assert volume["metadata"]["name"] == pv and not volume["metadata"].get("deletionTimestamp")
    assert volume["status"]["phase"] == "Bound"
    spec = volume["spec"]
    ref = spec["claimRef"]
    assert (ref["uid"], ref["name"], ref["namespace"]) == (uid, name, cluster.namespace)
    (source,) = [spec[k] for k in ("local", "hostPath") if k in spec]
    path = Path(source["path"])
    assert path.is_absolute() and ".." not in path.parts and str(path) == source["path"]
    assert path.name == f"{pv}_{cluster.namespace}_{name}"
    (term,) = spec["nodeAffinity"]["required"]["nodeSelectorTerms"]
    (selector,) = term
    (field,) = term[selector]
    (value,) = field["values"]
    assert field["operator"] == "In" and isinstance(value, str) and value
    hostname = "kubernetes.io/hostname"
    by_label = selector == "matchExpressions" and field["key"] == hostname
    assert by_label or (selector == "matchFields" and field["key"] == "metadata.name")
    (worker,) = [
        item["metadata"]
        for item in nodes
        if (item["metadata"]["labels"].get(hostname) if by_label else item["metadata"]["name"])
        == value
    ]
    assert not worker.get("deletionTimestamp")
    node = worker["name"]
    assert node in {f"{cluster.name}-worker", f"{cluster.name}-worker2"}
    assert meta["annotations"]["volume.kubernetes.io/selected-node"] == node
    resolved = await node_command(cluster, node, "readlink", "-e", "--", str(path))
    assert resolved.strip() == str(path)
    return LocalVolume(path, node)


async def node_command(cluster: KindCluster, node: str, *args: str) -> str:
    identity = await run_sync(cluster._run, ("docker", "inspect", "-f", "{{.Id}}", node))
    node_id = identity.stdout.strip()
    assert node_id in cluster._node_ids
    result = await run_sync(cluster._run, ("docker", "exec", node_id, *args))
    return result.stdout


async def remove_stage_marker(cluster: KindCluster, lease: WorkspaceLease) -> None:
    volume = await local_volume(cluster, lease)
    path = volume.path / ".conductor-staged"
    _ = await node_command(cluster, volume.node, "rm", "--", str(path))


async def set_active_owner(cluster: KindCluster, lease: WorkspaceLease) -> None:
    name, uid = lease_location(lease)
    url = f"persistentvolumeclaims/{name}"
    owner = "fixture-foreign-owner"
    async with admin_api(cluster) as api:
        async with api.call_api(namespace=cluster.namespace, url=url) as response:
            before = response.json()["metadata"]
        assert before["uid"] == uid and not before.get("deletionTimestamp")
        assert before["annotations"][STATE] == "idle"
        assert before["annotations"][OWNER] != owner
        patch = [
            {"op": "test", "path": "/metadata/uid", "value": uid},
            {"op": "test", "path": "/metadata/resourceVersion", "value": before["resourceVersion"]},
            {"op": "replace", "path": f"/metadata/annotations/{OWNER}", "value": owner},
            {"op": "replace", "path": f"/metadata/annotations/{STATE}", "value": "active"},
        ]
        async with api.call_api(
            "PATCH",
            namespace=cluster.namespace,
            url=url,
            headers={"Content-Type": "application/json-patch+json"},
            json=patch,
        ) as response:
            after = response.json()["metadata"]
        assert after["uid"] == uid
        assert after["annotations"][OWNER] == owner
        assert after["annotations"][STATE] == "active"


async def delete_claim(cluster: KindCluster, name: str, uid: str) -> None:
    await delete_owned(cluster, f"persistentvolumeclaims/{name}", uid)


async def delete_owned(cluster: KindCluster, url: str, uid: str) -> None:
    await _delete_owned(cluster, url, uid, idle_only=False)


async def delete_idle_claim(cluster: KindCluster, name: str, uid: str) -> None:
    await _delete_owned(cluster, f"persistentvolumeclaims/{name}", uid, idle_only=True)


async def _delete_owned(cluster: KindCluster, url: str, uid: str, *, idle_only: bool) -> None:
    """A DELETE acknowledgement is not proof that finalizers have released the name."""
    assert isinstance(uid, str) and uid
    version = "storage.k8s.io/v1" if url.startswith("storageclasses/") else "v1"
    namespace = cluster.namespace if url.startswith(("persistentvolumeclaims/", "pods/")) else None
    with anyio.fail_after(90):
        async with admin_api(cluster) as api:
            preconditions = {"uid": uid}
            if idle_only:
                # Fence reactivation of the same UID between observation and deletion.
                async with api.call_api(version=version, namespace=namespace, url=url) as response:
                    meta = response.json()["metadata"]
                assert meta["uid"] == uid and not meta.get("deletionTimestamp")
                assert meta["annotations"][STATE] == "idle"
                revision = meta["resourceVersion"]
                assert isinstance(revision, str) and revision
                preconditions["resourceVersion"] = revision
            async with api.call_api(
                "DELETE",
                version=version,
                namespace=namespace,
                url=url,
                raise_for_status=False,
                json={"preconditions": preconditions},
            ) as response:
                if response.status_code == 404:
                    return
                response.raise_for_status()
            while True:
                async with api.call_api(
                    version=version, namespace=namespace, url=url, raise_for_status=False
                ) as response:
                    if response.status_code == 404:
                        return
                    response.raise_for_status()
                    assert response.json()["metadata"]["uid"] == uid
                await anyio.sleep(0.25)


async def assert_workspace_inventory_empty(cluster: KindCluster) -> None:
    async with admin_api(cluster) as api:
        for resource in ("pods", "persistentvolumeclaims"):
            async with api.call_api(
                version="v1", namespace=cluster.namespace, url=resource
            ) as response:
                items = response.json()["items"]
            assert not [
                item
                for item in items
                if item["metadata"].get("labels", {}).get("io.conductor.managed") == "true"
            ]
