"""Controlled races for the root release barrier and individual command deadlines."""

from asyncio import CancelledError, Event, create_task, gather, get_running_loop, timeout
from dataclasses import replace
from pathlib import Path

import pytest

from conductor.execution.admission import WorkspaceAdmission
from conductor.execution.errors import ExecutionSpecError
from conductor.execution.kubernetes import KubernetesRunnerBackend
from conductor.execution.kubernetes_client import Conflict, Forbidden, NotFound, UncertainWrite
from tests.test_execution.kubernetes_fake import PVC, Cluster, command, run_spec
from tests.test_execution.test_kubernetes_backend import identity


@pytest.mark.parametrize("failure", ["confirmed", "403", "conflict", "lost", "cancel", "revoke"])
async def test_reservation_receipt(tmp_path: Path, failure: str) -> None:
    # Requirement: persist intent first; only verified UID or definitive refusal clears it.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    run = run_spec(tmp_path)
    events: list[str] = []

    def begin(target: str, name: str) -> None:
        assert not api.creates and target == api.target
        events.append(name)
        if failure == "revoke":
            gate.revoke()

    gate = WorkspaceAdmission(begin_create=begin, confirm_create=lambda: events.append("ack"))
    if failure == "403":
        api.errors["post:" + PVC] = Forbidden()
    if failure == "conflict":
        api.errors["post:" + PVC] = Conflict()
    if failure == "lost":
        api.errors["receipt:" + PVC] = UncertainWrite()
    async with timeout(5):
        wait = api.block("receipt:" + PVC) if failure == "cancel" else None
        task = create_task(owner.prepare_run(run, _admission=gate))
        if wait:
            await wait.entered.wait()
            task.cancel()
            with pytest.raises(CancelledError):
                await task
        elif failure == "confirmed":
            await owner.finalize_run(await task, "failed", retain=True)
        else:
            with pytest.raises(ExecutionSpecError):
                await task
    assert len(api.creates) == int(failure != "revoke")
    assert events[0].startswith("conductor-ws-r-")
    assert ("ack" in events) == (failure in {"403", "conflict", "confirmed"})
    assert not api.deletes


async def test_two_contenders(tmp_path: Path) -> None:
    # Requirement: two read-only attaches cannot both become writers, even after another release.
    api = Cluster(tmp_path)
    run = run_spec(tmp_path)
    backend = KubernetesRunnerBackend(api.connect)
    lease = await backend.prepare_run(run)
    await backend.run_command(command(), lease)
    await backend.finalize_run(lease, "failed", retain=True)
    old, new = KubernetesRunnerBackend(api.connect), KubernetesRunnerBackend(api.connect)
    a, b = await gather(*(x.attach_run(run, identity(lease)) for x in (old, new)))
    gate = api.block("patch")
    async with timeout(15):
        delayed = create_task(old.run_command(command("late"), a))
        await gate.entered.wait()
        try:
            assert (await new.run_command(command("winner"), b)).exit_code == 3
            await new.finalize_run(b, "failed", retain=True)
        finally:
            gate.resume.set()
        assert (await delayed).outcome == "start_failed"
    before = len(api.log)
    await old.finalize_run(a, "succeeded")
    assert all(op == "close" for op, _ in api.log[before:])
    assert api.starts == ["first", "winner"] and len(api.objects) == 1


@pytest.mark.parametrize("during", ["stage", "command"])
async def test_neighbor_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during: str
) -> None:
    # Requirement: expiring one caller never releases the volume or cancels another caller.
    api = Cluster(tmp_path)
    loop = get_running_loop()
    monkeypatch.setattr(loop, "time", lambda: api.now)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run_spec(tmp_path))
    held = api.block("exec:stage" if during == "stage" else "first:G")
    other = api.block("second:G")
    async with timeout(40):
        first = create_task(owner.run_command(replace(command(), timeout=5), lease))
        await held.entered.wait()
        neighbor = create_task(owner.run_command(command("second"), lease))
        if during == "command":
            await other.entered.wait()
        api.now += 6
        loop.call_soon(lambda: None)
        assert (await first).outcome == "timed_out"
        assert not neighbor.done() and len(api.objects) == 2
        held.resume.set()
        await other.entered.wait()
        other.resume.set()
        assert (await neighbor).exit_code == 3
    assert [r.command[-1] for r in api.execs].count("stage") == 1
    await owner.finalize_run(lease, "succeeded")
    assert not api.objects


async def test_late_post_after_absence(tmp_path: Path) -> None:
    # Requirement: a 404 between request and commit cannot establish absence after an unknown POST.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run_spec(tmp_path))
    barrier = api.block("post:pods")
    api.errors["receipt:pods"] = UncertainWrite()
    async with timeout(10):
        task = create_task(owner.run_command(command(), lease))
        await barrier.entered.wait()
        name = api.creates[-1]["metadata"]["name"]
        assert isinstance(name, str)
        with pytest.raises(NotFound):
            await api.get("pods", name)
        barrier.resume.set()
        assert (await task).outcome == "start_failed"
    with pytest.raises(ExecutionSpecError):
        await owner.finalize_run(lease, "failed")
    assert name in api.objects and not api.deletes and not api.execs


