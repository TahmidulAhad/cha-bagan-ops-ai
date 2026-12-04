"""Phase 6 core tests — R14 calibration & learning: the three
calibration metrics, the post-incident review generator, and
operator corrections changing a later ranking.
"""

from __future__ import annotations

from app.core.attribute2 import Candidate, apply_operator_corrections
from app.core.calibration import (
    build_calibration,
    compute_abstention,
    compute_evidence_validity,
    compute_precision,
    generate_review,
)

EXISTING = {"MET-A3", "MET-A4", "LOG-A1", "SPN-A3", "a41f9c2"}


def _incident(
    incident_id,
    scenario_id,
    status="ATTRIBUTED",
    decision="confirmed",
    evidence=None,
    change_event=None,
    top_candidate=None,
):
    attribution = {
        "status": status,
        "mechanism": "pool_overflow",
        "evidence": evidence or [],
        "change_event": change_event,
        "top_candidate": top_candidate,
    }
    return {
        "id": incident_id,
        "scenario_id": scenario_id,
        "status": "RESOLVED" if status == "ATTRIBUTED" else "NEEDS_REVIEW",
        "severity": "SEV-2",
        "attribution": attribution,
        "decision_state": {"attribution": decision},
        "summary": f"{scenario_id} incident",
        "history": [],
        "plan": {},
        "executions": [],
        "verification": None,
        "failed_verifications": 0,
    }


# ------------------------------------------------------------ the three metrics

def test_precision_counts_only_adjudicated_attributions():
    result = compute_precision(
        ["correct", "correct", "wrong", "unadjudicated"]
    )
    assert result["precision"] == 2 / 3
    assert result["correct"] == 2
    assert result["wrong"] == 1
    assert result["unadjudicated"] == 1
    assert result["status"] == "measured"


def test_precision_no_data_without_adjudications():
    result = compute_precision(["unadjudicated", "unadjudicated"])
    assert result["precision"] is None
    assert result["status"] == "no_data"
    assert compute_precision([])["status"] == "no_data"


def test_abstention_rate():
    result = compute_abstention(["correct", "correct", "incorrect"])
    assert result["correct_abstention_rate"] == 2 / 3
    assert result["total_declines"] == 3
    assert compute_abstention([])["correct_abstention_rate"] is None
    assert compute_abstention([])["status"] == "no_data"


def test_evidence_validity_names_the_invalid_ids():
    result = compute_evidence_validity(
        ["MET-A3", "LOG-A1", "BOGUS-1", "made-up-2"], EXISTING
    )
    assert result["validity"] == 0.5
    assert result["resolved"] == 2
    assert result["invalid_ids"] == ["BOGUS-1", "made-up-2"]
    assert compute_evidence_validity([], EXISTING)["validity"] is None


def test_build_calibration_from_a_seeded_history():
    # One attribution the operator confirmed (correct), one the
    # operator declined (wrong), one decline that stood (correct
    # abstention), one decline the operator later corrected by
    # naming a cause (incorrect abstention). One cited evidence ID
    # does not resolve.
    incidents = [
        _incident(
            "INC-A-001", "A", decision="confirmed",
            evidence=[{"id": "MET-A3"}, {"id": "LOG-A1"}],
            change_event={"id": "a41f9c2"},
        ),
        _incident(
            "INC-B-001", "B", decision="declined",
            evidence=[{"id": "MET-A3"}],
            change_event={"id": "a41f9c2"},
        ),
        # A decline that stood: no correction ever named a cause
        # for scenario N.
        _incident(
            "INC-N-001", "N", status="NEEDS_REVIEW",
            decision="declined",
        ),
        # A decline the operator later corrected by naming a
        # cause for scenario P.
        _incident(
            "INC-P-002", "P", status="NEEDS_REVIEW",
            decision="declined",
        ),
    ]
    corrections = [
        {
            "incident_id": "INC-P-002",
            "scenario_id": "P",
            "field": "attribution",
            "object": "destinationrules/ledger-service.yaml",
            "field_name": "maxConnections",
            "original_value": "",
            "corrected_value": "20",
            "reason": "the pool cut was the cause after all",
            "actor": "sre-demo",
        },
        {
            "incident_id": "INC-B-001",
            "scenario_id": "B",
            "field": "attribution",
            "object": "destinationrules/ledger-service.yaml",
            "field_name": "maxConnections",
            "original_value": "20",
            "corrected_value": "not_the_cause",
            "reason": "canary, not the pool",
            "actor": "sre-demo",
        },
    ]
    # The B incident cites an ID that does not exist.
    incidents[1]["attribution"]["evidence"] = [{"id": "BOGUS-9"}]
    result = build_calibration(
        incidents, corrections, {"A": EXISTING, "B": EXISTING, "N": set(), "P": set()}
    )
    assert result["attribution_precision"]["precision"] == 0.5
    assert result["attribution_precision"]["correct"] == 1
    assert result["attribution_precision"]["wrong"] == 1
    assert result["correct_abstention_rate"]["correct_abstention_rate"] == 0.5
    assert result["correct_abstention_rate"]["correct_declines"] == 1
    assert result["correct_abstention_rate"]["incorrect_declines"] == 1
    assert result["evidence_path_validity"]["validity"] == 4 / 5
    assert result["evidence_path_validity"]["invalid_ids"] == ["BOGUS-9"]
    assert result["corrections_applied"] == 2
    assert len(result["rows"]) == 4


