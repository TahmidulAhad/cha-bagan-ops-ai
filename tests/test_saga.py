"""Tests for R11 — remediate through Git as a Saga (Part II).

Scenario tests read the REAL advanced fixtures and variants.
The hard-conflict unit test uses a tiny hand-built event list
(it is a unit test of the detector, not a scenario test).
"""

from __future__ import annotations

from app.core.attribute2 import attribute_advanced
from app.core.saga import (
    SAGA_AWAITING_APPROVAL,
    SAGA_AWAITING_SYNC,
    SAGA_COMPENSATED,
    SAGA_DONE,
    SAGA_SYNC_PENDING,
    already_applied,
    build_revert_diff,
    ci_checks,
    detect_conflict,
    predict_self_heal_revert,
    run_saga,
    sync_window_active,
)


def _top(advanced, scenario_id):
    data = advanced.load_advanced(scenario_id)
    result = attribute_advanced(data)
    assert result.top_candidate is not None
    return data, result.top_candidate, result.mechanism


# ------------------------------------------------------------ diff

def test_field_level_diff_preserves_the_emergency_change(advanced, config):
    """gitops-revert-conflict: a plain `git revert` of a41f9c2
    would also undo the EMERGENCY commit f3e8d21. The saga's
    diff touches one field only and preserves the emergency
    queue cap."""
    data = advanced.load_variant("gitops-revert-conflict.json")
    result = attribute_advanced(data)
    top = result.top_candidate
    assert top is not None and top.id == "a41f9c2"
    # The emergency commit is a mitigation, not the cause — it
    # scores but is never the revert target.
    mitigation = [
        c for c in result.candidates
        if c.id == "f3e8d21" and c.source == "git"
    ]
    assert len(mitigation) == 1
    assert mitigation[0].status == "mitigation"
    assert mitigation[0].is_emergency is True
    assert "never auto-reverted" in mitigation[0].ruled_out_reason
    assert "Mitigation, not a cause" in result.discriminator
    conflict = detect_conflict(data, top, config)
    assert conflict["kind"] == "field_level_ok"
    diff = build_revert_diff(data, top, config)
    assert diff.object == top.object
    assert diff.field == "trafficPolicy.connectionPool.tcp.maxConnections"
    assert diff.from_value == "20" and diff.to_value == "200"
    assert diff.to_dict()["changes"] == 1
    preserved = {p["id"]: p for p in diff.preserves}
    assert "f3e8d21" in preserved
    assert preserved["f3e8d21"]["field"].endswith("http1MaxPendingRequests")
    assert preserved["f3e8d21"]["value"] == "10"
    assert preserved["f3e8d21"]["emergency"] is True
    assert "EMERGENCY" in conflict["detail"]


def test_hard_conflict_when_a_later_commit_touches_the_same_field(config):
    """Unit test: a later commit changed the same field again —
    the value the revert would restore is no longer current,
    so the saga must refuse."""
    data = {
        "change_events": [
            {
                "source": "git",
                "at": "2026-12-03T01:25:00+06:00",
                "sha": "a41f9c2",
                "path": "destinationrules/ledger-service.yaml",
                "field": "trafficPolicy.connectionPool.tcp.maxConnections",
                "previous": "200",
                "current": "20",
                "message": "hotfix: cap ledger upstream connections",
            },
            {
                "source": "git",
                "at": "2026-12-03T01:40:00+06:00",
                "sha": "9aa1b2c",
                "path": "destinationrules/ledger-service.yaml",
                "field": "trafficPolicy.connectionPool.tcp.maxConnections",
                "previous": "20",
                "current": "50",
                "message": "raise the cap a little",
            },
        ]
    }
    from app.core.attribute2 import Candidate

    candidate = Candidate(
        source="git",
        id="a41f9c2",
        object="destinationrules/ledger-service.yaml",
        field="trafficPolicy.connectionPool.tcp.maxConnections",
        previous="200",
        current="20",
        author="farhana.akter@kolapata.example",
        merged_by="farhana.akter@kolapata.example",
        signed=True,
        at="2026-12-03T01:25:00+06:00",
        message="hotfix: cap ledger upstream connections",
    )
    conflict = detect_conflict(data, candidate, config)
    assert conflict["kind"] == "hard_conflict"
    assert "9aa1b2c" in conflict["detail"]
    assert "no longer the current value" in conflict["detail"]
    run = run_saga(data, candidate, "pool_overflow", config, "INC-TEST-001")
    assert run.status == "failed"
    assert run.escalated
    assert run.pr is None  # no PR was opened


