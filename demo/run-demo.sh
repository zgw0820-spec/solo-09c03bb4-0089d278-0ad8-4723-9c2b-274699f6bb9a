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

for sw in 1 2 3; do
  echo
  echo "== ingest trace fixture sw${sw} (sampled 02:05Z) =="
  curl -fsS -X POST "$BASE/api/v1/lldp/tables" \
    -H 'Content-Type: application/json' \
    --data-binary "@$HERE/trace-ingest-sw${sw}.json" | pretty
done

trace() {
  local file="$1" label="$2"
  echo
  echo "== trace loop: $label =="
  curl -fsS -X POST "$BASE/api/v1/trace/loop" \
    -H 'Content-Type: application/json' \
    --data-binary "@$HERE/$file" > "/tmp/$file.out"
  if command -v "$JQ" >/dev/null 2>&1; then
    "$JQ" -r '"status: \(.status)  vlan \(.vlan)\n\(.message)\n" +
      (if .loop then
        ([.loop.hops[] |
          "  \(.number). \(.source.switch):\(.source.port) vlan \(.source.vlan)" +
          " -> \(.destination.switch):\(.destination.port) vlan \(.destination.vlan)" +
          "  tagged=\(.tagged) evidence=\(.evidence)" +
          (if (.missing_ends|length) > 0 then
             "  missing=" + ([.missing_ends[] | "\(.switch):\(.port)"] | join(","))
           else "" end)] | join("\n"))
       else "" end)' "/tmp/$file.out"
  else
    pretty < "/tmp/$file.out"
  fi
}

trace trace-loop.json "fully advertised loop (untagged then tagged)"
trace trace-loop-review.json "one-way advertisement -> needs_review"
