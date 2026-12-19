"""Keep native MCP client diagnostics value-free at the OTLP boundary."""

from collections.abc import Sequence

from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import SpanKind, Status


class McpSafeExporter(SpanExporter):
    """Keep JSON-RPC error codes, not peer messages or exception payloads."""

    def __init__(self, exporter: SpanExporter) -> None:
        self._exporter = exporter

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        return self._exporter.export([_without_mcp_diagnostics(span) for span in spans])

    def shutdown(self) -> None:
        self._exporter.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._exporter.force_flush(timeout_millis)


def _without_mcp_diagnostics(span: ReadableSpan) -> ReadableSpan:
    # SDK spans bypass the workflow emitter's redaction. The server controls
    # the JSON-RPC error message, even during initialization and discovery.
    if span.kind != SpanKind.CLIENT:
        return span
    if not span.status.description and not span.events:
        return span
    # Attribute limits can evict mcp.method.name before export. The SDK's
    # instrumentation scope is independent of the span's attribute budget.
    scope = span.instrumentation_scope
    if not (scope and scope.name == "mcp-python-sdk") and "mcp.method.name" not in (
        span.attributes or {}
    ):
        return span
    return ReadableSpan(
        name=span.name,
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=span.attributes,
        links=span.links,
        kind=span.kind,
        status=Status(span.status.status_code),
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=scope,
    )
