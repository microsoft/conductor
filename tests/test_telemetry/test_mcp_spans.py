"""MCP client spans exported by real workflows over local stdio."""

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Final
from unittest.mock import patch

import pytest
from mcp import Client
from mcp.server import ServerRequestContext
from mcp.types import Tool

pytest.importorskip("opentelemetry.sdk")

from opentelemetry import baggage, context, trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic_ai.models.test import TestModel as LocalModel

from conductor.config.schema import MCPServerDef, WorkflowConfig
from conductor.engine.workflow import RunContext, WorkflowEngine
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.exceptions import ExecutionError
from conductor.mcp.serve.protocol import tool_server
from conductor.providers.openai import OpenAIProvider
from conductor.telemetry.mcp_spans import McpSafeExporter
from conductor.telemetry.setup import init_tracer_provider
from conductor.telemetry.subscriber import TelemetrySubscriber

_PEER: Final = Path(__file__).parents[1] / "test_mcp" / "managed_mcp_fixture.py"


@pytest.fixture
def exporter(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> InMemorySpanExporter:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4317")
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    monkeypatch.delenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", raising=False)
    return InMemorySpanExporter()


async def _run(exporter: InMemorySpanExporter, mode: str) -> None:
    server = MCPServerDef(
        command=sys.executable,
        args=[str(_PEER), mode, "receipt.json"],
        env={"MCP_MANAGED_OVERLAY": "private-overlay"},
    )
    config = WorkflowConfig.model_validate(
        {
            "workflow": {
                "name": "mcp",
                "entry_point": "direct",
                "runtime": {"provider": "openai", "mcp_servers": {"srv": server}},
            },
            "agents": [
                {
                    "type": "mcp",
                    "name": "direct",
                    "server": "srv",
                    "tool": "inspect",
                    "arguments": {"text": "private-argument"},
                    "routes": [{"to": "worker"}],
                },
                {
                    "name": "worker",
                    "model": "gpt-4",
                    "prompt": "Inspect",
                    "output": {"result": {"type": "string"}},
                    "routes": [{"to": "$end"}],
                },
            ],
            "output": {"result": "{{ worker.output.result }}"},
        }
    )
    provider = OpenAIProvider(
        api_key="test-key", model="gpt-4", mcp_servers={"srv": server.model_dump(exclude_none=True)}
    )
    provider._install_model_limits_cache([])  # Do not query the remote model catalogue.
    with patch("conductor.telemetry.setup._create_otlp_exporter", return_value=exporter):
        tracer = init_tracer_provider(run_id="run")
    assert tracer is not None
    subscriber = TelemetrySubscriber(tracer)
    emitter = WorkflowEventEmitter()
    emitter.subscribe(subscriber.on_event)
    engine = WorkflowEngine(
        config, provider, event_emitter=emitter, run_context=RunContext(run_id="run")
    )
    try:
        with patch(
            "conductor.providers._pydantic_ai.agent_builder._resolve_openai_model",
            return_value=LocalModel(
                call_tools=["srv__inspect"], custom_output_args={"result": "ok"}
            ),
        ):
            await engine.run({})
    finally:
        subscriber.close()
        await provider.close()


async def test_mcp_requests_belong_to_direct_and_provider_tools(
    exporter: InMemorySpanExporter, tmp_path: Path
) -> None:
    # Requirement: each real SDK request nests under its own operation without duplicate steps.
    (tmp_path / "shared.txt").write_text("private-result")
    before = trace.get_current_span()
    token = context.attach(baggage.set_baggage("tenant", "private-tenant"))
    try:
        await _run(exporter, "trace")
        assert baggage.get_baggage("tenant") == "private-tenant"
    finally:
        context.detach(token)

    # Both peers must receive trace context without ambient application baggage.
    receipts = list(tmp_path.glob("trace-*.jsonl"))
    assert len(receipts) == 2
    for receipt in receipts:
        requests = dict(map(json.loads, receipt.read_text(encoding="utf-8").splitlines()))
        assert requests.keys() == {"initialize", "tools/list", "tools/call"}
        for keys in requests.values():
            assert "traceparent" in keys and "baggage" not in keys

    spans = exporter.get_finished_spans()
    (root,) = [s for s in spans if s.name == "invoke_workflow mcp"]
    assert root.context is not None
    assert all(s.context and s.context.trace_id == root.context.trace_id for s in spans)
    tools = [s for s in spans if s.name in {"execute_tool inspect", "execute_tool srv__inspect"}]
    calls = [
        s
        for s in spans
        if s.kind == trace.SpanKind.CLIENT
        and (s.attributes or {}).get("mcp.method.name") == "tools/call"
    ]
    assert len(calls) == len(tools) == 2
    assert [s.parent for s in calls] == [s.context for s in tools]
    assert all(s.name != "invoke_agent direct" for s in spans)
    assert trace.get_current_span() is before
    assert all("private-" not in s.to_json() for s in spans)


@pytest.mark.parametrize("attribute_limit", [128, 3])
async def test_mcp_protocol_error_does_not_export_server_message(
    exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch, attribute_limit: int
) -> None:
    # Even if the attribute limit evicts the method, never export the peer's error payload.
    monkeypatch.setenv("OTEL_SPAN_ATTRIBUTE_COUNT_LIMIT", str(attribute_limit))
    with pytest.raises(ExecutionError):
        await _run(exporter, "secret-error")

    spans = exporter.get_finished_spans()
    (failed,) = [s for s in spans if s.kind == trace.SpanKind.CLIENT]
    assert failed.status.status_code == trace.StatusCode.ERROR
    assert failed.status.description is None
    assert (failed.attributes or {})["rpc.response.status_code"] == "-32001"
    if attribute_limit == 128:
        assert (failed.attributes or {})["mcp.method.name"] == "initialize"
    assert all("private-overlay" not in s.to_json() for s in spans)


async def test_overlapping_mcp_requests_restore_each_callers_context(
    exporter: InMemorySpanExporter,
) -> None:
    # Finish the second request first, then cancel and retry in the same caller task.
    entered = asyncio.Event()
    release = asyncio.Event()

    async def handle(
        ctx: ServerRequestContext, name: str, args: dict[str, object]
    ) -> dict[str, str]:
        if name == "first":
            entered.set()
            await release.wait()
        return {"tool": name}

    with patch("conductor.telemetry.setup._create_otlp_exporter", return_value=exporter):
        provider = init_tracer_provider(run_id="run")
    assert provider is not None
    subscriber = TelemetrySubscriber(provider)
    before = trace.get_current_span()
    subscriber.on_event(WorkflowEvent("workflow_started", time.time(), {"run_id": "run"}))
    root = trace.get_current_span()
    names = ("first", "second", "retry")
    catalogue = tuple(Tool(name=name, input_schema={"type": "object"}) for name in names)
    server = tool_server("overlap", catalogue, handle)

    async def call(name: str) -> None:
        assert trace.get_current_span() is root
        data = {"agent_name": name, "server": "srv", "tool": name}
        subscriber.on_event(WorkflowEvent("mcp_started", time.time(), data))
        try:
            result = await client.call_tool(name, {})
            assert result.structured_content == {"tool": name}
        except asyncio.CancelledError:
            # The engine signals a dashboard interruption with agent_paused, not mcp_failed.
            subscriber.on_event(WorkflowEvent("agent_paused", time.time(), data))
            raise
        else:
            subscriber.on_event(WorkflowEvent("mcp_completed", time.time(), data))
        finally:
            assert trace.get_current_span() is root

    try:
        async with asyncio.timeout(10), Client(server, mode="legacy") as client:
            await client.list_tools()
            async with asyncio.TaskGroup() as group:
                first = group.create_task(call("first"))
                await entered.wait()
                await call("second")
                assert not first.done()
                release.set()
            entered.clear()
            release.clear()

            async def retry() -> None:
                with pytest.raises(asyncio.CancelledError):
                    await call("first")
                await call("retry")

            async with asyncio.TaskGroup() as group:
                attempt = group.create_task(retry())
                await entered.wait()
                attempt.cancel()
    finally:
        subscriber.close()
    assert trace.get_current_span() is before
    spans = exporter.get_finished_spans()
    tools = [s for s in spans if s.name.startswith("execute_tool ")]
    calls = [s for s in spans if s.name.startswith("MCP send tools/call ")]
    assert [s.name for s in tools] == [
        "execute_tool second",
        "execute_tool first",
        "execute_tool first",
        "execute_tool retry",
    ]
    assert len(calls) == len(tools)
    for request, tool in zip(calls, tools, strict=True):
        assert request.name == f"MCP send tools/call {tool.name.split()[-1]}"
        assert request.parent == tool.context
        assert tool.parent == root.get_span_context()


def test_mixed_client_batch_preserves_non_mcp_diagnostics(exporter: InMemorySpanExporter) -> None:
    # Only the MCP client's diagnostics are private; preserve both spans' identities and codes.
    raw = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(raw))
    try:
        for scope in ("mcp-python-sdk", "http-client"):
            tracer = provider.get_tracer(scope)
            with (
                tracer.start_as_current_span("parent"),
                tracer.start_as_current_span("request", kind=trace.SpanKind.CLIENT) as span,
            ):
                span.set_attribute("error.type", "timeout")
                span.set_status(trace.StatusCode.ERROR, "timeout details")
                span.add_event("diagnostic", {"detail": "unavailable"})
    finally:
        provider.shutdown()

    clients = [s for s in raw.get_finished_spans() if s.kind == trace.SpanKind.CLIENT]
    McpSafeExporter(exporter).export(clients)
    mcp, http = exporter.get_finished_spans()
    for original, exported in zip(clients, (mcp, http), strict=True):
        assert exported.context == original.context
        assert exported.parent is not None and exported.parent == original.parent
        assert exported.status.status_code == trace.StatusCode.ERROR
        assert exported.attributes == {"error.type": "timeout"}
    assert mcp.status.description is None and not mcp.events
    assert http.status.description == "timeout details"
    (event,) = http.events
    assert event.name == "diagnostic" and event.attributes == {"detail": "unavailable"}
