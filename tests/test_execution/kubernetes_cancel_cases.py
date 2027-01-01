"""Observed cancellation, timeout and explicit resume on real kind Pods."""

from __future__ import annotations

from asyncio import CancelledError, Task, create_task, gather, timeout

import pytest

from conductor.execution.kubernetes import KubernetesRunnerBackend
from conductor.execution.types import CommandResult
from tests.test_execution.kubernetes_observe import (
    AttemptTap,
    TapFactory,
    attempt_uid,
    lease_location,
    marker_source,
    observing,
)
from tests.test_execution.kubernetes_volumes import delete_idle_claim, volume_cleanup
from tests.test_execution.kubernetes_workspace_cases import (
    BackendCase,
    CommandOptions,
    RunOptions,
)
from tests.test_execution.test_kubernetes_backend import identity


async def _exercise_cancel(case: BackendCase, external: bool) -> None:
    taps = {"victim": AttemptTap("victim"), "neighbor": AttemptTap("neighbor")}
    factory = TapFactory(taps)
    backend = KubernetesRunnerBackend(factory.connect)
    run = case.run(RunOptions(persistence="on-failure" if external else None))
    async with volume_cleanup() as cleanup:
        lease = await backend.prepare_run(run)
        name, uid = lease_location(lease)
        jobs: list[Task[CommandResult]] = []

        async def finish() -> None:
            for job in jobs:
                job.cancel()
            _ = await gather(*jobs, return_exceptions=True)
            await backend.finalize_run(lease, "cancelled", retain=external)
            if external:
                await delete_idle_claim(case.cluster, name, uid)

        cleanup.push_async_callback(finish)
        async with observing(case.cluster) as observer:
            neighbor = create_task(
                backend.run_command(
                    case.command(
                        CommandOptions(
                            case.images.regular,
                            marker_source("neighbor", hold="fifo"),
                            "neighbor",
                        )
                    ),
                    lease,
                )
            )
            jobs.append(neighbor)
            async with timeout(120):
                await taps["neighbor"].started.wait()
            await observer.active(attempt_uid(taps["neighbor"]))
            victim = create_task(
                backend.run_command(
                    case.command(
                        CommandOptions(
                            case.images.regular,
                            marker_source("victim", hold="signal"),
                            "victim",
                            None if external else 8,
                        )
                    ),
                    lease,
                )
            )
            jobs.append(victim)
            async with timeout(120):
                await taps["victim"].started.wait()
            # Capture both RWO placements during overlap; compare after workspace cleanup.
            sibling = await observer.running(attempt_uid(taps["neighbor"]))
            target = await observer.running(attempt_uid(taps["victim"]))
            if external:
                victim.cancel()
                victim.cancel()
                with pytest.raises(CancelledError):
                    await victim
            else:
                result = await victim
                print("cancel-timeout", result.outcome, result.exit_code)
                assert result.outcome == "timed_out" and result.exit_code is None
            assert taps["victim"].execs == taps["victim"].grants == 1
            await observer.stopped(attempt_uid(taps["victim"]))
            await observer.active(attempt_uid(taps["neighbor"]))
            released = await backend.run_command(
                case.command(
                    CommandOptions(
                        case.images.regular,
                        "from pathlib import Path; Path('release').write_bytes(b'x')",
                        "release",
                    )
                ),
                lease,
            )
            assert (released.outcome, released.exit_code) == ("completed", 0)
            result = await neighbor
            assert (result.outcome, result.exit_code) == ("completed", 0)
            await observer.stopped(attempt_uid(taps["neighbor"]))
        if external:
            saved = identity(lease)
            await backend.finalize_run(lease, "cancelled", retain=True)
            fresh = KubernetesRunnerBackend(factory.connect)
            current = await fresh.attach_run(run, saved, expect_staged=True)
            cleanup.pop_all()
            async with volume_cleanup() as attached:
                attached.push_async_callback(fresh.finalize_run, current, "succeeded")
                assert saved.location and current.location == saved.location
                checked = await fresh.run_command(
                    case.command(
                        CommandOptions(
                            case.images.regular,
                            "from pathlib import Path; print(Path('victim.once').read_text())",
                            "resume-check",
                        )
                    ),
                    current,
                )
                assert (checked.outcome, checked.stdout) == ("completed", "x\n")
                assert taps["victim"].execs == taps["victim"].grants == 1

    # Requirement: both concurrent RWO commands must run on the same worker.
    assert sibling.uid != target.uid
    assert sibling.node == target.node
    assert target.node in {f"{case.cluster.name}-worker", f"{case.cluster.name}-worker2"}


async def test_cancel_uid_external(backend_case: BackendCase) -> None:
    # Requirement: repeated external cancellation stops only its UID and permits explicit resume.
    await _exercise_cancel(backend_case, True)


async def test_cancel_uid_timeout(backend_case: BackendCase) -> None:
    # Requirement: a started command returns timed_out while its neighbor remains active.
    await _exercise_cancel(backend_case, False)
