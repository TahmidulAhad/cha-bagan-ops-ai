"""R1 tests — error budget, burn rate and the ladder.

Key numbers (Appendix C + errata P1 #5):

- 99.9% over 30 days at 100 req/s: budget = 0.001 * 100 * 30 * 86400
  = 259,200 allowed failures. Scenario A's 4,260 failures in 5 min
  consume 1.64% of that budget.
- burn rate = observed error rate / 0.001. 14.2% -> 142x.
- A 5-minute fixture has no long window. With a CLEAN prior 55 min,
  the 1h burn for scenario A is 4,260 / 360,000 = 1.1833% -> 11.8x,
  BELOW the Tier 1 threshold of 14.4x. So under the stated clean-prior
  assumption Tier 1 does NOT fire for A — the short window burns at
  142x, but the ladder needs both windows. The "rate held" projection
  (142x) shows what happens if the rate continues for the full hour.
"""

from __future__ import annotations

import pytest

from app.core import burn as burn_core
from app.core import compute_sli
from app.core.config import SloConfig


def test_burn_rate_formula():
    assert burn_core.burn_rate(0.142, 0.999) == pytest.approx(142.0, abs=1e-9)
    assert burn_core.burn_rate(0.0007, 0.999) == pytest.approx(0.7, abs=1e-9)
    assert burn_core.burn_rate(None, 0.999) is None


def test_budget_total_30_days():
    slo = SloConfig(
        service="payments-api",
        objective=0.999,
        budget_window_days=30,
        request_rate_per_second=100,
    )
    assert burn_core.budget_total_failures(slo) == pytest.approx(259200.0)
    assert burn_core.budget_consumed_pct(4260, 259200.0) == pytest.approx(
        1.6435, abs=1e-3
    )


def test_scenario_a_1h_burn_clean_prior_is_118x(fixtures, config):
    fx = fixtures.load_scenario("A")
    result = compute_sli(
        "A", fx["window_start"], fx["window_end"], fx["observations"], config.exclusions
    )
    evaluations = burn_core.evaluate_tiers(
        result.failed_countable, result.countable, result.observed_seconds, config
    )
    tier1 = next(ev for ev in evaluations if ev.name == "Tier 1")
    assert tier1.short_burn == pytest.approx(142.0, abs=1e-6)
    # Clean prior 55 min: 4,260 errors over 360,000 requests = 1.1833%.
    assert tier1.long_burn == pytest.approx(4260 / 360000 / 0.001, abs=1e-6)
    assert tier1.long_burn == pytest.approx(11.83, abs=0.01)
    # Rate held for the whole hour: the 5-minute rate continued.
    assert tier1.rate_held_burn == pytest.approx(142.0, abs=1e-6)


def test_scenario_a_tier1_does_not_fire_under_clean_prior(fixtures, config):
    """The ladder needs BOTH windows. Short burns at 142x, long at
    11.8x < 14.4x, so Tier 1 does not fire — and no other tier fires
    either under the clean prior."""
    fx = fixtures.load_scenario("A")
    result = compute_sli(
        "A", fx["window_start"], fx["window_end"], fx["observations"], config.exclusions
    )
    evaluations = burn_core.evaluate_tiers(
        result.failed_countable, result.countable, result.observed_seconds, config
    )
    assert all(not ev.fires for ev in evaluations)
    decision = burn_core.page_decision(evaluations)
    assert decision["decision"] == "NO_PAGE"


def test_scenario_b_burn_is_07x_and_no_page(fixtures, config):
    fx = fixtures.load_scenario("B")
    result = compute_sli(
        "B", fx["window_start"], fx["window_end"], fx["observations"], config.exclusions
    )
    assert burn_core.burn_rate(result.honest_error_rate, 0.999) == pytest.approx(
        0.7, abs=0.01
    )
    evaluations = burn_core.evaluate_tiers(
        result.failed_countable, result.countable, result.observed_seconds, config
    )
    assert all(not ev.fires for ev in evaluations)
    assert burn_core.page_decision(evaluations)["decision"] == "NO_PAGE"


def test_tier_fires_only_when_both_windows_exceed():
    """Boundary: a tier at exactly its threshold on both windows fires;
    a tier above threshold on one window only does not."""
    from app.core.config import PlatformConfig, Tier

    cfg = PlatformConfig(
        slo=SloConfig(
            service="svc", objective=0.999, budget_window_days=30,
            request_rate_per_second=100,
        ),
        tiers=(Tier(name="T", long_window="1h", short_window="5m", threshold=14.4),),
    )
    # 14.4% error over the observed 5 min, clean prior 55 min:
    # short burn 144x, long burn 4,320/360,000 = 1.2% -> 12x < 14.4x.
    evaluations = burn_core.evaluate_tiers(
        failed_countable=4320, countable=30000, observed_seconds=300, config=cfg
    )
    assert evaluations[0].short_burn == pytest.approx(144.0, abs=1e-6)
    assert evaluations[0].long_burn == pytest.approx(12.0, abs=1e-6)
    assert evaluations[0].fires is False
    # Same rate held for the full hour would fire — the projection.
    assert evaluations[0].rate_held_burn == pytest.approx(144.0, abs=1e-6)


def test_changing_objective_recomputes_burn_on_same_data(fixtures, config):
    """R1: change 99.9% -> 99% in config, burn moves, no re-ingest."""
    from dataclasses import replace

    fx = fixtures.load_scenario("B")
    result = compute_sli(
        "B", fx["window_start"], fx["window_end"], fx["observations"], config.exclusions
    )
    burn_999 = burn_core.burn_rate(result.honest_error_rate, 0.999)
    burn_99 = burn_core.burn_rate(result.honest_error_rate, 0.99)
    assert burn_999 == pytest.approx(0.7, abs=0.01)
    assert burn_99 == pytest.approx(0.07, abs=0.01)
    assert burn_99 < burn_999
    # Same data, different config object: the SLI itself does not move.
    assert result.honest_error_rate == pytest.approx(18 / 25758, abs=1e-9)


def test_extend_window_clean_prior():
    failed, total = burn_core.extend_window(
        observed_failed=4260,
        observed_total=30000,
        observed_seconds=300,
        window_seconds=3600,
        request_rate_per_second=100,
    )
    assert (failed, total) == (4260, 360000)
    # A window inside the observed data is unchanged.
    assert burn_core.extend_window(4260, 30000, 300, 300, 100) == (4260, 30000)
