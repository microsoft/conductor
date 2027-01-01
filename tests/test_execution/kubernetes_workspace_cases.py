"""Real direct-backend protocol scenarios for disposable kind workspaces."""

from __future__ import annotations

from asyncio import TaskGroup, timeout
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal
from uuid import uuid4

import pytest

from conductor.engine.kubernetes_api import connect
from conductor.execution.kubernetes import KubernetesRunnerBackend
from conductor.execution.types import (
    CommandSpec,
    KubernetesRunSpec,
    KubernetesStepSpec,
    RunSpec,
    WorkspaceLease,
)
from tests.test_execution.kubernetes_fake import run_spec
from tests.test_execution.kubernetes_images import Images, broken_runner
from tests.test_execution.kubernetes_kind import KindCluster
from tests.test_execution.kubernetes_observe import (
    AttemptTap,
    TapFactory,
    attempt_uid,
    lease_location,
    marker_source,
    observing,
)
from tests.test_execution.kubernetes_volumes import delete_idle_claim, volume_cleanup
from tests.test_execution.test_kubernetes_backend import identity


@dataclass(frozen=True, slots=True)
class RunOptions:
    runner: str | None = None
    persistence: Literal["durable", "on-failure"] | None = None
    access_mode: Literal["ReadWriteOnce", "ReadWriteMany"] = "ReadWriteOnce"
    explicit_identity: bool = True
    storage_class: str | None = None


@dataclass(frozen=True, slots=True)
class CommandOptions:
    image: str
    source: str
    label: str | None = None
    timeout: float | None = None


@dataclass(frozen=True, slots=True)
class BackendCase:
    cluster: KindCluster
    images: Images
    root: Path

    def run(self, options: RunOptions | None = None) -> RunSpec:
        options = options or RunOptions()
        identity_pair = (65532, 65532) if options.explicit_identity else (None, None)
        return replace(
            run_spec(self.root),
            run_id=f"Case_{uuid4().hex}",
            workspace_persistence=options.persistence,
            kubernetes=KubernetesRunSpec(
                self.cluster.app_context,
                self.cluster.namespace,
                options.runner or self.images.runner,
                "16Mi",
                storage_class=options.storage_class,
                access_mode=options.access_mode,
                run_as_user=identity_pair[0],
                run_as_group=identity_pair[1],
            ),
        )

    def command(self, options: CommandOptions) -> CommandSpec:
        return CommandSpec(
            "python",
            ("-c", options.source),
            inherit_control_environment=False,
            timeout=options.timeout,
            attempt_id=options.label,
            kubernetes=KubernetesStepSpec(options.image),
        )


@pytest.fixture(scope="module")
def broken_image(kind_cluster: KindCluster, backend_images: Images) -> Iterator[str]:
    with broken_runner(kind_cluster, backend_images.runner) as image:
        yield image


