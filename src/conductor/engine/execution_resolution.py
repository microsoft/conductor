"""Run-shared execution state and per-engine resolution views.

An :class:`ExecutionResolverSession` owns backend instances and workspace
leases for one run. Each root or child workflow gets its own
:class:`ExecutionResolver` view over that shared session, so nested workflow
configuration is compiled only when the child engine is constructed while all
steps in the run still use the same backend instances and leases.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TypedDict, runtime_checkable
from weakref import WeakKeyDictionary

from conductor.config.environment import AcaProfileOptions, KubernetesTarget, ResolvedEnvironment
from conductor.config.schema import (
    AgentDef,
    MCPStepDef,
    ProviderSettings,
    ScriptStepDef,
    WorkflowConfig,
)
from conductor.engine import kubernetes_api
from conductor.engine.bundle_prep import materialize_run_bundle, requires_remote_bundle
from conductor.engine.run_manifest import (
    BACKEND_CAPABILITY_PROVIDERS,
    ManifestExecutionSpec,
    ResolvedRunManifest,
    RunPreflight,
    compile_run_manifest,
    executable_step_identity,
)
from conductor.engine.secrets import (
    IndexedSecretUse,
    SecretUseIndex,
    SecretValueCache,
    index_config,
)
from conductor.engine.workspace_claim import (
    WorkspaceClaim,
    WorkspaceClaimError,
    acquire_workspace_claim,
    workspace_claim_path,
)
from conductor.exceptions import ConfigurationError, ExecutionError
from conductor.execution import (
    BundleRef,
    LocalRunnerBackend,
    ResolvedExecutionSpec,
    RunnerBackend,
    RunOutcome,
    RunSpec,
    WorkspaceIdentity,
    WorkspaceLease,
)
from conductor.execution.admission import WorkspaceAdmission
from conductor.execution.docker import DockerRunnerBackend
from conductor.execution.errors import ExecutionSpecError, WorkspaceAttachError
from conductor.execution.kubernetes import KubernetesRunnerBackend
from conductor.execution.kubernetes_workspace import MANUAL, reservation_name
from conductor.execution.local_process_scope import LocalProcessScopeController
from conductor.execution.types import KubernetesRunSpec, KubernetesStepSpec, LocalWorkspaceBinding
from conductor.filesystem import exists_strict
from conductor.redaction import RunRedactor
from conductor.run_id import new_run_id

if TYPE_CHECKING:
    from conductor.bundle.collector import CollectedAgentDependencies
    from conductor.bundle.oci_source import OciWorkflowFiles
    from conductor.config.schema import ProviderSettings
    from conductor.engine.aca_execution import AcaGateway
    from conductor.providers.base import AgentProvider
    from conductor.providers.registry import ProviderRegistry

logger = logging.getLogger(__name__)

_QUARANTINED_SECRETS: WeakKeyDictionary[
    asyncio.AbstractEventLoop, set[tuple[SecretValueCache, RunRedactor]]
] = WeakKeyDictionary()


def quarantined_secrets(
    loop: asyncio.AbstractEventLoop,
) -> tuple[tuple[SecretValueCache, RunRedactor], ...]:
    """Retain only secret pairs, not sessions that would keep a weak loop key alive."""
    return tuple(_QUARANTINED_SECRETS.get(loop, ()))


def release_loop_secrets(loop: asyncio.AbstractEventLoop) -> None:
    """Release retained scrubbers only after the CLI-owned loop has closed."""
    if not loop.is_closed():
        raise RuntimeError("Close the owned loop before releasing quarantined secrets")
    for cache, redactor in _QUARANTINED_SECRETS.pop(loop, ()):
        cache.clear()
        redactor.clear()


def _aca_transport(options: AcaProfileOptions) -> AcaGateway:
    from conductor.config.schema import ProviderSettings
    from conductor.providers.aca import AcaRuntimeProvider

    return AcaRuntimeProvider(
        provider_settings=ProviderSettings(
            name="aca", **options.model_dump(mode="python", exclude_none=True)
        )
    )


def _aca_backend() -> RunnerBackend:
    # The optional ACA SDK is consulted only when this backend is first used.
    from conductor.engine.aca_execution import AcaRunnerBackend

    return AcaRunnerBackend(transport_factory=_aca_transport)


BACKEND_FACTORIES: dict[str, Callable[[], RunnerBackend]] = {
    "local": LocalRunnerBackend,
    # The Docker backend construction is I/O-free (it only stores the binary
    # name and an environment snapshot), so registering the factory here is
    # safe: no daemon contact happens until a docker-backed command runs.
    "docker": DockerRunnerBackend,
    "kubernetes": lambda: KubernetesRunnerBackend(
        lambda context, namespace: kubernetes_api.connect(context, namespace)
    ),
    "aca": _aca_backend,
}

# A capability lookup must not import the optional HTTP or Azure SDK.
BACKEND_CAPABILITY_PROVIDERS.setdefault("aca", _aca_backend())


def _spec_to_contract(spec: ManifestExecutionSpec) -> ResolvedExecutionSpec:
    """Adapt the manifest audit model to the stdlib-only execution contract.

    The ``conductor.execution`` leaf must not import the manifest's Pydantic
    models, so this adapter — living at the engine layer that owns both sides —
    copies the normalized requested configuration field by field.
    """
    return ResolvedExecutionSpec(
        image=spec.image,
        platform=spec.platform,
        network=spec.network,
        user=spec.user,
        init=spec.init,
        read_only=spec.read_only,
        cap_drop_all=spec.cap_drop_all,
        no_new_privileges=spec.no_new_privileges,
        tmpfs=spec.tmpfs,
        cpu=spec.cpu,
        memory=spec.memory,
        pids=spec.pids,
        env=tuple(sorted((spec.env or {}).items())),
        extra_hosts=tuple(sorted((spec.extra_hosts or {}).items())),
    )


class _Issued(Protocol):
    @property
    def admission(self) -> WorkspaceAdmission: ...


@runtime_checkable
class _TwoPhase[State: _Issued](RunnerBackend, Protocol):
    """Optional issuance-specific ownership operations, independent of capabilities."""

    async def prepare_run(
        self, run: RunSpec, *, _admission: WorkspaceAdmission | None = None
    ) -> WorkspaceLease: ...

    async def attach_run(
        self,
        run: RunSpec,
        identity: WorkspaceIdentity,
        *,
        expect_staged: bool = False,
        _admission: WorkspaceAdmission | None = None,
    ) -> WorkspaceLease: ...

    def begin_release(
        self, lease: WorkspaceLease, outcome: RunOutcome, *, deadline: float | None, retain: bool
    ) -> asyncio.Task[None]: ...

    def _issued_state(self, lease: WorkspaceLease) -> State | None: ...
    def _forget(self, state: State) -> None: ...


def _retirement[State: _Issued](
    backend: _TwoPhase[State], lease: WorkspaceLease, gate: WorkspaceAdmission | None = None
) -> Callable[[], None] | None:
    """Keep the original typed handle across a delayed release, never reacquire by value."""
    state = backend._issued_state(lease)
    if state is None or (gate is not None and state.admission is not gate):
        return None
    return lambda: backend._forget(state)


type _Releases = dict[asyncio.Future[None], tuple[RunnerBackend, WorkspaceLease]]


class _KubernetesFields(TypedDict, total=False):
    kubernetes_target: str | None
    kubernetes_reservation: str
    kubernetes_create_unconfirmed: bool


def _local_target(options: KubernetesTarget) -> str | None:
    try:
        return kubernetes_api.local_target(options.context, options.namespace)
    except ExecutionSpecError:
        # A checkpoint for unrelated work must still be writable.
        return None


@dataclass(slots=True)
class _LeaseGeneration:
    """Admission belongs to one root, even if a child outlives that root."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closed: bool = False
    claim: WorkspaceClaim | None = None
    run_id: str = ""
    admissions: list[WorkspaceAdmission] = field(default_factory=list)
    issuing: WorkspaceAdmission | None = None
    target_pinned: bool = False
    target: str | None = None
    create_unconfirmed: bool = False

    def pin(self, target: str | None) -> None:
        if self.target_pinned and target != self.target:
            raise ConfigurationError("Cannot replace the pinned Kubernetes target.")
        self.target_pinned = True
        self.target = target

    def kubernetes_gate(self, options: KubernetesTarget) -> WorkspaceAdmission:
        """Bind this issuance to the original target and exact durable claim."""
        claim = self.claim
        if claim is None or claim.run_id != self.run_id:
            raise ConfigurationError("Retained Kubernetes requires the root workspace claim.")
        if self.create_unconfirmed:
            raise WorkspaceAttachError(MANUAL)
        current = _local_target(options)
        if not self.target_pinned:
            self.pin(current)
        target = self.target
        if target is None or current != target:
            raise ConfigurationError("Cannot verify the pinned Kubernetes target. " + MANUAL)
        name = reservation_name(self.run_id)

        def check(actual: str) -> None:
            if actual != target or _local_target(options) != target:
                raise WorkspaceAttachError(MANUAL)

        def begin(actual: str, pvc: str) -> None:
            if self.closed or actual != target or pvc != name:
                raise WorkspaceAttachError(MANUAL)
            claim.begin_kubernetes_create(target, name)
            self.create_unconfirmed = True

        def confirm() -> None:
            claim.confirm_kubernetes_create(target, name)
            self.create_unconfirmed = False

        return WorkspaceAdmission(check_target=check, begin_create=begin, confirm_create=confirm)

    def require_open(self) -> None:
        if self.closed:
            raise ExecutionError("Workspace lease admission is closed for this generation.")

    def revoke(self) -> None:
        self.closed = True
        for gate in self.admissions:
            gate.revoke()

    def handoff(self, release: Callable[[WorkspaceClaim], None]) -> None:
        """Fence even unpublished acquisitions before returning the root's token."""
        self.revoke()
        claim, self.claim = self.claim, None
        pending = [gate for gate in self.admissions if not gate.safe]
        if not pending:
            if claim is not None:
                release(claim)
            return
        try:
            owner = claim or acquire_workspace_claim(self.run_id)
        except (OSError, WorkspaceClaimError):
            logger.warning(
                "Cannot protect remote workspace for run_id=%s; manual verification required "
                "before reuse.",
                self.run_id,
            )
            return

        def finish() -> None:
            if all(gate.safe for gate in pending):
                try:
                    owner.release()
                except (OSError, WorkspaceClaimError):
                    logger.warning(
                        "Cannot release claim for run_id=%s; manual verification required.",
                        owner.run_id,
                    )

        logger.warning(
            "Remote write unconfirmed for run_id=%s; holding workspace claim until confirmed. "
            "If the result is lost, manual verification is required before reuse.",
            owner.run_id,
        )
        for gate in pending:
            gate.when_safe(finish)

    def remote_spec(self, spec: RunSpec, *, rooted: bool) -> RunSpec:
        """Only engine roots participate in a pending ephemeral handoff."""
        self.run_id = spec.run_id or self.run_id or new_run_id()
        if not spec.run_id:
            spec = replace(spec, run_id=self.run_id)
        if (
            rooted
            and spec.workspace_persistence is None
            and self.claim is None
            and exists_strict(workspace_claim_path(spec.run_id))
        ):
            self.claim = acquire_workspace_claim(spec.run_id)
        return spec


