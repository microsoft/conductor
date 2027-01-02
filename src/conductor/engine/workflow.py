"""Workflow execution engine for Conductor.

This module provides the WorkflowEngine class for orchestrating
multi-agent workflow execution.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import math
import os
import sys
import tempfile
import time as _time
import traceback
import uuid
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast

from conductor import redaction
from conductor.billing import BillingMode, aggregate_label
from conductor.config.environment import ResolvedEnvironment, builtin_local_environment
from conductor.config.schema import (
    CONTINUE_TARGET,
    ON_FAILURE_ROUTE_LABEL,
    RESERVED_ROUTE_TARGETS,
    AgentDef,
    DecisionStepDef,
    HumanGateStepDef,
    MCPStepDef,
    QuestionsStepDef,
    RoutableStepBase,
    ScriptStepDef,
    SetStepDef,
    TerminateStepDef,
    WaitStepDef,
    WorkflowStepDef,
    on_failure_errors,
    resolve_gate_timeout_seconds,
)
from conductor.duration import parse_duration
from conductor.engine.bundle_prep import (
    compose_oci_bundle,
    oci_local_dependencies,
    packed_workflows,
    prepare_run_bundle,
)
from conductor.engine.checkpoint import (
    ACCOUNTING_VERSION,
    CheckpointData,
    CheckpointManager,
    CheckpointTrigger,
    parse_working_dir_base,
    require_checkpoint_version,
)
from conductor.engine.context import WorkflowContext
from conductor.engine.execution_resolution import ExecutionResolver, ExecutionResolverSession
from conductor.engine.guidance import GuidanceChannel
from conductor.engine.limits import LimitEnforcer
from conductor.engine.local_workspace import (
    LocalWorkspacePathMapper,
    check_oci_scope,
    checked_live_directory,
    oci_logical_directory,
)
from conductor.engine.mcp_entry import McpStepEntry
from conductor.engine.pricing import ModelPricing, provider_pricing_host
from conductor.engine.realm_credentials import resolve_realm_credentials
from conductor.engine.router import Router, RouteResult
from conductor.engine.run_manifest import (
    compile_run_manifest,
    executable_step_identity,
    manifest_semantic_digest,
    remote_dialog_error,
    script_step_backends,
)
from conductor.engine.secrets import SecretValueCache
from conductor.engine.usage import AgentUsage, PricingSource, UsageTracker, WorkflowUsage
from conductor.engine.validator import ValidatorInterrupted
from conductor.engine.workspace_claim import WorkspaceClaim, acquire_workspace_claim
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.exceptions import (
    AgentTimeoutError,
    BudgetExceededError,
    CheckpointError,
    ConductorError,
    ConfigurationError,
    ExecutionError,
    HumanGatePolicyError,
    InterruptError,
    MaxGenerationsError,
    MaxIterationsError,
    SubworkflowTerminatedError,
    TemplateError,
    ValidationError,
    WorkflowTerminated,
    failure_kind_of,
    find_gate_policy_error,
)
from conductor.exceptions import (
    TimeoutError as ConductorTimeoutError,
)
from conductor.execution import (
    AgentSpec,
    BundleRef,
    ResolvedExecutionSpec,
    RunnerBackend,
    RunOutcome,
    RunSpec,
    WorkspaceIdentity,
    WorkspaceLease,
)
from conductor.execution.backend import AgentValidationCycle, SupportsAgentValidationCycle
from conductor.execution.errors import ContinuationUnavailable
from conductor.execution.local import LocalRunnerBackend
from conductor.execution.types import LocalWorkspaceBinding, ManagedWorkspaceContext, McpServerSpec
from conductor.executor import questions as questions_mod
from conductor.executor.agent import AgentExecutor
from conductor.executor.decision import DecisionExecutor
from conductor.executor.linkify import linkify_markdown
from conductor.executor.mcp_step import (
    McpStepExecutor,
    McpStepTimeoutError,
    mcp_result_bytes,
    mcp_truncation_metadata,
)
from conductor.executor.output import validate_output
from conductor.executor.script import ScriptExecutor, ScriptOutput
from conductor.executor.set_step import (
    SetExecutor,
    SetOutput,
    render_set_value_repr,
)
from conductor.executor.template import TemplateRenderer
from conductor.executor.wait import WaitExecutor, WaitOutput
from conductor.gate_resolution import (
    DEFAULT_POLL_INTERVAL as GATE_POLL_INTERVAL,
)
from conductor.gate_resolution import (
    GateRegistration,
    GateResolver,
    GateSubmission,
    GateSubmitOutcome,
)
from conductor.gates.human import (
    GateChoice,
    GatePrompt,
    GateResponse,
    GateResult,
    GateTimeout,
    HumanGateHandler,
    MaxIterationsHandler,
    MaxIterationsPromptResult,
    option_for_value,
)
from conductor.gates.interrupt import InterruptAction, InterruptHandler, InterruptResult
from conductor.mcp_auth import resolve_mcp_server_config
from conductor.providers._apple import policy as apple_policy
from conductor.providers.base import AgentOutput, EventCallback
from conductor.providers.capabilities import get_capabilities, native_otel_spans_active
from conductor.providers.copilot_decisions import (
    ERROR_UNAVAILABLE as DECISION_ERROR_UNAVAILABLE,
)
from conductor.providers.copilot_decisions import (
    DecisionOutcome,
    DecisionProvider,
    decision_failure,
)
from conductor.redaction import REDACTED_MARKER, RunRedactor
from conductor.run_id import new_run_id
from conductor.session_resume import (
    PRIMARY_PHASE,
    InvocationIdentity,
    ResumeRecord,
    parse_records,
)
from conductor.telemetry import guards
from conductor.templating import is_jinja_template

if TYPE_CHECKING:
    from conductor.bundle.collector import CollectedAgentDependencies
    from conductor.bundle.oci_source import OciWorkflowFiles, OciWorkflowIdentity

logger = logging.getLogger(__name__)

_McpStepPoolKey = tuple[str, ...]


@dataclass(frozen=True)
class _CheckpointSnapshot:
    """Prepared next-generation state written by a continuation checkpoint."""

    context: WorkflowContext
    limits: LimitEnforcer
    current_agent: str
    accounting: dict[str, Any] | None


_GATE_REVIEW_TARGET = "__review__"
"""``selected_target`` of a questions step's closing review prompt."""

_GATE_STEP_KINDS = frozenset({"human_gate", "questions"})
_GATE_WINNER_CHANNELS = frozenset({"terminal", "web", "timeout", "restored"})


def _selected_state(
    winner: GateSubmission, target: str | None, question_identity: str | None = None
) -> dict[str, Any]:
    """Checkpoint form of a gate winner that has not yet been committed."""
    return {
        "resolved_by": winner.channel,
        "selected_value": winner.value,
        "selected_label": winner.label,
        "selected_input": dict(winner.additional_input),
        "selected_target": target,
        **({"selected_question": question_identity} if question_identity is not None else {}),
        "accepted_at": winner.accepted_at,
    }


@dataclass
class _GateActivation:
    """One timed gate activation: a single deadline and fallback.

    A ``human_gate`` step presents once per activation; a ``questions`` step
    presents many prompts (answers, Back, review) under one activation. The
    state is captured by checkpoints until the step's output is committed, so
    a resumed run keeps the original deadline rather than starting a new one.
    """

    step_kind: Literal["human_gate", "questions"]
    step_name: str
    activation_id: str
    deadline: float
    after_seconds: float
    fallback_choose: str
    fallback_input: dict[str, str]
    description: str
    fallback_label: str | None = None
    target: str | None = None
    """Question id (or the review marker) the current presentation asks about."""
    question_identity: str | None = None
    resolver: GateResolver | None = None
    """Resolver of the presentation currently open, if any."""
    selected: dict[str, Any] | None = None
    """Winner observed but not yet committed to context."""
    restored_selected: dict[str, Any] | None = None
    """Winner recovered from a checkpoint, applied to the matching prompt."""

    def gate_timeout(self) -> GateTimeout:
        return GateTimeout(
            deadline=self.deadline,
            activation_id=self.activation_id,
            description=self.description,
            fallback_value=self.fallback_choose if self.step_kind == "human_gate" else None,
            fallback_label=self.fallback_label,
            fallback_input=dict(self.fallback_input),
        )

    def event_fields(self) -> dict[str, Any]:
        return {
            "activation_id": self.activation_id,
            "deadline": self.deadline,
            "timeout": {
                "after_seconds": self.after_seconds,
                "choose": self.fallback_choose,
                "choose_label": self.fallback_label,
                "description": self.description,
            },
        }

    def to_state(self) -> dict[str, Any]:
        selected = self.selected
        if self.resolver is not None:
            winner = self.resolver.winner
            if winner is not None and winner.channel != "restored":
                selected = _selected_state(winner, self.target, self.question_identity)
        if selected is None:
            selected = self.restored_selected
        return {
            "activation_id": self.activation_id,
            "step_kind": self.step_kind,
            "step_name": self.step_name,
            "deadline": self.deadline,
            "after_seconds": self.after_seconds,
            "fallback_choose": self.fallback_choose,
            "fallback_input": dict(self.fallback_input),
            "selected": selected,
        }


@dataclass
class _PreparedGate:
    """Channels opened for one presentation before it is published."""

    prompt_id: str | None
    resolver: GateResolver
    registration: GateRegistration | None
    activation: _GateActivation | None


def _release_workspace_claim(claim: WorkspaceClaim) -> None:
    """Keep an in-flight outcome when claim cleanup fails."""
    active_error = sys.exc_info()[1]
    try:
        claim.release()
    except Exception:
        if active_error is None:
            raise
        logger.warning(
            "Failed to release workspace claim for run %s at %s; "
            "inspect the claim before removing it manually.",
            claim.run_id,
            claim.path,
            exc_info=True,
        )


# Maximum nesting depth for sub-workflow composition.
# Prevents runaway recursion when workflows reference each other.
MAX_SUBWORKFLOW_DEPTH = 10


if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Iterable, Mapping

    from conductor.config.schema import (
        ForEachDef,
        ParallelGroup,
        ProviderName,
        StepDef,
        WorkflowConfig,
    )
    from conductor.interrupt.listener import KeyboardListener
    from conductor.mcp.manager import MCPManager
    from conductor.plugins.marketplace import Marketplace
    from conductor.providers.base import AgentProvider
    from conductor.providers.registry import ProviderRegistry
    from conductor.web.server import WebDashboard


@dataclass
class RunContext:
    """Informational metadata about the current CLI run.

    These fields are not used for workflow orchestration — they are passed
    through to event data and checkpoints for diagnostics and linking.
    """

    run_id: str = ""
    log_file: str = ""
    dashboard_port: int | None = None
    bg_mode: bool = False
    bg_stderr_log: str | None = None
    """Captured stderr log of a ``--web-bg`` child, from the launcher handoff."""
    bg_stdout_log: str | None = None
    """Captured stdout log of a ``--web-bg`` child, from the launcher handoff."""


@dataclass(frozen=True)
class AgentRealm:
    """Placement fixed for an agent, its grader, and all re-executions."""

    backend: RunnerBackend
    lease: WorkspaceLease | None
    execution: ResolvedExecutionSpec | None
    env_overlay: Mapping[str, str]
    credential_resolver: Callable[[str], Mapping[str, Any] | None]
    image: str | None
    name: str
    on_dispatch: Callable[[], None] | None = None
    binding: LocalWorkspaceBinding | None = field(default=None, repr=False)
    dependencies: CollectedAgentDependencies | None = None


class _RealmKwargs(TypedDict, total=False):
    on_task_prompt: Callable[[str], None]
    execution_backend: RunnerBackend
    workspace_lease: WorkspaceLease | None
    resolved_execution: ResolvedExecutionSpec | None
    agent_env_overlay: Mapping[str, str]
    realm_credential_resolver: Callable[[str], Mapping[str, Any] | None]
    on_dispatch: Callable[[], None] | None
    validation_cycle: AgentValidationCycle
    continue_remote: bool
    recovery_invocation: InvocationIdentity


class _ManagedDialogKwargs(TypedDict, total=False):
    managed_workspace: ManagedWorkspaceContext
    working_dir: str | None
    on_dispatch: Callable[[], None]


def _realm_kwargs(
    realm: AgentRealm | None,
    validation_cycle: AgentValidationCycle | None = None,
    *,
    continue_remote: bool = False,
) -> _RealmKwargs:
    """Leave the historical call shape untouched for local agents."""
    if realm is None:
        return {}
    kwargs: _RealmKwargs = {
        "execution_backend": realm.backend,
        "workspace_lease": realm.lease,
        "resolved_execution": realm.execution,
        "agent_env_overlay": realm.env_overlay,
        "realm_credential_resolver": realm.credential_resolver,
        "on_dispatch": realm.on_dispatch,
    }
    if validation_cycle is not None:
        kwargs["validation_cycle"] = validation_cycle
    if continue_remote:
        kwargs["continue_remote"] = True
    return kwargs


@dataclass(frozen=True)
class WebPauseOutcome:
    """Result of :meth:`WorkflowEngine._handle_web_pause`.

    Replaces a bare ``bool`` so a guidance submission consumed while paused
    (a fourth wait arm alongside resume/kill/disconnect) can be reported back
    to the caller alongside "was this handled" — the caller then either
    applies a Copilot follow-up in place or falls through to a full re-run,
    rather than always re-executing from scratch.
    """

    handled: bool
    """True if the pause was resolved here (Resume clicked, guidance
    submitted, or all clients disconnected). False means this method did not
    resolve the pause, for one of two reasons the caller must distinguish:
    a dashboard is attached but has no connected clients (the caller should
    auto-resume rather than block), or no dashboard is attached at all (the
    caller should fall through to the CLI interactive handler,
    ``_handle_partial_output``). See ``_handle_web_pause``'s own docstring
    for how the caller tells these two ``False`` cases apart."""

    guidance: list[str] = field(default_factory=list)
    """Guidance applied at this pause, including queued text in submission order."""

    reason: Literal["resume", "guidance", "disconnect", "unavailable"] = "unavailable"
    """Why the pause resolved (or didn't). ``resume`` / ``guidance`` are
    explicit user decisions; ``disconnect`` means every browser client went
    away mid-pause; ``unavailable`` means no pause was presented (no
    dashboard, or a dashboard with zero connected clients). Callers whose
    interrupted work has unknown external side effects (an in-flight
    ``type: mcp`` tool call) must re-execute only on ``resume`` /
    ``guidance`` and park the run on the other two; the LLM path keeps its
    auto-resume behaviour on all of them."""


@dataclass
class ParallelAgentError:
    """Error information from a failed parallel agent execution.

    Attributes:
        agent_name: Name of the agent that failed.
        exception_type: Type of the exception (e.g., "ValidationError").
        message: Error message.
        suggestion: Optional suggestion for fixing the error.

    Example:
        error = ParallelAgentError(
            agent_name="validator",
            exception_type="ValidationError",
            message="Missing required field 'email'",
            suggestion="Ensure all required fields are present"
        )
    """

    agent_name: str
    exception_type: str
    message: str
    suggestion: str | None = None


@dataclass
class ParallelGroupOutput:
    """Aggregated output from a parallel group execution.

    Attributes:
        outputs: Dictionary mapping successful agent names to their outputs.
        errors: Dictionary mapping failed agent names to their errors.

    Example:
        output = ParallelGroupOutput(
            outputs={"agent1": {"result": "success"}, "agent2": {"value": 42}},
            errors={"agent3": ParallelAgentError(...)}
        )
        # Access via: output.outputs["agent1"]["result"]
    """

    outputs: dict[str, Any] = field(default_factory=dict)
    errors: dict[str, ParallelAgentError] = field(default_factory=dict)


@dataclass
class ForEachError:
    """Error information from a failed for-each item execution.

    Attributes:
        item_key: Key or index of the item that failed (string representation).
        exception_type: Type of the exception (e.g., "ValidationError").
        message: Error message.
        suggestion: Optional suggestion for fixing the error.

    Example:
        error = ForEachError(
            item_key="2",
            exception_type="ValidationError",
            message="Missing required field 'email'",
            suggestion="Ensure all required fields are present"
        )
    """

    item_key: str
    exception_type: str
    message: str
    suggestion: str | None = None


@dataclass
class ForEachGroupOutput:
    """Aggregated output from a for-each group execution.

    Attributes:
        outputs: List or dict of successful outputs (list by default, dict if key_by used).
        errors: Dictionary mapping item key/index to error info.
        count: Total number of items processed.

    Example (list-based):
        output = ForEachGroupOutput(
            outputs=[{"result": "success"}, {"result": "success"}],
            errors={"3": ForEachError(...)},
            count=5
        )
        # Access via: output.outputs[0]["result"]

    Example (dict-based with key_by):
        output = ForEachGroupOutput(
            outputs={"KPI123": {"result": "success"}, "KPI456": {"result": "success"}},
            errors={"KPI789": ForEachError(...)},
            count=3
        )
        # Access via: output.outputs["KPI123"]["result"]
    """

    outputs: list[Any] | dict[str, Any] = field(default_factory=list)
    errors: dict[str, ForEachError] = field(default_factory=dict)
    count: int = 0


@dataclass
class ExecutionStep:
    """A single step in the execution plan.

    Represents an agent or parallel group that will be executed during workflow execution,
    along with its configuration and possible routing destinations.
    """

    agent_name: str
    """Name of the agent or parallel group."""

    agent_type: str
    """Type: 'agent', 'human_gate', or 'parallel_group'."""

    model: str | None
    """Model used by this agent (None for parallel groups)."""

    routes: list[dict[str, Any]] = field(default_factory=list)
    """Possible routes from this agent or parallel group."""

    is_loop_target: bool = False
    """True if this agent could be a loop-back target."""

    parallel_agents: list[str] | None = None
    """For parallel groups, list of agent names that execute in parallel."""

    failure_mode: str | None = None
    """For parallel groups, the failure handling mode."""


@dataclass
class ExecutionPlan:
    """Represents the workflow execution plan without actually running.

    This provides a static analysis of the workflow structure, showing
    all possible agents that may be executed and their routing paths.
    Used by the --dry-run flag to display the execution plan.
    """

    workflow_name: str
    """Name of the workflow."""

    entry_point: str
    """Name of the first agent."""

    steps: list[ExecutionStep] = field(default_factory=list)
    """Ordered steps in the execution plan."""

    max_iterations: int = 10
    """Maximum iterations configured."""

    timeout_seconds: int | None = None
    """Timeout configured. None means unlimited."""

    possible_paths: list[list[str]] = field(default_factory=list)
    """Possible execution paths through the workflow."""


_ANSWER_SOURCES = frozenset({"choice", "free_text", "default", "skipped"})
"""Legal ``AnswerRecord.source`` values, for validating restored checkpoints."""

_MCP_STEP_POOL_MAX = 16

# Bound on a handled failure's ``<agent>.error.message`` in workflow context.
_FAILURE_MESSAGE_MAX_CHARS = 2000


def _failure_route_edges(config: WorkflowConfig) -> list[dict[str, Any]]:
    """Topology edges for ``on_failure`` routes, labelled for display only.

    The ``when`` label is never passed to the router as an expression.
    """
    return [
        {"from": name, "to": target, "when": ON_FAILURE_ROUTE_LABEL, "on_failure": True}
        for name, target in config.failure_routes.items()
    ]


"""Upper bound on engine-owned MCP managers pooled for ``type: mcp`` steps.

One pool entry is a live server process keyed by ``(server_name, cwd)``; a
for_each whose ``runtime.working_dir`` renders a unique directory per item
would otherwise spawn an unbounded number of processes within a single run.
When the pool is at this cap and a new key needs connecting, the oldest
evictable entry is closed to make room: entries of the server that is
connecting are always evictable (the per-server slot lock the caller holds
serializes every use of that server's entries), then the oldest entry of any
other server whose slot lock is free. If every entry is locked, the overflow
is allowed rather than blocking a call.
"""


class _AmbientCwdMismatch(ExecutionError):
    """The primary cannot run in the workflow's captured working directory."""


class _McpStepRuntimeCheckError(ExecutionError):
    """Authored mcp-step runtime-check failure.

    Raised only by the runtime checks inside ``_run_mcp_step`` whose messages
    name literal configuration only (unknown server, non-stdio transport,
    tool not allowlisted, tool missing on the connected server) — server and
    tool names come from the step's own literal config, never from the
    execution context, so these may propagate verbatim through failure
    events and the checkpoint message. Every other failure — manager/SDK
    errors, output-schema mismatches, argument rendering, the cwd check
    (whose rendered path and template can carry context values, so it raises
    :class:`_McpStepRedactedCheckError` instead) — is wrapped in a generic
    redacted ``ExecutionError`` or carries an authored value-free message.
    """


class _McpStepRedactedCheckError(ExecutionError):
    """Authored mcp-step failure whose message is value-free by construction.

    The runtime ``working_dir`` not-a-directory check renders its path and
    template from the execution context, so unlike the name-only runtime
    checks the propagated message must not quote either — the full resolved
    path and raw template land only in the run's private diagnostic file
    (:meth:`WorkflowEngine._write_mcp_diagnostic`). ``_run_mcp_step``
    re-raises this verbatim like the runtime checks; every other exception
    is wrapped in the generic redacted error.
    """


class _McpStepInterrupted(Exception):
    """Control-flow signal: the user interrupted an in-flight mcp tool call.

    Raised by ``_run_mcp_step`` when ``interrupt_event`` fires while the step
    waits on the per-server slot, the lazy connect, or the tool call itself.
    The in-flight call is cancelled and NOT replayed inside this execution —
    its external side effects are unknown. This is not a step failure: no
    ``mcp_failed`` is emitted, and the main-loop caller routes into the same
    pause flow an interrupted LLM agent gets (dashboard Resume/Kill or the
    CLI interrupt menu). It deliberately derives from ``Exception`` (not
    ``asyncio.CancelledError``): task cancellation tears the workflow down,
    while this asks the caller to pause.
    """


class _McpStepOutcomeUncertain(InterruptError):
    """Terminal, resumable stop: an interrupted mcp call had no one to resume it.

    Raised by the main-loop mcp dispatch when a Stop cancelled the in-flight
    tool call and the pause then resolved WITHOUT an explicit resume decision
    (every dashboard client disconnected mid-pause, or the dashboard has no
    connected clients at all). Repeating the call transparently would risk
    duplicating unknown external side effects, so the run stops instead:
    deriving from ``InterruptError`` flags ``stopped_by_user`` on
    ``workflow_failed``, and the failure checkpoint makes ``conductor
    resume`` the explicit at-least-once re-execution boundary. No
    ``mcp_failed`` is emitted — the tool reported no failure; the call's
    outcome is simply unknown.
    """

    def __init__(self, agent_name: str) -> None:
        super().__init__(
            f"MCP step '{agent_name}' was interrupted and not resumed: the "
            "tool call's external outcome is unknown. Resume the workflow to "
            "re-run the step (at-least-once semantics).",
            agent_name=agent_name,
        )


async def _cancel_and_drain_group_tasks(tasks: list[asyncio.Task[Any]]) -> None:
    """Cancel every child task and await their teardown, re-cancellation-proof.

    Used by the parallel / for-each fail-fast drains. Mirrors the
    re-shielding loop in ``MCPManager.connect_server()`` / ``close()``: the
    drain runs as its own gather future awaited under ``asyncio.shield``
    inside a loop, so a repeated ``cancel()`` of the waiting task lands on
    the shield instead of the drain — a sibling delayed in cancellation
    cleanup (or temporarily suppressing cancellation) always finishes before
    this returns and cannot race the pool close in ``run()``'s finally.
    Cancellation requests that arrive during the drain are noted at debug
    level; the caller re-raises the exception that entered its except arm,
    so the original exception is the one that propagates (an extra cancel
    during the drain never replaces it).
    """
    for task in tasks:
        # gather already cancelled the children when it was THIS task's own
        # cancellation that entered the except arm — a second cancel() would
        # land on a sibling that is mid-cleanup (CancelledError already
        # delivered, cancelling() > 0) and kill its cleanup via _must_cancel.
        # Only children with no pending cancellation still need cancelling
        # (a sibling still running because another child raised).
        if task.cancelling() == 0:
            task.cancel()
    cleanup = asyncio.gather(*tasks, return_exceptions=True)
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            logger.debug(
                "group drain received a cancellation request; continuing until all "
                "sibling tasks finish their cleanup"
            )
    # With return_exceptions=True the gather only completes normally; surface
    # anything else rather than swallow it.
    cleanup.result()


def _answer_counts(output: dict[str, Any]) -> dict[str, int]:
    """Project a questions output down to the counts events carry.

    Args:
        output: A questions node output.

    Returns:
        The answered/skipped counts.
    """
    return {
        "answered_count": output["answered_count"],
        "skipped_count": output["skipped_count"],
    }


def _billing_mode_field(mode: BillingMode | None) -> dict[str, BillingMode]:
    """Event fragment carrying one execution's billing provenance.

    Empty when the provider stated none, so an absent key and ``None`` mean the same thing
    and a legacy provider's events are unchanged. ``mode`` is the value the usage tracker
    already coerced (``UsageTracker.record``), never a raw provider attribute.
    """
    return {"billing_mode": mode} if mode is not None else {}


_DECISION_PROVIDER_ACQUIRE_TIMEOUT_SECONDS = 120.0
"""Local bound on constructing the root provider for a decision step."""


@dataclass
class _DecisionRun:
    """One executed decision step: its context output and accounting."""

    output: dict[str, Any]
    outcome: DecisionOutcome
    elapsed: float
    cost_usd: float | None
    billing_mode: BillingMode | None = None

    def event_fields(self) -> dict[str, Any]:
        """Lifecycle-event fields shared by every dispatch site."""
        output = self.outcome.to_agent_output()
        return {
            "agent_type": "decision",
            "model": self.outcome.model,
            "tokens": output.tokens_used,
            "input_tokens": output.input_tokens,
            "output_tokens": output.output_tokens,
            "cost_usd": self.cost_usd,
            "ok": self.outcome.ok,
            "error_kind": self.outcome.error_kind,
            **_billing_mode_field(self.billing_mode),
        }


class WorkflowEngine:
    """Orchestrates multi-agent workflow execution.

    The WorkflowEngine manages the complete lifecycle of a workflow:
    1. Initialize context with workflow inputs
    2. Execute agents in sequence following routing rules
    3. Accumulate context between agents
    4. Build final output from templates

    Example (single provider):
        >>> from conductor.config.loader import load_workflow
        >>> from conductor.providers.factory import create_provider
        >>> config = load_workflow("workflow.yaml")
        >>> provider = await create_provider(config.workflow.runtime.provider)
        >>> engine = WorkflowEngine(config, provider=provider)
        >>> result = await engine.run({"question": "What is Python?"})

    Example (multi-provider with registry):
        >>> from conductor.providers.registry import ProviderRegistry
        >>> async with ProviderRegistry(config) as registry:
        ...     engine = WorkflowEngine(config, registry=registry)
        ...     result = await engine.run({"question": "What is Python?"})
    """

    def __init__(
        self,
        config: WorkflowConfig,
        provider: AgentProvider | None = None,
        registry: ProviderRegistry | None = None,
        skip_gates: bool = False,
        workflow_path: Path | None = None,
        interrupt_event: asyncio.Event | None = None,
        event_emitter: WorkflowEventEmitter | None = None,
        keyboard_listener: KeyboardListener | None = None,
        web_dashboard: WebDashboard | None = None,
        _subworkflow_depth: int = 0,
        run_context: RunContext | None = None,
        _dashboard_context_path: list[str] | None = None,
        instructions_preamble: str | None = None,
        plugin_marketplaces: Mapping[str, Marketplace] | None = None,
        _guidance_channel: GuidanceChannel | None = None,
        _inherited_bg_mode: bool = False,
        execution_backend: RunnerBackend | None = None,
        execution_environment: ResolvedEnvironment | None = None,
        secret_cache: SecretValueCache | None = None,
        redactor: RunRedactor | None = None,
        _execution_session: ExecutionResolverSession | None = None,
        _workspace_lease: WorkspaceLease | None = None,
        *,
        _inherited_bg_log_paths: tuple[str | None, str | None] = (None, None),
        _continuation_local_only: bool = False,
        oci_files: OciWorkflowFiles | None = None,
        oci_provider_override: str | None = None,
        _inherited_oci_marketplaces: frozenset[str] = frozenset(),
        gates: str | None = None,
    ) -> None:
        """Initialize the WorkflowEngine.

        Args:
            config: The workflow configuration.
            provider: Single provider for backward compatibility (deprecated).
                If both provider and registry are None, agents cannot be executed.
            registry: Provider registry for multi-provider support.
                When provided, each agent can use a different provider based
                on the agent's ``provider`` field or the workflow default.
            skip_gates: If True, auto-selects first option at human gates.
            workflow_path: Path to the workflow YAML file. Used for checkpoint
                metadata when saving state on failure.
            interrupt_event: Optional asyncio.Event for interrupt signaling.
                When set, the engine checks for user interrupts between agents.
            event_emitter: Optional event emitter for publishing workflow events.
                When provided, the engine emits events at each execution point
                (agent start/complete, routing, parallel groups, etc.).
                When None, zero overhead (early return in _emit()).
            keyboard_listener: Optional keyboard listener to suspend/resume
                around interactive prompts (human gates, max iterations).
                When provided, the listener is suspended before stdin reads
                and resumed afterward, preventing cbreak mode conflicts.
            web_dashboard: Optional web dashboard for bidirectional gate input.
                When provided and connected, gate input is accepted from
                both CLI stdin and web UI, with first response winning.
            _subworkflow_depth: Current nesting depth for sub-workflow composition.
                Used internally to enforce MAX_SUBWORKFLOW_DEPTH. Callers should
                not set this directly.
            _dashboard_context_path: Slot-key path identifying this engine's
                position in the recursive sub-workflow tree. Root engine = ``[]``.
                Sub-workflow engines spawned via ``_execute_subworkflow`` get
                ``[*parent_path, slot_key]``. Used by ``_emit`` to auto-stamp
                ``subworkflow_path`` on outgoing events so the dashboard can
                route per-context state under concurrency. Callers should not
                set this directly.
            instructions_preamble: Optional workspace instructions text to prepend
                to every agent's rendered prompt. Built from auto-discovered
                workspace files, YAML ``instructions`` field, and/or CLI
                ``--instructions`` flags. Inherited by sub-workflows.
            plugin_marketplaces: Marketplaces resolved from
                ``runtime.plugin_sources``, keyed by the name a
                ``plugin@marketplace`` entry references. Resolved once by
                the CLI before the engine starts — acquiring a git source
                mid-run would stall an agent on a network round trip, and
                a failure there would surface as an agent error rather
                than a configuration one. Inherited by sub-workflows.
            _inherited_bg_mode: Parent engine's background-mode flag. Only the
                CLI supplies a ``run_context``, so child engines must be told
                explicitly that stdin cannot be prompted; otherwise a gate
                inside a sub-workflow crashes on ``EOFError``.
            _inherited_bg_log_paths: Parent engine's ``(stderr, stdout)``
                background log paths, so a sub-workflow's ``workflow_started``
                metadata names the same captured logs without inheriting the
                root's run id or event-log identity.
            _guidance_channel: Shared mid-run guidance channel (issue #400).
                When None, a fresh :class:`GuidanceChannel` is created. Child
                engines inherit the parent's channel so a paused sub-workflow
                agent can be corrected too. Callers should not set this
                directly.
            execution_backend: Optional :class:`RunnerBackend` the engine runs
                script steps through. When None, a
                :class:`LocalRunnerBackend` is created — the default covers
                ``run``, ``resume``, and mock construction sites without any
                CLI wiring.
            execution_environment: Resolved execution environment for a root
                engine. Mutually exclusive with the compatibility
                ``execution_backend`` argument.
            _execution_session: Run-shared execution state inherited by child
                engines. Each child still compiles its own resolution view.
            _workspace_lease: Compatibility lease paired with
                ``execution_backend``. Callers should not set this directly.
            _continuation_local_only: Set on child engines of a root that routes
                to ``$continue``: the child must run on ordinary local execution
                with resettable providers. Callers should not set this directly.
            oci_files: Verified source shared by the root and packed file children.
            gates: Gate policy for human decision points: ``wait`` (the default),
                ``skip`` (same as ``skip_gates``) or ``fail`` (raise
                :class:`HumanGatePolicyError` with the rendered prompt instead of
                waiting). ``skip_gates`` with a policy other than ``skip`` is
                rejected. Inherited by sub-workflows.

        Note:
            If both provider and registry are provided, registry takes precedence.
            The single provider parameter is deprecated but still supported for
            backward compatibility.
        """
        self.config = config
        if _subworkflow_depth and config.workflow.workspace is not None:
            raise ConfigurationError(
                "Sub-workflows cannot declare workflow.workspace; the root policy applies."
            )
        from conductor.gate_policy import normalize_gate_policy

        try:
            self.gate_policy = normalize_gate_policy(gates, skip_gates=skip_gates)
        except ValueError as exc:
            raise ConfigurationError(str(exc)) from None
        skip_gates = self.gate_policy == "skip"
        self.skip_gates = skip_gates
        if workflow_path is not None and not workflow_path.is_absolute():
            workflow_path = workflow_path.absolute()
        self.workflow_path = workflow_path
        self._oci_files = oci_files
        self._oci_provider_override = oci_provider_override
        if oci_files is not None and workflow_path is None:
            raise ConfigurationError("OCI execution requires a declared workflow path.")
        self._run_context = run_context or RunContext()
        self._run_id = self._run_context.run_id
        self._log_file = self._run_context.log_file
        self.context = WorkflowContext(
            workflow_dir=str(Path(workflow_path).resolve().parent) if workflow_path else "",
            workflow_file=str(Path(workflow_path).resolve()) if workflow_path else "",
            workflow_name=config.workflow.name,
            error_sources=frozenset(config.failure_routes),
            group_names=frozenset(g.name for g in (*config.parallel, *config.for_each)),
        )
        self.renderer = TemplateRenderer(oci_files=oci_files)
        self.router = Router()
        self.limits = LimitEnforcer(
            max_iterations=config.workflow.limits.max_iterations,
            timeout_seconds=config.workflow.limits.timeout_seconds,
            budget_usd=config.workflow.limits.budget_usd,
            budget_mode=config.workflow.limits.budget_mode,
        )
        self.gate_handler = HumanGateHandler(skip_gates=skip_gates)
        self.max_iterations_handler = MaxIterationsHandler(skip_gates=skip_gates)
        if execution_backend is not None and execution_environment is not None:
            raise ValueError("execution_backend and execution_environment are mutually exclusive")
        if _workspace_lease is not None and execution_backend is None:
            raise ValueError("_workspace_lease requires execution_backend")

        if _execution_session is not None:
            self._execution_session = _execution_session
        elif execution_backend is not None:
            self._execution_session = ExecutionResolverSession(
                builtin_local_environment(),
                default_backend=execution_backend,
                secret_cache=secret_cache,
                redactor=redactor,
            )
            if _workspace_lease is not None:
                self._execution_session.leases["local"] = _workspace_lease
        else:
            self._execution_session = ExecutionResolverSession(
                execution_environment or builtin_local_environment(),
                secret_cache=secret_cache,
                redactor=redactor,
            )

        manifest_workflow_path = Path(workflow_path) if workflow_path is not None else None
        if manifest_workflow_path is not None and not manifest_workflow_path.is_file():
            manifest_workflow_path = None
        if _subworkflow_depth == 0:
            self._execution_session.oci_root = oci_files
        self._execution_resolver = ExecutionResolver(
            config,
            self._execution_session,
            workflow_path=manifest_workflow_path,
            publish_manifest=_subworkflow_depth == 0,
            root_provider_settings=getattr(registry, "runtime", config.workflow.runtime).provider,
            oci_files=self._oci_files,
        )
        root_settings = self._execution_session.root_provider_settings
        own_settings = config.workflow.runtime.provider
        if (
            _subworkflow_depth
            and own_settings.model_limits is not None
            and root_settings is not None
            and own_settings.model_limits
            != (root_settings.model_limits if root_settings.name == own_settings.name else None)
        ):
            logger.warning(
                "Sub-workflow '%s' runtime.provider.model_limits is ignored; "
                "configure budgets on the root workflow's runtime.provider.model_limits.",
                workflow_path or config.workflow.name,
            )
        self._execution_backend = self._execution_session.backends["local"]
        self.script_executor = ScriptExecutor(backend=self._execution_backend)
        self._workspace_lease = (
            None
            if _execution_session is not None
            else self._execution_session.lease_for_backend("local")
        )
        self.set_executor = SetExecutor()
        self.decision_executor = DecisionExecutor()
        self.mcp_step_executor = McpStepExecutor()
        self.wait_executor = WaitExecutor()
        # Engine-owned MCP manager pool for `type: mcp` steps (lazy connect,
        # keyed by (server_name, resolved_cwd) — a server-only key would
        # silently reuse the first for_each item's cwd for the rest, since
        # runtime.working_dir Jinja-renders per execution). The pool guard
        # only ever covers dict mutation and the admission reservation, never
        # I/O, so distinct servers connect concurrently; the per-server slot
        # lock is held across the lazy connect + call by _run_mcp_step.
        self._mcp_step_managers: dict[_McpStepPoolKey, MCPManager | McpStepEntry] = {}
        # Keep failed/cancelled startup independently of successful pool insertion.
        # MCPManager itself registers its lifetime owner in the root controller.
        self._managed_mcp_step_managers: dict[MCPManager, LocalWorkspaceBinding] = {}
        self._terminal_write = False
        self._pending_terminal_event: tuple[str, dict[str, Any]] | None = None
        self._pending_checkpoint_error: BaseException | None = None
        self._mcp_step_locks: dict[str, asyncio.Lock] = {}
        self._mcp_step_pool_guard: asyncio.Lock = asyncio.Lock()
        # Count of in-flight pool connects (reserved slots). Checked together
        # with the pool size under the guard so two concurrent first-time
        # connects cannot both pass a size-only capacity check and overshoot
        # _MCP_STEP_POOL_MAX with nothing evicted.
        self._mcp_step_pending: int = 0
        self.usage_tracker = UsageTracker(
            pricing_overrides=self._build_pricing_overrides(),
        )

        # Pricing resolved this run, keyed by (provider instance, model): each
        # provider is asked about each model at most once, and two providers
        # serving the same model id keep separate rates. An entry is stored
        # after the resolution attempt completes, whether a price was found or
        # not (see _ensure_pricing_resolved and #265). The provider is held in
        # the value so its id() cannot be reused while the key exists.
        self._pricing_resolved: dict[tuple[int, str], tuple[AgentProvider, PricingSource]] = {}
        # Per-key locks that serialize concurrent pricing resolution so
        # parallel/for-each siblings sharing a provider and model don't race.
        self._pricing_locks: dict[tuple[int, str], asyncio.Lock] = {}
        # One-time latch so a systemic pricing-hook failure (e.g. the provider
        # SDK's model listing breaks) is surfaced once per run instead of only
        # at debug level — otherwise table-priced models still show a normal
        # cost and the broken live pricing is invisible (see #265).
        self._pricing_hook_failed_warned = False
        # The companion case: a hook that never raises but returns ``None`` for
        # everything, which is indistinguishable from "these models are simply
        # unpriced" unless it is tracked. Live today on Copilot: the SDK's
        # hand-written ``client.ModelBilling`` parses only ``multiplier`` and
        # discards the ``tokenPrices`` wire field, so the hook resolves ``None``
        # for every model. Verified against the pinned 1.0.1; 1.0.9 parses the
        # field, so a version bump may be the real fix. See #386.
        self._pricing_hook_none_models: set[str] = set()
        self._pricing_hook_priced_any = False
        self._pricing_hook_silent_warned = False

        # One-time latch so the "budget set but no pricing" degraded warning,
        # for all or some executions, is emitted at most once per workflow run
        # (see _check_budget).
        self._budget_unpriced_warned = False

        # One-time latch so an impossible used > max context-window pair
        # (see _context_window_fields) is surfaced once per run instead of
        # only at debug level — this would otherwise silently disable the
        # dashboard's context-window bar with no operator-facing signal
        # (issue #412).
        self._context_window_anomaly_warned = False

        # Multi-provider support: registry takes precedence
        self._registry = registry
        self._single_provider = provider
        self._provider_runtime = getattr(registry, "runtime", config.workflow.runtime)
        self._apple_tools_enabled = False

        # Workspace instructions preamble (inherited by sub-workflows)
        self._instructions_preamble = instructions_preamble

        # Workflow-level default skills (runtime.skills) — inherited by
        # every provider-backed agent unless the agent overrides with
        # its own ``skills`` field.
        self._workflow_skills = list(config.workflow.runtime.skills)

        # Workflow-level default plugins (runtime.plugins) — inherited on
        # the same tri-state as skills. Never discovered: a plugin can
        # launch MCP subprocesses with the user's credentials, so it is
        # loaded only because a workflow named it.
        self._workflow_plugins = list(config.workflow.runtime.plugins)

        # Marketplaces declared in runtime.plugin_sources, resolved once
        # up front by the CLI (`cli/run.py`) so no agent blocks on a
        # network round trip mid-run. Empty when the CLI did not resolve
        # them — a programmatic embedder can supply them via
        # ``set_plugin_marketplaces``.
        self._plugin_marketplaces: dict[str, Marketplace] = dict(plugin_marketplaces or {})
        self._declared_plugin_sources = frozenset(config.workflow.runtime.plugin_sources)
        self._oci_marketplace_names = (
            _inherited_oci_marketplaces | self._declared_plugin_sources
            if oci_files is not None
            else _inherited_oci_marketplaces - self._declared_plugin_sources
        )

        # For backward compatibility, create a default executor with single provider
        # This is used when registry is None
        if provider is not None:
            self.executor = AgentExecutor(
                provider,
                workflow_tools=config.tools,
                instructions_preamble=self._instructions_preamble,
                workflow_skills=self._workflow_skills,
                workflow_dir=self._workflow_dir,
                skill_injection=config.workflow.runtime.skill_injection,
                skill_discovery=config.workflow.runtime.skill_discovery,
                workflow_plugins=self._workflow_plugins,
                plugin_marketplaces=self._plugin_marketplaces,
                declared_plugin_sources=self._declared_plugin_sources,
                oci_renderer=self.renderer if self._oci_files is not None else None,
                oci_files=self._oci_files,
                oci_owner=oci_files.owner(workflow_path)
                if oci_files is not None and workflow_path is not None
                else None,
                unavailable_oci_marketplaces=self._oci_marketplace_names
                if oci_files is None
                else frozenset(),
            )
            self.provider = provider  # Keep for backward compatibility
        else:
            # Create a placeholder - will be created per-agent when using registry
            self.executor = None
            self.provider = None

        # Interrupt support
        self._interrupt_event = interrupt_event
        self._interrupt_handler = InterruptHandler(skip_gates=skip_gates)
        self._keyboard_listener = keyboard_listener

        # Event emitter for workflow observability
        self._event_emitter = event_emitter

        # Web dashboard for bidirectional gate input
        self._web_dashboard = web_dashboard

        # Dialog mode support
        from conductor.engine.dialog_evaluator import DialogEvaluator
        from conductor.engine.validator import OutputValidator
        from conductor.gates.dialog import DialogHandler

        self._dialog_evaluator = DialogEvaluator()
        self._output_validator = OutputValidator()
        self._dialog_handler = DialogHandler(
            skip_dialogs=skip_gates,
            emitter=event_emitter,
            web_dashboard=web_dashboard,
        )

        # Checkpoint tracking
        self._current_agent_name: str | None = None
        self._last_checkpoint_path: Path | None = None
        self._in_flight_attempts: dict[str, str] = {}
        # Invocations that finished (a member's accepted output, a handled
        # failure): their provider sessions are never exported for recovery.
        self._settled_invocations: set[InvocationIdentity] = set()
        self._retired_resume_records: dict[tuple[str, InvocationIdentity], ResumeRecord] = {}
        self._explicit_terminal_failure = False
        # Idempotency flag for handle_dashboard_stop (issue #245). Tracked
        # separately from _last_checkpoint_path because periodic checkpoints
        # (issue #244) also set _last_checkpoint_path, so it can no longer
        # double as "the dashboard-stop handler already ran".
        self._dashboard_stop_handled: bool = False
        self._dashboard_stop_workspace: (
            tuple[dict[str, WorkspaceIdentity], frozenset[str]] | None
        ) = None

        # True only for the first questions node reached via resume(), so a
        # loop-back re-asks rather than replaying the prior pass's answers.
        self._resuming_questions: bool = False
        # Timed gate activation open on this engine (never a child's), and a
        # validated activation from the resumed checkpoint, consumed once by
        # the exact step it belongs to.
        self._gate_activation: _GateActivation | None = None
        self._restored_gate_state: dict[str, Any] | None = None
        self._prepared_gate: _PreparedGate | None = None
        # Wall clock for gate deadlines and the bound on how long a waiter
        # sleeps before re-reading it; injectable for tests.
        self._gate_clock: Callable[[], float] = _time.time
        self._gate_poll_interval: float = GATE_POLL_INTERVAL
        # Monotonic timestamp of the last periodic checkpoint (issue #244),
        # used to evaluate the runtime.checkpoint.every_seconds throttle at
        # step boundaries. None until the first periodic checkpoint is saved.
        self._last_periodic_checkpoint_time: float | None = None
        # Count of consecutive failed periodic checkpoint saves, reset on a
        # successful save. Surfaced in checkpoint_save_failed events so the run
        # doesn't silently lose its recovery safety net.
        self._periodic_checkpoint_failures: int = 0

        # Sub-workflow depth tracking
        self._subworkflow_depth = _subworkflow_depth
        # Memoizes `_resolve_subworkflow_path` per (base_dir, agent_workflow)
        # for this engine's lifetime; see `_resolve_subworkflow_path` and
        # `_resolve_subworkflow_path_uncached` for the full rationale and
        # resume semantics.
        self._subworkflow_path_cache: dict[
            tuple[str, ...], tuple[Path, bool, OciWorkflowFiles | None]
        ] = {}

        # System metadata fields (set by CLI, used in workflow_started event)
        self._dashboard_port = self._run_context.dashboard_port
        # Only the CLI builds a RunContext, so a child engine would otherwise
        # read bg_mode as False and let a gate prompt a stdin that is not
        # there. Interaction environment is a property of the process, not of
        # the nesting level.
        self._bg_mode = self._run_context.bg_mode or _inherited_bg_mode
        # Never read from the environment: the CLI consumes the launcher handoff.
        inherited_stderr_log, inherited_stdout_log = _inherited_bg_log_paths
        self._bg_stderr_log = self._run_context.bg_stderr_log or inherited_stderr_log
        self._bg_stdout_log = self._run_context.bg_stdout_log or inherited_stdout_log
        self._system_metadata: dict[str, Any] = {}
        self._run_bundle: BundleRef | None = None
        self._oci_projection: tempfile.TemporaryDirectory[str] | None = None

        # When True, ``_execute_loop`` skips its ``workflow_started`` emit.
        # Set by :meth:`suppress_workflow_started_emit` from the CLI resume
        # path after it has seeded the dashboard with a synthesized event.
        self._suppress_workflow_started_emit: bool = False

        # Recursive sub-workflow context path for dashboard routing.
        # Root engine = []. Child engines spawned via _execute_subworkflow get
        # [*parent_path, slot_key]. _emit auto-stamps non-empty paths onto
        # outgoing events so the frontend can resolve the owning context
        # without inferring parentage from activeContextPath.
        self._dashboard_context_path: list[str] = list(_dashboard_context_path or [])

        # Mid-run guidance channel (issue #400). Shared with child engines so
        # a sub-workflow agent paused mid-call can receive guidance submitted
        # via the dashboard or ``conductor guide`` too.
        self._guidance: GuidanceChannel = _guidance_channel or GuidanceChannel()

        # Continue-as-new (issue #669). Only the root engine may continue; a
        # root that does restricts its whole run (children included) to
        # ordinary local execution with resettable providers.
        self._continuation_enabled = _subworkflow_depth == 0 and config.uses_continuation
        self._continuation_local_only = _continuation_local_only or self._continuation_enabled
        self._accounting_restored = False
        if self._continuation_enabled and not self._run_id:
            # Continuation checkpoints are retained per exact run id; a direct
            # engine user without a RunContext still needs a provable owner.
            self._run_id = new_run_id()

    @property
    def _workflow_dir(self) -> Path | None:
        """Resolved parent directory of the workflow file, or None if unset."""
        return Path(self.workflow_path).resolve().parent if self.workflow_path else None

    def _local_workspace_binding(self) -> LocalWorkspaceBinding | None:
        """Obtain authority only from the backend's original issued lease."""
        if self._execution_session.sealed:
            raise ExecutionError("Managed root admission is sealed.")
        backend = self._execution_session.backends["local"]
        lease = self._execution_session.lease_for_backend("local")
        if isinstance(backend, LocalRunnerBackend) and lease is not None:
            return backend.local_workspace_binding(lease)
        return None

    def _local_workspace_mapper(self, binding: LocalWorkspaceBinding) -> LocalWorkspacePathMapper:
        """Use the current child workflow's staged namespace, not the root's cwd."""
        mapper = LocalWorkspacePathMapper(binding)
        if self.workflow_path is None:
            return mapper
        # Retained translation is lexical; deleted or replaced original sources
        # cannot redirect a prepared run back to a host namespace.
        directory = mapper(os.path.abspath(self.workflow_path.parent))
        namespace = Path(directory).relative_to(binding.work_root).as_posix()
        return LocalWorkspacePathMapper(binding, namespace)

    def _local_invocation_context(
        self, context: dict[str, Any], mapper: LocalWorkspacePathMapper
    ) -> dict[str, Any]:
        if self.workflow_path is None or "workflow" not in context:
            return context
        directory = Path(mapper(None))
        return {
            **context,
            "workflow": {
                **context["workflow"],
                "dir": str(directory),
                "file": str(directory / self.workflow_path.name),
            },
        }

    def _agent_invocation_context(
        self, context: dict[str, Any], realm: AgentRealm | None
    ) -> dict[str, Any]:
        if realm is not None and realm.name == "docker":
            return self._docker_invocation_context(context)
        if self._oci_files is None and realm is not None and realm.binding is not None:
            return self._local_invocation_context(
                context, self._local_workspace_mapper(realm.binding)
            )
        return context

    def _oci_live_root(self) -> Path | None:
        binding = self._local_workspace_binding()
        if binding is not None:
            return Path(binding.work_root)
        copy = self._execution_session.oci_work_copy
        return Path(copy.name) / "work" if copy is not None else None

    def _oci_directory(
        self, rendered: str | None, *, docker: bool = False, working_directory: bool = False
    ) -> str:
        """Translate only typed directory fields using the current workflow's projection."""
        assert self._oci_files is not None and self.workflow_path is not None
        tree = self._oci_files.source.store_path / "tree"
        live = self._oci_live_root()
        prefix = (
            self._oci_files.workspace_prefix
            if self._oci_files.source.composition is not None
            else None
        )
        if working_directory:
            base = Path(self._oci_files.run_base)
        else:
            base = Path(prefix or "") / self.workflow_path.parent.relative_to(tree)
        scope = None if working_directory else prefix
        logical = base
        if rendered is not None:
            if not rendered.strip() or "\0" in rendered or rendered.startswith("~"):
                raise ConfigurationError("OCI execution requires a portable working directory.")
            if docker and (rendered == "/workspace" or rendered.startswith("/workspace/")):
                logical = Path(rendered.removeprefix("/workspace").lstrip("/"))
            else:
                path = Path(rendered)
                if path.is_absolute():
                    candidate = Path(os.path.normpath(path))
                    for root in (live, tree):
                        if root is not None and candidate.is_relative_to(root):
                            logical = candidate.relative_to(root)
                            if root == tree:
                                logical = Path(prefix or "") / logical
                            break
                    else:
                        raise ConfigurationError("OCI execution directory is outside its tree.")
                else:
                    logical = base / path
        logical = oci_logical_directory(logical, prefix=scope)
        address = PurePosixPath(logical.as_posix())
        if docker:
            # Generated directories exist only in the live container workspace, so the
            # immutable CAS is not an existence oracle here. Agent realms validate the
            # mapped candidate against the live runner workspace (docker.py's working_dir
            # probe); script and direct-MCP steps follow the generic Docker contract,
            # which never probes the host. Lexical containment above is the host-side
            # guarantee for the returned translation provenance.
            if prefix is not None:
                return (PurePosixPath("/workspace") / address).as_posix()
            return str(tree / logical)
        if live is None:
            raise ConfigurationError("OCI execution has no writable local projection.")
        return checked_live_directory(live, address, prefix=scope)

    def _oci_container_directory(self, rendered: str | None) -> str:
        from conductor.execution.docker_paths import VerifiedDockerDirectory

        assert self._oci_files is not None
        translated = self._oci_directory(rendered, docker=True, working_directory=True)
        if self._oci_files.source.composition is not None:
            return VerifiedDockerDirectory(translated)
        path = Path(translated)
        logical = path.relative_to(self._oci_files.source.store_path / "tree")
        container = PurePosixPath("/workspace") / logical.as_posix()
        return VerifiedDockerDirectory(container.as_posix())

    def _docker_invocation_context(self, context: dict[str, Any]) -> dict[str, Any]:
        from conductor.execution.docker_paths import docker_source_paths

        bundle = self._execution_session.run_bundle
        if bundle is None or self.workflow_path is None or "workflow" not in context:
            return context
        if self._oci_files is not None:
            logical = self._oci_files.owner(self.workflow_path).removeprefix("tree/")
            path = PurePosixPath("/workspace") / self._oci_files.workspace_prefix / logical
        else:
            candidates = docker_source_paths(self.workflow_path, bundle)
            if not candidates:
                raise ConfigurationError("Docker workflow is outside the staged run bundle.")
            path = PurePosixPath(candidates[0])
        return {
            **context,
            "workflow": {**context["workflow"], "file": str(path), "dir": str(path.parent)},
        }

    def _set_oci_workflow_context(self) -> None:
        if self._oci_files is None or self.workflow_path is None:
            return
        prefix = self._oci_files.workspace_prefix
        logical = PurePosixPath(prefix) / self._oci_files.owner(self.workflow_path).removeprefix(
            "tree/"
        )
        live = self._oci_live_root()
        if live is None:
            file = PurePosixPath("/workspace") / logical
        else:
            candidate = live / logical
            scope = prefix if self._oci_files.source.composition is not None else None
            # A workflow file can live at the tree root without granting that directory.
            checked_live_directory(
                live, logical.parent, prefix=scope if logical.parent.parts else None
            )
            resolved = candidate.resolve()
            root = live.resolve(strict=True)
            if not resolved.is_relative_to(root):
                raise ConfigurationError("OCI workflow file escapes its working projection.")
            check_oci_scope(PurePosixPath(resolved.relative_to(root).as_posix()), scope)
            file = candidate
        self.context.workflow_dir = str(file.parent)
        self.context.workflow_file = str(file)

    def _mark_local_workspace_dispatch(self, step: str | None = None) -> None:
        """Persist active and execution history before a direct MCP launch/call."""
        backend = self._execution_session.backends["local"]
        lease = self._execution_session.lease_for_backend("local")
        assert isinstance(backend, LocalRunnerBackend) and lease is not None
        backend.mark_workspace_in_use(lease)
        self._execution_session.record_backend_execution("local", step=step)

    async def _mcp_step_slot(self, server_name: str) -> asyncio.Lock:
        """Return the per-server slot lock for an MCP step, creating it if needed.

        Creation/lookup runs under the short pool guard, which never spans
        I/O — otherwise distinct servers would serialize their connects.
        The returned lock is held by ``_run_mcp_step`` across lazy
        connect, runtime tool checks, and the call, keyed by server name
        (all cwds for one server are serialized — conservative).
        """
        async with self._mcp_step_pool_guard:
            lock = self._mcp_step_locks.get(server_name)
            if lock is None:
                lock = asyncio.Lock()
                self._mcp_step_locks[server_name] = lock
            return lock

    async def _get_mcp_step_manager(
        self, server_name: str, resolved_cwd: str | None, *, step_key: str | None = None
    ) -> MCPManager:
        """Return the pooled MCPManager for ``(server_name, resolved_cwd)``, connecting lazily.

        Call only under the per-server slot lock from :meth:`_mcp_step_slot`.

        Admission is atomic under the pool guard: the double-checked lookup
        AND a reservation for the in-flight connect (``_mcp_step_pending``)
        happen in the same critical section, so two concurrent first-time
        connects (distinct servers or cwds) cannot both pass a size-only
        capacity check and overshoot :data:`_MCP_STEP_POOL_MAX` with nothing
        evicted. The connection I/O itself runs OUTSIDE the guard; the
        reservation is released on failure/cancellation and folded into the
        pool on success. A failed ``connect_server`` propagates and leaves
        nothing in the pool, so the next call retries the connect.

        Args:
            server_name: Key into ``runtime.mcp_servers``.
            resolved_cwd: Working directory the server process is spawned
                in; arrives as a parameter because ``runtime.working_dir``
                Jinja-renders per execution and can differ between
                for_each items.
        """
        # Lazy import: conductor.mcp.__init__ eagerly imports the MCP SDK, and
        # this module is imported by cli/app.py on every conductor invocation.
        from conductor.mcp.manager import MCPManager

        placement = self._execution_resolver.manifest.profiles[step_key] if step_key else None
        docker = placement is not None and placement.backend == "docker"
        binding = None if docker else self._local_workspace_binding()
        entry: McpStepEntry | None = None
        lease = self._execution_session.lease_for_backend("docker") if docker else None
        execution = None
        dispatch_key = step_key
        if docker:
            from conductor.execution.docker import _map_working_dir

            assert placement is not None and step_key is not None
            if lease is None:
                raise ExecutionError("Direct Docker MCP requires a prepared workspace lease")
            execution = self._execution_resolver.execution_spec_for_step(step_key)
            bundle = self._execution_session.run_bundle
            assert bundle is not None
            if self._subworkflow_depth and self.workflow_path is not None:
                workflow = Path(os.path.abspath(self.workflow_path))
                for source, namespace in bundle.source_roots:
                    source_path = Path(os.path.abspath(source))
                    if workflow.is_relative_to(source_path):
                        child = workflow.relative_to(source_path).as_posix()
                        dispatch_key = f"{namespace}/{child}::{step_key}"
                        break
            resolved_cwd = _map_working_dir(
                resolved_cwd if resolved_cwd is not None else ".", bundle.root
            )
            key: _McpStepPoolKey = (
                server_name,
                "docker",
                placement.profile,
                placement.model_dump_json(),
                lease.lease_id,
                lease.incarnation,
                resolved_cwd,
            )
        else:
            assert resolved_cwd is not None
            key = (
                (server_name, resolved_cwd, binding.workspace_root, binding.incarnation)
                if binding is not None
                else (server_name, resolved_cwd)
            )

        while True:
            async with self._mcp_step_pool_guard:
                if self._execution_session.sealed:
                    raise ExecutionError("Managed root admission is sealed.")
                if binding is not None:
                    binding.runtime_context.process_scopes.check_admission()
                manager = self._mcp_step_managers.get(key)
                if isinstance(manager, McpStepEntry):
                    if not manager.manager.transport_closed(server_name):
                        self._execution_session.record_backend_execution(
                            "docker", step=dispatch_key
                        )
                        return manager.manager
                    # EOF can follow a valid reply. Retire on the next lookup,
                    # never replay the step that received that reply.
                    target = key
                elif manager is not None:
                    return manager
                elif len(self._mcp_step_managers) + self._mcp_step_pending < _MCP_STEP_POOL_MAX:
                    self._mcp_step_pending += 1
                    break
                else:
                    target = self._pick_mcp_eviction_target(server_name)
                    if target is None:
                        # Soft cap: every entry is serving a call right now, so
                        # nothing is safe to evict. Allow the overflow rather
                        # than block or fail the step.
                        logger.debug(
                            "MCP step pool at cap %d with every entry locked; allowing overflow",
                            _MCP_STEP_POOL_MAX,
                        )
                        self._mcp_step_pending += 1
                        break
                evicted = self._mcp_step_managers.pop(target)
            # The close runs outside the guard (the guard never spans I/O) and
            # with cancellation-safe semantics — see the helper.
            await self._close_evicted_mcp_step_manager(target, evicted)

        server_def = self.config.workflow.runtime.mcp_servers[server_name]
        # MCPServerDef -> connect kwargs. DRIFT HAZARD: this translation is
        # duplicated from cli/run.py::_build_mcp_servers (mcp steps execute in
        # the engine, which must not import conductor.cli — a reverse cycle).
        # Keep the two in sync when the translation changes.
        server_config: dict[str, Any] = {
            "type": "stdio",
            "command": server_def.command,
            "args": server_def.args,
            "tools": server_def.tools,
        }
        if server_def.env:
            server_config["env"] = server_def.env
        if server_def.timeout:
            server_config["timeout"] = server_def.timeout
        # DRIFT HAZARD: secret delivery must mirror cli/run.py::_build_mcp_servers
        # (the provider connection path) — a declared binding must not connect
        # here with env=None while it was resolved and audited.
        connected: MCPManager | None = None
        try:
            resolved = await resolve_mcp_server_config(
                server_name,
                server_config,
                secret_uses=self._execution_resolver.secret_uses,
            )
            if binding is None:
                manager = MCPManager(tool_output=self.config.workflow.runtime.tool_output)
            else:
                manager = MCPManager(
                    tool_output=self.config.workflow.runtime.tool_output,
                    managed_workspace=binding.runtime_context,
                )
                self._managed_mcp_step_managers[manager] = binding
                self._execution_session.register_resource(
                    manager, lambda: manager.close(strict=True)
                )
                self._mark_local_workspace_dispatch()
            command = resolved["command"]
            args = resolved.get("args")
            env = resolved.get("env")
            host_cwd = resolved_cwd
            if docker:
                assert lease is not None and execution is not None and step_key is not None
                assert placement is not None
                entry = McpStepEntry(manager)
                backend = self._execution_resolver.backend_for_step(step_key)
                if not backend.capabilities().mcp_stdio:
                    raise ExecutionError("Resolved backend does not support direct stdio MCP")
                session = self._execution_session
                session.register_resource(
                    entry, lambda: entry.aclose(session.cleanup_deadline), lease=lease
                )
                spec = McpServerSpec(
                    server_name,
                    (command, *(args or [])),
                    env or {},
                    working_dir=resolved_cwd,
                    inherit_control_environment=placement.inherit_control_environment,
                    execution=execution,
                )
                target = await entry.allocate(lambda: backend.open_mcp_stdio(spec, lease))
                if self._execution_session.sealed:
                    raise ExecutionError("Managed root admission is sealed.")
                command, args, env, host_cwd = (
                    target.command,
                    list(target.args),
                    dict(target.env),
                    target.cwd,
                )
                self._execution_session.record_backend_execution("docker", step=dispatch_key)
                target.mark_launch_attempted()
            await self._execution_session.invoke(
                manager.connect_server(
                    name=server_name,
                    command=command,
                    args=args,
                    env=env,
                    timeout=resolved.get("timeout"),
                    cwd=host_cwd,
                    **({"safe_transport_diagnostics": True} if docker else {}),
                    # Deterministic mcp-step connections take the redacted logging
                    # path: a stdio failure's exception can embed server-supplied
                    # stderr (values the step's no-values policy excludes), so the
                    # manager logs safe metadata only; the raw exception still
                    # chains into the RuntimeError below, and _run_mcp_step's
                    # diagnostic sink is the only place the full traceback lands.
                    redact_errors=True,
                ),
                mcp=docker,
            )
            connected = manager
            if entry is not None:
                assert entry.target is not None
                await entry.target.validate_started()
            async with self._mcp_step_pool_guard:
                if self._execution_session.sealed:
                    raise ExecutionError("Managed root admission is sealed.")
                if binding is not None:
                    binding.runtime_context.process_scopes.check_admission()
                self._mcp_step_pending -= 1
                self._mcp_step_managers[key] = entry if entry is not None else manager
            return manager
        except BaseException:
            # Release the reservation on failure AND cancellation — a leak
            # here would shrink the effective pool capacity for the rest of
            # the run.
            async with self._mcp_step_pool_guard:
                self._mcp_step_pending -= 1
            if entry is not None:
                try:
                    await entry.aclose()
                except Exception:
                    logger.warning("Docker MCP startup cleanup is unconfirmed")
            if connected is not None and binding is not None:
                # Native close bounded-observes its registered owners before
                # re-raising cancellation; retain the primary admission failure.
                with contextlib.suppress(asyncio.CancelledError):
                    await self._close_evicted_mcp_step_manager(key, connected)
            raise

    def _pick_mcp_eviction_target(self, current_server: str) -> _McpStepPoolKey | None:
        """Choose one pool entry to evict for ``current_server``, or None.

        CALLER HOLDS ``_mcp_step_pool_guard``. Eviction order:

        1. Oldest entry of ``current_server``. The caller holds that server's
           slot lock across this call, and every use of a server's entries
           happens under its slot lock — so no entry of ``current_server``
           can be in flight and all are evictable. Without this arm, one
           server with many cwds (a for_each over templated working_dirs)
           could never evict anything: its own held lock marks every entry
           "locked" and the pool would grow past the cap.
        2. Oldest entry of any other server whose per-server slot lock is
           unheld (a held lock means a call is in flight against that entry;
           closing it mid-call is forbidden).
        3. None — every entry is locked; the caller allows the overflow
           rather than blocking (the cap is a soft threshold).
        """
        target: _McpStepPoolKey | None = next(
            (key for key in self._mcp_step_managers if key[0] == current_server),
            None,
        )
        if target is None:
            for pool_key in self._mcp_step_managers:
                lock = self._mcp_step_locks.get(pool_key[0])
                if lock is None or not lock.locked():
                    target = pool_key
                    break
        return target

    async def _close_evicted_mcp_step_manager(
        self, evicted_key: _McpStepPoolKey, evicted: MCPManager | McpStepEntry
    ) -> None:
        """Close an evicted pool manager without swallowing task cancellation.

        :meth:`MCPManager.close` deliberately absorbs ``CancelledError`` until
        owner-task teardown completes (task-affine MCP contexts must not be
        orphaned). Awaited directly, that means a workflow cancellation (or a
        fail-fast sibling) landing mid-close would be swallowed here and the
        caller would carry on to connect — and then invoke a new tool call —
        after the workflow was cancelled. So the close runs as its own
        shielded task: repeated cancellation is tolerated while teardown
        drains, then ``CancelledError`` is re-raised BEFORE the caller goes
        on to connect or invoke anything. The close itself stays best-effort:
        a failing close is logged and never fails the run.
        """
        if isinstance(evicted, McpStepEntry):
            try:
                await evicted.aclose()
            except Exception:
                logger.warning("Docker MCP cleanup is unconfirmed for server '%s'", evicted_key[0])
            return
        binding = self._managed_mcp_step_managers.get(evicted)
        if binding is not None:
            try:
                # The native manager observes its registered lifetime/connection
                # owners and process proofs under their original deadlines.
                # It also re-raises cancellation after that bounded observation.
                await evicted.close(strict=True)
            except Exception:
                # The registered owner keeps cleanup failure sticky at the root;
                # a primary startup error must not be replaced by teardown.
                logger.warning("Managed MCP cleanup is unconfirmed for server '%s'", evicted_key[0])
            return
        cleanup = asyncio.ensure_future(evicted.close())
        cancelled = False
        while True:
            try:
                await asyncio.shield(cleanup)
                break
            except asyncio.CancelledError:
                cancelled = True
                if cleanup.done():
                    break
        exc = cleanup.exception() if cleanup.done() else None
        if isinstance(exc, Exception):
            logger.warning("Error closing evicted MCP manager for %s: %s", evicted_key, exc)
        if cancelled:
            raise asyncio.CancelledError

    async def _close_mcp_step_managers(self) -> None:
        """Close every pooled MCP manager (best-effort) and clear the pool."""
        # Unconditional: the lock dict must be cleared even when the pool is
        # empty (reachable after a failed connect, which creates a slot lock
        # without pooling a manager), and clearing happens before closing so
        # the pool is consistent even if a close raises.
        managers = list(self._mcp_step_managers.items())
        self._mcp_step_managers.clear()
        self._mcp_step_locks.clear()
        session = self._execution_session
        docker = [(key, entry) for key, entry in managers if isinstance(entry, McpStepEntry)]
        try:
            if docker and (self._subworkflow_depth or session.root_task is None):
                # Child connections end with their pool. The root retains the same
                # release callbacks and alone decides whether to dispose of the lease.
                deadline = session.cleanup_deadline
                if deadline is None:
                    deadline = asyncio.get_running_loop().time() + 30
                for _, entry in docker:
                    entry.seal(deadline)

                async def close_batch() -> None:
                    async with asyncio.TaskGroup() as group:
                        for key, entry in docker:
                            group.create_task(self._close_evicted_mcp_step_manager(key, entry))

                # Once detached, the batch owns every release, even if the caller
                # is cancelled before the first entry gets an event-loop turn.
                batch = asyncio.create_task(close_batch())
                cancelled: asyncio.CancelledError | None = None
                while not batch.done():
                    try:
                        await asyncio.shield(batch)
                    except asyncio.CancelledError as error:
                        cancelled = cancelled or error
                batch.result()
                if cancelled is not None:
                    raise cancelled
        finally:
            managed = set(self._managed_mcp_step_managers)
            if not session.managed or session.root_task is None:
                for manager in managed:
                    await self._close_evicted_mcp_step_manager(("<managed>", ""), manager)
            for key, manager in managers:
                if isinstance(manager, McpStepEntry) or manager in managed:
                    continue
                try:
                    await manager.close()
                except Exception as e:  # noqa: BLE001 - cleanup must not mask the run outcome
                    logger.warning("Error closing MCP manager for %s: %s", key, e)

    def _selected_working_dir(self, step_value: str | None = None) -> str | None:
        return step_value if step_value is not None else self.config.workflow.runtime.working_dir

    def _ordinary_local_directory(self, rendered: str | None, *, expand_user: bool) -> str:
        """Resolve a rendered path against the root run's captured host directory."""
        base = self._execution_session.working_dir_base
        if rendered is None:
            return str(base)
        if not expand_user:
            # Scripts pass the path to the OS without collapsing symlink/.. components.
            return os.path.join(base, rendered)
        return os.path.normpath(base / Path(rendered).expanduser())

    def _script_local_directory(self, rendered: str | None) -> str:
        if rendered is not None and not rendered.strip():
            raise ExecutionError("Script working_dir rendered to an empty string")
        resolved = self._ordinary_local_directory(rendered, expand_user=False)
        if not Path(resolved).is_dir():
            raise ExecutionError(
                f"Script working_dir '{resolved}' does not exist or is not a directory"
            )
        if os.name == "posix" and not os.access(
            resolved, os.X_OK, effective_ids=os.access in os.supports_effective_ids
        ):
            raise ExecutionError(f"Script working_dir '{resolved}' is not searchable")
        return resolved

    def _uses_ordinary_agent_cwd(self, agent: AgentDef, realm: AgentRealm | None) -> bool:
        if realm is not None or self._oci_files is not None:
            return False
        if self._registry is not None:
            return self._registry.provider_type_for(agent) != "aca"
        capabilities = getattr(type(self._single_provider), "CAPABILITIES", None)
        if capabilities is not None and not capabilities.working_dir:
            from conductor.providers.aca import AcaRuntimeProvider

            return not isinstance(self._single_provider, AcaRuntimeProvider)
        return True

    def _resolve_agent_directory(
        self,
        agent: AgentDef,
        agent_context: dict[str, Any],
        *,
        field: Literal["working_dir", "settings_dir"],
        raw: str,
        mapper: Callable[[str | None], str] | None = None,
        check_host_directory: bool = True,
        ordinary_local_cwd: bool = False,
    ) -> str:
        """Render and absolutize one authored directory value.


        Shared by ``working_dir`` and ``settings_dir`` so the two cannot drift
        apart: the raw value is Jinja-rendered against the per-agent context
        (so templates such as ``{{ item }}`` in for-each work at either
        level), then ``~``-expanded, made absolute against the captured run cwd
        for ordinary Local ``working_dir`` or the workflow directory otherwise,
        and lexically normalised with :func:`os.path.normpath` (``resolve()`` is
        deliberately not used so symlink aliases stay distinct).

        Generic Docker working directories are checked by the backend rather
        than on the host.

        Applies to ``working_dir`` as well as ``settings_dir``: a value that
        renders empty previously resolved to the workflow file's own directory
        and ran there, which is the same footgun in a quieter form, so both
        are refused.

        Raises:
            ExecutionError: if the value renders empty, or if host directory
                checking is enabled and the resolved path is not a directory.
        """
        rendered = self.renderer.render(raw, agent_context)
        # A template can render empty even when the raw value passed the schema's
        # min_length -- an --input given as `repo=`, a script step that printed
        # nothing, a `set` binding evaluating to "". Path("") is Path("."), which
        # is not absolute, so it would join onto the workflow file's own directory
        # and pass the is_dir() check below: a value meaning "nothing" silently
        # becoming somewhere real.
        #
        # Refused for BOTH fields, deliberately. settings_dir is the dangerous
        # one -- there the workflow's own tree would be handed to the model's
        # file tools -- but working_dir running an agent in the wrong directory
        # is the same defect without the grant, so neither is worth keeping.
        if not rendered.strip():
            raise ExecutionError(
                f"Agent '{agent.name}': {field} rendered to an empty string from '{raw}'",
                agent_name=agent.name,
                suggestion=(
                    f"An empty value would resolve to the workflow file's own "
                    f"directory. Check that the input or upstream step feeding "
                    f"{field} produced a path."
                ),
            )
        if mapper is not None:
            return mapper(rendered)
        if ordinary_local_cwd:
            resolved = self._ordinary_local_directory(rendered, expand_user=True)
        else:
            path = Path(rendered).expanduser()
            if not path.is_absolute():
                base = self._workflow_dir if self._workflow_dir is not None else Path.cwd()
                path = base / path
            resolved = os.path.normpath(path)

        if check_host_directory and not Path(resolved).is_dir():
            raise ExecutionError(
                f"Agent '{agent.name}': {field} '{resolved}' does not exist or "
                f"is not a directory (rendered from '{raw}')",
                agent_name=agent.name,
                suggestion=(
                    "Create the directory before the agent runs (e.g. via a "
                    f"script step) or fix the {field} template."
                ),
            )
        return resolved

    def _resolve_agent_working_dir(
        self, agent: AgentDef, agent_context: dict[str, Any], realm: AgentRealm | None = None
    ) -> AgentDef:
        """Resolve an agent's ``working_dir`` and ``settings_dir``, returning a copy.

        The name says ``working_dir`` only for historical reasons -- it is
        referenced by name from four other modules' comments, so renaming it
        costs more than it explains. Grep for ``settings_dir`` and this is
        where it is resolved.

        ``working_dir`` precedence is ``agent.working_dir`` over
        ``runtime.working_dir``; ``settings_dir`` is per-agent only, since the
        directory whose conventions apply is what varies between steps. Both
        are resolved by :meth:`_resolve_agent_directory`. An agent setting
        neither is returned unchanged, leaving the provider its own cwd.

        The two are independent on purpose: ``working_dir`` becomes the
        session cwd, which the CLI advertises as its sole MCP root, while
        ``settings_dir`` only adds a directory whose project-tier skills are
        discoverable. An agent can therefore keep a wide cwd — wide enough
        for every path its MCP servers must reach — and still load a
        narrower target repository's skills.
        """
        update: dict[str, Any] = {}
        local_mapper = (
            self._local_workspace_mapper(realm.binding)
            if self._oci_files is None and realm is not None and realm.binding is not None
            else None
        )
        mapper: Callable[[str | None], str] | None = local_mapper
        cwd_mapper: Callable[[str | None], str] | None = None
        cwd_context = agent_context
        raw = self._selected_working_dir(agent.working_dir)
        docker = realm is not None and realm.name == "docker"
        if docker:
            cwd_context = self._docker_invocation_context(agent_context)
        if self._oci_files is not None:
            mapper = partial(self._oci_directory, docker=docker)
            cwd_mapper = (
                self._oci_container_directory
                if docker
                else partial(self._oci_directory, working_directory=True)
            )
        elif docker:
            # Keep authored spelling until Docker distinguishes container paths from host ~.
            def docker_agent_cwd(value: str | None) -> str:
                return value if value is not None else "."

            cwd_mapper = docker_agent_cwd
        elif local_mapper is not None:
            cwd_context = self._local_invocation_context(agent_context, local_mapper)
            cwd_mapper = partial(
                local_mapper.map_working_directory,
                from_template=raw is not None and is_jinja_template(raw),
            )

        if raw is not None:
            update["working_dir"] = self._resolve_agent_directory(
                agent,
                cwd_context,
                field="working_dir",
                raw=raw,
                mapper=cwd_mapper,
                check_host_directory=realm is None or realm.name != "docker",
                ordinary_local_cwd=self._uses_ordinary_agent_cwd(agent, realm),
            )
        elif cwd_mapper is not None:
            update["working_dir"] = cwd_mapper(None)

        if agent.settings_dir is not None:
            if self._oci_files is not None and realm is not None and realm.name == "docker":
                raise ConfigurationError("OCI Docker agents cannot map settings_dir.")
            update["settings_dir"] = self._resolve_agent_directory(
                agent, agent_context, field="settings_dir", raw=agent.settings_dir, mapper=mapper
            )

        if not update:
            return agent
        return agent.model_copy(update=update)

    def _resolve_agent_for_execution(
        self, agent: AgentDef, agent_context: dict[str, Any], realm: AgentRealm | None
    ) -> AgentDef:
        """Resolve the actual Apple selections before even a readiness probe can start."""
        agent = self._resolve_agent_working_dir(agent, agent_context, realm)
        if self._provider_name_for(agent) != "apple":
            return agent
        if agent.model is None:
            agent = agent.model_copy(update={"model": self._provider_runtime.default_model})
        agent = self._render_auxiliary_models(agent, self.renderer, agent_context)
        apple_policy.check_agent(
            agent,
            model=agent.model,
            tools_enabled=self._apple_tools_enabled and agent.tools != [],
        )
        if agent.validator is not None and agent.validator.model not in (None, "system"):
            raise ValidationError(
                f"Agent '{agent.name}' on 'apple' requires validator.model: system."
            )
        return agent

    def _ordinary_agent_for_dispatch(
        self, agent: AgentDef, executor: AgentExecutor, realm: AgentRealm | None
    ) -> AgentDef:
        """Apply the captured cwd only to a primary agent using ordinary Local."""
        if not self._uses_ordinary_agent_cwd(agent, realm):
            return agent
        capabilities = getattr(type(executor.provider), "CAPABILITIES", None)
        if capabilities is None:
            return agent
        if not capabilities.working_dir:
            if agent.working_dir is not None:
                raise ExecutionError(
                    f"Agent '{agent.name}': provider does not support working_dir",
                    agent_name=agent.name,
                )
            guard = self._ambient_cwd_guard(agent, executor)
            if guard is not None:
                guard()
            return agent
        if agent.working_dir is None:
            cwd = self._execution_session.working_dir_base
            if not cwd.is_dir():
                raise ExecutionError(
                    f"Agent '{agent.name}': run working_dir '{cwd}' "
                    "does not exist or is not a directory",
                    agent_name=agent.name,
                )
            return agent.model_copy(update={"working_dir": str(cwd)})
        return agent

    def _ambient_cwd_guard(
        self, agent: AgentDef, executor: AgentExecutor
    ) -> Callable[[], None] | None:
        capabilities = getattr(type(executor.provider), "CAPABILITIES", None)
        if agent.working_dir is not None or capabilities is None or capabilities.working_dir:
            return None

        from conductor.providers.hermes import HermesProvider

        if not isinstance(executor.provider, HermesProvider):
            return None
        base = self._execution_session.working_dir_base

        def check() -> None:
            try:
                cwd = Path.cwd()
            except OSError as exc:
                raise _AmbientCwdMismatch(
                    f"Agent '{agent.name}': ambient cwd is unavailable and provider cannot apply "
                    "the run's working_dir",
                    agent_name=agent.name,
                ) from exc
            if cwd != base:
                raise _AmbientCwdMismatch(
                    f"Agent '{agent.name}': ambient cwd changed and provider cannot apply "
                    "the run's working_dir",
                    agent_name=agent.name,
                )

        return check

    def _primary_dispatch_kwargs(
        self,
        agent: AgentDef,
        executor: AgentExecutor,
        realm: AgentRealm | None,
        validation_cycle: AgentValidationCycle | None = None,
        *,
        continue_remote: bool = False,
        primary_prompts: list[str] | None = None,
        recovery: InvocationIdentity | None = None,
    ) -> _RealmKwargs:
        kwargs = _realm_kwargs(realm, validation_cycle, continue_remote=continue_remote)
        if recovery is not None:
            kwargs["recovery_invocation"] = recovery
        if self._uses_ordinary_agent_cwd(agent, realm):
            guard = self._ambient_cwd_guard(agent, executor)
            if guard is not None:
                kwargs["on_dispatch"] = guard
        if agent.validator is not None and primary_prompts is not None:
            kwargs["on_task_prompt"] = primary_prompts.append
        return kwargs

    def _agent_event_working_dir(
        self, authored: AgentDef, resolved: AgentDef, realm: AgentRealm | None
    ) -> str | None:
        raw = self._selected_working_dir(authored.working_dir)
        if (realm is not None and realm.name not in {"local", "docker"}) or (
            realm is None
            and self._oci_files is None
            and not self._uses_ordinary_agent_cwd(authored, realm)
        ):
            return resolved.working_dir
        if raw is None or is_jinja_template(raw) or "{#" in raw:
            return None
        return raw if realm is not None and realm.name == "docker" else resolved.working_dir

    def _build_pricing_overrides(self) -> dict[str, ModelPricing] | None:
        """Build pricing overrides from workflow cost configuration.

        Converts PricingOverride Pydantic models from the workflow config
        into ModelPricing dataclasses for use by the UsageTracker.

        Returns:
            Dictionary mapping model names to ModelPricing, or None if no overrides.
        """
        cost_config = self.config.workflow.cost
        if not cost_config.pricing:
            return None

        overrides: dict[str, ModelPricing] = {}
        for model_name, pricing_override in cost_config.pricing.items():
            overrides[model_name] = ModelPricing(
                input_per_mtok=pricing_override.input_per_mtok,
                output_per_mtok=pricing_override.output_per_mtok,
                cache_read_per_mtok=pricing_override.cache_read_per_mtok,
                cache_write_per_mtok=pricing_override.cache_write_per_mtok,
            )
        return overrides

    def _emit(self, event_type: str, data: dict[str, Any]) -> None:
        """Emit a workflow event if an emitter is configured.

        Creates a WorkflowEvent and dispatches it to the emitter. When no
        emitter is configured (None), this is a no-op with zero overhead.

        Args:
            event_type: The event type identifier (e.g., "agent_started").
            data: Event-specific payload data.
        """
        if not self._terminal_write:
            if (
                self._subworkflow_depth == 0
                and self._execution_session.coordinated
                and event_type in ("workflow_completed", "workflow_failed")
            ):
                self._pending_terminal_event = (event_type, data)
                return
            if self._execution_session.sealed:
                return
        if self._event_emitter is None:
            return
        # Auto-stamp subworkflow_path on every event from sub-engines so the
        # dashboard can route per-context state under concurrency. Root engine
        # has an empty path and emits no stamp (preserving legacy event shape).
        if self._dashboard_context_path and "subworkflow_path" not in data:
            data = {**data, "subworkflow_path": list(self._dashboard_context_path)}
        event = WorkflowEvent(type=event_type, timestamp=_time.time(), data=data)
        self._event_emitter.emit(event)

    def _check_budget(self) -> None:
        """Check whether the workflow cost budget has been exceeded.

        Reads current spend from ``usage_tracker``, delegates the
        threshold check to ``LimitEnforcer.check_budget()``, and acts
        according to ``budget_mode``:

        - On first overshoot (and each further budget increment): emit a
          ``budget_exceeded`` event.
        - ``enforce`` mode: raise ``BudgetExceededError`` (triggers
          checkpoint + workflow stop).
        - ``audit`` mode: log a warning and continue.

        When a budget is configured but token usage carries no pricing
        (e.g. an unpriced model), cost cannot be computed and the budget
        cannot be enforced. When only some executions have no pricing, the
        budget covers the others. In both cases a one-time degraded warning
        is emitted so the gap is visible.
        """
        if self.limits.budget_usd is None:
            return

        summary = self.usage_tracker.get_summary()
        cost = summary.total_cost_usd

        # Degraded path: tokens flowed but no priced model, so cost is None.
        # ``check_budget`` would see $0 and never trip — warn once instead of
        # silently disabling the budget.
        if cost is None:
            if summary.total_tokens > 0 and not self._budget_unpriced_warned:
                self._budget_unpriced_warned = True
                logger.warning(
                    "Cost budget set ($%.2f) but no pricing is available for the "
                    "models used (%d tokens spent so far); the budget cannot be "
                    "enforced. Add cost.pricing entries or use a priced model.",
                    self.limits.budget_usd,
                    summary.total_tokens,
                )
            return

        # Partly degraded: ``cost`` leaves out executions without pricing. Warn
        # before the check, which raises in enforce mode.
        if summary.has_unpriced and not self._budget_unpriced_warned:
            self._budget_unpriced_warned = True
            models = ", ".join(summary.unpriced_models) or "unknown"
            if (redactor := redaction.current()) is not None:
                models = redactor.scrub(models)
            # One model can be priced on one host and unpriced on another, so
            # this speaks of executions, not of models without pricing.
            logger.warning(
                "Cost budget set ($%.2f) but no pricing is available for some "
                "executions (models: %s); their spend does not count toward the "
                "budget. If one rate fits every execution of a model in this "
                "workflow, add it under cost.pricing.",
                self.limits.budget_usd,
                models,
            )

        result = self.limits.check_budget(cost)
        if not result.exceeded:
            return

        budget = result.budget_usd
        spent = result.spent_usd
        billing_wire = summary.billing.to_wire()

        if result.should_emit:
            self._emit(
                "budget_exceeded",
                {
                    "budget_usd": budget,
                    "spent_usd": spent,
                    "budget_mode": self.limits.budget_mode,
                    "current_agent": self.limits.current_agent,
                    **({"billing": billing_wire} if billing_wire is not None else {}),
                },
            )

        billing_label = aggregate_label(summary.billing, detailed=True)
        billing_suffix = f" ({billing_label})" if billing_label else ""

        if self.limits.budget_mode == "enforce":
            raise BudgetExceededError(
                f"Workflow exceeded cost budget (${budget:.2f}): spent ${spent:.2f}"
                f"{billing_suffix}",
                budget_usd=budget,  # type: ignore[arg-type]  # non-None when exceeded
                spent_usd=spent,
                current_agent=self.limits.current_agent,
                suggestion=(
                    f"Increase limits.budget_usd (currently ${budget:.2f}). This run "
                    "continues as new, so its budget is cumulative across generations "
                    "and resumes"
                    if self._continuation_enabled
                    else None
                ),
            )

        if result.should_emit:
            logger.warning(
                "Budget exceeded (audit mode): spent $%.4f of $%.2f budget%s%s",
                spent,
                budget,
                f" at agent '{self.limits.current_agent}'" if self.limits.current_agent else "",
                billing_suffix,
            )

    def _yaml_source_field(self) -> dict[str, str]:
        """Return ``{"yaml_source": <text>}`` if the workflow file is readable."""
        if self.workflow_path is None:
            return {}
        try:
            return {"yaml_source": Path(self.workflow_path).read_text(encoding="utf-8")}
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _conductor_version() -> str:
        """Return the installed conductor-cli version."""
        try:
            from conductor import __version__

            return __version__
        except Exception:
            return "unknown"

    def _build_system_metadata(self) -> dict[str, Any]:
        """Build system metadata dict for the workflow_started event.

        Captures runtime diagnostics that would be lost if the process crashes:
        PID, platform, Python version, working directory, etc.

        Returns:
            Dict with system metadata fields.
        """
        import os
        import platform as _platform
        import sys
        from datetime import UTC, datetime

        try:
            cwd = os.getcwd()
        except OSError:
            cwd = "<unavailable>"

        system: dict[str, Any] = {
            "pid": os.getpid(),
            "platform": sys.platform,
            "python_version": _platform.python_version(),
            "conductor_version": self._conductor_version(),
            "cwd": cwd,
            "started_at": datetime.now(UTC).isoformat(),
            "run_id": self._run_id,
            "log_file": self._log_file,
            "bg_mode": self._bg_mode,
        }
        if self._execution_resolver.publish_manifest:
            system["execution_manifest"] = self._execution_resolver.manifest.model_dump(mode="json")
            if self._run_bundle is not None:
                system["bundle"] = {
                    "digest": self._run_bundle.digest,
                    "store_path": self._run_bundle.store_path,
                }
                if self.oci_identity is not None and self.oci_identity.composition_digest:
                    system["bundle"]["composition_digest"] = self.oci_identity.composition_digest

        # Conditional fields — only when dashboard is active
        if self._dashboard_port is not None:
            system["dashboard_port"] = self._dashboard_port
            system["dashboard_url"] = f"http://127.0.0.1:{self._dashboard_port}"

        # Parent PID is useful in --web-bg to trace back to the forking CLI process
        if self._bg_mode:
            system["parent_pid"] = os.getppid()
            # Surface the bg child's captured stderr/stdout log paths so a
            # user looking at the dashboard or replaying the events JSONL
            # can find the matching console output. Supplied by the CLI via
            # ``RunContext`` from the ``conductor.cli.bg_runner`` handoff.
            # See issues #116 and #671.
            if self._bg_stderr_log:
                system["bg_stderr_log"] = self._bg_stderr_log
            if self._bg_stdout_log:
                system["bg_stdout_log"] = self._bg_stdout_log

        return system

    async def _build_static_subworkflow_topology(
        self,
        agent_workflow: str,
        agent_name: str,
        base_dir: Path,
        depth: int,
        visited: frozenset[Path | tuple[str, str]],
        *,
        oci_owner: Path | None = None,
        oci_files: OciWorkflowFiles | None = None,
        composed_preview: dict[tuple[str, str], dict[str, Any] | None] | None = None,
    ) -> dict[str, Any] | None:
        """Best-effort eager resolution of a sub-workflow's topology.

        Lets the dashboard render — and let the user expand — a sub-workflow's
        internal DAG before the parent engine ever reaches that step. This is
        safe to do eagerly because ``workflow:`` is a plain string field,
        never Jinja-templated (``_execute_subworkflow``/
        ``_execute_subworkflow_with_inputs`` pass ``agent.workflow`` to
        ``_resolve_subworkflow_path`` unrendered).

        Purely advisory: any failure (missing file, registry fetch error,
        parse error, cyclic reference, depth limit, or a malformed/unexpected
        sub-config shape while building the returned dict) is swallowed and
        returns ``None`` — the sub-workflow still resolves normally,
        synchronously, when the engine actually reaches it. The entire body
        (including the recursive call and the final dict construction, not
        just the initial file/config resolution) is covered by the single
        broad ``except`` below so this guarantee holds at every recursion
        depth.

        Args:
            agent_workflow: The ``workflow:`` field value from the agent def.
            agent_name: Name of the containing agent (for error messages).
            base_dir: Directory of the parent workflow file for relative
                path resolution.
            depth: Current recursion depth (mirrors ``_subworkflow_depth``).
            visited: Resolved paths already seen on this recursion chain,
                to guard against cyclic sub-workflow references.

        Returns:
            A dict with the same ``agents``/``routes``/``parallel_groups``/
            ``for_each_groups``/``name``/``entry_point`` shape as the main
            ``workflow_started`` payload, or ``None`` if it could not be
            resolved statically.
        """
        from conductor.config.loader import ConfigLoader, load_config

        if depth >= MAX_SUBWORKFLOW_DEPTH:
            return None
        key: tuple[str, str] | None = None
        try:
            sub_path, _, child_files = await self._resolve_subworkflow_path(
                agent_workflow, agent_name, base_dir, oci_owner=oci_owner, oci_files=oci_files
            )
            if not sub_path.is_file():
                return None
            resolved = sub_path.resolve()
            identity: Path | tuple[str, str] = resolved
            if child_files is not None and child_files.source.composition is not None:
                key = child_files.source.identity.pinned_ref, child_files.owner(resolved)
                identity = key
            if identity in visited:
                return None
            if composed_preview is not None and key is not None and key in composed_preview:
                return composed_preview[key]
            sub_config = (
                ConfigLoader(oci_files=child_files).load(sub_path)
                if child_files is not None
                else load_config(sub_path)
            )

            next_visited = visited | {identity}
            next_base_dir = resolved.parent

            agents_out: list[dict[str, Any]] = []
            for a in sub_config.agents:
                entry: dict[str, Any] = {"name": a.name, "type": a.type or "agent"}
                if isinstance(a, WorkflowStepDef):
                    entry["subworkflow"] = await self._build_static_subworkflow_topology(
                        a.workflow,
                        a.name,
                        next_base_dir,
                        depth + 1,
                        next_visited,
                        oci_owner=resolved if child_files is not None else None,
                        oci_files=child_files,
                        composed_preview=composed_preview,
                    )
                agents_out.append(entry)

            topology = {
                "name": sub_config.workflow.name,
                "entry_point": sub_config.workflow.entry_point,
                "agents": agents_out,
                "parallel_groups": [
                    {"name": p.name, "agents": p.agents} for p in sub_config.parallel
                ],
                "for_each_groups": [
                    {"name": f.name, "source": f.source} for f in sub_config.for_each
                ],
                "routes": [
                    {"from": a.name, "to": r.to, "when": r.when}
                    for a in sub_config.agents
                    for r in getattr(a, "routes", [])
                ]
                + [
                    {"from": a.name, "to": o.route, "when": f"selection == '{o.value}'"}
                    for a in sub_config.agents
                    if isinstance(a, HumanGateStepDef)
                    for o in a.options
                ]
                + [
                    {"from": p.name, "to": r.to, "when": r.when}
                    for p in sub_config.parallel
                    for r in p.routes
                ]
                + [
                    {"from": f.name, "to": r.to, "when": r.when}
                    for f in sub_config.for_each
                    for r in f.routes
                ]
                + _failure_route_edges(sub_config),
            }
            if composed_preview is not None and key is not None:
                composed_preview[key] = topology
            return topology
        except Exception:  # noqa: BLE001 — defensive preview, see docstring
            if composed_preview is not None and key is not None:
                composed_preview[key] = None
            logger.debug(
                "Could not eagerly resolve sub-workflow '%s' (agent '%s') for the dashboard "
                "preview; it will still resolve normally when the engine reaches this step.",
                agent_workflow,
                agent_name,
                exc_info=True,
            )
            return None

    async def build_workflow_started_data(self) -> dict[str, Any]:
        """Build the ``workflow_started`` event payload from the current config.

        Extracted from :meth:`_execute_loop` so the CLI resume path can
        synthesise a topology-aware ``workflow_started`` event and prepend
        it to the dashboard's history before replaying the original run's
        events. The resumed engine then suppresses its own emit (via
        :attr:`_suppress_workflow_started_emit`) so the dashboard sees
        exactly one root ``workflow_started`` with the current YAML topology.

        Returns:
            Dict matching the shape emitted by the engine at the start of
            :meth:`_execute_loop`.
        """
        # ``_system_metadata`` is normally populated inside ``_execute_loop``
        # right before the emit. The CLI may call this method before the
        # loop runs (during resume seeding), so build a snapshot here if it
        # has not yet been populated.
        if not self._system_metadata:
            self._system_metadata = self._build_system_metadata()

        default_effort = self.config.workflow.runtime.default_reasoning_effort
        default_tier = self.config.workflow.runtime.default_context_tier
        default_provider_name = self.config.workflow.runtime.provider.name

        # Resolve the provider per agent (honoring per-agent overrides).
        # ``providers`` is keyed by provider NAME and includes the full
        # capability descriptor so the dashboard / log tooling can render
        # tier badges and limitations without a separate lookup. See #241.
        from conductor.providers.capabilities import (
            ProviderCapabilities,
            get_capabilities,
        )

        providers_block: dict[str, dict[str, Any]] = {}

        def _provider_for(agent_name: str) -> str:
            for agent in self.config.agents:
                if agent.name == agent_name:
                    return getattr(agent, "provider", None) or default_provider_name
            return default_provider_name

        def _record_provider(name: str) -> None:
            if name in providers_block:
                return
            try:
                caps: ProviderCapabilities = get_capabilities(name)
            except (KeyError, AttributeError, ImportError) as exc:
                # KeyError → provider name unknown to the resolver.
                # AttributeError → provider class missing CAPABILITIES.
                # ImportError → provider module's top-level import failed
                #   (e.g. an optional SDK dependency broke).
                # All three SHOULD have been caught by the validator; if we
                # reach the engine, something is wrong. Surface a stub with
                # ``status: "unresolved"`` so downstream consumers can
                # discriminate without widening the ``tier`` Literal, but
                # log a warning so the run output carries a forensic trail.
                logger.warning(
                    "Provider %r has no resolvable capabilities (%s: %s); "
                    "emitting status='unresolved' stub. This should have been "
                    "caught by `conductor validate`.",
                    name,
                    type(exc).__name__,
                    exc,
                )
                providers_block[name] = {
                    "name": name,
                    # `status` discriminator: "ok" for resolved providers,
                    # "unresolved" for ones whose capabilities couldn't be
                    # loaded. Keeps the wire `tier` field constrained to
                    # the same Literal values as ProviderCapabilities.tier.
                    "status": "unresolved",
                    "tier": None,
                    "upstream_pin": None,
                    "maintainer": None,
                }
                return
            providers_block[name] = {
                "name": name,
                "status": "ok",
                "tier": caps.tier,
                "upstream_pin": caps.upstream_pin,
                "maintainer": caps.maintainer,
            }
            if name == "claude-agent-sdk":
                # Which built-in tools an omitted `tools:` grants — a trust
                # decision the run output would otherwise never mention, and
                # what the experimental banner keys its warning line on. A
                # constrained literal, never a credential, so safe on the wire.
                # Mirrors `create_provider`: settings apply only when the
                # workflow-level provider *is* this one; a per-agent override
                # onto claude-agent-sdk gets no settings and so the secure
                # fallback.
                runtime_provider = self.config.workflow.runtime.provider
                providers_block[name]["native_tools"] = (
                    runtime_provider.native_tools
                    if runtime_provider.name == name and runtime_provider.native_tools is not None
                    else "none"
                )

        # Walk agents (which may use overrides) and the workflow default
        # so the providers block always includes at least the default.
        # ForEach inline agents are NOT in config.agents (they live on
        # ForEachDef.agent) but they still drive provider selection at
        # runtime — record them so the banner fires and the dashboard
        # badge appears for for_each-only experimental providers.
        _record_provider(default_provider_name)
        for a in self.config.agents:
            _record_provider(getattr(a, "provider", None) or default_provider_name)
        for fe in self.config.for_each:
            _record_provider(getattr(fe.agent, "provider", None) or default_provider_name)

        # Base dir for eager sub-workflow resolution (relative `workflow:`
        # paths are resolved against the parent workflow file's directory).
        subworkflow_base_dir = (
            Path(self.workflow_path).resolve().parent if self.workflow_path else Path.cwd()
        )
        subworkflow_visited: frozenset[Path | tuple[str, str]] = (
            frozenset({Path(self.workflow_path).resolve()}) if self.workflow_path else frozenset()
        )
        composed_preview: dict[tuple[str, str], dict[str, Any] | None] | None = None
        if (
            self._oci_files is not None
            and self._oci_files.source.composition is not None
            and self.workflow_path is not None
        ):
            composed_preview = {}
            subworkflow_visited = frozenset(
                {
                    (
                        self._oci_files.source.identity.pinned_ref,
                        self._oci_files.owner(self.workflow_path),
                    )
                }
            )

        agents_list: list[dict[str, Any]] = []
        for a in self.config.agents:
            entry: dict[str, Any] = {
                "name": a.name,
                "type": a.type or "agent",
                "model": getattr(a, "model", None),
                # Provider that this agent will actually use at runtime
                # — populated for every agent (including non-LLM types
                # for consistency; consumers can filter on `type`).
                "provider_name": _provider_for(a.name),
                "reasoning_effort": (
                    a.reasoning.effort
                    if isinstance(a, AgentDef) and a.reasoning is not None
                    else default_effort
                ),
                "context_tier": (
                    a.context_tier
                    if isinstance(a, AgentDef) and a.context_tier is not None
                    else default_tier
                ),
            }
            if isinstance(a, WorkflowStepDef):
                # Eagerly resolve the sub-workflow's topology so the
                # dashboard can render it (and let the user expand it)
                # before the engine ever reaches this step. Best-effort:
                # `None` on any failure, in which case the dashboard falls
                # back to its existing "not started yet" behavior.
                entry["subworkflow"] = await self._build_static_subworkflow_topology(
                    a.workflow,
                    a.name,
                    subworkflow_base_dir,
                    self._subworkflow_depth,
                    subworkflow_visited,
                    oci_owner=self.workflow_path if self._oci_files is not None else None,
                    oci_files=self._oci_files,
                    composed_preview=composed_preview,
                )
            agents_list.append(entry)

        return {
            "name": self.config.workflow.name,
            "version": self._conductor_version(),
            "entry_point": self.config.workflow.entry_point,
            "agents": agents_list,
            "parallel_groups": [
                {
                    "name": p.name,
                    "agents": p.agents,
                }
                for p in self.config.parallel
            ],
            "for_each_groups": [
                {
                    "name": f.name,
                    "source": f.source,
                }
                for f in self.config.for_each
            ],
            "providers": providers_block,
            "routes": [
                {
                    "from": a.name,
                    "to": r.to,
                    "when": r.when,
                }
                for a in self.config.agents
                for r in getattr(a, "routes", [])
            ]
            + [
                {
                    "from": a.name,
                    "to": o.route,
                    "when": f"selection == '{o.value}'",
                }
                for a in self.config.agents
                if isinstance(a, HumanGateStepDef)
                for o in a.options
            ]
            + [
                {
                    "from": p.name,
                    "to": r.to,
                    "when": r.when,
                }
                for p in self.config.parallel
                for r in p.routes
            ]
            + [
                {
                    "from": f.name,
                    "to": r.to,
                    "when": r.when,
                }
                for f in self.config.for_each
                for r in f.routes
            ]
            + _failure_route_edges(self.config),
            **self._yaml_source_field(),
            "metadata": self.config.workflow.metadata,
            # The values this run was launched with. Recorded so a reader
            # coming to the log later can tell *which* run this was -- two
            # runs of the same workflow are otherwise indistinguishable
            # apart from their ids. No new exposure: the rendered prompts
            # already in this log interpolate these same values.
            "inputs": dict(self.context.workflow_inputs),
            "system": self._system_metadata,
            "run_id": self._run_id,
            "log_file": self._log_file,
            **(
                {
                    "generation": self.context.generation,
                    "max_generations": self.config.workflow.limits.max_generations,
                    "continuation_enabled": True,
                }
                if self._continuation_enabled
                else {}
            ),
        }

    def suppress_workflow_started_emit(self) -> None:
        """Tell :meth:`_execute_loop` to skip its ``workflow_started`` emit.

        Used by ``resume_workflow_async`` after it has manually prepended
        a topology-aware ``workflow_started`` event to the dashboard's
        history. Without this suppression the engine would emit a second
        root ``workflow_started`` once it resumed, double-incrementing
        the frontend's ``wfDepth`` and routing the resumed run's events
        into a phantom child workflow context.
        """
        self._suppress_workflow_started_emit = True

    def clear_web_dashboard(self) -> None:
        """Detach the web dashboard from the engine and its dialog handler.

        Used by the CLI resume / run paths when ``dashboard.start()`` fails
        after the engine has already captured the dashboard reference at
        construction time. Without this, downstream code (human gates,
        dialog handlers) would block forever waiting on a WebSocket
        connection that will never arrive.
        """
        self._web_dashboard = None
        self._dialog_handler.web_dashboard = None

    def submit_guidance(self, text: str) -> int:
        """Queue mid-run guidance text (issue #400).

        The sink handed to :meth:`WebDashboard.set_guidance_sink` — called
        from ``POST /api/guidance``. ``resume --guidance`` does not go
        through this method: it calls :meth:`add_user_guidance` directly for
        each flag, applying immediately rather than queuing (see that
        method's docstring). Does not itself apply the guidance to
        ``self.context``: it only wakes whichever consumer is waiting
        (``_drain_pending_guidance`` at the next loop-top boundary, or the
        guidance wait-arm inside a live :meth:`_handle_web_pause`).

        Args:
            text: The guidance text to queue.

        Returns:
            The number of guidance entries now pending (including this one).
        """
        return self._guidance.submit(text)

    def add_user_guidance(self, text: str, *, source: str) -> None:
        """Apply guidance to the run's context and emit ``guidance_applied``.

        The single entry point for every guidance source — the TTY Esc/
        Ctrl+G interrupt flow, a dashboard/``conductor guide`` submission
        drained at the next step boundary or while an agent is paused, and
        ``resume --guidance`` — so the dashboard and JSONL log see guidance
        applied through the interrupt path too, not just the new channel.

        Args:
            text: The guidance text to add to ``self.context.user_guidance``.
            source: Where the guidance came from (``"interrupt"``,
                ``"dashboard"``, or ``"cli"``), carried on the emitted event
                for observability.
        """
        self.context.add_guidance(text)
        self._emit(
            "guidance_applied",
            {
                "text": text,
                "source": source,
                "agent_name": self._current_agent_name,
            },
        )

    def _drain_pending_guidance(self) -> None:
        """Apply any guidance queued via :meth:`submit_guidance` (root only).

        Called at the top of ``_execute_loop``'s ``while True``, right after
        ``_maybe_save_periodic_checkpoint`` — the one choke point every step
        type passes through, so guidance reaches the next agent, parallel
        group, for-each group, script, set, or wait step alike.

        Root-only (mirrors ``_periodic_checkpoints_active``): draining at
        every sub-workflow depth would let concurrent for-each sub-workflows
        race for the same queued sentence. A sub-workflow paused mid-agent
        still receives guidance via the shared channel's wait-arm in
        ``_handle_web_pause``, which is active at every depth.
        """
        if self._subworkflow_depth != 0:
            return
        for text in self._guidance.drain():
            self.add_user_guidance(text, source="dashboard")

    def _make_event_callback(self, agent_name: str) -> Any:
        """Create an event callback for an agent that forwards to the emitter.

        Returns None when no emitter is configured, so the callback plumbing
        is entirely skipped in non-dashboard mode.

        Args:
            agent_name: The agent name to inject into forwarded events.

        Returns:
            An EventCallback function, or None if no emitter is configured.
        """
        if self._event_emitter is None:
            return None

        def _callback(event_type: str, data: dict[str, Any]) -> None:
            if self._execution_session.sealed:
                return
            data_with_agent = {"agent_name": agent_name, **data}
            self._emit(event_type, data_with_agent)

        return _callback

    async def _get_executor_for_agent(
        self, agent: AgentDef, realm: AgentRealm | None = None
    ) -> AgentExecutor:
        """Get the appropriate executor for an agent.

        Remote realms use static registry configuration without constructing
        a host provider. Local registry agents still obtain their provider;
        unmanaged local single-provider mode returns the shared executor.
        Managed local calls receive a fresh executor over their frozen selection.

        Args:
            agent: The agent definition.
            realm: Fixed placement, including the prepared local binding when managed.

        Returns:
            AgentExecutor configured for the agent's provider.

        Raises:
            ExecutionError: If no provider or registry is configured.
        """
        if (
            realm is None
            and self._registry is None
            and self.executor is not None
            and self._oci_files is None
        ):
            # Single provider mode (backward compatibility)
            return self.executor
        if realm is None and self._registry is None and self._single_provider is None:
            raise ExecutionError(
                "No provider configured for workflow execution",
                suggestion="Provide either a provider or registry to WorkflowEngine",
            )

        remote_kwargs: dict[str, Any] = {}
        if realm is not None and realm.binding is None:
            runtime = (
                self._registry.runtime
                if self._registry is not None
                else self.config.workflow.runtime
            )
            remote_kwargs = {
                "remote_provider_type": self._provider_name_for(agent),
                "remote_runtime": runtime,
                "remote_mcp_servers": (
                    self._registry.mcp_servers
                    if self._registry is not None
                    else self.config.workflow.runtime.mcp_servers
                ),
            }
            provider = None
        else:
            if self._registry is None:
                provider = self._single_provider
            elif realm is not None and realm.binding is not None:
                provider = await self._registry.get_provider(
                    agent, managed_workspace=realm.binding.runtime_context
                )
            else:
                provider = await self._registry.get_provider(agent)
            if realm is not None and realm.binding is not None and provider is not None:
                self._execution_session.register_provider(provider, self._registry)
        return AgentExecutor(
            provider,
            workflow_tools=self.config.tools,
            instructions_preamble=self._instructions_preamble,
            workflow_skills=self._workflow_skills,
            workflow_dir=self._workflow_dir,
            skill_injection=self.config.workflow.runtime.skill_injection,
            skill_discovery=self.config.workflow.runtime.skill_discovery,
            workflow_plugins=self._workflow_plugins,
            plugin_marketplaces=self._plugin_marketplaces,
            declared_plugin_sources=self._declared_plugin_sources,
            managed_binding=realm.binding if realm is not None else None,
            managed_dependencies=realm.dependencies if realm is not None else None,
            oci_renderer=self.renderer if self._oci_files is not None else None,
            oci_files=self._oci_files,
            oci_owner=self._oci_files.owner(self.workflow_path)
            if self._oci_files is not None and self.workflow_path is not None
            else None,
            unavailable_oci_marketplaces=self._oci_marketplace_names
            if self._oci_files is None
            else frozenset(),
            oci_work_root=self._oci_live_root() if self._oci_files is not None else None,
            oci_fresh_docker_skills=(
                self._oci_files is not None
                and realm is not None
                and realm.name == "docker"
                and not self._execution_session.oci_concurrent_work
                and "docker" not in (self._execution_session._resume_identities or {})
                and "docker" not in self._execution_session.executed_backends()
            ),
            **remote_kwargs,
        )

    def _realm_credentials_for(self, provider_type: str) -> Mapping[str, Any] | None:
        """Resolve credentials using the registry settings that configure this provider."""
        settings = (
            self._registry.provider_settings_for(provider_type)
            if self._registry is not None
            else self.config.workflow.runtime.provider
        )
        return resolve_realm_credentials(provider_type, settings)

    def _agent_realm(self, name: str, *, for_each_group: str | None = None) -> AgentRealm | None:
        """Resolve placement once, retaining the identity for every follow-up."""
        key = executable_step_identity(name, for_each_group=for_each_group)
        profile = self._execution_resolver.manifest.profiles[key]
        if profile.backend == "local":
            binding = self._local_workspace_binding()
            if binding is None:
                return None
            if self.workflow_path is None or self._execution_session.agent_dependencies is None:
                raise ConfigurationError(
                    "Managed agents require a run-local frozen dependency view."
                )
            if self._oci_files is not None:
                workflow = (
                    PurePosixPath(self._oci_files.workspace_prefix)
                    / self._oci_files.owner(self.workflow_path).removeprefix("tree/")
                ).as_posix()
            else:
                mapper = self._local_workspace_mapper(binding)
                namespace = Path(mapper(None)).relative_to(binding.work_root).as_posix()
                workflow = f"{namespace}/{self.workflow_path.name}"
            selected = [
                item
                for item in self._execution_session.agent_dependencies
                if (item.workflow, item.step, item.for_each_group)
                == (workflow, name, for_each_group)
            ]
            if len(selected) != 1:
                raise ConfigurationError("Managed agent has no unique frozen workflow selection.")
            return AgentRealm(
                backend=self._execution_session.backends["local"],
                lease=self._execution_session.lease_for_backend("local"),
                execution=self._execution_resolver.execution_spec_for_step(
                    name, for_each_group=for_each_group
                ),
                env_overlay={},
                credential_resolver=self._realm_credentials_for,
                image=None,
                name="local",
                on_dispatch=lambda: self._execution_session.record_backend_execution(
                    "local", step=key
                ),
                binding=binding,
                dependencies=selected[0],
            )
        backend = self._execution_resolver.backend_for_step(name, for_each_group=for_each_group)
        if not backend.capabilities().agent:
            raise ConfigurationError(
                f"Execution backend '{profile.backend}' does not support agent steps.",
                suggestion="Use an agent-capable execution profile.",
            )
        execution = self._execution_resolver.execution_spec_for_step(
            name, for_each_group=for_each_group
        )
        image = execution.image if execution is not None else None
        if image is None and profile.backend == "docker":
            docker = self._execution_session.environment.document.profiles[profile.profile].docker
            image = docker.runner_image if docker is not None else None
        return AgentRealm(
            backend=backend,
            lease=self._execution_session.lease_for_backend(profile.backend),
            execution=execution,
            env_overlay=self._execution_resolver.secret_env_for_step(
                name, for_each_group=for_each_group
            ),
            credential_resolver=self._realm_credentials_for,
            image=image,
            name=profile.backend,
            on_dispatch=(
                lambda: self._execution_session.record_backend_execution(profile.backend, step=key)
            )
            if backend.capabilities().retained_workspace
            else None,
        )

    async def _execute_script(
        self,
        agent: ScriptStepDef,
        context: dict[str, Any],
        *,
        for_each_group: str | None = None,
    ) -> ScriptOutput:
        """Execute a script step with workflow-level timeout enforcement.

        Args:
            agent: Script agent definition.
            context: Workflow context for template rendering.

        Returns:
            ScriptOutput with stdout, stderr, exit_code, and stdin_bytes.

        Raises:
            ExecutionError: If script fails or times out.
        """
        backend = self._execution_resolver.backend_for_step(
            agent.name,
            for_each_group=for_each_group,
        )
        lease = self._execution_session.lease_for_backend(
            self._execution_resolver.manifest.profiles[
                executable_step_identity(agent.name, for_each_group=for_each_group)
            ].backend
        )
        secret_env = self._execution_resolver.secret_env_for_step(
            agent.name,
            for_each_group=for_each_group,
        )
        collision = set(agent.env).intersection(secret_env)
        if collision:
            names = ", ".join(sorted(collision))
            raise ConfigurationError(
                f"Script step '{agent.name}' declares environment variable(s) {names} "
                "in both 'env' and secret delivery.",
                suggestion="Remove the duplicate from the step's 'env' mapping or choose a "
                "different secret delivery name.",
            )
        backend_name = self._execution_resolver.manifest.profiles[
            executable_step_identity(agent.name, for_each_group=for_each_group)
        ].backend
        binding = (
            backend.local_workspace_binding(lease)
            if isinstance(backend, LocalRunnerBackend) and lease is not None
            else None
        )
        raw_cwd = self._selected_working_dir(agent.working_dir)
        mapper: Callable[[str | None], str] | None = None
        if backend_name == "docker":
            context = self._docker_invocation_context(context)
        if self._oci_files is not None:
            mapper = (
                self._oci_container_directory
                if backend_name == "docker"
                else partial(self._oci_directory, working_directory=True)
            )
        elif backend_name == "docker" and self._execution_session.run_bundle is not None:
            from conductor.execution.docker import _map_working_dir

            root = self._execution_session.run_bundle.root
            raw_cwd = "." if raw_cwd is None else raw_cwd
            mapper = partial(_map_working_dir, root=root)
        elif binding is not None:
            local_mapper = self._local_workspace_mapper(binding)
            context = self._local_invocation_context(context, local_mapper)
            mapper = partial(
                local_mapper.map_working_directory,
                from_template=raw_cwd is not None and is_jinja_template(raw_cwd),
            )
        if mapper is not None or backend_name == "local":
            if raw_cwd == "":
                raise ExecutionError("Script working_dir cannot be empty", agent_name=agent.name)
            if mapper is None:
                mapper = self._script_local_directory
            agent = agent.model_copy(update={"working_dir": raw_cwd})
        attempt_id = self._in_flight_attempts.get(agent.name)
        if attempt_id is None and (
            binding is not None or self._workspace_persistence() is not None
        ):
            attempt_id = self._mint_attempt(agent.name)
        return await self.limits.wait_for_with_timeout(
            self._execution_session.invoke(
                self.script_executor.execute(
                    agent,
                    context,
                    attempt_id=(
                        attempt_id
                        if binding is not None
                        or (self._workspace_persistence() is not None and backend_name != "local")
                        else None
                    ),
                    on_dispatch=(
                        lambda: self._execution_session.record_backend_execution(
                            backend_name,
                            step=executable_step_identity(
                                agent.name, for_each_group=for_each_group
                            ),
                        )
                    )
                    if binding is not None or backend.capabilities().retained_workspace
                    else None,
                    lease=lease,
                    backend=backend,
                    secret_env=secret_env,
                    working_directory_mapper=mapper,
                    execution=self._execution_resolver.execution_spec_for_step(
                        agent.name,
                        for_each_group=for_each_group,
                    ),
                    inherit_control_environment=self._execution_resolver.inherit_env_for_step(
                        agent.name,
                        for_each_group=for_each_group,
                    ),
                )
            ),
            operation_name=f"script '{agent.name}'",
        )

    async def _execute_wait(self, agent: WaitStepDef, context: dict[str, Any]) -> WaitOutput:
        """Execute a wait step with workflow-level timeout enforcement.

        The wait races ``asyncio.sleep`` against the engine's
        ``interrupt_event`` so Esc / Ctrl+G cancels an in-flight wait
        immediately. The outer ``wait_for_with_timeout`` ensures the
        workflow-level ``limits.timeout_seconds`` still fires if it
        would expire before the wait completes.

        Args:
            agent: Wait agent definition.
            context: Workflow context for template rendering.

        Returns:
            :class:`WaitOutput` with elapsed seconds and interrupt flag.

        Raises:
            ValidationError: If the rendered duration is invalid.
            ConductorTimeoutError: If the workflow timeout fires while
                the wait is in progress.
        """
        return await self.limits.wait_for_with_timeout(
            self.wait_executor.execute(agent, context, interrupt_event=self._interrupt_event),
            operation_name=f"wait '{agent.name}'",
        )

    async def _run_set_step(self, agent: SetStepDef, agent_context: dict[str, Any]) -> SetOutput:
        """Execute a set step end-to-end with full event + validation parity.

        Shared between the main dispatch loop, parallel groups, and
        for-each so that:

        - Every set step emits ``set_started`` before execution.
        - Every set step emits ``set_completed`` on success or ``set_failed``
          on any exception (template, coercion, schema-on-scalar, or
          ``validate_output``).
        - ``output:`` schema validation runs in all three positions, not just
          the linear main loop. The single-value scalar-with-schema case
          raises a friendly ``ValidationError`` pointing the user to
          ``values:`` instead.

        Callers are responsible for storing the returned value into context,
        recording iteration, evaluating routes (main loop), and emitting any
        envelope events (``parallel_agent_completed`` /
        ``for_each_item_completed``).
        """
        iteration = self.limits.get_agent_execution_count(agent.name) + 1
        self._emit(
            "set_started",
            {"agent_name": agent.name, "iteration": iteration},
        )

        start = _time.time()
        try:
            set_output = self.set_executor.execute(agent, agent_context)
        except Exception as exc:
            elapsed = _time.time() - start
            self._emit(
                "set_failed",
                {
                    "agent_name": agent.name,
                    "elapsed": elapsed,
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                },
            )
            raise
        elapsed = _time.time() - start

        # Output schema validation runs even inside parallel/for-each so
        # `output:` is a real contract regardless of where the step lives.
        # Only meaningful for dict-shaped outputs — single ``value:`` with a
        # scalar result raises an explicit error instead of silently passing.
        if agent.output is not None:
            try:
                if not isinstance(set_output.value, dict):
                    raise ValidationError(
                        f"Set step '{agent.name}' declares an output schema "
                        f"but its rendered value is a "
                        f"{type(set_output.value).__name__}, not a dict",
                        suggestion=(
                            "Use 'values:' (multi-binding) to produce a dict, "
                            "or drop the 'output:' schema for a scalar/list value."
                        ),
                    )
                validate_output(set_output.value, agent.output)
            except ValidationError as schema_exc:
                self._emit(
                    "set_failed",
                    {
                        "agent_name": agent.name,
                        "elapsed": elapsed,
                        "error_type": type(schema_exc).__name__,
                        "message": str(schema_exc),
                    },
                )
                raise

        self._emit(
            "set_completed",
            {
                "agent_name": agent.name,
                "elapsed": elapsed,
                "output_type": set_output.output_type,
                "output_keys": (
                    sorted(set_output.value.keys()) if isinstance(set_output.value, dict) else []
                ),
                "value_repr": render_set_value_repr(set_output.value),
            },
        )
        return set_output

    def _decision_steps(self) -> list[DecisionStepDef]:
        """Every decision step in this workflow, including for-each inline steps."""
        steps = [step for step in self.config.agents if isinstance(step, DecisionStepDef)]
        steps.extend(
            group.agent
            for group in self.config.for_each
            if isinstance(group.agent, DecisionStepDef)
        )
        return steps

    def _decision_root_provider_name(self) -> ProviderName:
        """The effective root provider type, inherited by sub-workflows via the registry."""
        if self._registry is not None:
            return self._registry.default_provider_type
        return self.config.workflow.runtime.provider.name

    def _decision_eligibility_error(self) -> str | None:
        """Explain why this engine cannot run decision steps, without I/O.

        Decision steps always run on the effective root provider (CLI
        overrides and the root runtime inherited by sub-workflows included),
        which must be Copilot without custom BYOK routing.
        """
        steps = self._decision_steps()
        if not steps:
            return None
        names = ", ".join(sorted({step.name for step in steps}))
        if self._registry is None:
            provider = self._single_provider
            if not isinstance(provider, DecisionProvider):
                return (
                    f"Decision step(s) {names} require the workflow's root provider to be "
                    f"Copilot, but the configured provider "
                    f"({type(provider).__name__ if provider is not None else 'none'}) "
                    "cannot run decision models"
                )
            return provider.decision_refusal()
        root = self._decision_root_provider_name()
        if root != "copilot":
            return (
                f"Decision step(s) {names} require the workflow's root provider to be "
                f"Copilot, but it is '{root}'. Set runtime.provider: copilot on the root "
                "workflow (agents can still override 'provider:')"
            )
        settings = self._registry.provider_settings_for(root)
        if settings is not None and settings.has_custom_routing():
            return (
                f"Decision step(s) {names} cannot run with custom BYOK routing on the root "
                "Copilot provider: the sessionless decisions API cannot use the configured "
                "endpoint"
            )
        return None

    def _enforce_decision_eligibility(self) -> None:
        """Refuse decision steps the effective root provider cannot run.

        ``conductor run`` and ``resume`` never call the static validator, so
        the rule is enforced here before dispatch as well.

        Raises:
            ConfigurationError: If a decision step cannot run in this workflow.
        """
        error = self._decision_eligibility_error()
        if error is not None:
            raise ConfigurationError(
                error,
                suggestion="Use a Copilot root provider without custom routing, or replace "
                "the decision step with an agent step",
            )

    def _enforce_apple_policy(self) -> None:
        """Check the same root defaults as the shared registry, including in children."""
        runtime = self._provider_runtime
        if self._subworkflow_depth == 0 and self._registry is not None:
            default = getattr(self._registry, "default_provider_type", runtime.provider.name)
            if default != self.config.workflow.runtime.provider.name:
                raise ConfigurationError(
                    "The root workflow's provider does not match the provider registry."
                )
        self._apple_tools_enabled = apple_policy.check_workflow(self.config, runtime)
        if self._single_provider is None or self._registry is not None:
            return
        from conductor.providers.apple import AppleProvider
        from conductor.providers.resolution import iter_provider_backed_agents

        for agent in iter_provider_backed_agents(self.config):
            selected = self._provider_name_for(agent)
            if (selected == "apple") != isinstance(self._single_provider, AppleProvider):
                raise ConfigurationError(
                    f"Agent '{agent.name}' selects '{selected}', which does not match the "
                    "injected provider. Use ProviderRegistry for mixed workflows."
                )
            if isinstance(self._single_provider, AppleProvider) and agent.tools != []:
                self._single_provider.check_mcp_servers(runtime.mcp_servers)

    async def _acquire_decision_provider(self) -> DecisionProvider:
        """Resolve the root provider instance that answers decision steps."""
        if self._registry is not None:
            provider: Any = await self._registry.get_root_provider()
        else:
            provider = self._single_provider
        if not isinstance(provider, DecisionProvider):
            raise ConfigurationError(
                "Decision steps require the workflow's root provider to be Copilot"
            )
        return provider

    async def _run_decision_step(
        self, step: DecisionStepDef, agent_context: dict[str, Any], *, usage_label: str
    ) -> _DecisionRun:
        """Render, ask and account for one decision step.

        Shared by the main loop, parallel groups and for-each items. Template
        and eligibility errors raise; provider acquisition and every
        operational failure become a routable ``ok: false`` output. Reported
        usage (including a refused response) is recorded exactly once under
        ``usage_label`` with no provider pricing hook, so only workflow
        ``cost.pricing`` (or the static table) prices decision models. No
        usage is recorded when the backend reports none.

        Raises:
            TemplateError: A decision template failed to render.
            ExecutionError: A rendered value has an invalid shape.
            ConfigurationError: The root provider cannot run decisions.
        """
        start = _time.time()
        prepared = self.decision_executor.prepare(step, agent_context)
        self._enforce_decision_eligibility()
        try:
            async with asyncio.timeout(_DECISION_PROVIDER_ACQUIRE_TIMEOUT_SECONDS) as bound:
                provider = await self._acquire_decision_provider()
        except ConfigurationError:
            raise
        except TimeoutError as exc:
            # Workflow deadlines and cancellation reach this frame as
            # CancelledError; a TimeoutError is this bound or provider startup.
            detail = (
                "The Copilot provider could not be created within "
                f"{_DECISION_PROVIDER_ACQUIRE_TIMEOUT_SECONDS:g}s."
                if bound.expired()
                else f"The Copilot provider could not be created: {exc or 'timed out'}"
            )
            outcome = decision_failure(prepared, DECISION_ERROR_UNAVAILABLE, detail)
        except Exception as exc:  # noqa: BLE001 - acquisition failure is routable
            outcome = decision_failure(
                prepared,
                DECISION_ERROR_UNAVAILABLE,
                f"The Copilot provider could not be created: {exc}",
            )
        else:
            outcome = await provider.ask_decisions(prepared)
        elapsed = _time.time() - start
        cost_usd: float | None = None
        billing_mode: BillingMode | None = None
        if outcome.usage is not None:
            usage = self.usage_tracker.record(
                usage_label, outcome.to_agent_output(), elapsed, PricingSource()
            )
            cost_usd = usage.cost_usd
            billing_mode = usage.billing_mode
        if not outcome.ok:
            diagnostic = outcome.error
            if (redactor := redaction.current()) is not None:
                diagnostic = redactor.scrub(diagnostic)
            logger.info("%s", diagnostic)
        return _DecisionRun(
            output=outcome.to_output(),
            outcome=outcome,
            elapsed=elapsed,
            cost_usd=cost_usd,
            billing_mode=billing_mode,
        )

    async def _run_mcp_step(
        self,
        agent: MCPStepDef,
        agent_context: dict[str, Any],
        *,
        event_fields: Mapping[str, Any] | None = None,
        allow_interrupt: bool = False,
        for_each_group: str | None = None,
    ) -> dict[str, Any]:
        """Execute an mcp step end-to-end with events and output validation.

        Shared between the main dispatch loop (``event_fields=None``) and
        parallel / for-each groups (``event_fields`` carries ``group_name`` /
        ``item_key`` so per-item events can be told apart).

        Lifecycle is strict: the timer starts, ``mcp_started`` is emitted,
        then ONE ``try`` block covers the runtime checks, the slot-locked
        connect + tool existence check + invoke, and the ``output:`` schema
        validation. Failures split into three arms:

        - Authored, value-free errors (unknown server, non-stdio transport,
          disallowed/missing tool, the cwd check, a per-call timeout) emit
          ``mcp_failed`` carrying their authored message and propagate
          verbatim.
        - ``_McpStepInterrupted`` (only reachable when ``allow_interrupt``)
          is control flow, not a failure: no ``mcp_failed``, and the
          main-loop caller routes into the dashboard/CLI pause flow.
        - Every other exception is REDACTED: raw exception text can carry
          argument or result values, so events and the raised
          ``ExecutionError`` carry only a generic message pointing at the
          private per-run diagnostic file (:meth:`_write_mcp_diagnostic`),
          the one place the full traceback lands. This arm is deliberately
          ``BaseException``: a value-bearing ``SystemExit`` from SDK /
          mcp_auth / connect / renderer code would otherwise bypass the
          handler and publish the value via ``str(e)`` in
          ``workflow_failed``.

        The runtime checks mirror the static validator because
        ``conductor run`` never calls it: the server must be declared in
        ``runtime.mcp_servers``, be stdio, and allow the tool — plus the
        tool must actually exist on the connected server, which only a live
        connection can prove. The whole call runs under the per-server slot
        lock, serializing concurrent executions against one server process.

        Args:
            agent: The mcp step definition.
            agent_context: Render context for ``arguments``.
            event_fields: Extra fields merged into every ``mcp_*`` payload
                (group membership / item identity).
            allow_interrupt: Watch ``self._interrupt_event`` during the
                slot/connect/call waits and raise ``_McpStepInterrupted``
                when it fires. Only the main loop passes True — group
                members mirror LLM group members, which never receive the
                interrupt signal mid-call either.

        Callers are responsible for storing the returned envelope in context,
        recording iteration, and evaluating routes.
        """
        # Guaranteed by AgentDef.validate_agent_type (config/schema.py) for
        # type == "mcp": both fields are required and non-empty.
        assert agent.server is not None
        assert agent.tool is not None
        server = agent.server
        tool = agent.tool
        extra = dict(event_fields or {})
        key = executable_step_identity(agent.name, for_each_group=for_each_group)
        backend_name = self._execution_resolver.manifest.profiles[key].backend
        if backend_name not in {"docker", "local"}:
            raise ExecutionError("Resolved backend does not support direct stdio MCP")
        docker = backend_name == "docker"
        if docker:
            agent_context = self._docker_invocation_context(agent_context)

        iteration = self.limits.get_agent_execution_count(agent.name) + 1
        start = _time.time()
        self._emit(
            "mcp_started",
            {
                "agent_name": agent.name,
                "iteration": iteration,
                "server": server,
                "tool": tool,
                "argument_keys": sorted((agent.arguments or {}).keys()),
                **extra,
            },
        )

        try:
            # Runtime half of the static validator checks (conductor run
            # never calls the validator). Unknown server short-circuits so
            # the allowlist/transport checks don't cascade.
            mcp_servers = self.config.workflow.runtime.mcp_servers
            if server not in mcp_servers:
                available = ", ".join(sorted(mcp_servers)) or "(none)"
                raise _McpStepRuntimeCheckError(
                    f"MCP step '{agent.name}' references unknown server "
                    f"'{server}'. Available servers: {available}",
                    agent_name=agent.name,
                )
            server_def = mcp_servers[server]
            if server_def.type != "stdio":
                raise _McpStepRuntimeCheckError(
                    f"MCP step '{agent.name}': server '{server}' has type "
                    f"'{server_def.type}'; type: mcp supports stdio servers only "
                    f"(http/sse support is not implemented yet)",
                    agent_name=agent.name,
                )
            # Wildcard rule mirrors the static validator exactly
            # (config/validator.py::_validate_mcp_steps): a ``"*"`` MEMBER
            # means unrestricted, so a mixed list like ["*", "health"] is
            # accepted here precisely when validate accepts it.
            if "*" not in server_def.tools and tool not in server_def.tools:
                raise _McpStepRuntimeCheckError(
                    f"MCP step '{agent.name}': tool '{tool}' is not enabled on "
                    f"server '{server}' (enabled tools: {server_def.tools})",
                    agent_name=agent.name,
                )

            # Per-step working_dir is forbidden by the schema for direct MCP.
            raw_cwd = self._selected_working_dir()
            binding = None if docker else self._local_workspace_binding()
            if self._oci_files is not None:
                rendered_cwd = (
                    self.renderer.render(raw_cwd, agent_context) if raw_cwd is not None else None
                )
                resolved_cwd = (
                    self._oci_container_directory(rendered_cwd)
                    if docker
                    else self._oci_directory(rendered_cwd, working_directory=True)
                )
            elif docker:
                resolved_cwd = (
                    self.renderer.render(raw_cwd, agent_context) if raw_cwd is not None else None
                )
            elif binding is not None:
                local_mapper = self._local_workspace_mapper(binding)
                agent_context = self._local_invocation_context(agent_context, local_mapper)
                rendered_cwd = (
                    self.renderer.render(raw_cwd, agent_context) if raw_cwd is not None else None
                )
                resolved_cwd = local_mapper.map_working_directory(
                    rendered_cwd, from_template=raw_cwd is not None and is_jinja_template(raw_cwd)
                )
            else:
                rendered_cwd = (
                    self.renderer.render(raw_cwd, agent_context) if raw_cwd is not None else None
                )
                if rendered_cwd is not None and not rendered_cwd.strip():
                    raise _McpStepRedactedCheckError(
                        f"MCP step '{agent.name}': runtime working_dir rendered to an empty string",
                        agent_name=agent.name,
                    )
                resolved_cwd = self._ordinary_local_directory(rendered_cwd, expand_user=True)
                if not Path(resolved_cwd).is_dir():
                    # Redacted on purpose: resolved_cwd and raw_cwd are
                    # Jinja-rendered from the execution context and can carry
                    # values (e.g. "{{ item.secret_path }}"). They land only
                    # in the private diagnostic file; the propagated message
                    # names the failure, nothing else.
                    diag = self._write_mcp_diagnostic(
                        agent_name=agent.name,
                        server=server,
                        tool=tool,
                        detail=(
                            f"runtime working_dir does not exist or is not a directory: "
                            f"resolved={resolved_cwd!r} rendered_from={raw_cwd!r}"
                        ),
                    )
                    raise _McpStepRedactedCheckError(
                        f"MCP step '{agent.name}': runtime working_dir does not exist "
                        f"or is not a directory{self._diagnostic_suffix(diag)}",
                        agent_name=agent.name,
                    )

            async def _invoke_under_slot() -> dict[str, Any]:
                async with await self._mcp_step_slot(server):
                    if binding is not None:
                        self._mark_local_workspace_dispatch(agent.name)
                    manager = (
                        await self._get_mcp_step_manager(server, resolved_cwd, step_key=key)
                        if docker
                        else await self._get_mcp_step_manager(server, resolved_cwd)
                    )
                    # The static validator cannot check this: the tool must
                    # actually exist on the connected server.
                    server_tools = {
                        t.get("original_name") or t.get("name", "")
                        for t in manager.get_server_tools(server)
                    }
                    if tool not in server_tools:
                        raise _McpStepRuntimeCheckError(
                            f"MCP step '{agent.name}': tool '{tool}' does not exist "
                            f"on server '{server}'",
                            agent_name=agent.name,
                        )
                    if binding is not None:
                        self._mark_local_workspace_dispatch()
                    from conductor.executor.mcp_step import _McpToolTransportFailure

                    try:
                        return await self._execution_session.invoke(
                            self.mcp_step_executor.execute(agent, agent_context, manager),
                            mcp=docker,
                        )
                    except _McpToolTransportFailure:
                        if docker:
                            for pool_key, pooled in tuple(self._mcp_step_managers.items()):
                                if isinstance(pooled, McpStepEntry) and pooled.manager is manager:
                                    self._mcp_step_managers.pop(pool_key)
                                    try:
                                        await pooled.aclose()
                                    except Exception:
                                        logger.warning(
                                            "Docker MCP invalidation cleanup unconfirmed"
                                        )
                        raise

            if allow_interrupt and self._interrupt_event is not None:
                envelope = await self._invoke_mcp_interruptible(agent, _invoke_under_slot())
            else:
                envelope = await _invoke_under_slot()

            # `output:` schema validation runs here so the contract holds in
            # the main loop, parallel groups, and for-each alike (mirrors the
            # set-step path).
            if agent.output is not None:
                validate_output(envelope, agent.output)
        except (
            _McpStepRuntimeCheckError,
            _McpStepRedactedCheckError,
            McpStepTimeoutError,
        ) as exc:
            # Authored, value-free errors: the message is safe to surface as
            # the event payload AND to propagate verbatim (the timeout keeps
            # its duration, the name checks keep their literal config names).
            elapsed = _time.time() - start
            self._emit(
                "mcp_failed",
                {
                    "agent_name": agent.name,
                    "elapsed": elapsed,
                    "server": server,
                    "tool": tool,
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                    **extra,
                },
            )
            raise
        except _McpStepInterrupted:
            # Control flow, not a failure: no mcp_failed. The main-loop
            # caller routes into the pause flow.
            raise
        except (asyncio.CancelledError, GeneratorExit):
            # Cancellation is not a step failure: re-raise untouched with no
            # mcp_failed, preserving the engine's cancellation semantics.
            raise
        except BaseException as exc:
            elapsed = _time.time() - start
            diag = self._write_mcp_diagnostic(
                agent_name=agent.name, server=server, tool=tool, exc=exc, metadata_only=docker
            )
            self._emit(
                "mcp_failed",
                {
                    "agent_name": agent.name,
                    "elapsed": elapsed,
                    "server": server,
                    "tool": tool,
                    "error_type": type(exc).__name__,
                    "message": (
                        f"MCP step '{agent.name}' failed"
                        f"{self._diagnostic_suffix(diag, metadata_only=docker)}"
                    ),
                    **extra,
                },
            )
            # Re-raise a generic redacted error so workflow_failed and group
            # failure events stay value-free. The full exception (including
            # the connect-time cause chain) is in the diagnostic file.
            raise ExecutionError(
                f"MCP step '{agent.name}' failed"
                f"{self._diagnostic_suffix(diag, metadata_only=docker)}",
                agent_name=agent.name,
            ) from None
        elapsed = _time.time() - start

        content = envelope.get("content")
        # Truncation markers are trusted here because call_tool_structured
        # strips server-supplied fields of these names at ingestion — this
        # envelope came straight from the live call. The synthetic replay
        # path never republishes stored markers (see _synth_mcp_pair).
        truncated, spill_path = mcp_truncation_metadata(content)
        self._emit(
            "mcp_completed",
            {
                "agent_name": agent.name,
                "elapsed": elapsed,
                "server": server,
                "tool": tool,
                "is_error": envelope.get("is_error", False),
                "result_bytes": mcp_result_bytes(content, envelope.get("structured")),
                "truncated": truncated,
                "spill_path": spill_path,
                **extra,
            },
        )
        return envelope

    def _mcp_diagnostic_path(self) -> Path:
        """Return the per-run private diagnostic file for mcp step failures.

        Sits next to the run's JSONL event log (``<stem>.mcp-diagnostics.log``)
        when the CLI wired one — both ``run`` and ``resume`` always do — and
        otherwise falls back to the shared ``$TMPDIR/conductor`` directory
        keyed by run id. This file is the one place raw mcp step exception
        text lands: events, checkpoints, and raised errors carry redacted
        messages, and ``--log-file`` never sees them (it mirrors the console,
        it is not a Python logging sink).
        """
        log_file = self._run_context.log_file
        if log_file:
            path = Path(log_file)
            name = path.name
            events_suffix = ".events.jsonl"
            if name.endswith(events_suffix):
                name = name[: -len(events_suffix)]
            return path.with_name(f"{name}.mcp-diagnostics.log")
        run_id = self._run_id or f"pid-{os.getpid()}"
        return Path(tempfile.gettempdir()) / "conductor" / f"{run_id}.mcp-diagnostics.log"

    @staticmethod
    def _diagnostic_suffix(path: Path | None, *, metadata_only: bool = False) -> str:
        """Render the redacted-message pointer to the diagnostic file."""
        if path is None:
            suffix = "; diagnostic file could not be written (see stderr warning)"
            if metadata_only:
                suffix += "; Docker MCP stderr suppressed for secrets"
            return suffix
        if metadata_only:
            return f"; diagnostic metadata: {path}; Docker MCP stderr suppressed for secrets"
        return f"; full diagnostic: {path}"

    def _write_mcp_diagnostic(
        self,
        *,
        agent_name: str,
        server: str,
        tool: str,
        exc: BaseException | None = None,
        detail: str | None = None,
        metadata_only: bool = False,
    ) -> Path | None:
        """Append the full diagnostic for an mcp step failure to the private sink.

        Args:
            agent_name: The failed step.
            server: MCP server name (literal config).
            tool: MCP tool name (literal config).
            exc: The exception to dump with its full traceback (including the
                ``__cause__`` chain), mutually exclusive with ``detail``.
            detail: A precomposed detail string for failures that discarded
                rendered values before raising (e.g. the cwd existence check),
                mutually exclusive with ``exc``.

        Returns:
            The sink path so the redacted public message can point at it, or
            None when the write itself failed (best-effort — a diagnostics
            failure must never mask the step failure).
        """
        path = self._mcp_diagnostic_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            diagnostic = (
                f"=== {_time.strftime('%Y-%m-%d %H:%M:%S')} step={agent_name!r} "
                f"server={server!r} tool={tool!r} ===\n"
            )
            if metadata_only:
                from conductor.mcp.manager import McpTimeoutError

                diagnostic += f"category=mcp_failure exception_type={type(exc).__name__}"
                if isinstance(exc, McpTimeoutError):
                    diagnostic += f" timeout_ms={exc.timeout_ms}"
                diagnostic += "\n"
            elif exc is not None:
                diagnostic += "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            elif detail is not None:
                diagnostic += detail
            diagnostic += "\n"
            active_redactor = redaction.current()
            if active_redactor is not None:
                diagnostic = active_redactor.scrub(diagnostic)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(diagnostic)
        except OSError as write_exc:
            if metadata_only:
                logger.warning(
                    "Failed to write Docker MCP diagnostic metadata for '%s' (%s)",
                    agent_name,
                    type(write_exc).__name__,
                )
            else:
                logger.warning(
                    "Failed to write MCP step diagnostic for '%s': %s", agent_name, write_exc
                )
            return None
        return path

    async def _invoke_mcp_interruptible(
        self, agent: MCPStepDef, invocation: Coroutine[Any, Any, dict[str, Any]]
    ) -> dict[str, Any]:
        """Race an mcp slot/connect/call invocation against a user Stop.

        When the interrupt wins, the in-flight call is cancelled and drained
        (re-cancellation-proof, via the shared group-drain helper) and
        :class:`_McpStepInterrupted` is raised — the call is NEVER auto-
        replayed, because its external side effects are unknown (the
        documented at-least-once semantics cover the explicit Resume
        re-execution, not a transparent retry). The interrupt event itself
        stays SET for the caller's pause flow to consume. A call that already
        completed when the interrupt fires returns its result — the between-
        step interrupt check handles the pending Stop as usual.
        """
        assert self._interrupt_event is not None  # guarded by the caller
        call_task = asyncio.ensure_future(invocation)
        stop_task = asyncio.ensure_future(self._interrupt_event.wait())
        try:
            done, _pending = await asyncio.wait(
                {call_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
            )
        except BaseException:
            # The engine task itself was cancelled (Kill / teardown): cancel
            # both arms so neither leaks past this await.
            stop_task.cancel()
            await _cancel_and_drain_group_tasks([call_task])
            with contextlib.suppress(asyncio.CancelledError):
                await stop_task
            raise
        if call_task in done:
            stop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stop_task
            return call_task.result()
        await _cancel_and_drain_group_tasks([call_task])
        raise _McpStepInterrupted(agent.name)

    def _validate_script_output_schema(
        self,
        agent: ScriptStepDef,
        parsed_json: Any,
        json_parse_error: Exception | None,
        output_content: dict[str, Any],
    ) -> None:
        """Validate script stdout against the declared output schema (issue #118).

        Validation runs against the merged ``output_content`` dict (with the
        ``stdout``/``stderr``/``exit_code`` baseline plus parsed-JSON overlay)
        so shadowed built-ins are checked too. The wrapped error from
        ``validate_output`` is re-raised with script-oriented wording so the
        user sees the script name and the stdout-JSON contract instead of the
        LLM-flavored "Ensure agent returns ..." default.

        Args:
            agent: The script agent definition. ``agent.output`` must be a dict
                (callers check ``is not None``).
            parsed_json: Result of ``json.loads(stdout)``, or ``None`` if
                parsing failed.
            json_parse_error: The ``JSONDecodeError`` instance if parsing
                failed, else ``None``.
            output_content: The merged dict to validate.

        Raises:
            ValidationError: If stdout was not valid JSON, was a JSON
                array/scalar, or failed schema validation.
        """
        if json_parse_error is not None:
            raise ValidationError(
                f"Script '{agent.name}' declares an output schema but stdout "
                f"is not valid JSON: {json_parse_error}",
                suggestion=(
                    "When 'output:' is declared, the script must write a JSON "
                    "object to stdout. Write logs to stderr."
                ),
            )
        if not isinstance(parsed_json, dict):
            raise ValidationError(
                f"Script '{agent.name}' declares an output schema but stdout "
                f"is a JSON {type(parsed_json).__name__}, not an object",
                suggestion=(
                    'Emit a JSON object (e.g. {"field": value}) to stdout. '
                    "Arrays and scalars are not accepted."
                ),
            )
        assert agent.output is not None  # guaranteed by callers
        try:
            validate_output(output_content, agent.output)
        except ValidationError as schema_exc:
            raise ValidationError(
                f"Script '{agent.name}' stdout JSON failed schema validation: {schema_exc.args[0]}",
                suggestion=(
                    "Emit a JSON object to stdout with the declared fields "
                    "and types. Write logs to stderr."
                ),
            ) from schema_exc

    async def _execute_with_agent_timeout(
        self,
        agent: AgentDef,
        coro: Any,
    ) -> Any:
        """Wrap an agent execution coroutine with the agent's timeout_seconds.

        If the agent has ``timeout_seconds`` configured, a public timeout context
        distinguishes its expiry from cancellation of the root. The effective
        timeout is the minimum of the agent and workflow limits.

        When the remaining workflow timeout is stricter, the coroutine runs
        without the agent timeout wrapper so the existing workflow timeout
        path handles the error with correct attribution.

        On timeout, emits an ``agent_timeout`` event and raises ``AgentTimeoutError``.

        Args:
            agent: Agent definition with optional ``timeout_seconds``.
            coro: The coroutine to execute (typically ``executor.execute(...)``).

        Returns:
            Result of the coroutine.

        Raises:
            AgentTimeoutError: If the agent exceeds its timeout_seconds.
        """
        if agent.timeout_seconds is None:
            return await self._execution_session.invoke(coro)

        # If workflow remaining timeout is stricter, let it own the error
        remaining = self.limits.get_remaining_timeout()
        if remaining is not None and remaining <= agent.timeout_seconds:
            return await self._execution_session.invoke(coro)

        start = _time.monotonic()
        try:
            async with asyncio.timeout(agent.timeout_seconds) as local_timeout:
                return await self._execution_session.invoke(coro, nested_timeout=local_timeout)
        except TimeoutError as e:
            elapsed = _time.monotonic() - start
            self._emit(
                "agent_timeout",
                {
                    "agent_name": agent.name,
                    "elapsed": elapsed,
                    "timeout_seconds": agent.timeout_seconds,
                },
            )
            raise AgentTimeoutError(
                agent_name=agent.name,
                elapsed_seconds=elapsed,
                timeout_seconds=agent.timeout_seconds,
            ) from e

    def _build_subworkflow_inputs(
        self,
        agent: WorkflowStepDef,
        context: dict[str, Any],
    ) -> dict[str, Any]:
        """Build sub-workflow inputs from an agent's input_mapping or defaults.

        Renders each input_mapping expression against the provided context and
        attempts JSON parsing for type coercion (so ``"5"`` becomes ``int(5)``
        and ``"[1,2]"`` becomes a list). Falls back to the raw rendered string
        if JSON parsing fails. A single outer expression that yields a native bool
        or None keeps that value.

        When no input_mapping is defined, forwards the parent's workflow.input
        values as-is.

        Args:
            agent: Agent definition with optional ``input_mapping``.
            context: Template rendering context (agent outputs, workflow vars, loop vars).

        Returns:
            Dict of sub-workflow input values.
        """
        if agent.input_mapping is not None:
            renderer = TemplateRenderer()
            native_values: list[bool | None] = []

            def record(value: Any) -> Any:
                if value is None or isinstance(value, bool):
                    native_values.append(value)
                return value

            sub_inputs: dict[str, Any] = {}
            for key, template_expr in agent.input_mapping.items():
                native_values.clear()
                try:
                    rendered = renderer.render(template_expr, context, capture_output=record)
                except Exception as e:
                    raise ExecutionError(
                        f"Failed to render input_mapping key '{key}' for agent '{agent.name}': {e}",
                        suggestion=f"Check that the expression '{template_expr}' "
                        "references valid context variables.",
                    ) from e
                if native_values:
                    sub_inputs[key] = native_values[0]
                    continue
                # Attempt JSON parse for type coercion (int, list, dict, bool, null).
                # Falls back to raw string if the value isn't valid JSON.
                try:
                    sub_inputs[key] = json.loads(rendered)
                except (json.JSONDecodeError, ValueError):
                    sub_inputs[key] = rendered
            return sub_inputs
        else:
            # Default: forward parent's workflow.input.* values
            workflow_ctx = context.get("workflow", {})
            return dict(workflow_ctx.get("input", {})) if isinstance(workflow_ctx, dict) else {}

    async def _resolve_subworkflow_path(
        self,
        agent_workflow: str,
        agent_name: str,
        base_dir: Path,
        *,
        oci_owner: Path | None = None,
        oci_files: OciWorkflowFiles | None = None,
    ) -> tuple[Path, bool, OciWorkflowFiles | None]:
        """Resolve a sub-workflow path, file-routing status and its verified source.

        Thin memoizing wrapper around :meth:`_resolve_subworkflow_path_uncached`
        (keyed by ``(base_dir, agent_workflow)`` for this engine instance's
        lifetime). Both the eager dashboard-preview resolution in
        :meth:`build_workflow_started_data` and the real sub-workflow
        execution path call this method for the same agent, and without
        memoization that would fetch every registry-backed sub-workflow
        twice per run. See :meth:`_resolve_subworkflow_path_uncached` for
        the full resolution algorithm and error semantics.
        """
        files = oci_files if oci_owner is not None else None
        if files is not None and oci_owner is not None:
            cache_key = (
                files.source.identity.pinned_ref,
                files.owner(oci_owner),
                agent_workflow,
            )
        else:
            cache_key = (str(base_dir), agent_workflow)
        cached = self._subworkflow_path_cache.get(cache_key)
        if cached is not None:
            return cached
        if (
            files is not None
            and oci_owner is not None
            and (child := files.child(oci_owner, agent_workflow)) is not None
        ):
            resolved = (child.path, True, child.files)
        else:
            path, file_ref = await self._resolve_subworkflow_path_uncached(
                agent_workflow, agent_name, base_dir, registry_only=files is not None
            )
            resolved = (path, file_ref, None)
        self._subworkflow_path_cache[cache_key] = resolved
        return resolved

    async def _resolve_subworkflow_path_uncached(
        self,
        agent_workflow: str,
        agent_name: str,
        base_dir: Path,
        *,
        registry_only: bool = False,
    ) -> tuple[Path, bool]:
        """Resolve a sub-workflow reference to a local filesystem path.

        Handles both local file paths and registry references
        (``workflow[@registry][#ref]`` syntax).

        Resolution order:
        1. If ``agent_workflow`` resolves to an existing file relative to
           ``base_dir``, return that path. This preserves
           backward-compatibility for bare names like ``analysis`` that refer
           to a sibling file without a ``.yaml`` extension. An indexed
           registry-cache file first has its declared requirements restored
           via :func:`~conductor.registry.cache.ensure_cached_workflow`.
        1b. If the candidate path looks like a file (has separators or a
            YAML extension) and the parent workflow lives inside a registry
            cache, attempt to auto-fetch a sibling workflow from the same
            registry+SHA via
            :func:`~conductor.registry.cache.auto_fetch_relative_workflow`.
            This handles cross-workflow refs like
            ``../document-review/workflow.yaml`` between workflows in the
            same registry repo.
        2. Otherwise, parse as a registry reference via
           :func:`~conductor.registry.resolver.resolve_ref`.
        3. If the parsed ref is still a file kind (e.g. a path with a
           ``.yaml`` extension that does not exist), return the resolved
           path so the caller can emit a clear "file not found" error.
        4. For registry refs, fetch the workflow (with caching) and return
           the cached local path.

        Note on checkpoint/resume: this helper is called (memoized once per
        run, see ``_resolve_subworkflow_path``) on every sub-workflow
        execution, including after :meth:`resume`. Pinned registry refs
        (``name@registry#v1.2.3`` or ``name@registry#<sha>``) always resolve
        to the same cached path. Mutable refs (``name@registry#main`` or no
        ``#ref`` defaulting to "latest") may resolve to a different commit on
        resume if the upstream branch has moved. Use pinned tags or commit
        SHAs in production workflows when deterministic resume is required.

        Args:
            agent_workflow: The ``workflow:`` field value from the agent def.
            agent_name: Name of the containing agent (used in error messages).
            base_dir: Directory of the parent workflow file used for relative
                path resolution.

        Returns:
            Absolute path to the workflow YAML and whether a file reference selected it.

        Raises:
            ExecutionError: If the registry reference is malformed, names an
                unknown registry, or the registry fetch fails.
        """
        from conductor.registry.cache import (
            auto_fetch_relative_workflow,
            ensure_cached_workflow,
            resolve_and_fetch,
        )
        from conductor.registry.errors import RegistryError
        from conductor.registry.resolver import resolve_ref

        # Step 1: check for an existing file relative to base_dir first.
        # This ensures "analysis" beside the parent workflow is treated as a
        # local file, not a registry lookup, even though it has no extension.
        candidate = base_dir / agent_workflow
        if not registry_only:
            candidate = candidate.resolve()
            if candidate.is_file():
                # An existing cached YAML does not prove its declared
                # requirements are present; ordinary files pass through.
                try:
                    await asyncio.to_thread(ensure_cached_workflow, candidate)
                except RegistryError as exc:
                    raise ExecutionError(
                        f"Failed to prepare sub-workflow '{agent_workflow}' "
                        f"(referenced by agent '{agent_name}'): {exc}",
                        suggestion=(
                            "The sub-workflow lives in a registry cache, but its declared "
                            "requirements could not be restored at the cached commit."
                        ),
                    ) from exc
                return candidate, True

        # Step 1b: when the parent workflow lives inside a registry SHA cache,
        # try to auto-fetch a sibling workflow from the same registry. This
        # covers cross-workflow refs like ``../document-review/workflow.yaml``
        # that were broken by the per-workflow cache layout. Only attempts
        # when the candidate looks like a file path (has separators or a
        # YAML extension) AND is not a registry ref ('@' present indicates
        # named or ad-hoc registry syntax; step 2 handles those).
        looks_like_file = "@" not in agent_workflow and (
            "/" in agent_workflow
            or "\\" in agent_workflow
            or candidate.suffix.lower() in {".yaml", ".yml"}
        )
        if looks_like_file and not registry_only:
            try:
                auto_fetched = await asyncio.to_thread(auto_fetch_relative_workflow, candidate)
            except RegistryError as exc:
                raise ExecutionError(
                    f"Failed to auto-fetch sub-workflow '{agent_workflow}' "
                    f"(referenced by agent '{agent_name}'): {exc}",
                    suggestion=(
                        "The parent workflow lives in a registry cache, but "
                        "the sibling workflow could not be fetched. Check "
                        "that the path matches an entry in the registry index."
                    ),
                ) from exc
            if auto_fetched is not None and auto_fetched.is_file():
                return auto_fetched, True

        # Step 2: parse as file-path / named-registry / ad-hoc reference.
        try:
            resolved = resolve_ref(agent_workflow)
        except RegistryError as exc:
            raise ExecutionError(
                f"Failed to resolve sub-workflow '{agent_workflow}' "
                f"(referenced by agent '{agent_name}'): {exc}",
                suggestion=(
                    "Check the registry reference syntax. For named registries, "
                    "ensure the registry is configured (run 'conductor registry list'). "
                    "For ad-hoc references, use 'workflow@owner/repo[#ref]'."
                ),
            ) from exc

        if resolved.kind == "file":
            if registry_only:
                raise ExecutionError(f"Expected a registry sub-workflow, got {agent_workflow!r}")
            # Step 3: file-path syntax but file does not exist — return the
            # candidate path so the caller emits a clear "file not found" error.
            return candidate, True

        # Step 4: dispatch to the unified fetcher (handles registry + adhoc).
        try:
            return await asyncio.to_thread(resolve_and_fetch, resolved), False
        except RegistryError as exc:
            raise ExecutionError(
                f"Failed to fetch sub-workflow '{agent_workflow}' "
                f"(referenced by agent '{agent_name}'): {exc}",
                suggestion=(
                    "Check that the registry/repo and workflow name are correct "
                    "and the source is reachable."
                ),
            ) from exc

    async def _execute_subworkflow(
        self,
        agent: WorkflowStepDef,
        context: dict[str, Any],
        slot_key: str | None = None,
    ) -> tuple[dict[str, Any], WorkflowUsage]:
        """Execute a sub-workflow as a black-box step.

        Loads the referenced workflow YAML, creates a child WorkflowEngine,
        and runs it with the parent agent's context as input. The sub-workflow's
        final output is returned as the agent's output.

        Args:
            agent: Workflow agent definition with ``workflow`` path.
            context: Workflow context for template rendering (used as sub-workflow input).
            slot_key: Identity of this sub-workflow run within the parent's
                slot-key path. Defaults to ``agent.name`` for the sequential
                path; for_each/parallel paths supply per-iteration keys
                (e.g. ``"<group>[<key>]"``) so concurrent runs get distinct
                identities.

        Returns:
            The sub-workflow's final output dict and its own usage snapshot.

        Raises:
            ExecutionError: If the sub-workflow file cannot be loaded,
                depth limit is exceeded, or execution fails.
        """
        from conductor.config.loader import ConfigLoader, load_config

        if self._subworkflow_depth >= MAX_SUBWORKFLOW_DEPTH:
            raise ExecutionError(
                f"Sub-workflow depth limit exceeded ({MAX_SUBWORKFLOW_DEPTH}). "
                f"Agent '{agent.name}' cannot invoke sub-workflow '{agent.workflow}'.",
                suggestion=("Check for circular sub-workflow references or reduce nesting depth."),
            )

        # Per-agent depth limit (stricter than global MAX_SUBWORKFLOW_DEPTH)
        if agent.max_depth is not None and self._subworkflow_depth >= agent.max_depth:
            raise ExecutionError(
                f"Agent '{agent.name}' max_depth ({agent.max_depth}) exceeded "
                f"at depth {self._subworkflow_depth}.",
                suggestion="Increase max_depth or restructure to reduce nesting.",
            )

        assert agent.workflow is not None  # noqa: S101

        # Resolve sub-workflow path relative to parent workflow file
        if self.workflow_path is not None:
            base_dir = Path(self.workflow_path).resolve().parent
        else:
            base_dir = Path.cwd()

        oci_owner = self.workflow_path if self._oci_files is not None else None
        sub_path, _, child_files = await self._resolve_subworkflow_path(
            agent.workflow, agent.name, base_dir, oci_owner=oci_owner, oci_files=self._oci_files
        )

        if not sub_path.is_file():
            raise ExecutionError(
                f"Sub-workflow file not found: {sub_path} (referenced by agent '{agent.name}')",
                suggestion="Check that the 'workflow' path is correct and the file exists.",
            )

        try:
            sub_config = (
                ConfigLoader(oci_files=child_files).load(sub_path)
                if child_files is not None
                else load_config(sub_path)
            )
        except Exception as exc:
            raise ExecutionError(
                f"Failed to load sub-workflow '{sub_path}' "
                f"(referenced by agent '{agent.name}'): {exc}",
                suggestion="Check the sub-workflow YAML for syntax or validation errors.",
            ) from exc

        # Build sub-workflow inputs from the parent context
        sub_inputs = self._build_subworkflow_inputs(agent, context)

        # Merge instructions preamble: parent preamble + sub-workflow's own instructions.
        # Uses inner (unwrapped) content to avoid nested <workspace_instructions> tags,
        # then wraps once at the outermost layer.
        child_preamble = self._instructions_preamble
        if sub_config.workflow.instructions:
            from conductor.config.instructions import (
                _unwrap_preamble,
                _wrap_preamble,
                build_inner_instructions,
            )

            sub_inner = build_inner_instructions(
                yaml_instructions=sub_config.workflow.instructions,
            )
            if sub_inner:
                if child_preamble:
                    # Parent preamble is already wrapped — unwrap, merge, re-wrap
                    parent_inner = _unwrap_preamble(child_preamble)
                    child_preamble = _wrap_preamble(parent_inner + "\n\n---\n\n" + sub_inner)
                else:
                    child_preamble = _wrap_preamble(sub_inner)

        # Merge plugin marketplaces: the parent's resolved table, plus any
        # source the sub-workflow declares itself (which wins on a name
        # clash, since it is the one written in the file being run).
        # Resolved here rather than in the constructor so acquisition
        # stays off the hot path and out of __init__, and so a failure is
        # reported as the sub-workflow's configuration error it is.
        child_marketplaces = await self._resolve_child_marketplaces(sub_config, sub_path)

        # Create child engine inheriting provider/registry but with deeper depth
        child_engine = WorkflowEngine(
            config=sub_config,
            provider=self._single_provider,
            registry=self._registry,
            skip_gates=self.skip_gates,
            gates=self.gate_policy,
            workflow_path=sub_path,
            interrupt_event=self._interrupt_event,
            event_emitter=self._event_emitter,
            keyboard_listener=self._keyboard_listener,
            web_dashboard=self._web_dashboard,
            _subworkflow_depth=self._subworkflow_depth + 1,
            _dashboard_context_path=[
                *self._dashboard_context_path,
                slot_key or agent.name,
            ],
            instructions_preamble=child_preamble,
            plugin_marketplaces=child_marketplaces,
            _guidance_channel=self._guidance,
            _inherited_bg_mode=self._bg_mode,
            _inherited_bg_log_paths=(self._bg_stderr_log, self._bg_stdout_log),
            _execution_session=self._execution_session,
            _continuation_local_only=self._continuation_local_only,
            oci_files=child_files,
            _inherited_oci_marketplaces=self._oci_marketplace_names,
        )
        self._inherit_gate_timing(child_engine)

        output = await self._run_child_engine(child_engine, sub_inputs, agent)
        # Roll the child's spend up into the parent tracker so a parent-level
        # cost budget accounts for sub-workflow delegation. Without this,
        # type:workflow spend lives only in the child's tracker and bypasses
        # the parent's enforce-mode budget entirely.
        usage = child_engine.usage_tracker.get_summary()
        self.usage_tracker.merge(usage)
        return output, usage

    @staticmethod
    def _subworkflow_completion_data(
        output: dict[str, Any], elapsed: float, usage: WorkflowUsage
    ) -> dict[str, Any]:
        """Build a parent-context completion from this child alone, not parent totals."""
        billing = usage.billing.to_wire()
        return {
            "elapsed": elapsed,
            "output": output,
            "tokens": usage.total_tokens,
            "input_tokens": usage.total_input_tokens,
            "output_tokens": usage.total_output_tokens,
            "cost_usd": usage.total_cost_usd,
            "unpriced_agent_count": usage.unpriced_count,
            "execution_count": usage.billing.total,
            **({"billing": billing} if billing is not None else {}),
        }

    async def _execute_subworkflow_with_inputs(
        self,
        agent: WorkflowStepDef,
        sub_inputs: dict[str, Any],
        slot_key: str | None = None,
    ) -> tuple[dict[str, Any], WorkflowUsage]:
        """Execute a sub-workflow with pre-built inputs.

        Like _execute_subworkflow but accepts explicit inputs instead of
        extracting them from context. Used by for_each groups where
        input_mapping has already been rendered with loop variables.

        Args:
            agent: Workflow agent definition with ``workflow`` path.
            sub_inputs: Pre-built input dict for the sub-workflow.
            slot_key: Identity of this sub-workflow run within the parent's
                slot-key path. For for_each iterations this is typically
                ``"<group>[<key>]"`` so concurrent iterations get distinct
                identities for dashboard routing. When ``None``, falls back
                to ``agent.name`` (matches sequential sub-workflow behavior).

        Returns:
            Tuple of (output dict, child workflow usage summary).
        """
        from conductor.config.loader import ConfigLoader, load_config

        if self._subworkflow_depth >= MAX_SUBWORKFLOW_DEPTH:
            raise ExecutionError(
                f"Sub-workflow depth limit exceeded ({MAX_SUBWORKFLOW_DEPTH}). "
                f"Agent '{agent.name}' cannot invoke sub-workflow '{agent.workflow}'.",
                suggestion="Check for circular sub-workflow references or reduce nesting depth.",
            )

        # Per-agent depth limit (stricter than global MAX_SUBWORKFLOW_DEPTH)
        if agent.max_depth is not None and self._subworkflow_depth >= agent.max_depth:
            raise ExecutionError(
                f"Agent '{agent.name}' max_depth ({agent.max_depth}) exceeded "
                f"at depth {self._subworkflow_depth}.",
                suggestion="Increase max_depth or restructure to reduce nesting.",
            )

        assert agent.workflow is not None  # noqa: S101

        if self.workflow_path is not None:
            base_dir = Path(self.workflow_path).resolve().parent
        else:
            base_dir = Path.cwd()

        oci_owner = self.workflow_path if self._oci_files is not None else None
        sub_path, file_ref, child_files = await self._resolve_subworkflow_path(
            agent.workflow, agent.name, base_dir, oci_owner=oci_owner, oci_files=self._oci_files
        )

        if not sub_path.is_file():
            raise ExecutionError(
                f"Sub-workflow file not found: {sub_path} (referenced by agent '{agent.name}')",
                suggestion="Check that the 'workflow' path is correct and the file exists.",
            )

        try:
            sub_config = (
                ConfigLoader(oci_files=child_files).load(sub_path)
                if child_files is not None
                else load_config(sub_path)
            )
        except Exception as exc:
            raise ExecutionError(
                f"Failed to load sub-workflow '{sub_path}' "
                f"(referenced by agent '{agent.name}'): {exc}",
                suggestion="Check the sub-workflow YAML for syntax or validation errors.",
            ) from exc

        child_engine_kwargs: dict[str, Any] = {
            "config": sub_config,
            "provider": self._single_provider,
            "registry": self._registry,
            "skip_gates": self.skip_gates,
            "gates": self.gate_policy,
            "workflow_path": sub_path,
            "interrupt_event": self._interrupt_event,
            "event_emitter": self._event_emitter,
            "keyboard_listener": self._keyboard_listener,
            "web_dashboard": self._web_dashboard,
            "_subworkflow_depth": self._subworkflow_depth + 1,
            "_guidance_channel": self._guidance,
            "_inherited_bg_mode": self._bg_mode,
            "_inherited_bg_log_paths": (self._bg_stderr_log, self._bg_stdout_log),
            "_execution_session": self._execution_session,
            "_continuation_local_only": self._continuation_local_only,
            "oci_files": child_files,
        }
        # Carry refusals, not a marketplace table, through packed children,
        # into the external subtree, and along its inline file edges.
        if oci_owner is not None or file_ref:
            child_engine_kwargs["_inherited_oci_marketplaces"] = self._oci_marketplace_names
        # Thread the dashboard context path into the child engine when the
        # field exists on this engine (added by the breadcrumb-navigation PR).
        # Conditional so this code is forward-compatible with the
        # `_dashboard_context_path` kwarg landing in a separate PR.
        dashboard_path = getattr(self, "_dashboard_context_path", None)
        if dashboard_path is not None:
            child_engine_kwargs["_dashboard_context_path"] = [
                *dashboard_path,
                slot_key or agent.name,
            ]

        # Merge instructions preamble: parent preamble + sub-workflow's own instructions
        child_preamble = self._instructions_preamble
        if sub_config.workflow.instructions:
            from conductor.config.instructions import (
                _unwrap_preamble,
                _wrap_preamble,
                build_inner_instructions,
            )

            sub_inner = build_inner_instructions(
                yaml_instructions=sub_config.workflow.instructions,
            )
            if sub_inner:
                if child_preamble:
                    parent_inner = _unwrap_preamble(child_preamble)
                    child_preamble = _wrap_preamble(parent_inner + "\n\n---\n\n" + sub_inner)
                else:
                    child_preamble = _wrap_preamble(sub_inner)
        child_engine_kwargs["instructions_preamble"] = child_preamble

        child_engine = WorkflowEngine(**child_engine_kwargs)
        self._inherit_gate_timing(child_engine)

        output = await self._run_child_engine(child_engine, sub_inputs, agent)
        usage = child_engine.usage_tracker.get_summary()
        # Roll child spend up into the parent tracker (see _execute_subworkflow)
        # so a parent-level cost budget accounts for delegated sub-workflow cost.
        self.usage_tracker.merge(usage)
        return output, usage

    async def _ensure_plugin_marketplaces(self) -> None:
        """Resolve declared plugin sources if nobody else already did.

        ``conductor run`` resolves them up front and passes the table in,
        which is where the progress output and the concurrent fetch live.
        An engine constructed directly — as the class docstring's own
        example does — has no such caller, and without this every
        ``plugin@marketplace`` entry would fail with "declared but not
        acquired" no matter how many times the user fetched.

        Empty-but-declared is unambiguous: ``resolve_plugin_sources``
        returns one entry per declared source or raises, so an empty
        table alongside declared sources can only mean nothing resolved
        them yet. That makes this a no-op on the CLI path rather than a
        second round of network calls.

        Raises:
            ExecutionError: If a declared source cannot be resolved.
        """
        if self._oci_files is not None or self._execution_session.agent_dependencies is not None:
            return
        declared = self.config.workflow.runtime.plugin_sources
        # Tested by coverage rather than emptiness: a sub-workflow inherits
        # a non-empty table from its parent, and asking whether the table is
        # empty would then skip the child's own declarations. Every declared
        # name being present is the condition that actually means "already
        # resolved".
        if not declared or declared.keys() <= self._plugin_marketplaces.keys():
            return

        from conductor.plugins.errors import PluginError
        from conductor.plugins.resolution import marketplaces_from, resolve_plugin_sources

        base_dir = Path(self._workflow_dir) if self._workflow_dir else None
        try:
            resolved = await asyncio.to_thread(
                resolve_plugin_sources,
                declared,
                base_dir=base_dir,
                on_warning=lambda message: logger.warning("Plugin sources: %s", message),
            )
        except (PluginError, OSError) as exc:
            raise ExecutionError(
                f"Plugin source could not be resolved: {exc}",
                suggestion=(
                    "Check 'runtime.plugin_sources', or run 'conductor plugin fetch' "
                    "to prime the cache."
                ),
            ) from exc

        # Merged, not replaced: the guard above now proceeds on a
        # *partially* populated table, so overwriting would drop whatever a
        # parent contributed.
        self._plugin_marketplaces = {**self._plugin_marketplaces, **marketplaces_from(resolved)}
        # The executor is built in __init__ on the single-provider path, so
        # it already holds the empty table and must be told. The registry
        # path builds one per agent and picks the new table up on its own.
        if self.executor is not None:
            self.executor.set_plugin_marketplaces(self._plugin_marketplaces)

    async def _resolve_child_marketplaces(
        self, sub_config: WorkflowConfig, sub_path: Path
    ) -> dict[str, Marketplace]:
        """Build the marketplace table a sub-workflow resolves against.

        The parent's table is inherited so a sub-workflow can reference a
        marketplace the root declared — the same inheritance
        ``instructions_preamble`` gets, and for the same reason: the child
        was invoked by the parent, not run standalone.

        A source the sub-workflow declares itself is resolved here and
        wins on a name clash, since it is the one written in the file
        being run. Resolution goes through a thread because it shells out
        to ``git``; without that a cold cache would block the event loop,
        stalling every concurrent branch of the workflow rather than just
        this one.

        Raises:
            ExecutionError: If the sub-workflow declares a source that
                cannot be resolved. Surfaced as a configuration failure
                naming the sub-workflow, rather than as an agent error
                from whichever step happened to reference the plugin.
        """
        if self._oci_files is not None:
            return {}
        declared = sub_config.workflow.runtime.plugin_sources
        if not declared:
            return dict(self._plugin_marketplaces)

        from conductor.plugins.errors import PluginError
        from conductor.plugins.resolution import marketplaces_from, resolve_plugin_sources

        try:
            resolved = await asyncio.to_thread(
                resolve_plugin_sources,
                declared,
                base_dir=sub_path.resolve().parent,
                on_warning=lambda message: logger.warning("Plugin sources: %s", message),
            )
        except (PluginError, OSError) as exc:
            raise ExecutionError(
                f"Sub-workflow '{sub_config.workflow.name}' declares a plugin source "
                f"that could not be resolved: {exc}",
                suggestion=(
                    "Check 'runtime.plugin_sources' in the sub-workflow, or run "
                    "'conductor plugin fetch' on it to prime the cache."
                ),
            ) from exc
        return {**self._plugin_marketplaces, **marketplaces_from(resolved)}

    async def _run_child_engine(
        self,
        child_engine: WorkflowEngine,
        sub_inputs: dict[str, Any],
        agent: WorkflowStepDef,
    ) -> dict[str, Any]:
        """Run a child sub-workflow engine and convert child-level termination.

        A ``WorkflowTerminated`` raised by a child sub-workflow (i.e. a
        ``type: terminate`` step with ``status: failed`` inside the child)
        must NOT propagate as ``WorkflowTerminated`` to the parent — the
        parent did not explicitly terminate, the child did. The parent
        should see this as a normal sub-workflow failure so its own
        ``subworkflow_failed`` event fires and the parent's outer error
        handling treats it like any other ``ExecutionError``.

        The child's rendered output dict (from ``output_template:`` or the
        child workflow's ``output:`` mapping) is preserved on the raised
        :class:`ExecutionError` as the ``terminated_output`` attribute so
        debuggers and CLI surfaces can inspect what the
        child intended to emit. The child's reason is also embedded in the
        exception message for human-readable diagnostics. We deliberately do
        NOT merge ``terminated_output`` into the parent's context — that
        would let parent routes accidentally branch on a child's
        "i was failing" payload (use ``status: success`` + ``output_template``
        for that pattern).

        Successful terminations inside a child propagate normally: the
        child returns its rendered output dict and the parent continues.

        Args:
            child_engine: Already-constructed child :class:`WorkflowEngine`.
            sub_inputs: Inputs to pass to ``child_engine.run()``.
            agent: The parent's ``type: workflow`` agent definition (used
                for diagnostic messages).

        Returns:
            The child workflow's final output dict.
        """
        child_engine._provider_runtime = self._provider_runtime
        try:
            return await child_engine.run(sub_inputs)
        except WorkflowTerminated as exc:
            # Convert to SubworkflowTerminatedError so the parent's outer
            # handler treats this as a normal sub-workflow failure (parent's
            # own `workflow_failed` does NOT carry `is_explicit: true`). The
            # child's rendered output / reason / terminate-step name are
            # preserved as structured attributes on the wrapper so debugging
            # surfaces and the CLI can inspect them without
            # walking ``__cause__``.
            raise SubworkflowTerminatedError(
                f"Sub-workflow '{agent.workflow}' (agent '{agent.name}') "
                f"terminated explicitly: {exc.reason}",
                suggestion=(
                    "The sub-workflow ended with `type: terminate` and "
                    "`status: failed`. To surface the termination details to "
                    "the parent's routes, change the terminate step to "
                    "`status: success` and put the reason/status in its "
                    "`output_template:`."
                ),
                agent_name=agent.name,
                terminated_output=exc.output,
                terminated_reason=exc.reason,
                terminated_by=exc.terminated_by,
            ) from exc

    async def _get_provider_for_agent(self, agent: AgentDef) -> AgentProvider | None:
        """Resolve the provider that will (or did) execute ``agent``.

        Mirrors the executor-resolution logic in ``_get_executor_for_agent``
        so context-window metadata lookups go through the same provider that
        handles execution. Returns ``None`` only when no provider can be
        determined (e.g. transient registry failures); callers must treat
        ``None`` as "metadata unavailable".
        """
        if self._registry is not None:
            try:
                return await self._registry.get_provider(agent)
            except Exception as e:
                logger.debug("Provider lookup via registry failed for %s: %s", agent.name, e)
                return None
        return self._single_provider

    def _provider_name_for(self, agent: AgentDef) -> ProviderName:
        """Resolve provider identity through the same registry used for execution."""
        if self._registry is not None:
            return self._registry.provider_type_for(agent)
        if self._provider_runtime.provider.name == "apple":
            return agent.provider or "apple"
        root_provider = self._execution_session.root_provider_settings
        if self._oci_files is not None and root_provider is not None:
            return agent.provider or root_provider.name
        return agent.provider or self.config.workflow.runtime.provider.name

    def _native_otel_spans_active_for(
        self, provider_name: ProviderName, realm: AgentRealm | None
    ) -> bool:
        """Report native-span availability from the provider actually executing.

        Settings come from the registry that constructs provider instances —
        child engines inherit the parent's registry, so reading this child
        workflow's own ``runtime.provider`` would report an inherited external
        Copilot runtime as natively traced even though Conductor never
        configured that runtime's telemetry.
        """
        if realm is not None and realm.name != "local":
            return False
        if self._registry is not None:
            provider_settings = self._registry.provider_settings_for(provider_name)
        else:
            provider = self.config.workflow.runtime.provider
            provider_settings = provider if provider.name == provider_name else None
        return native_otel_spans_active(
            provider_name,
            provider_settings,
            telemetry_protocol=guards.current_otlp_protocol(),
        )

    def _note_pricing_hook_result(self, model: str, pricing: ModelPricing | None) -> None:
        """Record what the provider pricing hook returned for ``model``.

        Pure bookkeeping — deliberately no verdict here. Whether the hook is
        systemically silent is only answerable once the run has finished asking
        it: a hook that declines A and B and then prices C is working fine, and
        deciding on the second ``None`` would already have warned. Because
        :meth:`_ensure_pricing_resolved` locks per model rather than globally,
        arrival order varies under parallel and ``for_each`` groups, so an early
        verdict is also nondeterministic — the same workflow warns on one run
        and stays quiet on the next.

        The conclusion is drawn once in :meth:`_warn_if_pricing_hook_silent`.

        Args:
            model: The model whose pricing was just resolved.
            pricing: The hook's result — ``None`` when it declined to price.
        """
        if pricing is not None:
            self._pricing_hook_priced_any = True
            return

        self._pricing_hook_none_models.add(model)

    def _warn_if_pricing_hook_silent(self) -> None:
        """Conclude, once per run, whether live pricing was ever available.

        A hook returning ``None`` for a single model is ordinary — that model
        simply is not priced, and the static table covers it. A hook that
        returned ``None`` for *every* model it was asked about, having priced
        nothing, is a different condition: the mechanism is not working, and
        every cost in the run came from the static fallback table.

        No minimum-model floor. Running to completion having priced nothing is
        the evidence; a single-model workflow is the common case (most shipped
        examples resolve exactly one model, and #386's own reproduction is a
        single-model run), so a floor of two would exempt precisely the runs
        most likely to hit this.
        """
        if (
            self._pricing_hook_silent_warned
            or self._pricing_hook_priced_any
            or not self._pricing_hook_none_models
        ):
            return

        self._pricing_hook_silent_warned = True
        models = ", ".join(sorted(self._pricing_hook_none_models))
        count = len(self._pricing_hook_none_models)
        logger.warning(
            "Provider pricing hook returned no pricing for any of the %d models "
            "resolved so far (%s). Costs for models in the static pricing table "
            "are estimates from that table; models missing from it are reported "
            "as unpriced. Set `cost.pricing` in the workflow to supply rates.",
            count,
            models,
        )
        # Conductor installs no logging handlers, so the line above reaches
        # ``logging.lastResort`` as unattributed stderr — absent from the JSONL
        # log and the dashboard, and under ``--web-bg`` written to a temp file
        # nobody was told to read. Emit it as an event too, the same shape
        # ``checkpoint_save_failed`` uses.
        self._emit(
            "pricing_hook_silent",
            {
                "models": sorted(self._pricing_hook_none_models),
                "model_count": count,
            },
        )

    async def _ensure_pricing_resolved(
        self, agent: AgentDef, model: str | None, realm: AgentRealm | None = None
    ) -> PricingSource | None:
        """Resolve how the provider that ran ``agent`` prices ``model``.

        Best-effort bridge between the async :meth:`AgentProvider.get_model_pricing`
        hook and the synchronous :meth:`UsageTracker.record` (see #265). Returns
        the serving provider's :class:`PricingSource` (its ``pricing_host()`` and
        hook rate), which the caller passes to ``record`` for this execution
        only. Call it immediately before ``usage_tracker.record``.

        Results are cached per ``(provider, model)``, never per model alone: the
        same model id can be served by several providers in one run (OpenRouter
        and Groq both sell ``openai/gpt-oss-20b``, at different rates), and a
        model-keyed cache would price every later execution at the first
        provider's rate, undercounting cost and letting a budget slip past.

        Concurrency: parallel groups and for-each batches run several agents that
        usually share a provider and model. A per-key :class:`asyncio.Lock`
        serializes resolution, and the result is cached **only after** the
        attempt completes, so a sibling that arrives while the first is still
        awaiting the hook waits on the lock rather than recording unpriced.

        Never raises: pricing metadata is optional and must not interrupt
        execution. On any failure the execution stays unpriced (falling through
        to the static table), which the summary surfaces.

        Returns:
            The pricing source for this execution; an empty one (no host, no
            rate) when no provider can be resolved; ``None`` for a remote realm
            or a missing model, where ``record`` keeps its default behavior.
        """
        if realm is not None or not model or not isinstance(model, str):
            return None
        provider = await self._get_provider_for_agent(agent)
        if provider is None:
            # Unknown provider: no host and no hook rate, so this execution can
            # never borrow another provider's price for the same model id.
            return PricingSource()
        key = (id(provider), model)
        # Fast path: this provider was already asked about this model.
        cached = self._pricing_resolved.get(key)
        if cached is not None:
            return cached[1]
        # setdefault has no await, so concurrent callers share one lock instance.
        lock = self._pricing_locks.setdefault(key, asyncio.Lock())
        async with lock:
            # Another coroutine may have resolved this key while we waited.
            cached = self._pricing_resolved.get(key)
            if cached is not None:
                return cached[1]
            host = provider_pricing_host(provider)
            pricing: ModelPricing | None = None
            try:
                pricing = await provider.get_model_pricing(model)
            except Exception as e:
                logger.debug(
                    "get_model_pricing(%r) raised on provider for agent %s: %s",
                    model,
                    agent.name,
                    e,
                )
                # A raising hook usually means a systemic break (SDK auth /
                # model-listing failure), which silently degrades pricing for
                # every model — table-priced models still show a normal cost,
                # so the breakage is otherwise invisible. Surface it once.
                if not self._pricing_hook_failed_warned:
                    self._pricing_hook_failed_warned = True
                    logger.warning(
                        "Provider pricing hook failed for model %r (%s); live "
                        "pricing is unavailable and costs will use the static "
                        "table or show as unpriced. Further failures are logged "
                        "at debug level.",
                        model,
                        e,
                    )
            else:
                # Keep the model-keyed cache warm for callers that record
                # without a source (remote realms), as before.
                self.usage_tracker.set_provider_pricing(model, pricing)
                # Only track providers that actually implement the hook.
                # ``AgentProvider.get_model_pricing`` returns ``None`` by
                # design and ``providers/base.py`` documents that as the
                # correct behaviour for a provider whose SDK exposes no
                # pricing; only Copilot overrides it. Without this check,
                # four of the five providers get told their SDK broke for
                # doing exactly what the base class prescribes.
                #
                # Imported here rather than at module scope: the
                # top-level import is ``TYPE_CHECKING``-only.
                from conductor.providers.base import (
                    AgentProvider as _AgentProviderBase,
                )

                if type(provider).get_model_pricing is not _AgentProviderBase.get_model_pricing:
                    self._note_pricing_hook_result(model, pricing)
            source = PricingSource(host=host, pricing=pricing)
            # Cache only now, after the attempt completes, even on a failure or
            # ``None`` result, so the hook isn't retried on every record.
            self._pricing_resolved[key] = (provider, source)
            return source

    async def _get_context_window_for_agent(
        self, agent: AgentDef, output: AgentOutput | None = None, realm: AgentRealm | None = None
    ) -> int | None:
        """Return the SDK-reported max prompt tokens for an agent.

        Tries each candidate model in priority order — the model the SDK
        actually used (``output.model``), the agent's configured model, the
        workflow's runtime default — and returns the first non-``None``
        result. This is a real fallback chain: if ``output.model`` is an
        SDK-specific variant the provider doesn't know about, the lookup
        retries with ``agent.model`` before giving up.

        Returns ``None`` when no candidate resolves, no provider can be
        reached, or the provider's metadata call fails — context-window
        metadata is best-effort and must never break workflow execution.
        """
        if realm is not None:
            return None
        if output is None and self._provider_name_for(agent) == "apple":
            # A cold metadata probe would start the helper outside the session deadline.
            return None
        provider = await self._get_provider_for_agent(agent)
        if provider is None:
            return None
        candidates: list[str] = []
        if output is not None and output.model:
            candidates.append(output.model)
        if agent.model and agent.model not in candidates:
            candidates.append(agent.model)
        default = self.config.workflow.runtime.default_model
        if default and default not in candidates:
            candidates.append(default)
        for model in candidates:
            try:
                value = await provider.get_max_prompt_tokens(model)
            except Exception as e:
                logger.debug(
                    "get_max_prompt_tokens(%r) raised on provider for agent %s: %s",
                    model,
                    agent.name,
                    e,
                )
                continue
            if value is not None:
                return value
        return None

    async def _context_window_fields(
        self, agent: AgentDef, output: AgentOutput, realm: AgentRealm | None = None
    ) -> dict[str, int | None]:
        """Return the ``context_window_used`` / ``context_window_max`` event pair.

        ``context_window_used`` is sourced from
        ``output.last_call_input_tokens`` — the prompt size of the most
        recent single API call — rather than ``output.input_tokens``, which
        is a billing total summed across every call in the execution.
        Reusing the billing figure as a context measurement is what caused
        issue #412: a multi-turn agent's cumulative token count can exceed
        the model's context window, producing a false "over 100%" red bar.

        When both values are known and ``used > maximum``, a single API call
        physically cannot exceed the cap it was made against, so either the
        usage figure or the looked-up cap (e.g. a mismatched ``long_context``
        session tier) is untrustworthy — both are dropped to ``None`` rather
        than shown misleadingly. Every occurrence is logged at debug level;
        the first occurrence in a run is also logged at warning level (see
        ``AGENTS.md``'s "Surface failures" rule: a problem the operator must
        act on is never logged only at debug) since this indicates a real
        provider/config bug — a
        stale or mismatched context-window cap, or an incorrect
        provider-reported token count — that would otherwise silently
        disable the dashboard's context-window bar with no operator-facing
        signal.

        Returns:
            A dict with ``context_window_used`` and ``context_window_max``,
            ready to splice into an event payload.
        """
        used = output.last_call_input_tokens
        maximum = await self._get_context_window_for_agent(agent, output, realm)
        if used is not None and maximum is not None and used > maximum:
            logger.debug(
                "Dropping impossible context-window pair for agent %s: "
                "used=%d exceeds max=%d for model %s",
                agent.name,
                used,
                maximum,
                output.model,
            )
            if not self._context_window_anomaly_warned:
                self._context_window_anomaly_warned = True
                logger.warning(
                    "Agent %s reported a single API call using %d prompt tokens, "
                    "exceeding model %s's context-window cap of %d. This indicates "
                    "a stale/incorrect context-window cap for this model or a "
                    "provider-reported token count error; the dashboard's "
                    "context-window bar is hidden for affected agents until this "
                    "is investigated. Further occurrences are logged at debug "
                    "level.",
                    agent.name,
                    used,
                    output.model,
                    maximum,
                )
            return {"context_window_used": None, "context_window_max": None}
        return {"context_window_used": used, "context_window_max": maximum}

    def _workspace_persistence(self) -> Literal["durable", "on-failure"] | None:
        policy = self.config.workflow.workspace
        if policy is not None and policy.persistence in ("durable", "on-failure"):
            return policy.persistence
        return None

    def _prepare_oci_participants(self, *, check_only: bool = False) -> set[str]:
        """Check the verified file closure before any workspace is prepared or attached."""
        from conductor.config.loader import ConfigLoader
        from conductor.providers.capabilities import plugin_flavor_for

        assert self._oci_files is not None and self.workflow_path is not None
        files = self._oci_files
        session = self._execution_session
        default = (
            self._registry.default_provider_type
            if self._registry is not None
            else self.config.workflow.runtime.provider.name
        )
        names: set[str] = set()
        concurrent = False
        dependencies: list[CollectedAgentDependencies] = []
        dependency_owners: set[tuple[str, str]] = set()
        participants = []
        retained = self._workspace_persistence() is not None
        composed = files.source.composition is not None
        original = (
            None
            if composed
            else ConfigLoader(oci_files=files).load(files.entrypoint).workflow.runtime.provider.name
        )
        for config, path, node_files in packed_workflows(
            self.config, self.workflow_path, files, effective_provider=default
        ):
            runtime = config.workflow.runtime
            concurrent |= any(len(group.agents) > 1 for group in config.parallel) or any(
                group.max_concurrent > 1 for group in config.for_each
            )
            if (
                not composed
                and path != self.workflow_path
                and config.workflow.workspace is not None
            ):
                raise ConfigurationError("Sub-workflow cannot override root workspace policy.")
            for step in (*config.agents, *(group.agent for group in config.for_each)):
                if not isinstance(step, AgentDef):
                    continue
                if step.skills is None and runtime.skill_discovery.is_enabled:
                    raise ConfigurationError(
                        "OCI workflows cannot use project or personal skill discovery."
                    )
                if (
                    original is not None
                    and (
                        (runtime.plugins if step.plugins is None else step.plugins)
                        or (runtime.skills if step.skills is None else step.skills)
                    )
                    and plugin_flavor_for(step.provider or original)
                    != plugin_flavor_for(step.provider or default)
                ):
                    raise ConfigurationError(
                        f"OCI provider override changes the dependency flavor for {step.name!r}."
                    )
            manifest = compile_run_manifest(
                config,
                workflow_path=path,
                environment=session.environment,
                oci_files=node_files,
                root_provider_settings=session.root_provider_settings,
                _oci_root_workspace=self.config.workflow.workspace,
            )
            names.update(profile.backend for profile in manifest.profiles.values())
            if not check_only:
                participants.append((config, manifest))
            dependency_owner = node_files.workspace_prefix, node_files.owner(path)
            if retained and dependency_owner not in dependency_owners:
                dependency_owners.add(dependency_owner)
                dependencies.extend(oci_local_dependencies(node_files, config, path, default))
        if not check_only:
            for config, manifest in participants:
                session.note_participants(config, manifest)
            if retained:
                session.set_agent_dependencies(tuple(dependencies))
            session.oci_concurrent_work = concurrent
        return names

    def check_oci_composition(self) -> None:
        """Check a composed resume before dashboard preview, without installing inventory."""
        if self._oci_files is not None and self._oci_files.source.composition is not None:
            self._prepare_oci_participants(check_only=True)

    def _refresh_root_inventories(self) -> set[str]:
        """Rebuild the run's manifest and OCI inventory for the new generation."""
        if self._oci_files is None:
            self._execution_resolver.refresh_manifest()
            return set()
        self._execution_resolver.refresh_manifest()
        return self._prepare_oci_participants()

    async def _prepare_root_bundle(self) -> BundleRef | None:
        files = self._oci_files
        if files is not None and files.source.composition is not None:
            self._oci_projection = tempfile.TemporaryDirectory(prefix="conductor-composition-")
            return compose_oci_bundle(files, Path(self._oci_projection.name))
        with self._execution_session.bundle_topology() as topology:
            return await prepare_run_bundle(
                self._execution_resolver.manifest,
                self.workflow_path,
                self._execution_session.environment,
                on_topology=topology,
                oci_files=files,
            )

    def _prepare_oci_work_copy(self, bundle: BundleRef | None) -> None:
        """Give ordinary local consumers their own copy, without fabricating a lease."""
        if self._oci_files is None or bundle is None or self._workspace_persistence() is not None:
            return
        from conductor.execution.local_workspace import _copy_tree

        session = self._execution_session
        if "docker" in session.backends and not session._local_consumer:
            return
        copy = tempfile.TemporaryDirectory(prefix="conductor-oci-")
        session.oci_work_copy = copy
        tree = Path(bundle.projection_path or bundle.store_path) / "tree"
        _copy_tree(tree, Path(copy.name) / "work", tree)

    def _reject_unmapped_oci_external(self) -> None:
        """External children never inherit a mapping into the OCI root's managed tree."""
        session = self._execution_session
        if session.oci_root is None or self._oci_files is not None:
            return
        root_spec = session._root_run_spec
        if root_spec is None:
            return
        retained = root_spec.workspace_persistence is not None
        steps = [(step.name, step) for step in self.config.agents]
        steps.extend(
            (executable_step_identity(group.agent.name, for_each_group=group.name), group.agent)
            for group in self.config.for_each
        )
        for key, step in steps:
            if not isinstance(step, (AgentDef, ScriptStepDef, MCPStepDef)):
                continue
            backend = self._execution_resolver.manifest.profiles[key].backend
            if backend == "docker" or (backend == "local" and retained):
                raise ConfigurationError(
                    f"External workflow {self.config.workflow.name!r} ({self.workflow_path}) "
                    "has file consumers that cannot map into the OCI workspace."
                )

    def _mint_attempt(self, step_key: str) -> str:
        attempt_id = uuid.uuid4().hex
        self._in_flight_attempts[step_key] = attempt_id
        return attempt_id

    def _agent_attempt_field(
        self,
        agent: AgentDef,
        step_key: str,
        *,
        for_each_group: str | None = None,
    ) -> dict[str, str]:
        if self._workspace_persistence() is None or (
            agent.restart is None and self.config.workflow.defaults.restart is None
        ):
            return {}
        backend = self._execution_resolver.backend_for_step(
            agent.name, for_each_group=for_each_group
        )
        if not backend.capabilities().retained_workspace:
            return {}
        return {"attempt_id": self._in_flight_attempts[step_key]}

    def _compute_workspace_retain(self, outcome: RunOutcome) -> bool:
        persistence = self._workspace_persistence()
        return persistence == "durable" or (
            persistence == "on-failure"
            and outcome != "succeeded"
            and not self._explicit_terminal_failure
        )

    @property
    def oci_identity(self) -> OciWorkflowIdentity | None:
        """Return the portable source identity for a root OCI run."""
        if self._oci_files is not None and self._subworkflow_depth == 0:
            return self._oci_files.source.identity
        return None

    def _resume_contract(self, bundle: BundleRef | None = None) -> dict[str, Any]:
        manifest = self._execution_resolver.manifest
        environment = self._execution_session.environment
        if bundle is None:
            bundle = self._execution_session.run_bundle
        contract = {
            "workflow_digest": manifest.workflow.digest,
            "environment_name": environment.name,
            "environment_digest": environment.digest,
            "manifest_digest": manifest_semantic_digest(manifest),
            "bundle_digest": bundle.digest if bundle is not None else None,
        }
        if (identity := self.oci_identity) is not None:
            contract.update(
                bundle_digest=identity.bundle_digest,
                provider_override=self._oci_provider_override,
                environment_source=environment.source,
                environment_path=(
                    str(environment.path.absolute()) if environment.path is not None else None
                ),
            )
        return contract

    async def run(self, inputs: dict[str, Any]) -> dict[str, Any]:
        """Execute the workflow from entry_point to $end.

        This is the main entry point for workflow execution. It:
        1. Sets up the context with the provided inputs
        2. Enforces iteration and timeout limits
        3. Executes agents in sequence based on routing rules
        4. Returns the final output built from output templates

        Args:
            inputs: Workflow input values.

        Returns:
            Final output dict built from output templates.

        Raises:
            ExecutionError: If an agent is not found or execution fails.
            MaxIterationsError: If max iterations limit is exceeded.
            TimeoutError: If timeout limit is exceeded.
            ValidationError: If agent output doesn't match schema.
            TemplateError: If template rendering fails.
        """
        if self._subworkflow_depth == 0:
            self._execution_session.begin_generation()
            self._execution_session.root_task = asyncio.current_task()
            self._pending_terminal_event = None
            self._pending_checkpoint_error = None
        await self._ensure_plugin_marketplaces()
        self._explicit_terminal_failure = False
        self._dashboard_stop_handled = False
        self._dashboard_stop_workspace = None

        # Apply defaults from input schema for optional inputs not provided
        merged_inputs = self._apply_input_defaults(inputs)
        self.context.set_workflow_inputs(merged_inputs)
        if self._continuation_enabled:
            self.context.set_original_inputs(merged_inputs)
            self._sync_generation_annotation()
        self.limits.start()
        current_agent_name = self.config.workflow.entry_point

        # Terminal outcome of this run, handed to the execution backend's
        # finalize_run so realm cleanup can distinguish success from failure
        # from cancellation. Defaults to "failed": anything reaching the
        # finally without setting it died on an unexpected path.
        outcome: RunOutcome = "failed"
        redaction_token = None
        generation = self._execution_session._lease_generation
        try:
            oci_backends: set[str] = set()
            if self._subworkflow_depth == 0:
                oci_backends = self._refresh_root_inventories()
            if self._oci_files is not None and self._oci_files.source.composition is None:
                self._oci_files.require_execution_supported()
            self._enforce_continuation_scope()
            self._enforce_decision_eligibility()
            self._enforce_apple_policy()
            self._enforce_failure_routes()
            persistence = self._workspace_persistence()
            if self._subworkflow_depth == 0 and persistence is not None:
                if not self._run_id:
                    self._run_id = uuid.uuid4().hex
                generation.claim = acquire_workspace_claim(self._run_id)
            backend_names = {
                profile.backend for profile in self._execution_resolver.manifest.profiles.values()
            }
            backend_names |= oci_backends
            self._reject_unmapped_oci_external()
            # Child configs inherit retention from the root; legacy runs need no inventory.
            root_spec = self._execution_session._root_run_spec
            if persistence is not None or (
                root_spec is not None and root_spec.workspace_persistence is not None
            ):
                self._execution_session.note_participants(
                    self.config, self._execution_resolver.manifest
                )
            if self._subworkflow_depth == 0 and persistence is not None and self._oci_files is None:
                self._execution_session.note_known_children(self.config, self.workflow_path)
                backend_names |= self._execution_session.retained_participants
            await self._execution_session.ensure_backends(backend_names)
            if self._subworkflow_depth == 0:
                self._execution_session._registry = self._registry
                if self._execution_session.owns_secrets:
                    self._execution_session.reset_secrets()
                    self._execution_resolver.refresh_secret_uses()
                bundle = await self._prepare_root_bundle()
                self._run_bundle = bundle
                self._prepare_oci_work_copy(bundle)
                backends = script_step_backends(self._execution_resolver.manifest)
                if persistence is None and len(backends) > 1:
                    message = "Workflow uses mixed script execution backends: " + ", ".join(
                        sorted(backends)
                    )
                    logger.warning(message)
                    from conductor.cli.run import verbose_log

                    verbose_log(message, style="yellow")
                await self._execution_session.prepare_leases(
                    RunSpec(
                        run_id=self._run_id,
                        workflow_name=self.config.workflow.name,
                        bundle=bundle,
                        workspace_persistence=persistence,
                    ),
                    workflow_path=self.workflow_path,
                    claim_active=generation.claim is not None,
                )
                self._workspace_lease = self._execution_session.lease_for_backend("local")
                set_redactor = getattr(self._event_emitter, "set_redactor", None)
                if set_redactor is not None:
                    set_redactor(self._execution_session.redactor)
                if redaction.current() is not self._execution_session.redactor:
                    redaction_token = redaction.set_current(self._execution_session.redactor)
            self._set_oci_workflow_context()
            result = await self._execute_loop(current_agent_name)
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except BaseException:
            outcome = "failed"
            raise
        else:
            outcome = "succeeded"
        finally:
            # Best-effort shutdown of MCP step connections; each close runs
            # in its own guard so a failing manager cannot mask the run outcome.
            # The backend finalization sits in an inner finally: a cancellation
            # landing mid-close must not skip the realm cleanup below.
            try:
                if self._subworkflow_depth or not self._execution_session.managed:
                    await self._close_mcp_step_managers()
                # The pricing verdict belongs to the run ending, not to anyone
                # asking for a summary. Drawing it here covers the run that dies
                # part way -- the case where "these numbers came from the static
                # table" matters most, and the one a summary-time call can never
                # reach, because the CLI re-raises before it asks.
                self._warn_if_pricing_hook_silent()
            finally:
                if self._subworkflow_depth == 0:
                    try:
                        if outcome == "cancelled":
                            self._dashboard_stop_workspace = (
                                self._execution_session.workspace_identities(),
                                self._execution_session.executed_backends(),
                            )
                        await self._finish_root(outcome, sys.exc_info()[1])
                    finally:
                        self._workspace_lease = None
                        if redaction_token is not None:
                            redaction.reset_current(redaction_token)
                        generation.handoff(_release_workspace_claim)
        # Successful completion: this run's periodic checkpoints are now stale.
        self._cleanup_run_periodic_checkpoints()
        return result

    async def resume(
        self, current_agent_name: str, *, checkpoint: CheckpointData | None = None
    ) -> dict[str, Any]:
        """Resume workflow execution from a specific agent.

        Assumes ``self.context`` and ``self.limits`` have been pre-loaded
        from checkpoint data via :meth:`set_context` and :meth:`set_limits`.
        Enters the main execution loop at *current_agent_name* without
        resetting iteration counters.

        Args:
            current_agent_name: Name of the agent to resume from.

        Returns:
            Final output dict built from output templates.

        Raises:
            ExecutionError: If the agent is not found or execution fails.
            MaxIterationsError: If max iterations limit is exceeded.
            TimeoutError: If timeout limit is exceeded.
        """
        base = None
        if checkpoint is not None:
            require_checkpoint_version(checkpoint.version, checkpoint.file_path)
            base = parse_working_dir_base(checkpoint.working_dir_base)
            if (
                checkpoint.required_default_provider is not None
                and self._decision_root_provider_name() != checkpoint.required_default_provider
            ):
                raise CheckpointError("This checkpoint requires 'apple' as the default provider.")
        source = self.oci_identity
        checkpoint_source = checkpoint.workflow_source if checkpoint is not None else None
        if source != checkpoint_source or (
            source is not None and (checkpoint is None or checkpoint.resume_contract is None)
        ):
            raise CheckpointError("OCI resume requires a checkpoint for the verified source.")
        restored_gate = (
            self._validate_restored_gate(checkpoint.active_gate, current_agent_name)
            if checkpoint is not None and checkpoint.active_gate is not None
            else None
        )

        if self._subworkflow_depth == 0:
            self._execution_session.begin_generation(base)
            self._execution_session.root_task = asyncio.current_task()
            self._pending_terminal_event = None
            self._pending_checkpoint_error = None
        await self._ensure_plugin_marketplaces()
        self._explicit_terminal_failure = False
        self._dashboard_stop_handled = False
        self._dashboard_stop_workspace = None

        # Only the interrupted invocations of the resumed step may continue
        # their provider sessions; everything else starts fresh.
        self._settled_invocations.clear()
        self._retired_resume_records.clear()
        if checkpoint is not None and self._subworkflow_depth == 0:
            self._restore_resume_records(checkpoint, current_agent_name)

        # A questions node restores its partial answers only here. On an
        # ordinary loop-back the node must ask its new questions, not replay
        # the previous pass's answers under the same positional ids.
        self._resuming_questions = True

        # A timed gate keeps its original deadline only when this checkpoint
        # captured that activation. Validated before anything runs: malformed
        # state must fail visibly, never reset to an unbounded wait.
        self._gate_activation = None
        self._restored_gate_state = restored_gate

        # Fresh timeout window for resumed execution
        self.limits.start_time = _time.monotonic()

        if self._continuation_enabled:
            # A checkpoint from before the workflow could continue has no
            # recorded baseline; the restored inputs become the original ones.
            if self.context.original_inputs is None:
                self.context.set_original_inputs(self.context.workflow_inputs)
            if checkpoint is not None and not self._accounting_restored:
                self.restore_accounting(checkpoint.accounting)
            self._sync_generation_annotation()

        # Same outcome tracking as :meth:`run` — resume must lifecycle the
        # execution backend identically, or resumed runs would silently skip
        # prepare/finalize (run/resume parity).
        outcome: RunOutcome = "failed"
        redaction_token = None
        generation = self._execution_session._lease_generation
        try:
            oci_backends: set[str] = set()
            if self._subworkflow_depth == 0:
                oci_backends = self._refresh_root_inventories()
            if self._oci_files is not None and self._oci_files.source.composition is None:
                self._oci_files.require_execution_supported()
            self._enforce_continuation_scope()
            self._enforce_decision_eligibility()
            self._enforce_apple_policy()
            self._enforce_failure_routes()
            persistence = self._workspace_persistence()
            root_spec = self._execution_session._root_run_spec
            if persistence is not None or (
                root_spec is not None and root_spec.workspace_persistence is not None
            ):
                self._execution_session.note_participants(
                    self.config, self._execution_resolver.manifest
                )
            if self._subworkflow_depth == 0 and persistence is not None and self._oci_files is None:
                self._execution_session.note_known_children(self.config, self.workflow_path)
            if checkpoint is None and persistence is not None:
                raise CheckpointError(
                    "Retained workspace resume requires checkpoint data; start a fresh run."
                )
            resume_identities: dict[str, WorkspaceIdentity] | None = None
            expect_staged: dict[str, bool] | None = None
            if checkpoint is not None:
                contract = checkpoint.resume_contract
                if contract is None and persistence is not None:
                    raise CheckpointError(
                        "Checkpoint predates the workspace lifecycle; start a fresh run."
                    )
                if contract is not None:
                    current = self._resume_contract()
                    fields = (
                        "workflow_digest",
                        "environment_name",
                        "environment_digest",
                        "manifest_digest",
                    )
                    if checkpoint.workflow_source is not None:
                        fields += ("bundle_digest", "provider_override", "environment_source")
                    for field_name in fields:
                        if contract.get(field_name) != current[field_name]:
                            raise CheckpointError(
                                f"Checkpoint {field_name} mismatch: recorded "
                                f"{contract.get(field_name)!r}, current {current[field_name]!r}; "
                                "select the recorded environment with --environment "
                                "or start a fresh run with the current workflow and environment."
                            )
                workspace = checkpoint.workspace
                if persistence is not None:
                    if workspace is None or workspace.get("policy") != persistence:
                        raise CheckpointError(
                            "Checkpoint workspace policy mismatch; start a fresh run."
                        )
                    identities = workspace.get("identities", {})
                    resume_identities = {}
                    for name, raw in identities.items():
                        try:
                            identity = WorkspaceIdentity(**raw)
                        except (TypeError, ValueError) as exc:
                            raise CheckpointError(
                                f"Checkpoint workspace identity for {name!r} is invalid."
                            ) from exc
                        if (
                            identity.backend != name
                            or identity.lease_id != self._run_id
                            or not identity.incarnation
                        ):
                            raise CheckpointError(
                                f"Checkpoint workspace identity mismatch for {name!r}; "
                                "start a fresh run."
                            )
                        resume_identities[name] = identity
                    retained_names = self._execution_session.retained_participants | set(
                        workspace.get("executed_backends") or ()
                    )
                    if not retained_names.issubset(resume_identities):
                        raise CheckpointError(
                            "Checkpoint is missing an identity for a retained backend; "
                            "start a fresh run."
                        )
                    executed = workspace.get("executed_backends")
                    if executed is None:
                        staged = bool(checkpoint.context.get("execution_history")) or (
                            checkpoint.interrupted_step is not None
                        )
                        expect_staged = dict.fromkeys(resume_identities, staged)
                    else:
                        expect_staged = {name: name in executed for name in resume_identities}
                    self._execution_session.restore_executed_backends(executed or [])
                if checkpoint.trigger == "failure":
                    interrupted = checkpoint.interrupted_step
                    step_name = (interrupted or {}).get("name") or checkpoint.current_agent
                    step = self._find_agent(step_name)
                    parallel_group = self._find_parallel_group(step_name)
                    for_each_group = self._find_for_each_group(step_name)
                    if parallel_group is not None:
                        members = [self._find_agent(name) for name in parallel_group.agents]
                    elif for_each_group is not None:
                        members = [for_each_group.agent]
                    else:
                        members = [step]
                    default_restart = self.config.workflow.defaults.restart
                    for member in members:
                        restart = getattr(member, "restart", None) or default_restart
                        if restart is not None and restart.mode == "fail":
                            member_name = getattr(member, "name", step_name)
                            raise CheckpointError(
                                f"Interrupted step {step_name!r} includes {member_name!r} "
                                "with restart.mode: fail; start a fresh run."
                            )
                    note = (
                        f"Resuming interrupted step {step_name!r} at least once "
                        "(legacy current_agent is a heuristic, not a proven in-flight identity)"
                    )
                    logger.info(note)
                    from conductor.cli.run import verbose_log

                    verbose_log(note, style="yellow")
            if self._subworkflow_depth == 0 and persistence is not None:
                generation.claim = acquire_workspace_claim(self._run_id)
            backend_names = {
                profile.backend for profile in self._execution_resolver.manifest.profiles.values()
            }
            backend_names |= self._execution_session.retained_participants
            backend_names |= oci_backends
            if self._subworkflow_depth == 0:
                self._execution_session._registry = self._registry
                if self._execution_session.owns_secrets:
                    self._execution_session.reset_secrets()
                    self._execution_resolver.refresh_secret_uses()
                bundle = await self._prepare_root_bundle()
                self._run_bundle = bundle
                if checkpoint is not None and checkpoint.resume_contract is not None:
                    recorded_bundle = checkpoint.resume_contract.get("bundle_digest")
                    current_bundle = bundle.digest if bundle is not None else None
                    if recorded_bundle is not None and recorded_bundle != current_bundle:
                        raise CheckpointError(
                            f"Checkpoint bundle_digest mismatch: recorded {recorded_bundle!r}, "
                            f"current {current_bundle!r}; start a fresh run."
                        )
                await self._execution_session.ensure_backends(backend_names)
                self._prepare_oci_work_copy(bundle)
                backends = script_step_backends(self._execution_resolver.manifest)
                if persistence is None and len(backends) > 1:
                    message = "Workflow uses mixed script execution backends: " + ", ".join(
                        sorted(backends)
                    )
                    logger.warning(message)
                    from conductor.cli.run import verbose_log

                    verbose_log(message, style="yellow")
                await self._execution_session.prepare_leases(
                    RunSpec(
                        run_id=self._run_id,
                        workflow_name=self.config.workflow.name,
                        bundle=bundle,
                        workspace_persistence=persistence,
                    ),
                    workflow_path=self.workflow_path,
                    resume_identities=resume_identities,
                    expect_staged=expect_staged,
                    claim_active=generation.claim is not None,
                )
                self._workspace_lease = self._execution_session.lease_for_backend("local")
                set_redactor = getattr(self._event_emitter, "set_redactor", None)
                if set_redactor is not None:
                    set_redactor(self._execution_session.redactor)
                if redaction.current() is not self._execution_session.redactor:
                    redaction_token = redaction.set_current(self._execution_session.redactor)
            else:
                await self._execution_session.ensure_backends(backend_names)
            self._set_oci_workflow_context()
            result = await self._execute_loop(current_agent_name)
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except BaseException:
            outcome = "failed"
            raise
        else:
            outcome = "succeeded"
        finally:
            # Same inner-finally reasoning as :meth:`run` -- a cancellation
            # landing mid-close must not skip the backend finalization.
            try:
                if self._subworkflow_depth or not self._execution_session.managed:
                    await self._close_mcp_step_managers()
                # Same reasoning as :meth:`run` -- a resumed run that dies part way
                # is still a run that priced nothing.
                self._warn_if_pricing_hook_silent()
            finally:
                if self._subworkflow_depth == 0:
                    try:
                        if outcome == "cancelled":
                            self._dashboard_stop_workspace = (
                                self._execution_session.workspace_identities(),
                                self._execution_session.executed_backends(),
                            )
                        await self._finish_root(outcome, sys.exc_info()[1])
                    finally:
                        self._workspace_lease = None
                        if redaction_token is not None:
                            redaction.reset_current(redaction_token)
                        generation.handoff(_release_workspace_claim)
        # Successful completion: this run's periodic checkpoints are now stale.
        self._cleanup_run_periodic_checkpoints()
        return result

    async def _finish_root(self, outcome: RunOutcome, primary: BaseException | None) -> None:
        """Finish the sole root episode, then publish terminal state synchronously."""
        session = self._execution_session
        try:
            await session.finalize_leases(outcome, retain=self._compute_workspace_retain(outcome))
        except asyncio.CancelledError:
            if primary is None:
                raise
        finally:
            if self._oci_projection is not None:
                projection = self._oci_projection
                self._oci_projection = None
                try:
                    projection.cleanup()
                except OSError:
                    logger.warning(
                        "Failed to remove the OCI composition projection.", exc_info=True
                    )
            if session.oci_work_copy is not None:
                copy = session.oci_work_copy
                session.oci_work_copy = None
                try:
                    copy.cleanup()
                except OSError:
                    logger.warning("Failed to remove the OCI working copy.", exc_info=True)
        if not session.coordinated:
            return
        cleanup_error = (
            ExecutionError(
                "Managed workspace cleanup is unconfirmed; retained workspace cannot be reused.",
                suggestion="Inspect and release the remaining owners before manual cleanup.",
            )
            if session.cleanup_uncertain
            else None
        )
        error = primary or cleanup_error
        self._terminal_write = True
        try:
            checkpoint_error = self._pending_checkpoint_error or (
                cleanup_error if primary is None else None
            )
            self._pending_checkpoint_error = None
            if checkpoint_error is not None and not self._explicit_terminal_failure:
                self._save_checkpoint_on_failure(checkpoint_error)
            pending = self._pending_terminal_event
            self._pending_terminal_event = None
            if primary is None and cleanup_error is not None:
                self._emit(
                    "workflow_failed",
                    {
                        "error_type": type(cleanup_error).__name__,
                        "message": str(cleanup_error),
                        "agent_name": self._current_agent_name,
                    },
                )
            elif pending is not None:
                self._emit(*pending)
        finally:
            self._terminal_write = False
            if session.owns_secrets and (self._registry is None or not session.managed):
                session.reset_secrets()
        if primary is None and error is not None:
            raise error

    def set_context(self, context: WorkflowContext) -> None:
        """Replace the engine's workflow context with a restored one.

        Used by the CLI resume path to inject context reconstructed from
        a checkpoint file.

        Workflow metadata (``workflow_dir``, ``workflow_file``, ``workflow_name``)
        is repopulated from the engine's ``workflow_path`` and ``config`` rather
        than the restored context. Restored contexts come from
        ``WorkflowContext.from_dict()``, which intentionally omits absolute path
        metadata to keep checkpoint files portable across machines and
        relocatable when workflows move. The engine, which knows the current
        path, is the source of truth.

        Args:
            context: A WorkflowContext restored via ``WorkflowContext.from_dict()``.
        """
        self.context = context
        self.context.bind_error_sources(self.config.failure_routes)
        self.context.bind_group_names(
            g.name for g in (*self.config.parallel, *self.config.for_each)
        )
        if self.workflow_path is not None:
            self.context.workflow_dir = str(Path(self.workflow_path).resolve().parent)
            self.context.workflow_file = str(Path(self.workflow_path).resolve())
        self.context.workflow_name = self.config.workflow.name
        self._sync_generation_annotation()

    def set_limits(self, limits: LimitEnforcer) -> None:
        """Replace the engine's limit enforcer with a restored one.

        Used by the CLI resume path to inject limits reconstructed from
        a checkpoint file.

        Args:
            limits: A LimitEnforcer restored via ``LimitEnforcer.from_dict()``.
        """
        self.limits = limits

    def _write_checkpoint(
        self,
        error: BaseException | None,
        trigger: CheckpointTrigger,
        *,
        snapshot: _CheckpointSnapshot | None = None,
    ) -> Path | None:
        """Serialize the current workflow state to a checkpoint file.

        Shared by the on-failure and periodic checkpoint paths. Collects the
        explicit ``session_key`` continuity maps (``claude-agent-sdk``) and the
        automatic-recovery records of the current step's unfinished
        invocations, and delegates to :meth:`CheckpointManager.save_checkpoint`,
        which never raises.

        Args:
            error: The exception that triggered the save, or ``None`` for a
                periodic checkpoint.
            trigger: ``"failure"``, ``"periodic"``, or ``"continuation"``.
            snapshot: Prepared next-generation state to persist instead of the
                live state (continuation boundary). Its session maps are empty:
                the new generation never resumes a previous generation's session.

        Returns:
            Path to the saved checkpoint, or ``None`` when no ``workflow_path``
            is set or saving failed.
        """
        if self._oci_files is not None and self._subworkflow_depth:
            # Only the root can resume the step that enters a packed child.
            return None
        if (
            self._execution_session.coordinated
            and trigger == "failure"
            and self._subworkflow_depth == 0
            and not self._terminal_write
        ):
            self._pending_checkpoint_error = error
            return None
        if not self._terminal_write and self._execution_session.sealed:
            return None
        if self.workflow_path is None:
            logger.debug("No workflow_path set; skipping checkpoint save")
            return None

        # Collect provider session state. Best-effort: a provider raising here
        # must not break the (failure or periodic) checkpoint save, so the
        # "never raises" contract holds for both paths. A new generation
        # (``snapshot``) starts without any provider session.
        copilot_session_ids: dict[str, str] | None = {}
        copilot_session_cwds: dict[str, str] | None = {}
        resume_sessions: list[dict[str, Any]] = []
        if snapshot is None:
            try:
                (
                    copilot_session_ids,
                    copilot_session_cwds,
                    records,
                ) = self._collect_provider_sessions()
                resume_sessions = [
                    record.to_dict()
                    for record in self._eligible_resume_records(records, self._current_agent_name)
                ]
            except Exception as exc:
                logger.warning(
                    "Failed to collect provider sessions for checkpoint (%s: %s)",
                    type(exc).__name__,
                    exc,
                )
                logger.debug("Session ID collection traceback", exc_info=True)
                copilot_session_ids = None
                copilot_session_cwds = None
                resume_sessions = []

        persistence = self._workspace_persistence()
        if self._dashboard_stop_handled and self._dashboard_stop_workspace is not None:
            identities, executed_backends = self._dashboard_stop_workspace
        else:
            identities = self._execution_session.workspace_identities()
            executed_backends = self._execution_session.executed_backends()
        interrupted = None
        if (
            persistence is not None
            and trigger == "failure"
            and self._current_agent_name is not None
        ):
            interrupted = {
                "name": self._current_agent_name,
                "status": "unknown",
                "attempt_id": self._in_flight_attempts.get(self._current_agent_name),
            }
        context = snapshot.context if snapshot is not None else self.context
        limits = snapshot.limits if snapshot is not None else self.limits
        current_agent = (
            snapshot.current_agent
            if snapshot is not None
            else (self._current_agent_name or "unknown")
        )
        # A loop-top save can precede consumption of a resumed activation.
        active_gate = self._active_gate_state() if snapshot is None else None
        if active_gate is not None and active_gate["step_name"] != current_agent:
            active_gate = None
        return CheckpointManager.save_checkpoint(
            workflow_path=self.workflow_path,
            context=context,
            limits=limits,
            current_agent=current_agent,
            error=error,
            inputs=context.workflow_inputs,
            copilot_session_ids=copilot_session_ids,
            copilot_session_cwds=copilot_session_cwds,
            provider_resume_sessions=resume_sessions,
            required_default_provider=(
                "apple"
                if self.oci_identity is None and self._provider_runtime.provider.name == "apple"
                else None
            ),
            system_metadata=self._system_metadata,
            service_metadata=self.config.workflow.metadata,
            instructions_preamble=self._instructions_preamble,
            run_id=self._run_id,
            event_log_path=self._run_context.log_file,
            trigger=trigger,
            working_dir_base=self._execution_session.working_dir_base,
            redactor=self._execution_session.redactor,
            workspace=(
                {
                    "policy": persistence,
                    "identities": {name: asdict(identity) for name, identity in identities.items()},
                    "executed_backends": sorted(executed_backends),
                }
                if persistence is not None
                else None
            ),
            resume_contract=(
                self._resume_contract(self._run_bundle)
                if persistence is not None or self.oci_identity is not None
                else None
            ),
            interrupted_step=interrupted,
            generation=context.generation if self._continuation_enabled else None,
            accounting=(
                snapshot.accounting if snapshot is not None else self._accounting_payload()
            ),
            workflow_source=self.oci_identity,
            active_gate=active_gate,
        )

    def _recovery_identity(
        self,
        step: str,
        *,
        iteration: int | None = None,
        member: str | None = None,
        item_key: str | None = None,
        item_index: int | None = None,
    ) -> InvocationIdentity | None:
        """Name a root step invocation for checkpoint session recovery.

        Sub-workflow engines restart from their entry point on resume, so their
        invocations are never eligible; nor is a run that cannot checkpoint.

        Args:
            step: The top-level step (agent, parallel group or for-each group).
            iteration: Iteration the invocation was dispatched in; defaults to
                the context's current iteration.
            member: Parallel member or for-each inline agent name.
            item_key: For-each item key.
            item_index: For-each item index.

        Returns:
            The identity, or ``None`` when the invocation is not recoverable.
        """
        if self._subworkflow_depth != 0 or self.workflow_path is None:
            return None
        return InvocationIdentity(
            workflow=self.config.workflow.name,
            generation=self.context.generation,
            step=step,
            iteration=self.context.current_iteration if iteration is None else iteration,
            member=member,
            item_key=item_key,
            item_index=item_index,
        )

    def _settle_invocation(self, identity: InvocationIdentity | None) -> None:
        """Mark an invocation finished so its session is never exported."""
        if identity is not None:
            self._settled_invocations.add(identity)

    def _restart_settled_invocation(self, identity: InvocationIdentity | None) -> None:
        """Retire a settled slot's session before its replacement can checkpoint."""
        if identity is None or identity not in self._settled_invocations:
            return
        _, _, records = self._collect_provider_sessions()
        for record in records:
            if record.identity == identity:
                self._retired_resume_records[(record.provider, identity)] = record
        self._settled_invocations.discard(identity)

    def _collect_provider_sessions(
        self,
    ) -> tuple[dict[str, str], dict[str, str], list[ResumeRecord]]:
        """Gather explicit continuity maps and automatic-recovery records.

        A provider with structured recovery (``get_resume_records``) exports
        only those records: its historical per-agent-name session map is never
        recovery state. Other providers contribute their explicit
        ``get_session_ids`` map. Each provider is isolated, so one that raises
        costs only its own sessions.

        Returns:
            The merged session map, the merged cwd map and every record.
        """
        providers: dict[str, Any] = {}
        records: list[ResumeRecord] = []
        if self._single_provider is not None:
            providers[type(self._single_provider).__name__] = self._single_provider
        elif self._registry is not None:
            for ptype, active in self._registry.get_active_providers().items():
                providers[ptype] = active
            # Restored records for providers not created yet must survive a
            # checkpoint written before those providers run.
            pending = getattr(self._registry, "pending_resume_records", None)
            if callable(pending):
                records.extend(pending())
        merged_ids: dict[str, str] = {}
        merged_cwds: dict[str, str] = {}
        for pname, provider in providers.items():
            try:
                get_records = getattr(provider, "get_resume_records", None)
                if callable(get_records):
                    records.extend(get_records())
                    continue
                if not hasattr(provider, "get_session_ids"):
                    continue
                merged_ids.update(provider.get_session_ids())
                if hasattr(provider, "get_session_cwds"):
                    merged_cwds.update(provider.get_session_cwds())
            except Exception as exc:
                logger.warning(
                    "Failed to collect session IDs from provider '%s' for "
                    "checkpoint; its sessions will not resume (%s: %s)",
                    pname,
                    type(exc).__name__,
                    exc,
                )
                logger.debug("Session ID collection traceback", exc_info=True)
        return merged_ids, merged_cwds, records

    def _eligible_resume_records(
        self, records: Iterable[ResumeRecord], current_agent: str | None
    ) -> list[ResumeRecord]:
        """Keep only records of ``current_agent``'s unfinished invocations.

        A record qualifies when it belongs to this root workflow and generation,
        to the step a resume re-runs, at the current iteration, and was not
        settled. A step that completed has already advanced the iteration, so
        an earlier visit of a same-named agent never qualifies.
        """
        if self._subworkflow_depth != 0 or current_agent is None:
            return []
        workflow = self.config.workflow.name
        eligible: dict[tuple[str, InvocationIdentity], ResumeRecord] = {}
        for record in records:
            identity = record.identity
            if (
                identity.workflow == workflow
                and identity.generation == self.context.generation
                and identity.step == current_agent
                and identity.iteration == self.context.current_iteration
                and identity.phase == PRIMARY_PHASE
                and identity not in self._settled_invocations
                and record != self._retired_resume_records.get((record.provider, identity))
            ):
                eligible[(record.provider, identity)] = record
        return list(eligible.values())

    def _restore_resume_records(self, checkpoint: CheckpointData, current_agent: str) -> None:
        """Hand the checkpoint's recoverable sessions to their providers.

        Invalid or redacted records never authorize reuse: they are dropped
        with a warning and the affected invocations start fresh sessions.
        """
        records, invalid = parse_records(
            getattr(checkpoint, "provider_resume_sessions", None), reject_marker=REDACTED_MARKER
        )
        if invalid:
            logger.warning(
                "Checkpoint has %d unusable provider session record(s) (malformed or "
                "redacted); the interrupted agents start fresh provider sessions",
                invalid,
            )
        eligible = self._eligible_resume_records(records, current_agent)
        if len(eligible) != len(records):
            logger.warning(
                "Ignoring %d provider session record(s) that do not belong to the "
                "resumed step %r; those agents start fresh provider sessions",
                len(records) - len(eligible),
                current_agent,
            )
        target = self._registry if self._registry is not None else self._single_provider
        restore = getattr(target, "restore_resume_records", None)
        if callable(restore):
            restore(eligible)
        elif eligible:
            logger.warning(
                "Provider cannot resume checkpoint sessions; %d interrupted "
                "invocation(s) start fresh sessions",
                len(eligible),
            )

    def _save_checkpoint_on_failure(self, error: BaseException) -> Path | None:
        """Attempt to save a checkpoint after a failure.

        This method never raises — on failure it logs a warning so the
        original error is not masked.

        Args:
            error: The exception that triggered the checkpoint save.
        """
        checkpoint_path = self._write_checkpoint(error, trigger="failure")
        # Only overwrite _last_checkpoint_path on a successful save, so a
        # failed failure-save doesn't discard a still-valid periodic checkpoint
        # path that resume instructions can point at.
        if checkpoint_path is not None:
            self._last_checkpoint_path = checkpoint_path
            self._emit(
                "checkpoint_saved",
                {
                    "path": str(checkpoint_path),
                    "agent_name": self._current_agent_name,
                    "error_type": type(error).__name__,
                    "trigger": "failure",
                    **(
                        {
                            "interrupted_step": {
                                "name": self._current_agent_name,
                                "status": "unknown",
                                "attempt_id": self._in_flight_attempts.get(
                                    self._current_agent_name
                                ),
                            }
                        }
                        if self._workspace_persistence() is not None
                        and self._current_agent_name is not None
                        else {}
                    ),
                },
            )
        return checkpoint_path

    @property
    def _periodic_checkpoints_active(self) -> bool:
        """True when periodic checkpointing applies: root engine, and opt-in.

        Sub-workflow engines never write periodic checkpoints (their state is
        re-run from scratch on resume), and the feature is off unless a
        ``runtime.checkpoint`` trigger is configured.
        """
        return self._subworkflow_depth == 0 and self.config.workflow.runtime.checkpoint.is_enabled

    def _periodic_checkpoint_due(self, now: float) -> bool:
        """Return True if a periodic checkpoint should be saved at *now*.

        ``every_agent`` fires at every boundary; otherwise ``every_seconds`` is
        a throttle measured from the last periodic save. The first save always
        fires (``_last_periodic_checkpoint_time`` is ``None``); the interval
        only throttles subsequent saves. Triggers are OR-combined.

        Args:
            now: Current ``time.monotonic()`` reading.
        """
        cfg = self.config.workflow.runtime.checkpoint
        if cfg.every_agent:
            return True
        if cfg.every_seconds is None:
            return False
        last = self._last_periodic_checkpoint_time
        return last is None or (now - last) >= cfg.every_seconds

    def _maybe_save_periodic_checkpoint(self) -> None:
        """Save a periodic checkpoint at a step boundary, if configured.

        Called at the top of the execution loop, where all prior step outputs
        are already committed to ``self.context`` and ``self._current_agent_name``
        is the step *about to run* — so a resume from this checkpoint re-runs
        exactly that step with all prior context restored (identical semantics
        to a failure checkpoint).

        Opt-in via ``runtime.checkpoint`` and **root engine only**: sub-workflow
        state is not independently resumable (the parent re-runs the child from
        scratch). The very first boundary of a fresh run is skipped (empty
        context). Never raises — a failed periodic save must not disrupt the
        running workflow; it is surfaced via a ``checkpoint_save_failed`` event
        instead, so a user relying on periodic checkpoints for recovery is not
        left silently without one. See issue #244.
        """
        if not self._periodic_checkpoints_active:
            return
        # Skip the first boundary of a fresh run (nothing executed yet). Resume
        # from a periodic checkpoint enters with current_iteration > 0, so its
        # first boundary is allowed.
        if self.limits.current_iteration == 0:
            return

        now = _time.monotonic()
        if not self._periodic_checkpoint_due(now):
            return

        # The whole save (write + emit + rotate) is wrapped so a failure in any
        # step is contained: a periodic checkpoint must never disrupt the run.
        try:
            checkpoint_path = self._write_checkpoint(None, trigger="periodic")
            if checkpoint_path is None:
                # save_checkpoint swallowed an error (or no workflow_path) and
                # returned None — surface it rather than silently continuing.
                self._record_periodic_checkpoint_failure(None)
                return

            self._last_checkpoint_path = checkpoint_path
            self._last_periodic_checkpoint_time = now
            self._periodic_checkpoint_failures = 0
            self._emit(
                "checkpoint_saved",
                {
                    "path": str(checkpoint_path),
                    "agent_name": self._current_agent_name,
                    "error_type": None,
                    "trigger": "periodic",
                },
            )
            if self.workflow_path is not None:
                identity = self.oci_identity
                CheckpointManager.rotate_periodic_checkpoints(
                    self.workflow_path,
                    self._run_context.run_id,
                    self.config.workflow.runtime.checkpoint.keep_last,
                    **({"oci_pin": identity.pinned_ref} if identity is not None else {}),
                )
        except Exception as exc:
            self._record_periodic_checkpoint_failure(exc)

    def _record_periodic_checkpoint_failure(self, error: Exception | None) -> None:
        """Record and surface a failed periodic checkpoint save (never raises).

        A failed periodic save is otherwise invisible — the run continues
        normally — which would silently deprive a recovery-reliant user of the
        checkpoints they opted into. Emit a structured ``checkpoint_save_failed``
        event (captured by the JSONL log and the dashboard, and surfaced on the
        console by the CLI subscriber) carrying a running ``consecutive_failures``
        count so consumers can escalate.

        Args:
            error: The exception raised during the save, or ``None`` when the
                save merely returned no path.
        """
        self._periodic_checkpoint_failures += 1
        logger.warning(
            "Periodic checkpoint save failed (%d consecutive)",
            self._periodic_checkpoint_failures,
            exc_info=error is not None,
        )
        self._emit(
            "checkpoint_save_failed",
            {
                "agent_name": self._current_agent_name,
                "trigger": "periodic",
                "error_type": type(error).__name__ if error is not None else None,
                "consecutive_failures": self._periodic_checkpoint_failures,
            },
        )

    def _cleanup_run_periodic_checkpoints(self) -> None:
        """Delete this run's periodic checkpoints at a terminal, non-resumable end.

        Periodic checkpoints are stale recovery points once the run has reached
        a terminal outcome that should not be resumed: a clean completion, or an
        explicit ``status: failed`` terminate (documented as non-resumable).
        Root engine only; best-effort. **Not** called on an unexpected failure,
        so periodic checkpoints remain alongside the failure checkpoint for
        diagnosis and resume if the run crashed.
        """
        if self._subworkflow_depth != 0 or self.workflow_path is None:
            return
        identity = self.oci_identity
        oci_scope = {"oci_pin": identity.pinned_ref} if identity is not None else {}
        if self._continuation_enabled:
            # Continuation checkpoints exist whether or not periodic
            # checkpointing is configured; clear both kinds for this run.
            CheckpointManager.cleanup_recovery_for_run(
                self.workflow_path, self._run_id, **oci_scope
            )
            if self._run_context.run_id and self._run_context.run_id != self._run_id:
                CheckpointManager.cleanup_periodic_for_run(
                    self.workflow_path, self._run_context.run_id, **oci_scope
                )
            return
        if not self._periodic_checkpoints_active:
            return
        CheckpointManager.cleanup_periodic_for_run(
            self.workflow_path,
            self._run_context.run_id,
            **oci_scope,
        )

    # ------------------------------------------------------------------
    # Continue-as-new (issue #669)
    # ------------------------------------------------------------------

    def _sync_generation_annotation(self) -> None:
        """Point the emitter's root-owned generation annotation at this context."""
        if not self._continuation_enabled or self._event_emitter is None:
            return
        set_generation = getattr(self._event_emitter, "set_generation", None)
        if callable(set_generation):
            set_generation(self.context.generation)

    def _provider_backed_agents(self) -> list[AgentDef]:
        """Every provider-backed agent, including for-each inline agents."""
        agents = [agent for agent in self.config.agents if isinstance(agent, AgentDef)]
        agents.extend(
            group.agent for group in self.config.for_each if isinstance(group.agent, AgentDef)
        )
        return agents

    @staticmethod
    def _provider_refusal(provider: Any) -> str | None:
        """Ask a provider instance whether it can reset for a new generation."""
        probe = getattr(provider, "generation_reset_refusal", None)
        if not callable(probe):
            return None
        refusal = probe()
        return refusal if isinstance(refusal, str) and refusal else None

    def _active_provider_reset_refusals(self) -> list[str]:
        """Refusals from provider instances already active in this run."""
        refusals: list[str] = []
        if self._registry is not None:
            probe = getattr(self._registry, "generation_reset_refusals", None)
            if callable(probe):
                found = probe()
                if isinstance(found, dict):
                    refusals.extend(f"provider '{name}': {why}" for name, why in found.items())
        elif self._single_provider is not None:
            refusal = self._provider_refusal(self._single_provider)
            if refusal is not None:
                refusals.append(refusal)
        return refusals

    def _continuation_scope_errors(self) -> list[str]:
        """Describe why this engine cannot take part in a continue-as-new run.

        Uses resolved placements and effective providers rather than profile
        names: retained workspaces, non-local placements (Docker, ACA), and
        providers that cannot reset their sessions are refused, and a
        sub-workflow may never route to ``$continue`` itself.
        """
        errors: list[str] = []
        config = self.config
        if self._subworkflow_depth and config.uses_continuation:
            sources = ", ".join(sorted({source for source, _ in config.continuation_routes}))
            errors.append(
                f"sub-workflow '{config.workflow.name}' routes to '$continue' from {sources}; "
                "continue-as-new is supported only in the root workflow"
            )
        if not self._continuation_local_only:
            return errors
        if config.workflow.workspace is not None:
            errors.append(
                "workflow.workspace (retained workspaces) cannot be combined with '$continue'"
            )
        for key, profile in self._execution_resolver.manifest.profiles.items():
            if profile.backend != "local":
                errors.append(
                    f"step '{key}' is placed on the '{profile.backend}' execution backend; "
                    "continue-as-new requires ordinary local execution"
                )
        for agent in self._provider_backed_agents():
            provider_type = self._provider_name_for(agent)
            if self._registry is not None:
                # Settings-aware and never instantiates: an external Copilot
                # runtime is refused here, before the first dispatch.
                supported = self._registry.supports_generation_reset(provider_type)
            elif self._single_provider is not None:
                # The instance itself answers below via generation_reset_refusal.
                supported = True
            else:
                try:
                    supported = get_capabilities(provider_type).generation_reset
                except Exception as exc:  # noqa: BLE001 - reported as a scope error
                    errors.append(f"agent '{agent.name}' provider '{provider_type}': {exc}")
                    continue
            if not supported:
                errors.append(
                    f"agent '{agent.name}' uses provider '{provider_type}', which cannot "
                    "reset its sessions for a new generation"
                )
        decision_steps = self._decision_steps()
        if decision_steps and self._registry is not None:
            # Decision steps run on the root provider even in a workflow with
            # no agents, so its reset support is checked here too.
            root = self._decision_root_provider_name()
            if not self._registry.supports_generation_reset(root):
                names = ", ".join(sorted({step.name for step in decision_steps}))
                errors.append(
                    f"decision step(s) {names} use the root provider '{root}', which cannot "
                    "reset its sessions for a new generation"
                )
        errors.extend(self._active_provider_reset_refusals())
        return errors

    def _enforce_failure_routes(self) -> None:
        """Refuse invalid ``on_failure`` targets and placements before dispatch.

        ``conductor run`` never calls the static validator, and a configuration
        built with ``model_copy`` skips the schema's own check, so the shared
        rules are enforced here too.

        Raises:
            ConfigurationError: If any ``on_failure`` declaration is invalid.
        """
        errors = on_failure_errors(self.config)
        if errors:
            raise ConfigurationError(
                "Invalid on_failure configuration:\n  - " + "\n  - ".join(errors),
                suggestion=(
                    "Declare on_failure only on sequential agents and route it to a "
                    "defined step, parallel group, for-each group, or '$end'."
                ),
            )

    def _enforce_continuation_scope(self) -> None:
        """Refuse an unsupported continue-as-new configuration before dispatch.

        ``conductor run`` never calls the static validator, so the restriction
        is enforced here too.

        Raises:
            ConfigurationError: If the run cannot honor continue-as-new.
        """
        if not (self._continuation_local_only or self.config.uses_continuation):
            return
        errors = self._continuation_scope_errors()
        if errors:
            raise ConfigurationError(
                "Continue-as-new ('$continue') is not supported for this run:\n  - "
                + "\n  - ".join(errors),
                suggestion=(
                    "Continuation supports only the root workflow on ordinary local "
                    "execution: remove workflow.workspace and Docker/ACA placements, "
                    "and keep '$continue' routes out of sub-workflows."
                ),
            )

    def restore_accounting(self, accounting: dict[str, Any] | None) -> None:
        """Restore cumulative usage and budget state from a checkpoint.

        Continuation-enabled checkpoints carry an ``accounting`` block so a
        resumed run keeps its lifetime cost and budget-warning state rather than
        silently resetting safeguards. ``None`` (legacy checkpoints) keeps the
        fresh-window defaults.

        Args:
            accounting: The checkpoint's ``accounting`` block, or ``None``.

        Raises:
            CheckpointError: If the block is malformed.
        """
        if accounting is None:
            return
        if (
            not isinstance(accounting, dict)
            or type(accounting.get("version")) is not int
            or accounting["version"] != ACCOUNTING_VERSION
        ):
            raise CheckpointError("Checkpoint accounting block is malformed or unsupported.")
        candidate = UsageTracker(pricing_overrides=self._build_pricing_overrides())
        try:
            candidate.restore(accounting.get("usage"))
            self.limits.restore_accounting_state(accounting.get("limits"))
        except ValueError as exc:
            raise CheckpointError(f"Checkpoint accounting block is malformed: {exc}") from exc
        self.usage_tracker = candidate
        self._accounting_restored = True

    def _accounting_payload(
        self,
        *,
        usage: dict[str, Any] | None = None,
        limits: LimitEnforcer | None = None,
    ) -> dict[str, Any] | None:
        """Build the checkpoint ``accounting`` block (continuation-enabled runs only)."""
        if not self._continuation_enabled:
            return None
        return {
            "version": ACCOUNTING_VERSION,
            "usage": usage if usage is not None else self.usage_tracker.to_dict(),
            "limits": (limits or self.limits).accounting_state(),
        }

    @staticmethod
    def _lifetime_usage_fields(usage: WorkflowUsage) -> dict[str, Any]:
        """Lifetime usage totals for a ``run_continued`` marker."""
        return {
            "input_tokens": usage.total_input_tokens,
            "output_tokens": usage.total_output_tokens,
            "total_tokens": usage.total_tokens,
            "cache_read_tokens": usage.total_cache_read_tokens,
            "cache_write_tokens": usage.total_cache_write_tokens,
            "cost_usd": usage.total_cost_usd,
            "execution_count": usage.execution_count,
            "unpriced_count": usage.unpriced_count,
            "billing": usage.billing.to_wire(),
        }

    async def _close_mcp_step_managers_strict(self) -> None:
        """Close pooled MCP step servers at a generation boundary, raising on failure."""
        managers = list(self._mcp_step_managers.items())
        failures: list[tuple[_McpStepPoolKey, BaseException]] = []
        cancellation: asyncio.CancelledError | None = None
        for key, manager in managers:
            try:
                if isinstance(manager, McpStepEntry):
                    await manager.aclose()
                else:
                    await manager.close(strict=True)
            except asyncio.CancelledError as exc:
                cancellation = exc
            except Exception as exc:  # noqa: BLE001 - collected and re-raised below
                failures.append((key, exc))
            else:
                self._mcp_step_managers.pop(key, None)
        remaining_servers = {key[0] for key in self._mcp_step_managers}
        for server_name in tuple(self._mcp_step_locks):
            if server_name not in remaining_servers:
                self._mcp_step_locks.pop(server_name)
        if cancellation is not None:
            raise cancellation
        if failures:
            names = ", ".join(sorted({key[0] for key, _ in failures}))
            raise ExecutionError(
                f"MCP step server cleanup failed at the generation boundary ({names}); "
                "the next generation was not started.",
                suggestion="Inspect the MCP server processes, then resume from the checkpoint.",
            ) from failures[0][1]

    async def _reset_generation_resources(self) -> None:
        """Reset the run's quiescent local provider and session resources.

        Backend leases, the run redactor, the root task, and registry
        configuration are preserved: the run is still live. Failures raise so
        the next generation never starts on uncertain state.
        """
        await self._close_mcp_step_managers_strict()
        if self._registry is not None:
            reset = getattr(self._registry, "reset_for_generation", None)
            if not callable(reset):
                raise ExecutionError(
                    "Provider registry cannot reset sessions for a new generation."
                )
            await reset()
        elif self._single_provider is not None:
            refusal = self._provider_refusal(self._single_provider)
            if refusal is not None:
                raise ExecutionError(refusal)
            reset = getattr(self._single_provider, "reset_for_generation", None)
            if not callable(reset):
                raise ExecutionError("Provider cannot reset sessions for a new generation.")
            result = reset()
            if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                await result
        self._execution_session.discard_completed_generation_views()
        self._settled_invocations.clear()
        self._retired_resume_records.clear()
        self._pricing_resolved.clear()
        self._pricing_locks.clear()
        self.usage_tracker.clear_provider_pricing()
        self._in_flight_attempts.clear()

    async def _follow_route(self, source: str, route_result: RouteResult) -> str:
        """Return the next step for a non-``$end`` route, continuing the run if asked.

        Every routable step and group passes through here, so a ``$continue``
        route is handled identically wherever it is selected.

        Args:
            source: The step or group whose route was selected.
            route_result: The selected route.

        Returns:
            The next step name: the route's target, or the entry point of the
            newly committed generation.
        """
        if route_result.target != CONTINUE_TARGET:
            return route_result.target
        return await self._continue_as_new(source, route_result.carried_inputs or {})

    async def _continue_as_new(self, source: str, carried: dict[str, Any]) -> str:
        """Commit a new generation of this run and return its entry point.

        Order matters: safeguards are checked and the candidate state is built
        against the completed generation; provider and session resources are
        reset; the boundary checkpoint is persisted (file-backed workflows);
        only then is the candidate state installed — synchronously, with no
        intervening await — and ``run_continued`` emitted.

        Args:
            source: The step or group whose route selected ``$continue``.
            carried: Rendered ``with:`` values of the selected route.

        Returns:
            The workflow entry point, to run as the new generation's first step.

        Raises:
            ExecutionError: If continuation is attempted outside the root or
                the boundary cannot be committed safely.
            MaxGenerationsError: If ``limits.max_generations`` is reached.
        """
        if self._subworkflow_depth != 0 or not self._continuation_enabled:
            raise ExecutionError(
                f"'{source}' routed to '$continue', but continue-as-new is supported only "
                "in the root workflow."
            )
        self.limits.check_timeout()
        self._check_budget()
        generation = self.context.generation
        limits_cfg = self.config.workflow.limits
        if limits_cfg.max_generations is not None and generation >= limits_cfg.max_generations:
            raise MaxGenerationsError(
                f"Workflow reached its generation ceiling ({limits_cfg.max_generations}); "
                f"'{source}' requested generation {generation + 1}",
                generation=generation,
                max_generations=limits_cfg.max_generations,
                current_agent=source,
            )

        entry_point = self.config.workflow.entry_point
        lifetime_usage = self._lifetime_usage_fields(self.usage_tracker.get_summary())
        lifetime_iterations = self.limits.total_iterations
        candidate_inputs = self.context.next_generation_inputs(carried)
        candidate_context = self.context.for_next_generation(candidate_inputs)
        candidate_limits = replace(
            self.limits, execution_history=list(self.limits.execution_history)
        )
        candidate_limits.reset_for_generation(limits_cfg.max_iterations)
        compacted = self.usage_tracker.to_dict()
        totals = UsageTracker()
        totals.restore(compacted)
        totals.compact_generation()
        candidate_usage = totals.to_dict()

        await self._reset_generation_resources()

        checkpoint_path: Path | None = None
        if self.workflow_path is not None:
            checkpoint_path = self._write_checkpoint(
                None,
                trigger="continuation",
                snapshot=_CheckpointSnapshot(
                    context=candidate_context,
                    limits=candidate_limits,
                    current_agent=entry_point,
                    accounting=self._accounting_payload(
                        usage=candidate_usage, limits=candidate_limits
                    ),
                ),
            )
            if checkpoint_path is None:
                raise CheckpointError(
                    f"Could not save the continuation checkpoint for generation "
                    f"{generation + 1}; the next generation was not started.",
                    suggestion="Check free space and permissions of the checkpoint directory.",
                )

        # Commit: synchronous from here to the marker so no await can observe
        # a half-installed generation.
        candidate_context.bind_error_sources(self.config.failure_routes)
        self.context = candidate_context
        self.limits = candidate_limits
        self.usage_tracker.compact_generation()
        self._resuming_questions = False
        self._gate_activation = None
        self._restored_gate_state = None
        self._current_agent_name = entry_point
        if checkpoint_path is not None:
            self._last_checkpoint_path = checkpoint_path
        self._sync_generation_annotation()
        self._emit(
            "run_continued",
            {
                "generation": candidate_context.generation,
                "previous_generation": generation,
                "from_agent": source,
                "entry_point": entry_point,
                "carried_inputs": sorted(carried),
                "max_generations": limits_cfg.max_generations,
                "lifetime_iterations": lifetime_iterations,
                "elapsed": self.limits.get_elapsed_time(),
                "checkpoint_path": str(checkpoint_path) if checkpoint_path else None,
                "lifetime_usage": lifetime_usage,
            },
        )
        if checkpoint_path is not None and self.workflow_path is not None:
            identity = self.oci_identity
            CheckpointManager.retain_latest_continuation(
                self.workflow_path,
                self._run_id,
                checkpoint_path,
                **({"oci_pin": identity.pinned_ref} if identity is not None else {}),
            )
        await asyncio.sleep(0)
        return entry_point

    def handle_dashboard_stop(self, message: str) -> Path | None:
        """Give a dashboard-cancelled run the same terminal treatment as an
        in-loop failure (issue #245).

        The web dashboard's Stop/Kill can cancel the engine task from the CLI
        wrapper (``conductor.cli.run._execute_with_stop_signal``) while an agent
        is mid-execution. That cancellation unwinds through the engine's
        ``except asyncio.CancelledError`` arm, which deliberately does *not*
        emit ``workflow_failed`` or save a checkpoint. Without this method the
        user would lose all progress with no checkpoint and no failure event.

        Called by the CLI *after* the cancelled engine task has been fully
        drained, so reading ``self.context`` / ``self._current_agent_name`` /
        ``self.limits`` is safe. Saves a best-effort checkpoint (resuming
        re-runs the in-flight agent, identical to the pause -> Kill path) and
        emits a single ``workflow_failed`` event flagged ``stopped_by_user`` so
        the dashboard can render a calm "Workflow Stopped" banner. When no
        checkpoint can be written, the event carries
        ``checkpoint_unavailable_reason`` instead so the UI/CLI can explain the
        absence (Expected #2 in the issue).

        Idempotent: the CLI only calls this when the engine task was genuinely
        *cancelled* (its own terminal ``except`` arms re-raise out of the engine
        and are handled separately by the wrapper). The ``_dashboard_stop_handled``
        flag is a defensive backstop against repeat or direct invocation: once
        this has run, it returns the recorded checkpoint path without emitting
        duplicate events. (It uses a dedicated flag rather than
        ``_last_checkpoint_path is not None`` because periodic checkpoints,
        issue #244, also set ``_last_checkpoint_path``.) Does not raise on the
        expected failure paths — ``_save_checkpoint_on_failure`` and ``_emit``
        (per-subscriber guarded) both swallow their own errors.

        Args:
            message: Human-readable reason for the stop. Used as the failure
                message and the checkpoint error.

        Returns:
            Path to the saved checkpoint, or ``None`` if none could be written.
        """
        if self._dashboard_stop_handled:
            return self._last_checkpoint_path
        self._dashboard_stop_handled = True

        error = ExecutionError(message)
        # Save first so the single ``workflow_failed`` event below reports the
        # outcome (path, or the reason none was written) atomically. This emits
        # ``checkpoint_saved`` on success; harmless here since the dashboard
        # reads the path inline from ``workflow_failed``.
        try:
            self._terminal_write = True
            checkpoint_path = self._save_checkpoint_on_failure(error)
        finally:
            self._terminal_write = False
            self._dashboard_stop_workspace = None
        if checkpoint_path is None and self._compute_workspace_retain("cancelled"):
            logger.warning(
                "Retained workspace for run %s has no current checkpoint; "
                "manual cleanup: docker volume rm conductor-ws-%s",
                self._run_id,
                self._run_id,
            )

        fail_data: dict[str, Any] = {
            "error_type": type(error).__name__,
            "message": message,
            "agent_name": self._current_agent_name,
            "stopped_by_user": True,
        }
        if checkpoint_path is not None:
            fail_data["checkpoint_path"] = str(checkpoint_path)
        else:
            fail_data["checkpoint_unavailable_reason"] = (
                "no workflow file is associated with this run"
                if self.workflow_path is None
                else "the checkpoint could not be written"
            )
        self._terminal_write = True
        try:
            self._emit("workflow_failed", fail_data)
        finally:
            self._terminal_write = False

        return checkpoint_path

    def _get_top_level_agent_names(self) -> list[str]:
        """Return names of top-level agents (excluding parallel/for-each nested agents).

        Used by the interrupt handler to populate the list of agents available
        for "skip to agent".

        Returns:
            List of top-level agent names.
        """
        return [a.name for a in self.config.agents]

    async def _suspend_listener(self) -> None:
        """Suspend the keyboard listener before interactive stdin prompts."""
        if self._keyboard_listener is not None:
            await self._keyboard_listener.suspend()

    async def _resume_listener(self) -> None:
        """Resume the keyboard listener after interactive stdin prompts."""
        if self._keyboard_listener is not None:
            await self._keyboard_listener.resume()

    async def _run_questions_step(self, agent: QuestionsStepDef) -> dict[str, Any]:
        """Present a set of questions to a human and collect their answers.

        Runs the whole cursor loop inside one engine step (issue #376).

        Partial answers are committed to the workflow context after every
        response, so a checkpoint taken while the node is parked on a human —
        a dashboard stop, Ctrl-C, or an unhandled failure — already carries
        them and a resumed run continues at the right question. They live in
        the node's ordinary context entry, which ``WorkflowContext.to_dict()``
        already serializes. Note a *periodic* checkpoint cannot fire here: it
        is taken at the top of the execution loop, which this step has not
        returned to.

        Args:
            agent: The questions node definition.

        Returns:
            The node output (see ``executor/questions.py::build_output``).

        Raises:
            ExecutionError: If the question source cannot be resolved or an
                entry is malformed.
        """
        agent_context = self.context.get_for_template()

        def _render(text: str) -> str:
            return self.renderer.render(text, agent_context)

        if agent.source:
            raw = self._resolve_array_reference(agent.source)
            definitions = questions_mod.coerce_questions(raw, agent_name=agent.name)
            trusted = False
        else:
            definitions = list(agent.questions or [])
            trusted = True

        order = questions_mod.resolve_questions(
            definitions, render=_render, agent_name=agent.name, trusted=trusted
        )

        intro: str | None = None
        if agent.prompt:
            intro = linkify_markdown(_render(agent.prompt), base_dir=self._workflow_dir)

        # Resume support: prior answers for this node survive in context.
        # Consumed once, so a later loop-back re-asks instead of replaying —
        # question ids default to positional q1..qN, so a new question set
        # would otherwise silently inherit the previous pass's answers.
        records: dict[str, questions_mod.AnswerRecord] = {}
        if self._resuming_questions:
            self._resuming_questions = False
            prior = self.context.agent_outputs.get(agent.name)
            if isinstance(prior, dict):
                records = self._restore_question_records(prior, order)

        # Under the `fail` policy a non-empty question set is refused before it is
        # presented; an empty one needs no human and completes normally below.
        if order and self.gate_policy == "fail":
            raise HumanGatePolicyError(
                f"Questions node '{agent.name}' needs answers from a human",
                gate_name=agent.name,
                prompt="\n".join(([intro] if intro else []) + [f"- {q.text}" for q in order]),
            )

        # The timed activation exists (and its fallback is checked against
        # the questions still unresolved after restore) before anything is
        # published. --skip-gates and an empty set never wait, so they never
        # render a timeout either.
        activation: _GateActivation | None = None
        self._gate_activation = None
        if order and not self.gate_handler.skip_gates:
            activation = self._open_questions_activation(agent, order, records, agent_context)
        else:
            # Nothing will wait, so a resumed activation for this step is spent.
            self._take_restored_gate("questions", agent.name)
        self._gate_activation = activation

        # Emitted before the empty-set early return below, so a node whose
        # source resolved to [] still completes on the dashboard instead of
        # sitting at 'pending' forever.
        self._emit(
            "questions_presented",
            {
                "agent_name": agent.name,
                "total": len(order),
                "prompt": intro,
                "questions": [
                    {"id": q.id, "text": q.text, "hint": q.hint, "choices": q.choices}
                    for q in order
                ],
                **(activation.event_fields() if activation is not None else {}),
            },
        )

        if not order:
            output = questions_mod.build_output(records, order, questions_mod.OUTCOME_COMPLETED)
            self._emit(
                "questions_completed",
                {
                    "agent_name": agent.name,
                    "outcome": output["outcome"],
                    **_answer_counts(output),
                },
            )
            return output

        # --skip-gates must not auto-select a suggested answer: those come from
        # the upstream agent, so recording one would feed invented human input
        # back as real. Skipping honestly is the only safe automation.
        if self.gate_policy == "skip":
            for question in order:
                records.setdefault(
                    question.id,
                    questions_mod.AnswerRecord.for_skip(question),
                )
            output = questions_mod.build_output(
                records, order, questions_mod.OUTCOME_SKIPPED_REMAINING
            )
            self._emit(
                "questions_completed",
                {"agent_name": agent.name, "outcome": output["outcome"], **_answer_counts(output)},
            )
            return output

        outcome, timed_out = await self._run_questions_loop(
            agent, order, records, intro, activation=activation
        )
        output = questions_mod.build_output(
            records, order, outcome, timed_out=timed_out if activation is not None else None
        )
        completed: dict[str, Any] = {
            "agent_name": agent.name,
            "outcome": outcome,
            **_answer_counts(output),
        }
        if activation is not None:
            completed["activation_id"] = activation.activation_id
            completed["resolved_by"] = output["resolved_by"]
        self._emit("questions_completed", completed)
        return output

    async def _run_questions_loop(
        self,
        agent: QuestionsStepDef,
        order: list[questions_mod.ResolvedQuestion],
        records: dict[str, questions_mod.AnswerRecord],
        intro: str | None,
        *,
        activation: _GateActivation | None = None,
    ) -> tuple[questions_mod.QuestionsOutcome, bool]:
        """Drive the question cursor until the user finishes, skips, or aborts.

        One deadline covers the whole step: every presentation (answers,
        Back, rejected input, the review) shares ``activation``.

        Args:
            agent: The questions node definition.
            order: Resolved questions in presentation order.
            records: Answer store, mutated in place so partial progress
                survives even if this raises.
            intro: Optional rendered node-level intro.
            activation: The timed activation, when the step has a timeout.

        Returns:
            The terminal outcome and whether the timeout produced it.
        """
        cursor = 0
        # Resume at the first unanswered question rather than restarting.
        while cursor < len(order) and order[cursor].id in records:
            cursor += 1

        nav = questions_mod.NavFlags.resolve(agent)
        presentation = 0
        rejection: str | None = None

        # A resumed activation keeps its deadline, never its presentation identities.
        token = uuid.uuid4().hex[:12]

        def _next_prompt_id() -> str:
            return f"{agent.name}:{token}:{presentation}"

        while True:
            answered = sum(1 for r in records.values() if not r.skipped)
            skipped = sum(1 for r in records.values() if r.skipped)
            presentation += 1

            # Past the last question: confirm before finishing, so Back stays
            # reachable from the final question.
            at_review = cursor >= len(order)
            if at_review:
                # The review exists solely to keep Back reachable from the last
                # question; with Back disabled it would be a pointless extra
                # click, so finish immediately.
                if not nav.back:
                    return questions_mod.OUTCOME_COMPLETED, False
                gate_prompt = questions_mod.build_review_prompt(
                    agent, records, order, nav=nav, prompt_id=_next_prompt_id()
                )
            else:
                gate_prompt = questions_mod.build_prompt(
                    agent,
                    order[cursor],
                    nav=nav,
                    cursor=cursor,
                    total=len(order),
                    answered=answered,
                    skipped=skipped,
                    prompt_id=_next_prompt_id(),
                    intro=intro,
                    rejection=rejection,
                )

                def _validate_question_response(
                    response: GateResponse,
                    question: questions_mod.ResolvedQuestion = order[cursor],
                    pending: tuple[questions_mod.ResolvedQuestion, ...] = tuple(order[cursor:]),
                ) -> str | None:
                    if response.value == questions_mod.NAV_SKIP_ALL:
                        blocking = [q for q in pending if q.required and q.default is None]
                        if blocking:
                            return (
                                f"{len(blocking)} required question(s) still need an answer "
                                "and cannot be skipped."
                            )
                    elif response.value == questions_mod.NAV_SKIP:
                        if question.required and question.default is None:
                            return "This question is required and cannot be skipped."
                    elif response.value == questions_mod.FREE_TEXT:
                        text = response.additional_input.get(questions_mod.FREE_TEXT_FIELD, "")
                        if question.required and not text.strip():
                            return "This question is required; please provide an answer."
                    return None

                gate_prompt = replace(gate_prompt, validate_response=_validate_question_response)
            rejection = None
            if activation is not None:
                gate_prompt = replace(gate_prompt, timeout=activation.gate_timeout())
                activation.target = _GATE_REVIEW_TARGET if at_review else order[cursor].id
                activation.question_identity = json.dumps(
                    {
                        "questions": [asdict(question) for question in order],
                        "navigation": asdict(nav),
                        "choices": [asdict(choice) for choice in gate_prompt.choices],
                        "intro": intro,
                    },
                    sort_keys=True,
                )
                self._validate_restored_question_selection(
                    activation, gate_prompt, order[cursor:] if not at_review else []
                )

            await self._suspend_listener()
            prepared = self._prepare_gate_channels(gate_prompt, step_type="questions")
            try:
                # Reuse the gate response channel rather than adding a second
                # one: the progress header and nav controls travel inside the
                # prompt and choices. The client still had to learn prompt_id,
                # since a questions node presents repeatedly under one name.
                self._emit(
                    "gate_presented",
                    {
                        "agent_name": agent.name,
                        "options": [c.value for c in gate_prompt.choices],
                        "option_details": [
                            {
                                "label": c.label,
                                "value": c.value,
                                "route": "",
                                "prompt_for": c.prompt_for,
                                "multiline": c.multiline,
                            }
                            for c in gate_prompt.choices
                        ],
                        "prompt": gate_prompt.prompt,
                        "prompt_id": gate_prompt.prompt_id,
                        "step_type": "questions",
                        **(activation.event_fields() if activation is not None else {}),
                    },
                )
                response = await self._resolve_human_prompt(gate_prompt)
            finally:
                # Synchronous, before the await below, so an accepted answer is
                # kept for the checkpoint even if cancellation lands there.
                self._release_gate_channels(prepared)
                await self._resume_listener()

            timed_out = response.resolved_by == "timeout"

            # Close the gate the emit above opened. A questions node reuses
            # `gate_presented` (see the comment on that emit) but used to
            # stop there, so every consumer of the event stream was left
            # holding a gate that never closed -- a `human_gate` a few
            # hundred lines below always paired the two. Any reader that
            # tracks "is this run waiting on a human" by these events (the
            # Fleet Manager's run summary, the dashboard) showed the run as
            # parked at a question it had already answered, for the rest of
            # the run.
            if timed_out:
                assert activation is not None  # noqa: S101 — only timed prompts time out
                choose = cast("questions_mod.TimeoutChoice", activation.fallback_choose)
                # The review screen already holds an answer or skip for every
                # question, so expiring there finishes with them unchanged.
                outcome = questions_mod.apply_timeout_fallback(
                    choose, order, records, agent_name=agent.name
                )
                self._store_questions_progress(agent, records, order)
                self._emit_gate_timed_out(gate_prompt, activation, step_type="questions")

            self._emit(
                "gate_resolved",
                {
                    "agent_name": agent.name,
                    "selected_option": response.value,
                    "route": "",
                    "additional_input": response.additional_input,
                    "prompt_id": gate_prompt.prompt_id,
                    "step_type": "questions",
                    "resolved_by": response.resolved_by,
                },
            )
            if activation is not None:
                # This presentation's answer is processed below, synchronously.
                activation.selected = None

            if timed_out:
                return outcome, True

            if response.value == questions_mod.NAV_FINISH:
                return questions_mod.OUTCOME_COMPLETED, False

            if response.value == questions_mod.NAV_BACK:
                # Back is only offered from question 2 onward and at the review;
                # a duplicate or late click could still deliver it at cursor 0,
                # where decrementing is a no-op and the pop would silently
                # discard an answer the user already gave.
                if cursor == 0:
                    continue
                # Clear the answer being revisited so the resume scan above and
                # the "answered" counter both reflect reality.
                cursor -= 1
                records.pop(order[cursor].id, None)
                self._store_questions_progress(agent, records, order)
                if activation is not None:
                    # The revisited question is unresolved again, so the
                    # fallback must still be able to settle it.
                    self._check_questions_fallback(agent, activation, order, records)
                continue

            if response.value == questions_mod.NAV_ABORT:
                return questions_mod.OUTCOME_ABORTED, False

            if response.value == questions_mod.NAV_SKIP_ALL:
                # Skip-all must honour `required` too, or it is a one-click
                # bypass of the per-question check below and `required` means
                # nothing. The user can still answer, or abort when enabled.
                blocking = [q for q in order[cursor:] if q.required and q.default is None]
                if blocking:
                    rejection = (
                        f"{len(blocking)} required question(s) still need an answer "
                        "and cannot be skipped."
                    )
                    self._emit(
                        "questions_answer_rejected",
                        {
                            "agent_name": agent.name,
                            "question_id": blocking[0].id,
                            "reason": rejection,
                        },
                    )
                    continue
                for remaining in order[cursor:]:
                    records.setdefault(
                        remaining.id,
                        questions_mod.AnswerRecord.for_skip(remaining),
                    )
                self._store_questions_progress(agent, records, order)
                return questions_mod.OUTCOME_SKIPPED_REMAINING, False

            if at_review:
                # build_review_prompt offers only Finish/Back/Abort, all handled
                # above, so this is unreachable today. Fail loudly rather than
                # falling through — order[cursor] would IndexError here, and
                # silently re-presenting would hide a future choice added to
                # the review without a matching handler.
                raise AssertionError(
                    f"Unhandled review response {response.value!r} for '{agent.name}'"
                )

            question = order[cursor]
            if response.value == questions_mod.NAV_SKIP:
                if question.required and question.default is None:
                    rejection = "This question is required and cannot be skipped."
                    self._emit(
                        "questions_answer_rejected",
                        {
                            "agent_name": agent.name,
                            "question_id": question.id,
                            "reason": rejection,
                        },
                    )
                    continue
                records[question.id] = questions_mod.AnswerRecord.for_skip(question)
            elif response.value == questions_mod.FREE_TEXT:
                text = response.additional_input.get(questions_mod.FREE_TEXT_FIELD, "").strip()
                if question.required and not text:
                    rejection = "This question is required; please provide an answer."
                    self._emit(
                        "questions_answer_rejected",
                        {
                            "agent_name": agent.name,
                            "question_id": question.id,
                            "reason": rejection,
                        },
                    )
                    continue
                records[question.id] = questions_mod.AnswerRecord(
                    id=question.id,
                    question=question.text,
                    answer=text,
                    source="free_text",
                )
            else:
                records[question.id] = questions_mod.AnswerRecord(
                    id=question.id,
                    question=question.text,
                    answer=response.value,
                    source="choice",
                )

            self._emit(
                "questions_answered",
                {
                    "agent_name": agent.name,
                    "question_id": question.id,
                    "cursor": cursor,
                    "total": len(order),
                    "source": records[question.id].source,
                    "skipped": records[question.id].skipped,
                },
            )
            self._store_questions_progress(agent, records, order)
            cursor += 1

    def _store_questions_progress(
        self,
        agent: QuestionsStepDef,
        records: dict[str, questions_mod.AnswerRecord],
        order: list[questions_mod.ResolvedQuestion],
    ) -> None:
        """Commit partial answers to context so a checkpoint captures them.

        Args:
            agent: The questions node definition.
            records: Answers collected so far.
            order: All questions, in presentation order.
        """
        # Assign directly rather than via ``store``: this fires after every
        # answer, and ``store`` appends to execution_history and bumps
        # current_iteration, which would leak N entries into downstream
        # prompts, the interrupt panel, and the dashboard's synthetic replay.
        # The main loop's single ``store`` remains the node's one history entry.
        self.context.agent_outputs[agent.name] = questions_mod.build_output(
            records, order, questions_mod.OUTCOME_IN_PROGRESS
        )

    @staticmethod
    def _restore_question_records(
        prior: dict[str, Any],
        order: list[questions_mod.ResolvedQuestion],
    ) -> dict[str, questions_mod.AnswerRecord]:
        """Rebuild answer records from a resumed node's stored output.

        A record is kept only when both its id **and** its question text still
        match. Ids default to positional ``q1..qN``, so matching on id alone
        would re-attach an old answer to a different question whenever the
        workflow was edited or an upstream agent produced a different set —
        the common case, not an exotic one. Every drop is logged, because a
        silently unanswered question is asked again while a silently
        *misattached* one never is.

        Args:
            prior: The node's previously stored output.
            order: The current resolved questions.

        Returns:
            Restored answer records keyed by question id.
        """
        current = {q.id: q.text for q in order}
        restored: dict[str, questions_mod.AnswerRecord] = {}
        for item in prior.get("items", []):
            if not isinstance(item, dict):
                continue
            item_id = item.get("id")
            if item_id not in current:
                logger.info(
                    "Dropping restored answer %r: that question is no longer in the set.",
                    item_id,
                )
                continue
            if item.get("question") != current[item_id]:
                logger.warning(
                    "Dropping restored answer for %r: the question text changed since "
                    "the checkpoint (was %r, now %r). It will be asked again.",
                    item_id,
                    item.get("question"),
                    current[item_id],
                )
                continue
            # Validate against the literal set: a hand-edited or partially
            # written checkpoint must not smuggle an unknown source through to
            # the dashboard, and `skipped` is derived from it.
            source = item.get("source")
            if source not in _ANSWER_SOURCES:
                logger.warning(
                    "Restored answer %r has unknown source %r; treating it as skipped.",
                    item_id,
                    source,
                )
                source = "skipped"
            restored[item_id] = questions_mod.AnswerRecord(
                id=item_id,
                question=item.get("question", ""),
                answer=None if source == "skipped" else item.get("answer"),
                source=source,
                timed_out=item.get("timed_out") is True,
            )
        return restored

    async def _handle_gate_with_web(
        self,
        agent: HumanGateStepDef,
        agent_context: dict[str, Any],
        *,
        activation: _GateActivation | None = None,
        on_present: Callable[[GatePrompt], None] | None = None,
    ) -> GateResult:
        """Handle a ``human_gate``, mapping the shared prompt back onto routes.

        Thin adapter over :meth:`_resolve_human_prompt`, which owns the
        environment policy. Routing stays here because it is a workflow-graph
        concern that the shared interaction layer deliberately knows nothing
        about.

        Args:
            agent: The human_gate agent definition.
            agent_context: Current workflow context for template rendering.
            activation: The timed activation, when the gate has a timeout.
            on_present: Publishes the prompt (``gate_presented``). Called
                after the response channels are open, so no response can
                arrive for a prompt the dashboard does not know about yet.

        Returns:
            GateResult with the selected option, route, and any additional
            input.

        Raises:
            HumanGateError: If the gate has no options, if bg mode is active
                with no web dashboard attached, or if the response value
                matches no declared option.
        """
        from conductor.exceptions import HumanGateError

        if not agent.options:
            raise HumanGateError(
                f"Human gate '{agent.name}' has no options defined",
                suggestion="Add 'options' list to the human_gate agent",
            )

        gate_prompt = self.gate_handler.build_gate_prompt(
            agent, agent_context, base_dir=self._workflow_dir
        )
        gate_prompt = replace(
            gate_prompt,
            prompt_id=self._new_prompt_id(agent.name),
            timeout=activation.gate_timeout() if activation is not None else None,
        )
        prepared = self._prepare_gate_channels(gate_prompt, step_type="human_gate")
        try:
            if on_present is not None:
                on_present(gate_prompt)
            response = await self._resolve_human_prompt(gate_prompt)
        finally:
            self._release_gate_channels(prepared)

        if response.resolved_by == "timeout":
            self._emit_gate_timed_out(
                gate_prompt,
                activation,
                step_type="human_gate",
                extra={
                    "selected_option": response.value,
                    "additional_input": response.additional_input,
                },
            )

        selected = option_for_value(agent, response.value)
        return GateResult(
            selected_option=selected,
            route=selected.route,
            additional_input=response.additional_input,
            resolved_by=response.resolved_by,
            prompt_id=gate_prompt.prompt_id,
        )

    # ------------------------------------------------------------------
    # Gate timeouts and response arbitration
    # ------------------------------------------------------------------

    def _inherit_gate_timing(self, child: WorkflowEngine) -> None:
        """Share the gate wall clock with a child engine (one time base per run).

        Only timing is shared: a child's gate activation lives on the child
        and is never written into this engine's checkpoint.
        """
        child._gate_clock = self._gate_clock
        child._gate_poll_interval = self._gate_poll_interval

    @staticmethod
    def _new_prompt_id(name: str) -> str:
        """Return a fresh presentation token, unique across runs and resumes."""
        return f"{name}:{uuid.uuid4().hex[:12]}"

    def _render_gate_after(
        self, after: Any, context: dict[str, Any], step_name: str
    ) -> float | None:
        """Render and parse a gate's ``timeout.after`` (``None`` = disabled).

        Raises:
            ExecutionError: If the rendered value is malformed, negative or
                not finite.
        """
        raw = after
        if isinstance(after, str) and is_jinja_template(after):
            raw = self.renderer.render(after, context)
        try:
            return resolve_gate_timeout_seconds(raw)
        except ValueError as exc:
            raise ExecutionError(
                f"Gate '{step_name}' has an invalid timeout: {exc}",
                suggestion=(
                    "Use seconds or a duration such as '90s', '30m' or '2h'; an empty "
                    "value or 0 disables the timeout."
                ),
            ) from exc

    def _take_restored_gate(self, step_kind: str, step_name: str) -> dict[str, Any] | None:
        """Consume the resumed activation if it belongs to this exact step."""
        state = self._restored_gate_state
        self._restored_gate_state = None
        if state is None:
            return None
        if state["step_kind"] == step_kind and state["step_name"] == step_name:
            return state
        logger.info(
            "Not restoring the timed activation of '%s' at '%s'.",
            state["step_name"],
            step_name,
        )
        return None

    @staticmethod
    def _activation_from_state(
        state: dict[str, Any], *, description: str, fallback_label: str | None
    ) -> _GateActivation:
        return _GateActivation(
            step_kind=state["step_kind"],
            step_name=state["step_name"],
            activation_id=state["activation_id"],
            deadline=float(state["deadline"]),
            after_seconds=float(state["after_seconds"]),
            fallback_choose=state["fallback_choose"],
            fallback_input=dict(state["fallback_input"]),
            description=description,
            fallback_label=fallback_label,
            restored_selected=state.get("selected"),
        )

    def _open_human_gate_activation(
        self, agent: HumanGateStepDef, context: dict[str, Any]
    ) -> _GateActivation | None:
        """Create (or restore) the timed activation of a ``human_gate``.

        Renders ``after`` and the fallback text now, before the gate is
        published, so a bad value fails the step instead of a later timeout.
        """
        restored = self._take_restored_gate("human_gate", agent.name)
        if restored is not None:
            option = option_for_value(agent, restored["fallback_choose"])
            return self._activation_from_state(
                restored,
                description=f'selects "{option.label}"',
                fallback_label=option.label,
            )
        policy = agent.timeout
        if policy is None:
            return None
        seconds = self._render_gate_after(policy.after, context, agent.name)
        if seconds is None:
            return None
        option = option_for_value(agent, policy.choose)
        fallback_input = {
            key: self.renderer.render(text, context)
            for key, text in (policy.additional_input or {}).items()
        }
        if option.prompt_for and set(fallback_input) != {option.prompt_for}:
            raise ExecutionError(
                f"Gate '{agent.name}' times out to option {option.value!r}, which asks for "
                f"'{option.prompt_for}', but timeout.additional_input does not supply it",
                suggestion=f"Set timeout.additional_input.{option.prompt_for}.",
            )
        return _GateActivation(
            step_kind="human_gate",
            step_name=agent.name,
            activation_id=uuid.uuid4().hex,
            deadline=self._gate_clock() + seconds,
            after_seconds=seconds,
            fallback_choose=policy.choose,
            fallback_input=fallback_input,
            description=f'selects "{option.label}"',
            fallback_label=option.label,
        )

    def _open_questions_activation(
        self,
        agent: QuestionsStepDef,
        order: list[questions_mod.ResolvedQuestion],
        records: dict[str, questions_mod.AnswerRecord],
        context: dict[str, Any],
    ) -> _GateActivation | None:
        """Create (or restore) the single timed activation of a ``questions`` step.

        The fallback must be viable for the questions still unresolved after
        partial progress was restored, before anyone is asked to wait.

        Raises:
            ExecutionError: If the timeout is invalid or its fallback cannot
                settle an unresolved question.
        """
        restored = self._take_restored_gate("questions", agent.name)
        if restored is not None:
            choose = restored["fallback_choose"]
            activation = self._activation_from_state(
                restored,
                description=questions_mod.describe_timeout_fallback(choose),
                fallback_label=None,
            )
        else:
            policy = agent.timeout
            if policy is None:
                return None
            seconds = self._render_gate_after(policy.after, context, agent.name)
            if seconds is None:
                return None
            activation = _GateActivation(
                step_kind="questions",
                step_name=agent.name,
                activation_id=uuid.uuid4().hex,
                deadline=self._gate_clock() + seconds,
                after_seconds=seconds,
                fallback_choose=policy.choose,
                fallback_input={},
                description=questions_mod.describe_timeout_fallback(policy.choose),
            )
        self._check_questions_fallback(agent, activation, order, records)
        return activation

    @staticmethod
    def _validate_restored_question_selection(
        activation: _GateActivation,
        gate_prompt: GatePrompt,
        remaining: list[questions_mod.ResolvedQuestion],
    ) -> None:
        selected = activation.restored_selected
        if selected is None:
            return
        if selected["resolved_by"] == "timeout":
            return

        def incompatible(detail: str) -> CheckpointError:
            return CheckpointError(
                f"Checkpoint active_gate selected answer is incompatible with questions "
                f"step '{activation.step_name}': {detail}",
                suggestion="Resume from another checkpoint, or start a fresh run.",
            )

        if (
            selected.get("selected_target") != activation.target
            or selected.get("selected_question") != activation.question_identity
        ):
            raise incompatible("the question text, choices or navigation changed")
        value = selected["selected_value"]
        choice = next((choice for choice in gate_prompt.choices if choice.value == value), None)
        if choice is None:
            raise incompatible(f"{value!r} is not offered by the restored prompt")
        expected_input = {choice.prompt_for} if choice.prompt_for else set()
        if set(selected["selected_input"]) != expected_input:
            raise incompatible("the selected option's input fields do not match")
        if remaining:
            question = remaining[0]
            if (
                value == questions_mod.FREE_TEXT
                and question.required
                and not selected["selected_input"][questions_mod.FREE_TEXT_FIELD].strip()
            ):
                raise incompatible("the required question has no answer")
            skipped = remaining if value == questions_mod.NAV_SKIP_ALL else [question]
            if value in (questions_mod.NAV_SKIP, questions_mod.NAV_SKIP_ALL) and any(
                question.required and question.default is None for question in skipped
            ):
                raise incompatible("a required question cannot be skipped")

    @staticmethod
    def _check_questions_fallback(
        agent: QuestionsStepDef,
        activation: _GateActivation,
        order: list[questions_mod.ResolvedQuestion],
        records: dict[str, questions_mod.AnswerRecord],
    ) -> None:
        choose = cast("questions_mod.TimeoutChoice", activation.fallback_choose)
        blockers = questions_mod.timeout_fallback_blockers(choose, order, records)
        if blockers:
            raise ExecutionError(
                questions_mod.timeout_fallback_error(choose, blockers, agent_name=agent.name),
                suggestion=(
                    "Give every such question an explicit 'default' (option order and "
                    "labels never count as one), or change timeout.choose."
                ),
            )

    def _emit_gate_timed_out(
        self,
        gate_prompt: GatePrompt,
        activation: _GateActivation | None,
        *,
        step_type: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        """Emit the one ``gate_timed_out`` event of an activation."""
        timeout = gate_prompt.timeout
        self._emit(
            "gate_timed_out",
            {
                "agent_name": gate_prompt.name,
                "step_type": step_type,
                "prompt_id": gate_prompt.prompt_id,
                "activation_id": timeout.activation_id if timeout is not None else None,
                "deadline": timeout.deadline if timeout is not None else None,
                "choose": activation.fallback_choose if activation is not None else None,
                "description": timeout.description if timeout is not None else None,
                **(extra or {}),
            },
        )

    def _active_gate_state(self) -> dict[str, Any] | None:
        """Checkpoint form of the open timed activation, if any."""
        activation = self._gate_activation
        if activation is not None:
            return activation.to_state()
        return copy.deepcopy(self._restored_gate_state)

    def _validate_restored_gate(self, raw: Any, current_agent_name: str) -> dict[str, Any]:
        """Validate a checkpoint's ``active_gate`` before it is trusted.

        Malformed or incompatible state is rejected rather than silently
        treated as "no deadline", which would turn a timed gate into an
        unbounded wait.

        Raises:
            CheckpointError: If the state is malformed or does not match the
                resumed step.
        """

        def _bad(detail: str) -> CheckpointError:
            return CheckpointError(
                f"Checkpoint active_gate is invalid: {detail}",
                suggestion=(
                    "Resume from another checkpoint, or start a fresh run of the workflow."
                ),
            )

        def _number(value: Any) -> bool:
            return (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(value)
            )

        def _str_map(value: Any) -> bool:
            return isinstance(value, dict) and all(
                isinstance(k, str) and isinstance(v, str) for k, v in value.items()
            )

        if not isinstance(raw, dict):
            raise _bad("expected an object")
        if not isinstance(raw.get("activation_id"), str) or not raw["activation_id"]:
            raise _bad("missing activation_id")
        kind = raw.get("step_kind")
        if not isinstance(kind, str) or kind not in _GATE_STEP_KINDS:
            raise _bad(f"unknown step_kind {kind!r}")
        name = raw.get("step_name")
        if name != current_agent_name:
            raise _bad(
                f"it belongs to step {name!r} but the checkpoint resumes at {current_agent_name!r}"
            )
        if not _number(raw.get("deadline")):
            raise _bad("deadline must be a finite number")
        if not _number(raw.get("after_seconds")) or raw["after_seconds"] <= 0:
            raise _bad("after_seconds must be a positive number")
        if not isinstance(raw.get("fallback_choose"), str):
            raise _bad("missing fallback_choose")
        if not _str_map(raw.get("fallback_input")):
            raise _bad("fallback_input must map field names to text")
        selected = raw.get("selected")
        if selected is not None:
            if not isinstance(selected, dict):
                raise _bad("selected must be an object")
            resolved_by = selected.get("resolved_by")
            if not isinstance(resolved_by, str) or resolved_by not in _GATE_WINNER_CHANNELS:
                raise _bad(f"unknown selected.resolved_by {resolved_by!r}")
            if not isinstance(selected.get("selected_value"), str):
                raise _bad("selected.selected_value must be text")
            if not isinstance(selected.get("selected_label"), str):
                raise _bad("selected.selected_label must be text")
            if not _str_map(selected.get("selected_input")):
                raise _bad("selected.selected_input must map field names to text")
            target = selected.get("selected_target")
            if target is not None and not isinstance(target, str):
                raise _bad("selected.selected_target must be text")
            if not _number(selected.get("accepted_at")):
                raise _bad("selected.accepted_at must be a finite number")
            if resolved_by == "timeout":
                if selected["accepted_at"] != raw["deadline"]:
                    raise _bad("a timeout must be accepted exactly at the deadline")
            elif selected["accepted_at"] >= raw["deadline"]:
                raise _bad("a human answer must be accepted before the deadline")
            if (
                kind == "questions"
                and resolved_by != "timeout"
                and not isinstance(selected.get("selected_question"), str)
            ):
                raise _bad("selected.selected_question must identify the question")

        step = next((a for a in self.config.agents if a.name == name), None)
        if kind == "human_gate":
            if not isinstance(step, HumanGateStepDef):
                raise _bad(f"step {name!r} is no longer a human_gate")
            values = {o.value for o in step.options or []}
            if raw["fallback_choose"] not in values:
                raise _bad(f"fallback {raw['fallback_choose']!r} is no longer an option")
            fallback = option_for_value(step, raw["fallback_choose"])
            fallback_fields = {fallback.prompt_for} if fallback.prompt_for else set()
            if set(raw["fallback_input"]) != fallback_fields:
                raise _bad("fallback_input does not match the fallback option's input fields")
            if selected is not None and selected["resolved_by"] != "timeout":
                if selected["selected_value"] not in values:
                    raise _bad(f"selected {selected['selected_value']!r} is no longer an option")
                option = option_for_value(step, selected["selected_value"])
                selected_fields = {option.prompt_for} if option.prompt_for else set()
                if set(selected["selected_input"]) != selected_fields:
                    raise _bad("selected_input does not match the selected option's input fields")
        else:
            if not isinstance(step, QuestionsStepDef):
                raise _bad(f"step {name!r} is no longer a questions step")
            if raw["fallback_choose"] not in ("recommended", "skip_all"):
                raise _bad(f"unknown questions fallback {raw['fallback_choose']!r}")
        return raw

    def _prepare_gate_channels(
        self, gate_prompt: GatePrompt, *, step_type: str
    ) -> _PreparedGate | None:
        """Open the response channels for one presentation before publishing it.

        Creates the single-winner resolver and registers it with the web
        dashboard, so a dashboard or HTTP response can only target a prompt
        that already accepts it. ``--skip-gates`` opens nothing.
        """
        if self.gate_handler.skip_gates and gate_prompt.auto_select is not None:
            return None
        activation = self._gate_activation
        if activation is not None and activation.step_name != gate_prompt.name:
            activation = None
        timeout = gate_prompt.timeout
        resolver = GateResolver(
            prompt_id=gate_prompt.prompt_id,
            deadline=timeout.deadline if timeout is not None else None,
            activation_id=timeout.activation_id if timeout is not None else None,
            clock=self._gate_clock,
            poll_interval=self._gate_poll_interval,
        )
        registration: GateRegistration | None = None
        if self._web_dashboard is not None:

            def _submit(msg: Mapping[str, object]) -> GateSubmitOutcome:
                return self._accept_web_submission(gate_prompt, resolver, msg)

            registration = GateRegistration(
                agent_name=gate_prompt.name,
                prompt_id=gate_prompt.prompt_id,
                submit=_submit,
                subworkflow_path=[
                    self._execution_session.redactor.scrub(part)
                    for part in self._dashboard_context_path
                ],
                timed=timeout is not None,
                deadline=timeout.deadline if timeout is not None else None,
                activation_id=timeout.activation_id if timeout is not None else None,
                step_type=step_type,
                timeout=(
                    {
                        "choose": activation.fallback_choose if activation else None,
                        "choose_label": timeout.fallback_label,
                        "description": timeout.description,
                        "after_seconds": activation.after_seconds if activation else None,
                    }
                    if timeout is not None
                    else None
                ),
            )
            self._web_dashboard.register_gate(registration)
        prepared = _PreparedGate(
            prompt_id=gate_prompt.prompt_id,
            resolver=resolver,
            registration=registration,
            activation=activation,
        )
        if activation is not None:
            activation.resolver = resolver
        self._prepared_gate = prepared
        return prepared

    def _release_gate_channels(self, prepared: _PreparedGate | None) -> None:
        """Close a presentation's channels, keeping any winner for the checkpoint.

        Synchronous on purpose: it runs before any ``await`` in the caller's
        cleanup, so a cancellation there cannot lose an accepted response.
        """
        if prepared is None:
            return
        prepared.resolver.close()
        if self._web_dashboard is not None and prepared.registration is not None:
            self._web_dashboard.unregister_gate(prepared.registration)
        activation = prepared.activation
        if activation is not None and activation.resolver is prepared.resolver:
            winner = prepared.resolver.winner
            if winner is not None and winner.channel != "restored":
                activation.selected = _selected_state(
                    winner, activation.target, activation.question_identity
                )
            activation.resolver = None
        if self._prepared_gate is prepared:
            self._prepared_gate = None

    def _accept_web_submission(
        self,
        gate_prompt: GatePrompt,
        resolver: GateResolver,
        msg: Mapping[str, object],
    ) -> GateSubmitOutcome:
        """Validate a dashboard/HTTP response and claim it at ingress.

        Never raises: an invalid response is refused with a reason instead of
        failing the workflow, and the gate stays open.
        """
        selected_value = msg.get("selected_value")
        choice = next((c for c in gate_prompt.choices if c.value == selected_value), None)
        if choice is None:
            return GateSubmitOutcome(
                False,
                422,
                f"Gate response value {selected_value!r} does not match any option "
                f"for gate '{gate_prompt.name}'",
            )
        additional_input = self._coerce_additional_input(msg.get("additional_input"), choice)
        if (
            gate_prompt.timeout is not None
            and choice.prompt_for
            and choice.prompt_for not in additional_input
        ):
            return GateSubmitOutcome(
                False,
                422,
                f"Option {choice.value!r} needs '{choice.prompt_for}' text. Submit the choice "
                "together with its text; only a complete submission counts before the deadline.",
            )
        prompt_id = msg.get("prompt_id")
        result = resolver.claim(
            GateSubmission(
                channel="web",
                value=choice.value,
                label=choice.label,
                additional_input=additional_input,
                prompt_id=prompt_id if isinstance(prompt_id, str) else gate_prompt.prompt_id,
            )
        )
        if result.accepted:
            return GateSubmitOutcome(True, 200)
        return GateSubmitOutcome(False, 409, result.message)

    async def _resolve_human_prompt(self, gate_prompt: GatePrompt) -> GateResponse:
        """Resolve one human prompt, choosing CLI / web / race per environment.

        Resolution policy (issue #286, extending the #198/#202 max-iterations
        gate fix in ``_resolve_max_iterations_gate``):

        - ``--skip-gates`` with an ``auto_select``: resolved immediately,
          before any input channel is chosen (web-only/background included).
        - No web dashboard + not bg mode + no timeout: the plain CLI prompt,
          unchanged. This covers plain foreground runs and non-TTY stdin
          without a dashboard (e.g. piped input, tests).
        - No web dashboard + bg mode (the dashboard failed to start in a
          ``--web-bg`` child): neither input source can be used safely, so
          raise ``HumanGateError``.
        - Otherwise every available channel races through one
          :class:`~conductor.gate_resolution.GateResolver`: the terminal (when
          stdin is a usable TTY, or there is no dashboard), the dashboard and
          HTTP responses (claimed at ingress by the web server), and the
          deadline when the prompt is timed. The first complete submission
          wins; a terminal read that loses is stopped cooperatively so no
          reader is left competing for stdin. A parked web-only gate is
          ended by the outer ``_execute_with_stop_signal`` kill path (issue
          #245).

        Args:
            gate_prompt: The prompt to resolve.

        Returns:
            GateResponse from whichever channel won; ``resolved_by`` names it.

        Raises:
            HumanGateError: If bg mode is active and no web dashboard is
                attached (the dashboard failed to start in ``--web-bg``).
            HumanGatePolicyError: Under the ``fail`` gate policy, always.

        The gate policy is applied first: ``fail`` never waits, and ``skip``
        auto-selects before any (web-only, background) wait path is chosen.
        """
        if self.gate_policy == "fail":
            raise HumanGatePolicyError(
                f"Human prompt '{gate_prompt.name}' needs a human decision",
                gate_name=gate_prompt.name,
                prompt=gate_prompt.prompt,
            )
        if self.gate_handler.skip_gates and gate_prompt.auto_select is not None:
            return self.gate_handler.auto_select_response(gate_prompt)

        if self._web_dashboard is None and self._bg_mode:
            from conductor.exceptions import HumanGateError

            raise HumanGateError(
                f"Cannot resolve human_gate '{gate_prompt.name}': no web dashboard is "
                "available and stdin cannot be prompted in background mode.",
                suggestion=(
                    "Restart with --web in the foreground, or resolve the gate "
                    "with `conductor gate respond` once the dashboard is reachable."
                ),
                gate_name=gate_prompt.name,
            )

        if self._web_dashboard is None and gate_prompt.timeout is None:
            # Foreground (or non-TTY without a dashboard): the only channel.
            response = await self.gate_handler.prompt(gate_prompt)
            return replace(response, resolved_by=response.resolved_by or "terminal")

        prepared = self._prepared_gate
        owned = prepared is None or prepared.prompt_id != gate_prompt.prompt_id
        if owned:
            prepared = self._prepare_gate_channels(gate_prompt, step_type="human_gate")
        assert prepared is not None  # noqa: S101 — skip-gates returned above
        try:
            return await self._await_gate_winner(gate_prompt, prepared)
        finally:
            if owned:
                self._release_gate_channels(prepared)

    async def _await_gate_winner(
        self, gate_prompt: GatePrompt, prepared: _PreparedGate
    ) -> GateResponse:
        """Race the terminal, the dashboard and the deadline for one prompt."""
        resolver = prepared.resolver
        activation = prepared.activation
        if activation is not None and activation.restored_selected is not None:
            selected = activation.restored_selected
            activation.restored_selected = None
            if selected.get("selected_target") == activation.target:
                activation.selected = selected
                resolver.resolve_restored(
                    GateSubmission(
                        channel="timeout" if selected["resolved_by"] == "timeout" else "restored",
                        value=selected["selected_value"],
                        label=selected["selected_label"],
                        additional_input=dict(selected["selected_input"]),
                        prompt_id=gate_prompt.prompt_id,
                        accepted_at=float(selected["accepted_at"]),
                    )
                )
            else:
                logger.info(
                    "Discarding the restored answer for '%s': it was for a different prompt.",
                    gate_prompt.name,
                )

        dashboard = self._web_dashboard
        cli_usable = not self._bg_mode and (dashboard is None or sys.stdin.isatty())
        terminal_task: asyncio.Task[None] | None = None
        if cli_usable and resolver.winner is None:
            terminal_task = asyncio.create_task(
                self._terminal_gate_arm(replace(gate_prompt, cooperative_input=True), resolver),
                name="gate_cli",
            )
        waiter = asyncio.create_task(resolver.wait(), name="gate_wait")
        pending: set[asyncio.Task[Any]] = {waiter}
        if terminal_task is not None:
            pending.add(terminal_task)
        try:
            while True:
                done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if waiter in done:
                    winner = waiter.result()
                    break
                assert terminal_task is not None  # noqa: S101
                pending.discard(terminal_task)
                error = terminal_task.exception()
                if error is not None:
                    if isinstance(error, EOFError) and (
                        dashboard is not None or gate_prompt.timeout is not None
                    ):
                        self.gate_handler.console.print(
                            "Terminal input closed; waiting for the dashboard or the timeout."
                            if dashboard is not None
                            else "Terminal input closed; waiting for the timeout."
                        )
                    else:
                        raise error
                terminal_task = None
        finally:
            resolver.close()
            leftovers = [t for t in (waiter, terminal_task) if t is not None and not t.done()]
            for task in leftovers:
                task.cancel()
            if leftovers:
                # Waits for the terminal reader to stop and release stdin.
                cleanup_results = await asyncio.gather(*leftovers, return_exceptions=True)
                for result in cleanup_results:
                    if isinstance(result, BaseException) and not isinstance(
                        result, asyncio.CancelledError
                    ):
                        raise result

        if winner.channel == "timeout":
            if cli_usable:
                self.gate_handler.announce_timeout(gate_prompt)
            timeout = gate_prompt.timeout
            return GateResponse(
                value=(timeout.fallback_value or "") if timeout is not None else "",
                label=(timeout.fallback_label or "") if timeout is not None else "",
                additional_input=dict(timeout.fallback_input) if timeout is not None else {},
                prompt_id=gate_prompt.prompt_id,
                resolved_by="timeout",
            )
        return GateResponse(
            value=winner.value,
            label=winner.label,
            additional_input=dict(winner.additional_input),
            prompt_id=gate_prompt.prompt_id,
            resolved_by=winner.channel,
        )

    async def _terminal_gate_arm(self, gate_prompt: GatePrompt, resolver: GateResolver) -> None:
        """Ask on the terminal and claim the answer once it is complete."""
        claimed = False

        def _claim(response: GateResponse) -> None:
            nonlocal claimed
            if (
                gate_prompt.validate_response is not None
                and gate_prompt.validate_response(response) is not None
            ):
                return
            result = resolver.claim(
                GateSubmission(
                    channel="terminal",
                    value=response.value,
                    label=response.label,
                    additional_input=response.additional_input,
                    prompt_id=gate_prompt.prompt_id,
                )
            )
            claimed = True
            if not result.accepted and result.reason != "expired":
                self.gate_handler.announce_rejected(gate_prompt, result.message)

        response = await self.gate_handler.prompt(replace(gate_prompt, on_submit=_claim))
        if not claimed:
            _claim(response)

    @staticmethod
    def _coerce_additional_input(raw: Any, choice: GateChoice) -> dict[str, str]:
        """Normalize a client's ``additional_input`` into a field mapping.

        ``conductor gate respond --input`` sends a bare string, which used to
        be dropped on the floor: for a ``human_gate`` that lost an occasional
        ``prompt_for``, but for a ``questions`` node free text *is* the primary
        answer, so the operator's typed answer vanished and the CLI still
        printed success. A string is mapped onto the selected choice's declared
        field instead. Values are stringified because the payload is untrusted:
        a JSON number would otherwise reach ``.strip()`` and raise mid-node.

        Args:
            raw: The client-supplied value.
            choice: The choice that was selected.

        Returns:
            A field-name to text mapping, empty when there is nothing to carry.
        """
        if isinstance(raw, dict):
            return {str(k): str(v) for k, v in raw.items()}
        if isinstance(raw, str) and raw and choice.prompt_for:
            return {choice.prompt_for: raw}
        if raw is not None and not isinstance(raw, (dict, str)):
            logger.warning(
                "Discarding additional_input of unsupported type %s for choice %r",
                type(raw).__name__,
                choice.value,
            )
        return {}

    # ------------------------------------------------------------------
    # Interrupt support
    # ------------------------------------------------------------------

    async def _check_interrupt(self, current_agent_name: str) -> InterruptResult | None:
        """Check for a pending interrupt and handle it if present.

        If the interrupt event is set, clears it, builds an output preview
        from the last stored output, and delegates to the InterruptHandler
        for user interaction.

        In web mode (dashboard connected), the interrupt is consumed
        silently — the provider-level racing handles the actual pause/resume
        flow, so the between-agent check just needs to clear the stale flag.

        Args:
            current_agent_name: Name of the agent that just completed
                (or the next agent about to run).

        Returns:
            InterruptResult if an interrupt was handled, None otherwise.
        """
        if self._interrupt_event is None or not self._interrupt_event.is_set():
            return None

        # Clearing here is safe because is_set() above is the only consumer
        # within this method; the unwind path raised below does NOT re-check
        # the event before reaching the parent engine. If a future change
        # adds a between-agent recheck after the InterruptError catch, this
        # clear must move to AFTER the raise to preserve interrupt visibility.
        # Issue #145 (S2).
        self._interrupt_event.clear()

        # In web mode, the interrupt was already handled at the provider level
        # (partial output → _handle_web_pause). Consume the stale flag silently.
        # EXCEPTION: in subworkflows (depth > 0), propagate the interrupt so it
        # unwinds the child engine back to the parent, stopping the workflow.
        if self._web_dashboard is not None:
            if self._subworkflow_depth > 0:
                raise InterruptError(agent_name=current_agent_name)
            return None

        # Build output preview from last stored output
        last_output = self.context.get_latest_output()
        last_output_preview: str | None = None
        if last_output is not None:
            try:
                # ``ensure_ascii=False`` so the preview shows real non-ASCII
                # text instead of \uXXXX escapes (issue #356).
                preview = json.dumps(last_output, indent=2, default=str, ensure_ascii=False)
                last_output_preview = preview[:500]
            except (TypeError, ValueError):
                last_output_preview = str(last_output)[:500]

        return await self._prompt_for_interrupt(current_agent_name, last_output_preview)

    async def _prompt_for_interrupt(self, step_name: str, preview: str | None) -> InterruptResult:
        """Collect a decision for an already observed interrupt."""
        await self._suspend_listener()
        try:
            return await self._interrupt_handler.handle_interrupt(
                current_agent=step_name,
                iteration=self.context.current_iteration,
                last_output_preview=preview,
                available_agents=self._get_top_level_agent_names(),
                accumulated_guidance=list(self.context.user_guidance),
            )
        finally:
            await self._resume_listener()

    async def _handle_interrupt_result(
        self,
        result: InterruptResult,
        current_agent_name: str,
    ) -> str:
        """Apply the result of an interrupt interaction.

        Args:
            result: The InterruptResult from the handler.
            current_agent_name: The current agent name (for error context).

        Returns:
            The next agent name to execute (may be unchanged, or a skip target).

        Raises:
            InterruptError: If the user selected "stop workflow".
        """
        match result.action:
            case InterruptAction.CONTINUE:
                if result.guidance:
                    self.add_user_guidance(result.guidance, source="interrupt")
                return current_agent_name
            case InterruptAction.SKIP:
                return result.skip_target or current_agent_name
            case InterruptAction.STOP:
                raise InterruptError(agent_name=current_agent_name)
            case InterruptAction.CANCEL:
                return current_agent_name

    def _may_repeat_apple_tools(self, step_name: str) -> bool:
        """Retrying a group also repeats members that finished before the interrupt."""
        if not self._apple_tools_enabled:
            return False
        parallel = self._find_parallel_group(step_name)
        for_each = self._find_for_each_group(step_name)
        if parallel is not None:
            members = [self._find_agent(name) for name in parallel.agents]
        elif for_each is not None:
            members = [for_each.agent]
        else:
            members = [self._find_agent(step_name)]
        return any(
            isinstance(member, AgentDef)
            and member.tools != []
            and self._provider_name_for(member) == "apple"
            for member in members
        )

    async def _resume_interrupted_step(self, step_name: str, *, retrying: bool = True) -> str:
        """Pause an interrupted step that has no result to accept."""
        # The step runs again from here, so its dropped spend must still fit.
        self._check_budget()
        if self._interrupt_event is not None:
            self._interrupt_event.clear()
        pause = await self._handle_web_pause(
            step_name,
            None,
            require_fresh_decision=retrying and self._may_repeat_apple_tools(step_name),
        )
        if pause.handled and pause.reason in ("resume", "guidance"):
            if self._interrupt_event is not None:
                self._interrupt_event.clear()
            return step_name
        if self._web_dashboard is None:
            decision = await self._prompt_for_interrupt(step_name, None)
            if decision.explicit_resume or decision.action in (
                InterruptAction.CONTINUE,
                InterruptAction.SKIP,
            ):
                return await self._handle_interrupt_result(decision, step_name)
        raise InterruptError(agent_name=step_name)

    async def _handle_web_pause(
        self,
        agent_name: str,
        partial_output: AgentOutput | None,
        *,
        require_fresh_decision: bool = False,
    ) -> WebPauseOutcome:
        """Handle a mid-agent interrupt when the web dashboard is connected.

        Emits an ``agent_paused`` event and waits for the user to click
        Resume or Kill in the dashboard, or to submit guidance (issue #400).
        If all browser clients disconnect while waiting, the wait resolves
        with ``reason="disconnect"`` (no ``agent_resumed`` is emitted):
        whether that means auto-resume (the LLM path) or park as a
        resumable stop (an interrupted ``type: mcp`` call) is the caller's
        decision.

        Args:
            agent_name: The name of the interrupted agent.
            partial_output: The partial output from the interrupted agent.
                ``None`` for a provider-free step (an interrupted ``type:
                mcp`` call produces no partial content) — the pause preview
                is then a fixed placeholder, never step data.
            require_fresh_decision: Keep queued guidance for the retry, but
                only a new submission or Resume may authorize that retry.

        Returns:
            A :class:`WebPauseOutcome`. ``handled=True`` means the pause was
            resolved here, with ``reason`` saying how: ``resume`` / ``guidance``
            are explicit user decisions, ``disconnect`` means every browser
            client went away mid-pause (NOT a resume decision — the
            ``agent_resumed`` event is deliberately not emitted on that arm;
            the caller emits it only if it actually resumes). ``handled=False``
            (``reason="unavailable"``) covers two distinct cases the caller
            branches on separately: a dashboard is attached but has no
            connected clients, or no dashboard is attached at all (fall
            through to the CLI interactive handler, ``_handle_partial_output``).

        Raises:
            InterruptError: If the user chose Kill (``POST /api/kill``).
        """
        if self._web_dashboard is None or not self._web_dashboard.has_connections():
            return WebPauseOutcome(False, [], reason="unavailable")

        if partial_output is None:
            preview = "(no partial output available for this step)"
        else:
            try:
                # ``ensure_ascii=False`` so the preview shows real non-ASCII
                # text instead of \uXXXX escapes (issue #356).
                preview = json.dumps(
                    partial_output.content, indent=2, default=str, ensure_ascii=False
                )[:500]
            except (TypeError, ValueError):
                preview = str(partial_output.content)[:500]

        resume_event = self._web_dashboard.resume_event
        kill_event = self._web_dashboard.kill_event
        disconnect_event = self._web_dashboard.disconnect_event

        # Clear stale signals before publishing the new pause.
        resume_event.clear()
        kill_event.clear()
        disconnect_event.clear()

        # Arm before publishing the pause. Do not clear the shared guidance
        # event: ordinary pauses still consume already queued text (#400).
        guidance_event = (
            self._guidance.next_submission if require_fresh_decision else self._guidance.event
        )
        self._emit(
            "agent_paused",
            {"agent_name": agent_name, "partial_content": preview},
        )
        logger.info("Agent '%s' paused — waiting for dashboard resume", agent_name)

        resume_task = asyncio.create_task(resume_event.wait())
        kill_task = asyncio.create_task(kill_event.wait())
        disconnect_task = asyncio.create_task(disconnect_event.wait())
        guidance_task = asyncio.create_task(guidance_event.wait())
        tasks = {resume_task, kill_task, disconnect_task, guidance_task}

        # In subworkflows, also watch the interrupt_event so that a second
        # Stop click while paused will stop the workflow without requiring
        # the user to first Resume then wait for the next between-agent check.
        #
        # INTENTIONAL ROOT-vs-SUBWORKFLOW ASYMMETRY:
        # At root depth, we deliberately do NOT subscribe to interrupt_event
        # here — pause is exited only by Resume or Kill. Inside a sub-workflow
        # we DO subscribe so a single Stop click cleanly unwinds the child
        # engine back to the parent (Stop-during-pause is otherwise a no-op
        # because the partial-output handler owns the only between-agent
        # interrupt check, and the sub-engine is currently sitting in this
        # pause loop instead of stepping through its main loop).
        #
        # Pre-clearing interrupt_event below means a Stop click that lands
        # *between* clear() and the asyncio.create_task() below is silently
        # discarded — but a Stop click that lands during the wait is honored.
        # That window is tiny (microseconds), and the alternative (not
        # clearing) would carry a stale Stop signal from a prior pause cycle
        # into this one. We accept the narrow race in favor of correctness
        # across cycles. See PR #113 review thread for the discussion.
        stop_task = None
        if self._subworkflow_depth > 0 and self._interrupt_event is not None:
            self._interrupt_event.clear()
            stop_task = asyncio.create_task(self._interrupt_event.wait())
            tasks.add(stop_task)

        # If any event was set between clear() and task creation, the task
        # will already be done — no need to wait, but we still fall through
        # to the normal done/pending handling below.
        try:
            done, pending = await asyncio.wait(
                tasks,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await t
        except BaseException:
            # BaseException (not Exception): asyncio.CancelledError derives
            # from BaseException specifically so broad except blocks don't
            # accidentally absorb cancellation — if this coroutine itself
            # gets cancelled while awaiting asyncio.wait (e.g. a Kill on a
            # nested sub-workflow branch), we still need to clean up the
            # sibling wait-arm tasks rather than leaving them for the GC.
            for t in tasks:
                if not t.done():
                    t.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await t
            raise

        if kill_task in done or (require_fresh_decision and kill_event.is_set()):
            raise InterruptError(agent_name=agent_name)

        # Stop-while-paused in a subworkflow: treat as interrupt
        if stop_task is not None and stop_task in done:
            if self._interrupt_event is not None:
                self._interrupt_event.clear()
            raise InterruptError(agent_name=agent_name)

        if guidance_task in done or (require_fresh_decision and resume_task in done):
            texts = self._guidance.drain()
            # Concurrent for-each branches share one GuidanceChannel and all
            # wake on the same broadcast asyncio.Event, but drain() is
            # destructive — only the first caller to reach this line gets
            # the queued text; a sibling branch woken by the same submission
            # can find texts == [] here. Only report guidance as applied
            # (and re-execute with it) when this call actually drained
            # something; otherwise fall through to the plain-resume path
            # below so we don't emit a misleading with_guidance=True for a
            # branch that received no new information (issue #400 review).
            if texts:
                for text in texts:
                    # guidance_applied fires before agent_resumed so an
                    # observer sees the correction land before the agent
                    # starts running.
                    self.add_user_guidance(text, source="dashboard")
                # Clear resume_event too: if a Resume click raced in alongside
                # the guidance submission, leaving it set would falsely skip
                # the next legitimate pause cycle.
                resume_event.clear()
                self._emit("agent_resumed", {"agent_name": agent_name, "with_guidance": True})
                logger.info("Agent '%s' resumed with guidance — re-executing", agent_name)
                return WebPauseOutcome(
                    True, texts, reason="guidance" if guidance_task in done else "resume"
                )
            if self._apple_tools_enabled and partial_output is None and resume_task not in done:
                # A sibling consumed this broadcast. It did not authorize a
                # second attempt at this workflow's interrupted operation.
                return WebPauseOutcome(False, [], reason="unavailable")

        if disconnect_task in done and resume_task not in done:
            # Deliberately NO agent_resumed on this arm: whether the
            # interrupted work is actually re-executed is the caller's
            # decision — the LLM path auto-resumes (and emits the event
            # there), while an interrupted mcp call is parked as a resumable
            # stop, where a resumed event would be a lie. Disconnecting is
            # not a resume decision. An explicit Resume click completed in
            # the same wait batch WINS over the disconnect and takes the
            # shared resume path below: the user made the decision, the lost
            # client is incidental.
            logger.info(
                "All dashboard clients disconnected while '%s' was paused",
                agent_name,
            )
            resume_event.clear()
            return WebPauseOutcome(True, [], reason="disconnect")

        # Clear resume_event after consumption so a stale signal from a
        # double-click or prior API call doesn't skip the next legitimate pause.
        resume_event.clear()

        self._emit("agent_resumed", {"agent_name": agent_name, "with_guidance": False})
        logger.info("Agent '%s' resumed — re-executing", agent_name)
        return WebPauseOutcome(True, [], reason="resume")

    async def _send_guidance_followup(
        self,
        agent: AgentDef,
        executor: AgentExecutor,
        guidance_text: str,
        realm: AgentRealm | None = None,
    ) -> AgentOutput | None:
        """Send guidance as a follow-up to an interrupted Copilot session.

        Lifted out of ``_handle_partial_output`` so both the CLI interactive
        interrupt path and the dashboard/``conductor guide`` pause path share
        one copy. Only Copilot supports resuming a paused session with a
        follow-up message; other providers return ``None`` so the caller
        falls back to a full re-execution with guidance appended to the
        prompt.

        Args:
            agent: The agent whose session may be resumable.
            executor: The executor (and provider) the agent ran under.
            guidance_text: The guidance text to send as a follow-up.

        Returns:
            The follow-up ``AgentOutput`` if the provider had an interrupted
            session to resume, else ``None``.
        """
        from conductor.providers.copilot import CopilotProvider

        provider = executor.provider
        if isinstance(provider, CopilotProvider):
            session = provider.get_interrupted_session()
            if session is not None:
                if realm is not None and realm.binding is not None:
                    self._mark_local_workspace_dispatch(agent.name)
                    return await self._execution_session.invoke(
                        provider.send_followup(
                            session,
                            guidance_text,
                            agent_name=agent.name,
                            agent_model=agent.model,
                            managed_workspace=realm.binding.runtime_context,
                            event_callback=self._make_event_callback(agent.name),
                        )
                    )
                return await provider.send_followup(
                    session,
                    guidance_text,
                    agent_name=agent.name,
                    agent_model=agent.model,
                    event_callback=self._make_event_callback(agent.name),
                )
        return None

    @staticmethod
    def _has_usage(output: AgentOutput) -> bool:
        return bool(output.input_tokens or output.output_tokens)

    async def _record_dropped_attempt(
        self,
        usage_label: str,
        agent: AgentDef,
        output: AgentOutput,
        elapsed: float,
        realm: AgentRealm | None,
    ) -> AgentUsage | None:
        """Count an attempt whose output another attempt replaces or a stop drops.

        The provider already billed it, so leaving it out would understate the
        run's cost and let a budget slip past. An attempt that reported no
        tokens adds no row.
        """
        if not self._has_usage(output):
            return None
        pricing_source = await self._ensure_pricing_resolved(agent, output.model, realm)
        return self.usage_tracker.record(usage_label, output, elapsed, pricing_source)

    async def _handle_partial_output(
        self,
        agent: AgentDef,
        partial_output: AgentOutput,
        agent_context: dict[str, Any],
        guidance_section: str | None,
        executor: AgentExecutor,
        agent_start_time: float,
        realm: AgentRealm | None = None,
        *,
        primary_prompts: list[str] | None = None,
    ) -> tuple[AgentOutput, bool]:
        """Handle partial output from a mid-agent interrupt.

        Invokes the interrupt handler to collect user guidance, then either:
        - Sends a follow-up to the interrupted session (Copilot provider), or
        - Re-executes the agent with guidance appended (other providers).

        Args:
            agent: The agent that was interrupted.
            partial_output: The partial output from the interrupted agent.
            agent_context: The context used for the agent execution.
            guidance_section: The guidance section used in the original execution.
            executor: The executor used for the agent.
            agent_start_time: The start time of the agent execution.

        Returns:
            The final output and whether its semantic validator already ran.
        """
        partial_elapsed = _time.time() - agent_start_time
        # Build preview from partial output
        try:
            # ``ensure_ascii=False`` so the preview shows real non-ASCII
            # text instead of \uXXXX escapes (issue #356).
            preview = json.dumps(partial_output.content, indent=2, default=str, ensure_ascii=False)[
                :500
            ]
        except (TypeError, ValueError):
            preview = str(partial_output.content)[:500]

        # CLI mode: invoke interactive interrupt handler
        interrupt_result = await self._interrupt_handler.handle_interrupt(
            current_agent=agent.name,
            iteration=self.context.current_iteration,
            last_output_preview=preview,
            available_agents=self._get_top_level_agent_names(),
            accumulated_guidance=list(self.context.user_guidance),
        )

        # Apply the interrupt result
        if interrupt_result.action == InterruptAction.STOP:
            await self._record_dropped_attempt(
                agent.name, agent, partial_output, partial_elapsed, realm
            )
            raise InterruptError(agent_name=agent.name)

        if interrupt_result.action == InterruptAction.CANCEL or not interrupt_result.guidance:
            # No guidance provided — use partial output as final
            partial_output.partial = False
            return partial_output, False

        await self._record_dropped_attempt(
            agent.name, agent, partial_output, partial_elapsed, realm
        )

        # Add guidance to context
        self.add_user_guidance(interrupt_result.guidance, source="interrupt")
        self._check_budget()

        # Try Copilot follow-up if provider supports it
        followup = (
            await self._send_guidance_followup(agent, executor, interrupt_result.guidance, realm)
            if realm is None or realm.binding is not None
            else None
        )
        if followup is not None:
            return followup, False

        # Fallback: re-execute the agent with guidance appended to prompt
        new_guidance_section = self.context.get_guidance_prompt_section()
        if self._validation_cycle_backend(agent, realm) is not None:
            return await self._execute_primary_agent(
                agent,
                executor,
                agent_context,
                new_guidance_section,
                self._make_event_callback(agent.name),
                realm,
                started_at=agent_start_time + partial_elapsed,
                primary_prompts=primary_prompts,
            )
        return (
            await self._execution_session.invoke(
                executor.execute(
                    agent,
                    self._agent_invocation_context(agent_context, realm),
                    guidance_section=new_guidance_section,
                    **self._primary_dispatch_kwargs(
                        agent, executor, realm, primary_prompts=primary_prompts
                    ),
                )
            ),
            False,
        )

    @staticmethod
    def _render_auxiliary_models(
        agent: AgentDef, renderer: TemplateRenderer, agent_context: dict[str, Any]
    ) -> AgentDef:
        """Render templated model selections used by validator and dialog calls.

        Graders and dialog turns call the provider directly rather than through
        the executor that renders the primary model, so they would otherwise
        receive the raw template.
        """
        update: dict[str, Any] = {}
        if is_jinja_template(agent.model):
            update["model"] = renderer.render(agent.model, agent_context)
        validator = agent.validator
        if validator is not None and is_jinja_template(validator.model):
            update["validator"] = validator.model_copy(
                update={"model": renderer.render(validator.model, agent_context)}
            )
        return agent.model_copy(update=update) if update else agent

    async def _handle_dialog(
        self,
        agent: AgentDef,
        output: AgentOutput,
        agent_context: dict[str, Any],
        executor: AgentExecutor,
        realm: AgentRealm | None = None,
        *,
        elapsed: float = 0.0,
        primary_prompts: list[str] | None = None,
    ) -> AgentOutput:
        """Handle dialog mode evaluation and conversation for an agent.

        Runs the dialog evaluator against the agent's output. If dialog is
        triggered, presents the user with a choice to engage or skip, then
        manages the conversation. After dialog, re-executes the agent with
        the dialog transcript as additional guidance so the agent can refine
        its output.

        Args:
            agent: The agent with dialog config.
            output: The agent's current output.
            agent_context: The context used for agent execution.
            executor: The executor for the agent.
            elapsed: Seconds the attempt behind ``output`` took.

        Returns:
            The original output if dialog was not triggered or declined,
            or an updated output after re-execution with dialog context.
        """
        if realm is not None and realm.binding is None:
            raise ConfigurationError(remote_dialog_error(agent.name, realm.name))

        provider = executor.provider
        assert provider is not None

        # Configuration preflight, outside the fail-open boundary below: a
        # dialog model the provider cannot run is a configuration error, not
        # a skipped dialog.
        agent = self._render_auxiliary_models(agent, executor.renderer, agent_context)
        provider.validate_model(agent.model)

        # Suspend keyboard listener for interactive dialog
        if self._keyboard_listener is not None:
            await self._keyboard_listener.suspend()

        dropped: AgentUsage | None = None
        try:
            dialog_kwargs: _ManagedDialogKwargs = {}
            if realm is not None and realm.binding is not None:
                dialog_kwargs = {
                    "managed_workspace": realm.binding.runtime_context,
                    "working_dir": agent.working_dir,
                    "on_dispatch": lambda: self._mark_local_workspace_dispatch(agent.name),
                }
            evaluation = await self._execution_session.invoke(
                self._dialog_evaluator.evaluate(agent, output.content, provider, **dialog_kwargs)
            )

            if not evaluation.trigger:
                logger.debug("Dialog not triggered for '%s': %s", agent.name, evaluation.reason)
                return output

            logger.info("Dialog triggered for '%s': %s", agent.name, evaluation.reason)
            if self.gate_policy == "fail":
                raise HumanGatePolicyError(
                    f"Agent '{agent.name}' asked for a dialog with a human",
                    gate_name=agent.name,
                    prompt=evaluation.question,
                )

            dialog_result = await self._execution_session.invoke(
                self._dialog_handler.handle_dialog(
                    agent=agent,
                    agent_output=output.content,
                    opening_question=evaluation.question,
                    provider=provider,
                    base_dir=self.workflow_path.parent if self.workflow_path else None,
                    **dialog_kwargs,
                )
            )

            # If user declined or no meaningful dialog occurred, keep original output
            if dialog_result.user_declined or not dialog_result.messages:
                return output

            # Build dialog transcript for re-execution guidance
            transcript_parts = []
            for msg in dialog_result.messages:
                label = "User" if msg.role == "user" else "Agent"
                transcript_parts.append(f"{label}: {msg.content}")
            transcript = "\n".join(transcript_parts)

            dialog_guidance = (
                f"\n\n--- DIALOG WITH USER ---\n"
                f"The following conversation occurred after your initial output. "
                f"Use this context to refine your response:\n\n"
                f"{transcript}\n"
                f"--- END DIALOG ---\n\n"
                f"Now produce your final output incorporating the dialog above."
            )

            # Re-execute with dialog context
            guidance_section = self.context.get_guidance_prompt_section() or ""
            guidance_section += dialog_guidance

            dropped = await self._record_dropped_attempt(agent.name, agent, output, elapsed, realm)
            self._check_budget()

            new_output = await self._execution_session.invoke(
                executor.execute(
                    agent,
                    self._agent_invocation_context(agent_context, realm),
                    guidance_section=guidance_section,
                    **self._primary_dispatch_kwargs(
                        agent, executor, realm, primary_prompts=primary_prompts
                    ),
                )
            )
            return new_output

        except (BudgetExceededError, HumanGatePolicyError, _AmbientCwdMismatch):
            # Budget stops, operator policy and cwd contract refusals are not
            # recoverable dialog failures.
            raise
        except Exception:
            if dropped is not None:
                # The original output is kept after all, so the caller records it.
                self.usage_tracker.discard(dropped)
            logger.warning(
                "Dialog handling failed for '%s', using original output",
                agent.name,
                exc_info=True,
            )
            return output
        finally:
            # Resume keyboard listener
            if self._keyboard_listener is not None:
                await self._keyboard_listener.resume()

    @staticmethod
    def _validation_cycle_backend(
        agent: AgentDef, realm: AgentRealm | None
    ) -> SupportsAgentValidationCycle | None:
        if (
            realm is not None
            and isinstance(realm.backend, SupportsAgentValidationCycle)
            and agent.validator is not None
            and agent.validator.max_retries > 0
            and not agent.dialog
        ):
            return realm.backend
        return None

    async def _execute_primary_agent(
        self,
        agent: AgentDef,
        executor: AgentExecutor,
        agent_context: dict[str, Any],
        guidance_section: str | None,
        event_callback: EventCallback | None,
        realm: AgentRealm | None,
        *,
        started_at: float,
        primary_prompts: list[str] | None = None,
        interrupt_signal: asyncio.Event | None = None,
        usage_label: str | None = None,
        recovery: InvocationIdentity | None = None,
    ) -> tuple[AgentOutput, bool]:
        """Run the primary, owning any backend reservation through validation.

        ``recovery`` names the invocation for checkpoint session recovery. Only
        a step's first dispatch passes it; re-runs (guidance, dialog, validator
        retries) never do, so they cannot claim the primary's session.
        """
        apple_tools = (
            self._apple_tools_enabled
            and agent.tools != []
            and self._provider_name_for(agent) == "apple"
        )
        if apple_tools:
            # Group members normally defer pauses until the whole group finishes.
            # Stop admitting Apple callbacks immediately, including queued members.
            interrupt_signal = self._interrupt_event

        async def primary(cycle: AgentValidationCycle | None = None) -> AgentOutput:
            output = await self._execute_with_agent_timeout(
                agent,
                executor.execute(
                    agent,
                    self._agent_invocation_context(agent_context, realm),
                    guidance_section=guidance_section,
                    event_callback=event_callback,
                    interrupt_signal=interrupt_signal,
                    **self._primary_dispatch_kwargs(
                        agent,
                        executor,
                        realm,
                        cycle,
                        primary_prompts=primary_prompts,
                        recovery=recovery,
                    ),
                ),
            )
            if apple_tools and output.partial:
                # Reuse the explicit-decision path, which also drains a whole
                # group before offering a retry and never accepts a partial.
                raise ValidatorInterrupted
            return output

        backend = self._validation_cycle_backend(agent, realm)
        if backend is None:
            return await primary(), False

        async with backend.agent_validation_cycle() as cycle:
            output = await primary(cycle)
            if output.partial:
                return output, False
            return (
                await self._apply_validator(
                    agent,
                    output,
                    _time.time() - started_at,
                    agent_context,
                    executor,
                    guidance_section,
                    event_callback,
                    usage_label=usage_label,
                    realm=realm,
                    validation_cycle=cycle,
                    primary_prompts=primary_prompts,
                ),
                True,
            )

    async def _apply_validator(
        self,
        agent: AgentDef,
        output: AgentOutput,
        primary_elapsed: float,
        agent_context: dict[str, Any],
        executor: AgentExecutor,
        guidance_section: str | None,
        event_callback: EventCallback | None,
        usage_label: str | None = None,
        realm: AgentRealm | None = None,
        validation_cycle: AgentValidationCycle | None = None,
        *,
        primary_prompts: list[str] | None = None,
    ) -> AgentOutput:
        """Run an agent's ``validator:`` and, on failure, re-run the primary once.

        Mechanics (issue #220):

        1. Use the dispatched task prompt and run a second LLM call
           (:class:`OutputValidator`) that grades ``output`` against
           ``agent.validator.criteria``. The call is bounded by the agent's
           ``timeout_seconds`` and is cancellable via interrupt; a timeout or
           error fails open (treated as a pass with ``errored=True``).
        2. Record the validator call as a separate ``"<agent> (validator)"``
           usage row and emit ``agent_validator_start`` /
           ``agent_validator_complete``.
        3. If it passes, return ``output`` unchanged (no failure event).
        4. Otherwise emit ``agent_validation_failed`` (always, on every
           failure — including ``max_retries == 0``). When ``max_retries > 0``,
           re-run the primary agent exactly once with a ``## Validation
           feedback`` section and take the re-run output as final
           (no second validation loop). The re-run continues the provider's
           in-memory conversation when the primary output carries a
           ``continuation_state`` (the feedback is the sole new user turn),
           and rebuilds the prompt statelessly with the feedback appended
           otherwise. When ``max_retries == 0``, return
           ``output`` unchanged.

        Model rendering and configuration preflight errors propagate. Grader
        invocation, timeout, and parsing failures are fail-open: the original
        output flows through. Cost accounting: the
        ``"<agent> (validator)"`` usage rows capture the grading call and, when
        a re-run succeeds, the discarded first attempt (two rows sharing that
        label) — so the primary row reflects the effective output while the
        validator rows make the feature's extra cost explicit. If the re-run
        itself fails (or is interrupted), the original output is returned and
        recorded once by the caller under the primary name — it is *not* also
        attributed to the validator row.

        Args:
            agent: The primary agent (must have ``validator`` set).
            output: The primary agent's output.
            primary_elapsed: Wall-clock seconds the primary execution took
                (used to attribute the discarded run's time on re-run).
            agent_context: Context the primary agent executed against.
            executor: Executor (and provider) for the primary agent.
            guidance_section: Any guidance already appended to the primary
                prompt. On a stateless re-run the validation feedback is
                appended after it; on a continuation re-run it is already
                inside the provider-held conversation and is not re-sent.
            event_callback: Callback used to emit validator events and stream
                re-run events with the correct agent/item tagging. May be
                ``None`` when no emitter is configured.
            usage_label: Base name for the validator usage row(s). Defaults to
                ``agent.name``; for-each iterations pass the qualified
                ``"<group>[<key>]"`` label so the validator row matches the
                primary row's naming convention.

        Returns:
            The final output (original, or the re-run output on failure).
        """
        cfg = agent.validator
        if cfg is None:  # defensive; callers guard on this
            return output

        from conductor.engine.validator import ValidationOutcome

        provider = executor.provider
        validator_row = f"{usage_label or agent.name} (validator)"

        # Configuration preflight, outside the fail-open boundary below: a
        # grader model the provider cannot run is a configuration error, not
        # a passed validation.
        agent = self._render_auxiliary_models(agent, executor.renderer, agent_context)
        cfg = agent.validator
        assert cfg is not None
        if provider is not None:
            provider.validate_model(cfg.model or agent.model)

        def _emit_v(event_type: str, data: dict[str, Any]) -> None:
            if event_callback is not None:
                with contextlib.suppress(Exception):
                    event_callback(event_type, data)

        # Direct callers with synthetic outputs supply a literal task on the agent.
        # Live dispatches always pass a capture, even if no task was captured.
        if primary_prompts is None:
            primary_prompt = agent.prompt
        else:
            primary_prompt = primary_prompts[-1] if primary_prompts else None

        validator_model = cfg.model or agent.model
        _emit_v(
            "agent_validator_start",
            {"model": validator_model, "criteria_preview": cfg.criteria[:200]},
        )

        _v_start = _time.time()
        # Bound the grading call by the agent's timeout (when set) and forward
        # the interrupt signal, so a hung or slow grader can't block the
        # workflow — failing open on timeout rather than hanging. A direct
        # ``wait_for`` is used (not ``_execute_with_agent_timeout``) to avoid
        # emitting a misleading ``agent_timeout`` event for the primary agent.
        if primary_prompt is None:
            validate_coro = None
        elif realm is not None and realm.binding is not None:
            validate_coro = self._output_validator.validate(
                agent,
                primary_prompt,
                output.content,
                provider,
                interrupt_signal=self._interrupt_event,
                execution_backend=realm.backend,
                workspace_lease=realm.lease,
                on_dispatch=realm.on_dispatch,
                managed_binding=realm.binding,
            )
        elif realm is None:
            validate_coro = self._output_validator.validate(
                agent,
                primary_prompt,
                output.content,
                provider,
                interrupt_signal=self._interrupt_event,
            )
        else:

            def grader_spec(grader: AgentDef, prompt: str) -> AgentSpec:
                # Grader construction validates cwd as a plain string.
                grader_agent = (
                    grader.model_copy(update={"sandbox": agent.sandbox})
                    if realm.name == "aca"
                    else grader.model_copy(update={"working_dir": agent.working_dir})
                )
                return replace(
                    executor.build_realm_spec(
                        grader_agent,
                        prompt,
                        {},
                        tools=[],
                        execution=realm.execution,
                        credential_resolver=realm.credential_resolver,
                        backend_name=realm.lease.backend if realm.lease is not None else None,
                    ),
                    mcp_servers=None,
                )

            validate_coro = self._output_validator.validate(
                agent,
                primary_prompt,
                output.content,
                provider,
                interrupt_signal=self._interrupt_event,
                execution_backend=realm.backend,
                workspace_lease=realm.lease,
                spec_factory=grader_spec,
                on_dispatch=realm.on_dispatch,
                validation_cycle=validation_cycle,
            )
        try:
            if validate_coro is None:
                raise ExecutionError("No dispatched task prompt is available for validation.")
            if agent.timeout_seconds is not None:
                async with asyncio.timeout(agent.timeout_seconds) as local_timeout:
                    outcome = await self._execution_session.invoke(
                        validate_coro, nested_timeout=local_timeout
                    )
            else:
                outcome = await self._execution_session.invoke(validate_coro)
        except asyncio.CancelledError:
            raise
        except ValidatorInterrupted:
            # The caller repeats the whole step, so this attempt is dropped.
            await self._record_dropped_attempt(validator_row, agent, output, primary_elapsed, realm)
            raise
        except Exception as exc:
            if self._execution_session.sealed:
                raise
            logger.warning(
                "Validator call for '%s' timed out or failed; treating as pass (%s: %s)",
                agent.name,
                type(exc).__name__,
                exc,
            )
            logger.debug("Validator call traceback for '%s'", agent.name, exc_info=True)
            outcome = ValidationOutcome(passed=True, errored=True)
        _v_elapsed = _time.time() - _v_start

        v_cost: float | None = None
        v_billing_mode: BillingMode | None = None
        if outcome.output is not None:
            v_source = await self._ensure_pricing_resolved(agent, outcome.output.model, realm)
            v_usage = self.usage_tracker.record(validator_row, outcome.output, _v_elapsed, v_source)
            v_cost = v_usage.cost_usd
            v_billing_mode = v_usage.billing_mode

        out = outcome.output
        _emit_v(
            "agent_validator_complete",
            {
                "passed": outcome.passed,
                "issues": outcome.issues,
                "errored": outcome.errored,
                "model": out.model if out else validator_model,
                "tokens": out.tokens_used if out else None,
                "input_tokens": out.input_tokens if out else None,
                "output_tokens": out.output_tokens if out else None,
                "cost_usd": v_cost,
                "elapsed": _v_elapsed,
                **_billing_mode_field(v_billing_mode),
            },
        )

        if outcome.passed or (validation_cycle is not None and out is not None and out.partial):
            return output

        will_retry = cfg.max_retries > 0
        _emit_v(
            "agent_validation_failed",
            {"issues": outcome.issues, "will_retry": will_retry},
        )

        if not will_retry:
            return output

        feedback = self._build_validation_feedback(outcome.issues)
        continuation_state = output.continuation_state
        continue_remote = validation_cycle is not None and validation_cycle.can_continue
        if validation_cycle is not None and not continue_remote:
            logger.warning(
                "Validator retry for '%s' starts a fresh conversation: "
                "the runner did not provide an available continuation",
                agent.name,
            )

        async def rerun(remote: bool) -> AgentOutput:
            return await executor.execute(
                agent,
                self._agent_invocation_context(agent_context, realm),
                guidance_section=(
                    feedback.lstrip()
                    if remote or continuation_state is not None
                    else (guidance_section or "") + feedback
                ),
                continuation_state=continuation_state,
                interrupt_signal=self._interrupt_event,
                event_callback=event_callback,
                **self._primary_dispatch_kwargs(
                    agent, executor, realm, validation_cycle, continue_remote=remote
                ),
            )

        async def correct() -> AgentOutput | None:
            nonlocal continue_remote
            try:
                return await rerun(continue_remote)
            except ContinuationUnavailable:
                if not continue_remote:
                    raise
                continue_remote = False
                logger.warning(
                    "Validator retry for '%s' starts a fresh conversation: "
                    "the runner declined continuation before invoking the provider",
                    agent.name,
                )
                if self._interrupt_event is not None and self._interrupt_event.is_set():
                    return None
                return await rerun(False)

        try:
            new_output = await self._execute_with_agent_timeout(agent, correct())
        except (asyncio.CancelledError, _AmbientCwdMismatch):
            raise
        except Exception as exc:
            # The re-run hit a real failure (provider error, agent timeout, or
            # the retried output failed the agent's output schema). Fail open
            # to the original output, but surface it — otherwise enabling the
            # validator would silently downgrade a hard failure into a quiet
            # one. The original is recorded once by the caller under the
            # primary name; it is NOT also attributed to the validator row.
            # The warning stays concise because the workflow continues; the
            # full traceback is kept at debug level for diagnosis (issue #357).
            logger.warning(
                "Validator re-run failed for '%s'; using original output (%s: %s)",
                agent.name,
                type(exc).__name__,
                exc,
            )
            logger.debug(
                "Validator re-run traceback for '%s'",
                agent.name,
                exc_info=True,
            )
            _emit_v(
                "agent_validation_failed",
                {
                    "issues": outcome.issues,
                    "will_retry": False,
                    "rerun_errored": True,
                    # The one user-visible surface for this failure: without
                    # the cause the event says *that* the re-run failed but
                    # never *why*.
                    "error": f"{type(exc).__name__}: {exc}",
                    "continued": continue_remote or continuation_state is not None,
                },
            )
            return output

        # A re-run interrupted mid-flight returns partial output; keep the
        # original so the caller's partial / pause-resume handling (which ran
        # against the non-partial original) isn't bypassed.
        if new_output is not None and new_output.partial and not new_output.content:
            await self._record_dropped_attempt(validator_row, agent, output, primary_elapsed, realm)
            raise ValidatorInterrupted
        if new_output is None or new_output.partial:
            return output

        # The re-run succeeded and is now the effective output (recorded under
        # the primary name by the caller). Attribute the now-discarded first
        # attempt to the validator row so its cost isn't lost.
        pricing_source = await self._ensure_pricing_resolved(agent, output.model, realm)
        self.usage_tracker.record(validator_row, output, primary_elapsed, pricing_source)
        return new_output

    @staticmethod
    def _build_validation_feedback(issues: list[str]) -> str:
        """Build the ``## Validation feedback`` section for the re-run.

        Prefixed with newlines for the append case (stateless re-run);
        callers handing it to a continuation re-run strip them, since the
        section is then the entire user turn.
        """
        if issues:
            bullets = "\n".join(f"- {issue}" for issue in issues)
        else:
            bullets = "- The output did not satisfy the acceptance criteria."
        return (
            "\n\n## Validation feedback\n"
            "Your previous output did not pass validation. Address the following "
            "and produce a corrected output:\n"
            f"{bullets}\n"
        )

    def _routable_failure_kind(self, agent: AgentDef, error: BaseException) -> str | None:
        """Return the failure kind when ``error`` may take ``agent``'s ``on_failure`` route.

        Only an explicit classification set by the provider or executor counts;
        the exception type, message text and retryability are never inspected.
        A sealed execution session (unconfirmed teardown) keeps every failure
        fatal.
        """
        if agent.on_failure is None or self._execution_session.sealed:
            return None
        return failure_kind_of(error)

    @staticmethod
    def _failure_message(error: BaseException | str) -> str:
        """Bound and redact a failure message or suggestion before it enters context."""
        text = Exception.__str__(error) if isinstance(error, ConductorError) else str(error)
        text = text or type(error).__name__
        if (redactor := redaction.current()) is not None:
            text = redactor.scrub(text)
        if len(text) > _FAILURE_MESSAGE_MAX_CHARS:
            text = text[:_FAILURE_MESSAGE_MAX_CHARS] + "… (truncated)"
        return text

    def _record_agent_failure(
        self, agent: AgentDef, error: BaseException, elapsed: float
    ) -> str | None:
        """Close a failed agent's lifecycle and, when routable, record the failure.

        Emits exactly one ``agent_failed``. When the failure is routable it is
        stored in context in place of an output, counted once as a logical
        execution, and the handler becomes the cursor before any further
        await, so a checkpoint written from here resumes at the handler.

        Args:
            agent: The failed sequential agent.
            error: The exception that escaped primary dispatch.
            elapsed: Seconds since the agent started.

        Returns:
            The ``on_failure`` target, or ``None`` when the failure stays fatal.
        """
        payload: dict[str, Any] = {
            "agent_name": agent.name,
            "elapsed": elapsed,
            "error_type": type(error).__name__,
            "message": str(error),
        }
        kind = self._routable_failure_kind(agent, error)
        if kind is None or agent.on_failure is None:
            self._emit("agent_failed", payload)
            return None
        target = agent.on_failure.to
        payload.update({"handled": True, "error_kind": kind, "on_failure": target})
        self._emit("agent_failed", payload)
        logger.warning(
            "Agent '%s' failed (%s: %s); routing to its on_failure handler '%s'",
            agent.name,
            kind,
            self._failure_message(error),
            target,
        )
        self.context.store_failure(agent.name, kind, self._failure_message(error))
        self.limits.record_execution(agent.name)
        self._in_flight_attempts.pop(agent.name, None)
        if target != "$end":
            self._current_agent_name = target
        return target

    async def _take_failure_route(self, source: str, target: str) -> str | None:
        """Follow a recorded ``on_failure`` route without evaluating success routes.

        Enforces the timeout and budget safeguards, emits ``route_taken`` and
        honors a pending between-step interrupt before the handler starts, so
        a pause racing the failed call never reaches the handler's provider.

        Args:
            source: The failed agent.
            target: Its ``on_failure`` target.

        Returns:
            The next step to run, or ``None`` when the target is ``$end``.
        """
        self.limits.check_timeout()
        self._check_budget()
        self._emit(
            "route_taken",
            {"from_agent": source, "to_agent": target, "on_failure": True},
        )
        if target == "$end":
            return None
        next_step = target
        if (
            self._web_dashboard is not None
            and self._interrupt_event is not None
            and self._interrupt_event.is_set()
        ):
            return await self._resume_interrupted_step(next_step, retrying=False)
        interrupt_result = await self._check_interrupt(next_step)
        if interrupt_result is not None:
            next_step = await self._handle_interrupt_result(interrupt_result, next_step)
        return next_step

    async def _execute_loop(self, current_agent_name: str) -> dict[str, Any]:
        """Core execution loop shared by :meth:`run` and :meth:`resume`.

        Iterates through agents following routing rules until ``$end`` is
        reached.  On failure the current state is saved to a checkpoint
        file (if ``workflow_path`` is set) and the original exception is
        re-raised.

        Args:
            current_agent_name: Name of the first agent to execute.

        Returns:
            Final output dict built from output templates.
        """
        try:
            async with self.limits.timeout_context():
                # Emit workflow_started before the execution loop.
                # On resume, the CLI seeds the dashboard with a synthesized
                # workflow_started using the current config and sets
                # ``_suppress_workflow_started_emit`` so that the engine does
                # not re-emit one here (a second root-level emit would
                # double-increment the frontend's ``wfDepth`` and route the
                # resumed run's events into a phantom child workflow context).
                self._system_metadata = self._build_system_metadata()
                if not self._suppress_workflow_started_emit:
                    self._emit("workflow_started", await self.build_workflow_started_data())

                _workflow_start = _time.time()

                self._current_agent_name = current_agent_name
                self._check_budget()

                while True:
                    if self._execution_session.sealed:
                        raise ExecutionError("Managed root cannot continue after teardown.")
                    self._current_agent_name = current_agent_name

                    # Periodic checkpoint at this step boundary (opt-in,
                    # root engine only). All prior step outputs are committed
                    # to context and current_agent_name is the step about to
                    # run, so a resume re-runs exactly this step. See issue #244.
                    self._maybe_save_periodic_checkpoint()

                    # Apply any guidance queued via the dashboard/`conductor
                    # guide` since the last boundary (issue #400). Root-only —
                    # see `_drain_pending_guidance`.
                    self._drain_pending_guidance()

                    # Try to find agent, parallel group, or for-each group
                    agent = self._find_agent(current_agent_name)
                    parallel_group = self._find_parallel_group(current_agent_name)
                    for_each_group = self._find_for_each_group(current_agent_name)

                    if agent is None and parallel_group is None and for_each_group is None:
                        raise ExecutionError(
                            f"Agent, parallel group, or for-each group not found: "
                            f"{current_agent_name}",
                            suggestion=(
                                f"Ensure '{current_agent_name}' is defined in the workflow"
                            ),
                        )

                    # Handle for-each group execution
                    if for_each_group is not None:
                        # Check iteration limit (count TBD based on array size)
                        # For safety, check with current limit before resolving array
                        await self._check_iteration_with_prompt(for_each_group.name)

                        # Trim context if max_tokens is configured
                        self._trim_context_if_needed()

                        # Execute for-each group with timeout enforcement
                        _group_start = _time.time()
                        if self._workspace_persistence() is not None:
                            self._mint_attempt(for_each_group.name)
                        try:
                            for_each_output = await self.limits.wait_for_with_timeout(
                                self._execute_for_each_group(for_each_group),
                                operation_name=f"for-each group '{for_each_group.name}'",
                            )
                        except ValidatorInterrupted:
                            current_agent_name = await self._resume_interrupted_step(
                                for_each_group.name
                            )
                            continue
                        _group_elapsed = _time.time() - _group_start

                        # Store for-each group output in context
                        # Format: {type: 'for_each', outputs: [...] or {...},
                        #   errors: {key: {...}}, count: N}
                        for_each_output_dict = {
                            "type": "for_each",
                            "outputs": for_each_output.outputs,
                            "errors": {
                                key: {
                                    "item_key": error.item_key,
                                    "exception_type": error.exception_type,
                                    "message": error.message,
                                    "suggestion": error.suggestion,
                                }
                                for key, error in for_each_output.errors.items()
                            },
                            "count": for_each_output.count,
                        }
                        self.context.store(for_each_group.name, for_each_output_dict)

                        # Record execution: count all items that executed
                        self.limits.record_execution(
                            for_each_group.name, count=for_each_output.count
                        )
                        self._in_flight_attempts.pop(for_each_group.name, None)
                        member_prefix = f"{for_each_group.agent.name}["
                        for member_key in tuple(self._in_flight_attempts):
                            if member_key.startswith(member_prefix):
                                self._in_flight_attempts.pop(member_key)

                        # Check timeout and budget after for-each group
                        self.limits.check_timeout()
                        self._check_budget()

                        # Evaluate routes from for-each group
                        route_result = self._evaluate_for_each_routes(
                            for_each_group, for_each_output_dict
                        )

                        self._emit(
                            "route_taken",
                            {
                                "from_agent": for_each_group.name,
                                "to_agent": route_result.target,
                            },
                        )

                        if route_result.target == "$end":
                            result = self._build_final_output(route_result.output_transform)
                            self._emit(
                                "workflow_completed",
                                {
                                    "elapsed": _time.time() - _workflow_start,
                                    "output": result,
                                },
                            )

                            return result

                        current_agent_name = await self._follow_route(
                            for_each_group.name, route_result
                        )

                    # Handle parallel group execution
                    if parallel_group is not None:
                        # Check iteration limit for all parallel agents before executing
                        await self._check_parallel_group_iteration_with_prompt(
                            parallel_group.name, len(parallel_group.agents)
                        )

                        # Trim context if max_tokens is configured
                        self._trim_context_if_needed()

                        # Execute parallel group with timeout enforcement
                        _group_start = _time.time()
                        if self._workspace_persistence() is not None:
                            self._mint_attempt(parallel_group.name)
                        try:
                            parallel_output = await self.limits.wait_for_with_timeout(
                                self._execute_parallel_group(parallel_group),
                                operation_name=f"parallel group '{parallel_group.name}'",
                            )
                        except ValidatorInterrupted:
                            current_agent_name = await self._resume_interrupted_step(
                                parallel_group.name
                            )
                            continue
                        _group_elapsed = _time.time() - _group_start

                        # Store parallel group output in context
                        # Format: {type: 'parallel', outputs: {agent1: {...}, ...},
                        #   errors: {agent1: {...}}}
                        parallel_output_dict = {
                            "type": "parallel",
                            "outputs": parallel_output.outputs,
                            "errors": {
                                name: {
                                    "agent_name": error.agent_name,
                                    "exception_type": error.exception_type,
                                    "message": error.message,
                                    "suggestion": error.suggestion,
                                }
                                for name, error in parallel_output.errors.items()
                            },
                        }
                        self.context.store(parallel_group.name, parallel_output_dict)

                        # Record execution: count all parallel agents that executed
                        # (both successful and failed agents count toward iteration limit)
                        agent_count = len(parallel_group.agents)
                        self.limits.record_execution(parallel_group.name, count=agent_count)
                        self._in_flight_attempts.pop(parallel_group.name, None)
                        for member_name in parallel_group.agents:
                            self._in_flight_attempts.pop(
                                f"{parallel_group.name}.{member_name}", None
                            )

                        # Check timeout and budget after parallel group
                        self.limits.check_timeout()
                        self._check_budget()

                        # Evaluate routes from parallel group
                        route_result = self._evaluate_parallel_routes(
                            parallel_group, parallel_output_dict
                        )

                        self._emit(
                            "route_taken",
                            {
                                "from_agent": parallel_group.name,
                                "to_agent": route_result.target,
                            },
                        )

                        if route_result.target == "$end":
                            result = self._build_final_output(route_result.output_transform)
                            self._emit(
                                "workflow_completed",
                                {
                                    "elapsed": _time.time() - _workflow_start,
                                    "output": result,
                                },
                            )
                            return result

                        current_agent_name = await self._follow_route(
                            parallel_group.name, route_result
                        )

                    # Handle regular agent execution
                    if agent is not None:
                        # Check iteration limit before executing
                        await self._check_iteration_with_prompt(current_agent_name)

                        # Count how many times this specific agent has been executed
                        # (for per-agent iteration tracking in the web dashboard)
                        agent_execution_count = (
                            self.limits.get_agent_execution_count(agent.name) + 1
                        )

                        # Trim context BEFORE building the per-agent context and
                        # BEFORE agent_started so a max_tokens workflow emits the
                        # start event with the prompt already trimmed (issue:
                        # working_dir ordering). Trim is context-local — nothing
                        # between the old (post-agent_started) and new position
                        # reads the untrimmed context.
                        self._trim_context_if_needed()

                        # Build the per-agent context once for every step type;
                        # the type-specific branches below reuse it instead of
                        # re-building (human_gate still prefers the full-template
                        # context and overwrites this local).
                        agent_context = self.context.build_for_agent(
                            agent.name,
                            agent.input,
                            mode=self.config.workflow.context.mode,
                            agent_type=agent.type,
                        )
                        if self._workspace_persistence() is not None:
                            self._mint_attempt(agent.name)

                        # Resolve working_dir / settings_dir for provider-backed LLM agents
                        # (type "agent"). wait/set/terminate/human_gate/
                        # workflow are schema-rejected from declaring one, and
                        # script resolves its own in ScriptExecutor.
                        resolved_agent: AgentDef | None = None
                        agent_realm = (
                            self._agent_realm(agent.name) if isinstance(agent, AgentDef) else None
                        )
                        if isinstance(agent, AgentDef):
                            resolved_agent = self._resolve_agent_for_execution(
                                agent, agent_context, agent_realm
                            )
                        event_provider = (
                            self._provider_name_for(resolved_agent)
                            if resolved_agent is not None
                            else self._decision_root_provider_name()
                            if isinstance(agent, DecisionStepDef)
                            else self.config.workflow.runtime.provider.name
                        )

                        # Only an LLM agent has a context window to report, and
                        # asking for one *constructs the provider* — an SDK
                        # client build charged to `limits.timeout_seconds`,
                        # since this runs inside the timed loop. A wait / set /
                        # script / terminate / human_gate / workflow step has no
                        # model, so that cost bought a guaranteed ``None``: it
                        # made a provider-free workflow spawn a provider anyway
                        # and, on a cold Windows runner, spent seconds of the
                        # workflow's own timeout budget doing it.
                        started_payload: dict[str, Any] = {
                            "agent_name": agent.name,
                            "iteration": agent_execution_count,
                            "agent_type": agent.type,
                            "provider": event_provider,
                            "context_window_max": (
                                await self._get_context_window_for_agent(resolved_agent)
                                if resolved_agent is not None and agent_realm is None
                                else None
                            ),
                        }
                        if isinstance(agent, AgentDef) and resolved_agent is not None:
                            started_payload["working_dir"] = self._agent_event_working_dir(
                                agent, resolved_agent, agent_realm
                            )
                            if agent_realm is not None:
                                started_payload["execution_backend"] = agent_realm.name
                                started_payload["realm_image"] = agent_realm.image
                            started_payload.update(
                                self._agent_attempt_field(resolved_agent, agent.name)
                            )
                            # Emitted alongside working_dir because it is a
                            # trust decision: settings_dir loads another
                            # repository's conventions and, when the session
                            # carries built-in file tools (native_tools:
                            # claude_code), widens them to that tree. A grant
                            # the dashboard and the JSONL log never mention
                            # cannot be audited after the fact.
                            started_payload["settings_dir"] = resolved_agent.settings_dir
                            started_payload["native_otel_spans_active"] = (
                                self._native_otel_spans_active_for(event_provider, agent_realm)
                            )
                        self._emit("agent_started", started_payload)

                        # Handle terminate steps — explicit workflow exit with a
                        # structured reason and status. Reached via a normal
                        # route from any upstream agent/group, OR as the
                        # workflow's `entry_point` (a workflow whose first step
                        # is a terminate ends immediately on dispatch). The
                        # engine ends the workflow on this branch — no routes
                        # evaluated after.
                        if isinstance(agent, TerminateStepDef):
                            terminate_elapsed = _time.time() - _workflow_start
                            # Render the reason against context first so the
                            # rendered value is available to output_template
                            # and to the workflow-level output: fallback.
                            rendered_reason = self.renderer.render(
                                agent.reason or "", agent_context
                            )
                            # Store the terminate step's own context entry
                            # BEFORE building the final output so workflow.output
                            # templates can reference {{ <step>.output.reason }}
                            # / {{ <step>.output.status }} if desired.
                            self.context.store(
                                agent.name,
                                {
                                    "status": agent.status,
                                    "reason": rendered_reason,
                                    "terminated_by": agent.name,
                                },
                            )
                            # check_timeout before record_execution so a
                            # workflow that has exhausted its iteration budget
                            # exactly at this terminate step cannot mask the
                            # user's explicit termination behind a
                            # MaxIterationsError from record_execution.
                            self.limits.check_timeout()
                            self.limits.record_execution(agent.name)
                            self._in_flight_attempts.pop(agent.name, None)

                            # Build the final output: prefer output_template
                            # when set (replaces workflow-level output:);
                            # otherwise fall back to the workflow's output:
                            # mapping rendered as usual. A template error here
                            # must surface through `agent_failed` so the
                            # dashboard / JSONL log records a resolved
                            # lifecycle for the terminate step rather than
                            # leaving it visually "in flight".
                            try:
                                output = self._build_terminate_output(agent)
                            except Exception as exc:
                                self._emit(
                                    "agent_failed",
                                    {
                                        "agent_name": agent.name,
                                        "elapsed": _time.time()
                                        - _workflow_start
                                        - terminate_elapsed,
                                        "agent_type": "terminate",
                                        "error_type": type(exc).__name__,
                                        "message": str(exc),
                                    },
                                )
                                raise

                            termination_meta = {
                                "termination_reason": rendered_reason,
                                "terminated_by": agent.name,
                                "is_explicit": True,
                                "status": agent.status,
                            }

                            if agent.status == "success":
                                self._emit(
                                    "agent_completed",
                                    {
                                        "agent_name": agent.name,
                                        "elapsed": _time.time()
                                        - _workflow_start
                                        - terminate_elapsed,
                                        "agent_type": "terminate",
                                        **termination_meta,
                                    },
                                )
                                self._emit(
                                    "workflow_completed",
                                    {
                                        "elapsed": _time.time() - _workflow_start,
                                        "output": output,
                                        **termination_meta,
                                    },
                                )
                                return output

                            # status == "failed" — raise an explicit termination
                            # exception. The dedicated handler below emits
                            # workflow_failed with is_explicit=True and skips
                            # the on-failure checkpoint save.
                            self._emit(
                                "agent_failed",
                                {
                                    "agent_name": agent.name,
                                    "elapsed": _time.time() - _workflow_start - terminate_elapsed,
                                    "agent_type": "terminate",
                                    "error_type": "WorkflowTerminated",
                                    "message": rendered_reason,
                                    **termination_meta,
                                },
                            )
                            # Explicit failed terminate is intentionally
                            # non-resumable, so drop this run's periodic
                            # checkpoints (the raise below bypasses the
                            # run()/resume() success cleanup).
                            self._cleanup_run_periodic_checkpoints()
                            self._explicit_terminal_failure = True
                            raise WorkflowTerminated(
                                rendered_reason,
                                output=output,
                                reason=rendered_reason,
                                terminated_by=agent.name,
                            )

                        # Handle human gates
                        if isinstance(agent, HumanGateStepDef):
                            # Build context for the gate prompt
                            agent_context = self.context.get_for_template()

                            if self.gate_policy == "fail":
                                rendered_prompt = self.renderer.render(agent.prompt, agent_context)
                                rendered_prompt = linkify_markdown(
                                    rendered_prompt, base_dir=self._workflow_dir
                                )
                                raise HumanGatePolicyError(
                                    f"Human gate '{agent.name}' needs a human decision",
                                    gate_name=agent.name,
                                    prompt=rendered_prompt,
                                )

                            # --skip-gates never waits, so it never renders a
                            # timeout either. Otherwise the activation (and its
                            # deadline) exists before the gate is published.
                            self._gate_activation = None
                            if self.skip_gates:
                                # Never restored either: drop a resumed activation.
                                self._take_restored_gate("human_gate", agent.name)
                                gate_activation = None
                            else:
                                gate_activation = self._open_human_gate_activation(
                                    agent, agent_context
                                )
                            self._gate_activation = gate_activation

                            def _emit_gate_presented(
                                gate_prompt: GatePrompt,
                                _agent: HumanGateStepDef = agent,
                                _activation: _GateActivation | None = gate_activation,
                            ) -> None:
                                self._emit(
                                    "gate_presented",
                                    {
                                        "agent_name": _agent.name,
                                        "options": [o.value for o in (_agent.options or [])],
                                        "option_details": [
                                            {
                                                "label": o.label,
                                                "value": o.value,
                                                "route": o.route,
                                                "prompt_for": o.prompt_for,
                                                "multiline": o.multiline,
                                            }
                                            for o in (_agent.options or [])
                                        ],
                                        "prompt": gate_prompt.prompt,
                                        "prompt_id": gate_prompt.prompt_id,
                                        **(
                                            _activation.event_fields()
                                            if _activation is not None
                                            else {}
                                        ),
                                    },
                                )

                            # Use the gate handler for interaction
                            # Suspend keyboard listener so stdin works normally
                            await self._suspend_listener()
                            try:
                                gate_result = await self._handle_gate_with_web(
                                    agent,
                                    agent_context,
                                    activation=gate_activation,
                                    on_present=_emit_gate_presented,
                                )
                            finally:
                                await self._resume_listener()

                            self._emit(
                                "gate_resolved",
                                {
                                    "agent_name": agent.name,
                                    "selected_option": gate_result.selected_option.value,
                                    "route": gate_result.route,
                                    "additional_input": gate_result.additional_input,
                                    "prompt_id": gate_result.prompt_id,
                                    "resolved_by": gate_result.resolved_by,
                                    **(
                                        {"activation_id": gate_activation.activation_id}
                                        if gate_activation is not None
                                        else {}
                                    ),
                                },
                            )

                            # Store gate result in context
                            gate_output: dict[str, Any] = {
                                "selected": gate_result.selected_option.value,
                                "additional_input": gate_result.additional_input,
                            }
                            if gate_activation is not None:
                                gate_output["resolved_by"] = (
                                    "timeout" if gate_result.resolved_by == "timeout" else "human"
                                )
                            self.context.store(agent.name, gate_output)
                            # Committed: a later checkpoint must not restore it.
                            self._gate_activation = None

                            # Record human gate as executed
                            self.limits.record_execution(agent.name)
                            self._in_flight_attempts.pop(agent.name, None)

                            if gate_result.route == "$end":
                                result = self._build_final_output()
                                self._emit(
                                    "workflow_completed",
                                    {
                                        "elapsed": _time.time() - _workflow_start,
                                        "output": result,
                                    },
                                )
                                return result
                            current_agent_name = gate_result.route
                            continue

                        # Handle questions steps. N human prompts inside ONE
                        # engine step, so the cursor can move backwards and the
                        # node costs 1 iteration rather than 2N.
                        if isinstance(agent, QuestionsStepDef):
                            questions_output = await self._run_questions_step(agent)
                            self.context.store(agent.name, questions_output)
                            # Committed: a later checkpoint must not restore it.
                            self._gate_activation = None
                            self.limits.record_execution(agent.name)
                            self._in_flight_attempts.pop(agent.name, None)
                            self.limits.check_timeout()

                            if questions_output["outcome"] == questions_mod.OUTCOME_ABORTED:
                                route_result = RouteResult(target=agent.abort_route or "$end")
                            else:
                                route_result = self._evaluate_routes(agent, questions_output)
                            route_target = route_result.target
                            output_transform = route_result.output_transform

                            self._emit(
                                "route_taken",
                                {
                                    "from_agent": agent.name,
                                    "to_agent": route_target,
                                },
                            )

                            if route_target == "$end":
                                result = self._build_final_output(output_transform)
                                self._emit(
                                    "workflow_completed",
                                    {
                                        "elapsed": _time.time() - _workflow_start,
                                        "output": result,
                                    },
                                )
                                return result

                            current_agent_name = await self._follow_route(agent.name, route_result)
                            continue

                        # Handle script steps
                        if isinstance(agent, ScriptStepDef):
                            _script_start = _time.time()

                            # Count how many times this specific script has been executed
                            # (for per-agent iteration tracking in the web dashboard)
                            script_execution_count = (
                                self.limits.get_agent_execution_count(agent.name) + 1
                            )

                            self._emit(
                                "script_started",
                                {
                                    "agent_name": agent.name,
                                    "iteration": script_execution_count,
                                },
                            )

                            try:
                                script_output = await self._execute_script(agent, agent_context)
                            except Exception as exc:
                                _script_elapsed = _time.time() - _script_start
                                self._emit(
                                    "script_failed",
                                    {
                                        "agent_name": agent.name,
                                        "elapsed": _script_elapsed,
                                        "error_type": type(exc).__name__,
                                        "message": str(exc),
                                    },
                                )
                                raise
                            _script_elapsed = _time.time() - _script_start

                            # Build structured output: stdout/stderr/exit_code
                            # baseline, with parsed JSON object fields merged
                            # on top so they're addressable as `output.field`
                            # in templates and routes (matching LLM structured
                            # outputs). Strict validation against `agent.output`
                            # runs below when declared.
                            output_content: dict[str, Any] = {
                                "stdout": script_output.stdout,
                                "stderr": script_output.stderr,
                                "exit_code": script_output.exit_code,
                            }
                            parsed_json: Any = None
                            json_parse_error: Exception | None = None
                            try:
                                parsed_json = json.loads(script_output.stdout)
                            except json.JSONDecodeError as exc:
                                json_parse_error = exc

                            if isinstance(parsed_json, dict):
                                shadowed = set(parsed_json.keys()) & {
                                    "stdout",
                                    "stderr",
                                    "exit_code",
                                }
                                if shadowed:
                                    logger.debug(
                                        "Script '%s' JSON output shadows built-in fields: %s",
                                        agent.name,
                                        ", ".join(sorted(shadowed)),
                                    )
                                output_content.update(parsed_json)

                            # Validate against declared output schema (issue #118).
                            # `is not None` so an explicit `output: {}` opts
                            # into strict JSON-object mode with zero declared
                            # fields. See `_validate_script_output_schema` for
                            # the validation rules and wrapping rationale.
                            if agent.output is not None:
                                try:
                                    self._validate_script_output_schema(
                                        agent,
                                        parsed_json,
                                        json_parse_error,
                                        output_content,
                                    )
                                except ValidationError as exc:
                                    self._emit(
                                        "script_failed",
                                        {
                                            "agent_name": agent.name,
                                            "elapsed": _script_elapsed,
                                            "error_type": type(exc).__name__,
                                            "message": str(exc),
                                            "stdout": script_output.stdout,
                                            "stderr": script_output.stderr,
                                            "exit_code": script_output.exit_code,
                                        },
                                    )
                                    raise

                            self._emit(
                                "script_completed",
                                {
                                    "agent_name": agent.name,
                                    "elapsed": _script_elapsed,
                                    "stdout": script_output.stdout,
                                    "stderr": script_output.stderr,
                                    "exit_code": script_output.exit_code,
                                    "stdin_bytes": script_output.stdin_bytes,
                                },
                            )

                            self.context.store(agent.name, output_content)
                            self.limits.record_execution(agent.name)
                            self._in_flight_attempts.pop(agent.name, None)
                            self.limits.check_timeout()
                            self._check_budget()

                            try:
                                route_result = self._evaluate_routes(
                                    agent,
                                    output_content,
                                    diagnostic_context=self._script_route_diagnostics(
                                        script_output, parsed_json, json_parse_error
                                    ),
                                )
                            except (TemplateError, ValueError) as exc:
                                # A failed script is the likely root cause of a
                                # route that cannot read its output; say so first.
                                if script_output.exit_code != 0:
                                    self._lead_with_script_failure(exc, agent.name, script_output)
                                raise

                            self._emit(
                                "route_taken",
                                {
                                    "from_agent": agent.name,
                                    "to_agent": route_result.target,
                                },
                            )

                            if route_result.target == "$end":
                                result = self._build_final_output(route_result.output_transform)
                                self._emit(
                                    "workflow_completed",
                                    {
                                        "elapsed": _time.time() - _workflow_start,
                                        "output": result,
                                    },
                                )
                                return result

                            current_agent_name = await self._follow_route(agent.name, route_result)

                            # Check for interrupt after script step
                            interrupt_result = await self._check_interrupt(current_agent_name)
                            if interrupt_result is not None:
                                current_agent_name = await self._handle_interrupt_result(
                                    interrupt_result, current_agent_name
                                )
                            continue

                        # Handle wait steps
                        if isinstance(agent, WaitStepDef):
                            _wait_start = _time.time()

                            wait_execution_count = (
                                self.limits.get_agent_execution_count(agent.name) + 1
                            )

                            # Resolve the duration up-front so the
                            # ``wait_started`` event includes the parsed
                            # value (the dashboard renders a sleeping
                            # pill keyed off this). Failures here are
                            # preview-only — the canonical render+parse
                            # runs inside ``_execute_wait`` below and
                            # will surface the real error via
                            # ``wait_failed``. Log at debug so the
                            # preview path is still observable.
                            try:
                                rendered_duration = self.renderer.render(
                                    str(agent.duration), agent_context
                                )
                                preview_duration_seconds: float | None = parse_duration(
                                    rendered_duration
                                )
                            except Exception as exc:  # noqa: BLE001 — defensive preview
                                logger.debug(
                                    "wait_started preview duration render failed for %s: %s",
                                    agent.name,
                                    exc,
                                )
                                preview_duration_seconds = None
                            preview_reason: str | None = None
                            if agent.reason is not None:
                                try:
                                    preview_reason = self.renderer.render(
                                        agent.reason, agent_context
                                    )
                                except Exception as exc:  # noqa: BLE001 — defensive preview
                                    # Do NOT fall back to the raw
                                    # template string — the dashboard
                                    # would then display literal
                                    # ``{{ ... }}`` markup. ``None`` is
                                    # the correct "absent" signal.
                                    logger.debug(
                                        "wait_started preview reason render failed for %s: %s",
                                        agent.name,
                                        exc,
                                    )
                                    preview_reason = None

                            self._emit(
                                "wait_started",
                                {
                                    "agent_name": agent.name,
                                    "iteration": wait_execution_count,
                                    "duration_seconds": preview_duration_seconds,
                                    "reason": preview_reason,
                                },
                            )

                            try:
                                wait_output = await self._execute_wait(agent, agent_context)
                            except Exception as exc:
                                _wait_elapsed = _time.time() - _wait_start
                                self._emit(
                                    "wait_failed",
                                    {
                                        "agent_name": agent.name,
                                        "elapsed": _wait_elapsed,
                                        "error_type": type(exc).__name__,
                                        "message": str(exc),
                                    },
                                )
                                raise
                            _wait_elapsed = _time.time() - _wait_start

                            # Public output contract (per issue #218):
                            # only ``waited_seconds`` is exposed in the
                            # workflow context. Extra metadata lives in
                            # the event payload below for the dashboard.
                            output_content: dict[str, Any] = {
                                "waited_seconds": wait_output.waited_seconds,
                            }

                            self._emit(
                                "wait_completed",
                                {
                                    "agent_name": agent.name,
                                    "elapsed": _wait_elapsed,
                                    "waited_seconds": wait_output.waited_seconds,
                                    "requested_seconds": wait_output.requested_seconds,
                                    "reason": wait_output.reason,
                                    "interrupted": wait_output.interrupted,
                                },
                            )

                            self.context.store(agent.name, output_content)
                            self.limits.record_execution(agent.name)
                            self._in_flight_attempts.pop(agent.name, None)
                            self.limits.check_timeout()

                            route_result = self._evaluate_routes(agent, output_content)

                            self._emit(
                                "route_taken",
                                {
                                    "from_agent": agent.name,
                                    "to_agent": route_result.target,
                                },
                            )

                            if route_result.target == "$end":
                                result = self._build_final_output(route_result.output_transform)
                                self._emit(
                                    "workflow_completed",
                                    {
                                        "elapsed": _time.time() - _workflow_start,
                                        "output": result,
                                    },
                                )
                                return result

                            current_agent_name = await self._follow_route(agent.name, route_result)

                            # Check for interrupt after wait step. If the
                            # sleep was cut short by ``interrupt_event``,
                            # the flag is still set here and triggers the
                            # normal interrupt menu / web-mode handling.
                            interrupt_result = await self._check_interrupt(current_agent_name)
                            if interrupt_result is not None:
                                current_agent_name = await self._handle_interrupt_result(
                                    interrupt_result, current_agent_name
                                )
                            continue

                        # Handle set steps. Pure context transformations:
                        # render, coerce, validate, emit, route.
                        if isinstance(agent, SetStepDef):
                            set_output = await self._run_set_step(agent, agent_context)
                            self.context.store(agent.name, set_output.value)
                            self.limits.record_execution(agent.name)
                            self._in_flight_attempts.pop(agent.name, None)
                            self.limits.check_timeout()

                            # Routes attached to a set step evaluate against
                            # the bound value directly. Dict-shaped outputs
                            # expose ``output.<key>`` in Jinja ``when:`` and
                            # bare ``<key>`` in simpleeval ``when:`` (via the
                            # router's arithmetic-context flattening). Scalar
                            # / list outputs expose only ``output``. The
                            # router wraps whatever we pass under the
                            # ``output`` key in its eval scope, so passing
                            # the raw value here gives both patterns the
                            # right shape.
                            route_result = self._evaluate_routes(agent, set_output.value)

                            self._emit(
                                "route_taken",
                                {
                                    "from_agent": agent.name,
                                    "to_agent": route_result.target,
                                },
                            )

                            if route_result.target == "$end":
                                result = self._build_final_output(route_result.output_transform)
                                self._emit(
                                    "workflow_completed",
                                    {
                                        "elapsed": _time.time() - _workflow_start,
                                        "output": result,
                                    },
                                )
                                return result

                            current_agent_name = await self._follow_route(agent.name, route_result)

                            interrupt_result = await self._check_interrupt(current_agent_name)
                            if interrupt_result is not None:
                                current_agent_name = await self._handle_interrupt_result(
                                    interrupt_result, current_agent_name
                                )
                            continue

                        # Handle mcp steps. Direct tool calls against a server
                        # from runtime.mcp_servers — no LLM involved. The
                        # result envelope (with merged structured keys) lands
                        # in context like set/script outputs, so routing on
                        # e.g. ``output.is_error`` works unchanged.
                        if isinstance(agent, MCPStepDef):
                            try:
                                mcp_envelope = await self._run_mcp_step(
                                    agent, agent_context, allow_interrupt=True
                                )
                            except _McpStepInterrupted:
                                # Stop landed mid-call: the call was cancelled
                                # and is NOT replayed here — its external side
                                # effects are unknown. The call is re-entered
                                # from the loop top ONLY on an explicit resume
                                # decision: a dashboard Resume/guidance, or the
                                # CLI interrupt menu. When no one can decide
                                # (every browser disconnected mid-pause, or the
                                # dashboard has no clients at all) the run
                                # parks as a resumable stop instead of silently
                                # repeating a side-effecting call — ``conductor
                                # resume`` is then the explicit at-least-once
                                # boundary. Kill unwinds via InterruptError.
                                pause_outcome = await self._handle_web_pause(agent.name, None)
                                if pause_outcome.handled:
                                    if pause_outcome.reason == "disconnect":
                                        raise _McpStepOutcomeUncertain(agent.name) from None
                                    # Explicit Resume / guidance (the guidance
                                    # was applied to context inside
                                    # _handle_web_pause).
                                    if self._interrupt_event is not None:
                                        self._interrupt_event.clear()
                                    continue
                                if self._web_dashboard is not None:
                                    # Dashboard attached but zero clients:
                                    # park rather than auto-resume (see
                                    # above) — unlike the LLM branch, whose
                                    # re-run only costs tokens.
                                    raise _McpStepOutcomeUncertain(agent.name) from None
                                # No dashboard: the interrupt flag is still
                                # set, so the shared check presents the CLI
                                # interrupt menu and consumes it — every menu
                                # outcome is an explicit decision.
                                interrupt_result = await self._check_interrupt(agent.name)
                                if interrupt_result is not None:
                                    current_agent_name = await self._handle_interrupt_result(
                                        interrupt_result, agent.name
                                    )
                                continue
                            self.context.store(agent.name, mcp_envelope)
                            self.limits.record_execution(agent.name)
                            self._in_flight_attempts.pop(agent.name, None)
                            self.limits.check_timeout()

                            route_result = self._evaluate_routes(agent, mcp_envelope)

                            self._emit(
                                "route_taken",
                                {
                                    "from_agent": agent.name,
                                    "to_agent": route_result.target,
                                },
                            )

                            if route_result.target == "$end":
                                result = self._build_final_output(route_result.output_transform)
                                self._emit(
                                    "workflow_completed",
                                    {
                                        "elapsed": _time.time() - _workflow_start,
                                        "output": result,
                                    },
                                )
                                return result

                            current_agent_name = await self._follow_route(agent.name, route_result)

                            interrupt_result = await self._check_interrupt(current_agent_name)
                            if interrupt_result is not None:
                                current_agent_name = await self._handle_interrupt_result(
                                    interrupt_result, current_agent_name
                                )
                            continue

                        # Handle decision steps. Sessionless Copilot decision
                        # models: an operational failure or refusal is an
                        # ordinary ``ok: false`` output that routes normally;
                        # only template/eligibility errors fail the step.
                        if isinstance(agent, DecisionStepDef):
                            _decision_start = _time.time()
                            decision_run = None
                            try:
                                decision_call = self._run_decision_step(
                                    agent, agent_context, usage_label=agent.name
                                )
                                if self._interrupt_event is None:
                                    decision_run = await decision_call
                                else:
                                    decision_task = asyncio.create_task(decision_call)
                                    decision_stop_task = asyncio.create_task(
                                        self._interrupt_event.wait()
                                    )
                                    try:
                                        await asyncio.wait(
                                            {decision_task, decision_stop_task},
                                            return_when=asyncio.FIRST_COMPLETED,
                                        )
                                        # Interrupts take precedence over routing a result.
                                        if self._interrupt_event.is_set():
                                            await _cancel_and_drain_group_tasks([decision_task])
                                        else:
                                            decision_run = decision_task.result()
                                    except BaseException:
                                        await _cancel_and_drain_group_tasks(
                                            [decision_task, decision_stop_task]
                                        )
                                        raise
                                    finally:
                                        decision_stop_task.cancel()
                                        with contextlib.suppress(asyncio.CancelledError):
                                            await decision_stop_task
                            except Exception as exc:
                                self._emit(
                                    "agent_failed",
                                    {
                                        "agent_name": agent.name,
                                        "elapsed": _time.time() - _decision_start,
                                        "agent_type": "decision",
                                        "error_type": type(exc).__name__,
                                        "message": str(exc),
                                    },
                                )
                                raise
                            if decision_run is None:
                                pause_outcome = await self._handle_web_pause(agent.name, None)
                                if pause_outcome.handled or self._web_dashboard is not None:
                                    if pause_outcome.reason == "disconnect":
                                        self._emit(
                                            "agent_resumed",
                                            {"agent_name": agent.name, "with_guidance": False},
                                        )
                                    if self._interrupt_event is not None:
                                        self._interrupt_event.clear()
                                else:
                                    interrupt_result = await self._check_interrupt(agent.name)
                                    if interrupt_result is not None:
                                        current_agent_name = await self._handle_interrupt_result(
                                            interrupt_result, agent.name
                                        )
                                continue
                            self._emit(
                                "agent_completed",
                                {
                                    "agent_name": agent.name,
                                    "elapsed": decision_run.elapsed,
                                    **decision_run.event_fields(),
                                    "output": decision_run.output,
                                    "output_keys": list(decision_run.output.keys()),
                                },
                            )
                            self.context.store(agent.name, decision_run.output)
                            self.limits.record_execution(agent.name)
                            self._in_flight_attempts.pop(agent.name, None)
                            self.limits.check_timeout()
                            self._check_budget()

                            route_result = self._evaluate_routes(agent, decision_run.output)

                            self._emit(
                                "route_taken",
                                {
                                    "from_agent": agent.name,
                                    "to_agent": route_result.target,
                                },
                            )

                            if route_result.target == "$end":
                                result = self._build_final_output(route_result.output_transform)
                                self._emit(
                                    "workflow_completed",
                                    {
                                        "elapsed": _time.time() - _workflow_start,
                                        "output": result,
                                    },
                                )
                                return result

                            current_agent_name = await self._follow_route(agent.name, route_result)

                            interrupt_result = await self._check_interrupt(current_agent_name)
                            if interrupt_result is not None:
                                current_agent_name = await self._handle_interrupt_result(
                                    interrupt_result, current_agent_name
                                )
                            continue

                        # Handle sub-workflow steps
                        if isinstance(agent, WorkflowStepDef):
                            _sub_start = _time.time()

                            sub_execution_count = (
                                self.limits.get_agent_execution_count(agent.name) + 1
                            )

                            self._emit(
                                "subworkflow_started",
                                {
                                    "agent_name": agent.name,
                                    "iteration": sub_execution_count,
                                    "workflow": agent.workflow,
                                    "parent_path": list(self._dashboard_context_path),
                                    "slot_key": agent.name,
                                },
                            )

                            try:
                                sub_output, child_usage = await self._execute_subworkflow(
                                    agent, agent_context
                                )
                            except Exception as exc:
                                _sub_elapsed = _time.time() - _sub_start
                                self._emit(
                                    "subworkflow_failed",
                                    {
                                        "agent_name": agent.name,
                                        "elapsed": _sub_elapsed,
                                        "error_type": type(exc).__name__,
                                        "message": str(exc),
                                        "parent_path": list(self._dashboard_context_path),
                                        "slot_key": agent.name,
                                    },
                                )
                                raise
                            _sub_elapsed = _time.time() - _sub_start

                            self._emit(
                                "subworkflow_completed",
                                {
                                    "agent_name": agent.name,
                                    **self._subworkflow_completion_data(
                                        sub_output, _sub_elapsed, child_usage
                                    ),
                                    "parent_path": list(self._dashboard_context_path),
                                    "slot_key": agent.name,
                                },
                            )

                            # Store sub-workflow output in context
                            self.context.store(agent.name, sub_output)
                            self.limits.record_execution(agent.name)
                            self._in_flight_attempts.pop(agent.name, None)
                            self.limits.check_timeout()
                            self._check_budget()

                            route_result = self._evaluate_routes(agent, sub_output)

                            self._emit(
                                "route_taken",
                                {
                                    "from_agent": agent.name,
                                    "to_agent": route_result.target,
                                },
                            )

                            if route_result.target == "$end":
                                result = self._build_final_output(route_result.output_transform)
                                self._emit(
                                    "workflow_completed",
                                    {
                                        "elapsed": _time.time() - _workflow_start,
                                        "output": result,
                                    },
                                )
                                return result

                            current_agent_name = await self._follow_route(agent.name, route_result)

                            # Check for interrupt after sub-workflow step
                            interrupt_result = await self._check_interrupt(current_agent_name)
                            if interrupt_result is not None:
                                current_agent_name = await self._handle_interrupt_result(
                                    interrupt_result, current_agent_name
                                )
                            continue

                        # Execute agent (get executor for multi-provider support).
                        # resolved_agent carries the engine-resolved working_dir;
                        # agent_context was built (and trimmed) above, before
                        # agent_started. Subsequent model_copy(update={...}) calls
                        # inside AgentExecutor merge, so the resolved working_dir
                        # survives to the provider.
                        # Every non-LLM variant returned or continued above, so
                        # only a provider-backed LLM agent reaches this point.
                        if not isinstance(agent, AgentDef) or resolved_agent is None:
                            raise ExecutionError(
                                f"Step '{agent.name}' of type {agent.type!r} cannot be "
                                "executed as a provider-backed agent"
                            )
                        _agent_start = _time.time()
                        failure_target: str | None = None
                        # Close the lifecycle opened by agent_started when
                        # primary dispatch fails (e.g. a prompt TemplateError).
                        # Post-completion failures (routing, final output) stay
                        # outside so a completed agent is never marked failed.
                        # A classified failure of an agent declaring
                        # on_failure is routed to its handler instead.
                        primary_prompts: list[str] = []
                        recovery = self._recovery_identity(agent.name)
                        try:
                            executor = await self._get_executor_for_agent(
                                resolved_agent, agent_realm
                            )
                            resolved_agent = self._ordinary_agent_for_dispatch(
                                resolved_agent, executor, agent_realm
                            )
                            guidance_section = self.context.get_guidance_prompt_section()
                            event_callback = self._make_event_callback(agent.name)
                            output, validated = await self._execute_primary_agent(
                                resolved_agent,
                                executor,
                                agent_context,
                                guidance_section,
                                event_callback,
                                agent_realm,
                                started_at=_agent_start,
                                interrupt_signal=self._interrupt_event,
                                primary_prompts=primary_prompts,
                                recovery=recovery,
                            )
                        except ValidatorInterrupted:
                            current_agent_name = await self._resume_interrupted_step(agent.name)
                            continue
                        except Exception as exc:
                            failure_target = self._record_agent_failure(
                                agent, exc, _time.time() - _agent_start
                            )
                            if failure_target is None:
                                raise
                            self._settle_invocation(recovery)
                        if failure_target is not None:
                            next_step = await self._take_failure_route(agent.name, failure_target)
                            if next_step is None:
                                result = self._build_final_output()
                                self._emit(
                                    "workflow_completed",
                                    {
                                        "elapsed": _time.time() - _workflow_start,
                                        "output": result,
                                    },
                                )
                                return result
                            current_agent_name = next_step
                            continue
                        _agent_elapsed = _time.time() - _agent_start
                        # Part of _agent_elapsed that dropped attempts already recorded
                        _dropped_elapsed = 0.0

                        # Without content to keep, or with a dashboard, no decision
                        # below accepts this output. The CLI menu can, so
                        # _handle_partial_output records what that path drops.
                        if output.partial and (
                            not output.content or self._web_dashboard is not None
                        ):
                            await self._record_dropped_attempt(
                                agent.name, resolved_agent, output, _agent_elapsed, agent_realm
                            )
                            if self._has_usage(output):
                                _dropped_elapsed = _agent_elapsed
                            self._check_budget()

                        if output.partial and not output.content:
                            current_agent_name = await self._resume_interrupted_step(agent.name)
                            continue

                        # Handle mid-agent interrupt (partial output)
                        if output.partial:
                            pause_outcome = await self._handle_web_pause(agent.name, output)
                            if pause_outcome.handled:
                                if pause_outcome.reason == "disconnect":
                                    # _handle_web_pause deliberately emits no
                                    # agent_resumed on the disconnect arm (an
                                    # interrupted mcp step is parked, not
                                    # resumed); the LLM path auto-resumes, so
                                    # it emits the event here.
                                    self._emit(
                                        "agent_resumed",
                                        {"agent_name": agent.name, "with_guidance": False},
                                    )
                                # Web mode: agent paused then resumed. Clear
                                # interrupt_event to prevent a re-executed agent
                                # from seeing the stale signal and returning
                                # partial again.
                                if self._interrupt_event is not None:
                                    self._interrupt_event.clear()
                                followup = None
                                if pause_outcome.guidance:
                                    combined_guidance = "\n".join(pause_outcome.guidance)
                                    try:
                                        followup = await self._send_guidance_followup(
                                            resolved_agent,
                                            executor,
                                            combined_guidance,
                                            agent_realm,
                                        )
                                    except Exception as exc:
                                        if self._routable_failure_kind(agent, exc) is None:
                                            raise
                                        failure_target = self._record_agent_failure(
                                            agent, exc, _time.time() - _agent_start
                                        )
                                if followup is None and failure_target is None:
                                    # Plain Resume, or guidance with no
                                    # resumable session — fall through to the
                                    # loop-top re-execution, which picks up any
                                    # applied guidance via guidance_section.
                                    continue
                                # Copilot follow-up resumed the same session in
                                # place — fall through to dialog/validator/
                                # usage/routing below with no re-run.
                                if followup is not None:
                                    output = followup
                                _agent_elapsed = _time.time() - _agent_start
                            elif self._web_dashboard is not None:
                                # In web mode with no connections, auto-resume rather than
                                # falling through to the CLI interactive handler (which would
                                # block on stdin with no tty in --web-bg mode).
                                logger.info(
                                    "No dashboard connections for '%s' — auto-resuming",
                                    agent.name,
                                )
                                if self._interrupt_event is not None:
                                    self._interrupt_event.clear()
                                continue
                            else:
                                partial_output = output
                                try:
                                    output, validated = await self._handle_partial_output(
                                        resolved_agent,
                                        partial_output,
                                        agent_context,
                                        guidance_section,
                                        executor,
                                        _agent_start,
                                        agent_realm,
                                        primary_prompts=primary_prompts,
                                    )
                                except Exception as exc:
                                    # Only a routable failure of the primary's
                                    # re-execution is recorded; anything else
                                    # propagates exactly as before.
                                    if self._routable_failure_kind(agent, exc) is None:
                                        raise
                                    failure_target = self._record_agent_failure(
                                        agent, exc, _time.time() - _agent_start
                                    )
                                if output is not partial_output and self._has_usage(partial_output):
                                    _dropped_elapsed = _agent_elapsed
                                _agent_elapsed = _time.time() - _agent_start

                            if failure_target is not None:
                                next_step = await self._take_failure_route(
                                    agent.name, failure_target
                                )
                                if next_step is None:
                                    result = self._build_final_output()
                                    self._emit(
                                        "workflow_completed",
                                        {
                                            "elapsed": _time.time() - _workflow_start,
                                            "output": result,
                                        },
                                    )
                                    return result
                                current_agent_name = next_step
                                continue

                        # Dialog mode: evaluate whether agent should enter dialog
                        if agent.dialog and not output.partial:
                            dialog_output = await self._handle_dialog(
                                resolved_agent,
                                output,
                                agent_context,
                                executor,
                                agent_realm,
                                elapsed=_agent_elapsed - _dropped_elapsed,
                                primary_prompts=primary_prompts,
                            )
                            if dialog_output is not output and self._has_usage(output):
                                _dropped_elapsed = _agent_elapsed
                            output = dialog_output
                            _agent_elapsed = _time.time() - _agent_start

                        # Validator: grade output and re-run once on failure
                        if agent.validator and not output.partial and not validated:
                            try:
                                output = await self._apply_validator(
                                    resolved_agent,
                                    output,
                                    _agent_elapsed - _dropped_elapsed,
                                    agent_context,
                                    executor,
                                    guidance_section,
                                    event_callback,
                                    realm=agent_realm,
                                    primary_prompts=primary_prompts,
                                )
                            except ValidatorInterrupted:
                                current_agent_name = await self._resume_interrupted_step(agent.name)
                                continue
                            _agent_elapsed = _time.time() - _agent_start

                        # Record usage and calculate cost
                        pricing_source = await self._ensure_pricing_resolved(
                            resolved_agent, output.model, agent_realm
                        )
                        usage = self.usage_tracker.record(
                            agent.name, output, _agent_elapsed - _dropped_elapsed, pricing_source
                        )
                        if output.session_seconds is not None:
                            self.usage_tracker.record_sandbox(
                                f"{agent.name} (sandbox)", output.session_seconds
                            )

                        output_keys = (
                            list(output.content.keys()) if isinstance(output.content, dict) else []
                        )

                        self._emit(
                            "agent_completed",
                            {
                                "agent_name": agent.name,
                                "elapsed": _agent_elapsed,
                                "model": output.model,
                                "tokens": output.tokens_used,
                                "input_tokens": output.input_tokens,
                                "output_tokens": output.output_tokens,
                                "cost_usd": usage.cost_usd,
                                "output": output.content,
                                "output_keys": output_keys,
                                **(
                                    {
                                        "execution_backend": agent_realm.name,
                                        "realm_image": agent_realm.image,
                                    }
                                    if agent_realm
                                    else {}
                                ),
                                **_billing_mode_field(usage.billing_mode),
                                **await self._context_window_fields(
                                    resolved_agent, output, agent_realm
                                ),
                            },
                        )

                        # Store output
                        self.context.store(agent.name, output.content)

                        # Record successful execution
                        self.limits.record_execution(agent.name)
                        self._in_flight_attempts.pop(agent.name, None)

                        # Check timeout and budget after each agent
                        self.limits.check_timeout()
                        self._check_budget()

                        # Evaluate routes using the Router
                        route_result = self._evaluate_routes(resolved_agent, output.content)

                        self._emit(
                            "route_taken",
                            {
                                "from_agent": agent.name,
                                "to_agent": route_result.target,
                            },
                        )

                        if route_result.target == "$end":
                            result = self._build_final_output(route_result.output_transform)
                            self._emit(
                                "workflow_completed",
                                {
                                    "elapsed": _time.time() - _workflow_start,
                                    "output": result,
                                },
                            )
                            return result

                        current_agent_name = await self._follow_route(agent.name, route_result)

                    # Check for interrupt between agents (deferred for parallel/for-each)
                    interrupt_result = await self._check_interrupt(current_agent_name)
                    if interrupt_result is not None:
                        current_agent_name = await self._handle_interrupt_result(
                            interrupt_result, current_agent_name
                        )

        except KeyboardInterrupt:
            self._save_checkpoint_on_failure(KeyboardInterrupt("Workflow interrupted by user"))
            raise
        except WorkflowTerminated as e:
            # Explicit `type: terminate` with `status: failed`. The workflow
            # ended intentionally — emit `workflow_failed` with rich termination
            # metadata so the CLI/dashboard/JSONL can distinguish it from an
            # unexpected failure. Skip the on-failure checkpoint: an explicit
            # termination is not a resumable transient failure.
            fail_data: dict[str, Any] = {
                "error_type": "WorkflowTerminated",
                "message": e.reason,
                "agent_name": e.terminated_by,
                "termination_reason": e.reason,
                "terminated_by": e.terminated_by,
                "status": e.status,
                "is_explicit": True,
                "output": e.output,
            }
            self._emit("workflow_failed", fail_data)
            raise
        except MaxGenerationsError as e:
            # An intentional terminal failure: the run reached its lifetime
            # ceiling. No failure checkpoint (resuming would only hit the
            # ceiling again) and this run's recovery checkpoints are stale.
            self._explicit_terminal_failure = True
            self._cleanup_run_periodic_checkpoints()
            self._last_checkpoint_path = None
            ceiling_data: dict[str, Any] = {
                "error_type": type(e).__name__,
                "message": str(e),
                "agent_name": e.current_agent,
                "generation": e.generation,
                "max_generations": e.max_generations,
            }
            if self._subworkflow_depth == 0 and self._execution_session.coordinated:
                self._pending_terminal_event = ("workflow_failed", ceiling_data)
            else:
                self._emit("workflow_failed", ceiling_data)
            raise
        except ConductorError as e:
            fail_data = {
                "error_type": type(e).__name__,
                "message": str(e),
                "agent_name": self._current_agent_name,
            }
            if isinstance(e, ConductorTimeoutError):
                fail_data["elapsed_seconds"] = e.elapsed_seconds
                fail_data["timeout_seconds"] = e.timeout_seconds
                fail_data["current_agent"] = e.current_agent
            elif isinstance(e, BudgetExceededError):
                fail_data["budget_usd"] = e.budget_usd
                fail_data["spent_usd"] = e.spent_usd
                fail_data["current_agent"] = e.current_agent
            if isinstance(e, InterruptError):
                # An interactive Stop/Esc or a dashboard pause -> Kill is a
                # user-initiated stop, not a crash. Flag it so the dashboard
                # renders a calm "Workflow Stopped" banner, matching the
                # hard-Kill path handled by ``handle_dashboard_stop``. #245.
                fail_data["stopped_by_user"] = True
            if self._subworkflow_depth == 0 and self._execution_session.coordinated:
                # Root orchestration owns this intent even if its timeout sealed admission.
                # Resource callbacks still pass through the sealed event/checkpoint guards.
                self._pending_terminal_event = ("workflow_failed", fail_data)
                self._pending_checkpoint_error = e
            else:
                self._emit("workflow_failed", fail_data)
                self._save_checkpoint_on_failure(e)
            raise
        except Exception as e:
            self._emit(
                "workflow_failed",
                {
                    "error_type": type(e).__name__,
                    "message": str(e),
                    "agent_name": self._current_agent_name,
                },
            )
            self._save_checkpoint_on_failure(e)
            raise
        except asyncio.CancelledError:
            # Normal cancellation path (dashboard stop, parent process exit,
            # outer ``asyncio.wait_for`` timeout). Do NOT emit
            # ``workflow_failed`` or save a checkpoint here: the engine can't
            # tell *why* it was cancelled (a Stop/Kill vs. process teardown),
            # and emitting here would show a spurious "CancelledError" failure
            # whenever a user clicks Stop.
            #
            # For a dashboard-initiated Stop/Kill, the CLI wrapper
            # (``conductor.cli.run._execute_with_stop_signal``) detects that it
            # cancelled this task and calls ``handle_dashboard_stop`` once the
            # task is fully drained — that is what emits ``workflow_failed`` and
            # writes the best-effort checkpoint (issue #245). Other cancellation
            # sources (process exit, outer timeout) intentionally leave no
            # checkpoint. See issue #116 review.
            raise
        except BaseException as e:
            # Catch-all for exception classes that don't derive from
            # ``Exception`` (e.g. ``SystemExit`` raised by a misbehaving
            # library, fatal runtime errors). Without this arm the silent
            # Windows startup crash (#116) leaves no ``workflow_failed``
            # event in the JSONL log, making the failure invisible.
            #
            # Consumers that need notification for ``BaseException``
            # failures should subscribe to ``workflow_failed`` and check
            # the ``is_base_exception`` flag set below.
            #
            # The diagnostic side effects below (``_emit``,
            # ``_save_checkpoint_on_failure``) are wrapped in their own
            # ``try/except`` blocks: if either of them raised here, the
            # raised side-effect exception would replace the original
            # ``BaseException`` on its way out of this handler, masking
            # the exact crash we're trying to surface. Print a warning to
            # stderr instead so the diagnostic regression is visible, but
            # the ``raise`` at the end always re-raises the *original* ``e``.
            try:
                self._emit(
                    "workflow_failed",
                    {
                        "error_type": type(e).__name__,
                        "message": str(e),
                        "agent_name": self._current_agent_name,
                        "is_base_exception": True,
                    },
                )
            except Exception as emit_exc:  # noqa: BLE001 - must not mask `e`
                print(
                    f"conductor: WARNING: failed to emit workflow_failed for "
                    f"{type(e).__name__}: {emit_exc}",
                    file=sys.stderr,
                )
            try:
                self._save_checkpoint_on_failure(e)
            except Exception as ckpt_exc:  # noqa: BLE001 - must not mask `e`
                print(
                    f"conductor: WARNING: checkpoint save raised unexpectedly: {ckpt_exc}",
                    file=sys.stderr,
                )
            raise

    # Type-appropriate zero values for optional inputs with no declared default.
    # Using None causes templates to render the literal "None" instead of a clean
    # value, so we substitute a type-appropriate zero value up front.
    # Note: mutable types (array, object) return fresh copies via the method below.
    _TYPE_ZERO_VALUES: dict[str, Any] = {
        "string": "",
        "number": 0,
        "boolean": False,
    }

    def _zero_value_for_type(self, type_name: str) -> Any:
        """Return a type-appropriate zero value, with fresh copies for mutable types."""
        if type_name == "array":
            return []
        if type_name == "object":
            return {}
        return self._TYPE_ZERO_VALUES.get(type_name)

    def _apply_input_defaults(self, inputs: dict[str, Any]) -> dict[str, Any]:
        """Apply default values from input schema for missing optional inputs.

        This ensures all defined inputs are present in the context, either
        with provided values or their schema defaults. Optional inputs
        without an explicit default get a type-appropriate zero value
        (empty string, 0, false, [], {}) so they render cleanly in
        templates without requiring ``| default()`` guards.

        Args:
            inputs: The input values provided at runtime.

        Returns:
            Dictionary with all defined inputs, including defaults for missing optionals.
        """
        merged = inputs.copy()

        for name, input_def in self.config.workflow.input.items():
            if name not in merged:
                # Input not provided - check if it has a default or is optional
                if input_def.default is not None:
                    merged[name] = input_def.default
                elif not input_def.required:
                    # Optional with no explicit default — use type-appropriate
                    # zero value so templates render cleanly (not "None").
                    merged[name] = self._zero_value_for_type(input_def.type)

        return merged

    def _trim_context_if_needed(self) -> None:
        """Trim context if max_tokens is configured and exceeded.

        Uses the configured trim_strategy or defaults to drop_oldest.

        Note: When using multi-provider mode (registry), the summarize strategy
        requires a provider but may not have one available. In that case,
        it falls back to drop_oldest.
        """
        context_config = self.config.workflow.context
        if context_config.max_tokens is None:
            return

        current_tokens = self.context.estimate_context_tokens()
        if current_tokens <= context_config.max_tokens:
            return

        strategy = context_config.trim_strategy or "drop_oldest"

        # Get provider for summarize strategy
        # In multi-provider mode, use the default provider if available
        provider = None
        if strategy == "summarize":
            if self._single_provider is not None:
                provider = self._single_provider
            elif self._registry is not None:
                # Check if the default provider is already active
                default_type = self._registry.default_provider_type
                if self._registry.is_provider_active(default_type):
                    provider = self._registry.get_active_providers().get(default_type)
                # If no provider is active yet, fall back to drop_oldest
                if provider is None:
                    logger.debug(
                        "Summarize strategy unavailable in multi-provider mode "
                        "before first agent execution. Falling back to drop_oldest."
                    )
                    strategy = "drop_oldest"

        self.context.trim_context(
            max_tokens=context_config.max_tokens,
            strategy=strategy,
            provider=provider,
        )

    async def _check_iteration_with_prompt(self, agent_name: str) -> None:
        """Check iteration limit with interactive prompt on limit reached.

        This method wraps the standard iteration check with interactive handling.
        When the limit is reached, it prompts the user for additional iterations
        instead of immediately raising MaxIterationsError.

        Args:
            agent_name: Name of agent about to execute.

        Raises:
            MaxIterationsError: If limit exceeded and user chooses not to continue.

        Emits:
            ``iteration_limit_reached`` before the gate, and
            ``iteration_limit_resolved`` after — even when the prompt raises an
            unexpected exception (with ``aborted=True``). See issue #134.
        """
        try:
            self.limits.check_iteration(agent_name)
        except MaxIterationsError:
            # Surface the gate to subscribers (web dashboard, JSONL log) before
            # blocking on the console prompt — otherwise the workflow appears
            # silently stalled when monitored via --web. See issue #134.
            recent_history = self.limits.execution_history[-5:]
            gate_id = uuid.uuid4().hex
            self._emit(
                "iteration_limit_reached",
                {
                    "agent_name": agent_name,
                    "gate_id": gate_id,
                    "current_iteration": self.limits.current_iteration,
                    "max_iterations": self.limits.max_iterations,
                    "agent_history": recent_history,
                    "possible_loop": len(set(recent_history[-3:])) <= 1
                    and len(recent_history) >= 3,
                    "skip_gates": self.max_iterations_handler.skip_gates,
                },
            )

            # Wrap resolved emission in an outer finally so the dashboard gate
            # always closes — even if the prompt itself raises (EOFError on
            # non-TTY, KeyboardInterrupt race, asyncio.CancelledError, etc.).
            # Without this guarantee, the original #134 symptom recurs on the
            # error path.
            result: MaxIterationsPromptResult | None = None
            try:
                await self._suspend_listener()
                try:
                    result = await self._resolve_max_iterations_gate(gate_id=gate_id)
                finally:
                    await self._resume_listener()
            finally:
                self._emit(
                    "iteration_limit_resolved",
                    {
                        "agent_name": agent_name,
                        "gate_id": gate_id,
                        "continue_execution": (
                            result.continue_execution if result is not None else False
                        ),
                        "additional_iterations": (
                            result.additional_iterations if result is not None else 0
                        ),
                        "aborted": result is None,
                    },
                )

            if result.continue_execution:
                self.limits.increase_limit(result.additional_iterations)
                # Re-check should now pass
                self.limits.check_iteration(agent_name)
            else:
                raise  # Re-raise MaxIterationsError

    async def _check_parallel_group_iteration_with_prompt(
        self, group_name: str, agent_count: int
    ) -> None:
        """Check parallel group iteration limit with interactive prompt.

        This method wraps the parallel group iteration check with interactive handling.
        When the limit would be exceeded, it prompts the user for additional iterations.

        Args:
            group_name: Name of parallel group about to execute.
            agent_count: Number of agents in the parallel group.

        Raises:
            MaxIterationsError: If limit exceeded and user chooses not to continue.

        Emits:
            ``iteration_limit_reached`` before the gate, and
            ``iteration_limit_resolved`` after — even when the prompt raises an
            unexpected exception (with ``aborted=True``). See issue #134.
        """
        try:
            self.limits.check_parallel_group_iteration(group_name, agent_count)
        except MaxIterationsError:
            # See _check_iteration_with_prompt — same dashboard-visibility fix
            # for parallel groups (issue #134). Note: agent_history here is
            # the cross-group execution list, so the possible_loop heuristic
            # may surface false positives for true parallel patterns.
            recent_history = self.limits.execution_history[-5:]
            gate_id = uuid.uuid4().hex
            self._emit(
                "iteration_limit_reached",
                {
                    "group_name": group_name,
                    "gate_id": gate_id,
                    "agent_count": agent_count,
                    "current_iteration": self.limits.current_iteration,
                    "max_iterations": self.limits.max_iterations,
                    "agent_history": recent_history,
                    "possible_loop": len(set(recent_history[-3:])) <= 1
                    and len(recent_history) >= 3,
                    "skip_gates": self.max_iterations_handler.skip_gates,
                },
            )

            # Wrap resolved emission in an outer finally so the dashboard gate
            # always closes — see _check_iteration_with_prompt for the rationale.
            result: MaxIterationsPromptResult | None = None
            try:
                await self._suspend_listener()
                try:
                    result = await self._resolve_max_iterations_gate(gate_id=gate_id)
                finally:
                    await self._resume_listener()
            finally:
                self._emit(
                    "iteration_limit_resolved",
                    {
                        "group_name": group_name,
                        "gate_id": gate_id,
                        "continue_execution": (
                            result.continue_execution if result is not None else False
                        ),
                        "additional_iterations": (
                            result.additional_iterations if result is not None else 0
                        ),
                        "aborted": result is None,
                    },
                )

            if result.continue_execution:
                self.limits.increase_limit(result.additional_iterations)
                # Re-check should now pass
                self.limits.check_parallel_group_iteration(group_name, agent_count)
            else:
                raise  # Re-raise MaxIterationsError

    async def _resolve_max_iterations_gate(self, *, gate_id: str) -> MaxIterationsPromptResult:
        """Resolve a max-iterations gate, choosing CLI / web / race per environment.

        Resolution policy (issue #198):

        - ``skip_gates``: handler auto-stops; no UI.
        - No web dashboard attached: existing CLI prompt path
          (``EOFError`` → stop when stdin isn't a TTY).
        - Web dashboard + (bg mode or non-TTY stdin): **web-only** wait. The
          CLI prompt is deliberately NOT invoked because ``IntPrompt.ask``
          would synchronously raise ``EOFError`` (stdin=DEVNULL in
          ``--web-bg``), get coerced to ``0`` (stop), and race-win every
          dashboard click. That was the original ``--web-bg`` silent-exit
          bug. Also watches ``stop_event`` so ``POST /api/stop`` can
          terminate the wait.
        - Web dashboard + TTY foreground (``--web`` from a real terminal):
          race the CLI prompt against the web response. Whichever the user
          completes first wins; the loser is cancelled.

        Args:
            gate_id: Unique id emitted on the corresponding
                ``iteration_limit_reached`` event. The web client echoes
                this back so we ignore stale responses.

        Returns:
            The user's decision. Never ``None`` — abort/cancel paths are
            handled by the calling code's outer ``finally`` block, which
            converts a missing result into ``aborted=True``.

        Raises:
            asyncio.CancelledError: If the workflow is cancelled while
                this gate is waiting (e.g. process shutdown, parent task
                cancelled). The caller's outer ``finally`` detects this
                via ``result is None`` and emits
                ``iteration_limit_resolved`` with ``aborted=True`` before
                the exception propagates.
        """
        handler = self.max_iterations_handler
        current = self.limits.current_iteration
        maxim = self.limits.max_iterations
        history = self.limits.execution_history

        # 0. `fail` policy → never wait for a human to raise the limit.
        if self.gate_policy == "fail":
            recent = ", ".join(history[-5:]) or "none"
            raise HumanGatePolicyError(
                "The iteration limit was reached and raising it needs a human decision",
                gate_name="max_iterations",
                prompt=(
                    f"Iteration limit reached ({current}/{maxim}). Allow more iterations? "
                    f"Recent steps: {recent}"
                ),
            )

        # 1. skip_gates → handler auto-stops; no UI.
        if handler.skip_gates:
            return await handler.handle_limit_reached(
                current_iteration=current,
                max_iterations=maxim,
                agent_history=history,
            )

        # 2. No web dashboard → existing CLI-only behavior (TTY or EOF→stop).
        if self._web_dashboard is None:
            return await handler.handle_limit_reached(
                current_iteration=current,
                max_iterations=maxim,
                agent_history=history,
            )

        # 3. Web dashboard + bg or non-TTY → web-only wait.
        cli_usable = not self._bg_mode and sys.stdin.isatty()
        if not cli_usable:
            return await self._wait_for_web_iteration_limit(gate_id)

        # 4. Web dashboard + TTY → race CLI vs web.
        cli_task = asyncio.create_task(
            handler.handle_limit_reached(
                current_iteration=current,
                max_iterations=maxim,
                agent_history=history,
            ),
            name="iter_limit_cli",
        )
        web_task = asyncio.create_task(
            self._wait_for_web_iteration_limit(gate_id),
            name="iter_limit_web",
        )
        done, pending = await asyncio.wait(
            {cli_task, web_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        await self._drain_iteration_limit_losers(pending)
        winner = done.pop()
        return winner.result()

    async def _wait_for_web_iteration_limit(self, gate_id: str) -> MaxIterationsPromptResult:
        """Wait for the dashboard to resolve a max-iterations gate.

        Races the gate response against the dashboard's stop signal so a
        ``POST /api/stop`` or ``POST /api/kill`` while waiting (e.g. the
        user closes the dashboard tab and uses ``conductor stop``) doesn't
        leave the workflow blocked forever.

        Args:
            gate_id: Unique id of the gate being awaited.

        Returns:
            ``MaxIterationsPromptResult`` reflecting the user's choice, or
            a stop result if the dashboard stop signal fires first.
        """
        assert self._web_dashboard is not None  # noqa: S101

        response_task = asyncio.create_task(
            self._web_dashboard.wait_for_iteration_limit_response(gate_id),
            name="iter_limit_response",
        )
        stop_task = asyncio.create_task(
            self._web_dashboard.wait_for_stop(),
            name="iter_limit_stop",
        )

        try:
            done, pending = await asyncio.wait(
                {response_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
        except asyncio.CancelledError:
            response_task.cancel()
            stop_task.cancel()
            raise

        await self._drain_iteration_limit_losers(pending)

        if response_task in done:
            msg = response_task.result()
            raw = msg.get("additional_iterations", 0)
            try:
                additional = max(0, int(raw))
            except (TypeError, ValueError):
                # Frontend bug or corrupted payload — degrade to stop so the
                # workflow doesn't hang, but surface the malformed value so
                # the underlying bug isn't silent (issue #198 review).
                logger.warning(
                    "Iteration-limit gate %s received malformed "
                    "additional_iterations=%r; treating as stop.",
                    gate_id,
                    raw,
                )
                additional = 0
            return MaxIterationsPromptResult(
                continue_execution=additional > 0,
                additional_iterations=additional,
            )

        # stop_task won the race — treat as explicit stop. Log so a
        # post-mortem can distinguish a dashboard-stop (POST /api/stop or
        # /api/kill) from the user clicking the modal's Stop button, which
        # produces the same MaxIterationsPromptResult shape (issue #198
        # review).
        logger.info(
            "Iteration-limit gate %s resolved by dashboard stop signal",
            gate_id,
        )
        return MaxIterationsPromptResult(
            continue_execution=False,
            additional_iterations=0,
        )

    @staticmethod
    async def _drain_iteration_limit_losers(pending: set[asyncio.Task[Any]]) -> None:
        """Cancel and await the loser tasks of an iteration-limit race.

        ``CancelledError`` is the expected outcome and is swallowed. Any
        other exception means the loser task hit a real bug — log it with
        traceback so the underlying defect isn't silent, even though the
        winner already determined control flow (issue #198 review).
        """
        for task in pending:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.warning(
                    "Iteration-limit %s task raised after cancellation",
                    task.get_name(),
                    exc_info=True,
                )

    def _find_agent(self, name: str) -> StepDef | None:
        """Find agent by name.

        Args:
            name: The agent name to find.

        Returns:
            The agent definition if found, None otherwise.
        """
        return next((a for a in self.config.agents if a.name == name), None)

    def _find_parallel_group(self, name: str) -> ParallelGroup | None:
        """Find parallel group by name.

        Args:
            name: The parallel group name to find.

        Returns:
            The parallel group definition if found, None otherwise.
        """
        return next((p for p in self.config.parallel if p.name == name), None)

    def _find_for_each_group(self, name: str) -> ForEachDef | None:
        """Find for-each group by name.

        Args:
            name: The for-each group name to find.

        Returns:
            The for-each group definition if found, None otherwise.
        """
        return next((f for f in self.config.for_each if f.name == name), None)

    def _resolve_array_reference(self, source: str) -> list[Any]:
        """Resolve a source reference to a runtime array from workflow context.

        Navigates dotted path notation to extract an array from agent outputs
        or workflow inputs. Handles the same wrapping logic as build_for_agent
        (regular agents are wrapped with {"output": ...}, parallel/for-each
        groups are stored directly).

        Supports two reference styles:
        - Agent output: ``finder.output.kpis`` → agent_outputs["finder"]["output"]["kpis"]
        - Workflow input: ``workflow.input.items`` → workflow_inputs["items"]

        Args:
            source: Dotted path reference (e.g., 'finder.output.kpis'
                or 'workflow.input.items').

        Returns:
            The resolved array (list).

        Raises:
            ExecutionError: If path doesn't exist, value is not an array.
        """
        parts = source.split(".")

        if len(parts) < 3:
            raise ExecutionError(
                f"Invalid source reference format: '{source}'",
                suggestion=(
                    "Source must have at least 3 parts "
                    "(e.g., 'agent_name.output.field' or 'workflow.input.field')"
                ),
            )

        # Handle workflow.input.* references
        if parts[0] == "workflow" and parts[1] == "input":
            return self._resolve_workflow_input_array(source, parts[2:])

        # First part is the agent name
        agent_name = parts[0]

        # Check if agent output exists
        if agent_name not in self.context.agent_outputs:
            # Provide helpful suggestion about execution order
            executed = list(self.context.agent_outputs.keys())
            if executed:
                raise ExecutionError(
                    f"Agent '{agent_name}' output not found for source '{source}'",
                    suggestion=f"Agent '{agent_name}' must execute before this for-each group. "
                    f"Executed agents so far: {executed}",
                )
            else:
                raise ExecutionError(
                    f"Agent '{agent_name}' output not found for source '{source}'",
                    suggestion=f"Agent '{agent_name}' must execute before this for-each group",
                )

        # Get the agent's raw output
        raw_output = self.context.agent_outputs[agent_name]

        # Wrap regular agent outputs with {"output": ...}
        # (matches the behavior of build_for_agent)
        is_group_output = self.context.is_group_output(agent_name)
        wrapped_output = raw_output if is_group_output else {"output": raw_output}

        # Navigate through the dotted path (starting from second part)
        current = wrapped_output
        path_traversed = [agent_name]

        for part in parts[1:]:
            path_traversed.append(part)

            if not isinstance(current, dict):
                parent_path = ".".join(path_traversed[:-1])
                raise ExecutionError(
                    f"Cannot navigate to '{part}' in source '{source}': "
                    f"'{parent_path}' is not a dictionary (type: {type(current).__name__})",
                    suggestion=f"Check that '{parent_path}' returns a dictionary structure",
                )

            if part not in current:
                parent_path = ".".join(path_traversed[:-1])
                available_keys = list(current.keys()) if isinstance(current, dict) else []
                raise ExecutionError(
                    f"Field '{part}' not found in '{parent_path}' for source '{source}'",
                    suggestion=(
                        f"Available keys: {available_keys}"
                        if available_keys
                        else f"Check the output structure of '{agent_name}'"
                    ),
                )

            current = current[part]

        # Validate that the final value is a list or tuple
        if not isinstance(current, (list, tuple)):
            raise ExecutionError(
                f"Source '{source}' resolved to {type(current).__name__}, expected list or tuple",
                suggestion=f"Ensure '{source}' returns an array/list from the agent output",
            )

        return current

    def _resolve_workflow_input_array(self, source: str, field_parts: list[str]) -> list[Any]:
        """Resolve a workflow.input.* reference to a runtime array.

        Navigates into ``self.context.workflow_inputs`` using the remaining
        dotted path segments after ``workflow.input``.

        Args:
            source: The full dotted source string (for error messages).
            field_parts: Path segments after ``workflow.input``
                (e.g., ``["items"]`` for ``workflow.input.items``).

        Returns:
            The resolved array (list).

        Raises:
            ExecutionError: If the path doesn't exist or value is not an array.
        """
        if not field_parts:
            raise ExecutionError(
                f"Invalid source reference: '{source}'",
                suggestion="workflow.input references need a field name "
                "(e.g., 'workflow.input.items')",
            )

        current: Any = self.context.workflow_inputs
        path_traversed = ["workflow", "input"]

        for part in field_parts:
            path_traversed.append(part)

            if not isinstance(current, dict):
                parent_path = ".".join(path_traversed[:-1])
                raise ExecutionError(
                    f"Cannot navigate to '{part}' in source '{source}': "
                    f"'{parent_path}' is not a dictionary (type: {type(current).__name__})",
                    suggestion=f"Check that '{parent_path}' returns a dictionary structure",
                )

            if part not in current:
                parent_path = ".".join(path_traversed[:-1])
                available_keys = list(current.keys()) if isinstance(current, dict) else []
                raise ExecutionError(
                    f"Field '{part}' not found in '{parent_path}' for source '{source}'",
                    suggestion=(
                        f"Available keys: {available_keys}"
                        if available_keys
                        else "Check the workflow input parameters"
                    ),
                )

            current = current[part]

        # Handle JSON string inputs (CLI passes arrays as strings)
        if isinstance(current, str):
            try:
                parsed = json.loads(current)
            except (ValueError, TypeError):
                raise ExecutionError(
                    f"Source '{source}' resolved to a string that is not valid JSON: {current!r}",
                    suggestion="Ensure the input is a JSON array string "
                    '(e.g., --input items=\'["a", "b"]\')',
                ) from None
            if not isinstance(parsed, list):
                raise ExecutionError(
                    f"Source '{source}' parsed from JSON string but got "
                    f"{type(parsed).__name__}, expected array",
                    suggestion="Ensure the input is a JSON array "
                    '(e.g., --input items=\'["a", "b"]\')',
                )
            return parsed

        if not isinstance(current, (list, tuple)):
            raise ExecutionError(
                f"Source '{source}' resolved to {type(current).__name__}, expected list or tuple",
                suggestion=f"Ensure '{source}' contains an array value",
            )

        return list(current)

    def _inject_loop_variables(
        self,
        context: dict[str, Any],
        var_name: str,
        item: Any,
        index: int,
        key: str | None = None,
    ) -> None:
        """Inject loop variables into an agent's context dictionary.

        This method modifies the context dictionary in-place to add loop variables
        that are accessible in agent templates during for-each execution.

        Loop variables injected:
        - {{ <var_name> }}: The current item from the array
        - {{ _index }}: Zero-based index of the current item
        - {{ _key }}: Extracted key value (if key_by is specified in ForEachDef)

        Example:
            For-each definition: `for_each.as_="kpi"`, item={kpi_id: "K1"}, index=0
            After injection, templates can use:
            - {{ kpi.kpi_id }} → "K1"
            - {{ _index }} → 0
            - {{ _key }} → "K1" (if key_by="kpi.kpi_id")

        Args:
            context: The context dictionary to inject variables into (modified in-place).
            var_name: The loop variable name (from ForEachDef.as_).
            item: The current array item being processed.
            index: Zero-based index of the current item in the source array.
            key: Optional extracted key value (if key_by is specified).

        Note:
            This method assumes var_name has already been validated to not conflict
            with reserved names (workflow, context, output, _index, _key).
        """
        # Inject the loop variable (e.g., {{ kpi }})
        context[var_name] = item

        # Inject the index variable (e.g., {{ _index }})
        context["_index"] = index

        # Inject the key variable if provided (e.g., {{ _key }})
        if key is not None:
            context["_key"] = key

    async def _execute_parallel_group(self, parallel_group: ParallelGroup) -> ParallelGroupOutput:
        """Execute agents in parallel with context isolation.

        This method:
        1. Creates an immutable context snapshot for all parallel agents
        2. Executes all agents concurrently using asyncio.gather()
        3. Aggregates successful outputs and errors
        4. Applies the failure mode policy

        Args:
            parallel_group: The parallel group definition.

        Returns:
            ParallelGroupOutput with aggregated outputs and errors.

        Raises:
            ExecutionError: Based on failure_mode:
                - fail_fast: Immediately on first agent failure
                - all_or_nothing: If any agent fails after all complete
                - continue_on_error: If all agents fail
        """
        # Failure routing is sequential-only; refuse a member that declares it
        # before any member is dispatched (a model_copy skips schema checks).
        for name in parallel_group.agents:
            member = self._find_agent(name)
            if getattr(member, "on_failure", None) is not None:
                raise ConfigurationError(
                    f"Agent '{name}' in parallel group '{parallel_group.name}' cannot "
                    "declare on_failure; failures of parallel members are handled by the "
                    "group's failure_mode"
                )

        # Verbose: Log parallel group start
        self._emit(
            "parallel_started",
            {
                "group_name": parallel_group.name,
                "agents": parallel_group.agents,
            },
        )

        # Track timing for summary
        _group_start = _time.time()

        # Create immutable context snapshot
        context_snapshot = copy.deepcopy(self.context)

        # Find and validate agents immediately
        agent_names = parallel_group.agents
        agents = []
        for name in agent_names:
            agent = self._find_agent(name)
            if agent is None:
                raise ExecutionError(
                    f"Agent not found in parallel group: {name}",
                    suggestion=f"Ensure '{name}' is defined in the workflow",
                )
            agents.append(agent)

        async def execute_single_agent(agent: StepDef) -> tuple[str, Any]:
            """Execute a single agent with the context snapshot.

            Returns:
                Tuple of (agent_name, output_content, elapsed, model, tokens)

            Raises:
                Exception: Any exception from agent execution (wrapped).
            """
            _agent_start = _time.time()
            if self._workspace_persistence() is not None:
                self._mint_attempt(f"{parallel_group.name}.{agent.name}")
            output_for_error: AgentOutput | None = None
            try:
                # Build context for this agent using the snapshot
                agent_context = context_snapshot.build_for_agent(
                    agent.name,
                    agent.input,
                    mode=self.config.workflow.context.mode,
                    agent_type=agent.type,
                )

                # `set` steps are pure context transformations — no provider,
                # no event_callback, no usage accounting. Validator forbids
                # same-group dependencies in their templates, so the pre-group
                # snapshot is the right thing to render against. We still
                # emit set_started/set_completed/set_failed via _run_set_step
                # so the dashboard renders set nodes consistently with the
                # linear path.
                if isinstance(agent, SetStepDef):
                    set_output = await self._run_set_step(agent, agent_context)
                    _agent_elapsed = _time.time() - _agent_start
                    self._emit(
                        "parallel_agent_completed",
                        {
                            "group_name": parallel_group.name,
                            "agent_name": agent.name,
                            "elapsed": _agent_elapsed,
                            "model": "",
                            "tokens": 0,
                            "input_tokens": 0,
                            "output_tokens": 0,
                            "cost_usd": 0.0,
                            "context_window_used": 0,
                            "context_window_max": None,
                            "agent_type": "set",
                        },
                    )
                    return (agent.name, set_output.value)

                # `mcp` steps are provider-free tool calls; per-server
                # serialization lives inside _run_mcp_step (slot lock). Like
                # the set branch above: no `parallel_agent_started` (that
                # event is LLM-only), and `parallel_agent_completed` carries
                # no `output` field — the no-values policy for step events.
                if isinstance(agent, MCPStepDef):
                    mcp_envelope = await self._run_mcp_step(
                        agent,
                        agent_context,
                        event_fields={"group_name": parallel_group.name},
                    )
                    _agent_elapsed = _time.time() - _agent_start
                    self._emit(
                        "parallel_agent_completed",
                        {
                            "group_name": parallel_group.name,
                            "agent_name": agent.name,
                            "elapsed": _agent_elapsed,
                            "model": "",
                            "tokens": 0,
                            "cost_usd": 0.0,
                            "context_window_used": 0,
                            "context_window_max": None,
                            "agent_type": "mcp",
                        },
                    )
                    return (agent.name, mcp_envelope)

                # `decision` steps run on the root Copilot provider without a
                # session. An ``ok: false`` result is an ordinary member
                # output, not a member failure; only template/eligibility
                # errors reach the except arm below.
                if isinstance(agent, DecisionStepDef):
                    self._emit(
                        "parallel_agent_started",
                        {
                            "group_name": parallel_group.name,
                            "agent_name": agent.name,
                            "agent_type": "decision",
                            "provider": self._decision_root_provider_name(),
                        },
                    )
                    decision_run = await self._run_decision_step(
                        agent, agent_context, usage_label=agent.name
                    )
                    self._emit(
                        "parallel_agent_completed",
                        {
                            "group_name": parallel_group.name,
                            "agent_name": agent.name,
                            "elapsed": decision_run.elapsed,
                            **decision_run.event_fields(),
                            "context_window_used": None,
                            "context_window_max": None,
                        },
                    )
                    return (agent.name, decision_run.output)

                # Resolve working_dir / settings_dir for provider-backed LLM agents against
                # this agent's own (pre-group snapshot) context. `set` steps
                # returned above; other types in a parallel group are LLM agents.
                # The static validator rejects every other variant in parallel
                # groups, but a directly-constructed engine skips it.
                if not isinstance(agent, AgentDef):
                    raise ExecutionError(
                        f"Step '{agent.name}' of type {agent.type!r} cannot execute "
                        "in a parallel group"
                    )
                realm = self._agent_realm(agent.name)
                resolved_agent = self._resolve_agent_for_execution(agent, agent_context, realm)

                # The per-member event can report a literal working_dir; the
                # pre-context parallel_started envelope stays unchanged.
                event_provider = self._provider_name_for(resolved_agent)
                self._emit(
                    "parallel_agent_started",
                    {
                        "group_name": parallel_group.name,
                        "agent_name": agent.name,
                        "working_dir": self._agent_event_working_dir(agent, resolved_agent, realm),
                        **self._agent_attempt_field(
                            resolved_agent, f"{parallel_group.name}.{agent.name}"
                        ),
                        "settings_dir": resolved_agent.settings_dir,
                        "provider": event_provider,
                        "native_otel_spans_active": self._native_otel_spans_active_for(
                            event_provider, realm
                        ),
                        **(
                            {"execution_backend": realm.name, "realm_image": realm.image}
                            if realm
                            else {}
                        ),
                    },
                )

                # Execute agent (get executor for multi-provider support)
                executor = await self._get_executor_for_agent(resolved_agent, realm)
                resolved_agent = self._ordinary_agent_for_dispatch(resolved_agent, executor, realm)
                event_callback = self._make_event_callback(agent.name)
                guidance_section = self.context.get_guidance_prompt_section()
                primary_prompts: list[str] = []
                recovery = self._recovery_identity(
                    parallel_group.name,
                    iteration=context_snapshot.current_iteration,
                    member=agent.name,
                )
                self._restart_settled_invocation(recovery)
                output, validated = await self._execute_primary_agent(
                    resolved_agent,
                    executor,
                    agent_context,
                    guidance_section,
                    event_callback,
                    realm,
                    started_at=_agent_start,
                    primary_prompts=primary_prompts,
                    recovery=recovery,
                )
                output_for_error = output
                _agent_elapsed = _time.time() - _agent_start

                # Validator: grade output and re-run once on failure
                if resolved_agent.validator and not output.partial and not validated:
                    output = await self._apply_validator(
                        resolved_agent,
                        output,
                        _agent_elapsed,
                        agent_context,
                        executor,
                        guidance_section,
                        event_callback,
                        realm=realm,
                        primary_prompts=primary_prompts,
                    )
                    output_for_error = output
                    _agent_elapsed = _time.time() - _agent_start

                # Record usage and calculate cost
                pricing_source = await self._ensure_pricing_resolved(
                    resolved_agent, output.model, realm
                )
                usage = self.usage_tracker.record(
                    agent.name, output, _agent_elapsed, pricing_source
                )
                if output.session_seconds is not None:
                    self.usage_tracker.record_sandbox(
                        f"{agent.name} (sandbox)", output.session_seconds
                    )

                self._emit(
                    "parallel_agent_completed",
                    {
                        "group_name": parallel_group.name,
                        "agent_name": agent.name,
                        "elapsed": _agent_elapsed,
                        "model": output.model,
                        "tokens": output.tokens_used,
                        "input_tokens": output.input_tokens,
                        "output_tokens": output.output_tokens,
                        "cost_usd": usage.cost_usd,
                        **(
                            {"execution_backend": realm.name, "realm_image": realm.image}
                            if realm
                            else {}
                        ),
                        **_billing_mode_field(usage.billing_mode),
                        **await self._context_window_fields(resolved_agent, output, realm),
                    },
                )

                # The group accepts this member's output (even a partial one),
                # so a replay of the group must not resume its session.
                self._settle_invocation(recovery)

                # Individual parallel agents are counted toward iteration limit
                # at the parallel group level after all agents complete
                return (agent.name, output.content)
            except ValidatorInterrupted:
                raise
            except Exception as e:
                _agent_elapsed = _time.time() - _agent_start

                # Verbose: Log agent failure
                self._emit(
                    "parallel_agent_failed",
                    {
                        "group_name": parallel_group.name,
                        "agent_name": agent.name,
                        "elapsed": _agent_elapsed,
                        "error_type": type(e).__name__,
                        "message": str(e),
                        "input_tokens": (
                            output_for_error.input_tokens if output_for_error is not None else None
                        ),
                        "output_tokens": (
                            output_for_error.output_tokens if output_for_error is not None else None
                        ),
                    },
                )

                # Wrap exception with agent name and timing for better error reporting
                if not hasattr(e, "_parallel_agent_name"):
                    e._parallel_agent_name = agent.name  # type: ignore
                if not hasattr(e, "_parallel_agent_elapsed"):
                    e._parallel_agent_elapsed = _agent_elapsed  # type: ignore
                raise

        # Execute based on failure mode
        parallel_output = ParallelGroupOutput()

        if parallel_group.failure_mode == "fail_fast":
            # Fail immediately on first error. Tasks are created explicitly so
            # that on failure the siblings can be cancelled and drained before
            # propagating: gather() alone leaves them running, and an in-flight
            # step (e.g. an mcp call) must not outlive the group — it would
            # race manager cleanup in run()'s finally and emit late events
            # after the failure.
            tasks = [asyncio.ensure_future(execute_single_agent(agent)) for agent in agents]
            try:
                # Shield the gather: the gathering future re-cascades every
                # cancel() of this task to the children, and it stays pending
                # while a cancelled child is still in cleanup — so a second
                # cancel arriving mid-cleanup would re-cancel the child and
                # kill its cleanup (_must_cancel). The except arm cancels each
                # child exactly once instead; shield detaches the cascade.
                results = await asyncio.shield(asyncio.gather(*tasks, return_exceptions=False))
                # All succeeded
                for agent_name, output_content in results:
                    parallel_output.outputs[agent_name] = output_content

            except BaseException as e:
                # BaseException, not Exception: a child completing with
                # CancelledError (a BaseException) propagates out of gather
                # WITHOUT entering an except-Exception arm, and external
                # cancellation of this group lands here as CancelledError too
                # — either way the siblings must be cancelled and drained
                # before anything propagates, or an in-flight step (e.g. an
                # mcp call) outlives the group and races manager cleanup in
                # run()'s finally. The drain is re-cancellation-proof: a
                # second cancel() arriving mid-drain must not abandon it.
                await _cancel_and_drain_group_tasks(tasks)

                # Cancellation semantics are preserved by re-raising
                # non-Exception base exceptions (CancelledError from a child
                # or from external cancellation, GeneratorExit) unchanged —
                # converting them to a group failure would defeat the
                # engine's cancellation handling upstream.
                if isinstance(e, ValidatorInterrupted) or not isinstance(e, Exception):
                    raise
                # A gate-policy refusal is the run's outcome, not a member failure.
                policy_error = find_gate_policy_error(e)
                if policy_error is not None:
                    raise policy_error from None

                # Extract agent name and exception type from wrapped exception
                agent_name = getattr(e, "_parallel_agent_name", "unknown")
                exception_type = type(e).__name__

                # Create error message with exception type and mode
                if agent_name != "unknown":
                    error_msg = (
                        f"Agent '{agent_name}' in parallel group '{parallel_group.name}' "
                        f"failed (fail_fast mode): {exception_type}: {str(e)}"
                    )
                else:
                    error_msg = (
                        f"Parallel group '{parallel_group.name}' failed (fail_fast mode): "
                        f"{exception_type}: {str(e)}"
                    )

                suggestion = getattr(e, "suggestion", None)
                raise ExecutionError(
                    error_msg,
                    suggestion=suggestion or "Check agent configuration and inputs",
                ) from e
            finally:
                # Verbose: Log summary even on failure
                _group_elapsed = _time.time() - _group_start
                self._emit(
                    "parallel_completed",
                    {
                        "group_name": parallel_group.name,
                        "success_count": len(parallel_output.outputs),
                        "failure_count": len(parallel_output.errors),
                        "elapsed": _group_elapsed,
                    },
                )

        elif parallel_group.failure_mode == "continue_on_error":
            # Collect all results and exceptions
            results = await asyncio.gather(
                *[execute_single_agent(agent) for agent in agents],
                return_exceptions=True,
            )

            # Separate successes and failures
            for i, result in enumerate(results):
                agent_name = agent_names[i]

                if isinstance(result, (asyncio.CancelledError, ValidatorInterrupted)):
                    raise result
                if (
                    isinstance(result, BaseException)
                    and (policy_error := find_gate_policy_error(result)) is not None
                ):
                    # A gate-policy refusal fails the run even under continue_on_error.
                    raise policy_error
                if isinstance(result, Exception):
                    # Agent failed - store error
                    parallel_output.errors[agent_name] = ParallelAgentError(
                        agent_name=agent_name,
                        exception_type=type(result).__name__,
                        message=str(result),
                        suggestion=getattr(result, "suggestion", None),
                    )
                else:
                    # Agent succeeded - store output
                    # result is a tuple (agent_name, output_content) when not an Exception
                    success_result: tuple[str, Any] = result  # type: ignore[assignment]
                    agent_name_from_result, output_content = success_result
                    parallel_output.outputs[agent_name_from_result] = output_content

            # Verbose: Log summary
            _group_elapsed = _time.time() - _group_start
            self._emit(
                "parallel_completed",
                {
                    "group_name": parallel_group.name,
                    "success_count": len(parallel_output.outputs),
                    "failure_count": len(parallel_output.errors),
                    "elapsed": _group_elapsed,
                },
            )

            # Fail if ALL agents failed
            if len(parallel_output.outputs) == 0:
                error_details = []
                for agent_name, error in parallel_output.errors.items():
                    error_line = f"  - {agent_name}: {error.exception_type}: {error.message}"
                    if error.suggestion:
                        error_line += f" (Suggestion: {error.suggestion})"
                    error_details.append(error_line)
                error_msg = (
                    f"All agents in parallel group '{parallel_group.name}' failed:\n"
                    + "\n".join(error_details)
                )
                raise ExecutionError(
                    error_msg,
                    suggestion="At least one agent must succeed in continue_on_error mode",
                )

        elif parallel_group.failure_mode == "all_or_nothing":
            # Execute all agents and collect results
            results = await asyncio.gather(
                *[execute_single_agent(agent) for agent in agents],
                return_exceptions=True,
            )

            # Separate successes and failures
            for i, result in enumerate(results):
                agent_name = agent_names[i]

                if isinstance(result, (asyncio.CancelledError, ValidatorInterrupted)):
                    raise result
                if (
                    isinstance(result, BaseException)
                    and (policy_error := find_gate_policy_error(result)) is not None
                ):
                    # A gate-policy refusal fails the run even under continue_on_error.
                    raise policy_error
                if isinstance(result, Exception):
                    # Agent failed - store error
                    parallel_output.errors[agent_name] = ParallelAgentError(
                        agent_name=agent_name,
                        exception_type=type(result).__name__,
                        message=str(result),
                        suggestion=getattr(result, "suggestion", None),
                    )
                else:
                    # Agent succeeded - store output
                    # result is a tuple (agent_name, output_content) when not an Exception
                    success_result: tuple[str, Any] = result  # type: ignore[assignment]
                    agent_name_from_result, output_content = success_result
                    parallel_output.outputs[agent_name_from_result] = output_content

            # Verbose: Log summary
            _group_elapsed = _time.time() - _group_start
            self._emit(
                "parallel_completed",
                {
                    "group_name": parallel_group.name,
                    "success_count": len(parallel_output.outputs),
                    "failure_count": len(parallel_output.errors),
                    "elapsed": _group_elapsed,
                },
            )

            # Fail if ANY agent failed
            if len(parallel_output.errors) > 0:
                error_details = []
                for agent_name, error in parallel_output.errors.items():
                    error_line = f"  - {agent_name}: {error.exception_type}: {error.message}"
                    if error.suggestion:
                        error_line += f" (Suggestion: {error.suggestion})"
                    error_details.append(error_line)
                success_count = len(parallel_output.outputs)
                failure_count = len(parallel_output.errors)
                error_msg = (
                    f"Parallel group '{parallel_group.name}' failed "
                    f"({success_count} succeeded, {failure_count} failed):\n"
                    + "\n".join(error_details)
                )
                raise ExecutionError(
                    error_msg,
                    suggestion="All agents must succeed in all_or_nothing mode",
                )

        return parallel_output

    def _extract_key_from_item(self, item: Any, key_by_path: str, fallback_index: int) -> str:
        """Extract a key from an item using a dotted path.

        Args:
            item: The item to extract the key from.
            key_by_path: Dotted path to the key field (e.g., "kpi.kpi_id").
            fallback_index: Index to use as fallback if extraction fails.

        Returns:
            The extracted key as a string, or the fallback index as a string if extraction fails.
        """
        try:
            # Navigate key_by path (e.g., "kpi.kpi_id")
            key_parts = key_by_path.split(".")
            current = item
            for part in key_parts:
                current = current[part] if isinstance(current, dict) else getattr(current, part)
            return str(current)
        except (KeyError, AttributeError, IndexError) as e:
            # Fallback to index-based key if extraction fails
            logger.debug(
                "Failed to extract key from item %s using '%s': %s. "
                "Falling back to index-based key.",
                fallback_index,
                key_by_path,
                e,
            )
            return str(fallback_index)

    def _can_collect_item_error(self, group: ForEachDef, error: Exception) -> bool:
        """Only turn known item failures into data, never a broken workflow or teardown."""
        if self._execution_session.sealed:
            return False
        if isinstance(group.agent, SetStepDef):
            # Conversion and output validation, not templates or ExecutionError
            # subclasses such as workflow deadlines and budget limits.
            return type(error) in (ExecutionError, ValidationError)
        if isinstance(group.agent, WorkflowStepDef) and isinstance(
            error, SubworkflowTerminatedError
        ):
            return True
        return isinstance(error, AgentTimeoutError) or failure_kind_of(error) is not None

    async def _execute_for_each_group(self, for_each_group: ForEachDef) -> ForEachGroupOutput:
        """Execute for-each group with batched parallel execution.

        This method:
        1. Resolves the source array from workflow context
        2. Creates an immutable context snapshot for all items
        3. Processes items in sequential batches of max_concurrent size
        4. Injects loop variables ({{ var }}, {{ _index }}, {{ _key }}) into each agent's context
        5. Aggregates outputs (list or dict based on key_by)
        6. Applies the failure mode policy

        Args:
            for_each_group: The for-each group definition.

        Returns:
            ForEachGroupOutput with aggregated outputs and errors. ``collect_errors``
            also returns when every item reports a recoverable failure.

        Raises:
            ExecutionError: Based on failure_mode:
                - fail_fast: Immediately on first item failure
                - all_or_nothing: If any item fails after all complete
                - continue_on_error: If all items fail
        """
        # Resolve the source array from context
        items = self._resolve_array_reference(for_each_group.source)

        # Reject unsupported inline variants before the empty-array early
        # return below can let them pass silently. The static validator
        # rejects these, but a directly-constructed engine skips it; the
        # per-item guard in execute_single_item stays as a second line.
        inline_agent = for_each_group.agent
        if not isinstance(
            inline_agent, (AgentDef, WorkflowStepDef, SetStepDef, MCPStepDef, DecisionStepDef)
        ):
            raise ExecutionError(
                f"Step of type {inline_agent.type!r} cannot execute "
                f"as the inline agent of for-each group '{for_each_group.name}'"
            )
        if getattr(inline_agent, "on_failure", None) is not None:
            raise ConfigurationError(
                f"For-each group '{for_each_group.name}' inline agent "
                f"'{inline_agent.name}' cannot declare on_failure; item failures are "
                "handled by the group's failure_mode"
            )

        # Handle empty arrays gracefully
        if not items:
            logger.debug(
                "For-each group '%s': Empty array, skipping execution",
                for_each_group.name,
            )
            # Return empty output with appropriate structure
            empty_outputs = {} if for_each_group.key_by else []
            return ForEachGroupOutput(outputs=empty_outputs, errors={}, count=0)

        collect_errors = for_each_group.failure_mode == "collect_errors"
        if for_each_group.key_by:
            item_keys = [
                self._extract_key_from_item(item, for_each_group.key_by, idx)
                for idx, item in enumerate(items)
            ]
            if collect_errors and len(set(item_keys)) != len(item_keys):
                raise ExecutionError(
                    f"For-each group '{for_each_group.name}' requires unique item keys "
                    "in collect_errors mode",
                    suggestion="Use a unique key_by field or omit key_by to use item indices.",
                )
        else:
            item_keys = [str(i) for i in range(len(items))]

        # Slot keys are identities, not output keys. Reserve every visible real
        # key first so a generated suffix never steals a later item's deep link.
        redactor = self._execution_session.redactor
        visible_slots = [redactor.scrub(f"{for_each_group.name}[{key}]") for key in item_keys]
        reserved_slots = set(visible_slots)
        used_slots: set[str] = set()
        item_slots: list[str] = []
        for index, (key, visible) in enumerate(zip(item_keys, visible_slots, strict=True)):
            slot = visible
            if slot in used_slots:
                suffix = index
                while slot in reserved_slots or slot in used_slots:
                    slot = redactor.scrub(f"{for_each_group.name}[{key}#{suffix}]")
                    suffix += 1
            used_slots.add(slot)
            item_slots.append(slot)

        self._emit(
            "for_each_started",
            {
                "group_name": for_each_group.name,
                "item_count": len(items),
                "max_concurrent": for_each_group.max_concurrent,
                "failure_mode": for_each_group.failure_mode,
            },
        )

        # Track timing for summary
        _group_start = _time.time()

        # Create immutable context snapshot (shared across all items)
        context_snapshot = copy.deepcopy(self.context)

        async def execute_single_item(item: Any, index: int, key: str) -> tuple[str, Any]:
            """Execute a single for-each item with injected loop variables.

            Returns:
                Tuple of (item_key, output_content)

            Raises:
                Exception: Any exception from agent execution (wrapped with metadata).
            """
            _item_start = _time.time()

            self._emit(
                "for_each_item_started",
                {
                    "group_name": for_each_group.name,
                    "item_key": key,
                    "index": index,
                },
            )

            try:
                # Build context for this item using the snapshot
                agent_context = context_snapshot.build_for_agent(
                    for_each_group.agent.name,
                    for_each_group.agent.input,
                    mode=self.config.workflow.context.mode,
                    agent_type=for_each_group.agent.type,
                )

                # Inject loop variables into context
                self._inject_loop_variables(
                    agent_context,
                    for_each_group.as_,
                    item,
                    index,
                    key if for_each_group.key_by else None,
                )

                # Execute agent — sub-workflow or regular
                if isinstance(for_each_group.agent, WorkflowStepDef):
                    # Build sub-workflow inputs using shared helper (consistent
                    # JSON-parse-with-fallback across all sub-workflow paths)
                    sub_inputs = self._build_subworkflow_inputs(for_each_group.agent, agent_context)

                    # Execute sub-workflow per-iteration. Build a unique slot
                    # key so concurrent iterations get distinct dashboard
                    # contexts (instead of stacking under one shared path).
                    iteration_slot_key = item_slots[index]
                    self._emit(
                        "subworkflow_started",
                        {
                            "agent_name": for_each_group.name,
                            "item_key": key,
                            "iteration": index + 1,
                            "workflow": for_each_group.agent.workflow,
                            "parent_path": list(getattr(self, "_dashboard_context_path", [])),
                            "slot_key": iteration_slot_key,
                        },
                    )
                    try:
                        output_content, child_usage = await self._execute_subworkflow_with_inputs(
                            for_each_group.agent,
                            sub_inputs,
                            slot_key=iteration_slot_key,
                        )
                    except Exception as exc:
                        _item_elapsed = _time.time() - _item_start
                        self._emit(
                            "subworkflow_failed",
                            {
                                "agent_name": for_each_group.name,
                                "item_key": key,
                                "iteration": index + 1,
                                "elapsed": _item_elapsed,
                                "error_type": type(exc).__name__,
                                "message": str(exc),
                                "parent_path": list(getattr(self, "_dashboard_context_path", [])),
                                "slot_key": iteration_slot_key,
                            },
                        )
                        raise
                    _item_elapsed = _time.time() - _item_start

                    self._emit(
                        "subworkflow_completed",
                        {
                            "agent_name": for_each_group.name,
                            "item_key": key,
                            "iteration": index + 1,
                            **self._subworkflow_completion_data(
                                output_content, _item_elapsed, child_usage
                            ),
                            "parent_path": list(getattr(self, "_dashboard_context_path", [])),
                            "slot_key": iteration_slot_key,
                        },
                    )

                    child_billing = child_usage.billing.to_wire()
                    self._emit(
                        "for_each_item_completed",
                        {
                            "group_name": for_each_group.name,
                            "item_key": key,
                            "index": index,
                            "elapsed": _item_elapsed,
                            "tokens": child_usage.total_tokens,
                            "cost_usd": child_usage.total_cost_usd or 0.0,
                            "output": output_content,
                            **({"billing": child_billing} if child_billing is not None else {}),
                        },
                    )
                    return (key, output_content)

                # Regular agent execution
                # `set` steps in for-each are pure context transformations
                # per item (e.g. building a normalised list of strings). No
                # provider, no event_callback, no usage accounting. We still
                # emit set_started/set_completed/set_failed via _run_set_step
                # so the dashboard renders per-item set nodes consistently
                # with the linear path.
                if isinstance(for_each_group.agent, SetStepDef):
                    set_output = await self._run_set_step(for_each_group.agent, agent_context)
                    _item_elapsed = _time.time() - _item_start
                    self._emit(
                        "for_each_item_completed",
                        {
                            "group_name": for_each_group.name,
                            "item_key": key,
                            "index": index,
                            "elapsed": _item_elapsed,
                            "tokens": 0,
                            "cost_usd": 0.0,
                            "output": set_output.value,
                        },
                    )
                    return (key, set_output.value)

                # `mcp` steps per item: the item_key is only known here inside
                # execute_single_item, so it rides event_fields into all three
                # mcp_* payloads (merged inside _run_mcp_step). No `output`
                # field on for_each_item_completed — deliberate divergence
                # from the set branch above: mcp events follow the no-values
                # policy, the envelope is data for routing, never for events.
                if isinstance(for_each_group.agent, MCPStepDef):
                    mcp_envelope = await self._run_mcp_step(
                        for_each_group.agent,
                        agent_context,
                        for_each_group=for_each_group.name,
                        event_fields={
                            "group_name": for_each_group.name,
                            "item_key": key,
                            "index": index,
                        },
                    )
                    _item_elapsed = _time.time() - _item_start
                    self._emit(
                        "for_each_item_completed",
                        {
                            "group_name": for_each_group.name,
                            "item_key": key,
                            "index": index,
                            "elapsed": _item_elapsed,
                            "tokens": 0,
                            "cost_usd": 0.0,
                        },
                    )
                    return (key, mcp_envelope)

                # `decision` steps per item: one request per item carrying
                # the item's context and every question. An ``ok: false``
                # result is an ordinary item output, never an item failure,
                # so failure_mode only reacts to template/eligibility errors.
                if isinstance(for_each_group.agent, DecisionStepDef):
                    decision_run = await self._run_decision_step(
                        for_each_group.agent,
                        agent_context,
                        usage_label=f"{for_each_group.name}[{key}]",
                    )
                    self._emit(
                        "for_each_item_completed",
                        {
                            "group_name": for_each_group.name,
                            "item_key": key,
                            "index": index,
                            "elapsed": decision_run.elapsed,
                            **decision_run.event_fields(),
                            "output": decision_run.output,
                        },
                    )
                    return (key, decision_run.output)

                # Qualify the per-iteration agent name so that any verbose
                # provider-side logging (e.g. CopilotProvider tool/reasoning
                # lines) can attribute interleaved output to a specific
                # for-each iteration. The original AgentDef is untouched —
                # only this iteration's copy carries the qualified name.
                # The static validator limits inline for-each agents to
                # workflow/set/mcp/LLM steps, but a directly-constructed
                # engine skips it — reject anything else explicitly.
                inline_agent = for_each_group.agent
                if not isinstance(inline_agent, AgentDef):
                    raise ExecutionError(
                        f"Step of type {inline_agent.type!r} cannot execute "
                        f"as the inline agent of for-each group '{for_each_group.name}'"
                    )
                qualified_agent = inline_agent.model_copy(
                    update={"name": f"{inline_agent.name}[{key}]"}
                )

                # Resolve working_dir / settings_dir AFTER loop variables were injected into
                # agent_context so a `{{ item }}` (or `{{ <as_> }}`) template in
                # the path resolves to this iteration's value.
                realm = self._agent_realm(inline_agent.name, for_each_group=for_each_group.name)
                qualified_agent = self._resolve_agent_for_execution(
                    qualified_agent, agent_context, realm
                )
                if self._workspace_persistence() is not None:
                    self._mint_attempt(qualified_agent.name)

                # Report cwd metadata separately from the invocation path.
                event_provider = self._provider_name_for(qualified_agent)
                self._emit(
                    "for_each_agent_started",
                    {
                        "group_name": for_each_group.name,
                        "agent_name": qualified_agent.name,
                        "item_key": key,
                        **self._agent_attempt_field(
                            inline_agent,
                            qualified_agent.name,
                            for_each_group=for_each_group.name,
                        ),
                        "index": index,
                        "working_dir": self._agent_event_working_dir(
                            inline_agent, qualified_agent, realm
                        ),
                        "settings_dir": qualified_agent.settings_dir,
                        "provider": event_provider,
                        "native_otel_spans_active": self._native_otel_spans_active_for(
                            event_provider, realm
                        ),
                        **(
                            {"execution_backend": realm.name, "realm_image": realm.image}
                            if realm
                            else {}
                        ),
                    },
                )

                executor = await self._get_executor_for_agent(qualified_agent, realm)
                qualified_agent = self._ordinary_agent_for_dispatch(
                    qualified_agent, executor, realm
                )

                # Item-scoped event callback that tags all streaming events
                # with the for-each group name + item_key. Wrapper keys are
                # placed *after* ``**data`` so they override any qualified
                # ``agent_name`` the provider may emit (e.g. ``agent_retry``).
                # This keeps the event contract stable for downstream
                # consumers (dashboard, JSONL log) — they always see the
                # for-each group name plus a separate ``item_key``.
                def _item_callback(event_type: str, data: dict[str, Any]) -> None:
                    data_with_agent = {
                        **data,
                        "agent_name": for_each_group.name,
                        "item_key": key,
                        "index": index,
                    }
                    self._emit(event_type, data_with_agent)

                event_callback = _item_callback if self._event_emitter else None
                guidance_section = self.context.get_guidance_prompt_section()
                primary_prompts: list[str] = []
                recovery = self._recovery_identity(
                    for_each_group.name,
                    iteration=context_snapshot.current_iteration,
                    member=inline_agent.name,
                    item_key=str(key),
                    item_index=index,
                )
                self._restart_settled_invocation(recovery)
                output, validated = await self._execute_primary_agent(
                    qualified_agent,
                    executor,
                    agent_context,
                    guidance_section,
                    event_callback,
                    realm,
                    started_at=_item_start,
                    usage_label=f"{for_each_group.name}[{key}]",
                    primary_prompts=primary_prompts,
                    recovery=recovery,
                )
                _item_elapsed = _time.time() - _item_start

                # Validator: grade output and re-run once on failure
                if qualified_agent.validator and not output.partial and not validated:
                    output = await self._apply_validator(
                        qualified_agent,
                        output,
                        _item_elapsed,
                        agent_context,
                        executor,
                        guidance_section,
                        event_callback,
                        usage_label=f"{for_each_group.name}[{key}]",
                        realm=realm,
                        primary_prompts=primary_prompts,
                    )
                    _item_elapsed = _time.time() - _item_start

                # Record usage and calculate cost
                pricing_source = await self._ensure_pricing_resolved(
                    qualified_agent, output.model, realm
                )
                usage = self.usage_tracker.record(
                    f"{for_each_group.name}[{key}]", output, _item_elapsed, pricing_source
                )
                if output.session_seconds is not None:
                    self.usage_tracker.record_sandbox(
                        f"{for_each_group.name}[{key}] (sandbox)", output.session_seconds
                    )

                self._emit(
                    "for_each_item_completed",
                    {
                        "group_name": for_each_group.name,
                        "item_key": key,
                        "index": index,
                        "elapsed": _item_elapsed,
                        "tokens": output.tokens_used,
                        "cost_usd": usage.cost_usd,
                        "output": output.content,
                        **(
                            {"execution_backend": realm.name, "realm_image": realm.image}
                            if realm
                            else {}
                        ),
                        **_billing_mode_field(usage.billing_mode),
                    },
                )

                # The group accepts this item's output; a replay of the group
                # must not resume its session.
                self._settle_invocation(recovery)
                return (key, output.content)
            except ValidatorInterrupted:
                raise
            except Exception as e:
                _item_elapsed = _time.time() - _item_start

                # Verbose: Log item failure
                self._emit(
                    "for_each_item_failed",
                    {
                        "group_name": for_each_group.name,
                        "item_key": key,
                        "index": index,
                        "elapsed": _item_elapsed,
                        "error_type": type(e).__name__,
                        "message": str(e),
                    },
                )

                # Attach metadata for error reporting
                if not hasattr(e, "_for_each_item_key"):
                    e._for_each_item_key = key  # type: ignore
                if not hasattr(e, "_for_each_item_elapsed"):
                    e._for_each_item_elapsed = _item_elapsed  # type: ignore
                raise

        # Process items in sequential batches
        for_each_output = ForEachGroupOutput(
            outputs={} if for_each_group.key_by else [], errors={}, count=len(items)
        )

        # Determine batch size
        max_concurrent = for_each_group.max_concurrent
        batch_count = (len(items) + max_concurrent - 1) // max_concurrent

        for batch_idx in range(batch_count):
            batch_start_idx = batch_idx * max_concurrent
            batch_end_idx = min((batch_idx + 1) * max_concurrent, len(items))
            batch_items = items[batch_start_idx:batch_end_idx]
            batch_keys = item_keys[batch_start_idx:batch_end_idx]

            # Execute based on failure mode
            if for_each_group.failure_mode == "fail_fast":
                # Fail immediately on first error. Explicit tasks + drain for
                # the same reason as the parallel fail_fast branch: a sibling
                # item still in flight (e.g. an mcp call) must be cancelled
                # and awaited before the exception propagates.
                tasks = [
                    asyncio.ensure_future(
                        execute_single_item(item, batch_start_idx + i, batch_keys[i])
                    )
                    for i, item in enumerate(batch_items)
                ]
                try:
                    # Shield for the same reason as the parallel fail_fast
                    # branch: a second cancel() of this task mid-cleanup must
                    # not re-cancel the items through the pending gathering
                    # future; the except arm cancels each item exactly once.
                    results = await asyncio.shield(asyncio.gather(*tasks, return_exceptions=False))
                    # All succeeded - store outputs
                    for item_key, output_content in results:
                        if for_each_group.key_by:
                            for_each_output.outputs[item_key] = output_content
                        else:
                            for_each_output.outputs.append(output_content)  # type: ignore[union-attr]

                except BaseException as e:
                    # Same reasoning as the parallel fail_fast branch: a child
                    # completing with CancelledError, or external cancellation
                    # of this group, must still cancel+drain the in-flight
                    # sibling items before anything propagates. The drain is
                    # re-cancellation-proof: a second cancel() arriving
                    # mid-drain must not abandon it.
                    await _cancel_and_drain_group_tasks(tasks)

                    # Preserve cancellation semantics (see the parallel
                    # fail_fast branch).
                    if isinstance(e, ValidatorInterrupted) or not isinstance(e, Exception):
                        raise
                    policy_error = find_gate_policy_error(e)
                    if policy_error is not None:
                        raise policy_error from None

                    # Extract item key from wrapped exception
                    item_key = getattr(e, "_for_each_item_key", "unknown")
                    exception_type = type(e).__name__

                    error_msg = (
                        f"Item '{item_key}' in for-each group '{for_each_group.name}' "
                        f"failed (fail_fast mode): {exception_type}: {str(e)}"
                    )

                    suggestion = getattr(e, "suggestion", None)
                    raise ExecutionError(
                        error_msg,
                        suggestion=suggestion or "Check item data and agent configuration",
                    ) from e

            else:
                # All non-fail-fast modes drain the batch before applying their policy.
                results = await asyncio.gather(
                    *[
                        execute_single_item(item, batch_start_idx + i, batch_keys[i])
                        for i, item in enumerate(batch_items)
                    ],
                    return_exceptions=True,
                )

                for result in results:
                    if isinstance(result, (asyncio.CancelledError, ValidatorInterrupted)):
                        raise result
                    if (
                        isinstance(result, BaseException)
                        and (policy_error := find_gate_policy_error(result)) is not None
                    ):
                        raise policy_error

                for item_key, result in zip(batch_keys, results, strict=True):
                    if isinstance(result, Exception):
                        if collect_errors and not self._can_collect_item_error(
                            for_each_group, result
                        ):
                            raise result
                        suggestion = getattr(result, "suggestion", None)
                        if collect_errors and suggestion:
                            suggestion = self._failure_message(suggestion)
                        for_each_output.errors[item_key] = ForEachError(
                            item_key=item_key,
                            exception_type=type(result).__name__,
                            message=self._failure_message(result)
                            if collect_errors
                            else str(result),
                            suggestion=suggestion,
                        )
                    elif isinstance(result, BaseException):
                        raise result
                    else:
                        _, output_content = result
                        if isinstance(for_each_output.outputs, dict):
                            for_each_output.outputs[item_key] = output_content
                        else:
                            for_each_output.outputs.append(output_content)

        # Verbose: Log summary
        _group_elapsed = _time.time() - _group_start
        success_count = len(for_each_output.outputs)
        failure_count = len(for_each_output.errors)
        self._emit(
            "for_each_completed",
            {
                "group_name": for_each_group.name,
                "success_count": success_count,
                "failure_count": failure_count,
                "elapsed": _group_elapsed,
            },
        )

        # collect_errors routes with the collected errors even when no item succeeded.
        if for_each_group.failure_mode == "continue_on_error":
            # Fail if ALL items failed
            if success_count == 0:
                error_details = []
                for item_key, error in for_each_output.errors.items():
                    error_line = f"  - [{item_key}]: {error.exception_type}: {error.message}"
                    if error.suggestion:
                        error_line += f" (Suggestion: {error.suggestion})"
                    error_details.append(error_line)
                error_msg = (
                    f"All items in for-each group '{for_each_group.name}' failed:\n"
                    + "\n".join(error_details)
                )
                raise ExecutionError(
                    error_msg,
                    suggestion="At least one item must succeed in continue_on_error mode",
                )

        elif for_each_group.failure_mode == "all_or_nothing" and failure_count > 0:
            # Fail if ANY item failed
            error_details = []
            for item_key, error in for_each_output.errors.items():
                error_line = f"  - [{item_key}]: {error.exception_type}: {error.message}"
                if error.suggestion:
                    error_line += f" (Suggestion: {error.suggestion})"
                error_details.append(error_line)
            error_msg = (
                f"For-each group '{for_each_group.name}' failed "
                f"({success_count} succeeded, {failure_count} failed):\n" + "\n".join(error_details)
            )
            raise ExecutionError(
                error_msg,
                suggestion="All items must succeed in all_or_nothing mode",
            )

        return for_each_output

    def _get_next_agent(self, agent: AgentDef, output: dict[str, Any]) -> str:
        """Get next agent from routes (legacy method, use _evaluate_routes instead).

        This method is kept for backward compatibility but delegates to _evaluate_routes.

        Args:
            agent: The current agent definition.
            output: The agent's output content.

        Returns:
            The name of the next agent or "$end".
        """
        result = self._evaluate_routes(agent, output)
        return result.target

    @staticmethod
    def _lead_with_script_failure(exc: Exception, script_name: str, output: ScriptOutput) -> None:
        """Prefix a routing error with a nonzero script exit, in place.

        Mutating ``args`` keeps the exception type, its metadata (suggestion,
        template details) and its ``__cause__`` chain intact.
        """
        if not exc.args or not isinstance(exc.args[0], str):
            return
        lead = f"Script '{script_name}' exited with code {output.exit_code}"
        last_line = next(
            (line.strip() for line in reversed(output.stderr.splitlines()) if line.strip()),
            "",
        )
        if last_line:
            limit = 300
            marker = "...[truncated] "
            if len(last_line) > limit:
                last_line = marker + last_line[-(limit - len(marker)) :]
            lead += f" (last stderr line: {last_line})"
        exc.args = (f"{lead}; {exc.args[0]}", *exc.args[1:])

    @staticmethod
    def _script_route_diagnostics(
        output: ScriptOutput, parsed_json: Any, json_parse_error: Exception | None
    ) -> str:
        if not output.stdout.strip():
            stdout_status = "empty or whitespace-only"
        elif json_parse_error is not None:
            stdout_status = "invalid JSON"
        elif isinstance(parsed_json, dict):
            stdout_status = "JSON object"
        else:
            stdout_status = f"JSON {type(parsed_json).__name__} (not an object)"

        diagnostic = f"script exit {output.exit_code}; stdout: {stdout_status}"
        if output.stderr:
            marker = "...[truncated] "
            stderr = output.stderr.strip()
            if len(stderr) > 2000:
                stderr = marker + stderr[-(2000 - len(marker)) :]
            diagnostic += f"; stderr: {stderr}"
        return diagnostic

    def _evaluate_routes(
        self,
        agent: RoutableStepBase,
        output: dict[str, Any],
        *,
        diagnostic_context: str | None = None,
    ) -> RouteResult:
        """Evaluate routes using the Router.

        Uses the Router to evaluate routing rules and determine the next agent.
        Supports both Jinja2 template conditions and simpleeval arithmetic expressions.

        Args:
            agent: The current agent definition.
            output: The agent's output content.
            diagnostic_context: Optional script process details for a failing route.

        Returns:
            RouteResult with target and optional output transform.
        """
        if not agent.routes:
            # No routes defined - default to $end
            return RouteResult(target="$end")

        # Build context for condition evaluation
        eval_context = self.context.get_for_template()

        return self.router.evaluate(
            agent.routes,
            output,
            eval_context,
            source_name=agent.name,
            diagnostic_context=diagnostic_context,
            input_schema=self.config.workflow.input,
        )

    def _evaluate_parallel_routes(
        self, parallel_group: ParallelGroup, output: dict[str, Any]
    ) -> RouteResult:
        """Evaluate routes from a parallel group using the Router.

        Uses the Router to evaluate routing rules and determine the next agent
        after a parallel group completes.

        Args:
            parallel_group: The parallel group definition.
            output: The parallel group's aggregated output.

        Returns:
            RouteResult with target and optional output transform.
        """
        if not parallel_group.routes:
            # No routes defined - default to $end
            return RouteResult(target="$end")

        # Build context for condition evaluation
        eval_context = self.context.get_for_template()

        return self.router.evaluate(
            parallel_group.routes,
            output,
            eval_context,
            source_name=parallel_group.name,
            input_schema=self.config.workflow.input,
        )

    def _evaluate_for_each_routes(
        self, for_each_group: ForEachDef, output: dict[str, Any]
    ) -> RouteResult:
        """Evaluate routes from a for-each group using the Router.

        Uses the Router to evaluate routing rules and determine the next agent
        after a for-each group completes.

        Args:
            for_each_group: The for-each group definition.
            output: The for-each group's aggregated output.

        Returns:
            RouteResult with target and optional output transform.
        """
        if not for_each_group.routes:
            # No routes defined - default to $end
            return RouteResult(target="$end")

        # Build context for condition evaluation
        eval_context = self.context.get_for_template()

        return self.router.evaluate(
            for_each_group.routes,
            output,
            eval_context,
            source_name=for_each_group.name,
            input_schema=self.config.workflow.input,
        )

    def _build_final_output(
        self, route_output_transform: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Build final output using output templates.

        Renders each output template expression with the full context.
        If a route output transform is provided, it will be merged with
        the template-rendered output (transform values take precedence).

        Args:
            route_output_transform: Optional output values from the $end route.

        Returns:
            Dict with rendered output values.
        """
        ctx = self.context.get_for_template()
        result: dict[str, Any] = {}

        for key, template in self.config.output.items():
            rendered = self.renderer.render(template, ctx)
            # Try to parse as JSON if it looks like JSON
            result[key] = self._maybe_parse_json(rendered)

        # Merge route output transform if provided (takes precedence)
        if route_output_transform:
            for key, value in route_output_transform.items():
                result[key] = self._maybe_parse_json(value) if isinstance(value, str) else value

        return result

    def _build_terminate_output(self, agent: TerminateStepDef) -> dict[str, Any]:
        """Build the final output for a ``type: terminate`` step.

        When ``agent.output_template`` is set, render its entries against the
        accumulated context and use them as the final workflow output
        (replacing the workflow-level ``output:`` mapping). Otherwise, fall
        back to ``_build_final_output(None)`` so the workflow-level ``output:``
        is rendered as on any other terminal path.

        Args:
            agent: The terminate-step agent definition.

        Returns:
            Dict with rendered output values, ready for the
            ``workflow_completed`` / ``workflow_failed`` event payload and
            stdout JSON.
        """
        if agent.output_template is None:
            return self._build_final_output(None)

        ctx = self.context.get_for_template()
        result: dict[str, Any] = {}
        for key, template in agent.output_template.items():
            rendered = self.renderer.render(template, ctx)
            result[key] = self._maybe_parse_json(rendered)
        return result

    @staticmethod
    def _maybe_parse_json(value: str) -> Any:
        """Attempt to parse a string as JSON.

        Also coerces Python literal string forms ("True", "False", "None") that
        commonly arise from Jinja expressions like ``{{ a == b }}`` rendering a
        Python ``bool`` via ``str()``. Without this, those values survive as
        truthy non-empty strings downstream and silently misbehave in route
        ``when:`` clauses.

        Args:
            value: The string to parse.

        Returns:
            Parsed JSON value if successful, original string otherwise.
        """
        stripped = value.strip()
        # Python literal forms produced by str(bool) / str(None) — common from
        # Jinja expressions in workflow output templates.
        if stripped == "True":
            return True
        if stripped == "False":
            return False
        if stripped == "None":
            return None
        if stripped.startswith(("{", "[", '"')) or stripped in ("true", "false", "null"):
            try:
                return json.loads(stripped)
            except json.JSONDecodeError:
                pass
        # Try to convert numeric strings
        try:
            if "." in stripped:
                return float(stripped)
            return int(stripped)
        except ValueError:
            pass
        return value

    def get_execution_summary(self) -> dict[str, Any]:
        """Get a summary of the workflow execution.

        Returns:
            Dict with execution statistics including iterations,
            agents executed, context mode, elapsed time, limits, and
            parallel group statistics.
        """
        # Count parallel group executions from execution history
        parallel_groups_executed = []
        for name in self.limits.execution_history:
            # Check if this name corresponds to a parallel group
            if self._find_parallel_group(name) is not None:
                parallel_groups_executed.append(name)

        # Count individual parallel agents that executed
        parallel_agents_count = 0
        for group_name in parallel_groups_executed:
            parallel_group = self._find_parallel_group(group_name)
            if parallel_group is not None:
                parallel_agents_count += len(parallel_group.agents)

        summary = {
            "iterations": self.limits.current_iteration,
            "agents_executed": self.limits.execution_history.copy(),
            "context_mode": self.config.workflow.context.mode,
            "elapsed_seconds": self.limits.get_elapsed_time(),
            "max_iterations": self.limits.max_iterations,
            "timeout_seconds": self.limits.timeout_seconds,
        }
        if self._continuation_enabled:
            # ``iterations`` / ``agents_executed`` / usage ``agents`` describe the
            # current generation; these fields describe the whole run.
            summary["generation"] = self.context.generation
            summary["max_generations"] = self.config.workflow.limits.max_generations
            summary["total_iterations"] = self.limits.total_iterations

        # Add parallel group stats if any were executed
        if parallel_groups_executed:
            summary["parallel_groups_executed"] = parallel_groups_executed
            summary["parallel_agents_count"] = parallel_agents_count

        # Add usage/cost information
        # Normally already drawn by :meth:`run` / :meth:`resume` when the run
        # ended; the call is idempotent. It stays here for callers that drive
        # the engine without those entry points, so the flag below is never
        # reported as ``False`` merely because nothing concluded the run.
        self._warn_if_pricing_hook_silent()
        usage = self.usage_tracker.get_summary()
        summary["usage"] = {
            "total_input_tokens": usage.total_input_tokens,
            "total_output_tokens": usage.total_output_tokens,
            "total_tokens": usage.total_tokens,
            "total_cost_usd": usage.total_cost_usd,
            # A model priced from the static table has a ``cost_usd`` and so
            # never appears in ``unpriced_models``. Without this flag the
            # summary prints a confident number sourced from a possibly stale
            # table while the explanation goes only to stderr.
            "live_pricing_degraded": self._pricing_hook_silent_warned,
            "unpriced_agent_count": usage.unpriced_count,
            "unpriced_models": usage.unpriced_models,
            # Always present; ``None`` when no execution stated its billing source.
            "billing": usage.billing.to_wire(),
            "agents": [
                {
                    "agent_name": a.agent_name,
                    "model": a.model,
                    "input_tokens": a.input_tokens,
                    "output_tokens": a.output_tokens,
                    "cost_usd": a.cost_usd,
                    "elapsed_seconds": a.elapsed_seconds,
                    **_billing_mode_field(a.billing_mode),
                }
                for a in usage.agents
            ],
        }
        if self._continuation_enabled:
            summary["usage"]["agents_scope"] = "generation"
            summary["usage"]["generation"] = self.context.generation

        return summary

    def build_execution_plan(self) -> ExecutionPlan:
        """Build an execution plan by analyzing the workflow.

        This traces all possible paths through the workflow without
        actually executing any agents. Used for --dry-run mode.

        Returns:
            ExecutionPlan with steps and possible paths.
        """
        plan = ExecutionPlan(
            workflow_name=self.config.workflow.name,
            entry_point=self.config.workflow.entry_point,
            max_iterations=self.config.workflow.limits.max_iterations,
            timeout_seconds=self.config.workflow.limits.timeout_seconds,
        )

        visited: set[str] = set()
        loop_targets: set[str] = set()

        # Trace from entry_point
        self._trace_path(
            self.config.workflow.entry_point,
            plan,
            visited,
            loop_targets,
        )

        # Mark loop targets in steps
        for step in plan.steps:
            if step.agent_name in loop_targets:
                step.is_loop_target = True

        return plan

    def _trace_path(
        self,
        agent_name: str,
        plan: ExecutionPlan,
        visited: set[str],
        loop_targets: set[str],
    ) -> None:
        """Recursively trace execution path from an agent or parallel group.

        This method performs a depth-first traversal of the workflow graph,
        building up the execution plan with all reachable agents and parallel groups.

        Args:
            agent_name: Name of the current agent or parallel group to trace.
            plan: The execution plan being built.
            visited: Set of already visited names (to detect loops).
            loop_targets: Set of names that are targets of loop-back routes.
        """
        if agent_name in RESERVED_ROUTE_TARGETS:
            return

        # Try to find agent first, then parallel group
        agent = self._find_agent(agent_name)
        parallel_group = self._find_parallel_group(agent_name)

        if agent is None and parallel_group is None:
            return

        # Check for loop
        is_loop = agent_name in visited
        if is_loop:
            # Mark as loop target and don't recurse further
            loop_targets.add(agent_name)
            return

        visited.add(agent_name)

        # Handle parallel group
        if parallel_group is not None:
            routes_info: list[dict[str, Any]] = []
            route_targets: list[str] = []

            if parallel_group.routes:
                for route in parallel_group.routes:
                    routes_info.append(
                        {
                            "to": route.to,
                            "when": route.when,
                            "is_conditional": route.when is not None,
                            **(
                                {
                                    "continues_as_new": True,
                                    "restarts_at": self.config.workflow.entry_point,
                                    "carries": sorted(route.with_ or {}),
                                }
                                if route.to == CONTINUE_TARGET
                                else {}
                            ),
                        }
                    )
                    route_targets.append(route.to)

            # Build step for parallel group
            step = ExecutionStep(
                agent_name=parallel_group.name,
                agent_type="parallel_group",
                model=None,
                routes=routes_info,
                is_loop_target=False,  # Will be updated after traversal
                parallel_agents=parallel_group.agents.copy(),
                failure_mode=parallel_group.failure_mode,
            )
            plan.steps.append(step)

            # Trace routes from parallel group
            for target in route_targets:
                if target not in RESERVED_ROUTE_TARGETS:
                    self._trace_path(target, plan, visited, loop_targets)

            return

        # Handle regular agent
        if agent is not None:
            # Get routes from the agent (handle both regular agents and human gates)
            routes_info = []
            route_targets = []

            if isinstance(agent, RoutableStepBase) and agent.routes:
                for route in agent.routes:
                    routes_info.append(
                        {
                            "to": route.to,
                            "when": route.when,
                            "is_conditional": route.when is not None,
                            **(
                                {
                                    "continues_as_new": True,
                                    "restarts_at": self.config.workflow.entry_point,
                                    "carries": sorted(route.with_ or {}),
                                }
                                if route.to == CONTINUE_TARGET
                                else {}
                            ),
                        }
                    )
                    route_targets.append(route.to)
            elif isinstance(agent, HumanGateStepDef) and agent.options:
                # Human gate with options
                for option in agent.options:
                    routes_info.append(
                        {
                            "to": option.route,
                            "when": f"selection == '{option.value}'",
                            "is_conditional": True,
                            "label": option.label,
                        }
                    )
                    route_targets.append(option.route)
            if isinstance(agent, AgentDef) and agent.on_failure is not None:
                # Display-only label; failure edges are never evaluated as routes.
                routes_info.append(
                    {
                        "to": agent.on_failure.to,
                        "when": ON_FAILURE_ROUTE_LABEL,
                        "is_conditional": True,
                        "on_failure": True,
                    }
                )
                route_targets.append(agent.on_failure.to)

            # Build step
            step = ExecutionStep(
                agent_name=agent_name,
                agent_type=agent.type,
                model=agent.model if isinstance(agent, AgentDef) else None,
                routes=routes_info,
                is_loop_target=False,  # Will be updated after traversal
            )
            plan.steps.append(step)

            # Trace routes
            for target in route_targets:
                if target not in RESERVED_ROUTE_TARGETS:
                    self._trace_path(target, plan, visited, loop_targets)
