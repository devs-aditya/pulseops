"""The store: the only file that talks to PostgreSQL.

Three jobs:
- migrate():        create or update the tables, once each
- save_batch():     write a batch of spans and logs, all or nothing
- delete_expired(): throw away raw spans and logs older than 24 hours

Two words you need:

- Transaction: a group of writes that succeeds or fails as ONE. Until the
  COMMIT at the end, nobody else can see any of it, and a crash undoes it all.
- Idempotent: doing it twice has the same result as doing it once. Our INSERT
  says ON CONFLICT DO NOTHING: "if this key is already in the table, skip it".
"""
import os
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from common.contracts import Span
from processor.consumer import Message, RejectedBatch

MIGRATIONS = Path(__file__).resolve().parent.parent / "db" / "migrations"
DEFAULT_URL = "postgresql://pulseops:pulseops@localhost:5433/pulseops"

# %(name)s is a placeholder. The value travels separately from the SQL text,
# so a strange value can never be run as SQL (that attack is "SQL injection").
INSERT_SPAN = """
    INSERT INTO spans (span_id, trace_id, parent_span_id, service, operation, kind,
                       start_ts, duration_ms, status, http_status, scenario_id, attributes)
    VALUES (%(span_id)s, %(trace_id)s, %(parent_span_id)s, %(service)s, %(operation)s, %(kind)s,
            %(start_ts)s, %(duration_ms)s, %(status)s, %(http_status)s, %(scenario_id)s, %(attributes)s)
    ON CONFLICT (span_id) DO NOTHING
"""
INSERT_LOG = """
    INSERT INTO logs (stream_id, ts, service, severity, message, trace_id, span_id, scenario_id)
    VALUES (%(stream_id)s, %(ts)s, %(service)s, %(severity)s, %(message)s,
            %(trace_id)s, %(span_id)s, %(scenario_id)s)
    ON CONFLICT (stream_id) DO NOTHING
"""


class Store:
    def __init__(self, url: str | None = None, retention_hours: float | None = None):
        self.url = url or os.getenv("DATABASE_URL") or DEFAULT_URL
        hours = retention_hours or float(os.getenv("RETENTION_HOURS", "24"))
        self.retention = timedelta(hours=hours)
        self._conn: psycopg.Connection | None = None

    def conn(self) -> psycopg.Connection:
        """The open connection, or a new one if the last one broke."""
        if self._conn is None or self._conn.closed:
            self._conn = psycopg.connect(self.url, connect_timeout=3)
        return self._conn

    # --- tables ---------------------------------------------------------------
    def migrate(self) -> list[str]:
        """Run every .sql file in db/migrations that hasn't run here yet, in order.

        The schema_migrations table remembers which ones are done. The lock
        stops two processors that start together from both creating the tables.
        """
        done_now = []
        with self.conn().transaction():
            c = self.conn()
            c.execute("SELECT pg_advisory_xact_lock(5005)")
            c.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                      "name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
            done = {name for (name,) in c.execute("SELECT name FROM schema_migrations")}
            for f in sorted(MIGRATIONS.glob("*.sql")):
                if f.name not in done:
                    c.execute(f.read_text())
                    c.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (f.name,))
                    done_now.append(f.name)
        return done_now

    # --- writing --------------------------------------------------------------
    def save_batch(self, batch: list[Message]) -> Counter:
        """Save a whole batch in ONE transaction. Returns what happened to it.

        When this returns, the COMMIT has happened: the rows are safely on
        disk. Only then may the consumer ACK the messages in Redis.
        """
        oldest = datetime.now(timezone.utc) - self.retention
        spans, logs, expired = [], [], 0
        for m in batch:
            row = m.rec.model_dump()
            if (row["start_ts"] if isinstance(m.rec, Span) else row["ts"]) < oldest:
                expired += 1     # a replay must not bring back what retention deleted
            elif isinstance(m.rec, Span):
                spans.append(row | {"attributes": Jsonb(row["attributes"])})
            else:
                logs.append(row | {"stream_id": m.id})

        new_spans = new_logs = 0
        try:
            with self.conn().transaction(), self.conn().cursor() as cur:   # BEGIN ... COMMIT
                if spans:
                    cur.executemany(INSERT_SPAN, spans)
                    new_spans = cur.rowcount       # rows really added, duplicates not counted
                if logs:
                    cur.executemany(INSERT_LOG, logs)
                    new_logs = cur.rowcount
        except (psycopg.DataError, psycopg.IntegrityError) as exc:
            # The database is fine but refuses this data. Retrying won't help.
            raise RejectedBatch(str(exc)) from exc
        return Counter(spans=new_spans, logs=new_logs, expired=expired,
                       duplicates=len(spans) + len(logs) - new_spans - new_logs)

    # --- retention --------------------------------------------------------------
    def delete_expired(self) -> tuple[int, int]:
        """Delete raw spans and logs past the retention time. Incidents are kept."""
        oldest = datetime.now(timezone.utc) - self.retention
        with self.conn().transaction():
            spans = self.conn().execute("DELETE FROM spans WHERE start_ts < %s", (oldest,)).rowcount
            logs = self.conn().execute("DELETE FROM logs WHERE ts < %s", (oldest,)).rowcount
        return spans, logs

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
