"""Docker CLI implementation of the runner backend contract.

The backend requires Docker Engine 20.10 or newer (API 1.41).  It deliberately
uses the Docker CLI rather than an SDK so the operator's active context,
credential helpers, and remote ``DOCKER_HOST`` continue to work.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import json
import logging
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path, PurePath
from typing import Final, cast
from uuid import uuid4
from weakref import WeakKeyDictionary

from conductor.exceptions import ConfigurationError, suppress_failure_routing
from conductor.execution.agent_wire import (
    RUNNER_CONTINUATION_FEATURE,
    RUNNER_ROUTING_FEATURE,
    RUNNER_TRACE_CONTEXT_FEATURE,
)
from conductor.execution.backend import AgentValidationCycle
from conductor.execution.docker_agent import InterruptOutcome, stream_agent
from conductor.execution.docker_mcp import verify_container
from conductor.execution.docker_paths import (
    DockerAgentPathMapping,
    MappedDockerWorkingDir,
    map_agent_paths,
)
from conductor.execution.errors import (
    ContinuationUnavailable,
    ExecutionSpecError,
    WorkspaceAttachError,
)
from conductor.execution.types import (
    AgentEventSink,
    AgentResult,
    AgentSpec,
    BundleRef,
    CommandResult,
    CommandSpec,
    McpServerSpec,
    McpStdioTarget,
    ResolvedExecutionSpec,
    RunnerCapabilities,
    RunOutcome,
    RunSpec,
    StartError,
    WorkspaceIdentity,
    WorkspaceLease,
)

logger = logging.getLogger(__name__)

_AUXILIARY_TIMEOUT_SECONDS = 300.0
_BOUNDED_OUTPUT_CHARS = 2_000
_CLI_TIMEOUT_RC = -124
_WINDOWS_SHARING_RETRIES = 6
_WINDOWS_SHARING_DELAY_SECONDS = 0.05
_WINDOWS_TREE_KILL_TIMEOUT_SECONDS = 5.0
_WINDOWS_SHARING_ERRORS = {errno.EACCES, errno.EPERM}
_CONTAINER_NAME = re.compile(r"\A/?conductor-[A-Za-z0-9_-]+\Z")
# The env-file line format is KEY=VALUE split on the first "="; a line whose
# name starts with '#' is treated as a comment by Docker's parser and silently
# dropped. The only names and values the format cannot represent are therefore
# an empty name, a name containing "=", a line break, or NUL, or starting with
# '#', and a value containing a line break or NUL. Windows hosts set variables
# such as "CommonProgramFiles(x86)" whose names are not shell identifiers but
# are perfectly representable (and valid in a Linux container env), so
# validating shell-identifier shape here would reject the inherited host
# snapshot on every Windows run.
_ENV_NAME_FORBIDDEN = re.compile(r"[=\n\r\0]")
_RUNNER_ENDPOINTS = frozenset({"OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"})
_RUNNER_PROTOCOLS = frozenset({"OTEL_EXPORTER_OTLP_PROTOCOL", "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL"})
_RUNNER_OTEL_TRANSPORT = _RUNNER_ENDPOINTS | _RUNNER_PROTOCOLS
_RUNNER_OTEL_ALLOWED = _RUNNER_OTEL_TRANSPORT | {"OTEL_SERVICE_NAME", "OTEL_SDK_DISABLED"}
_RUNNER_OTEL_CLEAR = _RUNNER_OTEL_TRANSPORT | {
    "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
    "OTEL_RESOURCE_ATTRIBUTES",
    "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT",
    "OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT",
}
_RUNNER_BIND_ENV = {"ACA_RUNNER_HOST": "127.0.0.1", "ACA_RUNNER_PORT": "8080"}
_WINDOWS_PATH = re.compile(r"\A([A-Za-z]:|\\\\)")

# Keep shell-sensitive source out of argv for Windows .cmd wrappers. Only this
# static program is executed; the remaining stdin is JSON data.
_WORKING_DIR_BOOTSTRAP: Final = "import sys;exec(bytes.fromhex(sys.stdin.readline()))"
_PROBE_ERRNO_NAME = re.compile(r"E[A-Z0-9_]{1,31}")
_WORKING_DIR_PROBE: Final = """\
import errno
import json
import os
import stat
import sys

def in_workspace(path):
    return path == "/workspace" or path.startswith("/workspace/")

def select(candidates):
    for index, candidate in enumerate(candidates):
        try:
            target = os.path.realpath(candidate, strict=True)
            if not in_workspace(target) or not stat.S_ISDIR(os.stat(target).st_mode):
                continue
            os.chdir(candidate)
            if in_workspace(os.getcwd()):
                return {"status": "selected", "index": index}
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTDIR):
                return {
                    "status": "filesystem_error",
                    "index": index,
                    "errno": exc.errno,
                    "errno_name": errno.errorcode.get(exc.errno),
                }
    return {"status": "no_candidate"}

print(json.dumps(select(json.load(sys.stdin))))
"""

# Spike finding (see docs/design/docker-backend.md, "Spike Findings and
# Ownership Mechanism"): candidate 1 (plain cp) left uid 65532 unable to
# write; candidate 2 (docker cp -a) succeeded.
_STAGING_COPY_MODE = "archive-to-container-user"
"""Use ``docker cp -a`` with the scratch container's resolved ``--user``.

