"""Shared subprocess, streaming, schema, and session helpers for CLI-backed providers.

Used by :mod:`conductor.providers.cursor` and :mod:`conductor.providers.antigravity`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from conductor.exceptions import ProviderError, ValidationError
from conductor.executor.output import parse_json_output, validate_output
from conductor.providers._output_shape import normalize_agent_output
from conductor.providers._schema import (
    SchemaDepthError,
    build_json_schema_properties,
    build_prompt_schema_properties,
)

if TYPE_CHECKING:
    from conductor.config.schema import AgentDef, OutputField
    from conductor.providers.base import EventCallback

logger = logging.getLogger(__name__)

MAX_PARSE_RECOVERY_ATTEMPTS = 3
MAX_SCHEMA_DEPTH = 10
_GRACEFUL_STOP_SECONDS = 3.0
_TERMINATE_GRACE_SECONDS = 2.0
_EXIT_POLL_SECONDS = 0.05
_EXIT_DRAIN_SECONDS = 0.25
_EXIT_DRAIN_MAX_SECONDS = 5.0
_STDERR_LIMIT = 4096
_CREDENTIAL_ENV = (
    "CURSOR_API_KEY",
    "CURSOR_AUTH_TOKEN",
    "GROK_BUILD_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "COPILOT_PROVIDER_API_KEY",
    "COPILOT_PROVIDER_BEARER_TOKEN",
    "COPILOT_PROVIDER_RUNTIME_TOKEN",
)
_APPROVAL_PATTERN = re.compile(
    r"(?im)^[ \t]*(?:⚠\ufe0f?[ \t]*)?(?:"
    r"(?:approval|permission) (?:is )?required\b(?:[.!:]|$)|"
    r"(?:waiting|awaiting) for (?:your )?(?:approval|permission)\b(?:[.!:]|$)|"
    r"(?:this (?:action|operation|command) )?requires (?:your )?(?:approval|permission)"
    r"\b(?:[.!:]|$)|"
    r"do you want to proceed\s*\?|"
    r"do you trust this (?:workspace|directory|folder)\s*\?|"
    r"do you trust the contents of this (?:directory|folder|workspace)[ \t]*\?[ \t]*$|"
    r"(?:trust this workspace|workspace trust(?: is)? required)\s*(?:[?!:]|$)|"
    r"(?:this )?workspace is not trusted\b(?:[.!:]|$)|"
    r"press enter to approve\b(?:[.!:]|$)|"
    r"approve this (?:action|operation|command|workspace|request)\s*[?!.:]|"
    r"(?:warning|error|notice):\s*(?:approval|permission) (?:is )?required\b(?:[.!:]|$)"
    r")"
)


def resolve_cli_binary(
    candidates: tuple[str, ...],
    *,
    configured_path: str | None = None,
    env_var: str | None = None,
) -> str | None:
    """Resolve an executable path from explicit config, env override, or ``PATH``."""
    explicit = configured_path or (os.environ.get(env_var) if env_var else None)
    if explicit:
        expanded = str(Path(explicit).expanduser())
        if os.path.sep in expanded or (os.path.altsep and os.path.altsep in expanded):
            return expanded if os.path.isfile(expanded) and os.access(expanded, os.X_OK) else None
        return shutil.which(expanded)
    for name in candidates:
        found = shutil.which(name)
        if found:
            return found
    return None


def fire_event(callback: EventCallback | None, event: str, data: dict[str, Any]) -> None:
    """Invoke ``event_callback`` safely, swallowing any callback exception."""
    if callback is None:
        return
    try:
        callback(event, data)
    except Exception:
        logger.debug("Error in event_callback for %s", event, exc_info=True)


def sum_optional_int(a: int | None, b: int | None) -> int | None:
    """Sum two optional integer counts, treating ``None`` as absent."""
    if a is None:
        return b
    if b is None:
        return a
    return a + b


def as_optional_int(value: Any) -> int | None:
    """Convert a JSON numeric value to ``int`` (rejecting booleans)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def build_prompt_schema(schema: dict[str, OutputField], depth: int = 0) -> dict[str, Any]:
    """Build a prompt-facing schema description from ``OutputField`` definitions."""
    try:
        return build_prompt_schema_properties(schema, depth=depth, max_depth=MAX_SCHEMA_DEPTH)
    except SchemaDepthError as exc:
        raise ValidationError(
            f"Schema nesting depth exceeds maximum of {MAX_SCHEMA_DEPTH} levels",
            suggestion="Simplify your output schema to reduce nesting depth",
        ) from exc


