"""R1 tests — the honest SLI, computed from the real fixture files.

IMPORTANT — which numbers belong to which scenario (verified against
the fixture files, 4 Dec 2026; see fixtures/README.md):

- Scenario A (pool collapsed): 4,260 of 30,000 stable requests fail.
  There is NO canary traffic in A, so raw = honest = 14.2%.
- Scenario B (canary failing): 4,242 canary requests all fail + 18 of
  25,758 stable fail. Raw 14.2%, honest 0.07% (18 / 25,758), the
  errata-corrected numbers (errata P1 #1). The 0.07% / 0.7x story
  lives in B, not in A — do not "fix" these tests to expect 0.07%
  for A; the data says otherwise.
"""

from __future__ import annotations

import pytest

from app.core import compute_sli
from app.core.config import ExclusionConfig


def sli_for(fixtures, config, scenario_id):
    fx = fixtures.load_scenario(scenario_id)
    return compute_sli(
        scenario_id,
        fx["window_start"],
        fx["window_end"],
        fx["observations"],
        config.exclusions,
    )


def test_scenario_a_raw_and_honest_are_both_142_percent(fixtures, config):
    result = sli_for(fixtures, config, "A")
    assert result.total == 30000
    assert result.failed_raw == 4260
    assert result.raw_error_rate == pytest.approx(0.142, abs=1e-9)
    # No canary, no mesh rejections, no retries in A: nothing is excluded.
    assert result.excluded == {"canary": 0, "mesh_rate_limited": 0, "retried_attempt": 0}
    assert result.countable == 30000
    assert result.failed_countable == 4260
    assert result.honest_error_rate == pytest.approx(0.142, abs=1e-9)
    assert result.honest_sli == pytest.approx(0.858, abs=1e-9)


def test_scenario_b_honest_is_007_percent_not_142(fixtures, config):
    result = sli_for(fixtures, config, "B")
    assert result.total == 30000
    assert result.failed_raw == 4260
    assert result.raw_error_rate == pytest.approx(0.142, abs=1e-9)
    assert result.excluded["canary"] == 4242
    assert result.countable == 25758
    assert result.failed_countable == 18
    assert result.honest_error_rate == pytest.approx(18 / 25758, abs=1e-9)
    assert result.honest_sli == pytest.approx(1 - 18 / 25758, abs=1e-9)


def test_scenario_b_without_canary_exclusion_back_to_142(fixtures, config):
    result = sli_for(fixtures, config, "B")
    without_canary = next(
        w for w in result.without_exclusion if w.rule == "canary"
    )
    assert without_canary.countable == 30000
    assert without_canary.failed == 4260
    assert without_canary.error_rate == pytest.approx(0.142, abs=1e-9)


def test_scenario_c_mesh_shedding_excluded(fixtures, config):
    # Corrected organizer fixture: 9,000 mesh-rejected (all fail) are
    # excluded; 21,000 countable with 105 failures (0.5% honest).
    result = sli_for(fixtures, config, "C")
    assert result.excluded["mesh_rate_limited"] == 9000
    assert result.countable == 21000
    assert result.failed_countable == 105
    assert result.honest_error_rate == pytest.approx(0.005, abs=1e-9)
    without_mesh = next(
        w for w in result.without_exclusion if w.rule == "mesh_rate_limited"
    )
    assert without_mesh.error_rate == pytest.approx(9105 / 30000, abs=1e-9)


def test_scenario_d_retries_excluded_user_visible_4_percent(fixtures, config):
    result = sli_for(fixtures, config, "D")
    assert result.total == 32400
    assert result.excluded["retried_attempt"] == 2400
    assert result.countable == 30000
    assert result.failed_countable == 1200
    assert result.honest_error_rate == pytest.approx(0.04, abs=1e-9)
    stats = result.retry_stats
    assert stats is not None
    assert stats.first_attempts == 30000
    assert stats.retry_attempts == 2400
    assert stats.failed_first_attempts == 1200
    assert stats.failed_attempts == 3600
    assert stats.user_visible_error_rate == pytest.approx(0.04, abs=1e-9)
    assert stats.internal_attempt_error_rate == pytest.approx(3600 / 32400, abs=1e-9)
    # Errata P1 #4: load amplification = total / (total - retry) = 1.08x.
    assert stats.load_amplification == pytest.approx(32400 / 30000, abs=1e-9)


def test_exclusions_are_switchable_from_config(fixtures, config):
    """Disabling the canary rule in config changes the SLI on the same data."""
    fx = fixtures.load_scenario("B")
    off = ExclusionConfig(canary=False, mesh_rate_limited=True, retried_attempts=True)
    result = compute_sli("B", fx["window_start"], fx["window_end"], fx["observations"], off)
    assert result.excluded["canary"] == 0
    assert result.honest_error_rate == pytest.approx(0.142, abs=1e-9)


def test_sli_on_hand_computed_synthetic_data():
    """10 requests: 1 canary failure, 1 mesh rejection, 1 retry of a
    failure, 1 real failure, 6 successes. Honest: 1/7 failed."""
    exclusions = ExclusionConfig()
    observations = [
        {"outcome": "success", "attempt_number": 1, "is_canary": False, "mesh_rejected": False},
        {"outcome": "success", "attempt_number": 1, "is_canary": False, "mesh_rejected": False},
        {"outcome": "success", "attempt_number": 1, "is_canary": False, "mesh_rejected": False},
        {"outcome": "success", "attempt_number": 1, "is_canary": False, "mesh_rejected": False},
        {"outcome": "success", "attempt_number": 1, "is_canary": False, "mesh_rejected": False},
        {"outcome": "success", "attempt_number": 1, "is_canary": False, "mesh_rejected": False},
        {"outcome": "error", "attempt_number": 1, "is_canary": False, "mesh_rejected": False},
        {"outcome": "error", "attempt_number": 1, "is_canary": True, "mesh_rejected": False},
        {"outcome": "error", "attempt_number": 1, "is_canary": False, "mesh_rejected": True},
        {"outcome": "error", "attempt_number": 2, "is_canary": False, "mesh_rejected": False},
    ]
    result = compute_sli("SYNTH", "", "", observations, exclusions)
    assert result.total == 10
    assert result.failed_raw == 4
    assert result.excluded == {"canary": 1, "mesh_rate_limited": 1, "retried_attempt": 1}
    assert result.countable == 7
    assert result.failed_countable == 1
    assert result.honest_error_rate == pytest.approx(1 / 7, abs=1e-9)


def test_empty_observations_do_not_crash():
    result = compute_sli("EMPTY", "", "", [], ExclusionConfig())
    assert result.total == 0
    assert result.raw_error_rate is None
    assert result.honest_sli is None
