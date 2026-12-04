"""Judgement 3 — incident lifecycle + closure (R6, Section 9).

Statuses (Section 9). The forward path is linear; the three return
paths are what decide whether the platform can retry a failed fix,
ask a human, or hand over to one:

    DETECTED → ATTRIBUTING → ATTRIBUTED (or NEEDS_REVIEW)
        → PLANNING → AWAITING_APPROVAL / EXECUTING → VERIFYING
        → RESOLVED (only from VERIFYING, only with a closure record)
        / ESCALATED

    VERIFYING → PLANNING when the indicator does not recover
    (one retry with a new decision); a second failed verification
    escalates — never loops.
    ESCALATED → PLANNING when a human resumes ownership, with the
    escalating reason preserved.
    A reopened RESOLVED incident returns to ATTRIBUTING, preserving
    the original closure and the reason for reopening.

Processing state and decision state are kept separate: the
lifecycle status says what the pipeline has done; ``decision_state``
says what a human has decided (attribution confirmed/declined,
plan approved/rejected, closure requested/granted). A successfully
generated attribution is not automatically a confirmed cause, and a
successfully executed action is not automatically a confirmed
recovery.

Closure is a human act by design: an incident reaches RESOLVED
only from VERIFYING, only with a recorded recovery verification,
and only with a recorded closure. A closure attempt without a
verification is REFUSED and the refusal is recorded.

History event types (Section 9, all thirteen): incident_detected,
indicator_computed, cause_attributed, cause_declined,
severity_changed, plan_proposed, approval_requested, action_executed,
action_replayed, action_refused, recovery_verified,
incident_resolved, incident_escalated. Each event records the type,
timestamp (UTC), actor, affected record id and a note or
before/after values.

Pure Python, no I/O, no framework.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# ------------------------------------------------------------ statuses

STATUS_DETECTED = "DETECTED"
STATUS_ATTRIBUTING = "ATTRIBUTING"
STATUS_ATTRIBUTED = "ATTRIBUTED"
STATUS_NEEDS_REVIEW = "NEEDS_REVIEW"
STATUS_PLANNING = "PLANNING"
STATUS_AWAITING_APPROVAL = "AWAITING_APPROVAL"
STATUS_EXECUTING = "EXECUTING"
STATUS_VERIFYING = "VERIFYING"
STATUS_RESOLVED = "RESOLVED"
STATUS_ESCALATED = "ESCALATED"

TERMINAL_STATUSES = (STATUS_RESOLVED, STATUS_ESCALATED)

# Legal transitions (Section 9). Anything else is refused by
# construction — the state machine cannot make an invalid move.
TRANSITIONS: dict[str, tuple[str, ...]] = {
    STATUS_DETECTED: (STATUS_ATTRIBUTING,),
    STATUS_ATTRIBUTING: (STATUS_ATTRIBUTED, STATUS_NEEDS_REVIEW),
    STATUS_ATTRIBUTED: (STATUS_PLANNING, STATUS_NEEDS_REVIEW),
    STATUS_NEEDS_REVIEW: (STATUS_ATTRIBUTING,),
    STATUS_PLANNING: (
        STATUS_AWAITING_APPROVAL,
        STATUS_EXECUTING,
        STATUS_ESCALATED,
        STATUS_NEEDS_REVIEW,
    ),
    STATUS_AWAITING_APPROVAL: (
        STATUS_EXECUTING,
        STATUS_NEEDS_REVIEW,
        STATUS_ESCALATED,
    ),
    STATUS_EXECUTING: (STATUS_VERIFYING, STATUS_ESCALATED),
    STATUS_VERIFYING: (
        STATUS_RESOLVED,
        STATUS_PLANNING,
        STATUS_ESCALATED,
    ),
    STATUS_RESOLVED: (STATUS_ATTRIBUTING,),  # reopen
    STATUS_ESCALATED: (STATUS_PLANNING,),  # human resumes
}


def transition(current: str, new: str) -> str:
    """Move the lifecycle, or raise ValueError on an illegal move."""
    allowed = TRANSITIONS.get(current, ())
    if new not in allowed:
        raise ValueError(
            f"invalid transition {current} -> {new}; allowed from "
            f"{current}: {', '.join(allowed) or 'none'}"
        )
    return new


# -------------------------------------------------------- history types

EVENT_INCIDENT_DETECTED = "incident_detected"
EVENT_INDICATOR_COMPUTED = "indicator_computed"
EVENT_CAUSE_ATTRIBUTED = "cause_attributed"
EVENT_CAUSE_DECLINED = "cause_declined"
EVENT_SEVERITY_CHANGED = "severity_changed"
EVENT_PLAN_PROPOSED = "plan_proposed"
EVENT_APPROVAL_REQUESTED = "approval_requested"
EVENT_ACTION_EXECUTED = "action_executed"
EVENT_ACTION_REPLAYED = "action_replayed"
EVENT_ACTION_REFUSED = "action_refused"
EVENT_RECOVERY_VERIFIED = "recovery_verified"
EVENT_INCIDENT_RESOLVED = "incident_resolved"
EVENT_INCIDENT_ESCALATED = "incident_escalated"

EVENT_TYPES = (
    EVENT_INCIDENT_DETECTED,
    EVENT_INDICATOR_COMPUTED,
    EVENT_CAUSE_ATTRIBUTED,
    EVENT_CAUSE_DECLINED,
    EVENT_SEVERITY_CHANGED,
    EVENT_PLAN_PROPOSED,
    EVENT_APPROVAL_REQUESTED,
    EVENT_ACTION_EXECUTED,
    EVENT_ACTION_REPLAYED,
    EVENT_ACTION_REFUSED,
    EVENT_RECOVERY_VERIFIED,
    EVENT_INCIDENT_RESOLVED,
    EVENT_INCIDENT_ESCALATED,
)


# -------------------------------------------------------------- record


@dataclass
class Incident:
    """One incident: lifecycle status (processing state) kept
    separate from decision_state (what a human decided)."""

    id: str
    scenario_id: str
    summary: str = ""
    severity: str = ""
    severity_reason: str = ""
    status: str = STATUS_DETECTED
    # Decision state: attribution (pending/confirmed/declined),
    # plan (pending/approved/rejected), verification
    # (pending/recovered/failed), closure (pending/granted).
    decision_state: dict = field(default_factory=dict)
    attribution: dict = field(default_factory=dict)
    blast: dict = field(default_factory=dict)
    plan: dict = field(default_factory=dict)
    error_budget_consumed: int = 0
    error_budget_remaining: int = 0
    failed_verifications: int = 0
    previous_incident_id: str | None = None
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "scenario_id": self.scenario_id,
            "summary": self.summary,
            "severity": self.severity,
            "severity_reason": self.severity_reason,
            "status": self.status,
            "decision_state": dict(self.decision_state),
            "attribution": dict(self.attribution),
            "blast_radius": dict(self.blast),
            "plan": dict(self.plan),
            "error_budget": {
                "consumed": self.error_budget_consumed,
                "remaining": self.error_budget_remaining,
            },
            "failed_verifications": self.failed_verifications,
            "previous_incident_id": self.previous_incident_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


# ------------------------------------------------------------- verify


def verify_recovery(
    honest_error_rate: float | None, allowed_error_rate: float
) -> tuple[bool, str]:
    """Has the indicator returned to its target? Recovery is the
    OBSERVED indicator, never the success of an action."""
    if honest_error_rate is None:
        return False, "no countable requests in the post-action window — cannot verify recovery"
    if honest_error_rate <= allowed_error_rate:
        return (
            True,
            f"indicator recovered: honest error rate "
            f"{honest_error_rate:.4%} is within the objective "
            f"(allowed {allowed_error_rate:.4%})",
        )
    return (
        False,
        f"indicator has NOT recovered: honest error rate "
        f"{honest_error_rate:.4%} still exceeds the allowed "
        f"{allowed_error_rate:.4%}",
    )


def closure_allowed(
    status: str, verification_recorded: bool
) -> tuple[bool, str]:
    """Closure needs VERIFYING + a recorded verification + a human.
    Anything else is refused, and the refusal is recorded."""
    if status != STATUS_VERIFYING:
        return (
            False,
            f"cannot close an incident in {status}: closure is only "
            f"possible from VERIFYING, after the indicator recovered",
        )
    if not verification_recorded:
        return (
            False,
            "cannot close: no recovery verification is recorded — "
            "a successful action is not a recovery; the indicator "
            "must be observed back within its objective first",
        )
    return True, "closure allowed: verification recorded, human closing"
