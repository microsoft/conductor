"""Cursor CLI provider implementation.

Executes Conductor agents by invoking the Cursor Agent CLI (``agent`` /
``cursor-agent``) in headless streaming NDJSON mode
(``--print --output-format stream-json --stream-partial-output``).

Error Handling Strategy:
- ValidationError: Invalid inputs or output schema violations.
- ProviderError: Missing CLI binary, authentication failures, subprocess errors,
  timeouts, or unrecoverable JSON parse failures.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, cast

from conductor.exceptions import ProviderError, ValidationError, classify_failure
from conductor.providers._cli_subprocess import (
    append_schema_instruction,
    approval_refusal,
    as_optional_int,
    build_prompt_schema,
    decode_session_key_map,
    decode_session_owner_map,
    encode_session_key_map,
    fire_event,
    format_dialog_prompt,
    is_approval_event,
    parse_and_validate_output,
    prepend_system_prompt,
    resolve_cli_binary,
    resolve_parse_recovery_attempts,
    resolve_working_dir,
    run_cli_command,
    run_streaming_subprocess,
    sanitize_cli_stderr,
    sum_optional_int,
)
from conductor.providers._event_format import emit_parse_recovery_event
from conductor.providers._recovery_prompt import build_parse_recovery_prompt
from conductor.providers.base import AgentOutput, AgentProvider, EventCallback
from conductor.providers.capabilities import ProviderCapabilities
from conductor.session_resume import (
    CURSOR_SESSION_KEY_NAMESPACE,
    RecoveryLedger,
    ResumeRecord,
    current_invocation,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from conductor.config.schema import AgentDef
    from conductor.execution.types import ManagedWorkspaceContext

logger = logging.getLogger(__name__)

CursorMode = Literal["agent", "plan", "ask"]
CursorSandbox = Literal["enabled", "disabled"]

_CLI_CANDIDATES: tuple[str, ...] = ("cursor-agent", "agent")
_CLI_ENV_VAR = "CURSOR_CLI_PATH"


def is_cursor_cli_available(cli_path: str | None = None) -> bool:
    """Return ``True`` when the Cursor Agent CLI binary is resolvable."""
    return (
        resolve_cli_binary(_CLI_CANDIDATES, configured_path=cli_path, env_var=_CLI_ENV_VAR)
        is not None
    )


@dataclass
class _CursorTurnState:
    """Mutable state accumulated while parsing one Cursor CLI ``stream-json`` turn."""

    session_id: str | None = None
    model: str | None = None
    result_text: str | None = None
    streamed_chunks: list[str] = field(default_factory=list)
    pending_deltas: list[str] = field(default_factory=list)
    terminal_seen: bool = False
    is_error: bool = False
    error_message: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    tokens_used: int | None = None
    last_call_input_tokens: int | None = None
    raw_events: list[dict[str, Any]] = field(default_factory=list)


def _extract_cursor_tool_name(tool_call: dict[str, Any]) -> str:
    """Derive a compact tool name from Cursor's ``tool_call`` payload."""
    fn = tool_call.get("function")
    if isinstance(fn, dict) and isinstance(fn.get("name"), str) and fn["name"]:
        return fn["name"]
    for key, label in (
        ("readToolCall", "read"),
        ("writeToolCall", "write"),
        ("editToolCall", "edit"),
        ("shellToolCall", "shell"),
        ("grepToolCall", "grep"),
        ("globToolCall", "glob"),
        ("lsToolCall", "ls"),
        ("mcpToolCall", "mcp"),
    ):
        if key in tool_call:
            return label
    keys = sorted(tool_call.keys())
    return keys[0] if keys else "tool"


