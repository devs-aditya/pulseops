"""The processor's reading loop: take messages out of the mailbox, tick them off.

Words you need (all Redis Stream commands):

- Consumer group ("processor"): a named team of readers that share one
  stream. Redis remembers, per group, which messages were already handed out,
  so each message goes to exactly one member of the team.
- XREADGROUP: "give me messages nobody in my group has seen yet" (id ">").
- XACK: "I'm done with this message." Until a message is ACKed it sits in the
  group's *pending entries list* (PEL), the list of messages handed out but
  not yet confirmed.
- XAUTOCLAIM: "hand me messages that have been pending too long on another
  reader" (that reader probably crashed).

The order is: read -> handle -> ACK. If we crash after handling but before the
ACK, the message stays pending and is handled AGAIN after the restart. That is
called *at-least-once* delivery: nothing is lost, but a message can be seen
twice. Day 5 makes the second time harmless (idempotent writes: the span_id is
the primary key, so a duplicate insert changes nothing).
"""
import json
import os
from collections import Counter
from typing import Callable

import redis
from pydantic import ValidationError

from common.contracts import Log, Span
from common.streams import DEAD_STREAM, LOGS_STREAM, SPANS_STREAM, STREAM_MAXLEN

GROUP = "processor"
CONTRACTS = {SPANS_STREAM: Span, LOGS_STREAM: Log}

Handler = Callable[[str, Span | Log], None]


def print_record(stream: str, rec: Span | Log) -> None:
    """Day 4's 'work': print one short line. Day 5 replaces this with a database write."""
    if isinstance(rec, Span):
        print(f"span  {rec.service:<9} {rec.operation:<22} {rec.duration_ms:>8.1f} ms  "
              f"{rec.status:<5} trace={rec.trace_id[:8]}", flush=True)
    else:
        print(f"log   {rec.service:<9} {rec.severity:<7} {rec.message:<22} "
              f"trace={(rec.trace_id or '-')[:8]}", flush=True)


class Consumer:
    def __init__(self, r: redis.Redis, name: str, handler: Handler = print_record,
                 streams: tuple[str, ...] = (SPANS_STREAM, LOGS_STREAM),
                 claim_idle_ms: int = 30_000, crash_after: int | None = None):
        self.r = r
        self.name = name                    # this reader's name inside the group
        self.handler = handler
        self.streams = streams
        self.claim_idle_ms = claim_idle_ms
        self.crash_after = crash_after      # for the crash demo only
        self.stats = Counter()

    # --- setup ---------------------------------------------------------------
    def ensure_groups(self) -> None:
        """Create the consumer group on each stream if it isn't there yet.

        id="0": a brand-new group starts from the oldest message still in the
        stream, so nothing written before the processor first started is lost.
        mkstream=True: create the stream too if no service has written yet.
        """
        for stream in self.streams:
            try:
                self.r.xgroup_create(stream, GROUP, id="0", mkstream=True)
            except redis.ResponseError as exc:
                if "BUSYGROUP" not in str(exc):   # BUSYGROUP = already exists, fine
                    raise

    # --- the three ways to get messages --------------------------------------
    def recover_own_pending(self) -> int:
        """On start: finish what *this* reader was handed before it crashed.

        Reading with id "0" instead of ">" means "my own pending messages".
        """
        done = 0
        while True:
            resp = self.r.xreadgroup(GROUP, self.name, {s: "0" for s in self.streams}, count=100)
            batch = [(s, mid, f) for s, msgs in resp for mid, f in msgs if f]
            if not batch:
                return done
            done += self._handle_all(batch)

    def reclaim_stale(self) -> int:
        """Take over messages that sat pending on *another* reader too long."""
        done = 0
        for stream in self.streams:
            start = "0-0"
            while True:
                start, msgs, _deleted = self.r.xautoclaim(
                    stream, GROUP, self.name, min_idle_time=self.claim_idle_ms,
                    start_id=start, count=100)
                done += self._handle_all([(stream, mid, f) for mid, f in msgs if f])
                if start == "0-0":
                    break
        self.stats["reclaimed"] += done
        return done

    def poll(self, block_ms: int = 2000, count: int = 100) -> int:
        """Wait up to block_ms for NEW messages, handle them, ACK them."""
        resp = self.r.xreadgroup(GROUP, self.name, {s: ">" for s in self.streams},
                                 count=count, block=block_ms)
        return self._handle_all([(s, mid, f) for s, msgs in (resp or []) for mid, f in msgs])

    # --- handling one batch ---------------------------------------------------
    def _handle_all(self, batch) -> int:
        for i, (stream, msg_id, fields) in enumerate(batch):
            if self.crash_after is not None and self.stats["handled"] >= self.crash_after:
                print(f"CRASH (on purpose) after {self.crash_after} messages, "
                      f"{len(batch) - i} message(s) read but never ACKed", flush=True)
                os._exit(1)      # die instantly: no cleanup, no ACK
            self._handle_one(stream, msg_id, fields)
        return len(batch)

    def _handle_one(self, stream: str, msg_id: str, fields: dict) -> None:
        try:
            rec = CONTRACTS[stream].model_validate(json.loads(fields["data"]))
        except (KeyError, ValueError, ValidationError) as exc:
            # A "poison" message: it will never parse, however often we retry.
            # Park it in the dead-letter stream for a human, then ACK it so it
            # doesn't block the line forever.
            self.r.xadd(DEAD_STREAM, {"stream": stream, "id": msg_id,
                                      "error": str(exc)[:500], "fields": json.dumps(fields)},
                        maxlen=STREAM_MAXLEN, approximate=True)
            self.r.xack(stream, GROUP, msg_id)
            self.stats["dead"] += 1
            return
        # If the handler raises (Day 5: database down), we do NOT ack: the
        # message stays pending and is retried later.
        self.handler(stream, rec)
        self.r.xack(stream, GROUP, msg_id)
        self.stats["handled"] += 1
