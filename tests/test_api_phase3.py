"""Phase 3 API tests — the full chain over HTTP (R4+R5+R6).

Uses a temporary database so the real data/cha-bagan.db is untouched.
The post-action observation window in the verify tests is supplied
by the test, labelled as simulated: in production it is fresh live
telemetry. The platform never invents a recovery.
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
        db_path=tmp_path / "api3.db",
    )
    with TestClient(app) as test_client:
        yield test_client


def _clean_window(n: int = 300, failures: int = 0) -> list[dict]:
    """A post-action observation window: n requests, `failures`
    of them failed. Labelled simulated by the caller."""
    rows = []
    for i in range(n):
        rows.append(
            {
                "id": f"REQ-{i + 1:05d}",
                "timestamp": i,
                "route": "/v1/payments/charge",
                "service": "payments-api",
                "outcome": "error" if i < failures else "success",
                "attempt_number": 1,
                "is_canary": False,
                "mesh_rejected": False,
                "latency_ms": 40,
            }
        )
    return rows


def _events(incident: dict, event_type: str) -> list[dict]:
    return [e for e in incident["history"] if e["event_type"] == event_type]


def _action(incident: dict, level: str) -> dict:
    return next(
        a for a in incident["plan"]["actions"] if a["ladder_level"] == level
    )


# ---------------------------------------------------------------- chain


def test_chain_a_awaits_approval_and_executes_breaker(client):
    resp = client.post("/incidents", json={"scenario": "A"})
    assert resp.status_code == 201
    incident = resp.json()
    assert incident["id"] == "INC-A-001"
    assert incident["status"] == "AWAITING_APPROVAL"
    assert incident["severity"] == "SEV-2"
    assert incident["attribution"]["object_name"] == "ledger-service"
    assert incident["attribution"]["change_event"]["id"] == "a41f9c2"
    # The breaker auto-executed; the rollback waits for a human.
    assert len(incident["executions"]) == 1
    assert incident["executions"][0]["action"] == "circuit_break"
    assert _action(incident, "roll_back")["status"] == "held"
    # The full history is recorded, in order.
    types = [e["event_type"] for e in incident["history"]]
    assert types == [
        "incident_detected",
        "indicator_computed",
        "cause_attributed",
        "severity_changed",
        "plan_proposed",
        "action_executed",
        "approval_requested",
    ]
    approval = _events(incident, "approval_requested")[0]
    assert "farhana.akter@kolapata.example" in approval["note"]
    assert "10 minutes" in approval["note"]
    # A second run returns the same incident — no duplicate, no loop.
    again = client.post("/incidents", json={"scenario": "A"})
    assert again.status_code == 200
    assert again.json()["id"] == "INC-A-001"
    assert again.json()["existing"] is True
    assert len(client.get("/incidents").json()["incidents"]) == 1


def test_chain_f_proposes_only_no_auto_execute(client):
    incident = client.post("/incidents", json={"scenario": "F"}).json()
    assert incident["status"] == "AWAITING_APPROVAL"
    assert incident["executions"] == []
    approval = _events(incident, "approval_requested")[0]
    assert "tanvir.ahmed@kolapata.example" in approval["note"]
    assert "22 minutes" in approval["note"]
    assert "EMERGENCY-1142" in approval["note"] or "emergency" in approval["note"]
    # The audit trail names the principal, the age and the reason.
    rollback = _action(incident, "roll_back")
    assert rollback["deciding_guard"] == "human_recency"


def test_chain_g_refuses_and_escalates(client):
    incident = client.post("/incidents", json={"scenario": "G"}).json()
    assert incident["status"] == "ESCALATED"
    assert incident["executions"] == []
    assert incident["plan"]["approval_state"] == "refused"
    assert incident["plan"]["escalate"] is True
    refused = _events(incident, "action_refused")
    assert refused, "the refusal must be recorded"
    assert "argocd" in refused[0]["note"]
    escalated = _events(incident, "incident_escalated")
    assert len(escalated) == 1
    assert "self_heal" in escalated[0]["note"]
    # A second run does not loop: the same escalated incident.
    again = client.post("/incidents", json={"scenario": "G"}).json()
    assert again["id"] == incident["id"]
    assert again["status"] == "ESCALATED"
    assert again["executions"] == []


def test_chain_h_escalates_with_evidence_bundle_no_loop(client):
    incident = client.post("/incidents", json={"scenario": "H"}).json()
    assert incident["status"] == "ESCALATED"
    assert incident["severity"] == "SEV-1"
    assert incident["executions"] == []
    escalated = _events(incident, "incident_escalated")[0]
    bundle = escalated["data"]["evidence_bundle"]
    types = [item["type"] for item in bundle]
    assert "prior_attempt_failed" in types
    assert "rollback_target_invalid" in types
    prior = next(i for i in bundle if i["type"] == "prior_attempt_failed")
    assert prior["applied_value"] == "0"
    assert prior["post_error_rate"] == pytest.approx(1.0)
    assert prior["post_requests"] == 18000
    # Second run: still escalated, still no executions.
    again = client.post("/incidents", json={"scenario": "H"}).json()
    assert again["status"] == "ESCALATED"
    assert again["executions"] == []
    assert len(_events(again, "incident_escalated")) == 1


def test_chain_b_auto_executes_to_verifying(client):
    incident = client.post("/incidents", json={"scenario": "B"}).json()
    assert incident["status"] == "VERIFYING"
    assert {e["action"] for e in incident["executions"]} == {
        "circuit_break", "fall_back",
    }
    assert _events(incident, "approval_requested") == []


def test_chain_d_auto_executes_to_verifying(client):
    incident = client.post("/incidents", json={"scenario": "D"}).json()
    assert incident["status"] == "VERIFYING"
    assert {e["action"] for e in incident["executions"]} == {
        "circuit_break", "roll_back",
    }


def test_status_readable_while_service_is_down(client):
    """H is the service fully down (65.7% errors). The platform's
    own status and history stay readable (R6)."""
    client.post("/incidents", json={"scenario": "H"})
    resp = client.get("/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["incidents"]["total"] == 1
    assert body["incidents"]["by_status"] == {"ESCALATED": 1}
    assert body["history_events"] > 0
    history = client.get("/history/INC-H-001")
    assert history.status_code == 200
    assert len(history.json()["events"]) > 0
    assert client.get("/incidents?status=ESCALATED").json()["incidents"][0]["id"] == "INC-H-001"


# ------------------------------------------------------- approve/execute


def test_full_chain_a_approve_execute_verify_close(client):
    incident = client.post("/incidents", json={"scenario": "A"}).json()
    incident_id = incident["id"]
    rollback = _action(incident, "roll_back")

    # Closure before any verification is refused (409) and recorded.
    refused = client.post(
        f"/incidents/{incident_id}/closure",
        json={"actor": "sre-demo", "note": "too early"},
    )
    assert refused.status_code == 409
    assert refused.json()["detail"]["error"] == "CLOSURE_REQUIRES_VERIFICATION"
    after = client.get(f"/incidents/{incident_id}").json()
    assert _events(after, "action_refused"), "the refusal is recorded"
    assert after["status"] == "AWAITING_APPROVAL"

    # Executing the held rollback without approval is refused with
    # the recent-human-change 409 (distinct from plain approval).
    direct = client.post(
        f"/incidents/{incident_id}/actions",
        json={
            "action_id": rollback["id"],
            "idempotency_key": rollback["idempotency_key"],
            "actor": "auto-agent",
        },
    )
    assert direct.status_code == 409
    assert direct.json()["detail"]["error"] == "RECENT_HUMAN_CHANGE"
    assert "farhana.akter" in direct.json()["detail"]["message"]

    # Approve the plan (alias endpoint), then the rollback executes.
    approved = client.post(
        f"/incidents/{incident_id}/approve", json={"actor": "sre-demo"}
    )
    assert approved.status_code == 200
    assert approved.json()["status"] == "VERIFYING"
    assert approved.json()["decision_state"]["plan"] == "approved"
    executions = approved.json()["executions"]
    assert {e["action"] for e in executions} == {"circuit_break", "roll_back"}
    rollback_exec = next(e for e in executions if e["action"] == "roll_back")
    assert rollback_exec["outcome"]["before_value"] == "20"
    assert rollback_exec["outcome"]["after_value"] == "200"

    # Replay the same action: 200, original outcome, no double effect.
    replay = client.post(
        f"/incidents/{incident_id}/actions",
        json={
            "action_id": rollback["id"],
            "idempotency_key": rollback["idempotency_key"],
            "actor": "sre-demo",
        },
    )
    assert replay.status_code == 200
    assert replay.json()["status"] == "replayed"
    assert replay.json()["outcome"]["after_value"] == "200"
    after = client.get(f"/incidents/{incident_id}").json()
    assert len(after["executions"]) == 2
    assert len(_events(after, "action_replayed")) == 1

    # Verify with a clean post-action window (simulated, labelled).
    verified = client.post(
        f"/incidents/{incident_id}/verification",
        json={
            "actor": "sre-demo",
            "observations": _clean_window(300, 0),
            "window_start": "2026-12-03T02:05:00+06:00",
            "window_end": "2026-12-03T02:10:00+06:00",
            "source": "demo-simulated-post-action-window",
        },
    )
    assert verified.status_code == 200
    assert verified.json()["status"] == "VERIFYING"
    assert verified.json()["decision_state"]["verification"] == "recovered"
    assert _events(verified.json(), "recovery_verified")

    # Now closure succeeds, with the budget consumed recorded.
    closed = client.post(
        f"/incidents/{incident_id}/closure",
        json={"actor": "sre-demo", "note": "indicator back within objective"},
    )
    assert closed.status_code == 200
    assert closed.json()["status"] == "RESOLVED"
    assert closed.json()["error_budget"]["consumed"] == 4260
    resolved = _events(closed.json(), "incident_resolved")[0]
    assert "4260" in resolved["note"]
    # A new run after resolution is a recurrence, linked to the old one.
    again = client.post("/incidents", json={"scenario": "A"})
    assert again.status_code == 201
    assert again.json()["id"] == "INC-A-002"
    assert again.json()["previous_incident_id"] == "INC-A-001"


def test_approve_single_action_then_rest(client):
    incident = client.post("/incidents", json={"scenario": "E"}).json()
    incident_id = incident["id"]
    assert incident["status"] == "AWAITING_APPROVAL"
    quarantine = _action(incident, "quarantine")
    # Approve only the quarantine; the incident stays awaiting
    # approval only while a held action remains — quarantine was the
    # only held one, so it proceeds to VERIFYING.
    approved = client.post(
        f"/incidents/{incident_id}/approvals",
        json={
            "decision": "approve",
            "action_id": quarantine["id"],
            "actor": "sre-demo",
        },
    )
    assert approved.status_code == 200
    assert approved.json()["status"] == "VERIFYING"
    assert approved.json()["decision_state"]["plan"] == "approved"
    assert {e["action"] for e in approved.json()["executions"]} == {
        "refresh", "quarantine",
    }


def test_reject_plan_returns_to_review(client):
    incident = client.post("/incidents", json={"scenario": "A"}).json()
    incident_id = incident["id"]
    rejected = client.post(
        f"/incidents/{incident_id}/approvals",
        json={"decision": "reject", "actor": "sre-demo", "note": "not convinced"},
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "NEEDS_REVIEW"
    assert rejected.json()["decision_state"]["plan"] == "rejected"
    assert _events(rejected.json(), "action_refused")


def test_approve_from_wrong_status_is_409(client):
    incident = client.post("/incidents", json={"scenario": "B"}).json()
    # B auto-executed to VERIFYING — nothing awaits approval.
    resp = client.post(
        f"/incidents/{incident['id']}/approvals",
        json={"decision": "approve", "actor": "sre-demo"},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["error"] == "INVALID_TRANSITION"
    assert "VERIFYING" in resp.json()["detail"]["message"]


def test_execute_unknown_action_is_404(client):
    incident = client.post("/incidents", json={"scenario": "A"}).json()
    resp = client.post(
        f"/incidents/{incident['id']}/actions",
        json={
            "action_id": "ACT-999",
            "idempotency_key": "roll_back:x:1",
            "actor": "sre-demo",
        },
    )
    assert resp.status_code == 404


# ------------------------------------------------- verify / re-plan


def test_failed_verification_returns_to_planning_then_escalates(client):
    incident = client.post("/incidents", json={"scenario": "B"}).json()
    incident_id = incident["id"]
    failing = _clean_window(300, 150)  # 50% errors — still burning
    first = client.post(
        f"/incidents/{incident_id}/verification",
        json={"actor": "sre-demo", "observations": failing,
              "source": "demo-simulated-post-action-window"},
    )
    assert first.status_code == 200
    assert first.json()["status"] == "PLANNING"
    assert first.json()["failed_verifications"] == 1
    # Re-plan: the tried actions are not re-proposed — nothing
    # remains, so the plan escalates.
    replanned = client.post(
        f"/incidents/{incident_id}/plans", json={"actor": "sre-demo"}
    )
    assert replanned.status_code == 200
    assert replanned.json()["status"] == "ESCALATED"
    assert replanned.json()["plan"]["approval_state"] == "escalate_only"


def test_second_failed_verification_escalates_without_replan(client):
    incident = client.post("/incidents", json={"scenario": "D"}).json()
    incident_id = incident["id"]
    failing = _clean_window(300, 150)
    first = client.post(
        f"/incidents/{incident_id}/verification",
        json={"actor": "sre-demo", "observations": failing,
              "source": "demo-simulated-post-action-window"},
    )
    assert first.json()["status"] == "PLANNING"
    # The operator re-runs the chain instead of re-planning: the
    # incident is still active, so the same incident returns —
    # but verification can only happen from VERIFYING, so a direct
    # second verification is a 409, not a loop.
    second = client.post(
        f"/incidents/{incident_id}/verification",
        json={"actor": "sre-demo", "observations": failing,
              "source": "demo-simulated-post-action-window"},
    )
    assert second.status_code == 409
    assert second.json()["detail"]["error"] == "INVALID_TRANSITION"


# ------------------------------------------------- attribution / patch


def test_attribution_confirm_and_decline(client):
    incident = client.post("/incidents", json={"scenario": "A"}).json()
    incident_id = incident["id"]
    confirmed = client.post(
        f"/incidents/{incident_id}/attribution",
        json={"decision": "confirm", "actor": "sre-demo",
              "note": "checked against the ledger deploy log"},
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["decision_state"]["attribution"] == "confirmed"
    declined = client.post(
        f"/incidents/{incident_id}/attribution",
        json={"decision": "decline", "actor": "sre-demo",
              "note": "the commit message is ambiguous"},
    )
    assert declined.status_code == 200
    assert declined.json()["status"] == "NEEDS_REVIEW"
    assert declined.json()["decision_state"]["attribution"] == "declined"
    assert _events(declined.json(), "cause_declined")


def test_patch_severity_requires_reason(client):
    incident = client.post("/incidents", json={"scenario": "A"}).json()
    incident_id = incident["id"]
    bad = client.patch(
        f"/incidents/{incident_id}", json={"severity": "SEV-1"}
    )
    assert bad.status_code == 422
    ok = client.patch(
        f"/incidents/{incident_id}",
        json={"severity": "SEV-1", "reason": "user impact wider than measured",
              "actor": "sre-demo"},
    )
    assert ok.status_code == 200
    assert ok.json()["severity"] == "SEV-1"
    assert _events(ok.json(), "severity_changed")


def test_unknown_incident_404_and_history_404(client):
    assert client.get("/incidents/INC-Z-999").status_code == 404
    assert client.get("/history/INC-Z-999").status_code == 404
    assert client.post("/incidents", json={}).status_code == 422
    assert client.post("/incidents", json={"scenario": "Z"}).status_code == 404


# ------------------------------------------------- directory endpoints


def test_services_slo_observations_revisions(client):
    services = client.get("/services").json()
    assert {s["id"] for s in services["services"]} >= {
        "payments-api", "ledger-service", "kyc-service",
    }
    ledger = next(s for s in services["services"] if s["id"] == "ledger-service")
    assert ledger["owner"] == "TEAM-LEDGER"
    assert ledger["edge_path"] is True
    assert services["edge_path"][0] == "gateway-edge"

    slo = client.get("/slo").json()
    assert slo["objective"] == 0.999
    assert slo["page_threshold"] == 14.4
    assert slo["exclusions"]["canary"] is True
    assert slo["timezone"]["display"] == "+06:00"

    obs = client.get("/observations?scenario=A&limit=5").json()
    assert obs["counts"]["observations"] == 30000
    assert len(obs["observations"]) == 5
    assert obs["observations_truncated"] is True
    assert obs["counts"]["config_revisions"] == 3

    revs = client.get(
        "/revisions?scenario=A&path=destinationrules/ledger-service.yaml"
    ).json()
    assert [r["commit_sha"] for r in revs["revisions"]] == ["7c21e0b", "a41f9c2", "a41f9c2"]
    assert client.get("/revisions?scenario=Z").status_code == 404


def test_ui_has_judgement_3_section(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert "Judgement 3" in resp.text
    assert "recovery ladder" in resp.text.lower() or "Remediation" in resp.text
