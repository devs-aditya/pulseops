"""End-to-end in one process: Checkout's HTTP client is pointed at the real
Payment app through an in-memory transport, so no network or Docker needed."""
import httpx
import pytest
from fastapi.testclient import TestClient

from services.checkout import main as checkout_main
from services.payment import main as payment_main

TOKEN = {"x-admin-token": payment_main.ADMIN_TOKEN}


@pytest.fixture
def payment():
    payment_main.faults.turn_off()
    with TestClient(payment_main.app) as client:
        yield client
    payment_main.faults.turn_off()


@pytest.fixture
def checkout():
    async def fake_lifespan_client():
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=payment_main.app),
            base_url="http://payment", timeout=checkout_main.PAYMENT_TIMEOUT_S,
        )

    with TestClient(checkout_main.app) as client:
        import asyncio
        client.app.state.http = asyncio.run(fake_lifespan_client())
        yield client


def test_checkout_happy_path(checkout):
    r = checkout.post("/checkout", json={"cart_id": "c1", "amount_cents": 100})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "confirmed"
    assert body["payment_id"].startswith("pay_")
    assert len(r.headers["x-trace-id"]) == 32


def test_trace_id_is_continued_from_caller(checkout):
    tp = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    r = checkout.post("/checkout", json={"cart_id": "c1", "amount_cents": 100},
                      headers={"traceparent": tp})
    assert r.headers["x-trace-id"] == "4bf92f3577b34da6a3ce929d0e0e4736"


def test_logs_share_trace_id_across_services(checkout):
    import io, json, logging
    from common.telemetry import JsonFormatter
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(JsonFormatter())
    logging.getLogger().addHandler(handler)
    try:
        r = checkout.post("/checkout", json={"cart_id": "c1", "amount_cents": 100})
    finally:
        logging.getLogger().removeHandler(handler)
    trace_id = r.headers["x-trace-id"]
    lines = [json.loads(l) for l in buf.getvalue().splitlines()]
    same_trace = [l for l in lines if l["trace_id"] == trace_id]
    events = {l.get("event") for l in same_trace}
    # Payment's log line and Checkout's log line carry the same trace_id.
    assert {"payment_authorized", "order_placed"} <= events
    # Payment's span is a child of Checkout's span.
    checkout_span = next(l["span_id"] for l in same_trace if l.get("route") == "/checkout")
    payment_parent = next(l["parent_span_id"] for l in same_trace if l.get("route") == "/charge")
    assert payment_parent == checkout_span


def test_rejects_invalid_amount(checkout):
    r = checkout.post("/checkout", json={"cart_id": "c1", "amount_cents": 0})
    assert r.status_code == 422


def test_fault_requires_admin_token(payment):
    body = {"mode": "latency", "delay_ms": 100, "duration_s": 60}
    assert payment.put("/admin/fault", json=body).status_code == 401
    assert payment.put("/admin/fault", json=body,
                       headers={"x-admin-token": "wrong"}).status_code == 401
    r = payment.put("/admin/fault", json=body, headers=TOKEN)
    assert r.status_code == 200
    assert r.json()["active"] is True and r.json()["delay_ms"] == 100


def test_payment_timeout_becomes_504(checkout):
    # Simulate Payment never answering in time: the transport raises a timeout.
    def handler(request):
        raise httpx.ReadTimeout("payment too slow", request=request)
    checkout.app.state.http = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://payment")
    r = checkout.post("/checkout", json={"cart_id": "c1", "amount_cents": 100})
    assert r.status_code == 504


def test_payment_down_becomes_502(checkout):
    def handler(request):
        raise httpx.ConnectError("connection refused", request=request)
    checkout.app.state.http = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://payment")
    r = checkout.post("/checkout", json={"cart_id": "c1", "amount_cents": 100})
    assert r.status_code == 502
