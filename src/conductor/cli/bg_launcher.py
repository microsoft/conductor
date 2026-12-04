"""Short-lived launch helper for background runs that must leave the launcher's ancestry.

``start_new_session=True`` (see :func:`conductor.cli.bg_runner._spawn_detached_posix`)
detaches a ``--web-bg`` child from its launcher's session and process
group, but the child is still the launcher's *child*. That is harmless for
``conductor run --web-bg``, whose launcher exits right away, but a
long-lived launcher such as ``conductor mcp serve`` keeps the workflow in
its process tree. A host that tears down that tree on exit (by walking
descendants rather than signalling a process group) then takes the
workflow with it (issue #668).

An opted-in launch (``reparent=True`` on
:func:`conductor.cli.bg_runner.launch_background` or
:func:`~conductor.cli.bg_runner.launch_background_resume`) therefore runs
the **whole** existing spawn-and-readiness operation inside a separate
helper process::

    sys.executable -P -m conductor.cli.bg_launcher

The helper calls :func:`conductor.cli.bg_runner._spawn_bg_child` with
reparenting disabled, so it owns the real ``Popen``/job-object handle for
the full readiness gate (genuine exit codes, process-group or job
termination, record cleanup), reports the resulting
:class:`~conductor.cli.bg_runner.BackgroundLaunch` and exits. The workflow
is then protected from ordinary live-descendant traversal after a successful
handoff. POSIX reparents the orphan; Windows does not adopt processes, but
the helper is no longer a live intermediate parent. An ancestor Linux
subreaper may adopt the workflow within the launcher's tree, and ancestor
Windows jobs or cgroups may still contain it. The launcher waits for the
helper to exit and be reaped before it accepts a result.

The request and response are versioned JSON documents carried over the
helper's private stdin and stdout pipes, never the command line or the
environment, so nothing new reaches the workflow or its script steps.
The helper's stderr is inherited, so its warnings stay visible to the
launcher's operator. The workflow itself still gets ``DEVNULL`` stdin and
its own capture logs, so it never holds the helper's response pipe.

The helper and, through :func:`conductor.cli.bg_runner._build_bg_env`, the
workflow run with ``PYTHONUTF8=1`` in copies of the launcher's environment,
avoiding Windows locale-code-page failures. An explicit ``PYTHONIOENCODING``
still overrides standard-stream encoding.

A helper that crashes, times out, or returns anything other than a
well-formed result for the requested run ID is an *unconfirmed* launch:
:class:`conductor.exceptions.BackgroundLaunchUnconfirmedError` reports the
preallocated run ID and port. It is never retried and never treated as
proof that no workflow exists.

Before reporting it, the launcher cleans up the helper (on watchdog
timeout, communication failure, or interruption). On POSIX only the helper
is killed, so a workflow it already spawned in its own session survives.
On Windows, where ``sys.executable`` may be a venv trampoline whose real
interpreter is a separate child, the helper's whole remaining process tree
is killed with ``taskkill /T /F`` first, including any pending workflow.
Confirming that the helper exited and was reaped never implies that every
descendant terminated; a failed tree kill is reported in the diagnostic.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from conductor.cli import bg_runner
from conductor.cli.bg_runner import BackgroundLaunch
from conductor.exceptions import BackgroundLaunchUnconfirmedError

PROTOCOL_VERSION = 2
"""Version stamped on every request and response; a mismatch is unconfirmed.

Version 2 added the workflow-only ``env`` overrides and ``windowless`` flag
to the request, and the structured ``unconfirmed`` failure response."""

_EXIT_OK = 0
_EXIT_LAUNCH_FAILED = 1
"""Helper exit code accompanying an ``ok: false`` response.

Python also exits 1 on an uncaught exception, but that path writes no
response, so the launcher distinguishes the two by the payload."""
_EXIT_UNCONFIRMED = 3
"""Helper exit code accompanying an ``ok: false`` response with an
``unconfirmed`` object: the launch failed but a child may have survived."""

_STARTUP_ALLOWANCE_SECONDS = 30.0
"""Interpreter start and imports for the helper and its child (cold Windows CI)."""
_CLEANUP_ALLOWANCE_SECONDS = 30.0
"""``_terminate_child``'s ladder (5s + 2s + per-pid sweeps) plus probe overrun."""

