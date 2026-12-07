"""Payment simulator.

Pretends to charge a card. It has a fault "knob" (an injected delay) so we can
reproduce a Payment slowdown on demand. That knob is the heart of the
PulseOps demo: slow Payment down, then watch the evidence show up upstream.
"""
import asyncio
import os
import random
import uuid

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from common.telemetry import TraceMiddleware, configure_logging

logger = configure_logging()
app = FastAPI(title="PulseOps Payment Simulator")
app.add_middleware(TraceMiddleware, logger=logger)

ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "change-me")

# Fault state lives in memory. Restarting the container resets it, which is
# fine for Day 1. (Interview point: what would you do with several replicas?)
fault = {"extra_delay_ms": 0}


class ChargeRequest(BaseModel):
    order_id: str
    amount_cents: int = Field(gt=0)
    currency: str = "USD"


class ChargeResponse(BaseModel):
    payment_id: str
    order_id: str
    status: str


class FaultConfig(BaseModel):
    extra_delay_ms: int = Field(ge=0, le=30_000)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "payment"}


@app.post("/charge", response_model=ChargeResponse)
async def charge(req: ChargeRequest):
    # Normal processing time: 20-60 ms, like a fast payment provider.
    base_ms = random.uniform(20, 60)
    delay_ms = base_ms + fault["extra_delay_ms"]
    await asyncio.sleep(delay_ms / 1000)  # async sleep: other requests keep running

    payment_id = f"pay_{uuid.uuid4().hex[:12]}"
    logger.info(
        "payment authorized",
        extra={"fields": {
            "event": "payment_authorized",
            "order_id": req.order_id,
            "payment_id": payment_id,
            "amount_cents": req.amount_cents,
            "injected_delay_ms": fault["extra_delay_ms"],
        }},
    )
    return ChargeResponse(payment_id=payment_id, order_id=req.order_id, status="authorized")


def _check_admin(token: str | None):
    if token != ADMIN_TOKEN:
        raise HTTPException(status_code=403, detail="bad admin token")


@app.get("/admin/fault")
async def get_fault(x_admin_token: str | None = Header(default=None)):
    _check_admin(x_admin_token)
    return fault


@app.put("/admin/fault")
async def set_fault(cfg: FaultConfig, x_admin_token: str | None = Header(default=None)):
    _check_admin(x_admin_token)
    fault["extra_delay_ms"] = cfg.extra_delay_ms
    logger.warning("fault updated", extra={"fields": {"event": "fault_updated", **fault}})
    return fault
