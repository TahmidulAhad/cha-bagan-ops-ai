"""Judgement 3 — remediation plan + safety gate (R4).

The platform proposes a recovery plan drawn from the ordered ladder
(retry with backoff → refresh → circuit-break → fall back → roll back
→ quarantine → escalate), least invasive first. Which rungs apply
depends on the attributed MECHANISM, not on the scenario id — the
plan builder reads the attribution and the evidence:

- pool_overflow / host_ejection: circuit-break, then roll back the
  pool limit, then escalate.
- deadline_exceeded: retry, circuit-break, roll back the timeout,
  then escalate.
- mesh_rate_limited: roll back the limiter, then escalate.
- pod_crash: refresh (restart the pod), quarantine the pod, escalate.
- genuine_upstream_error: circuit-break, then fall back where a
  fallback target exists (canary → stable), then escalate. Retry is
  offered ONLY when no retry activity is observed yet — offering more
  retries to a request stream that is already retrying (scenario D)
  is how the amplification happened. A retry-policy change is
  rolled back as a MITIGATION (it reduces amplification; it does not
  fix the upstream's own 5xx), and the plan says so.

The first step is never "restart the service that looks broken":
there is no restart rung, and no plan reboots payments-api.

Every action carries its safety classification (idempotency,
reversibility, blast radius — from config.yaml, never hard-coded)
and then passes the safety gate, a Chain of Responsibility evaluated
in the order Section 14 fixes:

    human-recency → emergency → self-heal ownership → sync window →
    idempotency → blast radius → autonomy level → approval

- human-recency: the change the action targets was made by a human
  principal within the hold window (config safety, 30 min) → HOLD.
  A commit author is a human principal unless the author is an
  automation account (local part contains "bot", e.g. ci-bot).
- emergency: the change matches the declared emergency pattern, or
  its is_emergency flag is set → HOLD. A bare "hotfix" in the
  message is NOT the pattern (Section 10).
- self-heal ownership: a self-healing GitOps controller is ACTIVE on
  the target object in the incident's own context → REFUSE and
  escalate. An out-of-band change would be reverted within ~30s, so
  executing it is futile; the fix has to go through Git, which is a
  human's job in Part I. The refusal names the controller, the app,
  the path and the revert window.
- sync window: a GitOps sync completed within the sync window →
  HOLD.
- idempotency: a non-idempotent or irreversible action → HOLD.
- blast radius: service-wide or wider → HOLD.
- autonomy level: L0/L1 (observe/suggest) → HOLD everything.
- approval: converts any earlier hold into an approval requirement.

A hold means "propose only, approval required". A refusal means
"cannot execute at all" — approval cannot override it. The gate
records every guard's verdict (the full trace), so a reviewer sees
WHICH guard fired and why; the deciding guard is the first one in
order with the strongest outcome (refuse beats hold).

Two more refusals live in the plan builder, before the gate:

- A rollback whose target value cannot serve traffic (a pool limit
  of 0, scenario H) is not a recovery at all — it is excluded, with
  the reason recorded.
- An action that already failed for this incident (a prior
  remediation attempt in the fixture, or a failed verification in
  the incident's own history) is never re-proposed. The plan becomes
  escalate-only, with the evidence bundle attached. That is the
  no-loop rule, in code.

Pure Python, no I/O, no framework.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from .attribute import Attribution, ChangeEvent
from .blast import BlastResult
from .config import PlatformConfig

# Ladder rungs, least invasive first (R4). The plan builder picks the
# rungs that fit the mechanism; it never offers the whole ladder.
LADDER_ORDER = (
    "retry",
    "refresh",
    "circuit_break",
    "fall_back",
    "roll_back",
    "quarantine",
    "escalate",
)

# Which rungs apply to each failure mechanism.
MECHANISM_LADDER: dict[str, tuple[str, ...]] = {
    "pool_overflow": ("circuit_break", "roll_back", "escalate"),
    "host_ejection": ("circuit_break", "roll_back", "escalate"),
    "deadline_exceeded": ("retry", "circuit_break", "roll_back", "escalate"),
    "mesh_rate_limited": ("roll_back", "escalate"),
    "pod_crash": ("refresh", "quarantine", "escalate"),
    "genuine_upstream_error": ("circuit_break", "fall_back", "escalate"),
}

# Blast radii the gate holds for approval (service-wide or wider).
HELD_BLAST_RADII = ("service", "platform")

GUARD_HUMAN_RECENCY = "human_recency"
GUARD_EMERGENCY = "emergency"
GUARD_SELF_HEAL = "self_heal"
GUARD_SYNC_WINDOW = "sync_window"
GUARD_IDEMPOTENCY = "idempotency"
GUARD_BLAST_RADIUS = "blast_radius"
GUARD_AUTONOMY = "autonomy"
GUARD_APPROVAL = "approval"
GUARD_ORDER = (
    GUARD_HUMAN_RECENCY,
    GUARD_EMERGENCY,
    GUARD_SELF_HEAL,
    GUARD_SYNC_WINDOW,
    GUARD_IDEMPOTENCY,
    GUARD_BLAST_RADIUS,
    GUARD_AUTONOMY,
    GUARD_APPROVAL,
)

VERDICT_PASS = "pass"
VERDICT_HOLD = "hold"
VERDICT_REFUSE = "refuse"

ACTION_AUTO = "auto"
ACTION_HELD = "held"
ACTION_REFUSED = "refused"

PLAN_AUTO = "auto"
PLAN_AWAITING_APPROVAL = "awaiting_approval"
PLAN_REFUSED = "refused"
PLAN_ESCALATE_ONLY = "escalate_only"


# ------------------------------------------------------------------ data


@dataclass(frozen=True)
class GateVerdict:
    """One guard's verdict on one action."""

    guard: str
    verdict: str  # pass | hold | refuse
    reason: str

    def to_dict(self) -> dict:
        return {"guard": self.guard, "verdict": self.verdict, "reason": self.reason}


