"""Judgement 2 — blast radius and severity tests (R3).

Severity comes from measured impact, never from a report count: the
R1 page decision (burn above the page threshold) sets SEV-1, subset
confinement or budget-burning degradation sets SEV-2, and a declined
attribution sets UNATTRIBUTED. The formula is stated in
docs/ADR-002-severity-formula.md.
"""

from __future__ import annotations

import copy

import pytest

from app.core import assess_blast, attribute, compute_sli, evaluate_tiers, page_decision


def _blast(fixtures, config, scenario_id: str):
    """(blast result, attribution) for one scenario, via the same path
    the API takes: SLI -> burn tiers -> page decision -> attribute ->
    blast."""
    fixture = fixtures.load_scenario(scenario_id)
    sli = compute_sli(
        scenario_id,
        fixture["window_start"],
        fixture["window_end"],
        fixture["observations"],
        config.exclusions,
    )
    evaluations = evaluate_tiers(
        sli.failed_countable, sli.countable, sli.observed_seconds, config
    )
    decision = page_decision(evaluations)
    firing = decision["decision"] == "PAGE"
    threshold = config.tiers[0].threshold
    result = attribute(fixture)
    blast = assess_blast(
        scenario_id,
        sli,
        fixture["observations"],
        fixture["log_lines"],
        fixture["trace_spans"],
        result,
        page_firing=firing,
        page_threshold=threshold,
        allowed_error_rate=config.slo.allowed_error_rate,
    )
    return blast, result, sli


def test_scenario_e_is_sev2_with_the_pod_named(fixtures, config):
    """One pod crashed among six: SEV-2, the pod named, the service
    NOT named as the cause. No budget burn, no page."""
    blast, result, _ = _blast(fixtures, config, "E")
    assert blast.severity == "SEV-2"
    assert blast.named_entity == "payments-api-7d9f8c6b5-x4k2p"
    assert blast.subset_confinement == "pod:payments-api-7d9f8c6b5-x4k2p"
    assert blast.page_firing is False
    assert list(blast.affected_services) == ["payments-api"]
    assert result.mechanism == "pod_crash"


def test_scenario_b_is_not_sev1(fixtures, config):
    """Raw 14.2% looks like a SEV-1, but the honest rate is 0.07% and
    no tier fires. The failures are confined to the canary subset."""
    blast, result, _ = _blast(fixtures, config, "B")
    assert blast.severity != "SEV-1"
    assert blast.severity == "SEV-2"
    assert blast.subset_confinement == "canary"
    assert blast.named_entity == "ledger-service-canary"
    assert blast.user_visible_error_rate == pytest.approx(18 / 25758, abs=1e-9)
    assert blast.internal_error_rate == pytest.approx(4260 / 30000, abs=1e-9)


def test_scenario_a_blast_is_broad_not_subset(fixtures, config):
    """A is broad: 14.2% of stable traffic fails, no subset confines
    it, and under the clean-prior assumption no tier fires — so it is
    SEV-2 (budget burning 142x on the short window, page not firing),
    with the reason stating exactly that."""
    blast, result, _ = _blast(fixtures, config, "A")
    assert blast.severity == "SEV-2"
    assert blast.subset_confinement is None
    assert blast.page_firing is False
    assert list(blast.affected_services) == ["ledger-service", "payments-api"]
    assert blast.user_visible_error_rate == pytest.approx(0.142, abs=1e-9)
    assert "142" in blast.severity_reason or "burn" in blast.severity_reason


def test_scenario_h_is_sev1(fixtures, config):
    """Service fully down: honest rate 65.7%, Tier 1 fires on both
    windows, so SEV-1 with the threshold shown."""
    blast, result, _ = _blast(fixtures, config, "H")
    assert blast.severity == "SEV-1"
    assert blast.page_firing is True
    assert blast.page_threshold == pytest.approx(14.4)
    assert "14.4" in blast.severity_reason


