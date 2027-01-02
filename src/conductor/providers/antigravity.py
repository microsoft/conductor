"""Antigravity CLI (``agy``) provider implementation.

Executes Conductor agents by invoking the Antigravity CLI (``agy``) in headless
streaming NDJSON mode (``--input-format stream-json --output-format stream-json``)
with prompts framed on stdin and native JSON Schema enforcement via
``--json-schema``.

Error Handling Strategy:
- ValidationError: Invalid inputs, unsupported reasoning effort, or output schema violations.
- ProviderError: Missing CLI binary, authentication failures, subprocess errors,
  timeouts, or unrecoverable JSON parse failures.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, cast

from conductor.exceptions import ProviderError, ValidationError, classify_failure
from conductor.providers._cli_subprocess import (
    approval_refusal,
    as_optional_int,
    build_json_schema,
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
from conductor.providers.reasoning import ReasoningEffort, resolve_reasoning_effort
from conductor.session_resume import (
    ANTIGRAVITY_SESSION_KEY_NAMESPACE,
    RecoveryLedger,
    ResumeRecord,
    current_invocation,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from conductor.config.schema import AgentDef
    from conductor.execution.types import ManagedWorkspaceContext

logger = logging.getLogger(__name__)

AntigravityMode = Literal["auto", "accept-edits", "plan"]

_CLI_CANDIDATES: tuple[str, ...] = ("agy",)
_CLI_ENV_VAR = "AGY_CLI_PATH"
_DEFAULT_AGENT_MODE = '{"agentMode":""}'
_DENIED_PERMISSION = re.compile(
    r"""(?i)(?:required\s+the|requires?\s+the|denied\s+the|missing\s+the)\s+"""
    r"""["'](?P<permission>[^"']+)["']\s+permission|"""
    r"""(?:permission\s+["'](?P<named>[^"']+)["']|"""
    r"""(?:permission\s+denied|denied\s+permission)\s*(?::|for)\s*["']?(?P<plain>[\w.-]+))"""
)
_SETTINGS_REJECTED = re.compile(
    r"(?i)(?:unknown|unrecognized|unsupported|invalid|unexpected|not supported|not recognized|"
    r"not defined|no such)\s+(?:(?:command.line\s+)?(?:flag|option|argument|field|key|setting)"
    r"\s*[:=]?\s*)?[\"'`-]*(?:settings|agentMode)\b|"
    r"(?:flag|option|field|key|setting)\s+[\"'`-]*(?:settings|agentMode)\b"
    r"[\"'`]*\s*(?:is\s+)?(?:unknown|unrecognized|unsupported|invalid|unexpected|not supported|"
    r"not recognized|not defined)|(?:settings|agentMode)[\"'`]*\s*(?:is\s+)?"
    r"(?:unknown|unrecognized|unsupported|invalid|unexpected|not supported|not recognized)"
)
_DENIAL_DIAGNOSTIC = re.compile(
    r"(?i)auto.denied|headless mode cannot prompt|permission denied|user denied permission"
)


def is_antigravity_cli_available(cli_path: str | None = None) -> bool:
    """Return ``True`` when the Antigravity CLI binary (``agy``) is resolvable."""
    return (
        resolve_cli_binary(_CLI_CANDIDATES, configured_path=cli_path, env_var=_CLI_ENV_VAR)
        is not None
    )


@dataclass
class _AgyTurnState:
    """Mutable state accumulated while parsing one ``agy`` ``stream-json`` turn."""

    conversation_id: str | None = None
    response_text: str | None = None
    structured_output: dict[str, Any] | None = None
    streamed_chunks: list[str] = field(default_factory=list)
    status: str | None = None
    terminal_seen: bool = False
    error_message: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    tokens_used: int | None = None
    last_call_input_tokens: int | None = None
    raw_events: list[dict[str, Any]] = field(default_factory=list)
    denied_permissions: list[str] = field(default_factory=list)
    text_lines: list[str] = field(default_factory=list)


def _denied_permissions(text: str) -> list[str]:
    """Extract CLI permission names without treating ordinary model text as an error."""
    permissions = []
    for match in _DENIED_PERMISSION.finditer(text):
        permission = match.group("permission") or match.group("named") or match.group("plain")
        if permission and permission not in permissions:
            permissions.append(permission)
    return permissions


def _add_denied_permission(permissions: list[str], permission: str) -> None:
    """Keep a single canonical name for an action reported in more than one frame."""
    if permission == "run_command":
        permission = "command"
    if permission not in permissions:
        permissions.append(permission)


def _deny_error(agent_name: str, permissions: list[str]) -> ProviderError:
    """Return a deterministic error for headless tool denial when no output survives."""
    names = ", ".join(permissions) if permissions else "tool permission (name not reported)"
    return ProviderError(
        f"Antigravity headless mode auto-denied permission {names} for agent '{agent_name}' "
        "and produced no output. Set agy_skip_permissions: true, or explicitly set "
        "agy_mode: auto / accept-edits; agy_mode: plan is read-only.",
        provider_name="antigravity",
        is_retryable=False,
    )


def _settings_error(agent_name: str, detail: str) -> ProviderError:
    """Fail closed when an installed CLI cannot honor the Default-mode setting."""
    return ProviderError(
        f"Antigravity CLI could not apply --settings with agentMode for agent '{agent_name}': "
        f"{sanitize_cli_stderr(detail)}. Upgrade agy to a version supporting --settings "
        "and the agentMode key; Conductor will not fall back to Auto mode.",
        provider_name="antigravity",
        is_retryable=False,
    )


def _extract_agy_usage(
    usage: dict[str, Any],
) -> tuple[int | None, int | None, int | None, int | None]:
    """Normalize ``agy``'s usage dict to Conductor's cache-inclusive convention.

    ``agy`` reports ``input_tokens``, ``output_tokens``, ``cache_read_tokens``,
    and ``total_tokens``. If ``total_tokens`` equals
    ``input_tokens + output_tokens + cache_read_tokens`` with non-zero
    ``cache_read_tokens``, fold ``cache_read_tokens`` into ``input_tokens``.
    """
    input_tokens = as_optional_int(usage.get("input_tokens"))
    output_tokens = as_optional_int(usage.get("output_tokens"))
    cache_read = as_optional_int(usage.get("cache_read_tokens"))
    total_tokens = as_optional_int(usage.get("total_tokens"))

    if (
        input_tokens is not None
        and output_tokens is not None
        and cache_read is not None
        and cache_read > 0
        and total_tokens is not None
        and input_tokens + output_tokens + cache_read == total_tokens
    ):
        input_tokens = input_tokens + cache_read

    if total_tokens is None and input_tokens is not None and output_tokens is not None:
        total_tokens = input_tokens + output_tokens

    return input_tokens, output_tokens, cache_read, total_tokens


class AntigravityProvider(AgentProvider):
    """Antigravity CLI (``agy``) provider.

    Spawns ``agy --input-format stream-json --output-format stream-json -p ""``
    with NDJSON user turns on stdin, native ``--effort`` and ``--json-schema``
    support, and ``--conversation`` resume.
    """

    CAPABILITIES = ProviderCapabilities(
        tier="experimental",
        # agy manages MCP servers globally via `agy mcp add` and exposes no
        # per-invocation --mcp-config / --strict-mcp-config isolation flag.
        mcp_tools=False,
        # agy has no per-agent tool allowlist flag (only --mode and --sandbox).
        workflow_tools_passthrough=False,
        empty_tools_supported=False,
        streaming_events=True,
        # agy counts thinking_tokens in usage but does not emit thinking text
        # deltas in print-mode stream-json output.
        agent_reasoning_events=False,
        reasoning_effort=("low", "medium", "high", "xhigh", "max"),
        structured_output="native",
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
        upstream_pin="agy (Antigravity CLI)",
        maintainer="(community contribution)",
    )

    @property
    def supports_continuation(self) -> bool:
        """Antigravity resumes a completed run via ``--conversation <id>``."""
        return True

    @property
    def connection_error_hint(self) -> str | None:
        """Sanitized failure hint from the most recent ``validate_connection``."""
        return self._connection_error_hint

    def __init__(
        self,
        model: str | None = None,
        cli_path: str | None = None,
        agy_mode: AntigravityMode | None = None,
        agy_sandbox: bool | None = None,
        agy_skip_permissions: bool | None = None,
        agy_disable_slash_commands: bool | None = None,
        max_session_seconds: float | None = None,
        default_reasoning_effort: ReasoningEffort | None = None,
    ) -> None:
        """Initialize the Antigravity CLI provider."""
        self._cli_path = cli_path
        binary = resolve_cli_binary(_CLI_CANDIDATES, configured_path=cli_path, env_var=_CLI_ENV_VAR)
        if binary is None:
            raise ProviderError(
                "Antigravity provider requires the Antigravity CLI (`agy`) on PATH",
                suggestion=(
                    "Install the Antigravity CLI (`agy`), ensure it is on PATH, or set "
                    "`runtime.provider.cli_path` / `AGY_CLI_PATH`."
                ),
                provider_name="antigravity",
                is_retryable=False,
            )
        self._binary = binary
        self._default_model = model
        self._agy_mode = agy_mode
        self._agy_sandbox = bool(agy_sandbox) if agy_sandbox is not None else False
        self._agy_skip_permissions = bool(agy_skip_permissions)
        self._agy_disable_slash_commands = (
            True if agy_disable_slash_commands is None else agy_disable_slash_commands
        )
        self._default_max_session_seconds = max_session_seconds
        self._default_reasoning_effort = default_reasoning_effort
        self._connection_error_hint: str | None = None

        # Keyed session continuity: (session_key, cwd) -> conversation_id
        self._session_ids: dict[tuple[str, str], str] = {}
        self._resume_session_ids: dict[tuple[str, str], str] = {}
        self._session_owners: dict[tuple[str, str], str] = {}
        self._active_session_keys: set[tuple[str, str]] = set()
        # Invocation-scoped checkpoint recovery ledger.
        self._recovery = RecoveryLedger("antigravity")

    def _build_command(
        self,
        *,
        model: str | None,
        effort: ReasoningEffort | None,
        resume_conversation_id: str | None,
        json_schema: dict[str, Any] | None,
        disable_tools: bool,
        timeout_seconds: float | None,
        force_plan_mode: bool = False,
    ) -> list[str]:
        """Construct the ``agy`` CLI command line for one headless turn."""
        cmd = [
            self._binary,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--no-server",
        ]
        if model:
            cmd.extend(["--model", model])
        if effort is not None:
            cmd.extend(["--effort", effort])
        if force_plan_mode or disable_tools:
            cmd.extend(["--mode", "plan"])
        elif self._agy_mode is not None:
            cmd.extend(["--mode", self._agy_mode])
        elif not self._agy_skip_permissions:
            cmd.extend(["--settings", _DEFAULT_AGENT_MODE])
        else:
            cmd.extend(["--mode", "auto"])

        if self._agy_sandbox:
            cmd.append("--sandbox")
        read_only = force_plan_mode or disable_tools or self._agy_mode == "plan"
        if not read_only and self._agy_skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        if self._agy_disable_slash_commands:
            cmd.append("--disable-slash-commands")
        if timeout_seconds is not None:
            cmd.extend(["--print-timeout", f"{max(1, int(math.ceil(timeout_seconds)))}s"])
        if json_schema is not None:
            cmd.extend(["--json-schema", json.dumps(json_schema, separators=(",", ":"))])
        if resume_conversation_id:
            cmd.extend(["--conversation", resume_conversation_id])
        # `-p` requires a value even when reading turns via `--input-format stream-json`.
        cmd.extend(["-p", ""])
        return cmd

    def _handle_ndjson_line(
        self,
        line: str,
        state: _AgyTurnState,
        event_callback: EventCallback | None,
        on_conversation_id: Any = None,
    ) -> None:
        """Parse one NDJSON line emitted by ``agy --output-format stream-json``."""
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            if line.strip():
                state.text_lines.append(line)
            logger.debug("agy non-JSON stdout line: %s", line[:200])
            return
        if not isinstance(obj, dict):
            return
        if is_approval_event(obj):
            raise approval_refusal("antigravity")

        state.raw_events.append(obj)
        event_name = obj.get("event")
        for key in ("error", "message"):
            value = obj.get(key)
            if isinstance(value, str) and _SETTINGS_REJECTED.search(value):
                state.error_message = value
            if isinstance(value, str):
                state.denied_permissions.extend(
                    item
                    for item in _denied_permissions(value)
                    if item not in state.denied_permissions
                )

        cid = obj.get("conversation_id")
        if not cid and isinstance(obj.get("step_update"), dict):
            cid = obj["step_update"].get("conversation_id")
        if not cid and isinstance(obj.get("result"), dict):
            cid = obj["result"].get("conversation_id")
        if isinstance(cid, str) and cid and state.conversation_id is None:
            state.conversation_id = cid
            if callable(on_conversation_id):
                on_conversation_id(cid)

        if event_name == "step_update":
            su = obj.get("step_update")
            if not isinstance(su, dict):
                return
            step_type = su.get("step_type")
            step_state = su.get("state")
            if step_state == "ERROR" and isinstance(su.get("tool_info"), dict):
                tool_error = su["tool_info"].get("error")
                if isinstance(tool_error, dict):
                    message = tool_error.get("message")
                    if isinstance(message, str):
                        state.denied_permissions.extend(
                            item
                            for item in _denied_permissions(message)
                            if item not in state.denied_permissions
                        )
                        if re.search(
                            r"(?i)(?:user\s+)?denied permission|permission denied", message
                        ):
                            tool = su.get("tool_name") or su["tool_info"].get("name")
                            if isinstance(tool, str):
                                _add_denied_permission(state.denied_permissions, tool)

            thinking_delta = su.get("thinking_delta")
            if isinstance(thinking_delta, str) and thinking_delta:
                fire_event(event_callback, "agent_reasoning", {"content": thinking_delta})

            if step_type == "agent_response":
                text_delta = su.get("text_delta")
                if isinstance(text_delta, str) and text_delta:
                    state.streamed_chunks.append(text_delta)
                    fire_event(event_callback, "agent_message", {"content": text_delta})
                usage = su.get("usage")
                if isinstance(usage, dict):
                    call_in, _, _, _ = _extract_agy_usage(usage)
                    if call_in is not None:
                        state.last_call_input_tokens = call_in
            elif isinstance(step_type, str) and step_type not in ("user_input", "finish"):
                payload: dict[str, Any] = {"tool_name": step_type}
                if su.get("step_index") is not None:
                    payload["step_index"] = su["step_index"]
                if step_state == "ACTIVE":
                    fire_event(event_callback, "agent_tool_start", payload)
                elif step_state == "DONE":
                    fire_event(event_callback, "agent_tool_complete", payload)
        elif event_name == "result":
            state.terminal_seen = True
            res = obj.get("result")
            if not isinstance(res, dict):
                raise ProviderError(
                    "Antigravity CLI emitted a non-object terminal result",
                    provider_name="antigravity",
                    is_retryable=False,
                )
            status = res.get("status")
            if not isinstance(status, str):
                raise ProviderError(
                    "Antigravity CLI emitted a non-string terminal status",
                    provider_name="antigravity",
                    is_retryable=False,
                )
            state.status = status
            if isinstance(res.get("response"), str):
                state.response_text = res["response"]
            if isinstance(res.get("structured_output"), dict):
                state.structured_output = res["structured_output"]
            if status.upper() != "SUCCESS":
                state.error_message = str(res.get("error") or f"agy finished with status {status}")
            denied = res.get("denied_actions")
            if isinstance(denied, list):
                for action in denied:
                    if isinstance(action, dict):
                        permission = action.get("action") or action.get("permission")
                        if isinstance(permission, str):
                            _add_denied_permission(state.denied_permissions, permission)
                    elif isinstance(action, str):
                        _add_denied_permission(state.denied_permissions, action)
            usage = res.get("usage")
            if isinstance(usage, dict):
                in_tok, out_tok, cr_tok, total_tok = _extract_agy_usage(usage)
                state.input_tokens = in_tok
                state.output_tokens = out_tok
                state.cache_read_tokens = cr_tok
                state.tokens_used = total_tok

    async def _run_turn(
        self,
        *,
        prompt: str,
        cwd: str,
        model: str | None,
        effort: ReasoningEffort | None,
        resume_conversation_id: str | None,
        json_schema: dict[str, Any] | None,
        disable_tools: bool,
        timeout_seconds: float | None,
        interrupt_signal: asyncio.Event | None,
        event_callback: EventCallback | None,
        agent_name: str,
        on_conversation_id: Any = None,
        force_plan_mode: bool = False,
    ) -> tuple[_AgyTurnState, bool]:
        """Run one ``agy`` headless turn and return ``(state, was_interrupted)``."""
        cmd = self._build_command(
            model=model,
            effort=effort,
            resume_conversation_id=resume_conversation_id,
            json_schema=json_schema,
            disable_tools=disable_tools,
            timeout_seconds=timeout_seconds,
            force_plan_mode=force_plan_mode,
        )
        stdin_frame = (
            json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
        ).encode("utf-8")

        state = _AgyTurnState()
        result = await run_streaming_subprocess(
            cmd,
            stdin_payload=stdin_frame,
            cwd=cwd,
            env=None,
            on_line=lambda line: self._handle_ndjson_line(
                line, state, event_callback, on_conversation_id=on_conversation_id
            ),
            interrupt_signal=interrupt_signal,
            timeout_seconds=timeout_seconds,
            provider_name="antigravity",
        )

        if result.interrupted:
            return state, True

        if result.timed_out:
            raise ProviderError(
                f"Agent '{agent_name}' timed out after {timeout_seconds} seconds "
                "under the configured max_session_seconds limit.",
                provider_name="antigravity",
                is_retryable=True,
            )

        diagnostics = [*state.text_lines, result.stderr]
        if state.error_message:
            diagnostics.append(state.error_message)
        for diagnostic in diagnostics:
            if _SETTINGS_REJECTED.search(diagnostic):
                raise _settings_error(agent_name, diagnostic)
            for permission in _denied_permissions(diagnostic):
                _add_denied_permission(state.denied_permissions, permission)
        plain_text = "\n".join(
            line for line in state.text_lines if not _DENIAL_DIAGNOSTIC.search(line)
        )
        if not state.denied_permissions and any(
            _DENIAL_DIAGNOSTIC.search(diagnostic) for diagnostic in diagnostics
        ):
            state.denied_permissions.append("tool permission (name not reported)")
        output_present = bool(
            (state.response_text and state.response_text.strip())
            or any(chunk.strip() for chunk in state.streamed_chunks)
            or state.structured_output
            or plain_text.strip()
        )
        if state.denied_permissions and not output_present:
            raise _deny_error(agent_name, state.denied_permissions)
        if (
            state.text_lines
            and not state.terminal_seen
            and result.returncode in (0, None)
            and state.response_text is None
            and plain_text
        ):
            state.response_text = plain_text
            state.terminal_seen = True

        if state.error_message is not None:
            raise ProviderError(
                f"Antigravity CLI execution failed for agent '{agent_name}': "
                f"{sanitize_cli_stderr(state.error_message or '')}",
                suggestion=(
                    "Verify Antigravity login (`agy models`) and model/effort configuration."
                ),
                provider_name="antigravity",
                failure_kind="provider_error",
            )

        if result.returncode not in (0, None):
            detail = sanitize_cli_stderr(result.stderr) or f"exit code {result.returncode}"
            raise ProviderError(
                f"Antigravity CLI exited with code {result.returncode} "
                f"for agent '{agent_name}': {detail}",
                suggestion="Run `agy models` to verify Antigravity CLI authentication.",
                provider_name="antigravity",
                failure_kind="provider_error",
            )

        if not state.terminal_seen:
            raise ProviderError(
                f"Antigravity CLI exited without a terminal result event for agent '{agent_name}'.",
                suggestion="Check `agy models` and the configured model/permissions.",
                provider_name="antigravity",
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
        """Execute an agent via the Antigravity CLI (``agy``).

        Args:
            agent: Agent definition from workflow config.
            context: Accumulated workflow context (already rendered into ``rendered_prompt``).
            rendered_prompt: Jinja2-rendered user prompt.
            tools: Non-empty allowlists are refused; internal callers may request read-only mode.
            interrupt_signal: Monitored during streaming; sends SIGINT and returns partial output.
            event_callback: Receives streaming ``agent_turn_start``, ``agent_message``,
                ``agent_tool_start``, and ``agent_tool_complete`` events.
            skill_directories: Ignored. Antigravity uses Conductor's eager skill preamble injection.
            custom_agents: Ignored. Declares ``plugins=False``.
            extra_mcp_servers: Ignored. Declares ``mcp_tools=False``.
            continuation_state: Optional conversation ID string from a completed execution on
                this provider; resumes that conversation with ``rendered_prompt``.
            suppress_mcp_servers: Ignored. Declares ``mcp_tools=False``.
            managed_workspace: Refused; managed local workspaces are not supported.
        """
        if managed_workspace is not None:
            raise ProviderError(
                "antigravity does not support managed local workspaces",
                provider_name="antigravity",
                is_retryable=False,
            )
        del context, skill_directories, custom_agents, extra_mcp_servers

        if agent.tools == [] and not suppress_mcp_servers:
            raise ProviderError(
                f"Agent '{agent.name}' declares 'tools: []', but Antigravity's read-only "
                "agy_mode: plan still retains built-in tools. Remove 'tools: []' and set "
                "agy_mode: plan for read-only use, or choose another provider to disable "
                "all tools.",
                provider_name="antigravity",
                is_retryable=False,
            )

        if tools:
            raise ProviderError(
                f"Agent '{agent.name}' declares tools={tools!r}, but the Antigravity CLI "
                "provider does not support per-agent workflow tool allowlists.",
                suggestion=("Remove the 'tools:' field; use agy_mode: plan for read-only use."),
                provider_name="antigravity",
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

        effort = resolve_reasoning_effort(agent, self._default_reasoning_effort)
        if effort is not None:
            supported = self.CAPABILITIES.reasoning_effort
            if supported is None or effort not in supported:
                raise ValidationError(
                    f"Agent {agent.name!r} resolves to reasoning.effort={effort!r}, "
                    f"which is not supported by the Antigravity provider "
                    f"(supported: {sorted(supported) if supported else []}).",
                    suggestion="Choose one of: low, medium, high, xhigh, max.",
                )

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
                    provider_name="antigravity",
                    is_retryable=False,
                )
            self._active_session_keys.add(slot)

        scope = current_invocation()
        recovery_settings: dict[str, str | None] = {
            "model": resolved_model,
            "reasoning_effort": effort,
            "cwd": resolved_cwd,
        }

        try:
            # Consume restored recovery candidate synchronously before any await.
            recovery_conversation_id: str | None = None
            if scope is not None:
                candidate = self._recovery.take(scope)
                if candidate is not None and candidate.settings.get("cwd") == resolved_cwd:
                    recovery_conversation_id = candidate.session

            resume_conversation_id: str | None = None
            is_continuing = False
            if isinstance(continuation_state, str) and continuation_state:
                resume_conversation_id = continuation_state
                is_continuing = True
            elif recovery_conversation_id:
                resume_conversation_id = recovery_conversation_id
                is_continuing = True
                if scope is not None:
                    self._recovery.track(
                        ResumeRecord(
                            provider="antigravity",
                            identity=scope,
                            session=recovery_conversation_id,
                            settings=recovery_settings,
                        )
                    )
            elif slot is not None:
                resume_conversation_id = self._session_ids.get(
                    slot
                ) or self._resume_session_ids.get(slot)
                is_continuing = resume_conversation_id is not None

            new_owner = slot is not None and self._session_owners.get(slot) != agent.name
            prompt = (
                rendered_prompt
                if is_continuing and not new_owner
                else prepend_system_prompt(agent.system_prompt, rendered_prompt)
            )
            json_schema: dict[str, Any] | None = None
            schema_for_prompt: dict[str, Any] | None = None
            if agent.output:
                json_schema = build_json_schema(agent.output)
                schema_for_prompt = build_prompt_schema(agent.output)

            fire_event(event_callback, "agent_turn_start", {"turn": "awaiting_model"})

            def _track_conversation(cid: str) -> None:
                if slot is not None:
                    self._session_ids[slot] = cid
                    self._session_owners[slot] = agent.name
                if scope is not None:
                    self._recovery.track(
                        ResumeRecord(
                            provider="antigravity",
                            identity=scope,
                            session=cid,
                            settings=recovery_settings,
                        )
                    )

            state, interrupted = await self._run_turn(
                prompt=prompt,
                cwd=resolved_cwd,
                model=resolved_model,
                effort=effort,
                resume_conversation_id=resume_conversation_id,
                json_schema=json_schema,
                disable_tools=disable_tools,
                timeout_seconds=resolved_timeout,
                interrupt_signal=interrupt_signal,
                event_callback=event_callback,
                agent_name=agent.name,
                on_conversation_id=_track_conversation,
            )

            final_conversation_id = state.conversation_id or resume_conversation_id
            if final_conversation_id and slot is not None:
                self._session_ids[slot] = final_conversation_id
                self._session_owners[slot] = agent.name

            raw_text = (
                state.response_text
                if state.response_text and state.response_text.strip()
                else "".join(state.streamed_chunks)
            )

            if interrupted:
                return AgentOutput(
                    content={"text": raw_text} if not agent.output else {"partial_text": raw_text},
                    raw_response={
                        "events": state.raw_events,
                        "conversation_id": final_conversation_id,
                    },
                    tokens_used=state.tokens_used,
                    input_tokens=state.input_tokens,
                    output_tokens=state.output_tokens,
                    cache_read_tokens=state.cache_read_tokens,
                    last_call_input_tokens=state.last_call_input_tokens,
                    model=resolved_model,
                    partial=True,
                    continuation_state=None,
                )

            recovery_states: list[_AgyTurnState] = []
            if not agent.output:
                content: dict[str, Any] = {"text": raw_text}
            else:
                initial_payload: str | dict[str, Any] = (
                    state.structured_output if state.structured_output is not None else raw_text
                )
                content, recovery_states = await self._parse_with_recovery(
                    initial_payload,
                    raw_text,
                    cast("dict[str, Any]", schema_for_prompt),
                    json_schema=json_schema,
                    agent=agent,
                    cwd=resolved_cwd,
                    model=resolved_model,
                    effort=effort,
                    conversation_id=final_conversation_id,
                    disable_tools=disable_tools,
                    timeout_seconds=resolved_timeout,
                    interrupt_signal=interrupt_signal,
                    event_callback=event_callback,
                )

            input_tokens = state.input_tokens
            output_tokens = state.output_tokens
            cache_read_tokens = state.cache_read_tokens
            tokens_used = state.tokens_used
            last_call_input_tokens = state.last_call_input_tokens

            for rec in recovery_states:
                input_tokens = sum_optional_int(input_tokens, rec.input_tokens)
                output_tokens = sum_optional_int(output_tokens, rec.output_tokens)
                cache_read_tokens = sum_optional_int(cache_read_tokens, rec.cache_read_tokens)
                tokens_used = sum_optional_int(tokens_used, rec.tokens_used)
                if rec.last_call_input_tokens is not None:
                    last_call_input_tokens = rec.last_call_input_tokens
                elif rec.input_tokens is not None:
                    last_call_input_tokens = None
                if rec.conversation_id:
                    final_conversation_id = rec.conversation_id
                    if slot is not None:
                        self._session_ids[slot] = final_conversation_id

            if scope is not None:
                self._recovery.complete(scope)

            return AgentOutput(
                content=content,
                raw_response={
                    "response": raw_text,
                    "structured_output": state.structured_output,
                    "conversation_id": final_conversation_id,
                    "events": state.raw_events,
                },
                tokens_used=tokens_used,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cache_read_tokens,
                last_call_input_tokens=last_call_input_tokens,
                model=resolved_model,
                partial=False,
                continuation_state=final_conversation_id,
            )
        finally:
            if slot is not None:
                self._active_session_keys.discard(slot)

    async def _parse_with_recovery(
        self,
        initial_payload: str | dict[str, Any],
        raw_text: str,
        schema: dict[str, Any],
        *,
        json_schema: dict[str, Any] | None,
        agent: AgentDef,
        cwd: str,
        model: str | None,
        effort: ReasoningEffort | None,
        conversation_id: str | None,
        disable_tools: bool,
        timeout_seconds: float | None,
        interrupt_signal: asyncio.Event | None,
        event_callback: EventCallback | None,
    ) -> tuple[dict[str, Any], list[_AgyTurnState]]:
        """Validate ``structured_output``/response and re-prompt in-session if needed."""
        last_error: str | None = None
        last_schema_failure: ValidationError | None = None
        max_recovery = resolve_parse_recovery_attempts(agent)
        recovery_states: list[_AgyTurnState] = []
        current_conversation_id = conversation_id
        payload: str | dict[str, Any] = initial_payload
        display_text = raw_text

        for attempt in range(max_recovery + 1):
            content, failure, schema_failure = parse_and_validate_output(payload, agent)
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
                display_text,
                schema,
                is_schema_failure=schema_failure is not None,
            )
            rec_state, interrupted = await self._run_turn(
                prompt=recovery_prompt,
                cwd=cwd,
                model=model,
                effort=effort,
                resume_conversation_id=current_conversation_id,
                json_schema=json_schema,
                disable_tools=disable_tools,
                timeout_seconds=timeout_seconds,
                interrupt_signal=interrupt_signal,
                event_callback=None,
                agent_name=agent.name,
            )
            if interrupted:
                raise ProviderError(
                    f"Agent '{agent.name}' was interrupted during parse recovery",
                    provider_name="antigravity",
                    is_retryable=False,
                )
            if rec_state.conversation_id:
                current_conversation_id = rec_state.conversation_id
            recovery_states.append(rec_state)
            display_text = (
                rec_state.response_text
                if rec_state.response_text is not None
                else "".join(rec_state.streamed_chunks)
            )
            payload = (
                rec_state.structured_output
                if rec_state.structured_output is not None
                else display_text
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
            provider_name="antigravity",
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
        """Execute a lightweight stateless dialog turn in ``agy`` ``plan`` mode."""
        if managed_workspace is not None:
            raise ProviderError(
                "antigravity does not support managed local workspaces",
                provider_name="antigravity",
                is_retryable=False,
            )
        cwd = working_dir or os.getcwd()
        prompt = format_dialog_prompt(system_prompt, user_message, history)
        state, interrupted = await self._run_turn(
            prompt=prompt,
            cwd=cwd,
            model=model or self._default_model,
            effort=self._default_reasoning_effort,
            resume_conversation_id=None,
            json_schema=None,
            disable_tools=True,
            timeout_seconds=self._default_max_session_seconds,
            interrupt_signal=None,
            event_callback=None,
            agent_name="dialog",
            force_plan_mode=True,
        )
        if interrupted:
            raise ProviderError(
                "Antigravity dialog turn was interrupted", provider_name="antigravity"
            )
        return (
            state.response_text
            if state.response_text is not None
            else "".join(state.streamed_chunks)
        )

    async def validate_connection(self) -> bool:
        """Verify ``agy`` is executable and able to enumerate models."""
        self._connection_error_hint = None
        if not (os.path.isfile(self._binary) and os.access(self._binary, os.X_OK)):
            self._connection_error_hint = f"Antigravity CLI not executable: {self._binary}"
            return False

        models = await self.list_models()
        if models is None:
            self._connection_error_hint = (
                "Failed to query models via `agy models` (verify Antigravity CLI login)"
            )
            return False
        if not models:
            self._connection_error_hint = (
                "`agy models` returned no models (verify Antigravity CLI authentication)"
            )
            return False
        return True

    async def list_models(self) -> list[str] | None:
        """Enumerate available models via ``agy models`` (best-effort, never raises)."""
        try:
            proc, stdout, _ = await run_cli_command(
                [self._binary, "--no-server", "models"], timeout=20.0
            )
        except Exception:
            return None
        if proc.returncode != 0:
            return None

        models: list[str] = []
        for raw_line in stdout.decode("utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith(("Fetching", "Available", "Error:")):
                continue
            model_id = line.split("\t", 1)[0].strip()
            if model_id and " " not in model_id:
                models.append(model_id)
        return models

    async def close(self) -> None:
        """No persistent daemon owned by this provider."""

    async def reset_for_generation(self) -> None:
        """Clear generation-local session maps and recovery ledger."""
        if self._active_session_keys:
            raise ProviderError(
                "antigravity cannot reset for a new workflow generation "
                "while a keyed session is in flight",
                provider_name="antigravity",
                is_retryable=False,
            )
        self._session_ids.clear()
        self._resume_session_ids.clear()
        self._session_owners.clear()
        self._recovery.clear()

    def get_session_ids(self) -> dict[str, str]:
        """Export namespaced ``(session_key, cwd)`` conversation IDs for checkpoints."""
        return encode_session_key_map(
            ANTIGRAVITY_SESSION_KEY_NAMESPACE,
            self._resume_session_ids,
            self._session_ids,
            self._session_owners,
        )

    def set_resume_session_ids(self, ids: dict[str, str]) -> None:
        """Restore namespaced ``(session_key, cwd)`` conversation IDs from checkpoints."""
        self._resume_session_ids = decode_session_key_map(ANTIGRAVITY_SESSION_KEY_NAMESPACE, ids)
        self._session_owners = decode_session_owner_map(ANTIGRAVITY_SESSION_KEY_NAMESPACE, ids)

    def restore_resume_records(self, records: Iterable[ResumeRecord]) -> None:
        """Restore invocation-scoped recovery records from a checkpoint."""
        self._recovery.restore(records)

    def get_resume_records(self) -> list[ResumeRecord]:
        """Return unfinished invocations with captured conversation IDs."""
        return self._recovery.export()
