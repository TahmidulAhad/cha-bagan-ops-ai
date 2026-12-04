"""Adapter: SQLite store for request observations and SLI results.

Standard-library sqlite3 only. The store is the persistence behind the
"error budget consumption persists across a restart" check (Section 13):
loading a scenario, computing its SLI and restarting the server loses
nothing.

Idempotency: ``load_observations`` deletes the scenario's old rows and
inserts the new ones inside one transaction, so loading the same
fixture twice leaves exactly one copy of each row.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS scenarios (
    scenario_id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    file TEXT NOT NULL DEFAULT '',
    loaded_at TEXT NOT NULL DEFAULT (datetime('now')),
    row_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS requests (
    scenario_id TEXT NOT NULL,
    id TEXT NOT NULL,
    timestamp_offset INTEGER NOT NULL,
    route TEXT NOT NULL,
    service TEXT NOT NULL,
    outcome TEXT NOT NULL,
    attempt_number INTEGER NOT NULL,
    is_canary INTEGER NOT NULL,
    mesh_rejected INTEGER NOT NULL,
    latency_ms INTEGER NOT NULL,
    PRIMARY KEY (scenario_id, id)
);
CREATE TABLE IF NOT EXISTS sli_results (
    scenario_id TEXT PRIMARY KEY,
    computed_at TEXT NOT NULL DEFAULT (datetime('now')),
    result_json TEXT NOT NULL
);
"""


class SqliteStore:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: FastAPI runs sync endpoints in a
        # worker thread pool, so the connection is used from threads
        # other than the one that created it. The store is only ever
        # used by one request at a time in this deployment (single
        # uvicorn worker, no concurrent writers).
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def load_observations(
        self, scenario_id: str, title: str, file: str, observations: list[dict]
    ) -> int:
        """Replace one scenario's rows (idempotent) and return the count."""
        with self._conn:
            self._conn.execute(
                "DELETE FROM requests WHERE scenario_id = ?", (scenario_id,)
            )
            self._conn.executemany(
                """INSERT INTO requests
                   (scenario_id, id, timestamp_offset, route, service, outcome,
                    attempt_number, is_canary, mesh_rejected, latency_ms)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        scenario_id,
                        obs["id"],
                        int(obs.get("timestamp", 0)),
                        str(obs.get("route", "")),
                        str(obs.get("service", "")),
                        str(obs.get("outcome", "")),
                        int(obs.get("attempt_number", 1)),
                        1 if obs.get("is_canary") else 0,
                        1 if obs.get("mesh_rejected") else 0,
                        int(obs.get("latency_ms", 0)),
                    )
                    for obs in observations
                ],
            )
            self._conn.execute(
                """INSERT INTO scenarios (scenario_id, title, file, row_count)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(scenario_id) DO UPDATE SET
                     title = excluded.title,
                     file = excluded.file,
                     loaded_at = datetime('now'),
                     row_count = excluded.row_count""",
                (scenario_id, title, file, len(observations)),
            )
        return len(observations)

    def get_observations(self, scenario_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM requests WHERE scenario_id = ? ORDER BY id",
            (scenario_id,),
        ).fetchall()
        return [
            {
                "id": row["id"],
                "timestamp": row["timestamp_offset"],
                "route": row["route"],
                "service": row["service"],
                "outcome": row["outcome"],
                "attempt_number": row["attempt_number"],
                "is_canary": bool(row["is_canary"]),
                "mesh_rejected": bool(row["mesh_rejected"]),
                "latency_ms": row["latency_ms"],
            }
            for row in rows
        ]

    def list_loaded_scenarios(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT scenario_id, title, file, loaded_at, row_count "
            "FROM scenarios ORDER BY scenario_id"
        ).fetchall()
        return [dict(row) for row in rows]

    def save_sli_result(self, scenario_id: str, result: dict) -> None:
        with self._conn:
            self._conn.execute(
                """INSERT INTO sli_results (scenario_id, result_json)
                   VALUES (?, ?)
                   ON CONFLICT(scenario_id) DO UPDATE SET
                     computed_at = datetime('now'),
                     result_json = excluded.result_json""",
                (scenario_id, json.dumps(result)),
            )

    def get_sli_result(self, scenario_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT result_json FROM sli_results WHERE scenario_id = ?",
            (scenario_id,),
        ).fetchone()
        return json.loads(row["result_json"]) if row else None
