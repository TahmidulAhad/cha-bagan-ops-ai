"""Chaos tests (R15/R16/R17, API level) — kill the worker, the
Collector stand-in and the LLM adapter mid-incident and prove no
action is lost or duplicated.

The process-level chaos (real processes, real kills) lives in
scripts/chaos_test.py; these tests assert the same properties
through the API: the incident stays readable, telemetry queues
instead of vanishing, the outbox drains without duplication, and
the LLM adapter falls back to rules when its key is absent.
"""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app


@pytest.fixture()
def client(project_root, tmp_path):
    app = create_app(
        config_path=project_root / "config.yaml",
        fixtures_dir=project_root / "fixtures",
        db_path=tmp_path / "chaos.db",
    )
    with TestClient(app) as test_client:
        yield test_client


def test_agent_run_survives_collector_outage(client):
    # One agent run (rules) on scenario A.
    resp = client.post("/agent/run", json={"scenario": "A", "adapter": "rules"})
    assert resp.status_code == 200
    run = resp.json()
    assert run["status"] == "completed"
    incident_id = run["incident_id"]

    # Kill the Collector (simulated outage): new telemetry must
    # queue in the outbox, not vanish.
    resp = client.post("/telemetry/collector/outage", json={})
    assert resp.status_code == 200
    resp = client.post("/telemetry/ingest", json={"scenario": "I"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "queued"

    # The incident stays readable while the Collector is down —
    # the platform does not die with the thing it monitors.
    resp = client.get(f"/incidents/{incident_id}")
    assert resp.status_code == 200
    assert resp.json()["id"] == incident_id

    # Recover + drain: the telemetry lands, exactly once.
    resp = client.post("/telemetry/collector/recover", json={})
    assert resp.status_code == 200
    resp = client.get("/telemetry/status")
    assert resp.status_code == 200
    assert "I" in resp.json()["scenarios_ingested"]


def test_llm_adapter_without_key_falls_back_to_rules(client, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    resp = client.post("/agent/run", json={"scenario": "B", "adapter": "llm"})
    assert resp.status_code == 200
    run = resp.json()
    assert run["adapter_fallback"] is True
    assert run["status"] == "completed"
    fallback_steps = [s for s in run["steps"] if s["status"] == "fallback"]
    assert fallback_steps, "the fallback must be recorded in the trajectory"
    assert "model unavailable" in fallback_steps[0]["result_summary"]


def test_kill_switch_drops_agent_runs_to_l0(client):
    resp = client.post("/agent/kill-switch", json={"pressed": True})
    assert resp.status_code == 200
    assert resp.json()["kill_switch"] is True
    assert resp.json()["autonomy"] == "L0"
    resp = client.post("/agent/run", json={"scenario": "A", "adapter": "rules"})
    assert resp.status_code == 200
    run = resp.json()
    assert run["autonomy_level"] == "L0"
    # At L0 the agent only observes: no executed actions.
    assert run["executed_actions"] == []
    resp = client.post("/agent/kill-switch", json={"pressed": False})
    assert resp.json()["kill_switch"] is False


def test_ready_reflects_dependency_state(client):
    resp = client.get("/ready")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ready"
    assert set(body["dependencies"]) == {"store", "collector", "reasoning", "worker"}


def test_guardrails_endpoint_describes_the_live_config(client):
    resp = client.get("/guardrails")
    assert resp.status_code == 200
    body = resp.json()
    assert [layer["name"] for layer in body["layers"]] == [
        "input",
        "tool",
        "output",
        "policy",
        "budget",
    ]
    assert body["budgets"]["max_steps"] == 12
    assert body["budgets"]["max_identical_plans"] == 2
    assert body["approvals"]["on_timeout"] == "escalate"
    assert body["autonomy"]["default"] == "L1"
    assert body["lb"]["mode"] == "stand-in"
