"""API tests — the HTTP layer returns what the core computes.

Uses a temporary database so the real data/cha-bagan.db is untouched.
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
        db_path=tmp_path / "api.db",
    )
    with TestClient(app) as test_client:
        yield test_client


def test_health(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["config"]["slo_objective"] == 0.999
    assert body["config"]["tiers"] == 4
    assert body["scenarios_loaded"] == 0


def test_scenarios_lists_all_eight(client):
    resp = client.get("/scenarios")
    assert resp.status_code == 200
    scenarios = resp.json()["scenarios"]
    assert [s["id"] for s in scenarios] == list("ABCDEFGH")
    assert all(s["loaded"] is False for s in scenarios)


def test_sli_scenario_b_honest_007_percent(client):
    resp = client.get("/sli?scenario=B")
    assert resp.status_code == 200
    body = resp.json()
    assert body["raw"]["error_rate"] == pytest.approx(0.142, abs=1e-9)
    assert body["honest"]["error_rate"] == pytest.approx(18 / 25758, abs=1e-9)
    assert body["honest"]["sli"] == pytest.approx(1 - 18 / 25758, abs=1e-9)
    assert body["exclusions"][0] == {"rule": "canary", "removed": 4242}
    # Loading through the API persists: a second call is a cache hit.
    assert client.get("/sli?scenario=B").status_code == 200
    assert client.get("/health").json()["scenarios_loaded"] == 1


def test_sli_scenario_a_honest_142_percent(client):
    resp = client.get("/sli?scenario=A")
    assert resp.status_code == 200
    body = resp.json()
    assert body["honest"]["error_rate"] == pytest.approx(0.142, abs=1e-9)
    assert all(e["removed"] == 0 for e in body["exclusions"])


def test_burn_rate_scenario_a(client):
    resp = client.get("/burn-rate?scenario=A")
    assert resp.status_code == 200
    body = resp.json()
    assert body["burn_rates"]["honest_5m_burn"] == pytest.approx(142.0, abs=1e-6)
    assert body["burn_rates"]["raw_5m_burn"] == pytest.approx(142.0, abs=1e-6)
    assert len(body["tiers"]) == 4
    tier1 = body["tiers"][0]
    assert tier1["long_window_burn"] == pytest.approx(11.83, abs=0.01)
    assert tier1["short_window_burn"] == pytest.approx(142.0, abs=1e-6)
    assert tier1["fires"] is False
    # The stated assumption travels with the answer.
    assert "clean" in body["long_window_assumption"]["prior"]
    assert "P1 #5" in body["long_window_assumption"]["note"]
    assert body["page_decision"]["decision"] == "NO_PAGE"


def test_burn_rate_scenario_b_no_page(client):
    resp = client.get("/burn-rate?scenario=B")
    assert resp.status_code == 200
    body = resp.json()
    assert body["burn_rates"]["honest_5m_burn"] == pytest.approx(0.7, abs=0.01)
    assert body["page_decision"]["decision"] == "NO_PAGE"


def test_unknown_scenario_is_404(client):
    assert client.get("/sli?scenario=Z").status_code == 404
    assert client.get("/burn-rate?scenario=Z").status_code == 404
    assert client.post("/scenarios/Z/load").status_code == 404


def test_load_endpoint_is_idempotent(client):
    first = client.post("/scenarios/A/load")
    assert first.status_code == 200
    assert first.json()["rows"] == 30000
    second = client.post("/scenarios/A/load")
    assert second.status_code == 200
    assert second.json()["rows"] == 30000
    assert client.get("/sli?scenario=A").json()["total_requests"] == 30000


def test_ui_served_at_root(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert "Judgement 2" in resp.text
    assert "Judgement 2 — attribution (R2)" in resp.text
    assert "Blast radius &amp; severity (R3)" in resp.text
    assert "Official organizer fixtures (corrected reading)" in resp.text


def test_attribute_endpoint(client):
    resp = client.get("/attribute?scenario=A")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ATTRIBUTED"
    assert data["object_name"] == "ledger-service"
    assert data["change_event"]["id"] == "a41f9c2"
    assert {link["kind"] for link in data["evidence"]} >= {
        "metric",
        "log",
        "trace",
    }


def test_blast_radius_endpoint(client):
    resp = client.get("/blast-radius?scenario=E")
    assert resp.status_code == 200
    data = resp.json()
    assert data["severity"] == "SEV-2"
    assert data["named_entity"] == "payments-api-7d9f8c6b5-x4k2p"


def test_attribute_unknown_scenario_404(client):
    assert client.get("/attribute?scenario=Z").status_code == 404
    assert client.get("/blast-radius?scenario=Z").status_code == 404
