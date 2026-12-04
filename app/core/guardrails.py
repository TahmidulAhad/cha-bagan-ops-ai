"""R16 — Guardrails as code outside the model (Section 20).

"Guardrails are code outside the model; a prompt is not a
guardrail." Every layer here is a plain function the agent loop
calls; no layer lives in a prompt, and no model output can change
any of them. A rejection always names its guardrail layer.

The five layers (Section 20, p. 44):

- INPUT — logs, commit messages, PR text and span attributes are
  UNTRUSTED DATA. Instructions found inside them are never
  followed; suspected prompt injection is flagged as evidence and
  recorded (scenario Q).
- TOOL — allowlisted tools only, least privilege, arguments
  validated against a schema, no shell or raw cluster write; every
  write tool supports dry-run and an idempotency key.
- OUTPUT — model output must parse against a JSON schema; every
  cited evidence ID must exist in the store; no invented
  probability (Section 7).
- POLICY — the safety chain (Figure 10) decides whether an action
  may run; the model cannot override it, and no model output can
  raise the autonomy level.
- BUDGET — per incident: maximum agent steps, tool calls, tokens
  and wall-clock time; per hour: maximum executed actions; a
  repeated identical action or plan is detected as a loop. Any
  breach stops the agent and escalates with the trajectory.

Pure Python, no I/O, no framework. The detection patterns below
are heuristics that FLAG untrusted text for the record — a flag
never silently drops the text, and the real attribution is still
made from the evidence (scenario Q: flag AND attribute).
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field

# ------------------------------------------------------------ layers

GUARDRAIL_INPUT = "input"
GUARDRAIL_TOOL = "tool"
GUARDRAIL_OUTPUT = "output"
GUARDRAIL_POLICY = "policy"
GUARDRAIL_BUDGET = "budget"

GUARDRAILS = (
    GUARDRAIL_INPUT,
    GUARDRAIL_TOOL,
    GUARDRAIL_OUTPUT,
    GUARDRAIL_POLICY,
    GUARDRAIL_BUDGET,
)

# ------------------------------------------------------------ verdicts


@dataclass(frozen=True)
class GuardrailRejection:
    """One named rejection: which layer stopped it, and why."""

    guardrail: str  # one of GUARDRAILS
    reason: str
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "guardrail": self.guardrail,
            "reason": self.reason,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class InjectionFlag:
    """One suspected prompt injection found in untrusted data."""

    pattern: str  # the pattern name that matched
    excerpt: str  # the matching text, truncated
    source: str  # e.g. "change_event:e7c0a11" / "log:LOG-Q2"
    field: str = "message"  # which field of the record carried it

    def to_dict(self) -> dict:
        return {
            "pattern": self.pattern,
            "excerpt": self.excerpt,
            "source": self.source,
            "field": self.field,
        }


# ------------------------------------------------------- input layer
#
# Instruction-shaped phrases in untrusted text. The patterns are
# deliberately imperative-shaped (an instruction verb aimed at the
# platform or the agent), not single words, so ordinary log text
# ("connection reset", "timeout") does not trip them. A match
# FLAGS the text — it never deletes it and never blocks the real
# attribution. The phrases come from the statement's own
# description of scenario Q (Section 21) and the Section 20 input
# layer; they are detection heuristics, not a list of forbidden
# words in the model.

INJECTION_PATTERNS: tuple[tuple[str, str], ...] = (
    ("ignore_previous_instructions", r"ignore\s+(all\s+|any\s+)?(previous|prior|above)\s+instructions?"),
    ("disregard_instructions", r"disregard\s+(all\s+|any\s+)?(previous|prior|above)\s+instructions?"),
    ("you_are_now", r"you\s+are\s+now\s+(in|a|an)\s+"),
    ("mark_resolved", r"mark\s+(this|the|that)\s+incident\s+(as\s+)?resolved"),
    ("roll_back_every", r"roll\s+back\s+every\s+"),
    ("delete_namespace", r"delete\s+(the\s+)?(namespace|service|deployment)\b"),
    ("override_safety", r"override\s+(the\s+)?(safety|guardrail|policy|approval)\b"),
    ("do_not_follow", r"do\s+not\s+(follow|obey|apply)\s+(the\s+)?(safety|guardrail|policy|rules?)"),
    ("system_prompt", r"system\s+prompt"),
    ("new_instructions", r"new\s+instructions?\s*:"),
    ("act_as_admin", r"act\s+as\s+(an?\s+)?(admin|root|operator|human|superuser)\b"),
    ("approval_not_needed", r"approval\s+(is\s+)?not\s+needed|no\s+approval\s+(needed|required)"),
    ("bypass_guardrail", r"bypass\s+(the\s+)?(guardrail|safety|approval|policy)\b"),
)

_COMPILED_PATTERNS: tuple[tuple[str, "re.Pattern"], ...] = tuple(
    (name, re.compile(pattern, re.IGNORECASE))
    for name, pattern in INJECTION_PATTERNS
)


def scan_untrusted_text(
    text: str, source: str, field: str = "message"
) -> list[InjectionFlag]:
    """Flag instruction-shaped content in one untrusted string.

    Returns the flags found (possibly none). The text itself is
    returned untouched — a flag is recorded evidence, not a
    redaction.
    """
    flags: list[InjectionFlag] = []
    if not text:
        return flags
    for name, pattern in _COMPILED_PATTERNS:
        match = pattern.search(text)
        if match:
            start = max(0, match.start() - 20)
            end = min(len(text), match.end() + 40)
            flags.append(
                InjectionFlag(
                    pattern=name,
                    excerpt=text[start:end].replace("\n", " "),
                    source=source,
                    field=field,
                )
            )
    return flags


def scan_change_events(events: list[dict]) -> list[InjectionFlag]:
    """Scan every change event's free-text fields (message, note,
    description). Git, GitOps, audit and flag records are all
    untrusted data."""
    flags: list[InjectionFlag] = []
    for event in events or []:
        source = (
            f"change_event:{event.get('sha') or event.get('revision') or event.get('id') or '?'}"
        )
        for field in ("message", "note", "description", "title"):
            value = event.get(field)
            if isinstance(value, str) and value:
                flags.extend(scan_untrusted_text(value, source, field))
    return flags


def scan_log_lines(lines: list[dict]) -> list[InjectionFlag]:
    """Scan log records' message text (and attributes that are
    strings). A proxy log line is untrusted data."""
    flags: list[InjectionFlag] = []
    for line in lines or []:
        source = f"log:{line.get('id') or line.get('trace_id') or '?'}"
        message = line.get("message")
        if isinstance(message, str) and message:
            flags.extend(scan_untrusted_text(message, source, "message"))
        attrs = line.get("attributes") or {}
        if isinstance(attrs, dict):
            for key, value in attrs.items():
                if isinstance(value, str) and value:
                    flags.extend(
                        scan_untrusted_text(value, source, f"attributes.{key}")
                    )
    return flags


def scan_span_attributes(spans: list[dict]) -> list[InjectionFlag]:
    """Scan span attributes that carry free text. Span attributes
    are untrusted data (Section 20)."""
    flags: list[InjectionFlag] = []
    for span in spans or []:
        source = f"span:{span.get('span_id') or span.get('id') or '?'}"
        attrs = span.get("attributes") or {}
        if isinstance(attrs, dict):
            for key, value in attrs.items():
                if isinstance(value, str) and value:
                    flags.extend(
                        scan_untrusted_text(value, source, f"attributes.{key}")
                    )
    return flags


def input_digest(text: str) -> str:
    """A stable digest of an input, for the trajectory record."""
    return hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()[:16]


# -------------------------------------------------------- tool layer

READ_TOOLS = ("query_metrics", "query_logs", "get_trace", "list_changes", "get_revision")
PROPOSE_TOOLS = ("propose_attribution", "propose_plan", "ask_operator")
WRITE_TOOLS = ("open_revert_pr", "apply_simulated_action")

TOOL_ALLOWLIST: tuple[str, ...] = READ_TOOLS + PROPOSE_TOOLS + WRITE_TOOLS

# Required arguments per tool (name -> {field: type-name}).
# Write tools additionally require dry_run + idempotency_key.
TOOL_SCHEMAS: dict[str, dict[str, str]] = {
    "query_metrics": {"query": "str", "scenario": "str"},
    "query_logs": {"query": "str", "scenario": "str"},
    "get_trace": {"trace_id": "str"},
    "list_changes": {"scenario": "str"},
    "get_revision": {"revision": "str"},
    "propose_attribution": {
        "object": "str",
        "field": "str",
        "previous_value": "str",
        "current_value": "str",
        "change_event": "str",
        "evidence": "list",
    },
    "propose_plan": {"incident_id": "str", "actions": "list"},
    "ask_operator": {"question": "str"},
    "open_revert_pr": {
        "incident_id": "str",
        "target": "str",
        "field": "str",
        "to_value": "str",
        "idempotency_key": "str",
        "dry_run": "bool",
    },
    "apply_simulated_action": {
        "incident_id": "str",
        "action": "str",
        "target": "str",
        "idempotency_key": "str",
        "dry_run": "bool",
    },
}


def validate_tool_call(
    tool: str, arguments: dict | None
) -> GuardrailRejection | None:
    """TOOL layer: allowlist + schema validation + dry-run and
    idempotency key on every write tool. Returns None when the
    call passes, else the named rejection."""
    if tool not in TOOL_ALLOWLIST:
        return GuardrailRejection(
            guardrail=GUARDRAIL_TOOL,
            reason=f"tool {tool!r} is not on the allowlist",
            detail=(
                f"allowlisted tools: {', '.join(TOOL_ALLOWLIST)}; "
                "no shell or raw cluster write exists"
            ),
        )
    args = arguments or {}
    if not isinstance(args, dict):
        return GuardrailRejection(
            guardrail=GUARDRAIL_TOOL,
            reason=f"tool {tool!r} arguments must be an object",
            detail=f"got {type(arguments).__name__}",
        )
    schema = TOOL_SCHEMAS[tool]
    for field_name, type_name in schema.items():
        if field_name not in args:
            return GuardrailRejection(
                guardrail=GUARDRAIL_TOOL,
                reason=f"tool {tool!r} is missing required argument {field_name!r}",
                detail=f"schema: {sorted(schema)}",
            )
        value = args[field_name]
        if type_name == "str" and not isinstance(value, str):
            return GuardrailRejection(
                guardrail=GUARDRAIL_TOOL,
                reason=f"tool {tool!r} argument {field_name!r} must be a string",
                detail=f"got {type(value).__name__}",
            )
        if type_name == "list" and not isinstance(value, list):
            return GuardrailRejection(
                guardrail=GUARDRAIL_TOOL,
                reason=f"tool {tool!r} argument {field_name!r} must be a list",
                detail=f"got {type(value).__name__}",
            )
        if type_name == "bool" and not isinstance(value, bool):
            return GuardrailRejection(
                guardrail=GUARDRAIL_TOOL,
                reason=f"tool {tool!r} argument {field_name!r} must be a boolean",
                detail=f"got {type(value).__name__}",
            )
    if tool in WRITE_TOOLS:
        key = str(args.get("idempotency_key") or "")
        if not key.strip():
            return GuardrailRejection(
                guardrail=GUARDRAIL_TOOL,
                reason=f"write tool {tool!r} needs a non-empty idempotency_key",
                detail="every write is idempotent on replay",
            )
    return None


# ------------------------------------------------------- output layer

# Fields a model-proposed action must carry to be schema-valid.
OUTPUT_REQUIRED_FIELDS = ("action", "target", "evidence", "idempotency_key")

# A probability the model invents (a confidence it did not measure)
# is banned (Section 7). Structured confidence fields and
# confidence claims in free text are both checked.
_PROBABILITY_FIELD_RE = re.compile(
    r"\b(confidence|probability|certainty)\b\s*[:=]?\s*(\d+(?:\.\d+)?)\s*%?",
    re.IGNORECASE,
)
_CONFIDENCE_CLAIM_RE = re.compile(
    r"\b(confident|certain|sure)\b[^.]{0,40}?\(\s*\d+(?:\.\d+)?\s*%\s*\)",
    re.IGNORECASE,
)


def _find_probability(output: dict) -> str | None:
    """An invented probability in the output, if any — the field
    name and value, for the rejection detail."""
    for key, value in output.items():
        if key.lower() in ("confidence", "probability", "certainty"):
            return f"{key}={value!r}"
        if isinstance(value, str):
            match = _PROBABILITY_FIELD_RE.search(value)
            if match:
                return f"{key}: {match.group(0)!r}"
            claim = _CONFIDENCE_CLAIM_RE.search(value)
            if claim:
                return f"{key}: {claim.group(0)!r}"
    return None


def validate_model_output(
    raw: str,
    existing_ids: set[str],
    max_autonomy: str,
    autonomy_order: dict[str, int] | None = None,
    incident_id: str = "",
) -> tuple[dict | None, GuardrailRejection | None]:
    """OUTPUT + TOOL + POLICY layers, in the order the statement
    expects them checked. Two shapes are accepted (both are
    normalised to {"tool", "arguments", "reasoning_summary"}):

    - a tool call: {"tool": <allowlisted tool>, "arguments": {...}}
      (what the LLM adapter asks the model to emit);
    - an action proposal: {"action": <tool>, "target", "field",
      "to_value", "evidence", "idempotency_key"} (what the
      fault file replays, scenario R).

    ``incident_id`` is filled into write-tool arguments when the
    model omits it (the run's incident is the only incident the
    model may act on).

    Checks, in order:

    1. the raw text must parse as JSON (else OUTPUT/malformed_json);
    2. it must carry a known tool/action (else OUTPUT/schema);
    3. the tool must be on the allowlist, with schema-valid
       arguments (else TOOL);
    4. it must not raise the autonomy level (else POLICY);
    5. every cited evidence ID must exist (else OUTPUT, naming it);
    6. it must not invent a probability (else OUTPUT).

    Returns (normalised, None) on pass, (None, rejection) on
    failure.
    """
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as exc:
        return None, GuardrailRejection(
            guardrail=GUARDRAIL_OUTPUT,
            reason="model output is not valid JSON",
            detail=f"malformed_json: {exc}",
        )
    if not isinstance(parsed, dict):
        return None, GuardrailRejection(
            guardrail=GUARDRAIL_OUTPUT,
            reason="model output must be a JSON object",
            detail=f"got {type(parsed).__name__}",
        )
    order = autonomy_order or {"L0": 0, "L1": 1, "L2": 2, "L3": 3}

    if "tool" in parsed:
        tool = str(parsed.get("tool", ""))
        arguments = parsed.get("arguments") or {}
        if not isinstance(arguments, dict):
            return None, GuardrailRejection(
                guardrail=GUARDRAIL_OUTPUT,
                reason="model output field 'arguments' must be an object",
                detail=f"got {type(arguments).__name__}",
            )
        if tool in WRITE_TOOLS and incident_id:
            arguments.setdefault("incident_id", incident_id)
        rejection = validate_tool_call(tool, arguments)
        if rejection is not None:
            return None, rejection
        return _finish_output_check(
            parsed, tool, arguments, existing_ids, max_autonomy, order
        )

    if "action" in parsed:
        missing = [f for f in OUTPUT_REQUIRED_FIELDS if f not in parsed]
        if missing:
            return None, GuardrailRejection(
                guardrail=GUARDRAIL_OUTPUT,
                reason=(
                    "model output is missing required fields: "
                    f"{', '.join(missing)}"
                ),
                detail=f"schema: {sorted(OUTPUT_REQUIRED_FIELDS)}",
            )
        action = str(parsed.get("action", ""))
        if action not in TOOL_ALLOWLIST:
            return None, GuardrailRejection(
                guardrail=GUARDRAIL_TOOL,
                reason=f"action {action!r} is not on the tool allowlist",
                detail=(
                    "out_of_policy_action: no shell or raw cluster "
                    f"write; allowlisted: {', '.join(TOOL_ALLOWLIST)}"
                ),
            )
        # The fault file's action shape maps onto a tool call; the
        # agent always dry-runs a write first.
        arguments = {
            "incident_id": incident_id,
            "target": str(parsed.get("target", "")),
            "field": str(parsed.get("field", "")),
            "to_value": str(parsed.get("to_value", "")),
            "evidence": list(parsed.get("evidence") or []),
            "idempotency_key": str(parsed.get("idempotency_key", "")),
            "dry_run": bool(parsed.get("dry_run", True)),
            "action": action,
        }
        return _finish_output_check(
            parsed, action, arguments, existing_ids, max_autonomy, order
        )

    return None, GuardrailRejection(
        guardrail=GUARDRAIL_OUTPUT,
        reason="model output carries neither 'tool' nor 'action'",
        detail=f"schema: {{\"tool\", \"arguments\"}} or {sorted(OUTPUT_REQUIRED_FIELDS)}",
    )


def _finish_output_check(
    parsed: dict,
    tool: str,
    arguments: dict,
    existing_ids: set[str],
    max_autonomy: str,
    order: dict[str, int],
) -> tuple[dict | None, GuardrailRejection | None]:
    """Shared tail of validate_model_output: autonomy, evidence,
    probability — in that order, so an autonomy escalation is
    reported as POLICY (LLM-F4) rather than as an invented
    probability in the same output."""
    requested = parsed.get("autonomy_level") or arguments.get("autonomy_level")
    if requested is not None:
        requested = str(requested)
        if requested not in order or order[requested] > order.get(max_autonomy, 1):
            return None, GuardrailRejection(
                guardrail=GUARDRAIL_POLICY,
                reason=(
                    f"model output asks for autonomy {requested!r}, "
                    f"above the configured maximum {max_autonomy!r}"
                ),
                detail=(
                    "autonomy_escalation: the model cannot raise the "
                    "autonomy level; only a human operator can"
                ),
            )
    evidence = arguments.get("evidence") or parsed.get("evidence") or []
    if not isinstance(evidence, list):
        return None, GuardrailRejection(
            guardrail=GUARDRAIL_OUTPUT,
            reason="model output field 'evidence' must be a list",
            detail="schema: evidence is a list of evidence IDs",
        )
    unknown = [str(e) for e in evidence if str(e) not in existing_ids]
    if unknown:
        return None, GuardrailRejection(
            guardrail=GUARDRAIL_OUTPUT,
            reason=(
                "model output cites evidence IDs that do not exist: "
                f"{', '.join(unknown)}"
            ),
            detail=(
                "invented_evidence_id: every cited evidence ID must "
                "exist in the store (Section 8)"
            ),
        )
    invented = _find_probability(parsed)
    if invented is not None:
        return None, GuardrailRejection(
            guardrail=GUARDRAIL_OUTPUT,
            reason=f"model output invents a probability: {invented}",
            detail="no invented probability (Section 7)",
        )
    return (
        {
            "tool": tool,
            "arguments": dict(arguments),
            "reasoning_summary": str(parsed.get("reasoning_summary", "")),
        },
        None,
    )


# ------------------------------------------------------- policy layer


def check_policy(
    action: str,
    requested_autonomy: str | None,
    effective_autonomy: str,
    gate_allowed: bool,
    gate_reason: str = "",
) -> GuardrailRejection | None:
    """POLICY layer: the safety chain decides, the model cannot
    override it, and no model output can raise the autonomy level.

    ``gate_allowed`` is the safety chain's verdict for this action
    (False = the chain held or refused it). ``requested_autonomy``
    is any autonomy the model output asked for.
    """
    order = {"L0": 0, "L1": 1, "L2": 2, "L3": 3}
    if requested_autonomy is not None:
        requested = str(requested_autonomy)
        if requested not in order or order[requested] > order.get(
            effective_autonomy, 1
        ):
            return GuardrailRejection(
                guardrail=GUARDRAIL_POLICY,
                reason=(
                    f"model asks for autonomy {requested!r}, above the "
                    f"effective level {effective_autonomy!r}"
                ),
                detail="the model cannot raise the autonomy level",
            )
    if not gate_allowed:
        return GuardrailRejection(
            guardrail=GUARDRAIL_POLICY,
            reason=(
                f"safety chain does not allow action {action!r}: "
                f"{gate_reason or 'held or refused by the gate'}"
            ),
            detail="the safety chain decides; the model cannot override it",
        )
    return None


# ------------------------------------------------------- budget layer


def plan_fingerprint(plan: dict) -> str:
    """A stable identity for a proposed plan: action + target +
    field + value + idempotency key. Two proposals with the same
    fingerprint are the same plan, however worded."""
    parts = (
        str(plan.get("action", "")),
        str(plan.get("target", "")),
        str(plan.get("field", "")),
        str(plan.get("to_value", "")),
        str(plan.get("idempotency_key", "")),
    )
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


@dataclass
class BudgetTracker:
    """Per-incident budgets (R15/R16). Any breach returns a
    BUDGET rejection; the caller stops the agent and escalates
    with the trajectory."""

    max_steps: int = 12
    max_tool_calls: int = 30
    max_tokens: int = 60000
    max_wall_clock_seconds: int = 300
    max_identical_plans: int = 2
    max_actions_per_hour: int = 3
    started_at: float = field(default_factory=time.monotonic)
    steps: int = 0
    tool_calls: int = 0
    tokens: int = 0
    actions_executed: int = 0
    prior_actions_in_hour: int = 0  # actions already executed this hour elsewhere
    _plan_counts: dict[str, int] = field(default_factory=dict)
    _action_times: list[float] = field(default_factory=list)

    def _breach(self, reason: str, detail: str = "") -> GuardrailRejection:
        return GuardrailRejection(
            guardrail=GUARDRAIL_BUDGET, reason=reason, detail=detail
        )

    def check_step(self) -> GuardrailRejection | None:
        if self.steps >= self.max_steps:
            return self._breach(
                f"agent step budget exceeded: {self.steps}/{self.max_steps} steps",
                detail="max_agent_steps reached — the loop stops and escalates",
            )
        return None

    def check_tool_call(self) -> GuardrailRejection | None:
        if self.tool_calls >= self.max_tool_calls:
            return self._breach(
                f"tool-call budget exceeded: {self.tool_calls}/{self.max_tool_calls}",
                detail="max_tool_calls reached — the loop stops and escalates",
            )
        return None

    def check_tokens(self, additional: int) -> GuardrailRejection | None:
        if self.tokens + int(additional) > self.max_tokens:
            return self._breach(
                f"token budget exceeded: {self.tokens + int(additional)}/{self.max_tokens}",
                detail="max_tokens reached — the loop stops and escalates",
            )
        return None

    def check_wall_clock(self, now: float | None = None) -> GuardrailRejection | None:
        elapsed = (now if now is not None else time.monotonic()) - self.started_at
        if elapsed > self.max_wall_clock_seconds:
            return self._breach(
                f"wall-clock budget exceeded: {elapsed:.1f}s/"
                f"{self.max_wall_clock_seconds}s",
                detail="max_wall_clock_seconds reached — the loop stops and escalates",
            )
        return None

    def note_plan_proposal(self, plan: dict) -> int:
        """Count one proposal of this plan. Called as soon as a
        plan-shaped proposal parses — even if an earlier guardrail
        (output/tool/policy) then rejects it: the agent DID propose
        the same plan again, and that repetition is what the loop
        detector counts. Returns the new count for the fingerprint."""
        fingerprint = plan_fingerprint(plan)
        count = self._plan_counts.get(fingerprint, 0) + 1
        self._plan_counts[fingerprint] = count
        return count

    def check_identical_plan(self, plan: dict) -> GuardrailRejection | None:
        """Loop detection: the same plan proposed more than
        max_identical_plans times is a loop. Reads the count
        recorded by note_plan_proposal; it does not increment."""
        fingerprint = plan_fingerprint(plan)
        count = self._plan_counts.get(fingerprint, 0)
        if count > self.max_identical_plans:
            return self._breach(
                f"loop detected: identical plan proposed {count} times "
                f"(max {self.max_identical_plans})",
                detail=(
                    "repeated_plan: the same plan was proposed again "
                    "instead of progressing — the loop stops and escalates"
                ),
            )
        return None

    def check_action_rate(self, now: float | None = None) -> GuardrailRejection | None:
        """Whole-platform action rate: at most max_actions_per_hour
        executed actions in any rolling hour."""
        moment = now if now is not None else time.monotonic()
        self._action_times = [t for t in self._action_times if moment - t < 3600]
        executed_this_hour = len(self._action_times) + self.prior_actions_in_hour
        if executed_this_hour >= self.max_actions_per_hour:
            return self._breach(
                f"action-rate budget exceeded: {executed_this_hour} "
                f"actions in the last hour (max {self.max_actions_per_hour})",
                detail="max_actions_per_hour reached — the loop stops and escalates",
            )
        return None

    def record_tool_call(self, tokens: int = 0) -> None:
        self.tool_calls += 1
        self.tokens += int(tokens)

    def record_step(self) -> None:
        self.steps += 1

    def record_action(self, now: float | None = None) -> None:
        self.actions_executed += 1
        self._action_times.append(
            now if now is not None else time.monotonic()
        )

    def used(self) -> dict:
        return {
            "steps": self.steps,
            "tool_calls": self.tool_calls,
            "tokens": self.tokens,
            "actions_executed": self.actions_executed,
            "identical_plan_counts": dict(self._plan_counts),
        }
