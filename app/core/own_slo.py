"""R13 — the platform observes itself: its own SLO, a dead-man's
switch, and the three Section 14B alerts.

Pure Python, no I/O. Every evaluator takes an explicit ``now``, so
the alert transitions are deterministic in tests: a fake clock
drives fire → clear without sleeping, and the API passes the real
clock in production.

The three 14B alerts (Section 14B, PDF p. 30 — Part II makes them
REQUIRED, not stretch):
  (1) the indicator crosses the page burn threshold;
  (2) the worker stalls or the action queue age exceeds a threshold;
  (3) a self-healing controller reverts a platform action.
Each has a condition, an observation window and a recovery
condition, and the state records fired_at / cleared_at — an alert
that only ever fires, or never clears, is not verified.

Firing / clearing semantics:
a state-type condition (page burn, worker stall) must hold for the
whole observation window before the alert fires, and must be absent
for the whole recovery window before it clears. A revert, though,
is an EVENT, not a state — a single revert can never "hold" for an
hour, so for the self-heal alert the observation window is the
lookback: a revert inside the last ``observation_window_s`` fires
the alert when it is observed (fired_at is the revert time, the
evidence), and the alert clears once the recovery window passes
without another revert. ``condition_since`` / ``condition_false_since``
are carried in the state, so the windows survive restarts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

# ------------------------------------------------------------ alert ids

ALERT_PAGE_BURN = "page-burn-threshold"
ALERT_WORKER_STALL = "worker-stall-queue-age"
ALERT_SELF_HEAL = "self-heal-revert"

STATE_OK = "ok"
STATE_FIRING = "firing"
STATE_NO_DATA = "no_data"


def parse_ts(text: str | None) -> datetime | None:
    """Parse a stored timestamp: SQLite "YYYY-MM-DD HH:MM:SS"
    (UTC), ISO with "T", a "Z" suffix, or an offset. Returns an
    aware UTC datetime, or None when the text is empty/unparsable
    (a malformed timestamp is reported as missing data, never
    guessed)."""
    if not text:
        return None
    text = str(text).strip()
    try:
        if text.endswith("Z"):
            parsed = datetime.fromisoformat(text[:-1] + "+00:00")
        else:
            parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _iso(moment: datetime | None) -> str | None:
    return moment.astimezone(timezone.utc).isoformat() if moment else None


# ------------------------------------------------------------ alert state


@dataclass
class AlertState:
    """One alert's persisted state. ``condition_since`` is when the
    firing condition first became true; ``condition_false_since``
    is when it first became false — the two clocks that make the
    observation and recovery windows real."""

    alert_id: str
    name: str
    state: str = STATE_OK  # ok | firing | no_data
    fired_at: str | None = None
    cleared_at: str | None = None
    condition_since: str | None = None
    condition_false_since: str | None = None
    detail: str = ""
    evidence: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "alert_id": self.alert_id,
            "name": self.name,
            "state": self.state,
            "fired_at": self.fired_at,
            "cleared_at": self.cleared_at,
            "condition_since": self.condition_since,
            "condition_false_since": self.condition_false_since,
            "detail": self.detail,
            "evidence": list(self.evidence),
        }

    @classmethod
    def from_dict(cls, alert_id: str, name: str, data: dict) -> "AlertState":
        return cls(
            alert_id=alert_id,
            name=name,
            state=str(data.get("state", STATE_OK)),
            fired_at=data.get("fired_at"),
            cleared_at=data.get("cleared_at"),
            condition_since=data.get("condition_since"),
            condition_false_since=data.get("condition_false_since"),
            detail=str(data.get("detail", "")),
            evidence=list(data.get("evidence", []) or []),
        )


def _with_condition_since(
    prior: AlertState | None,
    alert_id: str,
    name: str,
    condition_since: datetime | None,
) -> AlertState | None:
    """Seed the prior state's condition clock from the evidence:
    the condition became true when the evidence says it did, not
    when the evaluator first ran. A prior state that already has
    a condition clock keeps it — the clock is the start of the
    current continuous run, never reset by a re-evaluation."""
    if condition_since is None:
        return prior
    if prior is not None and prior.condition_since is not None:
        return prior
    return AlertState(
        alert_id=alert_id,
        name=name,
        state=prior.state if prior else STATE_OK,
        fired_at=prior.fired_at if prior else None,
        cleared_at=prior.cleared_at if prior else None,
        condition_since=_iso(condition_since),
        condition_false_since=(
            prior.condition_false_since if prior else None
        ),
        detail=prior.detail if prior else "",
        evidence=list(prior.evidence) if prior else [],
    )


def _transition(
    prior: AlertState | None,
    alert_id: str,
    name: str,
    condition: bool,
    now: datetime,
    observation_window_s: int,
    recovery_window_s: int,
    detail: str,
    evidence: list | None = None,
) -> AlertState:
    """One evaluation step for one alert. The state machine is:
    ok --(condition holds for the observation window)--> firing
    firing --(condition absent for the recovery window)--> ok.
    A condition that just started does not fire yet, and a firing
    alert does not clear the moment the condition blips false."""
    state = AlertState(
        alert_id=alert_id,
        name=name,
        state=prior.state if prior else STATE_OK,
        fired_at=prior.fired_at if prior else None,
        cleared_at=prior.cleared_at if prior else None,
        condition_since=prior.condition_since if prior else None,
        condition_false_since=(
            prior.condition_false_since if prior else None
        ),
        detail=detail,
        evidence=list(evidence or []),
    )
    if condition:
        state.condition_false_since = None
        if state.state == STATE_FIRING:
            return state
        since = parse_ts(state.condition_since) or now
        state.condition_since = _iso(since)
        held = (now - since).total_seconds()
        if held >= observation_window_s:
            state.state = STATE_FIRING
            state.fired_at = _iso(
                since + timedelta(seconds=observation_window_s)
            )
            state.detail = (
                f"{detail} — condition held for "
                f"{observation_window_s}s (since {state.condition_since}); "
                f"firing"
            )
        else:
            state.detail = (
                f"{detail} — condition true for {held:.0f}s of the "
                f"{observation_window_s}s observation window; not "
                f"firing yet"
            )
        return state
    # Condition false.
    state.condition_since = None
    if state.state != STATE_FIRING:
        state.condition_false_since = None
        state.detail = detail
        return state
    since_false = parse_ts(state.condition_false_since) or now
    state.condition_false_since = _iso(since_false)
    absent = (now - since_false).total_seconds()
    if absent >= recovery_window_s:
        state.state = STATE_OK
        state.cleared_at = _iso(
            since_false + timedelta(seconds=recovery_window_s)
        )
        state.detail = (
            f"{detail} — condition absent for {recovery_window_s}s "
            f"(since {state.condition_false_since}); cleared"
        )
    else:
        state.detail = (
            f"{detail} — condition absent for {absent:.0f}s of the "
            f"{recovery_window_s}s recovery window; still firing"
        )
    return state


def evaluate_page_burn(
    firing: bool,
    prior: AlertState | None,
    now: datetime,
    observation_window_s: int,
    recovery_window_s: int,
    evidence: list | None = None,
    condition_since: datetime | None = None,
) -> AlertState:
    """14B alert (1): the indicator crosses the page burn
    threshold. ``firing`` is the platform's own page decision for
    the monitored service right now (any tier firing).
    ``condition_since`` is when the burn first crossed the
    threshold (the earliest active PAGE incident's detection
    time) — the observation window is measured from there, not
    from the first evaluation."""
    prior = _with_condition_since(
        prior,
        ALERT_PAGE_BURN,
        "Indicator crosses the page burn threshold",
        condition_since,
    )
    return _transition(
        prior,
        ALERT_PAGE_BURN,
        "Indicator crosses the page burn threshold",
        firing,
        now,
        observation_window_s,
        recovery_window_s,
        (
            "a burn-rate tier is firing (page decision PAGE)"
            if firing
            else "no burn-rate tier is firing"
        ),
        evidence,
    )


def evaluate_worker_stall(
    heartbeat_age_s: float | None,
    queue_age_s: float | None,
    worker_stall_s: int,
    queue_age_threshold_s: int,
    armed: bool,
    prior: AlertState | None,
    now: datetime,
    observation_window_s: int,
    recovery_window_s: int,
    condition_since: datetime | None = None,
) -> AlertState:
    """14B alert (2): the worker stalls or the action queue age
    exceeds a threshold. The worker is stalled when its heartbeat
    is older than ``worker_stall_s``; the queue is too old when
    the oldest queued item exceeds ``queue_age_threshold_s``.
    ``armed`` is False until the first heartbeat ever arrives —
    before that the alert is "no_data", not firing: a platform
    that never reported cannot be said to have stalled.
    ``condition_since`` is when the stall began (the last
    heartbeat, or the oldest queued item's time) — the
    observation window is measured from there."""
    if not armed:
        return AlertState(
            alert_id=ALERT_WORKER_STALL,
            name="Worker stalls or action queue age exceeds threshold",
            state=STATE_NO_DATA,
            detail=(
                "no worker heartbeat has ever been recorded — the "
                "alert is not armed yet"
            ),
        )
    stalled = (
        heartbeat_age_s is not None and heartbeat_age_s > worker_stall_s
    )
    queue_old = (
        queue_age_s is not None and queue_age_s > queue_age_threshold_s
    )
    condition = stalled or queue_old
    if heartbeat_age_s is None:
        detail = "worker heartbeat missing (armed, but no beat on record)"
    elif stalled and queue_old:
        detail = (
            f"worker heartbeat {heartbeat_age_s:.0f}s old "
            f"(stalls after {worker_stall_s}s) and oldest queued "
            f"item {queue_age_s:.0f}s old (threshold "
            f"{queue_age_threshold_s}s)"
        )
    elif stalled:
        detail = (
            f"worker heartbeat {heartbeat_age_s:.0f}s old "
            f"(stalls after {worker_stall_s}s)"
        )
    elif queue_old:
        detail = (
            f"oldest queued item {queue_age_s:.0f}s old "
            f"(threshold {queue_age_threshold_s}s)"
        )
    else:
        detail = (
            f"worker heartbeat {heartbeat_age_s:.0f}s old, oldest "
            f"queued item "
            f"{queue_age_s:.0f}s old — both within thresholds"
            if queue_age_s is not None
            else f"worker heartbeat {heartbeat_age_s:.0f}s old, queue empty"
        )
    prior = _with_condition_since(
        prior,
        ALERT_WORKER_STALL,
        "Worker stalls or action queue age exceeds threshold",
        condition_since,
    )
    return _transition(
        prior,
        ALERT_WORKER_STALL,
        "Worker stalls or action queue age exceeds threshold",
        condition,
        now,
        observation_window_s,
        recovery_window_s,
        detail,
    )


def evaluate_self_heal(
    revert_times: list[datetime],
    prior: AlertState | None,
    now: datetime,
    observation_window_s: int,
    recovery_window_s: int,
) -> AlertState:
    """14B alert (3): a self-healing controller reverts a platform
    action. ``revert_times`` are the recorded times a controller
    reverted something the platform did.

    A revert is an EVENT, not a state, so the observation window
    is the lookback, not a hold: a revert inside the last
    ``observation_window_s`` fires the alert when it is observed
    (fired_at is the revert time — the evidence). A hold
    requirement would make this alert unfireable: a single revert
    ages out of a 1h window exactly when a 1h hold completes. The
    alert clears once the recovery window passes without another
    revert; the condition became false when the last revert aged
    out of the observation window, not when the evaluator first
    noticed its absence."""
    name = "A self-healing controller reverts a platform action"
    in_window = [
        t for t in revert_times if (now - t).total_seconds() <= observation_window_s
    ]
    if in_window:
        latest = max(in_window)
        earliest = min(in_window)
        detail = (
            f"{len(in_window)} self-heal revert(s) in the last "
            f"{observation_window_s}s (latest {latest.isoformat()})"
        )
        if prior is not None and prior.state == STATE_FIRING:
            return AlertState(
                alert_id=ALERT_SELF_HEAL,
                name=name,
                state=STATE_FIRING,
                fired_at=prior.fired_at or _iso(latest),
                cleared_at=None,
                condition_since=(
                    prior.condition_since or _iso(earliest)
                ),
                condition_false_since=None,
                detail=detail + " — still firing",
                evidence=[t.isoformat() for t in sorted(in_window)],
            )
        return AlertState(
            alert_id=ALERT_SELF_HEAL,
            name=name,
            state=STATE_FIRING,
            fired_at=_iso(latest),
            cleared_at=None,
            condition_since=_iso(earliest),
            condition_false_since=None,
            detail=detail + "; firing",
            evidence=[t.isoformat() for t in sorted(in_window)],
        )
    last = max(revert_times) if revert_times else None
    detail = (
        f"no self-heal revert in the last {observation_window_s}s"
        + (f" (last revert {last.isoformat()})" if last else "")
    )
    if prior is None or prior.state != STATE_FIRING:
        return AlertState(
            alert_id=ALERT_SELF_HEAL,
            name=name,
            state=STATE_OK,
            fired_at=prior.fired_at if prior else None,
            cleared_at=prior.cleared_at if prior else None,
            condition_since=None,
            condition_false_since=_iso(last) if last else None,
            detail=detail,
            evidence=[],
        )
    # Firing, and the condition is gone: it became false when the
    # last revert aged out of the observation window.
    false_since = (
        parse_ts(prior.condition_false_since)
        if prior.condition_false_since
        else None
    )
    if false_since is None and last is not None:
        false_since = last + timedelta(seconds=observation_window_s)
    if false_since is None:
        false_since = now
    absent = (now - false_since).total_seconds()
    if absent >= recovery_window_s:
        return AlertState(
            alert_id=ALERT_SELF_HEAL,
            name=name,
            state=STATE_OK,
            fired_at=prior.fired_at,
            cleared_at=_iso(
                false_since + timedelta(seconds=recovery_window_s)
            ),
            condition_since=None,
            condition_false_since=_iso(false_since),
            detail=(
                f"{detail} — condition absent for "
                f"{recovery_window_s}s (since "
                f"{_iso(false_since)}); cleared"
            ),
            evidence=[],
        )
    return AlertState(
        alert_id=ALERT_SELF_HEAL,
        name=name,
        state=STATE_FIRING,
        fired_at=prior.fired_at,
        cleared_at=None,
        condition_since=prior.condition_since,
        condition_false_since=_iso(false_since),
        detail=(
            f"{detail} — condition absent for {absent:.0f}s of the "
            f"{recovery_window_s}s recovery window; still firing"
        ),
        evidence=[],
    )


# -------------------------------------------------------- dead-man's switch


def deadman_status(
    last_heartbeat: datetime | None,
    now: datetime,
    max_gap_s: int,
) -> dict:
    """The dead-man's switch: silence is itself an alert. The
    platform must emit a heartbeat; if none arrives within
    ``max_gap_s``, the switch fires. Before the first heartbeat
    ever arrives the switch is "no_data" — unarmed, not firing."""
    if last_heartbeat is None:
        return {
            "state": STATE_NO_DATA,
            "last_heartbeat": None,
            "gap_seconds": None,
            "max_gap_seconds": max_gap_s,
            "detail": (
                "no heartbeat has ever been recorded — the "
                "dead-man's switch is not armed yet"
            ),
        }
    gap = (now - last_heartbeat).total_seconds()
    if gap > max_gap_s:
        return {
            "state": STATE_FIRING,
            "last_heartbeat": _iso(last_heartbeat),
            "gap_seconds": round(gap, 1),
            "max_gap_seconds": max_gap_s,
            "detail": (
                f"no heartbeat for {gap:.0f}s (max gap "
                f"{max_gap_s}s) — the platform has stopped reporting"
            ),
        }
    return {
        "state": STATE_OK,
        "last_heartbeat": _iso(last_heartbeat),
        "gap_seconds": round(gap, 1),
        "max_gap_seconds": max_gap_s,
        "detail": f"heartbeat {gap:.0f}s ago, within the {max_gap_s}s gap",
    }


# ------------------------------------------------------------ own SLO


def _percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile; None on an empty sample (a
    percentile of nothing is "no data", not zero)."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, int(-(-len(ordered) * pct // 1)))
    return ordered[min(rank, len(ordered)) - 1]


def evaluate_own_slo(
    decision_latencies_s: list[float],
    heartbeat_times: list[datetime],
    now: datetime,
    latency_p95_s: float,
    availability_objective: float,
    min_samples: int = 3,
) -> dict:
    """The platform's own SLO, evaluated like any other service:
    decision latency (DETECTED → attributed/declined) p95, and
    availability measured as the share of 60-second buckets since
    the first heartbeat that contain at least one heartbeat.
    Sample counts are reported beside every number — a 100%
    availability over two buckets is not the same claim as over
    a day of them."""
    p95 = _percentile(decision_latencies_s, 0.95)
    latency = {
        "p95_seconds": p95,
        "threshold_seconds": latency_p95_s,
        "samples": len(decision_latencies_s),
        "min_samples": min_samples,
        "status": (
            "no_data"
            if len(decision_latencies_s) < min_samples
            else ("met" if p95 is not None and p95 <= latency_p95_s else "breaching")
        ),
        "detail": (
            "not enough decisions recorded yet"
            if len(decision_latencies_s) < min_samples
            else (
                f"p95 decision latency {p95:.2f}s "
                f"(threshold {latency_p95_s}s)"
            )
        ),
    }
    if not heartbeat_times:
        availability = {
            "availability": None,
            "objective": availability_objective,
            "buckets": 0,
            "buckets_with_heartbeat": 0,
            "status": "no_data",
            "detail": "no heartbeat has ever been recorded",
        }
    else:
        first = min(heartbeat_times)
        span_s = max(60.0, (now - first).total_seconds())
        total_buckets = int(-(-span_s // 60))
        with_beat = {
            int((t - first).total_seconds() // 60) for t in heartbeat_times
        }
        availability = {
            "availability": (
                len(with_beat) / total_buckets if total_buckets else None
            ),
            "objective": availability_objective,
            "buckets": total_buckets,
            "buckets_with_heartbeat": len(with_beat),
            "status": (
                "met"
                if total_buckets
                and len(with_beat) / total_buckets >= availability_objective
                else "breaching"
            ),
            "detail": (
                f"{len(with_beat)} of {total_buckets} 60s buckets "
                f"since the first heartbeat contain a beat"
            ),
        }
    overall = (
        "no_data"
        if latency["status"] == "no_data" or availability["status"] == "no_data"
        else (
            "met"
            if latency["status"] == "met" and availability["status"] == "met"
            else "breaching"
        )
    )
    return {
        "decision_latency": latency,
        "availability": availability,
        "status": overall,
        "note": (
            "The platform's own SLO: decision latency p95 and "
            "heartbeat availability, evaluated from its own recorded "
            "telemetry — the same discipline as any monitored service."
        ),
    }
