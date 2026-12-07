# Day 1 lesson: two services you can see inside

Goal for today: one checkout request goes Checkout → Payment, and you can
**prove** every hop from the logs alone. Everything later (metrics, incidents,
dashboard, AWS) is built on this.

Suggested 4-hour split: read sections 1–5 (≈75 min), type/run the code and
break it on purpose (≈135 min), do the checkpoint and interview questions (≈30 min).

---

## 1. HTTP and a web API in 5 minutes

A client sends a **request** (method + path + headers + body) and gets a
**response** (status code + headers + body).

| Status | Meaning | Where you'll see it today |
| --- | --- | --- |
| 200 | OK | a normal checkout |
| 422 | your input is invalid | `amount_cents: 0` |
| 403 | you're not allowed | fault knob without the admin token |
| 502 | Bad Gateway: *my* downstream failed | Payment is down |
| 504 | Gateway Timeout: *my* downstream was too slow | Payment slower than 2 s |

502/504 matter for PulseOps: they are the *upstream symptom* of a *downstream
cause*. That gap is exactly what the incident view will explain.

## 2. FastAPI basics

FastAPI turns Python functions into HTTP endpoints.

```python
@app.post("/charge", response_model=ChargeResponse)
async def charge(req: ChargeRequest): ...
```

- **Decorator** `@app.post("/charge")`: "call this function for POST /charge".
- **Pydantic models** (`ChargeRequest`): describe the JSON body. FastAPI
  validates it for you. `Field(gt=0)` is why amount 0 returns 422 without you
  writing any `if`.
- **`async def` + `await`**: while one request waits (on Payment, or on
  `asyncio.sleep`), the same process serves other requests. That's
  concurrency on one thread via an event loop. Use `time.sleep` here instead
  and one slow request would freeze the whole service. *Try it!*
- **Uvicorn** is the server that actually listens on the port and hands
  requests to FastAPI (ASGI = the interface between them).
- **Middleware** wraps every request. Ours (`TraceMiddleware`) does tracing
  and timing in one place so endpoints stay clean.
- **Lifespan**: code that runs at startup/shutdown. Checkout creates **one**
  shared `httpx.AsyncClient` there so TCP connections to Payment are reused
  (connection pooling) instead of opened per request.
- Free docs: open `/docs` on either service.

Files: `services/payment/main.py`, `services/checkout/main.py`.

## 3. One service calling another

Checkout calls `POST {PAYMENT_URL}/charge` with httpx. Three decisions:

1. **Timeout (2 s).** Without one, if Payment hangs, Checkout's requests pile
   up waiting forever, using memory and connections, until Checkout dies too.
   That's *failure propagation*. A timeout turns "hang" into a fast, clear 504.
2. **Map errors to meaningful statuses.** Timeout → 504, other failure → 502.
   An on-call engineer instantly knows "it's not us, it's downstream".
3. **Config via environment variables** (`PAYMENT_URL`). Same code runs on your
   laptop (`localhost:8001`), in Compose (`payment:8001`) and later on EC2.

## 4. Structured JSON logs

Plain text: `Payment ok for ord_1 in 812ms`. Readable for humans, painful for
machines. JSON:

```json
{"timestamp":"2026-12-06T16:24:13.239+00:00","service":"payment","severity":"INFO",
 "message":"request completed","trace_id":"d198…","span_id":"2e4f…",
 "parent_span_id":"cc75…","route":"/charge","status_code":200,"duration_ms":846.54}
```

Now a program can filter `service=payment AND duration_ms>500`. That's how
PulseOps will compute latency per service in Week 2. Choices we made:

- **One line per event, to stdout.** Containers should not manage log files;
  Docker collects stdout. (This is a "12-factor app" rule.)
- **UTC ISO-8601 timestamps.** One convention everywhere, as the context doc asks.
- **Route template, not raw URL** (`/orders/{id}` not `/orders/123`) so
  requests group into a small number of series.
- **No health-check logs.** Compose pings `/health` every 5 s; logging that
  would bury real traffic and skew latency stats.

File: `common/telemetry.py` (`JsonFormatter`).

## 5. Trace IDs and spans (the key idea of the whole project)

- **Trace** = the whole journey of one user request. One `trace_id` (32 hex).
- **Span** = one step in that journey (Checkout handling it, Payment handling
  it). Each has a `span_id` (16 hex) and a `parent_span_id`.

