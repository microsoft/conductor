"""Safe optional initialization for Conductor OpenTelemetry tracing."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from importlib import import_module
from typing import TYPE_CHECKING, Protocol
from urllib.parse import urlsplit

from conductor.install_hint import install_command
from conductor.telemetry import guards
from conductor.telemetry.delegating import _DelegatingTracerProvider
from conductor.telemetry.semconv import CONDUCTOR_RUN_ID

if TYPE_CHECKING:
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter
    from opentelemetry.sdk.trace.sampling import Sampler

    from conductor.runner.protocol import RunnerTraceContext

logger = logging.getLogger(__name__)

_DEFAULT_SERVICE_NAME = "conductor"
_DEFAULT_EXPORT_TIMEOUT_SECONDS = 10.0
_delegating_global_provider = _DelegatingTracerProvider()
_host_provider_warning_emitted = False
_sdk_unavailable_warning_emitted = False


@dataclass(frozen=True, slots=True)
class _OtlpConfig:
    """Immutable trace-export configuration captured from one environment snapshot."""

    protocol: str
    exporter_endpoint: str
    copilot_endpoint: str | None


class _ShutdownResource(Protocol):
    """Conductor-owned telemetry resource with deterministic cleanup."""

    def shutdown(self) -> None: ...


def init_tracer_provider(*, run_id: str) -> TracerProvider | None:
    """Create and latch a run-specific tracer provider when OTLP is configured.

    Setup is deliberately best effort: an unavailable SDK, exporter failure, or
    invalid environment configuration leaves the run uninstrumented rather than
    preventing workflow execution.
    """
    config = _resolve_otlp_config()
    if config is None or guards.sdk_disabled():
        guards.reset_telemetry_context()
        return None

    if not guards.OTEL_SDK_AVAILABLE:
        guards.reset_telemetry_context()
        _warn_sdk_unavailable_once()
        return None

    provider: TracerProvider | None = None
    try:
        provider = _build_tracer_provider(
            run_id,
            config.exporter_endpoint,
            config.protocol,
        )
        _install_delegating_global_provider()
    except Exception:  # noqa: BLE001 -- optional tracing must never stop a workflow.
        # Roll back whatever was allocated so a failure after construction
        # (e.g. global-provider discovery raising on a misconfigured
        # OTEL_PYTHON_TRACER_PROVIDER) cannot leak the provider's batch
        # worker and exporter. Only the provider built here is shut down —
        # a host-owned global provider is never ours to close.
        if provider is not None:
            try:
                provider.shutdown()
            except Exception:  # noqa: BLE001
                logger.warning(
                    "OpenTelemetry rollback of a partially initialized provider failed",
                    exc_info=True,
                )
        guards.reset_telemetry_context()
        logger.warning("OpenTelemetry tracing initialization failed", exc_info=True)
        return None

    guards.set_current_tracer_provider(provider)
    guards.set_current_run_id(run_id)
    guards.set_current_otlp_protocol(config.protocol)
    guards.set_current_otlp_endpoint(config.copilot_endpoint)
    return provider


def _resolve_otlp_protocol(environment: Mapping[str, str] | None = None) -> str:
    """Resolve the standard OTLP protocol variable to a stable exporter value."""
    values = environment if environment is not None else dict(os.environ)
    return (
        values.get("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL")
        or values.get("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")
    ).strip().lower() or "grpc"


class RunnerTraceFailure(StrEnum):
    """Safe wire categories, distinct from intentionally disabled tracing."""

    CONFIGURATION = "configuration"
    EXPORTER = "exporter"


def init_runner_tracer_provider() -> TracerProvider | RunnerTraceFailure | None:
    """Build the runner exporter without latching a request's provider globally."""
    if guards.sdk_disabled():
        return None
    config = _resolve_otlp_config()
    if config is None:
        return None
    if not _safe_runner_endpoint(config):
        logger.warning("Runner OpenTelemetry endpoint or protocol is invalid; using tool fallback")
        return RunnerTraceFailure.CONFIGURATION
    if not guards.OTEL_SDK_AVAILABLE:
        _warn_sdk_unavailable_once()
        return None

    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace.sampling import ALWAYS_ON, ParentBased

    from conductor.telemetry.runner_spans import RunnerSpanProcessor

    resource = Resource(
        {"service.name": os.environ.get("OTEL_SERVICE_NAME") or _DEFAULT_SERVICE_NAME}
    )
    try:
        # Unlike Pydantic AI, MCP obtains its tracer globally. The delegator
        # resolves the active runner_trace_scope on each call, even on reuse.
        _install_delegating_global_provider()
        return _build_provider(
            resource,
            config.exporter_endpoint,
            config.protocol,
            sampler=ParentBased(ALWAYS_ON),
            processor_factory=RunnerSpanProcessor,
        )
    except Exception:  # noqa: BLE001 -- runner execution must retain its fallback.
        logger.warning("Runner OpenTelemetry initialization failed; using tool fallback")
        return RunnerTraceFailure.EXPORTER


