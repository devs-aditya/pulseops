"""Start the processor:  python -m processor.main

A separate program from Checkout and Payment, running in its own container.
It moves spans and logs from Redis (the mailbox) into PostgreSQL (the filing
cabinet). If it crashes or is stopped, the services don't notice: messages
simply wait in Redis until it comes back.
"""
import argparse
import os
import signal
import socket
import time

from common.streams import connect, redis_url
from processor.consumer import Consumer
from processor.store import Store

RECLAIM_EVERY_S = 30
CLEANUP_EVERY_S = 3600


def main() -> None:
    p = argparse.ArgumentParser(description="Read spans and logs from Redis Streams.")
    p.add_argument("--name", default=os.getenv("CONSUMER_NAME", socket.gethostname()),
                   help="this reader's name in the consumer group (keep it the same across restarts)")
    p.add_argument("--crash-after", type=int, default=None,
                   help="demo: die on purpose once N messages are saved, before ACKing the last batch")
    args = p.parse_args()

    url = redis_url() or "redis://localhost:6379/0"
    # Blocking reads wait up to 2 s on the server, so give the socket longer.
    r = connect(url, timeout_s=5)
    store = Store()

    def save(batch) -> None:
        n = store.save_batch(batch)
        print(f"saved {n['spans']} new spans, {n['logs']} new logs "
              f"({n['duplicates']} already there, {n['expired']} too old)", flush=True)

    c = Consumer(r, args.name, handler=save, crash_after=args.crash_after)

    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, stop)    # `docker compose stop` sends SIGTERM
    signal.signal(signal.SIGINT, stop)     # Ctrl+C

    while not stopping:   # Redis or Postgres may still be starting: try until both answer
        try:
            for name in store.migrate():
                print(f"applied migration {name}", flush=True)
            c.ensure_groups()
            break
        except Exception as exc:
            print(f"waiting for redis and postgres: {exc.__class__.__name__}: {exc}", flush=True)
            time.sleep(1)

    print(f"processor '{args.name}' started", flush=True)
    unfinished = True       # at the start, and after any error: finish pending messages first
    last_reclaim = last_cleanup = float("-inf")

    while not stopping:
        try:
            if unfinished:
                n = c.recover_own_pending()
                print(f"recovered {n} message(s) that were read but never ACKed", flush=True)
                unfinished = False
            if time.monotonic() - last_reclaim > RECLAIM_EVERY_S:
                last_reclaim = time.monotonic()
                if (n := c.reclaim_stale()):
                    print(f"reclaimed {n} message(s) from a dead reader", flush=True)
            if time.monotonic() - last_cleanup > CLEANUP_EVERY_S:
                last_cleanup = time.monotonic()
                spans, logs = store.delete_expired()
                print(f"cleanup: deleted {spans} old spans, {logs} old logs", flush=True)
            c.poll(block_ms=2000)
        except Exception as exc:   # Redis or Postgres is away: wait, then pick up where we left off
            unfinished = True
            print(f"will retry: {exc.__class__.__name__}: {exc}", flush=True)
            time.sleep(1)

    store.close()
    print(f"processor stopping cleanly: {dict(c.stats)}", flush=True)


if __name__ == "__main__":
    main()
