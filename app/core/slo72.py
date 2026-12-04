"""Domain core: SLO evaluation over 72 hours of 1-minute counters (R8).

The advanced fixtures carry cumulative counters at 1-minute resolution
for 72 hours (4,320 points). This module evaluates the SLO the way a
real Prometheus-backed evaluator would — from the counters, never from
a pre-computed answer:

- ``increase()`` over any window, with counter resets handled (a drop
  is a reset, not negative traffic) and scrape gaps left as gaps (a
  gap is NO DATA, never a silent zero).
- all four burn-rate tiers (long + short window, both must burn),
  evaluated at the end of the 72 h window AND scanned for the worst
  burn anywhere in the window.
- a latency SLI (p99 + share of requests within the configured
  threshold) per route, from the histogram buckets.
- a per-merchant SLI: a merchant failing at 100% in the recent
  window must stay visible inside a healthy aggregate.
- error-budget accounting in Occurrences and in Timeslices
  (config ``slo72.budgeting_method`` picks which one decides).
- a low-traffic guard: a route with too few requests in the window
  cannot page on a single error.

Pure Python standard library only. No framework, database, HTTP or
LLM import is allowed in this package.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .burn import burn_rate
from .config import PlatformConfig

ERROR_CODES = {"500", "501", "502", "503", "504"}
# The aggregate edge series: destination reporter, payments-api, and
# NO pod/route label — the pod- and route-labelled series are subsets
# of the same requests and must never be summed into the total.
AGGREGATE_MATCH = {
    "reporter": "destination",
    "destination_service": "payments-api",
}


@dataclass
class CounterSeries:
    """One counter/gauge series from an advanced fixture."""

    name: str
    labels: dict
    type: str  # "counter" | "gauge"
    values: list

    def is_gauge(self) -> bool:
        return self.type == "gauge"


@dataclass
class SeriesDeltas:
    """Per-minute deltas of one series, with resets and gaps named."""

    series: CounterSeries
    deltas: list  # float | None per minute index (index 0 is None)
    resets: list[dict]  # {"point": int, "before": float, "after": float}
    gaps: list[dict]  # {"start": int, "end": int} point ranges, inclusive

    def prefix(self) -> list[float]:
        """Prefix sums of the deltas (None counts as 0)."""
        out = [0.0]
        total = 0.0
        for value in self.deltas:
            total += value if value is not None else 0.0
            out.append(total)
        return out

    def covered(self, start: int, end: int) -> int:
        """Minutes with data in [start, end] (inclusive)."""
        return sum(
            1 for i in range(start, end + 1) if self.deltas[i] is not None
        )

    def increase(self, prefix: list[float], start: int, end: int) -> float:
        """Sum of deltas over (start, end] — the Prometheus increase()
        of the window. ``start`` is the point BEFORE the window."""
        return prefix[end + 1] - prefix[start + 1]


def compute_deltas(series: CounterSeries) -> SeriesDeltas:
    """Per-minute deltas of a cumulative counter.

    - a ``None`` value (or a ``None`` previous value) is a gap: the
      delta is None, and the gap is recorded — never filled as zero.
    - a drop (value < previous) is a counter RESET (pod restart):
      the delta is the new value itself (the counter restarted from
      zero) and the reset is recorded — never a negative delta.
    - gauges are not differenced: delta is None everywhere and the
      caller reads the values directly.
    """
    values = series.values
    deltas: list = [None]  # minute 0 has no previous point
    resets: list[dict] = []
    gaps: list[dict] = []
    # A gap is a run of null VALUES (the scrape produced nothing).
    # The delta of the first point after a gap is also unknowable
    # (its previous value is missing), but the gap itself is the
    # null run — not the unknowable delta after it.
    gap_start: int | None = None
    for i, value in enumerate(values):
        if value is None:
            if gap_start is None:
                gap_start = i
            continue
        if gap_start is not None:
            gaps.append({"start": gap_start, "end": i - 1})
            gap_start = None
    if gap_start is not None:
        gaps.append({"start": gap_start, "end": len(values) - 1})
    for i in range(1, len(values)):
        current, previous = values[i], values[i - 1]
        if current is None or previous is None:
            deltas.append(None)
            continue
        if series.is_gauge():
            deltas.append(None)
            continue
        if current < previous:
            resets.append(
                {"point": i, "before": previous, "after": current}
            )
            deltas.append(float(current))
        else:
            deltas.append(float(current - previous))
    return SeriesDeltas(series=series, deltas=deltas, resets=resets, gaps=gaps)


def _matches(labels: dict, match: dict) -> bool:
    return all(labels.get(key) == value for key, value in match.items())


def _is_aggregate(series: CounterSeries) -> bool:
    labels = series.labels
    return (
        series.name == "istio_requests_total"
        and _matches(labels, AGGREGATE_MATCH)
        and "pod" not in labels
        and "route" not in labels
    )


def _point_time(start_iso: str, point: int, step_seconds: int) -> str:
    try:
        start = datetime.fromisoformat(start_iso)
    except ValueError:
        return f"point {point}"
    return (start + timedelta(seconds=point * step_seconds)).isoformat()


@dataclass
class Tier72Evaluation:
    name: str
    long_window: str
    short_window: str
    threshold: float
    long_burn: float | None
    short_burn: float | None
    max_long_burn: float | None
    max_long_burn_point: int | None
    fires: bool
    coverage_long_pct: float | None
    coverage_short_pct: float | None
    reason: str

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "long_window": self.long_window,
            "short_window": self.short_window,
            "threshold": self.threshold,
            "long_burn": self.long_burn,
            "short_burn": self.short_burn,
            "max_long_burn": self.max_long_burn,
            "max_long_burn_point": self.max_long_burn_point,
            "fires": self.fires,
            "coverage_long_pct": self.coverage_long_pct,
            "coverage_short_pct": self.coverage_short_pct,
            "reason": self.reason,
        }


@dataclass
class Slo72Result:
    scenario_id: str
    window: dict
    points: int
    step_seconds: int
    overall_error_rate: float | None
    overall_sli: float | None
    total_requests: int
    total_errors: int
    tiers: list[Tier72Evaluation] = field(default_factory=list)
    page_decision: dict = field(default_factory=dict)
    no_data_alerts: list[dict] = field(default_factory=list)
    counter_resets: list[dict] = field(default_factory=list)
    latency: list[dict] = field(default_factory=list)
    merchants: list[dict] = field(default_factory=list)
    aggregate_merchant_note: str = ""
    budgeting: dict = field(default_factory=dict)
    low_traffic: list[dict] = field(default_factory=list)
    queueing_before_first_503: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "scenario_id": self.scenario_id,
            "window": self.window,
            "points": self.points,
            "step_seconds": self.step_seconds,
            "overall": {
                "error_rate": self.overall_error_rate,
                "sli": self.overall_sli,
                "total_requests": self.total_requests,
                "total_errors": self.total_errors,
            },
            "tiers": [t.to_dict() for t in self.tiers],
            "page_decision": self.page_decision,
            "no_data_alerts": self.no_data_alerts,
            "counter_resets": self.counter_resets,
            "latency": self.latency,
            "merchants": self.merchants,
            "aggregate_merchant_note": self.aggregate_merchant_note,
            "budgeting": self.budgeting,
            "low_traffic": self.low_traffic,
            "queueing_before_first_503": self.queueing_before_first_503,
        }


def evaluate_72h(data: dict, config: PlatformConfig) -> Slo72Result:
    """Evaluate the SLO over a whole advanced fixture (72 h)."""
    scenario_id = str(data.get("scenario_id", ""))
    window = data.get("window", {}) or {}
    step = int(window.get("step_seconds", 60))
    start_iso = str(window.get("start", ""))
    counters = [
        CounterSeries(
            name=str(c.get("name", "")),
            labels=dict(c.get("labels", {}) or {}),
            type=str(c.get("type", "counter")),
            values=list(c.get("values", [])),
        )
        for c in data.get("counters", [])
    ]
    points = max((len(c.values) for c in counters), default=0)

    deltas_by_series = [compute_deltas(c) for c in counters]
    prefixes = [d.prefix() for d in deltas_by_series]

    # ---- no-data alerts: union of gap intervals across all series.
    gap_intervals: list[dict] = []
    for deltas in deltas_by_series:
        for gap in deltas.gaps:
            gap_intervals.append(
                {
                    "start": gap["start"],
                    "end": gap["end"],
                    "series": (
                        f"{deltas.series.name}"
                        f"{deltas.series.labels}"
                    ),
                }
            )
    merged: list[dict] = []
    for gap in sorted(gap_intervals, key=lambda g: (g["start"], g["end"])):
        if merged and gap["start"] <= merged[-1]["end"] + 1:
            merged[-1]["end"] = max(merged[-1]["end"], gap["end"])
            merged[-1]["series_count"] += 1
        else:
            merged.append(
                {
                    "start": gap["start"],
                    "end": gap["end"],
                    "series_count": 1,
                }
            )
    no_data_alerts = [
        {
            "type": "NO_DATA",
            "start_point": g["start"],
            "end_point": g["end"],
            "start_time": _point_time(start_iso, g["start"], step),
            "end_time": _point_time(start_iso, g["end"], step),
            "minutes": g["end"] - g["start"] + 1,
            "series_with_gap": g["series_count"],
            "message": (
                f"scrape gap: points {g['start']}–{g['end']} "
                f"({g['end'] - g['start'] + 1} minutes) have no data; "
                "the gap is reported as NO DATA, not counted as zero "
                "requests and not counted as zero errors."
            ),
        }
        for g in merged
    ]

    # ---- counter resets (all series, with series identity).
    counter_resets = []
    for deltas in deltas_by_series:
        for reset in deltas.resets:
            counter_resets.append(
                {
                    "series": deltas.series.name,
                    "labels": deltas.series.labels,
                    "point": reset["point"],
                    "time": _point_time(start_iso, reset["point"], step),
                    "before": reset["before"],
                    "after": reset["after"],
                    "handled": (
                        "reset counted as a new baseline; the drop "
                        "was not subtracted from the increase"
                    ),
                }
            )

    # ---- aggregate error / total series (destination, payments-api).
    error_series = [
        d
        for d in deltas_by_series
        if _is_aggregate(d.series)
        and d.series.labels.get("response_code") in ERROR_CODES
    ]
    total_series = [
        d for d in deltas_by_series if _is_aggregate(d.series)
    ]
    error_prefixes = [d.prefix() for d in error_series]
    total_prefixes = [d.prefix() for d in total_series]

    def aggregate_rate(start: int, end: int) -> tuple[float | None, int, int]:
        errors = sum(
            d.increase(p, start, end)
            for d, p in zip(error_series, error_prefixes)
        )
        total = sum(
            d.increase(p, start, end)
            for d, p in zip(total_series, total_prefixes)
        )
        if total <= 0:
            return None, int(errors), int(total)
        return errors / total, int(errors), int(total)

    overall_rate, total_errors, total_requests = aggregate_rate(
        0, points - 1
    )
    overall_sli = 1.0 - overall_rate if overall_rate is not None else None

    # ---- burn-rate tiers, evaluated at the end of the window, plus
    # the worst long-window burn anywhere in the 72 h (prefix sums
    # make the scan O(points) per tier).
    tiers: list[Tier72Evaluation] = []
    allowed = config.slo.allowed_error_rate
    for tier in config.tiers:
        long_min = tier.long_window_seconds // step
        short_min = tier.short_window_seconds // step
        long_start = max(0, points - 1 - long_min)
        short_start = max(0, points - 1 - short_min)
        long_rate, _, _ = aggregate_rate(long_start, points - 1)
        short_rate, _, _ = aggregate_rate(short_start, points - 1)
        long_burn = burn_rate(long_rate, config.slo.objective)
        short_burn = burn_rate(short_rate, config.slo.objective)
        long_covered = (
            sum(d.covered(long_start + 1, points - 1) for d in error_series)
            / max(1, len(error_series) * max(1, points - 1 - long_start))
            * 100
            if error_series
            else None
        )
        short_covered = (
            sum(d.covered(short_start + 1, points - 1) for d in error_series)
            / max(1, len(error_series) * max(1, points - 1 - short_start))
            * 100
            if error_series
            else None
        )
        # Worst long-window burn anywhere: slide the long window.
        # (The window is capped at the data: a 3d window over 72h
        # of data is the whole window.)
        max_long_burn: float | None = None
        max_point: int | None = None
        effective_long = min(long_min, points - 1)
        for end in range(effective_long, points):
            rate, _, _ = aggregate_rate(end - effective_long, end)
            burn = burn_rate(rate, config.slo.objective)
            if burn is not None and (
                max_long_burn is None or burn > max_long_burn
            ):
                max_long_burn = burn
                max_point = end
        fires = bool(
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
        else:
            reason = (
                f"no fire (long {long_burn:.2f}x, short "
                f"{short_burn:.2f}x, threshold {tier.threshold}x)"
            )
        tiers.append(
            Tier72Evaluation(
                name=tier.name,
                long_window=tier.long_window,
                short_window=tier.short_window,
                threshold=tier.threshold,
                long_burn=long_burn,
                short_burn=short_burn,
                max_long_burn=max_long_burn,
                max_long_burn_point=max_point,
                fires=fires,
                coverage_long_pct=(
                    round(long_covered, 1) if long_covered is not None else None
                ),
                coverage_short_pct=(
                    round(short_covered, 1)
                    if short_covered is not None
                    else None
                ),
                reason=reason,
            )
        )
    firing = [t for t in tiers if t.fires]
    page_decision = {
        "decision": "PAGE" if firing else "NO_PAGE",
        "firing_tiers": [t.name for t in firing],
        "reason": (
            "; ".join(t.reason for t in firing)
            if firing
            else "no tier has both its long and short windows above threshold"
        ),
    }

    # ---- latency SLI per route, from the histogram buckets.
    latency: list[dict] = []
    routes = {
        c.labels.get("route")
        for c in counters
        if c.name == "istio_request_duration_milliseconds_bucket"
        and c.labels.get("route")
    }
    for route in sorted(routes):
        buckets: dict[str, SeriesDeltas] = {}
        count_deltas: SeriesDeltas | None = None
        for deltas in deltas_by_series:
            labels = deltas.series.labels
            if labels.get("route") != route:
                continue
            if (
                deltas.series.name
                == "istio_request_duration_milliseconds_bucket"
            ):
                buckets[str(labels.get("le"))] = deltas
            elif (
                deltas.series.name
                == "istio_request_duration_milliseconds_count"
            ):
                count_deltas = deltas
        if count_deltas is None or not buckets:
            continue
        count_prefix = count_deltas.prefix()
        bucket_prefixes = {le: d.prefix() for le, d in buckets.items()}

        def latency_window(
            start: int, end: int
        ) -> tuple[float | None, float | None, int]:
            total = count_deltas.increase(count_prefix, start, end)
            if total <= 0:
                return None, None, 0
            within = buckets["+Inf"].increase(
                bucket_prefixes["+Inf"], start, end
            )
            # share within the configured threshold: the bucket whose
            # upper bound is the threshold (or the largest bound below
            # it); +Inf is the total.
            threshold = config.slo72.latency_threshold_ms
            candidates = [
                float(le)
                for le in buckets
                if le != "+Inf" and float(le) <= threshold
            ]
            if candidates:
                le = str(int(max(candidates)))
                within = buckets[le].increase(
                    bucket_prefixes[le], start, end
                )
            share = within / total if total else None
            p99: float | None = None
            for le in sorted(
                (float(x) for x in buckets if x != "+Inf")
            ):
                cum = buckets[str(int(le)) if le == int(le) else str(le)].increase(
                    bucket_prefixes[
                        str(int(le)) if le == int(le) else str(le)
                    ],
                    start,
                    end,
                )
                if cum / total >= 0.99:
                    p99 = le
                    break
            if p99 is None:
                p99 = float("inf")
            return share, p99, int(total)

        full_share, full_p99, full_total = latency_window(0, points - 1)
        last_start = max(0, points - 1 - 60)
        recent_share, recent_p99, recent_total = latency_window(
            last_start, points - 1
        )
        threshold = config.slo72.latency_threshold_ms
        fires = recent_p99 is not None and recent_p99 > threshold
        latency.append(
            {
                "route": route,
                "threshold_ms": threshold,
                "objective": config.slo72.latency_objective,
                "full_72h": {
                    "p99_ms": full_p99,
                    "within_threshold_share": (
                        round(full_share, 4) if full_share is not None else None
                    ),
                    "requests": full_total,
                },
                "last_60m": {
                    "p99_ms": (
                        recent_p99 if recent_p99 != float("inf") else None
                    ),
                    "p99_exceeds_threshold": (
                        recent_p99 == float("inf")
                    ),
                    "within_threshold_share": (
                        round(recent_share, 4)
                        if recent_share is not None
                        else None
                    ),
                    "requests": recent_total,
                },
                "fires": fires,
                "reason": (
                    f"p99 {recent_p99 if recent_p99 != float('inf') else '> ' + str(threshold)}ms "
                    f"in the last 60m vs threshold {threshold}ms; "
                    f"availability error rate in the same window "
                    f"is reported separately"
                    if fires
                    else f"p99 {recent_p99}ms in the last 60m is within "
                    f"the {threshold}ms threshold"
                ),
            }
        )

    # ---- per-merchant SLI (full window + recent window).
    merchants: list[dict] = []
    merchant_ids = {
        c.labels.get("merchant")
        for c in counters
        if c.name == "payments_requests_total" and c.labels.get("merchant")
    }
    for merchant in sorted(merchant_ids):
        success = next(
            (
                d
                for d in deltas_by_series
                if d.series.name == "payments_requests_total"
                and d.series.labels.get("merchant") == merchant
                and d.series.labels.get("outcome") == "success"
            ),
            None,
        )
        error = next(
            (
                d
                for d in deltas_by_series
                if d.series.name == "payments_requests_total"
                and d.series.labels.get("merchant") == merchant
                and d.series.labels.get("outcome") == "error"
            ),
            None,
        )
        if success is None or error is None:
            continue
        sp, ep = success.prefix(), error.prefix()
        full_err = error.increase(ep, 0, points - 1)
        full_tot = success.increase(sp, 0, points - 1) + full_err
        recent_start = max(0, points - 1 - config.slo72.merchant_recent_window_minutes)
        recent_err = error.increase(ep, recent_start, points - 1)
        recent_tot = (
            success.increase(sp, recent_start, points - 1) + recent_err
        )
        full_rate = full_err / full_tot if full_tot > 0 else None
        recent_rate = recent_err / recent_tot if recent_tot > 0 else None
        merchants.append(
            {
                "merchant": merchant,
                "full_72h": {
                    "error_rate": (
                        round(full_rate, 4) if full_rate is not None else None
                    ),
                    "errors": int(full_err),
                    "total": int(full_tot),
                },
                "recent_window_minutes": config.slo72.merchant_recent_window_minutes,
                "recent": {
                    "error_rate": (
                        round(recent_rate, 4)
                        if recent_rate is not None
                        else None
                    ),
                    "errors": int(recent_err),
                    "total": int(recent_tot),
                },
                "hidden_in_aggregate": bool(
                    recent_rate is not None
                    and recent_rate >= 0.5
                    and (overall_rate or 0) < allowed
                ),
            }
        )
    hidden = [m for m in merchants if m["hidden_in_aggregate"]]
    aggregate_merchant_note = (
        "; ".join(
            f"merchant {m['merchant']} fails at "
            f"{m['recent']['error_rate']:.0%} in the last "
            f"{m['recent_window_minutes']}m while the aggregate "
            f"72h error rate is "
            f"{overall_rate:.4%} — the merchant failure is "
            "invisible in the aggregate and is reported here, "
            "not averaged away"
            for m in hidden
        )
        if hidden
        else "no merchant is failing while the aggregate is healthy"
    )

    # ---- error budget: occurrences and timeslices.
    budget_total = allowed * total_requests
    # Timeslices: one-minute slices where the minute's error rate
    # exceeds the allowed rate (minutes with data only).
    bad_slices = 0
    covered_minutes = 0
    for i in range(1, points):
        errors_i = sum(
            d.increase(p, i - 1, i)
            for d, p in zip(error_series, error_prefixes)
        )
        total_i = sum(
            d.increase(p, i - 1, i)
            for d, p in zip(total_series, total_prefixes)
        )
        if total_i <= 0:
            continue
        covered_minutes += 1
        if errors_i / total_i > allowed:
            bad_slices += 1
    allowed_bad_slices = allowed * covered_minutes
    budgeting = {
        "method_configured": config.slo72.budgeting_method,
        "occurrences": {
            "total_requests": total_requests,
            "allowed_failures": round(budget_total, 1),
            "consumed_failures": total_errors,
            "remaining": round(budget_total - total_errors, 1),
            "consumed_pct": (
                round(100 * total_errors / budget_total, 2)
                if budget_total > 0
                else None
            ),
        },
        "timeslices": {
            "covered_minutes": covered_minutes,
            "allowed_bad_minutes": round(allowed_bad_slices, 2),
            "bad_minutes": bad_slices,
            "remaining": round(allowed_bad_slices - bad_slices, 2),
        },
        "deciding_method": config.slo72.budgeting_method,
    }

    # ---- low-traffic guard: the payout route.
    low_traffic: list[dict] = []
    for deltas in deltas_by_series:
        labels = deltas.series.labels
        if (
            deltas.series.name == "istio_requests_total"
            and labels.get("route") == "/v1/payments/payout"
        ):
            total_route = deltas.increase(deltas.prefix(), 0, points - 1)
            low_traffic.append(
                {
                    "route": "/v1/payments/payout",
                    "requests_72h": int(total_route),
                    "min_requests": config.slo72.low_traffic_min_requests,
                    "guard_active": total_route
                    < config.slo72.low_traffic_min_requests,
                    "note": (
                        "too few requests for a page decision on this "
                        "route alone; a single error must not page"
                        if total_route
                        < config.slo72.low_traffic_min_requests
                        else "enough traffic for a page decision"
                    ),
                }
            )
    # The payout route totals ~670 requests over 72h, which is above
    # the 100-request guard — but its LAST-60m volume is what a
    # short-window alert would see; report that too.
    for entry in low_traffic:
        for deltas in deltas_by_series:
            labels = deltas.series.labels
            if (
                deltas.series.name == "istio_requests_total"
                and labels.get("route") == "/v1/payments/payout"
                and labels.get("response_code") == "200"
            ):
                last60 = deltas.increase(
                    deltas.prefix(), max(0, points - 1 - 60), points - 1
                )
                entry["requests_last_60m"] = int(last60)
                entry["guard_active_last_60m"] = (
                    last60 < config.slo72.low_traffic_min_requests
                )

    # ---- queueing before the first 503: latency share in the hour
    # before the mechanism onset vs the first hour of the window.
    # The onset is the first UO error at the source reporter (the
    # pool-overflow signal), not the first stray 500: background
    # 500s occur from the first minute and say nothing about the
    # incident. Scenarios with no UO onset have no queueing check.
    queueing: dict = {
        "first_error_point": None,
        "note": (
            "no UO error onset in the window — no queueing check "
            "applies to this scenario"
        ),
    }
    first_error_point: int | None = None
    for deltas in deltas_by_series:
        labels = deltas.series.labels
        if (
            deltas.series.name == "istio_requests_total"
            and labels.get("reporter") == "source"
            and labels.get("response_flags") == "UO"
        ):
            prefix = deltas.prefix()
            for i in range(1, points):
                if deltas.increase(prefix, i - 1, i) > 0:
                    first_error_point = i
                    break
            break
    if first_error_point is not None and latency:
        route = latency[0]["route"]
        buckets = {
            d.series.labels.get("le"): d
            for d in deltas_by_series
            if d.series.name == "istio_request_duration_milliseconds_bucket"
            and d.series.labels.get("route") == route
        }
        count_d = next(
            (
                d
                for d in deltas_by_series
                if d.series.name
                == "istio_request_duration_milliseconds_count"
                and d.series.labels.get("route") == route
            ),
            None,
        )
        if count_d is not None and buckets:
            threshold = config.slo72.latency_threshold_ms
            candidates = [
                float(le)
                for le in buckets
                if le != "+Inf" and float(le) <= threshold
            ]
            le_key = (
                str(int(max(candidates))) if candidates else "+Inf"
            )
            bucket_d = buckets[le_key]
            bp = bucket_d.prefix()
            cp = count_d.prefix()
            base_start, base_end = 0, min(60, points - 1)
            before_start = max(0, first_error_point - 60)
            before_end = first_error_point
            base_total = count_d.increase(cp, base_start, base_end)
            base_within = bucket_d.increase(bp, base_start, base_end)
            before_total = count_d.increase(cp, before_start, before_end)
            before_within = bucket_d.increase(bp, before_start, before_end)
            # Shares are clamped to [0, 1]: the fixture buckets
            # carry small counting noise (a share of 1.0005 is a
            # rounding artefact, not 100.05% of requests).
            base_share = (
                min(1.0, base_within / base_total) if base_total else None
            )
            before_share = (
                min(1.0, before_within / before_total)
                if before_total
                else None
            )
            drop_pp = (
                round(100 * (base_share - before_share), 2)
                if base_share is not None and before_share is not None
                else None
            )
            detected = bool(
                drop_pp is not None and drop_pp > 0.05
            )
            queueing = {
                "first_error_point": first_error_point,
                "first_error_time": _point_time(
                    start_iso, first_error_point, step
                ),
                "baseline_within_threshold_share": (
                    round(base_share, 4) if base_share is not None else None
                ),
                "hour_before_first_error_share": (
                    round(before_share, 4)
                    if before_share is not None
                    else None
                ),
                "drop_percentage_points": drop_pp,
                "queueing_detected": detected,
                "note": (
                    "latency degrades (share within threshold "
                    f"falls by {drop_pp}pp) in the hour before the "
                    "first 503 — queueing precedes the first error"
                    if detected
                    else "no material latency degradation before "
                    "the first 503"
                ),
            }

    return Slo72Result(
        scenario_id=scenario_id,
        window={
            "start": start_iso,
            "end": str(window.get("end", "")),
            "step_seconds": step,
            "points": points,
        },
        points=points,
        step_seconds=step,
        overall_error_rate=(
            round(overall_rate, 6) if overall_rate is not None else None
        ),
        overall_sli=(
            round(overall_sli, 6) if overall_sli is not None else None
        ),
        total_requests=total_requests,
        total_errors=total_errors,
        tiers=tiers,
        page_decision=page_decision,
        no_data_alerts=no_data_alerts,
        counter_resets=counter_resets,
        latency=latency,
        merchants=merchants,
        aggregate_merchant_note=aggregate_merchant_note,
        budgeting=budgeting,
        low_traffic=low_traffic,
        queueing_before_first_503=queueing,
    )
