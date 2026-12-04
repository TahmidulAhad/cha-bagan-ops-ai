"""Judgement 2 — attribution tests (R2).

All tests read the REAL copied fixtures (fixtures/) and the REAL
config.yaml — no hand-made scenario data for the scenario tests, so a
test can only pass when the code attributes the right cause from the
actual fixture files. Nothing in app code is hard-coded to a scenario;
the tests pin fixture values (commit SHAs, counts) because the
fixtures themselves are the ground truth.
"""

from __future__ import annotations

import copy

import pytest

from app.core.attribute import (
    STATUS_ATTRIBUTED,
    STATUS_NEEDS_REVIEW,
    attribute,
)


def _kinds(result) -> set[str]:
    return {link.kind for link in result.evidence}


def test_scenario_a_attributes_pool_collapse(fixtures):
    result = attribute(fixtures.load_scenario("A"))
    assert result.status == STATUS_ATTRIBUTED
    assert result.mechanism == "pool_overflow"
    assert result.strength == "supported"
    assert result.object_kind == "DestinationRule"
    assert result.object_name == "ledger-service"
    assert result.field == "trafficPolicy.connectionPool.tcp.maxConnections"
    assert result.old_value == "200"
    assert result.new_value == "20"
    assert result.change_event is not None
    assert result.change_event.id == "a41f9c2"
    assert result.change_event.author == "farhana.akter@kolapata.example"
    # Evidence: metric + log + trace, with the distinguishing metric
    # named (upstream_cx_overflow) and the leading indicator alongside.
    assert {"metric", "log", "trace"} <= _kinds(result)
    metric_ids = {link.id for link in result.evidence if link.kind == "metric"}
    assert "MET-A3" in metric_ids  # upstream_cx_overflow
    assert "MET-A4" in metric_ids  # upstream_rq_pending_overflow
    # At least one alternative ruled out, by mechanism not recency.
    assert result.ruled_out
    ruled = {r.mechanism for r in result.ruled_out}
    assert "genuine_upstream_error" in ruled
    assert "host_ejection" in ruled


def test_scenario_b_blames_the_canary_not_the_pool(fixtures):
    """The 14.2% raw rate in B is canary traffic failing 100%. The
    evidence proves it: the ledger SERVER span itself returned 503 on
    the canary subset, there are no UO flags and no overflow metric —
    so the pool is NOT the cause. The change is the canary rollout
    (v41 -> v42), not the pool limit."""
    result = attribute(fixtures.load_scenario("B"))
    assert result.status == STATUS_ATTRIBUTED
    assert result.mechanism == "genuine_upstream_error"
    assert result.object_name == "ledger-service-canary"
    assert result.field == "subsets[canary].labels.version"
    assert result.old_value == "v41"
    assert result.new_value == "v42"
    assert result.change_event is not None
    assert result.change_event.id == "c0ffe42"
    assert "maxConnections" not in result.field
    assert {"metric", "log", "trace"} <= _kinds(result)
    ruled = {r.mechanism for r in result.ruled_out}
    assert "pool_overflow" in ruled


def test_scenario_c_attributes_the_mesh_limiter(fixtures):
    """429s answered at the edge by the local rate limiter — a mesh
    decision, not an application failure. The cause is the limiter
    object, not payments-api and not ledger-service."""
    result = attribute(fixtures.load_scenario("C"))
    assert result.status == STATUS_ATTRIBUTED
    assert result.mechanism == "mesh_rate_limited"
    assert result.object_kind == "EnvoyFilter"
    assert result.object_name == "gateway-local-ratelimit"
    assert result.field == "token_bucket.tokens_per_fill"
    assert result.old_value == "150"
    assert result.new_value == "70"
    assert result.change_event is not None
    assert result.change_event.id == "e19b7d3"
    assert {"metric", "log", "trace"} <= _kinds(result)
    metric_ids = {link.id for link in result.evidence if link.kind == "metric"}
    assert "MET-C4" in metric_ids  # envoy_http_local_rate_limited


def test_scenario_d_names_the_retry_amplifier(fixtures):
    """The upstream itself returned 503 (SERVER span present), so the
    mechanism is a genuine upstream error — but the only change in
    this window is the retry policy 0 -> 2, which amplified 1,200
    user-visible failures into 3,600 failed attempts. The attribution
    is therefore 'correlated': it names the amplifier, not the origin
    of the upstream 503s."""
    result = attribute(fixtures.load_scenario("D"))
    assert result.status == STATUS_ATTRIBUTED
    assert result.mechanism == "genuine_upstream_error"
    assert result.strength == "correlated"
    assert result.object_kind == "VirtualService"
    assert result.object_name == "payments-to-ledger"
    assert result.field == "http[0].retries.attempts"
    assert result.old_value == "0"
    assert result.new_value == "2"
    assert result.change_event is not None
    assert result.change_event.id == "5d8e1aa"


