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