def _extract_cursor_usage(
    usage: dict[str, Any],
) -> tuple[int | None, int | None, int | None, int | None, int | None]:
    """Normalize Cursor's camelCase usage dict to Conductor's cache-inclusive convention.

    Cursor CLI subtracts ``cacheReadTokens`` and ``cacheWriteTokens`` from
    ``inputTokens`` before emitting NDJSON. Conductor requires ``input_tokens``
    to include both cache buckets so pricing counts each physical token once.
    """
    raw_input = as_optional_int(usage.get("inputTokens"))
    output_tokens = as_optional_int(usage.get("outputTokens"))
    cache_read = as_optional_int(usage.get("cacheReadTokens"))
    cache_write = as_optional_int(usage.get("cacheWriteTokens"))

    input_tokens: int | None = None
    if raw_input is not None or cache_read is not None or cache_write is not None:
        input_tokens = (raw_input or 0) + (cache_read or 0) + (cache_write or 0)

    tokens_used: int | None = None
    if input_tokens is not None and output_tokens is not None:
        tokens_used = input_tokens + output_tokens

    return input_tokens, output_tokens, cache_read, cache_write, tokens_used


class CursorProvider(AgentProvider):
    """Cursor Agent CLI provider (``agent`` / ``cursor-agent``).

    Spawns ``agent -p --output-format stream-json --stream-partial-output``
    with prompts fed on stdin and parses NDJSON events into Conductor's
    streaming callbacks and :class:`AgentOutput`.
    """

    CAPABILITIES = ProviderCapabilities(
        tier="experimental",
        # Cursor CLI reads MCP config only from .cursor/mcp.json and
        # ~/.cursor/mcp.json; it exposes no --mcp-config or --strict-mcp-config
        # flag to inject workflow runtime.mcp_servers per-session or suppress
        # ambient MCP servers.
        mcp_tools=False,
        # Cursor CLI has no per-agent tool allowlist flag (only --mode plan|ask).
        workflow_tools_passthrough=False,
        empty_tools_supported=False,
        streaming_events=True,
        agent_reasoning_events=True,
        # Cursor CLI has no standalone --effort flag; effort is only accepted
        # via bracket suffixes on select parameterized models (e.g.
        # 'model[effort=high]') and is not universally supported.
        reasoning_effort=None,
        # Cursor CLI has no --json-schema flag; enforced via prompt injection
        # plus in-session --resume parse recovery.
        structured_output="prompt_injection",
        interrupt=True,
        max_session_seconds=True,
        checkpoint_resume=True,
        session_continuity=True,
        generation_reset=True,
        usage_tracking=True,
        concurrent_safe=True,
        working_dir=True,
        skills=True,
        plugins=False,
        upstream_pin="cursor-agent CLI",
        maintainer="(community contribution)",
    )

    @property
    def supports_continuation(self) -> bool:
        """Cursor resumes a completed run via ``--resume <session_id>``."""
        return True

    @property
    def connection_error_hint(self) -> str | None:
        """Sanitized failure hint from the most recent ``validate_connection``."""
        return self._connection_error_hint

    def __init__(
        self,
        model: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        cli_path: str | None = None,
        cursor_mode: CursorMode | None = None,
        cursor_force: bool | None = None,
        cursor_sandbox: CursorSandbox | None = None,
        cursor_trust: bool | None = None,
        cursor_approve_mcps: bool | None = None,
        max_session_seconds: float | None = None,
    ) -> None:
        """Initialize the Cursor CLI provider."""
        self._cli_path = cli_path
        binary = resolve_cli_binary(_CLI_CANDIDATES, configured_path=cli_path, env_var=_CLI_ENV_VAR)
        if binary is None:
            raise ProviderError(
                "Cursor provider requires the Cursor Agent CLI (`agent` or `cursor-agent`) on PATH",
                suggestion=(
                    "Install the Cursor CLI (`agent`), ensure it is on PATH, or set "
                    "`runtime.provider.cli_path` / `CURSOR_CLI_PATH`."
                ),
                provider_name="cursor",
                is_retryable=False,
            )
        self._binary = binary
        self._default_model = model
        self._api_key = api_key
        self._base_url = base_url
        if base_url and not api_key:
            raise ProviderError(
                "Cursor custom base_url requires an explicit api_key; ambient "
                "CURSOR_API_KEY and CURSOR_AUTH_TOKEN are never forwarded to it.",
                suggestion=(
                    "Set runtime.provider.api_key explicitly (for example, from an env var)."
                ),
                provider_name="cursor",
                is_retryable=False,
            )
        self._cursor_mode = cursor_mode
        self._cursor_force = bool(cursor_force)
        self._cursor_sandbox = cursor_sandbox
        self._cursor_trust = bool(cursor_trust)
        self._cursor_approve_mcps = (
            bool(cursor_approve_mcps) if cursor_approve_mcps is not None else False
        )
        self._default_max_session_seconds = max_session_seconds
        self._connection_error_hint: str | None = None

        # Keyed session continuity: (session_key, cwd) -> session_id
        self._session_ids: dict[tuple[str, str], str] = {}
        self._resume_session_ids: dict[tuple[str, str], str] = {}
        self._session_owners: dict[tuple[str, str], str] = {}
        self._active_session_keys: set[tuple[str, str]] = set()
        # Invocation-scoped checkpoint recovery ledger.
        self._recovery = RecoveryLedger("cursor")

    def _build_env(self) -> dict[str, str]:
        """Build child process environment, passing API key via env (never argv)."""
        env = dict(os.environ)
        env["CURSOR_EMIT_MODEL_CALL_USAGE"] = "1"
        if self._api_key:
            env["CURSOR_API_KEY"] = self._api_key
        if self._base_url:
            env["CURSOR_API_ENDPOINT"] = self._base_url
            env.pop("CURSOR_AUTH_TOKEN", None)
        return env

    def _build_command(
        self,
        *,
        cwd: str,
        model: str | None,
        resume_session_id: str | None,
        disable_tools: bool,
        force_ask_mode: bool = False,
    ) -> list[str]:
        """Construct the Cursor CLI command line for one headless turn."""
        cmd = [
            self._binary,
            "-p",
            "--output-format",
            "stream-json",
            "--stream-partial-output",
            "--workspace",
            cwd,
        ]
        if model:
            cmd.extend(["--model", model])
        if force_ask_mode or disable_tools:
            cmd.extend(["--mode", "ask"])
        elif self._cursor_mode in ("plan", "ask"):
            cmd.extend(["--mode", self._cursor_mode])

        read_only = force_ask_mode or disable_tools or self._cursor_mode in ("plan", "ask")
        if not read_only and self._cursor_force:
            cmd.append("--force")
        if self._cursor_trust and not read_only:
            cmd.append("--trust")
        if self._cursor_approve_mcps and not read_only:
            cmd.append("--approve-mcps")
        if self._cursor_sandbox is not None:
            cmd.extend(["--sandbox", self._cursor_sandbox])
        if resume_session_id:
            cmd.extend(["--resume", resume_session_id])
        return cmd

    def _handle_ndjson_line(
        self,
        line: str,
        state: _CursorTurnState,
        event_callback: EventCallback | None,
        on_session_id: Any = None,
    ) -> None:
        """Parse one NDJSON line emitted by Cursor CLI ``--output-format stream-json``."""
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            # Non-JSON lines (e.g. notices) are ignored for structured parsing.
            logger.debug("Cursor CLI non-JSON stdout line: %s", line[:200])
            return
        if not isinstance(obj, dict):
            return
        if is_approval_event(obj):
            raise approval_refusal("cursor")

        state.raw_events.append(obj)
        event_type = obj.get("type")
        subtype = obj.get("subtype")

        sid = obj.get("session_id")
        if isinstance(sid, str) and sid and state.session_id is None:
            state.session_id = sid
            if callable(on_session_id):
                on_session_id(sid)

        if event_type == "system" and subtype == "init":
            model_name = obj.get("model")
            if isinstance(model_name, str) and model_name:
                state.model = model_name
        elif event_type == "thinking" and subtype == "delta":
            text = obj.get("text")
            if isinstance(text, str) and text:
                fire_event(event_callback, "agent_reasoning", {"content": text})
        elif event_type == "assistant":
            message = obj.get("message")
            if isinstance(message, dict):
                content = message.get("content")
                if isinstance(content, list):
                    text_parts = [
                        item["text"]
                        for item in content
                        if isinstance(item, dict)
                        and item.get("type") == "text"
                        and isinstance(item.get("text"), str)
                    ]
                    joined = "".join(text_parts)
                    if joined:
                        if (
                            subtype != "delta"
                            and state.pending_deltas
                            and joined == "".join(state.pending_deltas)
                        ):
                            state.pending_deltas.clear()
                            return
                        state.streamed_chunks.append(joined)
                        state.pending_deltas.append(joined)
                        if subtype in ("completed", "final"):
                            state.pending_deltas.clear()
                        fire_event(event_callback, "agent_message", {"content": joined})
        elif event_type == "tool_call":
            state.pending_deltas.clear()
            raw_call = obj.get("tool_call")
            tool_name = (
                _extract_cursor_tool_name(raw_call) if isinstance(raw_call, dict) else "tool"
            )
            payload: dict[str, Any] = {"tool_name": tool_name}
            if isinstance(obj.get("call_id"), str):
                payload["call_id"] = obj["call_id"]
            if subtype == "started":
                fire_event(event_callback, "agent_tool_start", payload)
            elif subtype == "completed":
                fire_event(event_callback, "agent_tool_complete", payload)
        elif event_type == "usage" and subtype == "model_call":
            usage = obj.get("usage")
            if isinstance(usage, dict):
                call_in, _, _, _, _ = _extract_cursor_usage(usage)
                if call_in is not None:
                    state.last_call_input_tokens = call_in
        elif event_type == "result":
            state.terminal_seen = True
            state.pending_deltas.clear()
            res_text = obj.get("result")
            if isinstance(res_text, str):
                state.result_text = res_text
            if obj.get("is_error") or subtype == "error":
                state.is_error = True
                err = obj.get("error") or res_text or "Cursor CLI returned an error result"
                state.error_message = str(err)
            usage = obj.get("usage")
            if isinstance(usage, dict):
                in_tok, out_tok, cr_tok, cw_tok, total_tok = _extract_cursor_usage(usage)
                state.input_tokens = in_tok
                state.output_tokens = out_tok
                state.cache_read_tokens = cr_tok
                state.cache_write_tokens = cw_tok
                state.tokens_used = total_tok

    async def _run_turn(
        self,
        *,
        prompt: str,
        cwd: str,
        model: str | None,
        resume_session_id: str | None,
        disable_tools: bool,
        timeout_seconds: float | None,
        interrupt_signal: asyncio.Event | None,
        event_callback: EventCallback | None,
        agent_name: str,
        on_session_id: Any = None,
        force_ask_mode: bool = False,
    ) -> tuple[_CursorTurnState, bool]:
        """Run one Cursor CLI turn and return ``(state, was_interrupted)``."""
        cmd = self._build_command(
            cwd=cwd,
            model=model,
            resume_session_id=resume_session_id,
            disable_tools=disable_tools,
            force_ask_mode=force_ask_mode,
        )
        state = _CursorTurnState()
        result = await run_streaming_subprocess(
            cmd,
            stdin_payload=prompt.encode("utf-8"),
            cwd=cwd,
            env=self._build_env(),
            on_line=lambda line: self._handle_ndjson_line(
                line, state, event_callback, on_session_id=on_session_id
            ),
            interrupt_signal=interrupt_signal,
            timeout_seconds=timeout_seconds,
            provider_name="cursor",
        )

        if result.interrupted:
            return state, True

        if result.timed_out:
            raise ProviderError(
                f"Agent '{agent_name}' timed out after {timeout_seconds} seconds "
                "under the configured max_session_seconds limit.",
                provider_name="cursor",
                is_retryable=True,
            )

        if state.is_error:
            raise ProviderError(
                f"Cursor CLI execution failed for agent '{agent_name}': "
                f"{sanitize_cli_stderr(state.error_message or '', self._api_key)}",
                suggestion=(
                    "Verify Cursor authentication (`agent status` / CURSOR_API_KEY) and model name."
                ),
                provider_name="cursor",
                failure_kind="provider_error",
            )

        if result.returncode not in (0, None):
            detail = sanitize_cli_stderr(
                result.stderr or state.error_message or f"exit code {result.returncode}",
                self._api_key,
            )
            raise ProviderError(
                f"Cursor CLI exited with code {result.returncode} "
                f"for agent '{agent_name}': {detail}",
                suggestion="Run `agent status` to verify login or set CURSOR_API_KEY.",
                provider_name="cursor",
                failure_kind="provider_error",
            )

        if not state.terminal_seen:
            raise ProviderError(
                f"Cursor CLI exited without a terminal result event for agent '{agent_name}'.",
                suggestion="Check `agent status` and the configured model/permissions.",
                provider_name="cursor",
                is_retryable=False,
            )
        return state, False

    async def execute(
        self,
        agent: AgentDef,
        context: dict[str, Any],
        rendered_prompt: str,
        *,
        tools: list[str] | None = None,
        interrupt_signal: asyncio.Event | None = None,
        event_callback: EventCallback | None = None,
        skill_directories: list[str] | None = None,
        custom_agents: list[dict[str, Any]] | None = None,
        extra_mcp_servers: dict[str, Any] | None = None,
        continuation_state: object | None = None,
        suppress_mcp_servers: bool = False,
        managed_workspace: ManagedWorkspaceContext | None = None,
    ) -> AgentOutput:
        """Execute an agent via the Cursor CLI.

        Args:
            agent: Agent definition from workflow config.
            context: Accumulated workflow context (already rendered into ``rendered_prompt``).
            rendered_prompt: Jinja2-rendered user prompt.
            tools: Non-empty allowlists are refused; internal callers may request read-only mode.
            interrupt_signal: Monitored during streaming; sends SIGINT and returns partial output.
            event_callback: Receives streaming ``agent_turn_start``, ``agent_message``,
                ``agent_reasoning``, ``agent_tool_start``, and ``agent_tool_complete`` events.
            skill_directories: Ignored. Cursor uses Conductor's eager skill preamble injection.
            custom_agents: Ignored. Declares ``plugins=False``.
            extra_mcp_servers: Ignored. Declares ``mcp_tools=False``.
            continuation_state: Optional session ID string from a completed execution on this
                provider; resumes that conversation with ``rendered_prompt`` as the next turn.
            suppress_mcp_servers: Ignored. Declares ``mcp_tools=False``.
            managed_workspace: Refused; managed local workspaces are not supported.
        """
        if managed_workspace is not None:
            raise ProviderError(
                "cursor does not support managed local workspaces",
                provider_name="cursor",
                is_retryable=False,
            )
        del context, skill_directories, custom_agents, extra_mcp_servers

        if agent.tools == [] and not suppress_mcp_servers:
            raise ProviderError(
                f"Agent '{agent.name}' declares 'tools: []', but Cursor's read-only mode "
                "still retains built-in tools. Remove 'tools: []' or use another provider.",
                provider_name="cursor",
                is_retryable=False,
            )

        if tools:
            raise ProviderError(
                f"Agent '{agent.name}' declares tools={tools!r}, but the Cursor CLI provider "
                "does not support per-agent workflow tool allowlists.",
                suggestion=("Remove the 'tools:' field to use Cursor's default tools."),
                provider_name="cursor",
                is_retryable=False,
            )

        resolved_model = agent.model or self._default_model
        resolved_cwd = resolve_working_dir(agent)
        resolved_timeout = (
            agent.max_session_seconds
            if agent.max_session_seconds is not None
            else self._default_max_session_seconds
        )
        disable_tools = agent.tools == [] and suppress_mcp_servers

        # Concurrency guard for per-agent session_key
        session_key = agent.session_key
        slot = (session_key, resolved_cwd) if session_key is not None else None
        if slot is not None:
            if slot in self._active_session_keys:
                raise ProviderError(
                    f"Agent '{agent.name}' declares session_key={session_key!r} under "
                    f"working_dir={resolved_cwd!r}, which is already in flight.",
                    suggestion=(
                        "Give concurrent executions distinct session_key values, run them "
                        "under different working_dir values, or serialize them."
                    ),
                    provider_name="cursor",
                    is_retryable=False,
                )
            self._active_session_keys.add(slot)

        scope = current_invocation()
        recovery_settings: dict[str, str | None] = {
            "model": resolved_model,
            "cwd": resolved_cwd,
        }

        try:
            # Consume restored recovery candidate synchronously before any await.
            recovery_session_id: str | None = None
            if scope is not None:
                candidate = self._recovery.take(scope)
                if candidate is not None and candidate.settings.get("cwd") == resolved_cwd:
                    recovery_session_id = candidate.session

            resume_session_id: str | None = None
            is_continuing = False
            if isinstance(continuation_state, str) and continuation_state:
                resume_session_id = continuation_state
                is_continuing = True
            elif recovery_session_id:
                resume_session_id = recovery_session_id
                is_continuing = True
                if scope is not None:
                    self._recovery.track(
                        ResumeRecord(
                            provider="cursor",
                            identity=scope,
                            session=recovery_session_id,
                            settings=recovery_settings,
                        )
                    )
            elif slot is not None:
                resume_session_id = self._session_ids.get(slot) or self._resume_session_ids.get(
                    slot
                )
                is_continuing = resume_session_id is not None

            new_owner = slot is not None and self._session_owners.get(slot) != agent.name
            prompt = (
                rendered_prompt
                if is_continuing and not new_owner
                else prepend_system_prompt(agent.system_prompt, rendered_prompt)
            )
            schema_for_prompt: dict[str, Any] | None = None
            if agent.output:
                schema_for_prompt = build_prompt_schema(agent.output)
                prompt = append_schema_instruction(prompt, schema_for_prompt)

            fire_event(event_callback, "agent_turn_start", {"turn": "awaiting_model"})

            def _track_session(sid: str) -> None:
                if slot is not None:
                    self._session_ids[slot] = sid
                    self._session_owners[slot] = agent.name
                if scope is not None:
                    self._recovery.track(
                        ResumeRecord(
                            provider="cursor",
                            identity=scope,
                            session=sid,
                            settings=recovery_settings,
                        )
                    )

            state, interrupted = await self._run_turn(
                prompt=prompt,
                cwd=resolved_cwd,
                model=resolved_model,
                resume_session_id=resume_session_id,
                disable_tools=disable_tools,
                timeout_seconds=resolved_timeout,
                interrupt_signal=interrupt_signal,
                event_callback=event_callback,
                agent_name=agent.name,
                on_session_id=_track_session,
            )

            final_session_id = state.session_id or resume_session_id
            if final_session_id and slot is not None:
                self._session_ids[slot] = final_session_id
                self._session_owners[slot] = agent.name

            raw_text = (
                state.result_text
                if state.result_text is not None
                else "".join(state.streamed_chunks)
            )
            actual_model = (
                resolved_model
                if resolved_model and resolved_model != "auto"
                else state.model or resolved_model
            )

            if interrupted:
                return AgentOutput(
                    content={"text": raw_text} if not agent.output else {"partial_text": raw_text},
                    raw_response={"events": state.raw_events, "session_id": final_session_id},
                    tokens_used=state.tokens_used,
                    input_tokens=state.input_tokens,
                    output_tokens=state.output_tokens,
                    cache_read_tokens=state.cache_read_tokens,
                    cache_write_tokens=state.cache_write_tokens,
                    last_call_input_tokens=state.last_call_input_tokens,
                    model=actual_model,
                    partial=True,
                    continuation_state=None,
                )

            recovery_states: list[_CursorTurnState] = []
            if not agent.output:
                content: dict[str, Any] = {"text": raw_text}
            else:
                content, recovery_states = await self._parse_with_recovery(
                    raw_text,
                    cast("dict[str, Any]", schema_for_prompt),
                    agent=agent,
                    cwd=resolved_cwd,
                    model=resolved_model,
                    session_id=final_session_id,
                    disable_tools=disable_tools,
                    timeout_seconds=resolved_timeout,
                    interrupt_signal=interrupt_signal,
                    event_callback=event_callback,
                )

            input_tokens = state.input_tokens
            output_tokens = state.output_tokens
            cache_read_tokens = state.cache_read_tokens
            cache_write_tokens = state.cache_write_tokens
            tokens_used = state.tokens_used
            last_call_input_tokens = state.last_call_input_tokens

            for rec in recovery_states:
                input_tokens = sum_optional_int(input_tokens, rec.input_tokens)
                output_tokens = sum_optional_int(output_tokens, rec.output_tokens)
                cache_read_tokens = sum_optional_int(cache_read_tokens, rec.cache_read_tokens)
                cache_write_tokens = sum_optional_int(cache_write_tokens, rec.cache_write_tokens)
                tokens_used = sum_optional_int(tokens_used, rec.tokens_used)
                if rec.last_call_input_tokens is not None:
                    last_call_input_tokens = rec.last_call_input_tokens
                elif rec.input_tokens is not None:
                    last_call_input_tokens = None
                if rec.session_id:
                    final_session_id = rec.session_id
                    if slot is not None:
                        self._session_ids[slot] = final_session_id

            if scope is not None:
                self._recovery.complete(scope)

            return AgentOutput(
                content=content,
                raw_response={
                    "result": raw_text,
                    "session_id": final_session_id,
                    "events": state.raw_events,
                },
                tokens_used=tokens_used,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
                last_call_input_tokens=last_call_input_tokens,
                model=actual_model,
                partial=False,
                continuation_state=final_session_id,
            )
        finally:
            if slot is not None:
                self._active_session_keys.discard(slot)

    async def _parse_with_recovery(
        self,
        response: str,
        schema: dict[str, Any],
        *,
        agent: AgentDef,
        cwd: str,
        model: str | None,
        session_id: str | None,
        disable_tools: bool,
        timeout_seconds: float | None,
        interrupt_signal: asyncio.Event | None,
        event_callback: EventCallback | None,
    ) -> tuple[dict[str, Any], list[_CursorTurnState]]:
        """Parse and validate structured output, re-prompting in-session via ``--resume``."""
        last_error: str | None = None
        last_schema_failure: ValidationError | None = None
        max_recovery = resolve_parse_recovery_attempts(agent)
        recovery_states: list[_CursorTurnState] = []
        current_session_id = session_id

        for attempt in range(max_recovery + 1):
            content, failure, schema_failure = parse_and_validate_output(response, agent)
            if content is not None:
                return content, recovery_states

            last_error = str(failure)
            last_schema_failure = schema_failure
            if attempt >= max_recovery:
                break

            emit_parse_recovery_event(
                event_callback,
                attempt=attempt + 1,
                max_attempts=max_recovery,
                is_schema_failure=schema_failure is not None,
                error=last_error,
            )

            recovery_prompt = build_parse_recovery_prompt(
                last_error,
                response,
                schema,
                is_schema_failure=schema_failure is not None,
            )
            rec_state, interrupted = await self._run_turn(
                prompt=recovery_prompt,
                cwd=cwd,
                model=model,
                resume_session_id=current_session_id,
                disable_tools=disable_tools,
                timeout_seconds=timeout_seconds,
                interrupt_signal=interrupt_signal,
                event_callback=None,
                agent_name=agent.name,
            )
            if interrupted:
                raise ProviderError(
                    f"Agent '{agent.name}' was interrupted during parse recovery",
                    provider_name="cursor",
                    is_retryable=False,
                )
            if rec_state.session_id:
                current_session_id = rec_state.session_id
            recovery_states.append(rec_state)
            response = (
                rec_state.result_text
                if rec_state.result_text is not None
                else "".join(rec_state.streamed_chunks)
            )

        expected_fields = list(agent.output.keys()) if agent.output else []
        if last_schema_failure is not None:
            raise classify_failure(last_schema_failure, "schema_error")

        raise ProviderError(
            f"Failed to parse structured output after {max_recovery} "
            f"recovery attempts: {last_error}",
            suggestion=(
                f"Agent was expected to return JSON with fields: {expected_fields}. "
                "Consider simplifying the output schema or making the prompt more explicit."
            ),
            provider_name="cursor",
            failure_kind="parse_error",
        )

    async def execute_dialog_turn(
        self,
        system_prompt: str,
        user_message: str,
        history: list[dict[str, str]] | None = None,
        model: str | None = None,
        *,
        managed_workspace: ManagedWorkspaceContext | None = None,
        working_dir: str | None = None,
    ) -> str:
        """Execute a lightweight stateless dialog turn in Cursor CLI ``ask`` mode."""
        if managed_workspace is not None:
            raise ProviderError(
                "cursor does not support managed local workspaces",
                provider_name="cursor",
                is_retryable=False,
            )
        cwd = working_dir or os.getcwd()
        prompt = format_dialog_prompt(system_prompt, user_message, history)
        state, interrupted = await self._run_turn(
            prompt=prompt,
            cwd=cwd,
            model=model or self._default_model,
            resume_session_id=None,
            disable_tools=True,
            timeout_seconds=self._default_max_session_seconds,
            interrupt_signal=None,
            event_callback=None,
            agent_name="dialog",
            force_ask_mode=True,
        )
        if interrupted:
            raise ProviderError("Cursor dialog turn was interrupted", provider_name="cursor")
        return (
            state.result_text if state.result_text is not None else "".join(state.streamed_chunks)
        )

    async def validate_connection(self) -> bool:
        """Verify Cursor CLI is executable and has credentials or an active login."""
        self._connection_error_hint = None
        if not (os.path.isfile(self._binary) and os.access(self._binary, os.X_OK)):
            self._connection_error_hint = f"Cursor CLI not executable: {self._binary}"
            return False

        env = self._build_env()
        if env.get("CURSOR_API_KEY") or env.get("CURSOR_AUTH_TOKEN"):
            return True

        try:
            proc, stdout, stderr = await run_cli_command(
                [self._binary, "status"], env=env, timeout=15.0
            )
        except Exception as exc:
            self._connection_error_hint = f"Failed to run `{self._binary} status`: {exc}"
            return False

        combined = sanitize_cli_stderr(
            (stdout + stderr).decode("utf-8", errors="replace"), self._api_key
        )
        lower = combined.lower()
        if (
            proc.returncode == 0
            and "not logged in" not in lower
            and "authentication required" not in lower
        ):
            return True
        self._connection_error_hint = (
            combined.splitlines()[0]
            if combined
            else "Not logged in to Cursor CLI (run `agent login` or set CURSOR_API_KEY)"
        )
        return False

    async def list_models(self) -> list[str] | None:
        """Enumerate available models via ``agent models`` (best-effort, never raises)."""
        try:
            proc, stdout, _ = await run_cli_command(
                [self._binary, "models"], env=self._build_env(), timeout=20.0
            )
        except Exception:
            return None
        if proc.returncode != 0:
            return None

        models: list[str] = []
        for raw_line in stdout.decode("utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith(("Available", "Tip:", "Error:", "-", "─", "═")):
                continue
            token = line.split()[0]
            if token and not token.startswith("("):
                models.append(token)
        return models

    async def close(self) -> None:
        """No persistent daemon owned by this provider."""

    async def reset_for_generation(self) -> None:
        """Clear generation-local session maps and recovery ledger."""
        if self._active_session_keys:
            raise ProviderError(
                "cursor cannot reset for a new workflow generation "
                "while a keyed session is in flight",
                provider_name="cursor",
                is_retryable=False,
            )
        self._session_ids.clear()
        self._resume_session_ids.clear()
        self._session_owners.clear()
        self._recovery.clear()

    def get_session_ids(self) -> dict[str, str]:
        """Export namespaced ``(session_key, cwd)`` session IDs for checkpoints."""
        return encode_session_key_map(
            CURSOR_SESSION_KEY_NAMESPACE,
            self._resume_session_ids,
            self._session_ids,
            self._session_owners,
        )

    def set_resume_session_ids(self, ids: dict[str, str]) -> None:
        """Restore namespaced ``(session_key, cwd)`` session IDs from checkpoints."""
        self._resume_session_ids = decode_session_key_map(CURSOR_SESSION_KEY_NAMESPACE, ids)
        self._session_owners = decode_session_owner_map(CURSOR_SESSION_KEY_NAMESPACE, ids)

    def restore_resume_records(self, records: Iterable[ResumeRecord]) -> None:
        """Restore invocation-scoped recovery records from a checkpoint."""
        self._recovery.restore(records)

    def get_resume_records(self) -> list[ResumeRecord]:
        """Return unfinished invocations with captured session IDs."""
        return self._recovery.export()
