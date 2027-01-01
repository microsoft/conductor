"""On-device Apple Foundation Models provider. Python owns all tool access."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from conductor import redaction
from conductor.config.schema import AgentDef, RetryPolicy, ToolOutputConfig
from conductor.exceptions import (
    ProviderError,
    ValidationError,
    classify_failure,
    suppress_failure_routing,
)
from conductor.executor.output import validate_output
from conductor.providers._apple.budget import DEFAULT_MAX_TOKENS, MARGIN, check_budget
from conductor.providers._apple.errors import GenerationFailure, generation_failure, unavailable
from conductor.providers._apple.policy import check_agent
from conductor.providers._apple.protocol import AppleError
from conductor.providers._event_format import emit_parse_recovery_event
from conductor.providers._output_shape import normalize_agent_output
from conductor.providers._recovery_prompt import build_parse_recovery_prompt
from conductor.providers.base import AgentOutput, AgentProvider, EventCallback, ModelCapabilityInfo
from conductor.providers.capabilities import ProviderCapabilities
from conductor.providers.reasoning import ReasoningEffort

if TYPE_CHECKING:
    from conductor.config.schema import MCPServerDef
    from conductor.engine.pricing import ModelPricing
    from conductor.execution.types import ManagedWorkspaceContext
    from conductor.providers._apple.client import ApplePeer
    from conductor.providers._apple.dispatch import ToolInvocation

logger = logging.getLogger(__name__)


def _emit(
    callback: EventCallback | None, event: str, *, structured: bool = False, **data: Any
) -> None:
    if callback is not None:
        try:
            if scrubber := redaction.current():
                data = scrubber.scrub_event_data(data)
            if structured:
                data["content"] = json.dumps(data["content"])
            callback(event, data)
        except Exception:
            logger.warning("Failed to emit Apple provider event %s", event)


def _finite_number(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Expected a finite JSON number")
    return number


class AppleProvider(AgentProvider):
    """Run independent sessions through one exclusively leased local helper."""

    CAPABILITIES = ProviderCapabilities(
        tier="experimental",
        mcp_tools=True,
        workflow_tools_passthrough=True,
        streaming_events=False,
        agent_reasoning_events=False,
        reasoning_effort=None,
        structured_output="native",
        interrupt=False,
        max_session_seconds=True,
        checkpoint_resume=False,
        usage_tracking=True,
        concurrent_safe=True,
        working_dir=True,
        skills=True,
        generation_reset=True,
        max_temperature=1.0,
    )

    def __init__(
        self,
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        timeout: float = 600.0,
        retry_config: RetryPolicy | None = None,
        mcp_servers: dict[str, Any] | None = None,
        max_agent_iterations: int | None = None,
        max_session_seconds: float | None = None,
        default_reasoning_effort: ReasoningEffort | None = None,
        tool_output: ToolOutputConfig | None = None,
    ) -> None:
        from conductor.providers._apple.client import AppleClient
        from conductor.providers._apple.tools import AppleTools

        if temperature is not None and not 0 <= temperature <= 1:
            raise ValidationError("Apple temperature must be between 0.0 and 1.0.")
        if max_tokens is not None and not 1 <= max_tokens <= 200_000:
            raise ValidationError("Apple max_tokens must be between 1 and 200000.")
        if max_agent_iterations is not None and not 1 <= max_agent_iterations <= 500:
            raise ValidationError("Apple max_agent_iterations must be between 1 and 500.")
        if default_reasoning_effort is not None:
            raise ValidationError("Apple does not support runtime.default_reasoning_effort.")
        self._model = model
        self._temperature = temperature
        self._max_tokens = max_tokens if max_tokens is not None else DEFAULT_MAX_TOKENS
        self._timeout = timeout
        self._retry = retry_config or RetryPolicy()
        self._iterations = max_agent_iterations if max_agent_iterations is not None else 50
        self._session_seconds = max_session_seconds
        self._client = AppleClient()
        self._tools = AppleTools(mcp_servers or {}, tool_output)
        self._has_tools = any(server.get("tools") != [] for server in (mcp_servers or {}).values())
        self._description: dict[str, Any] | None = None
        self._hint: str | None = None

    def validate_model(self, model: str | None) -> None:
        """Validate the effective selection, not a possibly overridden cloud default."""
        selected = self._model if model is None else model
        if selected not in (None, "system"):
            raise ProviderError(
                "Apple only supports the on-device system model.",
                suggestion="Set model: system or omit the default model.",
                provider_name="apple",
                is_retryable=False,
            )

    def check_mcp_servers(self, declared: dict[str, MCPServerDef]) -> None:
        """Verify that the resolved tool pool still matches the workflow's grants."""
        from conductor.providers._apple.policy import check_mcp_servers

        check_mcp_servers(declared, self._tools._servers)

    @property
    def connection_error_hint(self) -> str | None:
        """Return a sanitized failure reason for doctor and the provider factory."""
        return self._hint

    @property
    def model_description(self) -> dict[str, Any] | None:
        """Return the checked helper metadata, separate from the stable model ID."""
        return self._description.copy() if self._description is not None else None

    def _check_ready(self, peer: ApplePeer) -> None:
        self._description = peer.description.copy()
        if not self._description["available"]:
            raise unavailable(self._description["reason"])
        self._hint = None

    async def validate_connection(self) -> bool:
        """Probe readiness via describe only; never generate or open MCP connections."""
        self._description = None
        try:
            async with asyncio.timeout(self._timeout), self._client.lease(os.getcwd()) as peer:
                self._check_ready(peer)
        except ProviderError as exc:
            self._hint = str(exc)
        except TimeoutError:
            self._hint = "Apple helper readiness check timed out."
        except Exception:
            self._hint = "Apple helper readiness check failed. Verify the local installation."
        else:
            return True
        if self._description and self._description.get("available") is not False:
            self._description = None
        return False

    async def list_models(self) -> list[str] | None:
        """Enumerate only the local model, and only when it is ready."""
        if self._description is None and not await self.validate_connection():
            return None
        return ["system"] if self._description and self._description.get("available") else None

    async def get_available_models(self) -> list[str] | None:
        """Return the same availability information as the provider listing hook."""
        return await self.list_models()

    async def get_model_capabilities(self, model: str) -> ModelCapabilityInfo | None:
        """Report the live combined window, not the configured answer reserve."""
        if model != "system" or not await self.list_models() or not self._description:
            return None
        return ModelCapabilityInfo(
            supported_reasoning_efforts=[],
            max_context_window_tokens=self._description.get("context_size"),
        )

    async def get_max_prompt_tokens(self, model: str) -> int | None:
        """Use the live window for the context meter, never an inferred default."""
        info = await self.get_model_capabilities(model)
        return info.max_context_window_tokens if info else None

    async def get_model_pricing(self, model: str) -> ModelPricing | None:
        """On-device inference has no API charge."""
        from conductor.engine.pricing import ModelPricing

        return ModelPricing(0.0, 0.0) if model == "system" else None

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
        """Generate in a fresh session; the session deadline includes waiting for a lease.

        Args:
            context: Ignored. The executor has rendered the prompt.
            interrupt_signal: Cancel tool-bearing work and require an explicit resume decision.
            continuation_state: Ignored. Each execution starts fresh.
        """
        del context, continuation_state
        if managed_workspace is not None or skill_directories or custom_agents:
            raise ProviderError(
                "Apple does not support managed workspaces, native skills or plugin agents.",
                is_retryable=False,
            )
        if extra_mcp_servers and not suppress_mcp_servers:
            raise ProviderError("Apple does not support plugin MCP servers.", is_retryable=False)
        self.validate_model(agent.model)
        if suppress_mcp_servers or agent.tools == []:
            names = []
        elif agent.tools is None:
            # The executor passes [] for an omitted workflow list as well as an opt-out.
            names = tools or None
        elif tools is not None and set(tools) != set(agent.tools):
            raise ValidationError("Apple tool grants do not match the agent's allowlist.")
        else:
            names = agent.tools
        tools_enabled = self._has_tools and names != []
        check_agent(
            agent,
            model=agent.model if agent.model is not None else self._model,
            tools_enabled=tools_enabled,
        )
        if not tools_enabled or interrupt_signal is None:
            return await self._run(agent, rendered_prompt, names, event_callback, None)

        if not interrupt_signal.is_set():
            work = asyncio.create_task(
                self._run(agent, rendered_prompt, names, event_callback, interrupt_signal)
            )
            stop = asyncio.create_task(interrupt_signal.wait())
            cancelled: asyncio.CancelledError | None = None
            try:
                await asyncio.wait({work, stop}, return_when=asyncio.FIRST_COMPLETED)
            except asyncio.CancelledError as exc:
                cancelled = exc
            finally:
                stop.cancel()
                work.cancel()
                # Unlike gather, wait won't forward another cancellation into teardown.
                while not (work.done() and stop.done()):
                    try:
                        await asyncio.wait({work, stop})
                    except asyncio.CancelledError as exc:
                        cancelled = cancelled or exc
            if cancelled is not None:
                # An outer deadline must not turn failed shutdown into a collectible timeout.
                if not work.cancelled():
                    work.result()
                raise cancelled
            # A completed result or failed teardown outranks a racing pause.
            if not work.cancelled() or not interrupt_signal.is_set():
                return work.result()

        # No output can be accepted: a tool may have mutated state before cancellation.
        return AgentOutput(content={}, raw_response=None, model="system", partial=True)

    async def _run(
        self,
        agent: AgentDef,
        rendered_prompt: str,
        names: list[str] | None,
        event_callback: EventCallback | None,
        interrupt_signal: asyncio.Event | None,
    ) -> AgentOutput:
        from conductor.providers._apple.schema import output_schema

        fields = agent.effective_output_schema()
        schema = output_schema(fields) if fields else None
        retry = agent.retry or self._retry
        recoveries = retry.max_parse_recovery_attempts
        if recoveries is None:
            recoveries = self._retry.max_parse_recovery_attempts
        iterations = agent.max_agent_iterations or self._iterations
        cwd = agent.working_dir or os.getcwd()
        deadline = asyncio.timeout(agent.max_session_seconds or self._session_seconds)
        try:
            async with deadline:
                attempt = 1
                while True:
                    try:
                        async with self._client.lease(cwd) as peer:
                            if interrupt_signal is not None and interrupt_signal.is_set():
                                raise asyncio.CancelledError
                            self._check_ready(peer)
                            invocation = await self._tools.catalog(
                                peer.cwd, names, iterations, event_callback, agent.name
                            )
                            return await self._session(
                                peer,
                                invocation,
                                agent,
                                rendered_prompt,
                                schema,
                                iterations,
                                recoveries if recoveries is not None else 2,
                                event_callback,
                                interrupt_signal,
                            )
                    except GenerationFailure as exc:
                        # The lease can veto routing (and retries) if teardown was uncertain.
                        if (
                            not exc.is_retryable
                            or exc.failure_kind not in retry.retry_on
                            or attempt >= retry.max_attempts
                        ):
                            raise
                        if interrupt_signal is not None and interrupt_signal.is_set():
                            raise asyncio.CancelledError from exc
                        delay = retry.delay_seconds
                        if retry.backoff == "exponential":
                            delay = min(delay * 2 ** (attempt - 1), max(30.0, delay))
                        _emit(
                            event_callback,
                            "agent_retry",
                            agent_name=agent.name,
                            attempt=attempt,
                            max_attempts=retry.max_attempts,
                            delay=delay,
                            error=str(exc),
                            error_type=type(exc).__name__,
                        )
                        attempt += 1
                        await asyncio.sleep(delay)
        except TimeoutError as exc:
            if not deadline.expired():
                raise
            raise ProviderError(
                "Apple agent exceeded max_session_seconds.", is_retryable=False
            ) from exc

    async def _preflight(self, peer: ApplePeer, params: dict[str, Any]) -> None:
        try:
            async with asyncio.timeout(self._timeout):
                count = await peer.request("count_tokens", params)
        except TimeoutError as exc:
            raise ProviderError("Apple token measurement timed out.", is_retryable=False) from exc
        check_budget(count["tokens"], peer.description["context_size"], self._max_tokens)

    async def _session(
        self,
        peer: ApplePeer,
        invocation: ToolInvocation,
        agent: AgentDef,
        prompt: str,
        schema: dict[str, Any] | None,
        iterations: int,
        recoveries: int,
        callback: EventCallback | None,
        interrupt_signal: asyncio.Event | None,
    ) -> AgentOutput:
        fields = agent.effective_output_schema()
        params: dict[str, Any] = {
            "session_id": uuid4().hex,
            "repair": False,
            "instructions": agent.system_prompt or "",
            "prompt": prompt,
            "schema": schema,
            "tools": invocation.definitions,
            "temperature": self._temperature,
            "max_tokens": self._max_tokens,
            "max_iterations": iterations,
            "margin": MARGIN,
        }
        inputs = outputs = cached = 0
        turn = 1
        for attempt in range(recoveries + 1):
            try:
                await self._preflight(peer, params)
                result, turn = await self._generate(
                    peer, invocation, params, callback, turn, interrupt_signal
                )
            finally:
                if not attempt:
                    invocation.revoke()
            text = result["text"]
            usage = result["usage"]
            inputs += usage["input_tokens"]
            outputs += usage["output_tokens"]
            cached += usage["cache_read_tokens"]
            if not fields or schema is None:
                _emit(callback, "agent_message", content=text)
                content = {"result": text}
                break
            # Escapes can conceal a registered value in JSON text. When secrets
            # are active, only emit successfully decoded structured responses.
            scrubber = redaction.current()
            protect_json = scrubber is not None and scrubber.active
            if not protect_json:
                _emit(callback, "agent_message", content=text)
            try:
                # Guided output is one JSON value, never prose or an implicit result wrapper.
                parsed = json.loads(text, parse_float=_finite_number, parse_constant=_finite_number)
                if protect_json:
                    _emit(callback, "agent_message", structured=True, content=parsed)
                content = normalize_agent_output(parsed, fields)
                validate_output(content, fields, warn_undeclared_keys=True)
                break
            except (ValueError, RecursionError, ValidationError) as exc:
                invalid_shape = isinstance(exc, ValidationError)
                if attempt == recoveries:
                    if invalid_shape:
                        classify_failure(exc, "schema_error")
                        raise
                    raise ProviderError(
                        f"Failed to parse Apple structured output after {recoveries} repairs.",
                        is_retryable=False,
                        failure_kind="parse_error",
                    ) from exc
                emit_parse_recovery_event(
                    callback,
                    attempt=attempt + 1,
                    max_attempts=recoveries,
                    is_schema_failure=invalid_shape,
                    error=scrubber.scrub(str(exc)) if scrubber is not None else str(exc),
                )
                correction = build_parse_recovery_prompt(
                    str(exc), text, schema, is_schema_failure=invalid_shape
                )
                params = {
                    **params,
                    "repair": True,
                    "prompt": correction,
                    "instructions": "",
                    "tools": [],
                }
        return AgentOutput(
            content=content,
            raw_response=text,
            tokens_used=inputs + outputs,
            input_tokens=inputs,
            output_tokens=outputs,
            cache_read_tokens=cached,
            last_call_input_tokens=usage["last_call_input_tokens"],
            model="system",
        )

    async def _generate(
        self,
        peer: ApplePeer,
        invocation: ToolInvocation,
        params: dict[str, Any],
        callback: EventCallback | None,
        turn: int,
        interrupt_signal: asyncio.Event | None,
    ) -> tuple[dict[str, Any], int]:
        timer = asyncio.timeout(self._timeout)
        batch_wait = asyncio.timeout(None)
        completed = last_round = 0

        async def dispatch(frame: dict[str, Any]) -> str:
            nonlocal completed, last_round
            # The client serializes calls. Only Swift knows the full batch size.
            if (
                timer.expired()
                or batch_wait.expired()
                or (interrupt_signal is not None and interrupt_signal.is_set())
            ):
                raise asyncio.CancelledError
            if not completed:
                timer.reschedule(None)
            else:
                batch_wait.reschedule(None)
            result = await invocation.dispatch(frame)
            completed += 1
            deadline = asyncio.get_running_loop().time() + self._timeout
            if completed == frame["batch_size"]:
                completed = 0
                last_round = frame["round"]
                timer.reschedule(deadline)
                _emit(callback, "agent_turn_start", turn=turn + last_round)
                _emit(callback, "agent_turn_start", turn="awaiting_model")
            else:
                # A missing callback is a broken exchange, not another model turn.
                batch_wait.reschedule(deadline)
            return result

        _emit(callback, "agent_turn_start", turn=turn)
        _emit(callback, "agent_turn_start", turn="awaiting_model")
        try:
            async with timer, batch_wait:
                result = await peer.request(
                    "generate", params, on_tool=dispatch if params["tools"] else None
                )
                return result, turn + last_round + 1
        except AppleError as exc:
            if exc.code not in ("rate_limited", "refusal", "timeout"):
                raise
            raise generation_failure(
                exc.code, can_retry=not params["repair"] and not invocation.dispatched
            ) from exc
        except TimeoutError as exc:
            if batch_wait.expired():
                raise AppleError("protocol") from exc
            if not timer.expired():
                raise
            raise generation_failure(
                "timeout", can_retry=not params["repair"] and not invocation.dispatched
            ) from exc

    async def reset_for_generation(self) -> None:
        """Strictly retire both owners while preserving configuration."""
        await self._release(reset=True)

    async def close(self) -> None:
        """Stop helper callbacks before closing their MCP owners."""
        await self._release(reset=False)

    async def _release(self, *, reset: bool) -> None:
        self._description = self._hint = None
        try:
            if reset:
                await self._client.reset()
            else:
                await self._client.close()
        except BaseException as primary:
            suppress_failure_routing(primary)
            try:
                await self._tools.close()
            except Exception as secondary:
                primary.add_note(f"Apple MCP shutdown also failed: {type(secondary).__name__}")
            raise
        await self._tools.close()