_REAP_AFTER_KILL_SECONDS = 10.0
_WINDOWS_TREE_KILL_TIMEOUT_SECONDS = 5.0
"""Bound on ``taskkill /T /F`` so cleanup always reaches the direct kill and reap."""

_LAUNCH_FIELDS = (
    "url",
    "stderr_log",
    "stdout_log",
    "run_id",
    "workflow_started",
    "still_running",
    "run_record_written",
)


# ---------------------------------------------------------------------------
# Wire format
# ---------------------------------------------------------------------------


def _dump(payload: dict[str, Any]) -> bytes:
    """Encode *payload* as one ASCII JSON line.

    ``ensure_ascii`` escapes every non-ASCII character (including the lone
    surrogates ``os.fsdecode`` produces for undecodable POSIX path bytes),
    so the bytes survive any pipe encoding and decode back to the same
    ``str`` values.
    """
    return (json.dumps(payload, ensure_ascii=True, allow_nan=False) + "\n").encode("ascii")


def encode_request(
    *,
    cmd: list[str],
    web_port: int,
    pid_workflow_ref: Path,
    run_id: str,
    cwd: Path | None,
    env_overrides: Mapping[str, str] | None = None,
    windowless: bool = False,
) -> bytes:
    """Encode a launch request for the helper.

    Args:
        cmd: The fully assembled workflow argv from ``launch_background*``.
        web_port: The already-resolved dashboard port.
        pid_workflow_ref: The workflow or checkpoint path naming the logs.
        run_id: The preallocated run ID, forced on the helper's launch.
        cwd: The workflow's working directory, or ``None`` to inherit.
        env_overrides: Environment variables for the workflow child only.
            Carried here rather than in the helper's own environment, so
            the helper never runs with them.
        windowless: Windows only: start the workflow without a console window.

    Returns:
        The request bytes to write to the helper's stdin.
    """
    return _dump(
        {
            "version": PROTOCOL_VERSION,
            "cmd": list(cmd),
            "web_port": web_port,
            "pid_workflow_ref": str(pid_workflow_ref),
            "run_id": run_id,
            "cwd": None if cwd is None else str(cwd),
            "env": dict(env_overrides or {}),
            "windowless": windowless,
        }
    )


def _encode_success(launch: BackgroundLaunch) -> bytes:
    return _dump(
        {
            "version": PROTOCOL_VERSION,
            "ok": True,
            "launch": {
                "url": launch.url,
                "stderr_log": str(launch.stderr_log),
                "stdout_log": str(launch.stdout_log),
                "run_id": launch.run_id,
                "workflow_started": launch.workflow_started,
                "still_running": launch.still_running,
                "run_record_written": launch.run_record_written,
            },
        }
    )


def _encode_failure(message: str) -> bytes:
    return _dump({"version": PROTOCOL_VERSION, "ok": False, "error": message})


def _encode_unconfirmed(exc: BackgroundLaunchUnconfirmedError) -> bytes:
    return _dump(
        {
            "version": PROTOCOL_VERSION,
            "ok": False,
            "unconfirmed": {
                "run_id": exc.run_id,
                "web_port": exc.web_port,
                "reason": exc.reason,
                "surviving_pids": list(exc.surviving_pids),
                "child_pid": exc.child_pid,
            },
        }
    )


def _valid_env(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, str):
            return False
        if not key or "=" in key or "\0" in key or "\0" in item:
            return False
    return True


# ---------------------------------------------------------------------------
# Helper side
# ---------------------------------------------------------------------------


def _decode_request(raw: bytes) -> dict[str, Any]:
    """Parse and validate a request, raising ``ValueError`` when it is unusable."""
    request = json.loads(raw.decode("ascii"))
    if not isinstance(request, dict):
        raise ValueError("request is not a JSON object")
    if request.get("version") != PROTOCOL_VERSION:
        raise ValueError(f"unsupported request version {request.get('version')!r}")
    cmd = request.get("cmd")
    if not isinstance(cmd, list) or not cmd or not all(isinstance(a, str) for a in cmd):
        raise ValueError("cmd must be a non-empty list of strings")
    port = request.get("web_port")
    if type(port) is not int or not 0 < port < 65536:
        raise ValueError(f"invalid web_port {port!r}")
    if not isinstance(request.get("pid_workflow_ref"), str):
        raise ValueError("pid_workflow_ref must be a string")
    if not isinstance(request.get("run_id"), str):
        raise ValueError("run_id must be a string")
    cwd = request.get("cwd")
    if cwd is not None and not isinstance(cwd, str):
        raise ValueError("cwd must be a string or null")
    if not _valid_env(request.get("env")):
        raise ValueError("env must be an object of non-empty string names to string values")
    if type(request.get("windowless")) is not bool:
        raise ValueError("windowless must be a boolean")
    return request


