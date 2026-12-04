"""Domain core: remediate through Git as a Saga (R11).

A revert is not a write — it is a pull request that travels a
chain, and every step of the chain can be undone:

    safety_chain → revert_pr → approval + CI → sync_confirmed
        → verify

- safety_chain runs the R4 gate (Section 16 order) on the
  roll_back action. One guard reads differently through Git
  than out-of-band: a self-heal REFUSE means "an out-of-band
  fix would be reverted; the fix must go through Git" — and
  this PR *is* the through-Git path, so the refusal is the
  reason to proceed, not a block. Any other refusal stops the
  saga. A hold opens the PR but blocks the merge until a human
  approves.
- revert_pr opens a PR object with a FIELD-LEVEL diff: only the
  one field the cause changed, back to its pre-change value.
  A plain ``git revert`` of the commit would also undo later
  commits on the same file — including an EMERGENCY commit
  (gitops-revert-conflict variant). Later changes on the same
  object with a different field are listed as PRESERVED, never
  silently dropped; a later change on the SAME field is a hard
  conflict and the saga refuses. When the field is already back
  at its pre-change value and a sync confirms it (scenario M),
  the step records "already_applied" and opens no PR.
- approval + CI needs a named human approver and five CI
  checks (one-field diff; revert value is the pre-change value;
  object exists; no emergency undone; no later same-field
  commit). A CI failure compensates: the PR is closed.
- sync_confirmed waits for the GitOps controller to sync the
  merged revision. A deny window (gitops-sync-window variant)
  is SYNC_PENDING, not a failure — the merge waits the window
  out. A slow controller that reconciles drift (flux variant)
  is predicted at PR time: an out-of-band fix is reverted by
  the controller within about one reconcile interval unless it
  is committed to Git.
- verify runs the R12 two-part check (verify2). A cause that
  is not removed compensates the whole saga in reverse.

Every completed step records its compensation when it
completes: close the PR, revoke the approval, open a
counter-PR restoring the reverted value. A step failure
compensates the completed steps in REVERSE order and the saga
escalates — it never leaves a half-applied revert behind.

The saga does not talk to Git: it works on the fixture's own
change events and on a small ``git_state`` the caller supplies
(the local stand-in for the controller: whether the sync
landed, post-revert telemetry, a forced failure for testing).
The same code runs identically in tests, in the API and in
the CLI — the stand-in is labelled wherever it is used.

Pure Python standard library only. No framework, database, HTTP
or LLM import is allowed in this package.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .attribute import ChangeEvent
from .attribute2 import Candidate
from .config import PlatformConfig
from .remediate import (
    ACTION_AUTO,
    ACTION_HELD,
    ACTION_REFUSED,
    GUARD_SELF_HEAL,
    RemediationAction,
    evaluate_gate,
    gate_outcome,
)
from .verify2 import Verification, verify_incident

# ------------------------------------------------------------ steps

STEP_SAFETY = "safety_chain"
STEP_PR = "revert_pr"
STEP_APPROVAL = "approval_ci"
STEP_SYNC = "sync_confirmed"
STEP_VERIFY = "verify"
STEP_ORDER = (STEP_SAFETY, STEP_PR, STEP_APPROVAL, STEP_SYNC, STEP_VERIFY)

STATUS_PENDING = "pending"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
STATUS_COMPENSATED = "compensated"
STATUS_SKIPPED = "skipped"

SAGA_RUNNING = "running"
SAGA_AWAITING_APPROVAL = "awaiting_approval"
SAGA_AWAITING_SYNC = "awaiting_sync"
SAGA_SYNC_PENDING = "sync_pending"
SAGA_AWAITING_VERIFICATION = "awaiting_verification"
SAGA_DONE = "done"
SAGA_FAILED = "failed"
SAGA_COMPENSATED = "compensated"


def _parse_time(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(str(text))
    except ValueError:
        return None


def _object_key(object_name: str) -> str:
    """Normalise a mesh object across sources (see verify2)."""
    text = str(object_name or "").lower()
    for prefix in ("destinationrules/", "destinationrule/", "destinationrule"):
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    if text.endswith(".yaml"):
        text = text[:-5]
    return text


def _is_emergency(event: dict, config: PlatformConfig) -> bool:
    if event.get("is_emergency"):
        return True
    pattern = config.safety.emergency_pattern or ""
    message = str(event.get("message", "") or "")
    return bool(pattern) and bool(re.search(pattern, message))


# ------------------------------------------------------------ diff

@dataclass
class RevertDiff:
    object: str
    field: str
    from_value: str  # the bad (current) value
    to_value: str  # the pre-change value
    target_sha: str
    preserves: list[dict] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "object": self.object,
            "field": self.field,
            "from_value": self.from_value,
            "to_value": self.to_value,
            "target_sha": self.target_sha,
            "changes": 1,
            "preserves": list(self.preserves),
            "conflicts": list(self.conflicts),
        }


def _later_events(
    data: dict, candidate: Candidate, config: PlatformConfig
) -> list[dict]:
    """Change events on the candidate's object after it landed,
    in time order (all four sources; reverts excluded — a revert
    is a remediation record, not a competing change)."""
    key = _object_key(candidate.object)
    at = _parse_time(candidate.at)
    out = []
    for event in data.get("change_events", []) or []:
        source = str(event.get("source", ""))
        if source == "git":
            obj = str(event.get("path", ""))
            fld = str(event.get("field", "") or "")
            ident = str(event.get("sha", ""))
        elif source == "k8s_audit":
            obj = str(event.get("resource", ""))
            fld = str(event.get("field", "") or "")
            ident = str(event.get("resource", ""))
        elif source == "feature_flag":
            obj = str(event.get("flag", ""))
            fld = str(event.get("flag", ""))
            ident = str(event.get("flag", ""))
        else:
            continue
        if _object_key(obj) != key:
            continue
        if ident == candidate.id and fld == candidate.field:
            continue
        event_at = _parse_time(str(event.get("at", "")))
        if at is not None and event_at is not None and event_at <= at:
            continue
        if str(event.get("message", "") or "").startswith("Revert"):
            continue
        out.append(
            {
                "source": source,
                "id": ident,
                "field": fld,
                "at": str(event.get("at", "")),
                "value": str(
                    event.get("current", event.get("value", "")) or ""
                ),
                "emergency": _is_emergency(event, config),
                "message": str(event.get("message", "") or ""),
            }
        )
    out.sort(key=lambda e: e["at"])
    return out


def detect_conflict(
    data: dict, candidate: Candidate, config: PlatformConfig
) -> dict:
    """What stands between the candidate and a field-level revert.

    - hard_conflict: a later change touched the SAME field — the
      value the revert would restore is no longer the current
      value; the saga refuses.
    - field_level_ok: later changes touched DIFFERENT fields —
      they are preserved by the field-level diff, including an
      emergency change (which must never be undone).
    - none: nothing later on this object.
    """
    later = _later_events(data, candidate, config)
    same_field = [e for e in later if e["field"] == candidate.field]
    preserves = [e for e in later if e["field"] != candidate.field]
    if same_field:
        return {
            "kind": "hard_conflict",
            "detail": (
                f"a later change touched the same field "
                f"{candidate.field}: "
                + ", ".join(
                    f"{e['id']} ({e['source']}, {e['at']}, now "
                    f"{e['value']})" for e in same_field
                )
                + f" — the revert target {candidate.previous} is "
                f"no longer the current value; refusing"
            ),
            "later": same_field,
            "preserves": preserves,
        }
    if preserves:
        emergency = [e for e in preserves if e["emergency"]]
        return {
            "kind": "field_level_ok",
            "detail": (
                f"{len(preserves)} later change(s) on the same "
                f"object touch different fields — the field-level "
                f"diff preserves them"
                + (
                    f", including the EMERGENCY change "
                    f"{emergency[0]['id']} ({emergency[0]['field']} "
                    f"= {emergency[0]['value']}) which must never "
                    f"be undone"
                    if emergency
                    else ""
                )
            ),
            "later": preserves,
            "preserves": preserves,
        }
    return {
        "kind": "none",
        "detail": "no later change on this object",
        "later": [],
        "preserves": [],
    }


def build_revert_diff(
    data: dict, candidate: Candidate, config: PlatformConfig
) -> RevertDiff:
    """The field-level diff: exactly one field, back to its
    pre-change value. Never a whole-commit or whole-file revert."""
    conflict = detect_conflict(data, candidate, config)
    return RevertDiff(
        object=candidate.object,
        field=candidate.field,
        from_value=candidate.current,
        to_value=candidate.previous,
        target_sha=candidate.id,
        preserves=list(conflict["preserves"]),
        conflicts=list(conflict["later"])
        if conflict["kind"] == "hard_conflict"
        else [],
    )


# ------------------------------------------------------------ CI

def ci_checks(
    diff: RevertDiff,
    data: dict,
    candidate: Candidate,
    config: PlatformConfig,
) -> list[dict]:
    """The five CI checks, run at merge time (a new commit could
    have landed since the PR opened)."""
    checks: list[dict] = []
    checks.append(
        {
            "name": "one-field diff",
            "passed": True,
            "detail": (
                f"the diff changes exactly one field "
                f"({diff.field}); a whole-commit revert is not "
                f"accepted"
            ),
        }
    )
    checks.append(
        {
            "name": "revert value is the pre-change value",
            "passed": diff.to_value == candidate.previous,
            "detail": (
                f"revert restores {diff.to_value}, the value before "
                f"{candidate.id} changed it (was "
                f"{candidate.previous})"
                if diff.to_value == candidate.previous
                else f"revert restores {diff.to_value}, but the "
                f"pre-change value was {candidate.previous}"
            ),
        }
    )
    known_objects = {
        _object_key(str(e.get("path", e.get("resource", ""))))
        for e in data.get("change_events", []) or []
        if e.get("source") in ("git", "k8s_audit")
    }
    checks.append(
        {
            "name": "object exists",
            "passed": _object_key(diff.object) in known_objects,
            "detail": (
                f"{diff.object} appears in the change events"
                if _object_key(diff.object) in known_objects
                else f"{diff.object} does not appear in any change event"
            ),
        }
    )
    conflict = detect_conflict(data, candidate, config)
    emergency_undone = any(
        e["field"] == diff.field and e["emergency"]
        for e in conflict["later"]
    )
    checks.append(
        {
            "name": "no emergency undone",
            "passed": not emergency_undone,
            "detail": (
                "the diff touches no emergency change; later "
                "emergency changes on the same object are preserved"
                if not emergency_undone
                else "the diff would undo an emergency change — refused"
            ),
        }
    )
    checks.append(
        {
            "name": "no later same-field commit",
            "passed": conflict["kind"] != "hard_conflict",
            "detail": (
                "no later change touched this field"
                if conflict["kind"] != "hard_conflict"
                else conflict["detail"]
            ),
        }
    )
    return checks


# ------------------------------------------------------------ sync window

def sync_window_active(
    context: dict, at_iso: str | None
) -> tuple[bool, dict | None]:
    """Is a GitOps deny window active at this time? A deny window
    is SYNC_PENDING, not a failure. The fixture's own
    ``active_at_end`` is authoritative when present; otherwise the
    cron schedule + duration are computed (``0 1 * * *`` + 3h =
    01:00–04:00 Asia/Dhaka)."""
    windows = context.get("sync_windows") or []
    at = _parse_time(at_iso)
    for window in windows:
        if str(window.get("kind", "")) != "deny":
            continue
        if "active_at_end" in window:
            if bool(window.get("active_at_end")):
                return True, dict(window)
            continue
        schedule = str(window.get("schedule", "") or "")
        parts = schedule.split()
        duration = str(window.get("duration", "") or "")
        if len(parts) < 2 or at is None:
            continue
        try:
            minute = int(parts[0])
            hour = int(parts[1])
            hours = int(duration.rstrip("h")) if duration.endswith("h") else 0
        except ValueError:
            continue
        start = at.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if at < start:
            start -= timedelta(days=1)
        end = start + timedelta(hours=hours)
        if start <= at < end:
            return True, dict(window)
    return False, None


# ------------------------------------------------------------ self-heal prediction

def predict_self_heal_revert(
    data: dict, candidate: Candidate
) -> dict | None:
    """An out-of-band fix + a slow controller = the fix will be
    reverted at the next reconcile unless it is committed to Git.
    Returns the prediction, with the observed reconcile when the
    fixture already shows one."""
    key = _object_key(candidate.object)
    fixes = []
    for event in data.get("change_events", []) or []:
        if event.get("source") != "k8s_audit":
            continue
        if str(event.get("verb", "")) not in ("patch", "update"):
            continue
        if _object_key(str(event.get("resource", ""))) != key:
            continue
        if str(event.get("field", "") or "") != candidate.field:
            continue
        note = str(event.get("note", "") or "")
        fixes.append(
            {
                "at": str(event.get("at", "")),
                "user": str(event.get("user", "")),
                "value": str(event.get("value", "") or ""),
                "note": note,
            }
        )
    if not fixes:
        return None
    controllers = list((data.get("context", {}) or {}).get("controllers", []) or [])
    controller = next(
        (
            c
            for c in controllers
            if c.get("interval") or c.get("self_heal")
        ),
        None,
    )
    if controller is None:
        return None
    observed = None
    for event in data.get("change_events", []) or []:
        if event.get("source") != "gitops":
            continue
        if str(event.get("event", "")) != "reconcile":
            continue
        if str(event.get("revision", "")) != candidate.id:
            continue
        observed = {
            "at": str(event.get("at", "")),
            "controller": str(event.get("controller", "")),
            "revision": str(event.get("revision", "")),
            "result": str(event.get("result", "")),
        }
    fix = fixes[0]
    interval = str(controller.get("interval", "") or "")
    prediction = (
        f"an out-of-band fix at {fix['at']} ({fix['user']}, "
        f"{candidate.field} → {fix['value']}) is not in Git; the "
        f"controller {controller.get('name', '')} reconciles drift "
        f"to the Git revision {candidate.id}"
        + (f" every {interval}" if interval else "")
        + " — the fix will be silently reverted at the next "
        "reconcile unless it is committed to Git (this PR)"
    )
    if observed:
        fix_time = _parse_time(fix["at"])
        obs_time = _parse_time(observed["at"])
        gap = (
            int((obs_time - fix_time).total_seconds() // 60)
            if fix_time and obs_time
            else None
        )
        prediction += (
            f". Observed in this fixture: the controller "
            f"{observed['controller']} {observed['result'].lower()} "
            f"at {observed['at']} — {gap} minute(s) after the fix"
            if gap is not None
            else f". Observed in this fixture: reconcile at "
            f"{observed['at']}"
        )
    return {
        "prediction": prediction,
        "out_of_band_fix": fix,
        "controller": dict(controller),
        "observed_reconcile": observed,
        "required_action": (
            "commit the fix to Git — open the revert PR; an "
            "out-of-band patch does not survive the controller"
        ),
    }


# ------------------------------------------------------------ already applied

def already_applied(data: dict, candidate: Candidate) -> tuple[bool, str, dict]:
    """Has the field already been restored (and synced)? Scenario
    M: the revert commit aa31b78 set the pool back to 200 and the
    GitOps sync at 01:51 confirmed it. Opening another PR would
    be a duplicate — the saga proceeds straight to verify."""
    key = _object_key(candidate.object)
    for event in data.get("change_events", []) or []:
        source = str(event.get("source", ""))
        if source == "git":
            obj = str(event.get("path", ""))
            fld = str(event.get("field", "") or "")
            current = str(event.get("current", "") or "")
            ident = str(event.get("sha", ""))
        elif source == "k8s_audit":
            obj = str(event.get("resource", ""))
            fld = str(event.get("field", "") or "")
            current = str(event.get("value", "") or "")
            ident = str(event.get("resource", ""))
        else:
            continue
        if _object_key(obj) != key or fld != candidate.field:
            continue
        if current != candidate.previous:
            continue
        at = _parse_time(str(event.get("at", "")))
        cand_at = _parse_time(candidate.at)
        if at is None or cand_at is None or at <= cand_at:
            continue
        if str(event.get("message", "") or "").startswith("Revert") or source == "k8s_audit":
            evidence: dict = {
                "event": dict(event),
                "sync": None,
            }
            if source == "git":
                for sync in data.get("change_events", []) or []:
                    if (
                        sync.get("source") == "gitops"
                        and sync.get("event") == "sync"
                        and str(sync.get("revision", "")) == ident
                        and str(sync.get("result", "")) == "Succeeded"
                    ):
                        evidence["sync"] = dict(sync)
                        break
                if evidence["sync"] is None:
                    continue
            detail = (
                f"the field is already back at {candidate.previous}: "
                f"{source} {ident} at {event.get('at', '')}"
                + (
                    f", confirmed by GitOps sync at "
                    f"{evidence['sync'].get('at', '')}"
                    if evidence["sync"] is not None
                    else " (out-of-band — not in Git)"
                )
            )
            return True, detail, evidence
    return False, "", {}


# ------------------------------------------------------------ records

@dataclass
class RevertPR:
    id: str
    title: str
    diff: RevertDiff
    status: str = "open"  # open | approved | merged | closed
    approved_by: str = ""
    merge_revision: str = ""
    ci_checks: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "diff": self.diff.to_dict(),
            "status": self.status,
            "approved_by": self.approved_by,
            "merge_revision": self.merge_revision,
            "ci_checks": list(self.ci_checks),
        }


@dataclass
class SagaStep:
    name: str
    status: str = STATUS_PENDING  # pending | done | failed | skipped
    detail: str = ""
    compensation: str = ""
    compensated: bool = False

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "compensation": self.compensation,
            "compensated": self.compensated,
        }


@dataclass
class SagaRun:
    id: str
    incident_id: str
    scenario_id: str
    object: str
    field: str
    status: str = SAGA_RUNNING
    steps: list[SagaStep] = field(default_factory=list)
    pr: RevertPR | None = None
    already_applied: bool = False
    already_applied_detail: str = ""
    self_heal_prediction: dict | None = None
    verification: Verification | None = None
    escalated: bool = False
    escalation_reason: str = ""
    compensations: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "incident_id": self.incident_id,
            "scenario_id": self.scenario_id,
            "object": self.object,
            "field": self.field,
            "status": self.status,
            "steps": [s.to_dict() for s in self.steps],
            "pr": self.pr.to_dict() if self.pr else None,
            "already_applied": self.already_applied,
            "already_applied_detail": self.already_applied_detail,
            "self_heal_prediction": self.self_heal_prediction,
            "verification": (
                self.verification.to_dict() if self.verification else None
            ),
            "escalated": self.escalated,
            "escalation_reason": self.escalation_reason,
            "compensations": list(self.compensations),
        }


# ------------------------------------------------------------ runner

def _revert_event(data: dict, candidate: Candidate) -> dict | None:
    """The Git revert event for this candidate's object and field
    (scenario M: aa31b78)."""
    key = _object_key(candidate.object)
    for event in data.get("change_events", []) or []:
        if event.get("source") != "git":
            continue
        if not str(event.get("message", "") or "").startswith("Revert"):
            continue
        if _object_key(str(event.get("path", ""))) != key:
            continue
        if str(event.get("field", "") or "") != candidate.field:
            continue
        return dict(event)
    return None


def _fresh_steps() -> list[SagaStep]:
    return [SagaStep(name=name) for name in STEP_ORDER]


def _step(run: SagaRun, name: str) -> SagaStep:
    return next(s for s in run.steps if s.name == name)


def _compensate(run: SagaRun, now_iso: str) -> None:
    """Compensate the completed steps in reverse order."""
    for step in reversed(run.steps):
        if step.status == STATUS_DONE and step.compensation:
            step.compensated = True
            step.status = STATUS_COMPENSATED
            run.compensations.append(
                {
                    "step": step.name,
                    "compensation": step.compensation,
                    "at": now_iso,
                }
            )


def _escalate(run: SagaRun, reason: str) -> None:
    run.escalated = True
    run.escalation_reason = reason


def _gate_context(data: dict, candidate: Candidate) -> dict:
    """The R4 gate's view of the target, from the fixture's own
    change events (same shape build_plan uses)."""
    context = dict(data.get("context", {}) or {})
    for event in data.get("change_events", []) or []:
        if event.get("source") == "git" and str(event.get("sha", "")) == candidate.id:
            context["target_repository"] = str(event.get("repo", ""))
            context["target_path"] = str(event.get("path", ""))
            context["change_is_emergency"] = bool(
                event.get("is_emergency", False)
            )
            break
    return context


def _safety_step(
    run: SagaRun,
    data: dict,
    candidate: Candidate,
    config: PlatformConfig,
    now_iso: str,
) -> bool:
    """Run the R4 gate on the roll_back action. Returns True when
    the saga may continue (a self-heal refusal is the reason to
    use Git, not a block); False when the saga stops here."""
    step = _step(run, STEP_SAFETY)
    ladder = {item.level: item for item in config.remediation.ladder}
    cls = ladder.get("roll_back")
    action = RemediationAction(
        id="ACT-SAGA-1",
        ladder_level="roll_back",
        label=cls.label if cls else "roll back",
        target=candidate.object,
        description=(
            f"revert {candidate.object} {candidate.field} "
            f"{candidate.current} → {candidate.previous} via Git PR"
        ),
        idempotency=cls.idempotency if cls else "idempotent",
        reversibility=cls.reversibility if cls else "reversible",
        blast_radius=cls.blast_radius if cls else "object",
        before_value=candidate.current,
        after_value=candidate.previous,
        idempotency_key=f"roll_back:{candidate.object}:{candidate.previous}",
    )
    change_event = ChangeEvent(
        kind="git_commit",
        id=candidate.id,
        object_kind="DestinationRule",
        object_name=candidate.object,
        field=candidate.field,
        old_value=candidate.previous,
        new_value=candidate.current,
        author=candidate.author,
        timestamp=candidate.at,
        message=candidate.message,
    )
    decision_time = _parse_time(now_iso)
    context = _gate_context(data, candidate)
    verdicts = evaluate_gate(
        action,
        change_event,
        decision_time,
        context,
        config,
        targets_change=True,
        on_affected_path=True,
    )
    status, guard, reason = gate_outcome(verdicts)
    step.detail = (
        f"gate: {status}"
        + (f" (deciding guard: {guard})" if guard else "")
        + f" — {reason}"
        if reason
        else f"gate: {status}"
    )
    if status == ACTION_REFUSED and guard == GUARD_SELF_HEAL:
        # The refusal says the fix must go through Git — and this
        # PR is the through-Git path. Proceed, with the reason
        # recorded on the step.
        step.detail += (
            " — the self-heal refusal applies to out-of-band "
            "fixes; the revert goes through Git (this PR), which "
            "is what the controller wants"
        )
        step.status = STATUS_DONE
        return True
    if status == ACTION_REFUSED:
        step.status = STATUS_FAILED
        step.detail = f"safety chain refused: {guard} — {reason}"
        return False
    step.status = STATUS_DONE
    if status == ACTION_HELD:
        step.detail += (
            " — a human must approve before the merge; the PR "
            "opens as a proposal, not an execution"
        )
    return True


def run_saga(
    data: dict,
    candidate: Candidate,
    mechanism: str | None,
    config: PlatformConfig,
    incident_id: str,
    now_iso: str | None = None,
    git_state: dict | None = None,
    approver: str | None = None,
    prior_run: SagaRun | None = None,
) -> SagaRun:
    """Run the saga as far as it can go. Completed steps are not
    re-executed, so the API can drive it step by step: start (no
    approver) → approve → advance (with the controller's sync).

    ``git_state`` is the local stand-in for the world outside Git:
    {"sync_confirmed": bool, "fail_at": step name,
    "post_revert_counters": [...], "post_revert_window": {...}}.
    """
    git_state = dict(git_state or {})
    window = data.get("window", {}) or {}
    now_iso = now_iso or str(window.get("end", ""))
    if prior_run is not None:
        run = prior_run
    else:
        run = SagaRun(
            id=f"SAGA-{incident_id}",
            incident_id=incident_id,
            scenario_id=str(data.get("scenario_id", "")),
            object=candidate.object,
            field=candidate.field,
            steps=_fresh_steps(),
        )
        run.self_heal_prediction = predict_self_heal_revert(data, candidate)

    # 1 — safety chain.
    safety = _step(run, STEP_SAFETY)
    if safety.status == STATUS_PENDING:
        if not _safety_step(run, data, candidate, config, now_iso):
            run.status = SAGA_FAILED
            _escalate(
                run,
                f"safety chain refused the revert: {safety.detail}",
            )
            return run

    # 2 — revert PR (field-level diff, or already applied).
    pr_step = _step(run, STEP_PR)
    if pr_step.status == STATUS_PENDING:
        applied, detail, _evidence = already_applied(data, candidate)
        if applied:
            run.already_applied = True
            run.already_applied_detail = detail
            pr_step.status = STATUS_DONE
            pr_step.detail = (
                f"already applied — no PR opened: {detail}"
            )
        else:
            conflict = detect_conflict(data, candidate, config)
            if conflict["kind"] == "hard_conflict":
                pr_step.status = STATUS_FAILED
                pr_step.detail = conflict["detail"]
                run.status = SAGA_FAILED
                _escalate(run, conflict["detail"])
                return run
            diff = build_revert_diff(data, candidate, config)
            run.pr = RevertPR(
                id=f"PR-{incident_id}-1",
                title=(
                    f"Revert {candidate.object} {candidate.field} "
                    f"{candidate.current} → {candidate.previous} "
                    f"({candidate.id})"
                ),
                diff=diff,
            )
            pr_step.status = STATUS_DONE
            pr_step.detail = (
                f"PR {run.pr.id} opened: one-field diff "
                f"{diff.field} {diff.from_value} → {diff.to_value}"
                + (
                    f"; preserves {len(diff.preserves)} later "
                    f"change(s)"
                    if diff.preserves
                    else ""
                )
            )
            pr_step.compensation = f"close PR {run.pr.id}"

    # 3 — approval + CI.
    approval_step = _step(run, STEP_APPROVAL)
    if approval_step.status == STATUS_PENDING:
        if run.already_applied:
            approval_step.status = STATUS_SKIPPED
            approval_step.detail = (
                "nothing to approve — the revert is already in Git "
                "and synced"
            )
        elif approver is None:
            run.status = SAGA_AWAITING_APPROVAL
            approval_step.detail = (
                "waiting for a human approver — the PR is open, "
                "nothing is merged"
            )
            return run
        else:
            assert run.pr is not None
            checks = ci_checks(run.pr.diff, data, candidate, config)
            run.pr.ci_checks = checks
            failed = [c for c in checks if not c["passed"]]
            if git_state.get("fail_at") == STEP_APPROVAL:
                failed = failed or [
                    {
                        "name": "forced failure (test)",
                        "passed": False,
                        "detail": "git_state forced a failure at approval_ci",
                    }
                ]
            if failed:
                approval_step.status = STATUS_FAILED
                approval_step.detail = (
                    "CI failed: "
                    + "; ".join(
                        f"{c['name']} — {c['detail']}" for c in failed
                    )
                )
                _compensate(run, now_iso)
                run.status = SAGA_COMPENSATED
                _escalate(
                    run,
                    f"CI failed at approval: {approval_step.detail}; "
                    f"compensated {len(run.compensations)} step(s)",
                )
                return run
            run.pr.status = "merged"
            run.pr.approved_by = approver
            run.pr.merge_revision = str(
                git_state.get("pr_merged_revision")
                or f"{run.pr.id}-merge"
            )
            approval_step.status = STATUS_DONE
            approval_step.detail = (
                f"approved by {approver}; CI passed "
                f"({len(checks)} checks); PR merged as "
                f"{run.pr.merge_revision}"
            )
            approval_step.compensation = (
                f"open a counter-PR restoring {run.pr.diff.field} "
                f"to {run.pr.diff.from_value}"
            )

    # 4 — sync confirmed.
    sync_step = _step(run, STEP_SYNC)
    if sync_step.status == STATUS_PENDING:
        context = data.get("context", {}) or {}
        window_active, deny = sync_window_active(context, now_iso)
        if window_active and deny is not None:
            run.status = SAGA_SYNC_PENDING
            sync_step.detail = (
                f"deny window active ({deny.get('schedule', '')} "
                f"+ {deny.get('duration', '')}, "
                f"{deny.get('timezone', '')}): the merge waits — "
                f"SYNC_PENDING, not a failure"
            )
            return run
        if git_state.get("fail_at") == STEP_SYNC:
            sync_step.status = STATUS_FAILED
            sync_step.detail = "sync failed (forced by git_state)"
            _compensate(run, now_iso)
            run.status = SAGA_COMPENSATED
            _escalate(
                run,
                "sync failed after the merge; compensated "
                f"{len(run.compensations)} step(s)",
            )
            return run
        confirmed = False
        confirm_detail = ""
        if run.already_applied:
            # The fixture's own sync event confirms the revert
            # revision (not just any sync).
            revert = _revert_event(data, candidate)
            revision = str(revert.get("sha", "")) if revert else ""
            for event in data.get("change_events", []) or []:
                if (
                    event.get("source") == "gitops"
                    and event.get("event") == "sync"
                    and str(event.get("result", "")) == "Succeeded"
                    and str(event.get("revision", "")) == revision
                ):
                    confirmed = True
                    confirm_detail = (
                        f"GitOps sync at {event.get('at', '')} "
                        f"confirms revert revision {revision}"
                    )
                    break
        elif run.pr is not None:
            for event in data.get("change_events", []) or []:
                if (
                    event.get("source") == "gitops"
                    and event.get("event") == "sync"
                    and str(event.get("revision", ""))
                    == run.pr.merge_revision
                ):
                    confirmed = True
                    confirm_detail = (
                        f"GitOps sync at {event.get('at', '')} "
                        f"confirms {run.pr.merge_revision}"
                    )
                    break
            if not confirmed and git_state.get("sync_confirmed"):
                confirmed = True
                confirm_detail = (
                    "controller sync confirmed (simulated: "
                    "git_state sync_confirmed)"
                )
        if not confirmed:
            run.status = SAGA_AWAITING_SYNC
            sync_step.detail = (
                "waiting for the GitOps controller to sync the "
                "merged revision — no sync event yet"
            )
            return run
        sync_step.status = STATUS_DONE
        sync_step.detail = confirm_detail
        sync_step.compensation = (
            "revert the sync (restore the previous revision via a "
            "counter-PR)"
        )

    # 5 — verify (R12, two-part).
    verify_step = _step(run, STEP_VERIFY)
    if verify_step.status == STATUS_PENDING:
        if git_state.get("fail_at") == STEP_VERIFY:
            verify_step.status = STATUS_FAILED
            verify_step.detail = "verification failed (forced by git_state)"
            _compensate(run, now_iso)
            run.status = SAGA_COMPENSATED
            _escalate(
                run,
                "verification failed after the sync; compensated "
                f"{len(run.compensations)} step(s)",
            )
            return run
        if run.already_applied:
            revert = _revert_event(data, candidate)
            revert_at = str(revert.get("at", "")) if revert else None
            post_data = data
        else:
            revert_at = now_iso
            post_counters = git_state.get("post_revert_counters")
            post_window = git_state.get("post_revert_window")
            if post_counters is None:
                run.status = SAGA_AWAITING_VERIFICATION
                verify_step.detail = (
                    "waiting for post-revert telemetry — no "
                    "post-revert window yet; the saga does not "
                    "guess the recovery"
                )
                return run
            post_data = dict(data)
            post_data["counters"] = list(post_counters)
            if post_window is not None:
                post_data["window"] = dict(post_window)
        if revert_at is None:
            run.status = SAGA_AWAITING_VERIFICATION
            verify_step.detail = "no revert time to verify against"
            return run
        verification = verify_incident(
            post_data, candidate, mechanism, revert_at, config,
            now_iso=now_iso,
        )
        run.verification = verification
        verify_step.detail = verification.detail
        if verification.status == "cause_not_removed":
            verify_step.status = STATUS_FAILED
            _compensate(run, now_iso)
            run.status = SAGA_COMPENSATED
            _escalate(
                run,
                "the cause was not removed after the sync; "
                f"compensated {len(run.compensations)} step(s)",
            )
            return run
        verify_step.status = STATUS_DONE
        if verification.status == "cause_removed_symptom_persists":
            verify_step.detail += (
                " — the revert worked; the symptom hold is R12's "
                "job, not a saga failure"
            )
        run.status = SAGA_DONE
    return run
