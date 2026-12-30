"""Tracing with OpenTelemetry (OTel).

Day 1 did this by hand: read the `traceparent` header, make IDs, pass them on.
OpenTelemetry does exactly the same job (same W3C header), but automatically:

- FastAPIInstrumentor starts a SERVER span for every request, continuing the
  caller's trace if a `traceparent` header came in.
- HTTPXClientInstrumentor starts a CLIENT span for every outgoing call and
  adds the `traceparent` header for us. No more passing headers by hand.

Finished spans go to an *exporter*. Day 3's prints one JSON line per span to
stdout, in the shape of `common.contracts.Span`. Day 4 adds a second one that
posts the same records into Redis (redis_exporter.py); setup_tracing picks it
whenever REDIS_URL is set. Nothing else has to change.
"""
import json
import sys
from datetime import datetime, timezone

from opentelemetry import baggage, context, trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, Span as SdkSpan, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import SpanKind, StatusCode
from starlette.types import ASGIApp, Receive, Scope, Send

from common.contracts import Span
from common.streams import redis_url

SCENARIO_KEY = "scenario_id"
SCENARIO_HEADER = b"x-scenario-id"

_KINDS = {SpanKind.SERVER: "server", SpanKind.CLIENT: "client", SpanKind.INTERNAL: "internal",
          SpanKind.PRODUCER: "producer", SpanKind.CONSUMER: "consumer"}
_STATUS = {StatusCode.OK: "ok", StatusCode.ERROR: "error", StatusCode.UNSET: "unset"}


# --- turning an OTel span into our contract ---------------------------------

def to_contract(span: ReadableSpan) -> Span:
    ctx = span.context
    attrs = dict(span.attributes or {})
    http_status = attrs.get("http.response.status_code", attrs.get("http.status_code"))
    return Span(
        trace_id=format(ctx.trace_id, "032x"),
        span_id=format(ctx.span_id, "016x"),
        parent_span_id=format(span.parent.span_id, "016x") if span.parent else None,
        service=span.resource.attributes.get("service.name", "unknown"),
        operation=span.name,
        kind=_KINDS.get(span.kind, "internal"),
        start_ts=datetime.fromtimestamp(span.start_time / 1e9, tz=timezone.utc),
        duration_ms=round((span.end_time - span.start_time) / 1e6, 2),
        status=_STATUS[span.status.status_code],
        http_status=http_status,
        scenario_id=attrs.get(SCENARIO_KEY),
        # Keep only our own attributes (amount, fault mode...), not OTel's long list.
        attributes={k: v for k, v in attrs.items() if k.startswith(("payment.", "fault."))},
    )


class JsonLinesSpanExporter(SpanExporter):
    """Prints each finished span as one JSON line. Used when REDIS_URL isn't set."""

    def __init__(self, out=sys.stdout):
        self.out = out

    def export(self, spans) -> SpanExportResult:
        for s in spans:
            record = {"event": "span", **to_contract(s).model_dump(mode="json")}
            self.out.write(json.dumps(record) + "\n")
        self.out.flush()
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        pass


# --- scenario_id: a sticky note that travels with the request ---------------

class ScenarioSpanProcessor(SpanProcessor):
    """Copies the scenario_id from baggage onto every span as it starts."""

    def on_start(self, span: SdkSpan, parent_context=None) -> None:
        scenario = baggage.get_baggage(SCENARIO_KEY, parent_context)
        if scenario:
            span.set_attribute(SCENARIO_KEY, str(scenario))


class RequestContextMiddleware:
    """Runs around every request, just inside OTel's own middleware. Two jobs:

    1. Turn the load generator's `x-scenario-id` header into OTel *baggage*.
       Baggage is a set of key=value pairs that OTel carries along with the
       trace (in a `baggage` header), so Payment learns the scenario without
       Checkout forwarding anything by hand.
    2. Add an `x-trace-id` response header, so whoever sent the request
       (you, with curl) can look its trace up afterwards.

    Written as plain ASGI (not BaseHTTPMiddleware) so the context we attach is
    the one the route handler actually runs in.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        token = None
        scenario = dict(scope["headers"]).get(SCENARIO_HEADER)
        if scenario:
            scenario = scenario.decode()[:64]
            # The server span started before we ran, so tag it directly.
            trace.get_current_span().set_attribute(SCENARIO_KEY, scenario)
            token = context.attach(baggage.set_baggage(SCENARIO_KEY, scenario))

        trace_id, _ = current_ids()

        async def send_with_trace_id(message):
            if message["type"] == "http.response.start" and trace_id:
                message.setdefault("headers", []).append((b"x-trace-id", trace_id.encode()))
            await send(message)

        try:
            await self.app(scope, receive, send_with_trace_id)
        finally:
            if token is not None:
                context.detach(token)


# --- one call per service to switch it all on --------------------------------

_provider: TracerProvider | None = None


def setup_tracing(service_name: str, app=None, exporter: SpanExporter | None = None) -> TracerProvider:
    """Install OTel for this process and (optionally) instrument a FastAPI app.

    Where spans go, first match wins:
      1. `exporter`, if given (tests keep spans in memory this way)
      2. Redis stream pulse:spans, if REDIS_URL is set (Day 4)
      3. one JSON line per span on stdout (Day 3)
    """
    global _provider
    if _provider is None:
        if exporter is None and redis_url():
            from common.telemetry.redis_exporter import RedisSpanExporter  # avoid a circular import
            exporter = RedisSpanExporter(redis_url())
        _provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
        _provider.add_span_processor(ScenarioSpanProcessor())
        # Batch = spans are queued and written in the background, so a slow
        # exporter never slows a customer's request down.
        _provider.add_span_processor(BatchSpanProcessor(exporter or JsonLinesSpanExporter(),
                                                        schedule_delay_millis=1000))
        trace.set_tracer_provider(_provider)
        HTTPXClientInstrumentor().instrument()
    if app is not None:
        app.add_middleware(RequestContextMiddleware)
        # /health is polled every 5 s by Docker; tracing it would be noise.
        FastAPIInstrumentor.instrument_app(app, tracer_provider=_provider, excluded_urls="health",
                                           exclude_spans=["receive", "send"])
    return _provider


def get_tracer(name: str):
    return trace.get_tracer(name)


def current_ids() -> tuple[str | None, str | None]:
    """(trace_id, span_id) of the span running right now, as hex strings."""
    ctx = trace.get_current_span().get_span_context()
    if not ctx.is_valid:
        return None, None
    return format(ctx.trace_id, "032x"), format(ctx.span_id, "016x")
