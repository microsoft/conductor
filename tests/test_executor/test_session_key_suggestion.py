"""The ``session_key`` refusal names every provider that continues sessions (#665)."""

from __future__ import annotations

import pytest

from conductor.config.schema import AgentDef
from conductor.exceptions import ExecutionError
from conductor.executor.agent import AgentExecutor
from conductor.providers.claude import ClaudeProvider


@pytest.mark.asyncio
async def test_the_suggestion_names_copilot_and_claude_agent_sdk() -> None:
    provider = ClaudeProvider.__new__(ClaudeProvider)
    agent = AgentDef(name="analyze", prompt="hi", session_key="investigation")

    with pytest.raises(ExecutionError) as exc_info:
        await AgentExecutor(provider).execute(agent, {})

    suggestion = exc_info.value.suggestion or ""
    assert "copilot" in suggestion
    assert "claude-agent-sdk" in suggestion
