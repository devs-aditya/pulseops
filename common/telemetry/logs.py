"""JSON logs that know which trace they belong to.

Every log line is one JSON object in the shape of `common.contracts.Log`,
plus any extra fields you pass. The trace_id and span_id come from whatever
OTel span is running when the line is written, so a log line and a span can
always be matched up: "show me every log line for this slow request".

Each line goes to stdout (so `docker compose logs` still works) and, when
REDIS_URL is set, also into the Redis stream pulse:logs (Day 4).
"""
import json
import logging
import os
import sys
from datetime import datetime, timezone

from opentelemetry import baggage

from common.streams import redis_url
from common.telemetry.redis_log_handler import RedisLogHandler
from common.telemetry.tracing import SCENARIO_KEY, current_ids


class JsonFormatter(logging.Formatter):
    """Turn every log record into one JSON object on one line."""

    def __init__(self, service: str):
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        trace_id, span_id = current_ids()
        entry = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(timespec="milliseconds"),
            "service": self.service,
            "severity": record.levelname,
            "message": record.getMessage(),
            "trace_id": trace_id,
            "span_id": span_id,
            "scenario_id": baggage.get_baggage(SCENARIO_KEY),
        }
        # Anything passed as logger.info("...", extra={"fields": {...}})
        entry.update(getattr(record, "fields", {}))
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry)


def configure_logging(service: str) -> logging.Logger:
    formatter = JsonFormatter(service)
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if redis_url():
        handlers.append(RedisLogHandler(redis_url()))
    for h in handlers:
        h.setFormatter(formatter)
    root = logging.getLogger()
    root.handlers = handlers
    root.setLevel(os.getenv("LOG_LEVEL", "INFO"))
    # Uvicorn's access log is plain text and the server span already records
    # every request (route, status, duration), so we switch it off.
    logging.getLogger("uvicorn.access").disabled = True
    # httpx logs every request at INFO; keep it quiet so our logs stay readable.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return logging.getLogger(service)
