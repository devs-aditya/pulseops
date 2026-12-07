"""Shared telemetry helpers: JSON logs + trace context.

Day 1 keeps this hand-written on purpose so you can see every moving part.
Later we swap the trace-ID plumbing for OpenTelemetry, which does the same
thing (W3C `traceparent` headers) with less code and more features.
"""
import contextvars
import json
import logging
import os
import re
import secrets
import sys
import time
from datetime import datetime, timezone

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

SERVICE_NAME = os.getenv("SERVICE_NAME", "unknown")

# A ContextVar holds a value per request (per asyncio task), so two requests
# running at the same time never see each other's trace IDs.
trace_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("trace_id", default=None)
span_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("span_id", default=None)
parent_span_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("parent_span_id", default=None)

# W3C Trace Context header: version-traceid-parentid-flags
# e.g. 00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01
TRACEPARENT_RE = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")


def new_trace_id() -> str:
    return secrets.token_hex(16)  # 32 hex chars


def new_span_id() -> str:
    return secrets.token_hex(8)  # 16 hex chars


def parse_traceparent(header: str | None) -> tuple[str, str] | None:
    """Return (trace_id, parent_span_id) or None if the header is missing/invalid."""
    if not header:
        return None
    match = TRACEPARENT_RE.match(header.strip().lower())
    if not match:
        return None
    return match.group(1), match.group(2)


def current_traceparent() -> str | None:
    """Header to send on an outgoing call: same trace, OUR span as the parent."""
    trace_id, span_id = trace_id_var.get(), span_id_var.get()
    if not trace_id or not span_id:
        return None
    return f"00-{trace_id}-{span_id}-01"


class JsonFormatter(logging.Formatter):
    """Turn every log record into one JSON object on one line."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(timespec="milliseconds"),
            "service": SERVICE_NAME,
            "severity": record.levelname,
            "message": record.getMessage(),
            "trace_id": trace_id_var.get(),
            "span_id": span_id_var.get(),
            "parent_span_id": parent_span_id_var.get(),
        }
        # Anything passed as logger.info("...", extra={"fields": {...}})
        entry.update(getattr(record, "fields", {}))
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry)


def configure_logging() -> logging.Logger:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(os.getenv("LOG_LEVEL", "INFO"))
    # Uvicorn's own access log is plain text; we write our own JSON one instead.
    logging.getLogger("uvicorn.access").disabled = True
    # httpx logs every request at INFO; keep it quiet so our logs stay readable.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return logging.getLogger(SERVICE_NAME)


class TraceMiddleware(BaseHTTPMiddleware):
    """Runs around every request.

    1. Continue the caller's trace (or start a new one).
    2. Give this request its own span ID.
    3. Time the request and write one JSON "request completed" log line.
    4. Echo trace headers back so a client can look the request up later.
    """

    def __init__(self, app, logger: logging.Logger):
        super().__init__(app)
        self.logger = logger

    async def dispatch(self, request: Request, call_next):
        parsed = parse_traceparent(request.headers.get("traceparent"))
        trace_id, parent_span_id = parsed if parsed else (new_trace_id(), None)
        tokens = [
            trace_id_var.set(trace_id),
            span_id_var.set(new_span_id()),
            parent_span_id_var.set(parent_span_id),
        ]
        start = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["x-trace-id"] = trace_id
            response.headers["traceparent"] = current_traceparent()
            return response
        finally:
            # Health checks run every few seconds; logging them would drown real traffic.
            if request.url.path != "/health":
                self._log_request(request, status, start)
            for var, token in zip((trace_id_var, span_id_var, parent_span_id_var), tokens):
                var.reset(token)

    def _log_request(self, request: Request, status: int, start: float) -> None:
        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        route = request.scope.get("route")
        self.logger.info(
            "request completed",
            extra={"fields": {
                "event": "http_request",
                "method": request.method,
                # Route template (/orders/{id}), not the raw path, so metrics group cleanly.
                "route": getattr(route, "path", request.url.path),
                "status_code": status,
                "outcome": "success" if status < 500 else "error",
                "duration_ms": duration_ms,
            }},
        )
