from __future__ import annotations

from typing import Any
from unittest.mock import Mock, patch

import pytest

from conductor.config.schema import (
    AgentDef,
    OnFailureDef,
    OutputField,
    ProviderSettings,
    RetryPolicy,
    RouteDef,
    RuntimeConfig,
    WorkflowConfig,
    WorkflowDef,
)
from conductor.engine.workflow import WorkflowEngine
from conductor.exceptions import ProviderError, failure_kind_of
from conductor.providers.hermes import HermesProvider


@pytest.mark.parametrize(
    "recovery_result,diagnostic",
    [
        (
            {"failed": True, "final_response": "", "error": "local runtime stopped"},
            "local runtime stopped",
        ),
        (
            {
                "failed": True,
                "final_response": '{"decision": "partial"}',
                "error": "local runtime stopped",
            },
            "local runtime stopped",
        ),
        ({"error": "conversation interrupted"}, "conversation interrupted"),
        ({"final_response": None}, "no final response returned"),
    ],
)
async def test_operational_recovery_failure_never_runs_handler(
    recovery_result: dict[str, Any], diagnostic: str
) -> None:
    config = WorkflowConfig(
        workflow=WorkflowDef(
            name="hermes-recovery-failure",
            entry_point="reviewer",
            runtime=RuntimeConfig(provider=ProviderSettings(name="hermes")),
        ),
        agents=[
            AgentDef(
                name="reviewer",
                prompt="Review",
                output={"decision": OutputField(type="string")},
                retry=RetryPolicy(max_parse_recovery_attempts=2),
                on_failure=OnFailureDef(to="handler"),
                routes=[RouteDef(to="$end")],
            ),
            AgentDef(
                name="handler",
                prompt="Handle model failure",
                routes=[RouteDef(to="$end")],
            ),
        ],
        output={},
    )
    instance = Mock()
    instance.run_conversation.side_effect = [
        {"final_response": "not json"},
        recovery_result,
        recovery_result,
        {"final_response": "handled"},
    ]

    with (
        patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
        patch("conductor.providers.hermes.AIAgent", return_value=instance),
    ):
        provider = HermesProvider(model="m", max_agent_iterations=10)
        with patch.object(provider, "execute", wraps=provider.execute) as execute:
            engine = WorkflowEngine(config, provider)
            with pytest.raises(ProviderError, match=diagnostic) as exc_info:
                await engine.run({})

        assert execute.await_count == 1

    assert failure_kind_of(exc_info.value) is None
    assert instance.run_conversation.call_count == 2
