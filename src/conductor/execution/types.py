"""Data-shaped contract types for the runner backend seam.

These types define the transport-neutral contract between Conductor's
executors and pluggable execution backends (local process, and in future
remote realms). They are frozen dataclasses — not Pydantic models — and the
package deliberately imports nothing from Conductor itself, so the seam stays
a pure leaf that any layer may depend on.

Raw exception objects never appear in this contract: start failures travel as
the serializable :class:`StartError`, which the executor uses to reconstruct
the original exception for ``raise ... from ...`` chaining.
"""

from __future__ import annotations

from asyncio import Future
from asyncio.subprocess import Process
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal, Protocol

CommandOutcome = Literal[
    "completed", "command_not_found", "start_failed", "timed_out", "outcome_unknown"
]
"""Outcome of a single command execution.

``completed`` includes command failure: a non-zero exit code is a normal
result that routes branch on, not an error. Task cancellation is NOT an
outcome — it propagates as ``asyncio.CancelledError`` after the backend kills
and reaps the child process, and never masquerades as a ``CommandResult``.
``outcome_unknown`` means the command may have run but its result was lost.
It is neither a start failure nor a statement about workspace cleanup.
"""

RunOutcome = Literal["succeeded", "failed", "cancelled"]
"""Terminal outcome of a whole run, handed to the backend's ``finalize_run``
so realm cleanup can distinguish success from failure from cancellation."""

StartErrorKind = Literal["file_not_found", "os_error"]
"""Kind of a start failure, mirroring the two ``OSError`` branches the
executor chains today: a missing resolved command vs. any other OS error."""


@dataclass(frozen=True, slots=True)
class BundleSourcePaths:
    """Source-local path provenance and topology, never sent to a runner."""

    store_path: str
    root: str
    source_roots: tuple[tuple[str, str], ...]
    agent_paths: tuple[tuple[str, str], ...]
    entries: Mapping[str, str]
    skills_topology: Mapping[str, str]
    plugins_topology: Mapping[str, str]


@dataclass(frozen=True)
class BundleRef:
    """Reference to a published content-addressed run bundle.

    Attributes:
        digest: The full bundle content digest (e.g. ``"sha256:<hex>"``).
        store_path: Absolute host path to the published bundle directory in
            the bundle store. Backends stage its entire ``tree/`` namespace.
        root: Logical directory of the root workflow relative to ``tree/``
            (e.g. ``main`` or ``registry/name/sha``). Defaults to ``main``
            for existing callers.
        source_roots: Ephemeral host directory and staged namespace pairs used
            to translate agent working directories. Never part of a bundle digest.
        agent_paths: Ephemeral host dependency directory and staged namespace
            pairs used to verify agent components against the collected closure.
    """

    digest: str
    store_path: str
    root: str = "main"
    source_roots: tuple[tuple[str, str], ...] = ()
    """Host directory and staged namespace pairs for runtime path translation."""
    agent_paths: tuple[tuple[str, str], ...] = ()
    """Host skill/plugin directory and its collected staged namespace."""
    projection_path: str | None = field(default=None, repr=False)
    workspace_digest: str | None = None
    sources: Mapping[str, BundleSourcePaths] = field(default_factory=dict, repr=False)

    @property
    def staging_digest(self) -> str:
        return self.workspace_digest or self.digest


@dataclass(frozen=True, slots=True)
class ShutdownResult:
    """Internal release proof, never a command outcome or checkpoint field.

    Unconfirmed is terminal for this teardown attempt and does not authorize
    workspace deletion, even if resources finish later.
    """

    status: Literal["released", "unconfirmed"]
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ProcessProof:
    """Internal audit snapshot; DONE alone does not prove facade/owner release."""

    scope_id: str
    invocation_id: str
    process_incarnation: str
    kernel_empty: bool
    streams_drained: bool
    facade_exited: bool
    custodian_reaped: bool
    done: bool
    events: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ProcessLaunchSpec:
    """Private launch configuration; never persist or log launch credentials."""

    argv: tuple[str, ...] = field(repr=False)
    env: Mapping[str, str] = field(repr=False)
    working_dir: str
    control_token: str | None = field(default=None, repr=False)


