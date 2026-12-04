"""R4 tests — recovery ladder, safety gate, plan builder.

All plans are computed from the REAL fixtures and config.yaml, so a
test can only pass when the gate reads the actual evidence.
"""

from __future__ import annotations

import pytest

from app.core import (
    PriorAttempt,
    assess_blast,
    attribute,
    build_plan,
    compute_sli,
    evaluate_gate,
    evaluate_tiers,
    gate_outcome,
    page_decision,
    post_attempt_indicator,
)
from app.core.remediate import (
    ACTION_AUTO,
    ACTION_HELD,
    ACTION_REFUSED,
    PLAN_AUTO,
    PLAN_AWAITING_APPROVAL,
    PLAN_ESCALATE_ONLY,
    PLAN_REFUSED,
    RemediationAction,
)


def _plan(config, fixtures, scenario_id: str):
    """(plan, attribution, blast) for one scenario, via the core."""
    fixture = fixtures.load_scenario(scenario_id)
    sli = compute_sli(
        scenario_id,
        fixture["window_start"],
        fixture["window_end"],
        fixture["observations"],
        config.exclusions,
    )
    evaluations = evaluate_tiers(
        sli.failed_countable, sli.countable, sli.observed_seconds, config
    )
    decision = page_decision(evaluations)
    attr = attribute(fixture)
    blast = assess_blast(
        scenario_id,
        sli,
        fixture["observations"],
        fixture["log_lines"],
        fixture["trace_spans"],
        attr,
        page_firing=decision["decision"] == "PAGE",
        page_threshold=config.tiers[0].threshold,
        allowed_error_rate=config.slo.allowed_error_rate,
    )
    priors = ()
    attempt = (fixture.get("context") or {}).get("remediation_attempt")
    if attempt:
        rate, count = post_attempt_indicator(fixture, attempt)
        priors = (
            PriorAttempt(
                action=str(attempt.get("action", "")),
                target=str(attempt.get("target", "")),
                at=str(attempt.get("at", "")),
                applied_value=str(attempt.get("applied_value", "")),
                note=str(attempt.get("note", "")),
                failed=(rate is None or rate > config.slo.allowed_error_rate),
                post_error_rate=rate,
                post_requests=count,
            ),
        )
    plan = build_plan(
        f"PLAN-{scenario_id}", f"INC-{scenario_id}",
        attr, blast, fixture, config, priors,
    )
    return plan, attr, blast


def _action(plan, level: str):
    return next(a for a in plan.actions if a.ladder_level == level)


def test_plan_a_rollback_held_by_human_recency(config, fixtures):
    """A: the pool change is 10 minutes old, made by a human — the
    rollback is proposed, not auto-executed. The breaker is safe to
    open on its own."""
    plan, _, _ = _plan(config, fixtures, "A")
    assert plan.approval_state == PLAN_AWAITING_APPROVAL
    assert plan.escalate is False
    rollback = _action(plan, "roll_back")
    assert rollback.status == ACTION_HELD
    assert rollback.deciding_guard == "human_recency"
    assert "farhana.akter@kolapata.example" in rollback.deciding_reason
    assert "10 minutes" in rollback.deciding_reason
    # The gate trace names every guard; the first hold decides.
    guards = [v.guard for v in rollback.gate]
    assert guards == [
        "human_recency", "emergency", "self_heal", "sync_window",
        "idempotency", "blast_radius", "autonomy", "approval",
    ]
    assert _action(plan, "circuit_break").status == ACTION_AUTO
    # Ladder order: least invasive first.
    levels = [a.ladder_level for a in plan.actions]
    assert levels == ["circuit_break", "roll_back", "escalate"]
    # Every action carries its classification.
    assert rollback.idempotency == "idempotent"
    assert rollback.reversibility == "reversible"
    assert rollback.blast_radius == "object"


def test_plan_f_proposes_only_never_auto_executes(config, fixtures):
    """F: a human changed the same object 22 minutes ago with an
    EMERGENCY- commit. NOTHING auto-executes; the audit trail must
    show the principal, the age and the reason."""
    plan, _, _ = _plan(config, fixtures, "F")
    assert plan.approval_state == PLAN_AWAITING_APPROVAL
    real = [a for a in plan.actions if a.ladder_level != "escalate"]
    assert all(a.status == ACTION_HELD for a in real)
    assert not any(a.status == ACTION_AUTO for a in real)
    rollback = _action(plan, "roll_back")
    assert rollback.deciding_guard == "human_recency"
    assert "tanvir.ahmed@kolapata.example" in rollback.deciding_reason
    assert "22 minutes" in rollback.deciding_reason
    # The emergency guard also fired — the trace shows it.
    emergency = next(v for v in rollback.gate if v.guard == "emergency")
    assert emergency.verdict == "hold"
    assert "EMERGENCY-1142" in emergency.reason
    # Even the breaker is held: the emergency mitigation owns the path.
    breaker = _action(plan, "circuit_break")
    assert breaker.status == ACTION_HELD
    assert breaker.deciding_guard == "emergency"


