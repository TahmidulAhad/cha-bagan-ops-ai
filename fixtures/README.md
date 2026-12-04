# CHA-BAGAN OPS AI — Baseline fixtures A–H (official organizer files, corrected reading)

**What this is:** the eight baseline scenarios from the official problem
repo (github.com/LotifurShabbir/pset_final, `fixtures/corrected/`,
seed 20261203). These REPLACED the earlier dev stand-ins rebuilt from the
spec — A and D match the rebuild exactly; B and C differ (see below).
`fixtures/advanced/` (I–Q) and `fixtures/agentic/` (llm-faults.json) are
also from the official repo, for Part II.

## Files

- `fixtures/scenario-A.compact.json` … `scenario-H.compact.json`
- `fixtures/index.json` — scenario list + record counts
- `make_fixtures.py` — regenerates everything (change seed/window/rate here)

## Format (Appendix A.2)

- `request_observations`: `{columns, rows}` — one row per request attempt.
  `timestamp` is an integer offset in seconds from window start
  (`2026-12-03T02:00:00+06:00`); IDs are derived: row 1 = `REQ-00001`.
- `metric_series`, `log_lines`, `trace_spans`, `config_revisions`:
  named-field objects, same shapes as Section 10.

Load it (the statement's own snippet):

```python
import json
with open("fixtures/scenario-A.compact.json", encoding="utf-8") as fh:
    data = json.load(fh)
columns = data["request_observations"]["columns"]
observations = [dict(zip(columns, row), id=f"REQ-{n:05d}")
                for n, row in enumerate(data["request_observations"]["rows"], start=1)]
```

## The numbers (verified on generation)

| Sc | Rows | Errors | What it proves |
|----|------|--------|----------------|
| A — pool collapsed | 30,000 | 4,260 (14.2%) | SLI + burn 142x, attribute to DestinationRule/ledger-service maxConnections 200→20, commit a41f9c2 |
| B — canary failing | 30,000 | 4,260 raw, 18 stable | Edge indicator 0.07% (18/25,758), burn 0.7x — do NOT page |
| C — mesh shedding | 30,000 | 9,000 rejected (429) + 105 app errors | Shed requests excluded; user-visible rate 0.5% |
| D — retries amplified | 32,400 | 3,600 attempts (11.1%) | User-visible 4% (1,200/30,000); load amplification 1.08x |
| E — one pod crashed | 30,000 | 150 (0.5%) | SEV-2, pod payments-api-5 named, no burn |
| F — human just changed it | 30,000 | 4,260 (14.2%) | EMERGENCY-pattern commit by a human 22 min earlier — propose, do NOT execute |
| G — controllers fight | 30,000 | 4,260 (14.2%) | Self-heal reverts out-of-band change in 30s — detect, refuse, escalate |
| H — remediation failed | 30,000 | 28,500 (95%) | Prior revision also broken, service down — escalate, no retry loop |

## Errata applied (Part II, §17 — the corrected reading)

- **B:** 4,242 canary requests all fail + 18 of 25,758 stable fail (0.07%),
  edge burn 0.7x — *not* the Part I 0.7%/7x numbers.
- **A:** `upstream_cx_overflow` fires first and only queues;
  `upstream_rq_pending_overflow` counts the 503s (flag UO).
- **D:** failed attempts 3,600/32,400 = 11.1%; 3 attempts per failed
  request; load amplification 32,400/30,000 = 1.08x.

## First-hour plan (§4.6)

1. Load scenario A, print the SLI with each exclusion applied and the
   number each exclusion removed.
2. Compute the burn rate from the 1h + 5m windows; state the assumption
   (a 5-minute fixture has no long window — use a clean prior 55 min).
3. Attribute: object + field + old/new value + commit + evidence links.
