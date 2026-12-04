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
-- R4–R6 (Phase 3): incidents, their decision history and the
-- idempotent action executions. Timestamps are stored in UTC
-- (datetime('now') is UTC in SQLite); the display timezone is
-- +06:00 (config timezone.display).
CREATE TABLE IF NOT EXISTS incidents (
    id TEXT PRIMARY KEY,
    scenario_id TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT '',
    severity_reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'DETECTED',
    decision_state_json TEXT NOT NULL DEFAULT '{}',
    attribution_json TEXT NOT NULL DEFAULT '{}',
    blast_json TEXT NOT NULL DEFAULT '{}',
    plan_json TEXT NOT NULL DEFAULT '{}',
    error_budget_consumed INTEGER NOT NULL DEFAULT 0,
    error_budget_remaining INTEGER NOT NULL DEFAULT 0,
    failed_verifications INTEGER NOT NULL DEFAULT 0,
    previous_incident_id TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    timestamp TEXT NOT NULL DEFAULT (datetime('now')),
    note TEXT NOT NULL DEFAULT '',
    data_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS history_entity_idx ON history (entity_id);
CREATE TABLE IF NOT EXISTS action_executions (
    incident_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    action_id TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    outcome_json TEXT NOT NULL,
    executed_at TEXT NOT NULL DEFAULT (datetime('now')),
    replay_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (incident_id, idempotency_key)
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

    # --------------------------------------------------- incidents (R6)

    def create_incident(self, incident: dict) -> dict:
        """Insert one incident record (id supplied by the caller)."""
        with self._conn:
            self._conn.execute(
                """INSERT INTO incidents
                   (id, scenario_id, summary, severity, severity_reason,
                    status, decision_state_json, attribution_json,
                    blast_json, plan_json, error_budget_consumed,
                    error_budget_remaining, failed_verifications,
                    previous_incident_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    incident["id"],
                    incident["scenario_id"],
                    incident.get("summary", ""),
                    incident.get("severity", ""),
                    incident.get("severity_reason", ""),
                    incident.get("status", "DETECTED"),
                    json.dumps(incident.get("decision_state", {})),
                    json.dumps(incident.get("attribution", {})),
                    json.dumps(incident.get("blast", {})),
                    json.dumps(incident.get("plan", {})),
                    int(incident.get("error_budget_consumed", 0)),
                    int(incident.get("error_budget_remaining", 0)),
                    int(incident.get("failed_verifications", 0)),
                    incident.get("previous_incident_id"),
                ),
            )
        return self.get_incident(incident["id"])

    def get_incident(self, incident_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM incidents WHERE id = ?", (incident_id,)
        ).fetchone()
        return self._incident_row(row) if row else None

    def list_incidents(
        self,
        status: str | None = None,
        severity: str | None = None,
        scenario_id: str | None = None,
    ) -> list[dict]:
        query = "SELECT * FROM incidents WHERE 1 = 1"
        params: list = []
        if status:
            query += " AND status = ?"
            params.append(status)
        if severity:
            query += " AND severity = ?"
            params.append(severity)
        if scenario_id:
            query += " AND scenario_id = ?"
            params.append(scenario_id)
        query += " ORDER BY created_at, id"
        rows = self._conn.execute(query, params).fetchall()
        return [self._incident_row(row) for row in rows]

    def count_incidents_for_scenario(self, scenario_id: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM incidents WHERE scenario_id = ?",
            (scenario_id,),
        ).fetchone()
        return int(row["n"])

    def update_incident(self, incident_id: str, **fields) -> dict | None:
        """Update whitelisted columns of one incident."""
        allowed = {
            "summary",
            "severity",
            "severity_reason",
            "status",
            "decision_state",
            "attribution",
            "blast",
            "plan",
            "error_budget_consumed",
            "error_budget_remaining",
            "failed_verifications",
            "previous_incident_id",
        }
        assignments: list[str] = []
        params: list = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key in ("decision_state", "attribution", "blast", "plan"):
                assignments.append(f"{key}_json = ?")
                params.append(json.dumps(value))
            else:
                assignments.append(f"{key} = ?")
                params.append(value)
        if not assignments:
            return self.get_incident(incident_id)
        assignments.append("updated_at = datetime('now')")
        params.append(incident_id)
        with self._conn:
            self._conn.execute(
                f"UPDATE incidents SET {', '.join(assignments)} WHERE id = ?",
                params,
            )
        return self.get_incident(incident_id)

    @staticmethod
    def _incident_row(row) -> dict:
        data = dict(row)
        data["decision_state"] = json.loads(data.pop("decision_state_json") or "{}")
        data["attribution"] = json.loads(data.pop("attribution_json") or "{}")
        data["blast"] = json.loads(data.pop("blast_json") or "{}")
        data["plan"] = json.loads(data.pop("plan_json") or "{}")
        return data

    # ---------------------------------------------------- history (R6)

    def record_event(
        self,
        entity_id: str,
        event_type: str,
        actor: str = "",
        note: str = "",
        data: dict | None = None,
    ) -> int:
        """Append one history event. Timestamps are UTC (SQLite
        datetime('now')); display is +06:00."""
        with self._conn:
            cursor = self._conn.execute(
                """INSERT INTO history
                   (entity_id, event_type, actor, note, data_json)
                   VALUES (?, ?, ?, ?, ?)""",
                (entity_id, event_type, actor, note, json.dumps(data or {})),
            )
            return int(cursor.lastrowid)

    def list_history(self, entity_id: str) -> list[dict]:
        """Events for one incident — plus events whose data names a
        plan or action id, so /history/{plan_id} works too."""
        rows = self._conn.execute(
            "SELECT * FROM history WHERE entity_id = ? ORDER BY id",
            (entity_id,),
        ).fetchall()
        events = [self._history_row(row) for row in rows]
        if events:
            return events
        # No direct match: the id may be a plan or action id stored
        # inside an event's data.
        all_rows = self._conn.execute(
            "SELECT * FROM history ORDER BY id"
        ).fetchall()
        matched = []
        for row in all_rows:
            event = self._history_row(row)
            data = event["data"]
            if data.get("plan_id") == entity_id or data.get("action_id") == entity_id:
                matched.append(event)
        return matched

    @staticmethod
    def _history_row(row) -> dict:
        data = dict(row)
        data["data"] = json.loads(data.pop("data_json") or "{}")
        return data

    def count_history(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) AS n FROM history").fetchone()
        return int(row["n"])

    # ------------------------------------------- action executions (R5)

    def record_execution(
        self,
        incident_id: str,
        idempotency_key: str,
        action_id: str,
        action: str,
        target: str,
        actor: str,
        outcome: dict,
    ) -> dict:
        """Insert the execution, or return the recorded original when
        the key already exists (a replay — no double effect)."""
        existing = self.get_execution(incident_id, idempotency_key)
        if existing is not None:
            return existing
        with self._conn:
            self._conn.execute(
                """INSERT INTO action_executions
                   (incident_id, idempotency_key, action_id, action,
                    target, actor, outcome_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    incident_id,
                    idempotency_key,
                    action_id,
                    action,
                    target,
                    actor,
                    json.dumps(outcome),
                ),
            )
        return self.get_execution(incident_id, idempotency_key)

    def get_execution(
        self, incident_id: str, idempotency_key: str
    ) -> dict | None:
        row = self._conn.execute(
            """SELECT * FROM action_executions
               WHERE incident_id = ? AND idempotency_key = ?""",
            (incident_id, idempotency_key),
        ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["outcome"] = json.loads(data.pop("outcome_json") or "{}")
        return data

    def list_executions(self, incident_id: str) -> list[dict]:
        rows = self._conn.execute(
            """SELECT * FROM action_executions
               WHERE incident_id = ? ORDER BY executed_at""",
            (incident_id,),
        ).fetchall()
        out = []
        for row in rows:
            data = dict(row)
            data["outcome"] = json.loads(data.pop("outcome_json") or "{}")
            out.append(data)
        return out

    def increment_replay(self, incident_id: str, idempotency_key: str) -> None:
        with self._conn:
            self._conn.execute(
                """UPDATE action_executions
                   SET replay_count = replay_count + 1
                   WHERE incident_id = ? AND idempotency_key = ?""",
                (incident_id, idempotency_key),
            )
