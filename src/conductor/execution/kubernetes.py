"""One Kubernetes workspace per run and one Pod per script attempt."""

from __future__ import annotations

import re
from asyncio import (
    CancelledError,
    Event,
    Task,
    create_task,
    current_task,
    shield,
    timeout_at,
    to_thread,
    wait,
)
from collections.abc import Awaitable, Callable
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from errno import ENOENT
from typing import assert_never
from weakref import WeakValueDictionary

from conductor.execution import kubernetes_client as api
from conductor.execution import script_stream as script
from conductor.execution.admission import WorkspaceAdmission
from conductor.execution.errors import ExecutionSpecError, WorkspaceAttachError
from conductor.execution.kubernetes_pod import RUN_COMMAND, InitFailure, MainFailure
from conductor.execution.kubernetes_stream import exec_script, exec_workspace
from conductor.execution.kubernetes_workspace import (
    MANUAL,
    PUBLICATION,
    STAGED,
    Pod,
    Workspace,
    check_cancellation,
    now,
    require,
)
from conductor.execution.types import (
    AgentEventSink,
    AgentResult,
    AgentSpec,
    CommandResult,
    CommandSpec,
    McpServerSpec,
    McpStdioTarget,
    RunnerCapabilities,
    RunOutcome,
    RunSpec,
    StartError,
    WorkspaceIdentity,
    WorkspaceLease,
)
from conductor.execution.workspace_paths import map_workspace_directory
from conductor.execution.workspace_transfer import WorkspaceRequest


async def join[T](task: Task[T]) -> T:
    """Re-raise the first caller cancellation only after the owner's task settles."""
    cancelled = None
    while not task.done():
        try:
            await wait({task})
        except CancelledError as exc:
            cancelled = cancelled or exc
    if cancelled:
        if not task.cancelled():
            _ = task.exception()
        raise cancelled
    return task.result()


@dataclass(slots=True, eq=False)
class Issuance:
    """Own mutable shutdown state by lease object, never by serialized identity."""

    lease: WorkspaceLease
    workspace: Workspace
    staging: Task[None] | None = None
    service_stop: Task[bool] | None = None
    stopping: Task[None] | None = None
    close: Task[None] | None = None
    retain: bool = False
    pods: set[Pod] = field(default_factory=set)
    commands: set[Task[CommandResult]] = field(default_factory=set)

    @property
    def admission(self) -> WorkspaceAdmission:
        return self.workspace.admission


