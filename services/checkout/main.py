"""Checkout API.

The user-facing service. To place an order it calls Payment over HTTP.
Day 3: OpenTelemetry adds the `traceparent` header to that call for us, so
Payment's spans and logs join the same trace without any code here.
"""
import os
import uuid
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from common.telemetry import configure_logging, setup_tracing

SERVICE_NAME = os.getenv("SERVICE_NAME", "checkout")
logger = configure_logging(SERVICE_NAME)

PAYMENT_URL = os.getenv("PAYMENT_URL", "http://localhost:8001")
# If Payment takes longer than this, Checkout gives up. Without a timeout a
# slow downstream can tie up every upstream worker (failure propagation).
PAYMENT_TIMEOUT_S = float(os.getenv("PAYMENT_TIMEOUT_S", "2.0"))


@asynccontextmanager
async def lifespan(app: FastAPI):
    # One shared client = connection pooling (reuses TCP connections).
    app.state.http = httpx.AsyncClient(base_url=PAYMENT_URL, timeout=PAYMENT_TIMEOUT_S)
    yield
    await app.state.http.aclose()


app = FastAPI(title="PulseOps Checkout API", lifespan=lifespan)
setup_tracing(SERVICE_NAME, app)


class CheckoutRequest(BaseModel):
    cart_id: str
    amount_cents: int = Field(gt=0)
    currency: str = "USD"


class CheckoutResponse(BaseModel):
    order_id: str
    payment_id: str
    status: str


@app.get("/health")
async def health():
    return {"status": "ok", "service": "checkout"}


@app.post("/checkout", response_model=CheckoutResponse)
async def checkout(req: CheckoutRequest, request: Request):
    order_id = f"ord_{uuid.uuid4().hex[:12]}"
    payload = {"order_id": order_id, "amount_cents": req.amount_cents, "currency": req.currency}

    try:
        resp = await request.app.state.http.post("/charge", json=payload)
        resp.raise_for_status()
    except httpx.TimeoutException:
        logger.error(
            "payment call timed out",
            extra={"fields": {"event": "downstream_timeout", "downstream": "payment",
                              "order_id": order_id, "timeout_s": PAYMENT_TIMEOUT_S}},
        )
        raise HTTPException(status_code=504, detail="payment service timed out")
    except httpx.HTTPError as exc:
        logger.error(
            "payment call failed",
            extra={"fields": {"event": "downstream_error", "downstream": "payment",
                              "order_id": order_id, "error": str(exc)}},
        )
        raise HTTPException(status_code=502, detail="payment service error")

    data = resp.json()
    logger.info(
        "order placed",
        extra={"fields": {"event": "order_placed", "order_id": order_id,
                          "payment_id": data["payment_id"]}},
    )
    return CheckoutResponse(order_id=order_id, payment_id=data["payment_id"], status="confirmed")
