"""Reasoning adapter: deterministic rules (R15, Section 19).

The rules adapter drives the agent through the fixed, typed-tool
sequence — observe (metrics, logs, trace, changes), propose an
attribution from the evidence the platform already computed,
propose a plan, then (only at L3, only for an idempotent,
reversible, single-route action) execute it. It never invents a
tool, a value or a probability: every argument comes from the
incident context the API layer computed, so the trajectory is
reproducible step for step.

This adapter is also the fallback: when the LLM adapter reports
model_unavailable, the loop swaps to rules and says so in the
trajectory. ``reasoning.adapter: rules`` keeps the workflow
usable; it does not replace demonstrating the AI component
(API.md) — that is what the LLM adapter is for.
"""

from __future__ import annotations

from ..core.evidence import DEFAULT_QUERIES

adapter_name = "rules"


class RulesReasoning:
    """Deterministic reasoning: the fixed tool sequence."""

    adapter_name = "rules"

    def propose(self, step_context: dict) -> dict:
        step = int(step_context.get("step", 1))
        context = step_context.get("context") or {}
        scenario_id = str(step_context.get("scenario_id", ""))
        incident_id = str(step_context.get("incident_id", ""))
        level = str(step_context.get("autonomy_level", "L1"))
        data = context.get("data") or {}
        attribution = context.get("attribution") or {}
        plan = context.get("plan") or {}
        last = step_context.get("last_result") or {}

        def _done(summary: str) -> dict:
            return {
                "tool": "done",
                "arguments": {},
                "reasoning_summary": summary,
                "result_summary": summary,
                "tokens": 0,
            }

        if step == 1:
            return {
                "tool": "query_metrics",
                "arguments": {
                    "query": DEFAULT_QUERIES[0],
                    "scenario": scenario_id,
                },
                "reasoning_summary": (
                    "Observe: query the error-rate series at the edge "
                    "to confirm the failure signal before attributing."
                ),
                "tokens": 0,
            }
        if step == 2:
            return {
                "tool": "query_logs",
                "arguments": {
                    "query": DEFAULT_QUERIES[1],
                    "scenario": scenario_id,
                },
                "reasoning_summary": (
                    "Observe: query the error log lines for the "
                    "failure signature."
                ),
                "tokens": 0,
            }
        if step == 3:
            trace_id = ""
            spans = data.get("spans") or []
            for span in spans:
                status = str(
                    (span.get("attributes") or {}).get("status", "")
                    or span.get("status", "")
                )
                if status == "error":
                    trace_id = str(span.get("trace_id", ""))
                    break
            if not trace_id and spans:
                trace_id = str(spans[0].get("trace_id", ""))
            return {
                "tool": "get_trace",
                "arguments": {"trace_id": trace_id},
                "reasoning_summary": (
                    "Observe: fetch the error trace to see which span "
                    "is missing — the missing SERVER span is evidence."
                ),
                "tokens": 0,
            }
        if step == 4:
            return {
                "tool": "list_changes",
                "arguments": {"scenario": scenario_id},
                "reasoning_summary": (
                    "Correlate: list the change events from all four "
                    "sources before naming a cause."
                ),
                "tokens": 0,
            }
        if step == 5:
            if str(attribution.get("status", "")) == "NEEDS_REVIEW":
                return {
                    "tool": "ask_operator",
                    "arguments": {
                        "question": str(
                            attribution.get("reason", "evidence is insufficient")
                        )
                    },
                    "reasoning_summary": (
                        "The evidence does not support an attribution; "
                        "ask the operator one specific question instead "
                        "of guessing."
                    ),
                    "tokens": 0,
                }
            top = attribution.get("top_candidate") or {}
            change_event = attribution.get("change_event") or {}
            evidence = [
                str(link.get("id", ""))
                for link in attribution.get("evidence", []) or []
            ]
            evidence = [e for e in evidence if e]
            if top:
                evidence.append(str(top.get("id", "")))
            if change_event.get("id"):
                evidence.append(str(change_event["id"]))
            return {
                "tool": "propose_attribution",
                "arguments": {
                    "object": str(top.get("object", "")),
                    "field": str(top.get("field", "")),
                    "previous_value": str(top.get("previous", "")),
                    "current_value": str(top.get("current", "")),
                    "change_event": str(
                        top.get("id", "") or change_event.get("id", "")
                    ),
                    "evidence": sorted(set(evidence)),
                },
                "reasoning_summary": (
                    "Attribute by mechanism: the ranked candidate the "
                    "evidence supports, with its discriminator."
                ),
                "tokens": 0,
            }
        if step == 6:
            actions = plan.get("actions") or []
            if not actions:
                return _done(
                    "No plan is available for this incident; the agent "
                    "stops after the attribution."
                )
            return {
                "tool": "propose_plan",
                "arguments": {
                    "incident_id": incident_id,
                    "actions": actions,
                },
                "reasoning_summary": (
                    "Propose the recovery-ladder plan for the "
                    "attributed mechanism, least invasive first."
                ),
                "tokens": 0,
            }
        if step == 7:
            # Only at L3, and only for an idempotent, reversible,
            # single-route action the plan itself offers: execute
            # it, then report. At L1/L2 the plan stays a proposal
            # for a human.
            proposed = (last.get("data") or {}).get("plan") or {}
            actions = proposed.get("actions") or []
            if level == "L3" and actions:
                first = actions[0]
                action = str(first.get("level", first.get("action", "")))
                if action in ("retry", "refresh", "circuit_break"):
                    return {
                        "tool": "apply_simulated_action",
                        "arguments": {
                            "incident_id": incident_id,
                            "action": action,
                            "target": str(first.get("target", "")),
                            "idempotency_key": str(
                                first.get("idempotency_key", "")
                            ),
                            "dry_run": False,
                        },
                        "reasoning_summary": (
                            f"L3 within guardrails: execute the "
                            f"idempotent, reversible {action} action "
                            "and report."
                        ),
                        "tokens": 0,
                    }
            return _done(
                "Plan proposed; a human confirms it before anything "
                "executes (autonomy is not L3, or no L3 action is offered)."
            )
        return _done("Agent finished the bounded loop.")
