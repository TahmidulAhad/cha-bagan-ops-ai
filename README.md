# CHA-BAGAN OPS AI — agentic incident commander for Kolapata Pay

**Phase 1 done: Judgement 1 (R1)** — honest SLI + burn-rate ladder + page
decision. Next: Judgement 2 (R2/R3 attribution + severity).

Team Tectonic · AI Builders Hackathon final, MU CSE Fest 2026, Sylhet.
24-hour build; local execution. The problem statement is
`Final_CHA-BAGAN_OPS_AI_-_AI_Builders_Hackathon_2026.pdf` (read it before
changing anything — the fixture numbers and the errata in §17 are the
ground truth, not this README).

## What this is

A platform that decides, from raw telemetry:

1. **Judgement 1** — is the SLO really burning, or is the number lying?
   (this phase: `app/core/sli.py` + `app/core/burn.py`)
2. **Judgement 2** — is the failing service the broken thing? (next)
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
| `GET /` | demo UI — raw vs honest, exclusions, budget, ladder |

`/sli` and `/burn-rate` auto-load the scenario on first use.

## The numbers (verified from the fixtures)

| Scenario | Raw | Honest SLI | 5m burn | Page? |
|---|---|---|---|---|
| A — pool collapsed | 14.2% | 14.2% (nothing excluded) | 142x | No tier fires under the clean-prior assumption* |
| B — canary failing | 14.2% | 99.93% (0.07% errors) | 0.7x | NO_PAGE |
| C — mesh shedding | 30.1% | 99.9% (0.1% errors) | 1.0x | NO_PAGE |
| D — retries amplified | 11.1% attempts | 96% (4% user-visible) | 40x | NO_PAGE under clean prior* |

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
app/core/              domain: SLI, burn rate, config model, ports.
                       Pure stdlib. NO framework/DB/HTTP/LLM import
                       (enforced by tests/test_architecture.py).
app/adapters/          config_loader (YAML), fixture_loader (JSON),
                       sqlite_store (requests + SLI results)
app/api/               FastAPI — thin layer, no decision logic
app/ui/                plain HTML/JS demo page (no build step)
fixtures/              Official organizer fixtures A–H, corrected reading (see fixtures/README.md)
scripts/make_fixtures.py   generator reference for the fixtures
tests/                 pytest — SLI, burn, loader, API, architecture
docs/ADR-001-*.md      why dual-window + exclusions
```

## Swapping in the real organizer fixtures

The team does **not** have the organizer `fixtures/` folder yet. When it
arrives: replace the contents of `fixtures/` (keep `index.json` +
`scenario-A.compact.json` … `scenario-H.compact.json` in the Appendix A
format), delete `data/cha-bagan.db`, restart. No code change. The loader
validates the columns and fails loudly on a malformed file.

## Tests

```bash
.venv/bin/pytest -v
```

33 tests: SLI per scenario (A–D), burn-rate math, tier boundaries,
config-driven recomputation, idempotent reload, drop-in loader, API,
and the core-import architecture test.

## Config

Everything that decides an answer lives in `config.yaml`: SLO 99.9%,
30-day budget, the four ladder tiers, the three exclusion switches, the
long-window assumption. Change the objective to 99% and the burn rates
and tier decisions recompute from the same stored data.

## What is NOT here yet (next steps)

- **R2/R3 (Judgement 2):** attribution — object + field + old/new value
  + commit + evidence links; blast radius; SEV-1/2/3. The fixture data
  is already loaded (`metric_series`, `log_lines`, `trace_spans`,
  `config_revisions` ride along in the loader).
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
