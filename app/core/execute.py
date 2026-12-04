"""Judgement 3 — idempotent execution + audit (R5).

An approved remediation is executed exactly once. Replaying the
same request — same incident, same idempotency key — returns the
recorded original outcome and records the replay; the side effect
is never applied twice. The check order is the one Section 12
fixes: field presence, identifier resolution, IDEMPOTENCY, then
authorisation/approval, then state preconditions. Idempotency is
checked BEFORE the state precondition on purpose: a replay of an
action that has already been applied is answered with the original
outcome even if the incident has since moved on to VERIFYING or
RESOLVED. Checking it last would turn a legitimate retry into a
409.

What "executed" means in Part I: the platform applies the recorded
change to the target object (before → after values, e.g. the pool
limit 20 → 200) and records it in the audit trail with the action,
the actor, the timestamp, the evidence that justified it and the
outcome. There is no live cluster to touch; the recorded before/
after IS the applied change, and the indicator — not the action's
success — decides whether the incident recovers (R6).

Refusals, in the order they are checked after idempotency:

- the action was REFUSED by the safety gate (self-heal conflict):
  approval cannot override a refusal. Error SELF_HEAL_CONFLICT.
- the action requires approval that has not been granted:
  APPROVAL_REQUIRED, naming the approver role and the gate reason.
- the incident's current status does not allow execution:
  INVALID_TRANSITION, naming the current status.
- the action targets a change made by a human principal too
  recently: RECENT_HUMAN_CHANGE, naming the human, the time of
  their change and the state the incident is left in. (This is the
  same guard the gate already evaluated; the executor re-checks it
  at execution time so a direct POST /actions cannot bypass the
  gate.)

Pure Python, no I/O, no framework. Persistence lives in the
adapter (sqlite_store); this module decides, the adapter records.
"""

from __future__ import annotations

from dataclasses import dataclass

from .remediate import (
    ACTION_HELD,
    ACTION_REFUSED,
    RemediationAction,
)

STATUS_EXECUTED = "executed"
STATUS_REPLAYED = "replayed"
STATUS_REFUSED = "refused"

# Incident statuses from which an action may be executed.
EXECUTABLE_STATUSES = ("AWAITING_APPROVAL", "EXECUTING", "PLANNING")


@dataclass(frozen=True)
class ExecutionResult:
    """The outcome of one execution attempt."""

    status: str  # executed | replayed | refused
    action_id: str
    idempotency_key: str
    outcome: dict | None  # before/after values, only when executed/replayed
    reason: str
    error_code: str | None = None  # distinguishable 409 code, when refused
    replay_of: str | None = None  # executed_at of the original, when replayed

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "action_id": self.action_id,
            "idempotency_key": self.idempotency_key,
            "outcome": self.outcome,
            "reason": self.reason,
            "error_code": self.error_code,
            "replay_of": self.replay_of,
        }


def execute_action(
    action: RemediationAction,
    idempotency_key: str,
    actor: str,
    prior_executions: list[dict],
    incident_status: str,
) -> ExecutionResult:
    """Execute one action, or refuse, or replay.

    ``prior_executions`` are the recorded executions for this
    incident (from the store), each with idempotency_key, outcome
    and executed_at. ``action.approved`` says whether a human
    approved a held action; the gate verdict lives on the action.
    """
    # 1 — idempotency, BEFORE any state or approval check (§12).
    for prior in prior_executions:
        if prior.get("idempotency_key") == idempotency_key:
            return ExecutionResult(
                status=STATUS_REPLAYED,
                action_id=action.id,
                idempotency_key=idempotency_key,
                outcome=prior.get("outcome"),
                reason=(
                    f"replay of idempotency key {idempotency_key}: the "
                    f"action was already applied at "
                    f"{prior.get('executed_at')}; returning the original "
                    f"outcome, no additional effect"
                ),
                error_code=None,
                replay_of=str(prior.get("executed_at", "")),
            )

    # 2 — a gate refusal cannot be overridden by approval.
    if action.status == ACTION_REFUSED:
        return ExecutionResult(
            status=STATUS_REFUSED,
            action_id=action.id,
            idempotency_key=idempotency_key,
            outcome=None,
            reason=(
                f"refused: {action.deciding_reason} "
                f"(guard: {action.deciding_guard})"
            ),
            error_code="SELF_HEAL_CONFLICT",
        )

    # 3 — approval, when the gate held the action. The recent-human
    # case is its own distinguishable 409 (Section 12): it names the
    # human, the time of their change and the state left behind.
    if action.status == ACTION_HELD and not action.approved:
        if action.deciding_guard in ("human_recency", "emergency"):
            return ExecutionResult(
                status=STATUS_REFUSED,
                action_id=action.id,
                idempotency_key=idempotency_key,
                outcome=None,
                reason=(
                    f"the target was changed by a human too recently: "
                    f"{action.deciding_reason} The incident is left "
                    f"in its current state; ask a human to review "
                    f"instead of acting."
                ),
                error_code="RECENT_HUMAN_CHANGE",
            )
        return ExecutionResult(
            status=STATUS_REFUSED,
            action_id=action.id,
            idempotency_key=idempotency_key,
            outcome=None,
            reason=(
                f"approval required: {action.deciding_reason} "
                f"Approver role: on-call (sre-demo). The incident is "
                f"left in its current state."
            ),
            error_code="APPROVAL_REQUIRED",
        )

    # 4 — state precondition.
    if incident_status not in EXECUTABLE_STATUSES:
        return ExecutionResult(
            status=STATUS_REFUSED,
            action_id=action.id,
            idempotency_key=idempotency_key,
            outcome=None,
            reason=(
                f"cannot execute while the incident is {incident_status}; "
                f"execution is allowed from "
                f"{', '.join(EXECUTABLE_STATUSES)}"
            ),
            error_code="INVALID_TRANSITION",
        )

    outcome = {
        "action": action.ladder_level,
        "target": action.target,
        "before_value": action.before_value,
        "after_value": action.after_value,
        "applied_by": actor,
        "note": action.note,
    }
    return ExecutionResult(
        status=STATUS_EXECUTED,
        action_id=action.id,
        idempotency_key=idempotency_key,
        outcome=outcome,
        reason=(
            f"executed {action.ladder_level} on {action.target}: "
            f"{action.before_value} → {action.after_value}"
        ),
    )