@dataclass(frozen=True)
class RemediationAction:
    """One rung of a plan, classified and gate-checked."""

    id: str  # e.g. ACT-1
    ladder_level: str  # retry | refresh | ... | escalate
    label: str
    target: str  # the object the action touches
    description: str
    idempotency: str
    reversibility: str
    blast_radius: str
    before_value: str = ""
    after_value: str = ""
    note: str = ""
    gate: tuple[GateVerdict, ...] = ()
    status: str = ACTION_AUTO  # auto | held | refused
    deciding_guard: str | None = None
    deciding_reason: str = ""
    idempotency_key: str = ""
    approved: bool = False
    approved_by: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "ladder_level": self.ladder_level,
            "label": self.label,
            "target": self.target,
            "description": self.description,
            "idempotency": self.idempotency,
            "reversibility": self.reversibility,
            "blast_radius": self.blast_radius,
            "before_value": self.before_value,
            "after_value": self.after_value,
            "note": self.note,
            "gate": [v.to_dict() for v in self.gate],
            "status": self.status,
            "deciding_guard": self.deciding_guard,
            "deciding_reason": self.deciding_reason,
            "idempotency_key": self.idempotency_key,
            "approved": self.approved,
            "approved_by": self.approved_by,
        }


@dataclass(frozen=True)
class PriorAttempt:
    """A remediation already tried for this incident — from the
    fixture's context (scenario H) or from the incident's own
    history. A failed attempt is never retried."""

    action: str  # ladder level, e.g. "roll_back"
    target: str
    at: str
    applied_value: str = ""
    note: str = ""
    failed: bool = True
    post_error_rate: float | None = None
    post_requests: int = 0

    def to_dict(self) -> dict:
        return {
            "action": self.action,
            "target": self.target,
            "at": self.at,
            "applied_value": self.applied_value,
            "note": self.note,
            "failed": self.failed,
            "post_error_rate": self.post_error_rate,
            "post_requests": self.post_requests,
        }


@dataclass(frozen=True)
class RemediationPlan:
    """A ladder plan for one incident, with the gate's verdict on
    every action and the evidence for any escalation."""

    id: str
    incident_id: str
    scenario_id: str
    actions: tuple[RemediationAction, ...] = ()
    approval_state: str = PLAN_AUTO  # auto | awaiting_approval | refused | escalate_only
    escalate: bool = False
    escalate_reason: str = ""
    evidence_bundle: tuple[dict, ...] = ()
    created_at: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "incident_id": self.incident_id,
            "scenario_id": self.scenario_id,
            "actions": [a.to_dict() for a in self.actions],
            "approval_state": self.approval_state,
            "escalate": self.escalate,
            "escalate_reason": self.escalate_reason,
            "evidence_bundle": list(self.evidence_bundle),
            "created_at": self.created_at,
        }


# -------------------------------------------------------------- helpers


