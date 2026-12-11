"""Payment simulator.

Pretends to charge a card. It has a fault "knob" (an injected delay) so we can
reproduce a Payment slowdown on demand. That knob is the heart of the
PulseOps demo: slow Payment down, then watch the evidence show up upstream.
"""
import asyncio
import os
import random
import uuid

from fastapi import FastAPI
from pydantic import BaseModel, Field

from common.faults import FaultController
from common.telemetry import configure_logging, get_tracer, setup_tracing

SERVICE_NAME = os.getenv("SERVICE_NAME", "payment")
logger = configure_logging(SERVICE_NAME)
app = FastAPI(title="PulseOps Payment Simulator")
setup_tracing(SERVICE_NAME, app)
tracer = get_tracer(__name__)

ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "change-me")

# Day 2: the fault knob now lives in common/faults.py so any service can reuse
# it. State is still in memory: one container = one knob. (Interview point:
# what would you do with several replicas?)
faults = FaultController(logger)
app.include_router(faults.router(ADMIN_TOKEN))


class ChargeRequest(BaseModel):
    order_id: str
    amount_cents: int = Field(gt=0)
    currency: str = "USD"


class ChargeResponse(BaseModel):
    payment_id: str
    order_id: str
    status: str


@app.get("/health")
async def health():
    # Health is never faulted: a slow Payment is still "alive". If /health
    # failed too, Docker would restart the container and wipe the fault.
    return {"status": "ok", "service": "payment"}


@app.post("/charge", response_model=ChargeResponse)
async def charge(req: ChargeRequest):
    # A span we create ourselves, inside the automatic server span. It times
    # only the "real work", and carries business facts the server span can't
    # know: how much, and whether a fault was switched on.
    with tracer.start_as_current_span("payment.process") as span:
        fault = faults.active()
        span.set_attribute("payment.amount_cents", req.amount_cents)
        span.set_attribute("payment.currency", req.currency)
        span.set_attribute("fault.mode", fault.mode if fault else "none")

        # Normal processing time: 20-60 ms, like a fast payment provider.
        await asyncio.sleep(random.uniform(20, 60) / 1000)  # async: other requests keep running
        await faults.apply()  # does nothing unless a fault is switched on
        # (If apply() raises the 503, the `with` block marks this span as an error.)

        payment_id = f"pay_{uuid.uuid4().hex[:12]}"
        logger.info(
            "payment authorized",
            extra={"fields": {
                "event": "payment_authorized",
                "order_id": req.order_id,
                "payment_id": payment_id,
                "amount_cents": req.amount_cents,
                "fault_mode": fault.mode if fault else None,
            }},
        )
    return ChargeResponse(payment_id=payment_id, order_id=req.order_id, status="authorized")
