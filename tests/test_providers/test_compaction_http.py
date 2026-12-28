"""Verify compacted history on the wire, not just in FunctionModel messages."""

import json
from functools import partial
from typing import Literal
from unittest.mock import patch

import httpx2
import pytest
from anthropic import AsyncAnthropic
from pydantic_ai.messages import TextPart, ToolCallPart

from conductor.config.schema import AgentDef
from conductor.providers._pydantic_ai import agent_builder
from conductor.providers._pydantic_ai.interrupt import run_with_interrupt
from tests.test_providers.test_openai_http_stub import (
    _build_mock_transport,
    _make_openai_success_sse,
)
from tests.test_providers.test_pydantic_ai_agent_builder import _AnthropicMessagesStub
from tests.test_providers.test_pydantic_ai_compaction import _history, _make_config


@pytest.mark.parametrize("backend", ["openai", "anthropic"])
async def test_compacted_history_survives_streamed_tool_turn(
    backend: Literal["openai", "anthropic"],
) -> None:
    # Both requests must carry the task and summary once, with a matching tool result
    # on the follow-up and no return of the discarded prefix.
    def lookup() -> str:
        return "lookup-value"

    summary = "remember the blue route"
    captured: dict[str, list[bytes]] = {}
    stub = _AnthropicMessagesStub()
    if backend == "openai":
        model = "gpt-5.5"
        transport = _build_mock_transport(
            [
                (
                    200,
                    {
                        "id": "chatcmpl-summary",
                        "model": model,
                        "object": "chat.completion",
                        "created": 1,
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {"role": "assistant", "content": summary},
                            }
                        ],
                    },
                ),
                (200, _make_openai_success_sse("{}", tool_name="lookup")),
                (200, _make_openai_success_sse("done")),
            ],
            captured,
        )
    else:
        model = "claude-sonnet-5-5"
        stub.allow_forcing = True
        stub.replies = [
            TextPart(summary),
            ToolCallPart("lookup", {}, "toolu_lookup"),
            TextPart("done"),
        ]
        transport = httpx2.MockTransport(stub.respond)

    async with httpx2.AsyncClient(transport=transport) as client:
        sdk_client = partial(AsyncAnthropic, http_client=client)
        with patch.object(agent_builder, "AsyncAnthropic", sdk_client):
            agent = agent_builder.build_agent(
                AgentDef(
                    name="wire",
                    model=model,
                    timeout_seconds=None,
                    max_session_seconds=None,
                    max_agent_iterations=None,
                ),
                system_prompt="",
                rendered_prompt="continue",
                backend=backend,
                api_key="test-key",
                base_url="https://proxy.test",
                resolve_environment=False,
                http_client=client,
                tools=[lookup],
                compaction=_make_config(trigger_tokens=1_000, target_tokens=500),
            )
            outcome = await run_with_interrupt(
                agent,
                "continue",
                interrupt_signal=None,
                event_callback=lambda _name, _payload: None,
                has_output_schema=False,
                message_history=_history(),
            )

    assert outcome.result is not None and outcome.result.output == "done"
    before, first, follow_up = (
        [json.loads(body) for body in captured["bodies"]] if backend == "openai" else stub.requests
    )
    assert "old old old" in json.dumps(before["messages"])
    for body in (first, follow_up):
        assert body["stream"] is True
        data = json.dumps(body)
        assert data.count("original task") == data.count(summary) == 1
        assert "old old old" not in data
    call, answer = follow_up["messages"][-2:]
    assert call["role"] == "assistant"
    if backend == "openai":
        (tool,) = call["tool_calls"]
        assert tool["function"]["name"] == "lookup"
        assert answer["role"] == "tool"
        assert answer["tool_call_id"] == tool["id"] == "call_result"
    else:
        (use,) = call["content"]
        (result,) = answer["content"]
        assert use["type"] == "tool_use" and use["name"] == "lookup"
        assert answer["role"] == "user" and result["type"] == "tool_result"
        assert result["tool_use_id"] == use["id"] == "toolu_lookup"
    assert "lookup-value" in json.dumps(answer)
