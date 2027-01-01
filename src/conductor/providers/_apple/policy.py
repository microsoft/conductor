"""Offline checks shared by Apple workflow validation and execution."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from conductor.exceptions import ConfigurationError, ValidationError
from conductor.providers.resolution import iter_provider_backed_agents
from conductor.templating import is_jinja_template

if TYPE_CHECKING:
    from conductor.config.schema import AgentDef, MCPServerDef, RuntimeConfig, WorkflowConfig


def check_agent(agent: AgentDef, *, model: str | None, tools_enabled: bool) -> None:
    """Check the effective model and the restrictions on a single Apple invocation."""
    subject = f"Agent '{agent.name}' on provider 'apple'"
    if model not in (None, "system"):
        raise ValidationError(f"{subject} requires model: system or an omitted model.")
    for field in (
        "dialog",
        "reasoning",
        "context_tier",
        "fusion_tier",
        "auto_tier",
        "settings_dir",
        "session_key",
        "sandbox",
    ):
        if getattr(agent, field) is not None:
            raise ValidationError(f"{subject} does not support {field}.")
    if agent.plugins:
        raise ValidationError(f"{subject} does not support plugins.")
    if tools_enabled and agent.validator is not None and agent.validator.max_retries != 0:
        raise ValidationError(
            f"{subject} may call MCP tools. Set validator.max_retries: 0 (report only) "
            "or remove validator to avoid repeating side effects."
        )


def check_delivery(name: str, server: MCPServerDef) -> None:
    """Reject options that would be dropped while building a transport's resolved config."""
    if server.type == "stdio":
        if server.headers or any(ref.delivery.header is not None for ref in server.secrets):
            raise ConfigurationError(
                f"Apple MCP server '{name}' uses stdio and cannot deliver HTTP headers; use env."
            )
    elif server.env or any(ref.delivery.env is not None for ref in server.secrets):
        raise ConfigurationError(
            f"Apple MCP server '{name}' uses {server.type} and cannot deliver env; use headers."
        )


def _effective_timeout(timeout: object) -> int | None:
    """MCPManager only applies positive millisecond deadlines."""
    if timeout is None:
        return None
    if type(timeout) is not int:
        raise ConfigurationError("Invalid Apple MCP server timeout; expected milliseconds.")
    return timeout if timeout > 0 else None


def check_mcp_servers(declared: dict[str, MCPServerDef], resolved: dict[str, Any]) -> None:
    """Verify provider-owned destinations and grants without comparing resolved secrets."""
    if declared.keys() != resolved.keys():
        raise ConfigurationError("Resolved Apple MCP servers differ from the workflow.")
    for name, server in declared.items():
        actual = resolved[name]
        if not isinstance(actual, dict) or (
            actual.get("type", "stdio") != server.type
            or actual.get("command") != server.command
            or actual.get("args", []) != server.args
            or actual.get("url") != server.url
            or actual.get("tools", ["*"]) != server.tools
            or _effective_timeout(actual.get("timeout")) != _effective_timeout(server.timeout)
        ):
            raise ConfigurationError(
                f"Resolved Apple MCP server '{name}' differs from the workflow's "
                "transport, destination, timeout or tool filters."
            )


def _eligible_servers(
    agent: AgentDef, runtime: RuntimeConfig, workflow_tools: list[str]
) -> set[str]:
    """Conservatively identify possible tool sources, not grants, before discovery."""
    if agent.tools == []:
        return set()
    from conductor.providers._apple.tools import _selection

    if agent.tools and not set(agent.tools).issubset(workflow_tools):
        raise ValidationError(
            f"Agent '{agent.name}' requests tools not declared in the workflow's tools list."
        )
    grants = agent.tools if agent.tools is not None else workflow_tools
    filters = {name: {"tools": server.tools} for name, server in runtime.mcp_servers.items()}
    return set(_selection(filters, set(grants) if grants else None))


def _check_workflow_agent(agent: AgentDef, config: WorkflowConfig, runtime: RuntimeConfig) -> bool:
    """Check literal options using the registry's runtime and this workflow's grants."""
    local = config.workflow.runtime
    if (
        agent.tools != []
        and local is not runtime
        and (local.mcp_servers or "mcp_servers" in local.model_fields_set)
        and local.mcp_servers != runtime.mcp_servers
    ):
        raise ConfigurationError(
            f"Apple agent '{agent.name}' shares the root workflow's MCP servers. "
            "Sub-workflow runtime.mcp_servers must match the root or be omitted. "
            "Use the sub-workflow's tools list to narrow access."
        )
    servers = _eligible_servers(agent, runtime, config.tools)
    model = agent.model if agent.model is not None else runtime.default_model
    check_agent(
        agent, model=None if is_jinja_template(model) else model, tools_enabled=bool(servers)
    )
    subject = f"Agent '{agent.name}' on provider 'apple'"
    if runtime.default_reasoning_effort is not None:
        raise ValidationError(f"{subject} does not support runtime.default_reasoning_effort.")
    if runtime.temperature is not None and not 0 <= runtime.temperature <= 1:
        raise ValidationError(f"{subject} requires runtime.temperature between 0.0 and 1.0.")
    if agent.validator is not None:
        grader = agent.validator.model
        if not is_jinja_template(grader) and grader not in (None, "system"):
            raise ValidationError(f"{subject} requires validator.model: system or no override.")
    if agent.plugins is None and local.plugins:
        raise ValidationError(f"{subject} cannot inherit plugins. Set plugins: [].")
    if agent.skills is None and local.skill_discovery.is_enabled:
        raise ValidationError(f"{subject} cannot use skill_discovery. Declare skills explicitly.")
    workspace = config.workflow.workspace
    if workspace is not None and workspace.persistence != "ephemeral":
        raise ValidationError(f"{subject} does not support a retained workspace.")
    if agent.tools != []:
        for name, server in runtime.mcp_servers.items():
            check_delivery(name, server)
    if fields := agent.effective_output_schema():
        from conductor.providers._apple.schema import output_schema

        output_schema(fields)
    return bool(servers)


def check_workflow(config: WorkflowConfig, runtime: RuntimeConfig) -> bool:
    """Check all agents before concurrent dispatch; return whether any can call tools."""
    tools_enabled = False
    for agent in iter_provider_backed_agents(config):
        if (agent.provider or runtime.provider.name) == "apple":
            tools_enabled |= _check_workflow_agent(agent, config, runtime)
        elif agent.provider is None and config.workflow.runtime.provider.name == "apple":
            raise ValidationError(
                f"Agent '{agent.name}' inherits the root provider, not the sub-workflow's "
                "'apple' default. Set provider: apple on the agent to keep inference local."
            )
    return tools_enabled
