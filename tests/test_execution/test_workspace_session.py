"""Session wiring requirements for retained execution workspaces."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from conductor.bundle.collector import CollectedAgentDependencies
from conductor.config.environment import (
    EnvironmentDocument,
    ResolvedEnvironment,
    builtin_local_environment,
)
from conductor.config.loader import load_config
from conductor.engine import kubernetes_api
from conductor.engine.execution_resolution import BACKEND_FACTORIES, ExecutionResolverSession
from conductor.engine.run_manifest import compile_run_manifest
from conductor.engine.workspace_claim import (
    WorkspaceClaim,
    WorkspaceClaimError,
    acquire_workspace_claim,
)
from conductor.exceptions import ConfigurationError, ExecutionError
from conductor.execution import (
    LocalRunnerBackend,
    RunnerCapabilities,
    RunSpec,
    WorkspaceIdentity,
    WorkspaceLease,
)
from conductor.execution.docker import DockerRunnerBackend, _DockerAdmission
from conductor.execution.errors import ExecutionSpecError, WorkspaceAttachError
from conductor.execution.kubernetes_client import UncertainWrite
from conductor.execution.kubernetes_workspace import STATE, reservation_name
from conductor.execution.types import BundleRef, CommandSpec, ResolvedExecutionSpec
from tests.test_execution.kubernetes_fake import PVC, Cluster, run_spec
from tests.test_execution.test_docker_agent_realm import _bundle, _rows, _spec


@dataclass
class RetainedBackend(LocalRunnerBackend):
    prepared: list[RunSpec] = field(default_factory=list)
    attached: list[tuple[RunSpec, WorkspaceIdentity, bool]] = field(default_factory=list)
    finalized: list[tuple[WorkspaceLease, str, bool]] = field(default_factory=list)

    def capabilities(self) -> RunnerCapabilities:
        return RunnerCapabilities(True, False, True, False, retained_workspace=True)

    async def prepare_run(self, run: RunSpec) -> WorkspaceLease:
        self.prepared.append(run)
        return WorkspaceLease(run.run_id, "docker", "new")

    async def attach_run(
        self, run: RunSpec, identity: WorkspaceIdentity, *, expect_staged: bool = False
    ) -> WorkspaceLease:
        self.attached.append((run, identity, expect_staged))
        return WorkspaceLease(identity.lease_id, "docker", identity.incarnation)

    async def finalize_run(self, lease, outcome, *, retain: bool = False) -> None:
        self.finalized.append((lease, outcome, retain))


def _session(docker: RetainedBackend) -> ExecutionResolverSession:
    session = ExecutionResolverSession(builtin_local_environment())
    session.backends["docker"] = docker
    return session


@pytest.mark.asyncio
async def test_local_lease_gets_no_retention_while_docker_gets_policy() -> None:
    # Requirement: local prepare succeeds even for a Docker-retained run.
    docker = RetainedBackend()
    session = _session(docker)
    await session.prepare_leases(RunSpec("run", workspace_persistence="durable"))
    assert session.leases["local"].backend == "local"
    assert docker.prepared[0].workspace_persistence == "durable"
    assert set(session.workspace_identities()) == {"docker"}
    await session.finalize_leases("succeeded")


@pytest.mark.asyncio
async def test_resume_attaches_only_named_backend_with_staging_flag() -> None:
    # Requirement: identity routes to attach while the local backend prepares normally.
    docker = RetainedBackend()
    session = _session(docker)
    identity = WorkspaceIdentity("docker", "run", "saved")
    await session.prepare_leases(
        RunSpec("run", workspace_persistence="on-failure"),
        resume_identities={"docker": identity},
        expect_staged={"docker": True, "local": False},
    )
    assert docker.attached == [(RunSpec("run", workspace_persistence="on-failure"), identity, True)]
    assert docker.prepared == []
    assert session.leases["local"].backend == "local"
    assert session.workspace_identities()["docker"].incarnation == "saved"
    await session.finalize_leases("succeeded", retain=True)
    assert docker.finalized[0][1:] == ("succeeded", True)


@pytest.mark.asyncio
async def test_unknown_backend_identity_is_configuration_error() -> None:
    # Requirement: checkpoint identities never disappear silently.
    session = ExecutionResolverSession(builtin_local_environment())
    with pytest.raises(ConfigurationError, match="missing"):
        await session.prepare_leases(
            RunSpec("run"), resume_identities={"missing": WorkspaceIdentity("missing", "run", "x")}
        )
    assert session.leases == {}


@pytest.mark.asyncio
async def test_late_backend_attaches_using_saved_identity(monkeypatch) -> None:
    # Requirement: a late-discovered backend uses the stored per-backend resume map.
    docker = RetainedBackend()
    monkeypatch.setitem(BACKEND_FACTORIES, "docker", lambda: docker)
    session = ExecutionResolverSession(builtin_local_environment())
    identity = WorkspaceIdentity("docker", "run", "saved")
    await session.prepare_leases(
        RunSpec("run", bundle=BundleRef("sha256:x", "/tmp/store")),
        resume_identities={"docker": identity},
    )
    await session.ensure_backends(["docker"])
    assert docker.attached[0][1:] == (identity, False)


@pytest.mark.parametrize("stage", ["prepare", "attach", "bundle", "docker"])
async def test_late_docker_prepare_not_published(
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    mcp_run: RunSpec,
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
) -> None:
    # Requirement: a stale response cannot publish a backend, lease or topology into B.
    session = ExecutionResolverSession(builtin_local_environment())
    docker = RetainedBackend()
    backend, log, _ = fake_realm
    selected = backend if stage == "docker" else docker
    monkeypatch.setitem(BACKEND_FACTORIES, "docker", lambda: selected)
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause() -> None:
        entered.set()
        await asyncio.wait_for(release.wait(), 5)

    async def prepare(
        run: RunSpec, *, _admission: _DockerAdmission | None = None
    ) -> WorkspaceLease:
        if stage == "docker":
            # Requirement: discard the actual registration without sweeping the next root.
            lease = await DockerRunnerBackend.prepare_run(backend, run, _admission=_admission)
            await pause()
            return lease
        await pause()
        return await RetainedBackend.prepare_run(docker, run)

    async def attach(
        run: RunSpec, identity: WorkspaceIdentity, *, expect_staged: bool
    ) -> WorkspaceLease:
        await pause()
        return await RetainedBackend.attach_run(docker, run, identity, expect_staged=expect_staged)

    async def materialize(
        *args, on_topology: Callable[[tuple[CollectedAgentDependencies, ...]], None], **kwargs
    ) -> BundleRef:
        await pause()
        on_topology(())
        assert mcp_run.bundle is not None
        return mcp_run.bundle

    monkeypatch.setattr("conductor.engine.execution_resolution.materialize_run_bundle", materialize)
    monkeypatch.setattr(selected, "prepare_run", prepare)
    monkeypatch.setattr(docker, "attach_run", attach)
    session.begin_generation()
    if stage == "prepare":
        session.backends["docker"] = docker
        pending = asyncio.create_task(session.prepare_leases(mcp_run))
    else:
        identity = WorkspaceIdentity("docker", mcp_run.run_id, "original")
        if stage == "docker":
            mcp_run = replace(mcp_run, workspace_persistence="durable")
        await session.prepare_leases(
            replace(mcp_run, bundle=None) if stage == "bundle" else mcp_run,
            resume_identities={"docker": identity} if stage == "attach" else None,
        )
        pending = asyncio.create_task(session.ensure_backends(["docker"]))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        before = log.read_bytes() if stage == "docker" else b""
        if stage == "docker":
            assert len(backend._lease_states) == 1
            assert before
        await session.finalize_leases("cancelled", retain=True)
        session.begin_generation()
        current = (CollectedAgentDependencies("B", "step", (), ()),)
        session.set_agent_dependencies(current)
    finally:
        release.set()
        result = await asyncio.wait_for(asyncio.gather(pending, return_exceptions=True), 3)
    assert session.agent_dependencies == current and session.run_bundle is None
    assert not session.leases and not docker.finalized
    assert ("docker" in session.backends) == (stage == "prepare")
    if stage == "docker":
        assert log.read_bytes() == before
        assert not backend._lease_states, result
    assert isinstance(result[0], ExecutionError)


@pytest.mark.parametrize("confirmed", [True, False], ids=["confirmed", "lost"])
async def test_unpublished_docker_create_fences_handoff(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], mcp_run: RunSpec, confirmed: bool
) -> None:
    # Requirement: even an unpublished volume write fences reuse until its response is confirmed.
    backend, log, store = fake_realm
    session = ExecutionResolverSession(builtin_local_environment())
    session.begin_generation()
    generation = session._lease_generation
    generation.claim = acquire_workspace_claim(mcp_run.run_id)
    held, respond = asyncio.Event(), asyncio.Event()
    cli = backend._run_docker

    async def hold_create(argv: Sequence[str]) -> tuple[int, str, str]:
        result = await cli(argv)
        if tuple(argv[:2]) == ("volume", "create"):
            assert result[0] == 0
            held.set()
            await asyncio.wait_for(respond.wait(), 10)
            if not confirmed:
                raise ConnectionError("volume create response lost")
        return result

    await session.prepare_leases(
        replace(mcp_run, workspace_persistence="durable"), claim_active=True
    )
    with (
        patch.dict(BACKEND_FACTORIES, docker=lambda: backend),
        patch.object(backend, "_run_docker", hold_create),
    ):
        pending = asyncio.create_task(session.ensure_backends(["docker"]))
        try:
            await asyncio.wait_for(held.wait(), 10)
            before = log.read_bytes()
            volumes = json.loads(store.read_text())["volumes"]
            assert f"conductor-ws-{mcp_run.run_id}" in volumes
            assert "docker" not in session.backends and session.lease_for_backend("docker") is None
            await asyncio.wait_for(session.finalize_leases("cancelled", retain=True), 5)
            generation.handoff(WorkspaceClaim.release)
            assert not pending.done()
            with pytest.raises(WorkspaceClaimError, match="held by PID"):
                acquire_workspace_claim(mcp_run.run_id)
        finally:
            respond.set()
            (result,) = await asyncio.wait_for(asyncio.gather(pending, return_exceptions=True), 5)

    if confirmed:
        assert isinstance(result, ExecutionSpecError)
        acquire_workspace_claim(mcp_run.run_id).release()
    else:
        assert isinstance(result, ConnectionError)
        with pytest.raises(WorkspaceClaimError, match="held by PID"):
            acquire_workspace_claim(mcp_run.run_id)
    assert "docker" not in session.backends and session.lease_for_backend("docker") is None
    assert log.read_bytes() == before
    assert json.loads(store.read_text())["volumes"] == volumes


async def test_docker_root_claim_stale_resource() -> None:
    # Requirement: an equal lease from a retained attempt cannot register against the new one.
    session = _session(RetainedBackend())
    run = RunSpec("same", workspace_persistence="durable")
    session.begin_generation()
    await session.prepare_leases(run)
    old = session.leases["docker"]
    identities = session.workspace_identities()
    await session.finalize_leases("failed", retain=True)
    session.begin_generation()
    await session.prepare_leases(run, resume_identities=identities)
    current = session.leases["docker"]
    assert old == current and old is not current
    closed: list[WorkspaceLease] = []

    async def close() -> None:
        closed.append(current)

    async def stale() -> None:
        raise RuntimeError("stale release")

    session.register_resource(current, close, lease=current)
    with pytest.raises(ExecutionError):
        session.register_resource(old, stale, lease=old)
    await session.finalize_leases("succeeded")
    assert closed == [current] and not session.quarantined


async def test_docker_root_claim_anonymous_generation(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
) -> None:
    # Requirement: only Docker receives a fresh ID when the caller supplied none.
    session = ExecutionResolverSession(builtin_local_environment())
    session.backends["docker"] = fake_realm[0]
    ids = set()
    for _ in range(2):
        session.begin_generation()
        await session.prepare_leases(RunSpec(""))
        ids.add(session.leases["docker"].lease_id)
        await session.finalize_leases("succeeded")
    assert "" not in ids and len(ids) == 2


def test_executed_backend_history_is_union() -> None:
    # Requirement: a fresh process cannot erase history restored from checkpoint.
    session = ExecutionResolverSession(builtin_local_environment())
    session.restore_executed_backends(["docker"])
    session.record_backend_execution("local")
    session.restore_executed_backends([])
    assert session.executed_backends() == frozenset({"docker", "local"})

    session.begin_generation()
    assert session.executed_backends() == frozenset()


def _kubernetes_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[ExecutionResolverSession, Cluster, RunSpec]:
    cluster = Cluster(tmp_path)
    monkeypatch.setattr(kubernetes_api, "connect", cluster.connect)
    config = tmp_path / "config"
    config.write_text(
        "contexts: [{name: dev, context: {cluster: test}}]\n"
        "clusters: [{name: test, cluster: {server: https://one.invalid}}]\n"
    )
    monkeypatch.setenv("KUBECONFIG", str(config))
    cluster.target = kubernetes_api.local_target("dev", "jobs")
    document = EnvironmentDocument.model_validate(
        {
            "default": "job",
            "profiles": {"job": {"backend": "kubernetes", "kubernetes": {"image": "step"}}},
            "kubernetes": {
                "context": "dev",
                "namespace": "jobs",
                "runner_image": "runner",
                "workspace": {"size": "2Gi", "access_mode": "ReadWriteMany"},
            },
        }
    )
    session = ExecutionResolverSession(
        ResolvedEnvironment(document=document, name="test", source="path", path=None, digest="test")
    )
    run = replace(run_spec(tmp_path / "bundle"), kubernetes=None)
    session._lease_generation.claim = acquire_workspace_claim(run.run_id)
    return session, cluster, run


@pytest.mark.parametrize("late", [False, True])
async def test_kubernetes_generation_owns_one_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    # Requirement: both paths use the environment, serialize issuance and forget unused consumers.
    session, cluster, run = _kubernetes_session(tmp_path, monkeypatch)
    generation = session._lease_generation
    names = ["kubernetes"]
    if not late:
        await session.ensure_backends(names)
    assert not cluster.log
    await session.prepare_leases(run, claim_active=True)
    await asyncio.gather(session.ensure_backends(names), session.ensure_backends(names))
    name = reservation_name(run.run_id)
    assert len(cluster.creates) == 1
    spec = cluster.objects[name]["spec"]
    assert spec["resources"] == {"requests": {"storage": "2Gi"}}
    assert spec["accessModes"] == ["ReadWriteMany"]
    old = session.leases["kubernetes"]
    identities = session.workspace_identities()
    assert identities["kubernetes"].location == old.location
    await session.finalize_leases("failed", retain=True)
    generation.handoff(WorkspaceClaim.release)
    annotations = cluster.objects[name]["metadata"]["annotations"]
    assert isinstance(annotations, dict) and annotations[STATE] == "idle"
    session.begin_generation()
    before = cluster.log.copy()
    await session.prepare_leases(replace(run, run_id="unused"))
    assert set(session.leases) == {"local"} and cluster.log == before
    await session.finalize_leases("succeeded")

    session.begin_generation()
    session.restore_kubernetes_target(cluster.target)
    session._lease_generation.claim = acquire_workspace_claim(run.run_id)
    await session.prepare_leases(run, claim_active=True, resume_identities=identities)
    await session.ensure_backends(names)
    current = session.leases["kubernetes"]
    assert current == old and current is not old
    with pytest.raises(ExecutionError):
        session.register_resource(old, AsyncMock(), lease=old)
    await session.finalize_leases("succeeded")
    session._lease_generation.handoff(WorkspaceClaim.release)
    assert not cluster.objects and len(cluster.creates) == 1


@pytest.mark.parametrize("phase", ["fresh", "resume", "null", "adapter", "cleanup"])
async def test_kubernetes_target_stays_pinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    # Requirement: neither a checkpoint nor a changed context permits lookup or cleanup elsewhere.
    session, cluster, run = _kubernetes_session(tmp_path, monkeypatch)
    await session.prepare_leases(run, claim_active=True)
    if phase in {"resume", "null"}:
        session.restore_kubernetes_target(None if phase == "null" else cluster.target)
    initial = session.kubernetes_checkpoint_fields(run.run_id)
    assert initial == {
        "kubernetes_reservation": reservation_name(run.run_id),
        "kubernetes_target": None if phase == "null" else cluster.target,
    }
    if phase == "cleanup":
        await session.ensure_backends(["kubernetes"])
    before = cluster.log.copy()
    if phase == "adapter":
        cluster.target = "sha256:" + "2" * 64
    elif phase != "null":
        config = tmp_path / "config"
        config.write_text(config.read_text().replace("one.invalid", "two.invalid"))
    assert session.kubernetes_checkpoint_fields(run.run_id) == initial
    if phase != "cleanup":
        with pytest.raises((ConfigurationError, WorkspaceAttachError)):
            await session.ensure_backends(["kubernetes"])
    await session.finalize_leases("succeeded")
    session._lease_generation.handoff(WorkspaceClaim.release)
    assert [row for row in cluster.log if row[0] != "close"] == before
    assert bool(cluster.objects) == (phase == "cleanup")


async def test_kubernetes_unpublished_post_fences_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: an unresolved POST keeps the durable claim even after the root has returned.
    session, cluster, run = _kubernetes_session(tmp_path, monkeypatch)
    await session.prepare_leases(run, claim_active=True)
    generation = session._lease_generation
    barrier = cluster.block("receipt:" + PVC)
    cluster.errors["receipt:" + PVC] = UncertainWrite()
    pending = asyncio.create_task(session.ensure_backends(["kubernetes"]))
    try:
        async with asyncio.timeout(5):
            await barrier.entered.wait()
            await session.finalize_leases("cancelled", retain=True)
            generation.handoff(WorkspaceClaim.release)
            with pytest.raises(WorkspaceClaimError):
                acquire_workspace_claim(run.run_id)
    finally:
        barrier.resume.set()
        with pytest.raises(WorkspaceAttachError):
            await pending
    fields = session.kubernetes_checkpoint_fields(run.run_id)
    assert fields.get("kubernetes_create_unconfirmed") is True
    with pytest.raises(WorkspaceClaimError):
        acquire_workspace_claim(run.run_id)
    assert not session.leases and "kubernetes" not in session.backends
    assert len(cluster.creates) == len(cluster.objects) == 1 and not cluster.deletes


async def test_technical_local_is_not_retained_even_when_capable(monkeypatch) -> None:
    # Requirement: capability alone never creates or exports a technical local filesystem identity.
    original = LocalRunnerBackend.capabilities
    monkeypatch.setattr(
        LocalRunnerBackend,
        "capabilities",
        lambda self: replace(original(self), retained_workspace=True),
    )
    docker = RetainedBackend()
    session = _session(docker)
    await session.prepare_leases(RunSpec("technical", workspace_persistence="durable"))
    assert session.leases["local"].location is None
    assert set(session.workspace_identities()) == {"docker"}
    await session.finalize_leases("succeeded")


@pytest.mark.parametrize("claim_active", [False, True])
async def test_late_local_consumer_uses_original_bundle_under_claim(
    tmp_path: Path, monkeypatch, claim_active: bool
) -> None:
    # Requirement: late preparation is claim-fenced and binds its original published topology.
    original = LocalRunnerBackend.capabilities
    monkeypatch.setattr(
        LocalRunnerBackend,
        "capabilities",
        lambda self: replace(original(self), retained_workspace=True),
    )
    path = tmp_path / "root.yaml"
    path.write_text(
        "workflow:\n  name: late\n  entry_point: mark\n"
        "  bundle: {assets: [late.py]}\n"
        "agents:\n  - {name: mark, type: set, value: ok, routes: [{to: $end}]}\n"
    )
    (tmp_path / "late.py").write_text(
        "from pathlib import Path\nPath('late-result').write_text('late bytes')\n"
    )
    child_path = tmp_path / "child.yaml"
    child_path.write_text(
        "workflow: {name: child, entry_point: script}\n"
        "agents:\n  - name: script\n    type: script\n    command: python\n"
        "    routes: [{to: $end}]\n"
    )
    environment = builtin_local_environment()
    session = ExecutionResolverSession(environment)
    claim = acquire_workspace_claim("late-local") if claim_active else None
    try:
        await session.prepare_leases(
            RunSpec("late-local", workspace_persistence="durable"),
            workflow_path=path,
            claim_active=claim is not None,
        )
        technical = session.leases["local"]
        assert technical.location is None and not session.workspace_identities()
        child = load_config(child_path)
        session.note_participants(
            child, compile_run_manifest(child, workflow_path=child_path, environment=environment)
        )
        if not claim_active:
            with pytest.raises(ConfigurationError, match="claim"):
                await session.ensure_backends(["local"])
            assert session.leases["local"] is technical
            assert session.workspace_identities() == {}
        else:
            await session.ensure_backends(["local"])
            backend = session.backends["local"]
            assert isinstance(backend, LocalRunnerBackend)
            lease = session.leases["local"]
            binding = backend.local_workspace_binding(lease)
            assert binding is not None and session.run_bundle is binding.bundle
            assert session.agent_dependencies == ()
            result = await backend.run_command(
                CommandSpec(
                    str(Path(sys.executable)),
                    ("./late.py",),
                    working_dir=str(Path(binding.work_root) / "main"),
                ),
                lease,
                on_dispatch=lambda: session.record_backend_execution("local"),
            )
            assert result.exit_code == 0
            assert (Path(binding.work_root) / "main/late-result").read_text() == "late bytes"
            assert session.executed_backends() == {"local"}
    finally:
        await session.finalize_leases("failed", retain=True)
        if claim is not None:
            claim.release()


@pytest.mark.parametrize("mode", ["sequential", "coordinated", "lost"])
async def test_docker_cleanup_result(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    mcp_run: RunSpec,
    caplog: pytest.LogCaptureFixture,
    mode: str,
) -> None:
    # Requirement: disposal diagnostics never change success or leak daemon text.
    backend, log, store = fake_realm
    session = ExecutionResolverSession(builtin_local_environment())
    session.backends["docker"] = backend
    await session.prepare_leases(mcp_run)
    lease = session.leases["docker"]
    result = await backend.run_command(
        CommandSpec("true", execution=ResolvedExecutionSpec("x")), lease
    )
    assert result.exit_code == 0
    if mode == "coordinated":
        session.register_resource(lease, AsyncMock(return_value=None), lease=lease)
    backend._cli_env["FAKE_DOCKER_SCENARIO"] = (
        "volume-removal-committed-unconfirmed" if mode == "lost" else "mcp-inventory-fails"
    )
    await session.finalize_leases("succeeded")
    assert not session.cleanup_uncertain
    assert "Docker cleanup failed" in caplog.text and "SECRET_DAEMON_VALUE" not in caplog.text
    commands = [row["argv"] for row in _rows(log)]
    assert sum(cmd[:2] == ["volume", "rm"] for cmd in commands) == int(mode == "lost")
    assert bool(json.loads(store.read_text())["volumes"]) is (mode != "lost")
    if mode == "lost":
        dashboard = AsyncMock()
        await session.close_cli_resource(dashboard.stop())
        dashboard.stop.assert_awaited_once()
        with pytest.raises(ExecutionError, match="cannot be reused"):
            session.begin_generation()


async def test_docker_cleanup_result_sequential_runner(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], tmp_path: Path
) -> None:
    # Requirement: Docker finalizes once, without waiting behind the first sequential backend.
    backend, log, store = fake_realm
    session = ExecutionResolverSession(builtin_local_environment())
    session.backends.update(docker=backend, alias=backend)
    await session.prepare_leases(RunSpec("sequential", bundle=_bundle(tmp_path)))
    await backend.run_agent(_spec(), session.leases["docker"])
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause(*args, **kwargs) -> None:
        entered.set()
        await release.wait()

    with (
        patch.object(session.backends["local"], "finalize_run", side_effect=pause),
        patch.object(backend, "finalize_run", wraps=backend.finalize_run) as finalize,
    ):
        root = asyncio.create_task(session.finalize_leases("succeeded"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert session.cleanup_deadline is None and not session.coordinated
            finalize.assert_awaited_once()
            (state,) = backend._lease_states.values()
            assert state.stopping is not None
            await asyncio.wait_for(asyncio.shield(state.stopping), 5)
            assert not json.loads(store.read_text())["containers"]
        finally:
            release.set()
            await asyncio.wait_for(root, 10)
        finalize.assert_awaited_once()
    assert sum(row["argv"][0] == "stop" for row in _rows(log)) == 1
    assert not json.loads(store.read_text())["volumes"]


@pytest.mark.skipif(
    sys.platform not in ("linux", "win32"), reason="Managed local custody requires Linux or Windows"
)
@pytest.mark.parametrize("confirmed", [True, False])
async def test_docker_cleanup_result_mixed(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], mcp_run: RunSpec, confirmed: bool
) -> None:
    # Requirement: only on-time local proof permits disposal, even across repeated cancellation.
    backend, log, store = fake_realm
    local = LocalRunnerBackend()
    session = ExecutionResolverSession(builtin_local_environment(), local)
    session.backends["docker"] = backend
    await session.prepare_leases(
        replace(mcp_run, workspace_persistence="on-failure", local_workspace_root="managed"),
        claim_active=True,
    )
    entered, release = asyncio.Event(), asyncio.Event()
    confirm = local.confirm_workspace_released

    async def pause(lease: WorkspaceLease) -> None:
        entered.set()
        await release.wait()
        if confirmed:
            await confirm(lease)

    with patch.object(local, "confirm_workspace_released", side_effect=pause):
        joining = asyncio.create_task(session.finalize_leases("succeeded"))
        try:
            await asyncio.wait_for(entered.wait(), 10)
            deadline = session.cleanup_deadline
            assert deadline is not None
            assert json.loads(store.read_text())["volumes"]
            joining.cancel("first")
            asyncio.get_running_loop().call_soon(joining.cancel, "second")
            if confirmed:
                release.set()
            else:
                session._cleanup_expired.set()
            with pytest.raises(asyncio.CancelledError) as caught:
                await asyncio.wait_for(joining, 10)
            assert caught.value.args == ("first",)
            assert session.cleanup_uncertain is not confirmed
        finally:
            release.set()
            async with asyncio.timeout(10):
                await asyncio.gather(joining, return_exceptions=True)
                await asyncio.gather(*session._resource_tasks)
    await session.finalize_leases("failed", retain=True)
    assert session.cleanup_deadline == deadline and session.cleanup_uncertain is not confirmed
    assert sum(row["argv"][:2] == ["volume", "rm"] for row in _rows(log)) == int(confirmed)
    assert bool(json.loads(store.read_text())["volumes"]) is not confirmed


async def test_docker_only_run_resume_use_actual_root_cleanup(tmp_path, monkeypatch):
    # Requirement: both real engine entry points close SDK and target before Docker finalization.
    from conductor.config.environment import EnvironmentDocument, ResolvedEnvironment
    from conductor.config.schema import WorkflowConfig
    from conductor.engine.workflow import WorkflowEngine
    from conductor.events import WorkflowEventEmitter
    from conductor.mcp.manager import MCPManager
    from tests.test_mcp.fixtures.docker_realm import create_realm

    realm = create_realm(tmp_path, monkeypatch)
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "home"))
    source = tmp_path / "source"
    source.mkdir()
    config = WorkflowConfig.model_validate(
        {
            "workflow": {
                "name": "root-lifecycle",
                "entry_point": "call",
                "runtime": {"mcp_servers": {"srv": {"command": "peer"}}},
            },
            "agents": [
                {
                    "name": "call",
                    "type": "mcp",
                    "server": "srv",
                    "tool": "receive",
                    "routes": [{"to": "$end"}],
                }
            ],
        }
    )
    workflow = source / "workflow.yaml"
    workflow.write_text(config.model_dump_json())
    environment = ResolvedEnvironment(
        document=EnvironmentDocument.model_validate(
            {
                "default": "docker",
                "profiles": {"docker": {"backend": "docker", "docker": {"image": "peer:image"}}},
            }
        ),
        name="root",
        source="path",
        path=None,
        digest="sha256:root",
    )
    engine = WorkflowEngine(
        config,
        workflow_path=workflow,
        execution_environment=environment,
        event_emitter=WorkflowEventEmitter(),
    )
    session = engine._execution_session
    session.backends["docker"] = realm.backend
    original_close = MCPManager.close
    original_open = realm.backend.open_mcp_stdio
    original_finalize = realm.backend.finalize_run
    order = []

    async def close_manager(manager, *, strict=False):
        await original_close(manager, strict=strict)
        order.append("manager")

    async def open_target(spec, lease):
        target = await original_open(spec, lease)

        async def close_target():
            assert order[-1] == "manager"
            order.append("target")
            await target.aclose()

        return replace(target, aclose=close_target)

    async def finalize(lease, outcome, *, retain=False):
        assert order[-1] == "target"
        order.append("finalize")
        await original_finalize(lease, outcome, retain=retain)

    monkeypatch.setattr(MCPManager, "close", close_manager)
    monkeypatch.setattr(realm.backend, "open_mcp_stdio", open_target)
    monkeypatch.setattr(realm.backend, "finalize_run", finalize)
    await engine.run({})
    await engine.resume("call")
    assert order == ["manager", "target", "finalize"] * 2
    assert engine._mcp_step_managers == {} and not session.quarantined
    state = json.loads((realm.root / "state.json").read_text())
    assert state["containers"] == {} and state["volumes"] == {}
    print({"scenario": "actual-run-resume", "order": order})
