# ADR-002 — Severity formula (R3)

Date: 2026-12-04. Status: accepted.

## Context

Section 3 / Section 8 define the severity levels and who sets them, but
explicitly set no numerical formula:

- SEV-1 — user-visible failures burning the 30-day budget above the
  page threshold (set by the platform, from the burn rate).
- SEV-2 — degradation confined to a subset: canary, one pod, one route,
  one internal dependency (set by the platform, from the blast radius).
- SEV-3 — configuration or health anomaly with no measured user-visible
  impact (set by the platform, on detection).
- UNATTRIBUTED — anomaly detected but the evidence does not support a
  specific cause (set by the platform, on review request).

"Report count alone must not determine severity." Teams may implement a
formula "if it is explainable and respects these distinctions."

## Decision

`app/core/blast.py: assess_blast` applies the levels in this order, the
first matching rule wins:

1. **Attribution declined -> UNATTRIBUTED.** The platform says it does
   not know, instead of guessing a level. The reason names the declined
   attribution.
2. **The R1 page decision fires -> SEV-1.** Both the long and the short
   window of a tier exceed the page threshold, on the honest (excluded)
   error rate. The reason states the threshold (14.4x for Tier 1).
3. **Impact confined to a subset -> SEV-2.** Confinement is measured
   from the observations, not asserted:
   - *canary*: at least 99% of raw failures are canary traffic AND the
     stable (non-canary) error rate stays within the objective.
   - *one pod*: the attribution names a Pod (mechanism `pod_crash`).
   - *one route*: more than one route exists and failures sit on
     exactly one.
4. **User-visible errors burn the budget faster than allowed, page not
   firing -> SEV-2.** Short-window burn (honest error rate / allowed
   error rate) > 1. This is the broad-degradation case: the budget is
   being spent too fast, but no tier's long+short pair fires, so no
   human is paged yet.
5. **Otherwise -> SEV-3.** A configuration or health anomaly with no
   measured user-visible impact beyond the objective.

## Consequences

Verified on the corrected fixtures:

| Scenario | Severity | Why |
|----------|----------|-----|
| A | SEV-2 | broad, honest 14.2%, short burn 142x, no tier fires under the clean-prior assumption |
| B | SEV-2 | canary-confined, honest 0.07% — NOT SEV-1 despite raw 14.2% |
| C | SEV-2 | honest 0.5%, short burn 5x, no tier fires |
| D | SEV-2 | honest 4%, short burn 40x, no tier fires |
| E | SEV-2 | one pod `payments-api-7d9f8c6b5-x4k2p` named |
| F | SEV-2 | same as A; the emergency-pattern change is an R4 concern, not a severity one |
| G | SEV-2 | honest 14.2%, short burn 142x, no tier fires |
| H | SEV-1 | honest 65.7%, Tier 1 fires on both windows |
| any declined attribution | UNATTRIBUTED | e.g. evidence stripped entirely |

Scenario A deserves a note. Under the clean-prior assumption (errata P1
#5) its 1-hour burn is 11.8x, below the 14.4x Tier-1 threshold, so no
tier fires and A is SEV-2, not SEV-1 — even though 14.2% of users fail.
That is the honest answer for a 5-minute window: the budget is burning
fast (142x on the short window), but the page rule requires the long
window too, and 22 minutes at 14.2% is only ~7% of the 30-day budget
(errata P1 #12). A longer observation would page it. The UI states this
plainly rather than inflating the severity to match the raw number.

## Alternatives considered

- **Raw error rate sets severity.** Rejected: scenario B would be
  SEV-1 on a 14.2% raw rate while only 18 stable requests failed —
  exactly the dashboard-lying failure R1 exists to prevent.
- **Failure count sets severity.** Rejected by the statement itself
  ("report count alone must not determine severity") and by scenario E:
  12 errors on one crashed pod is SEV-2, not SEV-3, because the
  confinement is measured, not the count.
- **Any honest burn > 1x is SEV-1.** Rejected: that collapses the
  SEV-1/SEV-2 distinction the statement draws between "burning above
  the page threshold" (both windows) and "degradation confined to a
  subset" / budget pressure without a page.
