"""Unit tests for the verification engine, independent of HTTP."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.models import (
    NeighborEntryIn,
    NeighborTableIn,
    PairIn,
    PortRef,
)
from app.store import TableStore
from app.verify import verify_batch

T0 = datetime(2026, 11, 28, 10, 0, 0, tzinfo=UTC)


def table(switch: str, sampled_at: datetime, entries: list[tuple[str, str, str, int]]):
    return NeighborTableIn(
        switch=switch,
        sampled_at=sampled_at.isoformat(),
        neighbors=[
            NeighborEntryIn(
                local_port=port, remote_device=device, remote_port=remote_port, ttl=ttl
            )
            for port, device, remote_port, ttl in entries
        ],
    )


def pair(a: tuple[str, str], b: tuple[str, str]) -> PairIn:
    return PairIn(a=PortRef(switch=a[0], port=a[1]), b=PortRef(switch=b[0], port=b[1]))


def store_with(*reports: NeighborTableIn) -> TableStore:
    store = TableStore()
    for report in reports:
        store.ingest(report)
    return store


def two_way_store(sampled_at: datetime = T0, ttl: int = 120) -> TableStore:
    return store_with(
        table("sw-a", sampled_at, [("Eth1/1", "sw-b", "Eth1/2", ttl)]),
        table("sw-b", sampled_at, [("Eth1/2", "sw-a", "Eth1/1", ttl)]),
    )


def test_bidirectional_pair_passes() -> None:
    store = two_way_store()
    out = verify_batch(
        [pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/2"))], store.snapshot(), T0
    )
    result = out.results[0]
    assert result.status == "ok"
    assert result.reasons == []
    assert result.conflicts == []
    assert result.a_evidence.report.remote_device == "sw-b"
    assert result.b_evidence.report.remote_device == "sw-a"
    assert result.related_ports == [
        PortRef(switch="sw-a", port="Eth1/1"),
        PortRef(switch="sw-b", port="Eth1/2"),
    ]
    assert [(p.switch, p.sampled_at) for p in result.samples] == [
        ("sw-a", T0),
        ("sw-b", T0),
    ]


def test_one_direction_only_is_pending() -> None:
    store = store_with(table("sw-a", T0, [("Eth1/1", "sw-b", "Eth1/2", 120)]))
    out = verify_batch(
        [pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/2"))], store.snapshot(), T0
    )
    result = out.results[0]
    assert result.status == "pending"
    assert {reason.code for reason in result.reasons} == {"table_missing"}
    assert result.reasons[0].switch == "sw-b"


def test_missing_reciprocal_record_is_pending() -> None:
    store = store_with(
        table("sw-a", T0, [("Eth1/1", "sw-b", "Eth1/2", 120)]),
        table("sw-b", T0, []),
    )
    out = verify_batch(
        [pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/2"))], store.snapshot(), T0
    )
    result = out.results[0]
    assert result.status == "pending"
    assert result.reasons[0].code == "record_missing"
    assert result.reasons[0].switch == "sw-b"


def test_expired_record_is_not_evidence() -> None:
    store = store_with(
        table("sw-a", T0, [("Eth1/1", "sw-b", "Eth1/2", 30)]),
        table("sw-b", T0, [("Eth1/2", "sw-a", "Eth1/1", 30)]),
    )
    at = T0 + timedelta(seconds=30)  # expires_at is T0+30; strictly elapsed => invalid
    out = verify_batch(
        [pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/2"))], store.snapshot(), at
    )
    result = out.results[0]
    assert result.status == "pending"
    assert {reason.code for reason in result.reasons} == {"record_expired"}


def test_record_still_valid_just_before_expiry() -> None:
    store = two_way_store(ttl=30)
    at = T0 + timedelta(seconds=29)
    out = verify_batch(
        [pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/2"))], store.snapshot(), at
    )
    assert out.results[0].status == "ok"


def test_endpoint_pointing_at_third_port_is_conflict() -> None:
    store = store_with(
        table(
            "sw-a",
            T0,
            [
                ("Eth1/1", "sw-b", "Eth1/2", 120),
                ("Eth1/2", "sw-b", "Eth1/2", 120),  # third port on the expected peer
            ],
        ),
        table("sw-b", T0, [("Eth1/2", "sw-a", "Eth1/1", 120)]),
    )
    out = verify_batch(
        [pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/2"))], store.snapshot(), T0
    )
    result = out.results[0]
    assert result.status == "conflict"
    assert {c.kind for c in result.conflicts} == {"third_port_reports_endpoint"}
    assert PortRef(switch="sw-a", port="Eth1/2") in result.related_ports
    assert result.conflicts[0].observed.local_port == "Eth1/2"
    assert "sw-a:Eth1/2" in result.conflicts[0].message


def test_expected_endpoint_itself_reports_someone_else_is_conflict() -> None:
    store = store_with(
        table("sw-a", T0, [("Eth1/1", "sw-c", "Eth9", 120)]),
        table("sw-b", T0, [("Eth1/2", "sw-a", "Eth1/1", 120)]),
        table("sw-c", T0, [("Eth9", "sw-a", "Eth1/1", 120)]),
    )
    out = verify_batch(
        [pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/2"))], store.snapshot(), T0
    )
    result = out.results[0]
    assert result.status == "conflict"
    assert result.conflicts[0].kind == "endpoint_reports_other_peer"
    assert result.conflicts[0].observed.remote_device == "sw-c"
    assert "sw-c:Eth9" in result.conflicts[0].message


def test_conflict_outranks_missing_table() -> None:
    store = store_with(table("sw-a", T0, [("Eth1/1", "sw-c", "Eth9", 120)]))
    out = verify_batch(
        [pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/2"))], store.snapshot(), T0
    )
    result = out.results[0]
    assert result.status == "conflict"
    assert result.reasons == []


def test_expected_peer_pairing_is_not_conflict() -> None:
    store = two_way_store()
    # Reversed endpoint order in the batch must still pass.
    out = verify_batch(
        [pair(("sw-b", "Eth1/2"), ("sw-a", "Eth1/1"))], store.snapshot(), T0
    )
    assert out.results[0].status == "ok"


def test_newest_table_wins_and_ttl_restarts_at_sample() -> None:
    store = store_with(
        table("sw-a", T0, [("Eth1/1", "sw-b", "Eth1/2", 120)]),
        table("sw-a", T0 + timedelta(seconds=100), [("Eth1/1", "sw-b", "Eth1/2", 30)]),
        table("sw-b", T0, [("Eth1/2", "sw-a", "Eth1/1", 300)]),
    )
    # sw-a's newest sample is T0+100; at T0+120 its TTL is fine (expires T0+130).
    at = T0 + timedelta(seconds=120)
    out = verify_batch(
        [pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/2"))], store.snapshot(), at
    )
    result = out.results[0]
    assert result.status == "ok"
    assert ("sw-a", T0 + timedelta(seconds=100)) in [
        (pin.switch, pin.sampled_at) for pin in result.samples
    ]
    # At T0+131 the fresh sample has expired while the stale one would have
    # looked fine; only the newest table counts.
    later = T0 + timedelta(seconds=131)
    out2 = verify_batch(
        [pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/2"))], store.snapshot(), later
    )
    assert out2.results[0].status == "pending"
    assert out2.results[0].reasons[0].code == "record_expired"


def test_empty_newest_table_replaces_old_evidence() -> None:
    store = store_with(
        table("sw-a", T0, [("Eth1/1", "sw-b", "Eth1/2", 600)]),
        table("sw-a", T0 + timedelta(seconds=10), []),
        table("sw-b", T0, [("Eth1/2", "sw-a", "Eth1/1", 600)]),
    )
    at = T0 + timedelta(seconds=20)
    out = verify_batch(
        [pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/2"))], store.snapshot(), at
    )
    assert out.results[0].status == "pending"
    assert out.results[0].a_evidence.report is None


def test_table_sampled_after_evaluation_instant_is_unusable() -> None:
    store = two_way_store()
    at = T0 - timedelta(seconds=1)
    out = verify_batch(
        [pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/2"))], store.snapshot(), at
    )
    result = out.results[0]
    assert result.status == "pending"
    assert {reason.code for reason in result.reasons} == {"sample_after_evaluation"}
    assert result.a_evidence.table_usable is False


def test_batch_uses_one_instant_for_all_pairs() -> None:
    store = store_with(
        table("sw-a", T0, [("Eth1/1", "sw-b", "Eth1/2", 60)]),
        table("sw-b", T0, [("Eth1/2", "sw-a", "Eth1/1", 60)]),
        table("sw-c", T0, [("Eth1/1", "sw-d", "Eth1/1", 60)]),
        table("sw-d", T0, [("Eth1/1", "sw-c", "Eth1/1", 60)]),
    )
    batch = [
        pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/2")),
        pair(("sw-c", "Eth1/1"), ("sw-d", "Eth1/1")),
    ]
    at = T0 + timedelta(seconds=59)
    out = verify_batch(batch, store.snapshot(), at)
    assert [r.status for r in out.results] == ["ok", "ok"]
    later = T0 + timedelta(seconds=61)
    out2 = verify_batch(batch, store.snapshot(), later)
    assert [r.status for r in out2.results] == ["pending", "pending"]


def test_switch_and_port_names_match_case_insensitively() -> None:
    store = store_with(
        table("SW-A", T0, [("Eth1/1", "sw-b", "Eth1/2", 120)]),
        table("SW-B", T0, [("Eth1/2", "SW-A", "Eth1/1", 120)]),
    )
    exact = verify_batch(
        [pair(("SW-A", "Eth1/1"), ("SW-B", "Eth1/2"))], store.snapshot(), T0
    )
    assert exact.results[0].status == "ok"
    # Different casing names the same physical port, not a third one.
    lower = verify_batch(
        [pair(("sw-a", "eth1/1"), ("sw-b", "eth1/2"))], store.snapshot(), T0
    )
    assert lower.results[0].status == "ok"
    assert lower.results[0].a_evidence.switch == "SW-A"


def test_pending_reasons_cover_both_endpoints() -> None:
    store = store_with(table("sw-a", T0, []), table("sw-b", T0, []))
    out = verify_batch(
        [pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/2"))], store.snapshot(), T0
    )
    result = out.results[0]
    assert result.status == "pending"
    assert {(r.switch, r.port) for r in result.reasons} == {
        ("sw-a", "Eth1/1"),
        ("sw-b", "Eth1/2"),
    }


def test_duplicate_ports_across_pairs_are_independent() -> None:
    store = two_way_store()
    batch = [
        pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/2")),
        pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/3")),
    ]
    out = verify_batch(batch, store.snapshot(), T0)
    assert out.results[0].status == "ok"
    assert out.results[1].status == "conflict"
    conflict = out.results[1].conflicts[0]
    assert conflict.observed.local_port == "Eth1/1"


def test_third_port_on_peer_switch_is_conflict() -> None:
    store = store_with(
        table("sw-a", T0, [("Eth1/1", "sw-b", "Eth1/2", 120)]),
        table(
            "sw-b",
            T0,
            [
                ("Eth1/2", "sw-a", "Eth1/1", 120),
                ("Eth1/9", "sw-a", "Eth1/1", 120),  # same switch as peer, wrong port
            ],
        ),
    )
    out = verify_batch(
        [pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/2"))], store.snapshot(), T0
    )
    result = out.results[0]
    assert result.status == "conflict"
    assert result.conflicts[0].kind == "third_port_reports_endpoint"
    assert result.conflicts[0].observed.local_port == "Eth1/9"
    assert PortRef(switch="sw-b", port="Eth1/9") in result.related_ports


def test_conflict_from_switch_outside_the_pair_carries_its_sample() -> None:
    store = store_with(
        table("sw-a", T0, [("Eth1/1", "sw-b", "Eth1/2", 120)]),
        table("sw-b", T0, [("Eth1/2", "sw-a", "Eth1/1", 120)]),
        table("sw-c", T0 + timedelta(seconds=5), [("Eth7/7", "sw-a", "Eth1/1", 120)]),
    )
    at = T0 + timedelta(seconds=10)
    out = verify_batch(
        [pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/2"))], store.snapshot(), at
    )
    result = out.results[0]
    assert result.status == "conflict"
    assert ("sw-c", T0 + timedelta(seconds=5)) in [
        (pin.switch, pin.sampled_at) for pin in result.samples
    ]
    assert PortRef(switch="sw-c", port="Eth7/7") in result.related_ports


def test_invalid_record_on_third_port_does_not_conflict() -> None:
    store = store_with(
        table("sw-a", T0, [("Eth1/1", "sw-b", "Eth1/2", 120)]),
        table("sw-b", T0, [("Eth1/2", "sw-a", "Eth1/1", 120)]),
        table("sw-c", T0, [("Eth7/7", "sw-a", "Eth1/1", 5)]),
    )
    at = T0 + timedelta(seconds=10)  # sw-c record has expired
    out = verify_batch(
        [pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/2"))], store.snapshot(), at
    )
    assert out.results[0].status == "ok"


def test_single_valid_record_with_dead_peer_table_is_pending_not_conflict() -> None:
    store = store_with(table("sw-a", T0, [("Eth1/1", "sw-b", "Eth1/2", 120)]))
    out = verify_batch(
        [pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/2"))], store.snapshot(), T0
    )
    result = out.results[0]
    assert result.status == "pending"
    assert result.reasons[0].code == "table_missing"
    assert result.reasons[0].switch == "sw-b"


def test_same_third_port_link_reported_once_per_pair() -> None:
    # sw-a:Eth1/1 -> sw-c:Eth1/1 and sw-c:Eth1/1 -> sw-a:Eth1/1 are the same
    # physical link; it must appear once, not twice.
    store = store_with(
        table("sw-a", T0, [("Eth1/1", "sw-c", "Eth1/1", 120)]),
        table("sw-c", T0, [("Eth1/1", "sw-a", "Eth1/1", 120)]),
    )
    out = verify_batch(
        [pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/2"))], store.snapshot(), T0
    )
    conflicts = out.results[0].conflicts
    assert len(conflicts) == 1
    assert conflicts[0].kind == "endpoint_reports_other_peer"
    assert conflicts[0].third_port == PortRef(switch="sw-c", port="Eth1/1")
    assert PortRef(switch="sw-c", port="Eth1/1") in out.results[0].related_ports


def test_distinct_third_ports_reported_separately() -> None:
    store = store_with(
        table("sw-a", T0, [("Eth1/1", "sw-c", "Eth1/1", 120)]),
        table("sw-c", T0, [("Eth1/1", "sw-a", "Eth1/1", 120)]),
        table("sw-d", T0, [("Eth2/2", "sw-a", "Eth1/1", 120)]),
    )
    out = verify_batch(
        [pair(("sw-a", "Eth1/1"), ("sw-b", "Eth1/2"))], store.snapshot(), T0
    )
    conflicts = out.results[0].conflicts
    assert len(conflicts) == 2
    thirds = {(c.third_port.switch, c.third_port.port) for c in conflicts}
    assert thirds == {("sw-c", "Eth1/1"), ("sw-d", "Eth2/2")}
    related = {(p.switch, p.port) for p in out.results[0].related_ports}
    assert {("sw-c", "Eth1/1"), ("sw-d", "Eth2/2")} <= related