def test_plan_g_refuses_on_self_heal_conflict(config, fixtures):
    """G: argocd self-heals infra/mesh and reverts out-of-band
    changes within 30s. The platform refuses and escalates."""
    plan, _, _ = _plan(config, fixtures, "G")
    assert plan.approval_state == PLAN_REFUSED
    assert plan.escalate is True
    for action in plan.actions:
        if action.ladder_level == "escalate":
            continue
        assert action.status == ACTION_REFUSED
        assert action.deciding_guard == "self_heal"
        assert "argocd" in action.deciding_reason
        assert "infra-mesh" in action.deciding_reason
        assert "30s" in action.deciding_reason
    assert "self_heal" in plan.escalate_reason


def test_plan_b_falls_back_automatically(config, fixtures):
    """B: the canary was rolled by ci-bot — not a human principal —
    so the recency hold does not fire. Traffic shifts to stable
    without approval; retry is NOT offered (the canary fails 100%,
    deterministically)."""
    plan, _, _ = _plan(config, fixtures, "B")
    assert plan.approval_state == PLAN_AUTO
    fallback = _action(plan, "fall_back")
    assert fallback.status == ACTION_AUTO
    assert "stable" in fallback.description
    assert not any(a.ladder_level == "retry" for a in plan.actions)
    assert not any(a.ladder_level == "roll_back" for a in plan.actions)
    # The "not offered" reason is recorded, not silent.
    assert any(
        item.get("action") == "retry"
        for item in plan.evidence_bundle
    )


def test_plan_d_rolls_back_retry_policy_as_mitigation(config, fixtures):
    """D: the retry-policy change is 7+ hours old — no recency hold.
    The rollback is auto-executable, but the plan says it is a
    mitigation, not the fix."""
    plan, _, _ = _plan(config, fixtures, "D")
    assert plan.approval_state == PLAN_AUTO
    rollback = _action(plan, "roll_back")
    assert rollback.status == ACTION_AUTO
    assert "MITIGATION" in rollback.note
    assert "still needs its owner" in rollback.note
    # No retry action: retries are already the amplifier.
    assert not any(a.ladder_level == "retry" for a in plan.actions)


def test_plan_e_quarantine_held_by_blast_radius(config, fixtures):
    """E: restarting the crashed pod is auto-safe; cordoning it out
    of the endpoints is service-wide, so it needs approval."""
    plan, _, _ = _plan(config, fixtures, "E")
    assert plan.approval_state == PLAN_AWAITING_APPROVAL
    assert _action(plan, "refresh").status == ACTION_AUTO
    quarantine = _action(plan, "quarantine")
    assert quarantine.status == ACTION_HELD
    assert quarantine.deciding_guard == "blast_radius"
    assert "payments-api-7d9f8c6b5-x4k2p" in quarantine.target


def test_plan_c_rollback_held_25_minutes(config, fixtures):
    """C: the limiter change is 25 minutes old (inside 30) — held."""
    plan, _, _ = _plan(config, fixtures, "C")
    assert plan.approval_state == PLAN_AWAITING_APPROVAL
    rollback = _action(plan, "roll_back")
    assert rollback.status == ACTION_HELD
    assert rollback.deciding_guard == "human_recency"
    assert "25 minutes" in rollback.deciding_reason


def test_plan_h_escalates_no_valid_fix(config, fixtures):
    """H: a rollback was already tried at 02:02 (to 0) and the
    indicator did not recover; the prior revision is itself broken
    (maxConnections 0). The plan escalates with the evidence
    bundle and executes nothing."""
    plan, _, _ = _plan(config, fixtures, "H")
    assert plan.approval_state == PLAN_ESCALATE_ONLY
    assert plan.escalate is True
    assert not any(a.ladder_level == "roll_back" for a in plan.actions)
    assert not any(a.status == ACTION_AUTO for a in plan.actions)
    bundle_types = [item["type"] for item in plan.evidence_bundle]
    assert "prior_attempt_failed" in bundle_types
    assert "rollback_target_invalid" in bundle_types
    prior = next(
        item for item in plan.evidence_bundle
        if item["type"] == "prior_attempt_failed"
    )
    assert prior["applied_value"] == "0"
    assert prior["post_error_rate"] == pytest.approx(1.0)
    assert "already failed" in plan.escalate_reason


