#!/usr/bin/env bash
# Day 1 proof: one checkout, then a slowdown, then a timeout, then recovery.
set -euo pipefail
CHECKOUT=${CHECKOUT:-http://localhost:8000}
PAYMENT=${PAYMENT:-http://localhost:8001}
TOKEN=${ADMIN_TOKEN:-change-me}

order() {
  curl -s -o /dev/null -D - -X POST "$CHECKOUT/checkout" \
    -H 'content-type: application/json' \
    -d '{"cart_id":"cart_1","amount_cents":4999}' \
    -w 'status=%{http_code} time=%{time_total}s\n' | grep -Ei '^x-trace-id|^status='
}
fault() {   # Day 2 API: a latency fault that switches itself off after 60 s
  curl -s -X PUT "$PAYMENT/admin/fault" -H "x-admin-token: $TOKEN" \
    -H 'content-type: application/json' \
    -d "{\"mode\": \"latency\", \"delay_ms\": $1, \"duration_s\": 60}"; echo
}
fault_off() { curl -s -X DELETE "$PAYMENT/admin/fault" -H "x-admin-token: $TOKEN"; echo; }

echo "== 1. healthy checkout";            order
echo "== 2. slow Payment by 800 ms";       fault 800; order
echo "== 3. slow Payment past the timeout"; fault 3000; order
echo "== 4. recover";                       fault_off; order
