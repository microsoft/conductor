"""Fail-closed retained-volume checks against real replacement and consumers."""

from __future__ import annotations

import json
from contextlib import AsyncExitStack
from hashlib import sha256
from typing import Literal, assert_never
from uuid import uuid4

import pytest

from conductor.execution.errors import ExecutionSpecError, WorkspaceAttachError
from conductor.execution.kubernetes import KubernetesRunnerBackend
from conductor.execution.kubernetes_workspace import MANUAL
from conductor.execution.types import WorkspaceLease
from conductor.execution.workspace_transfer import line
from tests.test_execution.kubernetes_observe import (
    AttemptTap,
    TapFactory,
    lease_location,
    observing,
)
from tests.test_execution.kubernetes_volumes import (
    admin_api,
    assert_workspace_inventory_empty,
    delete_claim,
    delete_owned,
    local_volume,
    node_command,
    remove_stage_marker,
    set_active_owner,
    volume_cleanup,
)
from tests.test_execution.kubernetes_workspace_cases import (
    BackendCase,
    CommandOptions,
    RunOptions,
)
from tests.test_execution.test_kubernetes_backend import identity

type Damage = Literal["lost", "replaced", "active", "consumer"]


async def create_consumer(case: BackendCase, claim: str, cleanup: AsyncExitStack) -> str:
    name = "fixture-consumer-" + uuid4().hex
    body = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name},
        "spec": {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "containers": [
                {
                    "name": "consumer",
                    "image": case.images.regular,
                    "command": ["python", "-I", "-c", "import signal; signal.pause()"],
                    "volumeMounts": [{"name": "workspace", "mountPath": "/volume"}],
                }
            ],
            "volumes": [{"name": "workspace", "persistentVolumeClaim": {"claimName": claim}}],
        },
    }
    async with (
        admin_api(case.cluster) as api,
        api.call_api("POST", namespace=case.cluster.namespace, url="pods", json=body) as response,
    ):
        uid = response.json()["metadata"]["uid"]
        assert isinstance(uid, str) and uid
        cleanup.push_async_callback(delete_owned, case.cluster, f"pods/{name}", uid)
        return uid


async def assert_immutable(case: BackendCase, lease: WorkspaceLease, payload: bytes) -> None:
    volume = await local_volume(case.cluster, lease)
    path = volume.path / "tree/main/immutable.bin"
    observed = await node_command(case.cluster, volume.node, "sha256sum", str(path))
    size = await node_command(case.cluster, volume.node, "stat", "-c", "%s", str(path))
    assert observed.split()[0] == sha256(payload).hexdigest()
    assert int(size.strip()) == len(payload)


