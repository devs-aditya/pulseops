"""The fault controller on its own, with a fake clock so no test has to wait."""
import asyncio
import logging
import time

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from common.faults import FaultConfig, FaultController

TOKEN = "t0ken"


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def faults(clock):
    return FaultController(logging.getLogger("test"), clock=clock)


@pytest.fixture
def client(faults):
    app = FastAPI()
    app.include_router(faults.router(TOKEN))
    return TestClient(app)


def test_off_by_default(faults):
    assert faults.active() is None
    assert faults.status() == {"active": False}


def test_fault_expires_on_its_own(faults, clock):
    faults.turn_on(FaultConfig(mode="latency", delay_ms=500, duration_s=60))
    clock.now += 59
    assert faults.active() is not None
    assert faults.status()["remaining_s"] == 1.0
    clock.now += 1
    assert faults.active() is None   # timer ran out: back to normal


def test_latency_mode_slows_down(faults):
    faults.turn_on(FaultConfig(mode="latency", delay_ms=200, duration_s=60))
    start = time.perf_counter()
    asyncio.run(faults.apply())
    assert time.perf_counter() - start >= 0.19


def test_jitter_never_makes_delay_negative(faults):
    faults.turn_on(FaultConfig(mode="latency", delay_ms=0, jitter_ms=50, duration_s=60))
    asyncio.run(faults.apply())   # would raise ValueError on a negative sleep


def test_error_mode_returns_503(faults):
    faults.turn_on(FaultConfig(mode="error", duration_s=60))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(faults.apply())
    assert exc.value.status_code == 503


def test_admin_route_needs_token(client):
    body = {"mode": "latency", "delay_ms": 100, "duration_s": 30}
    assert client.put("/admin/fault", json=body).status_code == 401
    assert client.get("/admin/fault").status_code == 401
    r = client.put("/admin/fault", json=body, headers={"x-admin-token": TOKEN})
    assert r.status_code == 200
    assert r.json()["active"] is True and r.json()["remaining_s"] == 30.0


def test_delete_turns_fault_off(client):
    h = {"x-admin-token": TOKEN}
    client.put("/admin/fault", json={"mode": "error", "duration_s": 30}, headers=h)
    assert client.delete("/admin/fault", headers=h).json() == {"active": False}


def test_rejects_unknown_mode(client):
    r = client.put("/admin/fault", json={"mode": "explode"}, headers={"x-admin-token": TOKEN})
    assert r.status_code == 422
