"""PulseOps load generator: a robot customer that places orders and times them.

    python tools/loadgen/loadgen.py --rps 10 --duration 60 --scenario baseline

Every 5 seconds it prints a progress line, and at the end a summary with
p50 / p95 / p99 latency and the error count by status code.

Open loop: orders are sent on a fixed schedule (10 per second means one every
0.1 s) whether or not earlier orders have finished. Real customers don't wait
for each other, so if Payment slows down, orders pile up exactly like they
would in a real shop. A "wait for the reply, then send the next" loop would
quietly send fewer orders when things get slow, and hide the problem.
"""
import argparse
import asyncio
import math
import time
import uuid
from collections import Counter

import httpx

REPORT_EVERY_S = 5


def percentile(values: list[float], p: float) -> float:
    """Nearest-rank percentile: the value that p% of the samples are at or below."""
    if not values:
        return float("nan")
    ordered = sorted(values)
    rank = math.ceil(p / 100 * len(ordered))
    return ordered[max(rank, 1) - 1]


class Results:
    def __init__(self):
        self.latencies_ms: list[float] = []   # successful orders only
        self.statuses: Counter = Counter()   # 200, 504, 502, "timeout", ...

    def add(self, status, ms: float):
        self.statuses[status] += 1
        if status == 200:
            self.latencies_ms.append(ms)

    @property
    def total(self) -> int:
        return sum(self.statuses.values())

    @property
    def errors(self) -> int:
        return self.total - self.statuses[200]


async def one_order(client: httpx.AsyncClient, scenario: str, live: dict, overall: Results):
    body = {"cart_id": f"cart_{uuid.uuid4().hex[:6]}", "amount_cents": 4999}
    start = time.perf_counter()
    try:
        r = await client.post("/checkout", json=body, headers={"x-scenario-id": scenario})
        status = r.status_code
    except httpx.TimeoutException:
        status = "timeout"        # we gave up waiting (Checkout itself hung)
    except httpx.HTTPError:
        status = "conn_error"     # Checkout unreachable
    elapsed_ms = (time.perf_counter() - start) * 1000
    live["window"].add(status, elapsed_ms)   # counted in the window it *finished* in
    overall.add(status, elapsed_ms)


def ms(value: float, width: int = 0) -> str:
    """Format a latency; 'n/a' when nothing succeeded (so there is nothing to time)."""
    text = "n/a" if math.isnan(value) else f"{value:.0f}ms"
    return text.rjust(width)


def line(label: str, res: Results) -> str:
    lat = res.latencies_ms
    return (f"{label:>8}  sent={res.total:<5} ok={res.statuses[200]:<5} errors={res.errors:<4} "
            f"p50={ms(percentile(lat, 50), 7)}  p95={ms(percentile(lat, 95), 7)}")


async def run(url: str, rps: float, duration: float, scenario: str) -> Results:
    overall = Results()
    live = {"window": Results()}   # the current 5-second window, swapped on each report
    interval = 1 / rps
    limits = httpx.Limits(max_connections=1000)
    async with httpx.AsyncClient(base_url=url, timeout=10.0, limits=limits) as client:
        tasks = []
        t0 = time.perf_counter()
        next_report = REPORT_EVERY_S
        i = 0
        while (elapsed := time.perf_counter() - t0) < duration:
            # Send order number i at exactly t0 + i * interval (the schedule).
            tasks.append(asyncio.create_task(one_order(client, scenario, live, overall)))
            i += 1
            if elapsed >= next_report:
                print(line(f"t={next_report}s", live["window"]), flush=True)
                live["window"] = Results()
                next_report += REPORT_EVERY_S
            await asyncio.sleep(max(0.0, t0 + i * interval - time.perf_counter()))
        await asyncio.gather(*tasks)
    return overall


def main():
    ap = argparse.ArgumentParser(description="Send orders to Checkout and time them.")
    ap.add_argument("--url", default="http://localhost:8000")
    ap.add_argument("--rps", type=float, default=10, help="orders per second")
    ap.add_argument("--duration", type=float, default=60, help="seconds to run")
    ap.add_argument("--scenario", default="baseline", help="label sent as X-Scenario-Id")
    a = ap.parse_args()

    print(f"scenario={a.scenario}  {a.rps:g} orders/s for {a.duration:g}s -> {a.url}")
    res = asyncio.run(run(a.url, a.rps, a.duration, a.scenario))
    lat = res.latencies_ms
    print("\n=== summary ===")
    print(f"sent      {res.total}")
    print(f"ok        {res.statuses[200]}")
    print(f"errors    {res.errors}  {dict((k, v) for k, v in res.statuses.items() if k != 200)}")
    print(f"p50       {ms(percentile(lat, 50))}")
    print(f"p95       {ms(percentile(lat, 95))}")
    print(f"p99       {ms(percentile(lat, 99))}")


if __name__ == "__main__":
    main()
