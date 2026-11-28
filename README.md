# LLDP Direct-Link Verifier

FastAPI service that collects complete LLDP neighbor tables from switches and
answers two questions a NOC asks:

- **Are both ends of each expected link really plugged into each other?**
  (`POST /api/v1/verify`)
- **After a broadcast storm, through which ports does a VLAN loop back to its
  original VLAN?** (`POST /api/v1/trace/loop`)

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

## VLAN loop tracing

`POST /api/v1/trace/loop` takes one start switch, the original VLAN, and the
in-scope ports with their forwarding/blocking state plus VLAN configuration:

```json
{
  "start_switch": "sw1",
  "vlan": 30,
  "at": "2026-11-28T02:05:30Z",
  "ports": [
    {"switch": "sw1", "port": "Eth1/1", "state": "forwarding",
     "untagged_vlan": 30, "tagged_vlans": []},
    {"switch": "sw2", "port": "Eth1/2", "state": "forwarding",
     "untagged_vlan": null, "tagged_vlans": [30]}
  ]
}
```

`untagged_vlan` is nullable (a pure trunk has no native VLAN); `tagged_vlans`
is the list of allowed 802.1Q tags. VLAN IDs 1–4094 are accepted.

Each request pins **one LLDP snapshot and one instant**, then builds the link
graph with the verifier's rules unchanged:

- Expired records and tables sampled after the instant are not evidence.
- A link is discarded by the **same conflict rule** as `/verify`: an endpoint
  whose own valid record names a different peer, or a third port claiming an
  endpoint, excludes the link. A record that supports the link from either end
  is evidence, not a conflict.
- **Both ends of every traversed link must be forwarding.**
- A **tagged** frame crosses a link only if both ends list that VLAN in
  `tagged_vlans`.
- An **untagged** frame crosses a link only if both ends have an untagged VLAN.
  The numbers may differ: the frame is rewritten to the far end's number, so
  each hop reports each end's own local VLAN.
- A loop must leave the start switch on one forwarding port and come back
  through a **different** forwarding port of it, in the original VLAN. Ports on
  the same switch bridge the VLAN (including access-untagged to trunk-tagged).

The answer is one of:

| status | meaning |
| --- | --- |
| `loop_found` | a closed path where **every** link is advertised by both ends |
| `needs_review` | a closed path exists but some link is advertised by only one end; `missing_evidence` names the silent end(s) and says why |
| `no_loop` | no closed path in this evidence (`"no loop"` in the message) |

Fully two-way paths are preferred over shorter one-way ones. The response gives
the chosen path hop by hop: source/destination switch and port, the VLAN on
each end, whether the frame was tagged, and the advertisement evidence.
`scope` reports how many links were claimed, conflicting, blocked, out of
scope, and usable, so a `no_loop` answer is auditable. Ports not listed in
`ports` are outside the scope and links to them are not followed (counted in
`scope.out_of_scope_links`).

## API

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/healthz` | Liveness |
| `POST` | `/api/v1/lldp/tables` | Report one switch's complete table |
| `GET` | `/api/v1/lldp/tables` | List stored tables (optional `?switch=`) |
| `GET` | `/api/v1/lldp/tables/{switch}` | Read one stored table |
| `POST` | `/api/v1/verify` | Verify a batch of expected links |
| `POST` | `/api/v1/trace/loop` | Trace a VLAN loop back to the start switch |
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

### Try the loop tracer

`./demo/run-demo.sh` also runs these. To do it by hand, load the trace fixture
then post each scenario (the fixture's sample time is `02:05:00Z`, evaluated at
`02:05:30Z`, so the TTLs are live):

```bash
for sw in 1 2 3; do
  curl -fsS -X POST localhost:8000/api/v1/lldp/tables \
    -H 'Content-Type: application/json' \
    --data-binary @demo/trace-ingest-sw${sw}.json
done

# A real loop: sw1:Eth1/1 -untagged-> sw2:Eth1/1, sw2:Eth1/2 -tagged VLAN 30->
# sw3:Eth1/1, sw3:Eth1/2 -untagged-> sw1:Eth1/2.
curl -fsS -X POST localhost:8000/api/v1/trace/loop \
  -H 'Content-Type: application/json' --data-binary @demo/trace-loop.json

# Same evidence but sw2 never advertises sw1:Eth10 -> needs_review naming sw2:Eth10.
curl -fsS -X POST localhost:8000/api/v1/trace/loop \
  -H 'Content-Type: application/json' --data-binary @demo/trace-loop-review.json

# The start switch's return port is blocking -> no_loop.
curl -fsS -X POST localhost:8000/api/v1/trace/loop \
  -H 'Content-Type: application/json' --data-binary @demo/trace-loop-none.json
```

The demo prints, for the found loop:

```
status: loop_found  vlan 30
closed path over 3 link(s) leaving Eth1/1 and returning through Eth1/2; every link is advertised by both ends
  1. sw1:Eth1/1 vlan 30 -> sw2:Eth1/1 vlan 30  tagged=False evidence=bidirectional
  2. sw2:Eth1/2 vlan 30 -> sw3:Eth1/1 vlan 30  tagged=True evidence=bidirectional
  3. sw3:Eth1/2 vlan 30 -> sw1:Eth1/2 vlan 30  tagged=False evidence=bidirectional
```

and for the one-way case:

```
status: needs_review  vlan 30
closed path leaving Eth10 and returning through Eth11 exists, but some link is advertised by only one end; cannot confirm these ends: sw2:Eth10
  1. sw1:Eth10 vlan 30 -> sw2:Eth10 vlan 30  tagged=False evidence=unidirectional  missing=sw2:Eth10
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
pytest          # 74 tests: engine rules, loop tracing, store semantics, HTTP contract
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
- Loop tracing reports **one** loop: the cheapest by (one-way links, hops,
  stable names). When a storm has several loops it names one representative
  path, not every cycle.
- `scope` is a hard boundary: a link whose far end was not in `ports` cannot be
  followed because its forwarding state is unknown. Report the full affected
  footprint, or the tracer may answer `no_loop` (`scope.out_of_scope_links`
  shows what was dropped).
- The port-state and VLAN data is supplied with the request, not read from the
  switches; the service doesn't poll STP or run SNMP/NETCONF.
- Loop search is a Dijkstra over `(port, VLAN)`; scope is capped at 20,000
  ports per request, which is ample for one VLAN's footprint.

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
- Loop tracer follow-ups: enumerate all loops (not just the cheapest), accept
  the port state/VLAN scope from a device inventory instead of the request, and
  model MSTP instances / per-VLAN STP state rather than one global
  forwarding/blocking flag per port.
