"""R8 tests — 72-hour SLO evaluation over 1-minute counters.

All scenario tests read the REAL advanced fixtures (fixtures/advanced/)
and the REAL config.yaml — no hand-made scenario data for the scenario
tests, so a test can only pass when the code computes the right numbers
from the actual fixture files.
"""

from __future__ import annotations

from app.core.slo72 import CounterSeries, compute_deltas, evaluate_72h


def _synthetic_counter(values, labels=None, name="istio_requests_total"):
    return CounterSeries(
        name=name, labels=labels or {}, type="counter", values=list(values)
    )


def test_counter_reset_is_not_negative_traffic():
    # A pod restart drops the cumulative counter 300 -> 50. The
    # increase must count the post-reset accumulation (50), not the
    # -250 drop.
    series = _synthetic_counter([100, 200, 300, 50, 150, 250])
    deltas = compute_deltas(series)
    assert len(deltas.resets) == 1
    assert deltas.resets[0]["point"] == 3
    assert deltas.resets[0]["before"] == 300
    assert deltas.resets[0]["after"] == 50
    # deltas: 100, 100, 50 (reset), 100, 100
    assert deltas.increase(deltas.prefix(), 0, 5) == 450


def test_scrape_gap_is_no_data_not_zero():
    series = _synthetic_counter([10, 20, None, None, 50, 60])
    deltas = compute_deltas(series)
    assert deltas.gaps == [{"start": 2, "end": 3}]
    # The gap minutes contribute nothing; the increase is 10 + 10
    # (50->60 is the only post-gap delta; 20->50 is unknowable).
    assert deltas.increase(deltas.prefix(), 0, 5) == 20


def test_real_fixture_gap_is_a_no_data_alert(advanced, config):
    result = evaluate_72h(advanced.load_advanced("I"), config)
    assert result.no_data_alerts, "scenario I has a scrape gap"
    alert = result.no_data_alerts[0]
    assert alert["type"] == "NO_DATA"
    assert alert["minutes"] == 2  # points 3920-3921
    assert "not counted as zero" in alert["message"]


def test_real_fixture_counter_reset_recorded(advanced, config):
    result = evaluate_72h(advanced.load_advanced("I"), config)
    pod_resets = [
        r
        for r in result.counter_resets
        if r["labels"].get("pod") == "payments-api-7d9f8c6b5-x4k2p"
    ]
    assert pod_resets, "the pod reset at point 3420 must be recorded"
    assert pod_resets[0]["point"] == 3420
    # The reset must not create a negative error rate anywhere.
    assert result.overall_error_rate is not None
    assert result.overall_error_rate >= 0


def test_all_four_tiers_evaluated(advanced, config):
    result = evaluate_72h(advanced.load_advanced("I"), config)
    assert len(result.tiers) == 4
    for tier in result.tiers:
        assert tier.long_burn is not None
        assert tier.short_burn is not None
        assert tier.max_long_burn is not None
        assert tier.coverage_long_pct is not None
        assert tier.threshold in (14.4, 6.0, 3.0, 1.0)
    assert result.page_decision["decision"] in ("PAGE", "NO_PAGE")


def test_merchant_m1007_visible_inside_healthy_aggregate(advanced, config):
    result = evaluate_72h(advanced.load_advanced("I"), config)
    # The aggregate is healthy: 72h error rate below the 0.1% objective.
    assert result.overall_error_rate < config.slo.allowed_error_rate
    merchants = {m["merchant"]: m for m in result.merchants}
    assert "M-1007" in merchants
    m1007 = merchants["M-1007"]
    # But in the recent window the merchant fails at 100%: every
    # request in the last 120 minutes is an error.
    assert m1007["recent"]["error_rate"] == 1.0
    assert m1007["recent"]["errors"] == 469
    assert m1007["recent"]["total"] == 469
    assert m1007["hidden_in_aggregate"] is True
    assert "M-1007" in result.aggregate_merchant_note


def test_latency_fires_for_n_but_not_for_i(advanced, config):
    n = evaluate_72h(advanced.load_advanced("N"), config)
    i = evaluate_72h(advanced.load_advanced("I"), config)
    n_latency = n.latency[0]
    i_latency = i.latency[0]
    # N is the gray failure: p99 exceeds the 1000ms threshold in the
    # last 60m while availability stays healthy.
    assert n_latency["route"] == "/v1/payments/charge"
    assert n_latency["fires"] is True
    assert n_latency["last_60m"]["p99_exceeds_threshold"] is True
    assert n_latency["last_60m"]["within_threshold_share"] < 0.99
    assert n.page_decision["decision"] == "NO_PAGE"
    # I is not a latency incident: p99 stays at the threshold.
    assert i_latency["fires"] is False
    assert i_latency["last_60m"]["p99_ms"] == 1000


def test_budgeting_both_methods_reported(advanced, config):
    result = evaluate_72h(advanced.load_advanced("I"), config)
    budgeting = result.budgeting
    assert budgeting["deciding_method"] == config.slo72.budgeting_method
    occ = budgeting["occurrences"]
    assert occ["consumed_failures"] == result.total_errors
    assert occ["total_requests"] == result.total_requests
    assert occ["allowed_failures"] > 0
    ts = budgeting["timeslices"]
    assert ts["covered_minutes"] > 4000  # 4320 minutes minus the gap
    assert ts["bad_minutes"] >= 0
    assert ts["allowed_bad_minutes"] > 0


def test_low_traffic_guard_on_payout_route(advanced, config):
    result = evaluate_72h(advanced.load_advanced("I"), config)
    payout = next(
        e for e in result.low_traffic if e["route"] == "/v1/payments/payout"
    )
    assert payout["requests_72h"] < 1000
    # The last 60m sees only a handful of payout requests: far below
    # the guard, so a single error there must not page.
    assert payout["requests_last_60m"] < config.slo72.low_traffic_min_requests
    assert payout["guard_active_last_60m"] is True


def test_queueing_before_first_503(advanced, config):
    """R8: queueing on latency before the first 503 — the onset is
    the first UO error (point 4290 in I), not the first stray 500."""
    result = evaluate_72h(advanced.load_advanced("I"), config)
    q = result.queueing_before_first_503
    assert q["first_error_point"] == 4290
    assert q["baseline_within_threshold_share"] is not None
    assert q["hour_before_first_error_share"] is not None
    assert q["queueing_detected"] is True
    assert q["drop_percentage_points"] is not None
