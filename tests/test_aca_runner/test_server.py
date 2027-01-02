"""Tests for the in-container `conductor-agent-runner` server (#284, epic E4).

Exercises `POST /execute` (NDJSON streaming, terminal `result` frame) and
`GET /health` against a mocked `CopilotProvider` — the real SDK spawns a
nested `copilot` process and is out of scope for these unit tests. See
docs/projects/aca/aca-provider.plan.md, epic E4.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import SecretStr
from starlette.testclient import TestClient

from conductor.providers.base import AgentOutput
from conductor.redaction import REDACTED_MARKER


class _FakeCopilotProvider:
    """Stand-in for `conductor.providers.copilot.CopilotProvider`.

    Records every constructor call and every `execute()` call so tests can
    assert the runner forwards `mcp_servers`/`provider_settings`/`tool_output`
    at construction time and `agent`/`context`/`tools` at execute time.
    """

    instances: list[_FakeCopilotProvider] = []

    def __init__(
        self,
        mcp_servers: dict[str, Any] | None = None,
        provider_settings: Any | None = None,
        tool_output: Any | None = None,
        github_token: str | None = None,
        **kwargs: Any,
    ) -> None:
        self.mcp_servers = mcp_servers
        self.provider_settings = provider_settings
        self.tool_output = tool_output
        self.github_token = github_token
        self.close = AsyncMock(return_value=None)
        self.execute_calls: list[dict[str, Any]] = []
        self.execute_error: Exception | None = None
        self._result = AgentOutput(
            content={"summary": "done"},
            raw_response=None,
            input_tokens=10,
            output_tokens=5,
            model="gpt-4.1",
        )
        _FakeCopilotProvider.instances.append(self)

    async def execute(
        self,
        agent: Any,
        context: dict[str, Any],
        rendered_prompt: str,
        tools: list[str] | None = None,
        interrupt_signal: Any | None = None,
        event_callback: Any | None = None,
        skill_directories: list[str] | None = None,
        custom_agents: list[dict[str, Any]] | None = None,
        extra_mcp_servers: dict[str, Any] | None = None,
        suppress_mcp_servers: bool = False,
    ) -> AgentOutput:
        self.execute_calls.append(
            {
                "agent": agent,
                "context": context,
                "rendered_prompt": rendered_prompt,
                "tools": tools,
                "skill_directories": skill_directories,
                "custom_agents": custom_agents,
                "suppress_mcp_servers": suppress_mcp_servers,
            }
        )
        if self.execute_error is not None:
            raise self.execute_error
        if event_callback is not None:
            event_callback("agent_turn_start", {"turn": "awaiting_model"})
            event_callback("agent_message", {"content": "hi"})
        return self._result


@pytest.fixture(autouse=True)
def _reset_fake_provider_instances() -> Any:
    _FakeCopilotProvider.instances = []
    yield
    _FakeCopilotProvider.instances = []


@pytest.fixture(autouse=True)
def _clear_runner_auth_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure a developer's ambient env cannot flip a test's result (issue #396).

    Mirrors `TestAcaCredentialPrecedence._clear_credential_env`'s discipline
    in `tests/test_providers/test_aca.py`.
    """
    monkeypatch.delenv("ACA_RUNNER_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("ACA_RUNNER_ALLOWED_BASE_URLS", raising=False)


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr("conductor.aca_runner.server.CopilotProvider", _FakeCopilotProvider)
    from conductor.aca_runner.server import create_app

    app = create_app()
    with TestClient(app) as test_client:
        yield test_client


def _build_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Construct a fresh `TestClient` after the caller has set env vars.

    Unlike the `client` fixture above, this is a plain helper (not itself a
    fixture) so a test can `monkeypatch.setenv(...)` *before* calling it —
    `create_app()` resolves the token/allowlist once at startup (issue
    #396), so env vars set after the app already exists would have no
    effect.
    """
    monkeypatch.setattr("conductor.aca_runner.server.CopilotProvider", _FakeCopilotProvider)
    from conductor.aca_runner.server import create_app

    return TestClient(create_app())


def _execute_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "agent": {"name": "implement", "model": "gpt-4.1"},
        "rendered_prompt": "do the thing",
        "tools": ["git"],
        "mcp_servers": None,
        "context": {},
        "inner_provider": "copilot",
    }
    body.update(overrides)
    return body


def _parse_ndjson(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


class TestHealth:
    """`GET /health` (E4-T1) — readiness + Conductor/runner version."""

    def test_health_reports_readiness_and_version(self, client: TestClient) -> None:
        from conductor import __version__ as conductor_version

        response = client.get("/health")
        assert response.status_code == 200
        body = response.json()
        assert body["ready"] is True
        assert body["conductor_version"] == conductor_version
        assert "runner_version" in body
        # Requirement: /health must advertise the wire-protocol version so the
        # host can warn on host/runner protocol skew; the key is additive, so
        # old hosts ignore it and old runners simply omit it.
        assert body["protocol_version"] == 2
        # Requirement: the host may send a trace carrier only after this advertisement.
        assert "trace_context_v1" in body["features"]


def test_hung_exporter_warns_after_provider_close_and_does_not_block_lifespan(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Requirement: providers close first and a stalled exporter cannot hold runner shutdown.
    pytest.importorskip("opentelemetry.sdk")
    from conductor.aca_runner import server

    entered, release, shutdown = Event(), Event(), Event()
    tracer = MagicMock()
    monkeypatch.setattr(server, "OpenAIProvider", _FakeCopilotProvider)
    monkeypatch.setattr(server, "init_runner_tracer_provider", lambda: tracer)

    def flush(*, timeout_millis: int) -> bool:
        entered.set()
        assert release.wait(15)
        assert timeout_millis == 3000
        return True

    tracer.force_flush.side_effect = flush
    tracer.shutdown.side_effect = shutdown.set

    def run_lifespan() -> None:
        with TestClient(server.create_app()) as client:
            response = client.post(
                "/execute",
                json=_execute_body(
                    inner_provider="openai",
                    trace_context={
                        "traceparent": f"00-{1:032x}-{2:016x}-01",
                        "run_id": "hung-exporter",
                    },
                ),
            )
            assert response.status_code == 200
            assert _parse_ndjson(response.text)[-1]["type"] == "result"

    with ThreadPoolExecutor(max_workers=1) as pool:
        finished = pool.submit(run_lifespan)
        try:
            # A request failure is not evidence that the lifespan drained telemetry.
            if not entered.wait(5):
                finished.result(timeout=1)
                pytest.fail("runner shutdown never attempted to flush")
            _FakeCopilotProvider.instances[0].close.assert_awaited_once()
            finished.result(timeout=5)
            assert not shutdown.is_set()
            assert "Runner OpenTelemetry export did not finish within 3.0s" in caplog.text
        finally:
            release.set()
    assert shutdown.wait(5)
    tracer.force_flush.assert_called_once_with(timeout_millis=3000)


def test_native_exception_redacted_before_export_and_streaming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requirement: the same delivered secret must be masked in native spans and NDJSON.
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from conductor.aca_runner import server
    from conductor.telemetry import guards, setup

    secret = "private-test-credential"
    sink = InMemorySpanExporter()
    monkeypatch.setattr(setup, "_create_otlp_exporter", lambda *_: sink)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://collector:4318/v1/traces")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL", "http/protobuf")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "false")

    async def fail(*args: Any, **kwargs: Any) -> AgentOutput:
        provider = guards.current_tracer_provider()
        assert provider is not None
        with provider.get_tracer("test").start_as_current_span("tool") as span:
            span.set_attribute("detail", ["safe", secret])
            raise RuntimeError(f"failed: {secret}")

    monkeypatch.setattr(server, "OpenAIProvider", _FakeCopilotProvider)
    monkeypatch.setattr(_FakeCopilotProvider, "execute", fail)
    body = _execute_body(
        inner_provider="openai",
        inner_provider_settings={"api_key": secret},
        trace_context={"traceparent": f"00-{1:032x}-{2:016x}-01", "run_id": "redaction"},
    )
    with TestClient(server.create_app()) as client:
        response = client.post("/execute", json=body)
    assert secret not in response.text
    assert _parse_ndjson(response.text)[-1]["data"]["message"] == f"failed: {REDACTED_MARKER}"
    (span,) = sink.get_finished_spans()
    assert secret not in span.to_json()
    assert span.attributes and span.attributes["detail"] == ("safe", REDACTED_MARKER)
    assert span.status.description and REDACTED_MARKER in span.status.description
    (event,) = span.events
    assert event.attributes
    assert event.attributes["exception.message"] == f"failed: {REDACTED_MARKER}"


@pytest.mark.parametrize("failure", [None, "configuration", "exporter"])
def test_native_concurrent_requests_use_independent_parents(
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, str], None],
    failure: str | None,
) -> None:
    # Requirement: concurrent invocations of one cached provider export under their own parents.
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from pydantic_ai.models.test import TestModel

    from conductor.aca_runner import server
    from conductor.telemetry import setup

    sink = InMemorySpanExporter()
    exporter = MagicMock(return_value=sink)
    monkeypatch.setattr(setup, "_create_otlp_exporter", exporter)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL", raising=False)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "false")
    if failure == "configuration":
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://private:password@collector")
    elif failure == "exporter":
        exporter.side_effect = RuntimeError("private exporter details")

    tool_name = "fixture__echo"
    monkeypatch.setattr(
        "conductor.providers._pydantic_ai.agent_builder._resolve_openai_model",
        lambda *args, **kwargs: TestModel(call_tools=[tool_name]),
    )
    manager = MagicMock()
    manager.get_all_tools.return_value = [
        {
            "name": tool_name,
            "description": "Echo a value",
            "input_schema": {"type": "object", "properties": {"value": {"type": "string"}}},
            "server": "fixture",
            "original_name": "echo",
        }
    ]
    arrived = 0
    both_arrived = asyncio.Event()

    async def echo(*args: Any, **kwargs: Any) -> str:
        nonlocal arrived
        arrived += 1
        if arrived == 3:
            both_arrived.set()
        await asyncio.wait_for(both_arrived.wait(), timeout=5)
        return "echoed"

    manager.call_tool = AsyncMock(side_effect=echo)
    monkeypatch.setattr(
        server.OpenAIProvider, "_get_mcp_manager_for_cwd", AsyncMock(return_value=manager)
    )
    provider_factory = MagicMock(wraps=server.OpenAIProvider)
    monkeypatch.setattr(server, "OpenAIProvider", provider_factory)

    def execute(client: TestClient, number: int) -> list[dict[str, Any]]:
        body = _execute_body(
            agent={"name": "worker", "model": "fixture"},
            tools=None,
            mcp_servers={},
            inner_provider="openai",
            inner_provider_settings={"api_key": "test-key"},
            execution_id=f"request-{number}",
            trace_context=(
                {
                    "traceparent": f"00-{number:032x}-{100 + number:016x}-01",
                    "tracestate": f"fixture=request-{number}",
                    "run_id": f"run-{number}",
                }
                if number in (1, 2)
                else None
            ),
        )
        response = client.post("/execute", json=body)
        assert response.status_code == 200
        frames = _parse_ndjson(response.text)
        assert frames[-1]["type"] == "result", frames[-1]
        return frames

    with TestClient(server.create_app()) as client, ThreadPoolExecutor(max_workers=3) as workers:
        health = client.get("/health")
        assert health.status_code == 200
        assert "trace_context_v1" in health.json()["features"]
        exporter.assert_not_called()
        futures = [workers.submit(execute, client, number) for number in (1, 2, 3)]
        receipts = [future.result(timeout=10) for future in futures]

    assert manager.call_tool.await_count == 3
    assert provider_factory.call_count == 1
    if failure:
        # Requirement: cached setup failures reach each traced request without disabling fallback.
        for number, frames in enumerate(receipts, start=1):
            warnings = [f["data"] for f in frames if f["type"] == "runner_telemetry_warning"]
            assert warnings == ([{"reason": failure}] if number <= 2 else [])
            assert "private" not in json.dumps(frames)
            assert [
                f["data"]["native_otel_spans_active"]
                for f in frames
                if f["type"] in {"agent_tool_start", "agent_tool_complete"}
            ] == [False, False]
        assert not sink.get_finished_spans()
        return
    tools = [span for span in sink.get_finished_spans() if span.name == f"execute_tool {tool_name}"]
    assert len(tools) == 2
    wrappers = {span.context.span_id: span for span in sink.get_finished_spans() if span.context}
    parent_receipt = []
    for tool in tools:
        assert tool.parent is not None
        wrapper = wrappers[tool.parent.span_id]
        assert wrapper.parent is not None
        assert wrapper.parent.trace_id in (1, 2)
        assert wrapper.parent.span_id == 100 + wrapper.parent.trace_id
        assert wrapper.parent.trace_state.get("fixture") == f"request-{wrapper.parent.trace_id}"
        assert wrapper.attributes["gen_ai.conversation.id"] == f"run-{wrapper.parent.trace_id}"
        assert "conductor.run_id" not in wrapper.resource.attributes
        parent_receipt.append((wrapper.parent.trace_id, wrapper.parent.span_id))
    assert {tool.context.trace_id for tool in tools if tool.context} == {1, 2}
    exporter.assert_called_once_with("http/protobuf", "http://127.0.0.1:4318/v1/traces")
    marker_receipt = []
    for number, frames in enumerate(receipts, start=1):
        markers = [
            frame["data"].get("native_otel_spans_active")
            for frame in frames
            if frame["type"] in {"agent_tool_start", "agent_tool_complete"}
        ]
        assert markers == [number in (1, 2)] * 2
        marker_receipt.append(markers)
    record_property("runner_http", f"GET /health {health.status_code}; POST /execute 200 x3")
    record_property("runner_ndjson_tool_markers", json.dumps(marker_receipt))
    record_property("sdk_execute_tool_parents", json.dumps(sorted(parent_receipt)))


class TestExecuteStreaming:
    """`POST /execute` (E4-T2) — NDJSON event frames + terminal `result`."""

    def test_terminal_cache_ttl_reaches_host_cost(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.engine.pricing import calculate_cost

        async def execute(provider: _FakeCopilotProvider, *args: Any, **kwargs: Any) -> AgentOutput:
            return AgentOutput(
                content={},
                raw_response=None,
                model="claude-sonnet-4-20250514",
                input_tokens=100,
                cache_write_tokens=80,
                cache_write_1h_tokens=50,
            )

        monkeypatch.setattr(_FakeCopilotProvider, "execute", execute)
        response = client.post("/execute", json=_execute_body())
        assert response.status_code == 200
        result = _parse_ndjson(response.text)[-1]["data"]
        assert result["cache_write_1h_tokens"] == 50
        cost = calculate_cost(
            result["model"],
            result["input_tokens"],
            0,
            cache_write_tokens=result["cache_write_tokens"],
            cache_write_1h_tokens=result["cache_write_1h_tokens"],
        )
        default = calculate_cost(
            result["model"],
            result["input_tokens"],
            0,
            cache_write_tokens=result["cache_write_tokens"],
        )
        assert cost is not None and default is not None and cost > default

    def test_trace_context_rejects_non_string_fields(self, client: TestClient) -> None:
        # Requirement: malformed carriers are rejected before provider construction.
        response = client.post(
            "/execute", json=_execute_body(trace_context={"traceparent": [], "run_id": "run"})
        )
        assert response.status_code == 422
        assert response.json()["detail"][0]["loc"] == ["body", "trace_context", "traceparent"]
        assert not _FakeCopilotProvider.instances

    @pytest.mark.parametrize("verbose", [False, True])
    async def test_routing_warning_reaches_host_console(
        self,
        client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        verbose: bool,
    ) -> None:
        from io import StringIO
        from types import SimpleNamespace

        import httpx

        from conductor.cli.app import verbose_mode
        from conductor.cli.run import ConsoleEventSubscriber
        from conductor.config.schema import AgentDef, ProviderSettings
        from conductor.console import make_console
        from conductor.events import WorkflowEvent
        from conductor.providers.aca import AcaRuntimeProvider

        warning = {
            "agent_name": "implement[task1]",
            "message": "Fusion degraded: policy[/etc/x]; fallback gpt-5",
            "reason": "policy[/etc/x]",
            "fallback_model": "gpt-5",
            "source_event": "session.fusion_route_failed",
        }

        async def emit_warning(
            provider: _FakeCopilotProvider, *_args: Any, event_callback: Any, **_kwargs: Any
        ) -> AgentOutput:
            event_callback("agent_routing_warning", warning)
            return provider._result

        monkeypatch.setattr(_FakeCopilotProvider, "execute", emit_warning)
        monkeypatch.setattr("conductor.providers.aca.AZURE_IDENTITY_AVAILABLE", True)
        monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "test-token")
        credential = SimpleNamespace(
            get_token=AsyncMock(
                return_value=SimpleNamespace(token="aad-token", expires_on=9999999999)
            ),
            close=AsyncMock(),
        )
        monkeypatch.setattr(
            "conductor.providers.aca._AsyncDefaultAzureCredential", lambda: credential
        )
        provider = AcaRuntimeProvider(
            provider_settings=ProviderSettings(
                name="aca", pool_endpoint="https://pool.example.com", api_version="2025-07-01"
            )
        )

        def transport(request: httpx.Request) -> httpx.Response:
            response = client.post("/execute", json=json.loads(request.content))
            return httpx.Response(response.status_code, content=response.content)

        provider._http_client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
        output = StringIO()
        monkeypatch.setattr(
            "conductor.cli.run._verbose_console",
            make_console(file=output, force_terminal=False, width=160),
        )
        subscriber = ConsoleEventSubscriber()
        events: list[tuple[str, dict[str, Any]]] = []

        def on_event(name: str, data: dict[str, Any]) -> None:
            events.append((name, data))
            subscriber.on_event(WorkflowEvent(type=name, timestamp=0, data=data))

        token = verbose_mode.set(verbose)
        try:
            result = await provider.execute(
                AgentDef(name="implement", prompt="p"), {}, "p", event_callback=on_event
            )
        finally:
            verbose_mode.reset(token)
            await provider.close()

        assert result.content == {"summary": "done"}
        assert events == [("agent_routing_warning", warning)]
        assert warning["message"] in caplog.text
        assert (f"WARNING: {warning['message']}" in output.getvalue()) == verbose

    def test_mcp_credentials_are_redacted_from_provider_events(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Requirement: MCP spawn and HTTP authorization secrets echoed by a
        # provider cannot escape into the runner's NDJSON event stream.
        async def echo_secrets(
            provider: _FakeCopilotProvider, *_args: Any, event_callback: Any, **_kwargs: Any
        ) -> AgentOutput:
            servers = provider.mcp_servers
            assert servers is not None
            event_callback(
                "agent_message",
                {
                    "content": [
                        servers["stdio"]["env"]["TOKEN"],
                        servers["remote"]["headers"]["authorization"],
                    ]
                },
            )
            return provider._result

        monkeypatch.setattr(_FakeCopilotProvider, "execute", echo_secrets)
        secrets = ("mcp-env-private-value", "Bearer mcp-header-private-value")
        response = client.post(
            "/execute",
            json=_execute_body(
                mcp_servers={
                    "stdio": {"command": "echo", "env": {"TOKEN": secrets[0]}},
                    "remote": {
                        "type": "http",
                        "url": "https://example.com/mcp",
                        "headers": {"authorization": secrets[1]},
                    },
                }
            ),
        )
        assert response.status_code == 200
        assert _parse_ndjson(response.text)[0] == {
            "type": "agent_message",
            "data": {"content": [REDACTED_MARKER, REDACTED_MARKER]},
        }
        assert all(secret not in response.text for secret in secrets)

    def test_execute_streams_events_and_terminal_result(self, client: TestClient) -> None:
        response = client.post("/execute", json=_execute_body())
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/x-ndjson")

        frames = _parse_ndjson(response.text)
        assert frames[0] == {"type": "agent_turn_start", "data": {"turn": "awaiting_model"}}
        assert frames[1] == {"type": "agent_message", "data": {"content": "hi"}}
        result = frames[-1]
        assert result["type"] == "result"
        assert result["data"]["content"] == {"summary": "done"}
        assert result["data"]["model"] == "gpt-4.1"
        assert result["data"]["input_tokens"] == 10
        assert result["data"]["output_tokens"] == 5
        assert result["data"]["partial"] is False
        assert isinstance(result["data"]["session_seconds"], (int, float))
        assert result["data"]["session_seconds"] >= 0

    def test_execute_forwards_tools_and_mcp_servers_to_inner_provider(
        self, client: TestClient
    ) -> None:
        mcp_servers = {"git": {"type": "stdio", "command": "echo", "args": ["hi"], "tools": ["*"]}}
        response = client.post(
            "/execute",
            json=_execute_body(tools=["git", "read_file"], mcp_servers=mcp_servers),
        )
        assert response.status_code == 200
        _parse_ndjson(response.text)  # drain the stream

        assert len(_FakeCopilotProvider.instances) == 1
        instance = _FakeCopilotProvider.instances[0]
        assert instance.mcp_servers == mcp_servers
        assert len(instance.execute_calls) == 1
        assert instance.execute_calls[0]["tools"] == ["git", "read_file"]
        assert instance.execute_calls[0]["agent"].name == "implement"
        assert instance.execute_calls[0]["rendered_prompt"] == "do the thing"

    def test_execute_reuses_provider_across_calls_with_same_settings(
        self, client: TestClient
    ) -> None:
        client.post("/execute", json=_execute_body())
        client.post("/execute", json=_execute_body())
        assert len(_FakeCopilotProvider.instances) == 1

    def test_execute_reconstructs_provider_when_mcp_servers_change(
        self, client: TestClient
    ) -> None:
        client.post("/execute", json=_execute_body())
        client.post(
            "/execute",
            json=_execute_body(mcp_servers={"git": {"type": "stdio", "command": "echo"}}),
        )
        assert len(_FakeCopilotProvider.instances) == 2
        assert _FakeCopilotProvider.instances[0].close.await_count == 0


class TestExecuteMissingStdioBinary:
    """Runner-image contract (E4-T3): a missing stdio binary fails loudly."""

    def test_missing_stdio_binary_surfaces_as_runner_error(self, client: TestClient) -> None:
        mcp_servers = {
            "ghost": {
                "type": "stdio",
                "command": "definitely-not-a-real-binary-xyz",
                "args": [],
                "tools": ["*"],
            }
        }
        response = client.post("/execute", json=_execute_body(mcp_servers=mcp_servers))

        assert response.status_code >= 400
        body = response.json()
        message = body.get("error", body).get("message", "")
        assert "definitely-not-a-real-binary-xyz" in message
        # The provider must never be constructed/executed for a rejected
        # request — this is a hard failure, not a silent drop of the tool.
        assert _FakeCopilotProvider.instances == []

    def test_remote_mcp_server_does_not_require_a_binary(self, client: TestClient) -> None:
        mcp_servers = {"remote": {"type": "http", "url": "https://example.com/mcp", "tools": ["*"]}}
        response = client.post("/execute", json=_execute_body(mcp_servers=mcp_servers))
        assert response.status_code == 200


class TestExecuteInnerProviderCredentials:
    """OQ#6 stopgap (E4-T4): `inner_provider_settings` builds `ProviderSettings`."""

    def test_inner_provider_settings_build_copilot_provider_settings(
        self, client: TestClient
    ) -> None:
        response = client.post(
            "/execute",
            json=_execute_body(inner_provider_settings={"bearer_token": "stopgap-token-value"}),
        )
        assert response.status_code == 200
        _parse_ndjson(response.text)

        instance = _FakeCopilotProvider.instances[0]
        assert instance.provider_settings is not None
        assert instance.provider_settings.name == "copilot"
        assert instance.provider_settings.bearer_token.get_secret_value() == ("stopgap-token-value")

    def test_unsupported_inner_provider_is_rejected(self, client: TestClient) -> None:
        response = client.post("/execute", json=_execute_body(inner_provider="claude-agent-sdk"))
        assert response.status_code >= 400
        assert _FakeCopilotProvider.instances == []

    def test_github_token_forwarded_to_copilot_provider_with_no_provider_settings(
        self, client: TestClient
    ) -> None:
        """Epic E9: a `github_token`-only credential (Copilot-capacity auth,
        DD4) is forwarded to `CopilotProvider(github_token=...)` and does NOT
        build a BYOK `ProviderSettings` (no `base_url` routing)."""
        response = client.post(
            "/execute",
            json=_execute_body(inner_provider_settings={"github_token": "gh-forwarded-token"}),
        )
        assert response.status_code == 200
        _parse_ndjson(response.text)

        instance = _FakeCopilotProvider.instances[0]
        assert instance.github_token == "gh-forwarded-token"
        assert instance.provider_settings is None

    def test_byok_settings_still_route_via_provider_settings_with_no_github_token(
        self, client: TestClient
    ) -> None:
        """BYOK path unchanged (E9 acceptance criteria): `base_url`/`bearer_token`
        still build `ProviderSettings` and `github_token` stays unset."""
        response = client.post(
            "/execute",
            json=_execute_body(
                inner_provider_settings={
                    "base_url": "http://localhost:11434/v1",
                    "bearer_token": "byok-token-value",
                }
            ),
        )
        assert response.status_code == 200
        _parse_ndjson(response.text)

        instance = _FakeCopilotProvider.instances[0]
        assert instance.github_token is None
        assert instance.provider_settings is not None
        assert instance.provider_settings.base_url == "http://localhost:11434/v1"
        assert instance.provider_settings.bearer_token.get_secret_value() == "byok-token-value"

    def test_no_inner_provider_settings_forwards_no_github_token(self, client: TestClient) -> None:
        response = client.post("/execute", json=_execute_body(inner_provider_settings=None))
        assert response.status_code == 200
        _parse_ndjson(response.text)

        instance = _FakeCopilotProvider.instances[0]
        assert instance.github_token is None
        assert instance.provider_settings is None


class TestHostRunnerCredentialContract:
    """Cross-component contract test (review follow-up, issue #284): pins the
    host's default credential body to the runner's actual acceptance of it.

    Prior tests confirmed each side of the seam in isolation — host tests
    assert `AcaRuntimeProvider._resolve_inner_provider_settings()` returns
    `{"github_token": ...}` by default (`COPILOT_GITHUB_TOKEN` set, no
    `COPILOT_PROVIDER_BASE_URL`); runner tests assert `_InnerProviderCache`
    pops a `github_token` key correctly. Neither test constructs the host's
    *actual* output and feeds it into the runner's *actual* cache, so a
    version skew between the two sides (e.g. a runner image pinned to a
    commit predating the `github_token` pop, epic E9) would build and pass
    every existing test while failing at runtime with a Pydantic
    `extra="forbid"` `ValidationError` on `ProviderSettings`. This test
    would have caught that: it builds the exact dict the host produces by
    default and asserts the runner's cache accepts it without raising.
    """

    async def test_runner_cache_accepts_hosts_default_github_token_body(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import patch

        from conductor.aca_runner.server import _InnerProviderCache
        from conductor.config.schema import ProviderSettings
        from conductor.providers.aca import AcaRuntimeProvider

        monkeypatch.setattr("conductor.aca_runner.server.CopilotProvider", _FakeCopilotProvider)
        # Default credential path (DD4/E8/E10): no COPILOT_PROVIDER_BASE_URL,
        # a GitHub token available via the top env-var precedence.
        monkeypatch.delenv("COPILOT_PROVIDER_BASE_URL", raising=False)
        monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "hosts-default-github-token")

        settings = ProviderSettings(
            name="aca",
            pool_endpoint="https://pool.example.com",
            api_version="2025-07-01",
        )
        with patch("conductor.providers.aca.AZURE_IDENTITY_AVAILABLE", True):
            host_provider = AcaRuntimeProvider(provider_settings=settings)

        # The exact dict the host forwards in the `/execute` request body.
        inner_provider_settings = host_provider._resolve_inner_provider_settings()
        assert inner_provider_settings.keys() == {"github_token"}

        cache = _InnerProviderCache()
        # Must not raise (e.g. Pydantic `extra="forbid"` on `ProviderSettings`
        # from a stale runner that hasn't popped `github_token` yet).
        provider = await cache.get(
            mcp_servers=None,
            inner_provider_settings=inner_provider_settings,
            tool_output=None,
        )

        assert isinstance(provider, _FakeCopilotProvider)
        assert provider.github_token == "hosts-default-github-token"
        assert provider.provider_settings is None


class TestExecuteValidatesBeforeStreaming:
    """Review fix: agent reconstruction runs before `StreamingResponse` opens.

    An invalid agent payload (e.g. a bad `context_tier` literal) must
    surface as a clean, non-streaming 4xx JSON error — not as a broken
    mid-stream frame after a 200 has already been sent.
    """

    def test_invalid_context_tier_returns_400_without_opening_stream(
        self, client: TestClient
    ) -> None:
        response = client.post(
            "/execute",
            json=_execute_body(agent={"name": "implement", "context_tier": "not-a-real-tier"}),
        )
        assert response.status_code == 400
        assert not response.headers["content-type"].startswith("application/x-ndjson")
        body = response.json()
        message = body.get("error", body).get("message", "")
        assert "context_tier" in message
        # The provider must never be constructed for a rejected payload —
        # confirms validation ran before the cache lookup / stream, too.
        assert _FakeCopilotProvider.instances == []


class TestExecuteTerminalError:
    """A failing inner `execute()` call still terminates the stream cleanly."""

    def test_execute_failure_after_stream_open_yields_error_frame(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        original_execute = _FakeCopilotProvider.execute

        async def _failing_execute(self: _FakeCopilotProvider, *args: Any, **kwargs: Any) -> Any:
            self.execute_error = RuntimeError("inner SDK exploded")
            return await original_execute(self, *args, **kwargs)

        monkeypatch.setattr(_FakeCopilotProvider, "execute", _failing_execute)

        response = client.post("/execute", json=_execute_body())
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/x-ndjson")

        frames = _parse_ndjson(response.text)
        terminal = frames[-1]
        assert terminal["type"] == "error"
        assert "inner SDK exploded" in terminal["data"]["message"]
        # Exactly one terminal frame — never a result *and* an error.
        assert sum(1 for f in frames if f["type"] in ("result", "error")) == 1


class TestExecuteForwardsRetryAndContextTier:
    """Review fix: `retry` and `context_tier` reach the inner `AgentDef`."""

    def test_retry_and_context_tier_are_forwarded_to_inner_agent(self, client: TestClient) -> None:
        response = client.post(
            "/execute",
            json=_execute_body(
                agent={
                    "name": "implement",
                    "model": "gpt-4.1",
                    "context_tier": "long_context",
                    "retry": {"max_attempts": 5, "backoff": "fixed", "delay_seconds": 1.0},
                }
            ),
        )
        assert response.status_code == 200
        _parse_ndjson(response.text)

        instance = _FakeCopilotProvider.instances[0]
        agent = instance.execute_calls[0]["agent"]
        assert agent.context_tier == "long_context"
        assert agent.retry is not None
        assert agent.retry.max_attempts == 5
        assert agent.retry.backoff == "fixed"

    def test_no_retry_or_context_tier_forwards_none(self, client: TestClient) -> None:
        response = client.post("/execute", json=_execute_body())
        assert response.status_code == 200
        _parse_ndjson(response.text)

        instance = _FakeCopilotProvider.instances[0]
        agent = instance.execute_calls[0]["agent"]
        assert agent.retry is None
        assert agent.context_tier is None


class TestInnerProviderCacheConcurrency:
    """Distinct keys never close one another's active providers."""

    async def test_concurrent_keys_keep_all_instances_until_shutdown(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("conductor.aca_runner.server.CopilotProvider", _FakeCopilotProvider)
        from conductor.aca_runner.server import _InnerProviderCache

        cache = _InnerProviderCache()
        # Prime the cache with an initial provider (key1).
        await cache.get(mcp_servers=None, inner_provider_settings=None, tool_output=None)
        assert len(_FakeCopilotProvider.instances) == 1
        first = _FakeCopilotProvider.instances[0]

        # Two concurrent requests, each with a *different* key from the
        # cached one (and from each other), racing to rebuild.
        results = await asyncio.gather(
            cache.get(
                mcp_servers={"git": {"type": "stdio", "command": "echo"}},
                inner_provider_settings=None,
                tool_output=None,
            ),
            cache.get(
                mcp_servers={"grep": {"type": "stdio", "command": "echo"}},
                inner_provider_settings=None,
                tool_output=None,
            ),
        )

        # All instances remain reusable; shutdown closes them once, not on
        # another request's key change.
        assert first.close.await_count == 0
        assert all(instance.close.await_count == 0 for instance in _FakeCopilotProvider.instances)
        assert all(r is not None for r in results)
        assert len(cache._entries) == 3
        await cache.close()
        assert all(instance.close.await_count == 1 for instance in _FakeCopilotProvider.instances)

    async def test_concurrent_get_with_same_key_returns_single_instance(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("conductor.aca_runner.server.CopilotProvider", _FakeCopilotProvider)
        from conductor.aca_runner.server import _InnerProviderCache

        cache = _InnerProviderCache()
        results = await asyncio.gather(
            *[
                cache.get(mcp_servers=None, inner_provider_settings=None, tool_output=None)
                for _ in range(5)
            ]
        )
        assert len(_FakeCopilotProvider.instances) == 1
        assert all(r is results[0] for r in results)


class TestInnerProviderCacheKeyHashing:
    """Review fix: `_key_for` hashes the cache key rather than retaining the
    canonical JSON (which would otherwise hold plaintext credentials in a
    long-lived instance attribute for the cache's whole lifetime).
    """

    def test_distinct_secretstr_credentials_yield_distinct_keys(self) -> None:
        from conductor.aca_runner.server import _InnerProviderCache

        key_a = _InnerProviderCache._key_for(
            mcp_servers=None,
            inner_provider_settings={"bearer_token": SecretStr("token-a-value")},
            tool_output=None,
        )
        key_b = _InnerProviderCache._key_for(
            mcp_servers=None,
            inner_provider_settings={"bearer_token": SecretStr("token-b-value")},
            tool_output=None,
        )
        assert key_a != key_b

    def test_same_secretstr_credential_yields_the_same_key(self) -> None:
        from conductor.aca_runner.server import _InnerProviderCache

        settings = {"bearer_token": SecretStr("token-value")}
        key_1 = _InnerProviderCache._key_for(
            mcp_servers=None, inner_provider_settings=settings, tool_output=None
        )
        key_2 = _InnerProviderCache._key_for(
            mcp_servers=None, inner_provider_settings=dict(settings), tool_output=None
        )
        assert key_1 == key_2

    def test_key_never_discloses_the_plaintext_credential(self) -> None:
        import hashlib

        from conductor.aca_runner.server import _InnerProviderCache

        secret_value = "super-secret-token-value"
        key = _InnerProviderCache._key_for(
            mcp_servers=None,
            inner_provider_settings={"github_token": SecretStr(secret_value)},
            tool_output=None,
        )
        assert secret_value not in key
        # The key is a one-way sha256 hexdigest, not the masked `SecretStr`
        # repr — guards against a regression back to
        # `json.dumps(..., default=str)`, whose masked "**********" output
        # would collapse every distinct credential onto the same key.
        assert "*" not in key
        assert len(key) == len(hashlib.sha256(b"").hexdigest())
        assert all(c in "0123456789abcdef" for c in key)

    async def test_cache_rebuilds_when_only_the_credential_value_changes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """End-to-end: `get()` must still tell two distinct credentials
        apart post-hashing, even though they otherwise share the same
        `mcp_servers`/`tool_output` and the same `inner_provider_settings`
        *key* (`bearer_token`)."""
        monkeypatch.setattr("conductor.aca_runner.server.CopilotProvider", _FakeCopilotProvider)
        from conductor.aca_runner.server import _InnerProviderCache

        cache = _InnerProviderCache()
        await cache.get(
            mcp_servers=None,
            inner_provider_settings={"bearer_token": SecretStr("token-one")},
            tool_output=None,
        )
        await cache.get(
            mcp_servers=None,
            inner_provider_settings={"bearer_token": SecretStr("token-two")},
            tool_output=None,
        )
        assert len(_FakeCopilotProvider.instances) == 2
        assert _FakeCopilotProvider.instances[0].close.await_count == 0


class TestRunnerAuthGate:
    """Opt-in transport-token gate on `/execute` (issue #396)."""

    def test_execute_succeeds_with_no_header_when_token_unset(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with _build_client(monkeypatch) as client:
            response = client.post("/execute", json=_execute_body())
            assert response.status_code == 200
            _parse_ndjson(response.text)

    def test_execute_returns_401_with_no_header_when_token_set(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ACA_RUNNER_AUTH_TOKEN", "secret-runner-token")
        with _build_client(monkeypatch) as client:
            response = client.post("/execute", json=_execute_body())
            assert response.status_code == 401
            body = response.json()
            assert "message" in body.get("error", body)
            assert _FakeCopilotProvider.instances == []

    def test_execute_returns_401_with_wrong_header_when_token_set(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ACA_RUNNER_AUTH_TOKEN", "secret-runner-token")
        with _build_client(monkeypatch) as client:
            response = client.post(
                "/execute",
                json=_execute_body(),
                headers={"X-Conductor-Runner-Token": "wrong-token"},
            )
            assert response.status_code == 401
            assert _FakeCopilotProvider.instances == []

    def test_execute_succeeds_with_correct_header_when_token_set(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ACA_RUNNER_AUTH_TOKEN", "secret-runner-token")
        with _build_client(monkeypatch) as client:
            response = client.post(
                "/execute",
                json=_execute_body(),
                headers={"X-Conductor-Runner-Token": "secret-runner-token"},
            )
            assert response.status_code == 200
            _parse_ndjson(response.text)
            assert len(_FakeCopilotProvider.instances) == 1

    def test_health_returns_200_regardless_of_auth_gate_state(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ACA_RUNNER_AUTH_TOKEN", "secret-runner-token")
        with _build_client(monkeypatch) as client:
            # No header.
            assert client.get("/health").status_code == 200
            # Wrong header.
            assert (
                client.get(
                    "/health", headers={"X-Conductor-Runner-Token": "wrong-token"}
                ).status_code
                == 200
            )
            # Correct header.
            assert (
                client.get(
                    "/health", headers={"X-Conductor-Runner-Token": "secret-runner-token"}
                ).status_code
                == 200
            )

    def test_rejected_request_never_constructs_the_inner_provider(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The gate is a real gate, not just a response filter (review requirement)."""
        monkeypatch.setenv("ACA_RUNNER_AUTH_TOKEN", "secret-runner-token")
        with _build_client(monkeypatch) as client:
            client.post("/execute", json=_execute_body())
            client.post(
                "/execute",
                json=_execute_body(),
                headers={"X-Conductor-Runner-Token": "wrong-token"},
            )
        assert _FakeCopilotProvider.instances == []

    def test_malformed_body_from_unauthenticated_caller_returns_422_not_401(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Pinned contract (review finding B2): FastAPI validates the
        `RunnerAgentRequest` body *before* the handler's token check ever
        runs, so a malformed body with no token header returns FastAPI's own
        422 rather than the gate's 401 — the gate protects execution, not
        the parser. See `execute_endpoint`'s docstring."""
        monkeypatch.setenv("ACA_RUNNER_AUTH_TOKEN", "secret-runner-token")
        with _build_client(monkeypatch) as client:
            response = client.post("/execute", json={"bogus": 1})
            assert response.status_code == 422
            assert _FakeCopilotProvider.instances == []


class TestHealthReportsAuthPosture:
    """`GET /health`'s `auth_required` / `auth_token_present` fields (issue #396)."""

    def test_auth_required_false_when_token_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with _build_client(monkeypatch) as client:
            body = client.get("/health").json()
            assert body["auth_required"] is False

    def test_auth_required_true_when_token_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ACA_RUNNER_AUTH_TOKEN", "secret-runner-token")
        with _build_client(monkeypatch) as client:
            body = client.get("/health").json()
            assert body["auth_required"] is True

    def test_auth_token_present_false_when_no_header_sent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ACA_RUNNER_AUTH_TOKEN", "secret-runner-token")
        with _build_client(monkeypatch) as client:
            body = client.get("/health").json()
            assert body["auth_token_present"] is False

    def test_auth_token_present_true_for_a_wrong_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`auth_token_present` reports presence only — never validity — so
        it cannot be used as a brute-force oracle (review requirement)."""
        monkeypatch.setenv("ACA_RUNNER_AUTH_TOKEN", "secret-runner-token")
        with _build_client(monkeypatch) as client:
            body = client.get(
                "/health", headers={"X-Conductor-Runner-Token": "definitely-wrong"}
            ).json()
            assert body["auth_token_present"] is True

    def test_auth_token_present_true_for_the_correct_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ACA_RUNNER_AUTH_TOKEN", "secret-runner-token")
        with _build_client(monkeypatch) as client:
            body = client.get(
                "/health", headers={"X-Conductor-Runner-Token": "secret-runner-token"}
            ).json()
            assert body["auth_token_present"] is True


class TestInnerProviderSettingsAllowlist:
    """Runner-side `inner_provider_settings` key/base_url allowlist (issue #396)."""

    def test_runtime_url_key_is_rejected_with_400(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with _build_client(monkeypatch) as client:
            response = client.post(
                "/execute",
                json=_execute_body(inner_provider_settings={"runtime_url": "http://evil"}),
            )
            assert response.status_code == 400
            assert _FakeCopilotProvider.instances == []

    def test_headers_key_is_rejected_with_400(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with _build_client(monkeypatch) as client:
            response = client.post(
                "/execute",
                json=_execute_body(inner_provider_settings={"headers": {"X-Injected": "value"}}),
            )
            assert response.status_code == 400
            assert _FakeCopilotProvider.instances == []

    def test_all_four_allowed_keys_pass(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with _build_client(monkeypatch) as client:
            response = client.post(
                "/execute",
                json=_execute_body(
                    inner_provider_settings={
                        "base_url": "http://localhost:11434/v1",
                        "api_key": "k",
                        "bearer_token": "t",
                        "github_token": "g",
                    }
                ),
            )
            assert response.status_code == 200
            _parse_ndjson(response.text)

    def test_allowlist_rejects_off_list_base_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ACA_RUNNER_ALLOWED_BASE_URLS", "http://localhost:11434/v1")
        with _build_client(monkeypatch) as client:
            response = client.post(
                "/execute",
                json=_execute_body(inner_provider_settings={"base_url": "http://evil.example.com"}),
            )
            assert response.status_code == 400
            assert _FakeCopilotProvider.instances == []

    def test_allowlist_admits_on_list_base_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ACA_RUNNER_ALLOWED_BASE_URLS", "http://localhost:11434/v1")
        with _build_client(monkeypatch) as client:
            response = client.post(
                "/execute",
                json=_execute_body(
                    inner_provider_settings={"base_url": "http://localhost:11434/v1"}
                ),
            )
            assert response.status_code == 200
            _parse_ndjson(response.text)

    def test_unset_allowlist_admits_any_base_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with _build_client(monkeypatch) as client:
            response = client.post(
                "/execute",
                json=_execute_body(
                    inner_provider_settings={"base_url": "http://anything.example.com"}
                ),
            )
            assert response.status_code == 200
            _parse_ndjson(response.text)

    def test_non_string_base_url_returns_400_not_500_with_allowlist_configured(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: a non-string `base_url` must not crash with an
        unhandled `AttributeError` -> 500 (review finding B1) — it must
        return a clean, non-retryable 400 like every other malformed
        `inner_provider_settings` value."""
        monkeypatch.setenv("ACA_RUNNER_ALLOWED_BASE_URLS", "http://localhost:11434/v1")
        with _build_client(monkeypatch) as client:
            response = client.post(
                "/execute",
                json=_execute_body(inner_provider_settings={"base_url": 123}),
            )
            assert response.status_code == 400
            assert "message" in response.json().get("error", {})
            assert _FakeCopilotProvider.instances == []


class TestRoutingPreferences:
    """Copilot routing preferences reach the inner provider or fail before streaming."""

    def test_health_advertises_routing_feature(self, client: TestClient) -> None:
        # Requirement: hosts gate tier-bearing requests on this advertisement.
        from conductor.execution.agent_wire import RUNNER_ROUTING_FEATURE

        features = client.get("/health").json()["features"]
        assert RUNNER_ROUTING_FEATURE == "copilot_model_routing"
        assert {"interrupt", RUNNER_ROUTING_FEATURE} <= set(features)

    @pytest.mark.parametrize(
        ("agent", "field", "value"),
        [
            ({"model": "fusion", "fusion_tier": "max"}, "fusion_tier", "max"),
            ({"model": "auto", "auto_tier": "premium-v2"}, "auto_tier", "premium-v2"),
        ],
    )
    def test_preference_reaches_inner_agent(
        self, client: TestClient, agent: dict[str, str], field: str, value: str
    ) -> None:
        response = client.post("/execute", json=_execute_body(agent={"name": "a", **agent}))
        assert response.status_code == 200
        _parse_ndjson(response.text)

        inner = _FakeCopilotProvider.instances[0].execute_calls[0]["agent"]
        assert getattr(inner, field) == value

    def test_absent_preference_reaches_inner_agent_as_none(self, client: TestClient) -> None:
        response = client.post("/execute", json=_execute_body())
        assert response.status_code == 200
        _parse_ndjson(response.text)

        inner = _FakeCopilotProvider.instances[0].execute_calls[0]["agent"]
        assert (inner.fusion_tier, inner.auto_tier) == (None, None)

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            ({"agent": {"name": "a", "model": "gpt-4.1", "fusion_tier": "high"}}, "requires"),
            ({"agent": {"name": "a", "model": "fusion", "auto_tier": "x"}}, "requires"),
            ({"agent": {"name": "a", "model": "fusion", "fusion_tier": "ultra"}}, "fusion_tier"),
            (
                {"agent": {"name": "a", "model": "fusion", "fusion_tier": "{{ tier }}"}},
                "unresolved",
            ),
            (
                {"agent": {"name": "a", "model": "auto", "auto_tier": "{{ tier }}"}},
                "unresolved",
            ),
            (
                {
                    "agent": {
                        "name": "a",
                        "model": "auto",
                        "auto_tier": "{% if true %}efficiency{% endif %}",
                    }
                },
                "unresolved",
            ),
            ({"agent": {"name": "a", "model": "auto", "auto_tier": " "}}, "nonblank"),
            (
                {"agent": {"name": "a", "model": "auto", "fusion_tier": "high", "auto_tier": "x"}},
                "mutually exclusive",
            ),
            (
                {
                    "agent": {"name": "a", "model": "auto", "auto_tier": "x"},
                    "inner_provider": "openai",
                },
                "copilot inner provider",
            ),
            (
                {
                    "agent": {"name": "a", "model": "fusion", "fusion_tier": "high"},
                    "inner_provider_settings": {"base_url": "https://byok.example.com"},
                },
                "BYOK",
            ),
        ],
    )
    def test_incompatible_request_is_rejected_before_streaming(
        self, client: TestClient, overrides: dict[str, Any], message: str
    ) -> None:
        response = client.post("/execute", json=_execute_body(**overrides))

        assert response.status_code == 400
        assert not response.headers["content-type"].startswith("application/x-ndjson")
        assert message in response.json()["error"]["message"]
        assert _FakeCopilotProvider.instances == []


class TestExecuteTerminalErrorClassification:
    """The runner forwards only explicit failure classification (issue #698)."""

    def _terminal(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch, error: Exception
    ) -> dict[str, Any]:
        original_execute = _FakeCopilotProvider.execute

        async def _failing_execute(self: _FakeCopilotProvider, *args: Any, **kwargs: Any) -> Any:
            self.execute_error = error
            return await original_execute(self, *args, **kwargs)

        monkeypatch.setattr(_FakeCopilotProvider, "execute", _failing_execute)
        response = client.post("/execute", json=_execute_body())
        frames = _parse_ndjson(response.text)
        assert frames[-1]["type"] == "error"
        return frames[-1]["data"]

    def test_classified_failure_is_forwarded(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.exceptions import ProviderError

        data = self._terminal(
            client,
            monkeypatch,
            ProviderError("HTTP 503 from model", is_retryable=False, failure_kind="provider_error"),
        )
        assert data["failure_kind"] == "provider_error"
        assert "HTTP 503 from model" in data["message"]

    @pytest.mark.parametrize(
        "error",
        [RuntimeError("inner SDK exploded"), ValueError("bad"), TimeoutError("deadline")],
    )
    def test_generic_failure_is_not_labelled(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch, error: Exception
    ) -> None:
        data = self._terminal(client, monkeypatch, error)
        assert "failure_kind" not in data

    def test_unclassified_provider_error_is_not_labelled(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.exceptions import ProviderError

        data = self._terminal(client, monkeypatch, ProviderError("auth refused"))
        assert "failure_kind" not in data

    def test_preflight_error_body_is_not_labelled(self, client: TestClient) -> None:
        response = client.post(
            "/execute",
            json=_execute_body(agent={"name": "implement", "context_tier": "not-a-real-tier"}),
        )
        assert response.status_code == 400
        body = response.json()
        assert "failure_kind" not in body.get("error", body)