@pytest.fixture
def backend_case(
    kind_cluster: KindCluster,
    backend_images: Images,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> BackendCase:
    monkeypatch.setenv("KUBECONFIG", str(kind_cluster.app_kubeconfig))
    return BackendCase(kind_cluster, backend_images, tmp_path)


async def test_backend_protocol_completed(backend_case: BackendCase) -> None:
    # Requirement: a real run_command returns the child status after one full v5 exchange.
    case = backend_case
    backend = KubernetesRunnerBackend(connect)
    lease: WorkspaceLease | None = None
    try:
        lease = await backend.prepare_run(case.run())
        result = await backend.run_command(
            case.command(
                CommandOptions(
                    case.images.regular,
                    "import sys; print('done', end=''); sys.stderr.write('warn'); sys.exit(3)",
                )
            ),
            lease,
        )
        print(
            "protocol-completed",
            result.outcome,
            result.exit_code,
            repr(result.stdout),
            repr(result.stderr),
            repr(result.start_error),
        )
        assert (result.outcome, result.exit_code) == ("completed", 3)
        assert (result.stdout, result.stderr) == ("done", "warn")
    finally:
        if lease is not None:
            await backend.finalize_run(lease, "succeeded")


async def test_backend_protocol_disconnect(backend_case: BackendCase) -> None:
    # Requirement: a disconnect stops only its UID, never replays G and leaves a live sibling.
    case = backend_case
    tap = AttemptTap("victim", mode="disconnect")
    sibling = AttemptTap("neighbor")
    backend = KubernetesRunnerBackend(TapFactory({"victim": tap, "neighbor": sibling}).connect)
    async with volume_cleanup() as cleanup:
        lease = await backend.prepare_run(case.run())
        cleanup.push_async_callback(backend.finalize_run, lease, "succeeded")
        observer = await cleanup.enter_async_context(observing(case.cluster))
        async with timeout(120), TaskGroup() as jobs:
            hold = CommandOptions(
                case.images.regular, marker_source("neighbor", hold="fifo"), "neighbor"
            )
            neighbor = jobs.create_task(backend.run_command(case.command(hold), lease))
            await sibling.started.wait()
            uid = attempt_uid(sibling)
            await observer.active(uid)
            result = await backend.run_command(
                case.command(
                    CommandOptions(
                        case.images.regular, marker_source("victim", hold="signal"), "victim"
                    )
                ),
                lease,
            )
            print(
                "protocol-disconnect",
                result.outcome,
                result.exit_code,
                tap.execs,
                tap.grants,
                repr(result.start_error),
            )
            assert result.outcome == "outcome_unknown" and result.exit_code is None
            assert tap.started.is_set() and tap.execs == tap.grants == 1
            assert attempt_uid(tap) != uid
            await observer.stopped(attempt_uid(tap))
            await observer.active(uid)
            assert not neighbor.done()
            check = await backend.run_command(
                case.command(
                    CommandOptions(
                        case.images.regular,
                        "from pathlib import Path; print(Path('victim.once').read_text()); "
                        "Path('release').write_bytes(b'x')",
                        "check",
                    )
                ),
                lease,
            )
            assert (check.outcome, check.exit_code, check.stdout) == ("completed", 0, "x\n")
            survivor = await neighbor
            assert (survivor.outcome, survivor.exit_code) == ("completed", 0)
            assert sibling.execs == sibling.grants == 1
            await observer.stopped(uid)


async def test_backend_protocol_bad_init(backend_case: BackendCase, broken_image: str) -> None:
    # Requirement: an unusable init fails before G, then resume proves that no marker appeared.
    case = backend_case
    tap = AttemptTap("victim")
    backend = KubernetesRunnerBackend(TapFactory({"victim": tap}).connect)
    run = case.run(RunOptions(runner=broken_image, persistence="on-failure"))
    async with volume_cleanup() as cleanup:
        lease = await backend.prepare_run(run)
        name, uid = lease_location(lease)

        async def finish() -> None:
            await backend.finalize_run(lease, "failed", retain=True)
            await delete_idle_claim(case.cluster, name, uid)

        cleanup.push_async_callback(finish)
        async with observing(case.cluster) as observer:
            result = await backend.run_command(
                case.command(
                    CommandOptions(
                        case.images.regular, marker_source("victim", hold="signal"), "victim"
                    )
                ),
                lease,
            )
            assert result.outcome == "start_failed" and result.start_error is not None
            assert "init" in result.start_error.message.lower()
            assert tap.execs == tap.grants == 0
            await observer.deleted(attempt_uid(tap))
        await backend.finalize_run(lease, "failed", retain=True)
        assert run.kubernetes
        good_run = replace(run, kubernetes=replace(run.kubernetes, runner_image=case.images.runner))
        fresh = KubernetesRunnerBackend(connect)
        current = await fresh.attach_run(good_run, identity(lease), expect_staged=True)
        cleanup.pop_all()
        async with volume_cleanup() as attached:
            attached.push_async_callback(fresh.finalize_run, current, "succeeded")
            check = await fresh.run_command(
                case.command(
                    CommandOptions(
                        case.images.regular,
                        "from pathlib import Path; print(Path('victim.once').exists())",
                        "check",
                    )
                ),
                current,
            )
            print(
                "bad-init-check",
                check.outcome,
                check.exit_code,
                repr(check.stdout),
                repr(check.stderr),
            )
            assert (check.outcome, check.stdout) == ("completed", "False\n")
