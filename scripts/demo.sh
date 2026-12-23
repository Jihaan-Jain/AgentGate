#!/bin/sh
# AgentGate demo for Linux/macOS: build, start, wait for health, send one request.
set -eu
BASE="http://127.0.0.1:${AGENTGATE_PORT:-8080}"

docker compose up -d --build

echo "Waiting for $BASE/healthz ..."
i=0
until curl -fsS "$BASE/healthz" >/dev/null 2>&1; do
  i=$((i + 1))
  if [ "$i" -ge 60 ]; then
    docker compose logs --tail 50 gateway
    echo "gateway did not become healthy" >&2
    exit 1
  fi
  sleep 2
done

curl -fsS "$BASE/v1/chat/completions" \
  -H "Authorization: Bearer ag-demo-key-change-me" \
  -H "X-AgentGate-Run: demo-from-script" \
  -H "Content-Type: application/json" \
  -d '{"model":"agentgate/auto","messages":[{"role":"user","content":"Email jane.doe@example.com about refactor plans"}]}'
echo
echo "Open $BASE/ui and enter the admin key: ag-admin-demo-change-me"
echo "Demo keys are public. Replace them before exposing AgentGate (docs/DEPLOYING_AT_A_CUSTOMER.md)."
echo "Stop with: docker compose down"