def test_ci_checks_all_pass_for_the_field_level_pr(advanced, config):
    data = advanced.load_variant("gitops-revert-conflict.json")
    result = attribute_advanced(data)
    top = result.top_candidate
    diff = build_revert_diff(data, top, config)
    checks = ci_checks(diff, data, top, config)
    assert len(checks) == 5
    assert all(c["passed"] for c in checks), checks
    names = [c["name"] for c in checks]
    assert "no emergency undone" in names
    assert "no later same-field commit" in names


# ------------------------------------------------------------ sync window

def test_sync_window_is_pending_not_a_failure(advanced, config):
    """gitops-sync-window: the deny window (01:00–04:00) is active
    at the window end, so the merged PR waits — SYNC_PENDING."""
    data = advanced.load_variant("gitops-sync-window.json")
    active, window = sync_window_active(
        data.get("context", {}), "2026-12-03T02:05:00+06:00"
    )
    assert active is True
    assert window is not None
    assert window["schedule"] == "0 1 * * *"
    assert window["duration"] == "3h"
    result = attribute_advanced(data)
    top = result.top_candidate
    assert top is not None and top.id == "a41f9c2"
    run = run_saga(
        data, top, result.mechanism, config, "INC-SW-001",
        approver="tanvir.ahmed@kolapata.example",
    )
    assert run.status == SAGA_SYNC_PENDING
    assert run.pr is not None and run.pr.status == "merged"
    sync_step = next(s for s in run.steps if s.name == "sync_confirmed")
    assert "deny window" in sync_step.detail
    assert "SYNC_PENDING" in sync_step.detail
    # Nothing was compensated — waiting is not a failure.
    assert run.compensations == []
    assert not run.escalated


# ------------------------------------------------------------ flux prediction

def test_flux_predicts_the_controller_will_revert_the_fix(advanced, config):
    """gitops-flux-slow: the out-of-band patch at 01:45 was
    silently reverted by flux at 01:54 — 9 minutes later. The
    saga predicts this and requires the fix in Git."""
    data = advanced.load_variant("gitops-flux-slow.json")
    result = attribute_advanced(data)
    top = result.top_candidate
    assert top is not None and top.id == "a41f9c2"
    prediction = predict_self_heal_revert(data, top)
    assert prediction is not None
    assert prediction["out_of_band_fix"]["at"] == "2026-12-03T01:45:00+06:00"
    assert prediction["out_of_band_fix"]["user"] == (
        "system:serviceaccount:ops:cha-bagan-ops"
    )
    observed = prediction["observed_reconcile"]
    assert observed is not None
    assert observed["at"] == "2026-12-03T01:54:00+06:00"
    assert observed["revision"] == "a41f9c2"
    assert "9 minute(s)" in prediction["prediction"]
    assert "commit the fix to Git" in prediction["required_action"]
    run = run_saga(
        data, top, result.mechanism, config, "INC-FLUX-001",
        approver="tanvir.ahmed@kolapata.example",
        git_state={"sync_confirmed": True},
    )
    assert run.self_heal_prediction is not None
    # The PR is the Git path, so the saga can still complete its
    # sync step — the prediction is a warning, not a block.
    assert run.status in (SAGA_AWAITING_SYNC, SAGA_DONE, SAGA_AWAITING_APPROVAL)


# ------------------------------------------------------------ compensation