def handle_request(raw: bytes) -> tuple[int, bytes]:
    """Run one launch request and return ``(exit_code, response_bytes)``.

    A launch failure the existing gate reports (``RuntimeError``) becomes an
    ``ok: false`` response carrying its diagnostic. A failure whose child may
    have survived (:class:`BackgroundLaunchUnconfirmedError`, itself a
    ``RuntimeError``) is caught first and reported as a structured
    ``unconfirmed`` response, so the launcher never flattens it into a
    confirmed failure. Any other exception propagates, so the helper exits
    with a traceback and no response, which the launcher treats as
    unconfirmed.
    """
    try:
        request = _decode_request(raw)
    except (UnicodeDecodeError, ValueError) as exc:
        return _EXIT_LAUNCH_FAILED, _encode_failure(f"Invalid background launch request: {exc}")

    cwd = request["cwd"]
    extra: dict[str, Any] = {}
    if request["env"]:
        extra["env_overrides"] = request["env"]
    if request["windowless"]:
        extra["windowless"] = True
    try:
        launch = bg_runner._spawn_bg_child(
            cmd=request["cmd"],
            web_port=request["web_port"],
            pid_workflow_ref=Path(request["pid_workflow_ref"]),
            forced_run_id=request["run_id"],
            cwd=None if cwd is None else Path(cwd),
            reparent=False,
            **extra,
        )
    except BackgroundLaunchUnconfirmedError as exc:
        return _EXIT_UNCONFIRMED, _encode_unconfirmed(exc)
    except RuntimeError as exc:
        return _EXIT_LAUNCH_FAILED, _encode_failure(str(exc))
    return _EXIT_OK, _encode_success(launch)


def main() -> int:
    """Helper entry point: read one request from stdin, answer on stdout."""
    response_stream = sys.stdout.buffer
    if sys.stderr is None:
        # A windowless interpreter may start without a usable stderr.
        sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    # Keep stray prints off the private response channel.
    sys.stdout = sys.stderr
    logging.basicConfig(
        level=logging.WARNING,
        stream=sys.stderr,
        format="conductor: %(levelname)s: %(message)s",
    )
    raw = sys.stdin.buffer.read()
    with contextlib.suppress(OSError):
        sys.stdin.close()
    exit_code, response = handle_request(raw)
    response_stream.write(response)
    response_stream.flush()
    return exit_code


# ---------------------------------------------------------------------------
# Launcher side
# ---------------------------------------------------------------------------


def helper_argv(interpreter: str | None = None) -> list[str]:
    """Return the helper command; ``-P`` keeps a stray cwd package off ``sys.path``.

    Args:
        interpreter: A console-capable Python to use instead of
            ``sys.executable`` (which is ``pythonw.exe`` under a windowless
            Windows supervisor).
    """
    return [interpreter or sys.executable, "-P", "-m", "conductor.cli.bg_launcher"]


def helper_env() -> dict[str, str]:
    """Return a copy of this environment with UTF-8 mode forced for the helper."""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    return env


def handoff_timeout() -> float | None:
    """Return the watchdog for one helper handoff, or ``None`` for no bound.

    Exceeds every readiness deadline the helper itself enforces, plus
    startup and cleanup allowance, so the watchdog never truncates a valid
    launch. A non-finite ``CONDUCTOR_WEB_BG_START_TIMEOUT`` means the helper
    may wait indefinitely, so the watchdog is disabled to match.
    """
    total = (
        _STARTUP_ALLOWANCE_SECONDS
        + bg_runner._DASHBOARD_WAIT_SECONDS
        + bg_runner._RUN_RECORD_WAIT_SECONDS
        + bg_runner._RUN_RECORD_REPROBE_SECONDS
        + bg_runner._resolve_start_timeout()
        + _CLEANUP_ALLOWANCE_SECONDS
    )
    return total if math.isfinite(total) else None


