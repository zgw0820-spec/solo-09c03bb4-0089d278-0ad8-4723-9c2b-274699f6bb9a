"""Engine tests for VLAN loop tracing, independent of HTTP."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.models import (
    LoopFindIn,
    NeighborEntryIn,
    NeighborTableIn,
    PortConfigIn,
)
from app.store import TableStore
from app.trace import find_loop

T0 = datetime(2026, 11, 28, 10, 0, 0, tzinfo=UTC)


@dataclass(frozen=True)
class Link:
    """One advertised physical link; ``one_way`` names the silent end, if any."""

    a: tuple[str, str]
    b: tuple[str, str]
    ttl: int = 120
    sampled_at: datetime = T0
    one_way: str | None = None  # "a" or "b": that end has no record for the link


def table(
    switch: str, sampled_at: datetime, entries: list[tuple[str, str, str, int]]
) -> NeighborTableIn:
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


def store_with(*links: Link) -> TableStore:
    """Ingest one complete table per (switch, sampled_at), as a switch would."""
    entries: dict[tuple[str, datetime], list[tuple[str, str, str, int]]] = {}
    for link in links:
        for side, here, there in (("a", link.a, link.b), ("b", link.b, link.a)):
            if link.one_way == side:
                entries.setdefault((here[0], link.sampled_at), [])
                continue
            entries.setdefault((here[0], link.sampled_at), []).append(
                (here[1], there[0], there[1], link.ttl)
            )
    store = TableStore()
    for (switch, sampled_at), records in sorted(entries.items()):
        store.ingest(table(switch, sampled_at, records))
    return store


def port(
    switch: str,
    name: str,
    *,
    state: str = "forwarding",
    untagged: int | None = 10,
    tagged: list[int] | None = None,
) -> PortConfigIn:
    return PortConfigIn(
        switch=switch,
        port=name,
        state=state,  # type: ignore[arg-type]
        untagged_vlan=untagged,
        tagged_vlans=tagged or [],
    )


def trace(
    store: TableStore,
    ports: list[PortConfigIn],
    *,
    start: str = "sw-a",
    vlan: int = 10,
    at: datetime = T0,
):
    request = LoopFindIn(start_switch=start, vlan=vlan, ports=ports)
    return find_loop(request, store.snapshot(), at)


def triangle_links() -> list[Link]:
    return [
        Link(("sw-a", "Eth1/1"), ("sw-b", "Eth1/1")),
        Link(("sw-b", "Eth1/2"), ("sw-c", "Eth1/1")),
        Link(("sw-c", "Eth1/2"), ("sw-a", "Eth1/2")),
    ]


def triangle_ports() -> list[PortConfigIn]:
    return [
        port("sw-a", "Eth1/1"),
        port("sw-a", "Eth1/2"),
        port("sw-b", "Eth1/1"),
        port("sw-b", "Eth1/2"),
        port("sw-c", "Eth1/1"),
        port("sw-c", "Eth1/2"),
    ]


def test_simple_three_switch_loop_is_found_with_every_hop() -> None:
    out = trace(store_with(*triangle_links()), triangle_ports())
    assert out.status == "loop_found"
    assert out.loop is not None
    assert out.loop.all_bidirectional is True
    assert out.loop.one_way_hop_count == 0
    assert out.loop.start_port.switch == "sw-a"
    assert {out.loop.start_port.port, out.loop.end_port.port} == {"Eth1/1", "Eth1/2"}
    assert [hop.number for hop in out.loop.hops] == [1, 2, 3]
    seen = {
        (
            hop.source.switch,
            hop.source.port,
            hop.destination.switch,
            hop.destination.port,
        )
        for hop in out.loop.hops
    }
    assert seen == {
        ("sw-a", "Eth1/1", "sw-b", "Eth1/1"),
        ("sw-b", "Eth1/2", "sw-c", "Eth1/1"),
        ("sw-c", "Eth1/2", "sw-a", "Eth1/2"),
    }
    for hop in out.loop.hops:
        assert hop.evidence == "bidirectional"
        assert hop.tagged is False
        assert hop.source.vlan == hop.destination.vlan == 10
        assert hop.source.state == hop.destination.state == "forwarding"
        assert hop.missing_ends == []
    assert out.scope.bidirectional_links == 3
    assert out.scope.eligible_start_ports == 2


def test_closed_path_back_to_the_same_port_is_not_a_loop() -> None:
    # sw-a has only one VLAN 10 port; Eth1/2 is on VLAN 20, so there is no
    # second port to return through even though the other switches form a cycle.
    links = [
        Link(("sw-a", "Eth1/1"), ("sw-b", "Eth1/1")),
        Link(("sw-b", "Eth1/2"), ("sw-c", "Eth1/1")),
        Link(("sw-c", "Eth1/2"), ("sw-b", "Eth1/3")),
    ]
    ports = [
        port("sw-a", "Eth1/1"),
        port("sw-a", "Eth1/2", untagged=20),
        port("sw-b", "Eth1/1"),
        port("sw-b", "Eth1/2"),
        port("sw-b", "Eth1/3"),
        port("sw-c", "Eth1/1"),
        port("sw-c", "Eth1/2"),
    ]
    out = trace(store_with(*links), ports)
    assert out.status == "no_loop"
    assert out.loop is None
    assert out.scope.eligible_start_ports == 1
    assert "distinct ports" in out.message


def test_two_way_loop_preferred_over_shorter_one_way_loop() -> None:
    # Loop 1 via sw-d is 2 hops but sw-a never advertises sw-d:Eth1/1.
    # Loop 2 via sw-b and sw-c is 3 hops and advertised by both ends everywhere;
    # the fully evidenced path must win despite being longer.
    links = [
        Link(("sw-a", "Eth1/1"), ("sw-d", "Eth1/1"), one_way="a"),
        Link(("sw-d", "Eth1/2"), ("sw-a", "Eth1/2")),
        Link(("sw-a", "Eth1/3"), ("sw-b", "Eth1/1")),
        Link(("sw-b", "Eth1/2"), ("sw-c", "Eth1/3")),
        Link(("sw-c", "Eth1/4"), ("sw-a", "Eth1/4")),
    ]
    ports = [
        port("sw-a", "Eth1/1"),
        port("sw-a", "Eth1/2"),
        port("sw-a", "Eth1/3"),
        port("sw-a", "Eth1/4"),
        port("sw-b", "Eth1/1"),
        port("sw-b", "Eth1/2"),
        port("sw-c", "Eth1/3"),
        port("sw-c", "Eth1/4"),
        port("sw-d", "Eth1/1"),
        port("sw-d", "Eth1/2"),
    ]
    out = trace(store_with(*links), ports)
    assert out.status == "loop_found"
    assert out.loop is not None
    assert out.loop.all_bidirectional is True
    assert len(out.loop.hops) == 3
    assert {hop.source.switch for hop in out.loop.hops} == {"sw-a", "sw-b", "sw-c"}
    assert out.scope.unidirectional_links == 1


def test_one_way_advertisement_yields_needs_review_naming_the_missing_end() -> None:
    # Only the direct two-hop loop exists, and sw-b:Eth1/1 never advertises
    # sw-a:Eth1/1 while sw-a's record points at sw-b:Eth1/1.
    links = [
        Link(("sw-a", "Eth1/1"), ("sw-b", "Eth1/1"), one_way="b"),
        Link(("sw-b", "Eth1/2"), ("sw-a", "Eth1/2")),
    ]
    ports = [
        port("sw-a", "Eth1/1"),
        port("sw-a", "Eth1/2"),
        port("sw-b", "Eth1/1"),
        port("sw-b", "Eth1/2"),
    ]
    out = trace(store_with(*links), ports)
    assert out.status == "needs_review"
    assert out.loop is not None
    assert out.loop.all_bidirectional is False
    assert out.loop.one_way_hop_count == 1
    one_way_hop = next(h for h in out.loop.hops if h.evidence == "unidirectional")
    assert [(end.switch, end.port) for end in one_way_hop.missing_ends] == [
        ("sw-b", "Eth1/1")
    ]
    missing = {(r.switch, r.port, r.code) for r in out.missing_evidence}
    assert ("sw-b", "Eth1/1", "record_missing") in missing
    # The advertisement that does exist is attached to the hop as evidence.
    assert one_way_hop.advertisements[0].switch == "sw-a"


def test_expired_record_does_not_create_a_link() -> None:
    links = [
        Link(("sw-a", "Eth1/1"), ("sw-b", "Eth1/1"), ttl=10),
        Link(("sw-b", "Eth1/2"), ("sw-a", "Eth1/2"), ttl=600),
    ]
    ports = [
        port("sw-a", "Eth1/1"),
        port("sw-a", "Eth1/2"),
        port("sw-b", "Eth1/1"),
        port("sw-b", "Eth1/2"),
    ]
    out = trace(store_with(*links), ports, at=T0 + timedelta(seconds=30))
    assert out.status == "no_loop"
    assert out.scope.usable_links == 1
    assert out.scope.claimed_links == 1  # the expired link is not claimed at all


def test_table_sampled_after_instant_is_not_evidence() -> None:
    # sw-a's only table was sampled after the instant; sw-b's was before, so
    # only sw-b's side of the link is visible and nothing can be followed.
    store = store_with(
        Link(("sw-a", "Eth1/1"), ("sw-b", "Eth1/1")),
        Link(("sw-a", "Eth1/2"), ("sw-b", "Eth1/2")),
    )
    ports = [
        port("sw-a", "Eth1/1"),
        port("sw-a", "Eth1/2"),
        port("sw-b", "Eth1/1"),
        port("sw-b", "Eth1/2"),
    ]
    out = trace(store, ports, at=T0 - timedelta(seconds=1))
    assert out.status == "no_loop"
    assert out.scope.claimed_links == 0
    assert all(pin.sampled_at == T0 for pin in out.snapshot)


def test_conflicting_third_port_record_excludes_the_link() -> None:
    # sw-a:Eth1/1 claims sw-b:Eth1/1, but sw-b:Eth1/1's own record points at
    # sw-c:Eth9 -- the verifier's third-port rule removes this link.
    store = TableStore()
    store.ingest(
        table(
            "sw-a",
            T0,
            [
                ("Eth1/1", "sw-b", "Eth1/1", 120),
                ("Eth1/2", "sw-b", "Eth1/2", 120),
            ],
        )
    )
    store.ingest(
        table(
            "sw-b",
            T0,
            [
                ("Eth1/1", "sw-c", "Eth9", 120),
                ("Eth1/2", "sw-a", "Eth1/2", 120),
            ],
        )
    )
    store.ingest(table("sw-c", T0, [("Eth9", "sw-b", "Eth1/1", 120)]))
    ports = [
        port("sw-a", "Eth1/1"),
        port("sw-a", "Eth1/2"),
        port("sw-b", "Eth1/1"),
        port("sw-b", "Eth1/2"),
        port("sw-c", "Eth9"),
    ]
    out = trace(store, ports)
    assert out.status == "no_loop"
    assert out.scope.conflicting_links >= 1
    assert out.scope.usable_links == 1  # only sw-b:Eth1/2 <-> sw-a:Eth1/2


def test_blocking_port_breaks_the_loop() -> None:
    links = [
        Link(("sw-a", "Eth1/1"), ("sw-b", "Eth1/1")),
        Link(("sw-b", "Eth1/2"), ("sw-a", "Eth1/2")),
    ]
    ports = [
        port("sw-a", "Eth1/1"),
        port("sw-a", "Eth1/2"),
        port("sw-b", "Eth1/1", state="blocking"),
        port("sw-b", "Eth1/2"),
    ]
    out = trace(store_with(*links), ports)
    assert out.status == "no_loop"
    assert out.scope.blocked_links == 1
    assert out.scope.usable_links == 1


def test_tagged_loop_requires_both_ends_to_allow_the_tag() -> None:
    links = [
        Link(("sw-a", "Eth1/1"), ("sw-b", "Eth1/1")),
        Link(("sw-b", "Eth1/2"), ("sw-a", "Eth1/2")),
    ]
    good = [
        port("sw-a", "Eth1/1", untagged=None, tagged=[100, 200]),
        port("sw-a", "Eth1/2", untagged=None, tagged=[200]),
        port("sw-b", "Eth1/1", untagged=None, tagged=[200, 300]),
        port("sw-b", "Eth1/2", untagged=None, tagged=[200]),
    ]
    out = trace(store_with(*links), good, vlan=200)
    assert out.status == "loop_found"
    assert out.loop is not None
    assert all(hop.tagged for hop in out.loop.hops)
    assert all(hop.source.vlan == hop.destination.vlan == 200 for hop in out.loop.hops)

    bad = [
        port("sw-a", "Eth1/1", untagged=None, tagged=[200]),
        port("sw-a", "Eth1/2", untagged=None, tagged=[200]),
        port("sw-b", "Eth1/1", untagged=None, tagged=[200]),
        port("sw-b", "Eth1/2", untagged=None, tagged=[300]),
    ]
    assert trace(store_with(*links), bad, vlan=200).status == "no_loop"


def test_untagged_loop_joins_different_untagged_vlan_numbers() -> None:
    # The same untagged segment uses VLAN 10 on sw-a and sw-c but VLAN 20 on
    # sw-b; each link rewrites the frame to the far end's local number, and the
    # loop still closes on sw-a's VLAN 10.
    links = [
        Link(("sw-a", "Eth1/1"), ("sw-b", "Eth1/1")),
        Link(("sw-b", "Eth1/2"), ("sw-c", "Eth1/1")),
        Link(("sw-c", "Eth1/2"), ("sw-a", "Eth1/2")),
    ]
    ports = [
        port("sw-a", "Eth1/1", untagged=10),
        port("sw-a", "Eth1/2", untagged=10),
        port("sw-b", "Eth1/1", untagged=20),
        port("sw-b", "Eth1/2", untagged=20),
        port("sw-c", "Eth1/1", untagged=10),
        port("sw-c", "Eth1/2", untagged=10),
    ]
    out = trace(store_with(*links), ports, vlan=10)
    assert out.status == "loop_found"
    assert out.loop is not None
    hops = out.loop.hops
    assert len(hops) == 3
    # Each hop reports each end's own local untagged VLAN number.
    by_link = {
        (hop.source.switch, hop.destination.switch): (
            hop.source.vlan,
            hop.destination.vlan,
        )
        for hop in hops
    }
    assert by_link[("sw-a", "sw-b")] == (10, 20)
    assert by_link[("sw-b", "sw-c")] == (20, 10)
    assert by_link[("sw-c", "sw-a")] == (10, 10)
    assert all(hop.tagged is False for hop in hops)
    assert out.loop.start_port.switch == "sw-a"
    assert {out.loop.start_port.port, out.loop.end_port.port} == {"Eth1/1", "Eth1/2"}


def test_inconsistent_untagged_numbers_inside_one_switch_do_not_bridge() -> None:
    # If both ports on one switch carried the segment under different local
    # numbers, the switch would not bridge them; no loop should be reported.
    links = [
        Link(("sw-a", "Eth1/1"), ("sw-b", "Eth1/1")),
        Link(("sw-b", "Eth1/2"), ("sw-c", "Eth1/1")),
        Link(("sw-c", "Eth1/2"), ("sw-a", "Eth1/2")),
    ]
    ports = [
        port("sw-a", "Eth1/1", untagged=10),
        port("sw-a", "Eth1/2", untagged=10),
        port("sw-b", "Eth1/1", untagged=20),
        port("sw-b", "Eth1/2", untagged=30),
        port("sw-c", "Eth1/1", untagged=30),
        port("sw-c", "Eth1/2", untagged=10),
    ]
    assert trace(store_with(*links), ports, vlan=10).status == "no_loop"


def test_loop_through_trunk_only_start_ports_is_found_tagged() -> None:
    # The start switch's two ports are pure trunks; the loop leaves and returns
    # with VLAN 10 tagged, which is legitimate for that broadcast domain.
    links = [
        Link(("sw-a", "Eth1/1"), ("sw-b", "Eth1/1")),
        Link(("sw-b", "Eth1/2"), ("sw-a", "Eth1/2")),
    ]
    ports = [
        port("sw-a", "Eth1/1", untagged=None, tagged=[10]),
        port("sw-a", "Eth1/2", untagged=None, tagged=[10]),
        port("sw-b", "Eth1/1", untagged=None, tagged=[10]),
        port("sw-b", "Eth1/2", untagged=None, tagged=[10]),
    ]
    out = trace(store_with(*links), ports, vlan=10)
    assert out.status == "loop_found"
    assert out.loop is not None
    assert all(hop.tagged for hop in out.loop.hops)
    assert out.scope.eligible_start_ports == 2


def test_untagged_link_needs_untagged_vlan_on_both_ends() -> None:
    links = [
        Link(("sw-a", "Eth1/1"), ("sw-b", "Eth1/1")),
        Link(("sw-b", "Eth1/2"), ("sw-a", "Eth1/2")),
    ]
    ports = [
        port("sw-a", "Eth1/1", untagged=10),
        port("sw-a", "Eth1/2", untagged=10),
        port("sw-b", "Eth1/1", untagged=None),  # trunk only, no native VLAN
        port("sw-b", "Eth1/2", untagged=10),
    ]
    assert trace(store_with(*links), ports, vlan=10).status == "no_loop"


def test_access_ports_on_both_switches_close_a_two_hop_loop() -> None:
    links = [
        Link(("sw-a", "Eth1/1"), ("sw-b", "Eth1/1")),
        Link(("sw-b", "Eth1/2"), ("sw-a", "Eth1/2")),
    ]
    ports = [
        port("sw-a", "Eth1/1", untagged=10, tagged=[10]),
        port("sw-a", "Eth1/2", untagged=10, tagged=[10]),
        port("sw-b", "Eth1/1", untagged=10, tagged=[10]),
        port("sw-b", "Eth1/2", untagged=10, tagged=[10]),
    ]
    out = trace(store_with(*links), ports, vlan=10)
    assert out.status == "loop_found"
    assert out.loop is not None
    assert len(out.loop.hops) == 2
    assert {out.loop.start_port.port, out.loop.end_port.port} == {"Eth1/1", "Eth1/2"}


def test_link_out_of_scope_is_not_followed_and_is_counted() -> None:
    links = [
        Link(("sw-a", "Eth1/1"), ("sw-b", "Eth1/1")),
        Link(("sw-a", "Eth1/2"), ("sw-b", "Eth1/2")),
    ]
    ports = [
        port("sw-a", "Eth1/1"),
        port("sw-a", "Eth1/2"),
        port("sw-b", "Eth1/2"),  # sw-b:Eth1/1 was not reported in scope
    ]
    out = trace(store_with(*links), ports)
    assert out.status == "no_loop"
    assert out.scope.out_of_scope_links == 1
    assert out.scope.usable_links == 1


def test_start_switch_with_no_evidence_still_says_evidence_shows_no_loop() -> None:
    out = trace(store_with(), triangle_ports())
    assert out.status == "no_loop"
    assert out.loop is None
    assert "no loop" in out.message


def test_missing_evidence_names_each_unadvertised_end_with_its_reason() -> None:
    links = [
        Link(("sw-a", "Eth1/1"), ("sw-b", "Eth1/1"), one_way="b"),
        Link(("sw-b", "Eth1/2"), ("sw-a", "Eth1/2")),
    ]
    ports = [
        port("sw-a", "Eth1/1"),
        port("sw-a", "Eth1/2"),
        port("sw-b", "Eth1/1"),
        port("sw-b", "Eth1/2"),
    ]
    store = store_with(*links)
    # Replace sw-b's table with an empty one at a later sample: neither sw-b
    # port has a record for its link, so both links are one-ended.
    store.ingest(table("sw-b", T0 + timedelta(seconds=1), []))
    out = trace(store, ports, at=T0 + timedelta(seconds=2))
    assert out.status == "needs_review"
    assert {(reason.switch, reason.port) for reason in out.missing_evidence} == {
        ("sw-b", "Eth1/1"),
        ("sw-b", "Eth1/2"),
    }
    assert {reason.code for reason in out.missing_evidence} == {"record_missing"}
    assert out.loop is not None
    assert out.loop.one_way_hop_count == 2


def test_snapshot_is_pinned_per_request() -> None:
    links = [
        Link(("sw-a", "Eth1/1"), ("sw-b", "Eth1/1")),
        Link(("sw-b", "Eth1/2"), ("sw-a", "Eth1/2")),
    ]
    store = store_with(*links)
    ports = [
        port("sw-a", "Eth1/1"),
        port("sw-a", "Eth1/2"),
        port("sw-b", "Eth1/1"),
        port("sw-b", "Eth1/2"),
    ]
    first = trace(store, ports)
    # A later report cannot change the earlier verdict: the request pinned it.
    # sw-b now reports an empty table, so only sw-a still advertises the links
    # and the fresh verdict is a one-ended (needs_review) view at best.
    store.ingest(table("sw-b", T0 + timedelta(seconds=30), []))
    second = trace(store, ports, at=T0 + timedelta(seconds=31))
    assert first.status == "loop_found"
    assert second.status == "needs_review"
    assert [(pin.switch, pin.sampled_at) for pin in first.snapshot] == [
        ("sw-a", T0),
        ("sw-b", T0),
    ]
    assert [(pin.switch, pin.sampled_at) for pin in second.snapshot] == [
        ("sw-a", T0),
        ("sw-b", T0 + timedelta(seconds=30)),
    ]
