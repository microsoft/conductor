"""A failure checkpoint and the same retained disk across two wheel processes."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Final

from conductor.engine.checkpoint import CheckpointManager
from conductor.engine.workspace_claim import workspace_claim_path
from conductor.execution.types import WorkspaceLease
from tests.test_execution.kubernetes_cli import Case, Run
from tests.test_execution.kubernetes_observe import lease_location
from tests.test_execution.kubernetes_volumes import (
    admin_api,
    assert_workspace_inventory_empty,
    delete_idle_claim,
    local_volume,
    node_command,
    volume_cleanup,
)

FLOW: Final = """workflow:
  name: retained
  entry_point: seed
  defaults: {restart: {mode: rerun}}
  workspace: {persistence: on-failure}
agents:
- name: seed
  type: script
  execution:
    profile: regular
    secrets: [{ref: sample, scope: script, delivery: {env: SCOPED}}]
  command: python
  args:
  - -c
  - |
    import hashlib, os
    assert 'CLI_INPUT' not in os.environ
    assert hashlib.sha256(os.environ['SCOPED'].encode()).hexdigest() == 'EXPECTED_HASH'
    with open('result.txt', 'x') as out:
        out.write('seed')
    print('matched')
  routes: [{to: finish}]
- name: finish
  type: script
  execution: {profile: regular}
  command: python
  args:
  - -c
  - |
    import json, os, pathlib
    assert not {'CLI_INPUT', 'SCOPED'}.intersection(os.environ)
    path = pathlib.Path('result.txt')
    before = path.read_text()
    if before == 'seed':
        path.write_text('seed-edited')
        print('not-json')
    else:
        print(json.dumps({'prior': before}))
  output: {prior: {type: string}}
  routes: [{to: $end}]
output: {proof: '{{ seed.output.stdout | trim }}-{{ finish.output.prior }}'}
"""


@dataclass(frozen=True, slots=True)
class Saved:
    case: Case
    checkpoint: Path
    lease: WorkspaceLease

    async def contents(self) -> None:
        volume = await local_volume(self.case.cluster, self.lease)
        path = volume.path / "tree/main/result.txt"
        data = await node_command(self.case.cluster, volume.node, "cat", "--", str(path))
        self.case.private(data.encode())
        assert data == "seed-edited"

    async def resume(self, expected: int) -> Run:
        assert not workspace_claim_path(self.lease.lease_id).exists()
        return await self.case.invoke("resume", "--from", str(self.checkpoint), expected=expected)

    async def finish(self) -> None:
        run = await self.resume(0)
        assert "matched-seed-edited" in run.stdout
        assert [row[1] for row in run.rows("exec")] == ["verify", "run"]
        assert not run.rows("create")
        name, uid = lease_location(self.lease)
        assert {row[0] for row in run.rows("bound")} == {uid}
        assert {row[2] for row in run.rows("pod")} == {name}
        assert [e["agent_name"] for e in run.events if e["type"] == "script_started"] == ["finish"]
        assert run.event("script_completed", "finish")["exit_code"] == 0
        assert not self.checkpoint.exists()
        await assert_workspace_inventory_empty(self.case.cluster)
        print("resumed and released", uid)


async def check_default(case: Case, lease: WorkspaceLease) -> None:
    """The cluster, not a privileged application lookup, supplies the RWO class."""
    import kr8s

    cluster = case.cluster
    name, uid = lease_location(lease)
    api = await kr8s.asyncio.api(
        kubeconfig=str(case.config),
        context=cluster.app_context,
        namespace=cluster.namespace,
        serviceaccount="",
    )
    try:
        async with api.call_api(
            version="storage.k8s.io/v1", url="storageclasses/standard", raise_for_status=False
        ) as response:
            assert response.status_code == 403
    finally:
        if api._session is not None:
            await api._session.aclose()
    async with admin_api(cluster) as admin:
        async with admin.call_api(version="storage.k8s.io/v1", url="storageclasses/standard") as r:
            annotations = r.json()["metadata"]["annotations"]
            assert annotations["storageclass.kubernetes.io/is-default-class"] == "true"
        async with admin.call_api(
            namespace=cluster.namespace, url=f"persistentvolumeclaims/{name}"
        ) as r:
            body = r.json()
    assert body["metadata"]["uid"] == uid and body["status"]["phase"] == "Bound"
    assert body["spec"]["storageClassName"] == "standard"
    assert body["spec"]["accessModes"] == ["ReadWriteOnce"]
    print("omitted -> Bound standard; application GET denied", uid)


@asynccontextmanager
async def interrupted(case: Case) -> AsyncIterator[Saved]:
    """Own only the exact PVC returned by this invocation's successful create."""
    digest = sha256(case.secret.encode()).hexdigest()
    case.flow.write_text(FLOW.replace("EXPECTED_HASH", digest))
    async with volume_cleanup() as cleanup:
        run = await case.start(expected=1)
        ((name, uid, omitted),) = run.rows("create")

        async def fallback() -> None:
            async with (
                admin_api(case.cluster) as admin,
                admin.call_api(
                    namespace=case.cluster.namespace,
                    url=f"persistentvolumeclaims/{name}",
                    raise_for_status=False,
                ) as response,
            ):
                if response.status_code == 404:
                    return
                response.raise_for_status()
                if response.json()["metadata"]["uid"] != uid:
                    return
            await delete_idle_claim(case.cluster, name, uid)

        cleanup.push_async_callback(fallback)
        assert omitted == "True"
        assert [e[1] for e in run.rows("exec")] == ["stage", "run", "run"]
        assert run.event("script_completed", "seed")["stdout"] == "matched\n"
        failure = run.event("script_failed", "finish")
        assert failure["exit_code"] == 0 and failure["stdout"] == "not-json\n"
        assert failure["error_type"] == "ValidationError"
        assert "not valid JSON" in run.stdout + run.stderr
        checkpoint = run.event("checkpoint_saved", "finish")["path"]
        assert isinstance(checkpoint, str)
        path = Path(checkpoint)
        assert path.parent == case.root / "tmp/conductor/checkpoints"
        cp = CheckpointManager.load_checkpoint(path)
        assert cp.trigger == "failure" and cp.current_agent == "finish"
        assert cp.workspace and cp.workspace["executed_backends"] == ["kubernetes"]
        lease = WorkspaceLease(**cp.workspace["identities"]["kubernetes"])
        assert lease.lease_id == cp.run_id and lease_location(lease) == (name, uid)
        saved = Saved(case, path, lease)
        await saved.contents()
        volume = await local_volume(case.cluster, lease)
        # Only regular files in this private, textual training volume, including its marker.
        files = await node_command(
            case.cluster, volume.node, "find", str(volume.path), "-type", "f", "-print"
        )
        assert str(volume.path / ".conductor-staged") in files.splitlines()
        for file in files.splitlines():
            case.private(file.encode())
            data = await node_command(case.cluster, volume.node, "cat", "--", file)
            case.private(data.encode())
        print("failure checkpoint", uid, "private files checked", len(files.splitlines()))
        yield saved
        cleanup.pop_all()


# Requirement: default-class RWO resume verifies the original UID without replaying the seed.
async def test_cli_resume(cli_case: Case) -> None:
    async with interrupted(cli_case) as saved:
        await check_default(cli_case, saved.lease)
        await saved.finish()
