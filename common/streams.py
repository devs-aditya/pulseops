"""Redis Streams: the mailbox between the services and the processor.

A Redis *Stream* is an append-only list of messages. Each message gets an ID
made of the time it arrived plus a counter, e.g. "1765470000123-0", so the
stream is always in arrival order. Producers add messages with XADD; readers
take them out with XREADGROUP and tick them off with XACK.

Everything that talks to Redis gets its connection and stream names from here,
so the names are written down in exactly one place.
"""
import os

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

SPANS_STREAM = "pulse:spans"
LOGS_STREAM = "pulse:logs"
DEAD_STREAM = "pulse:dead"      # messages the processor could not understand

# Keep roughly the newest 100,000 messages per stream. The "~" makes Redis trim
# in cheap whole chunks instead of to the exact number.
STREAM_MAXLEN = int(os.getenv("STREAM_MAXLEN", "100000"))


def redis_url() -> str | None:
    """REDIS_URL, e.g. redis://redis:6379/0. None means "don't use Redis"."""
    return os.getenv("REDIS_URL") or None


def connect(url: str, timeout_s: float = 0.5) -> redis.Redis:
    """A Redis client that fails FAST instead of waiting and retrying.

    For telemetry, losing a few records while Redis is down is fine; making a
    customer wait is not. So: short timeouts and no automatic retries.
    """
    return redis.Redis.from_url(
        url,
        socket_connect_timeout=timeout_s,
        socket_timeout=timeout_s,
        retry=Retry(NoBackoff(), 0),
        decode_responses=True,     # give us str, not bytes
    )
