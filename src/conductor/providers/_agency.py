"""Shared prompt/output contracts for the opt-in Agency adapters."""

from __future__ import annotations

import json
import math
from typing import Any

from conductor.config.schema import AgentDef
from conductor.exceptions import ProviderError
from conductor.executor.output import parse_json_output, validate_output
from conductor.providers._output_shape import normalize_agent_output
from conductor.providers._schema import build_json_schema_properties
from conductor.providers.base import AgentOutput
from conductor.providers.capabilities import ProviderCapabilities

AGENCY_CAPABILITIES = ProviderCapabilities(
    tier="experimental",
    mcp_tools=False,
    workflow_tools_passthrough=False,
    streaming_events=False,
    agent_reasoning_events=False,
    reasoning_effort=None,
    structured_output="prompt_injection",
    interrupt=False,
    max_session_seconds=True,
    checkpoint_resume=False,
    usage_tracking=False,
    concurrent_safe=False,
    skills=True,
)


def reject_unsupported_agent(
    agent: AgentDef,
    *,
    remote: bool,
    tools: list[str] | None,
    custom_agents: list[dict[str, Any]] | None,
    extra_mcp_servers: dict[str, Any] | None,
) -> None:
    """Enforce capability refusals even when called without static validation."""
    unsupported = [
        name
        for name in (
            "settings_dir",
            "context_tier",
            "reasoning",
            "max_agent_iterations",
            "session_key",
            "sandbox",
            "plugins",
        )
        if getattr(agent, name) is not None
    ]
    if custom_agents:
        unsupported.append("custom_agents")
    if extra_mcp_servers:
        unsupported.append("extra_mcp_servers")
    if remote:
        if agent.working_dir is not None:
            unsupported.append("working_dir")
        if agent.tools is not None or tools:
            unsupported.append("tools")
    if unsupported:
        raise ProviderError(
            f"Agency {'API' if remote else 'CLI'} does not support: {', '.join(unsupported)}",
            is_retryable=False,
        )


def agency_prompt(agent: AgentDef, rendered_prompt: str) -> str:
    """Keep system instructions and output requirements in the agent request."""
    parts = [agent.system_prompt, rendered_prompt]
    if agent.output:
        schema = {
            "type": "object",
            "properties": build_json_schema_properties(agent.output),
            "required": [name for name, field in agent.output.items() if field.required],
        }
        parts.append(
            "Return only a JSON object conforming to this output schema:\n"
            + json.dumps(schema, ensure_ascii=True)
        )
    return "\n\n".join(part for part in parts if part)


def agency_output(agent: AgentDef, text: str, *, raw_response: Any) -> AgentOutput:
    """Apply the same normalization and strict validation as native providers."""
    if not text.strip():
        raise ProviderError("Agency returned no final assistant text", is_retryable=False)
    if agent.output:
        content = normalize_agent_output(parse_json_output(text), agent.output)
        validate_output(content, agent.output, warn_undeclared_keys=True)
    else:
        content = {"text": text}
    return AgentOutput(content=content, raw_response=raw_response, model=agent.model)


def session_timeout(agent: AgentDef, default: float) -> float:
    """Resolve the per-agent override and an optional enclosing step deadline."""
    limit = checked_timeout(agent.max_session_seconds, default)
    return min(limit, checked_timeout(agent.timeout_seconds, limit))


def checked_timeout(value: float | None, default: float) -> float:
    """Refuse invalid explicit limits instead of turning zero into a default."""
    limit = default if value is None else value
    if not math.isfinite(limit) or limit <= 0:
        raise ProviderError("Agency time limits must be positive and finite", is_retryable=False)
    return limit