def test_scenario_d_reports_both_amplifications(fixtures, config):
    """Internal 11.11% vs user-visible 4%: the error-rate amplification
    is 2.78x (Section 13 states it as the ratio of the two rates; the
    corrected fixture gives 11.11/4, not the nominal 12/4 = 3). The
    load amplification is 1.08x (32,400 attempts / 30,000 first
    attempts, errata P1 #4). The budget is charged on the user-visible
    rate, never the internal one."""
    blast, result, sli = _blast(fixtures, config, "D")
    amp = blast.amplification
    assert amp is not None
    assert amp.error_rate_amplification == pytest.approx(2.7778, abs=1e-3)
    assert amp.load_amplification == pytest.approx(1.08, abs=1e-9)
    assert amp.first_attempts == 30000
    assert amp.retry_attempts == 2400
    assert amp.failed_first_attempts == 1200
    assert amp.failed_attempts == 3600
    assert blast.user_visible_error_rate == pytest.approx(0.04, abs=1e-9)
    assert blast.internal_error_rate == pytest.approx(3600 / 32400, abs=1e-9)


def test_scenario_c_internal_vs_uservisible_split(fixtures, config):
    """30% shed by the limiter at the edge, but only 105 of 21,000
    countable requests actually failed (0.5%). Internal and
    user-visible are different numbers and both are shown."""
    blast, result, _ = _blast(fixtures, config, "C")
    assert blast.internal_requests == 30000
    assert blast.internal_failures == 9105
    assert blast.user_visible_requests == 21000
    assert blast.user_visible_failures == 105
    assert blast.user_visible_error_rate == pytest.approx(0.005, abs=1e-9)
    assert blast.internal_error_rate == pytest.approx(9105 / 30000, abs=1e-9)
    assert blast.severity == "SEV-2"


def test_declined_attribution_is_unattributed(fixtures, config):
    """When attribution declines, severity is UNATTRIBUTED — the
    platform says it does not know, instead of guessing a level."""
    fixture = fixtures.load_scenario("A")
    stripped = copy.deepcopy(fixture)
    stripped["metric_series"] = []
    stripped["log_lines"] = []
    stripped["trace_spans"] = []
    stripped["config_revisions"] = []
    sli = compute_sli(
        "A",
        stripped["window_start"],
        stripped["window_end"],
        stripped["observations"],
        config.exclusions,
    )
    result = attribute(stripped)
    blast = assess_blast(
        "A",
        sli,
        stripped["observations"],
        stripped["log_lines"],
        stripped["trace_spans"],
        result,
        page_firing=False,
        page_threshold=config.tiers[0].threshold,
        allowed_error_rate=config.slo.allowed_error_rate,
    )
    assert blast.severity == "UNATTRIBUTED"
    assert "declined" in blast.severity_reason


def test_sev3_for_anomaly_without_uservisible_impact(fixtures, config):
    """A config anomaly with the honest error rate inside the
    objective is SEV-3, not SEV-2: no measured user-visible impact."""
    fixture = fixtures.load_scenario("C")
    sli = compute_sli(
        "C",
        fixture["window_start"],
        fixture["window_end"],
        fixture["observations"],
        config.exclusions,
    )
    # Forge a calm SLI: same shape, honest rate 0.05% (inside 0.1%).
    calm = copy.copy(sli)
    object.__setattr__(calm, "failed_countable", 10)
    object.__setattr__(calm, "honest_error_rate", 10 / 21000)
    object.__setattr__(calm, "honest_sli", 1 - 10 / 21000)
    result = attribute(fixture)
    blast = assess_blast(
        "C",
        calm,
        fixture["observations"],
        fixture["log_lines"],
        fixture["trace_spans"],
        result,
        page_firing=False,
        page_threshold=config.tiers[0].threshold,
        allowed_error_rate=config.slo.allowed_error_rate,
    )
    # C's failures are not canary/pod confined, and the calm rate is
    # inside the objective — but the observations still carry the
    # 9,000 shed requests, so confinement stays None and burn <= 1.
    assert blast.severity == "SEV-3"
