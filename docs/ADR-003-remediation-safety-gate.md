# ADR-003 — Remediation safety gate, idempotent execution, closure (R4–R6)

## Status

Accepted. Implemented in Phase 3 (Judgement 3).

## Context

R4–R6 decide whether a fix may run on its own. Three facts from the
problem statement shape every choice here:

1. The on-call engineer already wasted 22 minutes restarting the
   WRONG service (payments-api). The first rung of the ladder must
   never be "restart the service that looks broken" — and our
   ladder has no restart rung at all.
2. The cause is usually a change a human just made (scenario F: 22
   minutes ago, an EMERGENCY- commit) or an object another
   controller owns (scenario G: argocd self-heals infra/mesh and
   reverts out-of-band changes within 30s). Acting automatically
   against either is how a bad morning becomes a worse one.
3. A fix that already failed must not be retried (scenario H: the
   rollback to 0 at 02:02, prior revision also broken, service
   fully down). The platform escalates with the evidence bundle.

## Decision

### The ladder is mechanism-shaped, not a fixed list

The plan builder picks rungs from the ordered ladder by the
attributed mechanism (R2), least invasive first:

| Mechanism | Rungs |
|---|---|
| pool_overflow / host_ejection | circuit-break → roll back → escalate |
| deadline_exceeded | retry → circuit-break → roll back → escalate |
| mesh_rate_limited | roll back → escalate |
| pod_crash | refresh → quarantine → escalate |
| genuine_upstream_error | circuit-break → fall back → escalate (+ retry only if no retry is in flight and the failure is intermittent; + roll back of a retry policy as a MITIGATION, never presented as the fix) |

Retry is offered only when no retry activity is observed AND the
failing path does not error on 100% of requests. Scenario B's
canary fails deterministically, so retry is not offered (the plan
records why). Scenario D's retries ARE the amplifier, so retry is
not offered there either.

### The safety gate is a Chain of Responsibility, in the Section 14 order

human-recency → emergency → self-heal ownership → sync window →
idempotency → blast radius → autonomy level → approval.

Every guard records a verdict (the full trace travels with the
plan); the deciding guard is the first in order with the strongest
outcome (refuse beats hold). A hold means "propose only, approval
required". A refusal means "cannot execute at all" — approval
cannot override it.

The guards are target-aware:

- **human-recency** applies only to an action that reverts the
  change itself (roll_back). A breaker on the route does not rewrite
  the human's change, so it may still auto-execute (scenario A:
  breaker auto, rollback held — the change is 10 minutes old).
- **emergency** applies to any action on the affected object or
  its route. A human's deliberate emergency mitigation owns that
  path, so scenario F proposes only — nothing auto-executes.
- **self-heal** applies to any action on the affected object or
  its route. Scenario G refuses everything and escalates.

A commit author is a human principal unless the author is an
automation account (local part contains "bot": ci-bot rolled the
canary in scenario B, so the recency hold does not fire there).
A bare "hotfix" in a commit message is NOT the emergency pattern
(Section 10): the pattern is `^EMERGENCY-` from config, and the
revision's `is_emergency` flag.

### The gate reads controllers from the incident's own context

`config.yaml` carries the standing registry
(`safety.self_heal_controllers`: argocd / infra/mesh / self_heal).
The gate fires only when a controller from that world is ACTIVE on
the target object in the incident's fixture context. Scenario A
proves the distinction: same path (infra/mesh), no active
controller, no refusal. A static config alone would refuse A too —
which would be wrong. The registry cross-check names the controller
in the refusal; a live controller not in the registry is still
authoritative (the refusal says so).

### A rollback to a value that cannot serve traffic is not a fix

The plan builder checks the rollback target: a pool or limiter
rolled back to 0 has no capacity. Scenario H's previous
maxConnections was 0 (itself a templating bug), so no rollback is
proposed at all — the reason is recorded in the evidence bundle.

### Failed actions are never re-proposed (the no-loop rule)

The plan builder takes the incident's failed attempts (the
fixture's own `remediation_attempt`, or actions the platform
already executed and whose verification failed) and excludes them.
When a prior attempt already failed AND the mechanism's fix is no
longer available, the plan is escalate-only with the evidence
bundle. When nothing remains to try, the plan is escalate-only.
A verification that does not recover the indicator returns the
incident to PLANNING once (a new decision is required); a second
failed verification escalates. Replays are suppressed by
idempotency key, so even a mistaken re-execution has no double
effect.

### Execution: idempotency before state (Section 12)

Validation order: fields → identifiers → idempotency → approval →
state. A replay of an already-applied action returns the original
outcome with HTTP 200 and records the replay — even if the
incident has since moved to VERIFYING or RESOLVED. The three 409
cases are distinguishable by error code: APPROVAL_REQUIRED,
INVALID_TRANSITION, RECENT_HUMAN_CHANGE (plus
CLOSURE_REQUIRES_VERIFICATION and SELF_HEAL_CONFLICT).

### Closure is a human act

RESOLVED is reachable only from VERIFYING, only with a recorded
recovery verification (the OBSERVED indicator back within its
objective — a successful action is not a recovery), and only with
a recorded closure naming the actor and the budget consumed. A
closure attempt without a verification is refused (409) and the
refusal is recorded.

### Timestamps: stored UTC, displayed +06:00

History and audit timestamps use SQLite `datetime('now')` (UTC).
Fixture times are already +06:00 (Bangladesh Standard Time). The
config `timezone` section states both; the API reports them.

## Consequences

- Scenario F can never auto-execute; scenario G can never execute
  at all; scenario H escalates on the first chain run.
- Scenarios B and D run the full chain to VERIFYING with no human
  in the loop (their fixes are gate-cleared), which is the honest
  demonstration that the gate is selective, not a blanket refusal.
- The re-plan endpoint (POST /incidents/{id}/plans) is the only
  way back from PLANNING after a failed verification, and it
  cannot re-propose a tried action.
- Part II (R11) will replace the out-of-band rollback with a Git
  revert PR; the gate's self-heal refusal already points at that
  fix ("the fix must go through Git").
