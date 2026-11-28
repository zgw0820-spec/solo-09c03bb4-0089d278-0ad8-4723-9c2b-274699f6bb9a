"""FastAPI application exposing LLDP table ingest and link verification."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse

from . import __version__
from .models import (
    IngestOut,
    LoopFindIn,
    LoopFindOut,
    NeighborTableIn,
    SnapshotOut,
    TableOut,
    VerifyBatchIn,
    VerifyBatchOut,
)
from .store import TableVersionConflict, store, table_to_out
from .trace import find_loop
from .verify import verify_batch

app = FastAPI(
    title="LLDP Direct-Link Verifier",
    version=__version__,
    description=(
        "Collects complete LLDP neighbor tables from switches, verifies "
        "expected direct links, and traces possible VLAN loops against one "
        "pinned snapshot and one instant."
    ),
)


@app.exception_handler(TableVersionConflict)
async def _version_conflict(
    _request: Request, exc: TableVersionConflict
) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT, content={"detail": str(exc)}
    )


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok", "version": __version__}


@app.post(
    "/api/v1/lldp/tables",
    response_model=IngestOut,
    summary="Report a switch's complete LLDP neighbor table",
    responses={
        200: {"description": "Report accepted, duplicate, or ignored as stale"},
        409: {"description": "Same sample time already holds a different table"},
        422: {"description": "Malformed table"},
    },
)
async def ingest_table(report: NeighborTableIn) -> IngestOut:
    return store.ingest(report)


@app.get(
    "/api/v1/lldp/tables",
    response_model=SnapshotOut,
    summary="List the stored table per switch",
)
async def list_tables(
    switch: str | None = Query(default=None, description="Filter by switch identity"),
) -> SnapshotOut:
    tables = store.snapshot()
    if switch is not None:
        wanted = switch.casefold()
        tables = [table for table in tables if table.switch.casefold() == wanted]
    return SnapshotOut(
        as_of=datetime.now(UTC),
        tables=[table_to_out(table) for table in tables],
    )


@app.get(
    "/api/v1/lldp/tables/{switch}",
    response_model=TableOut,
    summary="Read one switch's stored table",
    responses={404: {"description": "No table for that switch"}},
)
async def get_table(switch: str) -> TableOut:
    table = store.get(switch)
    if table is None:
        raise HTTPException(
            status_code=404, detail=f"no table stored for switch {switch!r}"
        )
    return table_to_out(table)


@app.post(
    "/api/v1/verify",
    response_model=VerifyBatchOut,
    summary="Verify a batch of expected direct links",
    description=(
        "All pairs use the same stored table snapshot and the same evaluation "
        "instant.  Each pair returns ok, conflict, or pending, together with "
        "the evidence, related ports, and table sample times."
    ),
)
async def verify(request: VerifyBatchIn) -> VerifyBatchOut:
    # Pin the instant and the tables once, before any per-pair work, so every
    # pair in the batch is judged against the same evidence and the same clock.
    snapshot_taken_at = datetime.now(UTC)
    at = request.at_utc or snapshot_taken_at
    tables = store.snapshot()
    return verify_batch(request.pairs, tables, at, snapshot_taken_at=snapshot_taken_at)


@app.post(
    "/api/v1/trace/loop",
    response_model=LoopFindOut,
    summary="Trace a possible VLAN loop back from two ports of one switch",
    description=(
        "Uses one stored-table snapshot and one evaluation instant.  Only "
        "forwarding ports are traversed; tagged frames need the VLAN allowed at "
        "both ends, untagged frames join both ends' untagged VLANs (numbers may "
        "differ).  A loop must leave and re-enter the start switch on different "
        "ports carrying the same VLAN.  Fully two-way-evidenced loops are "
        "preferred; a loop with one-way advertisements is returned as "
        "needs_review naming the end that never advertised; otherwise no_loop."
    ),
    responses={422: {"description": "Malformed request"}},
)
async def trace_loop(request: LoopFindIn) -> LoopFindOut:
    snapshot_taken_at = datetime.now(UTC)
    at = request.at_utc or snapshot_taken_at
    tables = store.snapshot()
    return find_loop(request, tables, at, snapshot_taken_at=snapshot_taken_at)
