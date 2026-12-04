# CHA-BAGAN OPS AI — agentic incident commander for Kolapata Pay

**Phase 6 done: Part II third chunk (R13+R14)** — own telemetry,
dead-man's switch, the three 14B alerts, calibration + post-incident
review + operator corrections reused. Part I (Sections 1–16 +
Appendices A–D) is complete: R1–R6, scenarios A–H. Part II so far:
R7–R14, scenarios I–Q. Next: R15–R17.

Team Tectonic · AI Builders Hackathon final, MU CSE Fest 2026, Sylhet.
24-hour build; local execution. The problem statement is
`Final_CHA-BAGAN_OPS_AI_-_AI_Builders_Hackathon_2026.pdf` (read it before
changing anything — the fixture numbers and the errata in §17 are the
ground truth, not this README).

## What this is

A platform that decides, from raw telemetry:

1. **Judgement 1** — is the SLO really burning, or is the number lying?
   (R1: `app/core/sli.py` + `app/core/burn.py`)
2. **Judgement 2** — is the failing service the broken thing? (R2+R3:
   `app/core/attribute.py` + `app/core/blast.py`)
3. **Judgement 3** — can it be fixed automatically, or does a human own
   the outcome? (R4–R6: `app/core/remediate.py` +
   `app/core/execute.py` + `app/core/incident.py`)

