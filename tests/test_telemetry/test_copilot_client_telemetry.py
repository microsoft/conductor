from __future__ import annotations

import json
import logging
from collections.abc import Callable, Generator
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, call, patch

import pytest
from copilot.client import RuntimeConnection

from conductor.config.schema import ProviderSettings
from conductor.providers.copilot import CopilotProvider
from conductor.telemetry import guards
from conductor.telemetry.setup import init_tracer_provider

if TYPE_CHECKING:
    from opentelemetry.sdk.trace import TracerProvider


@pytest.fixture(autouse=True)
def reset_telemetry_context() -> Generator[None]:
    guards.reset_telemetry_context()
    yield
    guards.reset_telemetry_context()


def _activate_telemetry(
    monkeypatch: pytest.MonkeyPatch,
    *,
    run_id: str,
    protocol: str,
) -> TracerProvider:
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector-one:4318")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", protocol)
    with patch(
        "conductor.telemetry.setup._create_otlp_exporter",
        return_value=InMemorySpanExporter(),
    ):
        provider = init_tracer_provider(run_id=run_id)
    assert provider is not None
    return provider


@pytest.mark.parametrize("protocol", ["http/protobuf", "http/json"])
def test_build_client_passes_latched_http_telemetry(
    monkeypatch: pytest.MonkeyPatch,
    protocol: str,
) -> None:
    # Requirement: an active OTLP/HTTP run passes exactly the documented SDK telemetry keys.
    import conductor.providers.copilot as copilot_mod

    telemetry_provider = _activate_telemetry(
        monkeypatch,
        run_id=f"run-{protocol}",
        protocol=protocol,
    )
    monkeypatch.setenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", "true")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector-two:4319")
    client = object()
    client_factory = MagicMock(return_value=client)
    monkeypatch.setattr(copilot_mod, "CopilotClient", client_factory)

    # When: a nested Copilot runtime client is constructed after ambient settings change.
    assert CopilotProvider()._build_client() is client

    # Then: the SDK gets the run-latched endpoint, protocol, and capture policy.
    client_factory.assert_called_once_with(
        mode="coding-agent",
        runtime=RuntimeConnection.for_spawned_stdio(),
        observability={
            "telemetry": {
                "otlp_endpoint": "http://collector-one:4318",
                "otlp_protocol": protocol,
                "capture_content": True,
            }
        },
    )
    telemetry_provider.shutdown()


