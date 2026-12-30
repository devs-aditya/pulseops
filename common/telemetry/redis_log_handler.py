"""A logging handler that posts every log line into the Redis stream pulse:logs.

The rule for telemetry: it must NEVER make a request wait. Talking to Redis
takes a network round trip, so emit() doesn't do it. Instead:

    request thread                     background thread ("redis-log-shipper")
    ──────────────                     ───────────────────────────────────────
    logger.info(...)                   every 0.5 s, or when 200 lines are waiting:
      -> emit(): format the line          take them all off the queue
      -> drop it on a queue, return       send them to Redis in one pipeline
         (instant)                        if Redis is down: count them as dropped

If the queue is full (Redis down for a long time), emit() throws the line
away and counts it, instead of waiting. A full queue means a bounded amount
of memory, so a Redis outage can never crash the service either.
"""
import json
import logging
import queue
import sys
import threading
import time

import redis

from common.streams import LOGS_STREAM, STREAM_MAXLEN, connect


class RedisLogHandler(logging.Handler):
    def __init__(self, url: str | None = None, client: redis.Redis | None = None,
                 stream: str = LOGS_STREAM, max_queue: int = 10_000,
                 batch_size: int = 200, flush_interval_s: float = 0.5):
        super().__init__()
        self.r = client or connect(url)
        self.stream = stream
        self.batch_size = batch_size
        self.flush_interval_s = flush_interval_s
        self.q: queue.Queue[str] = queue.Queue(maxsize=max_queue)
        self.sent = 0
        self.dropped = 0
        self._last_warning = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="redis-log-shipper", daemon=True)
        self._thread.start()

    # --- request thread: must be instant ------------------------------------
    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.q.put_nowait(self.format(record))
        except queue.Full:
            self.dropped += 1
        except Exception:
            self.handleError(record)

    # --- background thread ---------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            self.ship_once(wait_s=self.flush_interval_s)
        self.ship_once(wait_s=0)   # last flush on shutdown

    def ship_once(self, wait_s: float = 0) -> int:
        """Send whatever is queued (up to batch_size lines). Returns lines sent."""
        batch = []
        try:
            batch.append(self.q.get(timeout=wait_s) if wait_s else self.q.get_nowait())
            while len(batch) < self.batch_size:
                batch.append(self.q.get_nowait())
        except queue.Empty:
            pass
        if not batch:
            return 0
        pipe = self.r.pipeline(transaction=False)
        for line in batch:
            pipe.xadd(self.stream, {"data": line}, maxlen=STREAM_MAXLEN, approximate=True)
        try:
            pipe.execute()
        except redis.RedisError as exc:
            self.dropped += len(batch)
            self._warn(f"redis unavailable, dropped {len(batch)} log lines "
                       f"(total dropped {self.dropped}): {exc.__class__.__name__}")
            return 0
        self.sent += len(batch)
        return len(batch)

    def _warn(self, msg: str) -> None:
        now = time.monotonic()
        if now - self._last_warning > 10:
            self._last_warning = now
            print(json.dumps({"event": "telemetry_dropped", "what": "logs", "message": msg}),
                  file=sys.stderr, flush=True)

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)
        super().close()
