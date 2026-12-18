"""HTTP-stub integration tests for the OpenAI Pydantic AI pipeline.

These tests drive the *real* ``OpenAIChatModel`` and ``AsyncOpenAI`` client
through the shared ``run_agent_pipeline`` helper with no external network.
Responses are served via ``httpx2.MockTransport`` so we can assert exact
request counts and retry behavior while using the same code paths a live
workflow would exercise.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Sequence
from typing import Any
from unittest.mock import patch

import httpx2
import pytest
from pydantic_ai.exceptions import ModelHTTPError

from conductor.config.schema import AgentDef, OutputField, ToolOutputConfig
from conductor.exceptions import ProviderError
from conductor.providers._pydantic_ai.agent_builder import build_agent
from conductor.providers._pydantic_ai.retry import RetryConfig
from conductor.providers._pydantic_ai.runner import run_agent_pipeline
from conductor.providers.base import EventCallback


def _make_openai_success_sse(content: str, *, tool_name: str | None = None) -> str:
    """Return a realistic Chat Completions SSE stream for ``httpx2.MockTransport``.

    Pydantic AI's ``run_with_interrupt`` streams responses, so a plain JSON body
    is not accepted. The stream emits the assistant role, the content delta, a
    finish chunk, and a final usage-only chunk, followed by ``[DONE]``.
    """
    if tool_name is None:
        delta = {"content": content}
        finish_reason = "stop"
    else:
        delta = {
            "tool_calls": [
                {
                    "index": 0,
                    "id": "call_result",
                    "type": "function",
                    "function": {"name": tool_name, "arguments": content},
                }
            ]
        }
        finish_reason = "tool_calls"
    chunks = [
        '{"id":"chatcmpl-test-1","object":"chat.completion.chunk","model":"gpt-5-mini","created":1,"choices":[{"index":0,"delta":{"role":"assistant"},"finish_reason":null}]}',
        f'{{"id":"chatcmpl-test-1","object":"chat.completion.chunk","model":"gpt-5-mini","created":1,"choices":[{{"index":0,"delta":{json.dumps(delta)},"finish_reason":null}}]}}',
        f'{{"id":"chatcmpl-test-1","object":"chat.completion.chunk","model":"gpt-5-mini","created":1,"choices":[{{"index":0,"delta":{{}},"finish_reason":"{finish_reason}"}}]}}',
        '{"id":"chatcmpl-test-1","object":"chat.completion.chunk","model":"gpt-5-mini","created":1,"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":3,"total_tokens":8}}',
    ]
    return "".join(f"data: {chunk}\n\n" for chunk in chunks) + "data: [DONE]\n\n"


def _make_openai_400_response(reasoning_param: str = "openai_reasoning_effort") -> dict[str, Any]:
    """Return a realistic OpenAI 400 error body for an unsupported reasoning parameter."""
    return {
        "error": {
            "message": f"Unsupported parameter: '{reasoning_param}'",
            "type": "invalid_request_error",
            "param": reasoning_param,
            "code": None,
        }
    }


def _make_openai_429_response() -> dict[str, Any]:
    """Return a realistic OpenAI 429 rate-limit error body."""
    return {
        "error": {
            "message": "Rate limit reached for requests",
            "type": "rate_limit_error",
            "param": None,
            "code": "rate_limit",
        }
    }


def _build_mock_transport(
    responses: Sequence[tuple[int, dict[str, Any] | str] | httpx2.Response],
    captured: dict[str, Any],
) -> httpx2.MockTransport:
    """Build an ``httpx2.MockTransport`` that serves a sequence of stub responses.

    Args:
        responses: Ordered list of HTTP responses or ``(status_code, body)`` tuples. ``body`` may
            be a ``dict`` for a JSON error response or a ``str`` for an SSE body.
        captured: Dictionary that receives request diagnostics for assertions.
    """
    call_index: list[int] = [0]

    def handler(request: httpx2.Request) -> httpx2.Response:
        call_index[0] += 1
        captured.setdefault("urls", []).append(str(request.url))
        captured.setdefault("bodies", []).append(request.content)

        response = responses[call_index[0] - 1]
        if isinstance(response, httpx2.Response):
            return response
        status, body = response
        if isinstance(body, str):
            content_type = "application/json" if status >= 400 else "text/event-stream"
            return httpx2.Response(status, text=body, headers={"content-type": content_type})
        return httpx2.Response(status, json=body)

    return httpx2.MockTransport(handler)


def _build_pipeline_runner(
    agent: AgentDef,
    responses: Sequence[tuple[int, dict[str, Any] | str] | httpx2.Response],
    retry_config: RetryConfig | None = None,
    *,
    interrupt_signal: asyncio.Event | None = None,
    event_callback: EventCallback | None = None,
) -> tuple[Callable[[], Any], dict[str, Any]]:
    """Assemble a callable that executes ``run_agent_pipeline`` against stub responses.

    Returns a ``(coroutine_factory, captured)`` pair. The factory is suitable for
    passing to ``asyncio.run`` in a test and uses a real ``OpenAIChatModel``
    backed by ``httpx2.MockTransport``.
    """
    captured: dict[str, Any] = {}
    transport = _build_mock_transport(responses, captured)
    http_client = httpx2.AsyncClient(transport=transport)

    default_retry = retry_config or RetryConfig(
        max_attempts=3,
        base_delay=0.0,
        max_delay=0.0,
        jitter=0.0,
        backoff="fixed",
    )

    def build_agent_fn(
        toolsets: list[Any], *, max_parse_recovery_attempts: int, compaction: Any | None = None
    ) -> Any:
        """Return a pre-built OpenAI-backed Pydantic AI agent."""
        return build_agent(
            agent=agent,
            system_prompt=agent.system_prompt or "",
            rendered_prompt="",
            backend="openai",
            http_client=http_client,
            api_key="sk-test",
            default_model="gpt-5-mini",
            default_temperature=0.5,
            default_max_tokens=1024,
            toolsets=toolsets,
            max_parse_recovery_attempts=max_parse_recovery_attempts,
            compaction=compaction,
        )

    async def _run() -> Any:
        return await run_agent_pipeline(
            agent=agent,
            rendered_prompt="say hello",
            mcp_manager=None,
            tools=[],
            tool_output_config=ToolOutputConfig(),
            retry_config=default_retry,
            interrupt_signal=interrupt_signal,
            event_callback=event_callback,
            max_agent_iterations=10,
            max_session_seconds=None,
            default_model="gpt-5-mini",
            retry_history=[],
            build_agent_fn=build_agent_fn,
        )

    return _run, captured


@pytest.mark.asyncio
async def test_openai_pipeline_success_maps_usage() -> None:
    """A successful streaming Chat Completions response maps tokens and content."""
    agent = AgentDef(name="greeter", model="gpt-5-mini", prompt="say hi")
    run, captured = _build_pipeline_runner(
        agent,
        responses=[(200, _make_openai_success_sse("hello"))],
    )

    output = await run()

    assert output.content == {"result": "hello"}
    assert output.model == "gpt-5-mini"
    assert output.tokens_used == 8
    assert output.input_tokens == 5
    assert output.output_tokens == 3
    assert output.partial is False
    assert len(captured["urls"]) == 1


@pytest.mark.asyncio
async def test_openai_pipeline_400_reasoning_effort_is_fatal_one_request() -> None:
    """A 400 from ``openai_reasoning_effort`` is non-retryable and one request."""
    agent = AgentDef(
        name="reasoner",
        model="gpt-5-mini",
        prompt="think",
        reasoning={"effort": "low"},  # type: ignore[dict-item]
    )
    run, captured = _build_pipeline_runner(
        agent,
        responses=[(400, _make_openai_400_response("openai_reasoning_effort"))],
    )

    with pytest.raises(ProviderError) as exc_info:
        await run()

    error = exc_info.value
    assert error.is_retryable is False
    cause = error.__cause__
    assert cause is not None
    assert isinstance(cause, ModelHTTPError)
    assert cause.status_code == 400
    assert len(captured["urls"]) == 1


# Requirement: the OpenAI request tells the model how structured output ends the run.
@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [True, False], ids=["success", "rejection"])
async def test_openai_structured_output_sends_final_result_contract(accepted: bool) -> None:
    agent = AgentDef(
        name="formatter",
        model="gpt-5-mini",
        prompt="format this",
        output={"answer": OutputField(type="string")},
    )
    run, captured = _build_pipeline_runner(
        agent,
        responses=[
            (200, _make_openai_success_sse('{"answer":"ok"}', tool_name="final_result"))
            if accepted
            else (400, _make_openai_400_response())
        ],
    )

    if accepted:
        output = await run()
        assert output.content == {"answer": "ok"}
    else:
        with pytest.raises(ProviderError) as error:
            await run()
        assert error.value.is_retryable is False

    assert len(captured["urls"]) == 1
    assert captured["urls"][0].endswith("/chat/completions")
    request_body = json.loads(captured["bodies"][0])
    assert request_body["model"] == "gpt-5-mini"
    assert request_body["stream"] is True
    assert "response_format" not in request_body
    (tool,) = request_body["tools"]
    assert tool["type"] == "function"
    output_tool = tool["function"]
    assert output_tool["name"] == "final_result"
    assert "must call" in output_tool["description"].lower()
    assert "plain text" in output_tool["description"].lower()
    assert output_tool["parameters"]["properties"]["answer"]["type"] == "string"
    assert output_tool["parameters"]["required"] == ["answer"]
    assert request_body["tool_choice"] == "required"


@pytest.mark.asyncio
async def test_openai_pipeline_429_retries_then_succeeds_with_two_requests() -> None:
    """A 429 followed by a 200 retries once and results in exactly two Chat Completions requests."""
    agent = AgentDef(name="greeter", model="gpt-5-mini", prompt="say hi")
    run, captured = _build_pipeline_runner(
        agent,
        responses=[
            (429, _make_openai_429_response()),
            (200, _make_openai_success_sse("hello")),
        ],
    )

    output = await run()

    assert output.content == {"result": "hello"}
    assert output.model == "gpt-5-mini"
    assert len(captured["urls"]) == 2


@pytest.mark.parametrize(
    ("headers", "body_delay", "expected_delay"),
    [({}, 58, 58.0), ({"Retry-After": "60"}, 1, 60.0)],
    ids=["top-level-body", "header-precedence"],
)
async def test_openai_pipeline_429_recovers_retry_after_after_sdk_translation(
    headers: dict[str, str], body_delay: int, expected_delay: float
) -> None:
    # The original header wins over the body after the SDK translates the error.
    agent = AgentDef(
        name="greeter",
        model="gpt-5-mini",
        prompt="say hi",
        timeout_seconds=None,
        max_session_seconds=None,
        max_agent_iterations=None,
    )
    run, captured = _build_pipeline_runner(
        agent,
        responses=[
            httpx2.Response(
                429,
                headers=headers,
                json={**_make_openai_429_response(), "retry_after": body_delay},
            ),
            (200, _make_openai_success_sse("hello")),
        ],
    )

    with patch("conductor.providers._pydantic_ai.retry.asyncio.sleep") as sleep:
        output = await run()

    assert output.content == {"result": "hello"}
    assert len(captured["urls"]) == 2
    assert [call.args[0] for call in sleep.await_args_list if call.args[0] > 0] == [expected_delay]


@pytest.mark.parametrize(
    "body",
    [
        {**_make_openai_429_response(), "retry_after": "1e1000"},
        {**_make_openai_429_response(), "retry_after": "1e9999999999999999999"},
        {"error": {"retry_after": 10**309}},
        '{"error":{"message":"rate limited"},"retry_after":' + "9" * 4301 + "}",
    ],
)
async def test_openai_pipeline_429_rejects_unrepresentable_wait(body: dict[str, Any] | str) -> None:
    # A finite server value that cannot be represented by the timer must not trigger a retry.
    agent = AgentDef(
        name="greeter",
        model="gpt-5-mini",
        prompt="say hi",
        timeout_seconds=None,
        max_session_seconds=None,
        max_agent_iterations=None,
    )
    run, captured = _build_pipeline_runner(
        agent,
        responses=[
            (429, body),
            (200, _make_openai_success_sse("hello")),
        ],
    )

    with pytest.raises(ProviderError) as exc_info:
        await run()

    assert exc_info.value.status_code == 429
    assert not exc_info.value.is_retryable
    assert len(captured["urls"]) == 1


async def test_openai_pipeline_outer_deadline_stops_retry_after() -> None:
    # An external timeout still cancels a cooldown without a second model request.
    loop = asyncio.get_running_loop()
    signal = asyncio.Event()
    delays: list[float] = []
    deadline = asyncio.timeout(None)

    def on_event(name: str, data: dict[str, Any]) -> None:
        if name == "agent_retry":
            delays.append(data["delay"])
            deadline.reschedule(loop.time())

    agent = AgentDef(
        name="greeter",
        model="gpt-5-mini",
        prompt="say hi",
        timeout_seconds=None,
        max_session_seconds=None,
        max_agent_iterations=None,
    )
    run, captured = _build_pipeline_runner(
        agent,
        responses=[
            (429, {**_make_openai_429_response(), "retry_after": 3600}),
            (200, _make_openai_success_sse("unexpected second request")),
        ],
        interrupt_signal=signal,
        event_callback=on_event,
    )

    async with asyncio.timeout(2):
        with pytest.raises(TimeoutError):
            async with deadline:
                await run()

    assert delays == [3600.0]
    assert len(captured["urls"]) == 1


async def test_openai_pipeline_shared_interrupt_stops_all_retry_waiters() -> None:
    # Clearing a shared signal in one waiter must not let another retry early.
    interrupt = asyncio.Event()
    retry_waits: list[float] = []

    def signal_and_acknowledge() -> None:
        interrupt.set()
        interrupt.clear()

    def on_event(name: str, data: dict[str, Any]) -> None:
        if name == "agent_retry":
            retry_waits.append(data["delay"])
            if len(retry_waits) == 2:
                # Both pipelines enter Event.wait() before the callback runs.
                asyncio.get_running_loop().call_soon(signal_and_acknowledge)

    agent = AgentDef(
        name="greeter",
        model="gpt-5-mini",
        prompt="say hi",
        timeout_seconds=None,
        max_session_seconds=None,
        max_agent_iterations=None,
    )
    responses = [
        (429, {**_make_openai_429_response(), "retry_after": 3600}),
        (200, _make_openai_success_sse("unexpected second request")),
    ]
    first, first_capture = _build_pipeline_runner(
        agent, responses, interrupt_signal=interrupt, event_callback=on_event
    )
    second, second_capture = _build_pipeline_runner(
        agent, responses, interrupt_signal=interrupt, event_callback=on_event
    )

    async with asyncio.timeout(3):
        outputs = await asyncio.gather(first(), second())

    assert retry_waits == [3600.0, 3600.0]
    assert [len(capture["urls"]) for capture in (first_capture, second_capture)] == [1, 1]
    assert all(output.partial and output.content == {} for output in outputs)


@pytest.mark.asyncio
async def test_openai_build_agent_sends_configured_headers() -> None:
    """Requirement: configured headers reach every Chat Completions request on the wire."""
    seen: list[httpx2.Headers] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.headers)
        return httpx2.Response(
            200,
            text=_make_openai_success_sse("hello"),
            headers={"content-type": "text/event-stream"},
        )

    agent = AgentDef(name="greeter", model="gpt-5-mini", prompt="say hi")
    http_client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))

    def build_agent_fn(
        toolsets: list[Any], *, max_parse_recovery_attempts: int, compaction: Any | None = None
    ) -> Any:
        return build_agent(
            agent=agent,
            system_prompt="",
            rendered_prompt="",
            backend="openai",
            http_client=http_client,
            api_key="sk-test",
            default_model="gpt-5-mini",
            headers={"X-Run-Id": "run-42"},
            toolsets=toolsets,
            max_parse_recovery_attempts=max_parse_recovery_attempts,
            compaction=compaction,
        )

    output = await run_agent_pipeline(
        agent=agent,
        rendered_prompt="say hello",
        mcp_manager=None,
        tools=[],
        tool_output_config=ToolOutputConfig(),
        retry_config=RetryConfig(max_attempts=1, base_delay=0.0, max_delay=0.0, jitter=0.0),
        interrupt_signal=None,
        event_callback=None,
        max_agent_iterations=10,
        max_session_seconds=None,
        default_model="gpt-5-mini",
        retry_history=[],
        build_agent_fn=build_agent_fn,
    )

    assert output.content == {"result": "hello"}
    assert len(seen) == 1
    assert seen[0]["x-run-id"] == "run-42"
    assert seen[0]["authorization"] == "Bearer sk-test"
