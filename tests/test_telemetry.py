"""The pieces of common/telemetry on their own."""
import io
import json
import logging
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from common.contracts import Log, Span
from common.telemetry import JsonFormatter, get_tracer
from common.telemetry.tracing import JsonLinesSpanExporter, to_contract


def test_log_line_carries_the_current_trace(spans):
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(JsonFormatter("checkout"))
    log = logging.getLogger("t")
    log.addHandler(handler)
    try:
        with get_tracer("t").start_as_current_span("work") as span:
            log.warning("hello", extra={"fields": {"event": "demo"}})
    finally:
        log.removeHandler(handler)
    line = json.loads(buf.getvalue())
    assert line["trace_id"] == format(span.get_span_context().trace_id, "032x")
    assert line["span_id"] == format(span.get_span_context().span_id, "016x")
    assert line["service"] == "checkout" and line["event"] == "demo"
    Log.model_validate(line)   # the line fits the Log contract


def test_span_converts_to_contract_and_prints_one_line(spans):
    with get_tracer("t").start_as_current_span("payment.process") as s:
        s.set_attribute("payment.amount_cents", 100)
        s.set_attribute("http.url", "dropped")      # OTel noise is filtered out
    (finished,) = spans()
    c = to_contract(finished)
    assert c.operation == "payment.process" and c.parent_span_id is None
    assert c.attributes == {"payment.amount_cents": 100}
    out = io.StringIO()
    JsonLinesSpanExporter(out).export([finished])
    assert json.loads(out.getvalue())["event"] == "span"


def test_span_contract_rejects_bad_ids():
    with pytest.raises(ValidationError):
        Span(trace_id="xyz", span_id="0" * 16, service="s", operation="o",
             start_ts=datetime.now(timezone.utc), duration_ms=1)
