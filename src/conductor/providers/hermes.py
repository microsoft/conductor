"""Hermes Agent provider implementation.

This module provides the HermesProvider class for executing agents
using the hermes-agent Python library (NousResearch/hermes-agent).

The library is an optional dependency — install with:
    pip install hermes-agent

Error Handling Strategy:
- ValidationError: Invalid inputs or output schema violations.
- ProviderError: Library failures, API errors, or unexpected result states.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from conductor.exceptions import ProviderError, ValidationError, classify_failure
from conductor.executor.output import parse_json_output, validate_output
from conductor.providers._event_format import emit_parse_recovery_event
from conductor.providers._failure import api_failure_kind
from conductor.providers._output_shape import normalize_agent_output
from conductor.providers._recovery_prompt import build_parse_recovery_prompt
from conductor.providers._schema import (
    SchemaDepthError,
    build_prompt_schema_properties,
)
from conductor.providers.base import AgentOutput, AgentProvider, EventCallback
from conductor.providers.capabilities import ProviderCapabilities
from conductor.providers.reasoning import ReasoningEffort, resolve_reasoning_effort
from conductor.session_resume import (
    InvocationIdentity,
    RecoveryLedger,
    ResumeRecord,
    current_invocation,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from conductor.config.schema import AgentDef, OutputField
    from conductor.execution.types import ManagedWorkspaceContext

# The hermes-agent package ships its public API under the top-level module
# name "run_agent" (not "hermes_agent"). Catch only ModuleNotFoundError so
# that real dependency failures inside the package (e.g. missing openai)
# propagate instead of producing a misleading "install hermes-agent" hint.
try:
    from run_agent import AIAgent  # ty: ignore[unresolved-import]

    HERMES_SDK_AVAILABLE = True
except ModuleNotFoundError as _e:
    if _e.name is not None and _e.name.split(".")[0] == "run_agent":
        HERMES_SDK_AVAILABLE = False
        AIAgent: Any = None
    else:
        raise

logger = logging.getLogger(__name__)

# Maximum number of recovery attempts when JSON parsing fails.
_MAX_PARSE_RECOVERY_ATTEMPTS = 3

# Maximum schema nesting depth for prompt schema generation.
_MAX_SCHEMA_DEPTH = 10


class HermesProvider(AgentProvider):
    """Hermes Agent SDK provider.

    Translates Conductor agent definitions into hermes-agent library calls and
    normalizes responses into AgentOutput format.

    Requires the hermes-agent package:
        pip install hermes-agent

    Example:
        >>> provider = HermesProvider()
        >>> await provider.validate_connection()
        True
        >>> await provider.close()
    """

    CAPABILITIES = ProviderCapabilities(
        tier="experimental",
        mcp_tools=False,
        workflow_tools_passthrough=False,
        streaming_events=True,
        agent_reasoning_events=True,
        # ``max`` is intentionally omitted from this tuple: the hermes
        # upstream's acceptance of ``{"effort": "max"}`` in
        # ``reasoning_config`` is unverified. Two layers enforce the
        # exclusion — ``conductor validate``'s static capability
        # cross-check (config/validator.py) rejects a literal
        # ``effort: max`` before any agent runs, and ``execute()`` below
        # re-checks the *resolved* effort against this same tuple at
        # runtime, which also catches a Jinja-templated ``effort`` that
        # only resolves to ``"max"`` after rendering (see #299).
        reasoning_effort=("low", "medium", "high", "xhigh"),
        structured_output="prompt_injection",
        interrupt=False,
        max_session_seconds=True,
        checkpoint_resume=True,
        # ``reset_for_generation`` drops current and restored conversation references.
        generation_reset=True,
        usage_tracking=True,
        concurrent_safe=True,
        # Hermes has no native skill surface, but skills are not an allowed
        # experimental carve-out: ``AgentExecutor`` eagerly injects SKILL.md
        # plus references/*.md into the rendered prompt for any provider whose
        # ``supports_native_skills`` is False, entirely upstream of this class.
        # That path is provider-agnostic and already works here, so declaring
        # False would be inaccurate — and would make the ``skill_directories``
        # docstring on ``execute()`` describe an unreachable branch, since
        # config/validator.py rejects ``skills:`` on a skills=False provider.
        # Injected size is bounded by ``runtime.skill_injection``.
        skills=True,
        # No plugin support: hermes has no MCP surface (mcp_tools=False)
        # and no subagent surface, so a plugin could only ever load its
        # skills — the partial load ``plugins:`` exists to prevent.
        plugins=False,
        # Hermes runs its own internal toolsets (mcp_tools=False); a
        # per-agent working directory has no meaning for the session.
        working_dir=False,
        max_temperature=1.0,
        upstream_pin="hermes-agent",
        maintainer="(community contribution)",
    )

    @property
    def supports_continuation(self) -> bool:
        """Hermes resumes a completed run via ``run_conversation``'s
        ``conversation_history`` — the same mechanism checkpoint resume
        already uses."""
        return True

    def __init__(
        self,
        model: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        hermes_home: str | None = None,
        hermes_toolsets: list[str] | None = None,
        skip_memory: bool | None = None,
        skip_context_files: bool | None = None,
        max_agent_iterations: int | None = None,
        max_session_seconds: float | None = None,
        default_reasoning_effort: ReasoningEffort | None = None,
    ) -> None:
        """Initialize the Hermes provider.

        Args:
            model: Default model in hermes/OpenRouter format, e.g.
                ``"anthropic/claude-sonnet-4"`` or ``"openai/gpt-4o"``.
                If None, uses whatever model hermes has configured.
            max_tokens: Maximum output tokens forwarded to ``AIAgent``.
            temperature: Sampling temperature forwarded to ``AIAgent``.
            base_url: Override endpoint base URL, e.g. OpenRouter.
                Forwarded to ``AIAgent`` when set.
            api_key: API key for the endpoint. Forwarded to ``AIAgent``
                when set. Use ``${ENV_VAR}`` interpolation in YAML so the
                literal value never appears in event logs.
            hermes_home: Path to a Hermes home directory (profile). When
                set, hermes loads config/soul/memory from this path instead
                of ``~/.hermes``. Thread-safe via ``ContextVar`` override.
            hermes_toolsets: Hermes toolset names to enable (e.g.
                ``["filesystem", "web"]``). None = hermes defaults (all
                available toolsets); empty list = no tools.
            skip_memory: Whether to skip loading Hermes memory files.
                None (default) = hermes library default (False, memory is
                loaded). Set True to disable memory for stateless workflows.
            skip_context_files: Whether to skip loading context/soul files.
                None (default) = hermes library default (False, SOUL.md and
                context files are loaded, preserving persona). Set True to
                disable context file loading.
            max_agent_iterations: Maximum tool-calling iterations per agent
                execution. Maps to hermes ``max_iterations``. Defaults to
                90 (hermes default) when None.
            max_session_seconds: Maximum wall-clock duration for agent sessions.
                Not directly supported by the hermes library — used only to
                impose an ``asyncio.wait_for`` timeout around each call.
            default_reasoning_effort: Workflow-wide default reasoning effort.
                Forwarded to hermes via ``reasoning_config``.
        """
        if not HERMES_SDK_AVAILABLE:
            raise ProviderError(
                "Hermes provider requires the hermes-agent package",
                suggestion="Install with: pip install hermes-agent",
            )

        self._default_model = model
        self._default_max_tokens = max_tokens
        self._default_temperature = temperature
        self._base_url = base_url
        self._api_key = api_key
        self._hermes_home = hermes_home
        self._hermes_toolsets = hermes_toolsets
        self._skip_memory = skip_memory
        self._skip_context_files = skip_context_files
        self._default_max_agent_iterations = max_agent_iterations
        self._default_max_session_seconds = max_session_seconds
        self._default_reasoning_effort = default_reasoning_effort

        # Low-level session hooks: agent name -> path of the latest history
        # snapshot this provider saved, and one-shot paths to resume.
        self._session_ids: dict[str, str] = {}
        self._resume_session_ids: dict[str, str] = {}
        # Invocation-scoped checkpoint recovery: an unfinished invocation's
        # immutable history snapshot, consumed at most once on resume.
        self._recovery = RecoveryLedger("hermes")
        self._session_dir = Path(tempfile.gettempdir()) / "conductor" / "hermes-sessions"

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
        """Execute an agent via the hermes-agent library.

        Args:
            agent: Agent definition from workflow config.
            context: Accumulated workflow context (not passed to hermes directly;
                context is already rendered into ``rendered_prompt``).
            rendered_prompt: Jinja2-rendered user prompt.
            tools: Hermes toolset names to enable (e.g. ["filesystem", "web"]).
                None = hermes defaults; empty list = no tools.
            interrupt_signal: Optional event that, when set, signals a
                mid-agent interrupt request. Monitored during execution;
                when fired the current library call is cancelled and a
                ProviderError is raised.
            event_callback: Optional callback for streaming events upstream.
                Emits ``agent_turn_start`` (before call) and ``agent_message``
                (after response) events.
            skill_directories: Ignored. Hermes has no native skill surface,
                so :class:`AgentExecutor` has already eager-injected the
                skill content into ``rendered_prompt`` for this provider
                (see :attr:`AgentProvider.supports_native_skills`).
            suppress_mcp_servers: Ignored. Declares ``mcp_tools=False``, so
                no MCP server ever reaches a Hermes session and there is
                nothing to suppress.
            custom_agents: Ignored. Declares ``plugins=False``, so
                :class:`AgentExecutor` refuses ``plugins:`` on this
                provider before reaching here and this is always ``None``.
            extra_mcp_servers: Ignored, for the same reason.
            continuation_state: Optional message list from a completed run
                on this provider (``result["messages"]``). When provided,
                the run continues that conversation with
                ``rendered_prompt`` as the next user turn
                (``supports_continuation`` is ``True``). It wins over the
                checkpoint-resume history file: in-memory state from this
                run is always newer.
            managed_workspace: Non-None contexts are refused before model
                resolution or SDK construction; managed workspaces are unsupported.

        Returns:
            Normalized AgentOutput with structured content.

        Raises:
            ProviderError: If the hermes library call fails or returns an
                error state.
            ValidationError: If output doesn't match the declared schema.
        """
        if managed_workspace is not None:
            raise ProviderError(
                "hermes does not support managed local workspaces",
                provider_name="hermes",
                is_retryable=False,
            )
        del skill_directories  # Hermes relies on eager preamble injection (see docstring).
        del suppress_mcp_servers  # No MCP surface to suppress (see docstring).
        # Resolve per-agent overrides
        resolved_model = agent.model or self._default_model
        resolved_max_iter = (
            agent.max_agent_iterations
            if agent.max_agent_iterations is not None
            else self._default_max_agent_iterations
        )
        resolved_timeout = (
            agent.max_session_seconds
            if agent.max_session_seconds is not None
            else self._default_max_session_seconds
        )

        # Append schema instruction when agent declares a structured output schema
        prompt = rendered_prompt
        schema_for_prompt: dict[str, Any] | None = None
        if agent.output:
            schema_for_prompt = _build_prompt_schema(agent.output)
            schema_desc = json.dumps(schema_for_prompt, indent=2)
            prompt += (
                f"\n\n**IMPORTANT: You MUST respond with a JSON object matching this schema:**\n"
                f"```json\n{schema_desc}\n```\n"
                f"Return ONLY the JSON object, no other text."
            )

        _fire(event_callback, "agent_turn_start", {"turn": "awaiting_model"})

        # Build AIAgent kwargs — omit model when not set to use hermes default
        agent_kwargs: dict[str, Any] = {
            "quiet_mode": True,
        }
        if self._skip_context_files is not None:
            agent_kwargs["skip_context_files"] = self._skip_context_files
        if self._skip_memory is not None:
            agent_kwargs["skip_memory"] = self._skip_memory
        if resolved_model:
            agent_kwargs["model"] = resolved_model
        if resolved_max_iter is not None:
            agent_kwargs["max_iterations"] = resolved_max_iter
        if self._default_max_tokens is not None:
            agent_kwargs["max_tokens"] = self._default_max_tokens
        if self._default_temperature is not None:
            # AIAgent doesn't accept temperature directly; route through
            # request_overrides which is applied at the transport layer.
            agent_kwargs.setdefault("request_overrides", {})["temperature"] = (
                self._default_temperature
            )
        if self._base_url:
            agent_kwargs["base_url"] = self._base_url
        if self._api_key:
            agent_kwargs["api_key"] = self._api_key

        # Resolve reasoning effort (per-agent override → workflow default).
        # Re-validate the resolved value against CAPABILITIES.reasoning_effort
        # here (rather than relying solely on the static `conductor validate`
        # cross-check) so a Jinja-templated `reasoning.effort` that only
        # resolves to an unsupported level (e.g. "max") at runtime is still
        # caught, and so running without validation doesn't silently forward
        # an unsupported level to the hermes-agent SDK (#299).
        effort = resolve_reasoning_effort(agent, self._default_reasoning_effort)
        if effort is not None:
            supported = self.CAPABILITIES.reasoning_effort
            if supported is None or effort not in supported:
                raise ValidationError(
                    f"Agent {agent.name!r} resolves to reasoning.effort={effort!r}, "
                    f"but the Hermes provider supports only "
                    f"{sorted(supported) if supported else []}.",
                    suggestion=(
                        "Choose a supported reasoning effort level, or use the "
                        "Copilot or Claude provider for 'max'."
                    ),
                )
            agent_kwargs["reasoning_config"] = {"effort": effort}

        # Resolve enabled_toolsets. Conductor's per-agent tools: field
        # contains workflow tool names (not Hermes toolset names), so a
        # non-empty list cannot be forwarded. Provider-level hermes_toolsets
        # gives authors the knob to restrict which Hermes toolsets are active.
        if tools:
            raise ProviderError(
                f"Agent '{agent.name}' declares tools={tools!r}, but "
                "the Hermes provider does not support per-agent workflow tool "
                "allowlists (workflow tool names do not translate to Hermes "
                "toolset names).",
                suggestion=(
                    "Remove the 'tools:' field to use Hermes default toolsets, "
                    "set 'tools: []' to disable all tools, or configure "
                    "'hermes_toolsets' in the provider settings to restrict "
                    "which Hermes toolsets are available."
                ),
            )
        elif tools is not None:
            # Explicit empty list = no tools
            agent_kwargs["enabled_toolsets"] = []
        elif self._hermes_toolsets is not None:
            # Provider-level toolset restriction
            agent_kwargs["enabled_toolsets"] = self._hermes_toolsets

        # Wire streaming callbacks so events fire incrementally from the
        # executor thread. The _fire helper is thread-safe (swallows errors).
        if event_callback is not None:
            agent_kwargs["stream_delta_callback"] = lambda text: _fire(
                event_callback, "agent_message", {"content": text}
            )
            agent_kwargs["reasoning_callback"] = lambda text: _fire(
                event_callback, "agent_reasoning", {"content": text}
            )

        # Resolve the conversation history: in-memory continuation state from
        # this run wins over the checkpoint-resume snapshot, the same
        # precedence claude_agent_sdk's session map uses — it is strictly
        # newer. A restored candidate is consumed either way (one-shot), so no
        # later invocation can pick it up.
        scope = current_invocation()
        recovery_settings: dict[str, str | None] = {
            "model": resolved_model,
            "reasoning_effort": effort,
        }
        if scope is not None:
            candidate = self._recovery.take(scope)
            resume_path = candidate.session if candidate is not None else None
        else:
            resume_path = self._resume_session_ids.pop(agent.name, None)
        conversation_history: list[dict[str, Any]] | None = None
        if continuation_state is not None:
            # ``object`` at the AgentOutput boundary because the value is
            # provider-opaque; here it can only be the ``messages`` list a
            # prior execute() on this provider returned.
            conversation_history = cast("list[dict[str, Any]]", continuation_state)
        elif resume_path:
            conversation_history = self._load_history(agent.name, resume_path)
            if conversation_history is not None and scope is not None:
                # The restored snapshot stays this invocation's recoverable
                # history until the call completes, so a second interruption
                # resumes it again.
                self._recovery.track(
                    ResumeRecord(
                        provider="hermes",
                        identity=scope,
                        session=resume_path,
                        settings=recovery_settings,
                    )
                )

        loop = asyncio.get_running_loop()

        # Keep a reference to the AIAgent so we can call interrupt() from
        # the async side — hermes interrupt() is thread-safe by design.
        hermes_agent_ref: list[Any] = []

        def _run_sync() -> dict[str, Any]:
            # Apply hermes_home profile override (thread-safe ContextVar)
            _home_token = None
            if self._hermes_home:
                import hermes_constants  # ty: ignore[unresolved-import]

                expanded_home = str(Path(self._hermes_home).expanduser())
                _home_token = hermes_constants.set_hermes_home_override(expanded_home)
            try:
                hermes_agent = AIAgent(**agent_kwargs)  # ty: ignore[call-non-callable]
                hermes_agent_ref.append(hermes_agent)
                return hermes_agent.run_conversation(
                    prompt,
                    system_message=agent.system_prompt or None,
                    conversation_history=conversation_history,
                )
            finally:
                if _home_token is not None:
                    import hermes_constants

                    hermes_constants.reset_hermes_home_override(_home_token)

        # Wrap the blocking call and optionally race against interrupt / timeout
        call_task = loop.run_in_executor(None, _run_sync)

        awaitables: list[Any] = [call_task]
        interrupt_task = None
        if interrupt_signal is not None:
            interrupt_task = asyncio.ensure_future(_wait_for_event(interrupt_signal))
            awaitables.append(interrupt_task)

        try:
            if resolved_timeout is not None:
                done, pending = await asyncio.wait(
                    awaitables,
                    timeout=resolved_timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            else:
                done, pending = await asyncio.wait(
                    awaitables,
                    return_when=asyncio.FIRST_COMPLETED,
                )
        finally:
            # Clean up the interrupt watcher regardless of outcome
            if interrupt_task is not None and not interrupt_task.done():
                interrupt_task.cancel()

        if call_task not in done:
            # Either timeout or interrupt fired first. Signal hermes to stop
            # cooperatively — it checks _interrupt_requested between iterations.
            if hermes_agent_ref:
                hermes_agent_ref[0].interrupt()
            call_task.cancel()
            if interrupt_task is not None and interrupt_task in done:
                raise ProviderError(
                    f"Agent '{agent.name}' was interrupted by user request",
                    is_retryable=False,
                )
            raise ProviderError(
                f"Agent '{agent.name}' exceeded maximum session duration "
                f"of {resolved_timeout:.0f}s",
                is_retryable=True,
            )

        try:
            result = call_task.result()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            raise ProviderError(
                f"Hermes agent execution failed (model='{resolved_model}'): {e}",
                suggestion="Check the hermes-agent logs and verify base_url/api_key.",
                # Routable only when the cause is an identifiable API error.
                failure_kind=api_failure_kind(e),
            ) from e

        messages = result.get("messages")

        def update_recovery_messages(latest: list[dict[str, Any]]) -> None:
            nonlocal messages
            messages = latest

        try:
            output = await self._finish_run(
                agent,
                result,
                resolved_model,
                schema_for_prompt,
                agent_kwargs,
                conversation_history,
                loop,
                event_callback,
                update_recovery_messages,
            )
        except BaseException:
            self._capture_unfinished(scope, agent.name, messages, recovery_settings)
            raise
        if output.partial:
            self._capture_unfinished(scope, agent.name, messages, recovery_settings)
        elif scope is not None:
            self._recovery.complete(scope)
        return output

    async def _finish_run(
        self,
        agent: AgentDef,
        result: dict[str, Any],
        resolved_model: str | None,
        schema_for_prompt: dict[str, Any] | None,
        agent_kwargs: dict[str, Any],
        conversation_history: list[dict[str, Any]] | None,
        loop: asyncio.AbstractEventLoop,
        event_callback: EventCallback | None,
        on_recovery_messages: Callable[[list[dict[str, Any]]], None],
    ) -> AgentOutput:
        """Turn a finished hermes run into an ``AgentOutput``.

        Raises:
            ProviderError: If the run failed or returned no final response.
            ValidationError: If the output does not match the declared schema.
        """
        # Surface library-level failures as ProviderError
        if result.get("failed"):
            error_msg = result.get("error") or "hermes agent run failed"
            raise ProviderError(
                f"Hermes agent execution failed (model='{resolved_model}'): {error_msg}",
            )

        final_response: str | None = result.get("final_response")
        if final_response is None:
            partial_error = result.get("error") or "no final response returned"
            raise ProviderError(
                f"Hermes agent returned no final response: {partial_error}",
            )

        # If no output schema, wrap as plain text and we're done
        if not agent.output:
            content: dict[str, Any] = {"text": final_response}
            recovery_results: list[dict[str, Any]] = []
        else:
            # Try to parse as JSON with recovery loop (mirrors Copilot pattern)
            content, recovery_results = await self._parse_with_recovery(
                final_response,
                result.get("messages", []),
                schema_for_prompt,  # type: ignore[arg-type]
                agent_kwargs,
                agent,
                conversation_history,
                loop,
                event_callback,
                on_recovery_messages,
            )

        recovered = bool(recovery_results)

        # Populate token counts from the initial run and any parse-recovery runs.
        input_tokens: int | None = None
        output_tokens: int | None = None
        cache_read_tokens: int | None = None
        cache_write_tokens: int | None = None
        tokens_used: int | None = None
        for run_result in (result, *recovery_results):
            run_in, run_out, run_cr, run_cw, run_total = _extract_result_usage(run_result)
            input_tokens = _sum_optional_int(input_tokens, run_in)
            output_tokens = _sum_optional_int(output_tokens, run_out)
            cache_read_tokens = _sum_optional_int(cache_read_tokens, run_cr)
            cache_write_tokens = _sum_optional_int(cache_write_tokens, run_cw)
            tokens_used = _sum_optional_int(tokens_used, run_total)

        # The hermes SDK returns only run-level aggregates, so a single-call
        # run is the only case where the aggregate *is* one call's prompt.
        # A recovery run executes additional API calls in a fresh AIAgent,
        # so the aggregate no longer describes a single call's prompt (issue #412).
        last_call_input_tokens: int | None = None
        if not recovered and result.get("api_calls") == 1:
            last_call_input_tokens = input_tokens

        # Use the actual model reported by hermes (may differ from requested)
        actual_model = result.get("model") or resolved_model

        messages = result.get("messages")

        # Offer the completed run's own messages as resumable continuation
        # state. Withheld on a partial run (no completed conversation to
        # resume) and when a parse-recovery call produced the output: that
        # output lives in the recovery conversation's messages, which the
        # outer result never carries, so the original run's list would show
        # the model an answer the validator never graded.
        is_partial = bool(result.get("partial", False))
        continuation_state_out: object | None = None
        if messages and not recovered and not is_partial:
            continuation_state_out = messages

        return AgentOutput(
            content=content,
            raw_response={
                "final_response": final_response,
                "messages": result.get("messages", []),
                "api_calls": result.get("api_calls"),
                "completed": result.get("completed"),
                "partial": result.get("partial", False),
                "model": result.get("model"),
                "provider": result.get("provider"),
            },
            tokens_used=tokens_used,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            last_call_input_tokens=last_call_input_tokens,
            model=actual_model,
            partial=is_partial,
            continuation_state=continuation_state_out,
        )

    async def validate_connection(self) -> bool:
        """Confirms the hermes-agent SDK is importable.

        The import is performed at module load and reflected in the
        module-level ``HERMES_SDK_AVAILABLE`` constant; this method
        simply returns that value. Does NOT verify the configured
        ``base_url``/``api_key`` are reachable — credential and endpoint
        failures surface only at first agent execution.
        """
        return HERMES_SDK_AVAILABLE

    def pricing_host(self) -> str | None:
        """The host named by ``base_url``; hermes picks its own endpoint otherwise."""
        from conductor.engine.pricing import pricing_host_for_base_url

        return pricing_host_for_base_url(self._base_url, default=None)

    async def close(self) -> None:
        """No-op — the hermes provider is stateless (no persistent sessions)."""

    async def reset_for_generation(self) -> None:
        """Drop conversation references so the next generation starts new conversations.

        Session files are left in place: the session directory is shared, not
        owned by this run, and an earlier checkpoint may still reference a
        snapshot, so :meth:`cleanup_sessions` is deliberately not used.
        """
        self._session_ids.clear()
        self._resume_session_ids.clear()
        self._recovery.clear()

    # ------------------------------------------------------------------
    # Structured output: parse with recovery (mirrors Copilot pattern)
    # ------------------------------------------------------------------

    async def _parse_with_recovery(
        self,
        response: str,
        messages: list[dict[str, Any]],
        schema: dict[str, Any],
        agent_kwargs: dict[str, Any],
        agent: AgentDef,
        conversation_history: list[dict[str, Any]] | None,
        loop: asyncio.AbstractEventLoop,
        event_callback: EventCallback | None = None,
        on_recovery_messages: Callable[[list[dict[str, Any]]], None] | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Parse response as JSON, retrying via conversation if parsing fails.

        Returns:
            A tuple of the parsed content and the list of raw result dicts
            returned by each recovery ``run_conversation`` call (empty when
            the initial response parsed cleanly). The caller accumulates token
            usage across these results and uses the non-empty list to know
            that the reported totals span multiple API calls (issue #412).
        """
        last_error: str | None = None
        last_schema_failure: ValidationError | None = None
        max_recovery = self._resolve_parse_recovery_attempts(agent)
        recovery_results: list[dict[str, Any]] = []

        for attempt in range(max_recovery + 1):
            content, failure, schema_failure = self._parse_and_validate(response, agent)
            if content is not None:
                return content, recovery_results

            last_error = str(failure)
            last_schema_failure = schema_failure
            if attempt >= max_recovery:
                break

            logger.info(
                "Agent '%s' parse recovery attempt %d/%d: %s",
                agent.name,
                attempt + 1,
                max_recovery,
                last_error,
            )

            emit_parse_recovery_event(
                event_callback,
                attempt=attempt + 1,
                max_attempts=max_recovery,
                is_schema_failure=schema_failure is not None,
                error=last_error,
            )

            # Build recovery prompt and re-run with conversation history
            recovery_prompt = build_parse_recovery_prompt(
                last_error, response, schema, is_schema_failure=schema_failure is not None
            )
            # Use the messages from the failed run as history
            history = messages if messages else conversation_history

            recovery_kwargs = {
                k: v
                for k, v in agent_kwargs.items()
                if k not in ("stream_delta_callback", "reasoning_callback")
            }

            def _run_recovery(
                prompt: str = recovery_prompt,
                sys_msg: str | None = agent.system_prompt or None,
                hist: list[dict[str, Any]] | None = history,
                kwargs: dict[str, Any] = recovery_kwargs,
            ) -> dict[str, Any]:
                _home_token = None
                if self._hermes_home:
                    import hermes_constants  # ty: ignore[unresolved-import]

                    expanded_home = str(Path(self._hermes_home).expanduser())
                    _home_token = hermes_constants.set_hermes_home_override(expanded_home)
                try:
                    hermes_agent = AIAgent(**kwargs)  # ty: ignore[call-non-callable]
                    return hermes_agent.run_conversation(
                        prompt,
                        system_message=sys_msg,
                        conversation_history=hist,
                    )
                finally:
                    if _home_token is not None:
                        import hermes_constants

                        hermes_constants.reset_hermes_home_override(_home_token)

            try:
                recovery_result = await loop.run_in_executor(None, _run_recovery)
            except ValueError:
                # A bad model name or kwargs surfaces as ValueError from the
                # SDK. Left unwrapped: it is a caller error, not a transport
                # failure, so the ProviderError suggestion below would mislead.
                raise
            except Exception as e:
                raise ProviderError(
                    f"Hermes recovery call failed for agent '{agent.name}': {e}",
                    suggestion="Check hermes-agent logs and verify base_url/api_key.",
                    failure_kind=api_failure_kind(e),
                ) from e

            latest_messages = recovery_result.get("messages")
            if latest_messages:
                messages = latest_messages
                if on_recovery_messages is not None:
                    on_recovery_messages(messages)

            if recovery_result.get("failed"):
                error_msg = recovery_result.get("error") or "hermes agent run failed"
                raise ProviderError(
                    f"Hermes recovery call failed for agent '{agent.name}': {error_msg}",
                )

            final_response = recovery_result.get("final_response")
            if final_response is None:
                partial_error = recovery_result.get("error") or "no final response returned"
                raise ProviderError(
                    f"Hermes recovery call returned no final response "
                    f"for agent '{agent.name}': {partial_error}",
                )

            response = final_response
            recovery_results.append(recovery_result)

        # A schema-shape failure keeps its own error: it names the offending
        # field and type, which the generic parse error would discard.
        expected_fields = list(agent.output.keys()) if agent.output else []
        if last_schema_failure is not None:
            logger.error(
                "Agent '%s': parse recovery exhausted after %d attempts "
                "(schema failure). Expected fields: %s. Response started with: %s",
                agent.name,
                max_recovery,
                expected_fields,
                response[:500],
            )
            raise classify_failure(last_schema_failure, "schema_error")

        raise ProviderError(
            f"Failed to parse structured output after {max_recovery} "
            f"recovery attempts: {last_error}",
            suggestion=(
                f"Agent was expected to return JSON with fields: {expected_fields}. "
                "Consider simplifying the output schema or making the prompt more explicit."
            ),
            failure_kind="parse_error",
        )

    def _parse_and_validate(
        self,
        response: str,
        agent: AgentDef,
    ) -> tuple[dict[str, Any] | None, Exception | None, ValidationError | None]:
        """Parse a response and validate it against the agent's output schema.

        ``parse_json_output`` wraps syntax errors in ``ValidationError`` too,
        so the two failure kinds cannot be told apart by exception type. This
        splits them by which call failed, letting a schema failure keep its
        specific error while a syntax failure stays a ``ProviderError``.

        Args:
            response: Raw model response text.
            agent: Agent definition supplying the output schema.

        Returns:
            A ``(content, failure, schema_failure)`` tuple. ``content`` is set
            only when both parsing and validation succeeded; ``schema_failure``
            repeats ``failure`` only when it came from schema validation.
        """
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

    def _resolve_parse_recovery_attempts(self, agent: AgentDef) -> int:
        """Resolve the parse recovery budget for an agent.

        Honors the YAML ``retry.max_parse_recovery_attempts`` the other
        providers already respect, falling back to the hermes default.

        Args:
            agent: Agent definition that may carry a retry policy.

        Returns:
            Number of recovery attempts to allow.
        """
        retry = agent.retry
        if retry is not None and retry.max_parse_recovery_attempts is not None:
            return retry.max_parse_recovery_attempts
        return _MAX_PARSE_RECOVERY_ATTEMPTS

    # ------------------------------------------------------------------
    # Session state for checkpoint resume
    # ------------------------------------------------------------------

    def _load_history(self, agent_name: str, path: str) -> list[dict[str, Any]] | None:
        """Read a saved history snapshot, or ``None`` (with a warning) when unusable."""
        try:
            history = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as e:
            logger.warning(
                "Could not load conversation history for '%s' from %s: %s; "
                "starting a fresh conversation",
                agent_name,
                path,
                e,
            )
            return None
        if not isinstance(history, list) or not all(isinstance(m, dict) for m in history):
            logger.warning(
                "Conversation history for '%s' in %s is not a message list; "
                "starting a fresh conversation",
                agent_name,
                path,
            )
            return None
        logger.info("Resuming agent '%s' with %d prior messages", agent_name, len(history))
        return history

    def _capture_unfinished(
        self,
        scope: InvocationIdentity | None,
        agent_name: str,
        messages: object,
        settings: dict[str, str | None],
    ) -> None:
        """Keep the history of an invocation that did not complete, for resume.

        Only a scoped invocation with captured messages is recoverable. When
        the snapshot cannot be written, any earlier recoverable history of
        the invocation is kept rather than replaced by an unusable reference.
        """
        if scope is None or not isinstance(messages, list) or not messages:
            return
        path = self._save_session(agent_name, cast("list[dict[str, Any]]", messages))
        if path is not None:
            self._recovery.track(
                ResumeRecord(provider="hermes", identity=scope, session=path, settings=settings)
            )

    def _save_session(self, agent_name: str, messages: list[dict[str, Any]]) -> str | None:
        """Publish an immutable history snapshot and return its path.

        Every snapshot gets a unique name and is published by an atomic
        rename, so a checkpoint never references a file that a later run of
        the same agent overwrote or half-wrote.

        Returns:
            The snapshot path, or ``None`` (with a warning) when saving failed.
        """
        session_file = self._session_dir / f"{uuid4().hex}.json"
        tmp_file = session_file.with_suffix(".tmp")
        try:
            self._session_dir.mkdir(parents=True, exist_ok=True)
            fd = os.open(tmp_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(messages, handle, ensure_ascii=False)
            os.replace(tmp_file, session_file)
        except (OSError, TypeError, ValueError) as e:
            with contextlib.suppress(OSError):
                tmp_file.unlink(missing_ok=True)
            logger.warning(
                "Failed to save hermes conversation history for '%s'; an interrupted "
                "invocation will restart without it: %s",
                agent_name,
                e,
            )
            return None
        self._session_ids[agent_name] = str(session_file)
        return str(session_file)

    def get_session_ids(self) -> dict[str, str]:
        """Return mapping of agent names to their latest history snapshot path."""
        return self._session_ids.copy()

    def set_resume_session_ids(self, ids: dict[str, str]) -> None:
        """Set history snapshot paths to resume once, for calls without an invocation scope."""
        self._resume_session_ids = dict(ids)

    def restore_resume_records(self, records: Iterable[ResumeRecord]) -> None:
        """Restore checkpoint records of interrupted invocations.

        Each record can be consumed once, by the invocation it names.

        Args:
            records: Restored records; ones for other providers are ignored.
        """
        self._recovery.restore(records)

    def get_resume_records(self) -> list[ResumeRecord]:
        """Return unfinished invocations with captured history and unconsumed records."""
        return self._recovery.export()

    def cleanup_sessions(self) -> None:
        """Remove all saved session files."""
        for path_str in self._session_ids.values():
            with contextlib.suppress(OSError):
                Path(path_str).unlink(missing_ok=True)
        self._session_ids.clear()
        if self._session_dir.exists():
            with contextlib.suppress(OSError):
                self._session_dir.rmdir()


def _fire(callback: EventCallback | None, event: str, data: dict[str, Any]) -> None:
    """Call event_callback safely, swallowing any exception."""
    if callback is None:
        return
    try:
        callback(event, data)
    except Exception:
        logger.debug("Error in event_callback for %s", event, exc_info=True)


async def _wait_for_event(event: asyncio.Event) -> None:
    """Coroutine that resolves when the given asyncio.Event is set."""
    await event.wait()


def _build_prompt_schema(schema: dict[str, OutputField], depth: int = 0) -> dict[str, Any]:
    """Build a prompt-facing schema description from OutputField definitions.

    Wraps the shared recursive prompt builder, converting core depth errors into
    the provider's ValidationError with the exact message and suggestion.
    """
    try:
        return build_prompt_schema_properties(schema, depth=depth, max_depth=_MAX_SCHEMA_DEPTH)
    except SchemaDepthError as exc:
        raise ValidationError(
            f"Schema nesting depth exceeds maximum of {_MAX_SCHEMA_DEPTH} levels",
            suggestion="Simplify your output schema to reduce nesting depth",
        ) from exc


def _extract_result_usage(
    result: dict[str, Any],
) -> tuple[int | None, int | None, int | None, int | None, int | None]:
    """Extract token counts from a single hermes ``run_conversation`` result dict.

    Use explicit None-check (not ``or``) so legitimate zero is preserved.
    Hermes' ``input_tokens`` counts only the uncached part of the prompt,
    while ``AgentOutput.input_tokens`` includes the cache buckets.
    ``prompt_tokens`` is hermes' inclusive total, so it goes first.
    """
    cache_read_tokens: int | None = result.get("cache_read_tokens")
    cache_write_tokens: int | None = result.get("cache_write_tokens")
    input_tokens: int | None = result.get("prompt_tokens")
    if input_tokens is None:
        input_tokens = result.get("input_tokens")
        if input_tokens is not None:
            input_tokens += (cache_read_tokens or 0) + (cache_write_tokens or 0)
    output_tokens: int | None = result.get("output_tokens")
    if output_tokens is None:
        output_tokens = result.get("completion_tokens")
    tokens_used: int | None = result.get("total_tokens")
    if tokens_used is None and input_tokens is not None and output_tokens is not None:
        tokens_used = input_tokens + output_tokens
    return input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, tokens_used


def _sum_optional_int(a: int | None, b: int | None) -> int | None:
    """Sum two optional integer counts, treating ``None`` as absent."""
    if a is None:
        return b
    if b is None:
        return a
    return a + b