def build_json_schema(schema: dict[str, OutputField]) -> dict[str, Any]:
    """Build a root JSON Schema object for CLI ``--json-schema`` enforcement."""
    try:
        properties = build_json_schema_properties(schema, max_depth=MAX_SCHEMA_DEPTH)
    except SchemaDepthError as exc:
        raise ValidationError(
            f"Schema nesting depth exceeds maximum of {MAX_SCHEMA_DEPTH} levels",
            suggestion="Simplify your output schema to reduce nesting depth",
        ) from exc
    result: dict[str, Any] = {
        "type": "object",
        "properties": properties,
    }
    required = [name for name, field in schema.items() if field.required]
    if required:
        result["required"] = required
    return result


def prepend_system_prompt(system_prompt: str | None, user_prompt: str) -> str:
    """Prepend a system prompt block for CLIs without a ``--system-prompt`` flag."""
    if not system_prompt or not system_prompt.strip():
        return user_prompt
    return f"<system>\n{system_prompt.strip()}\n</system>\n\n{user_prompt}"


def append_schema_instruction(prompt: str, schema: dict[str, Any]) -> str:
    """Append JSON output schema instructions to a prompt."""
    schema_desc = json.dumps(schema, indent=2)
    return (
        f"{prompt}\n\n"
        f"**IMPORTANT: You MUST respond with a JSON object matching this schema:**\n"
        f"```json\n{schema_desc}\n```\n"
        f"Return ONLY the JSON object, no other text."
    )


def format_dialog_prompt(
    system_prompt: str,
    user_message: str,
    history: list[dict[str, str]] | None = None,
) -> str:
    """Format a stateless single-turn dialog prompt with optional prior turns."""
    parts: list[str] = []
    if system_prompt.strip():
        parts.append(f"<system>\n{system_prompt.strip()}\n</system>")
    if history:
        transcript_lines = [
            f"{turn.get('role', 'user').capitalize()}: {turn.get('content', '')}"
            for turn in history
        ]
        parts.append(
            "<conversation_history>\n" + "\n".join(transcript_lines) + "\n</conversation_history>"
        )
    parts.append(user_message)
    return "\n\n".join(parts)


def parse_and_validate_output(
    response: str | dict[str, Any],
    agent: AgentDef,
) -> tuple[dict[str, Any] | None, Exception | None, ValidationError | None]:
    """Parse (when string) and validate output against ``agent.output``.

    Splits JSON syntax errors from schema validation failures because
    :func:`parse_json_output` wraps syntax errors in :class:`ValidationError` too.
    """
    if isinstance(response, dict):
        parsed: Any = response
    else:
        try:
            parsed = parse_json_output(response)
        except (json.JSONDecodeError, ValueError, ValidationError) as exc:
            return (None, exc, None)

    try:
        normalized = normalize_agent_output(parsed, agent.output)  # type: ignore[arg-type]
        validate_output(
            normalized,
            agent.output,  # type: ignore[arg-type]
            warn_undeclared_keys=True,
        )
    except ValidationError as exc:
        return (None, exc, exc)

    return (normalized, None, None)