def _log_pattern(run_id: str) -> str:
    return bg_runner._capture_log_pattern(run_id)


def _unconfirmed(
    run_id: str,
    web_port: int,
    reason: str,
    *,
    helper_pid: int | None = None,
    helper_reaped: bool = False,
) -> BackgroundLaunchUnconfirmedError:
    return BackgroundLaunchUnconfirmedError(
        run_id=run_id,
        web_port=web_port,
        reason=reason,
        log_pattern=_log_pattern(run_id),
        helper_pid=helper_pid,
        helper_reaped=helper_reaped,
    )


def _unconfirmed_from_payload(
    payload: Any, *, run_id: str, web_port: int, helper_pid: int | None
) -> BackgroundLaunchUnconfirmedError | None:
    """Rebuild the helper's structured unconfirmed failure, or ``None`` if malformed."""
    if not isinstance(payload, dict):
        return None
    if payload.get("run_id") != run_id or payload.get("web_port") != web_port:
        return None
    reason = payload.get("reason")
    pids = payload.get("surviving_pids")
    child_pid = payload.get("child_pid")
    if not isinstance(reason, str) or not isinstance(pids, list):
        return None
    if not all(type(pid) is int and pid > 0 for pid in pids):
        return None
    if child_pid is not None and (type(child_pid) is not int or child_pid <= 0):
        return None
    return BackgroundLaunchUnconfirmedError(
        run_id=run_id,
        web_port=web_port,
        reason=reason,
        log_pattern=_log_pattern(run_id),
        surviving_pids=tuple(pids),
        child_pid=child_pid,
        helper_pid=helper_pid,
        helper_reaped=True,
    )


@dataclass(frozen=True)
class _HelperCleanupOutcome:
    confirmed: bool
    """Whether the helper's own exit and reaping were confirmed."""
    diagnostic: str
    interruption: BaseException | None = None


def _kill_windows_tree(pid: int) -> str | None:
    """Force-kill *pid* and its descendants, returning a failure description or ``None``."""
    try:
        result = subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=_WINDOWS_TREE_KILL_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"tree kill timed out after {_WINDOWS_TREE_KILL_TIMEOUT_SECONDS:.0f} seconds"
    except Exception as exc:
        return f"tree kill failed: {type(exc).__name__}: {exc}"
    if result.returncode != 0:
        diagnostic = f"tree kill exited with code {result.returncode}"
        if result.stdout:
            excerpt = result.stdout[:1024].decode("utf-8", errors="replace").strip()
            if len(result.stdout) > 1024:
                excerpt += " [truncated]"
            diagnostic += f": {excerpt}"
        return diagnostic
    return None


def _kill_and_reap(helper: subprocess.Popen[bytes], *, run_id: str) -> _HelperCleanupOutcome:
    """Kill the helper (its whole remaining tree on Windows) and reap it.

    On Windows the tree is killed before the direct handle, because killing a
    venv trampoline first would sever the ancestry ``taskkill /T`` follows to
    the real interpreter and any workflow it spawned. POSIX kills only the
    helper. Every step is bounded and runs regardless of earlier failures.
    """
    failures: list[str] = []
    interruption: BaseException | None = None
    tree_status = ""
    if sys.platform == "win32":
        try:
            tree_failure = _kill_windows_tree(helper.pid)
        except BaseException as exc:
            interruption = exc
            tree_failure = f"tree kill interrupted: {type(exc).__name__}: {exc}"
        if tree_failure is None:
            tree_status = "; process tree kill succeeded"
        else:
            tree_status = "; process tree kill UNRESOLVED"
            failures.append(tree_failure)
    kill_error: BaseException | None = None
    try:
        helper.kill()
    except BaseException as exc:
        kill_error = exc
        if not isinstance(exc, Exception) and interruption is None:
            interruption = exc
    confirmed = False
    try:
        helper.communicate(timeout=_REAP_AFTER_KILL_SECONDS)
        confirmed = True
    except BaseException as exc:
        if not isinstance(exc, Exception) and interruption is None:
            interruption = exc
        failures.append(f"pipe draining failed: {type(exc).__name__}: {exc}")
        # A broken pipe must not prevent an independent attempt to reap the helper.
        try:
            helper.wait(timeout=_REAP_AFTER_KILL_SECONDS)
            confirmed = True
        except BaseException as wait_exc:
            if not isinstance(wait_exc, Exception) and interruption is None:
                interruption = wait_exc
            failures.append(f"reaping failed: {type(wait_exc).__name__}: {wait_exc}")
    if kill_error is not None and not (isinstance(kill_error, ProcessLookupError) and confirmed):
        failures.insert(0, f"kill failed: {type(kill_error).__name__}: {kill_error}")
    status = "exit and reaping confirmed" if confirmed else "cleanup UNRESOLVED"
    diagnostic = f"Launch helper PID {helper.pid} (run_id={run_id}): {status}{tree_status}"
    if failures:
        diagnostic += "; " + "; ".join(failures)
        logging.getLogger(__name__).warning("%s", diagnostic)
    return _HelperCleanupOutcome(
        confirmed=confirmed, diagnostic=diagnostic, interruption=interruption
    )