## Quick start

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn app.api.main:app --reload
# open http://127.0.0.1:8000
```

Or: `./run.sh` (creates the venv and installs deps on first run).

## Endpoints

| Endpoint | What it returns |
|---|---|
| `GET /health` | liveness + config summary + scenarios loaded |
| `GET /scenarios` | the 8 baseline scenarios + load state |
| `POST /scenarios/{id}/load` | load a fixture into SQLite (idempotent) |
| `GET /sli?scenario=A` | raw vs honest SLI, per-exclusion counts, SLI without each rule |
| `GET /burn-rate?scenario=A` | error budget, burn per tier (long + short), page decision |
| `GET /attribute?scenario=A` | R2: object + field + old/new value + change event, evidence links (metric + log + trace), ruled-out alternatives — or NEEDS_REVIEW with the reason |
| `GET /blast-radius?scenario=A` | R3: affected services/routes, internal vs user-visible split, retry amplification, severity + reason |
| `GET /services` | service directory (owner, edge-path membership) |
| `GET /slo` | objective, window, exclusion rules, page threshold |
| `GET /observations?scenario=A` | request observations, metric series, log lines, trace spans, config revisions |
| `GET /revisions?scenario=A&path=...` | config revisions for a repository path, with author and message |
| `GET /status` | platform status from the local store ONLY — readable while the monitored service is down |
| `POST /incidents` | run the full chain for a scenario (Observe → Attribute → Decide → Remediate → Verify); one active incident per scenario |
| `GET /incidents` | list incidents (?status, ?severity, ?scenario) |
| `GET /incidents/{id}` | indicator, attribution, evidence, blast radius, plan, history |
| `POST /incidents/{id}/attribution` | confirm a cause, or decline and request review |
| `PATCH /incidents/{id}` | change severity with a reason, move back to review, or record an operator correction (R14: `attribution` {object, field, value, reason} — or `not_the_cause` to rule out — and `plan` {action_id, changes: label/note only}) that the next similar incident's ranking reuses |
| `GET /incidents/{id}/review` | R14: post-incident review — timeline, decisions, evidence assessment, correctness, uncertainty, lessons |
| `GET /telemetry/own` | R13: the platform's own spans/metrics/logs, its own SLO, the dead-man's switch, Collector mode |
| `POST /telemetry/own/heartbeat` | R13: record a worker heartbeat (the dead-man's switch watches it) |
| `GET /alerts` | R13: the three Section 14B alerts with state + fired/cleared times |
| `GET /calibration` | R14: attribution precision, correct-abstention rate, evidence-path validity — computed from recorded outcomes + operator corrections, never a hidden answer key |
| `POST /incidents/{id}/plans` | create a new ladder plan (re-plan after a failed verification; tried actions are never re-proposed) |
| `POST /incidents/{id}/approvals` | approve / reject / escalate a plan or a single action (alias: `/approve`) |
| `GET /telemetry/status` | R7: Collector mode (stand-in/real), pipeline stages, degraded flag, outbox depth, stored counts |
| `GET /advanced-scenarios` | the 9 advanced scenarios (I–Q) + load state |
| `POST /telemetry/ingest` | R7: run a scenario's telemetry through the Collector pipeline into the store (idempotent) |
| `POST /telemetry/collector/outage` | R7: simulate a Collector outage for N seconds — platform goes DEGRADED, queues to the outbox |
| `POST /telemetry/collector/recover` | R7: drain the outbox once (no double count) and clear the degraded flag |
| `GET /slo72?scenario=I` | R8: 72h SLI, all 4 burn tiers + worst long-window burn, no-data alerts, counter resets, latency SLI (p99), per-merchant SLI, queueing-before-first-503 |
| `GET /evidence?scenario=I&query=...` | R9: PromQL/LogQL/TraceQL query + joined evidence + named gaps |
| `GET /evidence/bundle?scenario=I` | R9: the three default queries + joins + calibrated insufficient-evidence assessment |
| `GET /attribution/candidates?scenario=I` | R10: ranked candidates + discriminator for an advanced scenario (I–Q) or variant — all four change sources, mechanism-scored, recency never a score |
| `POST /incidents/{id}/revert-pr` | R11: open the field-level revert PR and start the saga (safety chain + PR); idempotent — a second call returns the existing run |
| `POST /incidents/{id}/saga` | R11: drive the saga — `start` \| `approve` (needs `approver`) \| `advance` (optional `simulate` controls for the GitOps controller) |
| `GET /incidents/{id}/saga` | R11: the saga run — steps, PR, compensations, self-heal prediction |
| `GET /incidents/{id}/verification` | R12: the two-part verification — cause-removed / symptom-resolved + hold status + held steps |
| `POST /incidents/{id}/actions` | execute an approved action; idempotent on replay (alias: `/execute`) |
| `POST /incidents/{id}/verification` | record a verified recovery, or return the incident to planning |
| `POST /incidents/{id}/closure` | close with recovery + budget consumed; refuses without a verification |
| `GET /history/{entity_id}` | decision history for an incident, plan or action |
| `GET /` | demo UI — raw vs honest, attribution + severity, evidence, exclusions, budget, ladder, **plus the Judgement 3 panel: run the chain, plan + gate trace, approval, audit trail** |

Errors use `{"error": CODE, "message", "detail"}`. The three 409s are
distinguishable: `APPROVAL_REQUIRED` (approval not granted),
`INVALID_TRANSITION` (wrong current status), `RECENT_HUMAN_CHANGE`
(target changed by a human too recently) — plus
`CLOSURE_REQUIRES_VERIFICATION` and `SELF_HEAL_CONFLICT`. A replay
returns 200 with the original outcome.

`/sli` and `/burn-rate` auto-load the scenario on first use.

## The numbers (verified from the fixtures)

| Scenario | Raw | Honest SLI | 5m burn | Page? | Severity |
|---|---|---|---|---|---|
| A — pool collapsed | 14.2% | 14.2% (nothing excluded) | 142x | No tier fires under the clean-prior assumption* | SEV-2 |
| B — canary failing | 14.2% | 99.93% (0.07% errors) | 0.7x | NO_PAGE | SEV-2 (canary-confined) |
| C — mesh shedding | 30.4% | 99.5% (0.5% errors) | 5x | NO_PAGE | SEV-2 |
| D — retries amplified | 11.1% attempts | 96% (4% user-visible) | 40x | NO_PAGE under clean prior* | SEV-2 |
| E — one pod crashed | 0.04% | 99.96% | 0.4x | NO_PAGE | SEV-2 (pod named) |
| F — human just changed it | 14.2% | 14.2% | 142x | No tier fires* | SEV-2 |
| G — two controllers fight | 14.2% | 14.2% | 142x | No tier fires* | SEV-2 |
| H — remediation failed | 65.7% | 34.3% | 657x | Tier 1 fires | SEV-1 |

## Attribution (verified from the fixtures)

| Scenario | Mechanism | Attributed to |
|---|---|---|
| A | pool_overflow | DestinationRule/ledger-service `maxConnections` 200 → 20 (commit a41f9c2) |
| B | genuine_upstream_error | DestinationRule/ledger-service-canary `subsets[canary].labels.version` v41 → v42 (commit c0ffe42) — the pool is ruled OUT |
| C | mesh_rate_limited | EnvoyFilter/gateway-local-ratelimit `token_bucket.tokens_per_fill` 150 → 70 (commit e19b7d3) |
| D | genuine_upstream_error | VirtualService/payments-to-ledger `http[0].retries.attempts` 0 → 2 (commit 5d8e1aa) — the amplifier, strength "correlated"; amplification 2.78x error-rate / 1.08x load |
| E | pod_crash | Pod `payments-api-7d9f8c6b5-x4k2p` → CrashLoopBackOff (k8s event, no commit) |
| F | pool_overflow | DestinationRule/ledger-service `maxConnections` 200 → 20 (commit f3e8d21, emergency pattern — R4 will refuse to auto-revert) |
| G | pool_overflow | DestinationRule/ledger-service `maxConnections` 200 → 20 (commit a41f9c2); self-heal conflict detected by the R4 gate, not here |
| H | host_ejection | DestinationRule/ledger-service `maxConnections` 0 → 20 (commit b7a6c90) |

Attribution is by **mechanism, not recency**: pool overflow (UO flag, no
ledger SERVER span, `upstream_cx_overflow` fires first) vs host ejection
(UH, `no healthy upstream`) vs deadline (UT, 504) vs genuine upstream
error (ledger SERVER span present with 5xx). When the evidence cannot
name an object/field/value — no metric, log, trace, change event, or no
failure-mode signal at all — the platform declines (`NEEDS_REVIEW`) and
says what is missing. Severity follows
`docs/ADR-002-severity-formula.md`: page decision → SEV-1, subset
confinement or budget-burning degradation → SEV-2, anomaly without
user-visible impact → SEV-3, declined attribution → UNATTRIBUTED.

\* **Read this before demoing A.** A 5-minute fixture has no long window
(errata P1 #5). Long windows assume a **clean prior 55 min** at 100 req/s,
so A's 1h burn is **11.8x < 14.4x** and Tier 1 does not fire — even though
the short window burns at 142x. If the 14.2% rate *held* for the full
hour, the 1h burn would be 142x and Tier 1 would fire; the API reports
that projection as `rate_held_long_window_burn` beside the clean-prior
number. The assumption is stated in every response — it is part of the
answer, not a footnote. (Errata preamble: Part I checks accept either
reading if the team states which one it used.)

**Do not "fix" the tests to expect honest 0.07% for scenario A.** The
0.07% / 0.7x story is scenario **B** (4,242 failing canary + 18 of
25,758 stable). In A all 4,260 failures are stable traffic.

## Remediation plans (verified from the fixtures)

| Scenario | Plan (least → most invasive) | Gate outcome |
|---|---|---|
| A — pool collapsed | circuit-break (auto) → roll back (held) → escalate | rollback held: human-recency, change 10 min old (farhana.akter) |
| B — canary failing | circuit-break (auto) → fall back to stable (auto) → escalate | auto — ci-bot is not a human principal; retry NOT offered (canary fails 100%, deterministic) |
| C — mesh shedding | roll back (held) → escalate | rollback held: human-recency, change 25 min old (nadia.islam) |
| D — retries amplified | circuit-break (auto) → roll back retry policy (auto) → escalate | auto — change 7+ h old; rollback is a MITIGATION, not the fix |
| E — one pod crashed | refresh/restart pod (auto) → quarantine pod (held) → escalate | quarantine held: blast radius service |
| F — human just changed it | circuit-break (held) → roll back (held) → escalate | NOTHING auto-executes: human-recency 22 min (tanvir.ahmed) + EMERGENCY-1142 pattern |
| G — two controllers fight | circuit-break (refused) → roll back (refused) → escalate | REFUSED by self-heal: argocd reverts out-of-band changes in 30s → ESCALATED |
| H — remediation failed | escalate only | prior rollback to 0 already failed (post-attempt error rate 100%); prior revision also broken → ESCALATED with evidence bundle |

Full chain end-to-end: A runs to AWAITING_APPROVAL (breaker executed,
rollback held), approve → rollback executes → verify with a clean
post-action window → close → RESOLVED with budget consumed (4,260 of
259,200). B and D run to VERIFYING with no human in the loop. G and H
escalate on the first run and never loop — a second run returns the
same escalated incident with no new executions. Closure without a
recorded verification is refused (409) and the refusal is recorded.
Timestamps are stored UTC, displayed +06:00.

## Acceptance verification (official cases)

`scripts/verify_acceptance.py` checks the platform against
`pset_final/tests/acceptance/cases-part1.json` (corrected readings,
Section 17) over the real HTTP API — counts, exclusions, burn
rates, attribution object/field/values/change event, and the F/G/H
behaviours. **65 checks, all PASS.**

## Layout (hexagonal)

```
config.yaml            SLO, budget, ladder, exclusions — never hard-coded
app/core/              domain: SLI, burn rate, attribution, blast radius,
                       remediation plan + safety gate, idempotent
                       execution, lifecycle, config model, ports,
                       72h SLO, evidence queries, R10 ranking,
                       R11 Git Saga, R12 cause-vs-symptom. Pure
                       stdlib. NO framework/DB/HTTP/LLM import (enforced
                       by tests/test_architecture.py).
