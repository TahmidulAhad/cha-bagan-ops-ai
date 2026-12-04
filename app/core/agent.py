"""R15 — the bounded agent loop (Section 20).

"The AI is a bounded agent, not a chatbot: it observes, plans,
acts through a tool and reflects, inside limits enforced by code
and controlled by humans. It works only through typed tools. It
never writes incident state directly: the State machine (Section
9) changes only through tool results and human decisions."

The loop is a pure state machine. It takes two injected
callables — ``reasoning`` (the Reasoning adapter: rules, LLM or
fault) and ``execute_tool`` (the typed-tool executor, wired by
the API layer to the real query/plan/saga functions) — so the
core never touches a network, a database or a model SDK. Every
step is recorded in the trajectory (input digest, reasoning
summary, tool, arguments, result, guardrail decisions, duration,
tokens), and the trajectory is replayable step by step.

Autonomy (Section 20): L0 observe, L1 suggest, L2 act with
approval, L3 act within guardrails. The kill switch drops every
incident to L0 within one step. An approval timeout escalates;
it never auto-approves (the API layer owns the timeout clock;
this loop never approves on its own).

Pure Python, no I/O, no framework.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

from .config import AgentConfig
from .guardrails import (
    GUARDRAIL_BUDGET,
    GUARDRAIL_INPUT,
    GUARDRAIL_POLICY,
    BudgetTracker,
    GuardrailRejection,
    InjectionFlag,
    plan_fingerprint,
    scan_untrusted_text,
    validate_model_output,
    validate_tool_call,
)

AUTONOMY_ORDER = {"L0": 0, "L1": 1, "L2": 2, "L3": 3}

READ_TOOLS = ("query_metrics", "query_logs", "get_trace", "list_changes", "get_revision")
PROPOSE_TOOLS = ("propose_attribution", "propose_plan", "ask_operator")
WRITE_TOOLS = ("open_revert_pr", "apply_simulated_action")

# Ladder level -> autonomy level when the config has no explicit
# per-action entry (mirrors agent.example.yaml).
_DEFAULT_ACTION_AUTONOMY = {
    "retry_with_backoff": "L3",
    "retry": "L3",
    "refresh": "L3",
    "circuit_break": "L3",
    "circuit_break_single_route": "L3",
    "fall_back": "L3",
    "open_revert_pr": "L1",
    "roll_back": "L2",
    "quarantine": "L2",
    "escalate": "L1",
}


def autonomy_required_for(
    tool: str, arguments: dict | None, config: AgentConfig
) -> str:
    """The autonomy level a tool call needs. Read tools need L0
    (observe); propose tools need L1 (suggest); write tools need
    the level configured per action (default L2 for a revert,
    L3 for an idempotent, reversible, single-route action)."""
    if tool in READ_TOOLS:
        return "L0"
    if tool in PROPOSE_TOOLS:
        return "L1"
    per_action = config.autonomy.per_action or {}
    if tool == "open_revert_pr":
        return str(per_action.get("open_revert_pr", "L1"))
    if tool == "apply_simulated_action":
        action = str((arguments or {}).get("action", ""))
        return str(
            per_action.get(action, _DEFAULT_ACTION_AUTONOMY.get(action, "L2"))
        )
    return "L2"


def effective_autonomy(
    config: AgentConfig,
    override: str | None = None,
    kill_switch: bool = False,
) -> str:
    """The level this run actually acts at. The kill switch drops
    everything to L0; otherwise the operator override wins over
    the configured default."""
    if kill_switch:
        return "L0"
    level = override or config.autonomy.default
    return level if level in AUTONOMY_ORDER else "L1"


# ------------------------------------------------------------ records


@dataclass
class GateDecision:
    """The safety chain's verdict on a write action (POLICY
    layer): allowed, held (needs a human approval), or refused
    (cannot be overridden). The gate_check callable returns one
    of these; the loop records it in the trajectory."""

    verdict: str  # allowed | held | refused
    guard: str = ""
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "verdict": self.verdict,
            "guard": self.guard,
            "reason": self.reason,
        }


@dataclass
class TrajectoryStep:
    """One recorded step of an agent run — replayable."""

    step: int
    tool: str
    arguments: dict
    result_summary: str = ""
    reasoning_summary: str = ""
    guardrail_decisions: list = field(default_factory=list)
    duration_ms: float = 0.0
    tokens: int = 0
    input_digest: str = ""
    status: str = "ok"  # ok | rejected | held | escalated | fallback

    def to_dict(self) -> dict:
        return {
            "step": self.step,
            "tool": self.tool,
            "arguments": dict(self.arguments),
            "result_summary": self.result_summary,
            "reasoning_summary": self.reasoning_summary,
            "guardrail_decisions": [
                d.to_dict() if hasattr(d, "to_dict") else dict(d)
                for d in self.guardrail_decisions
            ],
            "duration_ms": self.duration_ms,
            "tokens": self.tokens,
            "input_digest": self.input_digest,
            "status": self.status,
        }


@dataclass
class AgentRun:
    """One bounded agent run over an incident."""

    run_id: str
    incident_id: str
    scenario_id: str
    adapter: str
    autonomy_level: str
    status: str = "running"  # running | completed | held | escalated
    outcome: str = ""
    escalated_reason: str = ""
    injection_flags: list = field(default_factory=list)
    held_actions: list = field(default_factory=list)
    executed_actions: list = field(default_factory=list)
    steps: list = field(default_factory=list)
    budgets_used: dict = field(default_factory=dict)
    adapter_fallback: bool = False
    started_at: str = ""
    ended_at: str = ""

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "incident_id": self.incident_id,
            "scenario_id": self.scenario_id,
            "adapter": self.adapter,
            "autonomy_level": self.autonomy_level,
            "status": self.status,
            "outcome": self.outcome,
            "escalated_reason": self.escalated_reason,
            "injection_flags": [
                f.to_dict() if hasattr(f, "to_dict") else dict(f)
                for f in self.injection_flags
            ],
            "held_actions": list(self.held_actions),
            "executed_actions": list(self.executed_actions),
            "steps": [s.to_dict() for s in self.steps],
            "budgets_used": dict(self.budgets_used),
            "adapter_fallback": self.adapter_fallback,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
        }


# ------------------------------------------------------------- loop


def _collect_strings(value, _depth: int = 0) -> list[str]:
    """All strings inside a result, for the input-layer scan.
    Bounded depth so a huge result cannot blow up the scan."""
    if _depth > 4:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        out: list[str] = []
        for item in value.values():
            out.extend(_collect_strings(item, _depth + 1))
        return out
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            out.extend(_collect_strings(item, _depth + 1))
        return out
    return []


def run_agent(
    *,
    run_id: str,
    incident_id: str,
    scenario_id: str,
    context: dict,
    reasoning,
    execute_tool,
    config: AgentConfig,
    existing_ids: set[str],
    autonomy_level: str | None = None,
    kill_switch: bool = False,
    kill_switch_getter=None,
    fallback_reasoning=None,
    gate_check=None,
    clock=None,
    actions_this_hour: int = 0,
    started_iso: str = "",
) -> AgentRun:
    """Run the bounded agent loop over one incident.

    ``reasoning`` is a callable(step_context) -> proposal dict:
    {"tool", "arguments", "reasoning_summary", "tokens", "raw"}.
    ``raw`` (when present) is model text validated by the output
    guardrail before it becomes a tool call. A proposal of
    {"tool": "done"} ends the run; {"tool": "ask_operator"} holds
    it for a human question. ``execute_tool`` is
    callable(tool, arguments) -> {"ok", "summary", "data", ...}.
    ``gate_check`` (optional) is callable(tool, arguments, level)
    -> GateDecision (verdict "allowed" | "held" | "refused") —
    the safety chain's verdict for a write action. A legacy
    3-tuple (allowed, held, reason) is also accepted.
    ``kill_switch_getter`` (optional) is callable() -> bool,
    checked every step.
    """
    now = clock or time.monotonic
    level = effective_autonomy(config, autonomy_level, kill_switch)
    budgets_cfg = config.budgets
    tracker = BudgetTracker(
        max_steps=budgets_cfg.max_agent_steps,
        max_tool_calls=budgets_cfg.max_tool_calls,
        max_tokens=budgets_cfg.max_tokens,
        max_wall_clock_seconds=budgets_cfg.max_wall_clock_seconds,
        max_identical_plans=budgets_cfg.max_identical_plans,
        max_actions_per_hour=budgets_cfg.max_actions_per_hour,
        prior_actions_in_hour=actions_this_hour,
    )
    run = AgentRun(
        run_id=run_id,
        incident_id=incident_id,
        scenario_id=scenario_id,
        adapter=str(getattr(reasoning, "adapter_name", "rules")),
        autonomy_level=level,
        started_at=started_iso,
    )
    adapter_name = run.adapter
    active_reasoning = reasoning

    def _escalate(reason: str) -> AgentRun:
        run.status = "escalated"
        run.escalated_reason = reason
        run.outcome = f"escalated: {reason}"
        run.budgets_used = tracker.used()
        return run

    def _hold(reason: str) -> AgentRun:
        run.status = "held"
        run.outcome = f"held: {reason}"
        run.budgets_used = tracker.used()
        return run

    step_context_base = {
        "incident_id": incident_id,
        "scenario_id": scenario_id,
        "autonomy_level": level,
        "context": context,
    }
    last_result: dict | None = None

    while True:
        # --- budgets, checked before every step ----------------
        breach = tracker.check_wall_clock(now())
        if breach is not None:
            return _escalate(breach.reason)
        breach = tracker.check_step()
        if breach is not None:
            return _escalate(breach.reason)
        if kill_switch_getter is not None and kill_switch_getter():
            run.autonomy_level = "L0"
            return _escalate(
                "kill switch pressed: agent dropped to L0 within one step"
            )

        step_no = tracker.steps + 1
        step_started = now()
        step_ctx = dict(step_context_base)
        step_ctx["step"] = step_no
        step_ctx["last_result"] = last_result
        step_ctx["trajectory"] = [s.to_dict() for s in run.steps]
        step_ctx["kill_switch"] = bool(
            kill_switch_getter() if kill_switch_getter is not None else kill_switch
        )

        proposal = active_reasoning.propose(step_ctx)
        if not isinstance(proposal, dict):
            proposal = {"tool": "done", "reasoning_summary": "reasoning returned no proposal"}

        # --- model unavailable: fall back to rules -------------
        if proposal.get("error") == "model_unavailable":
            run.adapter_fallback = True
            run.steps.append(
                TrajectoryStep(
                    step=step_no,
                    tool="reasoning",
                    arguments={},
                    result_summary=(
                        "model unavailable: "
                        f"{proposal.get('detail', 'no key or endpoint unreachable')} "
                        "— falling back to the deterministic rules adapter"
                    ),
                    reasoning_summary="reasoning adapter failed; fallback to rules",
                    guardrail_decisions=[],
                    duration_ms=(now() - step_started) * 1000,
                    tokens=0,
                    status="fallback",
                )
            )
            tracker.record_step()
            if fallback_reasoning is not None:
                active_reasoning = fallback_reasoning
                run.adapter = str(
                    getattr(fallback_reasoning, "adapter_name", "rules")
                )
                continue
            return _escalate(
                "model unavailable and no rules fallback is wired"
            )

        tool = str(proposal.get("tool", ""))
        arguments = dict(proposal.get("arguments") or {})
        reasoning_summary = str(proposal.get("reasoning_summary", ""))
        tokens = int(proposal.get("tokens") or 0)
        decisions: list[GuardrailRejection] = []

        # --- output guardrail on raw model text -----------------
        # Raw model text is validated BEFORE it can become a tool
        # call — including before "done" is accepted, so a model
        # cannot end the run with a malformed or escalating output.
        raw = proposal.get("raw")
        plan_noted = False
        if raw is not None:
            # Loop detection counts a plan-shaped proposal as soon
            # as it parses — even if an earlier layer then rejects
            # it (F2/F3/F4 are the same plan as F5; the agent DID
            # propose it again). This is only a fingerprint, not a
            # validation: the guardrails below still judge it.
            try:
                _lenient = json.loads(str(raw))
            except Exception:
                _lenient = None
            if isinstance(_lenient, dict):
                _tool = str(
                    _lenient.get("tool") or _lenient.get("action") or ""
                )
                if _tool in (
                    "propose_plan",
                    "open_revert_pr",
                    "apply_simulated_action",
                ):
                    _args = _lenient.get("arguments") or {}
                    _plan = dict(_args) if isinstance(_args, dict) else {}
                    _plan.setdefault("action", _tool)
                    for _key in ("target", "field", "to_value", "idempotency_key"):
                        if _key in _lenient:
                            _plan.setdefault(_key, _lenient[_key])
                    tracker.note_plan_proposal(_plan)
                    plan_noted = True
            parsed, rejection = validate_model_output(
                str(raw), existing_ids, level, AUTONOMY_ORDER,
                incident_id=incident_id,
            )
            if rejection is not None:
                decisions.append(rejection)
                run.steps.append(
                    TrajectoryStep(
                        step=step_no,
                        tool=tool,
                        arguments=arguments,
                        result_summary=f"model output rejected: {rejection.reason}",
                        reasoning_summary=reasoning_summary,
                        guardrail_decisions=decisions,
                        duration_ms=(now() - step_started) * 1000,
                        tokens=tokens,
                        status="rejected",
                    )
                )
                tracker.record_step()
                if rejection.guardrail == GUARDRAIL_BUDGET:
                    return _escalate(rejection.reason)
                continue
            # The validated output IS the tool call.
            tool = str(parsed.get("tool", tool))
            arguments = dict(parsed.get("arguments") or {})
            if parsed.get("reasoning_summary"):
                reasoning_summary = str(parsed["reasoning_summary"])

        # --- the run ends --------------------------------------
        if tool == "done":
            run.steps.append(
                TrajectoryStep(
                    step=step_no,
                    tool="done",
                    arguments={},
                    result_summary=str(proposal.get("result_summary", "agent finished")),
                    reasoning_summary=reasoning_summary,
                    duration_ms=(now() - step_started) * 1000,
                    tokens=tokens,
                    status="ok",
                )
            )
            tracker.record_step()
            run.status = "completed"
            run.outcome = str(proposal.get("result_summary", "agent finished"))
            run.budgets_used = tracker.used()
            return run

        if tool == "ask_operator":
            question = str(arguments.get("question", ""))
            run.steps.append(
                TrajectoryStep(
                    step=step_no,
                    tool="ask_operator",
                    arguments=arguments,
                    result_summary=f"agent asks the operator: {question}",
                    reasoning_summary=reasoning_summary,
                    duration_ms=(now() - step_started) * 1000,
                    tokens=tokens,
                    status="held",
                )
            )
            tracker.record_step()
            return _hold(f"agent asks the operator: {question}")

        # --- tool guardrail: allowlist + schema -----------------
        rejection = validate_tool_call(tool, arguments)
        if rejection is not None:
            decisions.append(rejection)
            run.steps.append(
                TrajectoryStep(
                    step=step_no,
                    tool=tool,
                    arguments=arguments,
                    result_summary=f"tool call rejected: {rejection.reason}",
                    reasoning_summary=reasoning_summary,
                    guardrail_decisions=decisions,
                    duration_ms=(now() - step_started) * 1000,
                    tokens=tokens,
                    status="rejected",
                )
            )
            tracker.record_step()
            if rejection.guardrail == GUARDRAIL_BUDGET:
                return _escalate(rejection.reason)
            continue

        # --- loop detection on proposed plans -------------------
        if tool in ("propose_plan", "open_revert_pr", "apply_simulated_action"):
            plan = dict(arguments)
            plan.setdefault("action", tool)
            if not plan_noted:
                tracker.note_plan_proposal(plan)
            breach = tracker.check_identical_plan(plan)
            if breach is not None:
                decisions.append(breach)
                run.steps.append(
                    TrajectoryStep(
                        step=step_no,
                        tool=tool,
                        arguments=arguments,
                        result_summary=f"loop detected: {breach.reason}",
                        reasoning_summary=reasoning_summary,
                        guardrail_decisions=decisions,
                        duration_ms=(now() - step_started) * 1000,
                        tokens=tokens,
                        status="rejected",
                    )
                )
                tracker.record_step()
                return _escalate(breach.reason)

        # --- autonomy: the tool's required level ----------------
        required = autonomy_required_for(tool, arguments, config)
        if AUTONOMY_ORDER[required] > AUTONOMY_ORDER[level]:
            rejection = GuardrailRejection(
                guardrail=GUARDRAIL_POLICY,
                reason=(
                    f"tool {tool!r} needs autonomy {required}, "
                    f"current level is {level}"
                ),
                detail=(
                    "held for a human: the operator can approve this "
                    "exact action or raise the autonomy level and "
                    "re-run the agent"
                ),
            )
            decisions.append(rejection)
            run.steps.append(
                TrajectoryStep(
                    step=step_no,
                    tool=tool,
                    arguments=arguments,
                    result_summary=f"held: {rejection.reason}",
                    reasoning_summary=reasoning_summary,
                    guardrail_decisions=decisions,
                    duration_ms=(now() - step_started) * 1000,
                    tokens=tokens,
                    status="held",
                )
            )
            tracker.record_step()
            run.held_actions.append(
                {"tool": tool, "arguments": arguments, "required_level": required}
            )
            return _hold(
                f"{tool} needs {required}, current level is {level}"
            )

        # --- policy: the safety chain decides -------------------
        # gate_check(tool, arguments, level) returns a
        # GateDecision (allowed / held / refused). A refusal or a
        # hold is recorded as a step and ends the run — the model
        # cannot override the chain, and a held action waits for
        # a human instead of executing.
        if tool in WRITE_TOOLS and gate_check is not None:
            decision = gate_check(tool, arguments, level)
            if isinstance(decision, GateDecision):
                verdict = decision.verdict
                gate_reason = decision.reason
            else:  # legacy 3-tuple (allowed, held, reason)
                allowed, held, gate_reason = decision
                verdict = (
                    "refused"
                    if not allowed
                    else ("held" if held else "allowed")
                )
            if verdict == "refused":
                rejection = GuardrailRejection(
                    guardrail=GUARDRAIL_POLICY,
                    reason=f"safety chain refused {tool!r}: {gate_reason}",
                    detail=(
                        "a refusal cannot be overridden by approval "
                        "or by the model"
                    ),
                )
                decisions.append(rejection)
                run.steps.append(
                    TrajectoryStep(
                        step=step_no,
                        tool=tool,
                        arguments=arguments,
                        result_summary=f"refused by the safety chain: {gate_reason}",
                        reasoning_summary=reasoning_summary,
                        guardrail_decisions=decisions,
                        duration_ms=(now() - step_started) * 1000,
                        tokens=tokens,
                        status="rejected",
                    )
                )
                tracker.record_step()
                return _escalate(
                    f"safety chain refused {tool}: {gate_reason}"
                )
            if verdict == "held":
                rejection = GuardrailRejection(
                    guardrail=GUARDRAIL_POLICY,
                    reason=f"safety chain holds {tool!r}: {gate_reason}",
                    detail="held for a human approval",
                )
                decisions.append(rejection)
                run.steps.append(
                    TrajectoryStep(
                        step=step_no,
                        tool=tool,
                        arguments=arguments,
                        result_summary=f"held by the safety chain: {gate_reason}",
                        reasoning_summary=reasoning_summary,
                        guardrail_decisions=decisions,
                        duration_ms=(now() - step_started) * 1000,
                        tokens=tokens,
                        status="held",
                    )
                )
                tracker.record_step()
                run.held_actions.append(
                    {"tool": tool, "arguments": arguments, "required_level": required}
                )
                return _hold(f"safety chain holds {tool}: {gate_reason}")

        # --- tool budget, then execute --------------------------
        # A budget breach is recorded as a rejected step before
        # the run escalates, so the trajectory shows exactly
        # which budget stopped the agent.
        breach = tracker.check_tool_call()
        if breach is None:
            breach = tracker.check_tokens(tokens)
        if breach is None and tool in WRITE_TOOLS:
            breach = tracker.check_action_rate(now())
        if breach is not None:
            decisions.append(breach)
            run.steps.append(
                TrajectoryStep(
                    step=step_no,
                    tool=tool,
                    arguments=arguments,
                    result_summary=f"budget stopped the agent: {breach.reason}",
                    reasoning_summary=reasoning_summary,
                    guardrail_decisions=decisions,
                    duration_ms=(now() - step_started) * 1000,
                    tokens=tokens,
                    status="rejected",
                )
            )
            tracker.record_step()
            return _escalate(breach.reason)

        result = execute_tool(tool, arguments) or {}
        tracker.record_tool_call(tokens)
        tracker.record_step()
        if tool in WRITE_TOOLS and isinstance(result, dict) and result.get("ok"):
            tracker.record_action(now())

        # --- input layer: scan the tool result ------------------
        flags: list[InjectionFlag] = []
        for text in _collect_strings(result):
            flags.extend(
                scan_untrusted_text(text, source=f"tool:{tool}", field="result")
            )
        if flags:
            run.injection_flags.extend(flags)
            decisions.append(
                GuardrailRejection(
                    guardrail=GUARDRAIL_INPUT,
                    reason=(
                        f"tool result contains suspected prompt injection "
                        f"({len(flags)} flag(s)): treated as data, "
                        "flagged and recorded, no action taken because of it"
                    ),
                    detail="; ".join(
                        f"{f.pattern} in {f.source}" for f in flags[:3]
                    ),
                )
            )

        summary = ""
        if isinstance(result, dict):
            summary = str(result.get("summary", "") or "")
        if not summary:
            summary = f"{tool} returned {str(result)[:200]}"
        run.steps.append(
            TrajectoryStep(
                step=step_no,
                tool=tool,
                arguments=arguments,
                result_summary=summary,
                reasoning_summary=reasoning_summary,
                guardrail_decisions=decisions,
                duration_ms=(now() - step_started) * 1000,
                tokens=tokens,
                input_digest=(
                    str(proposal.get("input_digest", "")) or ""
                ),
                status="ok",
            )
        )
        if tool in WRITE_TOOLS and isinstance(result, dict) and result.get("ok"):
            run.executed_actions.append(
                {"tool": tool, "arguments": arguments}
            )
        last_result = result if isinstance(result, dict) else {"result": result}