def _safe_runner_endpoint(config: _OtlpConfig) -> bool:
    endpoint = config.exporter_endpoint
    if config.protocol not in {"grpc", "http/protobuf"} or any(
        char.isspace() or ord(char) < 32 for char in endpoint
    ):
        return False
    bare_grpc = config.protocol == "grpc" and "://" not in endpoint
    try:
        parsed = urlsplit(f"//{endpoint}" if bare_grpc else endpoint)
        port = parsed.port
    except ValueError:
        return False
    return (
        (bare_grpc or parsed.scheme in {"http", "https"})
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
        and not parsed.query
        and not parsed.fragment
        and (not bare_grpc or not parsed.path)
        and port != 0
    )


@contextmanager
def runner_trace_context(
    carrier: RunnerTraceContext | None,
    initialize: Callable[[], TracerProvider | RunnerTraceFailure | None],
    *,
    pydantic_provider: bool,
) -> Iterator[RunnerTraceFailure | None]:
    """Extract into an empty W3C context and attach only on the executing task."""
    if carrier is None or not guards.OTEL_SDK_AVAILABLE:
        with guards.runner_trace_scope(None, None):
            yield None
        return

    from opentelemetry.context import Context, attach, detach
    from opentelemetry.trace import TraceFlags, get_current_span
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    headers = {"traceparent": carrier.traceparent}
    if carrier.tracestate is not None:
        headers["tracestate"] = carrier.tracestate
    context = TraceContextTextMapPropagator().extract(headers, context=Context())
    parent = get_current_span(context).get_span_context()
    result = (
        initialize()
        if pydantic_provider and parent.is_valid and parent.trace_flags & TraceFlags.SAMPLED
        else None
    )
    provider = None if isinstance(result, RunnerTraceFailure) else result
    token = attach(context)
    try:
        with guards.runner_trace_scope(provider, carrier.run_id if parent.is_valid else None):
            yield result if isinstance(result, RunnerTraceFailure) else None
    finally:
        detach(token)


def _resolve_otlp_config() -> _OtlpConfig | None:
    """Capture standard OTLP endpoint and protocol precedence once per run."""
    environment = dict(os.environ)
    general_endpoint = environment.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    traces_endpoint = environment.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "").strip()
    if not general_endpoint and not traces_endpoint:
        return None

    protocol = _resolve_otlp_protocol(environment)
    if traces_endpoint:
        exporter_endpoint = traces_endpoint
    elif protocol == "grpc":
        exporter_endpoint = general_endpoint
    else:
        exporter_endpoint = _append_http_traces_path(general_endpoint)
    return _OtlpConfig(
        protocol=protocol,
        exporter_endpoint=exporter_endpoint,
        copilot_endpoint=general_endpoint or None,
    )


