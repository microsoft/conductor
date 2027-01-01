"""Static empty-tool policy for the CLI-backed providers."""

import pytest

from conductor.config.schema import (
    AgentDef,
    ProviderSettings,
    RuntimeConfig,
    WorkflowConfig,
    WorkflowDef,
)
from conductor.config.validator import validate_workflow_config
from conductor.exceptions import ConfigurationError


@pytest.mark.parametrize("provider", ["cursor", "antigravity"])
def test_cli_providers_refuse_authored_empty_tools_but_allow_omission(
    provider: str,
) -> None:
    settings = ProviderSettings(name="cursor" if provider == "cursor" else "antigravity")
    for tools, expected in ((None, True), ([], False)):
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="wf", entry_point="a", runtime=RuntimeConfig(provider=settings)
            ),
            agents=[AgentDef(name="a", prompt="hi", tools=tools)],
        )
        if expected:
            validate_workflow_config(config)
        else:
            with pytest.raises(ConfigurationError, match="retains built-in tools") as caught:
                validate_workflow_config(config)
            if provider == "antigravity":
                assert "agy_mode: plan" in str(caught.value)


def test_antigravity_explicit_auto_is_distinct_from_unset() -> None:
    default = ProviderSettings(name="antigravity")
    explicit = ProviderSettings(name="antigravity", agy_mode="auto")
    assert default.agy_mode is None
    assert explicit.agy_mode == "auto"
    assert "agy_mode" not in default.model_fields_set
    assert "agy_mode" in explicit.model_fields_set
