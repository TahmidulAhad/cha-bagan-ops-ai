"""R14 — Learn: calibration metrics, the post-incident review, and
operator corrections.

Pure Python, no I/O. The three calibration metrics are defined
exactly as Section 18 states them:

  * attribution precision = attributed causes that were correct ÷
    all attributions made (over adjudicated attributions only —
    an attribution nobody has judged yet is "unadjudicated", not
    silently counted as right);
  * correct-abstention rate = cases where the platform correctly
    declined to attribute ÷ all cases where attribution was not
    warranted (a decline is correct when no operator later named
    a cause for the same scenario — declining is a skill, not a
    failure; scenario P is the test);
  * evidence-path validity = cited evidence links that actually
    exist and resolve ÷ all cited links (an invented evidence ID
    scores zero — see R/LLM-F2).

Calibration ground truth is withheld by the organisers, so these
numbers are computed from the platform's own recorded outcomes +
operator corrections — never from a hidden answer key. A metric
with no data reports "no_data", never a fake 0% or 100%.
"""

from __future__ import annotations

from datetime import datetime, timezone


def compute_precision(adjudications: list[str]) -> dict:
    """adjudications: one of "correct" | "wrong" | "unadjudicated"
    per attributed incident."""
    correct = sum(1 for a in adjudications if a == "correct")
    wrong = sum(1 for a in adjudications if a == "wrong")
    unadjudicated = sum(1 for a in adjudications if a == "unadjudicated")
    adjudicated = correct + wrong
    return {
        "precision": (
            correct / adjudicated if adjudicated else None
        ),
        "correct": correct,
        "wrong": wrong,
        "unadjudicated": unadjudicated,
        "total_attributed": len(adjudications),
        "status": "no_data" if not adjudicated else "measured",
        "detail": (
            "no adjudicated attribution yet — confirm or correct "
            "one and the precision becomes measurable"
            if not adjudicated
            else (
                f"{correct} of {adjudicated} adjudicated "
                f"attributions were correct"
            )
        ),
    }


def compute_abstention(declines: list[str]) -> dict:
    """declines: one of "correct" | "incorrect" per declined
    attribution."""
    correct = sum(1 for d in declines if d == "correct")
    incorrect = sum(1 for d in declines if d == "incorrect")
    total = correct + incorrect
    return {
        "correct_abstention_rate": (
            correct / total if total else None
        ),
        "correct_declines": correct,
        "incorrect_declines": incorrect,
        "total_declines": total,
        "status": "no_data" if not total else "measured",
        "detail": (
            "no declined attribution yet"
            if not total
            else (
                f"{correct} of {total} declines stood — the "
                f"evidence genuinely could not name a cause"
            )
        ),
    }


def compute_evidence_validity(
    cited: list[str], existing: set[str]
) -> dict:
    """cited: every evidence ID the platform's attributions cited;
    existing: the IDs that actually exist in the store. An ID that
    does not resolve is listed, never silently dropped."""
    invalid = [c for c in cited if c not in existing]
    resolved = len(cited) - len(invalid)
    return {
        "validity": (resolved / len(cited) if cited else None),
        "resolved": resolved,
        "cited": len(cited),
        "invalid_ids": invalid,
        "status": "no_data" if not cited else "measured",
        "detail": (
            "no evidence cited yet"
            if not cited
            else (
                f"{resolved} of {len(cited)} cited evidence IDs "
                f"resolve in the store"
            )
        ),
    }


def _attribution_of(incident: dict) -> dict:
    return dict(incident.get("attribution") or {})


def _adjudicate_attribution(
    incident: dict, corrections_for_incident: list[dict]
) -> str:
    """Was this incident's attribution right? "correct" only when
    an operator confirmed it; "wrong" when an operator declined it
    or corrected the cause; otherwise "unadjudicated" — an
    unjudged attribution is not counted as right."""
    decision_state = dict(incident.get("decision_state") or {})
    if decision_state.get("attribution") == "declined":
        return "wrong"
    if any(
        c.get("field") == "attribution" for c in corrections_for_incident
    ):
        return "wrong"
    if decision_state.get("attribution") == "confirmed":
        return "correct"
    return "unadjudicated"


def _adjudicate_decline(
    incident: dict, corrections_for_scenario: list[dict]
) -> str:
    """Was declining this incident correct? It was correct when
    nobody later named a cause for the same scenario — the
    evidence genuinely could not support one. It was incorrect
    when an operator later supplied the cause the platform
    should have found."""
    if any(
        c.get("field") == "attribution"
        for c in corrections_for_scenario
    ):
        return "incorrect"
    return "correct"