def _build_tracer_provider(run_id: str, endpoint: str, protocol: str) -> TracerProvider:
    """Build one run-local provider without changing the process global provider."""
    from opentelemetry.sdk.resources import Resource

    # Resource.create automatically merges standard resource attributes from the environment
    # (specifically OTEL_RESOURCE_ATTRIBUTES) with Conductor's run identity.
    resource = Resource.create(
        {
            "service.name": os.environ.get("OTEL_SERVICE_NAME") or _DEFAULT_SERVICE_NAME,
            CONDUCTOR_RUN_ID: run_id,
        }
    )
    return _build_provider(resource, endpoint, protocol)


def _build_provider(
    resource: Resource,
    endpoint: str,
    protocol: str,
    *,
    sampler: Sampler | None = None,
    processor_factory: type[BatchSpanProcessor] | None = None,
) -> TracerProvider:
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    from conductor.telemetry.mcp_spans import McpSafeExporter

    # shutdown_on_exit=False: the SDK otherwise registers an atexit shutdown
    # whose BatchSpanProcessor join (up to 30s) can stall interpreter exit on a
    # hung collector. TelemetrySubscriber.close() is the single owner of the
    # provider lifecycle instead; a crashed run simply exports nothing more.
    provider = TracerProvider(resource=resource, sampler=sampler, shutdown_on_exit=False)
    try:
        exporter = McpSafeExporter(_create_otlp_exporter(protocol, endpoint))
    except Exception:
        _rollback_resource(provider, "provider")
        raise
    try:
        processor = (processor_factory or BatchSpanProcessor)(exporter)
    except Exception:
        _rollback_resource(exporter, "exporter")
        _rollback_resource(provider, "provider")
        raise
    try:
        provider.add_span_processor(processor)
    except Exception:
        _rollback_resource(processor, "span processor")
        _rollback_resource(provider, "provider")
        raise
    return provider


def _rollback_resource(resource: _ShutdownResource, name: str) -> None:
    """Shut down one Conductor-owned telemetry resource without replacing the root error."""
    try:
        resource.shutdown()
    except Exception:  # noqa: BLE001 -- rollback must preserve the original setup failure.
        logger.warning("OpenTelemetry %s rollback failed", name, exc_info=True)


def _install_delegating_global_provider() -> None:
    """Install the permanent delegator unless the host owns the global provider."""
    from opentelemetry import trace
    from opentelemetry.trace import ProxyTracerProvider

    global _delegating_global_provider
    global_provider = trace.get_tracer_provider()
    if isinstance(global_provider, _DelegatingTracerProvider):
        return
    if global_provider is None or isinstance(global_provider, ProxyTracerProvider):
        trace.set_tracer_provider(_delegating_global_provider)
        return
    _warn_host_provider_once()


def _warn_sdk_unavailable_once() -> None:
    """Report a missing optional SDK once per process when OTLP is requested."""
    global _sdk_unavailable_warning_emitted
    if _sdk_unavailable_warning_emitted:
        return
    _sdk_unavailable_warning_emitted = True
    logger.warning(
        "OpenTelemetry tracing requires opentelemetry-sdk. Install it with: %s",
        install_command("telemetry"),
    )


def _warn_host_provider_once() -> None:
    """Report that a host-owned provider remains responsible for global spans."""
    global _host_provider_warning_emitted
    if _host_provider_warning_emitted:
        return
    _host_provider_warning_emitted = True
    logger.warning(
        "OpenTelemetry global tracer provider is already configured by the host; "
        "Conductor will export native spans through its run-local provider only."
    )


def _create_otlp_exporter(protocol: str, endpoint: str) -> SpanExporter:
    """Create the OTLP exporter selected by the captured protocol and endpoint."""
    if protocol == "grpc":
        module_name = "opentelemetry.exporter.otlp.proto.grpc.trace_exporter"
    else:
        module_name = "opentelemetry.exporter.otlp.proto.http.trace_exporter"

    exporter_module = import_module(module_name)
    return exporter_module.OTLPSpanExporter(
        endpoint=endpoint,
        timeout=_DEFAULT_EXPORT_TIMEOUT_SECONDS,
    )


def _append_http_traces_path(base_endpoint: str) -> str:
    """Append the standard trace path to a general OTLP/HTTP endpoint."""
    return base_endpoint.rstrip("/") + "/v1/traces"