def test_gate_non_idempotent_action_is_held(config, fixtures):
    """The idempotency guard holds a non-idempotent action, and the
    blast-radius guard holds a service-wide one — unit-level, so
    the guards are tested without a fixture scenario."""
    fixture = fixtures.load_scenario("D")  # change is 7+ hours old:
    # human-recency passes, so the idempotency guard decides.
    attr = attribute(fixture)
    from datetime import datetime

    def action(level, idempotency="idempotent", reversibility="reversible",
               blast="route"):
        return RemediationAction(
            id="ACT-X", ladder_level=level, label=level,
            target="DestinationRule/ledger-service", description="",
            idempotency=idempotency, reversibility=reversibility,
            blast_radius=blast, idempotency_key=f"{level}:x:",
        )

    verdicts = evaluate_gate(
        action("roll_back", idempotency="non-idempotent"),
        attr.change_event, datetime.fromisoformat("2026-12-03T02:05:00+06:00"),
        {"target_repository": "infra/mesh"}, config,
        targets_change=True, on_affected_path=True,
    )
    status, guard, _ = gate_outcome(verdicts)
    assert status == ACTION_HELD
    assert guard == "idempotency"

    verdicts = evaluate_gate(
        action("quarantine", blast="service"),
        attr.change_event, datetime.fromisoformat("2026-12-03T02:05:00+06:00"),
        {"target_repository": "infra/mesh"}, config,
        targets_change=False, on_affected_path=True,
    )
    status, guard, _ = gate_outcome(verdicts)
    assert status == ACTION_HELD
    assert guard == "blast_radius"


def test_gate_autonomy_l0_holds_everything(config, fixtures):
    """Autonomy L0/L1 (observe/suggest only) holds even a safe action."""
    import dataclasses

    l0 = dataclasses.replace(
        config.remediation, autonomy_level="L0"
    )
    cfg = dataclasses.replace(config, remediation=l0)
    fixture = fixtures.load_scenario("B")
    attr = attribute(fixture)
    from datetime import datetime

    action = RemediationAction(
        id="ACT-X", ladder_level="circuit_break", label="circuit-break",
        target="payments-api -> ledger-service", description="",
        idempotency="idempotent", reversibility="reversible",
        blast_radius="route", idempotency_key="circuit_break:x:",
    )
    verdicts = evaluate_gate(
        action, attr.change_event,
        datetime.fromisoformat("2026-12-03T02:05:00+06:00"),
        {"target_repository": "infra/mesh"}, cfg,
        targets_change=False, on_affected_path=True,
    )
    status, guard, _ = gate_outcome(verdicts)
    assert status == ACTION_HELD
    assert guard == "autonomy"


def test_gate_human_recency_does_not_fire_for_bot(config, fixtures):
    """ci-bot is not a human principal: the recency guard passes
    even for a 7-minute-old change (scenario B)."""
    fixture = fixtures.load_scenario("B")
    attr = attribute(fixture)
    from datetime import datetime

    action = RemediationAction(
        id="ACT-X", ladder_level="roll_back", label="roll back",
        target="DestinationRule/ledger-service-canary", description="",
        idempotency="idempotent", reversibility="reversible",
        blast_radius="object", idempotency_key="roll_back:x:",
    )
    verdicts = evaluate_gate(
        action, attr.change_event,
        datetime.fromisoformat("2026-12-03T02:05:00+06:00"),
        {"target_repository": "infra/mesh"}, config,
        targets_change=True, on_affected_path=True,
    )
    recency = next(v for v in verdicts if v.guard == "human_recency")
    assert recency.verdict == "pass"
    assert "not a human principal" in recency.reason


def test_no_plan_restarts_the_broken_service(config, fixtures):
    """R4: no plan's step is 'restart the service that looks
    broken'. The only restart in any plan is the crashed pod
    itself (scenario E) — the replica, not the service."""
    for scenario_id in "ABCDEFGH":
        plan, _, _ = _plan(config, fixtures, scenario_id)
        for action in plan.actions:
            assert action.ladder_level != "restart"
            assert "restart the service" not in action.description.lower()
            if "restart" in action.description.lower():
                # Only a named crashed pod is ever restarted.
                assert action.target.startswith("Pod/")
                assert "CrashLoopBackOff" in action.before_value
