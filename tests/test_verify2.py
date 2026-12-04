"""Tests for R12 — verify cause vs symptom (Part II).

Scenario M is the real test: the revert worked (cause removed)
but the retries keep the symptom alive (symptom persists) —
and the incident must NOT close and must NOT re-apply the
revert. The flux variant proves the cause check catches a
controller that silently re-applied the bad value. The clean
and pending cases use tiny explicit synthetic windows (unit
tests of the check, not scenario tests).
"""

from __future__ import annotations

from app.core.attribute2 import attribute_advanced
from app.core.verify2 import (
    verify_cause_removed,
    verify_incident,
    verify_symptom_resolved,
)


def _top(advanced, scenario_id):
    data = advanced.load_advanced(scenario_id)
    result = attribute_advanced(data)
    assert result.top_candidate is not None
    return data, result.top_candidate, result.mechanism


# ------------------------------------------------------------ M

def test_m_cause_removed_symptom_persists(advanced, config):
    data, top, mechanism = _top(advanced, "M")
    verification = verify_incident(
        data, top, mechanism, "2026-12-03T01:50:00+06:00", config
    )
    assert verification.status == "cause_removed_symptom_persists"
    assert verification.close_allowed is False
    cause = verification.cause
    assert cause.removed is True
    assert cause.config_ok is True
    assert cause.sync_ok is True
    assert cause.metric_ok is True
    assert any(e["kind"] == "sync" and "aa31b78" in e["id"] for e in cause.evidence)
    symptom = verification.symptom
    assert symptom.resolved is False
    assert symptom.pending is False
    assert symptom.errors > 0
    assert symptom.error_rate > config.slo.allowed_error_rate
    assert symptom.hold_until == "2026-12-03T02:05:00+06:00"
    # The load-shedding step is held — and the detail says what
    # must NOT happen.
    assert len(verification.held_steps) == 1
    held = verification.held_steps[0]
    assert held["action"] == "circuit_break"
    assert "do NOT re-apply the revert" in held["reason"]
    assert "do NOT close" in held["reason"]


def test_m_at_onset_the_cause_is_not_yet_removed(advanced, config):
    """At the onset time (01:35) the revert at 01:50 has not
    happened yet — the distinguishing metric is still rising,
    so the cause is not removed, whatever the later config says."""
    data, top, mechanism = _top(advanced, "M")
    verification = verify_incident(
        data, top, mechanism, "2026-12-03T01:35:00+06:00", config
    )
    assert verification.status == "cause_not_removed"
    assert verification.cause.removed is False
    assert verification.cause.metric_ok is False
    assert verification.close_allowed is False


def test_i_no_revert_recorded_means_cause_removal_unconfirmed(
    advanced, config
):
    """Scenario I has no revert at all — the cause check declines
    rather than assuming the fix landed."""
    data, top, mechanism = _top(advanced, "I")
    verification = verify_incident(
        data, top, mechanism, "2026-12-03T01:35:00+06:00", config
    )
    assert verification.status == "cause_not_removed"
    assert verification.cause.config_ok is False


# ------------------------------------------------------------ flux

def test_flux_controller_reapplying_the_bad_value_is_caught(
    advanced, config
):
    """gitops-flux-slow: the out-of-band patch set the pool to 200
    at 01:45, but flux reconciled drift back to a41f9c2 at 01:54.
    The cause check must NOT report the cause removed."""
    data = advanced.load_variant("gitops-flux-slow.json")
    result = attribute_advanced(data)
    top = result.top_candidate
    assert top is not None and top.id == "a41f9c2"
    cause = verify_cause_removed(
        data, top, result.mechanism, "2026-12-03T01:45:00+06:00"
    )
    assert cause.removed is False
    assert cause.config_ok is False
    assert any(
        "re-applied the cause revision" in e["summary"]
        for e in cause.evidence
    )


# ------------------------------------------------------------ hold period

def test_symptom_is_pending_before_the_hold_elapses(advanced, config):
    """Judging the symptom 5 minutes after the revert is guessing
    — the check is pending and names the hold end."""
    data, top, _mechanism = _top(advanced, "M")
    symptom = verify_symptom_resolved(
        data,
        "2026-12-03T01:50:00+06:00",
        config,
        now_iso="2026-12-03T01:55:00+06:00",
    )
    assert symptom.pending is True
    assert symptom.resolved is False
    assert symptom.hold_until == "2026-12-03T02:05:00+06:00"
    assert "hold period not elapsed" in symptom.detail
    assert "10 minute(s) remain" in symptom.detail


def test_clean_window_verifies_both_halves(config):
    """Unit test: a synthetic clean post-revert window verifies
    both checks and allows closure."""
    from app.core.attribute2 import Candidate

    candidate = Candidate(
        source="git",
        id="abc1234",
        object="destinationrules/ledger-service.yaml",
        field="trafficPolicy.connectionPool.tcp.maxConnections",
        previous="200",
        current="20",
        author="farhana.akter@kolapata.example",
        merged_by="farhana.akter@kolapata.example",
        signed=True,
        at="2026-12-03T01:35:00+06:00",
        message="cap ledger pool",
    )
    window = {
        "start": "2026-12-03T01:00:00+06:00",
        "end": "2026-12-03T02:05:00+06:00",
        "step_seconds": 60,
        "points": 66,
    }
    # 65 minutes, 100 requests/min, zero errors after the revert.
    total = {
        "name": "istio_requests_total",
        "labels": {"response_code": "200", "reporter": "source"},
        "type": "counter",
        "values": [100 * i for i in range(66)],
    }
    uo = {
        "name": "istio_requests_total",
        "labels": {
            "response_code": "503",
            "response_flags": "UO",
            "reporter": "source",
            "destination_service": "ledger-service",
        },
        "type": "counter",
        "values": [0] * 66,
    }
    data = {
        "scenario_id": "UNIT-CLEAN",
        "window": window,
        "counters": [total, uo],
        "change_events": [
            {
                "source": "git",
                "at": "2026-12-03T01:35:00+06:00",
                "sha": "abc1234",
                "path": "destinationrules/ledger-service.yaml",
                "field": "trafficPolicy.connectionPool.tcp.maxConnections",
                "previous": "200",
                "current": "20",
                "message": "cap ledger pool",
            },
            {
                "source": "git",
                "at": "2026-12-03T01:50:00+06:00",
                "sha": "def5678",
                "path": "destinationrules/ledger-service.yaml",
                "field": "trafficPolicy.connectionPool.tcp.maxConnections",
                "previous": "20",
                "current": "200",
                "message": 'Revert "cap ledger pool"',
            },
            {
                "source": "gitops",
                "at": "2026-12-03T01:51:00+06:00",
                "app": "infra-mesh",
                "event": "sync",
                "revision": "def5678",
                "result": "Succeeded",
            },
        ],
    }
    verification = verify_incident(
        data, candidate, "pool_overflow",
        "2026-12-03T01:50:00+06:00", config,
        now_iso="2026-12-03T02:05:00+06:00",
    )
    assert verification.status == "verified"
    assert verification.close_allowed is True
    assert verification.cause.removed is True
    assert verification.symptom.resolved is True
    assert verification.symptom.error_rate == 0.0
    assert verification.held_steps == []