def _launch_from_payload(payload: Any, *, run_id: str, web_port: int) -> BackgroundLaunch | None:
    """Build the launch a success payload describes, or ``None`` if it is not trustworthy."""
    if not isinstance(payload, dict) or set(payload) != set(_LAUNCH_FIELDS):
        return None
    for name in ("url", "stderr_log", "stdout_log", "run_id"):
        if not isinstance(payload[name], str):
            return None
    for name in ("workflow_started", "still_running", "run_record_written"):
        if type(payload[name]) is not bool:
            return None
    if payload["run_id"] != run_id or payload["url"] != f"http://127.0.0.1:{web_port}":
        return None
    try:
        return BackgroundLaunch(
            url=payload["url"],
            stderr_log=Path(payload["stderr_log"]),
            stdout_log=Path(payload["stdout_log"]),
            run_id=payload["run_id"],
            workflow_started=payload["workflow_started"],
            still_running=payload["still_running"],
            run_record_written=payload["run_record_written"],
        )
    except ValueError:
        return None


def interpret_response(
    stdout: bytes,
    returncode: int,
    *,
    run_id: str,
    web_port: int,
    helper_pid: int | None = None,
) -> BackgroundLaunch:
    """Turn a reaped helper's output into a launch, a launch error, or an unconfirmed error.

    Args:
        stdout: The helper's complete response bytes.
        returncode: The reaped helper's exit status.
        run_id: The run ID the launch requested.
        web_port: The dashboard port the launch requested.
        helper_pid: The helper's process ID, recorded on unconfirmed errors.

    Raises:
        RuntimeError: The helper reported the existing launch-gate failure.
        BackgroundLaunchUnconfirmedError: The helper reported a failure whose
            child may have survived, or anything else that is not a
            well-formed success for *run_id* with a zero exit status.
    """

    def unconfirmed(reason: str) -> BackgroundLaunchUnconfirmedError:
        return _unconfirmed(run_id, web_port, reason, helper_pid=helper_pid, helper_reaped=True)

    try:
        response = json.loads(stdout.decode("ascii"))
    except (UnicodeDecodeError, ValueError):
        detail = "no launch result" if not stdout.strip() else "a malformed launch result"
        raise unconfirmed(f"the launch helper exited with code {returncode} and {detail}") from None

    if not isinstance(response, dict) or response.get("version") != PROTOCOL_VERSION:
        raise unconfirmed("the launch helper returned an unrecognized result")

    ok = response.get("ok")
    if ok is False and returncode == _EXIT_LAUNCH_FAILED and isinstance(response.get("error"), str):
        raise RuntimeError(response["error"])
    if ok is False and returncode == _EXIT_UNCONFIRMED and "unconfirmed" in response:
        error = _unconfirmed_from_payload(
            response["unconfirmed"], run_id=run_id, web_port=web_port, helper_pid=helper_pid
        )
        if error is not None:
            raise error
        raise unconfirmed("the launch helper's unconfirmed result did not match the requested run")
    if ok is True and returncode == _EXIT_OK:
        launch = _launch_from_payload(response.get("launch"), run_id=run_id, web_port=web_port)
        if launch is not None:
            return launch
        raise unconfirmed("the launch helper's result did not match the requested run")
    raise unconfirmed(f"the launch helper exited with code {returncode} and an inconsistent result")


def _forward_helper_stderr(data: bytes | None) -> None:
    """Log a captured helper stderr, so warnings survive a windowless launcher."""
    if not data:
        return
    text = data[-8192:].decode("utf-8", errors="replace").strip()
    if text:
        logging.getLogger(__name__).warning("Launch helper stderr: %s", text)


