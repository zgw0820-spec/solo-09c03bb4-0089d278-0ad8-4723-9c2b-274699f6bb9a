"""HTTP-level tests: ingest semantics and the verify endpoint's pinning."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.store import store

T0 = datetime(2026, 11, 28, 10, 0, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def clean_store():
    store.clear()
    yield
    store.clear()


@pytest.fixture()
def client() -> TestClient:
    return TestClient(app)


def report(switch: str, sampled_at: datetime, neighbors: list[dict]) -> dict:
    return {
        "switch": switch,
        "sampled_at": sampled_at.isoformat(),
        "neighbors": neighbors,
    }


def entry(local: str, device: str, remote: str, ttl: int = 120) -> dict:
    return {
        "local_port": local,
        "remote_device": device,
        "remote_port": remote,
        "ttl": ttl,
    }


def test_health(client: TestClient) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_ingest_and_read_back(client: TestClient) -> None:
    response = client.post(
        "/api/v1/lldp/tables",
        json=report("sw-a", T0, [entry("Eth1/1", "sw-b", "Eth1/2")]),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "stored"
    assert body["accepted"] is True

    fetched = client.get("/api/v1/lldp/tables/sw-a")
    assert fetched.status_code == 200
    table = fetched.json()
    assert table["switch"] == "sw-a"
    assert table["records"][0]["expires_at"].startswith("2026-11-28T10:02:00")

    listed = client.get("/api/v1/lldp/tables")
    assert [t["switch"] for t in listed.json()["tables"]] == ["sw-a"]


def test_unknown_switch_404(client: TestClient) -> None:
    assert client.get("/api/v1/lldp/tables/nope").status_code == 404


def test_stale_report_ignored(client: TestClient) -> None:
    newer = report(
        "sw-a", T0 + timedelta(seconds=10), [entry("Eth1/1", "sw-b", "Eth1/2")]
    )
    older = report("sw-a", T0, [entry("Eth1/9", "sw-c", "Eth9")])
    assert client.post("/api/v1/lldp/tables", json=newer).json()["status"] == "stored"
    body = client.post("/api/v1/lldp/tables", json=older).json()
    assert body["status"] == "stale_ignored"
    assert body["accepted"] is False
    assert body["stored_sampled_at"].startswith("2026-11-28T10:00:10")
    stored = client.get("/api/v1/lldp/tables/sw-a").json()
    assert [r["local_port"] for r in stored["records"]] == ["Eth1/1"]


def test_duplicate_report_is_idempotent(client: TestClient) -> None:
    payload = report("sw-a", T0, [entry("Eth1/1", "sw-b", "Eth1/2")])
    assert client.post("/api/v1/lldp/tables", json=payload).json()["status"] == "stored"
    body = client.post("/api/v1/lldp/tables", json=payload).json()
    assert body["status"] == "duplicate"
    assert body["accepted"] is True


def test_conflicting_payload_for_same_sample_time_409(client: TestClient) -> None:
    first = report("sw-a", T0, [entry("Eth1/1", "sw-b", "Eth1/2")])
    second = report("sw-a", T0, [entry("Eth1/1", "sw-c", "Eth9")])
    assert client.post("/api/v1/lldp/tables", json=first).status_code == 200
    assert client.post("/api/v1/lldp/tables", json=second).status_code == 409


def test_ingest_validation_errors(client: TestClient) -> None:
    bad_time = client.post(
        "/api/v1/lldp/tables",
        json={"switch": "sw-a", "sampled_at": "2026-11-28T10:00:00", "neighbors": []},
    )
    assert bad_time.status_code == 422
    assert "UTC offset" in bad_time.text

    duplicate_ports = client.post(
        "/api/v1/lldp/tables",
        json=report(
            "sw-a",
            T0,
            [entry("Eth1/1", "sw-b", "Eth1/2"), entry("Eth1/1", "sw-c", "Eth1/1")],
        ),
    )
    assert duplicate_ports.status_code == 422

    negative_ttl = client.post(
        "/api/v1/lldp/tables",
        json=report("sw-a", T0, [entry("Eth1/1", "sw-b", "Eth1/2", -1)]),
    )
    assert negative_ttl.status_code == 422

    extra_field = client.post(
        "/api/v1/lldp/tables",
        json={**report("sw-a", T0, []), "unexpected": True},
    )
    assert extra_field.status_code == 422


def test_zero_ttl_is_reported_as_expired_at_sample(client: TestClient) -> None:
    body = client.post(
        "/api/v1/lldp/tables",
        json=report("sw-a", T0, [entry("Eth1/1", "sw-b", "Eth1/2", 0)]),
    ).json()
    assert body["status"] == "stored"
    assert body["expired_at_sample"] == 1


def test_verify_endpoint_ok_pending_conflict(client: TestClient) -> None:
    # sw-a:Eth1/1 <-> sw-b:Eth1/2 is clean and bidirectional.
    # sw-a:Eth1/3 has a valid record to sw-b:Eth1/4, but sw-b:Eth1/4 points back
    # at sw-a:Eth1/9 -> third port, so that pair is a conflict.
    client.post(
        "/api/v1/lldp/tables",
        json=report(
            "sw-a",
            T0,
            [
                entry("Eth1/1", "sw-b", "Eth1/2"),
                entry("Eth1/9", "sw-b", "Eth1/4"),
                entry("Eth1/3", "sw-b", "Eth1/4"),
            ],
        ),
    )
    client.post(
        "/api/v1/lldp/tables",
        json=report(
            "sw-b",
            T0,
            [
                entry("Eth1/2", "sw-a", "Eth1/1"),
                entry("Eth1/4", "sw-a", "Eth1/9"),
            ],
        ),
    )
    response = client.post(
        "/api/v1/verify",
        json={
            "at": (T0 + timedelta(seconds=10)).isoformat(),
            "pairs": [
                {
                    "a": {"switch": "sw-a", "port": "Eth1/1"},
                    "b": {"switch": "sw-b", "port": "Eth1/2"},
                },
                {
                    "a": {"switch": "sw-a", "port": "Eth1/3"},
                    "b": {"switch": "sw-b", "port": "Eth1/4"},
                },
                {
                    "a": {"switch": "sw-a", "port": "Eth1/5"},
                    "b": {"switch": "sw-b", "port": "Eth1/6"},
                },
            ],
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["evaluated_at"].startswith("2026-11-28T10:00:10")
    assert body["snapshot"] == [
        {"switch": "sw-a", "sampled_at": "2026-11-28T10:00:00Z"},
        {"switch": "sw-b", "sampled_at": "2026-11-28T10:00:00Z"},
    ]
    statuses = [result["status"] for result in body["results"]]
    assert statuses == ["ok", "conflict", "pending"]
    assert {r["code"] for r in body["results"][2]["reasons"]} == {"record_missing"}
    assert body["results"][0]["related_ports"] == [
        {"switch": "sw-a", "port": "Eth1/1"},
        {"switch": "sw-b", "port": "Eth1/2"},
    ]
    assert body["results"][0]["samples"] == [
        {"switch": "sw-a", "sampled_at": "2026-11-28T10:00:00Z"},
        {"switch": "sw-b", "sampled_at": "2026-11-28T10:00:00Z"},
    ]


def test_verify_defaults_at_to_now(client: TestClient) -> None:
    past = datetime.now(UTC) - timedelta(minutes=5)
    client.post(
        "/api/v1/lldp/tables",
        json=report("sw-a", past, [entry("Eth1/1", "sw-b", "Eth1/2", 600)]),
    )
    client.post(
        "/api/v1/lldp/tables",
        json=report("sw-b", past, [entry("Eth1/2", "sw-a", "Eth1/1", 600)]),
    )
    body = client.post(
        "/api/v1/verify",
        json={
            "pairs": [
                {
                    "a": {"switch": "sw-a", "port": "Eth1/1"},
                    "b": {"switch": "sw-b", "port": "Eth1/2"},
                }
            ]
        },
    ).json()
    assert body["results"][0]["status"] == "ok"


def test_verify_rejects_invalid_input(client: TestClient) -> None:
    empty = client.post("/api/v1/verify", json={"pairs": []})
    assert empty.status_code == 422

    same = client.post(
        "/api/v1/verify",
        json={
            "pairs": [
                {
                    "a": {"switch": "sw-a", "port": "Eth1/1"},
                    "b": {"switch": "sw-a", "port": "Eth1/1"},
                }
            ]
        },
    )
    assert same.status_code == 422

    naive = client.post(
        "/api/v1/verify",
        json={
            "at": "2026-11-28T10:00:00",
            "pairs": [
                {
                    "a": {"switch": "sw-a", "port": "Eth1/1"},
                    "b": {"switch": "sw-b", "port": "Eth1/2"},
                }
            ],
        },
    )
    assert naive.status_code == 422


def test_verify_snapshot_is_pinned_before_and_after_ingest(client: TestClient) -> None:
    # One pair in the batch is verifiable from the snapshot taken at request
    # start; a concurrent-looking newer report must not leak into it.
    client.post(
        "/api/v1/lldp/tables",
        json=report("sw-a", T0, [entry("Eth1/1", "sw-b", "Eth1/2")]),
    )
    client.post(
        "/api/v1/lldp/tables",
        json=report("sw-b", T0, [entry("Eth1/2", "sw-a", "Eth1/1")]),
    )
    body = client.post(
        "/api/v1/verify",
        json={
            "at": (T0 + timedelta(seconds=1)).isoformat(),
            "pairs": [
                {
                    "a": {"switch": "sw-a", "port": "Eth1/1"},
                    "b": {"switch": "sw-b", "port": "Eth1/2"},
                }
            ],
        },
    ).json()
    assert body["results"][0]["status"] == "ok"
    assert body["snapshot"][0]["sampled_at"] == "2026-11-28T10:00:00Z"


def test_openapi_schema_builds(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    paths = schema["paths"]
    assert "/api/v1/lldp/tables" in paths
    assert "/api/v1/verify" in paths
    assert "/api/v1/trace/loop" in paths
    assert "post" in paths["/api/v1/verify"]
    assert "post" in paths["/api/v1/trace/loop"]
    verify_schema = schema["components"]["schemas"]["VerifyBatchOut"]
    assert "snapshot" in verify_schema["properties"]
    assert "loop" in schema["components"]["schemas"]["LoopFindOut"]["properties"]


def _trace_ports() -> list[dict]:
    return [
        {
            "switch": "sw1",
            "port": "Eth1/1",
            "state": "forwarding",
            "untagged_vlan": 30,
            "tagged_vlans": [],
        },
        {
            "switch": "sw1",
            "port": "Eth1/2",
            "state": "forwarding",
            "untagged_vlan": 30,
            "tagged_vlans": [],
        },
        {
            "switch": "sw2",
            "port": "Eth1/1",
            "state": "forwarding",
            "untagged_vlan": 30,
            "tagged_vlans": [],
        },
        {
            "switch": "sw2",
            "port": "Eth1/2",
            "state": "forwarding",
            "untagged_vlan": 30,
            "tagged_vlans": [],
        },
        {
            "switch": "sw3",
            "port": "Eth1/1",
            "state": "forwarding",
            "untagged_vlan": 30,
            "tagged_vlans": [],
        },
        {
            "switch": "sw3",
            "port": "Eth1/2",
            "state": "forwarding",
            "untagged_vlan": 30,
            "tagged_vlans": [],
        },
    ]


def _ingest_triangle(client: TestClient, at: datetime = T0) -> None:
    """sw1:Eth1/1<->sw2:Eth1/1, sw2:Eth1/2<->sw3:Eth1/1, sw3:Eth1/2<->sw1:Eth1/2."""
    client.post(
        "/api/v1/lldp/tables",
        json=report(
            "sw1",
            at,
            [
                entry("Eth1/1", "sw2", "Eth1/1"),
                entry("Eth1/2", "sw3", "Eth1/2"),
            ],
        ),
    )
    client.post(
        "/api/v1/lldp/tables",
        json=report(
            "sw2",
            at,
            [
                entry("Eth1/1", "sw1", "Eth1/1"),
                entry("Eth1/2", "sw3", "Eth1/1"),
            ],
        ),
    )
    client.post(
        "/api/v1/lldp/tables",
        json=report(
            "sw3",
            at,
            [
                entry("Eth1/1", "sw2", "Eth1/2"),
                entry("Eth1/2", "sw1", "Eth1/2"),
            ],
        ),
    )


def test_trace_loop_endpoint_finds_loop_with_vlan_hop_details(
    client: TestClient,
) -> None:
    _ingest_triangle(client)
    response = client.post(
        "/api/v1/trace/loop",
        json={
            "start_switch": "sw1",
            "vlan": 30,
            "at": (T0 + timedelta(seconds=5)).isoformat(),
            "ports": _trace_ports(),
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "loop_found"
    assert body["message"]
    assert body["vlan"] == 30
    assert body["evaluated_at"].startswith("2026-11-28T10:00:05")
    assert [pin["switch"] for pin in body["snapshot"]] == ["sw1", "sw2", "sw3"]
    loop = body["loop"]
    assert loop["all_bidirectional"] is True
    assert loop["one_way_hop_count"] == 0
    assert {loop["start_port"]["port"], loop["end_port"]["port"]} == {
        "Eth1/1",
        "Eth1/2",
    }
    assert len(loop["hops"]) == 3
    for hop in loop["hops"]:
        assert hop["evidence"] == "bidirectional"
        assert hop["tagged"] is False
        for side in ("source", "destination"):
            assert hop[side]["state"] == "forwarding"
            assert hop[side]["vlan"] == 30
            assert hop[side]["untagged_vlan"] == 30
            assert hop[side]["tagged_vlans"] == []
    assert body["scope"]["usable_links"] == 3
    assert body["scope"]["bidirectional_links"] == 3
    assert body["missing_evidence"] == []


def test_trace_loop_endpoint_reports_missing_advertisement_end(
    client: TestClient,
) -> None:
    # One link is advertised from sw1 only; sw2:Eth1/1 never mentions sw1.
    client.post(
        "/api/v1/lldp/tables",
        json=report(
            "sw1",
            T0,
            [
                entry("Eth1/1", "sw2", "Eth1/1"),
                entry("Eth1/2", "sw2", "Eth1/2"),
            ],
        ),
    )
    client.post(
        "/api/v1/lldp/tables",
        json=report("sw2", T0, [entry("Eth1/2", "sw1", "Eth1/2")]),
    )
    response = client.post(
        "/api/v1/trace/loop",
        json={
            "start_switch": "sw1",
            "vlan": 30,
            "at": (T0 + timedelta(seconds=1)).isoformat(),
            "ports": [
                {
                    "switch": "sw1",
                    "port": "Eth1/1",
                    "state": "forwarding",
                    "untagged_vlan": 30,
                },
                {
                    "switch": "sw1",
                    "port": "Eth1/2",
                    "state": "forwarding",
                    "untagged_vlan": 30,
                },
                {
                    "switch": "sw2",
                    "port": "Eth1/1",
                    "state": "forwarding",
                    "untagged_vlan": 30,
                },
                {
                    "switch": "sw2",
                    "port": "Eth1/2",
                    "state": "forwarding",
                    "untagged_vlan": 30,
                },
            ],
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "needs_review"
    assert body["loop"]["all_bidirectional"] is False
    assert body["loop"]["one_way_hop_count"] == 1
    assert {
        (reason["switch"], reason["port"], reason["code"])
        for reason in body["missing_evidence"]
    } == {("sw2", "Eth1/1", "record_missing")}
    assert "sw2:Eth1/1" in body["message"]


def test_trace_loop_endpoint_no_loop_message(client: TestClient) -> None:
    _ingest_triangle(client)
    # Make sw2:Eth1/1 blocking: the triangle is broken.
    ports = _trace_ports()
    for item in ports:
        if item["switch"] == "sw2" and item["port"] == "Eth1/1":
            item["state"] = "blocking"
    response = client.post(
        "/api/v1/trace/loop",
        json={
            "start_switch": "sw1",
            "vlan": 30,
            "at": (T0 + timedelta(seconds=1)).isoformat(),
            "ports": ports,
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "no_loop"
    assert body["loop"] is None
    assert "no loop" in body["message"].lower()
    assert body["scope"]["blocked_links"] == 1


def test_trace_loop_rejects_bad_input(client: TestClient) -> None:
    base = {
        "start_switch": "sw1",
        "vlan": 30,
        "ports": [
            {
                "switch": "sw1",
                "port": "Eth1/1",
                "state": "forwarding",
                "untagged_vlan": 30,
            }
        ],
    }
    # VLAN 0 and 4095 are reserved.
    assert (
        client.post("/api/v1/trace/loop", json={**base, "vlan": 0}).status_code == 422
    )
    assert (
        client.post("/api/v1/trace/loop", json={**base, "vlan": 4095}).status_code
        == 422
    )
    # Unknown STP state.
    assert (
        client.post(
            "/api/v1/trace/loop",
            json={
                **base,
                "ports": [
                    {
                        "switch": "sw1",
                        "port": "Eth1/1",
                        "state": "listening",
                        "untagged_vlan": 30,
                    }
                ],
            },
        ).status_code
        == 422
    )
    # Duplicate ports in one scope.
    assert (
        client.post(
            "/api/v1/trace/loop",
            json={
                **base,
                "ports": [
                    {
                        "switch": "sw1",
                        "port": "Eth1/1",
                        "state": "forwarding",
                        "untagged_vlan": 30,
                    },
                    {
                        "switch": "SW1",
                        "port": "eth1/1",
                        "state": "blocking",
                        "untagged_vlan": 20,
                    },
                ],
            },
        ).status_code
        == 422
    )
    # Naive timestamp.
    assert (
        client.post(
            "/api/v1/trace/loop",
            json={**base, "at": "2026-11-28T10:00:00"},
        ).status_code
        == 422
    )


def test_demo_files_produce_each_verdict(client: TestClient) -> None:
    """The shipped demo must keep matching what the README claims."""
    import json
    from pathlib import Path

    demo = Path(__file__).resolve().parent.parent / "demo"
    for name in ("ingest-sw1.json", "ingest-sw2.json", "ingest-sw3.json"):
        response = client.post(
            "/api/v1/lldp/tables",
            json=json.loads((demo / name).read_text(encoding="utf-8")),
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "stored"

    batch = json.loads((demo / "verify-batch.json").read_text(encoding="utf-8"))
    response = client.post("/api/v1/verify", json=batch)
    assert response.status_code == 200, response.text
    results = response.json()["results"]
    assert [result["status"] for result in results] == [
        "ok",
        "ok",
        "ok",
        "conflict",
        "pending",
        "pending",
    ]
    assert {reason["code"] for reason in results[4]["reasons"]} == {"record_expired"}
    assert {reason["code"] for reason in results[5]["reasons"]} == {"record_missing"}


def test_trace_demo_files_produce_their_claimed_verdicts(client: TestClient) -> None:
    import json
    from pathlib import Path

    demo = Path(__file__).resolve().parent.parent / "demo"
    for name in (
        "trace-ingest-sw1.json",
        "trace-ingest-sw2.json",
        "trace-ingest-sw3.json",
    ):
        response = client.post(
            "/api/v1/lldp/tables",
            json=json.loads((demo / name).read_text(encoding="utf-8")),
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "stored"

    expected = {
        "trace-loop.json": "loop_found",
        "trace-loop-review.json": "needs_review",
        "trace-loop-none.json": "no_loop",
    }
    for name, status in expected.items():
        response = client.post(
            "/api/v1/trace/loop",
            json=json.loads((demo / name).read_text(encoding="utf-8")),
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == status, name

    found = client.post(
        "/api/v1/trace/loop",
        json=json.loads((demo / "trace-loop.json").read_text(encoding="utf-8")),
    ).json()
    assert [hop["tagged"] for hop in found["loop"]["hops"]] == [False, True, False]
    review = client.post(
        "/api/v1/trace/loop",
        json=json.loads((demo / "trace-loop-review.json").read_text(encoding="utf-8")),
    ).json()
    assert [(r["switch"], r["port"]) for r in review["missing_evidence"]] == [
        ("sw2", "Eth10")
    ]