An ordered real-daemon spike proved this is the first candidate that lets
uid 65532 write the staged volume (the findings are summarized in
docs/design/docker-backend.md).
"""


@dataclass(slots=True)
class _DockerAdmission:
    """Single-loop handoff barrier shared with the root before lease acquisition."""

    revoked: bool = False
    deadline: float | None = None
    writes: int = 0
    lost: bool = False
    _callbacks: list[Callable[[], None]] = field(default_factory=list)

    @property
    def open(self) -> bool:
        return not self.revoked and (
            self.deadline is None or asyncio.get_running_loop().time() < self.deadline
        )

    @property
    def safe(self) -> bool:
        return not self.writes and not self.lost

    def revoke(self) -> None:
        self.revoked = True

    def when_safe(self, callback: Callable[[], None]) -> None:
        """Call synchronously when no sent write can outlive the handoff."""
        if self.safe:
            callback()
        elif not self.lost:
            self._callbacks.append(callback)

    def finish(self, confirmed: bool) -> None:
        self.writes -= 1
        if not confirmed:
            self.lost = True
            self._callbacks.clear()
        if self.safe:
            callbacks, self._callbacks = self._callbacks, []
            for callback in callbacks:
                callback()


@dataclass(eq=False)
class _LeaseState:
    """Mutable state of one issuance, even when a resume repeats the same identity."""

    lease: WorkspaceLease
    run: RunSpec
    admission: _DockerAdmission
    stopping: asyncio.Task[None] | None = None
    retain: bool = False
    staging: asyncio.Task[None] | None = None
    attempt: int = 0
    runner_cleanup: set[asyncio.Task[None]] = field(default_factory=set)
    finalization: asyncio.Task[None] | None = None
    attached: bool = False
    staged: bool = False
    expect_staged: bool = False
    confirmed_ids: dict[str, str] = field(default_factory=dict)
    warned_missing_trace_context: bool = False

    def record_container(self, name: str, output: str) -> str:
        """Keep the create receipt through the final sweep, even after direct removal."""
        identifier = output.strip()
        if not re.fullmatch(r"[0-9a-f]{64}", identifier):
            raise ExecutionSpecError("Docker create did not confirm a container ID")
        self.confirmed_ids[name] = identifier
        return identifier


@dataclass(frozen=True)
class _RunnerState:
    identifier: str
    features: frozenset[str]


type _RunnerKey = tuple[_LeaseState, str, str]


@dataclass
class _DockerValidationCycle:
    backend: DockerRunnerBackend
    primary: bool = True
    active: bool = False
    closed: bool = False
    reservation: tuple[_RunnerKey, asyncio.Task[_RunnerState]] | None = None
    handle: str | None = field(default=None, repr=False)

    @property
    def can_continue(self) -> bool:
        return self.handle is not None

    async def run_agent(
        self,
        spec: AgentSpec,
        lease: WorkspaceLease | None,
        *,
        on_event: AgentEventSink | None = None,
        interrupt_signal: asyncio.Event | None = None,
        on_dispatch: Callable[[], None] | None = None,
    ) -> AgentResult:
        if self.active or self.closed:
            raise ConfigurationError("Docker validation cycle is busy or closed")
        self.active = True
        try:
            return await self.backend.run_agent(
                spec,
                lease,
                on_event=on_event,
                interrupt_signal=interrupt_signal,
                on_dispatch=on_dispatch,
                _cycle=self,
            )
        finally:
            self.active = False
            if self.closed:
                await self.backend._release_validation_cycle(self)


class _DockerFailure(RuntimeError):
    pass


def _bounded(value: str) -> str:
    if len(value) <= _BOUNDED_OUTPUT_CHARS:
        return value
    return value[-_BOUNDED_OUTPUT_CHARS:]


def _cleanup_failure(operation: str, failure: int | Exception) -> str:
    """Keep Docker stderr and exception messages out of shared cleanup logs."""
    if isinstance(failure, Exception):
        return f"{operation}: {type(failure).__name__}"
    if failure == _CLI_TIMEOUT_RC:
        return f"{operation}: timed out"
    return f"{operation}: exit {failure}"


def _missing_container(rc: int, stderr: str, identifier: str) -> bool:
    missing = re.fullmatch(
        r"(?:error response from daemon: |error: )?no such (?:container|object): "
        + re.escape(identifier),
        stderr.strip(),
        re.IGNORECASE,
    )
    return rc > 0 and missing is not None


def _runner_rebuild_error(image: str, detail: str) -> ConfigurationError:
    return ConfigurationError(
        f"Docker runner image {image!r} {detail}. Protocol 2 is required. "
        "Rebuild the runner image from this Conductor version."
    )


def _decode(value: bytes) -> str:
    return value.decode("utf-8", errors="replace")


async def _kill_and_reap(
    process: asyncio.subprocess.Process,
    communicate_task: asyncio.Task[tuple[bytes, bytes]],
) -> bool:
    """Kill a Docker CLI process and drain/reap it despite racing cancellation."""
    if sys.platform == "win32":
        # A wrapper-shim CLI (e.g. docker.cmd run through cmd.exe) puts the
        # real workload in a grandchild whose inherited pipe handles stay open
        # after the direct child dies, wedging the drain below until that
        # grandchild exits on its own. Best-effort tree kill first, bounded so
        # the event loop is never blocked unboundedly; any failure falls
        # through to the plain kill of the direct child.
        with contextlib.suppress(Exception):
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=_WINDOWS_TREE_KILL_TIMEOUT_SECONDS,
                check=False,
            )
    with contextlib.suppress(ProcessLookupError):
        process.kill()
    absorbed_cancel = False
    while not communicate_task.done():
        try:
            await asyncio.shield(communicate_task)
        except asyncio.CancelledError:
            absorbed_cancel = True
        except Exception:
            break
    if communicate_task.done() and not communicate_task.cancelled():
        communicate_task.exception()
    wait_task = asyncio.ensure_future(process.wait())
    while not wait_task.done():
        try:
            await asyncio.shield(wait_task)
        except asyncio.CancelledError:
            absorbed_cancel = True
        except Exception:
            break
    if wait_task.done() and not wait_task.cancelled():
        wait_task.exception()
    return absorbed_cancel


async def _await_task_cleanup(task: asyncio.Task[object]) -> bool:
    absorbed_cancel = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            absorbed_cancel = True
        except Exception:
            break
    if task.done() and not task.cancelled():
        task.exception()
    return absorbed_cancel


def _task_succeeded(task: asyncio.Task[object]) -> bool:
    """Whether a cleanup task finished without cancellation or an exception."""
    return task.done() and not task.cancelled() and task.exception() is None


def _remove_tree_with_retry(path: Path) -> None:
    for attempt in range(_WINDOWS_SHARING_RETRIES):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            sharing_violation = sys.platform == "win32" and exc.errno in _WINDOWS_SHARING_ERRORS
            if not sharing_violation or attempt == _WINDOWS_SHARING_RETRIES - 1:
                raise
            time.sleep(_WINDOWS_SHARING_DELAY_SECONDS * (attempt + 1))


def _unlink_with_retry(path: Path) -> None:
    # Windows may keep a short-lived handle on the env file after the Docker
    # CLI exits (wrapper shims, indexers), so deletion follows the same
    # bounded sharing-violation retry as the staging tree removal.
    for attempt in range(_WINDOWS_SHARING_RETRIES):
        try:
            os.unlink(path)
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            sharing_violation = sys.platform == "win32" and exc.errno in _WINDOWS_SHARING_ERRORS
            if not sharing_violation or attempt == _WINDOWS_SHARING_RETRIES - 1:
                raise
            time.sleep(_WINDOWS_SHARING_DELAY_SECONDS * (attempt + 1))


def _resolve_symlink_within_root(source: Path, root: Path, target: str) -> str | None:
    """Resolve a link target lexically, returning None when it escapes root."""
    if os.path.isabs(target):
        return None
    resolved = os.path.abspath(os.path.normpath(source.parent / target))
    root_path = os.path.abspath(root)
    try:
        if os.path.commonpath((resolved, root_path)) != root_path:
            return None
    except ValueError:
        return None
    return resolved


def _copy_tree_preserving_symlinks(
    source: Path,
    destination: Path,
    *,
    allowed_root: Path | None = None,
) -> None:
    """Materialize a tree with hardlinks while preserving safe symlinks."""
    root = source if allowed_root is None else allowed_root
    destination.mkdir(parents=True, exist_ok=True)
    for entry in os.scandir(source):
        src = Path(entry.path)
        dst = destination / entry.name
        if entry.is_symlink():
            target = os.readlink(src)
            resolved = _resolve_symlink_within_root(src, root, target)
            if resolved is None:
                raise ExecutionSpecError(
                    f"staging symlink escapes its declared root: {src} -> {target!r}"
                )
            # The directory bit is read from the lexically resolved target,
            # never by following the link object: a Linux-authored
            # forward-slash target must be staged verbatim even on hosts that
            # cannot traverse such a link (Windows stat-through fails with
            # WinError 123). A target that cannot be stat'ed (dangling or
            # otherwise unreadable) is treated as a non-directory; for a
            # dangling target that matches the previous follow-the-link
            # behavior.
            os.symlink(target, dst, target_is_directory=os.path.isdir(resolved))
        elif entry.is_dir(follow_symlinks=False):
            _copy_tree_preserving_symlinks(src, dst, allowed_root=root)
        elif entry.is_file(follow_symlinks=False):
            try:
                os.link(src, dst)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                shutil.copy2(src, dst)


def _map_working_dir(value: str | None, root: str = "main") -> MappedDockerWorkingDir:
    if value is None:
        return MappedDockerWorkingDir("/workspace")
    # A mapped POSIX path may end in significant whitespace after normalization.
    path = value if isinstance(value, MappedDockerWorkingDir) else value.strip()
    if not path:
        raise ExecutionSpecError(f"working_dir must not be empty after stripping: {value!r}")
    if "\\" in path:
        raise ExecutionSpecError(
            f"working_dir must use POSIX separators, not backslashes: {value!r}"
        )
    if _WINDOWS_PATH.match(path):
        raise ExecutionSpecError(f"working_dir must not be a Windows drive or UNC path: {value!r}")
    if posixpath.isabs(path):
        return path if isinstance(path, MappedDockerWorkingDir) else MappedDockerWorkingDir(path)
    base = posixpath.normpath(posixpath.join("/workspace", root))
    mapped = posixpath.normpath(posixpath.join(base, path))
    if not mapped.startswith(f"{base}/") and mapped != base:
        raise ExecutionSpecError(f"working_dir must not escape {base} with '..': {value!r}")
    return MappedDockerWorkingDir(mapped)


def validate_runner_environment(names: Iterable[str]) -> None:
    """Reject explicit environment settings that the runner does not support."""
    for name in names:
        if name.startswith("OTEL_") and name not in _RUNNER_OTEL_ALLOWED:
            raise ConfigurationError("docker.env contains an unsupported runner OTEL variable")
        if name in _RUNNER_BIND_ENV or name in {
            "ACA_RUNNER_AUTH_TOKEN",
            "ACA_RUNNER_ALLOWED_BASE_URLS",
        }:
            raise ConfigurationError("docker.env collides with reserved runner settings")


def _container_options(execution: ResolvedExecutionSpec) -> list[str]:
    """Build the shared creation flags for script and agent containers."""
    argv: list[str] = []
    if execution.init:
        argv.append("--init")
    if execution.read_only:
        argv.append("--read-only")
    if execution.cap_drop_all:
        argv.append("--cap-drop=ALL")
    if execution.no_new_privileges:
        argv.append("--security-opt=no-new-privileges")
    if execution.tmpfs is True:
        argv.extend(("--tmpfs", "/tmp"))
    elif isinstance(execution.tmpfs, str):
        argv.extend(("--tmpfs", f"/tmp:size={execution.tmpfs}"))
    for flag, value in (
        ("--network", execution.network),
        ("--platform", execution.platform),
        ("--user", execution.user),
        ("--cpus", str(execution.cpu) if execution.cpu is not None else None),
        ("--memory", execution.memory),
        ("--pids-limit", str(execution.pids) if execution.pids is not None else None),
    ):
        if value is not None:
            argv.extend((flag, value))
    for host, address in sorted(execution.extra_hosts):
        argv.extend(("--add-host", f"{host}:{address}"))
    return argv


class DockerRunnerBackend:
    """Run commands in short-lived containers over a run-scoped named volume."""

    def __init__(self, docker_binary: str = "docker") -> None:
        """Capture configuration without contacting the filesystem or daemon."""
        self._docker_binary = docker_binary
        self._cli_env = dict(os.environ)
        self._lease_states: dict[str, _LeaseState] = {}
        self._runners: dict[_RunnerKey, list[asyncio.Task[_RunnerState]]] = {}
        self._busy_runners: set[asyncio.Task[_RunnerState]] = set()
        self._runner_retirements: WeakKeyDictionary[
            asyncio.Task[_RunnerState], asyncio.Task[None]
        ] = WeakKeyDictionary()
        self._warned_missing_interrupt: set[str] = set()

    def capabilities(self) -> RunnerCapabilities:
        """Advertise interrupt only after every active runner confirmed the feature."""
        interrupt = bool(self._runners) and all(
            task.done()
            and not task.cancelled()
            and task.exception() is None
            and "interrupt" in task.result().features
            for tasks in self._runners.values()
            for task in tasks
        )
        return RunnerCapabilities(
            batch=True,
            sessions=False,
            shared_workspace=True,
            snapshots=False,
            agent=True,
            interrupt=interrupt,
            retained_workspace=True,
            mcp_stdio=True,
        )

    async def open_mcp_stdio(
        self, spec: McpServerSpec, lease: WorkspaceLease | None
    ) -> McpStdioTarget:
        """Create a workspace consumer; the SDK only attaches to its immutable ID."""
        if lease is None or lease.backend != "docker":
            raise ExecutionSpecError("Docker MCP requires a Docker workspace lease")
        state = self._active_state(lease)
        if state.run.bundle is None:
            raise ExecutionSpecError("Docker MCP requires a prepared bundle lease")
        execution = spec.execution
        if execution is None or not execution.image:
            raise ExecutionSpecError("Docker MCP requires an execution specification")
        if not spec.argv or not spec.argv[0] or any("\0" in arg for arg in spec.argv):
            raise ExecutionSpecError("Docker MCP requires a valid server argv")
        binary = self._resolved_binary()
        if binary is None:
            raise ExecutionSpecError("Docker MCP CLI is unavailable")
        await self._verify_attached_volume(lease)
        await self._ensure_staged(lease, execution, None)
        await self._ensure_image(execution, None)
        attempt = self._next_attempt(lease)
        command = CommandSpec(
            spec.argv[0], spec.argv[1:], working_dir=spec.working_dir, stdin=b"", name=spec.server
        )
        name = self._exec_container_name(command, lease, attempt)
        with self._container_env_file(
            self._create_environment(spec, self._cli_env, execution), strict=True
        ) as path:
            argv = self._create_argv(command, lease, execution, name, attempt, path)
            rc, output, _stderr = await self._write_workspace(state, argv)
            if rc:
                raise ExecutionSpecError("Docker MCP create did not confirm a container ID")
            # Keep the create receipt even if unlinking the env-file or inspection fails.
            identifier = state.record_container(name, output)
        labels = self._labels(lease, "exec") | {
            "io.conductor.step": spec.server,
            "io.conductor.attempt": str(attempt),
        }
        closing: asyncio.Task[bool] | None = None

        async def close() -> None:
            nonlocal closing
            if closing is None:
                closing = asyncio.create_task(
                    self._cleanup_container(lease, identifier, kill=False)
                )
            try:
                removed = await asyncio.shield(closing)
            except asyncio.CancelledError:
                await _await_task_cleanup(cast(asyncio.Task[object], closing))
                raise
            if not removed:
                raise ExecutionSpecError("Docker MCP cleanup unconfirmed")

        # Before inspect succeeds, only the regular label/name/ID sweep may remove it.
        await verify_container(self._run_docker, identifier, name, labels)
        try:
            await self._verify_created_volume(lease)
        except BaseException:
            # The label-verified create ID remains visible to the sweep if removal fails.
            with contextlib.suppress(ExecutionSpecError):
                await close()
            raise
        attempted = False

        def mark_launch_attempted() -> None:
            nonlocal attempted
            self._active_state(lease)
            if attempted or closing is not None:
                raise ExecutionSpecError("Docker MCP launch attempt is already consumed")
            attempted = True

        async def validate_started() -> None:
            self._active_state(lease)
            if not attempted or closing is not None:
                raise ExecutionSpecError("Docker MCP launch is not active")
            await verify_container(self._run_docker, identifier, name, labels)
            await self._verify_created_volume(lease)

        return McpStdioTarget(
            binary,
            ("start", "--attach", "--interactive", identifier),
            dict(self._cli_env),
            name,
            close,
            mark_launch_attempted,
            validate_started,
        )

    @asynccontextmanager
    async def agent_validation_cycle(self) -> AsyncIterator[AgentValidationCycle]:
        """Release the reserved runner only after the validator cycle exits."""
        cycle = _DockerValidationCycle(self)
        try:
            yield cycle
        finally:
            cycle.closed = True
            # A managed execution session may still be draining a cancelled call.
            if not cycle.active:
                await self._release_validation_cycle(cycle)

    async def _release_validation_cycle(self, cycle: _DockerValidationCycle) -> None:
        reservation, handle = cycle.reservation, cycle.handle
        cycle.reservation = None
        cycle.handle = None
        if reservation is None:
            return
        key, task = reservation
        try:
            if handle is not None and task in self._runners.get(key, ()):
                runner = task.result()
                rc, _, _ = await self._run_docker(
                    (
                        "exec",
                        "-i",
                        runner.identifier,
                        "python",
                        "-m",
                        "conductor.runner.bridge",
                        "--release-continuation",
                    ),
                    stdin_bytes=json.dumps({"continuation_handle": handle}).encode(),
                    timeout=15,
                )
                if rc != 0:
                    logger.warning(
                        "Docker runner could not release validator continuation; "
                        "it will expire in the runner"
                    )
        except OSError:
            logger.warning(
                "Could not reach Docker to release validator continuation; "
                "it will expire in the runner"
            )
        finally:
            self._busy_runners.discard(task)

    async def run_agent(
        self,
        spec: AgentSpec,
        lease: WorkspaceLease | None,
        *,
        on_event: AgentEventSink | None = None,
        interrupt_signal: asyncio.Event | None = None,
        execute_local: Callable[[], Awaitable[AgentResult]] | None = None,
        on_dispatch: Callable[[], None] | None = None,
        _cycle: _DockerValidationCycle | None = None,
    ) -> AgentResult:
        """Reserve one runner per active call, reusing it only after the call ends."""
        if execute_local is not None:
            raise ConfigurationError("Docker agent execution does not accept a local closure")
        if lease is None or lease.backend != "docker" or spec.execution is None:
            raise ConfigurationError(
                "Docker agent execution requires a Docker lease and runner image"
            )
        key = self._runner_key(lease, spec.execution)
        if key[0].run.bundle is None:
            raise ConfigurationError("Docker agent realm requires a published run bundle")
        capture = _cycle is not None and _cycle.primary
        if _cycle is not None:
            _cycle.primary = False
        reservation = _cycle.reservation if _cycle is not None else None
        handle = None
        if spec.continue_conversation:
            if _cycle is None or _cycle.handle is None or reservation is None:
                raise ContinuationUnavailable(
                    "Docker validator continuation is no longer available"
                )
            handle = _cycle.handle
        if reservation is not None:
            reserved_key, task = reservation
            if reserved_key != key:
                raise ConfigurationError("Docker validation cycle changed its execution realm")
            if task not in self._runners.get(key, ()):
                self._busy_runners.discard(task)
                assert _cycle is not None
                _cycle.reservation = None
                _cycle.handle = None
                if spec.continue_conversation:
                    raise ContinuationUnavailable(
                        "The original Docker runner is no longer available"
                    )
                task = self._reserve_runner(lease, spec.execution)
        else:
            task = self._reserve_runner(lease, spec.execution)
        try:
            runner = await asyncio.shield(task)
            result = await self._execute_agent(
                spec,
                lease,
                runner,
                on_event,
                interrupt_signal,
                on_dispatch,
                retain_continuation=capture and RUNNER_CONTINUATION_FEATURE in runner.features,
                continuation_handle=handle,
            )
        except ContinuationUnavailable:
            raise
        except BaseException as primary:
            # Dropping the cycle's reservation and continuation handle only
            # expires an unused handle; the active invocation is joined by
            # retiring its runner below.
            if _cycle is not None:
                _cycle.reservation = None
                _cycle.handle = None
            cleanup = self._retire_runner(lease, key, task)
            absorbed_cancel = await _await_task_cleanup(cast(asyncio.Task[object], cleanup))
            if not _task_succeeded(cast(asyncio.Task[object], cleanup)):
                # The runner may still be executing: the failure stays primary
                # but must never become a routable workflow transition.
                suppress_failure_routing(primary)
            if absorbed_cancel:
                raise asyncio.CancelledError from None
            raise
        else:
            if (
                interrupt_signal is not None
                and interrupt_signal.is_set()
                and ("interrupt" not in runner.features)
            ):
                if _cycle is not None:
                    _cycle.reservation = None
                    _cycle.handle = None
                cleanup = self._retire_runner(lease, key, task)
                if await _await_task_cleanup(cast(asyncio.Task[object], cleanup)):
                    raise asyncio.CancelledError from None
            elif _cycle is not None:
                if capture and not result.partial:
                    _cycle.reservation = (key, task)
                    _cycle.handle = result.continuation_handle
                if handle is not None:
                    _cycle.handle = None
            return result
        finally:
            if _cycle is None or _cycle.reservation is None:
                self._busy_runners.discard(task)

    def _runner_key(self, lease: WorkspaceLease, execution: ResolvedExecutionSpec) -> _RunnerKey:
        try:
            state = self._active_state(lease)
        except ExecutionSpecError as exc:
            raise ConfigurationError("Docker lease is finalizing") from exc
        spec = asdict(execution)
        if not execution.env:
            spec.pop("env")
        if not execution.extra_hosts:
            spec.pop("extra_hosts")
        options = json.dumps(spec, sort_keys=True, separators=(",", ":"))
        return (
            state,
            execution.image,
            hashlib.sha256(options.encode()).hexdigest(),
        )

    def _reserve_runner(
        self, lease: WorkspaceLease, execution: ResolvedExecutionSpec
    ) -> asyncio.Task[_RunnerState]:
        key = self._runner_key(lease, execution)
        tasks = self._runners.setdefault(key, [])
        task = next((item for item in tasks if item not in self._busy_runners), None)
        if task is None:
            task = asyncio.create_task(self._start_runner(lease, execution))
            tasks.append(task)
        self._busy_runners.add(task)
        return task

    async def _start_runner(
        self, lease: WorkspaceLease, execution: ResolvedExecutionSpec
    ) -> _RunnerState:
        state = self._active_state(lease)
        explicit = dict(execution.env)
        validate_runner_environment(explicit)
        env = dict.fromkeys(sorted(_RUNNER_OTEL_CLEAR), "") | explicit
        if not any(explicit.get(name, "").strip() for name in _RUNNER_ENDPOINTS):
            env["OTEL_SDK_DISABLED"] = "true"
        else:
            env.setdefault("OTEL_SDK_DISABLED", "false")
        env.update(_RUNNER_BIND_ENV)
        env["COPILOT_OTEL_ENABLED"] = "false"
        await self._ensure_staged(lease, execution, None)
        await self._ensure_image(execution, None)
        name = f"conductor-{lease.lease_id[:8]}-runner-{uuid4().hex[:8]}"
        argv = [
            "create",
            "--name",
            name,
            *self._label_args(self._labels(lease, "runner")),
            *_container_options(execution),
        ]
        argv.extend(
            (
                "-v",
                f"{self._volume_name(lease)}:/workspace",
                "-w",
                "/workspace",
                "--entrypoint",
                "python",
                execution.image,
                "-m",
                "conductor.aca_runner",
            )
        )
        identifier = None
        try:
            with self._container_env_file(env) as env_file:
                argv[1:1] = ("--env-file", env_file)
                rc, stdout, stderr = await self._write_workspace(state, argv)
            if rc != 0:
                raise ConfigurationError(f"Docker runner create failed: {_bounded(stderr)}")
            identifier = state.record_container(name, stdout)
            await self._verify_created_volume(lease)
            rc, _stdout, stderr = await self._run_docker(("start", identifier))
            if rc != 0:
                raise ConfigurationError(f"Docker runner start failed: {_bounded(stderr)}")
            health = await self._bridge_health(identifier, execution.image)
            version = health.get("protocol_version")
            if version != 2:
                raise _runner_rebuild_error(execution.image, f"reports protocol {version!r}")
            if health.get("ready") is not True:
                raise ConfigurationError(
                    f"Docker runner image {execution.image!r} failed its readiness check. "
                    "Check runner logs and rebuild or pull the runner image."
                )
            features = health.get("features")
            return _RunnerState(
                identifier=identifier,
                features=frozenset(feature for feature in features if isinstance(feature, str))
                if isinstance(features, list)
                else frozenset(),
            )
        except BaseException:
            if identifier is not None:
                cleanup = asyncio.create_task(self._cleanup_container(lease, identifier, kill=True))
                await _await_task_cleanup(cast(asyncio.Task[object], cleanup))
            raise

    def _retire_runner(
        self,
        lease: WorkspaceLease,
        key: _RunnerKey,
        task: asyncio.Task[_RunnerState],
        *,
        graceful: bool = False,
    ) -> asyncio.Task[None]:
        existing = self._runner_retirements.get(task)
        if existing is not None:
            return existing
        tasks = self._runners.get(key)
        if tasks is not None and task in tasks:
            tasks.remove(task)
            if not tasks:
                self._runners.pop(key)
        cleanup = asyncio.create_task(self._cleanup_runner(lease, task, graceful=graceful))
        self._runner_retirements[task] = cleanup
        cleanups = key[0].runner_cleanup
        cleanups.add(cleanup)
        cleanup.add_done_callback(cleanups.discard)
        return cleanup

    async def _cleanup_runner(
        self, lease: WorkspaceLease, task: asyncio.Task[_RunnerState], *, graceful: bool
    ) -> None:
        try:
            runner = await asyncio.shield(task)
        except Exception:
            return  # Startup already cleaned a partially created container.
        removed = (
            await self._cleanup_container(lease, runner.identifier, kill=True, graceful=True)
            if graceful
            else await self._cleanup_container(lease, runner.identifier, kill=True)
        )
        if not removed:
            raise _DockerFailure("Previous Docker runner could not be removed")

    async def _bridge_health(self, name: str, image: str) -> dict[str, object]:
        rc, stdout, stderr = await self._run_docker(
            ("exec", "-i", name, "python", "-m", "conductor.runner.bridge", "--health"),
            stdin_bytes=b"",
        )
        if rc != 0:
            if rc == _CLI_TIMEOUT_RC or any(
                marker in stderr.lower()
                for marker in (
                    "cannot connect to the docker daemon",
                    "error during connect",
                    "is the docker daemon running",
                )
            ):
                raise ConfigurationError(
                    f"Docker runner health check failed for image {image!r}: {_bounded(stderr)}. "
                    "Check Docker connectivity, then rebuild or pull the runner image."
                )
            raise _runner_rebuild_error(image, "has no usable protocol 2 bridge")
        try:
            health = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise _runner_rebuild_error(image, "returned invalid health JSON") from exc
        if not isinstance(health, dict):
            raise _runner_rebuild_error(image, "returned invalid health JSON")
        return health

    async def _select_agent_working_dir(
        self, runner: _RunnerState, mapping: DockerAgentPathMapping
    ) -> AgentSpec:
        candidates = mapping.working_dir_candidates
        if not candidates:
            return mapping.spec
        invocation = f"Agent {mapping.spec.name!r} working_dir {mapping.spec.working_dir!r}"
        stdin_bytes = (
            _WORKING_DIR_PROBE.encode("utf-8").hex() + "\n" + json.dumps(candidates)
        ).encode("ascii")
        try:
            probe = ("python", "-I", "-S", "-c", _WORKING_DIR_BOOTSTRAP)
            rc, stdout, stderr = await self._run_docker(
                ("exec", "-i", runner.identifier, *probe), stdin_bytes=stdin_bytes
            )
        except OSError as exc:
            raise ConfigurationError(
                f"{invocation}: Docker working_dir probe failed to launch the Docker CLI: "
                f"{_bounded(str(exc))}"
            ) from exc
        if rc != 0:
            raise ConfigurationError(
                f"{invocation}: Docker working_dir probe failed (exit {rc}): {_bounded(stderr)}"
            )
        malformed = f"{invocation}: Docker working_dir probe returned an invalid response"
        try:
            pairs = json.loads(stdout, object_pairs_hook=tuple)
        except (ValueError, RecursionError) as exc:
            raise ConfigurationError(malformed) from exc
        if not isinstance(pairs, tuple):
            raise ConfigurationError(malformed)
        response = dict(pairs)
        if len(response) != len(pairs):
            raise ConfigurationError(malformed)
        match response:
            case {"status": "selected", "index": index, **extra} if (
                not extra and type(index) is int and 0 <= index < len(candidates)
            ):
                return replace(mapping.spec, working_dir=candidates[index])
            case {"status": "no_candidate", **extra} if not extra:
                raise ConfigurationError(f"{invocation} not found in the live Docker workspace")
            case {
                "status": "filesystem_error",
                "index": index,
                "errno": code,
                "errno_name": name,
                **extra,
            } if (
                not extra
                and type(index) is int
                and 0 <= index < len(candidates)
                and (code is None or (type(code) is int and 0 < code <= 2**31 - 1))
                and (
                    name is None
                    or (
                        code is not None
                        and isinstance(name, str)
                        and _PROBE_ERRNO_NAME.fullmatch(name)
                    )
                )
            ):
                # The numeric code belongs to the Linux container, not the host.
                label = f"errno {code}" if code is not None else "unknown errno"
                if name is not None:
                    label = f"{name} ({label})"
                raise ConfigurationError(
                    f"{invocation}: live Docker workspace filesystem error: "
                    f"{label} at {candidates[index]!r}",
                    suggestion=(
                        "Check that the configured container user can traverse this directory "
                        "and its ancestors."
                        if name in ("EACCES", "EPERM")
                        else None
                    ),
                )
            case _:
                raise ConfigurationError(malformed)

    async def _execute_agent(
        self,
        spec: AgentSpec,
        lease: WorkspaceLease,
        runner: _RunnerState,
        on_event: AgentEventSink | None,
        interrupt_signal: asyncio.Event | None,
        on_dispatch: Callable[[], None] | None = None,
        *,
        retain_continuation: bool = False,
        continuation_handle: str | None = None,
    ) -> AgentResult:
        binary = self._resolved_binary()
        if binary is None:
            raise ConfigurationError("Docker CLI was not found")
        state = self._active_state(lease)
        if (
            spec.fusion_tier is not None or spec.auto_tier is not None
        ) and RUNNER_ROUTING_FEATURE not in runner.features:
            image = spec.execution.image if spec.execution is not None else "<unknown>"
            raise ConfigurationError(
                f"Docker runner image {image!r} does not advertise "
                f"{RUNNER_ROUTING_FEATURE!r}, so it cannot honor fusion_tier/auto_tier. "
                "Rebuild the runner image from this Conductor version."
            )
        mapped = await self._select_agent_working_dir(
            runner, map_agent_paths(spec, state.run.bundle)
        )
        self._active_state(lease)

        async def send_interrupt(execution_id: str) -> InterruptOutcome:
            rc, _stdout, stderr = await self._run_docker(
                (
                    "exec",
                    "-i",
                    runner.identifier,
                    "python",
                    "-m",
                    "conductor.runner.bridge",
                    "--interrupt",
                    execution_id,
                ),
                stdin_bytes=b"",
                timeout=15,
            )
            match rc:
                case 0:
                    return "accepted"
                case 3:
                    return "conflict"
                case _:
                    raise ConfigurationError(f"Docker runner interrupt failed: {_bounded(stderr)}")

        if (
            interrupt_signal is not None
            and "interrupt" not in runner.features
            and runner.identifier not in self._warned_missing_interrupt
        ):
            logger.warning("Docker runner does not advertise interrupt; stopping the stream only")
            self._warned_missing_interrupt.add(runner.identifier)
        supports_trace_context = RUNNER_TRACE_CONTEXT_FEATURE in runner.features
        if on_dispatch is not None:
            on_dispatch()
        result = await stream_agent(
            binary,
            self._cli_env,
            runner.identifier,
            mapped,
            on_event,
            interrupt_signal,
            "interrupt" in runner.features,
            send_interrupt,
            retain_continuation=retain_continuation,
            continuation_handle=continuation_handle,
            send_trace_context=supports_trace_context,
        )
        # A successful legacy request confirms a supported pre-trace peer, not
        # one of the older strict v2 images that reject the current body.
        if (
            not result.partial
            and not supports_trace_context
            and spec.trace_context is not None
            and spec.model_provider in {"openai", "claude"}
            and not state.warned_missing_trace_context
        ):
            state.warned_missing_trace_context = True
            logger.warning(
                "Docker runner does not advertise trace_context_v1; using tool span fallback. "
                "Rebuild the runner image to enable native provider tracing."
            )
        return result

    async def prepare_run(
        self, run: RunSpec, *, _admission: _DockerAdmission | None = None
    ) -> WorkspaceLease:
        """Acquire a lease, materializing retained volumes without staging their bundle."""
        admission = _admission or _DockerAdmission()
        if not admission.open:
            raise WorkspaceAttachError("Docker workspace admission closed")
        lease = WorkspaceLease(
            lease_id=run.run_id,
            backend="docker",
            incarnation=uuid4().hex[:12],
        )
        previous = self._lease_states.get(run.run_id)
        if previous is not None and (
            previous.attached
            or previous.run.workspace_persistence is not None
            or run.workspace_persistence is not None
            or previous.stopping is not None
            or not previous.admission.safe
            or (previous.staging is not None and not previous.staging.done())
            or any(key[0] is previous for key in self._runners)
        ):
            raise WorkspaceAttachError("Docker workspace is already in use")
        state = _LeaseState(lease, run, admission)
        if run.workspace_persistence is None:
            # Supersede even an unused ephemeral handle before either caller can stage.
            if previous is not None:
                previous.admission.revoke()
            self._lease_states[run.run_id] = state
        else:
            await self._acquire_volume(state)
        return lease

    async def _acquire_volume(self, state: _LeaseState) -> None:
        """Reserve the volume name across the prepare or attach checks."""
        lease = state.lease
        if not state.admission.open or lease.lease_id in self._lease_states:
            raise WorkspaceAttachError("Docker workspace is already in use")
        self._lease_states[lease.lease_id] = state
        try:
            await self._ensure_volume(lease, state)
            if state.attached:
                await self._refuse_orphaned_executions(lease)
            self._active_state(lease)
        except BaseException:
            self._forget(state)
            raise

    def _forget(self, state: _LeaseState) -> None:
        state.admission.revoke()

        def detach() -> None:
            if self._lease_states.get(state.lease.lease_id) is state:
                del self._lease_states[state.lease.lease_id]

        state.admission.when_safe(detach)

    def _issued_state(self, lease: WorkspaceLease) -> _LeaseState | None:
        state = self._lease_states.get(lease.lease_id)
        return state if state is not None and state.lease is lease else None

    def _active_state(self, lease: WorkspaceLease) -> _LeaseState:
        state = self._issued_state(lease)
        if (
            state is None
            or state.stopping is not None
            or not state.admission.open
            or state.admission.lost
        ):
            raise ExecutionSpecError("backend is finalizing")
        return state

    async def _write_workspace(
        self, state: _LeaseState, argv: Sequence[str], *, disposal: bool = False
    ) -> tuple[int, str, str]:
        """Account only mounted creates, inbound copies and volume mutations."""
        gate = state.admission
        if disposal:
            if (
                self._issued_state(state.lease) is not state
                or not gate.open
                or gate.writes
                or state.retain
            ):
                raise ExecutionSpecError("Docker workspace disposal refused")
        else:
            self._active_state(state.lease)
        confirmed = False
        cancelled_copy = False
        gate.writes += 1
        try:
            rc, stdout, stderr = await self._run_docker(argv)
            confirmed = rc >= 0
            if tuple(argv[:2]) == ("volume", "rm") and rc:
                # Only an exact absence can disambiguate a failed removal by name.
                missing = re.fullmatch(
                    r"(?i:(?:error response from daemon: |error: )?no such volume: )"
                    + re.escape(argv[-1]),
                    stderr.strip(),
                )
                confirmed = confirmed and missing is not None
                if confirmed:
                    rc = 0
            return rc, stdout, stderr
        except asyncio.CancelledError:
            cancelled_copy = (
                argv[0] == "cp" and state.stopping is not None and gate.deadline is None
            )
            raise
        finally:
            # A direct finalize may still dispose after reaping staging cp and
            # verifying scratch cleanup. That does not make handoff safe.
            if not confirmed and not cancelled_copy:
                state.retain = True
            gate.finish(confirmed)

    @staticmethod
    def _volume_name(lease: WorkspaceLease) -> str:
        return f"conductor-ws-{lease.lease_id}"

    @staticmethod
    def _labels(lease: WorkspaceLease, resource: str) -> dict[str, str]:
        return {
            "io.conductor.managed": "true",
            "io.conductor.run_id": lease.lease_id,
            "io.conductor.workspace": lease.lease_id,
            "io.conductor.resource": resource,
            "io.conductor.incarnation": lease.incarnation,
        }

    @staticmethod
    def _label_args(labels: Mapping[str, str]) -> list[str]:
        result: list[str] = []
        for key, value in labels.items():
            result.extend(("--label", f"{key}={value}"))
        return result

    def _volume_labels(self, lease: WorkspaceLease, state: _LeaseState) -> dict[str, str]:
        labels = self._labels(lease, "workspace")
        if state.attached:
            del labels["io.conductor.workspace"]
            return labels
        if state.run.workspace_persistence is not None:
            labels["io.conductor.retention"] = state.run.workspace_persistence
        return labels

    def _matches_volume(
        self, lease: WorkspaceLease, state: _LeaseState, labels: Mapping[str, str]
    ) -> bool:
        # Older retained volumes can lack the policy label. An explicit one must agree.
        if (
            "io.conductor.retention" in labels
            and labels["io.conductor.retention"] != state.run.workspace_persistence
        ):
            return False
        return all(labels.get(k) == v for k, v in self._volume_labels(lease, state).items())

    async def _ensure_volume(self, lease: WorkspaceLease, state: _LeaseState) -> bool:
        """Return whether our volume already existed; attached leases never mutate it."""
        volume = self._volume_name(lease)
        try:
            existing = await self._inspect_labels("volume", volume)
        except (OSError, _DockerFailure) as exc:
            if state.attached:
                raise WorkspaceAttachError(
                    f"could not verify Docker workspace {volume}: {exc}"
                ) from exc
            raise
        if existing is not None and self._matches_volume(lease, state, existing):
            return True
        if state.attached or (existing is not None and state.run.workspace_persistence is not None):
            reason = "missing" if existing is None else "label mismatch"
            raise WorkspaceAttachError(f"Docker workspace {volume} {reason}")
        if existing is not None:
            # Only a previous ephemeral incarnation of this run may be restaged.
            previous = existing.get("io.conductor.incarnation")
            if (
                not isinstance(previous, str)
                or not re.fullmatch(r"[0-9a-f]{12}", previous)
                or not self._matches_volume(replace(lease, incarnation=previous), state, existing)
            ):
                raise WorkspaceAttachError(f"Docker workspace {volume} label mismatch")
            await self._refuse_orphaned_executions(replace(lease, incarnation=previous))
            rc, _stdout, stderr = await self._write_workspace(state, ("volume", "rm", "-f", volume))
            if rc != 0:
                raise _DockerFailure(f"could not replace stale Docker volume: {_bounded(stderr)}")
        create = ["volume", "create", *self._label_args(self._volume_labels(lease, state)), volume]
        rc, _stdout, stderr = await self._write_workspace(state, create)
        if rc != 0:
            raise _DockerFailure(f"docker volume create failed: {_bounded(stderr)}")
        return False

    def _resolved_binary(self) -> str | None:
        return shutil.which(self._docker_binary, path=self._cli_env.get("PATH"))

    async def _run_docker(
        self,
        argv: Sequence[str],
        *,
        stdin_bytes: bytes | None = None,
        timeout: float | None = _AUXILIARY_TIMEOUT_SECONDS,
        diagnostics: Callable[[str], None] | None = None,
    ) -> tuple[int, str, str]:
        """Run one Docker CLI command with bounded diagnostics and safe teardown."""
        binary = self._resolved_binary()
        if binary is None:
            raise FileNotFoundError(errno.ENOENT, "Docker CLI was not found", self._docker_binary)
        process = await asyncio.create_subprocess_exec(
            binary,
            *argv,
            stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._cli_env,
        )
        communicate_task = asyncio.create_task(process.communicate(input=stdin_bytes))
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                asyncio.shield(communicate_task), timeout=timeout
            )
        except TimeoutError:
            if await _kill_and_reap(process, communicate_task):
                raise asyncio.CancelledError from None
            return _CLI_TIMEOUT_RC, "", "Docker CLI command timed out"
        except asyncio.CancelledError:
            await _kill_and_reap(process, communicate_task)
            raise
        stdout = _decode(stdout_bytes)
        stderr = _decode(stderr_bytes)
        if diagnostics is not None and stderr.strip():
            diagnostics(f"  Docker: {_bounded(stderr.strip())}")
        assert process.returncode is not None
        return process.returncode, stdout, stderr

    async def _inspect_labels(self, object_type: str, identifier: str) -> dict[str, str] | None:
        format_value = (
            "{{json .Config.Labels}}" if object_type == "container" else "{{json .Labels}}"
        )
        command = "inspect" if object_type == "container" else "volume"
        argv = [command]
        if object_type == "volume":
            argv.append("inspect")
        argv.extend(("--format", format_value, identifier))
        rc, stdout, stderr = await self._run_docker(argv)
        if rc != 0:
            # Tolerate only an object-specific confirmed absence. A broad
            # "no such" match would also swallow unrelated daemon errors such
            # as "no such host" and misreport the object as missing.
            if rc != _CLI_TIMEOUT_RC and f"no such {object_type}" in stderr.lower():
                return None
            raise _DockerFailure(
                f"could not inspect Docker {object_type} {identifier}: {_bounded(stderr)}"
            )
        try:
            labels = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise _DockerFailure(
                f"Docker {object_type} {identifier} returned malformed labels: {_bounded(stdout)}"
            ) from exc
        if not isinstance(labels, dict):
            raise _DockerFailure(
                f"Docker {object_type} {identifier} returned non-dict labels: {_bounded(stdout)}"
            )
        return labels

    async def _ensure_staged(
        self,
        lease: WorkspaceLease,
        execution: ResolvedExecutionSpec,
        diagnostics: Callable[[str], None] | None,
    ) -> None:
        state = self._active_state(lease)
        if state.staged and not state.attached:
            await self._verify_created_volume(lease)
            if state.run.bundle is not None:
                await self._ensure_image(execution, diagnostics)
                marker = await self._probe_marker(lease, execution)
                if marker != state.run.bundle.staging_digest:
                    reason = "missing" if marker is None else "digest mismatch"
                    raise WorkspaceAttachError(f"Docker workspace staging marker {reason}")
            return
        bundle = state.run.bundle
        if state.attached and bundle is not None:
            await self._ensure_image(execution, diagnostics)
            marker = await self._probe_marker(lease, execution)
            if marker is not None and marker != bundle.staging_digest:
                raise WorkspaceAttachError("Docker workspace marker digest mismatch")
            if marker == bundle.staging_digest:
                state.staged = True
                return
            if state.expect_staged or state.staged:
                raise WorkspaceAttachError("Docker workspace staging marker is missing")
        task = state.staging
        if task is not None and task.done():
            state.staging = None
            if not task.cancelled():
                _ = task.exception()
            if state.staged:
                return
            task = None
        if task is None:
            task = asyncio.create_task(self._stage_workspace(lease, execution, diagnostics))
            state.staging = task
        try:
            await asyncio.shield(task)
        finally:
            if (
                task.done()
                and (task.cancelled() or task.exception() is not None)
                and state.staging is task
            ):
                state.staging = None

    async def _ensure_image(
        self,
        execution: ResolvedExecutionSpec,
        diagnostics: Callable[[str], None] | None,
    ) -> None:
        rc, _stdout, _stderr = await self._run_docker(("image", "inspect", execution.image))
        if rc == 0:
            return
        if diagnostics is not None:
            diagnostics(f"  Docker: pulling {execution.image}")
        pull = ["pull"]
        if execution.platform is not None:
            pull.extend(("--platform", execution.platform))
        pull.append(execution.image)
        rc, _stdout, stderr = await self._run_docker(pull, diagnostics=diagnostics)
        if rc != 0:
            raise _DockerFailure(
                self._version_hint(stderr) or f"docker pull failed: {_bounded(stderr)}"
            )

    @staticmethod
    def _version_hint(stderr: str) -> str:
        lowered = stderr.lower()
        if "unknown flag" in lowered or "unknown shorthand" in lowered:
            return f"{_bounded(stderr)} Docker Engine 20.10 or newer (API 1.41) is required."
        return ""

    def _scratch_argv(
        self, lease: WorkspaceLease, execution: ResolvedExecutionSpec, name: str
    ) -> list[str]:
        argv = ["create", "--name", name, *self._label_args(self._labels(lease, "scratch"))]
        if execution.platform is not None:
            argv.extend(("--platform", execution.platform))
        if execution.user is not None:
            argv.extend(("--user", execution.user))
        argv.extend(
            (
                "-v",
                f"{self._volume_name(lease)}:/workspace",
                "--entrypoint",
                "/conductor-staging-placeholder",
                execution.image,
            )
        )
        return argv

    async def _probe_marker(
        self, lease: WorkspaceLease, execution: ResolvedExecutionSpec
    ) -> str | None:
        """Read the committed marker via a stopped scratch container, not labels."""
        state = self._active_state(lease)
        scratch = f"conductor-stage-{lease.lease_id[:8]}-{uuid4().hex[:6]}"
        destination = Path(tempfile.mkdtemp(prefix="conductor-probe-"))
        identifier = None
        try:
            rc, stdout, stderr = await self._write_workspace(
                state, self._scratch_argv(lease, execution, scratch)
            )
            if rc != 0:
                raise WorkspaceAttachError(f"Docker marker probe create failed: {_bounded(stderr)}")
            identifier = state.record_container(scratch, stdout)
            await self._verify_created_volume(lease)
            rc, _stdout, stderr = await self._run_docker(
                ("cp", f"{identifier}:/workspace/.conductor-staged", str(destination / "marker"))
            )
            if rc != 0:
                error = stderr.strip().lower()
                missing_marker = "/workspace/.conductor-staged" in error and (
                    "no such file" in error or "could not find" in error
                )
                if rc != _CLI_TIMEOUT_RC and missing_marker:
                    return None
                raise WorkspaceAttachError(f"Docker marker probe failed: {_bounded(stderr)}")
            marker = destination / "marker"
            if not marker.is_file():
                raise WorkspaceAttachError("Docker marker probe returned no marker file")
            return marker.read_text(encoding="utf-8")
        except OSError as exc:
            raise WorkspaceAttachError(f"Docker marker probe failed: {exc}") from exc
        finally:
            try:
                if identifier is not None:
                    await self._cleanup_container(lease, identifier, kill=False)
            finally:
                _remove_tree_with_retry(destination)

    async def _verify_attached_volume(self, lease: WorkspaceLease) -> None:
        state = self._active_state(lease)
        if state.attached:
            await self._ensure_volume(lease, state)

    async def _verify_created_volume(self, lease: WorkspaceLease) -> None:
        # Docker can silently auto-create an unlabeled volume between inspection
        # and container creation. This detects that race; it cannot prevent it.
        volume = self._volume_name(lease)
        state = self._active_state(lease)
        try:
            labels = await self._inspect_labels("volume", volume)
        except (OSError, _DockerFailure) as exc:
            raise WorkspaceAttachError(
                f"could not verify Docker workspace {volume}: {exc}"
            ) from exc
        if labels is None or not self._matches_volume(lease, state, labels):
            raise WorkspaceAttachError(f"Docker workspace {volume} missing or label mismatch")
        self._active_state(lease)

    async def _stage_workspace(
        self,
        lease: WorkspaceLease,
        execution: ResolvedExecutionSpec,
        diagnostics: Callable[[str], None] | None,
    ) -> None:
        state = self._active_state(lease)
        existing = await self._ensure_volume(lease, state)
        bundle = state.run.bundle
        if bundle is None:
            state.staged = True
            return
        if not state.attached:
            await self._ensure_image(execution, diagnostics)
        if existing and not state.attached:
            marker = await self._probe_marker(lease, execution)
            if marker is not None and marker != bundle.staging_digest:
                raise WorkspaceAttachError("Docker workspace marker digest mismatch")
            if marker == bundle.staging_digest:
                state.staged = True
                return
        scratch = f"conductor-stage-{lease.lease_id[:8]}-{uuid4().hex[:6]}"
        create_scratch = self._scratch_argv(lease, execution, scratch)
        staging = Path(tempfile.mkdtemp(prefix=f"conductor-stage-{lease.lease_id[:8]}-"))
        identifier = None
        try:
            self._build_staging_tree(bundle, staging)
            rc, stdout, stderr = await self._write_workspace(state, create_scratch)
            if rc != 0:
                raise _DockerFailure(
                    self._version_hint(stderr)
                    or f"docker staging create failed: {_bounded(stderr)}"
                )
            identifier = state.record_container(scratch, stdout)
            await self._verify_created_volume(lease)
            source = PurePath(staging).as_posix().rstrip("/") + "/."
            rc, _stdout, stderr = await self._write_workspace(
                state, ("cp", "-a", source, f"{identifier}:/workspace")
            )
            if rc != 0:
                raise _DockerFailure(f"docker cp staging failed: {_bounded(stderr)}")
            marker = staging / ".conductor-staged"
            marker.write_text(bundle.staging_digest, encoding="utf-8")
            rc, _stdout, stderr = await self._write_workspace(
                state, ("cp", "-a", str(marker), f"{identifier}:/workspace/.conductor-staged")
            )
            if rc != 0:
                raise _DockerFailure(f"docker cp marker failed: {_bounded(stderr)}")
            state.staged = True
        finally:

            async def cleanup_staging() -> None:
                try:
                    if identifier is not None and not await self._cleanup_container(
                        lease, identifier, kill=False
                    ):
                        state.retain = True
                finally:
                    try:
                        _remove_tree_with_retry(staging)
                    except OSError as exc:
                        logger.warning(
                            "Could not remove Docker staging directory %s for run_id=%s: %s",
                            staging,
                            lease.lease_id,
                            exc,
                        )

            cleanup_task = asyncio.create_task(cleanup_staging())
            try:
                await asyncio.shield(cleanup_task)
            except asyncio.CancelledError:
                await _await_task_cleanup(cast(asyncio.Task[object], cleanup_task))
                raise

    @staticmethod
    def _build_staging_tree(bundle: BundleRef, staging: Path) -> None:
        tree = Path(bundle.projection_path or bundle.store_path) / "tree"
        if not tree.is_dir():
            raise ExecutionSpecError(f"bundle tree does not exist: {tree}")
        if (tree / ".conductor-staged").exists() or (tree / ".conductor-staged").is_symlink():
            raise ExecutionSpecError("bundle tree contains reserved staging marker")
        _copy_tree_preserving_symlinks(tree, staging, allowed_root=tree)

    def _next_attempt(self, lease: WorkspaceLease) -> int:
        state = self._active_state(lease)
        state.attempt += 1
        return state.attempt

    @staticmethod
    def _exec_container_name(spec: CommandSpec, lease: WorkspaceLease, attempt: int) -> str:
        step_hash = hashlib.sha1((spec.name or spec.command).encode()).hexdigest()[:8]
        return f"conductor-{lease.lease_id[:8]}-{step_hash}-{attempt}"

    @staticmethod
    def _create_environment(
        spec: CommandSpec | McpServerSpec,
        snapshot: Mapping[str, str],
        execution: ResolvedExecutionSpec,
    ) -> dict[str, str]:
        # On Windows the host env is case-insensitive while the container's
        # Linux env is case-sensitive; a spec.env key differing from a host
        # variable only by case replaces it here (see the Windows environment
        # case-semantics section of docs/design/docker-backend.md).
        env = dict(snapshot) if spec.inherit_control_environment else {}
        payload = dict(execution.env)
        if sys.platform == "win32":
            consumer_names = {key.casefold() for key in spec.env}
            payload = {
                key: value for key, value in payload.items() if key.casefold() not in consumer_names
            }
        payload.update(spec.env)
        if sys.platform == "win32":
            overridden = {key.casefold() for key in payload}
            env = {key: value for key, value in env.items() if key.casefold() not in overridden}
        env.update(payload)
        return env

    @staticmethod
    @contextlib.contextmanager
    def _container_env_file(env: Mapping[str, str], *, strict: bool = False) -> Iterator[str]:
        for name, value in env.items():
            if not name or name.startswith("#") or _ENV_NAME_FORBIDDEN.search(name) is not None:
                raise ExecutionSpecError(f"invalid container environment variable name: {name}")
            if "\0" in value or "\n" in value or "\r" in value:
                raise ExecutionSpecError(f"invalid container environment variable value for {name}")
        path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="\n", prefix="conductor-env-", delete=False
            ) as stream:
                path = stream.name
                for name, value in env.items():
                    stream.write(f"{name}={value}\n")
            yield path
        finally:
            if path is not None:
                try:
                    _unlink_with_retry(Path(path))
                except OSError as exc:
                    logger.warning(
                        "credential_file_cleanup_failed: Could not remove Docker container "
                        "env file %r (errno=%s). Remove this file manually; it may contain "
                        "credentials.",
                        path,
                        exc.errno if exc.errno is not None else "unknown",
                    )
                    if strict:
                        raise

    def _create_argv(
        self,
        spec: CommandSpec,
        lease: WorkspaceLease,
        execution: ResolvedExecutionSpec,
        name: str,
        attempt: int,
        env_file: str,
    ) -> list[str]:
        labels = self._labels(lease, "exec") | {
            "io.conductor.step": spec.name or spec.command,
            "io.conductor.attempt": str(attempt),
        }
        if spec.attempt_id is not None:
            labels["io.conductor.attempt_id"] = spec.attempt_id
        argv = ["create", "--name", name, *self._label_args(labels), *_container_options(execution)]
        argv.extend(("-v", f"{self._volume_name(lease)}:/workspace"))
        state = self._active_state(lease)
        root = state.run.bundle.root if state.run.bundle is not None else "main"
        argv.extend(("-w", _map_working_dir(spec.working_dir, root)))
        argv.extend(("--env-file", env_file))
        if spec.stdin is not None:
            argv.append("--interactive")
        argv.extend(("--entrypoint", spec.command, execution.image, *spec.args))
        return argv

    async def run_command(
        self,
        spec: CommandSpec,
        lease: WorkspaceLease | None,
        *,
        diagnostics: Callable[[str], None] | None = None,
        on_dispatch: Callable[[], None] | None = None,
    ) -> CommandResult:
        """Run one command in Docker and return its data-shaped outcome."""
        started_at = time.monotonic()
        if spec.execution is None:
            raise ExecutionSpecError("Docker command requires an execution specification")
        if lease is None or lease.backend != "docker":
            raise ExecutionSpecError("Docker command requires a Docker workspace lease")
        lease_state = self._active_state(lease)
        binary = self._resolved_binary()
        if binary is None:
            error = FileNotFoundError(errno.ENOENT, "Docker CLI was not found", self._docker_binary)
            return CommandResult(
                outcome="command_not_found",
                resolved_command=self._docker_binary,
                start_error=StartError(
                    kind="file_not_found",
                    message=cast(str, error.strerror),
                    errno=error.errno,
                    filename=cast(str, error.filename),
                ),
                duration_seconds=time.monotonic() - started_at,
            )
        execution = spec.execution
        attempt = self._next_attempt(lease)
        name = self._exec_container_name(spec, lease, attempt)
        identifier = None
        try:
            try:
                await self._verify_attached_volume(lease)
                await self._ensure_staged(lease, execution, diagnostics)
                await self._ensure_image(execution, diagnostics)
                create_env = self._create_environment(spec, self._cli_env, execution)
                with self._container_env_file(create_env) as env_file:
                    create_argv = self._create_argv(spec, lease, execution, name, attempt, env_file)
                    if on_dispatch is not None:
                        on_dispatch()
                    rc, output, stderr = await self._write_workspace(lease_state, create_argv)
                if rc != 0:
                    return self._start_failed(
                        name, self._version_hint(stderr) or _bounded(stderr), started_at
                    )
                identifier = lease_state.record_container(name, output)
                # A vanished volume is silently auto-created by Docker on -v; detect
                # the race after create and remove the container in finally.
                await self._verify_created_volume(lease)
                start_argv = ["start", "--attach"]
                if spec.stdin is not None:
                    start_argv.append("--interactive")
                start_argv.append(identifier)
                start_rc, stdout, stderr = await self._run_docker(
                    start_argv,
                    stdin_bytes=spec.stdin,
                    timeout=spec.timeout,
                    diagnostics=diagnostics,
                )
                if start_rc == _CLI_TIMEOUT_RC:
                    cleanup_task = asyncio.create_task(
                        self._cleanup_container(lease, identifier, kill=True)
                    )
                    try:
                        removed = await asyncio.shield(cleanup_task)
                    except asyncio.CancelledError:
                        await _await_task_cleanup(cast(asyncio.Task[object], cleanup_task))
                        if cleanup_task.result():
                            identifier = None
                        raise
                    if removed:
                        identifier = None
                    return CommandResult(
                        outcome="timed_out",
                        resolved_command=spec.command,
                        duration_seconds=time.monotonic() - started_at,
                    )
                rc, inspect_stdout, inspect_stderr = await self._run_docker(
                    ("inspect", "--format", "{{json .State}}", identifier)
                )
                if rc != 0:
                    message = inspect_stderr or stderr
                    return self._start_failed(name, _bounded(message), started_at)
                parsed_state = json.loads(inspect_stdout)
                state = (
                    cast(dict[str, object], parsed_state) if isinstance(parsed_state, dict) else {}
                )
                exit_code = state.get("ExitCode")
                if not isinstance(exit_code, int):
                    return self._start_failed(
                        name, "Docker returned no integer ExitCode", started_at
                    )
                if start_rc != 0 and exit_code != start_rc:
                    return self._start_failed(name, _bounded(stderr), started_at)
                return CommandResult(
                    outcome="completed",
                    stdout=stdout,
                    stderr=stderr,
                    exit_code=exit_code,
                    resolved_command=spec.command,
                    duration_seconds=time.monotonic() - started_at,
                )
            except WorkspaceAttachError:
                raise
            except (_DockerFailure, ExecutionSpecError) as exc:
                return self._start_failed(name, str(exc), started_at)
            except OSError as exc:
                return self._start_failed(name, str(exc), started_at, exc)
            except json.JSONDecodeError as exc:
                return self._start_failed(name, str(exc), started_at)
        except asyncio.CancelledError:
            if identifier is not None:
                cleanup_task = asyncio.create_task(
                    self._cleanup_container(lease, identifier, kill=True)
                )
                await _await_task_cleanup(cast(asyncio.Task[object], cleanup_task))
                if cleanup_task.result():
                    identifier = None
            raise
        finally:
            if identifier is not None:
                cleanup_task = asyncio.create_task(
                    self._cleanup_container(lease, identifier, kill=False)
                )
                try:
                    await asyncio.shield(cleanup_task)
                except asyncio.CancelledError:
                    await _await_task_cleanup(cast(asyncio.Task[object], cleanup_task))
                    raise

    @staticmethod
    def _start_failed(
        name: str,
        message: str,
        started_at: float,
        cause: OSError | None = None,
    ) -> CommandResult:
        return CommandResult(
            outcome="start_failed",
            stderr=_bounded(message),
            resolved_command=name,
            start_error=StartError(
                kind="os_error",
                message=_bounded(message),
                errno=cause.errno if cause is not None else None,
                filename=cast(str | None, cause.filename) if cause is not None else None,
            ),
            duration_seconds=time.monotonic() - started_at,
        )

    async def _cleanup_container(
        self, lease: WorkspaceLease, name: str, *, kill: bool, graceful: bool = False
    ) -> bool:
        failures: list[str] = []
        absent = False
        if kill:
            action = "stop" if graceful else "kill"
            timed_out = False
            try:
                if graceful:
                    rc, _stdout, stderr = await self._run_docker(
                        ("stop", "-t", "5", name), timeout=10
                    )
                    timed_out = rc == _CLI_TIMEOUT_RC
                else:
                    rc, _stdout, stderr = await self._run_docker(("kill", name))
                if rc != 0:
                    absent = _missing_container(rc, stderr, name)
                    if not absent:
                        failures.append(_cleanup_failure(action, rc))
            except Exception as exc:
                failures.append(_cleanup_failure(action, exc))
            if graceful and failures:
                logger.warning(
                    "Docker runner stop %s for run_id=%s container=%s; "
                    "buffered spans may be lost; continuing with removal",
                    "timed out" if timed_out else "failed",
                    lease.lease_id,
                    name,
                )
        try:
            rc, _stdout, stderr = await self._run_docker(("rm", "-f", name))
            removed = rc == 0 or _missing_container(rc, stderr, name)
            if not removed:
                failures.append(_cleanup_failure("rm -f", rc))
        except Exception as exc:
            removed = False
            failures.append(_cleanup_failure("rm -f", exc))
        if not removed and not absent:
            logger.warning(
                "Docker cleanup unconfirmed for run_id=%s container=%s: %s. "
                "Only after confirming ownership and that the run has stopped: docker rm -f %s",
                lease.lease_id,
                name,
                "; ".join(failures),
                name,
            )
        return removed or absent

    async def attach_run(
        self,
        run: RunSpec,
        identity: WorkspaceIdentity,
        *,
        expect_staged: bool = False,
        _admission: _DockerAdmission | None = None,
    ) -> WorkspaceLease:
        """Verify the existing volume without creating, staging, or removing resources."""
        if identity.backend != "docker" or identity.lease_id != run.run_id:
            raise WorkspaceAttachError("Docker workspace identity does not match the run")
        lease = WorkspaceLease(
            lease_id=identity.lease_id,
            backend="docker",
            incarnation=identity.incarnation,
            location=identity.location,
        )
        state = _LeaseState(
            lease, run, _admission or _DockerAdmission(), attached=True, expect_staged=expect_staged
        )
        await self._acquire_volume(state)
        return lease

    async def _refuse_orphaned_executions(self, lease: WorkspaceLease) -> None:
        try:
            rc, stdout, stderr = await self._run_docker(
                (
                    "ps",
                    "-aq",
                    "--filter",
                    "label=io.conductor.managed=true",
                    "--filter",
                    f"label=io.conductor.run_id={lease.lease_id}",
                )
            )
            if rc != 0:
                raise WorkspaceAttachError(
                    f"could not list Docker execution containers: {_bounded(stderr)}"
                )
            survivors: list[str] = []
            for candidate in stdout.split():
                rc, metadata, stderr = await self._run_docker(
                    ("inspect", "--format", "{{json .}}", candidate)
                )
                if rc != 0:
                    raise WorkspaceAttachError(
                        f"could not inspect Docker execution container {candidate}: "
                        f"{_bounded(stderr)}"
                    )
                try:
                    container = json.loads(metadata)
                    if isinstance(container, list):
                        container = container[0]
                    labels = container["Config"]["Labels"]
                    name = container["Name"]
                except (IndexError, KeyError, TypeError, json.JSONDecodeError) as exc:
                    raise WorkspaceAttachError(
                        f"Docker execution container {candidate} has unverifiable metadata"
                    ) from exc
                if not isinstance(labels, dict):
                    raise WorkspaceAttachError(
                        f"Docker execution container {candidate} has unverifiable labels"
                    )
                resource = labels.get("io.conductor.resource")
                if resource == "scratch":
                    continue  # Staging containers are never started.
                if resource not in ("exec", "runner") or not all(
                    labels.get(k) == v for k, v in self._labels(lease, resource).items()
                ):
                    raise WorkspaceAttachError(
                        f"Docker execution container {candidate} has mismatched ownership labels"
                    )
                if not isinstance(name, str) or _CONTAINER_NAME.match(name) is None:
                    raise WorkspaceAttachError(
                        f"Docker execution container {candidate} has unverifiable name"
                    )
                survivors.append(name.removeprefix("/"))
            if survivors:
                names = ", ".join(survivors)
                raise WorkspaceAttachError(
                    f"Docker workspace has surviving execution containers: {names}. "
                    "Verify their ownership and stop the previous run before manual cleanup."
                )
        except (OSError, _DockerFailure) as exc:
            raise WorkspaceAttachError(
                f"could not verify Docker execution containers: {exc}"
            ) from exc

    def begin_release(
        self, lease: WorkspaceLease, outcome: RunOutcome, *, deadline: float | None, retain: bool
    ) -> asyncio.Task[None]:
        """Seal admission and start only this issuance's runner and staging shutdown."""
        state = self._issued_state(lease)
        if state is None:
            raise ExecutionSpecError("backend is finalizing")
        if state.stopping is not None:
            return state.stopping
        state.admission.deadline = deadline
        state.retain |= retain
        staging = state.staging
        if staging is not None and not staging.done():
            staging.cancel()
        # Claim all retirements before awaiting: cancelled callers join the
        # same tasks, and completion callbacks may mutate the live set.
        cleanups = state.runner_cleanup.copy()
        for runner_key, tasks in tuple(self._runners.items()):
            if runner_key[0] is state:
                for runner in tuple(tasks):
                    if (
                        outcome == "succeeded"
                        and runner.done()
                        and runner not in self._busy_runners
                    ):
                        cleanups.add(self._retire_runner(lease, runner_key, runner, graceful=True))
                    else:
                        cleanups.add(self._retire_runner(lease, runner_key, runner))

        async def drain() -> None:
            for cleanup in cleanups:
                await _await_task_cleanup(cleanup)
                if not _task_succeeded(cleanup):
                    state.retain = True
                    self._warn_cleanup(lease, "runner retirement unconfirmed")
            if staging is not None:
                await _await_task_cleanup(staging)

        state.stopping = asyncio.create_task(drain())
        return state.stopping

    async def finalize_run(
        self, lease: WorkspaceLease, outcome: RunOutcome, *, retain: bool = False
    ) -> None:
        """Join the first shutdown and run the verified sweep at most once."""
        state = self._issued_state(lease)
        if state is None:
            return
        if state.finalization is None:
            self.begin_release(lease, outcome, deadline=None, retain=retain)
            state.finalization = asyncio.create_task(self._finalize_once(state))
        try:
            await asyncio.shield(state.finalization)
        except asyncio.CancelledError:
            await _await_task_cleanup(state.finalization)
            raise

    async def _finalize_once(self, state: _LeaseState) -> None:
        lease = state.lease
        assert state.stopping is not None
        try:
            await asyncio.shield(state.stopping)
            if not state.admission.open or self._issued_state(lease) is not state:
                return
            if state.retain:
                await self._finalize_resources(lease, retain=True)
            else:
                await self._finalize_resources(lease)
        except Exception as exc:
            self._warn_cleanup(lease, _cleanup_failure("finalize", exc))
        finally:
            self._forget(state)

    async def _finalize_resources(self, lease: WorkspaceLease, *, retain: bool = False) -> None:
        state = self._issued_state(lease)
        if state is None or not state.admission.open:
            return
        rc, stdout, _ = await self._run_docker(
            (
                "ps",
                "-aq",
                "--filter",
                "label=io.conductor.managed=true",
                "--filter",
                f"label=io.conductor.run_id={lease.lease_id}",
            )
        )
        if rc != 0:
            self._warn_cleanup(lease, _cleanup_failure("container listing failed", rc))
            return
        confirmed = True
        for candidate in stdout.split():
            if not state.admission.open or self._issued_state(lease) is not state:
                return
            try:
                if not await self._finalize_container(state, candidate):
                    confirmed = False
            except Exception as exc:
                confirmed = False
                self._warn_cleanup(lease, _cleanup_failure("container cleanup", exc))
        if confirmed and not retain and state.admission.open:
            await self._finalize_volume(lease)

    async def _finalize_container(self, state: _LeaseState, candidate: str) -> bool:
        lease = state.lease
        rc, stdout, stderr = await self._run_docker(
            ("inspect", "--format", "{{json .}}", candidate)
        )
        if rc != 0:
            if _missing_container(rc, stderr, candidate):
                return True
            self._warn_cleanup(lease, _cleanup_failure("container inspect", rc))
            return False
        try:
            data = json.loads(stdout)
            metadata = data[0] if isinstance(data, list) else data
            labels = metadata["Config"]["Labels"]
            name = metadata["Name"]
            identifier = metadata["Id"]
        except (IndexError, KeyError, TypeError, json.JSONDecodeError):
            self._warn_cleanup(lease, "container returned unverifiable metadata")
            return False
        resource = labels.get("io.conductor.resource") if isinstance(labels, dict) else None
        if (
            resource not in ("exec", "scratch", "runner")
            or not all(labels.get(k) == v for k, v in self._labels(lease, resource).items())
            or not isinstance(name, str)
            or _CONTAINER_NAME.match(name) is None
            or not isinstance(identifier, str)
            or not re.fullmatch(r"[0-9a-f]{64}", identifier)
        ):
            self._warn_cleanup(lease, "container failed ownership verification")
            return False
        expected = state.confirmed_ids.get(name.removeprefix("/"))
        if expected is not None and identifier != expected:
            self._warn_cleanup(lease, "Skipping replacement Docker container")
            return False
        if not state.admission.open or self._issued_state(lease) is not state:
            return False
        return await self._cleanup_container(lease, identifier, kill=False)

    async def _finalize_volume(self, lease: WorkspaceLease) -> None:
        volume = self._volume_name(lease)
        try:
            labels = await self._inspect_labels("volume", volume)
        except _DockerFailure as exc:
            self._warn_cleanup(lease, str(exc))
            return
        if labels is None:
            return
        expected = self._labels(lease, "workspace")
        state = self._issued_state(lease)
        if (
            not all(labels.get(k) == v for k, v in expected.items())
            or state is None
            or labels.get("io.conductor.retention") != state.run.workspace_persistence
        ):
            self._warn_cleanup(lease, f"volume {volume} failed label verification")
            return
        rc, _, _ = await self._write_workspace(state, ("volume", "rm", "-f", volume), disposal=True)
        if rc != 0:
            self._warn_cleanup(lease, _cleanup_failure("volume removal", rc))

    @staticmethod
    def _warn_cleanup(lease: WorkspaceLease, reason: str) -> None:
        logger.warning(
            "Docker cleanup failed for run_id=%s: %s. Before manual cleanup, confirm the run "
            "has stopped and verify resource labels, incarnation %s and mounts. "
            "Preserve retained workspaces.",
            lease.lease_id,
            reason,
            lease.incarnation,
        )