async def test_repeated_cancel_during_stop(tmp_path: Path) -> None:
    # Requirement: repeated cancellation joins the same UID stop and cannot replay dispatch.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run_spec(tmp_path))
    gate = api.block("first:G")
    async with timeout(10):
        task = create_task(owner.run_command(command(), lease))
        await gate.entered.wait()
        stop = api.block("delete:pods")
        task.cancel()
        await stop.entered.wait()
        task.cancel()
        stop.resume.set()
        with pytest.raises(CancelledError):
            await task
    assert len(api.objects) == 1 and len(api.deletes) == 2 and api.starts == ["first"]
    await owner.finalize_run(lease, "cancelled", retain=True)


@pytest.mark.parametrize("failure", ["list", "delete:pods", "patched"])
async def test_cleanup_never_changes_exit(tmp_path: Path, failure: str) -> None:
    # Requirement: a known child exit survives independent loss of disposal proof.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run_spec(tmp_path))
    gate = api.block("first:G")
    async with timeout(10):
        task = create_task(owner.run_command(command(), lease))
        await gate.entered.wait()
        api.errors[failure] = UncertainWrite()
        gate.resume.set()
        assert (await task).exit_code == 3
    with pytest.raises(ExecutionSpecError):
        await owner.finalize_run(lease, "failed", retain=failure == "patched")
    assert not any(version for _, _, version in api.deletes)
    assert api.starts == ["first"]


async def test_existing_reservation(tmp_path: Path) -> None:
    # Requirement: a retained name is a conflict even when all other run attributes match.
    api = Cluster(tmp_path)
    run = run_spec(tmp_path)
    await KubernetesRunnerBackend(api.connect).prepare_run(run)
    previous = api.objects.copy()
    with pytest.raises(ExecutionSpecError):
        await KubernetesRunnerBackend(api.connect).prepare_run(run)
    assert len(api.creates) == 1 and api.objects == previous and not api.deletes


@pytest.mark.parametrize("cause", ["deadline", "list", "token", "uid", "target", "consumer"])
async def test_release_guard(tmp_path: Path, cause: str) -> None:
    # Requirement: elapsed time, ambiguous inventory or changed ownership bars all PVC disposal.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run_spec(tmp_path))
    (name,) = api.objects
    meta = api.objects[name]["metadata"]
    if cause == "deadline":
        owner.begin_release(lease, "failed", deadline=get_running_loop().time(), retain=False)
    if cause == "list":
        api.errors["list"] = Forbidden()
    if cause == "token":
        labels = meta["annotations"]
        assert isinstance(labels, dict)
        labels["io.conductor.owner"] = "foreign"
    if cause == "uid":
        meta["uid"] = "foreign"
    if cause == "target":
        api.target = "sha256:" + "2" * 64
    if cause == "consumer":
        api.objects["unknown"] = {
            "kind": "Pod",
            "metadata": {},
            "status": {},
            "spec": {"volumes": [{"persistentVolumeClaim": {"claimName": name}}]},
        }
    with pytest.raises(ExecutionSpecError):
        await owner.finalize_run(lease, "failed")
    assert name in api.objects and not api.deletes
    with pytest.raises(ExecutionSpecError):
        await owner.run_command(command(), lease)


async def test_no_command_contenders(tmp_path: Path) -> None:
    # Requirement: even a finalizer without a script must win the original idle generation.
    api = Cluster(tmp_path)
    run = run_spec(tmp_path)
    backend = KubernetesRunnerBackend(api.connect)
    first = await backend.prepare_run(run)
    await backend.finalize_run(first, "failed", retain=True)
    a, b = await gather(*(backend.attach_run(run, identity(first)) for _ in range(2)))
    await backend.finalize_run(a, "failed", retain=True)
    with pytest.raises(ExecutionSpecError):
        await backend.finalize_run(b, "succeeded")
    assert len(api.objects) == 1 and not api.deletes and not api.execs


