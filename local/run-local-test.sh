#!/usr/bin/env bash
# Local transform test: runs the collector with file exporters and sends simulated Kiro data.
# Needs: otelcol-contrib binary (OTELCOL env var), python3.
set -euo pipefail
cd "$(dirname "$0")/.."
OTELCOL="${OTELCOL:-otelcol-contrib}"
mkdir -p local/out && rm -f local/out/*.jsonl
export AWS_ACCESS_KEY_ID=AKIDLOCALTEST AWS_SECRET_ACCESS_KEY=local AWS_REGION=ap-southeast-1
export KIRO_TOKEN_METRICS=local-metrics-token KIRO_TOKEN_EVENTS=local-events-token
export OSIS_ENDPOINT=https://unused.local OSIS_PIPELINE_PATH=/unused
"$OTELCOL" --config=file:collector/collector.yaml --config=file:local/collector-local-override.yaml > local/out/collector.log 2>&1 &
PID=$!
trap 'kill $PID 2>/dev/null || true' EXIT
for i in $(seq 1 20); do curl -sf localhost:13133 >/dev/null && break; sleep 0.5; done
python3 simulator/kiro_sim.py daily  --token "$KIRO_TOKEN_METRICS" --days 2 --users 3
python3 simulator/kiro_sim.py events --token "$KIRO_TOKEN_EVENTS" --minutes 0.05 --users 3
echo -n "request without token -> HTTP "; curl -s -o /dev/null -w '%{http_code}\n' -X POST -H 'Content-Type: application/json' -d '{}' localhost:4318/v1/metrics
sleep 3
echo "--- output"; wc -l local/out/*.jsonl
