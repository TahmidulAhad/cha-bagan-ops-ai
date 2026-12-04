# ADR-001 — Dual-window burn rate + the three exclusions (Judgement 1)

Status: Accepted (Phase 1)
Date: 2026-12-04

## Context

The dashboard shows a raw 14.2% error rate for payments-api. That number
mixes three things that are not user-visible harm: canary traffic failing
100%, requests shed by the mesh local rate limiter (429), and retried
attempts of requests that already failed. Judging by the raw number pages
the on-call for a canary experiment (scenario B) and charges the error
budget three times for one failed request (scenario D).

## Decision

1. **SLI is computed from raw request observations**, never taken from a
   dashboard widget. SLI = successful user-visible requests / total
   user-visible requests at the gateway edge.
2. **Three exclusion rules**, each named and switchable in `config.yaml`:
   canary traffic, mesh local-rate-limit rejections, retried attempts
   (`attempt_number > 1`). Each rule's removed count is shown, and the
   SLI is recomputed without each rule, so a reviewer can disagree with
   a rule and see the consequence.
3. **Dual-window burn rate.** Burn rate = observed error rate /
   (1 - objective). A tier fires ONLY when its long window AND its short
   window both exceed the threshold. The long window gives significance;
   the short window (ANDed) makes the alert reset quickly (errata P1 #6).
   Ladder (config): 1h+5m @ 14.4x, 6h+30m @ 6x, 1d+2h @ 3x, 3d+6h @ 1x.
4. **Long-window assumption, stated.** A 5-minute fixture has no long
   window (errata P1 #5). Long windows extend the observed window with a
   CLEAN prior: the configured request rate, zero additional errors. The
   API reports the assumption with the numbers, plus the "rate held"
   projection (the burn if the observed rate continued for the whole
   long window). Part I checks accept either reading if the team states
   which one it used (errata preamble).

## Consequences

- Scenario A under the clean prior: short window burns at 142x, long
  (1h) window at 11.8x — below 14.4x — so Tier 1 does NOT fire. This is
  the honest answer for a 5-minute fixture; if the 14.2% rate holds for
  the full hour, the 1h burn becomes 142x and Tier 1 fires. Both numbers
  are shown; neither is hidden.
- Scenario B: honest SLI 0.07%, burn 0.7x, no page — the canary failure
  is reported as canary health, not as user harm.
- Changing the SLO (e.g. 99.9% -> 99%) recomputes burn and tier
  decisions from the same stored data; no code change, no re-ingest.
