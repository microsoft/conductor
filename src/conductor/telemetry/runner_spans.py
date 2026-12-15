"""Runner-only span processing, loaded lazily when the SDK is available."""

from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Link, Status

from conductor import redaction


class RunnerSpanProcessor(BatchSpanProcessor):
    """Scrub on the execution task, before the shared batch worker takes ownership."""

    def on_end(self, span: ReadableSpan) -> None:
        redactor = redaction.current()
        if redactor is None:
            # A span ending outside a request cannot safely be attributed or scrubbed.
            return
        if not redactor.active:
            super().on_end(span)
            return

        scrub = redactor.scrub
        super().on_end(
            ReadableSpan(
                name=scrub(span.name),
                context=span.context,
                parent=span.parent,
                resource=span.resource,
                kind=span.kind,
                instrumentation_scope=span.instrumentation_scope,
                start_time=span.start_time,
                end_time=span.end_time,
                attributes=scrub(dict(span.attributes or {})),
                events=[
                    Event(scrub(e.name), scrub(dict(e.attributes or {})), e.timestamp)
                    for e in span.events
                ],
                links=[
                    Link(link.context, scrub(dict(link.attributes or {}))) for link in span.links
                ],
                status=Status(span.status.status_code, scrub(span.status.description)),
            )
        )
