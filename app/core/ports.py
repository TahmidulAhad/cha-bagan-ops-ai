"""Ports (interfaces) the domain core depends on.

Adapters implement these; the core never imports an adapter. This is the
hexagonal boundary: swap the fixture folder, the store, or the config
source without touching a line of core code.
"""

from __future__ import annotations

from typing import Any, Protocol


class FixtureSource(Protocol):
    """Reads scenario fixtures. The loader must accept a drop-in
    replacement folder (organizer fixtures) with no code change."""

    def list_scenarios(self) -> list[dict[str, Any]]:
        """Scenario metadata from index.json: id, title, file, counts."""
        ...

    def load_scenario(self, scenario_id: str) -> dict[str, Any]:
        """Full fixture: window, request observations (named-field dicts
        with derived ids), metric series, log lines, trace spans and
        config revisions."""
        ...


class RequestStore(Protocol):
    """Persists request observations and computed SLI results."""

    def load_observations(
        self, scenario_id: str, title: str, file: str, observations: list[dict[str, Any]]
    ) -> int:
        """Store one scenario's observations. Idempotent: loading the same
        scenario twice must leave exactly one copy of each row."""
        ...

    def get_observations(self, scenario_id: str) -> list[dict[str, Any]]:
        ...

    def list_loaded_scenarios(self) -> list[dict[str, Any]]:
        ...

    def save_sli_result(self, scenario_id: str, result_json: str) -> None:
        ...

    def get_sli_result(self, scenario_id: str) -> str | None:
        ...


class IncidentStore(Protocol):
    """Persists incidents, their decision history and the idempotent
    action executions (R5–R6). Timestamps are stored in UTC."""

    def create_incident(self, incident: dict[str, Any]) -> dict[str, Any]:
        ...

    def get_incident(self, incident_id: str) -> dict[str, Any] | None:
        ...

    def list_incidents(
        self,
        status: str | None = None,
        severity: str | None = None,
        scenario_id: str | None = None,
    ) -> list[dict[str, Any]]:
        ...

    def update_incident(self, incident_id: str, **fields: Any) -> dict[str, Any] | None:
        ...

    def record_event(
        self,
        entity_id: str,
        event_type: str,
        actor: str = "",
        note: str = "",
        data: dict[str, Any] | None = None,
    ) -> int:
        ...

    def list_history(self, entity_id: str) -> list[dict[str, Any]]:
        ...

    def record_execution(
        self,
        incident_id: str,
        idempotency_key: str,
        action_id: str,
        action: str,
        target: str,
        actor: str,
        outcome: dict[str, Any],
    ) -> dict[str, Any]:
        """Insert, or return the recorded original when the key
        already exists (a replay — no double effect)."""
        ...

    def get_execution(
        self, incident_id: str, idempotency_key: str
    ) -> dict[str, Any] | None:
        ...

    def list_executions(self, incident_id: str) -> list[dict[str, Any]]:
        ...

    def increment_replay(self, incident_id: str, idempotency_key: str) -> None:
        ...


class TelemetryStore(Protocol):
    """One backend per signal (R7): the trace, log and metrics
    backends the Collector feeds, plus the outbox that holds
    telemetry while the Collector is down."""

    def store_spans(self, scenario_id: str, spans: list[dict]) -> int:
        ...

    def get_spans(self, scenario_id: str) -> list[dict]:
        ...

    def store_logs(self, scenario_id: str, logs: list[dict]) -> int:
        ...

    def get_logs(self, scenario_id: str) -> list[dict]:
        ...

    def store_counters(self, scenario_id: str, counters: list[dict]) -> int:
        ...

    def get_counters(self, scenario_id: str) -> list[dict]:
        ...

    def telemetry_counts(self, scenario_id: str) -> dict:
        ...

    def outbox_enqueue(
        self, dedupe_key: str, scenario_id: str, kind: str, payload: dict
    ) -> bool:
        ...

    def outbox_list(self) -> list[dict]:
        ...

    def outbox_drain(self) -> list[dict]:
        ...

    def set_telemetry_state(self, key: str, value: str) -> None:
        ...

    def get_telemetry_state(self, key: str) -> str | None:
        ...


class Collector(Protocol):
    """The OpenTelemetry Collector pipeline (R7). The core never
    sees whether the pipeline is real or a stand-in; the adapter
    reports its mode honestly through health()."""

    def health(self) -> dict:
        ...

    def is_degraded(self) -> tuple[bool, str]:
        ...

    def ingest(self, data: dict, split: bool = False) -> dict:
        ...

    def simulate_outage(self, seconds: int) -> dict:
        ...

    def recover(self) -> dict:
        ...


class MetricsQuery(Protocol):
    """Query the metrics backend (R9, PromQL-shaped)."""

    def query_metrics(self, query: str, scenario_id: str) -> dict:
        ...


class LogQuery(Protocol):
    """Query the log backend (R9, LogQL-shaped)."""

    def query_logs(self, query: str, scenario_id: str) -> dict:
        ...


class TraceQuery(Protocol):
    """Query the trace backend (R9, TraceQL-shaped)."""

    def query_traces(self, query: str, scenario_id: str) -> dict:
        ...
