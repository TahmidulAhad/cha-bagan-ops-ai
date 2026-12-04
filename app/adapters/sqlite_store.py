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
-- R7–R9 (Phase 4): one backend per signal, fed by the Collector
-- pipeline. Spans → the trace backend, logs → the log backend,
-- counters → the metrics backend. The outbox holds telemetry that
-- arrived while the Collector was down; it drains with dedupe, so
-- recovery never double-counts. telemetry_state keeps the
-- Collector's degraded flag across a restart.
CREATE TABLE IF NOT EXISTS telemetry_spans (
    scenario_id TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    span_id TEXT NOT NULL,
    parent_span_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    kind INTEGER NOT NULL DEFAULT 0,
    service TEXT NOT NULL DEFAULT '',
    status_code INTEGER NOT NULL DEFAULT 0,
    start_ns TEXT NOT NULL DEFAULT '',
    end_ns TEXT NOT NULL DEFAULT '',
    attributes_json TEXT NOT NULL DEFAULT '{}',
    sampled INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (scenario_id, span_id)
);
CREATE TABLE IF NOT EXISTS telemetry_logs (
    scenario_id TEXT NOT NULL,
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time_ns TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    trace_id TEXT NOT NULL DEFAULT '',
    service TEXT NOT NULL DEFAULT '',
    attributes_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS telemetry_counters (
    scenario_id TEXT NOT NULL,
    name TEXT NOT NULL,
    labels_json TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT 'counter',
    point_index INTEGER NOT NULL,
    value REAL,
    PRIMARY KEY (scenario_id, name, labels_json, point_index)
);
CREATE TABLE IF NOT EXISTS telemetry_outbox (
    dedupe_key TEXT PRIMARY KEY,
    scenario_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    queued_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS telemetry_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
-- R10–R12 (Phase 5): the revert PRs, the saga runs and the
-- two-part verifications. A saga run is stored as one JSON row
-- (steps, PR, compensations, verification) and replaced on each
-- advance, so a restart resumes the saga where it stopped.
CREATE TABLE IF NOT EXISTS revert_prs (
    id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    pr_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS saga_runs (
    id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    run_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS verifications (
    incident_id TEXT PRIMARY KEY,
    verification_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
-- R13–R14 (Phase 6): the platform's own telemetry (its own spans,
-- metrics, logs and worker heartbeats), the three 14B alert
-- states, and the operator corrections the ranking reuses.
-- Own telemetry lives in the same shared store as the incidents,
-- so it survives restarts and stays readable while the monitored
-- service is down.
CREATE TABLE IF NOT EXISTS own_spans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_id TEXT NOT NULL,
    span_id TEXT NOT NULL,
    parent_span_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'stage',
    status TEXT NOT NULL DEFAULT 'ok',
    started_at TEXT NOT NULL DEFAULT (datetime('now')),
    ended_at TEXT NOT NULL DEFAULT (datetime('now')),
    duration_ms REAL NOT NULL DEFAULT 0,
    attributes_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS own_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    labels_json TEXT NOT NULL DEFAULT '{}',
    value REAL NOT NULL DEFAULT 0,
    recorded_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS own_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    severity TEXT NOT NULL DEFAULT 'INFO',
    message TEXT NOT NULL DEFAULT '',
    trace_id TEXT NOT NULL DEFAULT '',
    attributes_json TEXT NOT NULL DEFAULT '{}',
    recorded_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS own_heartbeats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL DEFAULT 'worker',
    beat_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS alerts (
    alert_id TEXT PRIMARY KEY,
    state TEXT NOT NULL DEFAULT 'ok',
    fired_at TEXT,
    cleared_at TEXT,
    condition_since TEXT,
    condition_false_since TEXT,
    detail TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS operator_corrections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id TEXT NOT NULL,
    scenario_id TEXT NOT NULL DEFAULT '',
    field TEXT NOT NULL,
    object TEXT NOT NULL DEFAULT '',
    field_name TEXT NOT NULL DEFAULT '',
    original_value TEXT NOT NULL DEFAULT '',
    corrected_value TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
-- R15 bounded agent: every run and its full trajectory are
-- persisted, so a replay shows exactly what the agent saw, did
-- and was refused — and the trajectory survives a restart.
CREATE TABLE IF NOT EXISTS agent_runs (
    run_id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    scenario_id TEXT NOT NULL DEFAULT '',
    adapter TEXT NOT NULL DEFAULT 'rules',
    adapter_fallback INTEGER NOT NULL DEFAULT 0,
    autonomy_level TEXT NOT NULL DEFAULT 'L1',
    status TEXT NOT NULL DEFAULT 'done',
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS agent_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    step INTEGER NOT NULL,
    tool TEXT NOT NULL DEFAULT '',
    arguments_json TEXT NOT NULL DEFAULT '{}',
    result_summary TEXT NOT NULL DEFAULT '',
    reasoning_summary TEXT NOT NULL DEFAULT '',
    guardrails_json TEXT NOT NULL DEFAULT '[]',
    duration_ms REAL NOT NULL DEFAULT 0,
    tokens INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ok'
);
CREATE INDEX IF NOT EXISTS idx_agent_runs_incident ON agent_runs (incident_id);
CREATE INDEX IF NOT EXISTS idx_agent_steps_run ON agent_steps (run_id, step);
"""


class SqliteStore:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: FastAPI runs sync endpoints in a
        # worker thread pool, so the connection is used from threads
        # other than the one that created it.
        # WAL mode + busy_timeout (R17): two API instances and the
        # worker share ONE database file behind the load balancer.
        # WAL lets readers and writers proceed together instead of
        # "database is locked"; busy_timeout makes a writer wait
        # 30 s for the lock rather than failing at once.
        self._conn = sqlite3.connect(
            str(self.db_path), check_same_thread=False, timeout=30.0
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA busy_timeout=30000;")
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
        timestamp: str | None = None,
    ) -> int:
        """Append one history event. Timestamps are UTC (SQLite
        datetime('now')); display is +06:00. ``timestamp`` lets a
        caller record an event at an explicit time (tests and
        replays) — otherwise the current time is used."""
        with self._conn:
            if timestamp is None:
                cursor = self._conn.execute(
                    """INSERT INTO history
                       (entity_id, event_type, actor, note, data_json)
                       VALUES (?, ?, ?, ?, ?)""",
                    (entity_id, event_type, actor, note, json.dumps(data or {})),
                )
            else:
                cursor = self._conn.execute(
                    """INSERT INTO history
                       (entity_id, event_type, actor, note, data_json,
                        timestamp)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        entity_id,
                        event_type,
                        actor,
                        note,
                        json.dumps(data or {}),
                        timestamp,
                    ),
                )
            return int(cursor.lastrowid)

    def list_recent_history(self, limit: int = 1000) -> list[dict]:
        """All recent history events, newest last — the alert
        evaluation scans these for self-heal reverts."""
        rows = self._conn.execute(
            "SELECT * FROM history ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [self._history_row(row) for row in reversed(rows)]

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

    # ------------------------------------------- telemetry (R7–R9)
    # One backend per signal. Writes are INSERT OR REPLACE on the
    # natural dedupe key, so re-ingesting a scenario never
    # double-counts — the same property the outbox drain relies on.

    def store_spans(self, scenario_id: str, spans: list[dict]) -> int:
        """Store (normalised) spans in the trace backend."""
        with self._conn:
            self._conn.executemany(
                """INSERT OR REPLACE INTO telemetry_spans
                   (scenario_id, trace_id, span_id, parent_span_id,
                    name, kind, service, status_code, start_ns, end_ns,
                    attributes_json, sampled)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        scenario_id,
                        str(s.get("trace_id", "")),
                        str(s.get("span_id", "")),
                        str(s.get("parent_span_id", "")),
                        str(s.get("name", "")),
                        int(s.get("kind", 0)),
                        str(s.get("service", "")),
                        int(s.get("status_code", 0)),
                        str(s.get("start_ns", "")),
                        str(s.get("end_ns", "")),
                        json.dumps(s.get("attributes", {}) or {}),
                        1 if s.get("sampled", True) else 0,
                    )
                    for s in spans
                ],
            )
        return len(spans)

    def get_spans(self, scenario_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM telemetry_spans WHERE scenario_id = ?",
            (scenario_id,),
        ).fetchall()
        out = []
        for row in rows:
            data = dict(row)
            data["attributes"] = json.loads(data.pop("attributes_json") or "{}")
            data["sampled"] = bool(data.pop("sampled"))
            out.append(data)
        return out

    def store_logs(self, scenario_id: str, logs: list[dict]) -> int:
        """Store log records in the log backend. Logs have no
        natural id in the fixture, so re-ingest replaces the
        scenario's rows wholesale (delete + insert, one
        transaction) — exactly like load_observations."""
        with self._conn:
            self._conn.execute(
                "DELETE FROM telemetry_logs WHERE scenario_id = ?",
                (scenario_id,),
            )
            self._conn.executemany(
                """INSERT INTO telemetry_logs
                   (scenario_id, time_ns, severity, body, trace_id,
                    service, attributes_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        scenario_id,
                        str(r.get("time_ns", "")),
                        str(r.get("severity", "")),
                        str(r.get("body", "")),
                        str(r.get("trace_id", "")),
                        str(r.get("service", "")),
                        json.dumps(r.get("attributes", {}) or {}),
                    )
                    for r in logs
                ],
            )
        return len(logs)

    def get_logs(self, scenario_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM telemetry_logs WHERE scenario_id = ? ORDER BY id",
            (scenario_id,),
        ).fetchall()
        out = []
        for row in rows:
            data = dict(row)
            data.pop("id", None)
            data["attributes"] = json.loads(data.pop("attributes_json") or "{}")
            out.append(data)
        return out

    def store_counters(self, scenario_id: str, counters: list[dict]) -> int:
        """Store counter series points in the metrics backend.
        A point is keyed by (series, point_index); re-ingest
        replaces the same points, never duplicates them."""
        rows = []
        for series in counters:
            labels_json = json.dumps(
                series.get("labels", {}) or {}, sort_keys=True
            )
            for index, value in enumerate(series.get("values", [])):
                rows.append(
                    (
                        scenario_id,
                        str(series.get("name", "")),
                        labels_json,
                        str(series.get("type", "counter")),
                        index,
                        None if value is None else float(value),
                    )
                )
        with self._conn:
            self._conn.executemany(
                """INSERT OR REPLACE INTO telemetry_counters
                   (scenario_id, name, labels_json, type, point_index, value)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                rows,
            )
        return len(rows)

    def get_counters(self, scenario_id: str) -> list[dict]:
        """Counter series rebuilt from the metrics backend, in the
        same shape the advanced loader returns."""
        rows = self._conn.execute(
            """SELECT name, labels_json, type, point_index, value
               FROM telemetry_counters WHERE scenario_id = ?
               ORDER BY name, labels_json, point_index""",
            (scenario_id,),
        ).fetchall()
        series: dict[tuple, dict] = {}
        for row in rows:
            key = (row["name"], row["labels_json"], row["type"])
            entry = series.get(key)
            if entry is None:
                entry = {
                    "name": row["name"],
                    "labels": json.loads(row["labels_json"] or "{}"),
                    "type": row["type"],
                    "values": {},
                }
                series[key] = entry
            entry["values"][int(row["point_index"])] = row["value"]
        out = []
        for entry in series.values():
            points = entry.pop("values")
            top = max(points) if points else -1
            entry["values"] = [points.get(i) for i in range(top + 1)]
            out.append(entry)
        return out

    def telemetry_counts(self, scenario_id: str) -> dict:
        counts = {}
        for table in ("telemetry_spans", "telemetry_logs", "telemetry_counters"):
            row = self._conn.execute(
                f"SELECT COUNT(*) AS n FROM {table} WHERE scenario_id = ?",
                (scenario_id,),
            ).fetchone()
            counts[table] = int(row["n"])
        return counts

    def list_telemetry_scenarios(self) -> list[str]:
        rows = self._conn.execute(
            "SELECT DISTINCT scenario_id FROM telemetry_counters"
        ).fetchall()
        return [row["scenario_id"] for row in rows]

    # -- outbox: telemetry that arrived while the Collector was down.

    def outbox_enqueue(
        self,
        dedupe_key: str,
        scenario_id: str,
        kind: str,
        payload: dict,
        timestamp: str | None = None,
    ) -> bool:
        """Queue one item. Returns False when the key is already
        queued (a duplicate is dropped, never stored twice).
        ``timestamp`` records an explicit queue time (tests)."""
        with self._conn:
            if timestamp is None:
                cursor = self._conn.execute(
                    """INSERT OR IGNORE INTO telemetry_outbox
                       (dedupe_key, scenario_id, kind, payload_json)
                       VALUES (?, ?, ?, ?)""",
                    (
                        dedupe_key,
                        scenario_id,
                        kind,
                        json.dumps(payload),
                    ),
                )
            else:
                cursor = self._conn.execute(
                    """INSERT OR IGNORE INTO telemetry_outbox
                       (dedupe_key, scenario_id, kind, payload_json,
                        queued_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    (
                        dedupe_key,
                        scenario_id,
                        kind,
                        json.dumps(payload),
                        timestamp,
                    ),
                )
        return cursor.rowcount == 1

    def outbox_list(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM telemetry_outbox ORDER BY queued_at"
        ).fetchall()
        out = []
        for row in rows:
            data = dict(row)
            data["payload"] = json.loads(data.pop("payload_json") or "{}")
            out.append(data)
        return out

    def outbox_drain(self) -> list[dict]:
        """Take every queued item out of the outbox (one
        transaction). The caller replays them through the pipeline;
        the backends dedupe on their natural keys, so a drain after
        a partial recovery still cannot double-count."""
        items = self.outbox_list()
        with self._conn:
            self._conn.execute("DELETE FROM telemetry_outbox")
        return items

    # -- collector state (degraded flag survives a restart).

    def set_telemetry_state(self, key: str, value: str) -> None:
        with self._conn:
            self._conn.execute(
                """INSERT OR REPLACE INTO telemetry_state (key, value)
                   VALUES (?, ?)""",
                (key, value),
            )

    def get_telemetry_state(self, key: str) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM telemetry_state WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row is not None else None

    # ------------------------------------------------ R10–R12 (Phase 5)

    def save_revert_pr(self, pr: dict) -> None:
        """Insert or replace one revert PR (id supplied by the caller)."""
        with self._conn:
            self._conn.execute(
                """INSERT INTO revert_prs (id, incident_id, pr_json)
                   VALUES (?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     incident_id = excluded.incident_id,
                     updated_at = datetime('now'),
                     pr_json = excluded.pr_json""",
                (pr["id"], pr["incident_id"], json.dumps(pr)),
            )

    def get_revert_pr(self, pr_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT pr_json FROM revert_prs WHERE id = ?", (pr_id,)
        ).fetchone()
        return json.loads(row["pr_json"]) if row else None

    def list_revert_prs(self, incident_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT pr_json FROM revert_prs WHERE incident_id = ? "
            "ORDER BY created_at",
            (incident_id,),
        ).fetchall()
        return [json.loads(row["pr_json"]) for row in rows]

    def save_saga_run(self, run: dict) -> None:
        """Insert or replace one saga run (id supplied by the caller)."""
        with self._conn:
            self._conn.execute(
                """INSERT INTO saga_runs (id, incident_id, run_json)
                   VALUES (?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     incident_id = excluded.incident_id,
                     updated_at = datetime('now'),
                     run_json = excluded.run_json""",
                (run["id"], run["incident_id"], json.dumps(run)),
            )

    def get_saga_run(self, run_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT run_json FROM saga_runs WHERE id = ?", (run_id,)
        ).fetchone()
        return json.loads(row["run_json"]) if row else None

    def get_saga_run_for_incident(self, incident_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT run_json FROM saga_runs WHERE incident_id = ? "
            "ORDER BY updated_at DESC LIMIT 1",
            (incident_id,),
        ).fetchone()
        return json.loads(row["run_json"]) if row else None

    def save_verification(self, incident_id: str, verification: dict) -> None:
        """Insert or replace the two-part verification for an incident."""
        with self._conn:
            self._conn.execute(
                """INSERT INTO verifications (incident_id, verification_json)
                   VALUES (?, ?)
                   ON CONFLICT(incident_id) DO UPDATE SET
                     updated_at = datetime('now'),
                     verification_json = excluded.verification_json""",
                (incident_id, json.dumps(verification)),
            )

    def get_verification(self, incident_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT verification_json FROM verifications "
            "WHERE incident_id = ?",
            (incident_id,),
        ).fetchone()
        return json.loads(row["verification_json"]) if row else None

    # ------------------------------------------------------------------
    # Own telemetry (R13)
    # ------------------------------------------------------------------

    def record_own_span(
        self,
        trace_id: str,
        span_id: str,
        parent_span_id: str,
        name: str,
        stage: str,
        kind: str,
        status: str,
        attributes: dict,
        started_at: str,
        ended_at: str,
        duration_ms: float,
    ) -> dict:
        with self._conn:
            self._conn.execute(
                """INSERT INTO own_spans
                   (trace_id, span_id, parent_span_id, name, stage,
                    kind, status, started_at, ended_at, duration_ms,
                    attributes_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    trace_id,
                    span_id,
                    parent_span_id,
                    name,
                    stage,
                    kind,
                    status,
                    started_at,
                    ended_at,
                    float(duration_ms),
                    json.dumps(attributes),
                ),
            )
        return {
            "trace_id": trace_id,
            "span_id": span_id,
            "parent_span_id": parent_span_id,
            "name": name,
            "stage": stage,
            "kind": kind,
            "status": status,
            "started_at": started_at,
            "ended_at": ended_at,
            "duration_ms": float(duration_ms),
            "attributes": dict(attributes),
        }

    def list_own_spans(
        self, trace_id: str | None = None, limit: int = 200
    ) -> list[dict]:
        if trace_id:
            rows = self._conn.execute(
                "SELECT * FROM own_spans WHERE trace_id = ? ORDER BY id LIMIT ?",
                (trace_id, int(limit)),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM own_spans ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [self._own_span_row(row) for row in rows]

    @staticmethod
    def _own_span_row(row: sqlite3.Row) -> dict:
        return {
            "trace_id": row["trace_id"],
            "span_id": row["span_id"],
            "parent_span_id": row["parent_span_id"],
            "name": row["name"],
            "stage": row["stage"],
            "kind": row["kind"],
            "status": row["status"],
            "started_at": row["started_at"],
            "ended_at": row["ended_at"],
            "duration_ms": float(row["duration_ms"]),
            "attributes": json.loads(row["attributes_json"]),
        }

    def record_own_metric(
        self, name: str, value: float, labels: dict | None = None
    ) -> dict:
        with self._conn:
            self._conn.execute(
                """INSERT INTO own_metrics (name, labels_json, value)
                   VALUES (?, ?, ?)""",
                (name, json.dumps(labels or {}), float(value)),
            )
        return {
            "name": name,
            "labels": dict(labels or {}),
            "value": float(value),
        }

    def list_own_metrics(
        self, name: str | None = None, limit: int = 200
    ) -> list[dict]:
        if name:
            rows = self._conn.execute(
                "SELECT * FROM own_metrics WHERE name = ? ORDER BY id DESC LIMIT ?",
                (name, int(limit)),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM own_metrics ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [
            {
                "name": row["name"],
                "labels": json.loads(row["labels_json"]),
                "value": float(row["value"]),
                "recorded_at": row["recorded_at"],
            }
            for row in rows
        ]

    def record_own_log(
        self,
        severity: str,
        message: str,
        trace_id: str = "",
        attributes: dict | None = None,
    ) -> dict:
        with self._conn:
            self._conn.execute(
                """INSERT INTO own_logs
                   (severity, message, trace_id, attributes_json)
                   VALUES (?, ?, ?, ?)""",
                (severity, message, trace_id, json.dumps(attributes or {})),
            )
        return {
            "severity": severity,
            "message": message,
            "trace_id": trace_id,
            "attributes": dict(attributes or {}),
        }

    def list_own_logs(self, limit: int = 200) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM own_logs ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [
            {
                "severity": row["severity"],
                "message": row["message"],
                "trace_id": row["trace_id"],
                "attributes": json.loads(row["attributes_json"]),
                "recorded_at": row["recorded_at"],
            }
            for row in rows
        ]

    def record_heartbeat(
        self, source: str = "worker", timestamp: str | None = None
    ) -> dict:
        with self._conn:
            if timestamp is None:
                self._conn.execute(
                    "INSERT INTO own_heartbeats (source) VALUES (?)",
                    (source,),
                )
            else:
                self._conn.execute(
                    "INSERT INTO own_heartbeats (source, beat_at) "
                    "VALUES (?, ?)",
                    (source, timestamp),
                )
        return {"source": source, "beat_at": self.last_heartbeat(source)}

    def last_heartbeat(self, source: str = "worker") -> str | None:
        row = self._conn.execute(
            """SELECT MAX(beat_at) FROM own_heartbeats WHERE source = ?""",
            (source,),
        ).fetchone()
        return None if row is None or row[0] is None else str(row[0])

    def heartbeat_times(self, source: str = "worker", limit: int = 10000) -> list[str]:
        """All heartbeat times for a source, oldest first — the
        own SLO's availability buckets are computed from these."""
        rows = self._conn.execute(
            """SELECT beat_at FROM own_heartbeats
               WHERE source = ?
               ORDER BY beat_at ASC LIMIT ?""",
            (source, int(limit)),
        ).fetchall()
        return [str(row[0]) for row in rows]

    # ------------------------------------------------------------------
    # Alerts (R13 — the three 14B alerts)
    # ------------------------------------------------------------------

    def save_alert_state(self, state: dict) -> None:
        with self._conn:
            self._conn.execute(
                """INSERT INTO alerts
                   (alert_id, state, fired_at, cleared_at,
                    condition_since, condition_false_since, detail,
                    evidence_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(alert_id) DO UPDATE SET
                       state = excluded.state,
                       fired_at = excluded.fired_at,
                       cleared_at = excluded.cleared_at,
                       condition_since = excluded.condition_since,
                       condition_false_since = excluded.condition_false_since,
                       detail = excluded.detail,
                       evidence_json = excluded.evidence_json,
                       updated_at = datetime('now')""",
                (
                    state["alert_id"],
                    state["state"],
                    state.get("fired_at"),
                    state.get("cleared_at"),
                    state.get("condition_since"),
                    state.get("condition_false_since"),
                    state.get("detail", ""),
                    json.dumps(state.get("evidence", []) or []),
                ),
            )

    def get_alert_state(self, alert_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM alerts WHERE alert_id = ?",
            (alert_id,),
        ).fetchone()
        return None if row is None else self._alert_row(row)

    def list_alert_states(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM alerts ORDER BY alert_id"
        ).fetchall()
        return [self._alert_row(row) for row in rows]

    @staticmethod
    def _alert_row(row: sqlite3.Row) -> dict:
        return {
            "alert_id": row["alert_id"],
            "state": row["state"],
            "fired_at": row["fired_at"],
            "cleared_at": row["cleared_at"],
            "condition_since": row["condition_since"],
            "condition_false_since": row["condition_false_since"],
            "detail": row["detail"],
            "evidence": json.loads(row["evidence_json"]),
            "updated_at": row["updated_at"],
        }

    # ------------------------------------------------------------------
    # Operator corrections (R14)
    # ------------------------------------------------------------------

    def save_correction(self, correction: dict) -> int:
        with self._conn:
            cursor = self._conn.execute(
                """INSERT INTO operator_corrections
                   (incident_id, scenario_id, field, object, field_name,
                    original_value, corrected_value, reason, actor)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    correction["incident_id"],
                    correction.get("scenario_id", ""),
                    correction["field"],
                    correction.get("object", ""),
                    correction.get("field_name", ""),
                    correction.get("original_value", ""),
                    correction.get("corrected_value", ""),
                    correction.get("reason", ""),
                    correction.get("actor", ""),
                ),
            )
            return int(cursor.lastrowid)

    def list_corrections(
        self,
        scenario_id: str | None = None,
        incident_id: str | None = None,
        field: str | None = None,
        limit: int = 1000,
    ) -> list[dict]:
        conditions: list[str] = []
        params: list[str] = []
        if scenario_id is not None:
            conditions.append("scenario_id = ?")
            params.append(scenario_id)
        if incident_id is not None:
            conditions.append("incident_id = ?")
            params.append(incident_id)
        if field is not None:
            conditions.append("field = ?")
            params.append(field)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        rows = self._conn.execute(
            f"SELECT * FROM operator_corrections {where} "
            f"ORDER BY id ASC LIMIT ?",
            (*params, int(limit)),
        ).fetchall()
        return [self._correction_row(row) for row in rows]

    @staticmethod
    def _correction_row(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "incident_id": row["incident_id"],
            "scenario_id": row["scenario_id"],
            "field": row["field"],
            "object": row["object"],
            "field_name": row["field_name"],
            "original_value": row["original_value"],
            "corrected_value": row["corrected_value"],
            "reason": row["reason"],
            "actor": row["actor"],
            "created_at": row["created_at"],
        }

    # --------------------------------------------------- R15 agent runs

    def save_agent_run(self, run: dict) -> None:
        """Upsert one agent run with its full trajectory (steps are
        replaced wholesale, so a re-save stays idempotent)."""
        with self._conn:
            self._conn.execute(
                """INSERT INTO agent_runs
                   (run_id, incident_id, scenario_id, adapter,
                    adapter_fallback, autonomy_level, status, detail,
                    created_at, finished_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(run_id) DO UPDATE SET
                     status = excluded.status,
                     detail = excluded.detail,
                     adapter_fallback = excluded.adapter_fallback,
                     finished_at = excluded.finished_at""",
                (
                    run["run_id"],
                    run["incident_id"],
                    run.get("scenario_id", ""),
                    run.get("adapter", "rules"),
                    1 if run.get("adapter_fallback") else 0,
                    run.get("autonomy_level", "L1"),
                    run.get("status", "done"),
                    run.get("detail", ""),
                    run.get("created_at", ""),
                    run.get("finished_at", ""),
                ),
            )
            self._conn.execute(
                "DELETE FROM agent_steps WHERE run_id = ?", (run["run_id"],)
            )
            self._conn.executemany(
                """INSERT INTO agent_steps
                   (run_id, step, tool, arguments_json, result_summary,
                    reasoning_summary, guardrails_json, duration_ms,
                    tokens, status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        run["run_id"],
                        step["step"],
                        step.get("tool", ""),
                        json.dumps(step.get("arguments") or {}),
                        step.get("result_summary", ""),
                        step.get("reasoning_summary", ""),
                        json.dumps(step.get("guardrail_decisions") or []),
                        float(step.get("duration_ms", 0)),
                        int(step.get("tokens", 0)),
                        step.get("status", "ok"),
                    )
                    for step in run.get("steps", [])
                ],
            )

    def get_agent_run(self, run_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM agent_runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if row is None:
            return None
        run = self._agent_run_row(row)
        run["steps"] = [
            self._agent_step_row(step)
            for step in self._conn.execute(
                "SELECT * FROM agent_steps WHERE run_id = ? ORDER BY step ASC",
                (run_id,),
            ).fetchall()
        ]
        return run

    def list_agent_runs(
        self, incident_id: str | None = None, limit: int = 100
    ) -> list[dict]:
        if incident_id:
            rows = self._conn.execute(
                "SELECT * FROM agent_runs WHERE incident_id = ? "
                "ORDER BY created_at DESC LIMIT ?",
                (incident_id, int(limit)),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM agent_runs ORDER BY created_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [self._agent_run_row(row) for row in rows]

    @staticmethod
    def _agent_run_row(row: sqlite3.Row) -> dict:
        return {
            "run_id": row["run_id"],
            "incident_id": row["incident_id"],
            "scenario_id": row["scenario_id"],
            "adapter": row["adapter"],
            "adapter_fallback": bool(row["adapter_fallback"]),
            "autonomy_level": row["autonomy_level"],
            "status": row["status"],
            "detail": row["detail"],
            "created_at": row["created_at"],
            "finished_at": row["finished_at"],
        }

    @staticmethod
    def _agent_step_row(row: sqlite3.Row) -> dict:
        return {
            "step": row["step"],
            "tool": row["tool"],
            "arguments": json.loads(row["arguments_json"] or "{}"),
            "result_summary": row["result_summary"],
            "reasoning_summary": row["reasoning_summary"],
            "guardrail_decisions": json.loads(row["guardrails_json"] or "[]"),
            "duration_ms": row["duration_ms"],
            "tokens": row["tokens"],
            "status": row["status"],
        }