```
trace d198…
└─ span cc75…  checkout POST /checkout   849 ms
   └─ span 2e4f…  payment POST /charge   846 ms   (parent = cc75…)
```

Reading that tree you can *see* that 846 of the 849 ms were spent in Payment.
That is the Week 2 root-cause logic in one picture.

How the ID crosses the network: the **W3C `traceparent` header**
(`00-<trace_id>-<parent_span_id>-01`), the same standard OpenTelemetry uses.

1. Checkout's middleware sees no `traceparent`, so it starts a new trace.
2. Checkout sends `traceparent: 00-<trace>-<checkout span>-01` to Payment.
3. Payment's middleware continues that trace, makes its own span, and records
   Checkout's span as its parent.

Inside one process the IDs live in **`ContextVar`s**: per-request storage that
works with async code, so 100 concurrent requests never mix up IDs.

Why hand-rolled first? So you can explain it. In a later day we switch to
OpenTelemetry, which does exactly this plus exporting spans.

## 6. A real bug the demo already reveals ⚠️

Run the smoke script and look at the timeout trace (`status=504`). Then:

```bash
docker compose logs payment | grep <that trace id>
```

About a second *after* Checkout returned 504, Payment logs
`payment authorized`. **The customer was told "failed" but was charged.**
Timeouts don't cancel work on the other side.

Real fixes (we'll pick one later, it's a great interview story):
- **Idempotency key**: Checkout sends `order_id` as a key; a retry with the same
  key returns the original result instead of charging twice.
- Check payment status before reporting failure, or reconcile afterwards.

## 7. Docker and Docker Compose

- **Image**: a frozen filesystem + start command (built from a `Dockerfile`).
- **Container**: a running instance of an image, isolated process + network.
- **Compose**: runs several containers together from one YAML file.

What to notice in our files:

| Line | Why |
| --- | --- |
| `COPY requirements.txt` *before* `COPY` code | layer caching: code edits don't reinstall packages |
| `USER appuser` | don't run as root inside the container |
| `PYTHONUNBUFFERED=1` | logs appear immediately in `docker compose logs` |
| `PAYMENT_URL: http://payment:8001` | Compose creates a private network with **DNS**: the service name *is* the hostname |
| `healthcheck` + `depends_on: condition: service_healthy` | Checkout starts only after Payment answers |
| build `context: .` | both images need the shared `common/` folder |

## 8. Checkpoint (do these yourself)

1. `docker compose up --build -d`, then `docker compose ps` shows 2 × healthy.
2. One checkout returns 200. Grep its `x-trace-id` in `docker compose logs`:
   lines from both services, Payment's `parent_span_id` = Checkout's `span_id`.
3. `bash scripts/smoke.sh` gives 200 / 200 (slow) / 504 / 200.
4. `docker compose stop payment`, place an order: what status, and why?
5. `pytest -q` → 10 passed.
6. Break it: change `asyncio.sleep` to `time.sleep` in Payment, set 800 ms
   delay, fire 5 requests at once
   (`for i in 1 2 3 4 5; do curl -s -X POST ... & done; wait`). Compare times.
   Revert afterwards.

## 9. Interview questions for today

1. *Why did you put a timeout on the Payment call, and how did you pick 2 s?*
   (Hint: failure propagation; ideally pick from measured p99 latency plus
   headroom. We'll measure it in Week 2, so say that honestly.)
2. *502 vs 504?*
3. *How does a trace ID get from one service to another?* (`traceparent` header,
   ContextVar inside the process.)
4. *Why JSON logs to stdout instead of a log file?*
5. *Your checkout timed out but the card was charged. What happened and how do
   you fix it?* (Section 6.)
6. *What does `depends_on` with a health condition guarantee, and what doesn't
   it?* (Startup order only; it won't restart Checkout if Payment dies later.)

## 10. Assumptions I made (tell me if any are wrong)

- **Guess:** no earlier simulator repo exists, so this is a fresh start with
  Checkout + Payment only (the context doc's third branch).
- **Guess:** Python 3.13 and current FastAPI/uvicorn/httpx versions are fine.
- **Guess:** a 2 s Payment timeout and a 20–60 ms normal Payment latency.
  Both are placeholders until we measure a baseline.
- The fault knob is an HTTP admin endpoint with a shared token. On EC2 it
  should be reachable only privately (Week 3).
