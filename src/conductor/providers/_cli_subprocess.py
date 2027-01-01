"""Shared subprocess, streaming, schema, and session helpers for CLI-backed providers.

Used by :mod:`conductor.providers.cursor` and :mod:`conductor.providers.antigravity`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
import sys
import time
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
) -> dict[str, str]:
    """Encode ``(session_key, cwd) -> session_id`` entries with a provider prefix."""
    merged = {**restored, **current}
    return {f"{namespace}{json.dumps([key, cwd])}": sid for (key, cwd), sid in merged.items()}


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


@dataclass
class SubprocessStreamResult:
    """Outcome of running a streaming NDJSON CLI subprocess."""

    returncode: int | None
    stderr: str
    interrupted: bool = False
    timed_out: bool = False


async def stop_subprocess(proc: asyncio.subprocess.Process) -> None:
    """Gracefully stop a subprocess (SIGINT → terminate → kill) and wait for exit."""
    if proc.returncode is not None:
        return
    if sys.platform != "win32":
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.send_signal(signal.SIGINT)
        try:
            await asyncio.wait_for(proc.wait(), timeout=_GRACEFUL_STOP_SECONDS)
            return
        except TimeoutError:
            pass
    with contextlib.suppress(ProcessLookupError, OSError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=_TERMINATE_GRACE_SECONDS)
        return
    except TimeoutError:
        pass
    with contextlib.suppress(ProcessLookupError, OSError):
        proc.kill()
    with contextlib.suppress(Exception):
        await proc.wait()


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
    """Spawn a CLI subprocess, write stdin, and stream stdout lines as NDJSON.

    Enforces ``interrupt_signal`` and ``timeout_seconds`` across the entire
    read loop and guarantees the child process is terminated and reaped on
    timeout, interrupt, or cancellation.
    """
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
    stderr_chunks: list[bytes] = []

    async def _drain_stderr() -> None:
        assert proc.stderr is not None
        while True:
            chunk = await proc.stderr.read(65536)
            if not chunk:
                break
            stderr_chunks.append(chunk)

    stderr_task = asyncio.create_task(_drain_stderr())
    interrupt_task: asyncio.Task[bool] | None = (
        asyncio.create_task(interrupt_signal.wait()) if interrupt_signal is not None else None
    )

    interrupted = False
    timed_out = False

    try:
        # Write stdin payload and close stdin so the CLI receives EOF.
        assert proc.stdin is not None
        try:
            proc.stdin.write(stdin_payload)
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with contextlib.suppress(OSError):
                proc.stdin.close()

        assert proc.stdout is not None
        while True:
            if interrupt_signal is not None and interrupt_signal.is_set():
                interrupted = True
                break

            remaining: float | None = None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break

            read_task = asyncio.create_task(proc.stdout.readline())
            waitables: list[asyncio.Task[Any]] = [read_task]
            if interrupt_task is not None and not interrupt_task.done():
                waitables.append(interrupt_task)

            done, _ = await asyncio.wait(
                waitables,
                timeout=remaining,
                return_when=asyncio.FIRST_COMPLETED,
            )

            if interrupt_task is not None and interrupt_task in done:
                read_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await read_task
                interrupted = True
                break

            if read_task not in done:
                read_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await read_task
                timed_out = True
                break

            raw_line = read_task.result()
            if not raw_line:
                break
            text_line = raw_line.decode("utf-8", errors="replace").strip()
            if text_line:
                on_line(text_line)

        if interrupted or timed_out:
            await stop_subprocess(proc)
        else:
            if deadline is not None:
                wait_rem = max(0.0, deadline - time.monotonic())
                try:
                    await asyncio.wait_for(proc.wait(), timeout=wait_rem)
                except TimeoutError:
                    timed_out = True
                    await stop_subprocess(proc)
            else:
                await proc.wait()
    except asyncio.CancelledError:
        await stop_subprocess(proc)
        raise
    finally:
        if interrupt_task is not None and not interrupt_task.done():
            interrupt_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await interrupt_task
        if not stderr_task.done():
            try:
                await asyncio.wait_for(stderr_task, timeout=1.0)
            except TimeoutError:
                stderr_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await stderr_task
        else:
            with contextlib.suppress(Exception):
                stderr_task.result()

    stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
    return SubprocessStreamResult(
        returncode=proc.returncode,
        stderr=stderr_text,
        interrupted=interrupted,
        timed_out=timed_out,
    )
