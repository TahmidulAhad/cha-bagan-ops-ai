"""Adapter: load baseline fixtures (Appendix A compact format).

A fixture file carries request observations in columnar form::

    {"columns": ["timestamp", "route", "service", "outcome",
                 "attempt_number", "is_canary", "mesh_rejected", "latency_ms"],
     "rows": [[0, "/v1/payments/charge", "payments-api", "success", 1, false, false, 52]]}

Conventions (declared in the file itself, Appendix A.2):

- id is DERIVED, not stored: REQ- + 1-based row number, zero-padded to 5.
- timestamp is an OFFSET in seconds from window.start, not absolute.

The loader reads whatever is in the fixtures folder — scenario ids,
counts and files all come from index.json and the files themselves, so
a drop-in replacement folder (the organizer fixtures) works with no
code change. Nothing here is hard-coded to scenario A, B, or any id.

Metric series, log lines, trace spans and config revisions are already
named-field objects in the file; they are returned as-is (R2/R3 will
use them — this step only needs the request observations).
"""

from __future__ import annotations

import json
from pathlib import Path

REQUIRED_COLUMNS = (
    "timestamp",
    "route",
    "service",
    "outcome",
    "attempt_number",
    "is_canary",
    "mesh_rejected",
    "latency_ms",
)


class FixtureError(ValueError):
    """Raised when a fixture folder or file is missing or malformed."""


class FixtureLoader:
    def __init__(self, fixtures_dir: str | Path):
        self.dir = Path(fixtures_dir)
        if not self.dir.is_dir():
            raise FixtureError(f"fixtures directory not found: {self.dir}")

    def list_scenarios(self) -> list[dict]:
        index_path = self.dir / "index.json"
        if not index_path.exists():
            raise FixtureError(f"index.json not found in {self.dir}")
        with index_path.open(encoding="utf-8") as fh:
            index = json.load(fh)
        scenarios = index.get("scenarios", [])
        if not scenarios:
            raise FixtureError(f"index.json in {self.dir} lists no scenarios")
        return scenarios

    def load_scenario(self, scenario_id: str) -> dict:
        """Full fixture for one scenario id (e.g. 'A')."""
        scenarios = {s["id"]: s for s in self.list_scenarios()}
        meta = scenarios.get(scenario_id)
        if meta is None:
            known = ", ".join(sorted(scenarios))
            raise FixtureError(
                f"unknown scenario {scenario_id!r}; known scenarios: {known}"
            )
        path = self.dir / meta["file"]
        if not path.exists():
            raise FixtureError(f"fixture file missing: {path}")
        with path.open(encoding="utf-8") as fh:
            data = json.load(fh)

        observations = self._observations(data)
        window = data.get("window", {})
        return {
            "scenario_id": scenario_id,
            "title": meta.get("title", ""),
            "file": meta["file"],
            "window_start": window.get("start", ""),
            "window_end": window.get("end", ""),
            "notes": data.get("notes", []),
            "observations": observations,
            "metric_series": data.get("metric_series", []),
            "log_lines": data.get("log_lines", []),
            "trace_spans": data.get("trace_spans", []),
            "config_revisions": data.get("config_revisions", []),
            # Fixture context (Appendix A): decision_time, the declared
            # emergency pattern, human principals, GitOps controllers and
            # any prior remediation attempt. R4's safety gate reads it;
            # a fixture without context behaves as "no controller, no
            # prior attempt, decision at the end of the window".
            "context": data.get("context", {}) or {},
        }

    @staticmethod
    def _observations(data: dict) -> list[dict]:
        block = data.get("request_observations")
        if not isinstance(block, dict):
            raise FixtureError("fixture is missing 'request_observations'")
        columns = block.get("columns", [])
        missing = [c for c in REQUIRED_COLUMNS if c not in columns]
        if missing:
            raise FixtureError(
                f"fixture columns are missing required fields: {missing}"
            )
        rows = block.get("rows", [])
        observations = []
        for n, row in enumerate(rows, start=1):
            obs = dict(zip(columns, row))
            obs["id"] = f"REQ-{n:05d}"
            observations.append(obs)
        return observations
