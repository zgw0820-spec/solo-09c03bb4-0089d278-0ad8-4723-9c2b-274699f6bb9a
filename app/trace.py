"""VLAN loop tracing engine.

The NOC reports, for every port in scope, its forwarding state and VLAN
configuration, plus one start switch and the original VLAN.  The engine reuses
the verifier's evidence rules unchanged:

* one snapshot of stored tables and one instant are pinned per request;
* a record is evidence only when its table was sampled at or before that
  instant and its TTL has not elapsed;
* a claimed link is excluded by the *same* conflict rule as direct-link
  verification: an endpoint's own valid record naming a different peer, or a
  valid record from a third port claiming the endpoint, makes the link a
  conflict.  A record that supports the link is evidence for it whichever end
  it came from -- it is not a conflict.

On top of that:

* both ends of every traversed link must be forwarding;
* a *tagged* frame crosses a link only if **both** ends list that VLAN in
  ``tagged_vlans``;
* an *untagged* frame crosses a link only if **both** ends have an untagged
  VLAN; the frame is rewritten to the far end's number, so numbers may differ
  from link to link;
* a loop must leave the start switch on one forwarding port and return through
  a **different** forwarding port of it, carrying the original VLAN.  Both
  frame forms count: the VLAN may be untagged or tagged on those ports.

Search model: a state is ``(port, VLAN)`` -- the frame is in that VLAN at that
port.  Inside one switch a frame moves for free between ports carrying the VLAN
(ordinary bridging); the frame's form on the wire is decided by the *egress*
port: untagged when its untagged VLAN is this one, tagged when the VLAN is in
its tag list (both when it is in both).  Crossing a link costs one hop and
untagged frames are renumbered to the far end's untagged VLAN.

Paths are ordered by (links advertised by only one end, hop count, stable
names), so a fully two-way loop always wins over a one-way one, however much
longer it is; only when no fully evidenced loop exists does the answer become
``needs_review`` naming the end(s) that never advertised.

Scope is a hard boundary: a link whose far end was not reported cannot be
followed, because its forwarding state is unknown; ``scope`` reports how many
links were dropped for that reason.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass
from datetime import UTC, datetime

from .models import (
    EvidenceRecord,
    HopEnd,
    LoopFindIn,
    LoopFindOut,
    LoopHop,
    LoopPath,
    LoopScopeOut,
    PendingReason,
    PortConfigIn,
    PortRef,
    SamplePin,
    StoredTable,
)
from .verify import EvidenceIndex

_PortKey = tuple[str, str]  # (casefolded switch, casefolded port)
_State = tuple[_PortKey, int]  # (port, VLAN carried at this port)
_Step = tuple["_Link", _State, _State, bool]  # link, before, after, tagged on wire
_Cost = tuple[int, int]  # (links advertised by one end only, hop count)


@dataclass(frozen=True)
class _End:
    """Configuration at one end of a claimed link plus its valid record, if any."""

    key: _PortKey
    config: PortConfigIn
    display_switch: str
    advertisement: EvidenceRecord | None


@dataclass(frozen=True)
class _Link:
    a: _End
    b: _End

    @property
    def key(self) -> tuple[_PortKey, _PortKey]:
        left, right = self.a.key, self.b.key
        return (left, right) if left <= right else (right, left)

    def end(self, key: _PortKey) -> _End:
        return self.a if self.a.key == key else self.b

    def other(self, key: _PortKey) -> _End:
        return self.b if self.a.key == key else self.a

    @property
    def one_way(self) -> bool:
        return (self.a.advertisement is None) != (self.b.advertisement is None)


def _port_key(switch: str, port: str) -> _PortKey:
    return switch.casefold(), port.casefold()


def _link_key(a: _PortKey, b: _PortKey) -> tuple[_PortKey, _PortKey]:
    return (a, b) if a <= b else (b, a)


def _is_forwarding(config: PortConfigIn) -> bool:
    return config.state == "forwarding"


def _carries(config: PortConfigIn, vlan: int) -> bool:
    return config.untagged_vlan == vlan or vlan in config.tagged_vlans


def _crossable(a: PortConfigIn, b: PortConfigIn, vlan: int) -> bool:
    """True when the traced VLAN can cross the link in some frame form.

    Tagged if both ends allow that tag.  Untagged if either end has this VLAN
    as its untagged VLAN and the far end has an untagged VLAN to renumber into.
    Which form the frame actually takes is decided per direction in
    ``_Graph.moves``.
    """
    if vlan in a.tagged_vlans and vlan in b.tagged_vlans:
        return True
    return (a.untagged_vlan == vlan and b.untagged_vlan is not None) or (
        b.untagged_vlan == vlan and a.untagged_vlan is not None
    )


def _build_links(
    index: EvidenceIndex, configs: dict[_PortKey, PortConfigIn], vlan: int
) -> tuple[dict[tuple[_PortKey, _PortKey], _Link], LoopScopeOut]:
    """Group valid records into physical links, applying the conflict rule."""
    outgoing: dict[_PortKey, set[_PortKey]] = {}
    incoming: dict[_PortKey, set[_PortKey]] = {}
    by_link: dict[tuple[_PortKey, _PortKey], dict[_PortKey, EvidenceRecord]] = {}
    for record in index.valid.values():
        self_key = (record.switch.casefold(), record.local_port.casefold())
        peer_key = (record.remote_device.casefold(), record.remote_port.casefold())
        if self_key == peer_key:
            continue  # names itself; not a link between two ports
        outgoing.setdefault(self_key, set()).add(peer_key)
        incoming.setdefault(peer_key, set()).add(self_key)
        by_link.setdefault(_link_key(self_key, peer_key), {})[self_key] = record

    counts = {
        "ports_in_scope": len(configs),
        "forwarding_ports": sum(
            1 for config in configs.values() if _is_forwarding(config)
        ),
        "eligible_start_ports": 0,
        "claimed_links": len(by_link),
        "conflicting_links": 0,
        "out_of_scope_links": 0,
        "blocked_links": 0,
        "vlan_incompatible_links": 0,
        "usable_links": 0,
        "bidirectional_links": 0,
        "unidirectional_links": 0,
    }
    links: dict[tuple[_PortKey, _PortKey], _Link] = {}

    for link_key, records in sorted(by_link.items()):
        left, right = link_key
        # Same rule as verify: either endpoint attached to anything but the
        # other endpoint -- by its own record or by a third port's -- wins.
        if (
            outgoing.get(left, set()) - {right}
            or outgoing.get(right, set()) - {left}
            or incoming.get(left, set()) - {right}
            or incoming.get(right, set()) - {left}
        ):
            counts["conflicting_links"] += 1
            continue
        if left not in configs or right not in configs:
            counts["out_of_scope_links"] += 1
            continue
        end_a = _End(
            left, configs[left], index.display_switch(left[0]), records.get(left)
        )
        end_b = _End(
            right, configs[right], index.display_switch(right[0]), records.get(right)
        )
        if not _is_forwarding(end_a.config) or not _is_forwarding(end_b.config):
            counts["blocked_links"] += 1
            continue
        if not _crossable(end_a.config, end_b.config, vlan):
            counts["vlan_incompatible_links"] += 1
            continue
        link = _Link(end_a, end_b)
        links[link_key] = link
        counts["usable_links"] += 1
        if link.one_way:
            counts["unidirectional_links"] += 1
        else:
            counts["bidirectional_links"] += 1

    return links, LoopScopeOut(**counts)


class _Graph:
    """Usable links plus free bridging movement inside each switch."""

    def __init__(
        self,
        links: dict[tuple[_PortKey, _PortKey], _Link],
        configs: dict[_PortKey, PortConfigIn],
        start_switch: str,
        vlan: int,
    ) -> None:
        self.links = links
        self.configs = configs
        self.start_switch = start_switch.casefold()
        self.vlan = vlan
        self._bridge_cache: dict[tuple[str, int], list[_PortKey]] = {}
        self.adjacent: dict[_PortKey, list[tuple[_Link, _PortKey]]] = {}
        for link in links.values():
            self.adjacent.setdefault(link.a.key, []).append((link, link.b.key))
            self.adjacent.setdefault(link.b.key, []).append((link, link.a.key))
        self.start_ports = sorted(
            key
            for key, config in configs.items()
            if key[0] == self.start_switch
            and _is_forwarding(config)
            and _carries(config, vlan)
        )

    def bridge_ports(self, switch: str, vlan: int) -> list[_PortKey]:
        key = (switch, vlan)
        cached = self._bridge_cache.get(key)
        if cached is None:
            cached = sorted(
                port
                for port, config in self.configs.items()
                if port[0] == switch
                and _is_forwarding(config)
                and _carries(config, vlan)
            )
            self._bridge_cache[key] = cached
        return cached

    def is_terminal(self, state: _State, exit_port: _PortKey, hops: int) -> bool:
        key, vlan = state
        return (
            hops > 0
            and key[0] == self.start_switch
            and key != exit_port
            and vlan == self.vlan
        )

    def moves(
        self, state: _State, *, allow_bridge: bool
    ) -> list[tuple[_State, int, _Link | None, bool]]:
        """(next state, added hops, crossed link, tagged on wire)."""
        key, vlan = state
        found: list[tuple[_State, int, _Link | None, bool]] = []
        if allow_bridge:
            # Ordinary bridging: a frame in this VLAN may egress any forwarding
            # port of the same switch that carries the VLAN.
            for destination in self.bridge_ports(key[0], vlan):
                if destination != key:
                    found.append(((destination, vlan), 0, None, False))
        for link, destination in self.adjacent.get(key, []):
            source = link.end(key)
            far = link.other(key)
            if not _is_forwarding(source.config) or not _carries(source.config, vlan):
                continue
            if (
                source.config.untagged_vlan == vlan
                and far.config.untagged_vlan is not None
            ):
                # Untagged on the wire: both ends need an untagged VLAN, and the
                # frame adopts the far end's number.
                found.append(((destination, far.config.untagged_vlan), 1, link, False))
            if vlan in source.config.tagged_vlans and vlan in far.config.tagged_vlans:
                # Tagged on the wire: both ends must allow this tag.
                found.append(((destination, vlan), 1, link, True))
        found.sort(
            key=lambda move: (
                move[2].key if move[2] is not None else ((("", ""), ("", ""))),
                move[0][0],
                move[0][1],
                move[3],
            )
        )
        return found


def _sort_key(state: _State) -> str:
    return f"{state[0][0]}|{state[0][1]}|{state[1]}"


def _search(graph: _Graph, exit_port: _PortKey) -> tuple[_Cost, list[_Step]] | None:
    """Cheapest loop leaving through ``exit_port`` and returning elsewhere.

    The first move must cross a link, so the reported loop really leaves
    through ``exit_port``; bridging is allowed only after the frame has left,
    and a return into the start switch is terminal so the search never leaves
    again from a different start port.  Because ``(exit_port, vlan)`` is pinned
    at cost zero, a later return to the same port cannot extend the path.
    """
    source: _State = (exit_port, graph.vlan)
    distances: dict[_State, _Cost] = {source: (0, 0)}
    previous: dict[_State, tuple[_State, _Step | None]] = {}
    heap: list[tuple[int, int, str, _State]] = [(0, 0, _sort_key(source), source)]
    while heap:
        one_way, hops, _, state = heapq.heappop(heap)
        if distances.get(state, (1 << 30, 1 << 30)) < (one_way, hops):
            continue
        if graph.is_terminal(state, exit_port, hops):
            path: list[_Step] = []
            cursor = state
            while cursor in previous:
                prior, step = previous[cursor]
                if step is not None:
                    path.append(step)
                cursor = prior
            path.reverse()
            return (one_way, hops), path
        for next_state, added, link, tagged in graph.moves(
            state, allow_bridge=hops > 0
        ):
            if added:
                assert link is not None
                cost = (one_way + int(link.one_way), hops + 1)
            else:
                cost = (one_way, hops)
            current = distances.get(next_state)
            if current is not None and current <= cost:
                continue
            distances[next_state] = cost
            previous[next_state] = (
                state,
                (link, state, next_state, tagged) if added else None,
            )
            heapq.heappush(heap, (cost[0], cost[1], _sort_key(next_state), next_state))
    return None


def _hop_end(config: PortConfigIn, vlan: int, tagged: bool, display: str) -> HopEnd:
    return HopEnd(
        switch=display,
        port=config.port,
        state=config.state,
        vlan=vlan,
        tagged=tagged,
        untagged_vlan=config.untagged_vlan,
        tagged_vlans=sorted(config.tagged_vlans),
    )


def _build_hop(
    link: _Link,
    source_state: _State,
    destination_state: _State,
    tagged: bool,
    index: EvidenceIndex,
    number: int,
) -> LoopHop:
    source = link.end(source_state[0])
    destination = link.end(destination_state[0])
    missing_ends: list[PortRef] = []
    missing_reasons: list[PendingReason] = []
    for end in (source, destination):
        if end.advertisement is not None:
            continue
        missing_ends.append(PortRef(switch=end.display_switch, port=end.config.port))
        missing_reasons.append(_missing_reason(index, end))
    return LoopHop(
        number=number,
        source=_hop_end(source.config, source_state[1], tagged, source.display_switch),
        destination=_hop_end(
            destination.config, destination_state[1], tagged, destination.display_switch
        ),
        tagged=tagged,
        evidence="unidirectional" if missing_ends else "bidirectional",
        missing_ends=missing_ends,
        missing_reasons=missing_reasons,
        advertisements=[
            end.advertisement
            for end in (source, destination)
            if end.advertisement is not None
        ],
    )


def _missing_reason(index: EvidenceIndex, end: _End) -> PendingReason:
    switch = end.display_switch
    port = end.config.port
    table = index.tables.get(end.key[0])
    if table is None:
        return PendingReason(
            code="table_missing",
            switch=switch,
            port=port,
            detail=f"no LLDP table has been reported by switch {switch}",
        )
    if table.sampled_at > index.at:
        return PendingReason(
            code="sample_after_evaluation",
            switch=switch,
            port=port,
            detail=(
                f"{switch} table was sampled at {table.sampled_at.isoformat()} "
                f"after the evaluation instant {index.at.isoformat()}"
            ),
        )
    if end.key in index.expired:
        return PendingReason(
            code="record_expired",
            switch=switch,
            port=port,
            detail=(
                f"{switch}:{port} has a record whose TTL expired before the "
                f"evaluation instant"
            ),
        )
    return PendingReason(
        code="record_missing",
        switch=switch,
        port=port,
        detail=(
            f"{switch}:{port} has no valid LLDP record for its link peer; the "
            f"link is seen from the other end only"
        ),
    )


def find_loop(
    request: LoopFindIn,
    tables: list[StoredTable],
    at: datetime,
    *,
    snapshot_taken_at: datetime | None = None,
) -> LoopFindOut:
    at = at.astimezone(UTC)
    index = EvidenceIndex(tables, at)
    configs = {_port_key(entry.switch, entry.port): entry for entry in request.ports}
    links, scope = _build_links(index, configs, request.vlan)
    graph = _Graph(links, configs, request.start_switch, request.vlan)
    scope.eligible_start_ports = len(graph.start_ports)

    snapshot = sorted(
        (
            SamplePin(switch=table.switch, sampled_at=table.sampled_at)
            for table in tables
        ),
        key=lambda pin: (pin.switch.casefold(), pin.sampled_at),
    )

    def result(status: str, message: str, **kwargs) -> LoopFindOut:
        return LoopFindOut(
            start_switch=index.display_switch(request.start_switch),
            vlan=request.vlan,
            evaluated_at=at,
            snapshot_taken_at=(
                snapshot_taken_at.astimezone(UTC)
                if snapshot_taken_at is not None
                else datetime.now(UTC)
            ),
            snapshot=snapshot,
            status=status,
            message=message,
            scope=scope,
            **kwargs,
        )

    if len(graph.start_ports) < 2:
        return result(
            "no_loop",
            "fewer than two forwarding start-switch ports carry the VLAN, so a "
            "loop cannot leave and return through distinct ports; this evidence "
            "shows no loop",
        )

    candidates: list[tuple[_Cost, tuple[str, str], list[_Step], _PortKey]] = []
    for exit_port in graph.start_ports:
        found = _search(graph, exit_port)
        if found is None:
            continue
        cost, path = found
        candidates.append((cost, (exit_port, path[-1][2][0]), path, exit_port))

    if not candidates:
        return result(
            "no_loop",
            "no closed path from the start switch back through a different port of "
            "it over forwarding links carrying the VLAN; this evidence shows no loop",
        )

    cost, _, path, exit_key = min(
        candidates, key=lambda candidate: (candidate[0], candidate[1])
    )
    return_key = path[-1][2][0]
    hops = [
        _build_hop(link, before, after, tagged, index, number)
        for number, (link, before, after, tagged) in enumerate(path, start=1)
    ]
    start_port = PortRef(
        switch=index.display_switch(exit_key[0]), port=configs[exit_key].port
    )
    end_port = PortRef(
        switch=index.display_switch(return_key[0]), port=configs[return_key].port
    )
    loop = LoopPath(
        start_port=start_port,
        end_port=end_port,
        hops=hops,
        all_bidirectional=cost[0] == 0,
        one_way_hop_count=cost[0],
    )
    if cost[0] == 0:
        return result(
            "loop_found",
            f"closed path over {cost[1]} link(s) leaving {start_port.port} and "
            f"returning through {end_port.port}; every link is advertised by both ends",
            loop=loop,
        )

    missing_evidence: list[PendingReason] = []
    seen: set[tuple[str, str]] = set()
    for hop in hops:
        for reason in hop.missing_reasons:
            marker = (reason.switch.casefold(), reason.port.casefold())
            if marker in seen:
                continue
            seen.add(marker)
            missing_evidence.append(reason)
    ends = ", ".join(f"{reason.switch}:{reason.port}" for reason in missing_evidence)
    return result(
        "needs_review",
        f"closed path leaving {start_port.port} and returning through "
        f"{end_port.port} exists, but some link is advertised by only one end; "
        f"cannot confirm these ends: {ends}",
        loop=loop,
        missing_evidence=missing_evidence,
    )
