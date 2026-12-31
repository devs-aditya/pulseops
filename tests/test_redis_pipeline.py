"""Day 4: spans and logs travel through Redis Streams to the processor.

fakeredis is a pretend Redis that lives inside the test process, so these
tests need no Docker and no real Redis.
"""
import json
import logging
import time

import fakeredis
import pytest

from common.contracts import Log, Span
from common.streams import DEAD_STREAM, LOGS_STREAM, SPANS_STREAM
from common.telemetry import JsonFormatter, get_tracer
from common.telemetry.redis_exporter import RedisSpanExporter
from common.telemetry.redis_log_handler import RedisLogHandler
from opentelemetry.sdk.trace.export import SpanExportResult
from processor.consumer import GROUP, Consumer, RejectedBatch

DEAD_URL = "redis://127.0.0.1:1/0"   # nothing listens on port 1: "Redis is down"


@pytest.fixture
def r():
    return fakeredis.FakeRedis(decode_responses=True)


def make_span(spans, name="payment.process"):
    with get_tracer("t").start_as_current_span(name):
        pass
    return spans()


# --- producer side ------------------------------------------------------------

def test_exporter_writes_contract_spans_to_the_stream(r, spans):
    finished = make_span(spans)
    assert RedisSpanExporter(client=r).export(finished) == SpanExportResult.SUCCESS
    (msg_id, fields), = r.xrange(SPANS_STREAM)
    assert Span.model_validate_json(fields["data"]).operation == "payment.process"


def test_exporter_with_redis_down_fails_fast_and_counts(spans):
    finished = make_span(spans)
    exp = RedisSpanExporter(DEAD_URL)
    t0 = time.perf_counter()
    assert exp.export(finished) == SpanExportResult.FAILURE   # no exception
    assert time.perf_counter() - t0 < 1.0                       # no long wait
    assert exp.dropped == 1


def test_log_handler_ships_lines_in_the_background(r):
    h = RedisLogHandler(client=r, flush_interval_s=0.05)
    h.setFormatter(JsonFormatter("checkout"))
    log = logging.getLogger("t.ship")
    log.addHandler(h)
    try:
        log.warning("hello redis")
        deadline = time.time() + 2
        while r.xlen(LOGS_STREAM) == 0 and time.time() < deadline:
            time.sleep(0.02)
    finally:
        log.removeHandler(h)
        h.close()
    (_, fields), = r.xrange(LOGS_STREAM)
    assert Log.model_validate_json(fields["data"]).message == "hello redis"


def test_log_handler_never_blocks_when_redis_is_down():
    # A tiny queue and a dead Redis: emit() must still return instantly.
    h = RedisLogHandler(DEAD_URL, max_queue=5)
    h.setFormatter(JsonFormatter("checkout"))
    log = logging.getLogger("t.block")
    log.addHandler(h)
    try:
        t0 = time.perf_counter()
        for i in range(1000):
            log.warning("line %d", i)
        assert time.perf_counter() - t0 < 0.5      # 1000 lines, no waiting
    finally:
        log.removeHandler(h)
        h.close()
    assert h.dropped > 0 and h.sent == 0


# --- consumer side ------------------------------------------------------------

def add_span(r, spans):
    (s,) = make_span(spans)
    RedisSpanExporter(client=r).export([s])


def test_consumer_reads_handles_and_acks(r, spans):
    got = []
    c = Consumer(r, "p1", handler=got.extend)
    c.ensure_groups()
    c.ensure_groups()                    # running it twice is fine (BUSYGROUP)
    add_span(r, spans)
    assert c.poll(block_ms=10) == 1
    assert isinstance(got[0].rec, Span)
    assert r.xpending(SPANS_STREAM, GROUP)["pending"] == 0   # ACKed


def test_failed_handler_leaves_message_pending_for_retry(r, spans):
    def broken(batch):
        raise RuntimeError("database down")
    c = Consumer(r, "p1", handler=broken)
    c.ensure_groups()
    add_span(r, spans)
    with pytest.raises(RuntimeError):
        c.poll(block_ms=10)
    assert r.xpending(SPANS_STREAM, GROUP)["pending"] == 1   # not lost

    # "Restart" with a working handler and the same name: it finishes the job.
    got = []
    Consumer(r, "p1", handler=got.extend).recover_own_pending()
    assert len(got) == 1
    assert r.xpending(SPANS_STREAM, GROUP)["pending"] == 0


def test_stale_messages_of_a_dead_reader_are_reclaimed(r, spans):
    Consumer(r, "dead", handler=lambda batch: None).ensure_groups()
    add_span(r, spans)
    r.xreadgroup(GROUP, "dead", {SPANS_STREAM: ">"})        # read, never ACKed
    got = []
    c = Consumer(r, "alive", handler=got.extend, claim_idle_ms=0)
    assert c.reclaim_stale() == 1 and len(got) == 1
    assert r.xpending(SPANS_STREAM, GROUP)["pending"] == 0


def test_poison_message_goes_to_dead_letter_stream(r):
    c = Consumer(r, "p1", handler=lambda batch: None)
    c.ensure_groups()
    r.xadd(SPANS_STREAM, {"data": json.dumps({"not": "a span"})})
    c.poll(block_ms=10)
    assert r.xlen(DEAD_STREAM) == 1
    assert r.xpending(SPANS_STREAM, GROUP)["pending"] == 0   # not stuck forever


def test_one_rejected_record_does_not_block_the_good_ones(r, spans):
    saved = []

    def store(batch):
        if any(m.rec.operation == "bad" for m in batch):
            raise RejectedBatch("the database refuses this")
        saved.extend(m.rec.operation for m in batch)

    c = Consumer(r, "p1", handler=store)
    c.ensure_groups()
    for name in ("good1", "bad", "good2"):
        RedisSpanExporter(client=r).export([s for s in make_span(spans, name) if s.name == name][-1:])
    c.poll(block_ms=10)
    assert saved == ["good1", "good2"]
    assert r.xlen(DEAD_STREAM) == 1
    assert r.xpending(SPANS_STREAM, GROUP)["pending"] == 0
