"""R7 tests — the Collector pipeline (stand-in), degraded mode, faults.

The pipeline stages run in-process here because this VM has no
docker; the stage order, the config file and the backends are the
same as the real Collector, and the mode is reported honestly.
"""

from __future__ import annotations

import pytest

from app.adapters import CollectorPipeline, SqliteStore
from app.core.config import TelemetryConfig


@pytest.fixture()
def pipeline(project_root, tmp_path, config):
    store = SqliteStore(tmp_path / "collector.db")
    pipe = CollectorPipeline(
        config.telemetry, store, project_root=project_root
    )
    yield pipe
    store.close()


def test_health_reports_stand_in_honestly(pipeline):
    health = pipeline.health()
    assert health["mode"] == "stand-in"
    assert health["degraded"] is False
    assert health["reachable"] is True
    assert "stand-in" in health["note"]
    assert "tail_sampling" in health["pipelines"]["traces"]["processors"]
    assert "memory_limiter" in health["pipelines"]["traces"]["processors"]
    assert "transform" in health["pipelines"]["traces"]["processors"]


def test_ingest_accepts_all_signals(advanced, pipeline):
    data = advanced.load_advanced("I")
    result = pipeline.ingest(data)
    assert result["status"] == "accepted"
    assert result["mode"] == "stand-in"
    assert result["traces"]["received"] == len(data["spans"])
    assert result["traces"]["accepted"] > 0
    assert result["logs"]["accepted"] == len(data["logs"])
    assert result["metrics"]["series"] == len(data["counters"])
    assert result["metrics"]["points_accepted"] == sum(
        len(c["values"]) for c in data["counters"]
    )
    counts = pipeline.store.telemetry_counts("I")
    assert counts["telemetry_logs"] == len(data["logs"])
    assert counts["telemetry_counters"] == sum(
        len(c["values"]) for c in data["counters"]
    )


def test_error_traces_are_always_kept(advanced, pipeline):
    data = advanced.load_advanced("I")
    pipeline.ingest(data)
    stored = pipeline.store.get_spans("I")
    error_ids = {
        s["span_id"] for s in data["spans"] if s["status_code"] == 2
    }
    stored_ids = {s["span_id"] for s in stored}
    assert error_ids <= stored_ids, (
        "tail_sampling must keep every error trace"
    )


def test_reingest_never_double_counts(advanced, pipeline):
    data = advanced.load_advanced("I")
    pipeline.ingest(data)
    first = pipeline.store.telemetry_counts("I")
    pipeline.ingest(data)
    second = pipeline.store.telemetry_counts("I")
    assert first == second


def test_outage_queues_and_recovery_drains_without_double_count(
    advanced, pipeline
):
    data_i = advanced.load_advanced("I")
    pipeline.ingest(data_i)
    before = pipeline.store.telemetry_counts("I")
    outage = pipeline.simulate_outage(90)
    assert outage["degraded"] is True
    assert pipeline.is_degraded()[0] is True
    health = pipeline.health()
    assert health["degraded"] is True
    assert "outage" in health["degraded_reason"]

    # While degraded, a new scenario is queued, not ingested.
    data_j = advanced.load_advanced("J")
    result = pipeline.ingest(data_j)
    assert result["status"] == "queued"
    assert result["queued"]["counter_series"] == len(data_j["counters"])
    assert pipeline.store.telemetry_counts("J")["telemetry_counters"] == 0
    # Queuing the same scenario again adds nothing (dedupe).
    pipeline.ingest(data_j)
    assert len(pipeline.store.outbox_list()) == (
        len(data_j["spans"]) + len(data_j["logs"]) + len(data_j["counters"])
    )

    # Recovery drains the outbox; J lands exactly once.
    recovered = pipeline.recover()
    assert recovered["status"] == "recovered"
    assert recovered["degraded"] is False
    assert pipeline.is_degraded()[0] is False
    assert pipeline.store.outbox_list() == []
    counts_j = pipeline.store.telemetry_counts("J")
    assert counts_j["telemetry_counters"] == sum(
        len(c["values"]) for c in data_j["counters"]
    )
    # A second recovery drains nothing, and I is untouched.
    assert pipeline.recover()["outbox_drained_items"] == 0
    assert pipeline.store.telemetry_counts("I") == before


def test_split_tail_sampler_reports_partial_traces(advanced, pipeline):
    data = advanced.load_advanced("I")
    result = pipeline.ingest(data, split=True)
    partial = result["pipeline_faults"]["split_tail_sampler"]
    assert partial, "the split fault must be noticed"
    assert all(p["replica_a_spans"] + p["replica_b_spans"] == p["spans_total"] for p in partial)


def test_broken_traceparent_is_reported(advanced, pipeline):
    data = advanced.load_advanced("I")
    result = pipeline.ingest(data)
    orphans = result["pipeline_faults"]["broken_traceparent"]
    assert orphans, "the orphan CLIENT span must be noticed"
    assert any(o["name"] == "ledger-service" for o in orphans)


def test_real_mode_reports_unreachable_honestly(project_root, tmp_path):
    store = SqliteStore(tmp_path / "real.db")
    try:
        telemetry = TelemetryConfig(
            mode="real",
            config_file="config/otel-collector.yaml",
            otlp_http_endpoint="http://localhost:4318",
        )
        pipe = CollectorPipeline(
            telemetry, store, project_root=project_root
        )
        health = pipe.health()
        assert health["mode"] == "real"
        assert health["reachable"] is False
        assert health["degraded"] is True
        assert "4318" in health["degraded_reason"]
    finally:
        store.close()
