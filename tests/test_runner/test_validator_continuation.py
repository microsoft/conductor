"""Verify continuation at the real runner and OpenAI request boundaries."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from conductor.execution.agent_wire import CONTINUATION_UNAVAILABLE, agent_spec_to_wire_body
from conductor.execution.types import AgentSpec
from conductor.providers._pydantic_ai import agent_builder
from tests.test_runner.conftest import RunnerClientFactory


@pytest.mark.parametrize("discard", [False, True], ids=["continued", "discarded"])
async def test_runner_uses_only_the_primary_conversation(
    runner_client_factory: RunnerClientFactory, monkeypatch: pytest.MonkeyPatch, discard: bool
) -> None:
    # Requirement: a live reference can append feedback even when the tracing parent changes.
    monkeypatch.delenv("ACA_RUNNER_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("ACA_RUNNER_ALLOWED_BASE_URLS", raising=False)
    requests: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        index = len(requests)
        result = (
            {"passed": False, "issues": ["fix the draft"]}
            if index == 2
            else {
                "answer": "original draft" if index == 1 else "revised draft",
            }
        )
        call = {
            "index": 0,
            "id": f"call_{index}",
            "type": "function",
            "function": {
                "name": body["tools"][0]["function"]["name"],
                "arguments": json.dumps(result),
            },
        }
        chunk = {
            "id": f"chatcmpl-{index}",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gpt-4.1",
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "tool_calls": [call]},
                    "finish_reason": "tool_calls",
                }
            ],
        }
        return httpx.Response(
            200,
            text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    real_client = agent_builder.AsyncOpenAI

    def make_client(**kwargs: Any) -> Any:
        kwargs["http_client"] = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        return real_client(**kwargs)

    def body(execution_id: str, prompt: str, *, grader: bool = False) -> dict[str, Any]:
        return agent_spec_to_wire_body(
            AgentSpec(
                name="grader" if grader else "primary",
                execution_id=execution_id,
                model_provider="openai",
                model="gpt-4.1",
                system_prompt="Grade only" if grader else "Write a draft",
                rendered_prompt=prompt,
                declared_tools=(),
                provider_credentials={"api_key": "test-key"},
                output_schema=(
                    {
                        "passed": {"type": "boolean"},
                        "issues": {"type": "array", "items": {"type": "string"}},
                    }
                    if grader
                    else {"answer": {"type": "string"}}
                ),
            )
        )

    monkeypatch.setattr(agent_builder, "AsyncOpenAI", make_client)
    # A sampled parent must not connect this mocked test to an ambient collector.
    monkeypatch.setattr("conductor.aca_runner.server.init_runner_tracer_provider", lambda: None)
    async with runner_client_factory() as client:
        primary = await client.post(
            "/execute",
            json={
                **body("primary", "initial task"),
                "retain_continuation": True,
                "trace_context": {
                    "traceparent": "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01",
                    "run_id": "test-run",
                },
            },
        )
        assert primary.status_code == 200
        primary_result = json.loads(primary.text.splitlines()[-1])["data"]
        assert primary_result["content"] == {"answer": "original draft"}
        handle = primary_result["continuation_handle"]
        assert "initial task" not in json.dumps(primary_result)
        grader = await client.post("/execute", json=body("grader", "grade this", grader=True))
        assert json.loads(grader.text.splitlines()[-1])["data"]["content"]["passed"] is False
        assert all(m["content"] != "initial task" for m in requests[1]["messages"])

        if discard:
            released = await client.post(
                "/release-continuation",
                json={
                    "continuation_handle": handle,
                },
            )
            assert released.status_code == 204
        correction = {
            **body("correction", "fix the draft"),
            "continuation_handle": handle,
            "trace_context": {
                "traceparent": "00-0123456789abcdef0123456789abcdef-fedcba9876543210-01",
                "run_id": "test-run",
            },
        }
        response = await client.post("/execute", json=correction)
        if discard:
            assert response.status_code == 409
            assert response.json()["error"]["code"] == CONTINUATION_UNAVAILABLE
            repeated = await client.post("/execute", json={**correction, "execution_id": "repeat"})
            assert repeated.status_code == 409
            assert repeated.json()["error"].get("code") != CONTINUATION_UNAVAILABLE
            assert len(requests) == 2
            return

        assert json.loads(response.text.splitlines()[-1])["data"]["content"] == {
            "answer": "revised draft",
        }
        messages = requests[2]["messages"]
        assert [message["role"] for message in messages] == [
            "system",
            "user",
            "assistant",
            "tool",
            "user",
        ]
        assert messages[1]["content"] == "initial task"
        assert json.loads(messages[2]["tool_calls"][0]["function"]["arguments"]) == {
            "answer": "original draft",
        }
        assert messages[3]["tool_call_id"] == messages[2]["tool_calls"][0]["id"]
        assert messages[4]["content"] == "fix the draft"
        repeated = await client.post("/execute", json={**correction, "execution_id": "repeat"})
        assert repeated.status_code == 409
        assert repeated.json()["error"].get("code") != CONTINUATION_UNAVAILABLE
        assert len(requests) == 3