class ExecutionResolverSession:
    """Run-shared backend instances and their prepared workspace leases."""

    def __init__(
        self,
        environment: ResolvedEnvironment,
        default_backend: RunnerBackend | None = None,
        secret_cache: SecretValueCache | None = None,
        redactor: RunRedactor | None = None,
    ) -> None:
        """Create a session seeded with the run's local backend instance.

        Secret-primitive pairing: when a ``secret_cache`` is injected without
        a redactor, the session redactor is derived from the cache (the one
        its values are registered into) so runtime sinks scrub exactly the
        values the cache resolved. An explicitly injected ``(cache, redactor)``
        pair whose two members are not the same objects is a wiring bug:
        delivered values would be registered into one redactor while sinks
        scrub with the other, so it is rejected here rather than discovered
        as an unredacted leak later.
        """
        self.environment = environment
        self._working_dir_base: Path | None = None
        self.root_provider_settings: ProviderSettings | None = None
        self.backends: dict[str, RunnerBackend] = {
            "local": default_backend or BACKEND_FACTORIES["local"](),
        }
        self.leases: dict[str, WorkspaceLease] = {}
        # Run-local collector output, supplied with the prepared original lease.
        # Never serialize this view into BundleRef or a checkpoint.
        self.agent_dependencies: tuple[CollectedAgentDependencies, ...] | None = None
        self._preflights: list[RunPreflight] = []
        self.oci_work_copy: tempfile.TemporaryDirectory[str] | None = None
        self.oci_root: OciWorkflowFiles | None = None
        self.oci_concurrent_work = False
        self._aca_profiles: dict[str, RunnerBackend] = {}
        self._root_run_spec: RunSpec | None = None
        self._root_workflow_path: Path | None = None
        self._resume_identities: Mapping[str, WorkspaceIdentity] | None = None
        self._expect_staged: Mapping[str, bool] | None = None
        self._claim_active = False
        self._executed_backends: set[str] = set()
        self._file_consumers: dict[str, set[str]] = {}
        self._warned_realms: set[str] = set()
        self.retained_participants: set[str] = set()
        self._local_consumer = False
        self.sealed = False
        self.cleanup_uncertain = False
        self.cli_cleanup_pending = False
        self.cleanup_deadline: float | None = None
        self._managed_binding: LocalWorkspaceBinding | None = None
        self._terminal_identities: dict[str, WorkspaceIdentity] = {}
        self._providers: list[AgentProvider] = []
        self._registry: ProviderRegistry | None = None
        self._lease_releases: dict[
            WorkspaceLease | int, dict[int, Callable[[], Awaitable[None]]]
        ] = {}
        self._resource_releases: dict[int, Callable[[], Awaitable[None]]] = {}
        self._resource_tasks: set[asyncio.Future[Any]] = set()
        self._cleanup_task: asyncio.Task[None] | None = None
        self._cleanup_expired = asyncio.Event()
        self._cleanup_timer: asyncio.TimerHandle | None = None
        self.root_task: asyncio.Task[Any] | None = None
        self._lease_generation = _LeaseGeneration()
        self._owns_secrets = secret_cache is None
        if secret_cache is not None:
            if redactor is not None and secret_cache.redactor is not redactor:
                raise ValueError(
                    "secret_cache and redactor must belong to the same run pair "
                    "(the cache's redactor is the one its resolved values are "
                    "registered into); derive the session redactor from the "
                    "injected cache instead of passing a separate instance."
                )
            self._redactor = secret_cache.redactor
        else:
            self._redactor = redactor
        self._secret_cache = secret_cache

    @property
    def owns_secrets(self) -> bool:
        """Whether this session owns secret cleanup rather than its caller."""
        return self._owns_secrets

    @property
    def redactor(self) -> RunRedactor:
        """Return the run redactor, creating the self-owned pair lazily."""
        self._ensure_secrets()
        assert self._redactor is not None
        return self._redactor

    @property
    def secret_cache(self) -> SecretValueCache:
        """Return the run secret cache, creating the self-owned pair lazily."""
        self._ensure_secrets()
        assert self._secret_cache is not None
        return self._secret_cache

    def _ensure_secrets(self) -> None:
        """Create missing run-scoped secret primitives for direct engine users."""
        if self._redactor is None:
            self._redactor = RunRedactor()
        if self._secret_cache is None:
            self._secret_cache = SecretValueCache(self.environment, self._redactor)

    def reset_secrets(self) -> None:
        """Clear self-owned secret state before a new run generation."""
        if not self._owns_secrets or self.quarantined:
            return
        self.secret_cache.clear()
        self.redactor.clear()

    @property
    def working_dir_base(self) -> Path:
        """Return the root run's cwd, or ambient cwd before the first root run."""
        return self._working_dir_base if self._working_dir_base is not None else Path.cwd()

    def begin_generation(self, working_dir_base: Path | None = None) -> None:
        """Refuse poisoned reuse and discard only the previous generation's views."""
        self.retain_registry_cleanup()
        if self.quarantined:
            raise ExecutionError(
                "Managed root cleanup is unconfirmed; this session cannot be reused."
            )
        self._lease_generation.revoke()
        self._lease_generation = _LeaseGeneration()
        self._executed_backends.clear()
        self._resume_identities = None
        self._expect_staged = None
        self._claim_active = False
        self._root_workflow_path = None
        # A child-only participant from the previous run is not an eager consumer.
        self.backends.pop("kubernetes", None)
        self.leases.clear()
        self._working_dir_base = Path.cwd() if working_dir_base is None else working_dir_base
        self.sealed = False
        self.cleanup_deadline = None
        self._cleanup_expired = asyncio.Event()
        self._cleanup_task = None
        self._managed_binding = None
        self._terminal_identities = {}
        self.agent_dependencies = None
        self._preflights.clear()
        self.retained_participants.clear()
        self._file_consumers.clear()
        self._warned_realms.clear()
        self._local_consumer = False
        self._providers.clear()
        self._resource_releases.clear()
        self._lease_releases.clear()
        self._root_run_spec = None
        self._registry = None
        self.root_task = None

    def restore_kubernetes_target(self, target: str | None) -> None:
        """Restore even a null pin: it never authorizes fresh target discovery."""
        self._lease_generation.pin(target)

    def kubernetes_checkpoint_fields(self, run_id: str) -> _KubernetesFields:
        """Capture reservation evidence for a retained root, even before first use."""
        options = self.environment.document.kubernetes
        if options is None:
            return {}
        generation = self._lease_generation
        if not generation.target_pinned:
            generation.pin(_local_target(options))
        fields: _KubernetesFields = {
            "kubernetes_target": generation.target,
            "kubernetes_reservation": reservation_name(run_id),
        }
        if generation.create_unconfirmed:
            fields["kubernetes_create_unconfirmed"] = True
        return fields

    def discard_completed_generation_views(self) -> None:
        """Drop per-generation preflight and cache views at a continue-as-new boundary.

        Ordinary local execution only, and only once every child of the
        completed generation has finished. Unlike :meth:`begin_generation`, the
        root's ownership, backend instances, leases, root task, secrets, and
        current manifest are preserved: the run is still live.

        Raises:
            ExecutionError: If this session owns retained-workspace or managed
                state, which continuation does not support.
        """
        persistence = (
            self._root_run_spec.workspace_persistence if self._root_run_spec is not None else None
        )
        if self.managed or persistence is not None or self.retained_participants:
            raise ExecutionError(
                "Continue-as-new requires ordinary local execution; this run owns "
                "retained-workspace state."
            )
        if self.sealed:
            raise ExecutionError("Managed root cannot continue after teardown.")
        # The root's own preflight (first) stays; child views are re-derived on demand.
        del self._preflights[1:]
        self._file_consumers.clear()

    @property
    def quarantined(self) -> bool:
        """Whether either root resources or later CLI-owned leaves need a retained scrubber."""
        return self.cleanup_uncertain or self.cli_cleanup_pending

    def retain_registry_cleanup(self) -> None:
        """Keep pending owned registry leaves out of pools and alive through loop close."""
        if self._registry is None or not self.managed:
            return
        pending = self._registry.pending_close_tasks
        if pending:
            self.cli_cleanup_pending = True
            _QUARANTINED_SECRETS.setdefault(asyncio.get_running_loop(), set()).add(
                (self.secret_cache, self.redactor)
            )
            for task in pending:
                if task not in self._resource_tasks:
                    self._track(task)

    @property
    def managed(self) -> bool:
        """Whether this generation owns an actual retained-local binding."""
        return self._managed_binding is not None

    @property
    def run_bundle(self) -> BundleRef | None:
        """Return the original bundle, including defensive late preparation."""
        return self._root_run_spec.bundle if self._root_run_spec is not None else None

    def register_provider(self, provider: AgentProvider, registry: ProviderRegistry | None) -> None:
        """Register every attempted provider before its first resource dispatch."""
        if not self.managed:
            return
        if self.sealed:
            raise ExecutionError("Managed root admission is sealed.")
        if not any(item is provider for item in self._providers):
            self._providers.append(provider)
        self._registry = registry
        if registry is not None:
            assert self._managed_binding is not None
            registry.register_workspace_provider(self._managed_binding.runtime_context, provider)

    def register_resource(
        self,
        resource: object,
        release: Callable[[], Awaitable[None]],
        *,
        lease: WorkspaceLease | None = None,
    ) -> None:
        """Account attempted native resources independently of successful caches."""
        if self.sealed:
            raise ExecutionError("Managed root admission is sealed.")
        if (
            lease is not None
            and lease.backend in {"docker", "kubernetes"}
            and not any(item is lease for item in self.leases.values())
        ):
            label = "Docker" if lease.backend == "docker" else "Kubernetes"
            raise ExecutionError(f"{label} resource requires the current workspace lease.")
        releases = (
            self._resource_releases
            if lease is None
            else self._lease_releases.setdefault(self._release_key(lease), {})
        )
        releases.setdefault(id(resource), release)

    @staticmethod
    def _release_key(lease: WorkspaceLease) -> WorkspaceLease | int:
        # Reattachment preserves value equality, not ownership of callbacks.
        return id(lease) if lease.backend in {"docker", "kubernetes"} else lease

    @property
    def coordinated(self) -> bool:
        """Terminal reporting waits for registered workspace consumers."""
        return self.managed or bool(self._lease_releases)

    async def _release_lease(
        self,
        backend: RunnerBackend,
        lease: WorkspaceLease,
        outcome: RunOutcome,
        *,
        retain: bool,
        stopping: asyncio.Task[None] | None = None,
    ) -> None:
        async def close(callback: Callable[[], Awaitable[None]]) -> None:
            await callback()

        releases = self._lease_releases.get(self._release_key(lease), {})
        owners: list[Awaitable[None]] = [close(callback) for callback in releases.values()]
        if stopping is not None:
            owners.append(stopping)
        if owners:
            results = await asyncio.gather(*owners, return_exceptions=True)
            assert self.cleanup_deadline is not None
            if (
                self._cleanup_expired.is_set()
                or asyncio.get_running_loop().time() >= self.cleanup_deadline
                or any(isinstance(result, BaseException) for result in results)
            ):
                self.cleanup_uncertain = True
                self._lease_generation.revoke()
                logger.warning("Lease resource cleanup unconfirmed; refusing workspace disposal")
                return
        if not isinstance(backend, _TwoPhase):
            await backend.finalize_run(lease, outcome, retain=retain)

    def _seal_remote(self) -> None:
        """Late writes block reuse but are not workflow failures."""
        generation = self._lease_generation
        generation.revoke()
        if any(not gate.safe for gate in generation.admissions):
            self.cli_cleanup_pending = True
        if self.quarantined:
            _QUARANTINED_SECRETS.setdefault(asyncio.get_running_loop(), set()).add(
                (self.secret_cache, self.redactor)
            )

    def _track[T](self, task: asyncio.Future[T], *, mcp: bool = False) -> asyncio.Future[T]:
        self._resource_tasks.add(task)

        def finished(owner: asyncio.Future[T]) -> None:
            self._resource_tasks.discard(owner)
            if not owner.cancelled() and (error := owner.exception()) is not None:
                if mcp:
                    logger.warning("Docker MCP invocation failed: %s", type(error).__name__)
                    return
                logger.warning(
                    "Managed resource finished with an error: %s", self.redactor.scrub(str(error))
                )

        task.add_done_callback(finished)
        return task

    async def invoke[T](
        self,
        coroutine: Coroutine[Any, Any, T],
        *,
        nested_timeout: asyncio.Timeout | None = None,
        mcp: bool = False,
    ) -> T:
        """Own a resource leaf, never a detached engine orchestration continuation."""
        if not self.managed:
            return await coroutine
        if self.sealed:
            coroutine.close()
            raise ExecutionError("Managed root admission is sealed.")
        owner = self._track(asyncio.create_task(coroutine), mcp=mcp)
        try:
            return await asyncio.shield(owner)
        except asyncio.CancelledError:
            # A root cancellation seals immediately. A nested invocation timeout
            # keeps its adapter's invocation-scoped teardown and fail-open policy.
            root_requests = self.root_task.cancelling() if self.root_task is not None else 1
            nested_cancel = nested_timeout is not None and nested_timeout.expired()
            if root_requests and (not nested_cancel or root_requests > 1):
                self.begin_teardown("cancelled", retain=True)
            owner.cancel()
            raise

    async def close_cli_resource(self, coroutine: Coroutine[Any, Any, None]) -> None:
        """Attempt unrelated CLI cleanup without renewing a quarantined root's budget."""
        if not self.quarantined or self.cleanup_deadline is None:
            await coroutine
            return
        task = self._track(asyncio.create_task(coroutine))
        # A refused lease release can finish well before expiry. Let the dashboard
        # drain in the remaining time without extending the root cleanup episode.
        remaining = max(0, self.cleanup_deadline - asyncio.get_running_loop().time())
        await asyncio.wait({task}, timeout=0 if self.managed else remaining)
        if not task.done():
            logger.warning("CLI cleanup owner remains pending under the original root deadline")
        elif not task.cancelled():
            task.result()

    def begin_teardown(self, outcome: RunOutcome, *, retain: bool) -> None:
        """Detach reusable leases and start all cleanup attempts without awaiting joins."""
        if self._cleanup_task is not None or not self.coordinated:
            return
        binding = self._managed_binding
        self._terminal_identities = self.workspace_identities()
        self._lease_generation.closed = True
        self.sealed = True
        leases, self.leases = self.leases, {}
        invocations = tuple(self._resource_tasks)
        loop = asyncio.get_running_loop()
        self.cleanup_deadline = loop.time() + 30
        if binding is not None:
            controller = binding.runtime_context.process_scopes
            earlier = controller.owners.deadline()
            if earlier is not None:
                self.cleanup_deadline = min(self.cleanup_deadline, earlier)
            controller.begin_teardown(deadline=self.cleanup_deadline)
            native_deadline = controller.owners.deadline()
            if native_deadline is not None:
                self.cleanup_deadline = min(self.cleanup_deadline, native_deadline)
            self._cleanup_timer = loop.call_at(self.cleanup_deadline, self._cleanup_expired.set)
        # A late child may still be preparing a lease absent from the detached snapshot.
        for gate in self._lease_generation.admissions:
            gate.deadline = self.cleanup_deadline
        if self._lease_generation.issuing is not None:
            self._lease_generation.issuing.revoke()
        attempts: set[asyncio.Future[Any]] = set()
        provider_releases: set[asyncio.Future[None]] = set()
        remote: _Releases = {}
        finalized: set[int] = set()
        local = self.backends["local"]
        if binding is not None and self._registry is not None:
            self._registry.account_workspace_cleanup(
                binding.workspace_root,
                deadline=self.cleanup_deadline,
                managed_workspace=binding.runtime_context,
                redactor=self.redactor,
            )
        for name, lease in leases.items():
            backend = self.backends[name]
            if id(backend) in finalized:
                continue
            finalized.add(id(backend))
            if binding is not None and backend is local:
                continue
            stopping = None
            # Direct finalization may have retired this lease; still join its callbacks.
            if isinstance(backend, _TwoPhase) and backend._issued_state(lease) is not None:
                stopping = backend.begin_release(
                    lease, outcome, deadline=self.cleanup_deadline, retain=retain
                )
            attempt = self._track(
                asyncio.create_task(
                    self._release_lease(backend, lease, outcome, retain=retain, stopping=stopping)
                )
            )
            attempts.add(attempt)
            if stopping is not None:
                remote[attempt] = backend, lease

        async def finish() -> None:
            try:
                if binding is None:
                    await self._finish_lease_releases(attempts)
                else:
                    await self._finish_managed(
                        local, leases["local"], outcome, retain, attempts, provider_releases
                    )
                await self._dispose_remote(remote, outcome, retain)
            finally:
                self._seal_remote()

        if binding is None:
            self._cleanup_task = asyncio.create_task(finish())
            return
        if self._registry is not None:
            provider_releases.add(
                self._track(
                    asyncio.create_task(self._registry.release_workspace(binding.workspace_root))
                )
            )
        else:
            for provider in self._providers:
                provider_releases.add(
                    self._track(
                        asyncio.create_task(provider.release_workspace(binding.workspace_root))
                    )
                )
        for release in self._resource_releases.values():
            attempts.add(self._track(asyncio.ensure_future(release())))
        for invocation in invocations:
            if not invocation.done():
                invocation.cancel()
        self._cleanup_task = asyncio.create_task(finish())

    async def _dispose_remote(
        self,
        remote: _Releases,
        outcome: RunOutcome,
        retain: bool,
    ) -> None:
        """Only confirmed consumers may authorize a sweep, within the original budget."""
        if not remote:
            return
        assert self.cleanup_deadline is not None
        loop = asyncio.get_running_loop()
        kubernetes = any(lease.backend == "kubernetes" for _, lease in remote.values())
        if any(
            not task.done() or task.cancelled() or task.exception() is not None for task in remote
        ):
            self.cleanup_uncertain = True
        if (
            self.cleanup_uncertain
            or self._cleanup_expired.is_set()
            or loop.time() >= self.cleanup_deadline
        ):
            self._lease_generation.revoke()
            for task, (backend, lease) in remote.items():
                if not self.cleanup_uncertain:
                    label = "Docker" if lease.backend == "docker" else "Kubernetes"
                    logger.warning(
                        "%s cleanup deadline expired before the sweep for lease %r; "
                        "verify resource labels and mounts before manual cleanup.",
                        label,
                        self.redactor.scrub(lease.lease_id),
                    )
                assert isinstance(backend, _TwoPhase)
                if forget := _retirement(backend, lease):
                    task.add_done_callback(lambda _, retire=forget: retire())
            self.cleanup_uncertain |= kubernetes
            return
        sweeps = {
            self._track(asyncio.create_task(backend.finalize_run(lease, outcome, retain=retain)))
            for backend, lease in remote.values()
        }
        done, pending = await asyncio.wait(
            sweeps, timeout=max(0, self.cleanup_deadline - loop.time())
        )
        if any(task.cancelled() or task.exception() is not None for task in done):
            self.cleanup_uncertain = True
        if pending:
            self._lease_generation.revoke()
            self.cli_cleanup_pending = True
            self.cleanup_uncertain |= kubernetes
            logger.warning("Remote cleanup deadline expired; disposal is unconfirmed")

    async def _finish_lease_releases(self, attempts: set[asyncio.Future[Any]]) -> None:
        """Observe registered leases within the root budget, without cancelling late owners."""
        assert self.cleanup_deadline is not None
        if attempts:
            done, pending = await asyncio.wait(
                attempts, timeout=max(0, self.cleanup_deadline - asyncio.get_running_loop().time())
            )
            if any(task.cancelled() or task.exception() is not None for task in done):
                self.cleanup_uncertain = True
            if pending:
                self._cleanup_expired.set()
                self.cleanup_uncertain = True
                logger.warning("Lease cleanup deadline expired; release is unconfirmed")

    async def _finish_managed(
        self,
        local: RunnerBackend,
        lease: WorkspaceLease,
        outcome: RunOutcome,
        retain: bool,
        attempts: set[asyncio.Future[Any]],
        provider_releases: set[asyncio.Future[None]],
    ) -> None:
        binding = self._managed_binding
        assert binding is not None and isinstance(local, LocalRunnerBackend)
        assert self.cleanup_deadline is not None
        controller = binding.runtime_context.process_scopes
        proof_task = self._track(asyncio.create_task(controller.owners.wait_terminal()))
        waiting = self._resource_tasks | attempts | provider_releases | {proof_task}
        expired = asyncio.create_task(self._cleanup_expired.wait())
        pending = set(waiting)
        while pending and not self._cleanup_expired.is_set():
            done, _ = await asyncio.wait(pending | {expired}, return_when=asyncio.FIRST_COMPLETED)
            pending.difference_update(done)
            if proof_task in done and (
                proof_task.cancelled()
                or proof_task.exception() is not None
                or proof_task.result().status != "released"
            ):
                break
        expired.cancel()
        if not proof_task.done():
            proof_task.cancel()
        await asyncio.wait({expired, proof_task}, timeout=0)
        proven = (
            proof_task.done()
            and not proof_task.cancelled()
            and proof_task.exception() is None
            and proof_task.result().status == "released"
        )
        self.cleanup_uncertain = (
            self.cleanup_uncertain
            or bool(pending)
            # With native proof and joined owners, provider API errors are warnings from _track.
            or any(task.cancelled() for task in provider_releases)
            or (
                self._registry is not None
                and not self._registry.workspace_hooks_joined(binding.workspace_root)
            )
            or any(task.cancelled() or task.exception() is not None for task in attempts)
            or not proven
            or self._cleanup_expired.is_set()
            or asyncio.get_running_loop().time() >= self.cleanup_deadline
        )
        if not self.cleanup_uncertain:
            confirmation = self._track(asyncio.create_task(local.confirm_workspace_released(lease)))
            expiry = asyncio.create_task(self._cleanup_expired.wait())
            await asyncio.wait({confirmation, expiry}, return_when=asyncio.FIRST_COMPLETED)
            expiry.cancel()
            await asyncio.wait({expiry}, timeout=0)
            if (
                not confirmation.done()
                or confirmation.cancelled()
                or confirmation.exception() is not None
                or self._cleanup_expired.is_set()
                or asyncio.get_running_loop().time() >= self.cleanup_deadline
            ):
                self.cleanup_uncertain = True
        if self.cleanup_uncertain:
            self._lease_generation.revoke()
            local.mark_workspace_uncertain(lease)
            _QUARANTINED_SECRETS.setdefault(asyncio.get_running_loop(), set()).add(
                (self.secret_cache, self.redactor)
            )
            logger.warning(
                "Managed root cleanup is unconfirmed; retaining workspace and refusing reuse: %s",
                self.redactor.scrub(binding.workspace_root),
            )
            if isinstance(controller, LocalProcessScopeController):
                self._track(asyncio.create_task(controller.close()))
        if self._registry is not None and self._providers:
            self._registry.account_workspace_cleanup(
                binding.workspace_root, uncertain=self.cleanup_uncertain
            )
        # Disposal has exactly one owner and one already-decided retain value.
        disposal = self._track(
            asyncio.create_task(
                local.finalize_run(lease, outcome, retain=retain or self.cleanup_uncertain)
            )
        )
        await asyncio.wait(
            {disposal},
            timeout=(
                0
                if self.cleanup_uncertain
                else max(0, self.cleanup_deadline - asyncio.get_running_loop().time())
            ),
        )
        if self._cleanup_timer is not None:
            self._cleanup_timer.cancel()
        if not disposal.done() or disposal.cancelled() or disposal.exception() is not None:
            self.cleanup_uncertain = True
            local.mark_workspace_uncertain(lease)
            _QUARANTINED_SECRETS.setdefault(asyncio.get_running_loop(), set()).add(
                (self.secret_cache, self.redactor)
            )

    def set_agent_dependencies(self, dependencies: tuple[CollectedAgentDependencies, ...]) -> None:
        """Replace the generation's view with the same published bundle's topology."""
        self.agent_dependencies = dependencies

    @contextmanager
    def bundle_topology(
        self,
    ) -> Iterator[Callable[[tuple[CollectedAgentDependencies, ...]], None]]:
        """Publish the collector's selection only to the requesting generation."""
        generation = self._lease_generation
        result: list[tuple[CollectedAgentDependencies, ...]] = []
        yield result.append
        generation.require_open()
        if result:
            self.set_agent_dependencies(result[0])

    def preflight_for(
        self, config: WorkflowConfig, workflow_path: Path | None
    ) -> RunPreflight | None:
        """Own snapshots only for this generation and the exact known source/config closure."""
        if workflow_path is None:
            return None
        for preflight in self._preflights:
            if preflight.matches(config, workflow_path):
                return preflight
        preflight = RunPreflight(
            config,
            workflow_path,
            self.environment,
            root_provider_settings=self.root_provider_settings,
        )
        if preflight.workspace is None and self._preflights:
            preflight.workspace = self._preflights[0].workspace
        self._preflights.append(preflight)
        return preflight

    def note_participants(self, config: WorkflowConfig, manifest: ResolvedRunManifest) -> None:
        """Distinguish actual file consumers from technical workflow placement."""
        steps = [(step.name, step) for step in config.agents]
        steps.extend(
            (executable_step_identity(group.agent.name, for_each_group=group.name), group.agent)
            for group in config.for_each
        )
        for key, step in steps:
            if not isinstance(step, (AgentDef, ScriptStepDef, MCPStepDef)):
                continue
            backend = manifest.profiles[key].backend
            if backend == "local":
                self._local_consumer = True
            if BACKEND_CAPABILITY_PROVIDERS[backend].capabilities().retained_workspace:
                self.retained_participants.add(backend)

    def note_known_children(self, root_config: WorkflowConfig, workflow_path: Path | None) -> None:
        """Preflight offline known children using the bundle collector's resolution."""
        if workflow_path is None:
            return
        preflight = self.preflight_for(root_config, workflow_path)
        assert preflight is not None
        nodes = preflight.nodes
        for index, node in enumerate(nodes):
            config = root_config if index == 0 else node.config
            manifest = compile_run_manifest(
                config, workflow_path=node.path, environment=self.environment, _preflight=preflight
            )
            self.note_participants(config, manifest)

    async def ensure_backends(self, names: Iterable[str]) -> None:
        """Instantiate and, after root preparation, lease requested backends.

        Child workflows compile their own manifests only when reached. A
        child-only backend is therefore discovered after the root leases have
        been prepared and must acquire a lease against the same root run spec.
        The lock spans construction, defensive bundle materialization, and
        ``prepare_run`` so concurrent for-each children cannot duplicate any
        of those run-scoped side effects.
        """
        if self.sealed:
            raise ExecutionError("Managed root admission is sealed.")
        generation = self._lease_generation
        generation.require_open()
        names = set(names)
        missing = names.difference(self.backends)
        upgrade_local = (
            self._local_consumer
            and self._root_run_spec is not None
            and self._root_run_spec.workspace_persistence is not None
            and ("local" not in self.leases or self.leases["local"].location is None)
        )
        if not missing and not upgrade_local and not generation.lock.locked():
            return

        async with generation.lock:
            generation.require_open()
            for name in sorted(missing):
                if name in self.backends:
                    continue
                factory = BACKEND_FACTORIES.get(name)
                if factory is None:
                    raise ConfigurationError(
                        f"Execution backend '{name}' is unknown in this build of Conductor.",
                        suggestion=(
                            "Install or register a backend factory for this execution profile."
                        ),
                    )

                backend = factory()
                if name == "aca":
                    from conductor.engine.aca_execution import AcaRunnerBackend

                    profiles = {
                        profile_name: profile.aca
                        for profile_name, profile in sorted(
                            self.environment.document.profiles.items()
                        )
                        if profile.backend == "aca" and profile.aca is not None
                    }
                    if isinstance(backend, AcaRunnerBackend):
                        self._aca_profiles.update(backend.bind_profiles(profiles))
                    else:
                        self._aca_profiles.update(dict.fromkeys(profiles, backend))
                run_spec = self._root_run_spec
                if run_spec is not None and name != "local":
                    if run_spec.bundle is None and requires_remote_bundle(name, backend):
                        if self.oci_root is not None:
                            raise ConfigurationError("OCI run is missing its verified bundle.")
                        with self.bundle_topology() as topology:
                            bundle = await materialize_run_bundle(
                                self._root_workflow_path,
                                self.environment,
                                on_topology=topology,
                                _preflight=self._preflights[0] if self._preflights else None,
                            )
                        run_spec = replace(run_spec, bundle=bundle)
                        self._root_run_spec = run_spec
                    backend_spec = replace(
                        run_spec,
                        workspace_persistence=(
                            run_spec.workspace_persistence
                            if backend.capabilities().retained_workspace
                            else None
                        ),
                    )
                    identity = (self._resume_identities or {}).get(name)
                    if identity is None:
                        if self._resume_identities is not None and name in self._executed_backends:
                            raise ConfigurationError(
                                f"Checkpoint is missing the required identity for {name!r}."
                            )
                        if self._resume_identities is not None and not self._claim_active:
                            raise ConfigurationError(
                                f"Cannot prepare late backend {name!r} without a workspace claim."
                            )
                    self.leases[name] = await self._issue_lease(name, backend, backend_spec)
                    if backend_spec.workspace_persistence is not None:
                        self.retained_participants.add(name)
                self.backends[name] = backend
            if upgrade_local and (
                "local" not in self.leases or self.leases["local"].location is None
            ):
                if not self._claim_active:
                    raise ConfigurationError("Cannot prepare managed local without a root claim.")
                run_spec = self._root_run_spec
                assert run_spec is not None
                if "local" in self._executed_backends and (
                    self._resume_identities is not None and "local" not in self._resume_identities
                ):
                    raise ConfigurationError("Checkpoint is missing the required local identity.")
                if run_spec.bundle is None:
                    if self.oci_root is not None:
                        raise ConfigurationError("OCI run is missing its verified bundle.")
                    with self.bundle_topology() as topology:
                        bundle = await materialize_run_bundle(
                            self._root_workflow_path,
                            self.environment,
                            on_topology=topology,
                            _preflight=self._preflights[0] if self._preflights else None,
                        )
                    run_spec = replace(run_spec, bundle=bundle)
                    self._root_run_spec = run_spec
                backend = self.backends["local"]
                old = self.leases.pop("local", None)
                if old is not None:
                    await backend.finalize_run(old, "succeeded")
                spec = self._backend_run_spec("local", run_spec)
                identity = (self._resume_identities or {}).get("local")
                self.leases["local"] = (
                    await backend.attach_run(
                        spec,
                        identity,
                        expect_staged=(self._expect_staged or {}).get("local", False),
                    )
                    if identity is not None
                    else await backend.prepare_run(spec)
                )
                self.retained_participants.add("local")
                if isinstance(backend, LocalRunnerBackend):
                    self._managed_binding = backend.local_workspace_binding(self.leases["local"])
                    if self._managed_binding is not None:
                        controller = self._managed_binding.runtime_context.process_scopes
                        if isinstance(controller, LocalProcessScopeController):
                            controller.scrub = self.redactor.scrub
                        backend.mark_workspace_in_use(self.leases["local"])

    async def _issue_lease(
        self, name: str, backend: RunnerBackend, spec: RunSpec
    ) -> WorkspaceLease:
        """Fence both eager and child acquisition across prepare and attach."""
        generation = self._lease_generation
        generation.require_open()
        identity = (self._resume_identities or {}).get(name)
        expect_staged = (self._expect_staged or {}).get(name, False)
        if isinstance(backend, _TwoPhase):
            spec = generation.remote_spec(spec, rooted=self.root_task is not None)
            gate = WorkspaceAdmission()
            if name == "kubernetes":
                options = self.environment.document.kubernetes
                if options is None:
                    raise ConfigurationError("Missing Kubernetes environment settings.")
                spec = replace(
                    spec,
                    kubernetes=KubernetesRunSpec(
                        context=options.context,
                        namespace=options.namespace,
                        runner_image=options.runner_image,
                        workspace_size=options.workspace.size,
                        storage_class=options.workspace.storage_class,
                        access_mode=options.workspace.access_mode,
                        run_as_user=options.run_as_user,
                        run_as_group=options.run_as_group,
                    ),
                )
                if spec.workspace_persistence is not None:
                    if self._resume_identities is not None and not generation.target_pinned:
                        raise ConfigurationError("Missing pinned Kubernetes target.")
                    if identity is None and name in self._executed_backends:
                        raise ConfigurationError("Checkpoint is missing the Kubernetes identity.")
                    gate = generation.kubernetes_gate(options)
            generation.admissions.append(gate)
            generation.issuing = gate
            try:
                lease = (
                    await backend.prepare_run(spec, _admission=gate)
                    if identity is None
                    else await backend.attach_run(
                        spec, identity, expect_staged=expect_staged, _admission=gate
                    )
                )
            finally:
                generation.issuing = None
            if generation.closed and (forget := _retirement(backend, lease, gate)):
                forget()
        elif identity is None:
            lease = await backend.prepare_run(spec)
        else:
            lease = await backend.attach_run(spec, identity, expect_staged=expect_staged)
        generation.require_open()
        return lease

    def _backend_run_spec(self, name: str, run: RunSpec) -> RunSpec:
        managed_local = name == "local" and self._local_consumer
        retained = self.backends[name].capabilities().retained_workspace and (
            name != "local" or managed_local
        )
        root = None
        if managed_local and run.workspace_persistence is not None:
            import os

            home = Path(os.environ.get("CONDUCTOR_HOME", Path.home() / ".conductor"))
            root = str((home / "workspaces" / run.run_id / "local").absolute())
        return replace(
            run,
            workspace_persistence=run.workspace_persistence if retained else None,
            local_workspace_root=root,
        )

    async def prepare_leases(
        self,
        run_spec: RunSpec,
        *,
        workflow_path: Path | None = None,
        resume_identities: Mapping[str, WorkspaceIdentity] | None = None,
        expect_staged: Mapping[str, bool] | None = None,
        claim_active: bool = False,
    ) -> None:
        """Prepare or attach one lease per distinct backend, idempotently."""
        generation = self._lease_generation
        generation.require_open()
        async with generation.lock:
            generation.require_open()
            unknown = set(resume_identities or {}).difference(self.backends | BACKEND_FACTORIES)
            if unknown:
                raise ConfigurationError(
                    f"Workspace identities refer to unknown backends: {', '.join(sorted(unknown))}."
                )
            self._resume_identities = resume_identities
            self._expect_staged = expect_staged
            self._claim_active = claim_active
            self._root_run_spec = run_spec
            self._root_workflow_path = workflow_path
            await self._prepare_registered(run_spec)

    async def _prepare_registered(self, run_spec: RunSpec) -> None:
        """Issue the root's registered backends under the same lock as late children."""
        if run_spec.local_workspace_root is not None:
            self._local_consumer = True
        leases_by_backend: dict[int, WorkspaceLease] = {
            id(self.backends[name]): lease for name, lease in self.leases.items()
        }
        for name, backend in self.backends.items():
            backend_spec = self._backend_run_spec(name, run_spec)
            if backend_spec.local_workspace_root is not None and not self._claim_active:
                raise ConfigurationError("Cannot prepare managed local without a root claim.")
            lease = leases_by_backend.get(id(backend))
            if lease is None:
                lease = await self._issue_lease(name, backend, backend_spec)
                leases_by_backend[id(backend)] = lease
            self.leases[name] = lease
            if backend_spec.workspace_persistence is not None:
                self.retained_participants.add(name)
            if (
                name == "local"
                and isinstance(backend, LocalRunnerBackend)
                and backend_spec.local_workspace_root is not None
            ):
                binding = backend.local_workspace_binding(lease)
                if (
                    binding is None
                    or binding.run_id != run_spec.run_id
                    or binding.workspace_root != backend_spec.local_workspace_root
                    or binding.bundle != run_spec.bundle
                ):
                    raise ConfigurationError(
                        "Prepared local lease does not belong to this root run."
                    )
                self._managed_binding = binding
                if self._managed_binding is not None:
                    controller = self._managed_binding.runtime_context.process_scopes
                    if isinstance(controller, LocalProcessScopeController):
                        controller.scrub = self.redactor.scrub
                    # The whole root is active even before a reachable local step.
                    # A later uncertain-marker write failure must leave active, not idle.
                    backend.mark_workspace_in_use(lease)

    def lease_for_backend(self, name: str) -> WorkspaceLease | None:
        """Return the prepared lease for ``name``, if one exists."""
        return self.leases.get(name)

    def record_backend_execution(self, name: str, *, step: str | None = None) -> None:
        """Remember a backend that executed a step in this run."""
        self._executed_backends.add(name)
        if step is None:
            return
        self._file_consumers.setdefault(name, set()).add(step)
        realms = [
            realm for realm in ("local", "docker", "kubernetes") if realm in self._file_consumers
        ]
        if (
            self._root_run_spec is not None
            and (self._root_run_spec.workspace_persistence is not None or "kubernetes" in realms)
            and len(realms) > 1
            and not self._warned_realms.issuperset(realms)
        ):
            self._warned_realms.update(realms)
            labels = "/".join(realm if realm == "local" else realm.title() for realm in realms)
            assignments = "; ".join(
                f"{realm}: {', '.join(sorted(self._file_consumers[realm]))}" for realm in realms
            )
            logger.warning(
                "%s",
                self.redactor.scrub(
                    f"Workflow uses independent {labels} file workspaces ({assignments}). "
                    "There is no filesystem synchronization between realms; "
                    "context JSON outputs are shared unchanged."
                ),
            )

    def executed_backends(self) -> frozenset[str]:
        """Return the accumulated executed backend names."""
        return frozenset(self._executed_backends)

    def restore_executed_backends(self, names: Iterable[str]) -> None:
        """Merge checkpoint history without erasing work in this process."""
        self._executed_backends.update(names)

    def workspace_identities(self) -> dict[str, WorkspaceIdentity]:
        """Describe leases belonging to backends that support retention."""
        if self.sealed:
            return dict(self._terminal_identities)
        return {
            name: WorkspaceIdentity(
                backend=lease.backend,
                lease_id=lease.lease_id,
                incarnation=lease.incarnation,
                location=lease.location,
            )
            for name, lease in self.leases.items()
            if name in self.retained_participants
            and (name != "local" or self._managed_binding is not None)
        }

    async def finalize_leases(self, outcome: RunOutcome, *, retain: bool = False) -> None:
        """Best-effort finalize every prepared lease without masking outcomes.

        Leases are detached before cleanup starts, preventing a repeated run
        from reusing or double-finalizing a handle. Cleanup is shielded from a
        racing cancellation; cancellation is re-raised only after every
        backend has had its chance to finalize.
        """
        if self.coordinated:
            self.begin_teardown(outcome, retain=retain)
            assert self._cleanup_task is not None
            cancelled_error: asyncio.CancelledError | None = None
            while not self._cleanup_task.done():
                try:
                    await asyncio.shield(self._cleanup_task)
                except asyncio.CancelledError as error:
                    cancelled_error = cancelled_error or error
            self._cleanup_task.result()
            if not self.managed and self.root_task is None and self._owns_secrets:
                self.reset_secrets()
            if cancelled_error is not None:
                raise cancelled_error
            return
        if self._lease_generation.closed:
            # A repeated request must not revoke an in-progress sequential finalizer.
            return
        self._lease_generation.closed = True
        leases = self.leases
        self.leases = {}
        cancelled_error = None
        unique: dict[int, tuple[str, RunnerBackend, WorkspaceLease]] = {}
        for name, lease in leases.items():
            backend = self.backends[name]
            unique.setdefault(id(backend), (name, backend, lease))
        if self._lease_generation.issuing is not None:
            self._lease_generation.issuing.revoke()
        # Enter independent remote finalizers before an earlier backend can block us.
        started = {
            key: asyncio.create_task(backend.finalize_run(lease, outcome, retain=retain))
            for key, (_, backend, lease) in unique.items()
            if isinstance(backend, _TwoPhase)
        }
        for key, (name, backend, lease) in unique.items():
            finalize_task = started.get(key)
            if finalize_task is None:
                finalize_task = asyncio.ensure_future(
                    backend.finalize_run(lease, outcome, retain=retain)
                )
            while True:
                try:
                    await asyncio.shield(finalize_task)
                    break
                except asyncio.CancelledError as error:
                    cancelled_error = cancelled_error or error
                    if finalize_task.done():
                        if finalize_task.cancelled():
                            break
                        # Observe a racing completion (including failure) on the next pass.
                        continue
                except Exception:
                    logger.warning(
                        "Execution backend '%s' finalize_run failed (outcome=%s); "
                        "the run outcome is unaffected.",
                        name,
                        outcome,
                        exc_info=True,
                    )
                    break

        self._seal_remote()
        if self._owns_secrets:
            self.reset_secrets()
        if cancelled_error is not None:
            raise cancelled_error


