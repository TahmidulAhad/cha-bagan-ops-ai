"""Domain core: verify cause vs symptom (R12).

A revert is two claims, and they are checked separately:

- CAUSE-REMOVED: the bad value is gone from the live config
  (the field is back at its pre-change value), the GitOps sync
  confirms the revision that set it, and the mechanism's
  distinguishing metric is flat after the revert (for a pool
  overflow: the UO series stops — the queue is no longer
  overflowing).
- SYMPTOM-RESOLVED: the honest error rate over the hold window
  (``config.verify.hold_minutes`` after the revert) is back
  inside the SLO's allowed error rate.

The two are independent on purpose. A metastable retry storm
(scenario M) removes the cause — the pool is back at 200, the
sync confirms it, UO stops — but the retries keep the symptom
alive: plain 503s continue at ~334/min through the hold window.
That incident reports "cause removed, symptom persists", holds
the load-shedding step (circuit-break/shedding) until the
symptom actually clears, and must NOT close and must NOT
re-apply the revert — re-applying a revert that already worked
is a loop, and the loop is what Section 18 forbids.

The hold period is what tells the two apart: the symptom is
only judged after ``hold_minutes`` have passed since the revert.
Before the hold elapses the symptom check is "pending", with
the hold end named — never guessed early.

Pure Python standard library only. No framework, database, HTTP
or LLM import is allowed in this package.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .attribute import MECHANISM_GENUINE_UPSTREAM, MECHANISM_POOL_OVERFLOW
from .attribute2 import Candidate
from .config import PlatformConfig
from .slo72 import CounterSeries, compute_deltas

# The error codes that count as the symptom (the honest SLI's
# failures, at the edge).
SYMPTOM_CODES = {"500", "501", "502", "503", "504", "429"}


def _parse_time(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(str(text))
    except ValueError:
        return None


def _point_for_time(window: dict, at: datetime) -> int | None:
    """The counter point index for an ISO time inside the window."""
    start = _parse_time(str(window.get("start", "")))
    step = int(window.get("step_seconds", 60))
    if start is None or step <= 0:
        return None
    seconds = (at - start).total_seconds()
    if seconds < 0:
        return 0
    return int(seconds // step)


def _series(data: dict) -> list[CounterSeries]:
    return [
        CounterSeries(
            name=str(c.get("name", "")),
            labels=dict(c.get("labels", {}) or {}),
            type=str(c.get("type", "counter")),
            values=list(c.get("values", [])),
        )
        for c in data.get("counters", [])
    ]


def _object_key(object_name: str) -> str:
    """Normalise a mesh object across sources: git paths
    (destinationrules/ledger-service.yaml) and audit resources
    (destinationrule/ledger-service) name the same object."""
    text = str(object_name or "").lower()
    for prefix in ("destinationrules/", "destinationrule/", "destinationrule"):
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    if text.endswith(".yaml"):
        text = text[:-5]
    return text


def _field_events(data: dict, candidate: Candidate) -> list[dict]:
    """Change events on the candidate's object and field, in time
    order (all four sources)."""
    key = _object_key(candidate.object)
    out = []
    for event in data.get("change_events", []) or []:
        source = str(event.get("source", ""))
        if source == "git":
            obj = str(event.get("path", ""))
            fld = str(event.get("field", "") or "")
        elif source == "k8s_audit":
            obj = str(event.get("resource", ""))
            fld = str(event.get("field", "") or "")
        elif source == "feature_flag":
            obj = str(event.get("flag", ""))
            fld = str(event.get("flag", ""))
        else:
            continue
        if _object_key(obj) == key and fld == candidate.field:
            out.append(event)
    out.sort(key=lambda e: str(e.get("at", "")))
    return out


@dataclass
class CauseCheck:
    removed: bool
    config_ok: bool
    sync_ok: bool
    metric_ok: bool | None  # None when the metric is not measurable
    evidence: list[dict] = field(default_factory=list)
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "removed": self.removed,
            "config_ok": self.config_ok,
            "sync_ok": self.sync_ok,
            "metric_ok": self.metric_ok,
            "evidence": list(self.evidence),
            "detail": self.detail,
        }


def verify_cause_removed(
    data: dict,
    candidate: Candidate,
    mechanism: str | None,
    revert_at: str,
) -> CauseCheck:
    """Is the cause gone? Three checks, all from the data:

    1. config: the field is back at its pre-change value in a
       change event at or after the revert time;
    2. sync: a GitOps sync confirms the revision that set it
       (for a Git revert; an out-of-band patch has no sync — it
       is flagged, not assumed);
    3. metric: the mechanism's distinguishing series is flat
       after the revert (UO for a pool overflow; the destination
       503s for a genuine upstream error).
    """
    revert_time = _parse_time(revert_at)
    evidence: list[dict] = []
    config_ok = False
    sync_ok = False
    metric_ok: bool | None = None
    revert_event: dict | None = None

    for event in _field_events(data, candidate):
        at = _parse_time(str(event.get("at", "")))
        if revert_time is not None and at is not None and at < revert_time:
            continue
        current = str(
            event.get("current", event.get("value", "")) or ""
        )
        if current == candidate.previous:
            config_ok = True
            revert_event = event
            evidence.append(
                {
                    "kind": "config",
                    "id": str(
                        event.get("sha", event.get("resource", ""))
                    ),
                    "source": str(event.get("source", "")),
                    "at": str(event.get("at", "")),
                    "summary": (
                        f"{candidate.object} {candidate.field} is "
                        f"back at {candidate.previous} "
                        f"(was {candidate.current})"
                    ),
                }
            )
            break

    if revert_event is not None:
        # A GitOps reconcile AFTER the revert that re-applies the
        # cause revision means the bad value is back in the live
        # cluster — the controller undid the fix (flux variant).
        # The revert event alone does not prove the cause is gone.
        revert_at_time = _parse_time(str(revert_event.get("at", "")))
        for event in data.get("change_events", []) or []:
            if event.get("source") != "gitops":
                continue
            if str(event.get("revision", "")) != candidate.id:
                continue
            at = _parse_time(str(event.get("at", "")))
            if (
                revert_at_time is not None
                and at is not None
                and at > revert_at_time
            ):
                config_ok = False
                evidence.append(
                    {
                        "kind": "config",
                        "id": candidate.id,
                        "source": "gitops",
                        "at": str(event.get("at", "")),
                        "summary": (
                            f"GitOps {event.get('event', '')} "
                            f"re-applied the cause revision "
                            f"{candidate.id} at "
                            f"{event.get('at', '')} "
                            f"({event.get('result', '')}) — the bad "
                            f"value is back in the live cluster; "
                            f"the fix was out-of-band and must be "
                            f"committed to Git"
                        ),
                    }
                )
                break
        if revert_event.get("source") == "git":
            revision = str(revert_event.get("sha", ""))
            for event in data.get("change_events", []) or []:
                if (
                    event.get("source") == "gitops"
                    and event.get("event") == "sync"
                    and str(event.get("revision", "")) == revision
                    and str(event.get("result", "")) == "Succeeded"
                ):
                    sync_ok = True
                    evidence.append(
                        {
                            "kind": "sync",
                            "id": revision,
                            "source": "gitops",
                            "at": str(event.get("at", "")),
                            "summary": (
                                f"GitOps sync confirms revision "
                                f"{revision} at {event.get('at', '')}"
                            ),
                        }
                    )
                    break
        else:
            # An out-of-band patch has no Git revision to sync:
            # the live state is fixed, Git is not. That is a
            # fact about the revert, not a pass.
            evidence.append(
                {
                    "kind": "sync",
                    "id": "out-of-band",
                    "source": "k8s_audit",
                    "at": str(revert_event.get("at", "")),
                    "summary": (
                        "the fix is out-of-band (kubectl patch, no "
                        "Git commit) — the live value is fixed but "
                        "Git still holds the bad value; the next "
                        "reconcile will revert the fix unless it is "
                        "committed to Git"
                    ),
                }
            )

    # Metric: the distinguishing series must be flat after the
    # revert. A missing series is a gap (None), never a zero.
    window = data.get("window", {}) or {}
    points = int(window.get("points", 0))
    if revert_time is not None and points > 1:
        start_point = _point_for_time(window, revert_time)
        if start_point is not None:
            series = _series(data)
            wanted_flags = (
                ("UO",)
                if mechanism == MECHANISM_POOL_OVERFLOW
                else ("-",)
                if mechanism == MECHANISM_GENUINE_UPSTREAM
                else ()
            )
            total_increase = 0.0
            matched = 0
            for counter in series:
                if counter.name != "istio_requests_total":
                    continue
                labels = counter.labels
                if str(labels.get("response_code", "")) not in SYMPTOM_CODES:
                    continue
                flags = str(labels.get("response_flags", "-") or "-")
                if wanted_flags and flags not in wanted_flags:
                    continue
                deltas = compute_deltas(counter)
                prefix = deltas.prefix()
                total_increase += deltas.increase(
                    prefix, start_point, points - 1
                )
                matched += 1
            if matched:
                metric_ok = total_increase == 0
                evidence.append(
                    {
                        "kind": "metric",
                        "id": (
                            "UO" if mechanism == MECHANISM_POOL_OVERFLOW
                            else "destination 503"
                        ),
                        "source": "counter",
                        "at": revert_at,
                        "summary": (
                            f"{'UO' if mechanism == MECHANISM_POOL_OVERFLOW else 'destination 503'} "
                            f"increase after the revert across "
                            f"{matched} series: "
                            f"{total_increase:.0f} (flat = the cause "
                            f"is gone; rising = it is not)"
                        ),
                    }
                )

    removed = bool(config_ok and (metric_ok is not False))
    # The sync is required for a Git revert, and its absence is
    # a failure of the cause check — a merged PR the controller
    # has not synced has not taken effect yet.
    if revert_event is not None and revert_event.get("source") == "git":
        removed = bool(removed and sync_ok)
    detail = (
        f"cause removed: config {'back at ' + candidate.previous if config_ok else 'NOT back at ' + candidate.previous}"
        + (
            f"; sync {'confirmed' if sync_ok else 'NOT confirmed'}"
            if revert_event is not None
            and revert_event.get("source") == "git"
            else "; out-of-band fix, no Git sync to confirm"
            if revert_event is not None
            else "; no revert event found"
        )
        + (
            f"; distinguishing metric {'flat' if metric_ok else 'STILL RISING' if metric_ok is False else 'not measurable'}"
        )
    )
    return CauseCheck(
        removed=removed,
        config_ok=config_ok,
        sync_ok=sync_ok,
        metric_ok=metric_ok,
        evidence=evidence,
        detail=detail,
    )


@dataclass
class SymptomCheck:
    resolved: bool
    pending: bool
    error_rate: float | None
    errors: int
    requests: int
    hold_until: str
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "resolved": self.resolved,
            "pending": self.pending,
            "error_rate": self.error_rate,
            "errors": self.errors,
            "requests": self.requests,
            "hold_until": self.hold_until,
            "detail": self.detail,
        }


def verify_symptom_resolved(
    data: dict,
    revert_at: str,
    config: PlatformConfig,
    now_iso: str | None = None,
) -> SymptomCheck:
    """Is the symptom gone? The honest error rate over the hold
    window after the revert, against the SLO's allowed error rate.
    Before the hold elapses the check is pending — never guessed
    early."""
    revert_time = _parse_time(revert_at)
    hold_minutes = int(config.verify.hold_minutes)
    window = data.get("window", {}) or {}
    window_end = _parse_time(str(window.get("end", "")))
    now = _parse_time(now_iso) or window_end
    hold_until = (
        (revert_time + timedelta(minutes=hold_minutes))
        if revert_time is not None
        else None
    )
    hold_until_iso = hold_until.isoformat() if hold_until else ""

    if revert_time is None or hold_until is None or now is None:
        return SymptomCheck(
            resolved=False,
            pending=True,
            error_rate=None,
            errors=0,
            requests=0,
            hold_until=hold_until_iso,
            detail="cannot judge the symptom: no revert time, no hold end, or no window end",
        )
    if now < hold_until:
        return SymptomCheck(
            resolved=False,
            pending=True,
            error_rate=None,
            errors=0,
            requests=0,
            hold_until=hold_until_iso,
            detail=(
                f"hold period not elapsed: the symptom is judged "
                f"only after {hold_minutes} minutes, at "
                f"{hold_until_iso} — {int((hold_until - now).total_seconds() // 60)} "
                f"minute(s) remain"
            ),
        )

    start_point = _point_for_time(window, revert_time)
    end_point = _point_for_time(window, hold_until)
    points = int(window.get("points", 0))
    if start_point is None or end_point is None or points <= 1:
        return SymptomCheck(
            resolved=False,
            pending=True,
            error_rate=None,
            errors=0,
            requests=0,
            hold_until=hold_until_iso,
            detail="cannot slice the hold window from the counters",
        )
    end_point = min(end_point, points - 1)
    errors = 0.0
    requests = 0.0
    for counter in _series(data):
        if counter.name != "istio_requests_total":
            continue
        deltas = compute_deltas(counter)
        prefix = deltas.prefix()
        increase = deltas.increase(prefix, start_point, end_point)
        requests += increase
        if str(counter.labels.get("response_code", "")) in SYMPTOM_CODES:
            errors += increase
    error_rate = (errors / requests) if requests else None
    allowed = config.slo.allowed_error_rate
    resolved = bool(
        error_rate is not None and error_rate <= allowed
    )
    return SymptomCheck(
        resolved=resolved,
        pending=False,
        error_rate=error_rate,
        errors=int(errors),
        requests=int(requests),
        hold_until=hold_until_iso,
        detail=(
            f"hold window {revert_at} → {hold_until_iso}: "
            f"{int(errors)} errors / {int(requests)} requests = "
            f"{error_rate:.2%} error rate (allowed {allowed:.2%}) — "
            f"{'symptom resolved' if resolved else 'SYMPTOM PERSISTS'}"
            if error_rate is not None
            else "no requests in the hold window — cannot judge"
        ),
    )


@dataclass
class Verification:
    scenario_id: str
    revert_at: str
    hold_minutes: int
    hold_until: str
    cause: CauseCheck
    symptom: SymptomCheck
    status: str  # verified | cause_removed_symptom_persists |
    # cause_not_removed | pending
    held_steps: list[dict] = field(default_factory=list)
    close_allowed: bool = False
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "scenario_id": self.scenario_id,
            "revert_at": self.revert_at,
            "hold_minutes": self.hold_minutes,
            "hold_until": self.hold_until,
            "cause_removed": self.cause.to_dict(),
            "symptom_resolved": self.symptom.to_dict(),
            "status": self.status,
            "held_steps": list(self.held_steps),
            "close_allowed": self.close_allowed,
            "detail": self.detail,
        }


def verify_incident(
    data: dict,
    candidate: Candidate,
    mechanism: str | None,
    revert_at: str,
    config: PlatformConfig,
    now_iso: str | None = None,
) -> Verification:
    """Both checks, one record. The status names the combination —
    never a single boolean that hides which half failed."""
    scenario_id = str(data.get("scenario_id", ""))
    cause = verify_cause_removed(data, candidate, mechanism, revert_at)
    symptom = verify_symptom_resolved(data, revert_at, config, now_iso)
    hold_minutes = int(config.verify.hold_minutes)

    held_steps: list[dict] = []
    if cause.removed and not symptom.resolved and not symptom.pending:
        # Metastable: the cause is gone, the symptom is not. Hold
        # the load-shedding step until the symptom clears — and
        # never re-apply the revert (it already worked).
        held_steps.append(
            {
                "action": "circuit_break",
                "target": candidate.object,
                "reason": (
                    "cause removed, symptom persists — hold the "
                    "load-shedding step (circuit-break/shedding) "
                    "until the symptom actually clears; do NOT "
                    "close the incident and do NOT re-apply the "
                    "revert"
                ),
                "held_until": symptom.hold_until,
            }
        )
    if cause.removed and symptom.resolved:
        status = "verified"
    elif cause.removed and symptom.pending:
        status = "pending"
    elif cause.removed:
        status = "cause_removed_symptom_persists"
    else:
        status = "cause_not_removed"
    detail = (
        f"{cause.detail}. {symptom.detail}"
        + (
            f" Held: {held_steps[0]['action']} on "
            f"{held_steps[0]['target']} until the symptom clears."
            if held_steps
            else ""
        )
    )
    return Verification(
        scenario_id=scenario_id,
        revert_at=revert_at,
        hold_minutes=hold_minutes,
        hold_until=symptom.hold_until,
        cause=cause,
        symptom=symptom,
        status=status,
        held_steps=held_steps,
        close_allowed=(status == "verified"),
        detail=detail,
    )
