"""``conductor validate`` refuses a Copilot ``session_key`` shared across different access.

A continued Copilot session can keep the tools, MCP servers and skills it was
created with (#665), so agents sharing one ``(session_key, working_dir)`` on
Copilot must declare the same tools, skills and plugins. Prompt, system
prompt and model may differ: every resume re-sends them.
"""

from __future__ import annotations

from typing import Any

import pytest

from conductor.config.schema import (
    AgentDef,
    PluginDef,
    RuntimeConfig,
    WorkflowConfig,
    WorkflowDef,
)
from conductor.config.validator import validate_workflow_config
from conductor.exceptions import ConfigurationError

_MARKER = "shares session_key"


def _config(*agents: AgentDef, tools: list[str] | None = None, **runtime: Any) -> WorkflowConfig:
    runtime.setdefault("provider", "copilot")
    return WorkflowConfig(
        workflow=WorkflowDef(
            name="w",
            entry_point=agents[0].name,
            runtime=RuntimeConfig(**runtime),
        ),
        tools=["view", "bash"] if tools is None else tools,
        agents=list(agents),
    )


def _agent(name: str, key: str | None = "investigation", **fields: Any) -> AgentDef:
    return AgentDef(name=name, prompt="hi", session_key=key, **fields)


def _errors(config: WorkflowConfig) -> str:
    try:
        validate_workflow_config(config)
    except ConfigurationError as exc:
        return str(exc)
    return ""


class TestSharedKeyAccess:
    def test_different_tools_are_refused(self) -> None:
        errors = _errors(_config(_agent("plan", tools=["view"]), _agent("build", tools=["bash"])))

        assert _MARKER in errors
        assert "'plan'" in errors and "'build'" in errors
        assert "investigation" in errors

    def test_an_empty_tool_list_differs_from_the_default_catalog(self) -> None:
        errors = _errors(_config(_agent("plan"), _agent("build", tools=[]), tools=[]))

        assert _MARKER in errors

    def test_inherited_workflow_tools_equal_the_same_explicit_list(self) -> None:
        config = _config(
            _agent("plan"), _agent("build", tools=["view", "bash"]), tools=["bash", "view"]
        )

        assert _MARKER not in _errors(config)

    def test_different_skills_are_refused(self) -> None:
        errors = _errors(_config(_agent("plan", skills=[]), _agent("build", skills=["./kit"])))

        assert _MARKER in errors

    def test_different_plugins_are_refused(self) -> None:
        errors = _errors(
            _config(_agent("plan"), _agent("build", plugins=[PluginDef(name="./plugins/kit")]))
        )

        assert _MARKER in errors

    def test_same_access_with_different_prompts_and_models_is_allowed(self) -> None:
        config = _config(
            _agent("plan", tools=["view"], model="gpt-5", system_prompt="Plan."),
            _agent("build", tools=["view"], model="claude-sonnet-4.5", system_prompt="Build."),
        )

        assert _MARKER not in _errors(config)

    def test_different_keys_are_independent(self) -> None:
        config = _config(
            _agent("plan", key="one", tools=["view"]), _agent("build", key="two", tools=["bash"])
        )

        assert _MARKER not in _errors(config)

    def test_different_working_directories_are_independent(self, tmp_path: Any) -> None:
        config = _config(
            _agent("plan", tools=["view"], working_dir=str(tmp_path / "a")),
            _agent("build", tools=["bash"], working_dir=str(tmp_path / "b")),
        )

        assert _MARKER not in _errors(config)

    def test_agents_without_a_key_are_not_compared(self) -> None:
        config = _config(_agent("plan", key=None, tools=["view"]), _agent("build", key=None))

        assert _MARKER not in _errors(config)

    @pytest.mark.parametrize("provider", ["claude-agent-sdk"])
    def test_other_providers_are_not_affected(self, provider: str) -> None:
        """The refusal guards Copilot's resident sessions only."""
        config = _config(_agent("plan", tools=["view"]), _agent("build", tools=["bash"]))
        config.workflow.runtime.provider = provider  # type: ignore[assignment]

        assert _MARKER not in _errors(config)

    def test_an_agent_overriding_to_another_provider_is_not_compared(self) -> None:
        config = _config(
            _agent("plan", tools=["view"]),
            _agent("build", tools=["bash"], provider="claude-agent-sdk"),
        )

        assert _MARKER not in _errors(config)


class TestSharedKeyReasoningEffort:
    """A resumed Copilot session keeps an effort the next agent leaves out."""

    def test_only_one_agent_setting_an_effort_is_refused(self) -> None:
        errors = _errors(_config(_agent("plan", reasoning={"effort": "high"}), _agent("build")))

        assert _MARKER in errors
        assert "reasoning.effort" in errors
        assert "'plan'" in errors and "'build'" in errors

    def test_different_efforts_are_allowed(self) -> None:
        config = _config(
            _agent("plan", reasoning={"effort": "high"}),
            _agent("build", reasoning={"effort": "low"}),
        )

        assert _MARKER not in _errors(config)

    def test_the_workflow_default_counts_as_an_effort(self) -> None:
        config = _config(
            _agent("plan", reasoning={"effort": "high"}),
            _agent("build"),
            default_reasoning_effort="medium",
        )

        assert _MARKER not in _errors(config)


class TestSharedKeyRoutingTier:
    """A resumed Copilot session keeps a Fusion or Auto tier left out."""

    @pytest.mark.parametrize("model", ["fusion", "auto"])
    @pytest.mark.parametrize("tier_first", [True, False])
    def test_a_routed_agent_without_a_tier_is_refused(self, model: str, tier_first: bool) -> None:
        agents = [
            _agent("plan", model="fusion", fusion_tier="high"),
            _agent("build", model=model),
        ]
        errors = _errors(_config(*(agents if tier_first else reversed(agents))))

        assert _MARKER in errors
        assert "fusion_tier or auto_tier" in errors
        assert "'plan'" in errors and "'build'" in errors

    def test_an_agent_on_a_named_model_needs_no_tier(self) -> None:
        config = _config(
            _agent("plan", model="fusion", fusion_tier="high"), _agent("build", model="gpt-5")
        )

        assert _MARKER not in _errors(config)

    def test_routed_agents_without_any_tier_are_allowed(self) -> None:
        config = _config(_agent("plan", model="auto"), _agent("build", model="auto"))

        assert _MARKER not in _errors(config)

    def test_the_workflow_default_counts_as_a_tier(self) -> None:
        config = _config(
            _agent("plan", model="fusion", fusion_tier="high"),
            _agent("build", model="fusion"),
            default_fusion_tier="standard",
        )

        assert _MARKER not in _errors(config)
