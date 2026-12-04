"""Error budget and multi-window burn rate (R1).

Definitions (Appendix C, SRE Workbook):

- burn rate = observed error rate / error rate the objective permits
             = observed error rate / (1 - objective)
  1x means the budget is consumed exactly at the permitted rate; more
  means it runs out early.

- A tier fires ONLY when its long window AND its short window both
  exceed the tier threshold. The long window gives significance; the
  short window (ANDed) makes the alert reset quickly (errata P1 #6).

Long windows and the 5-minute fixture
--------------------------------------
A 5-minute fixture has no long window (errata P1 #5). For any window
longer than the observed data, the window is extended with the stated
assumption from config: a CLEAN prior — the configured request rate,
zero additional errors, all prior traffic countable. The API reports
the assumption next to the numbers, and also the "rate held"
projection: the burn the long window WOULD show if the observed error
rate continued for the whole window (Appendix C: "if the rate held").
Part I checks accept either reading if the team states which one it
used (errata preamble) — so the assumption is part of the answer, not
a footnote.

Pure Python, no I/O, no framework.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import PlatformConfig, SloConfig

SECONDS_PER_DAY = 86400


def burn_rate(observed_error_rate: float | None, objective: float) -> float | None:
    """observed error rate / (1 - objective). None when no rate."""
    if observed_error_rate is None:
        return None
    allowed = 1.0 - objective
    if allowed <= 0:
        raise ValueError("objective must be below 1.0")
    return observed_error_rate / allowed


def budget_total_failures(slo: SloConfig) -> float:
    """Failures the objective permits over the whole budget window.

    99.9% over 30 days at 100 req/s: 0.001 * 100 * 30 * 86400 = 259,200.
    """
    requests_in_window = (
        slo.request_rate_per_second * slo.budget_window_days * SECONDS_PER_DAY
    )
    return slo.allowed_error_rate * requests_in_window


def budget_consumed_pct(failures: int, budget_total: float) -> float | None:
    if budget_total <= 0:
        return None
    return failures / budget_total * 100.0


def extend_window(
    observed_failed: int,
    observed_total: int,
    observed_seconds: int,
    window_seconds: int,
    request_rate_per_second: float,
) -> tuple[int, int]:
    """(failed, total) for a window longer than the observed data.

    Clean-prior assumption: the extra seconds carry the configured
    request rate and ZERO additional errors. Windows shorter than or
    equal to the observed data are returned unchanged.
    """
    if window_seconds <= observed_seconds:
        return observed_failed, observed_total
    extra_seconds = window_seconds - observed_seconds
    extra_requests = int(round(request_rate_per_second * extra_seconds))
    return observed_failed, observed_total + extra_requests


@dataclass(frozen=True)
class TierEvaluation:
    name: str
    long_window: str
    short_window: str
    threshold: float
    burns_budget_in: str
    long_burn: float | None
    short_burn: float | None
    rate_held_burn: float | None
    fires: bool
    reason: str

    def to_dict(self) -> dict:
        return {
            "tier": self.name,
            "long_window": self.long_window,
            "short_window": self.short_window,
            "threshold": self.threshold,
            "burns_budget_in": self.burns_budget_in,
            "long_window_burn": self.long_burn,
            "short_window_burn": self.short_burn,
            "rate_held_long_window_burn": self.rate_held_burn,
            "fires": self.fires,
            "reason": self.reason,
        }


def _window_burn(
    failed: int,
    total: int,
    observed_seconds: int,
    window_seconds: int,
    config: PlatformConfig,
) -> tuple[float | None, float | None]:
    """(burn for the window, rate-held burn).

    The rate-held burn is what the window would show if the observed
    honest error rate continued for the whole window.
    """
    rate = failed / total if total > 0 else None
    rate_held = burn_rate(rate, config.slo.objective)
    ext_failed, ext_total = extend_window(
        failed,
        total,
        observed_seconds,
        window_seconds,
        config.slo.request_rate_per_second,
    )
    ext_rate = ext_failed / ext_total if ext_total > 0 else None
    return burn_rate(ext_rate, config.slo.objective), rate_held


def evaluate_tiers(
    failed_countable: int,
    countable: int,
    observed_seconds: int,
    config: PlatformConfig,
) -> list[TierEvaluation]:
    """Evaluate every ladder tier from the honest (countable) numbers."""
    evaluations: list[TierEvaluation] = []
    for tier in config.tiers:
        long_burn, rate_held = _window_burn(
            failed_countable,
            countable,
            observed_seconds,
            tier.long_window_seconds,
            config,
        )
        short_burn, _ = _window_burn(
            failed_countable,
            countable,
            observed_seconds,
            tier.short_window_seconds,
            config,
        )
        fires = (
            long_burn is not None
            and short_burn is not None
            and long_burn >= tier.threshold
            and short_burn >= tier.threshold
        )
        if long_burn is None or short_burn is None:
            reason = "no countable requests in window"
        elif fires:
            reason = (
                f"both windows exceed {tier.threshold}x "
                f"(long {long_burn:.2f}x, short {short_burn:.2f}x)"
            )
        elif long_burn < tier.threshold and short_burn >= tier.threshold:
            reason = (
                f"short window burns at {short_burn:.2f}x but long window "
                f"is {long_burn:.2f}x, below {tier.threshold}x "
                f"(assumption: {config.long_window_prior} prior)"
            )
        elif short_burn < tier.threshold and long_burn >= tier.threshold:
            reason = (
                f"long window burns at {long_burn:.2f}x but short window "
                f"is {short_burn:.2f}x, below {tier.threshold}x"
            )
        else:
            reason = (
                f"neither window exceeds {tier.threshold}x "
                f"(long {long_burn:.2f}x, short {short_burn:.2f}x)"
            )
        evaluations.append(
            TierEvaluation(
                name=tier.name,
                long_window=tier.long_window,
                short_window=tier.short_window,
                threshold=tier.threshold,
                burns_budget_in=tier.burns_budget_in,
                long_burn=long_burn,
                short_burn=short_burn,
                rate_held_burn=rate_held,
                fires=fires,
                reason=reason,
            )
        )
    return evaluations


def page_decision(evaluations: list[TierEvaluation]) -> dict:
    """PAGE when any tier fires; otherwise NO_PAGE, with the reason."""
    firing = [ev for ev in evaluations if ev.fires]
    if firing:
        return {
            "decision": "PAGE",
            "firing_tiers": [ev.name for ev in firing],
            "reason": "; ".join(ev.reason for ev in firing),
        }
    return {
        "decision": "NO_PAGE",
        "firing_tiers": [],
        "reason": "no tier has both its long and short windows above threshold",
    }