class ProcessOwnerRegistry(Protocol):
    """Internal resource-owner seam, separate from process and command results."""

    def register[T](self, invocation_id: str | None, owner: Future[T]) -> None:
        """Register the owner before yielding to its first spawn."""
        ...

    async def observe[T](self, invocation_id: str | None, owner: Future[T]) -> bool:
        """True permits result(); False means terminal uncertainty, not a join."""
        ...

    def mutations_allowed(self, invocation_id: str | None) -> bool:
        """Check before an owner writes checkpoint or terminal state."""
        ...

    def deadline(self, invocation_id: str | None = None) -> float | None:
        """Earliest original monotonic deadline, never a new relative budget."""
        ...

    async def wait_terminal(self, invocation_id: str | None = None) -> ShutdownResult:
        """Observe terminal proof/failure without starting a teardown episode."""
        ...

    @property
    def quarantined(self) -> int:
        """Count unfinished quarantined owners for this root."""
        ...


class ProcessScopeController(Protocol):
    """Per-run process custody contract for managed local consumers.

    Implementations transition ACTIVE -> STOPPING -> RELEASED or UNCONFIRMED.
    Teardown seals registrations before native owner shutdown; API close alone
    is not release proof. Only kernel-empty, drained streams and joined owners
    permit a released result.
    """

    scrub: Callable[[str], str]
    """Retained run scrubber, available through the final owner diagnostic."""

    @property
    def owners(self) -> ProcessOwnerRegistry: ...

    @property
    def proofs(self) -> tuple[ProcessProof, ...]: ...

    def check_admission(self) -> None:
        """Refuse new work after root seal, without registering or mutating resources."""
        ...

    def register_launcher(self, invocation_id: str, launch: ProcessLaunchSpec) -> str:
        """Register a launcher family before any payload may start."""
        ...

    def register_process(self, invocation_id: str, process: Process) -> str:
        """Register an owned process before granting permission to execute."""
        ...

    async def wrap_stdio(self, invocation_id: str, launch: ProcessLaunchSpec) -> ProcessLaunchSpec:
        """Wrap a stdio launch while preserving its target argv, env and cwd."""
        ...

    async def spawn_script(
        self,
        invocation_id: str,
        spec: CommandSpec,
        *,
        on_dispatch: Callable[[], None] | None = None,
    ) -> CommandResult:
        """Execute a script under custody, preserving command outcome semantics."""
        ...

    def begin_teardown(
        self, invocation_id: str | None = None, *, deadline: float | None = None
    ) -> None:
        """Seal an invocation, or the root when omitted, without killing payloads."""
        ...

    async def force_stop(self, scope_ids: tuple[str, ...]) -> None:
        """Request forced cleanup of the selected process scopes."""
        ...

    async def await_release(self, invocation_id: str | None = None) -> ShutdownResult:
        """Await bounded proof of release; uncertainty remains terminal."""
        ...


@dataclass(frozen=True, slots=True)
class ManagedWorkspaceContext:
    """Explicit per-run runtime handle, never part of serialized run state."""

    root: str
    incarnation: str
    process_scopes: ProcessScopeController = field(repr=False)


@dataclass(frozen=True, slots=True)
class LocalWorkspaceBinding:
    """Backend-owned, nonpersistent binding to a managed local workspace."""

    run_id: str
    incarnation: str
    workspace_root: str
    work_root: str
    bundle: BundleRef
    runtime_context: ManagedWorkspaceContext = field(repr=False)


