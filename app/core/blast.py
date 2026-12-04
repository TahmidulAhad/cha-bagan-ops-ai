"""Judgement 2 — blast radius and severity (R3).

From the measured impact, not from how loud the symptom is:

- affected services and routes, with user-visible counts;
- internal error rate vs user-visible error rate, side by side, with
  the retry amplification factor and the counters it came from;
- severity from the table in Sections 3 and 8. The policy sets no
  numerical formula, so this module states the one it uses
  (docs/ADR-002-severity-formula.md):

  1. attribution declined                       -> UNATTRIBUTED
  2. the R1 page decision fires (burn above the
     page threshold, long + short windows)       -> SEV-1
  3. impact confined to a subset (canary-only,
     one pod, one route)                        -> SEV-2
  4. user-visible errors burn the budget faster
     than allowed (short-window burn > 1x),
     page not firing                            -> SEV-2
  5. otherwise (anomaly, no user-visible impact
     beyond the objective)                      -> SEV-3

A report count alone never sets severity: a single failing edge
request path outranks a service that failed loudly three hundred
times on an internal batch job nobody waits on.

Pure Python, no I/O, no framework.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from .attribute import Attribution, STATUS_NEEDS_REVIEW
from .sli import SliResult, is_failure

SEV_1 = "SEV-1"
SEV_2 = "SEV-2"
SEV_3 = "SEV-3"
SEV_UNATTRIBUTED = "UNATTRIBUTED"


@dataclass(frozen=True)
class Amplification:
    """Retry amplification, from the observed counters (R3).

    - error_rate_amplification: internal attempt error rate /
      user-visible (first-attempt) error rate. Section 13 scenario D
      states it as the ratio of the two rates; the corrected fixture
      gives 11.11% / 4% = 2.78.
    - load_amplification: total attempts / first attempts (errata P1
      #4: 32,400 / 30,000 = 1.08x). The budget is charged on the
      user-visible rate, never on the internal one.
    """

    error_rate_amplification: float | None
    load_amplification: float | None
    first_attempts: int
    retry_attempts: int
    failed_first_attempts: int
    failed_attempts: int

    def to_dict(self) -> dict:
        return {
            "error_rate_amplification": self.error_rate_amplification,
            "load_amplification": self.load_amplification,
            "first_attempts": self.first_attempts,
            "retry_attempts": self.retry_attempts,
            "failed_first_attempts": self.failed_first_attempts,
            "failed_attempts": self.failed_attempts,
        }


@dataclass(frozen=True)
class BlastResult:
    scenario_id: str
    affected_services: tuple[str, ...]
    affected_routes: tuple[str, ...]
    user_visible_requests: int
    user_visible_failures: int
    user_visible_error_rate: float | None
    internal_requests: int
    internal_failures: int
    internal_error_rate: float | None
    amplification: Amplification | None
    subset_confinement: str | None  # e.g. "canary", "pod:<name>", "route:<r>"
    named_entity: str | None  # pod name / canary subset, when one is named
    severity: str
    severity_reason: str
    page_firing: bool
    page_threshold: float

    def to_dict(self) -> dict:
        return {
            "scenario_id": self.scenario_id,
            "affected_services": list(self.affected_services),
            "affected_routes": list(self.affected_routes),
            "user_visible": {
                "requests": self.user_visible_requests,
                "failures": self.user_visible_failures,
                "error_rate": self.user_visible_error_rate,
            },
            "internal": {
                "requests": self.internal_requests,
                "failures": self.internal_failures,
                "error_rate": self.internal_error_rate,
            },
            "retry_amplification": (
                self.amplification.to_dict() if self.amplification else None
            ),
            "subset_confinement": self.subset_confinement,
            "named_entity": self.named_entity,
            "severity": self.severity,
            "severity_reason": self.severity_reason,
            "page": {"firing": self.page_firing, "threshold": self.page_threshold},
        }


def _failing_services_and_routes(observations: list[dict]) -> tuple[list[str], list[str]]:
    services = sorted(
        {str(obs.get("service", "")) for obs in observations if is_failure(obs)}
        - {""}
    )
    routes = sorted(
        {str(obs.get("route", "")) for obs in observations if is_failure(obs)} - {""}
    )
    return services, routes


def _upstream_service(logs: list[dict], spans: list[dict]) -> str | None:
    for log in logs:
        raw = log.get("message", "")
        try:
            body = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, TypeError):
            body = {}
        if isinstance(body, dict) and body.get("upstream"):
            return str(body["upstream"])
    for span in spans:
        address = (span.get("attributes") or {}).get("server.address")
        if address:
            return str(address)
    return None


def _detect_confinement(
    observations: list[dict],
    attribution: Attribution,
    allowed_error_rate: float,
) -> tuple[str | None, str | None]:
    """(confinement label, named entity) or (None, None).

    Canary-only: at least 99% of raw failures are canary traffic and
    the stable (non-canary) error rate stays within the objective.
    Single pod: the attribution names a pod. Single route: more than
    one route exists and failures sit on exactly one.
    """
    if attribution.mechanism == "pod_crash" and attribution.object_name:
        return f"pod:{attribution.object_name}", attribution.object_name

    canary_failed = sum(
        1 for obs in observations if obs.get("is_canary") and is_failure(obs)
    )
    raw_failed = sum(1 for obs in observations if is_failure(obs))
    stable = [obs for obs in observations if not obs.get("is_canary")]
    stable_failed = sum(1 for obs in stable if is_failure(obs))
    stable_rate = (stable_failed / len(stable)) if stable else None
    if (
        raw_failed > 0
        and canary_failed / raw_failed >= 0.99
        and stable_rate is not None
        and stable_rate <= allowed_error_rate
    ):
        subset = attribution.object_name or "canary"
        return "canary", subset

    routes = sorted({str(obs.get("route", "")) for obs in observations} - {""})
    failing_routes = sorted(
        {str(obs.get("route", "")) for obs in observations if is_failure(obs)} - {""}
    )
    if len(routes) > 1 and len(failing_routes) == 1:
        return f"route:{failing_routes[0]}", failing_routes[0]
    return None, None


def assess_blast(
    scenario_id: str,
    sli: SliResult,
    observations: list[dict],
    logs: list[dict],
    spans: list[dict],
    attribution: Attribution,
    page_firing: bool,
    page_threshold: float,
    allowed_error_rate: float,
) -> BlastResult:
    """Measure the blast radius and set severity from measured impact."""
    services, routes = _failing_services_and_routes(observations)
    upstream = _upstream_service(logs, spans)
    if (
        attribution.status != STATUS_NEEDS_REVIEW
        and attribution.mechanism not in ("pod_crash", "mesh_rate_limited")
        and upstream
        and upstream not in services
    ):
        services = sorted([*services, upstream])

    internal_requests = sli.total
    internal_failures = sli.failed_raw
    internal_rate = sli.raw_error_rate
    user_visible_rate = sli.honest_error_rate

    amplification = None
    if sli.retry_stats is not None:
        stats = sli.retry_stats
        ratio = None
        if (
            stats.user_visible_error_rate
            and stats.internal_attempt_error_rate is not None
        ):
            ratio = (
                stats.internal_attempt_error_rate / stats.user_visible_error_rate
            )
        amplification = Amplification(
            error_rate_amplification=ratio,
            load_amplification=stats.load_amplification,
            first_attempts=stats.first_attempts,
            retry_attempts=stats.retry_attempts,
            failed_first_attempts=stats.failed_first_attempts,
            failed_attempts=stats.failed_attempts,
        )

    confinement, named_entity = _detect_confinement(
        observations, attribution, allowed_error_rate
    )

    short_burn = (
        (user_visible_rate / allowed_error_rate)
        if user_visible_rate is not None and allowed_error_rate > 0
        else None
    )

    if attribution.status == STATUS_NEEDS_REVIEW:
        severity = SEV_UNATTRIBUTED
        reason = f"attribution declined: {attribution.reason}"
    elif page_firing:
        severity = SEV_1
        reason = (
            f"user-visible failures burn the 30-day budget above the "
            f"page threshold ({page_threshold}x, long + short windows)"
        )
    elif confinement is not None:
        severity = SEV_2
        reason = f"degradation confined to a subset: {confinement}"
    elif short_burn is not None and short_burn > 1:
        severity = SEV_2
        reason = (
            f"user-visible errors burn the budget at {short_burn:.1f}x "
            f"the allowed rate on the short window, but no tier fires "
            f"(page threshold {page_threshold}x)"
        )
    else:
        severity = SEV_3
        reason = (
            "configuration or health anomaly with no measured "
            "user-visible impact beyond the objective"
        )

    return BlastResult(
        scenario_id=scenario_id,
        affected_services=tuple(services),
        affected_routes=tuple(routes),
        user_visible_requests=sli.countable,
        user_visible_failures=sli.failed_countable,
        user_visible_error_rate=user_visible_rate,
        internal_requests=internal_requests,
        internal_failures=internal_failures,
        internal_error_rate=internal_rate,
        amplification=amplification,
        subset_confinement=confinement,
        named_entity=named_entity,
        severity=severity,
        severity_reason=reason,
        page_firing=page_firing,
        page_threshold=page_threshold,
    )