def build_calibration(
    incidents: list[dict],
    corrections: list[dict],
    existing_ids_by_scenario: dict[str, set[str]],
) -> dict:
    """Assemble the three metrics from recorded incidents +
    operator corrections. ``existing_ids_by_scenario`` maps a
    scenario id to the evidence/change-event IDs that exist for
    it (supplied by the adapter — the core never touches the
    store)."""
    by_incident: dict[str, list[dict]] = {}
    by_scenario: dict[str, list[dict]] = {}
    for correction in corrections:
        by_incident.setdefault(str(correction.get("incident_id", "")), []).append(
            correction
        )
        by_scenario.setdefault(str(correction.get("scenario_id", "")), []).append(
            correction
        )

    adjudications: list[str] = []
    declines: list[str] = []
    cited: list[str] = []
    existing: set[str] = set()
    rows: list[dict] = []

    for incident in incidents:
        attribution = _attribution_of(incident)
        status = str(attribution.get("status", ""))
        scenario_id = str(incident.get("scenario_id", ""))
        corrections_here = by_incident.get(str(incident.get("id", "")), [])
        existing |= set(existing_ids_by_scenario.get(scenario_id, set()))
        cited_here: list[str] = []
        if status == "ATTRIBUTED":
            for link in attribution.get("evidence", []) or []:
                cited_here.append(str(link.get("id", "")))
            change_event = attribution.get("change_event") or {}
            if change_event.get("id"):
                cited_here.append(str(change_event["id"]))
            top = attribution.get("top_candidate") or {}
            if top.get("id"):
                cited_here.append(str(top["id"]))
            cited.extend(cited_here)
            verdict = _adjudicate_attribution(incident, corrections_here)
            adjudications.append(verdict)
            rows.append(
                {
                    "incident_id": incident.get("id"),
                    "scenario_id": scenario_id,
                    "kind": "attribution",
                    "adjudication": verdict,
                    "cited_evidence": cited_here,
                }
            )
        elif status == "NEEDS_REVIEW" or incident.get("status") == "NEEDS_REVIEW":
            verdict = _adjudicate_decline(
                incident, by_scenario.get(scenario_id, [])
            )
            declines.append(verdict)
            rows.append(
                {
                    "incident_id": incident.get("id"),
                    "scenario_id": scenario_id,
                    "kind": "abstention",
                    "adjudication": verdict,
                    "cited_evidence": [],
                }
            )

    precision = compute_precision(adjudications)
    abstention = compute_abstention(declines)
    validity = compute_evidence_validity(cited, existing)
    measured = [
        m
        for m in (precision, abstention, validity)
        if m["status"] == "measured"
    ]
    return {
        "attribution_precision": precision,
        "correct_abstention_rate": abstention,
        "evidence_path_validity": validity,
        "rows": rows,
        "corrections_applied": len(corrections),
        "summary": (
            f"{len(measured)} of 3 calibration metrics measurable "
            f"from {len(incidents)} incident(s) and "
            f"{len(corrections)} operator correction(s)"
        ),
    }


# ------------------------------------------------------- post-incident review


def _timeline(incident_view: dict) -> list[dict]:
    return [
        {
            "time": event.get("timestamp"),
            "event": event.get("event_type"),
            "actor": event.get("actor"),
            "note": event.get("note"),
        }
        for event in incident_view.get("history", []) or []
    ]


def _decisions(incident_view: dict) -> dict:
    attribution = dict(incident_view.get("attribution") or {})
    plan = dict(incident_view.get("plan") or {})
    return {
        "attribution": {
            "status": attribution.get("status"),
            "mechanism": attribution.get("mechanism"),
            "object": (
                attribution.get("object")
                or (attribution.get("top_candidate") or {}).get("object")
            ),
            "field": (
                attribution.get("field")
                or (attribution.get("top_candidate") or {}).get("field")
            ),
            "change_event": attribution.get("change_event")
            or (attribution.get("top_candidate") or {}).get("id"),
            "decision_state": (incident_view.get("decision_state") or {}).get(
                "attribution"
            ),
            "correction": attribution.get("operator_correction"),
        },
        "severity": {
            "severity": incident_view.get("severity"),
            "reason": incident_view.get("severity_reason"),
        },
        "plan": {
            "id": plan.get("id"),
            "approval_state": plan.get("approval_state"),
            "actions": [
                {
                    "ladder_level": a.get("ladder_level"),
                    "label": a.get("label"),
                    "target": a.get("target"),
                    "status": a.get("status"),
                    "deciding_guard": a.get("deciding_guard"),
                    "deciding_reason": a.get("deciding_reason"),
                    "approved_by": a.get("approved_by"),
                }
                for a in plan.get("actions", []) or []
            ],
        },
        "executions": [
            {
                "action": e.get("action"),
                "target": e.get("target"),
                "actor": e.get("actor"),
                "executed_at": e.get("executed_at"),
                "replay_count": e.get("replay_count"),
            }
            for e in incident_view.get("executions", []) or []
        ],
        "verification": incident_view.get("verification"),
        "closure": (incident_view.get("decision_state") or {}).get("closure"),
        "failed_verifications": incident_view.get("failed_verifications"),
    }


