"""Private HTTP/protobuf receiver for the real Docker trace test."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4


@dataclass(frozen=True, slots=True)
class ReceivedSpan:
    service: str
    name: str
    trace_id: str
    span_id: str
    parent_id: str
    attributes: dict[str, str]


class TraceReceiver:
    def __init__(self) -> None:
        self.path = f"/{uuid4().hex}/v1/traces"
        self.port = 0
        self._spans: list[ReceivedSpan] = []
        self._lock = threading.Lock()

    def endpoint(self, host: str) -> str:
        return f"http://{host}:{self.port}{self.path}"

    def snapshot(self) -> list[ReceivedSpan]:
        with self._lock:
            return self._spans.copy()

    def append(self, spans: list[ReceivedSpan]) -> None:
        with self._lock:
            self._spans.extend(spans)


@contextmanager
def receive_traces() -> Iterator[TraceReceiver]:
    # Import on selection, not at collection time in the ordinary test suite.
    from google.protobuf.message import DecodeError
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
        ExportTraceServiceResponse,
    )

    receiver = TraceReceiver()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 -- stdlib HTTP handler protocol.
            if self.path != receiver.path:
                self.send_error(404)
                return
            if self.headers.get("Content-Type") != "application/x-protobuf":
                self.send_error(415)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 1024 * 1024:
                    self.send_error(413)
                    return
                self.connection.settimeout(3)
                request = ExportTraceServiceRequest.FromString(self.rfile.read(length))
            except (DecodeError, OSError, ValueError):
                self.send_error(400)
                return

            received: list[ReceivedSpan] = []
            for resource in request.resource_spans:
                service = next(
                    (
                        a.value.string_value
                        for a in resource.resource.attributes
                        if a.key == "service.name"
                    ),
                    "",
                )
                received.extend(
                    ReceivedSpan(
                        service,
                        span.name,
                        span.trace_id.hex(),
                        span.span_id.hex(),
                        span.parent_span_id.hex(),
                        {a.key: a.value.string_value for a in span.attributes},
                    )
                    for scope in resource.scope_spans
                    for span in scope.spans
                )
            receiver.append(received)
            body = ExportTraceServiceResponse().SerializeToString()
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    # The runner can only reach the host gateway, not host loopback.
    with ThreadingHTTPServer(("0.0.0.0", 0), Handler) as server:
        receiver.port = server.server_port
        worker = threading.Thread(target=server.serve_forever, name="test-otlp-receiver")
        worker.start()
        try:
            yield receiver
        finally:
            server.shutdown()
            worker.join(timeout=5)
            assert not worker.is_alive()
