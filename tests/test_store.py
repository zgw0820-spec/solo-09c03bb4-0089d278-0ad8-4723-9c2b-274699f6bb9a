"""Store- and wire-contract-level tests that do not need the HTTP layer."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app.models import (
    NeighborEntryIn,
    NeighborTableIn,
    PairIn,
    PortRef,
    parse_instant,
)
from app.store import TableStore, TableVersionConflict, table_to_out

T0 = datetime(2026, 11, 28, 10, 0, 0, tzinfo=UTC)


def report(switch: str, sampled_at: datetime, ports: list[str]) -> NeighborTableIn:
    return NeighborTableIn(
        switch=switch,
        sampled_at=sampled_at.isoformat(),
        neighbors=[
            NeighborEntryIn(
                local_port=port, remote_device="peer", remote_port="Eth1/1", ttl=120
            )
            for port in ports
        ],
    )


def test_parse_instant_normalizes_offsets() -> None:
    handled = parse_instant("2026-11-28T10:00:00+08:00")
    assert handled == datetime(2026, 11, 28, 2, 0, 0, tzinfo=UTC)
    assert parse_instant("2026-11-28T10:00:00Z").tzinfo is UTC


@pytest.mark.parametrize(
    "value",
    ["2026-11-28T10:00:00", "not-a-time", "", "2026-11-28T10:00:00Zjunk"],
)
def test_parse_instant_rejects_bad_values(value: str) -> None:
    with pytest.raises(ValueError):
        parse_instant(value)


def test_ttl_rejects_bool_and_negative() -> None:
    with pytest.raises(ValidationError):
        NeighborEntryIn(local_port="A", remote_device="B", remote_port="C", ttl=True)
    with pytest.raises(ValidationError):
        NeighborEntryIn(local_port="A", remote_device="B", remote_port="C", ttl=-5)


def test_duplicate_ports_rejected_case_insensitively() -> None:
    with pytest.raises(ValidationError):
        NeighborTableIn(
            switch="sw",
            sampled_at=T0.isoformat(),
            neighbors=[
                NeighborEntryIn(
                    local_port="Eth1/1", remote_device="a", remote_port="p", ttl=1
                ),
                NeighborEntryIn(
                    local_port="eth1/1", remote_device="b", remote_port="q", ttl=1
                ),
            ],
        )


def test_blank_identifiers_rejected() -> None:
    with pytest.raises(ValidationError):
        NeighborEntryIn(local_port="   ", remote_device="a", remote_port="p", ttl=1)


def test_pair_rejects_identical_endpoints() -> None:
    with pytest.raises(ValidationError):
        PairIn(
            a=PortRef(switch="sw", port="Eth1/1"),
            b=PortRef(switch="SW", port="eth1/1"),
        )


def test_store_keeps_only_newest_and_reports_counts() -> None:
    store = TableStore()
    first = store.ingest(report("sw", T0, ["Eth1/1"]))
    second = store.ingest(report("sw", T0 + timedelta(seconds=5), ["Eth1/1", "Eth1/2"]))
    assert first.status == "stored"
    assert second.status == "stored"
    assert second.stored_record_count == 2
    assert store.get("SW").neighbors.keys() == {"Eth1/1", "Eth1/2"}


def test_store_ignores_stale_and_labels_it() -> None:
    store = TableStore()
    store.ingest(report("sw", T0, ["Eth1/1"]))
    stale = store.ingest(report("sw", T0 - timedelta(seconds=1), ["Eth1/9"]))
    assert stale.status == "stale_ignored"
    assert stale.accepted is False
    assert stale.stored_sampled_at == T0


def test_store_same_sample_conflicting_content_raises() -> None:
    store = TableStore()
    store.ingest(report("sw", T0, ["Eth1/1"]))
    with pytest.raises(TableVersionConflict):
        store.ingest(report("sw", T0, ["Eth1/2"]))


def test_store_counts_zero_ttl_at_sample() -> None:
    store = TableStore()
    out = store.ingest(
        NeighborTableIn(
            switch="sw",
            sampled_at=T0.isoformat(),
            neighbors=[
                NeighborEntryIn(
                    local_port="Eth1/1", remote_device="a", remote_port="p", ttl=0
                )
            ],
        )
    )
    assert out.expired_at_sample == 1


def test_table_to_out_exposes_expiry() -> None:
    store = TableStore()
    store.ingest(report("sw", T0, ["Eth1/1"]))
    out = table_to_out(store.get("sw"))
    assert out.record_count == 1
    assert out.records[0].expires_at == T0 + timedelta(seconds=120)


def test_snapshot_is_a_deep_copy() -> None:
    store = TableStore()
    store.ingest(report("sw", T0, ["Eth1/1"]))
    snapshot = store.snapshot()
    snapshot[0].neighbors["Eth1/1"].ttl = 1
    assert store.get("sw").neighbors["Eth1/1"].ttl == 120
