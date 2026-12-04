"""Phase 5 API tests — R10+R11+R12 over HTTP.

Uses a temporary database so the real data/cha-bagan.db is untouched.
The attribution reads the backends the Collector filled, never the raw
fixture file; the saga runs against the fixture's own change events.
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
        db_path=tmp_path / "api5.db",
    )
    with TestClient(app) as test_client:
        yield test_client


def _create(client, scenario):
    response = client.post("/incidents", json={"scenario": scenario})
    assert response.status_code == 201, response.text
    return response.json()


# ------------------------------------------------------------ R10

def test_candidates_i_ranks_both_changes(client):
    response = client.get("/attribution/candidates?scenario=I")
    assert response.status_code == 200
    body = response.json()
    assert body["scenario_id"] == "I"
    assert body["status"] == "ATTRIBUTED"
    assert body["mechanism"] == "pool_overflow"
    assert body["top_candidate"]["id"] == "d41c9e0"
    assert "UO at reporter=source" in body["discriminator"]
    by_id = {c["id"]: c for c in body["candidates"]}
    assert by_id["services"]["status"] == "ruled_out"
    sources = {s["source"]: s for s in body["sources_searched"]}
    assert set(sources) == {"git", "gitops", "k8s_audit", "feature_flag"}


def test_candidates_j_rules_out_the_innocent_commit(client):
    body = client.get("/attribution/candidates?scenario=J").json()
    assert body["status"] == "ATTRIBUTED"
    assert body["strength"] == "correlated"
    assert body["top_candidate"]["id"] == "0be7f11"
    innocent = [c for c in body["candidates"] if c["id"] == "77c2d10"]
    assert innocent[0]["status"] == "ruled_out"


def test_candidates_k_finds_the_flag_flip(client):
    body = client.get("/attribution/candidates?scenario=K").json()
    assert body["top_candidate"]["source"] == "feature_flag"
    assert body["top_candidate"]["id"] == "ledger.strict-idempotency"


def test_candidates_l_exonerates_the_mesh(client):
    body = client.get("/attribution/candidates?scenario=L").json()
    assert body["status"] == "ATTRIBUTED"
    assert body["top_candidate"] is None
    assert body["dependency"]["object_name"] == "ledger-service/db"
    assert body["exonerations"][0]["what"] == "mesh config"


def test_candidates_unknown_scenario_is_404(client):
    assert client.get("/attribution/candidates?scenario=ZZ").status_code == 404


def test_ui_serves_r10_r12_section(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "R10" in response.text
    assert "attribution/candidates" in response.text
    assert "revert-pr" in response.text
    assert "Two-part verification" in response.text
    assert "cause removed" in response.text.lower() or "Cause removed" in response.text


# ------------------------------------------------------------ incidents

def test_create_advanced_incident_i(client):
    body = _create(client, "I")
    assert body["scenario_id"] == "I"
    assert body["status"] == "ATTRIBUTED"
    assert body["severity"] == "SEV-2"
    assert body["attribution"]["top_candidate"]["id"] == "d41c9e0"
    # A second create returns the existing incident, no duplicate.
    again = client.post("/incidents", json={"scenario": "I"})
    assert again.status_code == 200
    assert again.json()["existing"] is True
    assert again.json()["id"] == body["id"]


def test_create_advanced_incident_j_is_sev3_latent(client):
    body = _create(client, "J")
    assert body["status"] == "ATTRIBUTED"
    assert body["severity"] == "SEV-3"
    assert body["attribution"]["strength"] == "correlated"


# ------------------------------------------------------------ R11 saga

def test_saga_flow_i_waits_for_approval_then_sync(client):
    incident = _create(client, "I")
    incident_id = incident["id"]
    pr = client.post(f"/incidents/{incident_id}/revert-pr", json={})
    assert pr.status_code == 201, pr.text
    run = pr.json()
    assert run["status"] == "awaiting_approval"
    assert run["pr"]["status"] == "open"
    assert run["pr"]["diff"]["field"].endswith("http1MaxPendingRequests")
    assert run["pr"]["diff"]["to_value"] == "1024"
    # The incident mirrors the saga: awaiting approval.
    assert client.get(f"/incidents/{incident_id}").json()["status"] == (
        "AWAITING_APPROVAL"
    )
    # Re-opening the PR is idempotent.
    again = client.post(f"/incidents/{incident_id}/revert-pr", json={})
    assert again.status_code == 200
    assert again.json()["existing"] is True
    # Approve → merged; the saga waits for the sync.
    approved = client.post(
        f"/incidents/{incident_id}/saga",
        json={"action": "approve", "approver": "tanvir.ahmed@kolapata.example"},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "awaiting_sync"
    assert approved.json()["pr"]["status"] == "merged"
    # Advance with the simulated controller sync → waits for
    # post-revert telemetry (it does not guess the recovery).
    advanced = client.post(
        f"/incidents/{incident_id}/saga",
        json={"action": "advance", "simulate": {"sync_confirmed": True}},
    )
    assert advanced.status_code == 200, advanced.text
    assert advanced.json()["status"] == "awaiting_verification"
    assert client.get(f"/incidents/{incident_id}/saga").status_code == 200
    assert (
        client.get(f"/incidents/{incident_id}/verification").status_code
        == 404
    )


def test_saga_requires_approver(client):
    incident = _create(client, "I")
    client.post(f"/incidents/{incident['id']}/revert-pr", json={})
    response = client.post(
        f"/incidents/{incident['id']}/saga", json={"action": "approve"}
    )
    assert response.status_code == 422


def test_saga_without_pr_is_409(client):
    incident = _create(client, "I")
    response = client.post(
        f"/incidents/{incident['id']}/saga", json={"action": "start"}
    )
    assert response.status_code == 409


# ------------------------------------------------------------ R12 (M)

def test_m_full_saga_ends_cause_removed_symptom_persists(client):
    incident = _create(client, "M")
    incident_id = incident["id"]
    assert incident["status"] == "ATTRIBUTED"
    assert incident["severity"] == "SEV-2"
    pr = client.post(f"/incidents/{incident_id}/revert-pr", json={})
    assert pr.status_code == 201, pr.text
    run = pr.json()
    # The revert is already in Git and synced: no PR, the saga
    # runs straight through to verify.
    assert run["status"] == "done"
    assert run["already_applied"] is True
    assert run["pr"] is None
    verification = run["verification"]
    assert verification is not None
    assert verification["status"] == "cause_removed_symptom_persists"
    assert verification["close_allowed"] is False
    assert verification["cause_removed"]["removed"] is True
    assert verification["symptom_resolved"]["resolved"] is False
    assert len(verification["held_steps"]) == 1
    assert verification["held_steps"][0]["action"] == "circuit_break"
    # The stored verification reads back, and the incident is
    # VERIFYING — not closed, not looping.
    stored = client.get(f"/incidents/{incident_id}/verification")
    assert stored.status_code == 200
    assert stored.json()["status"] == "cause_removed_symptom_persists"
    view = client.get(f"/incidents/{incident_id}").json()
    assert view["status"] == "VERIFYING"
    # Closure without a verified recovery is refused.
    closure = client.post(
        f"/incidents/{incident_id}/closure",
        json={"actor": "sre-demo", "note": "closing anyway"},
    )
    assert closure.status_code == 409
