"""Reusable fault controller: break a service on purpose, for a limited time.

Any service can plug this in with two lines:

    faults = FaultController(logger)
    app.include_router(faults.router(ADMIN_TOKEN))

and then call `await faults.apply()` inside the route it wants to break.

Three ways to break it (the "mode"):
  latency  - answer, but slowly (delay_ms, plus or minus jitter_ms)
  timeout  - hang so long that the caller gives up first
  error    - answer straight away with HTTP 503

Every fault has a timer (duration_s). When it runs out, the service goes back
to normal on its own, so a forgotten fault can't leave the demo broken.
"""
import asyncio
import random
import secrets
import time
from typing import Callable, Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

# How long "timeout" mode hangs. Far longer than any caller's timeout (2 s).
HANG_S = 30.0


class FaultConfig(BaseModel):
    mode: Literal["latency", "timeout", "error"] = "latency"
    delay_ms: int = Field(default=0, ge=0, le=30_000)
    jitter_ms: int = Field(default=0, ge=0, le=10_000)
    duration_s: int = Field(default=60, ge=1, le=3600)


class FaultController:
    def __init__(self, logger, clock: Callable[[], float] = time.monotonic):
        self.logger = logger
        # The clock is passed in so tests can fake the passing of time.
        self.clock = clock
        self.config: FaultConfig | None = None
        self.expires_at = 0.0

    # --- state ---------------------------------------------------------------

    def active(self) -> FaultConfig | None:
        """The fault in force right now, or None. Expires it if its timer ran out."""
        if self.config is not None and self.clock() >= self.expires_at:
            self.logger.warning("fault expired", extra={"fields": {
                "event": "fault_expired", "mode": self.config.mode}})
            self.config = None
        return self.config

    def turn_on(self, cfg: FaultConfig) -> None:
        self.config = cfg
        self.expires_at = self.clock() + cfg.duration_s
        self.logger.warning("fault on", extra={"fields": {
            "event": "fault_on", **cfg.model_dump()}})

    def turn_off(self) -> None:
        if self.config is not None:
            self.logger.warning("fault off", extra={"fields": {"event": "fault_off"}})
        self.config = None

    def status(self) -> dict:
        cfg = self.active()
        if cfg is None:
            return {"active": False}
        remaining = max(0.0, self.expires_at - self.clock())
        return {"active": True, **cfg.model_dump(), "remaining_s": round(remaining, 1)}

    # --- the actual misbehaviour ---------------------------------------------

    async def apply(self) -> None:
        """Call this inside a route. Does nothing unless a fault is on."""
        cfg = self.active()
        if cfg is None:
            return
        if cfg.mode == "latency":
            jitter = random.uniform(-cfg.jitter_ms, cfg.jitter_ms)
            await asyncio.sleep(max(0.0, cfg.delay_ms + jitter) / 1000)
        elif cfg.mode == "timeout":
            await asyncio.sleep(HANG_S)
        elif cfg.mode == "error":
            raise HTTPException(status_code=503, detail="injected fault")

    # --- admin routes --------------------------------------------------------

    def router(self, admin_token: str) -> APIRouter:
        def check(token: str | None) -> None:
            # compare_digest takes the same time whether the first letter or
            # the last letter is wrong, so timing can't leak the token.
            if token is None or not secrets.compare_digest(token, admin_token):
                raise HTTPException(status_code=401, detail="missing or bad admin token")

        r = APIRouter(prefix="/admin", tags=["admin"])

        @r.get("/fault")
        async def get_fault(x_admin_token: str | None = Header(default=None)):
            check(x_admin_token)
            return self.status()

        @r.put("/fault")
        async def put_fault(cfg: FaultConfig, x_admin_token: str | None = Header(default=None)):
            check(x_admin_token)
            self.turn_on(cfg)
            return self.status()

        @r.delete("/fault")
        async def delete_fault(x_admin_token: str | None = Header(default=None)):
            check(x_admin_token)
            self.turn_off()
            return self.status()

        return r
