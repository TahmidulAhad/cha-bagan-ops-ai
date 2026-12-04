"""CHA-BAGAN OPS AI — HTTP API (Phase 7: Part II / R15+R16+R17).

Thin layer only: it loads config, loads fixtures through the adapters,
calls the pure core for SLI, burn-rate, attribution, blast radius,
remediation plans, the safety gate, idempotent execution and the
lifecycle, and returns JSON. No decision logic lives here — that is
the core's job, so the same computation runs identically in tests,
in the API and in the CLI.

Endpoints (statement Section 11 suggested API; /approve and /execute
are aliases of /approvals and /actions)
----------
GET  /health                    liveness + dependency state
GET  /status                    platform status + incident counts, from
                                the local store ONLY — readable while
                                the monitored service is down
GET  /services                  service directory (owner, edge-path)
GET  /slo                       objective, window, exclusions, page threshold
GET  /observations?scenario=A   request observations, metrics, logs,
                                spans for a window
GET  /scenarios                 the eight baseline scenarios + load state
POST /scenarios/{id}/load       load a fixture into SQLite (idempotent)
GET  /sli?scenario=A            honest SLI with per-exclusion counts
GET  /burn-rate?scenario=A      burn-rate ladder + page decision
GET  /attribute?scenario=A      R2 attribution
GET  /blast-radius?scenario=A   R3 blast radius + severity
POST /incidents                 run the full chain for a scenario
                                (Observe → Attribute → Decide →
                                Remediate → Verify); one active
                                incident per scenario, no duplicates
GET  /incidents                 list incidents (?status, ?severity,
                                ?scenario)
GET  /incidents/{id}            indicator, attribution, evidence,
                                blast radius, plan, history
GET  /attribution/candidates?scenario=I  R10 ranked candidates +
                                discriminator (advanced scenarios
                                I–Q and variants)
POST /incidents/{id}/revert-pr  open the field-level revert PR
                                (starts the R11 saga)
POST /incidents/{id}/saga       drive the saga: start | approve |
                                advance (with optional `simulate`
                                controls for the GitOps controller)
GET  /incidents/{id}/saga       the saga run: steps, PR,
                                compensations, prediction
GET  /incidents/{id}/verification  R12 two-part verification:
                                cause-removed / symptom-resolved
POST /incidents/{id}/attribution confirm a cause, or decline + review
GET  /incidents/{id}/review     R14 post-incident review: timeline,
                                decisions, evidence assessment,
                                correctness, uncertainty, lessons
PATCH /incidents/{id}           change severity (with reason), move
                                back to review, or record an operator
                                correction (R14: attribution, plan,
                                severity) that the next similar
                                incident's ranking reuses
GET  /telemetry/own            R13 the platform's own telemetry:
                                its own spans/metrics/logs, its own
                                SLO and the dead-man's switch
POST /telemetry/own/heartbeat  R13 record a worker heartbeat
                                (the dead-man's switch watches it)
GET  /alerts                    R13 the three Section 14B alerts
                                with state + fired/cleared times
GET  /calibration               R14 calibration: attribution
                                precision, correct-abstention rate,
                                evidence-path validity
POST /incidents/{id}/plans      create a new ladder plan (re-plan
                                after a failed verification)
POST /incidents/{id}/approvals  approve / reject / escalate a plan or
                                a single action (alias: /approve)
POST /incidents/{id}/actions    execute an approved action; idempotent
                                on replay (alias: /execute)
POST /incidents/{id}/verification record a verified recovery, or return
                                the incident to planning
POST /incidents/{id}/closure    close with recovery + budget consumed;
                                refuses without a verification
GET  /ready                     readiness: dependency state (store,
                                Collector, reasoning, worker) — the
                                load balancer routes only to ready
                                instances (R17)
GET  /guardrails                the R16 guardrails as code: layers,
                                tool allowlist, autonomy, budgets,
                                approvals, LB mode
POST /agent/run                 run the bounded agent (R15) for one
                                incident: typed tools only, full
                                trajectory recorded + persisted
GET  /agent/runs/{run_id}       replay one agent run's trajectory
GET  /agent/runs                list agent runs (?incident_id)
POST /agent/kill-switch         drop every agent run to L0 (R15)
POST /agent/autonomy            set the autonomy level (operator only)
GET  /revisions                 config revisions for a repository path
GET  /history/{entity_id}       decision history for an incident, plan
                                or action
GET  /                          the demo UI (plain HTML/JS)

Errors (Section 12) use {"error": CODE, "message", "detail"}. The
three 409 cases are distinguishable: APPROVAL_REQUIRED (approval not
granted), INVALID_TRANSITION (wrong current status),
RECENT_HUMAN_CHANGE (target changed by a human too recently), plus
CLOSURE_REQUIRES_VERIFICATION and SELF_HEAL_CONFLICT. Validation
runs in the Section 12 order: field presence, identifier
resolution, idempotency, authorisation/approval, state
preconditions. A replay returns 200 with the original outcome.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from ..adapters import (
    AdvancedFixtureLoader,
    CollectorPipeline,
    FixtureError,
    FixtureLoader,
    OwnTelemetry,
    StageClock,
    SqliteStore,
    load_config,
)
from ..adapters.reasoning_fault import FaultReasoning
from ..adapters.reasoning_llm import GeminiReasoning
from ..adapters.reasoning_rules import RulesReasoning
from ..core.agent import GateDecision, run_agent
from ..core.attribute import ChangeEvent
from ..core import (
    RemediationAction,
    assess_blast,
    attribute,
    build_calibration,
    build_plan,
    burn as burn_core,
    compute_abstention,
    compute_evidence_validity,
    compute_precision,
    deadman_status,
    evaluate_own_slo,
    evaluate_page_burn,
    evaluate_self_heal,
    evaluate_worker_stall,
    generate_review,
)
from ..core import (
    CounterSeries,
    evaluate_72h,
    evidence_bundle,
    find_orphan_client_spans,
    join_by_exemplar,
    join_by_request_id,
    join_by_trace_id,
    run_query,
)
from ..core import compute_sli
from ..core.attribute2 import Candidate, attribute_advanced
from ..core.own_slo import (
    ALERT_PAGE_BURN,
    ALERT_SELF_HEAL,
    ALERT_WORKER_STALL,
    AlertState,
    parse_ts,
)
from ..core.evidence import QueryError
from ..core.execute import (
    STATUS_EXECUTED,
    STATUS_REPLAYED,
    execute_action,
)
from ..core.incident import (
    EVENT_ACTION_EXECUTED,
    EVENT_ACTION_REFUSED,
    EVENT_ACTION_REPLAYED,
    EVENT_APPROVAL_REQUESTED,
    EVENT_CAUSE_ATTRIBUTED,
    EVENT_CAUSE_DECLINED,
    EVENT_INCIDENT_DETECTED,
    EVENT_INCIDENT_ESCALATED,
    EVENT_INCIDENT_RESOLVED,
    EVENT_INDICATOR_COMPUTED,
    EVENT_PLAN_PROPOSED,
    EVENT_RECOVERY_VERIFIED,
    EVENT_SEVERITY_CHANGED,
    STATUS_ATTRIBUTED,
    STATUS_AWAITING_APPROVAL,
    STATUS_DETECTED,
    STATUS_ESCALATED,
    STATUS_EXECUTING,
    STATUS_NEEDS_REVIEW,
    STATUS_PLANNING,
    STATUS_RESOLVED,
    STATUS_VERIFYING,
    TRANSITIONS,
    closure_allowed,
    transition,
    verify_recovery,
)
from ..core.saga import (
    SAGA_AWAITING_APPROVAL,
    SAGA_AWAITING_SYNC,
    SAGA_AWAITING_VERIFICATION,
    SAGA_COMPENSATED,
    SAGA_DONE,
    SAGA_FAILED,
    SAGA_SYNC_PENDING,
    SagaRun,
    run_saga,
)
from ..core.verify2 import verify_incident as verify_incident_advanced
from ..core.remediate import (
    ACTION_AUTO,
    ACTION_HELD,
    ACTION_REFUSED,
    PLAN_ESCALATE_ONLY,
    PLAN_REFUSED,
    PriorAttempt,
    evaluate_gate,
    gate_outcome,
    post_attempt_indicator,
)

VERSION = "0.7.0"
ACTOR_AUTO = "auto-agent"
APPROVER_ROLE = "on-call (sre-demo)"


def _err(status: int, code: str, message: str, detail: str = "") -> HTTPException:
    return HTTPException(
        status_code=status,
        detail={
            "error": code,
            "message": message,
            "detail": detail or message,
        },
    )


def create_app(
    config_path: str | Path = "config.yaml",
    fixtures_dir: str | Path = "fixtures",
    db_path: str | Path = "data/cha-bagan.db",
) -> FastAPI:
    config = load_config(config_path)
    fixtures = FixtureLoader(fixtures_dir)
    store = SqliteStore(db_path)
    project_root = Path(config_path).resolve().parent
    advanced = AdvancedFixtureLoader(Path(fixtures_dir) / "advanced")
    collector = CollectorPipeline(
        config.telemetry, store, project_root=project_root
    )
    # R13 Meta: the platform's own telemetry — its own spans,
    # metrics, logs and worker heartbeat, recorded in the same
    # shared store as the incidents.
    own = OwnTelemetry(store)

    # The worker's heartbeat starts with the app: the dead-man's
    # switch watches for it to stop, and its absence is itself
    # an alert. Its state is in the store, so it survives a
    # restart of the process.
    own.heartbeat(source="worker")

    app = FastAPI(title="CHA-BAGAN OPS AI", version=VERSION)
    _services_cache: dict = {}

    # ------------------------------------------- Part II (R7–R9) helpers

    def _advanced_data(scenario_id: str) -> dict:
        """One advanced fixture (I–Q) or variant, or 404."""
        try:
            return advanced.load_advanced(scenario_id)
        except FixtureError:
            pass
        try:
            raw = advanced.load_variant(f"{scenario_id}.json")
        except FixtureError as exc:
            raise _err(404, "NOT_FOUND", str(exc)) from exc
        return AdvancedFixtureLoader._normalise(
            scenario_id,
            {
                "title": str(raw.get("title", scenario_id)),
                "file": f"variants/{scenario_id}.json",
            },
            raw,
        )

    def _ensure_telemetry(scenario_id: str) -> dict:
        """Ingest an advanced scenario through the Collector
        pipeline (idempotent: re-ingest replaces the same points,
        never duplicates them) and return the backend counts.
        While the Collector is degraded and the scenario is not
        yet stored, the request is refused (503) — the telemetry
        is queued in the outbox and becomes available after
        recovery. A scenario that IS stored keeps serving in
        degraded mode."""
        data = _advanced_data(scenario_id)
        if not store.telemetry_counts(scenario_id)["telemetry_counters"]:
            result = collector.ingest(data)
            if result.get("status") == "queued":
                raise _err(
                    503,
                    "COLLECTOR_DEGRADED",
                    f"telemetry for scenario {scenario_id} is queued "
                    "in the outbox while the Collector is degraded; "
                    "it becomes available after recovery",
                    "The platform keeps serving stored data in "
                    "degraded mode — this scenario simply has none "
                    "stored yet.",
                )
        return store.telemetry_counts(scenario_id)

    def _stored_telemetry(scenario_id: str) -> dict:
        """The advanced scenario as the backends hold it — the
        evaluation and the evidence queries read the backends,
        never the raw fixture file."""
        _ensure_telemetry(scenario_id)
        fixture = _advanced_data(scenario_id)
        return {
            "scenario_id": scenario_id,
            "title": fixture["title"],
            "window": fixture["window"],
            "context": fixture["context"],
            "notes": fixture["notes"],
            "counters": store.get_counters(scenario_id),
            "spans": store.get_spans(scenario_id),
            "logs": store.get_logs(scenario_id),
            "change_events": fixture["change_events"],
        }

    # ------------------------------------------------------- helpers

    def _event(
        entity_id: str,
        event_type: str,
        actor: str,
        note: str,
        data: dict | None = None,
    ) -> None:
        store.record_event(entity_id, event_type, actor, note, data or {})

    def _incident_view(incident_id: str) -> dict:
        incident = store.get_incident(incident_id)
        if incident is None:
            raise _err(404, "NOT_FOUND", f"unknown incident {incident_id!r}")
        return {
            "id": incident["id"],
            "scenario_id": incident["scenario_id"],
            "summary": incident["summary"],
            "severity": incident["severity"],
            "severity_reason": incident["severity_reason"],
            "status": incident["status"],
            "decision_state": incident["decision_state"],
            "attribution": incident["attribution"],
            "blast_radius": incident["blast"],
            "plan": incident["plan"],
            "error_budget": {
                "consumed": incident["error_budget_consumed"],
                "remaining": incident["error_budget_remaining"],
            },
            "failed_verifications": incident["failed_verifications"],
            "previous_incident_id": incident["previous_incident_id"],
            "saga": store.get_saga_run_for_incident(incident_id),
            "verification": store.get_verification(incident_id),
            "created_at": incident["created_at"],
            "updated_at": incident["updated_at"],
            "timezone": {
                "store": config.timezone.store,
                "display": config.timezone.display,
            },
            "history": store.list_history(incident_id),
            "executions": store.list_executions(incident_id),
        }

    def _load_incident(incident_id: str) -> dict:
        incident = store.get_incident(incident_id)
        if incident is None:
            raise _err(
                404,
                "NOT_FOUND",
                f"unknown incident {incident_id!r}",
                "The referenced incident does not exist; it is not "
                "substituted with a valid one.",
            )
        return incident

    def _move(incident_id: str, new_status: str, **fields) -> dict:
        incident = _load_incident(incident_id)
        try:
            transition(incident["status"], new_status)
        except ValueError as exc:
            raise _err(
                409,
                "INVALID_TRANSITION",
                str(exc),
                f"The incident is {incident['status']}; the transition "
                f"to {new_status} is not valid from there. The prior "
                f"state is retained.",
            ) from exc
        return store.update_incident(incident_id, status=new_status, **fields)

    def _action_from_dict(data: dict) -> RemediationAction:
        from ..core.remediate import GateVerdict

        gate = tuple(
            GateVerdict(
                guard=str(v.get("guard", "")),
                verdict=str(v.get("verdict", "")),
                reason=str(v.get("reason", "")),
            )
            for v in data.get("gate") or []
        )
        return RemediationAction(
            id=str(data.get("id", "")),
            ladder_level=str(data.get("ladder_level", "")),
            label=str(data.get("label", "")),
            target=str(data.get("target", "")),
            description=str(data.get("description", "")),
            idempotency=str(data.get("idempotency", "")),
            reversibility=str(data.get("reversibility", "")),
            blast_radius=str(data.get("blast_radius", "")),
            before_value=str(data.get("before_value", "")),
            after_value=str(data.get("after_value", "")),
            note=str(data.get("note", "")),
            gate=gate,
            status=str(data.get("status", "")),
            deciding_guard=data.get("deciding_guard"),
            deciding_reason=str(data.get("deciding_reason", "")),
            idempotency_key=str(data.get("idempotency_key", "")),
            approved=bool(data.get("approved", False)),
            approved_by=str(data.get("approved_by", "")),
        )

    def _prior_attempts(fixture: dict) -> tuple[PriorAttempt, ...]:
        """Remediations already tried for this incident, from the
        fixture's own context (scenario H)."""
        attempt = (fixture.get("context") or {}).get("remediation_attempt")
        if not attempt:
            return ()
        rate, count = post_attempt_indicator(fixture, attempt)
        failed = rate is None or rate > config.slo.allowed_error_rate
        return (
            PriorAttempt(
                action=str(attempt.get("action", "")),
                target=str(attempt.get("target", "")),
                at=str(attempt.get("at", "")),
                applied_value=str(attempt.get("applied_value", "")),
                note=str(attempt.get("note", "")),
                failed=failed,
                post_error_rate=rate,
                post_requests=count,
            ),
        )

    def _prior_attempts_from_incident(incident: dict) -> tuple[PriorAttempt, ...]:
        """Failed attempts for a re-plan: the fixture's own attempt,
        plus every action the platform already executed for this
        incident when its verification failed. Tried actions are
        never re-proposed; actions that were held and never executed
        stay available."""
        fixture = fixtures.load_scenario(incident["scenario_id"])
        attempts = list(_prior_attempts(fixture))
        if incident["failed_verifications"] > 0:
            for execution in store.list_executions(incident["id"]):
                outcome = execution.get("outcome") or {}
                attempts.append(
                    PriorAttempt(
                        action=str(execution.get("action", "")),
                        target=str(execution.get("target", "")),
                        at=str(execution.get("executed_at", "")),
                        applied_value=str(outcome.get("after_value", "")),
                        note=(
                            "the platform's own verification failed "
                            "after this action executed — it is not "
                            "proposed again"
                        ),
                        failed=True,
                    )
                )
        return tuple(attempts)

    def _execute_auto_actions(
        incident_id: str, plan: dict, actor: str, status: str
    ) -> list[dict]:
        """Execute the plan's AUTO actions (never the escalate rung),
        recording each execution and its history event. An action
        that already has a recorded execution is skipped, not
        re-run — its original action_executed event stands. (An
        explicit retry through POST /actions is a replay and IS
        recorded as one.)"""
        executed: list[dict] = []
        for action_data in plan.get("actions", []):
            if action_data.get("ladder_level") == "escalate":
                continue
            if action_data.get("status") != ACTION_AUTO:
                continue
            if store.get_execution(
                incident_id, str(action_data.get("idempotency_key", ""))
            ):
                continue
            action = _action_from_dict(action_data)
            result = execute_action(
                action,
                action.idempotency_key,
                actor,
                store.list_executions(incident_id),
                status,
            )
            if result.status == STATUS_EXECUTED:
                store.record_execution(
                    incident_id,
                    action.idempotency_key,
                    action.id,
                    action.ladder_level,
                    action.target,
                    actor,
                    result.outcome or {},
                )
                _event(
                    incident_id,
                    EVENT_ACTION_EXECUTED,
                    actor,
                    result.reason,
                    {
                        "plan_id": plan.get("id"),
                        "action_id": action.id,
                        "outcome": result.outcome,
                    },
                )
                executed.append(action_data)
            elif result.status == STATUS_REPLAYED:
                store.increment_replay(incident_id, action.idempotency_key)
                _event(
                    incident_id,
                    EVENT_ACTION_REPLAYED,
                    actor,
                    result.reason,
                    {"plan_id": plan.get("id"), "action_id": action.id},
                )
        return executed

    # ---------------------------------------------- R1/R2 (unchanged)

    def ensure_loaded(scenario_id: str) -> dict:
        """Load the fixture into SQLite (idempotent) and compute + persist
        its SLI. Returns the persisted SLI dict."""
        loaded_ids = {s["scenario_id"] for s in store.list_loaded_scenarios()}
        cached = store.get_sli_result(scenario_id)
        if scenario_id in loaded_ids and cached is not None:
            return cached
        try:
            fixture = fixtures.load_scenario(scenario_id)
        except FixtureError as exc:
            raise _err(404, "NOT_FOUND", str(exc)) from exc
        store.load_observations(
            scenario_id, fixture["title"], fixture["file"], fixture["observations"]
        )
        observations = store.get_observations(scenario_id)
        result = compute_sli(
            scenario_id,
            fixture["window_start"],
            fixture["window_end"],
            observations,
            config.exclusions,
        ).to_dict()
        store.save_sli_result(scenario_id, result)
        return result

    def burn_payload(scenario_id: str) -> dict:
        sli = ensure_loaded(scenario_id)
        honest = sli["honest"]
        failed = honest["failed"]
        countable = honest["countable_requests"]
        observed_seconds = sli["window"]["observed_seconds"]
        evaluations = burn_core.evaluate_tiers(
            failed, countable, observed_seconds, config
        )
        budget_total = burn_core.budget_total_failures(config.slo)
        decision = burn_core.page_decision(evaluations)
        return {
            "scenario_id": scenario_id,
            "slo": {
                "service": config.slo.service,
                "objective": config.slo.objective,
                "budget_window_days": config.slo.budget_window_days,
                "allowed_error_rate": config.slo.allowed_error_rate,
            },
            "error_budget": {
                "total_allowed_failures": budget_total,
                "consumed_in_window": failed,
                "consumed_pct_of_budget": burn_core.budget_consumed_pct(
                    failed, budget_total
                ),
                "remaining_after_window": budget_total - failed,
                "note": (
                    "Consumed/remaining are for the observed window only; "
                    "a full 30-day consumption needs 30 days of data."
                ),
            },
            "burn_rates": {
                "raw_5m_burn": burn_core.burn_rate(
                    sli["raw"]["error_rate"], config.slo.objective
                ),
                "honest_5m_burn": burn_core.burn_rate(
                    honest["error_rate"], config.slo.objective
                ),
            },
            "long_window_assumption": {
                "prior": config.long_window_prior,
                "note": config.long_window_note,
                "detail": (
                    "A 5-minute fixture has no long window (errata P1 #5). "
                    "Long windows extend the observed window with a clean "
                    "prior at the configured request rate. "
                    "'rate_held' shows the burn if the observed honest "
                    "error rate continued for the whole long window."
                ),
            },
            "tiers": [ev.to_dict() for ev in evaluations],
            "page_decision": decision,
        }

    def judgement2(scenario_id: str):
        """(Attribution, BlastResult, SliResult, page decision dict)
        for one scenario, via the core."""
        try:
            fixture = fixtures.load_scenario(scenario_id)
        except FixtureError as exc:
            raise _err(404, "NOT_FOUND", str(exc)) from exc
        sli = compute_sli(
            scenario_id,
            fixture["window_start"],
            fixture["window_end"],
            fixture["observations"],
            config.exclusions,
        )
        evaluations = burn_core.evaluate_tiers(
            sli.failed_countable, sli.countable, sli.observed_seconds, config
        )
        decision = burn_core.page_decision(evaluations)
        firing = decision["decision"] == "PAGE"
        result = attribute(fixture)
        blast = assess_blast(
            scenario_id,
            sli,
            fixture["observations"],
            fixture["log_lines"],
            fixture["trace_spans"],
            result,
            page_firing=firing,
            page_threshold=config.tiers[0].threshold,
            allowed_error_rate=config.slo.allowed_error_rate,
        )
        return result, blast, sli, decision

    # ------------------------------------------------- the full chain

    def run_chain(scenario_id: str, actor: str = ACTOR_AUTO) -> dict:
        """Observe → Attribute → Decide → Remediate → Verify, as far
        as the platform can go on its own. One active incident per
        scenario: a second run returns the existing incident instead
        of duplicating it or looping."""
        for existing in store.list_incidents(scenario_id=scenario_id):
            if existing["status"] != STATUS_RESOLVED:
                return _incident_view(existing["id"])
        try:
            fixture = fixtures.load_scenario(scenario_id)
        except FixtureError as exc:
            raise _err(404, "NOT_FOUND", str(exc)) from exc

        # Observe (R1).
        sli = ensure_loaded(scenario_id)
        burn = burn_payload(scenario_id)
        attr, blast, _, decision = judgement2(scenario_id)

        number = store.count_incidents_for_scenario(scenario_id) + 1
        incident_id = f"INC-{scenario_id}-{number:03d}"
        resolved = [
            i
            for i in store.list_incidents(scenario_id=scenario_id)
            if i["status"] == STATUS_RESOLVED
        ]
        budget_total = burn_core.budget_total_failures(config.slo)
        consumed = int(sli["honest"]["failed"])
        incident = {
            "id": incident_id,
            "scenario_id": scenario_id,
            "summary": f"{fixture['title']} — {blast.severity_reason}",
            "severity": blast.severity,
            "severity_reason": blast.severity_reason,
            "status": "DETECTED",
            "decision_state": {
                "attribution": "pending",
                "plan": "pending",
                "verification": "pending",
                "closure": "pending",
            },
            "attribution": {},
            "blast": {},
            "plan": {},
            "error_budget_consumed": consumed,
            "error_budget_remaining": budget_total - consumed,
            "failed_verifications": 0,
            "previous_incident_id": resolved[-1]["id"] if resolved else None,
        }
        store.create_incident(incident)
        # R13 Meta: one own trace for this incident's chain — a
        # span per pipeline stage, timed. The heartbeat is refreshed
        # on every incident run: the worker is alive while it
        # decides.
        trace_id = f"own-{incident_id}"
        clock = StageClock(own, trace_id)
        own.heartbeat(source="worker")
        _event(
            incident_id,
            EVENT_INCIDENT_DETECTED,
            actor,
            f"anomaly detected in scenario {scenario_id} "
            f"({fixture['title']}): honest error rate "
            f"{sli['honest']['error_rate']:.2%}, page decision "
            f"{decision['decision']}",
        )
        _event(
            incident_id,
            EVENT_INDICATOR_COMPUTED,
            actor,
            f"honest SLI {sli['honest']['sli']:.4%} "
            f"({sli['honest']['failed']} failed / "
            f"{sli['honest']['countable_requests']} countable); "
            f"burn {burn['burn_rates']['honest_5m_burn']:.1f}x on the "
            f"5-minute window; error budget consumed {consumed} of "
            f"{budget_total}",
            {"sli": sli, "page_decision": decision},
        )
        clock.mark(
            "observe",
            {
                "scenario_id": scenario_id,
                "honest_sli": round(sli["honest"]["sli"], 4),
                "page_decision": decision["decision"],
            },
        )
        _move(incident_id, "ATTRIBUTING")

        # Attribute (R2) + blast radius (R3).
        own.reasoning(
            trace_id,
            adapter="rules",
            input_digest=f"{scenario_id}:{attr.status}",
            attributes={
                "status": attr.status,
                "mechanism": attr.mechanism,
            },
        )
        if attr.status == "NEEDS_REVIEW":
            store.update_incident(
                incident_id,
                attribution=attr.to_dict(),
                blast=blast.to_dict(),
            )
            _event(
                incident_id,
                EVENT_CAUSE_DECLINED,
                actor,
                attr.reason,
                {"missing": list(attr.missing)},
            )
            clock.mark(
                "attribute",
                {"status": "NEEDS_REVIEW", "mechanism": attr.mechanism},
            )
            _move(incident_id, STATUS_NEEDS_REVIEW)
            return _incident_view(incident_id)
        store.update_incident(
            incident_id,
            attribution=attr.to_dict(),
            blast=blast.to_dict(),
        )
        _event(
            incident_id,
            EVENT_CAUSE_ATTRIBUTED,
            actor,
            attr.reason,
            {
                "object": attr.to_dict()["object"],
                "change_event": attr.to_dict()["change_event"],
                "evidence": attr.to_dict()["evidence"],
                "ruled_out": attr.to_dict()["ruled_out"],
            },
        )
        _event(
            incident_id,
            EVENT_SEVERITY_CHANGED,
            actor,
            f"severity {blast.severity}: {blast.severity_reason}",
        )
        clock.mark(
            "attribute",
            {
                "status": "ATTRIBUTED",
                "mechanism": attr.mechanism,
                "object": attr.to_dict()["object"],
            },
        )
        _move(incident_id, "ATTRIBUTED")
        _move(incident_id, STATUS_PLANNING)

        # Decide (R4): ladder plan + safety gate.
        priors = _prior_attempts(fixture)
        plan = build_plan(
            f"PLAN-{incident_id}",
            incident_id,
            attr,
            blast,
            fixture,
            config,
            priors,
        )
        store.update_incident(incident_id, plan=plan.to_dict())
        _event(
            incident_id,
            EVENT_PLAN_PROPOSED,
            actor,
            f"plan {plan.id}: "
            + ", ".join(
                f"{a.ladder_level} ({a.status})" for a in plan.actions
            ),
            {"plan": plan.to_dict()},
        )
        clock.mark(
            "decide",
            {
                "plan_id": plan.id,
                "approval_state": plan.approval_state,
                "actions": len(plan.actions),
            },
        )

        # Remediate (R5): a refused or escalate-only plan stops here.
        if plan.escalate:
            for action in plan.actions:
                if action.status == ACTION_REFUSED:
                    _event(
                        incident_id,
                        EVENT_ACTION_REFUSED,
                        actor,
                        action.deciding_reason,
                        {"plan_id": plan.id, "action_id": action.id},
                    )
            clock.mark("remediate", {"escalated": True})
            _move(incident_id, "ESCALATED")
            _event(
                incident_id,
                EVENT_INCIDENT_ESCALATED,
                actor,
                plan.escalate_reason,
                {"evidence_bundle": list(plan.evidence_bundle)},
            )
            return _incident_view(incident_id)

        executed = _execute_auto_actions(
            incident_id, plan.to_dict(), actor, STATUS_PLANNING
        )
        clock.mark(
            "remediate",
            {
                "executed": len(executed),
                "held": len(
                    [
                        a
                        for a in plan.actions
                        if a.ladder_level != "escalate"
                        and a.status == ACTION_HELD
                    ]
                ),
            },
        )
        held = [
            a
            for a in plan.actions
            if a.ladder_level != "escalate" and a.status == ACTION_HELD
        ]
        if held:
            _move(incident_id, STATUS_AWAITING_APPROVAL)
            _event(
                incident_id,
                EVENT_APPROVAL_REQUESTED,
                actor,
                "approval required for: "
                + ", ".join(
                    f"{a.ladder_level} ({a.deciding_reason})" for a in held
                ),
                {
                    "plan_id": plan.id,
                    "actions": [a.id for a in held],
                    "approver_role": APPROVER_ROLE,
                },
            )
        else:
            _move(incident_id, STATUS_EXECUTING)
            _move(incident_id, STATUS_VERIFYING)
        return _incident_view(incident_id)

    # ------------------------------------------- Part II (R10–R12) helpers

    def _candidate_from_dict(data: dict) -> Candidate:
        return Candidate(
            source=str(data.get("source", "")),
            id=str(data.get("id", "")),
            object=str(data.get("object", "")),
            field=str(data.get("field", "") or ""),
            previous=str(data.get("previous", "") or ""),
            current=str(data.get("current", "") or ""),
            author=str(data.get("author", "") or ""),
            merged_by=str(data.get("merged_by", "") or ""),
            signed=data.get("signed"),
            at=str(data.get("at", "")),
            message=str(data.get("message", "") or ""),
            is_revert=bool(data.get("is_revert")),
            is_emergency=bool(data.get("is_emergency")),
        )

    def _saga_from_dict(data: dict) -> SagaRun:
        from ..core.saga import RevertDiff, RevertPR, SagaStep
        from ..core.verify2 import (
            CauseCheck,
            SymptomCheck,
            Verification,
        )

        pr = None
        if data.get("pr"):
            p = data["pr"]
            d = p["diff"]
            pr = RevertPR(
                id=p["id"],
                title=p["title"],
                diff=RevertDiff(
                    object=d["object"],
                    field=d["field"],
                    from_value=d["from_value"],
                    to_value=d["to_value"],
                    target_sha=d["target_sha"],
                    preserves=list(d.get("preserves", [])),
                    conflicts=list(d.get("conflicts", [])),
                ),
                status=p.get("status", "open"),
                approved_by=p.get("approved_by", ""),
                merge_revision=p.get("merge_revision", ""),
                ci_checks=list(p.get("ci_checks", [])),
            )
        verification = None
        if data.get("verification"):
            v = data["verification"]
            c = v["cause_removed"]
            s = v["symptom_resolved"]
            verification = Verification(
                scenario_id=v.get("scenario_id", ""),
                revert_at=v.get("revert_at", ""),
                hold_minutes=int(v.get("hold_minutes", 15)),
                hold_until=v.get("hold_until", ""),
                cause=CauseCheck(
                    removed=bool(c.get("removed")),
                    config_ok=bool(c.get("config_ok")),
                    sync_ok=bool(c.get("sync_ok")),
                    metric_ok=c.get("metric_ok"),
                    evidence=list(c.get("evidence", [])),
                    detail=c.get("detail", ""),
                ),
                symptom=SymptomCheck(
                    resolved=bool(s.get("resolved")),
                    pending=bool(s.get("pending")),
                    error_rate=s.get("error_rate"),
                    errors=int(s.get("errors", 0)),
                    requests=int(s.get("requests", 0)),
                    hold_until=s.get("hold_until", ""),
                    detail=s.get("detail", ""),
                ),
                status=v.get("status", ""),
                held_steps=list(v.get("held_steps", [])),
                close_allowed=bool(v.get("close_allowed")),
                detail=v.get("detail", ""),
            )
        return SagaRun(
            id=data["id"],
            incident_id=data["incident_id"],
            scenario_id=data.get("scenario_id", ""),
            object=data.get("object", ""),
            field=data.get("field", ""),
            status=data.get("status", "running"),
            steps=[
                SagaStep(
                    name=s["name"],
                    status=s.get("status", "pending"),
                    detail=s.get("detail", ""),
                    compensation=s.get("compensation", ""),
                    compensated=bool(s.get("compensated")),
                )
                for s in data.get("steps", [])
            ],
            pr=pr,
            already_applied=bool(data.get("already_applied")),
            already_applied_detail=data.get("already_applied_detail", ""),
            self_heal_prediction=data.get("self_heal_prediction"),
            verification=verification,
            escalated=bool(data.get("escalated")),
            escalation_reason=data.get("escalation_reason", ""),
            compensations=list(data.get("compensations", [])),
        )

    def _save_saga(run: SagaRun) -> None:
        """Persist a saga run and its PR / verification, so a
        restart resumes the saga where it stopped."""
        store.save_saga_run(run.to_dict())
        if run.pr is not None:
            pr_dict = dict(run.pr.to_dict())
            pr_dict["incident_id"] = run.incident_id
            store.save_revert_pr(pr_dict)
        if run.verification is not None:
            store.save_verification(
                run.incident_id, run.verification.to_dict()
            )

    def _walk(incident_id: str, target: str) -> None:
        """Walk the incident to `target` through the legal
        transitions (BFS over the Section 9 state machine). A
        target that is unreachable from the current status is
        left alone — the incident keeps its prior state."""
        incident = _load_incident(incident_id)
        current = incident["status"]
        if current == target:
            return
        # BFS for the shortest legal path.
        queue: list[tuple[str, list[str]]] = [(current, [])]
        seen = {current}
        path: list[str] | None = None
        while queue:
            node, trail = queue.pop(0)
            for nxt in TRANSITIONS.get(node, ()):
                if nxt in seen:
                    continue
                if nxt == target:
                    path = trail + [nxt]
                    queue.clear()
                    break
                seen.add(nxt)
                queue.append((nxt, trail + [nxt]))
            if path is not None:
                break
        if path is None:
            return
        for step in path:
            _move(incident_id, step)

    def _sync_incident_to_saga(incident_id: str, run: SagaRun) -> None:
        """Mirror the saga's progress on the incident lifecycle:
        the PR waiting for approval is AWAITING_APPROVAL, a merged
        PR is EXECUTING, a finished verification is VERIFYING, a
        compensated/failed saga is ESCALATED."""
        if run.status == SAGA_AWAITING_APPROVAL:
            _walk(incident_id, STATUS_PLANNING)
            _walk(incident_id, STATUS_AWAITING_APPROVAL)
        elif run.status in (
            SAGA_AWAITING_SYNC,
            SAGA_SYNC_PENDING,
            SAGA_AWAITING_VERIFICATION,
        ):
            _walk(incident_id, STATUS_PLANNING)
            _walk(incident_id, STATUS_AWAITING_APPROVAL)
            _walk(incident_id, STATUS_EXECUTING)
        elif run.status == SAGA_DONE:
            _walk(incident_id, STATUS_PLANNING)
            _walk(incident_id, STATUS_AWAITING_APPROVAL)
            _walk(incident_id, STATUS_EXECUTING)
            _walk(incident_id, STATUS_VERIFYING)
        elif run.status in (SAGA_COMPENSATED, SAGA_FAILED):
            _walk(incident_id, STATUS_PLANNING)
            _walk(incident_id, STATUS_ESCALATED)

    def run_advanced_chain(scenario_id: str, actor: str = ACTOR_AUTO) -> dict:
        """Observe (R8) → Attribute (R10) for an advanced scenario
        (I–Q) or variant. One active incident per scenario. The
        severity comes from the measured impact (R3): a supported
        attribution (a real failure signal) is SEV-2, a latent
        correlated cause with no failure in the window is SEV-3,
        and a declined attribution is UNATTRIBUTED. The 72h page
        decision is recorded in the severity reason — it informs,
        but does not decide, the severity."""
        for existing in store.list_incidents(scenario_id=scenario_id):
            if existing["status"] != STATUS_RESOLVED:
                return _incident_view(existing["id"])
        data = _stored_telemetry(scenario_id)
        result72 = evaluate_72h(data, config)
        # R14 Learn: corrections recorded earlier for this scenario
        # are applied to the ranking before the threshold is judged.
        corrections = store.list_corrections(
            scenario_id=scenario_id, field="attribution"
        )
        attr = attribute_advanced(data, corrections=tuple(corrections))

        number = store.count_incidents_for_scenario(scenario_id) + 1
        incident_id = f"INC-{scenario_id}-{number:03d}"
        resolved = [
            i
            for i in store.list_incidents(scenario_id=scenario_id)
            if i["status"] == STATUS_RESOLVED
        ]
        page = result72.page_decision
        if attr.status == STATUS_NEEDS_REVIEW:
            severity = "UNATTRIBUTED"
            severity_reason = (
                f"attribution declined: {attr.reason}; 72h page "
                f"decision {page.get('decision', '')}"
            )
        elif attr.strength == "supported":
            # R3: severity comes from the measured impact, not the
            # page decision alone. A 30-minute spike does not page
            # the 72h ladder (Tier 1 needs 14.4x over a full hour),
            # but the failure signal is real and ongoing — SEV-2.
            severity = "SEV-2"
            severity_reason = (
                f"failure signal present ({attr.mechanism}); 72h "
                f"page decision {page.get('decision', '')} "
                f"({page.get('reason', '')}); {attr.reason}"
            )
        else:
            # Correlated only: a latent risk with no failure signal
            # in the window (scenario J) — SEV-3.
            severity = "SEV-3"
            severity_reason = (
                f"no failure signal in the window (correlated "
                f"cause only); 72h page decision "
                f"{page.get('decision', '')}; {attr.reason}"
            )
        incident = {
            "id": incident_id,
            "scenario_id": scenario_id,
            "summary": (
                f"{data['title']} — "
                f"{attr.mechanism or 'no failure signal'}: "
                f"{attr.reason}"
            ),
            "severity": severity,
            "severity_reason": severity_reason,
            "status": STATUS_DETECTED,
            "decision_state": {
                "attribution": "pending",
                "plan": "pending",
                "verification": "pending",
                "closure": "pending",
            },
            "attribution": attr.to_dict(),
            "blast": {},
            "plan": {},
            "error_budget_consumed": int(
                result72.to_dict()["overall"]["total_errors"]
            ),
            "error_budget_remaining": max(
                0,
                burn_core.budget_total_failures(config.slo)
                - int(result72.to_dict()["overall"]["total_errors"]),
            ),
            "failed_verifications": 0,
            "previous_incident_id": resolved[-1]["id"] if resolved else None,
        }
        store.create_incident(incident)
        # R13 Meta: one own trace for this advanced chain — a span
        # per pipeline stage, timed; the worker heartbeat refreshes
        # on every incident run.
        trace_id = f"own-{incident_id}"
        clock = StageClock(own, trace_id)
        own.heartbeat(source="worker")
        _event(
            incident_id,
            EVENT_INCIDENT_DETECTED,
            actor,
            f"anomaly detected in advanced scenario {scenario_id} "
            f"({data['title']}): 72h page decision "
            f"{page.get('decision', '')}",
        )
        _event(
            incident_id,
            EVENT_INDICATOR_COMPUTED,
            actor,
            f"72h evaluation: overall error rate "
            f"{result72.to_dict()['overall']['error_rate']:.2%} "
            f"({result72.to_dict()['overall']['total_errors']} errors / "
            f"{result72.to_dict()['overall']['total_requests']} requests); "
            f"page decision {page.get('decision', '')}",
            {"slo72": result72.to_dict(), "page_decision": page},
        )
        clock.mark(
            "observe",
            {
                "scenario_id": scenario_id,
                "page_decision": page.get("decision", ""),
            },
        )
        _move(incident_id, "ATTRIBUTING")
        own.reasoning(
            trace_id,
            adapter="rules",
            input_digest=f"{scenario_id}:{attr.status}",
            attributes={
                "status": attr.status,
                "mechanism": attr.mechanism,
                "correction_applied": attr.correction_applied,
            },
        )
        if attr.status == STATUS_NEEDS_REVIEW:
            _event(
                incident_id,
                EVENT_CAUSE_DECLINED,
                actor,
                attr.reason,
                {"missing": list(attr.missing)},
            )
            clock.mark(
                "attribute",
                {"status": "NEEDS_REVIEW", "mechanism": attr.mechanism},
            )
            _move(incident_id, STATUS_NEEDS_REVIEW)
            return _incident_view(incident_id)
        _event(
            incident_id,
            EVENT_CAUSE_ATTRIBUTED,
            actor,
            attr.reason,
            {
                "mechanism": attr.mechanism,
                "strength": attr.strength,
                "top_candidate": (
                    attr.top_candidate.to_dict()
                    if attr.top_candidate
                    else None
                ),
                "dependency": attr.dependency,
                "exonerations": attr.exonerations,
                "discriminator": attr.discriminator,
            },
        )
        _event(
            incident_id,
            EVENT_SEVERITY_CHANGED,
            actor,
            f"severity {severity}: {severity_reason}",
        )
        clock.mark(
            "attribute",
            {
                "status": "ATTRIBUTED",
                "mechanism": attr.mechanism,
                "correction_applied": attr.correction_applied,
                "top_candidate": (
                    attr.top_candidate.id if attr.top_candidate else None
                ),
            },
        )
        _move(incident_id, STATUS_ATTRIBUTED)
        return _incident_view(incident_id)

    def _service_directory() -> dict:
        """The service directory, from the fixtures' own context
        (union across A–H, cached)."""
        if _services_cache.get("services"):
            return _services_cache
        services: dict[str, dict] = {}
        edge_path: list = []
        for meta in fixtures.list_scenarios():
            try:
                fixture = fixtures.load_scenario(meta["id"])
            except FixtureError:
                continue
            context = fixture.get("context") or {}
            for service in context.get("services") or []:
                services[str(service.get("id", ""))] = {
                    "id": str(service.get("id", "")),
                    "owner": str(service.get("owner", "")),
                    "edge_path": bool(service.get("edge_path", False)),
                }
            if not edge_path and context.get("edge_path"):
                edge_path = list(context["edge_path"])
        result = {"services": list(services.values()), "edge_path": edge_path}
        _services_cache.update(result)
        return result

    # ------------------------------------------------- R13/R14 helpers

    def _decision_latencies() -> list[float]:
        """DETECTED → attributed/declined latency per incident, in
        seconds — the own SLO's decision-latency sample."""
        latencies: list[float] = []
        for incident in store.list_incidents():
            events = store.list_history(incident["id"])
            detected = next(
                (
                    parse_ts(str(event.get("timestamp", "")))
                    for event in events
                    if event["event_type"] == EVENT_INCIDENT_DETECTED
                ),
                None,
            )
            decided = next(
                (
                    parse_ts(str(event.get("timestamp", "")))
                    for event in events
                    if event["event_type"]
                    in (EVENT_CAUSE_ATTRIBUTED, EVENT_CAUSE_DECLINED)
                ),
                None,
            )
            if detected is not None and decided is not None:
                latencies.append((decided - detected).total_seconds())
        return latencies

    def _prior_alert(alert_id: str, name: str) -> AlertState | None:
        stored = store.get_alert_state(alert_id)
        return (
            AlertState.from_dict(alert_id, name, stored)
            if stored
            else None
        )

    def _alerts_now(now: datetime | None = None) -> list[dict]:
        """Evaluate the three Section 14B alerts (R13) from the
        store and persist their transitions. One evaluation is one
        step of each alert's state machine: a condition must hold
        for the whole observation window to fire, and be absent
        for the whole recovery window to clear."""
        now_dt = now or datetime.now(timezone.utc)

        # (1) Page burn: an ACTIVE incident whose recorded page
        # decision is PAGE. The burn has been ongoing since the
        # earliest such incident was detected.
        page_evidence: list[dict] = []
        page_since: datetime | None = None
        for event in store.list_recent_history(limit=5000):
            if event["event_type"] != EVENT_INDICATOR_COMPUTED:
                continue
            decision = (event.get("data") or {}).get("page_decision") or {}
            if decision.get("decision") != "PAGE":
                continue
            incident = store.get_incident(event["entity_id"])
            if incident is None or incident["status"] == STATUS_RESOLVED:
                continue
            at = parse_ts(str(event.get("timestamp", "")))
            if at is None:
                continue
            page_evidence.append(
                {
                    "incident_id": event["entity_id"],
                    "scenario_id": incident["scenario_id"],
                    "page_decision": decision,
                    "at": event["timestamp"],
                }
            )
            if page_since is None or at < page_since:
                page_since = at
        page_state = evaluate_page_burn(
            bool(page_evidence),
            _prior_alert(ALERT_PAGE_BURN, config.alerts.page_burn.name),
            now_dt,
            config.alerts.page_burn.observation_window_seconds,
            config.alerts.page_burn.recovery_window_seconds,
            evidence=page_evidence,
            condition_since=page_since,
        )
        store.save_alert_state(page_state.to_dict())

        # (2) Worker stall / queue age: the last heartbeat and the
        # oldest queued item. The stall began at the last beat.
        rule_stall = config.alerts.worker_stall
        last_beat = own.last_heartbeat("worker")
        last_dt = parse_ts(last_beat) if last_beat else None
        heartbeat_age = (
            (now_dt - last_dt).total_seconds() if last_dt else None
        )
        queue_times = [
            parsed
            for parsed in (
                parse_ts(str(item.get("queued_at", "")))
                for item in store.outbox_list()
            )
            if parsed is not None
        ]
        oldest_queued = min(queue_times) if queue_times else None
        queue_age = (
            (now_dt - oldest_queued).total_seconds()
            if oldest_queued
            else None
        )
        stall_since = None
        if last_dt is not None and (
            heartbeat_age is not None
            and heartbeat_age > rule_stall.worker_stall_seconds
        ):
            stall_since = last_dt
        if oldest_queued is not None and (
            queue_age is not None
            and queue_age > rule_stall.queue_age_threshold_seconds
        ):
            if stall_since is None or oldest_queued < stall_since:
                stall_since = oldest_queued
        stall_state = evaluate_worker_stall(
            heartbeat_age,
            queue_age,
            rule_stall.worker_stall_seconds,
            rule_stall.queue_age_threshold_seconds,
            armed=last_dt is not None,
            prior=_prior_alert(
                ALERT_WORKER_STALL, config.alerts.worker_stall.name
            ),
            now=now_dt,
            observation_window_s=rule_stall.observation_window_seconds,
            recovery_window_s=rule_stall.recovery_window_seconds,
            condition_since=stall_since,
        )
        store.save_alert_state(stall_state.to_dict())

        # (3) Self-heal revert: a self-heal refusal recorded in
        # the history (a controller reverting a platform action).
        revert_times: list[datetime] = []
        for event in store.list_recent_history(limit=5000):
            if event["event_type"] not in (
                EVENT_ACTION_REFUSED,
                EVENT_INCIDENT_ESCALATED,
            ):
                continue
            if "self-heal" not in str(event.get("note", "") or "").lower():
                continue
            at = parse_ts(str(event.get("timestamp", "")))
            if at is not None:
                revert_times.append(at)
        heal_state = evaluate_self_heal(
            revert_times,
            _prior_alert(
                ALERT_SELF_HEAL, config.alerts.self_heal_revert.name
            ),
            now_dt,
            config.alerts.self_heal_revert.observation_window_seconds,
            config.alerts.self_heal_revert.recovery_window_seconds,
        )
        store.save_alert_state(heal_state.to_dict())

        return [
            page_state.to_dict(),
            stall_state.to_dict(),
            heal_state.to_dict(),
        ]

    def _existing_ids_by_scenario() -> dict[str, set[str]]:
        """Every evidence/change-event ID that exists, per
        scenario — the R14 evidence-validity check resolves
        cited IDs against these, never against a hidden answer
        key."""
        existing: dict[str, set[str]] = {}
        for meta in fixtures.list_scenarios():
            sid = meta["id"]
            try:
                fixture = fixtures.load_scenario(sid)
            except FixtureError:
                continue
            ids: set[str] = set()
            for series in fixture.get("metric_series", []) or []:
                ids.add(str(series.get("id", "")))
            for line in fixture.get("log_lines", []) or []:
                ids.add(str(line.get("id", "")))
            for span in fixture.get("trace_spans", []) or []:
                ids.add(str(span.get("id", "")))
            for rev in fixture.get("config_revisions", []) or []:
                ids.add(str(rev.get("sha", "")))
                ids.add(str(rev.get("commit_sha", "")))
                ids.add(str(rev.get("id", "")))
            existing[sid] = {i for i in ids if i}
        for meta in advanced.list_scenarios():
            sid = meta["id"]
            try:
                data = advanced.load_advanced(sid)
            except FixtureError:
                continue
            ids = set()
            for span in data.get("spans", []) or []:
                ids.add(str(span.get("span_id", "")))
                ids.add(str(span.get("trace_id", "")))
            for log in data.get("logs", []) or []:
                ids.add(str(log.get("id", "")))
            for event in data.get("change_events", []) or []:
                for key in ("sha", "revision", "resource", "flag", "app"):
                    if event.get(key):
                        ids.add(str(event[key]))
            existing[sid] = {i for i in ids if i}
        return existing

    def _cited_evidence(attribution: dict) -> list[str]:
        """The evidence IDs one attribution cites (links +
        change event + top candidate)."""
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
        return [c for c in cited if c]

    # ------------------------------------------------------- endpoints

    # --------------------------------- Part II (R15–R17) bounded agent

    _agent_kill_switch = {"pressed": False}
    _agent_autonomy_override: dict[str, str] = {}
    _agent_default_autonomy: dict[str, str] = {}

    def _agent_scenario_data(scenario_id: str) -> tuple[dict, list[dict], bool]:
        """Telemetry backends + change events for one scenario.
        Advanced scenarios (I–Q) read the Collector backends;
        baseline scenarios (A–H) read the fixture's own
        observations, trace spans, log lines and config revisions."""
        advanced_ids = {s["id"] for s in advanced.list_scenarios()} | {
            name[:-5] for name in advanced.list_variants()
        }
        if scenario_id in advanced_ids:
            data = _stored_telemetry(scenario_id)
            return data, list(data.get("change_events") or []), True
        fixture = fixtures.load_scenario(scenario_id)
        return (
            {
                "scenario_id": scenario_id,
                "title": fixture.get("title", scenario_id),
                "window": fixture.get("window", {}),
                "context": fixture.get("context", {}),
                "counters": [],
                "spans": list(fixture.get("trace_spans") or []),
                "logs": list(fixture.get("log_lines") or []),
                "change_events": list(fixture.get("config_revisions") or []),
            },
            list(fixture.get("config_revisions") or []),
            False,
        )

    def _baseline_counters(scenario_id: str) -> list[CounterSeries]:
        """Baseline observations as per-minute cumulative counter
        series (the adapter translation the Collector's transform
        processor does for advanced fixtures): total requests and
        the overflow (UO) failures, so the agent's PromQL queries
        return real numbers for A–H too."""
        observations = store.get_observations(scenario_id)
        if not observations:
            return []
        minutes = max(1, (max(o["timestamp"] for o in observations) // 60) + 1)
        total = [0] * minutes
        overflow = [0] * minutes
        for obs in observations:
            minute = min(obs["timestamp"] // 60, minutes - 1)
            total[minute] += 1
            if obs["outcome"] == "fail":
                overflow[minute] += 1

        def cumulative(values: list[int]) -> list[int]:
            out: list[int] = []
            running = 0
            for value in values:
                running += value
                out.append(running)
            return out

        return [
            CounterSeries(
                name="istio_requests_total",
                labels={
                    "destination_service": "payments-api",
                    "response_flags": "-",
                },
                type="counter",
                values=cumulative(total),
            ),
            CounterSeries(
                name="istio_requests_total",
                labels={
                    "destination_service": "ledger-service",
                    "response_flags": "UO",
                },
                type="counter",
                values=cumulative(overflow),
            ),
        ]

    def _agent_context(incident_id: str) -> dict:
        """What the reasoning adapters see for one incident: the
        stored attribution, the evidence IDs that exist, the change
        events, and the prior actions this hour (budget input)."""
        incident = _load_incident(incident_id)
        scenario_id = incident["scenario_id"]
        data, changes, is_advanced = _agent_scenario_data(scenario_id)
        ids = _existing_ids_by_scenario().get(scenario_id, set())
        return {
            "incident_id": incident_id,
            "scenario_id": scenario_id,
            "attribution": incident.get("attribution") or {},
            "evidence_ids": sorted(ids),
            "change_events": changes,
            "prior_actions_in_hour": len(store.list_executions(incident_id)),
            "data": data,
            "is_advanced": is_advanced,
            "plan": incident.get("plan") or {},
        }

    def _agent_counters(scenario_id: str, data: dict) -> list[CounterSeries]:
        if data.get("counters"):
            return [
                CounterSeries(
                    name=str(c.get("name", "")),
                    labels=dict(c.get("labels", {}) or {}),
                    type=str(c.get("type", "counter")),
                    values=list(c.get("values", [])),
                )
                for c in data["counters"]
            ]
        return _baseline_counters(scenario_id)

    def _change_event_dict(event: dict) -> dict:
        """One change event in the shape the tools return: the
        revision id, the object + field + old/new values, author,
        message and time — the same fields for Git commits,
        configmap patches and flag flips (R10, four sources)."""
        return {
            "id": str(
                event.get("id")
                or event.get("sha")
                or event.get("revision")
                or ""
            ),
            "source": str(event.get("source", "git")),
            "object": str(event.get("object_name") or event.get("object", "")),
            "field": str(event.get("field", "")),
            "previous_value": str(
                event.get("previous_value", event.get("old_value", ""))
            ),
            "current_value": str(
                event.get("current_value", event.get("new_value", ""))
            ),
            "author": str(event.get("author", "")),
            "message": str(event.get("message", "")),
            "timestamp": str(
                event.get("committed_at", event.get("timestamp", ""))
            ),
        }

    def _attribution_match(incident: dict, arguments: dict) -> dict:
        """Check a proposed attribution against the incident's
        stored attribution AND against the real change events.
        A proposal that names a change event that does not exist,
        or values that do not match it, is not accepted — the
        agent records the mismatch instead of acting on it."""
        attribution = incident.get("attribution") or {}
        top = attribution.get("top_candidate") or {}
        obj = attribution.get("object") or {}
        # The advanced ranking names the candidate with
        # object/field/previous/current/id; the baseline
        # attribution names it with object.{name,field,old_value,
        # new_value} + change_event.id. Both shapes are accepted.
        stored = {
            "object": str(
                top.get("object_name") or top.get("object") or obj.get("name", "")
            ),
            "field": str(top.get("field") or obj.get("field", "")),
            "previous_value": str(
                top.get("previous_value")
                or top.get("previous")
                or obj.get("old_value", "")
            ),
            "current_value": str(
                top.get("current_value")
                or top.get("current")
                or obj.get("new_value", "")
            ),
            "change_event": str(
                top.get("change_event")
                or top.get("id")
                or (attribution.get("change_event") or {}).get("id", "")
                or ""
            ),
        }
        proposed = {
            "object": str(arguments.get("object", "")),
            "field": str(arguments.get("field", "")),
            "previous_value": str(arguments.get("previous_value", "")),
            "current_value": str(arguments.get("current_value", "")),
            "change_event": str(arguments.get("change_event", "")),
        }
        _, changes, _ = _agent_scenario_data(incident["scenario_id"])
        event = next(
            (
                _change_event_dict(c)
                for c in changes
                if proposed["change_event"]
                and proposed["change_event"]
                in (
                    str(c.get("id", "")),
                    str(c.get("sha", "")),
                    str(c.get("revision", "")),
                )
            ),
            None,
        )
        matches_stored = all(
            not proposed[key] or proposed[key] == stored[key]
            for key in proposed
        )
        matches_event = (
            event is not None
            and (not proposed["object"] or proposed["object"] == event["object"])
            and (not proposed["field"] or proposed["field"] == event["field"])
            and (
                not proposed["previous_value"]
                or proposed["previous_value"] == event["previous_value"]
            )
            and (
                not proposed["current_value"]
                or proposed["current_value"] == event["current_value"]
            )
        )
        accepted = event is not None and matches_event
        return {
            "accepted": accepted,
            "matches_stored_attribution": matches_stored,
            "matches_change_event": matches_event,
            "change_event": event,
            "stored": stored,
            "proposed": proposed,
            "reason": (
                "proposal matches the change event and the stored attribution"
                if accepted
                else (
                    "change event does not exist"
                    if event is None
                    else "proposed values do not match the change event"
                )
            ),
        }

    def _start_revert_pr(incident_id: str, actor: str) -> tuple[dict, bool]:
        """R11: open the field-level revert PR for the incident's
        attributed cause and start the saga (safety chain + PR).
        Returns (run dict, existing). Idempotent: a second call
        returns the existing saga run."""
        incident = _load_incident(incident_id)
        existing = store.get_saga_run_for_incident(incident_id)
        if existing is not None:
            view = dict(existing)
            view["existing"] = True
            return view, True
        attribution = incident["attribution"] or {}
        top = attribution.get("top_candidate")
        if not top:
            raise _err(
                409,
                "INVALID_TRANSITION",
                "no attributed cause to revert: the incident's "
                "attribution has no top candidate",
                f"The incident is {incident['status']} with "
                f"attribution status {attribution.get('status', '')}.",
            )
        candidate = _candidate_from_dict(top)
        data = _stored_telemetry(incident["scenario_id"])
        run = run_saga(
            data,
            candidate,
            attribution.get("mechanism"),
            config,
            incident_id,
        )
        _save_saga(run)
        _event(
            incident_id,
            EVENT_PLAN_PROPOSED,
            actor,
            (
                f"revert PR proposed: {run.pr.title}"
                if run.pr is not None
                else f"revert already applied: {run.already_applied_detail}"
            ),
            {"saga": run.to_dict()},
        )
        if run.status == SAGA_AWAITING_APPROVAL:
            _event(
                incident_id,
                EVENT_APPROVAL_REQUESTED,
                actor,
                "approval required before the revert PR merges",
                {"saga_id": run.id, "approver_role": APPROVER_ROLE},
            )
        if run.escalated:
            _event(
                incident_id,
                EVENT_INCIDENT_ESCALATED,
                actor,
                run.escalation_reason,
                {"saga": run.to_dict()},
            )
        _sync_incident_to_saga(incident_id, run)
        view = run.to_dict()
        view["existing"] = False
        return view, False

    def _agent_execute(incident_id: str, tool: str, arguments: dict) -> dict:
        """The typed tools the bounded agent may call (R15). The
        agent never writes state directly: writes go through the
        same paths the operator uses (the saga, the idempotent
        executor), with their own idempotency keys and safety
        gates. A dry-run write returns what WOULD happen and
        changes nothing."""
        incident = _load_incident(incident_id)
        scenario_id = incident["scenario_id"]
        data, changes, is_advanced = _agent_scenario_data(scenario_id)

        if tool in ("query_metrics", "query_logs"):
            query = str(arguments.get("query", ""))
            if not query:
                return {"error": "invalid_input", "detail": "field 'query' is required"}
            counters = _agent_counters(scenario_id, data)
            try:
                result = run_query(
                    query,
                    counters,
                    list(data.get("spans") or []),
                    list(data.get("logs") or []),
                ).to_dict()
            except QueryError as exc:
                return {"error": "query_error", "detail": str(exc)}
            return {"tool": tool, "query": query, "result": result}

        if tool == "get_trace":
            trace_id = str(arguments.get("trace_id", ""))
            spans = [
                s
                for s in (data.get("spans") or [])
                if str(s.get("trace_id", "")) == trace_id
            ]
            logs = [
                log
                for log in (data.get("logs") or [])
                if str(log.get("trace_id", "")) == trace_id
            ]
            if not spans and not logs:
                return {
                    "tool": tool,
                    "trace_id": trace_id,
                    "gap": (
                        f"no span or log with trace_id {trace_id!r} "
                        "in the stored backends"
                    ),
                }
            return {
                "tool": tool,
                "trace_id": trace_id,
                "spans": spans,
                "logs": logs,
            }

        if tool == "list_changes":
            return {
                "tool": tool,
                "change_events": [_change_event_dict(c) for c in changes],
                "sources_searched": ["git", "gitops", "k8s_audit", "feature_flags"],
            }

        if tool == "get_revision":
            revision = str(arguments.get("revision", ""))
            found = next(
                (
                    c
                    for c in changes
                    if revision
                    in (
                        str(c.get("id", "")),
                        str(c.get("sha", "")),
                        str(c.get("revision", "")),
                    )
                ),
                None,
            )
            if found is None:
                return {
                    "tool": tool,
                    "revision": revision,
                    "gap": f"no change event {revision!r}",
                }
            return {
                "tool": tool,
                "revision": revision,
                "change_event": _change_event_dict(found),
            }

        if tool == "propose_attribution":
            return {
                "tool": tool,
                **_attribution_match(incident, arguments),
            }

        if tool == "propose_plan":
            plan = incident.get("plan") or {}
            if plan:
                return {"tool": tool, "plan": plan, "source": "stored"}
            if is_advanced:
                return {
                    "tool": tool,
                    "gap": (
                        "advanced incidents remediate through the "
                        "revert saga (open_revert_pr), not a ladder plan"
                    ),
                }
            fixture = fixtures.load_scenario(scenario_id)
            attr, blast, _, _ = judgement2(scenario_id)
            priors = _prior_attempts_from_incident(incident)
            built = build_plan(
                f"PLAN-{incident_id}-agent",
                incident_id,
                attr,
                blast,
                fixture,
                config,
                priors,
            )
            return {
                "tool": tool,
                "plan": built.to_dict(),
                "source": "built",
            }

        if tool == "open_revert_pr":
            if is_advanced:
                view, existing = _start_revert_pr(incident_id, ACTOR_AUTO)
                return {
                    "tool": tool,
                    "saga": view,
                    "existing": existing,
                }
            # Baseline incidents remediate through the ladder
            # plan's roll_back action — the same change, applied
            # through the same gate, without a Git saga.
            return _agent_apply_ladder(
                incident, arguments, ladder_level="roll_back"
            )

        if tool == "apply_simulated_action":
            return _agent_apply_ladder(
                incident,
                arguments,
                ladder_level=str(arguments.get("action", "")),
            )

        return {"error": "unknown_tool", "detail": f"no such tool {tool!r}"}

    def _agent_apply_ladder(
        incident: dict, arguments: dict, ladder_level: str
    ) -> dict:
        """Apply (or dry-run) one ladder action for the agent.
        The action must exist on the incident's plan; the executor
        re-checks idempotency, approval and state exactly as the
        operator endpoint does (R5)."""
        incident_id = incident["id"]
        plan = incident.get("plan") or {}
        target = str(arguments.get("target", ""))
        action_data = next(
            (
                a
                for a in plan.get("actions", [])
                if a.get("ladder_level") == ladder_level
                and (not target or target in str(a.get("target", "")))
            ),
            None,
        )
        if action_data is None:
            return {
                "tool": "apply_simulated_action",
                "gap": (
                    f"no {ladder_level!r} action on this incident's plan"
                    + (f" for target {target!r}" if target else "")
                ),
            }
        action = _action_from_dict(action_data)
        key = str(
            arguments.get("idempotency_key")
            or action.idempotency_key
            or f"agent:{incident_id}:{action.id}"
        )
        if arguments.get("dry_run", True):
            return {
                "tool": "apply_simulated_action",
                "action_id": action.id,
                "ladder_level": ladder_level,
                "target": action.target,
                "dry_run": True,
                "gate": [v.__dict__ for v in action.gate],
                "status": action.status,
                "would_apply": {
                    "before_value": action.before_value,
                    "after_value": action.after_value,
                },
                "idempotency_key": key,
            }
        prior = store.get_execution(incident_id, key)
        if prior is not None:
            store.increment_replay(incident_id, key)
            _event(
                incident_id,
                EVENT_ACTION_REPLAYED,
                ACTOR_AUTO,
                f"agent replay of idempotency key {key}: original "
                "outcome returned, no double effect",
                {"plan_id": plan.get("id"), "action_id": action.id},
            )
            return {
                "tool": "apply_simulated_action",
                "status": STATUS_REPLAYED,
                "action_id": action.id,
                "idempotency_key": key,
                "outcome": prior["outcome"],
                "reason": "replay: original outcome returned, no double effect",
            }
        result = execute_action(
            action,
            key,
            ACTOR_AUTO,
            store.list_executions(incident_id),
            incident["status"],
        )
        if result.status != STATUS_EXECUTED:
            _event(
                incident_id,
                EVENT_ACTION_REFUSED,
                ACTOR_AUTO,
                result.reason,
                {"plan_id": plan.get("id"), "action_id": action.id},
            )
            return {
                "tool": "apply_simulated_action",
                "status": STATUS_REFUSED,
                "action_id": action.id,
                "idempotency_key": key,
                "reason": result.reason,
                "error_code": result.error_code,
            }
        store.record_execution(
            incident_id,
            key,
            action.id,
            action.ladder_level,
            action.target,
            ACTOR_AUTO,
            result.outcome or {},
        )
        _event(
            incident_id,
            EVENT_ACTION_EXECUTED,
            ACTOR_AUTO,
            result.reason,
            {
                "plan_id": plan.get("id"),
                "action_id": action.id,
                "outcome": result.outcome,
            },
        )
        return {
            "tool": "apply_simulated_action",
            "status": STATUS_EXECUTED,
            "action_id": action.id,
            "idempotency_key": key,
            "outcome": result.outcome,
            "reason": result.reason,
        }

    def _agent_gate_check(
        incident_id: str, tool: str, arguments: dict, level: str
    ) -> GateDecision:
        """The POLICY layer: the safety chain decides, the model
        cannot override it. The verdict comes from the same gate
        the plan builder evaluated (the plan action's stored
        verdicts) or, where the incident has no plan, from a fresh
        evaluate_gate on the attribution's change event."""
        incident = _load_incident(incident_id)
        ladder = None
        if tool == "apply_simulated_action":
            ladder = str(arguments.get("action", ""))
        elif tool == "open_revert_pr":
            ladder = "roll_back"
        if ladder:
            plan = incident.get("plan") or {}
            target = str(arguments.get("target", ""))
            match = next(
                (
                    a
                    for a in plan.get("actions", [])
                    if a.get("ladder_level") == ladder
                    and (
                        not target
                        or target in str(a.get("target", ""))
                        or str(a.get("target", "")) in target
                    )
                ),
                None,
            )
            if match is not None:
                status = str(match.get("status", ""))
                guard = str(match.get("deciding_guard") or "")
                reason = str(match.get("deciding_reason") or "")
                if status == ACTION_REFUSED:
                    return GateDecision("refused", guard or "self_heal", reason)
                if status == ACTION_HELD:
                    return GateDecision("held", guard or "approval", reason)
                return GateDecision("allowed", "", "")
        # No plan action to read: evaluate the gate directly.
        attribution = incident.get("attribution") or {}
        change = attribution.get("change_event") or {}
        event = None
        if change:
            event = ChangeEvent(
                kind="git_commit",
                id=str(change.get("id", "")),
                object_kind=str(change.get("object_kind", "")),
                object_name=str(change.get("object_name", "")),
                field=str(change.get("field", "")),
                old_value=str(change.get("old_value", "")),
                new_value=str(change.get("new_value", "")),
                author=str(change.get("author", "")),
                timestamp=str(change.get("timestamp", "")),
                message=str(change.get("message", "")),
            )
        action = RemediationAction(
            id=f"ACT-agent-{ladder or tool}",
            ladder_level=ladder or tool,
            label=tool,
            target=str(arguments.get("target", "")),
            description="agent-proposed action",
            idempotency="idempotent",
            reversibility="reversible",
            blast_radius="single-route",
            before_value=str(arguments.get("previous_value", "")),
            after_value=str(arguments.get("to_value", "")),
            idempotency_key=str(arguments.get("idempotency_key", "")),
        )
        data, _, _ = _agent_scenario_data(incident["scenario_id"])
        context = dict(data.get("context") or {})
        if event is not None:
            context["target_repository"] = "infra/mesh"
            context["target_path"] = "mesh/destinationrules/ledger-service.yaml"
        decision_time = None
        when = context.get("decision_time") or (data.get("window") or {}).get("end")
        if when:
            try:
                decision_time = parse_ts(str(when))
            except Exception:
                decision_time = None
        object_name = event.object_name if event is not None else ""
        verdicts = evaluate_gate(
            action,
            event,
            decision_time,
            context,
            config,
            targets_change=(ladder == "roll_back"),
            on_affected_path=bool(object_name)
            and object_name in str(arguments.get("target", "")),
        )
        status, guard, reason = gate_outcome(verdicts)
        if status == ACTION_REFUSED:
            return GateDecision("refused", guard or "self_heal", reason)
        if status == ACTION_HELD:
            return GateDecision("held", guard or "approval", reason)
        return GateDecision("allowed", "", "")

    def _make_reasoning(adapter_name: str, incident_id: str):
        """Build the Reasoning adapter for one agent run. The
        rules adapter is always available as the fallback; the LLM
        adapter needs GEMINI_API_KEY in the environment and falls
        back to rules when it is absent; the fault adapter replays
        the organiser's faulty-model outputs (scenario R)."""
        if adapter_name == "llm":
            return GeminiReasoning(config.agent.reasoning.llm)
        if adapter_name == "fault":
            return FaultReasoning(
                project_root / "fixtures" / "agentic" / "llm-faults.json"
            )
        return RulesReasoning()

    def _agent_blast_radius(scenario_id: str) -> dict:
        """The latency blast radius for the agent output (scenario
        N): which routes the p99 latency SLI fires on, and whether
        the availability SLI fires at all. For N the answer must be
        [/v1/payments/charge] only."""
        try:
            data = _stored_telemetry(scenario_id)
        except HTTPException:
            return {"latency_firing_routes": [], "availability_fires": False}
        result72 = evaluate_72h(data, config)
        latency = result72.to_dict().get("latency", [])
        firing = [r["route"] for r in latency if r.get("fires")]
        return {
            "latency_firing_routes": firing,
            "availability_fires": result72.to_dict()
            .get("page_decision", {})
            .get("decision")
            == "PAGE",
            "routes_with_latency_data": len(latency),
        }

    @app.get("/ready")
    def ready() -> dict:
        """Readiness (R17): reflects dependency state, not just
        liveness. A dependency that is down makes the instance
        not-ready, so the load balancer stops sending it traffic."""
        collector_health = collector.health()
        try:
            store.list_loaded_scenarios()
            db_ok = True
        except Exception:
            db_ok = False
        reasoning_ok = True
        reasoning_detail = "rules adapter available"
        if config.agent.reasoning.adapter == "llm":
            import os

            if not os.environ.get("GEMINI_API_KEY"):
                reasoning_ok = False
                reasoning_detail = (
                    "llm adapter selected but no GEMINI_API_KEY — "
                    "falls back to the rules adapter"
                )
        worker_ok = False
        worker_detail = "no recent worker heartbeat"
        last_beat = own.last_heartbeat("worker")
        last_dt = parse_ts(last_beat) if last_beat else None
        switch = deadman_status(
            last_dt,
            datetime.now(timezone.utc),
            config.own_slo.deadman_max_gap_seconds,
        )
        worker_ok = switch.get("state") == "ok"
        if worker_ok:
            worker_detail = "worker heartbeat present"
        dependencies = {
            "store": {"ok": db_ok, "detail": "sqlite store reachable"},
            "collector": {
                "ok": collector_health.get("mode") != "down",
                "detail": (
                    f"mode {collector_health.get('mode')}; "
                    f"degraded={collector_health.get('degraded')}"
                ),
            },
            "reasoning": {"ok": reasoning_ok, "detail": reasoning_detail},
            "worker": {
                "ok": worker_ok,
                "detail": "worker heartbeat present"
                if worker_ok
                else "no recent worker heartbeat",
            },
        }
        # Readiness gates on the dependencies the API needs to
        # serve: the store, the Collector and the reasoning
        # adapter (R17). The worker heartbeat is REPORTED here
        # but does not gate readiness: an instance can serve
        # requests while the separate worker process is down, and
        # the worker's liveness is the R13 dead-man's switch on
        # /status. Gating readiness on it would make a fresh
        # two-instance start (no heartbeat yet) never ready.
        all_ok = all(
            d["ok"] for k, d in dependencies.items() if k != "worker"
        )
        return JSONResponse(
            status_code=200 if all_ok else 503,
            content={
                "status": "ready" if all_ok else "not_ready",
                "service": "cha-bagan-ops",
                "version": VERSION,
                "dependencies": dependencies,
            },
        )

    @app.get("/guardrails")
    def guardrails() -> dict:
        """The R16 guardrails as code: the five layers, the tool
        allowlist with schemas, the autonomy levels, the budgets
        and the approval policy — served from the live config, so
        what the API enforces is what this endpoint describes."""
        agent = config.agent
        return {
            "layers": [
                {
                    "name": "input",
                    "rule": (
                        "logs and commit messages are untrusted data; "
                        "embedded instructions are never followed; "
                        "suspected prompt injection is flagged"
                    ),
                },
                {
                    "name": "tool",
                    "rule": (
                        "allowlist + schema validation + dry-run + "
                        "idempotency key on every write tool"
                    ),
                },
                {
                    "name": "output",
                    "rule": (
                        "JSON-schema parse of every model output; "
                        "every cited evidence ID must exist; no "
                        "invented probabilities"
                    ),
                },
                {
                    "name": "policy",
                    "rule": (
                        "the safety chain decides; the model cannot "
                        "override it or raise autonomy"
                    ),
                },
                {
                    "name": "budget",
                    "rule": (
                        "max steps, tool calls, tokens and wall-clock "
                        "per incident; identical-plan loop detection"
                    ),
                },
            ],
            "tools": {
                "read": ["query_metrics", "query_logs", "get_trace", "list_changes", "get_revision"],
                "propose": ["propose_attribution", "propose_plan"],
                "write": ["open_revert_pr", "apply_simulated_action"],
            },
            "autonomy": {
                "default": agent.autonomy.default,
                "per_action": agent.autonomy.per_action,
                "levels": ["L0", "L1", "L2", "L3"],
                "kill_switch": _agent_kill_switch["pressed"],
            },
            "budgets": {
                "max_steps": agent.budgets.max_agent_steps,
                "max_tool_calls": agent.budgets.max_tool_calls,
                "max_tokens": agent.budgets.max_tokens,
                "max_wall_clock_seconds": agent.budgets.max_wall_clock_seconds,
                "max_identical_plans": agent.budgets.max_identical_plans,
                "max_actions_per_hour": agent.budgets.max_actions_per_hour,
            },
            "approvals": {
                "timeout_minutes": agent.approvals.timeout_minutes,
                "on_timeout": agent.approvals.on_timeout,
            },
            "lb": {
                "mode": config.lb.mode,
                "listen": config.lb.listen,
                "upstreams": config.lb.upstreams,
            },
        }

    @app.post("/agent/run")
    def agent_run(body: dict) -> dict:
        """Run the bounded agent (R15) for one incident. The
        agent works only through the typed tools, under the R16
        guardrails, at the configured autonomy level. The full
        trajectory is persisted and returned."""
        incident_id = str(body.get("incident_id", "") or "")
        scenario_id = str(body.get("scenario", "") or "")
        if not incident_id and not scenario_id:
            raise _err(
                422,
                "INVALID_INPUT",
                "field 'incident_id' or 'scenario' is required",
                "Send {'scenario': 'A'} to create the incident and "
                "run the agent, or {'incident_id': 'INC-A-001'} for "
                "an existing incident.",
            )
        if not incident_id:
            advanced_ids = {s["id"] for s in advanced.list_scenarios()} | {
                name[:-5] for name in advanced.list_variants()
            }
            if scenario_id in advanced_ids:
                view = run_advanced_chain(scenario_id, ACTOR_AUTO)
            else:
                view = run_chain(scenario_id, ACTOR_AUTO)
            incident_id = view["id"]
        incident = _load_incident(incident_id)
        scenario_id = incident["scenario_id"]
        adapter_name = str(
            body.get("adapter") or config.agent.reasoning.adapter or "rules"
        )
        if adapter_name not in ("rules", "llm", "fault"):
            raise _err(
                422,
                "INVALID_INPUT",
                f"unknown reasoning adapter {adapter_name!r}",
                "Adapters: rules (deterministic), llm (Gemini), "
                "fault (replays fixtures/agentic/llm-faults.json).",
            )
        level = str(
            body.get("autonomy")
            or _agent_autonomy_override.get(incident_id)
            or _agent_default_autonomy.get("default")
            or config.agent.autonomy.default
            or "L1"
        )
        reasoning = _make_reasoning(adapter_name, incident_id)
        fallback = _make_reasoning("rules", incident_id)
        run_id = (
            f"RUN-{incident_id}-"
            f"{len(store.list_agent_runs(incident_id)) + 1:03d}"
        )
        run = run_agent(
            run_id=run_id,
            incident_id=incident_id,
            scenario_id=scenario_id,
            context=_agent_context(incident_id),
            reasoning=reasoning,
            execute_tool=lambda tool, args: _agent_execute(
                incident_id, tool, args
            ),
            gate_check=lambda tool, args, lvl: _agent_gate_check(
                incident_id, tool, args, lvl
            ),
            config=config.agent,
            existing_ids=set(
                _existing_ids_by_scenario().get(scenario_id, set())
            ),
            fallback_reasoning=fallback,
            kill_switch=_agent_kill_switch["pressed"],
            kill_switch_getter=lambda: _agent_kill_switch["pressed"],
            actions_this_hour=len(store.list_executions(incident_id)),
        )
        store.save_agent_run(run.to_dict())
        own.tool_call(
            f"own-agent-{run.run_id}",
            "agent_run",
            {"adapter": run.adapter, "status": run.status},
            result=f"{run.status}: {len(run.steps)} steps",
        )
        result = run.to_dict()
        result["blast_radius"] = _agent_blast_radius(scenario_id)
        result["kill_switch"] = _agent_kill_switch["pressed"]
        return result

    @app.get("/agent/runs/{run_id}")
    def agent_run_get(run_id: str) -> dict:
        """Replay one agent run's full trajectory (R15)."""
        run = store.get_agent_run(run_id)
        if run is None:
            raise _err(404, "NOT_FOUND", f"unknown agent run {run_id!r}")
        return run

    @app.get("/agent/runs")
    def agent_runs_list(incident_id: str | None = None) -> dict:
        return {"runs": store.list_agent_runs(incident_id=incident_id)}

    @app.post("/agent/kill-switch")
    def agent_kill_switch(body: dict) -> dict:
        """R15 kill switch: drops every agent run to L0. The
        model cannot undo it; only an operator can release it."""
        pressed = bool(body.get("pressed", True))
        _agent_kill_switch["pressed"] = pressed
        _event(
            "platform",
            EVENT_INCIDENT_ESCALATED if pressed else EVENT_INCIDENT_DETECTED,
            str(body.get("actor") or "sre-demo"),
            (
                "agent kill switch pressed: all runs drop to L0"
                if pressed
                else "agent kill switch released"
            ),
        )
        return {
            "kill_switch": pressed,
            "autonomy": "L0" if pressed else config.agent.autonomy.default,
        }

    @app.post("/agent/autonomy")
    def agent_autonomy(body: dict) -> dict:
        """Set the autonomy level for one incident (or the
        platform default). The model cannot raise it; only an
        operator sets it here."""
        level = str(body.get("level", "") or "")
        if level not in ("L0", "L1", "L2", "L3"):
            raise _err(
                422,
                "INVALID_INPUT",
                "field 'level' must be one of L0, L1, L2, L3",
            )
        incident_id = str(body.get("incident_id", "") or "")
        if incident_id:
            _load_incident(incident_id)
            _agent_autonomy_override[incident_id] = level
            return {"incident_id": incident_id, "autonomy": level}
        # The config dataclass is frozen; a runtime default lives
        # in the override dict (reset on restart), never in config.
        _agent_default_autonomy["default"] = level
        return {"autonomy": level}

    @app.get("/health")
    def health() -> dict:
        return {
            "status": "ok",
            "service": "cha-bagan-ops",
            "version": VERSION,
            "phase": "Phase 7 — Part II (R15+R16+R17)",
            "config": {
                "slo_objective": config.slo.objective,
                "budget_window_days": config.slo.budget_window_days,
                "tiers": len(config.tiers),
            },
            "db": "ok",
            "scenarios_loaded": len(store.list_loaded_scenarios()),
        }

    @app.get("/status")
    def status() -> dict:
        """The platform's own status, from the local store ONLY.
        It stays readable while the monitored service is down —
        a monitoring system that dies with the thing it monitors
        is not a monitoring system (R6)."""
        incidents = store.list_incidents()
        by_status: dict[str, int] = {}
        for incident in incidents:
            by_status[incident["status"]] = (
                by_status.get(incident["status"], 0) + 1
            )
        return {
            "status": "ok",
            "service": "cha-bagan-ops",
            "version": VERSION,
            "phase": "Phase 7 — Part II (R15+R16+R17)",
            "db": "ok",
            "timezone": {
                "store": config.timezone.store,
                "display": config.timezone.display,
            },
            "incidents": {"total": len(incidents), "by_status": by_status},
            "history_events": store.count_history(),
            "monitored_service": {
                "note": (
                    "This status is served from the local store only "
                    "and never calls the monitored service, so it "
                    "stays readable while the monitored service is "
                    "down."
                ),
            },
        }

    @app.get("/services")
    def services() -> dict:
        return _service_directory()

    @app.get("/slo")
    def slo() -> dict:
        return {
            "service": config.slo.service,
            "measured_at": "gateway-edge",
            "objective": config.slo.objective,
            "allowed_error_rate": config.slo.allowed_error_rate,
            "window_days": config.slo.budget_window_days,
            "request_rate_per_second": config.slo.request_rate_per_second,
            "exclusions": {
                "canary": config.exclusions.canary,
                "mesh_rate_limited": config.exclusions.mesh_rate_limited,
                "retried_attempts": config.exclusions.retried_attempts,
            },
            "page_threshold": config.tiers[0].threshold,
            "tiers": [
                {
                    "name": tier.name,
                    "long_window": tier.long_window,
                    "short_window": tier.short_window,
                    "threshold": tier.threshold,
                }
                for tier in config.tiers
            ],
            "timezone": {
                "store": config.timezone.store,
                "display": config.timezone.display,
            },
        }

    @app.get("/observations")
    def observations(scenario: str = "A", limit: int = 100) -> dict:
        try:
            fixture = fixtures.load_scenario(scenario)
        except FixtureError as exc:
            raise _err(404, "NOT_FOUND", str(exc)) from exc
        rows = fixture["observations"]
        return {
            "scenario_id": scenario,
            "window": {
                "start": fixture["window_start"],
                "end": fixture["window_end"],
            },
            "counts": {
                "observations": len(rows),
                "metric_series": len(fixture["metric_series"]),
                "log_lines": len(fixture["log_lines"]),
                "trace_spans": len(fixture["trace_spans"]),
                "config_revisions": len(fixture["config_revisions"]),
            },
            "observations": rows[: max(0, limit)],
            "observations_truncated": len(rows) > max(0, limit),
            "metric_series": fixture["metric_series"],
            "log_lines": fixture["log_lines"],
            "trace_spans": fixture["trace_spans"],
            "config_revisions": fixture["config_revisions"],
        }

    @app.get("/scenarios")
    def scenarios() -> dict:
        loaded = {
            s["scenario_id"]: s for s in store.list_loaded_scenarios()
        }
        items = []
        for meta in fixtures.list_scenarios():
            item = dict(meta)
            item["loaded"] = meta["id"] in loaded
            item["row_count"] = loaded.get(meta["id"], {}).get("row_count")
            items.append(item)
        return {"scenarios": items}

    @app.post("/scenarios/{scenario_id}/load")
    def load_scenario(scenario_id: str) -> dict:
        result = ensure_loaded(scenario_id)
        return {"loaded": scenario_id, "rows": result["total_requests"], "sli": result}

    @app.get("/sli")
    def sli(scenario: str = "A") -> dict:
        return ensure_loaded(scenario)

    @app.get("/burn-rate")
    def burn_rate_endpoint(scenario: str = "A") -> dict:
        return burn_payload(scenario)

    @app.get("/attribute")
    def attribute_endpoint(scenario: str = "A") -> dict:
        result, _, _, _ = judgement2(scenario)
        return result.to_dict()

    @app.get("/blast-radius")
    def blast_radius_endpoint(scenario: str = "A") -> dict:
        _, blast, _, _ = judgement2(scenario)
        return blast.to_dict()

    @app.get("/revisions")
    def revisions(
        scenario: str = "A",
        path: str | None = None,
        repository: str | None = None,
        object_name: str | None = None,
    ) -> dict:
        """Configuration revisions for a repository path, with
        author and message (Section 11)."""
        try:
            fixture = fixtures.load_scenario(scenario)
        except FixtureError as exc:
            raise _err(404, "NOT_FOUND", str(exc)) from exc
        found = []
        for revision in fixture["config_revisions"]:
            if path and revision.get("path") != path:
                continue
            if repository and revision.get("repository") != repository:
                continue
            if object_name and revision.get("object_name") != object_name:
                continue
            found.append(revision)
        return {"scenario_id": scenario, "revisions": found}

    # ------------------------------------------- Part II (R7–R9)

    @app.get("/telemetry/status")
    def telemetry_status() -> dict:
        """Collector health + degraded flag + per-signal backend
        counts (R7). The mode is reported honestly: 'stand-in'
        here, 'real' when the docker stack is up."""
        health = collector.health()
        totals = {"telemetry_spans": 0, "telemetry_logs": 0, "telemetry_counters": 0}
        for scenario_id in store.list_telemetry_scenarios():
            counts = store.telemetry_counts(scenario_id)
            for key in totals:
                totals[key] += counts.get(key, 0)
        health["backends"] = {
            "traces": {"store": "telemetry_spans", "rows": totals["telemetry_spans"]},
            "logs": {"store": "telemetry_logs", "rows": totals["telemetry_logs"]},
            "metrics": {
                "store": "telemetry_counters",
                "points": totals["telemetry_counters"],
            },
        }
        health["scenarios_ingested"] = store.list_telemetry_scenarios()
        return health

    @app.get("/advanced-scenarios")
    def advanced_scenarios() -> dict:
        try:
            items = advanced.list_scenarios()
        except FixtureError as exc:
            raise _err(404, "NOT_FOUND", str(exc)) from exc
        return {
            "scenarios": [
                {
                    **meta,
                    "ingested": bool(
                        store.telemetry_counts(meta["id"])[
                            "telemetry_counters"
                        ]
                    ),
                }
                for meta in items
            ],
            "variants": advanced.list_variants(),
        }

    @app.post("/telemetry/ingest")
    def telemetry_ingest(body: dict) -> dict:
        """Run one advanced scenario through the Collector
        pipeline (R7). Idempotent: re-ingest replaces the same
        points, never duplicates them."""
        scenario = str(body.get("scenario", "") or "")
        if not scenario:
            raise _err(
                422,
                "INVALID_INPUT",
                "field 'scenario' is required",
                "Send {'scenario': 'I'} — one of I–Q.",
            )
        data = _advanced_data(scenario)
        split = bool(body.get("split", False))
        return collector.ingest(data, split=split)

    @app.post("/telemetry/collector/outage")
    def telemetry_outage(body: dict) -> dict:
        """Simulate a Collector outage (the stack/faults/
        collector_outage.sh fault, R7). The platform keeps
        serving stored data in labelled degraded mode."""
        seconds = body.get("seconds", 90)
        try:
            seconds = int(seconds)
        except (TypeError, ValueError):
            raise _err(
                422,
                "INVALID_INPUT",
                "field 'seconds' must be an integer",
            ) from None
        return collector.simulate_outage(seconds)

    @app.post("/telemetry/collector/recover")
    def telemetry_recover() -> dict:
        """The Collector is back: clear degraded mode and drain
        the outbox through the pipeline (no double-counting)."""
        return collector.recover()

    @app.get("/slo72")
    def slo72_endpoint(scenario: str = "I") -> dict:
        """72-hour SLO evaluation over 1-minute counters (R8):
        all four tiers, counter resets, no-data alerts, latency
        SLI, per-merchant SLI, both budgeting methods, the
        low-traffic guard. Reads the metrics backend, never the
        raw fixture file."""
        data = _stored_telemetry(scenario)
        return evaluate_72h(data, config).to_dict()

    # ------------------------------------------------- R13/R14 endpoints

    @app.get("/telemetry/own")
    def own_telemetry_endpoint(
        trace_id: str | None = None, limit: int = 200
    ) -> dict:
        """R13 Meta: the platform's own telemetry — its own
        spans/metrics/logs, its own SLO, and the dead-man's
        switch. The Collector's mode is reported alongside: in
        degraded mode the platform's own telemetry is labelled
        degraded too, never silently healthy."""
        now = datetime.now(timezone.utc)
        last_beat = own.last_heartbeat("worker")
        last_dt = parse_ts(last_beat) if last_beat else None
        beats = [
            parsed
            for parsed in (
                parse_ts(t) for t in own.heartbeat_times("worker")
            )
            if parsed is not None
        ]
        own_slo = evaluate_own_slo(
            _decision_latencies(),
            beats,
            now,
            config.own_slo.decision_latency_p95_seconds,
            config.own_slo.availability_objective,
            min_samples=config.own_slo.min_decision_samples,
        )
        return {
            "collector": collector.health(),
            "spans": own.spans(trace_id=trace_id, limit=limit),
            "metrics": own.metrics(limit=limit),
            "logs": own.logs(limit=limit),
            "own_slo": own_slo,
            "deadman_switch": deadman_status(
                last_dt, now, config.own_slo.deadman_max_gap_seconds
            ),
            "heartbeat": {
                "source": "worker",
                "last_heartbeat": last_beat,
                "interval_seconds": config.own_slo.heartbeat_interval_seconds,
            },
        }

    @app.post("/telemetry/own/heartbeat")
    def own_heartbeat_endpoint(body: dict | None = None) -> dict:
        """R13 Meta: record a worker heartbeat. The dead-man's
        switch fires when the beats stop — a heartbeat is the
        platform proving it is still alive."""
        source = str((body or {}).get("source") or "worker")
        beat = own.heartbeat(source=source)
        own.metric("worker_heartbeat", 1.0, {"source": source})
        return {"status": "ok", "heartbeat": beat}

    @app.get("/alerts")
    def alerts_endpoint() -> dict:
        """R13 Meta: the three Section 14B alerts, evaluated from
        the store and persisted — each with its state and its
        fired_at / cleared_at. An alert that only ever fires, or
        never clears, is not verified."""
        return {
            "alerts": _alerts_now(),
            "note": (
                "The three Section 14B alerts (Part II makes them "
                "required, not stretch): the indicator crossing the "
                "page burn threshold; the worker stalling or the "
                "action queue age exceeding its threshold; a "
                "self-healing controller reverting a platform "
                "action. A condition must hold for the whole "
                "observation window to fire, and be absent for the "
                "whole recovery window to clear."
            ),
        }

    @app.get("/calibration")
    def calibration_endpoint() -> dict:
        """R14 Learn: the three calibration metrics, computed from
        the platform's own recorded outcomes + operator
        corrections — never from a hidden answer key. A metric
        with no data reports "no_data", never a fake 0% or 100%."""
        incidents = store.list_incidents()
        corrections = store.list_corrections()
        return build_calibration(
            incidents, corrections, _existing_ids_by_scenario()
        )

    @app.get("/incidents/{incident_id}/review")
    def incident_review(incident_id: str) -> dict:
        """R14 Learn: the post-incident review — timeline, what
        the platform decided at each step, what the evidence
        actually supported, where it was wrong or uncertain, and
        what to change. Generating the review is itself recorded
        as a learn span on the incident's own trace."""
        view = _incident_view(incident_id)
        corrections = store.list_corrections(incident_id=incident_id)
        existing = _existing_ids_by_scenario().get(
            view["scenario_id"], set()
        )
        cited = _cited_evidence(dict(view.get("attribution") or {}))
        resolution = {c: c in existing for c in cited}
        review = generate_review(view, corrections, resolution)
        own.record_span(
            f"own-{incident_id}",
            name="review",
            stage="learn",
            kind="stage",
            attributes={
                "incident_id": incident_id,
                "lessons": len(review["lessons"]),
                "corrections": len(corrections),
            },
        )
        return review

    @app.get("/evidence")
    def evidence_endpoint(scenario: str = "I", query: str = "") -> dict:
        """Evidence by query (R9): one PromQL / LogQL / TraceQL
        query, plus the three joins and the named gaps. The query
        runs against the backends the Collector filled."""
        if not query:
            raise _err(
                422,
                "INVALID_INPUT",
                "field 'query' is required",
                "Examples: sum(increase(istio_requests_total"
                "{response_flags=\"UO\"}[30m])), "
                "{service=\"payments-api\"} |= \"overflow\", "
                "{status=error}.",
            )
        data = _stored_telemetry(scenario)
        counters = [
            CounterSeries(
                name=str(c.get("name", "")),
                labels=dict(c.get("labels", {}) or {}),
                type=str(c.get("type", "counter")),
                values=list(c.get("values", [])),
            )
            for c in data["counters"]
        ]
        try:
            result = run_query(
                query, counters, data["spans"], data["logs"]
            ).to_dict()
        except QueryError as exc:
            raise _err(422, "INVALID_INPUT", str(exc)) from exc
        # R13 Meta: the tool call is itself an own span.
        own.tool_call(
            f"own-evidence-{scenario}",
            "query_metrics",
            {"query": query},
            result=f"{result.get('kind', 'query')}: "
            f"{len(result.get('series', []) or [])} series",
        )
        trace_join = join_by_trace_id(data["spans"], data["logs"])
        request_join = join_by_request_id(data["spans"], data["logs"])
        exemplar_join = join_by_exemplar(counters)
        return {
            "scenario_id": scenario,
            "query": result,
            "joins": [
                trace_join.to_dict(),
                request_join.to_dict(),
                exemplar_join.to_dict(),
            ],
            "orphan_client_spans": find_orphan_client_spans(data["spans"]),
            "gaps": (
                trace_join.gaps + request_join.gaps + exemplar_join.gaps
            ),
        }

    @app.get("/evidence/bundle")
    def evidence_bundle_endpoint(scenario: str = "I") -> dict:
        """The default evidence set for one scenario (R9): the
        three query shapes, the three joins, orphan spans, and
        the calibrated insufficient-evidence assessment."""
        data = _stored_telemetry(scenario)
        return evidence_bundle(data, config)

    @app.get("/incidents")
    def list_incidents(
        status: str | None = None,
        severity: str | None = None,
        scenario: str | None = None,
    ) -> dict:
        items = store.list_incidents(
            status=status, severity=severity, scenario_id=scenario
        )
        return {
            "incidents": [
                {
                    "id": item["id"],
                    "scenario_id": item["scenario_id"],
                    "summary": item["summary"],
                    "severity": item["severity"],
                    "status": item["status"],
                    "created_at": item["created_at"],
                }
                for item in items
            ]
        }

    @app.post("/incidents")
    def create_incident(body: dict):
        scenario = str(body.get("scenario", "") or "")
        if not scenario:
            raise _err(
                422,
                "INVALID_INPUT",
                "field 'scenario' is required",
                "Send {'scenario': 'A'} — one of A–H — or an advanced "
                "scenario I–Q (or a variant name).",
            )
        actor = str(body.get("actor") or ACTOR_AUTO)
        existing = [
            i
            for i in store.list_incidents(scenario_id=scenario)
            if i["status"] != STATUS_RESOLVED
        ]
        if existing:
            view = _incident_view(existing[0]["id"])
            view["existing"] = True
            return view
        advanced_ids = {s["id"] for s in advanced.list_scenarios()} | {
            name[:-5] for name in advanced.list_variants()
        }
        if scenario in advanced_ids:
            view = run_advanced_chain(scenario, actor)
        else:
            view = run_chain(scenario, actor)
        view["existing"] = False
        return JSONResponse(status_code=201, content=view)

    @app.get("/incidents/{incident_id}")
    def get_incident(incident_id: str) -> dict:
        return _incident_view(incident_id)

    @app.get("/attribution/candidates")
    def attribution_candidates(scenario: str = "I") -> dict:
        """R10: the ranked candidates + discriminator for an
        advanced scenario (I–Q) or a variant. Reads the stored
        telemetry backends, never the raw fixture file. Operator
        corrections recorded earlier for this scenario (R14) are
        applied to the ranking."""
        data = _stored_telemetry(scenario)
        corrections = store.list_corrections(
            scenario_id=scenario, field="attribution"
        )
        result = attribute_advanced(data, corrections=tuple(corrections))
        # R13 Meta: the attribution tool call is an own span.
        own.tool_call(
            f"own-attribute-{scenario}",
            "propose_attribution",
            {"scenario": scenario},
            result=f"top: "
            f"{result.top_candidate.id if result.top_candidate else None}",
        )
        return {
            "scenario_id": scenario,
            "title": data["title"],
            **result.to_dict(),
        }

    @app.post("/incidents/{incident_id}/revert-pr")
    def open_revert_pr(incident_id: str, body: dict) -> dict:
        """R11: open the field-level revert PR for the incident's
        attributed cause and start the saga (safety chain + PR).
        Idempotent: a second call returns the existing saga run."""
        actor = str(body.get("actor") or "sre-demo")
        view, existing = _start_revert_pr(incident_id, actor)
        if existing:
            return view
        return JSONResponse(status_code=201, content=view)

    @app.post("/incidents/{incident_id}/saga")
    def drive_saga(incident_id: str, body: dict) -> dict:
        """Drive the saga: start | approve | advance.

        `simulate` carries the local stand-in controls for the
        world outside Git: {"sync_confirmed": bool,
        "fail_at": step name, "post_revert_counters": [...],
        "post_revert_window": {...}}. The response labels the
        simulation wherever it is used."""
        action = str(body.get("action", "") or "")
        if action not in ("start", "approve", "advance"):
            raise _err(
                422,
                "INVALID_INPUT",
                "field 'action' must be 'start', 'approve' or "
                "'advance'",
            )
        actor = str(body.get("actor") or "sre-demo")
        stored = store.get_saga_run_for_incident(incident_id)
        if stored is None:
            raise _err(
                409,
                "INVALID_TRANSITION",
                "no saga run for this incident — open the revert "
                "PR first (POST /incidents/{id}/revert-pr)",
            )
        incident = _load_incident(incident_id)
        top = (incident["attribution"] or {}).get("top_candidate")
        if not top:
            raise _err(
                409,
                "INVALID_TRANSITION",
                "the incident's attribution has no top candidate "
                "to revert",
            )
        if action == "approve" and not str(body.get("approver", "") or ""):
            raise _err(
                422,
                "INVALID_INPUT",
                "field 'approver' is required for action 'approve'",
            )
        candidate = _candidate_from_dict(top)
        data = _stored_telemetry(incident["scenario_id"])
        prior = _saga_from_dict(stored)
        git_state = dict(body.get("simulate") or {})
        approver = (
            str(body.get("approver", ""))
            if action == "approve"
            else None
        )
        run = run_saga(
            data,
            candidate,
            (incident["attribution"] or {}).get("mechanism"),
            config,
            incident_id,
            git_state=git_state,
            approver=approver,
            prior_run=prior,
        )
        _save_saga(run)
        prior_pr_merged = bool(
            prior.pr is not None and prior.pr.status == "merged"
        )
        if run.pr is not None and run.pr.status == "merged" and not prior_pr_merged:
            _event(
                incident_id,
                EVENT_ACTION_EXECUTED,
                actor,
                f"revert PR {run.pr.id} approved by "
                f"{run.pr.approved_by} and merged as "
                f"{run.pr.merge_revision}",
                {"saga": run.to_dict()},
            )
        if run.status == SAGA_DONE and run.verification is not None:
            if run.verification.status == "verified":
                _event(
                    incident_id,
                    EVENT_RECOVERY_VERIFIED,
                    actor,
                    run.verification.detail,
                    {"verification": run.verification.to_dict()},
                )
            else:
                _event(
                    incident_id,
                    EVENT_INDICATOR_COMPUTED,
                    actor,
                    f"verification recorded: {run.verification.detail}",
                    {"verification": run.verification.to_dict()},
                )
        if run.status in (SAGA_COMPENSATED, SAGA_FAILED):
            _event(
                incident_id,
                EVENT_ACTION_REFUSED,
                actor,
                run.escalation_reason,
                {"saga": run.to_dict()},
            )
            _event(
                incident_id,
                EVENT_INCIDENT_ESCALATED,
                actor,
                run.escalation_reason,
                {"saga": run.to_dict()},
            )
        _sync_incident_to_saga(incident_id, run)
        return run.to_dict()

    @app.get("/incidents/{incident_id}/saga")
    def get_saga(incident_id: str) -> dict:
        run = store.get_saga_run_for_incident(incident_id)
        if run is None:
            raise _err(
                404,
                "NOT_FOUND",
                f"no saga run for incident {incident_id!r}",
                "Open the revert PR first "
                "(POST /incidents/{id}/revert-pr).",
            )
        return run

    @app.get("/incidents/{incident_id}/verification")
    def get_verification(incident_id: str) -> dict:
        verification = store.get_verification(incident_id)
        if verification is None:
            raise _err(
                404,
                "NOT_FOUND",
                f"no verification for incident {incident_id!r}",
                "The saga has not verified this incident yet — "
                "drive it to the verify step first.",
            )
        return verification

    @app.post("/incidents/{incident_id}/attribution")
    def attribution_decision(incident_id: str, body: dict) -> dict:
        """Confirm an attributed cause, or decline and request
        review (Section 11)."""
        decision = str(body.get("decision", "") or "")
        actor = str(body.get("actor") or "sre-demo")
        note = str(body.get("note", "") or "")
        if decision not in ("confirm", "decline"):
            raise _err(
                422,
                "INVALID_INPUT",
                "field 'decision' must be 'confirm' or 'decline'",
            )
        incident = _load_incident(incident_id)
        if incident["status"] in ("DETECTED", "ATTRIBUTING"):
            raise _err(
                409,
                "INVALID_TRANSITION",
                f"no attribution exists yet: the incident is "
                f"{incident['status']}",
            )
        if incident["status"] == STATUS_RESOLVED:
            raise _err(
                409,
                "INVALID_TRANSITION",
                "the incident is RESOLVED; reopen it before "
                "re-attributing",
            )
        decision_state = dict(incident["decision_state"])
        if decision == "confirm":
            decision_state["attribution"] = "confirmed"
            store.update_incident(incident_id, decision_state=decision_state)
            _event(
                incident_id,
                EVENT_CAUSE_ATTRIBUTED,
                actor,
                f"operator confirmed the attributed cause"
                + (f": {note}" if note else ""),
            )
        else:
            decision_state["attribution"] = "declined"
            store.update_incident(incident_id, decision_state=decision_state)
            _event(
                incident_id,
                EVENT_CAUSE_DECLINED,
                actor,
                f"operator declined the attribution"
                + (f": {note}" if note else ""),
            )
            try:
                _move(incident_id, STATUS_NEEDS_REVIEW)
            except HTTPException:
                pass  # already in NEEDS_REVIEW or ESCALATED: keep it
        return _incident_view(incident_id)

    @app.patch("/incidents/{incident_id}")
    def patch_incident(incident_id: str, body: dict) -> dict:
        """Change severity with a reason, move an incident back to
        review, or record an operator correction (R14). A
        correction is stored and the next similar incident's
        ranking reuses it (see GET /attribution/candidates and
        run_advanced_chain) — the operator's judgement outranks
        the model's ranking."""
        actor = str(body.get("actor") or "sre-demo")
        incident = _load_incident(incident_id)
        if "severity" in body:
            severity = str(body.get("severity", ""))
            reason = str(body.get("reason", "") or "")
            if severity not in ("SEV-1", "SEV-2", "SEV-3", "UNATTRIBUTED"):
                raise _err(
                    422,
                    "INVALID_INPUT",
                    "field 'severity' must be SEV-1, SEV-2, SEV-3 or "
                    "UNATTRIBUTED",
                )
            if not reason:
                raise _err(
                    422,
                    "INVALID_INPUT",
                    "field 'reason' is required when changing severity",
                )
            store.save_correction(
                {
                    "incident_id": incident_id,
                    "scenario_id": incident["scenario_id"],
                    "field": "severity",
                    "object": incident["scenario_id"],
                    "field_name": "severity",
                    "original_value": str(incident.get("severity", "")),
                    "corrected_value": severity,
                    "reason": reason,
                    "actor": actor,
                }
            )
            store.update_incident(
                incident_id, severity=severity, severity_reason=reason
            )
            _event(
                incident_id,
                EVENT_SEVERITY_CHANGED,
                actor,
                f"severity changed to {severity}: {reason}",
            )
            return _incident_view(incident_id)
        if "attribution" in body:
            # R14: the operator corrects the attributed cause. The
            # correction names the (object, field) of the change
            # that really was the cause — or "not_the_cause" to
            # rule the attributed one out. It is recorded and the
            # next similar incident's ranking applies it first.
            correction_body = body.get("attribution") or {}
            if not isinstance(correction_body, dict):
                raise _err(
                    422,
                    "INVALID_INPUT",
                    "field 'attribution' must be an object",
                )
            obj = str(correction_body.get("object", "") or "")
            field_name = str(correction_body.get("field", "") or "")
            value = str(correction_body.get("value", "") or "")
            reason = str(correction_body.get("reason", "") or "")
            if not obj or not field_name or not value:
                raise _err(
                    422,
                    "INVALID_INPUT",
                    "an attribution correction needs 'object', "
                    "'field' and 'value'",
                    "Send {'attribution': {'object': "
                    "'destinationrules/ledger-service.yaml', "
                    "'field': 'maxConnections', 'value': '20', "
                    "'reason': '...'}} — or value "
                    "'not_the_cause' to rule the attributed change "
                    "out.",
                )
            current_attr = dict(incident.get("attribution") or {})
            top = current_attr.get("top_candidate") or {}
            original = str(
                top.get("current")
                or current_attr.get("new_value")
                or current_attr.get("change_event")
                or ""
            )
            store.save_correction(
                {
                    "incident_id": incident_id,
                    "scenario_id": incident["scenario_id"],
                    "field": "attribution",
                    "object": obj,
                    "field_name": field_name,
                    "original_value": original,
                    "corrected_value": value,
                    "reason": reason,
                    "actor": actor,
                }
            )
            current_attr["operator_correction"] = {
                "object": obj,
                "field": field_name,
                "value": value,
                "reason": reason,
                "actor": actor,
            }
            decision_state = dict(incident.get("decision_state") or {})
            decision_state["attribution"] = "corrected"
            store.update_incident(
                incident_id,
                attribution=current_attr,
                decision_state=decision_state,
            )
            _event(
                incident_id,
                EVENT_CAUSE_ATTRIBUTED,
                actor,
                f"operator corrected the attribution: {obj} "
                f"{field_name} → {value}"
                + (f" ({reason})" if reason else ""),
                {"correction": True},
            )
            return _incident_view(incident_id)
        if "plan" in body:
            # R14: the operator edits a plan action. Only the
            # label and the note are editable — the ladder level,
            # the target and the guardrail verdict are the
            # platform's, not the operator's to rewrite.
            plan_body = body.get("plan") or {}
            if not isinstance(plan_body, dict):
                raise _err(
                    422, "INVALID_INPUT", "field 'plan' must be an object"
                )
            action_id = str(plan_body.get("action_id", "") or "")
            changes = plan_body.get("changes") or {}
            if not action_id or not isinstance(changes, dict) or not changes:
                raise _err(
                    422,
                    "INVALID_INPUT",
                    "a plan correction needs 'action_id' and "
                    "'changes'",
                    "Only 'label' and 'note' may be edited.",
                )
            allowed = {"label", "note"}
            bad = sorted(set(changes) - allowed)
            if bad:
                raise _err(
                    422,
                    "INVALID_INPUT",
                    f"only {sorted(allowed)} may be edited, not {bad}",
                )
            plan = dict(incident.get("plan") or {})
            actions = plan.get("actions") or []
            target = next(
                (a for a in actions if str(a.get("id", "")) == action_id),
                None,
            )
            if target is None:
                raise _err(
                    404,
                    "NOT_FOUND",
                    f"no action {action_id!r} in the incident's plan",
                )
            reason = str(plan_body.get("reason", "") or "")
            for key, new_value in changes.items():
                store.save_correction(
                    {
                        "incident_id": incident_id,
                        "scenario_id": incident["scenario_id"],
                        "field": "plan",
                        "object": action_id,
                        "field_name": key,
                        "original_value": str(target.get(key, "")),
                        "corrected_value": str(new_value),
                        "reason": reason,
                        "actor": actor,
                    }
                )
                target[key] = new_value
            store.update_incident(incident_id, plan=plan)
            _event(
                incident_id,
                EVENT_PLAN_PROPOSED,
                actor,
                f"operator edited plan action {action_id}: "
                + ", ".join(f"{k} → {v}" for k, v in changes.items()),
                {"correction": True},
            )
            return _incident_view(incident_id)
        if body.get("status") == STATUS_NEEDS_REVIEW:
            _event(
                incident_id,
                EVENT_CAUSE_DECLINED,
                actor,
                "operator moved the incident back to review",
            )
            _move(incident_id, STATUS_NEEDS_REVIEW)
            return _incident_view(incident_id)
        raise _err(
            422,
            "INVALID_INPUT",
            "PATCH needs 'severity' + 'reason', 'attribution' "
            "(object/field/value), 'plan' (action_id/changes), or "
            "'status': 'NEEDS_REVIEW'",
        )

    @app.post("/incidents/{incident_id}/plans")
    def create_plan(incident_id: str, body: dict) -> dict:
        """Create a remediation plan from the recovery ladder
        (Section 11) — the re-plan after a failed verification.
        Actions that already failed are never re-proposed."""
        actor = str(body.get("actor") or "sre-demo")
        incident = _load_incident(incident_id)
        if incident["status"] not in (STATUS_PLANNING, "ATTRIBUTED"):
            raise _err(
                409,
                "INVALID_TRANSITION",
                f"cannot create a plan while the incident is "
                f"{incident['status']}; a plan is created from "
                f"PLANNING (after a failed verification) or ATTRIBUTED",
            )
        if incident["status"] == "ATTRIBUTED":
            _move(incident_id, STATUS_PLANNING)
            incident = _load_incident(incident_id)
        fixture = fixtures.load_scenario(incident["scenario_id"])
        attr, blast, _, _ = judgement2(incident["scenario_id"])
        priors = _prior_attempts_from_incident(incident)
        plan = build_plan(
            f"PLAN-{incident_id}-{store.count_history() + 1}",
            incident_id,
            attr,
            blast,
            fixture,
            config,
            priors,
        )
        store.update_incident(incident_id, plan=plan.to_dict())
        _event(
            incident_id,
            EVENT_PLAN_PROPOSED,
            actor,
            f"re-plan {plan.id}: "
            + ", ".join(f"{a.ladder_level} ({a.status})" for a in plan.actions),
            {"plan": plan.to_dict()},
        )
        if plan.escalate:
            for action in plan.actions:
                if action.status == ACTION_REFUSED:
                    _event(
                        incident_id,
                        EVENT_ACTION_REFUSED,
                        actor,
                        action.deciding_reason,
                        {"plan_id": plan.id, "action_id": action.id},
                    )
            _move(incident_id, "ESCALATED")
            _event(
                incident_id,
                EVENT_INCIDENT_ESCALATED,
                actor,
                plan.escalate_reason,
                {"evidence_bundle": list(plan.evidence_bundle)},
            )
        return _incident_view(incident_id)

    def _approve(incident_id: str, body: dict) -> dict:
        """Approve / reject / escalate a plan or a single action."""
        decision = str(body.get("decision", "") or "")
        actor = str(body.get("actor") or "sre-demo")
        action_id = body.get("action_id")
        note = str(body.get("note", "") or "")
        if decision not in ("approve", "reject", "escalate"):
            raise _err(
                422,
                "INVALID_INPUT",
                "field 'decision' must be 'approve', 'reject' or "
                "'escalate'",
            )
        incident = _load_incident(incident_id)
        if incident["status"] != STATUS_AWAITING_APPROVAL:
            raise _err(
                409,
                "INVALID_TRANSITION",
                f"nothing awaits approval: the incident is "
                f"{incident['status']}",
                "Approvals are decided from AWAITING_APPROVAL.",
            )
        plan = dict(incident["plan"] or {})
        actions = plan.get("actions", [])
        if decision == "escalate":
            decision_state = dict(incident["decision_state"])
            decision_state["plan"] = "escalated"
            store.update_incident(incident_id, decision_state=decision_state)
            _move(incident_id, "ESCALATED")
            _event(
                incident_id,
                EVENT_INCIDENT_ESCALATED,
                actor,
                f"operator escalated the plan"
                + (f": {note}" if note else ""),
            )
            return _incident_view(incident_id)
        if decision == "reject":
            targets = [
                a
                for a in actions
                if a.get("status") == ACTION_HELD
                and (action_id is None or a.get("id") == action_id)
            ]
            for target in targets:
                target["status"] = ACTION_REFUSED
                target["deciding_reason"] = (
                    f"rejected by {actor}" + (f": {note}" if note else "")
                )
                _event(
                    incident_id,
                    EVENT_ACTION_REFUSED,
                    actor,
                    f"plan action {target['ladder_level']} rejected by "
                    f"{actor}" + (f": {note}" if note else ""),
                    {"plan_id": plan.get("id"), "action_id": target["id"]},
                )
            decision_state = dict(incident["decision_state"])
            decision_state["plan"] = "rejected"
            plan["approval_state"] = "rejected"
            store.update_incident(
                incident_id, plan=plan, decision_state=decision_state
            )
            _move(incident_id, STATUS_NEEDS_REVIEW)
            return _incident_view(incident_id)
        # approve: held actions (all, or the named one).
        targets = [
            a
            for a in actions
            if a.get("status") == ACTION_HELD
            and a.get("ladder_level") != "escalate"
            and (action_id is None or a.get("id") == action_id)
        ]
        if not targets:
            raise _err(
                404,
                "NOT_FOUND",
                f"no held action {action_id!r} awaits approval on "
                f"this incident",
            )
        for target in targets:
            target["approved"] = True
            target["approved_by"] = actor
            target["status"] = ACTION_AUTO
        remaining_held = [
            a
            for a in actions
            if a.get("status") == ACTION_HELD
            and a.get("ladder_level") != "escalate"
        ]
        decision_state = dict(incident["decision_state"])
        decision_state["plan"] = (
            "approved" if not remaining_held else "partially_approved"
        )
        plan["approval_state"] = (
            "approved" if not remaining_held else "awaiting_approval"
        )
        store.update_incident(
            incident_id, plan=plan, decision_state=decision_state
        )
        if remaining_held:
            return _incident_view(incident_id)
        _move(incident_id, STATUS_EXECUTING)
        _execute_auto_actions(incident_id, plan, actor, STATUS_EXECUTING)
        _move(incident_id, STATUS_VERIFYING)
        return _incident_view(incident_id)

    @app.post("/incidents/{incident_id}/approvals")
    def approvals(incident_id: str, body: dict) -> dict:
        return _approve(incident_id, body)

    @app.post("/incidents/{incident_id}/approve")
    def approve_alias(incident_id: str, body: dict) -> dict:
        return _approve(
            incident_id, {"decision": "approve", **(body or {})}
        )

    def _act(incident_id: str, body: dict) -> dict:
        """Execute one approved action. Validation order (§12):
        fields → identifiers → idempotency → approval → state."""
        action_id = body.get("action_id")
        key = body.get("idempotency_key")
        actor = str(body.get("actor") or ACTOR_AUTO)
        if not action_id or not key:
            raise _err(
                422,
                "INVALID_INPUT",
                "fields 'action_id' and 'idempotency_key' are required",
            )
        incident = _load_incident(incident_id)
        plan = incident.get("plan") or {}
        action_data = next(
            (a for a in plan.get("actions", []) if a.get("id") == action_id),
            None,
        )
        if action_data is None:
            raise _err(
                404,
                "NOT_FOUND",
                f"unknown action {action_id!r} on incident "
                f"{incident_id!r}",
                "The referenced action does not exist on this plan.",
            )
        # Idempotency BEFORE approval and state (§12).
        prior = store.get_execution(incident_id, str(key))
        if prior is not None:
            store.increment_replay(incident_id, str(key))
            _event(
                incident_id,
                EVENT_ACTION_REPLAYED,
                actor,
                f"replay of idempotency key {key}: the action was "
                f"already applied at {prior['executed_at']}; "
                f"returning the original outcome, no additional effect",
                {"plan_id": plan.get("id"), "action_id": action_id},
            )
            return {
                "status": STATUS_REPLAYED,
                "action_id": action_id,
                "idempotency_key": key,
                "outcome": prior["outcome"],
                "replay_of": prior["executed_at"],
                "reason": "replay: original outcome returned, no double effect",
            }
        action = _action_from_dict(action_data)
        result = execute_action(
            action,
            str(key),
            actor,
            store.list_executions(incident_id),
            incident["status"],
        )
        if result.status != STATUS_EXECUTED:
            _event(
                incident_id,
                EVENT_ACTION_REFUSED,
                actor,
                result.reason,
                {"plan_id": plan.get("id"), "action_id": action_id},
            )
            raise _err(
                409,
                result.error_code or "INVALID_TRANSITION",
                result.reason,
            )
        store.record_execution(
            incident_id,
            str(key),
            action.id,
            action.ladder_level,
            action.target,
            actor,
            result.outcome or {},
        )
        _event(
            incident_id,
            EVENT_ACTION_EXECUTED,
            actor,
            result.reason,
            {
                "plan_id": plan.get("id"),
                "action_id": action.id,
                "outcome": result.outcome,
            },
        )
        return {
            "status": STATUS_EXECUTED,
            "action_id": action.id,
            "idempotency_key": key,
            "outcome": result.outcome,
            "reason": result.reason,
        }

    @app.post("/incidents/{incident_id}/actions")
    def actions(incident_id: str, body: dict) -> dict:
        return _act(incident_id, body)

    @app.post("/incidents/{incident_id}/execute")
    def execute_alias(incident_id: str, body: dict) -> dict:
        return _act(incident_id, body)

    @app.post("/incidents/{incident_id}/verification")
    def verification(incident_id: str, body: dict) -> dict:
        """Record a verified recovery, or return the incident to
        planning. The caller supplies the post-action observation
        window (in production: fresh live telemetry); the platform
        recomputes the honest indicator on it and compares it with
        the objective. A successful action is not a recovery."""
        actor = str(body.get("actor") or "sre-demo")
        observations = body.get("observations")
        if not isinstance(observations, list) or not observations:
            raise _err(
                422,
                "INVALID_INPUT",
                "field 'observations' is required: a post-action "
                "observation window (named-field rows, as in the "
                "fixtures)",
            )
        incident = _load_incident(incident_id)
        if incident["status"] != STATUS_VERIFYING:
            raise _err(
                409,
                "INVALID_TRANSITION",
                f"cannot verify while the incident is "
                f"{incident['status']}; verification happens from "
                f"VERIFYING, after an action executed",
            )
        window_start = str(body.get("window_start") or "post-action")
        window_end = str(body.get("window_end") or "post-action")
        try:
            sli = compute_sli(
                incident_id, window_start, window_end,
                observations, config.exclusions,
            )
        except (TypeError, ValueError, KeyError) as exc:
            raise _err(
                422, "INVALID_INPUT", f"observations are malformed: {exc}"
            ) from exc
        recovered, reason = verify_recovery(
            sli.honest_error_rate, config.slo.allowed_error_rate
        )
        source = str(body.get("source") or "operator-supplied")
        if recovered:
            decision_state = dict(incident["decision_state"])
            decision_state["verification"] = "recovered"
            store.update_incident(incident_id, decision_state=decision_state)
            _event(
                incident_id,
                EVENT_RECOVERY_VERIFIED,
                actor,
                reason,
                {
                    "post_action_sli": sli.to_dict(),
                    "source": source,
                },
            )
            return _incident_view(incident_id)
        failed = int(incident["failed_verifications"]) + 1
        decision_state = dict(incident["decision_state"])
        decision_state["verification"] = "failed"
        if failed >= config.remediation.max_failed_verifications:
            store.update_incident(
                incident_id,
                failed_verifications=failed,
                decision_state=decision_state,
            )
            _move(incident_id, "ESCALATED")
            _event(
                incident_id,
                EVENT_INCIDENT_ESCALATED,
                actor,
                f"verification failed {failed} times: {reason} — "
                f"escalating rather than looping",
                {"post_action_sli": sli.to_dict(), "source": source},
            )
        else:
            store.update_incident(
                incident_id,
                failed_verifications=failed,
                decision_state=decision_state,
            )
            _event(
                incident_id,
                EVENT_INDICATOR_COMPUTED,
                actor,
                f"verification failed ({failed} of "
                f"{config.remediation.max_failed_verifications}): "
                f"{reason} — returning to PLANNING with a recorded "
                f"reason; a new plan is required, the failed action "
                f"is not re-proposed",
                {"post_action_sli": sli.to_dict(), "source": source},
            )
            _move(incident_id, STATUS_PLANNING)
        return _incident_view(incident_id)

    @app.post("/incidents/{incident_id}/closure")
    def closure(incident_id: str, body: dict) -> dict:
        """Close the incident, stating the recovery and the budget
        consumed. Refuses if no verification is recorded (R6)."""
        actor = str(body.get("actor") or "sre-demo")
        note = str(body.get("note", "") or "")
        incident = _load_incident(incident_id)
        verified = incident["decision_state"].get("verification") == "recovered"
        allowed, reason = closure_allowed(incident["status"], verified)
        if not allowed:
            _event(
                incident_id,
                EVENT_ACTION_REFUSED,
                actor,
                f"closure refused: {reason}",
            )
            raise _err(
                409,
                "CLOSURE_REQUIRES_VERIFICATION",
                reason,
                "Record a verified recovery first "
                "(POST /incidents/{id}/verification).",
            )
        decision_state = dict(incident["decision_state"])
        decision_state["closure"] = "granted"
        store.update_incident(incident_id, decision_state=decision_state)
        _move(incident_id, STATUS_RESOLVED)
        budget_total = burn_core.budget_total_failures(config.slo)
        _event(
            incident_id,
            EVENT_INCIDENT_RESOLVED,
            actor,
            f"closed by {actor}"
            + (f": {note}" if note else "")
            + f" — recovery verified; error budget consumed "
            f"{incident['error_budget_consumed']} of {budget_total} "
            f"({incident['error_budget_consumed'] / budget_total:.2%} "
            f"of the 30-day budget)",
            {
                "error_budget_consumed": incident["error_budget_consumed"],
                "error_budget_remaining": incident["error_budget_remaining"],
            },
        )
        return _incident_view(incident_id)

    @app.get("/history/{entity_id}")
    def history(entity_id: str) -> dict:
        """Decision history for an incident, plan or action."""
        events = store.list_history(entity_id)
        if not events and store.get_incident(entity_id) is None:
            raise _err(
                404,
                "NOT_FOUND",
                f"unknown incident, plan or action {entity_id!r}",
            )
        return {"entity_id": entity_id, "events": events}

    ui_dir = Path(__file__).resolve().parent.parent / "ui"
    if ui_dir.is_dir():
        app.mount("/ui", StaticFiles(directory=str(ui_dir)), name="ui")

        @app.get("/")
        def index() -> FileResponse:
            return FileResponse(str(ui_dir / "index.html"))

    return app


# Default app for `uvicorn app.api.main:app`.
app = create_app(
    config_path=Path(__file__).resolve().parent.parent.parent / "config.yaml",
    fixtures_dir=Path(__file__).resolve().parent.parent.parent / "fixtures",
    db_path=Path(__file__).resolve().parent.parent.parent / "data" / "cha-bagan.db",
)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.api.main:app", host="127.0.0.1", port=8000, reload=True)