class KubernetesRunnerBackend:
    """Batch-only backend. Clients are bound lazily to individual issuances."""

    def __init__(self, factory: api.ClientFactory) -> None:
        self._factory = factory
        self._states: dict[int, Issuance] = {}
        # A join must remain possible through client close, after authority is revoked.
        self._finalizing: dict[int, Task[None]] = {}
        self._failed: WeakValueDictionary[int, WorkspaceLease] = WeakValueDictionary()
        # A fresh direct gate must not replay a pending create after a 404.
        # Cross-process fencing belongs to the root's durable claim hooks.
        self._reservations: set[str] = set()
        self._closing: set[Task[None]] = set()

    @staticmethod
    def capabilities() -> RunnerCapabilities:
        return RunnerCapabilities(True, False, True, False, retained_workspace=True)

    async def prepare_run(
        self, run: RunSpec, *, _admission: WorkspaceAdmission | None = None
    ) -> WorkspaceLease:
        return await self._issue(run, _admission or WorkspaceAdmission(), None)

    async def attach_run(
        self,
        run: RunSpec,
        identity: WorkspaceIdentity,
        *,
        expect_staged: bool = False,
        _admission: WorkspaceAdmission | None = None,
    ) -> WorkspaceLease:
        return await self._issue(run, _admission or WorkspaceAdmission(), (identity, expect_staged))

    async def _issue(
        self, run: RunSpec, gate: WorkspaceAdmission, resume: tuple[WorkspaceIdentity, bool] | None
    ) -> WorkspaceLease:
        if run.kubernetes is None or run.bundle is None:
            raise ExecutionSpecError("Expected Kubernetes target and workspace bundle")
        require(
            gate.open
            and gate.safe
            and isinstance(run.run_id, str)
            and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", run.run_id))
        )
        require((gate.begin_create is None) == (gate.confirm_create is None))
        end = now() + 30
        try:
            async with timeout_at(end):
                client = await self._factory(run.kubernetes.context, run.kubernetes.namespace)
        except OSError:
            raise WorkspaceAttachError(MANUAL) from None
        issued = False
        reserving = False
        try:
            require(now() < end)
            workspace = Workspace(run, client, gate)
            require(bool(re.fullmatch("sha256:[0-9a-f]{64}", workspace.target)))
            if resume is None:
                if workspace.retained:
                    require(run.run_id not in self._reservations)
                    self._reservations.add(run.run_id)
                    reserving = True
                await workspace.create()
            else:
                await workspace.attach(*resume)
            workspace.check()
            lease = workspace.issue()
            self._states[id(lease)] = Issuance(lease, workspace)
            issued = True
            return lease
        except (OSError, ValueError, RuntimeError, TypeError):
            raise WorkspaceAttachError(MANUAL) from None
        finally:
            if not issued:
                if reserving and gate.safe:
                    self._reservations.discard(run.run_id)
                await join(create_task(_close(client, gate.deadline)))

    def _issued_state(self, lease: WorkspaceLease) -> Issuance | None:
        return self._states.get(id(lease))

    def _forget(self, state: Issuance) -> None:
        state.admission.revoke()
        self._states.pop(id(state.lease), None)
        if state.close is None:
            state.close = create_task(_close(state.workspace.client, state.admission.deadline))
            self._closing.add(state.close)
            state.close.add_done_callback(self._closing.discard)

    async def run_agent(
        self,
        spec: AgentSpec,
        lease: WorkspaceLease | None,
        *,
        on_event: AgentEventSink | None = None,
        interrupt_signal: Event | None = None,
        execute_local: Callable[[], Awaitable[AgentResult]] | None = None,
        on_dispatch: Callable[[], None] | None = None,
    ) -> AgentResult:
        raise ExecutionSpecError("Kubernetes supports only batch scripts")

    async def open_mcp_stdio(
        self, spec: McpServerSpec, lease: WorkspaceLease | None
    ) -> McpStdioTarget:
        raise ExecutionSpecError("Kubernetes does not support MCP stdio")

    async def run_command(
        self,
        spec: CommandSpec,
        lease: WorkspaceLease | None,
        *,
        diagnostics: Callable[[str], None] | None = None,
        on_dispatch: Callable[[], None] | None = None,
    ) -> CommandResult:
        state = self._issued_state(lease) if lease else None
        if not state or not spec.kubernetes or spec.inherit_control_environment:
            raise ExecutionSpecError("Expected Kubernetes step and live workspace lease")
        ws = state.workspace
        ws.check()
        require(spec.execution is None)
        started = now()
        deadline = started + spec.timeout if spec.timeout is not None else None
        request = script.ScriptRequest(
            spec, map_workspace_directory(spec.working_dir, ws.bundle.root), spec.kubernetes.env
        )
        task = create_task(_attempt(state, request, deadline, on_dispatch))
        state.commands.add(task)
        try:
            result = await task
        finally:
            state.commands.discard(task)
        if ws.uncertain and diagnostics:
            diagnostics(MANUAL)
        return replace(result, duration_seconds=now() - started)

    def begin_release(
        self, lease: WorkspaceLease, outcome: RunOutcome, *, deadline: float | None, retain: bool
    ) -> Task[None]:
        state = self._issued_state(lease)
        if state is None:
            raise ExecutionSpecError("Workspace lease no longer active")
        if state.stopping is None:
            state.workspace.closing = True
            state.retain = retain
            limit = deadline if deadline is not None else now() + 30
            previous = state.admission.deadline
            state.admission.deadline = limit if previous is None else min(limit, previous)
            for pod in state.pods:
                if pod.uid:
                    pod.stop()
            for task in state.commands:
                task.cancel()
            if state.staging and not state.staging.done():
                state.staging.cancel()
            state.stopping = create_task(self._stop(state))
        return state.stopping

    async def _stop(self, state: Issuance) -> None:
        tasks: list[Task[CommandResult | bool | None]] = list(state.commands)
        tasks.extend(pod.stop() for pod in state.pods if pod.uid)
        if state.staging:
            tasks.append(state.staging)
        if tasks:
            async with timeout_at(state.admission.deadline):
                done, _ = await wait(tasks)
                for task in done:
                    if not task.cancelled():
                        _ = task.exception()
        if not state.workspace.revoked:
            require(state.admission.open and state.admission.safe and not state.workspace.uncertain)

    async def finalize_run(
        self, lease: WorkspaceLease, outcome: RunOutcome, *, retain: bool = False
    ) -> None:
        key = id(lease)
        task = self._finalizing.get(key)
        if task is None:
            if self._failed.get(key) is lease:
                raise ExecutionSpecError(MANUAL)
            state = self._issued_state(lease)
            if state is None:
                return
            self.begin_release(lease, outcome, deadline=None, retain=retain)
            task = self._finalizing[key] = create_task(self._finalize(state))
        try:
            await join(task)
        finally:
            # Keep neither the client nor an exception traceback alive for replays.
            if task.cancelled() or task.exception() is not None:
                self._failed[key] = lease
            self._finalizing.pop(key, None)

    async def _finalize(self, state: Issuance) -> None:
        assert state.stopping is not None
        try:
            await shield(state.stopping)
            if state.workspace.revoked:
                return
            async with timeout_at(state.admission.deadline):
                await state.workspace.release(state.retain)
                if state.workspace.retained and not state.retain:
                    self._reservations.discard(state.workspace.run_id)
        except (OSError, ValueError, RuntimeError):
            raise ExecutionSpecError(MANUAL) from None
        finally:
            self._forget(state)
            assert state.close is not None
            await join(state.close)


async def _close(client: api.KubernetesClient, deadline: float | None = None) -> None:
    try:
        async with timeout_at(deadline if deadline is not None else now() + 30):
            await client.aclose()
    except (OSError, RuntimeError):
        raise ExecutionSpecError("Kubernetes client shutdown unconfirmed") from None


