"""R6 tests — lifecycle, verification, closure (Section 9).

The state machine cannot make an invalid move by construction;
closure needs VERIFYING + a recorded verification + a human.
"""

from __future__ import annotations

import pytest

from app.core.incident import (
    EVENT_TYPES,
    STATUS_ATTRIBUTED,
    STATUS_ATTRIBUTING,
    STATUS_AWAITING_APPROVAL,
    STATUS_DETECTED,
    STATUS_ESCALATED,
    STATUS_EXECUTING,
    STATUS_NEEDS_REVIEW,
    STATUS_PLANNING,
    STATUS_RESOLVED,
    STATUS_VERIFYING,
    closure_allowed,
    transition,
    verify_recovery,
)


def test_all_thirteen_history_event_types_exist():
    assert len(EVENT_TYPES) == 13
    assert set(EVENT_TYPES) == {
        "incident_detected", "indicator_computed", "cause_attributed",
        "cause_declined", "severity_changed", "plan_proposed",
        "approval_requested", "action_executed", "action_replayed",
        "action_refused", "recovery_verified", "incident_resolved",
        "incident_escalated",
    }


def test_forward_path_is_legal():
    path = [
        (STATUS_DETECTED, STATUS_ATTRIBUTING),
        (STATUS_ATTRIBUTING, STATUS_ATTRIBUTED),
        (STATUS_ATTRIBUTED, STATUS_PLANNING),
        (STATUS_PLANNING, STATUS_AWAITING_APPROVAL),
        (STATUS_AWAITING_APPROVAL, STATUS_EXECUTING),
        (STATUS_EXECUTING, STATUS_VERIFYING),
        (STATUS_VERIFYING, STATUS_RESOLVED),
    ]
    for current, new in path:
        assert transition(current, new) == new


def test_illegal_transitions_raise():
    illegal = [
        (STATUS_DETECTED, STATUS_RESOLVED),
        (STATUS_DETECTED, STATUS_VERIFYING),
        (STATUS_PLANNING, STATUS_RESOLVED),
        (STATUS_AWAITING_APPROVAL, STATUS_RESOLVED),
        (STATUS_EXECUTING, STATUS_RESOLVED),
        (STATUS_ATTRIBUTING, STATUS_PLANNING),
        (STATUS_RESOLVED, STATUS_VERIFYING),
        (STATUS_ESCALATED, STATUS_RESOLVED),
    ]
    for current, new in illegal:
        with pytest.raises(ValueError, match="invalid transition"):
            transition(current, new)


def test_return_paths_exist():
    # Failed verification → PLANNING; second failure escalates
    # (the count is enforced by the API; the machine allows both).
    assert transition(STATUS_VERIFYING, STATUS_PLANNING) == STATUS_PLANNING
    assert transition(STATUS_VERIFYING, STATUS_ESCALATED) == STATUS_ESCALATED
    # Rejection → review; escalation → human resumes.
    assert transition(STATUS_AWAITING_APPROVAL, STATUS_NEEDS_REVIEW) == STATUS_NEEDS_REVIEW
    assert transition(STATUS_ESCALATED, STATUS_PLANNING) == STATUS_PLANNING
    # Reopen a resolved incident, preserving the closure.
    assert transition(STATUS_RESOLVED, STATUS_ATTRIBUTING) == STATUS_ATTRIBUTING
    # A declined attribution moves back to review.
    assert transition(STATUS_ATTRIBUTED, STATUS_NEEDS_REVIEW) == STATUS_NEEDS_REVIEW
    assert transition(STATUS_PLANNING, STATUS_NEEDS_REVIEW) == STATUS_NEEDS_REVIEW


def test_verify_recovery_uses_the_observed_indicator():
    recovered, reason = verify_recovery(0.0004, 0.001)
    assert recovered is True
    assert "within the objective" in reason
    recovered, reason = verify_recovery(0.142, 0.001)
    assert recovered is False
    assert "NOT recovered" in reason
    # Exactly at the objective counts as recovered.
    assert verify_recovery(0.001, 0.001)[0] is True
    # No countable requests: cannot verify, never assume.
    assert verify_recovery(None, 0.001)[0] is False


def test_closure_refused_without_verification():
    allowed, reason = closure_allowed(STATUS_VERIFYING, False)
    assert allowed is False
    assert "no recovery verification" in reason
    allowed, reason = closure_allowed(STATUS_PLANNING, True)
    assert allowed is False
    assert "VERIFYING" in reason
    allowed, reason = closure_allowed(STATUS_VERIFYING, True)
    assert allowed is True


def test_store_persists_incident_and_history(store):
    incident = {
        "id": "INC-A-001",
        "scenario_id": "A",
        "summary": "test",
        "severity": "SEV-2",
        "severity_reason": "r",
        "status": "DETECTED",
        "decision_state": {"attribution": "pending"},
        "attribution": {},
        "blast": {},
        "plan": {},
        "error_budget_consumed": 4260,
        "error_budget_remaining": 254940,
        "failed_verifications": 0,
        "previous_incident_id": None,
    }
    created = store.create_incident(incident)
    assert created["id"] == "INC-A-001"
    assert created["decision_state"] == {"attribution": "pending"}
    store.record_event("INC-A-001", "incident_detected", "auto-agent", "n")
    store.record_event("INC-A-001", "cause_attributed", "auto-agent", "n2")
    events = store.list_history("INC-A-001")
    assert [e["event_type"] for e in events] == [
        "incident_detected", "cause_attributed",
    ]
    # Timestamps are stored (UTC); the store never drops history.
    assert all(e["timestamp"] for e in events)
    updated = store.update_incident("INC-A-001", status="ATTRIBUTING")
    assert updated["status"] == "ATTRIBUTING"
    assert store.list_incidents(status="ATTRIBUTING")[0]["id"] == "INC-A-001"
    # A plan id resolves the events that name it in their data.
    store.record_event(
        "INC-A-001", "plan_proposed", "auto-agent", "plan",
        {"plan_id": "PLAN-INC-A-001"},
    )
    by_plan = store.list_history("PLAN-INC-A-001")
    assert len(by_plan) == 1
    assert by_plan[0]["event_type"] == "plan_proposed"
    # Unknown ids stay unknown (never silently substituted).
    assert store.list_history("INC-Z-999") == []
    assert store.get_incident("INC-Z-999") is None