@pytest.mark.parametrize("where", ["stage", "verify", "Q", "G", "quiet", "pending"])
async def test_progress_deadlines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    # Requirement: control deadlines never masquerade as step timeouts, S removes the idle cap.
    api = Cluster(tmp_path)
    run = run_spec(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run)
    if where == "verify":
        assert (await owner.run_command(command(), lease)).exit_code == 3
        await owner.finalize_run(lease, "failed", retain=True)
        lease = await owner.attach_run(run, identity(lease), expect_staged=True)
    loop = get_running_loop()
    clock = loop.time
    start = len(api.execs)
    calls: list[int] = []
    point = {
        "stage": "eof:stage",
        "verify": "eof:verify",
        "quiet": "quiet",
        "pending": "receipt:pods",
    }
    if where == "pending":
        assert (await owner.run_command(command(), lease)).exit_code == 3
    if where == "quiet":
        api.modes["first"] = "quiet"
    gate = api.block(point.get(where, "first:" + where))
    async with timeout(1200):
        spec = command("pending" if where == "pending" else "first")
        task = create_task(owner.run_command(spec, lease, on_dispatch=lambda: calls.append(1)))
        await gate.entered.wait()
        if where == "pending":
            name = api.creates[-1]["metadata"]["name"]
            assert isinstance(name, str)
            observe = api.block("read:" + name)
            gate.resume.set()
            await observe.entered.wait()
        monkeypatch.setattr(loop, "time", lambda: clock() + 301)
        loop.call_soon(lambda: None)
        if where == "quiet":
            gate.resume.set()
        result = await task
    assert len(calls) == int(where in ("G", "quiet"))
    assert len(api.objects) == 1
    if where in ("stage", "verify"):
        assert [e.command[-1] for e in api.execs[start:]] == [where]
        with pytest.raises(ExecutionSpecError):
            await owner.finalize_run(lease, "failed")
    else:
        assert [e.command[-1] for e in api.execs[start:]] == ["stage", "run"]
        await owner.finalize_run(lease, "failed")
    assert result.outcome == {"quiet": "completed", "G": "outcome_unknown"}.get(
        where, "start_failed"
    )
    assert result.exit_code == (3 if where == "quiet" else None)


@pytest.mark.parametrize("change", ["pod", "container", "token", "target", "node-lost"])
@pytest.mark.parametrize("phase", ["Q", "G"])
async def test_changed_before_grant(tmp_path: Path, phase: str, change: str) -> None:
    # Requirement: after connection and after Q, pin the same pod, container, target and generation.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run_spec(tmp_path))
    (claim,) = api.objects
    gate = api.block("exec:run" if phase == "Q" else "first:Q")
    calls: list[int] = []
    async with timeout(10):
        task = create_task(owner.run_command(command(), lease, on_dispatch=lambda: calls.append(1)))
        await gate.entered.wait()
        pod = api.objects[api.execs[-1].pod]
        if change == "pod":
            pod["metadata"]["uid"] = "replacement"
        # Requirement: stale ready fields cannot override evidence of node loss.
        if change == "node-lost":
            pod["status"] = {**pod["status"], "reason": "NodeLost"}
        if change == "container":
            import json

            status = json.loads(json.dumps(pod["status"]))
            status["containerStatuses"][0]["containerID"] = "restarted"
            pod["status"] = status
        if change == "token":
            annotations = api.objects[claim]["metadata"]["annotations"]
            assert isinstance(annotations, dict)
            annotations["io.conductor.owner"] = "someone-else"
        if change == "target":
            api.target = "sha256:" + "2" * 64
        gate.resume.set()
        assert (await task).outcome == "start_failed"
    assert not calls and not api.starts and len(api.headers) == int(phase == "G")
    with pytest.raises(ExecutionSpecError):
        await owner.finalize_run(lease, "failed")
    assert claim in api.objects and len(api.execs) == 2
    assert all(uid != "replacement" for _, uid, _ in api.deletes)


@pytest.mark.parametrize("seconds", [2, 31])
async def test_parallel_stop_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seconds: int
) -> None:
    # Requirement: all stops start together; even repeated finalize cannot renew the root deadline.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run_spec(tmp_path))
    (name,) = api.objects
    one, two = api.block("first:G"), api.block("second:G")
    loop = get_running_loop()
    clock = loop.time
    async with timeout(70):
        tasks = [
            create_task(owner.run_command(command(image), lease)) for image in ("first", "second")
        ]
        await one.entered.wait()
        await two.entered.wait()
        api.modes["terminating"] = "pods"
        wait = api.block("terminating:pods")
        end = clock() + 30
        stopping = owner.begin_release(lease, "cancelled", deadline=end, retain=False)
        await wait.entered.wait()
        assert len(api.deletes) == 3 and not stopping.done()
        with pytest.raises(ExecutionSpecError):
            await owner.run_command(command(), lease)
        cleanup = create_task(owner.finalize_run(lease, "cancelled"))
        monkeypatch.setattr(loop, "time", lambda: clock() + seconds)
        if seconds == 2:
            for pod, _, _ in api.deletes[1:]:
                del api.objects[pod]
        wait.resume.set()
        if seconds == 2:
            await cleanup
            assert not api.objects and api.deletes[-1][0] == name
        else:
            with pytest.raises(ExecutionSpecError):
                await cleanup
            assert name in api.objects and len(api.deletes) == 3
        results = await gather(*tasks, return_exceptions=True)
        assert all(isinstance(item, CancelledError) for item in results)
        # Requirement: joining again preserves the original deadline failure.
        if seconds == 2:
            await owner.finalize_run(lease, "failed")
        else:
            with pytest.raises(ExecutionSpecError):
                await owner.finalize_run(lease, "failed")
        assert len(api.deletes) == (4 if seconds == 2 else 3)