class ExecutionResolver:
    """Per-engine execution-resolution view over a run-shared session."""

    def __init__(
        self,
        config: WorkflowConfig,
        session: ExecutionResolverSession,
        *,
        workflow_path: Path | None,
        publish_manifest: bool,
        root_provider_settings: ProviderSettings | None = None,
        oci_files: OciWorkflowFiles | None = None,
    ) -> None:
        """Compile this engine's step map immediately from its own config."""
        self._session = session
        self._config = config
        self._workflow_path = workflow_path
        self._oci_files = oci_files
        self.publish_manifest = publish_manifest
        if session.root_provider_settings is None:
            session.root_provider_settings = (
                root_provider_settings or config.workflow.runtime.provider
            )
        self._manifest = compile_run_manifest(
            config,
            workflow_path=workflow_path,
            environment=session.environment,
            _preflight=session.preflight_for(config, workflow_path) if oci_files is None else None,
            root_provider_settings=session.root_provider_settings,
            oci_files=oci_files,
        )
        self._secret_uses = index_config(config, session.secret_cache)

    @property
    def manifest(self) -> ResolvedRunManifest:
        """Return this engine view's compiled execution manifest."""
        return self._manifest

    def backend_for_step(
        self,
        name: str,
        *,
        for_each_group: str | None = None,
    ) -> RunnerBackend:
        """Return the backend resolved for a top-level or inline step."""
        key = executable_step_identity(name, for_each_group=for_each_group)
        backend_name = self._manifest.profiles[key].backend
        if backend_name == "aca":
            profile = self._manifest.profiles[key].profile
            return self._session._aca_profiles[profile]
        return self._session.backends[backend_name]

    def refresh_secret_uses(self) -> None:
        """Re-resolve this view's secret uses for a new run generation."""
        self._secret_uses = index_config(self._config, self._session.secret_cache)

    def refresh_manifest(self) -> None:
        """Recollect and compile fresh sources after the session begins a new generation."""
        self._manifest = compile_run_manifest(
            self._config,
            workflow_path=self._workflow_path,
            environment=self._session.environment,
            _preflight=self._session.preflight_for(self._config, self._workflow_path)
            if self._oci_files is None
            else None,
            root_provider_settings=self._session.root_provider_settings,
            oci_files=self._oci_files,
        )

    def inherit_env_for_step(
        self,
        name: str,
        *,
        for_each_group: str | None = None,
    ) -> bool:
        """Return the compiled control-environment inheritance policy."""
        key = executable_step_identity(name, for_each_group=for_each_group)
        return self._manifest.profiles[key].inherit_control_environment

    def execution_spec_for_step(
        self,
        name: str,
        *,
        for_each_group: str | None = None,
    ) -> ResolvedExecutionSpec | None:
        """Return the compiled container execution payload for one step.

        ``None`` means the step runs on its backend's default execution (the
        local path). The manifest guarantees backend/payload consistency: a
        payload is only present when the step's profile resolved to a
        container backend at compile time.
        """
        key = executable_step_identity(name, for_each_group=for_each_group)
        execution = self._manifest.profiles[key].execution
        if execution is None:
            return None
        return _spec_to_contract(execution)

    def kubernetes_spec_for_step(
        self,
        name: str,
        *,
        for_each_group: str | None = None,
    ) -> KubernetesStepSpec | None:
        """Return the exact script payload without interpreting it as Docker execution."""
        key = executable_step_identity(name, for_each_group=for_each_group)
        return self._manifest.profiles[key].kubernetes

    def secret_env_for_step(
        self,
        name: str,
        *,
        for_each_group: str | None = None,
    ) -> dict[str, str]:
        """Return this view's environment deliveries for one step."""
        key = executable_step_identity(name, for_each_group=for_each_group)
        return self._secret_uses.secret_env_for_step(key)

    def deliveries_for_server(self, name: str) -> tuple[IndexedSecretUse, ...]:
        """Return this view's secret deliveries for one MCP server."""
        return self._secret_uses.deliveries_for_server(name)

    @property
    def secret_uses(self) -> SecretUseIndex:
        """This view's per-config secret-use index.

        Exposed so MCP configuration resolution (``type: mcp`` steps connect
        in the engine, not the CLI) can deliver this config's declared secret
        values, exactly as ``_build_mcp_servers`` does for the provider
        connection path. Values are read through the cache at delivery time;
        the index itself never holds plaintext.
        """
        return self._secret_uses
