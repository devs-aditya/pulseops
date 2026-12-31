"""Day 5: batches land in PostgreSQL exactly once, however often they arrive.

These need a real PostgreSQL (start it with `docker compose up -d postgres`),
because the rules being tested live inside the database. They use their own
database, pulseops_test, and never touch your real data. With no PostgreSQL
running they are skipped.
"""
import os
from datetime import datetime, timedelta, timezone

import fakeredis
import psycopg
import pytest

from common.contracts import Log, Span
from common.streams import DEAD_STREAM, LOGS_STREAM, SPANS_STREAM
from processor.consumer import GROUP, Consumer, Message, RejectedBatch
from processor.store import DEFAULT_URL, Store

ADMIN_URL = os.getenv("TEST_POSTGRES_URL", DEFAULT_URL)
TEST_DB = "pulseops_test"


@pytest.fixture(scope="session")
def test_db_url():
    try:
        admin = psycopg.connect(ADMIN_URL, autocommit=True, connect_timeout=2)
    except psycopg.OperationalError:
        pytest.skip("PostgreSQL is not running: docker compose up -d postgres")
    with admin:
        admin.execute(f"DROP DATABASE IF EXISTS {TEST_DB}")
        admin.execute(f"CREATE DATABASE {TEST_DB}")
    return psycopg.conninfo.make_conninfo(ADMIN_URL, dbname=TEST_DB)


@pytest.fixture
def store(test_db_url):
    s = Store(test_db_url, retention_hours=24)
    s.migrate()
    with s.conn().transaction():
        s.conn().execute("TRUNCATE spans, logs")
    yield s
    s.close()


def span(n: int, age_h: float = 0, **over) -> Message:
    return Message(SPANS_STREAM, f"{n}-0", Span(**{
        "trace_id": f"{n // 4:032x}", "span_id": f"{n:016x}", "service": "payment",
        "operation": "POST /charge", "kind": "server", "duration_ms": 40.0,
        "start_ts": datetime.now(timezone.utc) - timedelta(hours=age_h),
        "attributes": {"payment.amount_cents": 4999}, **over}))


def log(n: int) -> Message:
    return Message(LOGS_STREAM, f"{n}-0", Log(ts=datetime.now(timezone.utc), service="payment",
                                            severity="INFO", message="payment authorized"))


def count(store, table):
    with store.conn().transaction():
        return store.conn().execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_migrations_run_once(store):
    assert store.migrate() == []          # the fixture already ran them


def test_saving_the_same_batch_twice_changes_nothing(store):
    batch = [span(1), span(2), log(1)]
    first, second = store.save_batch(batch), store.save_batch(batch)
    assert (first["spans"], first["logs"], first["duplicates"]) == (2, 1, 0)
    assert (second["spans"], second["logs"], second["duplicates"]) == (0, 0, 3)
    assert (count(store, "spans"), count(store, "logs")) == (2, 1)


def test_a_span_comes_back_the_way_it_went_in(store):
    m = span(7, http_status=200, scenario_id="demo")
    store.save_batch([m])
    with store.conn().transaction():
        cur = store.conn().cursor(row_factory=psycopg.rows.dict_row)
        assert Span(**cur.execute("SELECT * FROM spans").fetchone()) == m.rec


def test_a_batch_is_all_or_nothing(store):
    # PostgreSQL text cannot hold a NUL character, so the second row is refused.
    with pytest.raises(RejectedBatch):
        store.save_batch([span(1), span(2, operation="bad\x00name")])
    assert count(store, "spans") == 0     # the good first row was rolled back too


def test_bad_record_is_parked_and_good_ones_are_saved(store):
    r = fakeredis.FakeRedis(decode_responses=True)
    c = Consumer(r, "p1", handler=store.save_batch)
    c.ensure_groups()
    for m in (span(1), span(2, operation="bad\x00name"), span(3)):
        r.xadd(SPANS_STREAM, {"data": m.rec.model_dump_json()})
    c.poll(block_ms=10)
    assert count(store, "spans") == 2
    assert r.xlen(DEAD_STREAM) == 1
    assert r.xpending(SPANS_STREAM, GROUP)["pending"] == 0


def test_replaying_the_whole_stream_adds_no_rows(store):
    r = fakeredis.FakeRedis(decode_responses=True)
    c = Consumer(r, "p1", handler=store.save_batch)
    c.ensure_groups()
    for n in range(20):
        r.xadd(SPANS_STREAM, {"data": span(n).rec.model_dump_json()})
        r.xadd(LOGS_STREAM, {"data": log(n).rec.model_dump_json()})
    c.poll(block_ms=10)
    before = count(store, "spans"), count(store, "logs")
    for stream in (SPANS_STREAM, LOGS_STREAM):
        r.xgroup_setid(stream, GROUP, id="0")       # move the bookmark back to the start
    assert c.poll(block_ms=10) == 40                 # everything is read again...
    assert (count(store, "spans"), count(store, "logs")) == before == (20, 20)


def test_retention_deletes_old_rows_and_replay_does_not_bring_them_back(store):
    old, fresh = span(1, age_h=23.9), span(2)
    store.save_batch([old, fresh])
    store.retention = timedelta(hours=1)             # pretend time has passed
    assert store.delete_expired() == (1, 0)
    assert store.save_batch([old, fresh])["expired"] == 1
    assert count(store, "spans") == 1


def test_connection_is_reopened_after_the_database_goes_away(store):
    store.save_batch([span(1)])
    store.conn().close()                             # what a Postgres restart looks like
    assert store.save_batch([span(2)])["spans"] == 1