@pytest.mark.parametrize(
    "cause", ["intent", "confirm", "late", "malformed", "timeout", "ambiguous"]
)
async def test_pending_create_is_sticky(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    # Requirement: late, malformed or lost receipts and failed claim writes cannot clear intent.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    run = run_spec(tmp_path)
    seen: list[str] = []

    def begin(target: str, name: str) -> None:
        seen.append("begin")
        if cause == "intent":
            raise RuntimeError("synthetic-claim-error")

    def confirm() -> None:
        if cause == "confirm":
            raise OSError("synthetic-claim-error")
        seen.append("ack")

    admission = WorkspaceAdmission(begin_create=begin, confirm_create=confirm)
    if cause == "ambiguous":
        api.errors["post:" + PVC] = UncertainWrite("synthetic-claim-error")
    held = api.block("receipt:" + PVC)
    loop = get_running_loop()
    clock = loop.time
    async with timeout(60):
        task = create_task(owner.prepare_run(run, _admission=admission))
        if cause not in ("intent", "ambiguous"):
            await held.entered.wait()
            assert admission.writes == 1 and not admission.safe
            if cause == "malformed":
                (claim,) = api.objects.values()
                claim["metadata"]["uid"] = ""
            if cause in ("late", "timeout"):
                monkeypatch.setattr(loop, "time", lambda: clock() + 31)
            if cause != "timeout":
                held.resume.set()
        with pytest.raises(ExecutionSpecError) as caught:
            await task
        assert "synthetic" not in str(caught.value)
    assert seen == ["begin"] and not admission.safe and admission.writes == 0
    assert len(api.creates) == int(cause != "intent")
    assert not api.deletes


@pytest.mark.parametrize("alone", [False, True])
async def test_cancel_stage(tmp_path: Path, alone: bool) -> None:
    # Requirement: only the last cancelled waiter retires the stage Pod; never replay an upload.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run_spec(tmp_path))
    held = api.block("eof:stage")
    async with timeout(10):
        pending = create_task(owner.run_command(command(), lease))
        await held.entered.wait()
        sibling = None if alone else create_task(owner.run_command(command("neighbor"), lease))
        pending.cancel()
        with pytest.raises(CancelledError):
            await pending
        if sibling:
            held.resume.set()
            assert (await sibling).exit_code == 3
            await owner.finalize_run(lease, "succeeded")
            assert not api.objects
        else:
            assert len(api.objects) == 1
            with pytest.raises(ExecutionSpecError):
                await owner.finalize_run(lease, "cancelled", retain=True)
    assert [r.command[-1] for r in api.execs].count("stage") == 1
    assert api.starts == ([] if alone else ["neighbor"])


@pytest.mark.parametrize("after", [True, False])
async def test_timeout_without_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: bool
) -> None:
    # Requirement: without UID proof a timeout is unknown after G, a preparation failure before G.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run_spec(tmp_path))
    gate = api.block("first:G" if after else "first:Q")
    calls: list[int] = []
    loop = get_running_loop()
    clock = loop.time
    async with timeout(90):
        job = create_task(
            owner.run_command(
                replace(command(), timeout=10), lease, on_dispatch=lambda: calls.append(1)
            )
        )
        await gate.entered.wait()
        api.modes["terminating"] = "pods"
        wait = api.block("terminating:pods")
        monkeypatch.setattr(loop, "time", lambda: clock() + 11)
        loop.call_soon(lambda: None)
        await wait.entered.wait()
        monkeypatch.setattr(loop, "time", lambda: clock() + 42)
        loop.call_soon(lambda: None)
        result = await job
    assert result.outcome == ("outcome_unknown" if after else "start_failed")
    assert len(calls) == int(after) and len(api.execs) == 2
    with pytest.raises(ExecutionSpecError):
        await owner.finalize_run(lease, "failed")
    assert len(api.objects) == 2


async def test_late_pvc_post(tmp_path: Path) -> None:
    # Requirement: no second reservation or UID adoption across a concurrent handoff and a 404.
    api = Cluster(tmp_path)
    run = run_spec(tmp_path)
    admission = WorkspaceAdmission()
    owner = KubernetesRunnerBackend(api.connect)
    delayed = api.block("post:" + PVC)
    api.errors["receipt:" + PVC] = UncertainWrite()
    async with timeout(10):
        sending = create_task(owner.prepare_run(run, _admission=admission))
        await delayed.entered.wait()
        name = api.creates[0]["metadata"]["name"]
        assert isinstance(name, str)
        with pytest.raises(NotFound):
            await api.get(PVC, name)
        assert not admission.safe
        admission.revoke()
        delayed.resume.set()
        with pytest.raises(ExecutionSpecError):
            await sending
    with pytest.raises(ExecutionSpecError):
        await owner.prepare_run(run)
    assert not admission.safe and len(api.creates) == 1 and name in api.objects
    assert not api.deletes and not api.execs