def resolve_parse_recovery_attempts(agent: AgentDef) -> int:
    """Resolve the parse recovery budget from ``agent.retry`` or default."""
    retry = agent.retry
    if retry is not None and retry.max_parse_recovery_attempts is not None:
        return retry.max_parse_recovery_attempts
    return MAX_PARSE_RECOVERY_ATTEMPTS


def resolve_working_dir(agent: AgentDef) -> str:
    """Resolve ``agent.working_dir`` or fall back to current process cwd."""
    if agent.working_dir:
        return agent.working_dir
    try:
        return os.getcwd()
    except OSError as exc:
        raise ProviderError(
            f"Agent '{agent.name}' declares no working_dir and the process working "
            f"directory is unavailable: {exc}",
            suggestion="Set an explicit working_dir on the agent or runtime.",
            is_retryable=False,
        ) from exc


def encode_session_key_map(
    namespace: str,
    restored: dict[tuple[str, str], str],
    current: dict[tuple[str, str], str],
    owners: dict[tuple[str, str], str] | None = None,
) -> dict[str, str]:
    """Encode ``(session_key, cwd) -> session_id`` entries with a provider prefix."""
    merged = {**restored, **current}
    encoded = {f"{namespace}{json.dumps([key, cwd])}": sid for (key, cwd), sid in merged.items()}
    for (key, cwd), owner in (owners or {}).items():
        if (key, cwd) in merged:
            encoded[f"{namespace}{json.dumps([key, cwd, 'owner'])}"] = owner
    return encoded


def decode_session_key_map(namespace: str, ids: dict[str, str]) -> dict[tuple[str, str], str]:
    """Decode namespaced ``(session_key, cwd) -> session_id`` entries from a checkpoint."""
    restored: dict[tuple[str, str], str] = {}
    for raw_key, sid in ids.items():
        if not raw_key.startswith(namespace) or not isinstance(sid, str) or not sid:
            continue
        try:
            parsed = json.loads(raw_key.removeprefix(namespace))
        except (ValueError, TypeError):
            logger.debug("Ignoring unreadable session map entry %r", raw_key)
            continue
        if not (
            isinstance(parsed, list)
            and len(parsed) == 2
            and all(isinstance(part, str) for part in parsed)
        ):
            logger.debug("Ignoring malformed session map entry %r", raw_key)
            continue
        key, cwd = parsed
        restored[(key, cwd)] = sid
    return restored


def decode_session_owner_map(namespace: str, ids: dict[str, str]) -> dict[tuple[str, str], str]:
    """Decode optional agent-name ownership entries without changing legacy session keys."""
    owners: dict[tuple[str, str], str] = {}
    for raw_key, owner in ids.items():
        if not raw_key.startswith(namespace) or not isinstance(owner, str):
            continue
        try:
            parsed = json.loads(raw_key.removeprefix(namespace))
        except (ValueError, TypeError):
            continue
        if (
            isinstance(parsed, list)
            and len(parsed) == 3
            and parsed[2] == "owner"
            and all(isinstance(part, str) for part in parsed[:2])
        ):
            owners[(parsed[0], parsed[1])] = owner
    return owners


def _credential_values(
    configured_key: str | None = None, environment: dict[str, str] | None = None
) -> list[str]:
    """Get known child/ambient credentials in longest-first order."""
    values: set[str] = {configured_key} if configured_key else set()
    for name in _CREDENTIAL_ENV:
        for source in (os.environ, environment or {}):
            value = source.get(name)
            if value:
                values.add(value)
    ordered = list(values)
    ordered.sort(key=lambda value: len(value), reverse=True)
    return ordered


def sanitize_cli_stderr(
    text: str, configured_key: str | None = None, *, environment: dict[str, str] | None = None
) -> str:
    """Redact known credentials before returning a bounded stderr tail."""
    for value in _credential_values(configured_key, environment):
        text = text.replace(value, "[REDACTED]")
    tail = text.encode("utf-8", errors="replace")[-_STDERR_LIMIT:].decode("utf-8", errors="ignore")
    return tail.strip()