def test_build_client_omits_grpc_telemetry_and_warns_once(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Requirement: Copilot omits unsupported gRPC telemetry and names the HTTP remedy.
    import conductor.providers.copilot as copilot_mod

    telemetry_provider = _activate_telemetry(monkeypatch, run_id="run-grpc", protocol="grpc")
    client_factory = MagicMock(side_effect=[object(), object()])
    monkeypatch.setattr(copilot_mod, "CopilotClient", client_factory)
    caplog.set_level(logging.WARNING, logger="conductor.providers.copilot")

    # When: the provider constructs two nested clients within one telemetry run.
    CopilotProvider()._build_client()
    CopilotProvider()._build_client()

    # Then: neither constructor receives telemetry and the actionable warning occurs once.
    spawned = call(mode="coding-agent", runtime=RuntimeConnection.for_spawned_stdio())
    assert client_factory.call_args_list == [spawned, spawned]
    assert (
        sum(
            "OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf" in record.message
            for record in caplog.records
        )
        == 1
    )
    telemetry_provider.shutdown()


def test_build_client_omits_telemetry_when_otel_sdk_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requirement: OTEL_SDK_DISABLED prevents telemetry activation and client kwargs.
    import conductor.providers.copilot as copilot_mod

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    assert init_tracer_provider(run_id="run-disabled") is None
    client = object()
    client_factory = MagicMock(return_value=client)
    monkeypatch.setattr(copilot_mod, "CopilotClient", client_factory)

    # When: a client is built after telemetry setup declined the disabled SDK.
    assert CopilotProvider()._build_client() is client

    # Then: the SDK constructor gets only the spawned-runtime defaults, no observability.
    client_factory.assert_called_once_with(
        mode="coding-agent", runtime=RuntimeConnection.for_spawned_stdio()
    )


def test_runner_spawned_copilot_uses_fallback_without_ambient_otel(
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, str], None],
) -> None:
    # Requirement: a spawned runner Copilot has one host tool span and no native export.
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from starlette.testclient import TestClient

    from conductor.aca_runner.server import create_app
    from conductor.events import WorkflowEvent
    from conductor.providers import copilot as copilot_mod
    from conductor.providers.base import AgentOutput, EventCallback
    from conductor.telemetry.subscriber import TelemetrySubscriber

    monkeypatch.delenv("ACA_RUNNER_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    monkeypatch.setenv("OTEL_CUSTOM_CANARY", "must-not-reach-child")
    monkeypatch.setenv("COPILOT_OTEL_CUSTOM_CANARY", "must-not-reach-child")
    monkeypatch.setenv("COPILOT_OTEL_ENABLED", "true")
    monkeypatch.setenv("RUNNER_ENV_CANARY", "must-reach-child")
    client_factory = MagicMock()
    monkeypatch.setattr(copilot_mod, "CopilotClient", client_factory)

    async def execute(
        provider: CopilotProvider, *_: object, event_callback: EventCallback, **__: object
    ) -> AgentOutput:
        provider._build_client()
        event = SimpleNamespace(data=SimpleNamespace(tool_name="echo", result="echoed"))
        provider._forward_event("tool.execution_start", event, event_callback)
        provider._forward_event("tool.execution_complete", event, event_callback)
        return AgentOutput(content={"result": "ok"}, raw_response=None)

    monkeypatch.setattr(CopilotProvider, "execute", execute)
    with TestClient(create_app()) as client:
        response = client.post(
            "/execute",
            json={
                "agent": {"name": "worker"},
                "rendered_prompt": "echo",
                "inner_provider": "copilot",
                "inner_provider_settings": {},
                "trace_context": {
                    "traceparent": "00-00000000000000000000000000000001-0000000000000065-01",
                    "run_id": "copilot-fallback",
                },
            },
        )
    assert response.status_code == 200
    frames = [json.loads(line) for line in response.text.splitlines()]
    assert [frame["type"] for frame in frames] == [
        "agent_tool_start",
        "agent_tool_complete",
        "result",
    ]
    markers = [frame["data"].get("native_otel_spans_active") for frame in frames[:2]]
    assert markers == [False, False]

    options = client_factory.call_args.kwargs
    assert "observability" not in options
    connection = options["runtime"]
    assert connection.env is not None
    assert {
        key: value
        for key, value in connection.env.items()
        if key.startswith(("OTEL_", "COPILOT_OTEL_"))
    } == {"COPILOT_OTEL_ENABLED": "false"}
    assert connection.env["RUNNER_ENV_CANARY"] == "must-reach-child"

    sink = InMemorySpanExporter()
    host_provider = TracerProvider(shutdown_on_exit=False)
    host_provider.add_span_processor(SimpleSpanProcessor(sink))
    subscriber = TelemetrySubscriber(host_provider)

    def emit(event: str, tick: float, **fields: object) -> None:
        subscriber.on_event(WorkflowEvent(type=event, timestamp=tick, data=fields))

    try:
        emit("workflow_started", 1, name="fallback", run_id="copilot-fallback")
        emit(
            "agent_started", 2, agent_name="worker", provider="copilot", execution_backend="docker"
        )
        for tick, frame in enumerate(frames[:2], start=3):
            emit(frame["type"], tick, agent_name="worker", **frame["data"])
        emit("agent_completed", 5, agent_name="worker")
        emit("workflow_completed", 6)
        tools = [
            span.name for span in sink.get_finished_spans() if span.name.startswith("execute_tool")
        ]
        assert tools == ["execute_tool echo"]
    finally:
        subscriber.close()
    record_property("copilot_http_tool_markers", json.dumps(markers))
    record_property("host_fallback_tool_spans", json.dumps(tools))
    record_property("copilot_spawn_otel_keys", '["COPILOT_OTEL_ENABLED=false"]')


def test_build_client_warns_again_after_telemetry_reset(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Requirement: each initialized run gets one gRPC-to-HTTP guidance warning.
    import conductor.providers.copilot as copilot_mod

    client_factory = MagicMock(side_effect=[object(), object()])
    monkeypatch.setattr(copilot_mod, "CopilotClient", client_factory)
    caplog.set_level(logging.WARNING, logger="conductor.providers.copilot")

    # When: two gRPC telemetry runs initialize with a context reset between them.
    first_provider = _activate_telemetry(monkeypatch, run_id="run-one", protocol="grpc")
    CopilotProvider()._build_client()
    first_provider.shutdown()
    guards.reset_telemetry_context()
    second_provider = _activate_telemetry(monkeypatch, run_id="run-two", protocol="grpc")
    CopilotProvider()._build_client()

    # Then: both runs surface their own warning opportunity.
    assert (
        sum(
            "OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf" in record.message
            for record in caplog.records
        )
        == 2
    )
    second_provider.shutdown()


def test_runtime_connection_never_receives_telemetry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requirement: external runtimes own telemetry transport and receive no telemetry kwarg.
    import conductor.providers.copilot as copilot_mod

    telemetry_provider = _activate_telemetry(
        monkeypatch,
        run_id="run-external-runtime",
        protocol="http/protobuf",
    )
    connection = object()
    runtime_connection = MagicMock()
    runtime_connection.for_tcp.return_value = connection
    client = object()
    client_factory = MagicMock(return_value=client)
    monkeypatch.setattr(copilot_mod, "RuntimeConnection", runtime_connection)
    monkeypatch.setattr(copilot_mod, "CopilotClient", client_factory)
    provider = CopilotProvider(
        provider_settings=ProviderSettings(name="copilot", runtime_url="http://runtime:9000")
    )

    # When: a telemetry-active provider connects to an external Copilot runtime.
    assert provider._build_client() is client

    # Then: the mode and attached connection remain the only SDK constructor arguments.
    client_factory.assert_called_once_with(mode="coding-agent", runtime=connection)
    telemetry_provider.shutdown()