def launch_via_helper(
    *,
    cmd: list[str],
    web_port: int,
    pid_workflow_ref: Path,
    run_id: str,
    cwd: Path | None,
    env_overrides: Mapping[str, str] | None = None,
    interpreter: str | None = None,
    windowless: bool = False,
) -> BackgroundLaunch:
    """Run the background spawn and readiness gate in a short-lived helper process.

    Returns only after the helper exits and is reaped, protecting the workflow from
    ordinary live-descendant traversal. POSIX adoption (not present on Windows)
    may remain under an ancestor Linux subreaper; ancestor jobs or cgroups still apply.

    Args:
        cmd: The fully assembled workflow argv.
        web_port: The already-resolved dashboard port.
        pid_workflow_ref: The workflow or checkpoint path naming the logs.
        run_id: The preallocated run ID.
        cwd: The workflow's working directory (already validated), or ``None``.
        env_overrides: Environment variables for the workflow child only,
            sent over the request pipe. Neither this process's nor the
            helper's environment is modified.
        interpreter: Console-capable Python for the helper, or ``None`` for
            ``sys.executable``.
        windowless: Windows only: start the helper (and, through the request,
            the workflow) with ``CREATE_NO_WINDOW``. The helper's stderr is
            then captured and logged rather than inherited, because a
            windowless launcher has no console to inherit.

    Returns:
        The helper's :class:`BackgroundLaunch`.

    Raises:
        RuntimeError: The helper could not be started, or it reported the
            existing launch-gate failure.
        BackgroundLaunchUnconfirmedError: The helper crashed, timed out, or
            returned an untrustworthy result. A timeout, communication
            failure, or interruption first runs :func:`_kill_and_reap`,
            which on Windows attempts to kill the helper's remaining tree.
    """
    request = encode_request(
        cmd=cmd,
        web_port=web_port,
        pid_workflow_ref=pid_workflow_ref,
        run_id=run_id,
        cwd=cwd,
        env_overrides=env_overrides,
        windowless=windowless,
    )
    capture_stderr = windowless or sys.stderr is None
    creationflags = bg_runner._CREATE_NO_WINDOW if windowless and sys.platform == "win32" else 0
    try:
        helper = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            helper_argv(interpreter) if interpreter is not None else helper_argv(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if capture_stderr else None,
            close_fds=True,
            env=helper_env(),
            creationflags=creationflags,
        )
    except OSError as exc:
        raise RuntimeError(f"Failed to start background launch helper: {exc}") from exc

    timeout = handoff_timeout()
    try:
        stdout, stderr = helper.communicate(request, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        cleanup = _kill_and_reap(helper, run_id=run_id)
        error = _unconfirmed(
            run_id,
            web_port,
            f"the launch helper did not finish within {exc.timeout:.0f} seconds. "
            f"{cleanup.diagnostic}",
            helper_pid=helper.pid,
            helper_reaped=cleanup.confirmed,
        )
        if cleanup.interruption is not None:
            logging.getLogger(__name__).error("%s", error)
            raise cleanup.interruption from exc
        raise error from None
    except Exception as exc:
        cleanup = _kill_and_reap(helper, run_id=run_id)
        error = _unconfirmed(
            run_id,
            web_port,
            f"communication with the launch helper failed: {type(exc).__name__}: {exc}. "
            f"{cleanup.diagnostic}",
            helper_pid=helper.pid,
            helper_reaped=cleanup.confirmed,
        )
        if cleanup.interruption is not None:
            logging.getLogger(__name__).error("%s", error)
            raise cleanup.interruption from exc
        raise error from exc
    except BaseException as exc:
        cleanup = _kill_and_reap(helper, run_id=run_id)
        logging.getLogger(__name__).error(
            "%s",
            _unconfirmed(
                run_id,
                web_port,
                f"the launch helper handoff was interrupted by {type(exc).__name__}. "
                f"{cleanup.diagnostic}",
            ),
        )
        raise

    if capture_stderr:
        _forward_helper_stderr(stderr)
    return interpret_response(
        stdout, helper.returncode, run_id=run_id, web_port=web_port, helper_pid=helper.pid
    )


if __name__ == "__main__":
    sys.exit(main())
