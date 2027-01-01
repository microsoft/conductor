"""Operator drills on disposable training claims only."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256

from conductor.engine.workspace_claim import acquire_workspace_claim, workspace_claim_path
from conductor.execution.kubernetes_client import Document
from conductor.execution.kubernetes_workspace import OWNER, STATE, document, text
from tests.test_execution.kubernetes_cli import Case, Run
from tests.test_execution.kubernetes_cli_resume import Saved, interrupted
from tests.test_execution.kubernetes_observe import lease_location, observing
from tests.test_execution.kubernetes_retain_cases import create_consumer
from tests.test_execution.kubernetes_volumes import (
    admin_api,
    assert_workspace_inventory_empty,
    delete_idle_claim,
    local_volume,
    node_command,
    remove_stage_marker,
    set_active_owner,
    volume_cleanup,
)
from tests.test_execution.kubernetes_workspace_cases import BackendCase


async def snapshot(saved: Saved) -> Document:
    """Re-establish ownership and quiescence after the CLI has been reaped."""
    cluster = saved.case.cluster
    name, uid = lease_location(saved.lease)
    assert not workspace_claim_path(saved.lease.lease_id).exists()
    cluster._validate_kubeconfig()
    async with admin_api(cluster) as api:
        async with api.call_api(url=f"namespaces/{cluster.namespace}") as r:
            assert r.json()["metadata"]["uid"] == cluster._namespace_uid
        async with api.call_api(namespace=cluster.namespace, url="pods") as r:
            page = r.json()
            assert not page["metadata"].get("continue") and page["items"] == []
        async with api.call_api(
            namespace=cluster.namespace, url=f"persistentvolumeclaims/{name}"
        ) as r:
            body = r.json()
    meta = body["metadata"]
    assert (meta["name"], meta["uid"], meta["namespace"]) == (name, uid, cluster.namespace)
    assert not meta.get("deletionTimestamp") and body["status"]["phase"] == "Bound"
    assert meta["annotations"]["io.conductor.run_id"] == saved.lease.lease_id
    assert meta["annotations"]["io.conductor.incarnation"] == saved.lease.incarnation
    return meta


async def release_owner(saved: Saved, owner_hash: str, *, stale: str = "") -> None:
    """A failed comparison stops this attempt. Never retry against a new owner."""
    cluster = saved.case.cluster
    name, uid = lease_location(saved.lease)
    meta = await snapshot(saved)
    annotations = document(meta["annotations"])
    owner = text(annotations[OWNER])
    assert annotations[STATE] == "active" and sha256(owner.encode()).hexdigest() == owner_hash
    version = text(meta["resourceVersion"])
    assert stale != version
    patch = [
        {"op": "test", "path": "/metadata/uid", "value": uid},
        {"op": "test", "path": "/metadata/resourceVersion", "value": stale or version},
        {"op": "test", "path": f"/metadata/annotations/{OWNER}", "value": owner},
        {"op": "test", "path": f"/metadata/annotations/{STATE}", "value": "active"},
        {"op": "replace", "path": f"/metadata/annotations/{STATE}", "value": "idle"},
    ]
    async with (
        admin_api(cluster) as api,
        api.call_api(
            "PATCH",
            namespace=cluster.namespace,
            url=f"persistentvolumeclaims/{name}",
            headers={"Content-Type": "application/json-patch+json"},
            json=patch,
            raise_for_status=False,
        ) as response,
    ):
        print("conditional recovery", uid, response.status_code)
        if stale:
            assert response.status_code in (409, 422)
            assert await snapshot(saved) == meta
            return
        response.raise_for_status()
        after = response.json()["metadata"]
        assert after["uid"] == uid and after["annotations"][STATE] == "idle"
        assert after["annotations"][OWNER] == owner


async def refused(saved: Saved) -> Run:
    run = await saved.resume(1)
    assert "verify ownership" in run.stdout + run.stderr
    assert not run.rows("create") and not run.rows("pod") and not run.rows("exec")
    assert not any(e["type"] in ("script_started", "script_completed") for e in run.events)
    return run


async def replacement(saved: Saved) -> None:
    """Bind a fresh same-name claim and put independent control bytes on it."""
    case = saved.case
    cluster = case.cluster
    name, uid = lease_location(saved.lease)
    meta = await snapshot(saved)
    annotations = {
        k: v for k, v in document(meta["annotations"]).items() if k.startswith("io.conductor.")
    }
    body = {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": name, "annotations": annotations, "labels": meta["labels"]},
        "spec": {
            "accessModes": ["ReadWriteOnce"],
            "resources": {"requests": {"storage": "64Mi"}},
        },
    }
    await delete_idle_claim(cluster, name, uid)
    async with volume_cleanup() as cleanup:
        async with (
            admin_api(cluster) as api,
            api.call_api(
                "POST", namespace=cluster.namespace, url="persistentvolumeclaims", json=body
            ) as response,
        ):
            new = text(response.json()["metadata"]["uid"])
            assert new != uid
            cleanup.push_async_callback(delete_idle_claim, cluster, name, new)
        assert saved.lease.location
        lease = replace(saved.lease, location=saved.lease.location.replace(uid, new))
        async with observing(cluster) as watch:
            async with volume_cleanup() as consumer:
                fixture = BackendCase(cluster, case.images, case.root)
                pod = await create_consumer(fixture, name, consumer)
                await watch.active(pod)
                volume = await local_volume(cluster, lease)
                path = str(volume.path / "control")
                await node_command(cluster, volume.node, "cp", "--", "/etc/hostname", path)
                control = await node_command(cluster, volume.node, "sha256sum", "--", path)
            await watch.stopped(pod)
        current = replace(saved, lease=lease)
        before = await snapshot(current)
        run = await refused(saved)
        assert {row[0] for row in run.rows("bound")} == {new}
        assert await snapshot(current) == before
        assert await local_volume(cluster, lease) == volume
        assert await node_command(cluster, volume.node, "sha256sum", "--", path) == control
        print("replacement preserved", uid, new)


# Requirement: reject marker loss, substitution and active ownership without running a script.
async def test_cli_refuse(cli_case: Case) -> None:
    cluster = cli_case.cluster
    async with interrupted(cli_case) as saved:
        await snapshot(saved)
        await remove_stage_marker(cluster, saved.lease)
        run = await saved.resume(1)
        assert [row[1] for row in run.rows("exec")] == ["verify"]
        assert run.rows("receiver-error") == [[]] and not run.rows("create")
        assert not any(e["type"] == "script_completed" for e in run.events)
        await saved.contents()
        # A failed verify fences this generation. Only the operator can clear it.
        run_id = saved.lease.lease_id
        assert workspace_claim_path(run_id).exists()
        # Reclaim only a dead CLI with no outstanding create intent.
        claim = acquire_workspace_claim(run_id)
        claim.release()
        await release_owner(saved, run.rows("bound")[-1][1])
        await delete_idle_claim(cluster, *lease_location(saved.lease))
    async with interrupted(cli_case) as saved:
        await replacement(saved)
    async with interrupted(cli_case) as saved:
        previous = await snapshot(saved)
        await set_active_owner(cluster, saved.lease)
        active = await snapshot(saved)
        await refused(saved)
        assert await snapshot(saved) == active
        await saved.contents()
        owner_hash = sha256(b"fixture-foreign-owner").hexdigest()
        await release_owner(saved, owner_hash, stale=text(previous["resourceVersion"]))
        await saved.contents()
        await release_owner(saved, owner_hash)
        await saved.contents()
        await saved.finish()
    await assert_workspace_inventory_empty(cluster)
