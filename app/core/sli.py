"""Judgement 1 — the honest service level indicator (R1).

SLI = successful user-visible requests / total user-visible requests,
measured at the edge, computed from the RAW request observations.

Three exclusion rules (each switchable in config, each counted
separately, each shown with the SLI recomputed without it):

- ``canary``           — is_canary: traffic matched by an active canary route.
- ``mesh_rate_limited``— mesh_rejected: shed by the mesh local rate limiter
                         (429, x-envoy-ratelimited). A capacity decision,
                         not an application failure — but counted, never
                         silently dropped (R10 classifies it later).
- ``retried_attempt``  — attempt_number > 1: a retried attempt of a request
                         that already counts as failed. Counting it again
                         inflates the error rate.

Rules are applied in a fixed order (canary, mesh, retry) so a request
removed by two rules is counted under the first one only; the counts
always add up to the total excluded. A request is "good" when its
outcome is "success"; anything else counts as failed.

Pure Python, no I/O, no framework. Every number here is computed from
the observations passed in — nothing is hard-coded to a scenario.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .config import ExclusionConfig

# Rule names, in the order they are applied.
RULE_CANARY = "canary"
RULE_MESH = "mesh_rate_limited"
RULE_RETRY = "retried_attempt"
RULE_ORDER = (RULE_CANARY, RULE_MESH, RULE_RETRY)


def classify(observation: dict, exclusions: ExclusionConfig) -> str | None:
    """Return the exclusion rule that removes this observation, or None
    when it is countable. Disabled rules never exclude anything."""
    if exclusions.canary and observation.get("is_canary"):
        return RULE_CANARY
    if exclusions.mesh_rate_limited and observation.get("mesh_rejected"):
        return RULE_MESH
    if exclusions.retried_attempts and int(observation.get("attempt_number", 1)) > 1:
        return RULE_RETRY
    return None


def is_failure(observation: dict) -> bool:
    """Outcome 'success' is good; anything else is a failure."""
    return observation.get("outcome") != "success"


def error_rate(failed: int, total: int) -> float | None:
    """Failed / total, or None when there is nothing to divide by."""
    if total <= 0:
        return None
    return failed / total


@dataclass(frozen=True)
class SliWithoutRule:
    """What the indicator would have been without ONE exclusion rule
    (the other rules still applied). This is what lets a reviewer
    disagree with a rule and see the consequence (R1)."""

    rule: str
    countable: int
    failed: int
    error_rate: float | None
    sli: float | None


@dataclass(frozen=True)
class RetryStats:
    """Retry amplification, computed from the same observations.

    - user_visible: first attempts only (attempt_number == 1).
    - internal: every attempt, as the mesh saw it.
    - load_amplification: total attempts / first attempts (errata P1 #4:
      32,400 / 30,000 = 1.08x). The error budget is charged on the
      user-visible rate, never on the internal one.
    """

    first_attempts: int
    retry_attempts: int
    failed_first_attempts: int
    failed_attempts: int
    user_visible_error_rate: float | None
    internal_attempt_error_rate: float | None
    load_amplification: float | None


@dataclass(frozen=True)
class SliResult:
    scenario_id: str
    window_start: str
    window_end: str
    observed_seconds: int
    total: int
    failed_raw: int
    raw_error_rate: float | None
    countable: int
    failed_countable: int
    honest_error_rate: float | None
    honest_sli: float | None
    excluded: dict[str, int] = field(default_factory=dict)
    without_exclusion: tuple[SliWithoutRule, ...] = ()
    retry_stats: RetryStats | None = None

    def to_dict(self) -> dict:
        return {
            "scenario_id": self.scenario_id,
            "window": {
                "start": self.window_start,
                "end": self.window_end,
                "observed_seconds": self.observed_seconds,
            },
            "total_requests": self.total,
            "raw": {
                "failed": self.failed_raw,
                "error_rate": self.raw_error_rate,
            },
            "honest": {
                "countable_requests": self.countable,
                "failed": self.failed_countable,
                "error_rate": self.honest_error_rate,
                "sli": self.honest_sli,
            },
            "exclusions": [
                {
                    "rule": rule,
                    "removed": self.excluded.get(rule, 0),
                }
                for rule in RULE_ORDER
            ],
            "without_each_exclusion": [
                {
                    "rule": w.rule,
                    "countable_requests": w.countable,
                    "failed": w.failed,
                    "error_rate": w.error_rate,
                    "sli": w.sli,
                }
                for w in self.without_exclusion
            ],
            "retry_amplification": (
                {
                    "first_attempts": self.retry_stats.first_attempts,
                    "retry_attempts": self.retry_stats.retry_attempts,
                    "failed_first_attempts": self.retry_stats.failed_first_attempts,
                    "failed_attempts": self.retry_stats.failed_attempts,
                    "user_visible_error_rate": self.retry_stats.user_visible_error_rate,
                    "internal_attempt_error_rate": self.retry_stats.internal_attempt_error_rate,
                    "load_amplification": self.retry_stats.load_amplification,
                }
                if self.retry_stats
                else None
            ),
        }


def _summarise(rows: list[dict]) -> tuple[int, int]:
    """(countable, failed) for a list of rows."""
    failed = sum(1 for row in rows if is_failure(row))
    return len(rows), failed


def _without_rule(
    observations: list[dict], skip_rule: str, exclusions: ExclusionConfig
) -> SliWithoutRule:
    """Recompute the SLI with ONE rule disabled (others still applied)."""
    # Keep a row when it is countable anyway, or when the SKIPPED rule is
    # the one that removed it (disabling that rule keeps it). Rows removed
    # by a different rule stay removed.
    kept = []
    for obs in observations:
        rule = classify(obs, exclusions)
        if rule is None or rule == skip_rule:
            kept.append(obs)
    countable, failed = _summarise(kept)
    rate = error_rate(failed, countable)
    sli = (1.0 - rate) if rate is not None else None
    return SliWithoutRule(
        rule=skip_rule, countable=countable, failed=failed, error_rate=rate, sli=sli
    )


def compute_sli(
    scenario_id: str,
    window_start: str,
    window_end: str,
    observations: list[dict],
    exclusions: ExclusionConfig,
) -> SliResult:
    """Compute the honest SLI for one scenario's observations."""
    if observations:
        offsets = [int(obs.get("timestamp", 0)) for obs in observations]
        observed_seconds = max(offsets) - min(offsets) + 1
    else:
        observed_seconds = 0

    total = len(observations)
    failed_raw = sum(1 for obs in observations if is_failure(obs))

    excluded: dict[str, int] = {rule: 0 for rule in RULE_ORDER}
    countable_rows: list[dict] = []
    for obs in observations:
        rule = classify(obs, exclusions)
        if rule is None:
            countable_rows.append(obs)
        else:
            excluded[rule] += 1

    countable, failed_countable = _summarise(countable_rows)
    honest_rate = error_rate(failed_countable, countable)
    honest_sli = (1.0 - honest_rate) if honest_rate is not None else None

    without = tuple(
        _without_rule(observations, rule, exclusions) for rule in RULE_ORDER
    )

    # Retry amplification (only meaningful when retries exist).
    first = [obs for obs in observations if int(obs.get("attempt_number", 1)) == 1]
    retries = [obs for obs in observations if int(obs.get("attempt_number", 1)) > 1]
    retry_stats = None
    if retries:
        failed_first = sum(1 for obs in first if is_failure(obs))
        failed_attempts = sum(1 for obs in observations if is_failure(obs))
        retry_stats = RetryStats(
            first_attempts=len(first),
            retry_attempts=len(retries),
            failed_first_attempts=failed_first,
            failed_attempts=failed_attempts,
            user_visible_error_rate=error_rate(failed_first, len(first)),
            internal_attempt_error_rate=error_rate(failed_attempts, len(observations)),
            load_amplification=(
                len(observations) / len(first) if first else None
            ),
        )

    return SliResult(
        scenario_id=scenario_id,
        window_start=window_start,
        window_end=window_end,
        observed_seconds=observed_seconds,
        total=total,
        failed_raw=failed_raw,
        raw_error_rate=error_rate(failed_raw, total),
        countable=countable,
        failed_countable=failed_countable,
        honest_error_rate=honest_rate,
        honest_sli=honest_sli,
        excluded=excluded,
        without_exclusion=without,
        retry_stats=retry_stats,
    )