def test_scenario_e_attributes_the_crashed_pod(fixtures):
    result = attribute(fixtures.load_scenario("E"))
    assert result.status == STATUS_ATTRIBUTED
    assert result.mechanism == "pod_crash"
    assert result.object_kind == "Pod"
    assert result.object_name == "payments-api-7d9f8c6b5-x4k2p"
    assert result.new_value == "CrashLoopBackOff"
    # No Git commit exists for a crash: the change event is the k8s
    # event itself, not a commit SHA.
    assert result.change_event is not None
    assert result.change_event.kind == "k8s_event"
    assert result.change_event.id == "LOG-E1"
    assert {"metric", "log", "trace"} <= _kinds(result)
    # The 503 SERVER span belongs to the crashed pod itself, so a
    # genuine upstream error is ruled out, not just the pool.
    ruled = {r.mechanism for r in result.ruled_out}
    assert "pool_overflow" in ruled
    assert "genuine_upstream_error" in ruled


def test_scenario_f_attributes_the_emergency_change(fixtures):
    """Same mechanism as A, but the change is an emergency-pattern
    commit by a human. R2 still attributes it — R4 will refuse to
    auto-revert it. Attribution and approval are separate judgements."""
    result = attribute(fixtures.load_scenario("F"))
    assert result.status == STATUS_ATTRIBUTED
    assert result.mechanism == "pool_overflow"
    assert result.change_event is not None
    assert result.change_event.id == "f3e8d21"
    assert result.old_value == "200"
    assert result.new_value == "20"


def test_scenario_h_attributes_host_ejection(fixtures):
    """No healthy upstream (UH), hosts ejected, replicas at zero, and
    the prior pool value 0 was itself broken (panic log). The mechanism
    is ejection, not overflow."""
    result = attribute(fixtures.load_scenario("H"))
    assert result.status == STATUS_ATTRIBUTED
    assert result.mechanism == "host_ejection"
    assert result.object_name == "ledger-service"
    assert result.field == "trafficPolicy.connectionPool.tcp.maxConnections"
    assert result.old_value == "0"
    assert result.new_value == "20"
    assert result.change_event is not None
    assert result.change_event.id == "b7a6c90"


def test_decline_when_no_evidence_at_all(fixtures):
    """All evidence stripped: the platform must decline and name what
    is missing, not guess a cause."""
    fixture = fixtures.load_scenario("A")
    stripped = copy.deepcopy(fixture)
    stripped["metric_series"] = []
    stripped["log_lines"] = []
    stripped["trace_spans"] = []
    stripped["config_revisions"] = []
    result = attribute(stripped)
    assert result.status == STATUS_NEEDS_REVIEW
    assert result.mechanism is None
    assert result.object_name is None
    assert "metric series" in result.missing
    assert "log lines" in result.missing
    assert "trace spans" in result.missing
    assert "decline" in result.reason or "cannot attribute" in result.reason


def test_decline_when_no_change_event_names_the_cause(fixtures):
    """Overflow signals are present, but no configuration change names
    the pool limit — so no object/field/value can be named. Decline
    rather than naming the nearest service."""
    fixture = fixtures.load_scenario("A")
    stripped = copy.deepcopy(fixture)
    stripped["config_revisions"] = []
    result = attribute(stripped)
    assert result.status == STATUS_NEEDS_REVIEW
    assert result.mechanism == "pool_overflow"
    assert result.object_name is None
    assert "change event" in result.missing[0]


def test_decline_when_no_mechanism_signal(fixtures):
    """Evidence categories exist but carry no failure-mode signal at
    all: decline, do not force a match."""
    fixture = fixtures.load_scenario("A")
    stripped = copy.deepcopy(fixture)
    stripped["log_lines"] = [
        {
            "id": "LOG-X1",
            "timestamp": "2026-12-03T02:04:01+06:00",
            "service": "payments-api",
            "level": "info",
            "message": '{"msg":"request served","status":200}',
            "trace_id": "tr-x01",
            "response_flags": "-",
            "upstream_cluster": None,
            "request_id": "x-0001",
            "reporter": "destination",
        }
    ]
    stripped["trace_spans"] = [
        {
            "id": "SPN-X1",
            "trace_id": "tr-x01",
            "span_id": "x1",
            "parent_span_id": None,
            "service": "payments-api",
            "span_kind": "SERVER",
            "status_code": "OK",
            "attributes": {"http.response.status_code": 200},
        }
    ]
    stripped["metric_series"] = [
        {
            "id": "MET-X1",
            "name": "http_requests_total",
            "labels": {"service": "payments-api"},
            "value": 30000,
        }
    ]
    result = attribute(stripped)
    assert result.status == STATUS_NEEDS_REVIEW
    assert result.mechanism is None