@dataclass(frozen=True)
class ResolvedExecutionSpec:
    """Resolved container execution specification for execution backends.

    This carries only resolved immutable values needed to configure the
    execution container (e.g. image, platform, resource constraints, security
    settings), never profile names or backend-specific interpretation text.

    Values of ``None`` or ``False`` indicate that the corresponding platform
    flag is omitted, preserving platform-native daemon defaults rather than
    substituting Conductor-level defaults.

    Attributes:
        image: Container image reference as authored (tag or digest).
        platform: Optional target platform (e.g. ``"linux/amd64"``).
            ``None`` omits the platform flag for daemon auto-resolution.
        network: Optional network mode (e.g. ``"none"``, ``"bridge"``,
            ``"host"``). ``None`` omits the network flag.
        user: Optional container user specification (``"<name|uid>[:<group|gid>]"``).
            ``None`` omits the user flag to use the image default USER.
        init: When true, run an init inside the container to forward signals
            and reap processes (``--init``). ``False`` omits the flag.
        read_only: When true, mount the container's root filesystem as read-only
            (``--read-only``). ``False`` omits the flag.
        cap_drop_all: When true, drop all Linux capabilities (``--cap-drop ALL``).
            ``False`` omits the flag.
        no_new_privileges: When true, disable gaining additional privileges
            (``--security-opt no-new-privileges``). ``False`` omits the flag.
        tmpfs: Tmpfs mount configuration. ``False`` omits the mount; ``True``
            mounts tmpfs at ``/tmp``; a size string (e.g. ``"1g"``) mounts tmpfs
            at ``/tmp`` with the specified size limit.
        cpu: Optional CPU limit in fractions of a core (e.g. ``1.5``).
            ``None`` omits CPU limits.
        memory: Optional memory limit string (e.g. ``"512m"``, ``"2g"``).
            ``None`` omits memory limits.
        pids: Optional maximum number of processes/threads.
            ``None`` omits PID limits.
        env: Non-secret environment overrides, as immutable name/value pairs.
        extra_hosts: Immutable hostname/address pairs for the container.
    """

    image: str
    platform: str | None = None
    network: str | None = None
    user: str | None = None
    init: bool = False
    read_only: bool = False
    cap_drop_all: bool = False
    no_new_privileges: bool = False
    tmpfs: bool | str = False
    cpu: float | None = None
    memory: str | None = None
    pids: int | None = None
    env: tuple[tuple[str, str], ...] = ()
    extra_hosts: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class KubernetesStepSpec:
    """Step-only settings copied into the run's immutable audit snapshot."""

    image: str
    env: Mapping[str, str] = field(default_factory=dict, repr=False)
    requests: Mapping[str, str] = field(default_factory=dict)
    limits: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Detach from caller-owned dictionaries before exposing read-only views."""
        object.__setattr__(self, "env", MappingProxyType(dict(self.env)))
        object.__setattr__(self, "requests", MappingProxyType(dict(self.requests)))
        object.__setattr__(self, "limits", MappingProxyType(dict(self.limits)))


@dataclass(frozen=True)
class CommandSpec:
    """A single command to execute, fully rendered by the caller.

    Attributes:
        command: The rendered command name or path. NOT host-resolved here —
            resolution against PATH happens inside the backend's realm.
        args: Positional arguments, verbatim.
        working_dir: Working directory passed to the spawn call verbatim;
            ``None`` means inherit the caller's current directory.
        env: Declared environment overrides only — never a pre-expanded host
            environment.
        inherit_control_environment: When true, the backend merges these
            overrides on top of its control environment; when false, the
            command runs on a minimal environment plus ``env``.
        stdin: Bytes fed to the command's stdin. ``None`` means inherit the
            caller's stdin; ``b""`` means immediate EOF.
        timeout: Per-command wall-clock timeout in seconds, or ``None`` for
            no timeout.
        execution: Resolved execution specification for containerized execution
            realms (e.g. Docker), or ``None`` for default execution. The
            manifest guarantees backend/payload consistency; local backend
            ignores this field.
        name: Optional step identity for realm-side labels/names. Local
            backend ignores this field.
        attempt_id: Fresh UUID for each dispatch; it does not imply exactly-once
            execution. The local backend ignores this field.
        kubernetes: Kubernetes step settings, separate from Docker execution.
    """

    command: str
    args: tuple[str, ...] = ()
    working_dir: str | None = None
    env: dict[str, str] = field(default_factory=dict, repr=False)
    inherit_control_environment: bool = True
    stdin: bytes | None = None
    timeout: float | None = None
    execution: ResolvedExecutionSpec | None = None
    name: str | None = None
    attempt_id: str | None = None
    kubernetes: KubernetesStepSpec | None = None


@dataclass(frozen=True, slots=True)
class McpServerSpec:
    """Resolved direct stdio server inputs; environment values are private."""

    server: str
    argv: tuple[str, ...] = field(repr=False)
    env: Mapping[str, str] = field(repr=False)
    working_dir: str | None = None
    inherit_control_environment: bool = False
    execution: ResolvedExecutionSpec | None = None


@dataclass(frozen=True, slots=True)
class McpStdioTarget:
    """Owned launcher configuration, independent of any client SDK.

    Mark the single launch attempt before spawning. Validate after initialization
    and before publishing or calling tools. Close the client before ``aclose``;
    an exception from either close means workspace release is unconfirmed.
    """

    command: str
    args: tuple[str, ...] = field(repr=False)
    env: Mapping[str, str] = field(repr=False)
    identity: str
    aclose: Callable[[], Awaitable[None]] = field(repr=False, compare=False)
    mark_launch_attempted: Callable[[], None] = field(repr=False, compare=False)
    validate_started: Callable[[], Awaitable[None]] = field(repr=False, compare=False)
    cwd: None = None


@dataclass(frozen=True)
class StartError:
    """Serializable, transport-neutral description of a command start failure.

    When a backend captures the original exception ``e``, the fields are
    filled as follows: ``kind`` is ``"file_not_found"`` for
    ``FileNotFoundError`` and ``"os_error"`` otherwise; ``message`` is
    ``e.strerror`` when ``e.errno`` is set (a structured errno means the OS
    already formatted the text, and ``strerror`` is the clean half needed to
    rebuild it) and ``str(e)`` otherwise; ``errno`` is ``e.errno``;
    ``filename`` is ``e.filename``.

    The executor builds a cause from these recorded fields for
    ``raise ... from ...`` chaining with::

        cause_type = FileNotFoundError if kind == "file_not_found" else OSError
        cause = (
            cause_type(errno, message, filename)
            if errno is not None
            else cause_type(message)
        )

    The cause's type and text follow this portable projection. CPython's
    ``OSError(errno, ...)`` constructor selects the matching built-in
    subclass, e.g. ``PermissionError`` for errno 13. Native ``winerror``,
    ``filename2`` and custom exception subclass identity are not represented.
    Consequently, the cause's string need not equal the original exception's
    string, including its native Windows error prefix. The recorded
    ``errno``, ``message`` and ``filename`` retain their original values;
    raw exception objects never travel in this contract.
    """

    kind: StartErrorKind
    message: str
    errno: int | None = None
    filename: str | None = None


@dataclass(frozen=True)
class CommandResult:
    """The data-shaped result of one command execution.

    A backend returns this for every command/infra/timeout outcome and never
    raises for them; cancellation is the only escape and propagates as
    ``asyncio.CancelledError``.

    Attributes:
        outcome: Which of the five command outcomes occurred. An unknown
            result carries no output, exit code or start error.
        stdout: Decoded standard output (``utf-8``, ``errors="replace"``).
        stderr: Decoded standard error (``utf-8``, ``errors="replace"``).
        exit_code: The process exit code; only set when ``outcome`` is
            ``"completed"``.
        resolved_command: The command after the backend's in-realm
            resolution (e.g. PATH lookup); used by diagnostics and error
            messages.
        start_error: Data-shaped start-failure details; set exactly when
            ``outcome`` is ``"command_not_found"`` or ``"start_failed"``.
        duration_seconds: Wall-clock duration of the command.
    """

    outcome: CommandOutcome
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    resolved_command: str = ""
    start_error: StartError | None = None
    duration_seconds: float = 0.0


@dataclass(frozen=True)
class WorkspaceLease:
    """Opaque, backend-owned handle to a run's workspace.

    Executors pass it through to ``run_command`` without reading its fields;
    only the backend that issued it interprets the contents.

    Attributes:
        lease_id: Stable identifier of the lease (e.g. the run id).
        backend: Name of the issuing backend.
        incarnation: A short token the backend can use to detect stale
            handles after a restart.
        location: Optional realm-specific location hint (e.g. a path or
            resource URL), meaningful only to the issuing backend.
    """

    lease_id: str
    backend: str
    incarnation: str
    location: str | None = None


@dataclass(frozen=True)
class WorkspaceIdentity:
    """Serializable identity of a retained workspace resource.

    This checkable identity is written into checkpoints and is distinct from
    ``WorkspaceLease``, which is an opaque handle belonging to one process.

    Attributes:
        backend: Name of the backend that owns the workspace.
        lease_id: Stable identifier of the workspace lease.
        incarnation: Token identifying this specific workspace incarnation.
        location: Optional backend-specific location hint.
    """

    backend: str
    lease_id: str
    incarnation: str
    location: str | None = None


@dataclass(frozen=True, slots=True)
class KubernetesRunSpec:
    """Run-wide Kubernetes target, workspace and optional process identity."""

    context: str
    namespace: str
    runner_image: str
    workspace_size: str
    storage_class: str | None = None
    access_mode: Literal["ReadWriteOnce", "ReadWriteMany"] = "ReadWriteOnce"
    run_as_user: int | None = None
    run_as_group: int | None = None


@dataclass(frozen=True)
class RunSpec:
    """What a backend needs to know to prepare a run's workspace.

    Attributes:
        run_id: The workflow run's identifier; also the natural lease key.
        workflow_name: Optional workflow name, for realm-side labeling.
        bundle: Optional bundle reference containing the published run bundle
            for containerized execution realms, or ``None``.
        workspace_persistence: Retention policy for the workspace, or ``None``
            for legacy ephemeral behavior.
        local_workspace_root: Absolute managed local root supplied by the engine
            for actual local consumers only; ``None`` preserves legacy behavior.
        kubernetes: Shared target for all Kubernetes steps, if any.
    """

    run_id: str
    workflow_name: str | None = None
    bundle: BundleRef | None = None
    workspace_persistence: Literal["durable", "on-failure"] | None = None
    local_workspace_root: str | None = None
    kubernetes: KubernetesRunSpec | None = None


@dataclass(frozen=True)
class RunnerCapabilities:
    """Static capability declaration of an execution backend.

    Attributes:
        batch: The backend can run plain commands (the only typed operation
            in this contract).
        sessions: The backend offers interactive sessions (reserved for a
            later contract revision; nothing in the seam consumes it yet).
        shared_workspace: Commands run against a workspace shared with the
            caller (a lease may be threaded through).
        snapshots: The backend can snapshot and restore workspaces
            (reserved for a later contract revision).
        agent: The backend can execute one agent invocation.
        interrupt: The backend can interrupt an in-flight agent invocation.
        retained_workspace: The backend can attach to retained workspaces across
            process lifetimes.
    """

    batch: bool
    sessions: bool
    shared_workspace: bool
    snapshots: bool
    agent: bool = False
    interrupt: bool = False
    retained_workspace: bool = False
    mcp_stdio: bool = False


AgentEventSink = Callable[[str, Mapping[str, Any]], None]
"""Synchronous sink for an agent event name and its structured payload."""


@dataclass(frozen=True)
class AgentSpec:
    """Resolved, transport-neutral inputs for one agent invocation.

    Fields are additive-only. Backends declare through their capabilities which
    fields they honor; placement-specific transport details belong in adapters,
    not in this contract.
    """

    name: str
    execution_id: str
    model_provider: str
    model: str | None
    rendered_prompt: str
    system_prompt: str | None = None
    output_schema: Mapping[str, Any] | None = None
    tools: tuple[str, ...] | None = None
    mcp_servers: Mapping[str, Any] | None = None
    context: Mapping[str, Any] = field(default_factory=dict)
    skill_directories: tuple[str, ...] = ()
    custom_agents: tuple[Mapping[str, Any], ...] = ()
    env_overlay: Mapping[str, str] | None = field(default=None, repr=False)
    provider_credentials: Mapping[str, Any] | None = field(default=None, repr=False)
    tool_output: Mapping[str, Any] | None = None
    reasoning_effort: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    max_agent_iterations: int | None = None
    max_session_seconds: float | None = None
    working_dir: str | None = None
    retry: Mapping[str, Any] | None = None
    context_tier: str | None = None
    execution: ResolvedExecutionSpec | None = None
    declared_tools: tuple[str, ...] | None = None
    """Declared agent tools before workflow resolution: None if omitted, () if empty."""
    fusion_tier: str | None = None
    """Resolved Copilot Fusion tier; None sends no preference."""
    auto_tier: str | None = None
    """Resolved Copilot Auto routing preference; None sends no preference."""
    continue_conversation: bool = False
    """Resume the primary turn through its active validation reservation."""
    trace_context: Mapping[str, str] | None = field(default=None, compare=False)
    """Request-scoped W3C carrier and run ID, not invocation identity."""
    workspace_prefix: str | None = None
    """Host-only source selection; empty means the unprefixed OCI root."""


@dataclass(frozen=True)
class AgentResult:
    """Data-shaped result of one agent invocation.

    ``raw_response`` and ``continuation_state`` are opaque, local-only values;
    neither is part of any serialized contract.
    """

    content: Mapping[str, Any]
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    last_call_input_tokens: int | None = None
    session_seconds: float | None = None
    partial: bool = False
    raw_response: object | None = field(default=None, repr=False)
    continuation_state: object | None = None
    continuation_handle: str | None = field(default=None, repr=False)
    """Private runner reference, never a workflow output or provider state."""
