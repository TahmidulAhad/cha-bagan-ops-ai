"""Swap-live + cross-instance tests (R17).

Two SqliteStore instances on the SAME database file (the two API
instances behind the load balancer) must both work: WAL mode lets
readers and writers proceed together, and an idempotency key
recorded by one instance is honoured by the other — no action is
lost or duplicated across the swap. The worker's one_pass
(heartbeat + outbox drain) is tested here too.
"""

from __future__ import annotations

import sqlite3

from app.adapters import SqliteStore


def test_store_uses_wal_mode(tmp_path):
    db = SqliteStore(tmp_path / "wal.db")
    mode = db._conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode == "wal"
    timeout = db._conn.execute("PRAGMA busy_timeout").fetchone()[0]
    assert timeout == 30000
    db.close()


def test_two_instances_share_one_db_file(tmp_path):
    path = tmp_path / "shared.db"
    first = SqliteStore(path)
    second = SqliteStore(path)
    first.record_event("INC-X-001", "incident_detected", "test", "first wrote")
    # The second instance sees it immediately (WAL, same file).
    history = second.list_history("INC-X-001")
    assert len(history) == 1
    assert history[0]["note"] == "first wrote"
    second.record_event("INC-X-001", "incident_detected", "test", "second wrote")
    assert len(first.list_history("INC-X-001")) == 2
    first.close()
    second.close()


def test_idempotency_key_is_shared_across_instances(tmp_path):
    path = tmp_path / "shared.db"
    first = SqliteStore(path)
    second = SqliteStore(path)
    first.record_execution(
        "INC-A-001",
        "roll_back:DestinationRule/ledger-service:200",
        "ACT-1",
        "roll_back",
        "DestinationRule/ledger-service",
        "auto-agent",
        {"before_value": "20", "after_value": "200"},
    )
    # The second instance must see the execution: a replay there
    # returns the original outcome instead of applying it twice.
    prior = second.get_execution(
        "INC-A-001", "roll_back:DestinationRule/ledger-service:200"
    )
    assert prior is not None
    assert prior["outcome"]["after_value"] == "200"
    second.increment_replay(
        "INC-A-001", "roll_back:DestinationRule/ledger-service:200"
    )
    assert second.get_execution(
        "INC-A-001", "roll_back:DestinationRule/ledger-service:200"
    )["replay_count"] == 1
    first.close()
    second.close()


def test_agent_run_persists_and_replays(tmp_path):
    store = SqliteStore(tmp_path / "agent.db")
    run = {
        "run_id": "RUN-1",
        "incident_id": "INC-A-001",
        "scenario_id": "A",
        "adapter": "rules",
        "adapter_fallback": False,
        "autonomy_level": "L1",
        "status": "completed",
        "detail": "",
        "created_at": "2026-12-04T15:00:00+06:00",
        "finished_at": "2026-12-04T15:00:01+06:00",
        "steps": [
            {
                "step": 1,
                "tool": "query_metrics",
                "arguments": {"query": "q", "scenario": "A"},
                "result_summary": "UO rising",
                "reasoning_summary": "check counters",
                "guardrail_decisions": [],
                "duration_ms": 1.5,
                "tokens": 0,
                "status": "ok",
            },
            {
                "step": 2,
                "tool": "done",
                "arguments": {},
                "result_summary": "agent finished",
                "reasoning_summary": "",
                "guardrail_decisions": [],
                "duration_ms": 0.5,
                "tokens": 0,
                "status": "ok",
            },
        ],
    }
    store.save_agent_run(run)
    loaded = store.get_agent_run("RUN-1")
    assert loaded is not None
    assert loaded["status"] == "completed"
    assert len(loaded["steps"]) == 2
    assert loaded["steps"][0]["tool"] == "query_metrics"
    assert loaded["steps"][0]["arguments"]["query"] == "q"
    assert store.list_agent_runs(incident_id="INC-A-001")[0]["run_id"] == "RUN-1"
    # Re-saving replaces the steps, never duplicates them.
    store.save_agent_run(run)
    assert len(store.get_agent_run("RUN-1")["steps"]) == 2
    store.close()


def test_worker_one_pass_heartbeats_and_drains(
    project_root, tmp_path, config, advanced
):
    from scripts.worker import one_pass

    from app.adapters import CollectorPipeline, OwnTelemetry

    store = SqliteStore(tmp_path / "worker.db")
    collector = CollectorPipeline(
        config.telemetry, store, project_root=project_root
    )
    own = OwnTelemetry(store)
    data = advanced.load_advanced("I")
    # Queue one item in the outbox (as the Collector does when
    # degraded), then let the worker drain it.
    store.outbox_enqueue("dedupe-I", "I", "scenario", data)
    result = one_pass(config, store, collector, own)
    assert result["heartbeat"] is True
    assert result["degraded"] is False
    assert result["drained"] == 1
    assert store.last_heartbeat("worker") is not None
    # The drain landed the telemetry: the backend holds it now.
    assert store.telemetry_counts("I")["telemetry_counters"] > 0
    # A second pass finds nothing left to drain (no duplicates).
    result2 = one_pass(config, store, collector, own)
    assert result2["drained"] == 0
    store.close()