def test_build_calibration_empty_history_is_no_data():
    result = build_calibration([], [], {})
    assert result["attribution_precision"]["status"] == "no_data"
    assert result["correct_abstention_rate"]["status"] == "no_data"
    assert result["evidence_path_validity"]["status"] == "no_data"
    assert "0 of 3" in result["summary"]


# ------------------------------------------------------------ review generator

def _closed_incident():
    incident = _incident(
        "INC-A-001", "A", decision="confirmed",
        evidence=[{"id": "MET-A3"}, {"id": "LOG-A1"}],
        change_event={"id": "a41f9c2"},
        top_candidate={"id": "a41f9c2"},
    )
    incident["status"] = "RESOLVED"
    incident["severity_reason"] = "pool overflow, 14.2% honest error"
    incident["history"] = [
        {
            "timestamp": "2026-12-03 20:01:00",
            "event_type": "incident_detected",
            "actor": "auto-agent",
            "note": "anomaly detected in scenario A",
        },
        {
            "timestamp": "2026-12-03 20:01:05",
            "event_type": "cause_attributed",
            "actor": "auto-agent",
            "note": "pool overflow: maxConnections 200 → 20",
        },
        {
            "timestamp": "2026-12-03 20:02:00",
            "event_type": "incident_resolved",
            "actor": "sre-demo",
            "note": "recovery verified, incident closed",
        },
    ]
    incident["plan"] = {
        "id": "PLAN-INC-A-001",
        "approval_state": "auto",
        "actions": [
            {
                "ladder_level": "roll_back",
                "label": "roll back the pool cap",
                "target": "DestinationRule/ledger-service",
                "status": "auto",
                "deciding_guard": "human_recency",
                "deciding_reason": "change is 3h old",
                "approved_by": "",
            }
        ],
    }
    incident["executions"] = [
        {
            "action": "roll_back",
            "target": "DestinationRule/ledger-service",
            "actor": "auto-agent",
            "executed_at": "2026-12-03 20:01:30",
            "replay_count": 0,
        }
    ]
    incident["verification"] = {
        "cause_removed": True,
        "symptom_resolved": True,
    }
    incident["decision_state"]["closure"] = {
        "closed_by": "sre-demo",
        "recovery": "verified",
    }
    return incident


def test_review_is_complete_for_a_closed_incident():
    review = generate_review(
        _closed_incident(), [], {"MET-A3": True, "LOG-A1": True, "a41f9c2": True}
    )
    assert review["incident_id"] == "INC-A-001"
    assert review["status"] == "RESOLVED"
    assert len(review["timeline"]) == 3
    assert review["timeline"][0]["event"] == "incident_detected"
    assert review["decisions"]["attribution"]["status"] == "ATTRIBUTED"
    assert review["decisions"]["plan"]["actions"][0]["ladder_level"] == "roll_back"
    assert review["decisions"]["executions"][0]["action"] == "roll_back"
    assert review["decisions"]["closure"]["closed_by"] == "sre-demo"
    assert review["evidence_assessment"]["invalid_ids"] == []
    assert "4 of 4" in review["evidence_assessment"]["detail"]
    assert review["correctness"]["attribution_decision"] == "confirmed"
    assert review["correctness"]["attribution_corrected"] is False
    assert review["lessons"]  # a closed incident records its lesson


