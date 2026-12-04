# ADR-008 — Not fighting GitOps (R4/R11)

Status: Accepted (Phase 7)
Date: 2026-12-04

## Context

The mesh configuration lives in Git (repo `infra/mesh`) and a GitOps
sync controller applies it to the cluster. The controller has a
self-heal mode: if the live state drifts from Git, it reverts the
drift — usually within 30 seconds. That is a second controller with
authority over the same objects the platform wants to remediate.

If the platform "fixes" a DestinationRule by writing it out-of-band
(an API call, a kubectl patch, a direct edit), two things happen:
the fix is reverted by the controller within seconds, and the
platform has now fought the controller — burning the incident's
time and leaving the change in an unknown state. Scenario G is
exactly this: two controllers fighting over one object.

The statement requires the platform to detect the self-heal
conflict and refuse to fight it (R4), and to remediate through Git
as a Saga (R11).

## Decision

1. **The platform never writes mesh configuration out-of-band.**
   The only remediation path for a config change is a revert PR in
   Git, driven as a Saga: safety chain → revert PR → human approval
   + CI → sync confirmed → verify. Each step is compensable, and
   the saga's state is persisted so a restart resumes it instead
   of re-running it.
2. **The safety chain is the first saga step, and a self-heal
   conflict is a REFUSAL, not a hold.** A refusal cannot be
   overridden by approval: the operator cannot approve the platform
   into a fight with the controller. The incident escalates with
   the evidence bundle instead.
3. **Human recency is a HOLD, not a refusal.** A change made by a
   human principal inside the hold window (30 min) needs a human
   to approve the revert — the platform proposes the PR, the human
   merges it. The PR is the proposal; the merge is the decision.
4. **The platform reads the controller's state before it acts.**
   The gate checks the sync window, the controller's mode and the
   last sync time from the fixture's context. If the controller is
   in self-heal mode and owns the object, the gate refuses.
5. **Verification is two-part (R12) and the sync must be
   confirmed, not assumed.** The saga does not call the incident
   resolved when the PR merges; it waits for the sync confirmation
   and then verifies cause-removed and symptom-resolved separately,
   with a hold period. A revert that merges but does not sync is
   not a recovery.

## Consequences

- Scenario G: the out-of-band change is detected (reverted in
  30 s by the controller), the platform refuses to fight, and the
  incident escalates with the evidence bundle.
- Scenario F: the human's 22-minute-old emergency change is not
  reverted automatically — the platform proposes, the human
  approves.
- Scenario M: the revert works (cause removed) but retries sustain
  the overload (symptom persists) — the two-part verification
  says so, and the held load-shedding step is offered instead of
  re-applying the revert in a loop.
- Cost: remediation is slower than a direct write — a PR, an
  approval, a sync. That is the price of not fighting the
  controller, and it is the only remediation that sticks.