async def test_last_two_waiters_cancel(tmp_path: Path) -> None:
    # Requirement: simultaneous cancellations cannot leave an upload or its holder orphaned.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run_spec(tmp_path))
    held = api.block("eof:stage")
    async with timeout(10):
        jobs = [create_task(owner.run_command(command(), lease)) for _ in range(2)]
        await held.entered.wait()
        for job in jobs:
            job.cancel()
        results = await gather(*jobs, return_exceptions=True)
        assert all(isinstance(item, CancelledError) for item in results)
        assert len(api.objects) == 1 and len(api.deletes) == 1
        with pytest.raises(ExecutionSpecError):
            await owner.finalize_run(lease, "cancelled", retain=True)
    assert not api.starts


@pytest.mark.parametrize("phase", ["get", "post", "header", "dispatch"])
async def test_revoke_during_io(tmp_path: Path, phase: str) -> None:
    # Requirement: a stale callback or an in-flight response cannot authorize another write.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    admission = WorkspaceAdmission()
    lease = await owner.prepare_run(run_spec(tmp_path), _admission=admission)
    point = {"get": "get:" + PVC, "post": "receipt:pods", "header": "first:Q"}
    gate = api.block(point[phase]) if phase in point else None
    calls: list[int] = []

    def dispatch() -> None:
        calls.append(1)
        admission.revoke()

    async with timeout(10):
        job = create_task(owner.run_command(command(), lease, on_dispatch=dispatch))
        if gate:
            await gate.entered.wait()
            admission.revoke()
            gate.resume.set()
        result = await job
    assert not api.starts and result.outcome == "start_failed"
    assert len(calls) == int(phase == "dispatch")
    assert len(api.creates) == {"get": 1, "post": 2}.get(phase, 3)
    with pytest.raises(ExecutionSpecError):
        await owner.finalize_run(lease, "cancelled")
    assert all(not version for _, _, version in api.deletes)


@pytest.mark.parametrize("fault", ["lost", "terminating", "replaced"])
async def test_deletion_needs_disappearance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    # Requirement: even a successful DELETE does not replace proof of disappearance within budget.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run_spec(tmp_path))
    (name,) = api.objects
    api.modes["terminating"] = PVC
    loop = get_running_loop()
    clock = loop.time
    if fault == "lost":
        api.errors["deleted:" + PVC] = UncertainWrite()
    async with timeout(60):
        gate = api.block("deleted:" + PVC)
        first = create_task(owner.finalize_run(lease, "succeeded"))
        await gate.entered.wait()
        second = create_task(owner.finalize_run(lease, "succeeded"))
        if fault == "replaced":
            api.objects[name]["metadata"]["uid"] = "foreign"
        if fault == "terminating":
            monkeypatch.setattr(loop, "time", lambda: clock() + 31)
        gate.resume.set()
        results = await gather(first, second, return_exceptions=True)
    assert all(isinstance(item, ExecutionSpecError) for item in results)
    assert len(api.deletes) == 1 and name in api.objects
    assert not any(op == "patch" for op, _ in api.log)


async def test_forget_closes_client(tmp_path: Path) -> None:
    # Requirement: a root that discards an unpublished issuance leaves no session or new mutation.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run_spec(tmp_path))
    state = owner._issued_state(lease)
    assert state is not None
    before = len(api.log)
    owner._forget(state)
    with pytest.raises(ExecutionSpecError):
        await owner.run_command(command(), lease)
    await owner.finalize_run(lease, "cancelled")
    async with timeout(2):
        await api.closed.wait()
    assert api.log[before:] == [("close", "")]


async def test_repeated_finalize_after_ambiguous_delete(tmp_path: Path) -> None:
    # Requirement: only the original lease remembers failed disposal, without another sweep.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    admission = WorkspaceAdmission()
    lease = await owner.prepare_run(run_spec(tmp_path), _admission=admission)
    (claim,) = api.objects
    api.errors["delete:" + PVC] = UncertainWrite()
    with pytest.raises(ExecutionSpecError):
        await owner.finalize_run(lease, "succeeded")
    assert admission.lost and admission.revoked and api.closed.is_set()
    before = len(api.log)
    await owner.finalize_run(replace(lease), "failed")
    with pytest.raises(ExecutionSpecError):
        await owner.finalize_run(lease, "failed", retain=True)
    with pytest.raises(ExecutionSpecError):
        await owner.run_command(command(), lease)
    assert len(api.log) == before and api.log.count(("close", "")) == 1
    assert list(api.objects) == [claim] and api.deletes == [(claim, "uid-1", "1")]


