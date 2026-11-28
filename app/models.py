"""Pydantic wire models for the LLDP verification API.

Input uses one canonical spelling per field; keeping the contract narrow makes
vendor-side mapping explicit instead of guessing.  All timestamps must be
ISO-8601 with a UTC offset and are normalized to UTC.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

Ident = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
]


def parse_instant(value: str) -> datetime:
    """Parse ISO-8601 into an aware UTC datetime.

    Naive timestamps are rejected on purpose: TTL is counted from the sample
    time, so an implicit local timezone would silently skew every verdict.
    """
    raw = value.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"not an ISO-8601 timestamp: {value!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must include a UTC offset (e.g. ...Z or +08:00)")
    return parsed.astimezone(UTC)


# --------------------------------------------------------------------------
# Ingest
# --------------------------------------------------------------------------


class NeighborEntryIn(BaseModel):
    """One LLDP remote-system entry in a complete table report."""

    model_config = ConfigDict(extra="forbid")

    local_port: Ident = Field(description="Local port name, e.g. Ethernet1/1")
    remote_device: Ident = Field(description="Neighbor system name")
    remote_port: Ident = Field(description="Neighbor port id / description")
    ttl: int = Field(
        ge=0,
        description="Remaining LLDP TTL in seconds, counted from sampled_at",
    )

    @field_validator("ttl", mode="before")
    @classmethod
    def _reject_bool(cls, value: object) -> object:
        # A bool would otherwise coerce to 0/1 and masquerade as a real TTL.
        # ValueError (not TypeError) is what pydantic turns into a 422.
        if isinstance(value, bool):
            raise ValueError("ttl must be an integer number of seconds")  # noqa: TRY004
        return value


class NeighborTableIn(BaseModel):
    """One switch's complete LLDP table from one sample.

    A report replaces the stored table for that switch; an empty ``neighbors``
    list is a valid report of an empty table.
    """

    model_config = ConfigDict(extra="forbid")

    switch: Ident = Field(description="Reporting switch identity")
    sampled_at: str = Field(description="Sample time, ISO-8601 with UTC offset")
    # Generous bound: a full chassis is hundreds of ports; this only stops a
    # runaway report from exhausting memory.
    neighbors: list[NeighborEntryIn] = Field(default_factory=list, max_length=20000)

    @field_validator("sampled_at")
    @classmethod
    def _valid_sampled_at(cls, value: str) -> str:
        parse_instant(value)
        return value

    @model_validator(mode="after")
    def _unique_local_ports(self) -> NeighborTableIn:
        seen: set[str] = set()
        duplicates: set[str] = set()
        for entry in self.neighbors:
            key = entry.local_port.casefold()
            if key in seen:
                duplicates.add(entry.local_port)
            seen.add(key)
        if duplicates:
            raise ValueError(
                "duplicate local_port entries in one table: "
                + ", ".join(sorted(duplicates))
            )
        return self

    @property
    def sampled_at_utc(self) -> datetime:
        return parse_instant(self.sampled_at)


class NeighborView(BaseModel):
    """Normalized record kept in the store."""

    remote_device: str
    remote_port: str
    ttl: int


class StoredTable(BaseModel):
    """The newest accepted table for one switch."""

    switch: str
    sampled_at: datetime
    received_at: datetime
    neighbors: dict[str, NeighborView]


IngestStatus = Literal["stored", "duplicate", "stale_ignored"]


class IngestOut(BaseModel):
    switch: str = Field(description="Canonical switch identity now stored")
    status: IngestStatus
    accepted: bool = Field(
        description="True if this report's content is the effective stored table"
    )
    reported_sampled_at: datetime
    stored_sampled_at: datetime
    reported_record_count: int
    stored_record_count: int
    expired_at_sample: int = Field(
        description="Reported records already expired at their own sample time"
    )


class RecordOut(BaseModel):
    local_port: str
    remote_device: str
    remote_port: str
    ttl: int
    expires_at: datetime


class TableOut(BaseModel):
    switch: str
    sampled_at: datetime
    received_at: datetime
    record_count: int
    records: list[RecordOut]


class SnapshotOut(BaseModel):
    as_of: datetime
    tables: list[TableOut]


# --------------------------------------------------------------------------
# Verification
# --------------------------------------------------------------------------


class PortRef(BaseModel):
    """A (switch, port) pair; switch and port names match case-insensitively."""

    model_config = ConfigDict(extra="forbid")

    switch: Ident
    port: Ident


class PairIn(BaseModel):
    """One expected direct link; endpoints may be given in either order."""

    model_config = ConfigDict(extra="forbid")

    a: PortRef
    b: PortRef

    @model_validator(mode="after")
    def _distinct_endpoints(self) -> PairIn:
        if (
            self.a.switch.casefold() == self.b.switch.casefold()
            and self.a.port.casefold() == self.b.port.casefold()
        ):
            raise ValueError("a and b must be two different switch ports")
        return self


class VerifyBatchIn(BaseModel):
    """A batch of expected links judged against one pinned snapshot and instant."""

    model_config = ConfigDict(extra="forbid")

    pairs: list[PairIn] = Field(min_length=1, max_length=1000)
    at: str | None = Field(
        default=None,
        description="Single evaluation instant (ISO-8601 with offset); defaults to now",
    )

    @field_validator("at")
    @classmethod
    def _valid_at(cls, value: str | None) -> str | None:
        if value is not None:
            parse_instant(value)
        return value

    @property
    def at_utc(self) -> datetime | None:
        return parse_instant(self.at) if self.at is not None else None


class SamplePin(BaseModel):
    """A table version that was available in the batch snapshot."""

    switch: str
    sampled_at: datetime


class EvidenceRecord(BaseModel):
    """A valid LLDP record, annotated with the table it came from."""

    switch: str = Field(description="Switch whose table contains this record")
    local_port: str
    remote_device: str
    remote_port: str
    ttl: int
    sampled_at: datetime
    expires_at: datetime


class EndpointEvidence(BaseModel):
    switch: str
    port: str
    table_sample: datetime | None = Field(
        default=None, description="Sampled_at of the switch table used, if one exists"
    )
    table_usable: bool = Field(
        default=False,
        description="False when the table was sampled after the evaluation instant",
    )
    report: EvidenceRecord | None = Field(
        default=None, description="The valid record advertised by this port"
    )
    inbound: list[EvidenceRecord] = Field(
        default_factory=list,
        description="Valid records from other ports claiming this endpoint",
    )


ConflictKind = Literal[
    "endpoint_reports_other_peer",
    "third_port_reports_endpoint",
]


class ConflictDetail(BaseModel):
    kind: ConflictKind
    endpoint: PortRef = Field(description="Endpoint of the expected pair")
    expected_peer: PortRef = Field(description="Peer the batch expects for it")
    third_port: PortRef = Field(description="The port the valid record attaches")
    observed: EvidenceRecord = Field(description="The valid record that conflicts")
    message: str


PendingCode = Literal[
    "table_missing",
    "sample_after_evaluation",
    "record_missing",
    "record_expired",
]


class PendingReason(BaseModel):
    code: PendingCode
    switch: str
    port: str
    detail: str


PairStatus = Literal["ok", "conflict", "pending"]


class PairResult(BaseModel):
    a: PortRef
    b: PortRef
    status: PairStatus
    reasons: list[PendingReason] = Field(
        default_factory=list, description="Populated only when status is pending"
    )
    conflicts: list[ConflictDetail] = Field(default_factory=list)
    a_evidence: EndpointEvidence
    b_evidence: EndpointEvidence
    related_ports: list[PortRef]
    samples: list[SamplePin]


class VerifyBatchOut(BaseModel):
    evaluated_at: datetime
    snapshot_taken_at: datetime
    snapshot: list[SamplePin] = Field(
        description="Every table in the batch snapshot and its sample time"
    )
    results: list[PairResult]
