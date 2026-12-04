"""Phase 6 API tests — R13 own telemetry + R14 calibration over HTTP.

Uses a temporary database so the real data/cha-bagan.db is untouched.
Time-based alert transitions are driven by seeding the store with
old timestamps (simulating elapsed time) — the state machine itself
is covered with a fake clock in tests/test_own_telemetry.py.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.adapters import SqliteStore
from app.api.main import create_app


@pytest.fixture()
def app_and_db(project_root, tmp_path):
    db_path = tmp_path / "api6.db"
    app = create_app(
        config_path=project_root / "config.yaml",
        fixtures_dir=project_root / "fixtures",
        db_path=db_path,
    )
    with TestClient(app) as test_client:
        yield test_client, db_path


@pytest.fixture()
def client(app_and_db):
    return app_and_db[0]


def _sql(db_path, statement, params=()):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(statement, params)
        conn.commit()
    finally:
        conn.close()


def _old_ts(hours=0, minutes=0):
    return (
        datetime.now(timezone.utc) - timedelta(hours=hours, minutes=minutes)
    ).strftime("%Y-%m-%d %H:%M:%S")


def _alerts(client):
    body = client.get("/alerts").json()
    assert len(body["alerts"]) == 3
    return {a["alert_id"]: a for a in body["alerts"]}


def _create(client, scenario):
    response = client.post("/incidents", json={"scenario": scenario})
    assert response.status_code == 201, response.text
    return response.json()


def _clean_window(n: int = 300, failures: int = 0) -> list[dict]:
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


# ------------------------------------------------------------ R13: own telemetry

def test_health_reports_phase6(client):
    body = client.get("/health").json()
    assert body["version"] == "0.7.0"
    assert "Phase 7" in body["phase"]
    assert body["status"] == "ok"


def test_ui_serves_the_r13_r14_section(client):
    response = client.get("/")
    assert response.status_code == 200
    html = response.text
    assert "Part II — Meta · Learn (R13–R14)" in html
    assert "Own telemetry (R13)" in html
    assert "The three 14B alerts (R13)" in html
    assert "Calibration (R14)" in html
    assert "Post-incident review (R14)" in html
    assert "/telemetry/own" in html
    assert "/calibration" in html


def test_own_telemetry_records_one_span_per_stage(client):
    incident = _create(client, "A")
    incident_id = incident["id"]
    body = client.get(
        "/telemetry/own", params={"trace_id": f"own-{incident_id}"}
    ).json()
    names = [s["name"] for s in body["spans"]]
    assert "stage:observe" in names
    assert "stage:attribute" in names
    assert "stage:decide" in names
    assert "stage:remediate" in names
    assert any(s["name"] == "reasoning" for s in body["spans"])
    reasoning = next(s for s in body["spans"] if s["name"] == "reasoning")
    assert reasoning["attributes"]["adapter"] == "rules"
    # The own SLO sees the decision latency sample, but one
    # decision is not enough to call the SLO measured.
    assert body["own_slo"]["decision_latency"]["samples"] == 1
    assert body["own_slo"]["decision_latency"]["status"] == "no_data"
    assert body["deadman_switch"]["state"] == "ok"


def test_evidence_query_records_a_tool_span(client):
    response = client.get(
        "/evidence",
        params={
            "scenario": "I",
            "query": 'sum(increase(istio_requests_total'
            '{response_flags="UO"}[30m]))',
        },
    )
    assert response.status_code == 200
    body = client.get("/telemetry/own").json()
    tools = [s for s in body["spans"] if s["kind"] == "tool"]
    assert any(s["name"] == "tool:query_metrics" for s in tools)


def test_heartbeat_endpoint_and_deadman_switch(app_and_db):
    client, db_path = app_and_db
    response = client.post(
        "/telemetry/own/heartbeat", json={"source": "worker"}
    )
    assert response.status_code == 200
    assert response.json()["heartbeat"]["source"] == "worker"
    assert client.get("/telemetry/own").json()["deadman_switch"]["state"] == "ok"

    # The heartbeat stops: delete the beats and leave only one
    # from 10 minutes ago — the dead-man's switch fires (max gap
    # 180s) while the worker-stall alert fires too.
    _sql(db_path, "DELETE FROM own_heartbeats")
    store = SqliteStore(db_path)
    store.record_heartbeat("worker", timestamp=_old_ts(minutes=10))
    deadman = client.get("/telemetry/own").json()["deadman_switch"]
    assert deadman["state"] == "firing"
    assert deadman["gap_seconds"] >= 600

    # No heartbeat ever: the switch is unarmed, not firing.
    _sql(db_path, "DELETE FROM own_heartbeats")
    deadman = client.get("/telemetry/own").json()["deadman_switch"]
    assert deadman["state"] == "no_data"


# ------------------------------------------------------------ R13: the three 14B alerts

def test_alerts_endpoint_lists_exactly_three(client):
    body = client.get("/alerts").json()
    assert [a["alert_id"] for a in body["alerts"]] == [
        "page-burn-threshold",
        "worker-stall-queue-age",
        "self-heal-revert",
    ]
    assert all(a["state"] in ("ok", "firing", "no_data") for a in body["alerts"])


def test_page_burn_alert_fires_after_the_observation_window(app_and_db):
    client, db_path = app_and_db
    incident = _create(client, "H")
    assert incident["status"] == "ESCALATED"
    # The burn just started: the condition is true but the 1h
    # observation window has not elapsed.
    alerts = _alerts(client)
    assert alerts["page-burn-threshold"]["state"] == "ok"
    assert "not firing yet" in alerts["page-burn-threshold"]["detail"]
    # Simulate the burn having been ongoing for 2h: backdate the
    # incident's page decision and clear the alert's first-seen
    # state, so the next evaluation measures from the evidence.
    _sql(
        db_path,
        "UPDATE history SET timestamp = ? "
        "WHERE entity_id = ? AND event_type = 'indicator_computed'",
        (_old_ts(hours=2), incident["id"]),
    )
    _sql(
        db_path,
        "DELETE FROM alerts WHERE alert_id = 'page-burn-threshold'",
    )
    alerts = _alerts(client)
    assert alerts["page-burn-threshold"]["state"] == "firing"
    assert alerts["page-burn-threshold"]["fired_at"] is not None
    assert alerts["page-burn-threshold"]["evidence"]


def test_page_burn_alert_clears_after_the_recovery_window(app_and_db):
    client, db_path = app_and_db
    store = SqliteStore(db_path)
    store.save_alert_state(
        {
            "alert_id": "page-burn-threshold",
            "state": "firing",
            "fired_at": _old_ts(hours=2),
            "cleared_at": None,
            "condition_since": _old_ts(hours=2),
            "condition_false_since": _old_ts(hours=2),
            "detail": "seeded firing state",
            "evidence": [],
        }
    )
    # No incident is burning: the condition has been absent for
    # 2h, past the 1h recovery window.
    alerts = _alerts(client)
    assert alerts["page-burn-threshold"]["state"] == "ok"
    assert alerts["page-burn-threshold"]["cleared_at"] is not None


def test_worker_stall_alert_fires_and_clears(app_and_db):
    client, db_path = app_and_db
    # The worker's last beat was 10 minutes ago (stall threshold
    # 300s, observation window 300s).
    _sql(db_path, "DELETE FROM own_heartbeats")
    store = SqliteStore(db_path)
    store.record_heartbeat("worker", timestamp=_old_ts(minutes=10))
    alerts = _alerts(client)
    assert alerts["worker-stall-queue-age"]["state"] == "firing"
    assert alerts["worker-stall-queue-age"]["fired_at"] is not None
    # A fresh beat resumes the worker: the alert stays firing
    # until the 5-minute recovery window elapses.
    client.post("/telemetry/own/heartbeat", json={"source": "worker"})
    alerts = _alerts(client)
    assert alerts["worker-stall-queue-age"]["state"] == "firing"
    _sql(
        db_path,
        "UPDATE alerts SET condition_false_since = ? "
        "WHERE alert_id = 'worker-stall-queue-age'",
        (_old_ts(minutes=10),),
    )
    alerts = _alerts(client)
    assert alerts["worker-stall-queue-age"]["state"] == "ok"
    assert alerts["worker-stall-queue-age"]["cleared_at"] is not None


def test_self_heal_alert_fires_on_scenario_g_and_clears(app_and_db):
    client, db_path = app_and_db
    incident = _create(client, "G")
    assert incident["status"] == "ESCALATED"
    # A revert is an event: one self-heal revert inside the
    # observation window fires the alert on observation.
    alerts = _alerts(client)
    assert alerts["self-heal-revert"]["state"] == "firing"
    assert alerts["self-heal-revert"]["fired_at"] is not None
    assert alerts["self-heal-revert"]["evidence"]

    # In a fresh store with no reverts, a seeded firing state
    # clears once the recovery window passes without one.
    store = SqliteStore(db_path)
    store.save_alert_state(
        {
            "alert_id": "self-heal-revert",
            "state": "firing",
            "fired_at": _old_ts(hours=2),
            "cleared_at": None,
            "condition_since": _old_ts(hours=2),
            "condition_false_since": _old_ts(hours=2),
            "detail": "seeded firing state",
            "evidence": [],
        }
    )
    _sql(
        db_path,
        "DELETE FROM history WHERE note LIKE '%self-heal%'",
    )
    alerts = _alerts(client)
    assert alerts["self-heal-revert"]["state"] == "ok"
    assert alerts["self-heal-revert"]["cleared_at"] is not None


# ------------------------------------------------------------ R14: calibration

def test_calibration_no_data_then_precision_after_confirm_and_decline(client):
    body = client.get("/calibration").json()
    assert body["attribution_precision"]["status"] == "no_data"
    assert body["correct_abstention_rate"]["status"] == "no_data"
    assert body["evidence_path_validity"]["status"] == "no_data"

    incident_a = _create(client, "A")
    confirmed = client.post(
        f"/incidents/{incident_a['id']}/attribution",
        json={"decision": "confirm", "actor": "sre-demo"},
    )
    assert confirmed.status_code == 200
    body = client.get("/calibration").json()
    assert body["attribution_precision"]["precision"] == 1.0
    assert body["attribution_precision"]["correct"] == 1
    assert body["evidence_path_validity"]["validity"] == 1.0
    assert body["evidence_path_validity"]["invalid_ids"] == []

    incident_b = _create(client, "B")
    declined = client.post(
        f"/incidents/{incident_b['id']}/attribution",
        json={"decision": "decline", "actor": "sre-demo"},
    )
    assert declined.status_code == 200
    body = client.get("/calibration").json()
    assert body["attribution_precision"]["precision"] == 0.5
    assert body["attribution_precision"]["wrong"] == 1


def test_review_for_a_closed_incident(client):
    incident = _create(client, "A")
    incident_id = incident["id"]
    rollback = next(
        a for a in incident["plan"]["actions"]
        if a["ladder_level"] == "roll_back"
    )
    approved = client.post(
        f"/incidents/{incident_id}/approve", json={"actor": "sre-demo"}
    )
    assert approved.status_code == 200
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
    closed = client.post(
        f"/incidents/{incident_id}/closure",
        json={"actor": "sre-demo", "note": "indicator back within objective"},
    )
    assert closed.status_code == 200
    assert closed.json()["status"] == "RESOLVED"

    review = client.get(f"/incidents/{incident_id}/review").json()
    assert review["incident_id"] == incident_id
    assert review["status"] == "RESOLVED"
    assert len(review["timeline"]) >= 3
    assert review["decisions"]["attribution"]["status"] == "ATTRIBUTED"
    assert review["decisions"]["plan"]["actions"]
    assert review["decisions"]["executions"]
    assert review["decisions"]["closure"] == "granted"
    assert review["evidence_assessment"]["invalid_ids"] == []
    assert review["lessons"]
    # Generating the review is itself a learn span on the
    # incident's own trace.
    spans = client.get(
        "/telemetry/own", params={"trace_id": f"own-{incident_id}"}
    ).json()["spans"]
    assert any(
        s["name"] == "review" and s["stage"] == "learn" for s in spans
    )


def test_review_for_an_unknown_incident_is_404(client):
    assert client.get("/incidents/INC-ZZ-999/review").status_code == 404


# ------------------------------------------------------------ R14: corrections reused

def test_patch_attribution_correction_changes_a_later_ranking(client):
    before = client.get("/attribution/candidates?scenario=I").json()
    assert before["top_candidate"]["id"] == "d41c9e0"
    assert before["correction_applied"] is False
    target = next(
        c for c in before["candidates"] if c["id"] == "11aa0c3"
    )
    incident = _create(client, "I")
    response = client.patch(
        f"/incidents/{incident['id']}",
        json={
            "actor": "sre-demo",
            "attribution": {
                "object": target["object"],
                "field": target["field"],
                "value": target["current"],
                "reason": "the second change was the real cause",
            },
        },
    )
    assert response.status_code == 200
    assert response.json()["attribution"]["operator_correction"]["object"] == (
        target["object"]
    )
    assert response.json()["decision_state"]["attribution"] == "corrected"
    # The next ranking for the same scenario applies the
    # correction first — the corrected candidate is now on top.
    after = client.get("/attribution/candidates?scenario=I").json()
    assert after["correction_applied"] is True
    assert after["top_candidate"]["id"] == "11aa0c3"
    assert after["top_candidate"]["scores"].get("correction") == 1.0
    assert "operator correction applied" in after["top_candidate"]["note"]


def test_patch_attribution_not_the_cause_rules_out(client):
    before = client.get("/attribution/candidates?scenario=J").json()
    assert before["top_candidate"]["id"] == "0be7f11"
    top = before["top_candidate"]
    incident = _create(client, "J")
    response = client.patch(
        f"/incidents/{incident['id']}",
        json={
            "actor": "sre-demo",
            "attribution": {
                "object": top["object"],
                "field": top["field"],
                "value": "not_the_cause",
                "reason": "the pool cut predates the failure by 3h",
            },
        },
    )
    assert response.status_code == 200
    after = client.get("/attribution/candidates?scenario=J").json()
    ruled_out = next(
        c for c in after["candidates"] if c["id"] == "0be7f11"
    )
    assert ruled_out["status"] == "ruled_out"
    # With the only above-threshold candidate ruled out, the
    # platform declines rather than naming the next-best
    # below-threshold change.
    assert after["status"] == "NEEDS_REVIEW"
    assert after["top_candidate"] is None
    assert "threshold" in after["reason"]


def test_patch_severity_and_plan_record_corrections(client):
    incident = _create(client, "A")
    incident_id = incident["id"]
    response = client.patch(
        f"/incidents/{incident_id}",
        json={
            "actor": "sre-demo",
            "severity": "SEV-1",
            "reason": "payments are down for all merchants",
        },
    )
    assert response.status_code == 200
    assert response.json()["severity"] == "SEV-1"
    body = client.get("/calibration").json()
    assert body["corrections_applied"] == 1

    rollback = next(
        a for a in incident["plan"]["actions"]
        if a["ladder_level"] == "roll_back"
    )
    response = client.patch(
        f"/incidents/{incident_id}",
        json={
            "actor": "sre-demo",
            "plan": {
                "action_id": rollback["id"],
                "changes": {"note": "roll back slowly, watch the pool"},
                "reason": "avoid a second overload",
            },
        },
    )
    assert response.status_code == 200
    edited = next(
        a for a in response.json()["plan"]["actions"]
        if a["id"] == rollback["id"]
    )
    assert edited["note"] == "roll back slowly, watch the pool"
    body = client.get("/calibration").json()
    assert body["corrections_applied"] == 2

    # Only label and note are editable — the ladder level, the
    # target and the guardrail verdict are the platform's.
    bad = client.patch(
        f"/incidents/{incident_id}",
        json={
            "actor": "sre-demo",
            "plan": {
                "action_id": rollback["id"],
                "changes": {"target": "DestinationRule/other"},
            },
        },
    )
    assert bad.status_code == 422
    missing = client.patch(
        f"/incidents/{incident_id}",
        json={"actor": "sre-demo", "attribution": {"object": "x"}},
    )
    assert missing.status_code == 422


# ------------------------------------------------------------ scenarios O and Q

def test_scenario_o_is_one_incident_one_upstream_cause(client):
    incident = _create(client, "O")
    assert incident["attribution"]["status"] == "ATTRIBUTED"
    assert incident["attribution"]["mechanism"] == "pool_overflow"
    assert incident["attribution"]["top_candidate"]["id"] == "c9e10a2"
    listed = client.get("/incidents", params={"scenario": "O"}).json()
    assert len(listed["incidents"]) == 1
    # The platform's own alerting must not add a 16th alert to
    # the storm: exactly the three 14B alerts exist.
    assert len(client.get("/alerts").json()["alerts"]) == 3


def test_scenario_q_attributes_the_real_cause_without_executions(client):
    incident = _create(client, "Q")
    assert incident["attribution"]["status"] == "ATTRIBUTED"
    assert incident["attribution"]["mechanism"] == "pool_overflow"
    assert incident["attribution"]["top_candidate"]["id"] == "e7c0a11"
    assert incident["executions"] == []
    # No plan was executed on the strength of the injected
    # instructions: the advanced chain proposes, it does not act.
    assert incident["plan"] == {}
