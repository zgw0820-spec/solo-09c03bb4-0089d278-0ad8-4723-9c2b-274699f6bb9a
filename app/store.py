"""In-memory store of the newest complete LLDP table per switch.

Only one table version per switch is retained.  Verification therefore uses
the latest sample of each switch's table, not a network-wide re-sample, which
is what a manager needs when checking a batch at an arbitrary moment.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

from .models import (
    IngestOut,
    NeighborTableIn,
    NeighborView,
    RecordOut,
    StoredTable,
    TableOut,
)


class TableVersionConflict(Exception):
    """Two different tables claim the same switch and sample time."""


def _normalize_neighbors(report: NeighborTableIn) -> dict[str, NeighborView]:
    return {
        entry.local_port: NeighborView(
            remote_device=entry.remote_device,
            remote_port=entry.remote_port,
            ttl=entry.ttl,
        )
        for entry in report.neighbors
    }


class TableStore:
    """Thread-safe map switch_key -> latest StoredTable.

    ``switch_key`` is the case-folded switch identity.  The stored display name
    keeps the casing of the newest accepted report so responses are stable and
    match the switch's own naming.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tables: dict[str, StoredTable] = {}

    @staticmethod
    def _expired_at_sample(neighbors: dict[str, NeighborView]) -> int:
        return sum(1 for view in neighbors.values() if view.ttl <= 0)

    def ingest(
        self, report: NeighborTableIn, *, now: datetime | None = None
    ) -> IngestOut:
        received_at = (now or datetime.now(UTC)).astimezone(UTC)
        sampled_at = report.sampled_at_utc
        neighbors = _normalize_neighbors(report)
        key = report.switch.casefold()

        with self._lock:
            current = self._tables.get(key)

            if current is not None and sampled_at < current.sampled_at:
                return IngestOut(
                    switch=current.switch,
                    status="stale_ignored",
                    accepted=False,
                    reported_sampled_at=sampled_at,
                    stored_sampled_at=current.sampled_at,
                    reported_record_count=len(neighbors),
                    stored_record_count=len(current.neighbors),
                    expired_at_sample=self._expired_at_sample(neighbors),
                )

            if current is not None and sampled_at == current.sampled_at:
                if neighbors != current.neighbors:
                    raise TableVersionConflict(
                        f"switch {current.switch!r} already has a different table "
                        f"sampled at {sampled_at.isoformat()}"
                    )
                return IngestOut(
                    switch=current.switch,
                    status="duplicate",
                    accepted=True,
                    reported_sampled_at=sampled_at,
                    stored_sampled_at=current.sampled_at,
                    reported_record_count=len(neighbors),
                    stored_record_count=len(current.neighbors),
                    expired_at_sample=self._expired_at_sample(neighbors),
                )

            stored = StoredTable(
                switch=report.switch,
                sampled_at=sampled_at,
                received_at=received_at,
                neighbors=neighbors,
            )
            self._tables[key] = stored
            return IngestOut(
                switch=stored.switch,
                status="stored",
                accepted=True,
                reported_sampled_at=sampled_at,
                stored_sampled_at=stored.sampled_at,
                reported_record_count=len(neighbors),
                stored_record_count=len(stored.neighbors),
                expired_at_sample=self._expired_at_sample(neighbors),
            )

    def snapshot(self) -> list[StoredTable]:
        """Deep-copy every stored table so callers get one frozen view."""
        with self._lock:
            tables = [table.model_copy(deep=True) for table in self._tables.values()]
        return sorted(tables, key=lambda table: table.switch.casefold())

    def get(self, switch: str) -> StoredTable | None:
        with self._lock:
            table = self._tables.get(switch.casefold())
            return table.model_copy(deep=True) if table else None

    def clear(self) -> None:
        with self._lock:
            self._tables.clear()


def table_to_out(table: StoredTable) -> TableOut:
    records = [
        RecordOut(
            local_port=port,
            remote_device=view.remote_device,
            remote_port=view.remote_port,
            ttl=view.ttl,
            expires_at=table.sampled_at + timedelta(seconds=view.ttl),
        )
        for port, view in sorted(table.neighbors.items())
    ]
    return TableOut(
        switch=table.switch,
        sampled_at=table.sampled_at,
        received_at=table.received_at,
        record_count=len(records),
        records=records,
    )


# Process-wide singleton used by the HTTP layer.  Tests construct their own
# TableStore where isolation matters.
store = TableStore()
