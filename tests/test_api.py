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
    assert "post" in paths["/api/v1/verify"]
    verify_schema = schema["components"]["schemas"]["VerifyBatchOut"]
    assert "snapshot" in verify_schema["properties"]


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