def approval_prompt(text: str) -> bool:
    """Recognize explicit headless approval prompts without matching ordinary model text."""
    return _APPROVAL_PATTERN.search(text) is not None


def approval_refusal(provider_name: str) -> ProviderError:
    """Explain how to opt in when a headless CLI asks for interactive approval."""
    settings = (
        "cursor_force: true (tool approval) or cursor_trust: true (workspace trust)"
        if provider_name == "cursor"
        else "agy_skip_permissions: true (tool approval)"
    )
    return ProviderError(
        f"The {provider_name} CLI requested interactive approval in headless mode; "
        f"Conductor cannot answer it. Enable {settings} only for trusted workflows.",
        provider_name=provider_name,
        is_retryable=False,
    )


def is_approval_event(obj: dict[str, Any]) -> bool:
    """Recognize structured CLI permission requests, not text emitted by the model."""
    event = str(obj.get("type") or obj.get("event") or "").lower()
    subtype = str(obj.get("subtype") or "").lower()
    if event in {
        "permission_request",
        "permission_required",
        "approval_request",
        "approval_required",
    }:
        return True
    if subtype in {"permission_request", "approval_request", "requires_approval"}:
        return True
    for data in (obj, obj.get("step_update"), obj.get("result"), obj.get("tool_call")):
        if isinstance(data, dict):
            if any(
                data.get(key) is True
                for key in ("requires_approval", "approval_required", "requiresApproval")
            ):
                return True
            if data.get("step_type") in ("permission_request", "approval_request"):
                return True
            state = data.get("state")
            if isinstance(state, str) and state.lower() in {
                "waiting_for_approval",
                "awaiting_approval",
                "requires_approval",
            }:
                return True
    return False


@dataclass
class SubprocessStreamResult:
    """Outcome of running a streaming NDJSON CLI subprocess."""

    returncode: int | None
    stderr: str
    interrupted: bool = False
    timed_out: bool = False


async def stop_subprocess(proc: asyncio.subprocess.Process) -> None:
    """Gracefully stop a subprocess group (SIGINT → terminate → kill) and reap the child."""

    def _signal(sig: signal.Signals, *, force: bool = False) -> None:
        if sys.platform == "win32":
            if sig == signal.SIGINT:
                with contextlib.suppress(OSError, ProcessLookupError):
                    proc.send_signal(signal.CTRL_BREAK_EVENT)
                return
            if force and proc.returncode is None:
                # taskkill's /T covers descendants even if they ignore CTRL_BREAK.
                with contextlib.suppress(OSError):
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=_TERMINATE_GRACE_SECONDS,
                        check=False,
                    )
            with contextlib.suppress(OSError, ProcessLookupError):
                proc.terminate()
        else:
            with contextlib.suppress(OSError, ProcessLookupError):
                os.killpg(proc.pid, sig)

    async def _wait(seconds: float) -> bool:
        if proc.returncode is not None:
            return True
        try:
            await asyncio.wait_for(_watch_exit(proc), timeout=seconds)
        except TimeoutError:
            return False
        return True

    _signal(signal.SIGINT)
    if not await _wait(_GRACEFUL_STOP_SECONDS):
        _signal(signal.SIGTERM)
        if not await _wait(_TERMINATE_GRACE_SECONDS):
            _signal(getattr(signal, "SIGKILL", signal.SIGTERM), force=True)
    if sys.platform != "win32":
        # The leader may exit on SIGINT while descendants still hold its pipes.
        _signal(signal.SIGKILL)
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=_TERMINATE_GRACE_SECONDS)


async def _watch_exit(proc: asyncio.subprocess.Process) -> None:
    """Observe exit independently of stdout pipes inherited by grandchildren (also on 3.12)."""
    while proc.returncode is None:
        await asyncio.sleep(_EXIT_POLL_SECONDS)