@pytest.mark.parametrize("mode", ["three", "loss"])
async def test_vanished_attempt(tmp_path: Path, mode: str) -> None:
    # Requirement: initial absence confirms a completed attempt, never an interrupted exchange.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    admission = WorkspaceAdmission()
    lease = await owner.prepare_run(run_spec(tmp_path), _admission=admission)
    (claim,) = api.objects
    api.modes["first"] = mode
    granted = api.block("first:G")
    async with timeout(10):
        job = create_task(owner.run_command(command(), lease))
        await granted.entered.wait()
        lookup = api.block("get:pods")
        granted.resume.set()
        await lookup.entered.wait()
        attempt = api.execs[-1].pod
        assert api.log[-1] == ("get", attempt)
        del api.objects[attempt]
        lookup.resume.set()
        result = await job
    assert api.starts == ["first"]
    assert len(api.deletes) == 1 and api.deletes[0][1] == "uid-2"
    if mode == "three":
        assert (result.outcome, result.exit_code) == ("completed", 3)
        assert api.log[-1] == ("get", claim)
        await owner.finalize_run(lease, "succeeded")
        assert admission.safe and not api.objects
    else:
        assert result.outcome == "outcome_unknown" and admission.lost
        with pytest.raises(ExecutionSpecError):
            await owner.finalize_run(lease, "failed")
        assert list(api.objects) == [claim] and len(api.deletes) == 1


async def test_timeout_on_read_is_local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Requirement: an unrelated outstanding exec does not turn a pre-POST timeout into a failure.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run_spec(tmp_path))
    held = api.block("first:G")
    loop = get_running_loop()
    clock = loop.time
    async with timeout(60):
        first = create_task(owner.run_command(command(), lease))
        await held.entered.wait()
        read = api.block("get:" + PVC)
        second = create_task(owner.run_command(replace(command("second"), timeout=5), lease))
        await read.entered.wait()
        monkeypatch.setattr(loop, "time", lambda: clock() + 6)
        loop.call_soon(lambda: None)
        result = await second
        held.resume.set()
        assert (await first).exit_code == 3
    assert result.outcome == "timed_out" and api.starts == ["first"]
    await owner.finalize_run(lease, "succeeded")


async def test_cancel_after_delete_sent(tmp_path: Path) -> None:
    # Requirement: repeated caller cancellation does not interrupt finalization or submit twice.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run_spec(tmp_path))
    held = api.block("delete:" + PVC)
    async with timeout(10):
        first = create_task(owner.finalize_run(lease, "succeeded"))
        await held.entered.wait()
        first.cancel()
        second = create_task(owner.finalize_run(lease, "succeeded"))
        get_running_loop().call_soon(first.cancel)
        held.resume.set()
        with pytest.raises(CancelledError):
            await first
        await second
    assert not api.objects and len(api.deletes) == 1
    assert api.log.count(("close", "")) == 1


@pytest.mark.parametrize("phase", ["create", "release"])
async def test_session_target_guard(tmp_path: Path, phase: str) -> None:
    # Requirement: the root can enforce its pinned local endpoint before any API use or disposal.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    run = run_spec(tmp_path)
    allowed = phase != "create"

    def check(target: str) -> None:
        if not allowed or target != api.target:
            raise ExecutionSpecError("synthetic-target")

    admission = WorkspaceAdmission(check_target=check)
    if allowed:
        lease = await owner.prepare_run(run, _admission=admission)
        allowed = False
        with pytest.raises(ExecutionSpecError) as error:
            await owner.finalize_run(lease, "failed")
        assert len(api.objects) == 1
    else:
        with pytest.raises(ExecutionSpecError) as error:
            await owner.prepare_run(run, _admission=admission)
        assert not api.creates
    assert "synthetic" not in str(error.value) and not api.deletes


@pytest.mark.parametrize("when", ["before", "after"])
async def test_unconfirmed_activation(tmp_path: Path, when: str) -> None:
    # Requirement: a lost PATCH receipt is not a lost contest and cannot authorize a sweep.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    run = run_spec(tmp_path)
    lease = await owner.prepare_run(run)
    await owner.finalize_run(lease, "failed", retain=True)
    current = await owner.attach_run(run, identity(lease))
    api.errors["patch" if when == "before" else "patched"] = UncertainWrite()
    result = await owner.run_command(command(), current)
    assert result.outcome == "start_failed" and not api.execs
    with pytest.raises(ExecutionSpecError):
        await owner.finalize_run(current, "succeeded")
    assert len(api.creates) == 1 and not api.deletes