def test_saga_compensates_in_reverse_on_a_mid_saga_failure(advanced, config):
    """Scenario I, full flow until the sync step, which is forced
    to fail: the merged PR is closed and the approval is revoked
    — in reverse order — and the saga escalates, never leaving a
    half-applied revert."""
    data, top, mechanism = _top(advanced, "I")
    assert top.id == "d41c9e0"
    run = run_saga(
        data, top, mechanism, config, "INC-I-001",
        approver="tanvir.ahmed@kolapata.example",
        git_state={"fail_at": "sync_confirmed"},
    )
    assert run.status == SAGA_COMPENSATED
    assert run.escalated
    assert run.pr is not None
    # Two compensations, reverse order: approval first, then the PR.
    assert [c["step"] for c in run.compensations] == [
        "approval_ci",
        "revert_pr",
    ]
    assert "counter-PR" in run.compensations[0]["compensation"]
    assert "close PR" in run.compensations[1]["compensation"]
    steps = {s.name: s for s in run.steps}
    assert steps["revert_pr"].compensated is True
    assert steps["approval_ci"].compensated is True
    assert steps["sync_confirmed"].status == "failed"
    assert steps["verify"].status == "pending"


def test_saga_waits_for_approval_without_an_approver(advanced, config):
    data, top, mechanism = _top(advanced, "I")
    run = run_saga(data, top, mechanism, config, "INC-I-002")
    assert run.status == SAGA_AWAITING_APPROVAL
    assert run.pr is not None and run.pr.status == "open"
    assert run.pr.diff.field.endswith("http1MaxPendingRequests")
    assert run.pr.diff.to_value == "1024"
    # The PR is open as a proposal — nothing merged, nothing applied.
    steps = {s.name: s for s in run.steps}
    assert steps["safety_chain"].status == "done"
    assert steps["revert_pr"].status == "done"
    assert steps["approval_ci"].status == "pending"
    # Resuming the same run with an approver continues it.
    resumed = run_saga(
        data, top, mechanism, config, "INC-I-002",
        approver="tanvir.ahmed@kolapata.example",
        prior_run=run,
    )
    assert resumed.status == SAGA_AWAITING_SYNC
    assert resumed.pr.status == "merged"


def test_safety_chain_self_heal_refusal_is_the_reason_to_use_git(
    advanced, config
):
    """gitops-revert-conflict has a self-healing controller on the
    object: the gate refuses out-of-band fixes — and the saga's
    safety step records that the PR *is* the through-Git path,
    then proceeds."""
    data = advanced.load_variant("gitops-revert-conflict.json")
    result = attribute_advanced(data)
    top = result.top_candidate
    run = run_saga(data, top, result.mechanism, config, "INC-SH-001")
    safety = next(s for s in run.steps if s.name == "safety_chain")
    assert safety.status == "done"
    assert "self-heal" in safety.detail
    assert "through-Git" in safety.detail or "through Git" in safety.detail
    assert run.pr is not None


# ------------------------------------------------------------ M end to end

def test_m_saga_uses_the_existing_revert_and_verifies(advanced, config):
    """Scenario M: the revert is already in Git and synced, so no
    PR is opened. The saga proceeds to verify — and the
    verification says cause removed, symptom persists."""
    data, top, mechanism = _top(advanced, "M")
    assert top.id == "aa31b77"
    applied, detail, _ = already_applied(data, top)
    assert applied is True
    assert "aa31b78" in detail
    assert "01:51" in detail
    run = run_saga(data, top, mechanism, config, "INC-M-001")
    assert run.status == SAGA_DONE
    assert run.already_applied is True
    assert run.pr is None
    steps = {s.name: s for s in run.steps}
    assert steps["revert_pr"].status == "done"
    assert "already applied" in steps["revert_pr"].detail
    assert steps["approval_ci"].status == "skipped"
    assert steps["sync_confirmed"].status == "done"
    assert "aa31b78" in steps["sync_confirmed"].detail
    verification = run.verification
    assert verification is not None
    assert verification.status == "cause_removed_symptom_persists"
    assert verification.close_allowed is False
    assert len(verification.held_steps) == 1
    assert verification.held_steps[0]["action"] == "circuit_break"
