#!/usr/bin/env bash
# Full stack check used by CI: builds every image, runs the labelled cases through the
# proxy against the mock upstream, lets the case runner check every run (tool, account,
# amount, completeness, judge), then checks the queue invariants in trace_summary.
# Runs as its own compose project on other ports, so it never touches your local stack.
set -euo pipefail
cd "$(dirname "$0")/.."

export PROXY_PORT=18000 DASHBOARD_PORT=18501 POSTGRES_PORT=15432
compose() { docker compose -p agenteval-e2e -f docker-compose.yml -f docker-compose.offline.yml "$@"; }
psql_value() { compose exec -T postgres psql -U agenteval -d agenteval -tAc "$1"; }

cleanup() {
  compose logs --no-color > e2e-logs.txt 2>&1 || true
  compose down -v --remove-orphans > /dev/null 2>&1 || true
}
trap cleanup EXIT

compose up --build -d
for _ in $(seq 1 90); do
  curl -fs "http://127.0.0.1:${PROXY_PORT}/health" > /dev/null && break
  sleep 1
done
curl -fs "http://127.0.0.1:${PROXY_PORT}/health" > /dev/null

# Runs the cases, waits for the judge, prints expected versus actual, exits non zero on a miss.
compose --profile demo run --build --rm eval-cases

summary=$(psql_value "SELECT traces, errors, streamed, eval_scored, eval_skipped, eval_failed, eval_pending FROM trace_summary")
echo "traces|errors|streamed|scored|skipped|failed|pending = ${summary}"
IFS='|' read -r traces errors streamed scored skipped failed pending <<< "${summary}"
cases=4   # one streamed customer reply per case in demo_agent/cases.py
[ "${pending}" = "0" ] || { echo "rows still pending"; exit 1; }
[ "${failed}" = "0" ] || { echo "judge failed on some rows"; exit 1; }
[ $((scored + skipped)) = "${traces}" ] || { echo "every trace must end scored or skipped"; exit 1; }
[ "${errors}" = "1" ] || { echo "expected exactly the one deliberate error call"; exit 1; }
[ "${streamed}" = "${cases}" ] || { echo "expected one streamed reply per case"; exit 1; }

curl -fs "http://127.0.0.1:${DASHBOARD_PORT}/_stcore/health" > /dev/null
echo "End to end check passed"
