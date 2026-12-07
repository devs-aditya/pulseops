# PulseOps

Cloud observability and incident investigation for a simulated checkout system.
**Environment: simulated.** All traffic and faults are generated locally.

> Status: Day 1. Two services (Checkout API → Payment simulator), JSON logs with
> W3C trace context, a Payment slowdown knob, a downstream timeout, Docker Compose.

## Architecture (today)

```
client ──POST /checkout──▶ Checkout API :8000 ──POST /charge──▶ Payment :8001
                              │  traceparent header carries trace_id │
                              ▼                                      ▼
                        JSON logs (stdout)                     JSON logs (stdout)
```

## Run it with Docker (recommended)

Needs Docker Desktop (or Docker Engine + Compose v2).

```bash
cp .env.example .env            # then change ADMIN_TOKEN
docker compose up --build -d    # build images, start both services
docker compose ps               # both should say (healthy)
```

Place an order:

```bash
curl -i -X POST localhost:8000/checkout \
  -H 'content-type: application/json' \
  -d '{"cart_id":"cart_1","amount_cents":4999}'
```

**Proof of success:** HTTP 200, a body with `order_id` and `payment_id`, and an
`x-trace-id` header. Then:

```bash
docker compose logs | grep <that trace id>
```

You should see lines from **both** `checkout` and `payment` with the same
`trace_id`, and Payment's `parent_span_id` equal to Checkout's `span_id`.

### Run the whole Day 1 scenario

```bash
ADMIN_TOKEN=<your token> bash scripts/smoke.sh
```

Expected (times will vary a little):

```
== 1. healthy checkout              status=200 time≈0.05s
== 2. slow Payment by 800 ms        status=200 time≈0.85s
== 3. slow Payment past the timeout status=504 time≈2.0s
== 4. recover                       status=200 time≈0.04s
```

### Fault knob

```bash
# slow Payment down by 800 ms
curl -X PUT localhost:8001/admin/fault -H "x-admin-token: $ADMIN_TOKEN" \
  -H 'content-type: application/json' -d '{"extra_delay_ms": 800}'
# back to normal
curl -X PUT localhost:8001/admin/fault -H "x-admin-token: $ADMIN_TOKEN" \
  -H 'content-type: application/json' -d '{"extra_delay_ms": 0}'
```

Stop everything: `docker compose down`.

## Run without Docker (for fast editing)

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt

# terminal 1
SERVICE_NAME=payment uvicorn services.payment.main:app --port 8001 --reload
# terminal 2
SERVICE_NAME=checkout PAYMENT_URL=http://localhost:8001 uvicorn services.checkout.main:app --port 8000 --reload
```

Interactive API docs: http://localhost:8000/docs and http://localhost:8001/docs

## Tests

```bash
pytest -q     # expect: 10 passed
```

Tests run both apps in one process (no Docker, no network) and check trace
propagation, the 504 on timeout, the 502 when Payment is down, input
validation, and the admin token on the fault knob.

## Layout

```
common/telemetry.py        JSON log formatter + trace middleware (shared)
services/checkout/main.py  Checkout API, calls Payment with a timeout
services/payment/main.py   Payment simulator + fault knob
docker-compose.yml         two services, health checks, startup order
scripts/smoke.sh           healthy → slow → timeout → recovered
tests/                     pytest suite
docs/day1-lesson.md        concepts behind all of the above
```

## Configuration

| Variable | Default | Used by |
| --- | --- | --- |
| `SERVICE_NAME` | `unknown` | both: the `service` field in logs |
| `PAYMENT_URL` | `http://localhost:8001` | checkout |
| `PAYMENT_TIMEOUT_S` | `2.0` | checkout |
| `ADMIN_TOKEN` | `change-me` | payment fault knob |
| `LOG_LEVEL` | `INFO` | both |

## Known limitations (Day 1)

- Fault state is in memory and per process.
- Trace IDs are hand-rolled W3C `traceparent`; OpenTelemetry replaces this later.
- A Checkout timeout does not cancel the Payment charge (see the lesson, section 6).