def generate_review(
    incident_view: dict,
    corrections: list[dict],
    evidence_resolution: dict[str, bool] | None = None,
) -> dict:
    """A structured post-incident review for one incident: what
    happened, what was decided at each step, what the evidence
    actually supported, where the platform was wrong or uncertain,
    and what to change. ``evidence_resolution`` maps a cited
    evidence ID to whether it resolves in the store; without it
    the evidence section says so instead of guessing."""
    incident_id = str(incident_view.get("id", ""))
    attribution = dict(incident_view.get("attribution") or {})
    decisions = _decisions(incident_view)
    timeline = _timeline(incident_view)

    cited = [
        str(link.get("id", ""))
        for link in attribution.get("evidence", []) or []
    ]
    change_event = attribution.get("change_event") or {}
    if change_event.get("id"):
        cited.append(str(change_event["id"]))
    top = attribution.get("top_candidate") or {}
    if top.get("id"):
        cited.append(str(top["id"]))
    if evidence_resolution is None:
        evidence_assessment = {
            "cited": cited,
            "resolution": None,
            "detail": (
                "evidence resolution was not checked for this "
                "review — the cited IDs are listed, not verified"
            ),
        }
    else:
        invalid = [c for c in cited if not evidence_resolution.get(c, False)]
        evidence_assessment = {
            "cited": cited,
            "resolution": {
                c: bool(evidence_resolution.get(c, False)) for c in cited
            },
            "invalid_ids": invalid,
            "detail": (
                f"{len(cited) - len(invalid)} of {len(cited)} cited "
                f"evidence IDs resolve in the store"
                if cited
                else "no evidence was cited"
            ),
        }

    correctness = {
        "attribution_decision": decisions["attribution"]["decision_state"],
        "corrections": [
            {
                "field": c.get("field"),
                "object": c.get("object"),
                "original_value": c.get("original_value"),
                "corrected_value": c.get("corrected_value"),
                "reason": c.get("reason"),
                "actor": c.get("actor"),
            }
            for c in corrections
        ],
        "attribution_corrected": bool(
            decisions["attribution"]["correction"] is not None
        ),
    }

    uncertainty: list[str] = []
    for item in attribution.get("missing", []) or []:
        uncertainty.append(f"missing evidence: {item}")
    if incident_view.get("status") == "NEEDS_REVIEW":
        uncertainty.append(
            "the platform declined to attribute — the evidence "
            "could not name a cause"
        )
    if attribution.get("strength") == "correlated":
        uncertainty.append(
            "the attribution is correlated, not proven — the "
            "mechanism fits but no failure signal confirms it"
        )

    lessons: list[str] = []
    for correction in corrections:
        if correction.get("field") == "attribution":
            lessons.append(
                "Operator correction: "
                f"{correction.get('original_value')} → "
                f"{correction.get('corrected_value')} "
                f"({correction.get('object')} "
                f"{correction.get('field_name', '')}) — the next "
                f"similar incident's ranking applies this "
                f"correction first."
            )
        elif correction.get("field") == "plan":
            lessons.append(
                "Operator edited the plan "
                f"({correction.get('object')}): "
                f"{correction.get('reason', '')} — the edit is "
                f"recorded and the edited action is what executed."
            )
        elif correction.get("field") == "severity":
            lessons.append(
                "Operator changed the severity: "
                f"{correction.get('reason', '')}."
            )
    failed = int(incident_view.get("failed_verifications") or 0)
    if failed:
        lessons.append(
            f"Verification failed {failed} time(s) — the failed "
            f"action is never re-proposed; a new plan is required."
        )
    if not lessons:
        if incident_view.get("status") == "RESOLVED":
            lessons.append(
                "Closed with a recorded recovery verification; "
                "nothing was corrected — the chain's decisions stood."
            )
        else:
            lessons.append(
                "No lessons recorded yet — the incident is still "
                f"{incident_view.get('status')}."
            )

    return {
        "incident_id": incident_id,
        "scenario_id": incident_view.get("scenario_id"),
        "summary": incident_view.get("summary"),
        "status": incident_view.get("status"),
        "severity": incident_view.get("severity"),
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
        "timeline": timeline,
        "decisions": decisions,
        "evidence_assessment": evidence_assessment,
        "correctness": correctness,
        "uncertainty": uncertainty,
        "lessons": lessons,
    }
