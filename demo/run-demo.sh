#!/usr/bin/env bash
# Demo: three switches report full LLDP tables, then the manager checks a batch
# of expected direct links against one snapshot and one instant.
#
# Usage: ./demo/run-demo.sh [base-url]     (default http://127.0.0.1:8000)
set -euo pipefail

BASE="${1:-http://127.0.0.1:8000}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
JQ="${JQ:-jq}"

pretty() {
  if command -v "$JQ" >/dev/null 2>&1; then "$JQ" .; else cat; fi
}

echo "== health =="
curl -fsS "$BASE/healthz" | pretty

for sw in 1 2 3; do
  echo
  echo "== ingest sw${sw} =="
  curl -fsS -X POST "$BASE/api/v1/lldp/tables" \
    -H 'Content-Type: application/json' \
    --data-binary "@$HERE/ingest-sw${sw}.json" | pretty
done

echo
echo "== verify batch at 2026-11-28T02:00:30Z =="
curl -fsS -X POST "$BASE/api/v1/verify" \
  -H 'Content-Type: application/json' \
  --data-binary "@$HERE/verify-batch.json" > /tmp/verify-response.json

if command -v "$JQ" >/dev/null 2>&1; then
  "$JQ" -r '.results[] |
    "\(.a.switch):\(.a.port) <-> \(.b.switch):\(.b.port) => \(.status)" +
    (if (.reasons|length) > 0 then
       "\n    reasons: " + ([.reasons[] | "\(.code)@\(.switch):\(.port)"] | join(", "))
     else "" end) +
    (if (.conflicts|length) > 0 then
       "\n    conflicts: " + ([.conflicts[] | .message] | join(" | "))
     else "" end)' /tmp/verify-response.json
  echo
  echo "full response written to /tmp/verify-response.json"
else
  pretty < /tmp/verify-response.json
fi
