"""Data contracts: the exact shape of every record PulseOps passes around.

Think of these as the forms everyone agrees to fill in the same way. The
services write Spans and Logs; later the processor (Day 6) turns spans into
Windows and the detector (Day 7-8) opens Incidents. If every part of the
system agrees on these shapes, each part can be built and tested on its own.

Rules:
- Every record has a `service` field. Nothing downstream may hard-code
  "payment": Inventory and Fraud join on Day 9 with no pipeline changes.
- All timestamps are UTC.
"""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class Span(BaseModel):
    """One step of one request, e.g. "Payment handled POST /charge"."""
    trace_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    span_id: str = Field(pattern=r"^[0-9a-f]{16}$")
    parent_span_id: str | None = None          # None = the first step of the trace
    service: str
    operation: str                             # e.g. "POST /checkout", "payment.process"
    kind: Literal["server", "client", "internal", "producer", "consumer"] = "internal"
    start_ts: datetime
    duration_ms: float = Field(ge=0)
    status: Literal["ok", "error", "unset"] = "unset"
    http_status: int | None = None
    scenario_id: str | None = None
    attributes: dict[str, str | int | float | bool] = {}


class Log(BaseModel):
    """One log line, tied to the span that was running when it was written."""
    ts: datetime
    service: str
    severity: str
    message: str
    trace_id: str | None = None
    span_id: str | None = None
    scenario_id: str | None = None


class Window(BaseModel):
    """Summary of one service+route over a short time window (built on Day 6)."""
    service: str
    route: str
    window_start: datetime
    count: int = Field(ge=0)
    error_count: int = Field(ge=0)
    p50_ms: float | None = None
    p95_ms: float | None = None


class Incident(BaseModel):
    """Something went wrong and stayed wrong long enough to matter (Day 8)."""
    id: str
    service: str
    signal: Literal["latency", "errors"]
    state: Literal["open", "recovering", "resolved"]
    trigger_rule: dict                         # which rule fired, with its numbers
    first_seen: datetime
    last_seen: datetime
    recovered_at: datetime | None = None
    likely_cause: dict | None = None           # filled by RCA (Day 10)
    evidence: dict = {}                        # trace and log IDs that back it up
