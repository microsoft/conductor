"""The ``RunnerBackend`` protocol: the seam every execution backend implements.

The protocol exposes typed command and agent operations
(:meth:`RunnerBackend.run_command` and :meth:`RunnerBackend.run_agent`) plus
the run-scoped lease lifecycle that the workflow engine drives. Agent calls
return a complete result or propagate cancellation after teardown. Direct stdio
servers use an owned launcher target without importing a client SDK.

Like the contract types, this module imports nothing from Conductor.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Protocol, runtime_checkable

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
    WorkspaceIdentity,
    WorkspaceLease,
)


class AgentValidationCycle(Protocol):
    """Keep continuation available within one primary, grader and correction."""

    @property
    def can_continue(self) -> bool: ...

    async def run_agent(
        self,
        spec: AgentSpec,
        lease: WorkspaceLease | None,
        *,
        on_event: AgentEventSink | None = None,
        interrupt_signal: asyncio.Event | None = None,
        on_dispatch: Callable[[], None] | None = None,
    ) -> AgentResult: ...


@runtime_checkable
class SupportsAgentValidationCycle(Protocol):
    """Optional backend operation; placement and reservation mechanics stay private."""

    def agent_validation_cycle(self) -> AbstractAsyncContextManager[AgentValidationCycle]: ...


class RunnerBackend(Protocol):
    """Execution backend contract for running commands against a workspace.

    A backend owns the processes (or remote equivalents) it spawns: on task
    cancellation it kills and reaps the child, then lets the
    ``asyncio.CancelledError`` propagate — cancellation never surfaces as a
    ``CommandResult``.
    """

    def capabilities(self) -> RunnerCapabilities:
        """Declare the backend's static capabilities.

        Returns:
            The capability set; ``batch`` is required for any backend the
            script executor will delegate to.
        """
        ...

    async def prepare_run(self, run: RunSpec) -> WorkspaceLease:
        """Prepare a workspace and return an opaque lease for a run.

        Resource allocation and content readiness depend on the backend.
        Managed local publishes a ready tree before issuing the lease.
        Docker ensures a retained volume exists before returning its lease,
        but stages bundle contents later. Legacy local creates only a handle.
        Pass the lease to ``run_command`` and ``finalize_run``.

        Args:
            run: The run to prepare a workspace for.

        Returns:
            An opaque, backend-owned workspace lease.
        """
        ...

    async def open_mcp_stdio(
        self, spec: McpServerSpec, lease: WorkspaceLease | None
    ) -> McpStdioTarget:
        """Prepare one stdio launch; unsupported backends refuse without spawning."""
        ...

    async def run_command(
        self,
        spec: CommandSpec,
        lease: WorkspaceLease | None,
        *,
        diagnostics: Callable[[str], None] | None = None,
        on_dispatch: Callable[[], None] | None = None,
    ) -> CommandResult:
        """Execute one command and return its data-shaped result.

        Command, infra, and timeout outcomes are all reported through the
        returned :class:`CommandResult`; this method never raises for them.
        Task cancellation kills and reaps the child, then propagates as
        ``asyncio.CancelledError``.

        Args:
            spec: The rendered command to execute.
            lease: The run's workspace lease, or ``None`` when the caller
                has none (backends without a shared workspace ignore it).
            diagnostics: Optional sink for human-facing progress lines
                (e.g. verbose script logging); the backend calls it at its
                own discretion.
            on_dispatch: Optional notification fired after pre-dispatch checks,
                immediately before creating the command process. Pre-dispatch
                failures must not call it.

        Returns:
            The command's outcome, output, and timing as data.
        """
        ...

    async def run_agent(
        self,
        spec: AgentSpec,
        lease: WorkspaceLease | None,
        *,
        on_event: AgentEventSink | None = None,
        interrupt_signal: asyncio.Event | None = None,
        execute_local: Callable[[], Awaitable[AgentResult]] | None = None,
        on_dispatch: Callable[[], None] | None = None,
    ) -> AgentResult:
        """Execute one agent invocation in this backend's realm.

        The call returns exactly one complete :class:`AgentResult` or raises a
        typed execution/provider error. Cancellation propagates only as
        ``asyncio.CancelledError`` after owned work has been torn down; it is
        never converted into a fabricated partial result. In-process backends
        require ``execute_local``; backends that execute outside this process
        reject it. ``interrupt_signal=None`` means no mid-flight interrupt was
        requested.

        Args:
            spec: Resolved inputs for one agent invocation.
            lease: The run's workspace lease, or ``None``.
            on_event: Optional sink for the invocation's ordinary agent events.
            interrupt_signal: Optional signal for a graceful in-flight pause.
            execute_local: In-process invocation closure, including the provider
                call and its event/interrupt wiring.
            on_dispatch: Notification after pre-dispatch checks, immediately
                before invoking the agent. Pre-dispatch failures must not call it.

        Returns:
            The agent result without converting cancellation into data.
        """
        ...

    async def attach_run(
        self, run: RunSpec, identity: WorkspaceIdentity, *, expect_staged: bool = False
    ) -> WorkspaceLease:
        """Verify a retained workspace and return its process-local lease.

        This operation checks existence, labels, and incarnation only. It must not
        create, stage, delete, or replace any resource.
        """
        ...

    async def finalize_run(
        self, lease: WorkspaceLease, outcome: RunOutcome, *, retain: bool = False
    ) -> None:
        """Release the workspace held by a finished run.

        Idempotent cleanup keyed by the lease: safe to call exactly once per
        lease after the run terminates (successfully, on failure, or after
        cancellation has already propagated). Remote backends reclaim realm
        resources here.
        """
        ...
