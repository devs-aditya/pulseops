# Day 2 handoff (for Claude Code in VS Code)

Read this first, then teach Aditya the rest of Day 2.

## How to teach Aditya
- He is a complete beginner. Long messages with several ideas overwhelm him.
- One idea and one command per message. Give the big-picture "why" first, with a plain
  analogy (the shop: Checkout is the cashier, Payment is the card machine).
- Say what output proves each step worked, then wait for him to confirm.
- He commits and pushes himself. Don't commit `docs/Day 1 pulseOps.pdf` (left untracked on purpose).
- End of day: interview questions with model answers, plus a key-learnings PDF like Day 1's.

## Day 2 goal (from the 15-day plan)
A repeatable fault and a load generator.
- Deliverable: one command starts the system; one command slows Payment for a fixed time.
- Done when: `docker compose ps` shows both healthy; a 60 s load run prints a healthy p95;
  the same run with `make fault-on` shows p95 rising and coming back after `duration_s`;
  the admin route returns 401 without the token.
- Interview question: why does the fault expire on its own, and why is its control route
  kept off the public network?

## Already done (files are in the repo, not yet committed)
- `common/faults.py`: FaultController. Modes latency / timeout / error, `delay_ms`,
  `jitter_ms`, `duration_s` (auto-expiry), GET/PUT/DELETE `/admin/fault`, 401 via
  `secrets.compare_digest`. Error mode: Payment 503 -> Checkout 502.
- `services/payment/main.py` now uses it (`faults.apply()` in `/charge`; `/health` never faulted).
- `tools/loadgen/loadgen.py`: open-loop asyncio load generator, `--rps --duration --scenario`,
  sends `x-scenario-id`, prints a line every 5 s and a p50/p95/p99 + errors summary.
- Tests: `tests/test_faults.py`, `tests/test_loadgen.py`, updated `tests/test_services.py`.
  Expect `20 passed`.
- `scripts/smoke.sh` updated to the new fault API.

## Where we stopped
Step 2 of Day 2. Aditya was asked to run `docker compose up --build -d` to rebuild with the
new fault switch.

## Remaining steps
1. Rebuild; prove the lock: PUT `/admin/fault` without `x-admin-token` returns 401.
2. Prove the timer: turn on a 20 s latency fault, GET `/admin/fault` shows `remaining_s`
   counting down, then `{"active": false}`.
3. Run `.venv/bin/python -m pytest -q` (expect 20 passed). Explain the fake clock in test_faults.py.
4. Load generator: explain p50/p95 (queue analogy) and open loop vs closed loop, then
   `.venv/bin/python tools/loadgen/loadgen.py --rps 10 --duration 30`.
5. Create the `Makefile` with the content below (recipe lines need a TAB). `make help`.
6. `make demo`: p95 goes ~65 ms -> ~900 ms at 15 s -> back to ~65 ms at 45 s by itself.
7. Update README for Day 2, write `docs/day2-lesson.md`, interview Q&A, key-learnings PDF.
8. He commits and pushes.

## Makefile
```make
# Shortcuts for the PulseOps demo. Run `make help` to list them.
# Values can be changed per run, e.g.  make load RPS=20 DURATION=30
# Recipe lines must start with a TAB, not spaces.

-include .env          # picks up ADMIN_TOKEN if you made a .env file
export

ADMIN_TOKEN ?= change-me
PY          ?= .venv/bin/python
PAYMENT     ?= http://localhost:8001
RPS         ?= 10
DURATION    ?= 60
SCENARIO    ?= baseline
MODE        ?= latency
DELAY_MS    ?= 800
JITTER_MS   ?= 100
FAULT_S     ?= 30

.PHONY: help up down ps logs test load fault-on fault-off fault-status demo

help:          ## list the shortcuts
	@grep -E '^[a-z-]+:.*##' Makefile | sed 's/:.*##/ -/'

up:            ## build images and start both services
	docker compose up --build -d
	docker compose ps

down:          ## stop and remove the containers (images are kept)
	docker compose down

ps:            ## show container status
	docker compose ps

logs:          ## follow the logs of both services (Ctrl+C to stop)
	docker compose logs -f

test:          ## run the test suite
	$(PY) -m pytest -q

load:          ## send RPS orders/s for DURATION s and print p50/p95
	$(PY) tools/loadgen/loadgen.py --rps $(RPS) --duration $(DURATION) --scenario $(SCENARIO)

fault-on:      ## break Payment: MODE=latency|timeout|error for FAULT_S seconds
	@curl -s -X PUT $(PAYMENT)/admin/fault -H "x-admin-token: $(ADMIN_TOKEN)" \
	  -H 'content-type: application/json' \
	  -d '{"mode":"$(MODE)","delay_ms":$(DELAY_MS),"jitter_ms":$(JITTER_MS),"duration_s":$(FAULT_S)}'; echo

fault-off:     ## fix Payment now, without waiting for the timer
	@curl -s -X DELETE $(PAYMENT)/admin/fault -H "x-admin-token: $(ADMIN_TOKEN)"; echo

fault-status:  ## is a fault on, and for how much longer?
	@curl -s $(PAYMENT)/admin/fault -H "x-admin-token: $(ADMIN_TOKEN)"; echo

demo:          ## 60 s of load; Payment slows at 15 s and recovers by itself at 45 s
	@(sleep 15; $(MAKE) --no-print-directory fault-on) &
	@$(MAKE) --no-print-directory load DURATION=60 SCENARIO=demo-payment-latency
```
