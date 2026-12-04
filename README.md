# CHA-BAGAN OPS AI — agentic incident commander for Kolapata Pay

**Phase 2 done: Judgement 2 (R2+R3)** — attribution + blast radius +
severity, on top of R1's honest SLI + burn-rate ladder. Next: Judgement 3
(R4–R6 recovery, approval, idempotent execution).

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
   the outcome? (next)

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
| `GET /` | demo UI — raw vs honest, attribution + severity, evidence, exclusions, budget, ladder |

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

## Layout (hexagonal)

```
config.yaml            SLO, budget, ladder, exclusions — never hard-coded
app/core/              domain: SLI, burn rate, attribution, blast radius,
                       config model, ports. Pure stdlib. NO framework/
                       DB/HTTP/LLM import (enforced by
                       tests/test_architecture.py).
app/adapters/          config_loader (YAML), fixture_loader (JSON),
                       sqlite_store (requests + SLI results)
app/api/               FastAPI — thin layer, no decision logic
app/ui/                plain HTML/JS demo page (no build step)
fixtures/              Official organizer fixtures A–H, corrected reading (see fixtures/README.md)
scripts/make_fixtures.py   generator reference for the fixtures
tests/                 pytest — SLI, burn, attribution, blast, loader,
                       API, architecture
docs/ADR-001-*.md      why dual-window + exclusions
docs/ADR-002-*.md      the severity formula (R3)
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

## Tests

```bash
.venv/bin/pytest -v
```

51 tests: SLI per scenario (A–D), burn-rate math, tier boundaries,
config-driven recomputation, idempotent reload, drop-in loader, API,
attribution per scenario (A–H + three decline cases), blast radius +
severity (incl. B-not-SEV-1, E-pod-named-SEV-2, D amplification 2.78x /
1.08x, declined → UNATTRIBUTED), and the core-import architecture test.

## Config

Everything that decides an answer lives in `config.yaml`: SLO 99.9%,
30-day budget, the four ladder tiers, the three exclusion switches, the
long-window assumption. Change the objective to 99% and the burn rates
and tier decisions recompute from the same stored data.

## What is NOT here yet (next steps)

- **R4–R6 (Judgement 3):** recovery ladder, approval gate, idempotent
  execution, audit trail, verify + close.
- **Part II (R7–R17):** OTel Collector, 72h evaluator, Git Saga, agent
  loop R15/R16, two instances + load balancer.

## Honest limitations

- Fixtures are the **official organizer files, corrected reading**
  (`fixtures/corrected/` from github.com/LotifurShabbir/pset_final,
  seed 20261203). The base (uncorrected) reading differs in B (0.7% vs
  0.07% honest) — the corrected set is what Part II checks use.
- Long-window burn rates rest on the stated clean-prior assumption;
  a real deployment computes them from real hours of data.
- 5-minute fixtures cannot prove a page decision by themselves — the
  platform says so instead of pretending otherwise.