def test_review_names_invalid_evidence_and_uncertainty():
    incident = _closed_incident()
    incident["attribution"]["missing"] = ["trace span for the failing request"]
    review = generate_review(
        incident, [], {"MET-A3": True, "LOG-A1": False, "a41f9c2": True}
    )
    assert review["evidence_assessment"]["invalid_ids"] == ["LOG-A1"]
    assert any("missing evidence" in u for u in review["uncertainty"])


def test_review_records_an_operator_correction_as_a_lesson():
    corrections = [
        {
            "field": "attribution",
            "object": "destinationrules/ledger-service.yaml",
            "field_name": "maxConnections",
            "original_value": "20",
            "corrected_value": "not_the_cause",
            "reason": "canary, not the pool",
            "actor": "sre-demo",
        }
    ]
    incident = _closed_incident()
    incident["attribution"]["operator_correction"] = {
        "object": "destinationrules/ledger-service.yaml",
        "field": "maxConnections",
        "value": "not_the_cause",
    }
    review = generate_review(incident, corrections, {})
    assert review["correctness"]["attribution_corrected"] is True
    assert any(
        "Operator correction" in lesson for lesson in review["lessons"]
    )
    assert any(
        "next similar incident" in lesson for lesson in review["lessons"]
    )


# ------------------------------------------------------------ corrections → ranking

def _candidate(candidate_id, total, object_name="destinationrules/ledger-service.yaml", field="maxConnections"):
    return Candidate(
        source="git",
        id=candidate_id,
        object=object_name,
        field=field,
        previous="200",
        current="20",
        author="farhana.akter@kolapata.example",
        merged_by="",
        signed=True,
        at="2026-12-03T01:55:00+06:00",
        message="hotfix: cap ledger upstream connections during freeze",
        scores={"mechanism": 2.0, "target": 1.0, "temporal": 1.0},
        total=total,
    )


def test_correction_promotes_a_candidate_to_the_top():
    first = _candidate("d41c9e0", 4.0)
    second = _candidate(
        "11aa0c3", 2.0, object_name="destinationrules/fx-rates-service.yaml",
        field="maxConnections",
    )
    corrections = [
        {
            "field": "attribution",
            "object": "destinationrules/fx-rates-service.yaml",
            "field_name": "maxConnections",
            "original_value": "100",
            "corrected_value": "10",
            "reason": "the fx pool was the real cause",
            "actor": "sre-demo",
        }
    ]
    ranked = apply_operator_corrections([first, second], corrections)
    assert ranked[0].id == "11aa0c3"
    assert ranked[0].scores["correction"] == 1.0
    assert ranked[0].total > first.total
    assert "operator correction applied" in ranked[0].note


def test_correction_rules_a_candidate_out():
    first = _candidate("d41c9e0", 4.0)
    second = _candidate(
        "11aa0c3", 2.0,
        object_name="destinationrules/fx-rates-cache.yaml",
    )
    corrections = [
        {
            "field": "attribution",
            "object": "destinationrules/ledger-service.yaml",
            "field_name": "maxConnections",
            "original_value": "20",
            "corrected_value": "not_the_cause",
            "reason": "canary, not the pool",
            "actor": "sre-demo",
        }
    ]
    ranked = apply_operator_corrections([first, second], corrections)
    assert ranked[0].id == "11aa0c3"
    assert ranked[1].status == "ruled_out"
    assert "operator correction" in ranked[1].ruled_out_reason
    assert "canary" in ranked[1].ruled_out_reason


def test_corrections_for_other_objects_do_not_change_the_ranking():
    first = _candidate("d41c9e0", 4.0)
    second = _candidate("11aa0c3", 2.0)
    corrections = [
        {
            "field": "attribution",
            "object": "destinationrules/other-service.yaml",
            "field_name": "maxConnections",
            "original_value": "50",
            "corrected_value": "5",
            "reason": "unrelated service",
            "actor": "sre-demo",
        },
        {
            "field": "severity",
            "object": "I",
            "field_name": "severity",
            "original_value": "SEV-2",
            "corrected_value": "SEV-1",
            "reason": "severity, not attribution",
            "actor": "sre-demo",
        },
    ]
    ranked = apply_operator_corrections([first, second], corrections)
    assert [c.id for c in ranked] == ["d41c9e0", "11aa0c3"]
    assert ranked[0].total == 4.0
