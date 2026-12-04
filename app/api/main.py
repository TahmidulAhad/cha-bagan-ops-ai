"""CHA-BAGAN OPS AI — HTTP API (Phase 2: Judgement 2 / R2+R3).

Thin layer only: it loads config, loads fixtures through the adapters,
calls the pure core for SLI, burn-rate, attribution and blast-radius
math, and returns JSON. No decision logic lives here — that is the
core's job, so the same computation runs identically in tests, in the
API and in the CLI.

Endpoints
----------
GET  /health                    liveness + dependency state
GET  /scenarios                 the eight baseline scenarios + load state
POST /scenarios/{id}/load       load a fixture into SQLite (idempotent)
GET  /sli?scenario=A            honest SLI with per-exclusion counts
GET  /burn-rate?scenario=A      burn-rate ladder + page decision
GET  /attribute?scenario=A      R2 attribution (object/field/values +
                                evidence links + ruled-out alternatives,
                                or NEEDS_REVIEW)
GET  /blast-radius?scenario=A   R3 blast radius + severity
GET  /                          the demo UI (plain HTML/JS)

GET /sli and /burn-rate auto-load the scenario on first use, so the
demo works with a single request; loading is idempotent, so calling
them twice changes nothing.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from ..adapters import FixtureError, FixtureLoader, SqliteStore, load_config
from ..core import assess_blast, attribute, burn as burn_core
from ..core import compute_sli

VERSION = "0.2.0"


def create_app(
    config_path: str | Path = "config.yaml",
    fixtures_dir: str | Path = "fixtures",
    db_path: str | Path = "data/cha-bagan.db",
) -> FastAPI:
    config = load_config(config_path)
    fixtures = FixtureLoader(fixtures_dir)
    store = SqliteStore(db_path)

    app = FastAPI(title="CHA-BAGAN OPS AI", version=VERSION)

    def ensure_loaded(scenario_id: str) -> dict:
        """Load the fixture into SQLite (idempotent) and compute + persist
        its SLI. Returns the persisted SLI dict."""
        loaded_ids = {s["scenario_id"] for s in store.list_loaded_scenarios()}
        cached = store.get_sli_result(scenario_id)
        if scenario_id in loaded_ids and cached is not None:
            return cached
        try:
            fixture = fixtures.load_scenario(scenario_id)
        except FixtureError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        store.load_observations(
            scenario_id, fixture["title"], fixture["file"], fixture["observations"]
        )
        observations = store.get_observations(scenario_id)
        result = compute_sli(
            scenario_id,
            fixture["window_start"],
            fixture["window_end"],
            observations,
            config.exclusions,
        ).to_dict()
        store.save_sli_result(scenario_id, result)
        return result

    def burn_payload(scenario_id: str) -> dict:
        sli = ensure_loaded(scenario_id)
        honest = sli["honest"]
        failed = honest["failed"]
        countable = honest["countable_requests"]
        observed_seconds = sli["window"]["observed_seconds"]
        evaluations = burn_core.evaluate_tiers(
            failed, countable, observed_seconds, config
        )
        budget_total = burn_core.budget_total_failures(config.slo)
        decision = burn_core.page_decision(evaluations)
        return {
            "scenario_id": scenario_id,
            "slo": {
                "service": config.slo.service,
                "objective": config.slo.objective,
                "budget_window_days": config.slo.budget_window_days,
                "allowed_error_rate": config.slo.allowed_error_rate,
            },
            "error_budget": {
                "total_allowed_failures": budget_total,
                "consumed_in_window": failed,
                "consumed_pct_of_budget": burn_core.budget_consumed_pct(
                    failed, budget_total
                ),
                "remaining_after_window": budget_total - failed,
                "note": (
                    "Consumed/remaining are for the observed window only; "
                    "a full 30-day consumption needs 30 days of data."
                ),
            },
            "burn_rates": {
                "raw_5m_burn": burn_core.burn_rate(
                    sli["raw"]["error_rate"], config.slo.objective
                ),
                "honest_5m_burn": burn_core.burn_rate(
                    honest["error_rate"], config.slo.objective
                ),
            },
            "long_window_assumption": {
                "prior": config.long_window_prior,
                "note": config.long_window_note,
                "detail": (
                    "A 5-minute fixture has no long window (errata P1 #5). "
                    "Long windows extend the observed window with a clean "
                    "prior at the configured request rate. "
                    "'rate_held' shows the burn if the observed honest "
                    "error rate continued for the whole long window."
                ),
            },
            "tiers": [ev.to_dict() for ev in evaluations],
            "page_decision": decision,
        }

    def judgement2(scenario_id: str) -> tuple[dict, dict]:
        """(attribution dict, blast dict) for one scenario, via the
        core. Loads the full fixture (metrics, logs, traces,
        revisions) — the R1 endpoints only need observations."""
        try:
            fixture = fixtures.load_scenario(scenario_id)
        except FixtureError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        sli = compute_sli(
            scenario_id,
            fixture["window_start"],
            fixture["window_end"],
            fixture["observations"],
            config.exclusions,
        )
        evaluations = burn_core.evaluate_tiers(
            sli.failed_countable, sli.countable, sli.observed_seconds, config
        )
        decision = burn_core.page_decision(evaluations)
        firing = decision["decision"] == "PAGE"
        result = attribute(fixture)
        blast = assess_blast(
            scenario_id,
            sli,
            fixture["observations"],
            fixture["log_lines"],
            fixture["trace_spans"],
            result,
            page_firing=firing,
            page_threshold=config.tiers[0].threshold,
            allowed_error_rate=config.slo.allowed_error_rate,
        )
        return result.to_dict(), blast.to_dict()

    @app.get("/health")
    def health() -> dict:
        return {
            "status": "ok",
            "service": "cha-bagan-ops",
            "version": VERSION,
            "phase": "Phase 2 — Judgement 2 (R2+R3)",
            "config": {
                "slo_objective": config.slo.objective,
                "budget_window_days": config.slo.budget_window_days,
                "tiers": len(config.tiers),
            },
            "db": "ok",
            "scenarios_loaded": len(store.list_loaded_scenarios()),
        }

    @app.get("/scenarios")
    def scenarios() -> dict:
        loaded = {
            s["scenario_id"]: s for s in store.list_loaded_scenarios()
        }
        items = []
        for meta in fixtures.list_scenarios():
            item = dict(meta)
            item["loaded"] = meta["id"] in loaded
            item["row_count"] = loaded.get(meta["id"], {}).get("row_count")
            items.append(item)
        return {"scenarios": items}

    @app.post("/scenarios/{scenario_id}/load")
    def load_scenario(scenario_id: str) -> dict:
        result = ensure_loaded(scenario_id)
        return {"loaded": scenario_id, "rows": result["total_requests"], "sli": result}

    @app.get("/sli")
    def sli(scenario: str = "A") -> dict:
        return ensure_loaded(scenario)

    @app.get("/burn-rate")
    def burn_rate_endpoint(scenario: str = "A") -> dict:
        return burn_payload(scenario)

    @app.get("/attribute")
    def attribute_endpoint(scenario: str = "A") -> dict:
        result, _ = judgement2(scenario)
        return result

    @app.get("/blast-radius")
    def blast_radius_endpoint(scenario: str = "A") -> dict:
        _, blast = judgement2(scenario)
        return blast

    ui_dir = Path(__file__).resolve().parent.parent / "ui"
    if ui_dir.is_dir():
        app.mount("/ui", StaticFiles(directory=str(ui_dir)), name="ui")

        @app.get("/")
        def index() -> FileResponse:
            return FileResponse(str(ui_dir / "index.html"))

    return app


# Default app for `uvicorn app.api.main:app`.
app = create_app(
    config_path=Path(__file__).resolve().parent.parent.parent / "config.yaml",
    fixtures_dir=Path(__file__).resolve().parent.parent.parent / "fixtures",
    db_path=Path(__file__).resolve().parent.parent.parent / "data" / "cha-bagan.db",
)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.api.main:app", host="127.0.0.1", port=8000, reload=True)
