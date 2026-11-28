"""Verification engine.

Rules implemented (per the task statement):

* A batch is judged against exactly one snapshot of stored tables and exactly
  one instant (``at``).  Tables sampled after that instant are not usable,
  because the evidence did not exist yet at that moment.
* A record is valid iff it comes from its switch's newest retained table and
  its TTL, counted from that table's sample time, has not elapsed by ``at``.
* If any valid record attaches either endpoint of the expected pair to a third
  port, the pair is a conflict.  This covers both directions: the endpoint's
  own record naming someone else, and a third port's record claiming the
  endpoint.
* Otherwise, the pair passes only when both endpoints hold valid records that
  point at each other.  Anything less is pending (insufficient evidence).
* Conflict takes precedence over pending: one conclusive contradicting record
  decides the pair even if another table is missing.

Output carries the related ports (both endpoints plus any conflicting ports)
and the sample time of every table used.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from .models import (
    ConflictDetail,
    EndpointEvidence,
    EvidenceRecord,
    PairIn,
    PairResult,
    PairStatus,
    PendingReason,
    PortRef,
    SamplePin,
    StoredTable,
    VerifyBatchOut,
)


def _identity(port: PortRef) -> tuple[str, str]:
    """Match key for a (switch, port) pair.

    Switch and port names are compared case-insensitively: NOS interface names
    are conventionally case-insensitive (``Ethernet1/1`` == ``ethernet1/1``)
    and a casing difference must not fabricate a third-port conflict.  The
    original spelling is preserved everywhere in the output.
    """
    return (port.switch.casefold(), port.port.casefold())


def _peer_key(device: str, port: str) -> tuple[str, str]:
    return (device.casefold(), port.casefold())


def _conflict_sort_key(item: ConflictDetail) -> tuple[str, str, str, str, str]:
    return (
        item.endpoint.switch.casefold(),
        item.endpoint.port.casefold(),
        item.kind,
        item.third_port.switch.casefold(),
        item.third_port.port.casefold(),
    )


def _conflict_link_key(item: ConflictDetail) -> tuple[tuple[str, str], tuple[str, str]]:
    """Unordered physical link a conflict points at.

    The same third-port attachment is visible from both switches ("A reports
    C", "C reports A"); keying on the link lets one pair report it once.
    """
    endpoint = _identity(item.endpoint)
    other = item.third_port.switch.casefold(), item.third_port.port.casefold()
    return (endpoint, other) if endpoint <= other else (other, endpoint)


class EvidenceIndex:
    """Frozen view of the store: one table version per switch, plus expiry math."""

    def __init__(self, tables: list[StoredTable], at: datetime):
        self.at = at.astimezone(UTC)
        self.tables: dict[str, StoredTable] = {t.switch.casefold(): t for t in tables}

        # (switch_key, local_port) -> record, for records valid at `at`
        self.valid: dict[tuple[str, str], EvidenceRecord] = {}
        self.expired: set[tuple[str, str]] = set()
        for table in self.tables.values():
            usable = table.sampled_at <= self.at
            for port, view in table.neighbors.items():
                if not usable:
                    continue
                record = EvidenceRecord(
                    switch=table.switch,
                    local_port=port,
                    remote_device=view.remote_device,
                    remote_port=view.remote_port,
                    ttl=view.ttl,
                    sampled_at=table.sampled_at,
                    expires_at=table.sampled_at + timedelta(seconds=view.ttl),
                )
                if record.expires_at > self.at:
                    self.valid[(table.switch.casefold(), port.casefold())] = record
                else:
                    self.expired.add((table.switch.casefold(), port.casefold()))

        # Every valid record that claims endpoint X, keyed by X's match key.
        # "Claims" means remote_device matches X's switch and remote_port
        # equals X's port.  Unknown device names simply never match.
        self.inbound: dict[tuple[str, str], list[EvidenceRecord]] = {}
        for record in self.valid.values():
            self.inbound.setdefault(
                _peer_key(record.remote_device, record.remote_port), []
            ).append(record)
        for bucket in self.inbound.values():
            bucket.sort(key=lambda r: (r.switch.casefold(), r.local_port.casefold()))

    def display_switch(self, switch: str) -> str:
        table = self.tables.get(switch.casefold())
        return table.switch if table is not None else switch

    def sample_pin(self, switch: str) -> SamplePin | None:
        table = self.tables.get(switch.casefold())
        if table is None:
            return None
        return SamplePin(switch=table.switch, sampled_at=table.sampled_at)

    def endpoint_evidence(self, port: PortRef) -> EndpointEvidence:
        key = _identity(port)
        table = self.tables.get(key[0])
        usable = table is not None and table.sampled_at <= self.at
        return EndpointEvidence(
            switch=self.display_switch(port.switch),
            port=port.port,
            table_sample=table.sampled_at if table else None,
            table_usable=usable,
            report=self.valid.get(key),
            inbound=list(self.inbound.get(key, [])),
        )

    def conflicts_for(
        self, endpoint: PortRef, expected_peer: PortRef
    ) -> list[ConflictDetail]:
        """Conflicts rooted at one endpoint of the pair, from valid records only."""
        found: list[ConflictDetail] = []
        endpoint_key = _identity(endpoint)
        peer_key = _identity(expected_peer)
        endpoint_switch = self.display_switch(endpoint.switch)
        peer_switch = self.display_switch(expected_peer.switch)

        own = self.valid.get(endpoint_key)
        if (
            own is not None
            and _peer_key(own.remote_device, own.remote_port) != peer_key
        ):
            found.append(
                ConflictDetail(
                    kind="endpoint_reports_other_peer",
                    endpoint=endpoint,
                    expected_peer=expected_peer,
                    third_port=PortRef(switch=own.remote_device, port=own.remote_port),
                    observed=own,
                    message=(
                        f"{endpoint_switch}:{endpoint.port} reports "
                        f"{own.remote_device}:{own.remote_port}, but the batch "
                        f"expects {peer_switch}:{expected_peer.port}"
                    ),
                )
            )

        for record in self.inbound.get(endpoint_key, []):
            record_port_key = (record.switch.casefold(), record.local_port.casefold())
            if record_port_key == endpoint_key:
                # The endpoint's own report; already handled above.
                continue
            if record_port_key == peer_key:
                # The expected neighbors' report, not a third port.
                continue
            found.append(
                ConflictDetail(
                    kind="third_port_reports_endpoint",
                    endpoint=endpoint,
                    expected_peer=expected_peer,
                    third_port=PortRef(switch=record.switch, port=record.local_port),
                    observed=record,
                    message=(
                        f"{record.switch}:{record.local_port} reports "
                        f"{endpoint_switch}:{endpoint.port}, which the batch expects "
                        f"to connect to {peer_switch}:{expected_peer.port}"
                    ),
                )
            )
        return found

    def evidence_reasons(
        self, endpoint: PortRef, expected_peer: PortRef
    ) -> list[PendingReason]:
        """Why this endpoint lacks a usable, valid record pointing at its peer.

        Callers only invoke this when no conflict was found, so a valid record
        present here necessarily targets the expected peer.
        """
        key = _identity(endpoint)
        switch = self.display_switch(endpoint.switch)
        table = self.tables.get(key[0])

        if table is None:
            return [
                PendingReason(
                    code="table_missing",
                    switch=switch,
                    port=endpoint.port,
                    detail=f"no LLDP table has been reported by switch {switch}",
                )
            ]
        if table.sampled_at > self.at:
            return [
                PendingReason(
                    code="sample_after_evaluation",
                    switch=switch,
                    port=endpoint.port,
                    detail=(
                        f"{switch} table was sampled at {table.sampled_at.isoformat()} "
                        f"after the evaluation instant {self.at.isoformat()}"
                    ),
                )
            ]
        if key in self.valid:
            return []
        if key in self.expired:
            return [
                PendingReason(
                    code="record_expired",
                    switch=switch,
                    port=endpoint.port,
                    detail=(
                        f"{switch}:{endpoint.port} has a record in the table sampled "
                        f"{table.sampled_at.isoformat()} whose TTL expired before the "
                        f"evaluation instant"
                    ),
                )
            ]
        return [
            PendingReason(
                code="record_missing",
                switch=switch,
                port=endpoint.port,
                detail=(
                    f"{switch}:{endpoint.port} has no valid LLDP record toward "
                    f"{self.display_switch(expected_peer.switch)}:{expected_peer.port}"
                ),
            )
        ]


def verify_batch(
    pairs: list[PairIn],
    tables: list[StoredTable],
    at: datetime,
    *,
    snapshot_taken_at: datetime | None = None,
) -> VerifyBatchOut:
    at = at.astimezone(UTC)
    index = EvidenceIndex(tables, at)
    snapshot = sorted(
        (SamplePin(switch=t.switch, sampled_at=t.sampled_at) for t in tables),
        key=lambda pin: (pin.switch.casefold(), pin.sampled_at),
    )

    def canonical(port: PortRef) -> PortRef:
        """Resolve the switch to the stored display name, keep the port as asked."""
        return PortRef(switch=index.display_switch(port.switch), port=port.port)

    results: list[PairResult] = []
    for pair in pairs:
        a, b = canonical(pair.a), canonical(pair.b)

        raw_conflicts = index.conflicts_for(a, b) + index.conflicts_for(b, a)
        unique: list[ConflictDetail] = []
        seen: set[tuple[tuple[str, str], tuple[str, str]]] = set()
        for conflict in sorted(raw_conflicts, key=_conflict_sort_key):
            # One physical third-port attachment can surface from both ends;
            # report it once per unordered link.
            marker = _conflict_link_key(conflict)
            if marker in seen:
                continue
            seen.add(marker)
            unique.append(conflict)

        a_evidence = index.endpoint_evidence(a)
        b_evidence = index.endpoint_evidence(b)

        reasons: list[PendingReason] = []
        if not unique:
            reasons.extend(index.evidence_reasons(a, b))
            reasons.extend(index.evidence_reasons(b, a))

        status: PairStatus = "conflict" if unique else ("pending" if reasons else "ok")

        related: list[PortRef] = [a, b]
        related_keys = {_identity(a), _identity(b)}
        for conflict in unique:
            third = conflict.third_port
            if _identity(third) not in related_keys:
                related_keys.add(_identity(third))
                related.append(third)

        samples: list[SamplePin] = []
        sample_keys: set[str] = set()
        for port in related:
            pin = index.sample_pin(port.switch)
            if pin is not None and pin.switch.casefold() not in sample_keys:
                sample_keys.add(pin.switch.casefold())
                samples.append(pin)

        results.append(
            PairResult(
                a=a,
                b=b,
                status=status,
                reasons=reasons,
                conflicts=unique,
                a_evidence=a_evidence,
                b_evidence=b_evidence,
                related_ports=related,
                samples=samples,
            )
        )

    return VerifyBatchOut(
        evaluated_at=at,
        snapshot_taken_at=(
            snapshot_taken_at.astimezone(UTC)
            if snapshot_taken_at is not None
            else datetime.now(UTC)
        ),
        snapshot=snapshot,
        results=results,
    )
