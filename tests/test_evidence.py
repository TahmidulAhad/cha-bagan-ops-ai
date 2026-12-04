"""R9 tests — evidence by query, joins and gaps.

All scenario tests read the REAL advanced fixtures (fixtures/advanced/)
— the queries must return the right numbers from the actual files.
"""

from __future__ import annotations

import pytest

from app.core.evidence import (
    QueryError,
    evidence_bundle,
    find_orphan_client_spans,
    join_by_exemplar,
    join_by_request_id,
    join_by_trace_id,
    run_logql,
    run_promql,
    run_query,
    run_traceql,
)
from app.core.slo72 import CounterSeries


def _counters(data):
    return [
        CounterSeries(
            name=str(c.get("name", "")),
            labels=dict(c.get("labels", {}) or {}),
            type=str(c.get("type", "counter")),
            values=list(c.get("values", [])),
        )
        for c in data.get("counters", [])
    ]


def test_promql_uo_increase_is_positive(advanced):
    data = advanced.load_advanced("I")
    result = run_promql(
        'sum(increase(istio_requests_total{reporter="source",'
        'destination_service="ledger-service",response_flags="UO"}[30m]))',
        _counters(data),
    )
    assert result.series_matched == 1
    assert result.value > 0
    assert result.function == "increase"


def test_promql_rate_and_resets(advanced):
    data = advanced.load_advanced("I")
    counters = _counters(data)
    rate = run_promql(
        'rate(istio_requests_total{reporter="source",'
        'destination_service="ledger-service",response_flags="UO"}[30m])',
        counters,
    )
    assert rate.function == "rate"
    assert rate.value > 0
    resets = run_promql(
        'resets(istio_requests_total{reporter="destination",'
        'destination_service="payments-api",pod="payments-api-7d9f8c6b5-x4k2p",'
        'response_code="200"}[72h])',
        counters,
    )
    assert resets.value == 1  # the pod restart at point 3420


def test_promql_rejects_unknown_shape(advanced):
    data = advanced.load_advanced("I")
    with pytest.raises(QueryError):
        run_promql("histogram_quantile(0.99, foo)", _counters(data))


def test_logql_overflow_logs(advanced):
    data = advanced.load_advanced("I")
    result = run_logql(
        '{service="payments-api"} |= "overflow"', data["logs"]
    )
    assert result.matched_count == 4
    assert all("overflow" in r["body"] for r in result.matched)


def test_logql_label_mismatch_matches_nothing(advanced):
    data = advanced.load_advanced("I")
    result = run_logql(
        '{service="ledger-service"} |= "overflow"', data["logs"]
    )
    assert result.matched_count == 0


def test_traceql_error_spans_and_status_code_normalisation(advanced):
    data = advanced.load_advanced("I")
    errors = run_traceql("{status=error}", data["spans"])
    assert errors.matched_count > 0
    # The ledger CLIENT span carries http.status_code (Envoy) — the
    # normalisation must make it visible as http.response.status_code.
    by_code = run_traceql(
        "{span.http.response.status_code=503}", data["spans"]
    )
    assert by_code.matched_count > 0
    assert any(
        s["name"] == "ledger-service" for s in by_code.matched
    )
    by_service = run_traceql(
        '{resource.service.name="ledger-service"}', data["spans"]
    )
    assert by_service.matched_count > 0


def test_query_dispatch(advanced):
    data = advanced.load_advanced("I")
    counters = _counters(data)
    prom = run_query(
        'increase(istio_requests_total{response_flags="UO"}[30m])',
        counters,
        data["spans"],
        data["logs"],
    )
    assert prom.kind == "promql"
    log = run_query(
        '{service="payments-api"} |= "overflow"',
        counters,
        data["spans"],
        data["logs"],
    )
    assert log.kind == "logql"
    trace = run_query(
        "{status=error}", counters, data["spans"], data["logs"]
    )
    assert trace.kind == "traceql"


def test_trace_id_join_links_spans_and_logs(advanced):
    data = advanced.load_advanced("I")
    result = join_by_trace_id(data["spans"], data["logs"])
    assert result.status == "joined"
    assert len(result.joined) >= 1
    # Every joined row names the trace and the log count.
    assert all("trace_id" in row for row in result.joined)


def test_request_id_join_is_a_named_gap(advanced):
    data = advanced.load_advanced("I")
    result = join_by_request_id(data["spans"], data["logs"])
    assert result.status == "gap"
    assert result.joined == []
    assert any(
        "x-request-id" in gap["missing"] for gap in result.gaps
    )


def test_exemplar_join_is_a_named_gap(advanced):
    data = advanced.load_advanced("I")
    result = join_by_exemplar(_counters(data))
    assert result.status == "gap"
    assert any("exemplar" in gap["missing"] for gap in result.gaps)


def test_orphan_client_spans_are_evidence(advanced):
    data = advanced.load_advanced("I")
    orphans = find_orphan_client_spans(data["spans"])
    assert orphans, "scenario I carries a broken-propagations CLIENT span"
    assert any(o["name"] == "ledger-service" for o in orphans)
    assert any(o["response_flags"] == "UO" for o in orphans)


def test_bundle_i_is_sufficient(advanced, config):
    bundle = evidence_bundle(advanced.load_advanced("I"), config)
    assert bundle["insufficient_evidence"] is False
    assert len(bundle["queries"]) == 3
    assert bundle["query_errors"] == []
    # The x-request-id and exemplar joins are gaps by construction;
    # the trace_id join works.
    joins = {j["join_type"]: j for j in bundle["joins"]}
    assert joins["trace_id"]["status"] == "joined"
    assert joins["x-request-id"]["status"] == "gap"
    assert joins["exemplar"]["status"] == "gap"
    assert bundle["orphan_client_spans"]


def test_bundle_p_is_calibrated_insufficient_evidence(advanced, config):
    bundle = evidence_bundle(advanced.load_advanced("P"), config)
    assert bundle["insufficient_evidence"] is True
    assert any("traces" in m for m in bundle["missing"])
    assert any("logs" in m for m in bundle["missing"])
    assert any("scrape gap" in m for m in bundle["missing"])
    assert any("rewritten" in m for m in bundle["missing"])
    assert "INSUFFICIENT EVIDENCE" in bundle["assessment"]
    # No spans at all: the trace_id join has nothing to join.
    joins = {j["join_type"]: j for j in bundle["joins"]}
    assert joins["trace_id"]["joined_count"] == 0
