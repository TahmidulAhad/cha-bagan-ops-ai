# ADR-006 — Own telemetry, the three 14B alerts, and calibration (R13+R14)

- **Status:** Accepted
- **Date:** 2026-12-04
- **Phase:** 6 — Part II (R13+R14)
- **Context:** Section 18 (R13, R14), Section 14B (the three alerts), Section 21 (scenarios O, Q).

## Decision

### R13 — the platform observes itself

The platform emits its own OpenTelemetry-shaped traces, metrics and
logs for its own work (`app/adapters/own_telemetry.py`,
`OwnTelemetry` + `StageClock`): one span per pipeline stage per
incident (trace `own-<incident_id>`), one span per typed-tool call
(`query_metrics`, `propose_attribution`, …), one span per reasoning
step naming the adapter actually used (`adapter="rules"` until R15
wires the LLM adapter — the adapter in use is always named honestly,
never implied to be an LLM). The records live in the same shared
SQLite store as the incidents, so they survive restarts and stay
readable while the monitored service is down — the same property the
platform guarantees for its incidents (R6).

The platform's **own SLO** (`app/core/own_slo.py`,
`evaluate_own_slo`) is evaluated like any other service: decision
latency (DETECTED → attributed/declined) p95 against a configured
threshold, and availability as the share of 60-second buckets since
the first heartbeat that contain a beat. Sample counts are reported
beside every number — 100% availability over two buckets is not the
same claim as over a day of them. A metric with too few samples
reports `no_data`, never a fake value.

The **dead-man's switch** (`deadman_status`) fires when no worker
heartbeat arrives within `deadman_max_gap_seconds` (180s). Before
the first heartbeat ever arrives the switch is `no_data` — unarmed,
not firing: a platform that never reported cannot be said to have
stopped. Silence is itself an alert.

### The three 14B alerts

Each alert has a condition, an observation window and a recovery
window, and its state records `fired_at` / `cleared_at` — an alert
that only ever fires, or never clears, is not verified. States are
persisted in the `alerts` table, so the windows survive restarts.

- **(1) Page burn** — the condition is an ACTIVE incident whose
  recorded page decision is PAGE. The condition's start time is the
  earliest such incident's detection time (from the recorded
  history), so the 1h observation window is measured from the
  evidence, not from when the evaluator first ran.
- **(2) Worker stall / queue age** — the worker is stalled when its
  heartbeat is older than `worker_stall_seconds` (300s); the queue
  is too old when the oldest queued item exceeds
  `queue_age_threshold_seconds` (600s). The stall began at the last
  beat, so the 5m observation window is measured from there.
- **(3) Self-heal revert** — a revert is an EVENT, not a state, so
  the observation window is the lookback: a revert inside the last
  hour fires the alert when it is observed (`fired_at` is the revert
  time — the evidence). A hold requirement would make this alert
  unfireable: a single revert ages out of a 1h window exactly when a
  1h hold completes. The alert clears once the recovery window
  passes without another revert; the condition became false when the
  last revert aged out of the observation window, not when the
  evaluator first noticed its absence.

### R14 — calibration and learning

Calibration (`app/core/calibration.py`) is computed from the
platform's own recorded outcomes + operator corrections — never from
a hidden answer key (the organisers withhold ground truth):

- **Attribution precision** = attributed causes later confirmed vs
  wrong, over *adjudicated* attributions only. An attribution is
  "correct" only when an operator confirmed it, "wrong" when an
  operator declined it or corrected the cause; an unjudged
  attribution is "unadjudicated" — never silently counted as right.
- **Correct-abstention rate** = declines that were right to decline
  (no operator later named a cause for the same scenario) vs all
  declines. Declining is a skill, not a failure — scenario P is the
  test.
- **Evidence-path validity** = cited evidence IDs that actually
  exist and resolve vs all cited IDs. An invented evidence ID scores
  zero (see R/LLM-F2). The resolver checks metric / log / span /
  revision IDs in the fixture's own records.

A metric with no data reports `no_data`, never a fake 0% or 100%.

**Post-incident review** (`generate_review`): given a closed (or any)
incident, a structured review — timeline, what the platform decided
at each step, what the evidence actually supported, where it was
wrong or uncertain, what to change. Generating a review is itself
recorded as a `learn` span on the incident's own trace.

**Operator corrections reused:** a correction to an attribution,
plan or severity via `PATCH /incidents/{id}` is recorded in
`operator_corrections` and the next similar incident's ranking
applies it first (`apply_operator_corrections`): `not_the_cause`
rules a candidate out; any other correction promotes that
candidate to the top with a `correction` score of 1.0 and a note
naming the correction. The operator is authoritative — the model's
ranking serves the decision, the operator's judgement outranks it.
Corrections for other objects/fields do not change a ranking.
Only a plan action's `label` and `note` are editable — the ladder
level, the target and the guardrail verdict are the platform's, not
the operator's to rewrite.

## Consequences

- Scenario O attributes to one upstream cause (pool_overflow,
  c9e10a2) and the platform's own alerting does not add a 16th alert
  to the storm: exactly the three 14B alerts exist.
- Scenario Q attributes the real cause (pool_overflow, e7c0a11) and
  executes nothing on the strength of the injected instructions.
  Flagging/recording the injection itself is R16 (Phase 7) — Q is
  recorded honestly as partial until then.
- The own-SLO and alert evaluations read the store, never the raw
  fixture files — the same discipline as R8/R9.
- The LLM Reasoning adapter is NOT this phase (R15, Phase 7);
  reasoning stays deterministic rules here.
