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
from common.telemetry import TraceMiddleware, configure_logging

logger = configure_logging()
app = FastAPI(title="PulseOps Payment Simulator")
app.add_middleware(TraceMiddleware, logger=logger)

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
    # Normal processing time: 20-60 ms, like a fast payment provider.
    await asyncio.sleep(random.uniform(20, 60) / 1000)  # async: other requests keep running
    await faults.apply()  # does nothing unless a fault is switched on

    payment_id = f"pay_{uuid.uuid4().hex[:12]}"
    fault = faults.active()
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