def parse_time(text: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp with offset; None on garbage."""
    if not text:
        return None
    try:
        return datetime.fromisoformat(str(text))
    except ValueError:
        return None


def is_human_principal(author: str, human_principals: tuple[str, ...] = ()) -> bool:
    """A commit author is a human principal unless the author is an
    automation account. An explicit listing in the fixture's
    human_principals confirms it; a "bot" in the author name denies
    it (ci-bot rolled the canary in scenario B — that is not a
    human)."""
    if not author:
        return False
    if author in human_principals:
        return True
    local = author.split("@")[0].lower()
    return "bot" not in local


def _minutes_between(earlier: datetime | None, later: datetime | None) -> float | None:
    if earlier is None or later is None:
        return None
    return (later - earlier).total_seconds() / 60.0


def _rollback_target_serving(field: str, previous_value: str) -> tuple[bool, str]:
    """Can the service run on the rollback target value? A pool or
    limiter rolled back to 0 has no capacity at all — that is not a
    recovery (scenario H: previous maxConnections was 0, itself a
    templating bug). Retry counts of 0 are valid (retries off)."""
    if previous_value is None or str(previous_value).strip() == "":
        return False, "rollback target value is empty — there is nothing to roll back to"
    capacity_fields = (
        "maxConnections",
        "MaxPendingRequests",
        "tokens_per_fill",
        "maxRequestsPerConnection",
    )
    if any(part in field for part in capacity_fields):
        try:
            value = int(str(previous_value))
        except ValueError:
            return True, ""
        if value <= 0:
            return (
                False,
                f"rollback target {field} = {value} cannot serve traffic "
                f"(a pool/limiter of zero has no capacity)",
            )
    return True, ""


def _canary_failure_rate(observations: list[dict]) -> float | None:
    """Error rate on the canary subset, if there is one. A rate of
    1.0 means the subset fails deterministically — retrying it is
    futile, not a recovery."""
    canary = [obs for obs in observations if obs.get("is_canary")]
    if not canary:
        return None
    failed = sum(1 for obs in canary if obs.get("outcome") != "success")
    return failed / len(canary)


def _retry_activity_observed(metrics: list[dict], revisions: list[dict]) -> bool:
    """Retries are already in flight: a retry counter above zero, or
    a retry-policy revision in the window."""
    for metric in metrics:
        if "upstream_rq_retry" in str(metric.get("name", "")):
            value = metric.get("value")
            if isinstance(value, (int, float)) and value > 0:
                return True
    return any("retries" in str(rev.get("field", "")) for rev in revisions)


def _metric_value(metrics: list[dict], name_part: str) -> float | None:
    for metric in metrics:
        if name_part in str(metric.get("name", "")):
            value = metric.get("value")
            return float(value) if isinstance(value, (int, float)) else None
    return None


# ---------------------------------------------------------------- gate


def evaluate_gate(
    action: RemediationAction,
    change_event: ChangeEvent | None,
    decision_time: datetime | None,
    context: dict,
    config: PlatformConfig,
    targets_change: bool = False,
    on_affected_path: bool = True,
) -> tuple[GateVerdict, ...]:
    """Evaluate the eight guards in order. Every guard records a
    verdict; the caller decides the action's fate from the trace.

    ``targets_change``: the action reverts the change itself
    (roll_back). Only such an action is held by human-recency.
    ``on_affected_path``: the action touches the affected object or
    its route. The emergency and self-heal guards hold/refuse only
    such actions — a breaker on an unrelated route is not the
    human's emergency mitigation and is not owned by the
    controller."""
    safety = config.safety
    remediation = config.remediation
    verdicts: list[GateVerdict] = []

    # 1 — human recency. The change the action targets was made by a
    # human principal inside the hold window. Only an action that
    # reverts the change itself (roll_back) targets it; a breaker on
    # the route does not rewrite the human's change.
    change_age = None
    author = ""
    if change_event is not None:
        author = change_event.author
        change_age = _minutes_between(
            parse_time(change_event.timestamp), decision_time
        )
    human = is_human_principal(author, tuple(context.get("human_principals") or ()))
    if (
        change_event is not None
        and targets_change
        and human
        and change_age is not None
        and change_age < safety.human_change_hold_minutes
    ):
        verdicts.append(
            GateVerdict(
                GUARD_HUMAN_RECENCY,
                VERDICT_HOLD,
                f"the change this action targets was made by human "
                f"principal {author} {change_age:.0f} minutes ago "
                f"(commit {change_event.id}, {change_event.timestamp}); "
                f"the hold window is {safety.human_change_hold_minutes} "
                f"minutes — a human must approve",
            )
        )
    else:
        detail = (
            f"change is {change_age:.0f} minutes old"
            if change_age is not None
            else "no change event to check"
        )
        if change_event is not None and not human:
            detail = f"author {author} is not a human principal"
        if not targets_change:
            detail = "this action does not revert the change itself"
        verdicts.append(
            GateVerdict(GUARD_HUMAN_RECENCY, VERDICT_PASS, detail)
        )

    # 2 — emergency pattern. The change matches the declared
    # emergency pattern, or its is_emergency flag is set.
    emergency = False
    emergency_detail = ""
    if change_event is not None:
        pattern = context.get("declared_emergency_pattern") or safety.emergency_pattern
        message = change_event.message or ""
        if pattern and re.search(pattern, message):
            emergency = True
            emergency_detail = (
                f"commit message matches the declared emergency pattern "
                f"{pattern!r}: {message!r}"
            )
        # is_emergency lives on the revision, not on the ChangeEvent;
        # the caller passes it through the context's revision flag.
        if context.get("change_is_emergency"):
            emergency = True
            emergency_detail = (
                emergency_detail
                or f"the change is flagged is_emergency "
                f"(commit {change_event.id})"
            )
    if emergency and on_affected_path:
        verdicts.append(
            GateVerdict(
                GUARD_EMERGENCY,
                VERDICT_HOLD,
                f"{emergency_detail} — an emergency change is never "
                f"auto-reverted, and no automatic action on the "
                f"affected path runs while the human's deliberate "
                f"mitigation stands; a human must approve",
            )
        )
    else:
        verdicts.append(
            GateVerdict(
                GUARD_EMERGENCY,
                VERDICT_PASS,
                "the change does not match the declared emergency "
                "pattern, or this action is not on the affected path",
            )
        )

    # 3 — self-heal ownership. A self-healing GitOps controller is
    # active on the target object in this incident's own context.
    controllers = context.get("controllers") or []
    owner = None
    for controller in controllers:
        if not controller.get("self_heal"):
            continue
        path = str(controller.get("path", ""))
        target_path = str(context.get("target_repository", ""))
        target_repo = str(context.get("target_repository", ""))
        if path and (target_repo == path or target_repo.startswith(path + "/")):
            owner = controller
            break
        # The revision path also lives under the controller's path.
        target_file = str(context.get("target_path", ""))
        if path and target_file.startswith(path + "/"):
            owner = controller
            break
    if owner is not None and on_affected_path:
        registry = next(
            (
                c
                for c in safety.self_heal_controllers
                if c.name == owner.get("name")
            ),
            None,
        )
        known = (
            f" (in the platform registry as {registry.name} / {registry.path})"
            if registry is not None
            else " (not in the platform registry — the live controller is authoritative)"
        )
        verdicts.append(
            GateVerdict(
                GUARD_SELF_HEAL,
                VERDICT_REFUSE,
                f"self-healing GitOps controller {owner.get('name')} "
                f"(app {owner.get('app')}, path {owner.get('path')}) owns "
                f"the target object and reverts out-of-band changes "
                f"within {owner.get('revert_within_seconds')}s{known} — "
                f"an out-of-band fix would be reverted; the fix must go "
                f"through Git, which is a human's job",
            )
        )
    else:
        verdicts.append(
            GateVerdict(
                GUARD_SELF_HEAL,
                VERDICT_PASS,
                "no self-healing controller is active on the target object",
            )
        )

    # 4 — sync window. A GitOps sync completed within the window.
    # Only an action that rewrites the object waits the sync out.
    sync_age = None
    synced_at = context.get("target_synced_at")
    if synced_at:
        sync_age = _minutes_between(parse_time(synced_at), decision_time)
    if (
        targets_change
        and sync_age is not None
        and sync_age < remediation.sync_window_minutes
    ):
        verdicts.append(
            GateVerdict(
                GUARD_SYNC_WINDOW,
                VERDICT_HOLD,
                f"a GitOps sync completed {sync_age:.0f} minutes ago "
                f"(inside the {remediation.sync_window_minutes}-minute "
                f"sync window) — wait it out before acting",
            )
        )
    else:
        verdicts.append(
            GateVerdict(
                GUARD_SYNC_WINDOW,
                VERDICT_PASS,
                "no GitOps sync inside the sync window",
            )
        )

    # 5 — idempotency. A non-idempotent or irreversible action is
    # never auto-executed.
    if action.idempotency != "idempotent" or action.reversibility != "reversible":
        verdicts.append(
            GateVerdict(
                GUARD_IDEMPOTENCY,
                VERDICT_HOLD,
                f"action is {action.idempotency} / "
                f"{action.reversibility} — only idempotent, reversible "
                f"actions may auto-execute",
            )
        )
    else:
        verdicts.append(
            GateVerdict(
                GUARD_IDEMPOTENCY,
                VERDICT_PASS,
                "action is idempotent and reversible",
            )
        )

    # 6 — blast radius. Service-wide or wider needs a human.
    if action.blast_radius in HELD_BLAST_RADII:
        verdicts.append(
            GateVerdict(
                GUARD_BLAST_RADIUS,
                VERDICT_HOLD,
                f"blast radius is {action.blast_radius} — service-wide "
                f"actions need human approval",
            )
        )
    else:
        verdicts.append(
            GateVerdict(
                GUARD_BLAST_RADIUS,
                VERDICT_PASS,
                f"blast radius is {action.blast_radius} (bounded)",
            )
        )

    # 7 — autonomy level. L0/L1 only observe or suggest.
    if remediation.autonomy_level in ("L0", "L1"):
        verdicts.append(
            GateVerdict(
                GUARD_AUTONOMY,
                VERDICT_HOLD,
                f"autonomy level is {remediation.autonomy_level} "
                f"(observe/suggest only) — nothing auto-executes",
            )
        )
    else:
        verdicts.append(
            GateVerdict(
                GUARD_AUTONOMY,
                VERDICT_PASS,
                f"autonomy level is {remediation.autonomy_level} — "
                f"gate-cleared actions may auto-execute",
            )
        )

    # 8 — approval. Converts any earlier hold into the approval
    # requirement, naming the guards that held.
    held_by = [v.guard for v in verdicts if v.verdict == VERDICT_HOLD]
    refused_by = [v.guard for v in verdicts if v.verdict == VERDICT_REFUSE]
    if refused_by:
        verdicts.append(
            GateVerdict(
                GUARD_APPROVAL,
                VERDICT_REFUSE,
                f"refused by {', '.join(refused_by)} — approval cannot "
                f"override a refusal",
            )
        )
    elif held_by:
        verdicts.append(
            GateVerdict(
                GUARD_APPROVAL,
                VERDICT_HOLD,
                f"approval required — held by {', '.join(held_by)}; "
                f"approver role: on-call (sre-demo)",
            )
        )
    else:
        verdicts.append(
            GateVerdict(
                GUARD_APPROVAL,
                VERDICT_PASS,
                "no guard held the action — no approval required",
            )
        )
    return tuple(verdicts)


def gate_outcome(verdicts: tuple[GateVerdict, ...]) -> tuple[str, str, str]:
    """(action status, deciding guard, deciding reason). Refuse
    beats hold; within one outcome the first guard in order decides."""
    for verdict in verdicts:
        if verdict.verdict == VERDICT_REFUSE:
            return ACTION_REFUSED, verdict.guard, verdict.reason
    for verdict in verdicts:
        if verdict.verdict == VERDICT_HOLD:
            return ACTION_HELD, verdict.guard, verdict.reason
    return ACTION_AUTO, "", ""


# ---------------------------------------------------------- plan builder


def _decision_time(fixture: dict) -> datetime | None:
    context = fixture.get("context") or {}
    when = context.get("decision_time") or fixture.get("window_end")
    return parse_time(when)


def _target_context(fixture: dict, attribution: Attribution) -> dict:
    """The gate's view of the target: repository, path, sync time,
    controllers, emergency flag — all from the fixture's own data."""
    context = dict(fixture.get("context") or {})
    event = attribution.change_event
    if event is not None:
        revisions = fixture.get("config_revisions") or []
        rev = next(
            (r for r in revisions if str(r.get("commit_sha", "")) == event.id),
            None,
        )
        if rev is not None:
            context["target_repository"] = str(rev.get("repository", ""))
            context["target_path"] = str(rev.get("path", ""))
            context["target_synced_at"] = str(rev.get("synced_at", "") or "")
            context["change_is_emergency"] = bool(rev.get("is_emergency", False))
    return context


def _idempotency_key(level: str, target: str, after_value: str) -> str:
    return f"{level}:{target}:{after_value}"


def build_plan(
    plan_id: str,
    incident_id: str,
    attribution: Attribution,
    blast: BlastResult,
    fixture: dict,
    config: PlatformConfig,
    prior_attempts: tuple[PriorAttempt, ...] = (),
) -> RemediationPlan:
    """Build the ladder plan for one attributed incident.

    ``prior_attempts`` are remediations that already failed for this
    incident — they are never re-proposed (the no-loop rule)."""
    mechanism = attribution.mechanism or ""
    event = attribution.change_event
    metrics = list(fixture.get("metric_series") or [])
    revisions = list(fixture.get("config_revisions") or [])
    decision_time = _decision_time(fixture)
    context = _target_context(fixture, attribution)
    ladder = config.remediation.ladder
    by_level = {item.level: item for item in ladder}

    def classification(level: str) -> LadderLevel:
        found = by_level.get(level)
        if found is None:
            # A ladder level missing from config is treated as the
            # safest classification, never as auto-executable.
            from .config import LadderLevel as _Level

            return _Level(
                level=level,
                label=level,
                idempotency="non-idempotent",
                reversibility="irreversible",
                blast_radius="service",
            )
        return found

    rungs = MECHANISM_LADDER.get(mechanism, ("escalate",))
    failed_keys = {
        (attempt.action, attempt.target)
        for attempt in prior_attempts
        if attempt.failed
    }
    evidence_bundle: list[dict] = []
    escalate_reason = ""
    actions: list[RemediationAction] = []
    number = 0

    def add(level: str, target: str, description: str, before: str = "",
            after: str = "", note: str = "") -> RemediationAction | None:
        nonlocal number
        if (level, target) in failed_keys:
            evidence_bundle.append(
                {
                    "type": "prior_attempt_failed",
                    "action": level,
                    "target": target,
                    "note": (
                        f"{level} on {target} was already attempted and "
                        f"the indicator did not recover — it is not "
                        f"proposed again"
                    ),
                }
            )
            return None
        number += 1
        cls = classification(level)
        key = _idempotency_key(level, target, after)
        action = RemediationAction(
            id=f"ACT-{number}",
            ladder_level=level,
            label=cls.label,
            target=target,
            description=description,
            idempotency=cls.idempotency,
            reversibility=cls.reversibility,
            blast_radius=cls.blast_radius,
            before_value=before,
            after_value=after,
            note=note,
            idempotency_key=key,
        )
        # The gate is target-aware: human-recency and the sync window
        # apply only to an action that reverts the change itself;
        # emergency and self-heal apply to any action on the
        # affected object or its route. The escalate rung is a human
        # step, not a platform action — it is never gate-checked;
        # it is held because a human owns it.
        object_name = attribution.object_name or ""
        targets_change = level == "roll_back"
        on_path = bool(object_name) and object_name in target
        if level == "escalate":
            verdicts = (
                GateVerdict(
                    GUARD_APPROVAL,
                    VERDICT_HOLD,
                    "escalate is a human step — the platform hands "
                    "the incident to a human here",
                ),
            )
            status, guard, reason = ACTION_HELD, GUARD_APPROVAL, verdicts[0].reason
        else:
            verdicts = evaluate_gate(
                action, event, decision_time, context, config,
                targets_change=targets_change, on_affected_path=on_path,
            )
            status, guard, reason = gate_outcome(verdicts)
        action = RemediationAction(
            **{**action.__dict__, "gate": verdicts, "status": status,
               "deciding_guard": guard or None, "deciding_reason": reason}
        )
        actions.append(action)
        return action

    object_ref = (
        f"{attribution.object_kind}/{attribution.object_name}"
        if attribution.object_kind and attribution.object_name
        else "unknown object"
    )

    if mechanism in ("pool_overflow", "host_ejection") and event is not None:
        # The fix is restoring the pool limit. First, stop the
        # connection churn with the breaker; then roll back.
        add(
            "circuit_break",
            f"payments-api -> {attribution.object_name}",
            "Open the client-side breaker on the payments-api → "
            f"{attribution.object_name} route so new requests fail "
            "fast instead of queueing on a collapsed pool.",
        )
        serving, why = _rollback_target_serving(event.field, event.old_value or "")
        if serving:
            add(
                "roll_back",
                object_ref,
                f"Restore {event.field} on {object_ref} from "
                f"{event.new_value} back to {event.old_value} "
                f"(commit {event.id}).",
                before=str(event.new_value),
                after=str(event.old_value),
            )
        else:
            evidence_bundle.append(
                {
                    "type": "rollback_target_invalid",
                    "target": object_ref,
                    "field": event.field,
                    "previous_value": str(event.old_value),
                    "note": why,
                }
            )
            escalate_reason = (
                f"no valid rollback exists: {why}. "
                f"The prior revision is itself broken."
            )
    elif mechanism == "deadline_exceeded" and event is not None:
        observations = fixture.get("observations") or []
        canary_rate = _canary_failure_rate(observations)
        deterministic = (
            canary_rate == 1.0 or blast.user_visible_error_rate == 1.0
        )
        if not _retry_activity_observed(metrics, revisions) and not deterministic:
            add(
                "retry",
                f"payments-api -> {attribution.object_name}",
                "Retry once with backoff — a deadline breach on a "
                "single attempt may be transient.",
            )
        elif deterministic:
            evidence_bundle.append(
                {
                    "type": "action_not_offered",
                    "action": "retry",
                    "note": (
                        "retry not offered: the failing path errors "
                        "on 100% of requests — the failure is "
                        "deterministic, not transient; retry would "
                        "only add load"
                    ),
                }
            )
        add(
            "circuit_break",
            f"payments-api -> {attribution.object_name}",
            "Open the breaker so timed-out calls fail fast instead "
            "of holding connections to the deadline.",
        )
        serving, why = _rollback_target_serving(event.field, event.old_value or "")
        if serving:
            add(
                "roll_back",
                object_ref,
                f"Restore {event.field} on {object_ref} from "
                f"{event.new_value} back to {event.old_value}.",
                before=str(event.new_value),
                after=str(event.old_value),
            )
        else:
            evidence_bundle.append(
                {
                    "type": "rollback_target_invalid",
                    "target": object_ref,
                    "field": event.field,
                    "previous_value": str(event.old_value),
                    "note": why,
                }
            )
            escalate_reason = f"no valid rollback exists: {why}."
    elif mechanism == "mesh_rate_limited" and event is not None:
        serving, why = _rollback_target_serving(event.field, event.old_value or "")
        if serving:
            add(
                "roll_back",
                object_ref,
                f"Restore {event.field} on {object_ref} from "
                f"{event.new_value} back to {event.old_value} — the "
                f"limiter is shedding legitimate traffic.",
                before=str(event.new_value),
                after=str(event.old_value),
            )
        else:
            evidence_bundle.append(
                {
                    "type": "rollback_target_invalid",
                    "target": object_ref,
                    "field": event.field,
                    "previous_value": str(event.old_value),
                    "note": why,
                }
            )
            escalate_reason = f"no valid rollback exists: {why}."
    elif mechanism == "pod_crash" and event is not None:
        pod = attribution.object_name or ""
        add(
            "refresh",
            f"Pod/{pod}",
            f"Restart pod {pod} (CrashLoopBackOff) — the replica "
            "itself is the failure, not an upstream.",
            before="CrashLoopBackOff",
            after="Running",
        )
        add(
            "quarantine",
            f"Pod/{pod}",
            f"Cordon pod {pod} out of the endpoints so no new "
            "traffic reaches the crashed replica.",
            before="in endpoints",
            after="cordoned",
        )
    elif mechanism == "genuine_upstream_error" and event is not None:
        observations = fixture.get("observations") or []
        canary_rate = _canary_failure_rate(observations)
        deterministic = (
            canary_rate == 1.0 or blast.user_visible_error_rate == 1.0
        )
        if not _retry_activity_observed(metrics, revisions) and not deterministic:
            add(
                "retry",
                f"payments-api -> {attribution.object_name}",
                "Retry once with backoff — the upstream answered 5xx "
                "and no retry is in flight yet.",
            )
        elif deterministic:
            evidence_bundle.append(
                {
                    "type": "action_not_offered",
                    "action": "retry",
                    "note": (
                        "retry not offered: the failing path errors "
                        "on 100% of requests — the failure is "
                        "deterministic, not transient; retry would "
                        "only add load"
                    ),
                }
            )
        add(
            "circuit_break",
            f"payments-api -> {attribution.object_name}",
            "Open the breaker on the failing upstream so retries "
            "and new calls stop hammering it.",
        )
        # A canary subset failing 100% has a fallback: the stable
        # subset. A retry-policy change is rolled back as a
        # mitigation, never presented as the fix.
        if "retries" in str(event.field):
            serving, why = _rollback_target_serving(
                event.field, event.old_value or ""
            )
            if serving:
                add(
                    "roll_back",
                    object_ref,
                    f"Restore {event.field} on {object_ref} from "
                    f"{event.new_value} back to {event.old_value}.",
                    before=str(event.new_value),
                    after=str(event.old_value),
                    note=(
                        "MITIGATION, not the fix: rolling the retry "
                        "policy back reduces the amplification; the "
                        "upstream's own 5xx still needs its owner."
                    ),
                )
        elif attribution.object_name and "canary" in str(attribution.object_name):
            stable = attribution.object_name.replace("-canary", "")
            add(
                "fall_back",
                f"{object_ref} (subset canary -> stable)",
                "Shift traffic off the failing canary subset onto "
                f"the stable subset of {stable}.",
                before="canary (13.6% of traffic, 100% failing)",
                after="stable subset",
            )

    # Escalate is always the last rung: a human owns the outcome
    # when the ladder runs out or the gate refuses.
    add(
        "escalate",
        object_ref,
        f"Hand the incident to a human (owner: "
        f"{_owner_of(fixture, attribution.object_name)}). The "
        f"platform stops automatic handling here.",
    )

    # The escalate rung is a human step (blast radius "platform",
    # always held) — it is not counted with the actions the platform
    # itself can take.
    real_actions = [a for a in actions if a.ladder_level != "escalate"]
    refused = [a for a in real_actions if a.status == ACTION_REFUSED]
    held = [a for a in real_actions if a.status == ACTION_HELD]
    executable = [a for a in real_actions if a.status == ACTION_AUTO]

    # The fix for the mechanism — the one action that restores the
    # service. When a prior attempt already failed AND the fix is no
    # longer available (it was the failed action, or its target value
    # cannot serve traffic), there is nothing left to try
    # automatically: escalate instead of looping (scenario H).
    FIX_ACTION = {
        "pool_overflow": "roll_back",
        "host_ejection": "roll_back",
        "deadline_exceeded": "roll_back",
        "mesh_rate_limited": "roll_back",
        "pod_crash": "refresh",
    }
    fix_level = FIX_ACTION.get(mechanism)
    fix_available = fix_level is None or any(
        a.ladder_level == fix_level for a in actions
    )
    prior_failed = [a for a in prior_attempts if a.failed]

    def _bundle_prior_attempts() -> None:
        for attempt in prior_failed:
            evidence_bundle.append(
                {
                    "type": "prior_attempt_failed",
                    "action": attempt.action,
                    "target": attempt.target,
                    "at": attempt.at,
                    "applied_value": attempt.applied_value,
                    "post_error_rate": attempt.post_error_rate,
                    "post_requests": attempt.post_requests,
                    "note": attempt.note,
                }
            )

    if refused:
        first = refused[0]
        escalate_reason = (
            f"refused by the safety gate ({first.deciding_guard}): "
            f"{first.deciding_reason}"
        )
        _bundle_prior_attempts()
        approval_state = PLAN_REFUSED
        escalate = True
    elif prior_failed and fix_level is not None and not fix_available:
        post_rate = prior_failed[0].post_error_rate
        post_rate_text = (
            f"{post_rate:.1%}" if post_rate is not None else "unknown"
        )
        escalate_reason = (
            f"a remediation ({prior_failed[0].action} on "
            f"{prior_failed[0].target} at {prior_failed[0].at}) "
            f"already failed and the indicator did not recover "
            f"(post-attempt error rate {post_rate_text}); the fix "
            f"({fix_level}) is no longer available"
            + (
                f": {escalate_reason}"
                if escalate_reason
                else ". No automatic action is safe; a human owns the outcome."
            )
        )
        _bundle_prior_attempts()
        approval_state = PLAN_ESCALATE_ONLY
        escalate = True
    elif escalate_reason and not executable and not held:
        # No valid fix exists (scenario H): escalate with the bundle.
        _bundle_prior_attempts()
        approval_state = PLAN_ESCALATE_ONLY
        escalate = True
    elif not real_actions:
        _bundle_prior_attempts()
        approval_state = PLAN_ESCALATE_ONLY
        escalate = True
        escalate_reason = escalate_reason or (
            "no remediation action applies to this failure — "
            "a human owns the outcome"
        )
    elif held:
        approval_state = PLAN_AWAITING_APPROVAL
        escalate = False
    else:
        approval_state = PLAN_AUTO
        escalate = False

    # An escalate-only plan executes nothing: any action the gate
    # cleared is held here with the reason, so the plan never reads
    # as if the platform were about to act on its own.
    if approval_state == PLAN_ESCALATE_ONLY:
        from dataclasses import replace as _replace

        held_actions: list[RemediationAction] = []
        for action in actions:
            if action.ladder_level != "escalate" and action.status == ACTION_AUTO:
                held_actions.append(
                    _replace(
                        action,
                        status=ACTION_HELD,
                        deciding_reason=(
                            "not executed: the incident escalates — "
                            + escalate_reason
                        ),
                    )
                )
            else:
                held_actions.append(action)
        actions = held_actions

    return RemediationPlan(
        id=plan_id,
        incident_id=incident_id,
        scenario_id=str(fixture.get("scenario_id", "")),
        actions=tuple(actions),
        approval_state=approval_state,
        escalate=escalate,
        escalate_reason=escalate_reason,
        evidence_bundle=tuple(evidence_bundle),
        created_at=(
            decision_time.isoformat() if decision_time is not None else ""
        ),
    )


def _owner_of(fixture: dict, object_name: str | None) -> str:
    """Owning team of the attributed object, from the fixture's
    service directory."""
    services = (fixture.get("context") or {}).get("services") or []
    for service in services:
        if service.get("id") == object_name:
            return str(service.get("owner", "unknown"))
    return "unknown"


def post_attempt_indicator(
    fixture: dict,
    attempt: dict,
) -> tuple[float | None, int]:
    """Honest error rate of the observations AFTER a remediation
    attempt, from the fixture's own data (scenario H: the rollback
    at 02:02 split the window). Returns (error rate, request count).
    The caller compares the rate with the objective."""
    from .sli import compute_sli

    attempt_at = parse_time(attempt.get("at"))
    window_start = parse_time(fixture.get("window_start"))
    if attempt_at is None or window_start is None:
        return None, 0
    offset = int((attempt_at - window_start).total_seconds())
    observations = [
        obs
        for obs in fixture.get("observations") or []
        if int(obs.get("timestamp", 0)) >= offset
    ]
    if not observations:
        return None, 0
    from .config import ExclusionConfig

    result = compute_sli(
        str(fixture.get("scenario_id", "")),
        str(attempt.get("at", "")),
        str(fixture.get("window_end", "")),
        observations,
        ExclusionConfig(),
    )
    return result.honest_error_rate, result.countable
