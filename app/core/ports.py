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


class ChangeEvent(Protocol):
    """Change events from all four sources (R10): Git, GitOps,
    Kubernetes audit, feature flags. The core ranks them by
    mechanism, never by recency."""

    def list_changes(self, scenario_id: str) -> dict:
        """All change events for the scenario + the list of
        sources searched (even the ones that came back empty)."""
        ...

    def get_revision(self, revision: str) -> dict | None:
        """One revision by sha/id, or None — never substitute a
        valid identifier for an unknown one."""
        ...


class Remediation(Protocol):
    """Remediation through Git as a Saga (R11) and the simulated
    cluster (Section 19). A revert is a PR object with a diff —
    never a direct cluster write."""

    def open_revert_pr(self, incident_id: str, target: str, field: str, to_value: str, idempotency_key: str) -> dict:
        ...

    def apply_simulated_action(self, incident_id: str, action: str, target: str, idempotency_key: str) -> dict:
        ...


class Reasoning(Protocol):
    """The Reasoning port (Section 19). Three adapters ship:
    an LLM adapter, a deterministic rules adapter and a fault
    adapter that replays fixtures/agentic/llm-faults.json.
    The adapter proposes the agent's next tool call; the
    guardrails (app.core.guardrails) validate it before it
    becomes a tool call."""

    adapter_name: str

    def propose(self, step_context: dict) -> dict:
        """The next tool call for this step: {"tool",
        "arguments", "reasoning_summary", "tokens", "raw"}.
        "raw" is model text (LLM/fault adapters); the rules
        adapter returns no raw text. {"tool": "done"} ends the
        run; {"error": "model_unavailable"} means the model is
        down and the loop falls back to rules."""
        ...


class Notification(Protocol):
    """Notify a human (approval requests, escalations, pages).
    Notifications carry the kind only — never incident content
    in a title (the same privacy rule as the platform's own
    alerts)."""

    def notify(self, kind: str, incident_id: str, detail: str) -> dict:
        ...


class AuditStore(Protocol):
    """The audit trail (R5–R6, Section 9): every decision,
    execution, replay and refusal, append-only."""

    def record_event(self, entity_id: str, event_type: str, actor: str = "", note: str = "", data: dict | None = None) -> int:
        ...

    def list_history(self, entity_id: str) -> list[dict]:
        ...


class Clock(Protocol):
    """Time, as a port, so the core's budgets and timeouts are
    testable without sleeping."""

    def now_iso(self) -> str:
        ...

    def monotonic(self) -> float:
        ...


class IncidentCommand(Protocol):
    """The driving port (Section 19): the API and UI drive the
    incident lifecycle through this port only — the state
    machine changes only through tool results and human
    decisions, never by a direct write from the agent."""

    def run_chain(self, scenario_id: str, actor: str = "") -> dict:
        ...

    def run_agent(self, incident_id: str, actor: str = "") -> dict:
        ...

    def approve(self, incident_id: str, body: dict) -> dict:
        ...

    def close(self, incident_id: str, body: dict) -> dict:
        ...