async def test_no_retry_after_ambiguous_reservation(tmp_path: Path) -> None:
    # Requirement: even a fresh direct admission cannot replay a known unconfirmed reservation.
    api = Cluster(tmp_path)
    run = run_spec(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    api.errors["post:" + PVC] = UncertainWrite()
    with pytest.raises(ExecutionSpecError):
        await owner.prepare_run(run)
    assert not api.objects
    with pytest.raises(ExecutionSpecError):
        await owner.prepare_run(run)
    assert len(api.creates) == 1 and not api.deletes


async def test_same_uid_changed_at_delete(tmp_path: Path) -> None:
    # Requirement: the API must reject the old revision even if ownership changed after the GET.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run_spec(tmp_path))
    held = api.block("delete:" + PVC)
    async with timeout(10):
        cleanup = create_task(owner.finalize_run(lease, "succeeded"))
        await held.entered.wait()
        (claim,) = api.objects.values()
        meta = claim["metadata"]
        annotations = meta["annotations"]
        assert isinstance(annotations, dict)
        annotations["io.conductor.owner"] = "foreign"
        meta["resourceVersion"] = "next"
        held.resume.set()
        with pytest.raises(ExecutionSpecError):
            await cleanup
    assert len(api.objects) == 1 and len(api.deletes) == 1
    assert api.deletes[0][1:] == (meta["uid"], "1")


async def test_independent_failed_stop(tmp_path: Path) -> None:
    # Requirement: one ambiguous stop cannot prevent shutdown of other known Pod UIDs.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run_spec(tmp_path))
    a, b = api.block("first:G"), api.block("second:G")
    async with timeout(10):
        tasks = [
            create_task(owner.run_command(command(image), lease)) for image in ("first", "second")
        ]
        await a.entered.wait()
        await b.entered.wait()
        api.errors["delete:pods"] = UncertainWrite()
        with pytest.raises(ExecutionSpecError):
            await owner.finalize_run(lease, "cancelled")
        results = await gather(*tasks, return_exceptions=True)
    assert all(isinstance(item, CancelledError) for item in results)
    assert len(api.objects) == 2 and len(api.deletes) == 3
    assert {name for name, _, _ in api.deletes} == {req.pod for req in api.execs}


async def test_grant_cancel_then_resume(tmp_path: Path) -> None:
    # Requirement: verified stop permits explicit resume but cancellation cannot replay the script.
    api = Cluster(tmp_path)
    run = run_spec(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run)
    held = api.block("first:G")
    async with timeout(10):
        job = create_task(owner.run_command(command(), lease))
        await held.entered.wait()
        job.cancel()
        with pytest.raises(CancelledError):
            await job
    await owner.finalize_run(lease, "cancelled", retain=True)
    fresh = KubernetesRunnerBackend(api.connect)
    active = await fresh.attach_run(run, identity(lease), expect_staged=True)
    assert api.starts == ["first"]
    assert (await fresh.run_command(command("new"), active)).exit_code == 3
    assert api.starts == ["first", "new"]
    assert [req.command[-1] for req in api.execs] == ["stage", "run", "verify", "run"]
    await fresh.finalize_run(active, "succeeded")


@pytest.mark.parametrize("phase", ["reservation", "attempt"])
async def test_cancelled_write_with_late_receipt(tmp_path: Path, phase: str) -> None:
    # Requirement: even a client finishing a POST during cancellation cannot grant or clear intent.
    api = Cluster(tmp_path)
    run = run_spec(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    events: list[str] = []
    admission = WorkspaceAdmission(
        begin_create=lambda *_: events.append("intent"), confirm_create=lambda: events.append("ack")
    )
    async with timeout(10):
        if phase == "reservation":
            gate = api.block("receipt:" + PVC)
            gate.finish_on_cancel = True
            pending = create_task(owner.prepare_run(run, _admission=admission))
            await gate.entered.wait()
            pending.cancel()
            with pytest.raises(CancelledError):
                await pending
            assert events == ["intent"] and not admission.safe
        else:
            lease = await owner.prepare_run(run, _admission=admission)
            assert (await owner.run_command(command(), lease)).exit_code == 3
            gate = api.block("receipt:pods")
            gate.finish_on_cancel = True
            job = create_task(owner.run_command(command("cancelled"), lease))
            await gate.entered.wait()
            job.cancel()
            with pytest.raises(CancelledError):
                await job
            assert len(api.objects) == 1 and api.starts == ["first"]
            with pytest.raises(ExecutionSpecError):
                await owner.finalize_run(lease, "cancelled")


async def test_first_activation_rechecks_consumers(tmp_path: Path) -> None:
    # Requirement: a new unlabelled consumer after verification blocks all Pod creation.
    api = Cluster(tmp_path)
    run = run_spec(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run)
    await owner.finalize_run(lease, "failed", retain=True)
    attached = await owner.attach_run(run, identity(lease))
    (name,) = api.objects
    api.objects["stranger"] = {
        "kind": "Pod",
        "metadata": {},
        "status": {},
        "spec": {"volumes": [{"persistentVolumeClaim": {"claimName": name}}]},
    }
    assert (await owner.run_command(command(), attached)).outcome == "start_failed"
    with pytest.raises(ExecutionSpecError):
        await owner.finalize_run(attached, "failed")
    assert len(api.creates) == 1 and not api.deletes and not api.execs


async def test_pending_budget_is_absolute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Requirement: repeated Pending observations cannot buy a fresh 300 seconds per poll.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run_spec(tmp_path))
    assert (await owner.run_command(command(), lease)).exit_code == 3
    loop = get_running_loop()
    clock = loop.time
    held = api.block("receipt:pods")
    async with timeout(700):
        task = create_task(owner.run_command(command("pending"), lease))
        await held.entered.wait()
        name = api.creates[-1]["metadata"]["name"]
        assert isinstance(name, str)
        point = "read:" + name
        observation = api.block(point)
        held.resume.set()
        for elapsed in (101, 202, 303):
            await observation.entered.wait()
            observation.resume.set()
            observation = api.block(point)
            # Jump between successful API reads, not while a 30s GET is pending.
            loop.call_soon(monkeypatch.setattr, loop, "time", lambda delta=elapsed: clock() + delta)
        await observation.entered.wait()
        observation.resume.set()
        result = await task
    assert result.outcome == "start_failed" and api.starts == ["first"]
    assert len(api.objects) == 1 and len(api.deletes) == 3
    await owner.finalize_run(lease, "failed")


async def test_publication_appears_before_stage(tmp_path: Path) -> None:
    # Requirement: new publication evidence after issuance invalidates the first-upload grant.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    run = run_spec(tmp_path)
    lease = await owner.prepare_run(run)
    (claim,) = api.objects.values()
    labels = claim["metadata"]["annotations"]
    assert isinstance(labels, dict) and run.bundle
    labels["io.conductor.staged"] = run.bundle.staging_digest
    result = await owner.run_command(command(), lease)
    assert result.outcome == "start_failed" and not api.execs
    with pytest.raises(ExecutionSpecError):
        await owner.finalize_run(lease, "failed")
    assert not api.deletes


async def test_dispatch_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Requirement: synchronous dispatch work cannot authorize G or EOF past the step deadline.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run_spec(tmp_path))
    eof = api.block("first:\0")
    eof.resume.set()
    loop = get_running_loop()
    clock = loop.time
    calls: list[int] = []

    def dispatch() -> None:
        calls.append(1)
        monkeypatch.setattr(loop, "time", lambda: clock() + 6)

    result = await owner.run_command(replace(command(), timeout=5), lease, on_dispatch=dispatch)
    assert result.outcome == "timed_out" and calls == [1]
    assert not api.starts and not eof.entered.is_set()
    await owner.finalize_run(lease, "failed")
    assert not api.objects


