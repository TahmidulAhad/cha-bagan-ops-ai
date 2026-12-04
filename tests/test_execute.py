"""R5 tests — idempotent execution + audit.

The core decides; the store records. These tests exercise the core
decision (execute / replay / refuse) and the store's
insert-or-return-original behaviour.
"""

from __future__ import annotations

import pytest

from app.core import RemediationAction, execute_action
from app.core.execute import (
    STATUS_EXECUTED,
    STATUS_REPLAYED,
    STATUS_REFUSED,
)
from app.core.remediate import GateVerdict


def _action(
    level="roll_back",
    status="auto",
    approved=False,
    guard="human_recency",
    reason="",
    key="roll_back:DestinationRule/ledger-service:200",
):
    gate = (
        (GateVerdict(guard, "hold", reason or "held"),)
        if status in ("held", "refused")
        else ()
    )
    return RemediationAction(
        id="ACT-1",
        ladder_level=level,
        label=level,
        target="DestinationRule/ledger-service",
        description="",
        idempotency="idempotent",
        reversibility="reversible",
        blast_radius="object",
        before_value="20",
        after_value="200",
        gate=gate,
        status=status,
        deciding_guard=guard if status != "auto" else None,
        deciding_reason=reason,
        idempotency_key=key,
        approved=approved,
    )


def test_execute_auto_action_records_before_after():
    action = _action()
    result = execute_action(action, action.idempotency_key, "auto-agent", [], "PLANNING")
    assert result.status == STATUS_EXECUTED
    assert result.outcome["before_value"] == "20"
    assert result.outcome["after_value"] == "200"
    assert result.outcome["applied_by"] == "auto-agent"


def test_replay_returns_original_outcome_no_double_effect():
    action = _action()
    prior = [
        {
            "idempotency_key": action.idempotency_key,
            "outcome": {
                "action": "roll_back",
                "target": "DestinationRule/ledger-service",
                "before_value": "20",
                "after_value": "200",
            },
            "executed_at": "2026-12-03T02:06:00Z",
        }
    ]
    # Even from a later status (VERIFYING), a replay is answered
    # with the original outcome — idempotency is checked before
    # the state precondition (Section 12).
    result = execute_action(
        action, action.idempotency_key, "auto-agent", prior, "VERIFYING"
    )
    assert result.status == STATUS_REPLAYED
    assert result.outcome["after_value"] == "200"
    assert result.replay_of == "2026-12-03T02:06:00Z"
    assert "no additional effect" in result.reason


def test_execute_unapproved_held_action_refused_approval_required():
    action = _action(
        status="held", guard="blast_radius",
        reason="blast radius is service — service-wide actions need human approval",
    )
    result = execute_action(
        action, action.idempotency_key, "auto-agent", [], "AWAITING_APPROVAL"
    )
    assert result.status == STATUS_REFUSED
    assert result.error_code == "APPROVAL_REQUIRED"
    assert "on-call" in result.reason


def test_execute_recent_human_change_is_its_own_409():
    """The recent-human-change refusal is distinguishable from a
    plain missing approval (Section 12's three 409s)."""
    action = _action(
        status="held", guard="human_recency",
        reason="the change this action targets was made by human "
        "principal tanvir.ahmed@kolapata.example 22 minutes ago",
    )
    result = execute_action(
        action, action.idempotency_key, "auto-agent", [], "AWAITING_APPROVAL"
    )
    assert result.status == STATUS_REFUSED
    assert result.error_code == "RECENT_HUMAN_CHANGE"
    assert "tanvir.ahmed" in result.reason
    assert "too recently" in result.reason


def test_execute_refused_action_cannot_be_overridden_by_approval():
    """A self-heal refusal stands even after approval: the
    controller would revert the change anyway."""
    action = _action(
        status="refused", guard="self_heal",
        reason="self-healing GitOps controller argocd owns the target",
        approved=True,
    )
    result = execute_action(
        action, action.idempotency_key, "sre-demo", [], "AWAITING_APPROVAL"
    )
    assert result.status == STATUS_REFUSED
    assert result.error_code == "SELF_HEAL_CONFLICT"


def test_execute_approved_held_action_succeeds():
    action = _action(
        status="held", guard="human_recency",
        reason="made by a human 10 minutes ago", approved=True,
    )
    result = execute_action(
        action, action.idempotency_key, "sre-demo", [], "AWAITING_APPROVAL"
    )
    assert result.status == STATUS_EXECUTED
    assert result.outcome["applied_by"] == "sre-demo"


def test_execute_from_wrong_status_is_invalid_transition():
    action = _action()
    result = execute_action(
        action, action.idempotency_key, "auto-agent", [], "DETECTED"
    )
    assert result.status == STATUS_REFUSED
    assert result.error_code == "INVALID_TRANSITION"
    assert "DETECTED" in result.reason


def test_store_replay_returns_original_and_counts_replays(store):
    """The adapter: recording the same key twice returns the
    recorded original and bumps the replay count — no second row,
    no double effect."""
    outcome = {"action": "roll_back", "before_value": "20", "after_value": "200"}
    first = store.record_execution(
        "INC-A-001", "roll_back:x:200", "ACT-1", "roll_back",
        "DestinationRule/ledger-service", "auto-agent", outcome,
    )
    assert first["replay_count"] == 0
    second = store.record_execution(
        "INC-A-001", "roll_back:x:200", "ACT-1", "roll_back",
        "DestinationRule/ledger-service", "auto-agent",
        {"action": "roll_back", "before_value": "20", "after_value": "999"},
    )
    assert second["outcome"] == outcome  # original, not the new one
    assert second["executed_at"] == first["executed_at"]
    assert len(store.list_executions("INC-A-001")) == 1
    store.increment_replay("INC-A-001", "roll_back:x:200")
    assert store.get_execution("INC-A-001", "roll_back:x:200")["replay_count"] == 1
    # A different incident may use the same key independently.
    other = store.record_execution(
        "INC-B-001", "roll_back:x:200", "ACT-1", "roll_back",
        "DestinationRule/ledger-service", "auto-agent", outcome,
    )
    assert other["incident_id"] == "INC-B-001"
