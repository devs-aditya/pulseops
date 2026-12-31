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

The order is: read a batch -> save it (COMMIT) -> ACK it. If we crash after the
commit but before the ACK, the messages stay pending and are handled AGAIN
after the restart. That is called *at-least-once* delivery: nothing is lost,
but a message can be seen twice. The database makes the second time harmless:
span_id is the primary key, so saving the same span again changes nothing.
"""
import json
import os
from collections import Counter
from typing import Callable, NamedTuple

import redis
from pydantic import ValidationError

from common.contracts import Log, Span
from common.streams import DEAD_STREAM, LOGS_STREAM, SPANS_STREAM, STREAM_MAXLEN

GROUP = "processor"
CONTRACTS = {SPANS_STREAM: Span, LOGS_STREAM: Log}


class Message(NamedTuple):
    stream: str
    id: str              # the ID Redis gave it, e.g. "1765470000123-0"
    rec: Span | Log


class RejectedBatch(Exception):
    """The handler can never accept this data, however often we retry."""


# Gets a whole batch. Returning normally means "safely stored, you may ACK".
Handler = Callable[[list[Message]], object]


class Consumer:
    def __init__(self, r: redis.Redis, name: str, handler: Handler,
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
            batch = [(s, mid, f) for s, msgs in resp for mid, f in msgs]
            if not batch:
                return done
            # No fields = Redis trimmed the message away while it was pending.
            # There is nothing left to save, so just take it off the list.
            for stream, mid, f in batch:
                if not f:
                    self.r.xack(stream, GROUP, mid)
                    self.stats["trimmed"] += 1
            done += self._handle_all([m for m in batch if m[2]])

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
    def _handle_all(self, raw) -> int:
        batch = [m for m in (self._parse(*item) for item in raw) if m]
        if batch:
            self._store_and_ack(batch)
        return len(raw)

    def _store_and_ack(self, batch: list[Message]) -> None:
        # If the handler raises (database down), we never reach the ACK below:
        # the messages stay pending and are retried later.
        try:
            self.handler(batch)
        except RejectedBatch as exc:
            # One bad record spoils a whole transaction. Go one by one, so the
            # good ones are saved and only the bad one is parked.
            if len(batch) == 1:
                m = batch[0]
                self._park(m.stream, m.id, {"data": m.rec.model_dump_json()}, exc)
            else:
                for m in batch:
                    self._store_and_ack([m])
            return

        self.stats["handled"] += len(batch)
        if self.crash_after is not None and self.stats["handled"] >= self.crash_after:
            print(f"CRASH (on purpose): {self.stats['handled']} message(s) saved, "
                  f"the last {len(batch)} not ACKed", flush=True)
            os._exit(1)      # die instantly, at the worst moment: saved but not ticked off
        for stream in self.streams:
            ids = [m.id for m in batch if m.stream == stream]
            if ids:
                self.r.xack(stream, GROUP, *ids)

    def _parse(self, stream: str, msg_id: str, fields: dict) -> Message | None:
        try:
            return Message(stream, msg_id, CONTRACTS[stream].model_validate(json.loads(fields["data"])))
        except (KeyError, ValueError, ValidationError) as exc:
            self._park(stream, msg_id, fields, exc)
            return None

    def _park(self, stream: str, msg_id: str, fields: dict, exc: Exception) -> None:
        """A "poison" message: it will never work, however often we retry.

        Put it in the dead-letter stream for a human, then ACK it so it
        doesn't block the line forever.
        """
        self.r.xadd(DEAD_STREAM, {"stream": stream, "id": msg_id,
                                  "error": str(exc)[:500], "fields": json.dumps(fields)},
                    maxlen=STREAM_MAXLEN, approximate=True)
        self.r.xack(stream, GROUP, msg_id)
        self.stats["dead"] += 1