async def _cancel_task(task: asyncio.Task[Any] | None) -> None:
    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def run_cli_command(
    cmd: list[str], *, env: dict[str, str] | None = None, timeout: float
) -> tuple[asyncio.subprocess.Process, bytes, bytes]:
    """Run a short helper command without inheriting stdin; kill it on any failed wait."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        start_new_session=sys.platform != "win32",
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        if sys.platform == "win32"
        else 0,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return proc, stdout, stderr
    except BaseException:
        await stop_subprocess(proc)
        raise


async def run_streaming_subprocess(
    cmd: list[str],
    *,
    stdin_payload: bytes,
    cwd: str,
    env: dict[str, str] | None,
    on_line: Callable[[str], None],
    interrupt_signal: asyncio.Event | None = None,
    timeout_seconds: float | None = None,
    provider_name: str,
) -> SubprocessStreamResult:
    """Run a CLI group, enforcing deadlines and interrupts while writing and reading."""
    if interrupt_signal is not None and interrupt_signal.is_set():
        return SubprocessStreamResult(returncode=None, stderr="", interrupted=True)

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
            limit=16 * 1024 * 1024,  # 16 MiB line buffer for large tool/result JSON frames
            start_new_session=sys.platform != "win32",
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            if sys.platform == "win32"
            else 0,
        )
    except OSError as exc:
        raise ProviderError(
            f"Failed to launch {provider_name} CLI ({cmd[0]!r}): {exc}",
            suggestion=(
                f"Verify that the {provider_name} CLI binary is installed, executable, "
                f"and that working_dir ({cwd!r}) exists."
            ),
            provider_name=provider_name,
            is_retryable=False,
        ) from exc

    deadline = (time.monotonic() + timeout_seconds) if timeout_seconds is not None else None
    stderr_chunks: deque[bytes] = deque(maxlen=1)
    approval = asyncio.Event()
    credentials = _credential_values(environment=env)
    stderr_overlap = max((len(value.encode("utf-8")) for value in credentials), default=1)
    stderr_overlap = max(stderr_overlap, 1)
    stderr_limit = _STDERR_LIMIT + stderr_overlap

    async def _drain_stderr() -> None:
        assert proc.stderr is not None
        recent = b""
        while True:
            chunk = await proc.stderr.read(65536)
            if not chunk:
                break
            recent = (recent + chunk)[-1024:]
            if approval_prompt(recent.decode("utf-8", errors="replace")):
                approval.set()
            previous = stderr_chunks[0] if stderr_chunks else b""
            stderr_chunks.clear()
            stderr_chunks.append((previous + chunk)[-stderr_limit:])

    stderr_task = asyncio.create_task(_drain_stderr())
    interrupt_task: asyncio.Task[bool] | None = (
        asyncio.create_task(interrupt_signal.wait()) if interrupt_signal is not None else None
    )
    exit_task = asyncio.create_task(_watch_exit(proc))
    approval_task = asyncio.create_task(approval.wait())

    async def _write_stdin() -> None:
        assert proc.stdin is not None
        try:
            proc.stdin.write(stdin_payload)
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with contextlib.suppress(OSError):
                proc.stdin.close()

    write_task = asyncio.create_task(_write_stdin())
    read_task: asyncio.Task[bytes] | None = None
    interrupted = False
    timed_out = False
    drain_deadline: float | None = None
    drain_cap: float | None = None
    exit_observed = False
    try:
        assert proc.stdout is not None
        while True:
            if interrupt_signal is not None and interrupt_signal.is_set():
                interrupted = True
                break
            if approval.is_set():
                raise approval_refusal(provider_name)
            if proc.returncode is not None and drain_deadline is None:
                drain_deadline = time.monotonic() + _EXIT_DRAIN_SECONDS
                drain_cap = time.monotonic() + _EXIT_DRAIN_MAX_SECONDS
            limits = [value for value in (deadline, drain_deadline, drain_cap) if value is not None]
            remaining = max(0.0, min(limits) - time.monotonic()) if limits else None
            if remaining == 0:
                if deadline is not None and deadline <= time.monotonic():
                    timed_out = True
                if (
                    drain_cap is not None
                    and drain_cap <= time.monotonic()
                    or read_task is None
                    or not read_task.done()
                ):
                    break
            if read_task is None:
                read_task = asyncio.create_task(proc.stdout.readline())
            waitables: list[asyncio.Task[Any]] = [read_task, exit_task, write_task, approval_task]
            if interrupt_task is not None and not interrupt_task.done():
                waitables.append(interrupt_task)
            done = {task for task in (read_task, approval_task) if task.done()}
            if exit_task.done() and not exit_observed:
                done.add(exit_task)
            if not done:
                done, _ = await asyncio.wait(
                    [task for task in waitables if not task.done()],
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            if interrupt_task is not None and interrupt_task.done():
                interrupted = True
                break
            if approval.is_set():
                raise approval_refusal(provider_name)
            if write_task.done():
                write_task.result()
            if read_task in done:
                try:
                    raw_line = read_task.result()
                except ValueError as exc:
                    raise ProviderError(
                        f"{provider_name} CLI emitted an oversized stdout line (maximum 16 MiB)",
                        provider_name=provider_name,
                        is_retryable=False,
                    ) from exc
                read_task = None
                if not raw_line:
                    break
                text_line = raw_line.decode("utf-8", errors="replace").strip()
                if text_line:
                    on_line(text_line)
                if drain_deadline is not None:
                    drain_deadline = time.monotonic() + _EXIT_DRAIN_SECONDS
            if exit_task in done:
                exit_task.result()
                exit_observed = True
            if proc.returncode is not None and drain_deadline is None:
                drain_deadline = time.monotonic() + _EXIT_DRAIN_SECONDS
                drain_cap = time.monotonic() + _EXIT_DRAIN_MAX_SECONDS
        if interrupted or timed_out:
            await stop_subprocess(proc)
        else:
            if proc.returncode is None:
                if deadline is not None:
                    remaining = max(0.0, deadline - time.monotonic())
                    try:
                        await asyncio.wait_for(_watch_exit(proc), timeout=remaining)
                    except TimeoutError:
                        timed_out = True
                        await stop_subprocess(proc)
                else:
                    await _watch_exit(proc)
    except asyncio.CancelledError:
        await stop_subprocess(proc)
        raise
    except ProviderError:
        await stop_subprocess(proc)
        raise
    except Exception as exc:
        await stop_subprocess(proc)
        raise ProviderError(
            f"{provider_name} CLI subprocess failed: {type(exc).__name__}",
            provider_name=provider_name,
            is_retryable=False,
        ) from exc
    except BaseException:
        await stop_subprocess(proc)
        raise
    finally:
        await _cancel_task(interrupt_task)
        await _cancel_task(exit_task)
        await _cancel_task(approval_task)
        await _cancel_task(read_task)
        await _cancel_task(write_task)
        if proc.stdin is not None:
            with contextlib.suppress(OSError):
                proc.stdin.close()
        if not stderr_task.done():
            try:
                await asyncio.wait_for(stderr_task, timeout=_EXIT_DRAIN_SECONDS)
            except TimeoutError:
                await _cancel_task(stderr_task)
        elif not stderr_task.cancelled():
            stderr_task.result()

    stderr_text = sanitize_cli_stderr(
        b"".join(stderr_chunks).decode("utf-8", errors="replace"), environment=env
    )
    if not interrupted and not timed_out and approval_prompt(stderr_text):
        await stop_subprocess(proc)
        raise approval_refusal(provider_name)
    return SubprocessStreamResult(
        returncode=proc.returncode,
        stderr=stderr_text,
        interrupted=interrupted,
        timed_out=timed_out,
    )
