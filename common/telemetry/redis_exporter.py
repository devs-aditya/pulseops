"""Span exporter #2: put every finished span into the Redis stream pulse:spans.

Day 3's JsonLinesSpanExporter printed spans to the screen. This one has the
same job and the same shape (common.contracts.Span), it just posts them into
the mailbox instead. Nothing else in the services changes.

Why this never slows a customer down: OTel's BatchSpanProcessor (set up in
tracing.py) calls export() from its own background thread, with batches of
spans. If Redis is slow or down, only that thread waits (at most 0.5 s), and
if its queue fills up it drops spans. The request thread never waits.
"""
import json
import sys
import time

import redis
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

from common.streams import SPANS_STREAM, STREAM_MAXLEN, connect
from common.telemetry.tracing import to_contract


class RedisSpanExporter(SpanExporter):
    def __init__(self, url: str | None = None, client: redis.Redis | None = None,
                 stream: str = SPANS_STREAM):
        self.r = client or connect(url)
        self.stream = stream
        self.sent = 0
        self.dropped = 0          # spans lost because Redis was unreachable
        self._last_warning = 0.0

    def export(self, spans) -> SpanExportResult:
        # A pipeline sends all the XADDs in one round trip instead of one each.
        pipe = self.r.pipeline(transaction=False)
        for s in spans:
            data = to_contract(s).model_dump_json()
            pipe.xadd(self.stream, {"data": data}, maxlen=STREAM_MAXLEN, approximate=True)
        try:
            pipe.execute()
        except redis.RedisError as exc:
            self.dropped += len(spans)
            self._warn(f"redis unavailable, dropped {len(spans)} spans "
                       f"(total dropped {self.dropped}): {exc.__class__.__name__}")
            return SpanExportResult.FAILURE
        self.sent += len(spans)
        return SpanExportResult.SUCCESS

    def _warn(self, msg: str) -> None:
        # At most one warning every 10 s, straight to stderr. (Not through the
        # logging module: that would try to send the warning to Redis too.)
        now = time.monotonic()
        if now - self._last_warning > 10:
            self._last_warning = now
            print(json.dumps({"event": "telemetry_dropped", "what": "spans", "message": msg}),
                  file=sys.stderr, flush=True)

    def shutdown(self) -> None:
        self.r.close()