@pytest.mark.parametrize("confirmed", [True, False])
async def test_timeout_during_stage_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, confirmed: bool
) -> None:
    # Requirement: after publication, a waiter timeout must preserve the actual UID stop result.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    admission = WorkspaceAdmission()
    lease = await owner.prepare_run(run_spec(tmp_path), _admission=admission)
    held = api.block("delete:pods")
    loop = get_running_loop()
    clock = loop.time
    async with timeout(60):
        job = create_task(owner.run_command(replace(command(), timeout=5), lease))
        await held.entered.wait()
        if not confirmed:
            api.errors["delete:pods"] = UncertainWrite()
        elapsed = Event()
        loop.call_later(5.5, elapsed.set)
        monkeypatch.setattr(loop, "time", lambda: clock() + 6)
        loop.call_soon(lambda: None)
        await elapsed.wait()
        assert not job.done()
        held.resume.set()
        result = await job
    assert not api.starts and api.deletes == [(api.execs[0].pod, "uid-2", None)]
    assert result.outcome == ("timed_out" if confirmed else "start_failed")
    if confirmed:
        assert api.log[-1] == ("get", api.execs[0].pod) and admission.safe
        await owner.finalize_run(lease, "failed", retain=True)
        assert len(api.objects) == 1
    else:
        with pytest.raises(ExecutionSpecError):
            await owner.finalize_run(lease, "failed", retain=True)
        assert admission.lost and len(api.objects) == 2


@pytest.mark.parametrize("confirmed", [True, False])
async def test_last_stage_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, confirmed: bool
) -> None:
    # Requirement: a sole waiter may report timeout only after the stage holder is gone.
    api = Cluster(tmp_path)
    owner = KubernetesRunnerBackend(api.connect)
    lease = await owner.prepare_run(run_spec(tmp_path))
    held = api.block("eof:stage")
    loop = get_running_loop()
    clock = loop.time
    async with timeout(60):
        task = create_task(owner.run_command(replace(command(), timeout=5), lease))
        await held.entered.wait()
        if not confirmed:
            api.errors["delete:pods"] = UncertainWrite()
        monkeypatch.setattr(loop, "time", lambda: clock() + 6)
        loop.call_soon(lambda: None)
        result = await task
    assert result.outcome == ("timed_out" if confirmed else "start_failed")
    assert len(api.objects) == (1 if confirmed else 2)
    assert not api.starts and len(api.execs) == 1
    with pytest.raises(ExecutionSpecError):
        await owner.finalize_run(lease, "failed")
