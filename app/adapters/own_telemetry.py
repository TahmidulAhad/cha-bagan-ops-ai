"""Adapter: the platform's own telemetry (R13 Meta).

The platform emits its own OpenTelemetry-shaped traces, metrics
and logs for its own work: a span per pipeline stage, per tool
call and per reasoning step, plus its own metrics and logs and a
worker heartbeat. The records live in the shared SQLite store, so
they survive restarts and are readable while the monitored service
is down — the same property the platform guarantees for its
incidents.

A span per LLM call is part of the shape: until R15 wires the
Gemini adapter, the reasoning spans record adapter="rules" (the
deterministic rules adapter in use) — the adapter in use is
always named honestly, never implied to be an LLM.
"""

from __future__ import annotations

import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class OwnTelemetry:
    """Records the platform's own telemetry into the shared store."""

    def __init__(self, store):
        self.store = store

    # ------------------------------------------------------------ spans

    def record_span(
        self,
        trace_id: str,
        name: str,
        stage: str,
        kind: str = "stage",
        status: str = "ok",
        attributes: dict | None = None,
        started_at: str | None = None,
        ended_at: str | None = None,
        duration_ms: float | None = None,
        parent_span_id: str = "",
    ) -> dict:
        """Record one own span. Durations are measured by the
        caller (StageClock) or default to zero when only an
        instant is recorded."""
        span_id = uuid.uuid4().hex[:16]
        started = started_at or _utcnow_iso()
        ended = ended_at or started
        return self.store.record_own_span(
            trace_id=trace_id,
            span_id=span_id,
            parent_span_id=parent_span_id,
            name=name,
            stage=stage,
            kind=kind,
            status=status,
            attributes=dict(attributes or {}),
            started_at=started,
            ended_at=ended,
            duration_ms=(
                float(duration_ms) if duration_ms is not None else 0.0
            ),
        )

    def tool_call(
        self,
        trace_id: str,
        tool: str,
        arguments: dict | None = None,
        result: str = "",
        status: str = "ok",
    ) -> dict:
        """One typed-tool call as a span (R15's tool allowlist
        vocabulary: query_metrics, query_logs, get_trace,
        list_changes, propose_attribution, propose_plan,
        open_revert_pr)."""
        return self.record_span(
            trace_id,
            name=f"tool:{tool}",
            stage="correlate",
            kind="tool",
            status=status,
            attributes={
                "tool": tool,
                "arguments": dict(arguments or {}),
                "result": result,
            },
        )

    def reasoning(
        self,
        trace_id: str,
        adapter: str,
        input_digest: str,
        status: str = "ok",
        attributes: dict | None = None,
    ) -> dict:
        """One reasoning step as a span. ``adapter`` names the
        Reasoning adapter actually used ("rules" until R15 wires
        the LLM adapter)."""
        merged = {"adapter": adapter, "input_digest": input_digest}
        merged.update(attributes or {})
        return self.record_span(
            trace_id,
            name="reasoning",
            stage="attribute",
            kind="reasoning",
            status=status,
            attributes=merged,
        )

    # ---------------------------------------------------------- metrics

    def metric(self, name: str, value: float, labels: dict | None = None) -> dict:
        """One own-metric sample (a counter or gauge reading)."""
        return self.store.record_own_metric(name, float(value), dict(labels or {}))

    def log(
        self,
        severity: str,
        message: str,
        trace_id: str = "",
        attributes: dict | None = None,
    ) -> dict:
        """One own-log record."""
        return self.store.record_own_log(
            severity, message, trace_id, dict(attributes or {})
        )

    # -------------------------------------------------------- heartbeat

    def heartbeat(self, source: str = "worker") -> dict:
        """The worker's heartbeat — the dead-man's switch watches
        for its absence. Returns the recorded beat."""
        return self.store.record_heartbeat(source)

    def last_heartbeat(self, source: str = "worker"):
        """The most recent heartbeat time for a source, or None."""
        return self.store.last_heartbeat(source)

    def heartbeat_times(self, source: str = "worker") -> list[str]:
        """All heartbeat times for a source, oldest first — the
        own SLO's availability buckets are computed from these."""
        return self.store.heartbeat_times(source)

    # ------------------------------------------------------------- reads

    def spans(self, trace_id: str | None = None, limit: int = 200) -> list[dict]:
        return self.store.list_own_spans(trace_id=trace_id, limit=limit)

    def metrics(self, name: str | None = None, limit: int = 200) -> list[dict]:
        return self.store.list_own_metrics(name=name, limit=limit)

    def logs(self, limit: int = 200) -> list[dict]:
        return self.store.list_own_logs(limit=limit)


class StageClock:
    """One span per pipeline stage for an incident trace. Each
    ``mark`` closes the span for the stage since the previous
    mark (or since creation) and starts the clock for the next
    one — the eight stages of the Part II workflow, timed."""

    def __init__(self, own: OwnTelemetry, trace_id: str):
        self.own = own
        self.trace_id = trace_id
        self._mark_mono = time.monotonic()
        self._mark_iso = _utcnow_iso()

    def mark(self, stage: str, attributes: dict | None = None) -> dict:
        now_mono = time.monotonic()
        now_iso = _utcnow_iso()
        span = self.own.record_span(
            self.trace_id,
            name=f"stage:{stage}",
            stage=stage,
            kind="stage",
            attributes=dict(attributes or {}),
            started_at=self._mark_iso,
            ended_at=now_iso,
            duration_ms=(now_mono - self._mark_mono) * 1000.0,
        )
        self._mark_mono = now_mono
        self._mark_iso = now_iso
        return span

    @contextmanager
    def stage(self, stage: str, attributes: dict | None = None):
        """Time one block as a stage span."""
        started_mono = time.monotonic()
        started_iso = _utcnow_iso()
        try:
            yield
        finally:
            self.own.record_span(
                self.trace_id,
                name=f"stage:{stage}",
                stage=stage,
                kind="stage",
                attributes=dict(attributes or {}),
                started_at=started_iso,
                ended_at=_utcnow_iso(),
                duration_ms=(time.monotonic() - started_mono) * 1000.0,
            )
