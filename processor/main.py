"""Start the processor:  python -m processor.main

A separate program from Checkout and Payment, running in its own container.
If it crashes or is stopped, the services don't notice: messages simply wait
in Redis until it comes back.
"""
import argparse
import os
import signal
import socket
import time

from common.streams import connect, redis_url
from processor.consumer import Consumer

RECLAIM_EVERY_S = 30


def main() -> None:
    p = argparse.ArgumentParser(description="Read spans and logs from Redis Streams.")
    p.add_argument("--name", default=os.getenv("CONSUMER_NAME", socket.gethostname()),
                   help="this reader's name in the consumer group (keep it the same across restarts)")
    p.add_argument("--crash-after", type=int, default=None,
                   help="demo: die on purpose after handling N messages, before ACKing the rest")
    args = p.parse_args()

    url = redis_url() or "redis://localhost:6379/0"
    # Blocking reads wait up to 2 s on the server, so give the socket longer.
    r = connect(url, timeout_s=5)
    c = Consumer(r, args.name, crash_after=args.crash_after)

    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, stop)    # `docker compose stop` sends SIGTERM
    signal.signal(signal.SIGINT, stop)     # Ctrl+C

    while True:   # Redis may still be starting: try until it answers
        try:
            c.ensure_groups()
            break
        except Exception as exc:
            print(f"waiting for redis at {url}: {exc.__class__.__name__}", flush=True)
            time.sleep(1)

    print(f"processor '{args.name}' started", flush=True)
    n = c.recover_own_pending()
    print(f"recovered {n} message(s) left pending by my previous run", flush=True)
    last_reclaim = 0.0

    while not stopping:
        try:
            if time.monotonic() - last_reclaim > RECLAIM_EVERY_S:
                last_reclaim = time.monotonic()
                if (n := c.reclaim_stale()):
                    print(f"reclaimed {n} message(s) from a dead reader", flush=True)
            c.poll(block_ms=2000)
        except Exception as exc:   # Redis blip: wait a moment and carry on
            print(f"redis error: {exc.__class__.__name__}: {exc}", flush=True)
            time.sleep(1)

    print(f"processor stopping cleanly: {dict(c.stats)}", flush=True)


if __name__ == "__main__":
    main()