async def _prepare(state: Issuance) -> None:
    """One shared, shielded operation. Never retry a failed verification as stage."""
    ws = state.workspace
    try:
        await ws.activate()
        request = WorkspaceRequest("stage" if ws.virgin else "verify", ws.bundle)
        pod = Pod(ws, request.operation)
        state.pods.add(pod)
        try:
            await pod.start()

            def confirmed(data: bytes) -> bool:
                request.confirm(data, True)
                return True

            with ExitStack() as stack:
                chunks = await join(
                    create_task(to_thread(lambda: stack.enter_context(request.chunks())))
                )
                require(await pod.check())
                ws.admission.writes += 1
                complete = False
                try:
                    require(await exec_workspace(pod.connect(request.command), chunks, confirmed))
                    complete = True
                finally:
                    ws.admission.finish(complete)
            if not ws.published:
                await ws.transition({PUBLICATION: "v1", STAGED: ws.bundle.staging_digest})
                ws.published = True
        finally:
            state.service_stop = pod.stop()
            try:
                require(await join(state.service_stop))
            finally:
                state.pods.discard(pod)
    except (OSError, ValueError, RuntimeError):
        ws.uncertain = True
        raise WorkspaceAttachError(MANUAL) from None


def _failure(message: str) -> CommandResult:
    return CommandResult("start_failed", start_error=StartError("os_error", message))


def _result(proof: script.ScriptOutcome) -> CommandResult:
    match proof:
        case script.ScriptResult():
            return CommandResult("completed", proof.stdout, proof.stderr, proof.returncode)
        case script.Refused(reason=script.Reason.NOT_FOUND):
            return CommandResult(
                "command_not_found",
                start_error=StartError(
                    "file_not_found", "Command not found in the step image", ENOENT
                ),
            )
        case script.Refused():
            return _failure("Kubernetes script launch refused")
        case script.Unconfirmed():
            if proof.dispatched:
                return CommandResult("outcome_unknown")
            return _failure("Kubernetes script preparation failed")
        case other:
            assert_never(other)


async def _attempt(
    state: Issuance,
    request: script.ScriptRequest,
    deadline: float | None,
    on_dispatch: Callable[[], None] | None,
) -> CommandResult:
    ws = state.workspace
    pod = None
    dispatched = False
    expired = False
    stopped = True
    connected = False

    def check_attempt() -> None:
        ws.check()
        if deadline is not None and now() >= deadline:
            raise TimeoutError

    def dispatch() -> None:
        nonlocal dispatched
        check_attempt()
        if on_dispatch:
            on_dispatch()
            # Buffered G and EOF may both precede the loop's timeout callback.
            check_attempt()
        dispatched = True

    timer = timeout_at(deadline)
    try:
        async with timer:
            check_attempt()
            if state.staging is None:
                state.staging = create_task(_prepare(state))
            try:
                await shield(state.staging)
            except CancelledError:
                # A cancelled waiter must not abort another profile's upload.
                # Conversely, never leave an orphaned writer after the last one.
                another = any(
                    job is not current_task() and not job.done() and not job.cancelling()
                    for job in state.commands
                )
                if not another and not state.staging.done():
                    # Once cleanup begins there is no upload left to interrupt.
                    if state.service_stop is None and not state.staging.cancelling():
                        state.staging.cancel()
                    try:
                        await join(state.staging)
                    except CancelledError:
                        if state.staging.cancelled():
                            ws.uncertain = True
                    except WorkspaceAttachError:
                        ws.uncertain = True
                stopped = another or state.service_stop is None or state.service_stop.result()
                raise
            ws.check()
            pod = Pod(ws, "script", request.spec)
            state.pods.add(pod)
            await pod.start()
            # A script exec can write the mounted tree. Keep the handoff
            # fenced until the exact holder is gone, even after a valid Z.
            ws.admission.writes += 1
            connected = True
            proof = await exec_script(
                pod.connect(RUN_COMMAND), request, script.Admission(pod.check, dispatch)
            )
            check_cancellation()
            pod.completed = isinstance(proof, script.ScriptResult)
            result = _result(proof)
            expired = (
                deadline is not None and now() >= deadline and isinstance(proof, script.Unconfirmed)
            )
    except InitFailure:
        result = _failure("Kubernetes init container failed; check runner_image")
    except MainFailure:
        result = _failure("Kubernetes main container failed; check step image")
    except (OSError, ValueError, RuntimeError):
        expired = timer.expired() or (deadline is not None and now() >= deadline)
        result = (
            CommandResult("outcome_unknown")
            if dispatched
            else _failure(
                "Kubernetes preparation failed; check the workspace and rebuild runner_image "
                "if its workspace module is missing or incompatible."
            )
        )
    finally:
        if pod is not None:
            stop = pod.stop()
            try:
                stopped = await join(stop)
            finally:
                if connected:
                    ws.admission.finish(stop.done() and not stop.cancelled() and stop.result())
                state.pods.discard(pod)
    if expired and stopped:
        return CommandResult("timed_out")
    return result
