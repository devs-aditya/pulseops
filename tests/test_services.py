"""End-to-end in one process: Checkout's HTTP client is pointed at the real
Payment app through an in-memory transport, so no network or Docker needed."""
import httpx
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
import pytest
from fastapi.testclient import TestClient

from services.checkout import main as checkout_main
from common.faults import FaultConfig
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
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=payment_main.app),
            base_url="http://payment", timeout=checkout_main.PAYMENT_TIMEOUT_S,
        )
        # OTel only auto-patches real network transports; this in-memory one
        # needs instrumenting by hand so the test sees Checkout's CLIENT span.
        HTTPXClientInstrumentor.instrument_client(client)
        return client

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


def by_name(spans, name):
    return next(s for s in spans if s.name == name)


def test_one_checkout_makes_one_linked_trace(checkout, spans):
    r = checkout.post("/checkout", json={"cart_id": "c1", "amount_cents": 100},
                      headers={"x-scenario-id": "unit-test"})
    found = spans()
    trace_id = int(r.headers["x-trace-id"], 16)
    assert {s.context.trace_id for s in found} == {trace_id}   # ONE trace

    checkout_server = by_name(found, "POST /checkout")
    payment_server = by_name(found, "POST /charge")
    client_call = next(s for s in found if s.kind.name == "CLIENT")
    process = by_name(found, "payment.process")

    # The family tree: Checkout -> its outgoing call -> Payment -> payment.process
    assert client_call.parent.span_id == checkout_server.context.span_id
    assert payment_server.parent.span_id == client_call.context.span_id
    assert process.parent.span_id == payment_server.context.span_id

    # scenario_id travelled to Payment as baggage, without Checkout forwarding it.
    assert process.attributes["scenario_id"] == "unit-test"
    assert process.attributes["payment.amount_cents"] == 100
    assert process.attributes["fault.mode"] == "none"


def test_logs_share_trace_id_across_services(checkout):
    import io, json, logging
    from common.telemetry import JsonFormatter
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(JsonFormatter("test"))
    logging.getLogger().addHandler(handler)
    try:
        r = checkout.post("/checkout", json={"cart_id": "c1", "amount_cents": 100})
    finally:
        logging.getLogger().removeHandler(handler)
    trace_id = r.headers["x-trace-id"]
    lines = [json.loads(l) for l in buf.getvalue().splitlines()]
    events = {l.get("event") for l in lines if l["trace_id"] == trace_id}
    # Payment's log line and Checkout's log line carry the same trace_id.
    assert {"payment_authorized", "order_placed"} <= events


def test_payment_error_marks_spans_as_errors(checkout, spans):
    payment_main.faults.turn_on(FaultConfig(mode="error", duration_s=60))
    try:
        r = checkout.post("/checkout", json={"cart_id": "c1", "amount_cents": 100})
    finally:
        payment_main.faults.turn_off()
    assert r.status_code == 502
    found = spans()
    process = by_name(found, "payment.process")
    assert process.status.status_code.name == "ERROR"
    assert process.attributes["fault.mode"] == "error"
    assert by_name(found, "POST /checkout").status.status_code.name == "ERROR"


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
