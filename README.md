# LLDP Direct-Link Verifier

FastAPI service that collects complete LLDP neighbor tables from switches and
verifies a batch of **expected direct switch-to-switch links**. It answers the
question a NOC asks after a cabling change: *are both ends of each expected
link really plugged into each other?*

## Rules

- Every switch POSTs its **full** LLDP neighbor table with a `sampled_at`
  time. Each record carries `local_port`, `remote_device`, `remote_port`, and
  the **remaining TTL in seconds counted from `sampled_at`**.
- The service keeps only the **newest sampled table per switch** (`sampled_at`
  is the tie-break; older reports are acknowledged as `stale_ignored`, an
  identical re-report is `duplicate`, and a *different* table claiming the same
  sample time is rejected with `409`).
- A record is **valid** at evaluation instant `t` when its table was sampled at
  or before `t` and `sampled_at + ttl > t`. Expired records are not evidence.
- `POST /api/v1/verify` takes a batch of expected pairs plus one optional
  `at`. It pins **one table snapshot and one instant for the whole batch**, so
  a check never waits for a network-wide re-sample; a later report arriving
  mid-request cannot leak into the result.
- Verdict per pair:
  - `conflict` — some valid record attaches either endpoint to a **third
    port**. Both forms count: the endpoint itself reporting a different peer,
    or a third port's record claiming the endpoint. Conflict wins over missing
    evidence.
  - `ok` — both endpoints have valid records pointing **at each other**.
  - `pending` — otherwise (missing table, record, or expired TTL).
- Every result carries `related_ports` (both endpoints plus any conflicting
  ports) and `samples` (the `sampled_at` of each table used).

Switch and port names are matched case-insensitively; the original spelling is
echoed back. Timestamps must be ISO-8601 with a UTC offset (naive times are
rejected with 422) and are normalized to UTC in responses.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/healthz` | Liveness |
| `POST` | `/api/v1/lldp/tables` | Report one switch's complete table |
| `GET` | `/api/v1/lldp/tables` | List stored tables (optional `?switch=`) |
| `GET` | `/api/v1/lldp/tables/{switch}` | Read one stored table |
| `POST` | `/api/v1/verify` | Verify a batch of expected links |
| `GET` | `/docs` | Swagger UI |

Example ingest body (`demo/ingest-sw1.json`):

```json
{
  "switch": "sw1",
  "sampled_at": "2026-11-28T02:00:00Z",
  "neighbors": [
    {"local_port": "Eth1/1", "remote_device": "sw2", "remote_port": "Eth1/1", "ttl": 120}
  ]
}
```

Example verify body (`demo/verify-batch.json`):

```json
{
  "at": "2026-11-28T02:00:30Z",
  "pairs": [
    {"a": {"switch": "sw1", "port": "Eth1/1"}, "b": {"switch": "sw2", "port": "Eth1/1"}}
  ]
}
```

## Run with Docker Compose

```bash
docker compose up --build -d
./demo/run-demo.sh                 # three switches report, then one batch is verified
```

The demo prints one of each verdict:

```
sw1:Eth1/1 <-> sw2:Eth1/1 => ok
sw1:Eth1/2 <-> sw3:Eth1/2 => ok
sw2:Eth1/2 <-> sw3:Eth1/1 => ok
sw1:Eth1/3 <-> sw2:Eth1/4 => conflict
sw2:Eth1/4 <-> sw3:Eth1/3 => pending   (record_expired at both ends, ttl=10, at=+30s)
sw1:Eth1/9 <-> sw2:Eth1/9 => pending   (record_missing)
```

Raw requests, one per switch, if you prefer curl directly:

```bash
curl -X POST localhost:8000/api/v1/lldp/tables -H 'Content-Type: application/json' --data-binary @demo/ingest-sw1.json
curl -X POST localhost:8000/api/v1/lldp/tables -H 'Content-Type: application/json' --data-binary @demo/ingest-sw2.json
curl -X POST localhost:8000/api/v1/lldp/tables -H 'Content-Type: application/json' --data-binary @demo/ingest-sw3.json
curl -X POST localhost:8000/api/v1/verify      -H 'Content-Type: application/json' --data-binary @demo/verify-batch.json
```

## Run without Docker

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## Tests

```bash
pip install -e ".[test]"   # or: pip install "httpx>=0.27,<1" "pytest>=8,<10" "ruff>=0.6"
pytest          # 51 tests: engine rules, store semantics, HTTP contract
ruff check app tests && ruff format --check app tests
```

## Design notes and limits

- **State is in-process memory**, which is why Compose runs exactly one uvicorn
  worker. A restart empties stored tables; switches re-report, and verification
  honestly returns `pending` (`table_missing`) meanwhile. For multi-replica
  deployment the `TableStore` interface would need a shared backend
  (Postgres/Redis).
- TTL is trusted as reported relative to `sampled_at`; clock skew between
  switches shows up as extra `pending`/`record_expired`, never as a false `ok`.
- No authentication/authorization yet; put it behind the management network or
  a gateway.
- Tables are capped at 20,000 records per report to bound memory.

## TODO

- Add a shared persistence backend (and multi-replica deployment) so state
  survives restarts and horizontal scaling.
- Normalize neighbor device identity: allow a per-switch alias map / FQDN vs
  short hostname, so `sw2.example.com` and `sw2` match. Today matching is
  case-insensitive string equality only.
- Add authentication (API key / mTLS), per-switch rate limiting, and retention
  of table history for auditing.
- Accept vendor-specific payload variants (Cisco/Huawei/Arista field names) via
  an adapter layer instead of the canonical schema.
- Surface Prometheus metrics (ingest age, pending/conflict counts) and alert on
  stale tables.
- Run `docker compose up` in CI to build and smoke-test the image (the
  development environment used here had no Docker daemon).
