"""Phase 4 API tests — R7+R8+R9 over HTTP.

Uses a temporary database so the real data/cha-bagan.db is untouched.
The 72h evaluation and the evidence queries read the backends the
Collector filled, never the raw fixture file.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app


@pytest.fixture()
def client(project_root, tmp_path):
    app = create_app(
        config_path=project_root / "config.yaml",
        fixtures_dir=project_root / "fixtures",
        db_path=tmp_path / "api4.db",
    )
    with TestClient(app) as test_client:
        yield test_client


def test_telemetry_status_reports_stand_in(client):
    response = client.get("/telemetry/status")
    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "stand-in"
    assert body["degraded"] is False
    assert body["reachable"] is True
    assert "tail_sampling" in body["pipelines"]["traces"]["processors"]
    assert body["backends"]["traces"]["store"] == "telemetry_spans"
    assert body["backends"]["logs"]["store"] == "telemetry_logs"
    assert body["backends"]["metrics"]["store"] == "telemetry_counters"


def test_advanced_scenarios_list(client):
    response = client.get("/advanced-scenarios")
    assert response.status_code == 200
    ids = [s["id"] for s in response.json()["scenarios"]]
    assert ids == ["I", "J", "K", "L", "M", "N", "O", "P", "Q"]
    assert response.json()["variants"], "variants must be listed"


def test_ingest_then_slo72(client):
    ingest = client.post("/telemetry/ingest", json={"scenario": "I"})
    assert ingest.status_code == 200
    assert ingest.json()["status"] == "accepted"
    response = client.get("/slo72?scenario=I")
    assert response.status_code == 200
    body = response.json()
    assert body["scenario_id"] == "I"
    assert body["points"] == 4320
    assert len(body["tiers"]) == 4
    assert body["no_data_alerts"], "the scrape gap must alert"
    merchants = {m["merchant"]: m for m in body["merchants"]}
    assert merchants["M-1007"]["hidden_in_aggregate"] is True
    assert merchants["M-1007"]["recent"]["error_rate"] == 1.0
    # Re-ingest is idempotent: the same counts come back.
    again = client.post("/telemetry/ingest", json={"scenario": "I"})
    assert again.status_code == 200
    status = client.get("/telemetry/status").json()
    assert status["backends"]["metrics"]["points"] == 20 * 4320


def test_slo72_latency_gray_failure(client):
    response = client.get("/slo72?scenario=N")
    assert response.status_code == 200
    body = response.json()
    latency = body["latency"][0]
    assert latency["fires"] is True
    assert body["page_decision"]["decision"] == "NO_PAGE"


def test_evidence_query_and_bundle(client):
    client.post("/telemetry/ingest", json={"scenario": "I"})
    query = (
        'sum(increase(istio_requests_total{reporter="source",'
        'destination_service="ledger-service",'
        'response_flags="UO"}[30m]))'
    )
    response = client.get("/evidence", params={"scenario": "I", "query": query})
    assert response.status_code == 200
    body = response.json()
    assert body["query"]["kind"] == "promql"
    assert body["query"]["value"] > 0
    joins = {j["join_type"]: j for j in body["joins"]}
    assert joins["trace_id"]["status"] == "joined"
    assert joins["x-request-id"]["status"] == "gap"
    assert joins["exemplar"]["status"] == "gap"
    assert body["gaps"], "failed joins must be reported as gaps"

    bundle = client.get("/evidence/bundle?scenario=P")
    assert bundle.status_code == 200
    assert bundle.json()["insufficient_evidence"] is True


def test_evidence_rejects_bad_query(client):
    response = client.get(
        "/evidence", params={"scenario": "I", "query": "histogram_quantile(0.99, x)"}
    )
    assert response.status_code == 422


def test_outage_degrades_and_recovery_restores(client):
    client.post("/telemetry/ingest", json={"scenario": "I"})
    outage = client.post(
        "/telemetry/collector/outage", json={"seconds": 90}
    )
    assert outage.status_code == 200
    assert outage.json()["degraded"] is True
    status = client.get("/telemetry/status").json()
    assert status["degraded"] is True
    # Stored data still serves while degraded.
    slo = client.get("/slo72?scenario=I")
    assert slo.status_code == 200
    assert slo.json()["scenario_id"] == "I"
    # A scenario with nothing stored yet is queued, not computed.
    queued = client.post("/telemetry/ingest", json={"scenario": "J"})
    assert queued.status_code == 200
    assert queued.json()["status"] == "queued"
    missing = client.get("/slo72?scenario=J")
    assert missing.status_code == 503
    assert missing.json()["detail"]["error"] == "COLLECTOR_DEGRADED"
    # Recovery drains the outbox; J becomes available.
    recovered = client.post("/telemetry/collector/recover", json={})
    assert recovered.status_code == 200
    assert recovered.json()["status"] == "recovered"
    assert client.get("/telemetry/status").json()["degraded"] is False
    slo_j = client.get("/slo72?scenario=J")
    assert slo_j.status_code == 200
    assert slo_j.json()["points"] == 4320


def test_unknown_advanced_scenario_is_404(client):
    assert client.get("/slo72?scenario=Z").status_code == 404
    assert client.get("/evidence/bundle?scenario=Z").status_code == 404
    response = client.post("/telemetry/ingest", json={"scenario": "Z"})
    assert response.status_code == 404


def test_ui_serves_part_two_section(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "Part II" in response.text
    assert "slo72" in response.text
    assert "telemetry/status" in response.text