@pytest.mark.parametrize("damage", ["lost", "replaced", "active", "consumer"])
async def test_retain_marker(backend_case: BackendCase, damage: Damage) -> None:
    # Requirement: stale state never restages bytes or deletes a replacement/consumer volume.
    case = backend_case
    payload = b"\0immutable\xff"
    taps = {"write": AttemptTap("write"), "check": AttemptTap("check")}
    factory = TapFactory(taps)
    backend = KubernetesRunnerBackend(factory.connect)
    run = case.run(RunOptions(persistence="on-failure"))
    async with volume_cleanup() as cleanup:
        lease = await backend.prepare_run(run)
        name, cleanup_uid = lease_location(lease)
        assert cleanup_uid

        async def release_claim() -> None:
            await delete_claim(case.cluster, name, cleanup_uid)

        cleanup.push_async_callback(release_claim)
        cleanup.push_async_callback(backend.finalize_run, lease, "failed", retain=True)
        observer = await cleanup.enter_async_context(observing(case.cluster))
        written = await backend.run_command(
            case.command(
                CommandOptions(
                    case.images.regular,
                    "from pathlib import Path; "
                    f"Path('immutable.bin').write_bytes(bytes.fromhex('{payload.hex()}'))",
                    "write",
                )
            ),
            lease,
        )
        assert (written.outcome, written.exit_code) == ("completed", 0)
        await backend.finalize_run(lease, "failed", retain=True)
        await assert_immutable(case, lease, payload)
        saved = identity(lease)
        fresh = KubernetesRunnerBackend(factory.connect)
        async with volume_cleanup() as damage_cleanup:
            match damage:
                case "lost":
                    await remove_stage_marker(case.cluster, lease)
                    factory.verifications = []
                    current = await fresh.attach_run(run, saved, expect_staged=True)

                    async def finish_lost() -> None:
                        try:
                            await fresh.finalize_run(current, "failed")
                        except ExecutionSpecError as error:
                            if type(error) is not ExecutionSpecError or str(error) != MANUAL:
                                raise
                            return
                        raise AssertionError("Lost marker did not prevent finalization")

                    async with volume_cleanup() as attached:
                        attached.push_async_callback(finish_lost)
                        result = await fresh.run_command(
                            case.command(
                                CommandOptions(
                                    case.images.regular,
                                    "from pathlib import Path; "
                                    "Path('immutable.bin').write_bytes(b'replaced')",
                                    "check",
                                )
                            ),
                            current,
                        )
                        assert result.outcome == "start_failed"
                        # A denied Pod or a lost transport is not a marker refusal.
                        assert len(factory.verifications) == 1
                        verify = factory.verifications[0]
                        assert run.bundle is not None
                        header = line(staging_digest=run.bundle.staging_digest)
                        assert verify.sent == [b"\0" + header, b"\xff\0"]
                        assert verify.completed and not verify.stdout
                        assert verify.stderr == (
                            b"Workspace operation failed; check volume and rebuild runner_image.\n"
                        )
                        assert json.loads(verify.status)["status"] == "Failure"
                    await assert_immutable(case, lease, payload)
                case "replaced":
                    namespace = case.cluster.namespace
                    url = f"persistentvolumeclaims/{name}"
                    async with (
                        admin_api(case.cluster) as api,
                        api.call_api(namespace=namespace, url=url) as response,
                    ):
                        claim = response.json()
                    assert claim["metadata"]["uid"] == cleanup_uid
                    await delete_claim(case.cluster, name, cleanup_uid)
                    for key in ("uid", "resourceVersion", "creationTimestamp", "deletionTimestamp"):
                        claim["metadata"].pop(key, None)
                    claim.pop("status", None)
                    async with (
                        admin_api(case.cluster) as api,
                        api.call_api(
                            "POST", namespace=namespace, url="persistentvolumeclaims", json=claim
                        ) as response,
                    ):
                        replacement = response.json()["metadata"]["uid"]
                        assert replacement and replacement != cleanup_uid
                        cleanup_uid = replacement
                    with pytest.raises(WorkspaceAttachError):
                        await fresh.attach_run(run, saved, expect_staged=True)
                    async with (
                        admin_api(case.cluster) as api,
                        api.call_api(namespace=namespace, url=url) as response,
                    ):
                        assert response.json()["metadata"]["uid"] == cleanup_uid
                case "active":
                    await set_active_owner(case.cluster, lease)
                    with pytest.raises(WorkspaceAttachError):
                        await fresh.attach_run(run, saved, expect_staged=True)
                    await assert_immutable(case, lease, payload)
                case "consumer":
                    uid = await create_consumer(case, name, damage_cleanup)
                    cleanup.push_async_callback(observer.stopped, uid)
                    await observer.active(uid)
                    with pytest.raises(WorkspaceAttachError):
                        await fresh.attach_run(run, saved, expect_staged=True)
                    await assert_immutable(case, lease, payload)
                case unreachable:
                    assert_never(unreachable)
            assert taps["write"].execs == taps["write"].grants == 1
            assert taps["check"].execs == taps["check"].grants == 0
    await assert_workspace_inventory_empty(case.cluster)