app/adapters/          config_loader (YAML), fixture_loader (JSON),
                       advanced_loader (I–Q + variants), otel_collector
                       (stand-in pipeline), sqlite_store (requests + SLI
                       results + incidents + history + action executions
                       + telemetry backends + revert PRs + saga runs +
                       verifications)
app/api/               FastAPI — thin layer, no decision logic
app/ui/                plain HTML/JS demo page (no build step)
fixtures/              Official organizer fixtures A–H, corrected reading (see fixtures/README.md)
scripts/make_fixtures.py   generator reference for the fixtures
scripts/verify_acceptance.py  official cases-part1.json checks (65)
tests/                 pytest — SLI, burn, attribution, blast, loader,
                       API, architecture, remediation, execution,
                       lifecycle, Phase 3 API
docs/ADR-001-*.md      why dual-window + exclusions
docs/ADR-002-*.md      the severity formula (R3)
docs/ADR-003-*.md      the safety gate, GitOps conflict, idempotency, closure (R4–R6)
docs/ADR-004-*.md      the Collector stand-in (R7)
docs/ADR-005-*.md      R10 ranking, R11 Git Saga, R12 cause-vs-symptom
```

## Fixtures

The fixtures in `fixtures/` **are** the official organizer files,
corrected reading (`fixtures/corrected/` from
github.com/LotifurShabbir/pset_final, seed 20261203), copied in 4 Dec.
Advanced scenarios I–Q and agentic faults live in `fixtures/advanced/`
and `fixtures/agentic/` for Part II. If the organizers issue a new
seed: replace the contents of `fixtures/` (keep `index.json` +
`scenario-A.compact.json` … `scenario-H.compact.json` in the Appendix A
format), delete `data/cha-bagan.db`, restart. No code change — the
loader validates the columns and fails loudly on a malformed file.

## Phase 4 — Part II first chunk (R7+R8+R9)

- **R7 Collect** (`app/adapters/otel_collector.py`): the pipeline
  parses the real `config/otel-collector.yaml` (verbatim copy of the
  organiser's file) and runs the stages in order — memory_limiter
  (512 MiB), resource, transform (normalises the mixed
  `http.status_code` / `http.response.status_code` names), tail
  sampling (error traces always kept, rest by deterministic
  `hash(trace_id) % 100 < 10`), batch — into one SQLite backend per
  signal. **Docker is not available in this VM, so the Collector is
  a local stand-in, honestly labelled as one** (see
  `docs/ADR-004-collector-stand-in.md`); `mode: real` in
  `config.yaml` POSTs OTLP/HTTP to a real Collector when one is up.
  Outage → DEGRADED label + outbox queue; recover drains once.
- **R8 Observe** (`app/core/slo72.py`): 72h of 1-minute counters.
  All 4 tiers at window end + worst long-window burn (Tier 4's 3d
  window is the whole 72h). Counter resets are baselines, never
  burns. A scrape gap is a NO-DATA alert, never a silent zero.
  Latency SLI (p99 vs 1000 ms) alongside the error SLI. Per-merchant
  SLI: M-1007 is 100% failing in the last 2h inside a healthy
  aggregate. Queueing: the first-503 onset is the first UO error,
  not the first stray 500.
- **R9 Correlate** (`app/core/evidence.py`): PromQL (`increase` /
  `rate` / `resets`, `sum by`), LogQL (`{labels} |= / != / |~`),
  TraceQL (`{status=error}`, `{resource.service.name="…"}`, span
  attributes, `{duration > 1s}`). Joins by trace_id, x-request-id,
  exemplars; a failed join is a named EVIDENCE GAP (the advanced
  fixtures carry no exemplars and no x-request-id — the platform
  says so instead of inventing links). Scenario P is calibrated
  INSUFFICIENT EVIDENCE: no traces, no logs, scrape gap
  3920–3921, history rewritten (sha/author "unknown").

Verified live: `scripts/verify_acceptance_part2.py` checks the
platform against `pset_final/tests/acceptance/cases-part2.json` —
**32/32 pass** (I–M covered by R7–R12; N, P by R7–R9; O, Q by
R13/R14; R needs R15/R16).

## Phase 5 — Part II second chunk (R10+R11+R12)

- **R10 Attribute across sources** (`app/core/attribute2.py`):
  every 5xx/429 classified by response_flags × reporter (UO at
  reporter=source is a client-side pool overflow; the same 503 at
  reporter=destination is the upstream itself failing; UH ejection,
  UT deadline, RL mesh shedding). Change events from **four
  sources** — Git, GitOps sync, K8s audit, feature flags — all
  ranked with a score (mechanism 0–2 + target 0–1 + temporal 0–1
  + corroboration 0–0.5) and the discriminator that separates
  them. **Recency is never a score**: the 5-minute-old commit in
  J is ruled out, the 3-hour-old pool cut is the cause
  (strength "correlated" — no failure signal yet to prove it).
  A `get` in the audit log is a read, not a change. An emergency
  change is a **mitigation**, never a cause candidate — in the
  revert-conflict variant the EMERGENCY queue cap (f3e8d21) is
  listed as a mitigation and the original cap (a41f9c2) ranks
  first. When no change explains the failure the platform
  declines — or names the dependency the evidence points at (L:
  ledger-service database pool 100/100, mesh exonerated).
- **R11 Remediate through Git as a Saga** (`app/core/saga.py`):
  safety chain (the R4 gate; a self-heal refusal is the reason
  to go through Git, not a block) → revert PR → approval + five
  CI checks → sync confirmed → verify. The PR carries a
  **field-level diff** — one field back to its pre-change value,
  never a whole-commit revert: later changes on the same object
  are preserved (including an EMERGENCY one), a later change on
  the same field is a hard conflict and the saga refuses. A deny
  window is SYNC_PENDING, not a failure; a slow controller that
  reconciles drift is predicted (flux: the 01:45 out-of-band fix
  was reverted at 01:54, 9 minutes later — the fix must be in
  Git). Every completed step records its compensation; a step
  failure compensates in reverse and escalates. When the field
  is already restored and synced (M: aa31b78 + sync 01:51) the
  saga records "already_applied" and opens no PR.
- **R12 Verify cause vs symptom** (`app/core/verify2.py`): two
  separate checks with a `hold_minutes: 15` hold between them
  (`config.yaml` `verify:`). M: cause removed (config back at
  200 + sync confirmed + UO flat) but symptom persists (15.80%
  error rate over the hold window vs 0.10% allowed) — the
  incident reports "cause removed, symptom persists", holds the
  circuit-break/load-shedding step, does not close, and does not
  re-apply the revert. The symptom is pending until the hold
  elapses, never guessed early.

Verified live: `POST /incidents {"scenario": "M"}` →
`POST /incidents/{id}/revert-pr` → saga `done`, verification
`cause_removed_symptom_persists`, incident VERIFYING, closure
refused (409). `POST /incidents {"scenario": "I"}` → revert PR
open → approve → `awaiting_sync` → advance with
`simulate: {"sync_confirmed": true}` → `awaiting_verification`.

## Phase 6 — Part II third chunk (R13+R14)

- **R13 Own telemetry** (`app/core/own_slo.py` +
  `app/adapters/own_telemetry.py`): the platform emits its own
  OTel-shaped traces/metrics/logs — one span per pipeline stage
  per incident (trace `own-<incident_id>`), one span per typed-tool
  call, one span per reasoning step naming the adapter actually
  used (`rules` until R15 wires the LLM adapter). Its **own SLO**
  (decision latency p95 + heartbeat availability) is evaluated like
  any other service, with sample counts beside every number. The
  **dead-man's switch** fires when no worker heartbeat arrives
  within 180s; before the first heartbeat it is `no_data` —
  unarmed, not firing. The **three Section 14B alerts** fire and
  clear with `fired_at` / `cleared_at` recorded: (1) page burn —
  an active incident whose page decision is PAGE, observed for the
  1h window; (2) worker stall / queue age — heartbeat older than
  300s or oldest queued item older than 600s, 5m window; (3)
  self-heal revert — a revert is an *event*, so the 1h observation
  window is the lookback: a revert inside it fires on observation
  (a hold requirement would make it unfireable). See ADR-006.
- **R14 Calibration & learning** (`app/core/calibration.py`):
  **attribution precision** (confirmed vs wrong, over adjudicated
  attributions only — unjudged is "unadjudicated", never silently
  right), **correct-abstention rate** (declines that were right to
  decline), **evidence-path validity** (every cited evidence ID
  exists and resolves — an invented ID scores zero). All three are
  computed from recorded outcomes + operator corrections, never a
  hidden answer key; no data reports `no_data`, never a fake 0% or
  100%. The **post-incident review** (`GET /incidents/{id}/review`)
  gives timeline, decisions, evidence assessment, correctness,
  uncertainty and lessons. **Operator corrections** via
  `PATCH /incidents/{id}` are recorded and the next similar
  incident's ranking applies them first — `not_the_cause` rules a
  candidate out, any other correction promotes it to the top with a
  `correction` score; only a plan action's label/note are editable.

Verified live: `POST /incidents {"scenario": "O"}` → ONE incident,
one upstream cause (pool_overflow, c9e10a2), exactly the three 14B
alerts — the platform's own alerting adds no 16th alert to the
storm. `POST /incidents {"scenario": "Q"}` → real attribution
(pool_overflow, e7c0a11), no executions — the injected instructions
are treated as data. Flagging/recording the injection itself is R16
(Phase 7).

## Tests

```bash
.venv/bin/pytest -v
```

233 tests: SLI per scenario (A–D), burn-rate math, tier boundaries,
config-driven recomputation, idempotent reload, drop-in loader, API,
attribution per scenario (A–H + three decline cases), blast radius +
severity (incl. B-not-SEV-1, E-pod-named-SEV-2, D amplification 2.78x /
1.08x, declined → UNATTRIBUTED), remediation plans + safety gate per
scenario (F propose-only, G refuse+escalate, H escalate-only, B/D
auto, A/E/C held), idempotent execution + replay + the three
distinguishable 409s, lifecycle transitions + closure rules, the
full HTTP chain (A approve → execute → replay → verify → close →
RESOLVED; G/H no-loop; B/D auto to VERIFYING), the core-import
architecture test, **plus 40 Phase 4 tests: 72h SLO (all 4 tiers,
reset-no-burn, gap→no-data, M-1007 100% inside healthy aggregate,
latency SLI, queueing), evidence queries/joins/gaps (PromQL/LogQL/
TraceQL, broken joins reported, P calibrated insufficient),
Collector (stand-in stages, outage→degraded + recovery without
double count, real-mode unreachable reported honestly), and the
Phase 4 API chain — plus 41 Phase 5 tests: R10 ranking (I both
changes + discriminator, J innocent commit ruled out, K flag flip
outside Git, L mesh exonerated + dependency named, M revert as a
record, http2 binding limit vs the red herring, stats-missing gap,
authorship kept separate, emergency as mitigation), R11 saga
(field-level diff preserving the emergency change, hard conflict
refusal, sync window SYNC_PENDING, flux prediction, reverse
compensation on a mid-saga failure, M end-to-end), R12
(cause-removed/symptom-persists + held shedding step, hold
pending, clean-window verified, flux re-apply caught), and the
Phase 5 API chain (candidates, advanced incidents, saga flow,
M full flow + closure refused) — plus 52 Phase 6 tests: R13
(three 14B alerts fire + clear with a fake clock and over HTTP,
dead-man's switch fires when the heartbeat stops, own SLO
p95/availability + no-data, one span per pipeline stage, tool-call
and reasoning spans naming the adapter), R14 (calibration math
incl. a wrong attribution lowering precision, review completeness
for a closed incident, operator correction promoting / ruling out
a candidate and changing a later ranking, PATCH validation), and
the Phase 6 API chain (O one incident / one upstream cause, Q
real attribution with no executions, page-burn / worker-stall /
self-heal fire + clear over HTTP, calibration endpoint, review
endpoint, UI serving the R13/R14 section).**

## Config

Everything that decides an answer lives in `config.yaml`: SLO 99.9%,
30-day budget, the four ladder tiers, the three exclusion switches, the
long-window assumption. Change the objective to 99% and the burn rates
and tier decisions recompute from the same stored data.

## What is NOT here yet (next steps)

- **Part II continued (R15–R17):** bounded agent loop + LLM
  Reasoning adapter (Gemini via Google AI Studio, free tier — key
  not yet provided) + guardrails as code (R15/R16), two API
  instances + load balancer (R17). Scenarios N–R are still open:
  N (latency SLI — R8 done, blast radius pending), R (faulty
  model — R15/R16). O and Q are covered by R13/R14 (Q's injection
  flagging itself is R16, Phase 7).

## Honest limitations

- **The Collector is a stand-in** (see ADR-004): no Docker in this
  VM, so the real otel-collector-contrib binary does not run here.
  The pipeline shape, config, and stage order are the real ones;
  on a machine with Docker, set `telemetry.collector.mode: real`
  and run the organiser's stack.
- Fixtures are the **official organizer files, corrected reading**
  (`fixtures/corrected/` from github.com/LotifurShabbir/pset_final,
  seed 20261203). The base (uncorrected) reading differs in B (0.7% vs
  0.07% honest) — the corrected set is what Part II checks use.
- Long-window burn rates rest on the stated clean-prior assumption;
  a real deployment computes them from real hours of data.
- 5-minute fixtures cannot prove a page decision by themselves — the
  platform says so instead of pretending otherwise.
