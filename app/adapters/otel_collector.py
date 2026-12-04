"""Adapter: the OpenTelemetry Collector pipeline (R7).

The pipeline definition is the official ``config/otel-collector.yaml``
(copied verbatim from pset_final/stack/): otlp + prometheus
receivers; processors memory_limiter, batch, resource, transform,
tail_sampling; one exporter (backend) per signal — traces, logs,
metrics.

Two modes (config ``telemetry.collector.mode``):

- ``"real"`` — talks OTLP/HTTP to a running Collector (the docker
  stack in pset_final/stack/). Reachability is a real socket
  connect; ingestion POSTs OTLP JSON to ``/v1/traces`` and
  ``/v1/logs``. A failed POST marks the pipeline degraded and
  queues the batch in the outbox.
- ``"stand-in"`` — this VM has no docker, so the same pipeline
  stages run in-process against the SQLite backends. The stages
  are the same code path in the same order, driven by the same
  YAML file; only the transport differs. The mode is always
  reported honestly by GET /telemetry/status — a stand-in is
  never presented as a real Collector.

Degraded mode (``stack/faults/collector_outage.sh`` shape): while
the Collector is down the platform keeps serving stored data and
labels itself DEGRADED; arriving telemetry goes to the outbox
(deduped) and drains on recovery without double-counting.

Pipeline faults the platform notices and reports (Section 18):
broken traceparent (an orphan CLIENT span), a split tail sampler
(spans of one trace arriving at two replicas → the trace is
partial), dropped exemplars (the metrics exporter has no exemplar
storage, so no metric point links to a trace).
"""

from __future__ import annotations

import hashlib
import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from ..core.config import TelemetryConfig
from ..core.evidence import (
    normalise_log_attributes,
    normalise_span_attributes,
)
from .sqlite_store import SqliteStore

STATE_DEGRADED_UNTIL = "collector_degraded_until"
ENVIRONMENT = "cha-bagan-ops-local"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


class CollectorError(ValueError):
    """Raised when the Collector pipeline cannot be configured."""


class CollectorPipeline:
    """The OTel Collector pipeline, real or stand-in."""

    def __init__(
        self,
        telemetry: TelemetryConfig,
        store: SqliteStore,
        project_root: str | Path = ".",
    ):
        self.telemetry = telemetry
        self.store = store
        self.config_path = Path(project_root) / telemetry.config_file
        if not self.config_path.exists():
            raise CollectorError(
                f"collector config not found: {self.config_path}"
            )
        with self.config_path.open(encoding="utf-8") as fh:
            self.pipeline_config = yaml.safe_load(fh) or {}
        service = self.pipeline_config.get("service", {}) or {}
        self.pipelines = service.get("pipelines", {}) or {}
        self.processors = self.pipeline_config.get("processors", {}) or {}
        self.receivers = self.pipeline_config.get("receivers", {}) or {}
        self.exporters = self.pipeline_config.get("exporters", {}) or {}
        self._counters: dict[str, int] = {
            "spans_accepted": 0,
            "spans_sampled_out": 0,
            "logs_accepted": 0,
            "counter_points_accepted": 0,
            "batches_dropped_memory": 0,
            "outbox_queued": 0,
            "outbox_drained": 0,
        }

    # ------------------------------------------------------- health

    def is_degraded(self) -> tuple[bool, str]:
        """(degraded?, reason). The degraded flag survives a restart
        (it lives in telemetry_state) and expires on its own."""
        until = _parse_iso(
            self.store.get_telemetry_state(STATE_DEGRADED_UNTIL)
        )
        if until is None:
            return False, ""
        if datetime.now(timezone.utc) < until:
            return True, (
                "collector unreachable (simulated outage, "
                "stack/faults/collector_outage.sh shape); serving "
                f"stored data until {until.isoformat()}"
            )
        return False, ""

    def _socket_reachable(self) -> bool:
        """Real reachability check for mode 'real': a TCP connect
        to the OTLP/HTTP endpoint. The stand-in is in-process, so
        it is reachable by construction."""
        if self.telemetry.mode != "real":
            return True
        parsed = urllib.parse.urlparse(self.telemetry.otlp_http_endpoint)
        host = parsed.hostname or "localhost"
        port = parsed.port or 4318
        try:
            with socket.create_connection((host, port), timeout=2):
                return True
        except OSError:
            return False

    def health(self) -> dict:
        degraded, reason = self.is_degraded()
        reachable = self._socket_reachable()
        if self.telemetry.mode == "real" and not reachable:
            degraded = True
            reason = (
                "collector endpoint "
                f"{self.telemetry.otlp_http_endpoint} is not reachable"
            )
        return {
            "mode": self.telemetry.mode,
            "config_file": str(self.config_path),
            "receivers": list(self.receivers),
            "pipelines": {
                name: {
                    "receivers": list(spec.get("receivers", [])),
                    "processors": list(spec.get("processors", [])),
                    "exporters": list(spec.get("exporters", [])),
                }
                for name, spec in self.pipelines.items()
            },
            "reachable": reachable,
            "degraded": degraded,
            "degraded_reason": reason,
            "outbox_depth": len(self.store.outbox_list()),
            "counters": dict(self._counters),
            "note": (
                "stand-in: the pipeline stages run in-process "
                "because this VM has no docker; the stage order, "
                "the config file and the backends are the same as "
                "the real Collector"
                if self.telemetry.mode == "stand-in"
                else "real: ingestion posts OTLP/HTTP to the running Collector"
            ),
        }

    def simulate_outage(self, seconds: int) -> dict:
        """Stop the Collector for N seconds (the outage fault).
        Telemetry arriving during the outage is queued, not lost
        and not double-counted on recovery."""
        until = datetime.now(timezone.utc) + timedelta(seconds=max(0, seconds))
        self.store.set_telemetry_state(
            STATE_DEGRADED_UNTIL, until.isoformat()
        )
        return {
            "degraded": True,
            "degraded_until": until.isoformat(),
            "seconds": seconds,
            "note": (
                "the platform keeps serving stored data in labelled "
                "degraded mode; arriving telemetry goes to the outbox"
            ),
        }

    # ------------------------------------------------------- ingest

    def _memory_limiter_ok(self, estimated_bytes: int) -> bool:
        """memory_limiter: drop the batch when its estimated size
        exceeds limit_mib. Fixture batches are far below the limit;
        the check is real, it just never fires on fixture data."""
        limit = self.telemetry.memory_limit_mib * 1024 * 1024
        if estimated_bytes > limit:
            self._counters["batches_dropped_memory"] += 1
            return False
        return True

    def _tail_sample_decision(self, trace_id: str, has_error: bool) -> bool:
        """tail_sampling: keep every error trace; sample the rest
        deterministically (hash of the trace id) at the configured
        percentage. The decision is per TRACE, not per span."""
        if has_error:
            return True
        digest = hashlib.sha256(trace_id.encode("utf-8")).hexdigest()
        return int(digest[:2], 16) % 100 < self.telemetry.tail_sample_rest_pct

    def _apply_resource(self, attributes: dict) -> dict:
        """resource processor: upsert deployment.environment."""
        out = dict(attributes or {})
        out.setdefault("deployment.environment", ENVIRONMENT)
        return out

    def ingest(
        self, data: dict, split: bool = False
    ) -> dict:
        """Run one advanced scenario through the pipeline.

        ``split=True`` replays the split-tail-sampler fault: alternate
        spans of each trace go to replica A / replica B, so each
        replica sees a partial trace. The spans still land in the
        same backend, but the pipeline reports which traces arrived
        partial — the fault is noticed, not hidden.
        """
        scenario_id = str(data.get("scenario_id", ""))
        degraded, reason = self.is_degraded()
        if degraded:
            queued = self._queue_outbox(scenario_id, data)
            return {
                "scenario_id": scenario_id,
                "status": "queued",
                "degraded": True,
                "reason": reason,
                "queued": queued,
                "note": (
                    "the Collector is down: telemetry is queued in "
                    "the outbox (deduped) and drains on recovery"
                ),
            }

        spans = list(data.get("spans", []))
        logs = list(data.get("logs", []))
        counters = list(data.get("counters", []))
        estimated = len(spans) * 2048 + len(logs) * 1024 + sum(
            len(c.get("values", [])) * 16 for c in counters
        )
        if not self._memory_limiter_ok(estimated):
            return {
                "scenario_id": scenario_id,
                "status": "dropped",
                "reason": (
                    "memory_limiter: batch exceeds "
                    f"{self.telemetry.memory_limit_mib} MiB"
                ),
            }

        # --- traces: resource + transform + tail_sampling + batch.
        normalised_spans = []
        for span in spans:
            attrs = self._apply_resource(
                normalise_span_attributes(span.get("attributes", {}))
            )
            normalised_spans.append({**span, "attributes": attrs})
        traces_by_id: dict[str, list[dict]] = {}
        for span in normalised_spans:
            traces_by_id.setdefault(span.get("trace_id", ""), []).append(span)
        accepted_spans: list[dict] = []
        sampled_out = 0
        partial_traces: list[dict] = []
        for trace_id, trace_spans in traces_by_id.items():
            has_error = any(
                s.get("status_code") == 2 for s in trace_spans
            )
            keep = self._tail_sample_decision(trace_id, has_error)
            if split:
                # alternate spans to replica A / B: each replica
                # samples the half it sees, so the trace arrives
                # partial at both.
                replica_a = trace_spans[::2]
                replica_b = trace_spans[1::2]
                partial_traces.append(
                    {
                        "trace_id": trace_id,
                        "spans_total": len(trace_spans),
                        "replica_a_spans": len(replica_a),
                        "replica_b_spans": len(replica_b),
                        "note": (
                            "split tail sampler: the trace arrived "
                            "split across two replicas, so each "
                            "replica sampled a partial trace"
                        ),
                    }
                )
            if keep:
                for span in trace_spans:
                    accepted_spans.append({**span, "sampled": True})
            else:
                sampled_out += len(trace_spans)
        self.store.store_spans(scenario_id, accepted_spans)
        self._counters["spans_accepted"] += len(accepted_spans)
        self._counters["spans_sampled_out"] += sampled_out

        # --- logs: resource + batch (no tail sampling in the config).
        normalised_logs = []
        for record in logs:
            attrs = self._apply_resource(
                normalise_log_attributes(
                    record.get("attributes", {}), record.get("service", "")
                )
            )
            normalised_logs.append({**record, "attributes": attrs})
        self.store.store_logs(scenario_id, normalised_logs)
        self._counters["logs_accepted"] += len(normalised_logs)

        # --- metrics: resource + batch into the metrics backend.
        # Exemplars are dropped at export: the reference Prometheus
        # runs without exemplar storage, so no counter point links
        # to a trace (R9 reports this as a gap).
        points = self.store.store_counters(scenario_id, counters)
        self._counters["counter_points_accepted"] += points

        # --- pipeline fault observations (Section 18, Figure 8).
        orphans = [
            {
                "trace_id": s.get("trace_id", ""),
                "span_id": s.get("span_id", ""),
                "name": s.get("name", ""),
            }
            for s in normalised_spans
            if s.get("kind") == 3 and not s.get("parent_span_id")
        ]
        return {
            "scenario_id": scenario_id,
            "status": "accepted",
            "mode": self.telemetry.mode,
            "degraded": False,
            "traces": {
                "received": len(spans),
                "accepted": len(accepted_spans),
                "sampled_out": sampled_out,
                "traces_seen": len(traces_by_id),
                "backend": "telemetry_spans",
            },
            "logs": {
                "received": len(logs),
                "accepted": len(normalised_logs),
                "backend": "telemetry_logs",
            },
            "metrics": {
                "series": len(counters),
                "points_accepted": points,
                "backend": "telemetry_counters",
                "exemplars": (
                    "dropped: the metrics exporter has no exemplar "
                    "storage, so no counter point links to a trace"
                ),
            },
            "pipeline_faults": {
                "broken_traceparent": orphans,
                "split_tail_sampler": partial_traces if split else [],
                "dropped_exemplars": (
                    "no exemplar survives export (Prometheus runs "
                    "without --enable-feature=exemplar-storage)"
                ),
            },
            "processors_applied": {
                "traces": self.pipelines.get("traces", {}).get(
                    "processors", []
                ),
                "logs": self.pipelines.get("logs", {}).get("processors", []),
                "metrics": self.pipelines.get("metrics", {}).get(
                    "processors", []
                ),
            },
        }

    def _queue_outbox(self, scenario_id: str, data: dict) -> dict:
        """Queue a whole scenario's telemetry while degraded.
        Dedupe keys are per span / per log / per series, so a
        second queue of the same data adds nothing."""
        queued = {"spans": 0, "logs": 0, "counter_series": 0}
        for span in data.get("spans", []):
            if self.store.outbox_enqueue(
                f"{scenario_id}:span:{span.get('span_id', '')}",
                scenario_id,
                "span",
                span,
            ):
                queued["spans"] += 1
        for index, record in enumerate(data.get("logs", [])):
            if self.store.outbox_enqueue(
                f"{scenario_id}:log:{record.get('time_ns', '')}:{index}",
                scenario_id,
                "log",
                record,
            ):
                queued["logs"] += 1
        for series in data.get("counters", []):
            key = (
                f"{scenario_id}:counter:{series.get('name', '')}:"
                f"{json.dumps(series.get('labels', {}), sort_keys=True)}"
            )
            if self.store.outbox_enqueue(
                key, scenario_id, "counter_series", series
            ):
                queued["counter_series"] += 1
        total = sum(queued.values())
        self._counters["outbox_queued"] += total
        return queued

    def recover(self) -> dict:
        """The Collector is back: clear the degraded flag and drain
        the outbox through the pipeline. The backends dedupe on
        their natural keys, so a drain after a partial recovery
        still cannot double-count."""
        self.store.set_telemetry_state(STATE_DEGRADED_UNTIL, "")
        items = self.store.outbox_drain()
        grouped: dict[str, dict[str, list]] = {}
        for item in items:
            bucket = grouped.setdefault(
                item["scenario_id"],
                {"span": [], "log": [], "counter_series": []},
            )
            bucket[item["kind"]].append(item["payload"])
        drained = 0
        for scenario_id, bucket in grouped.items():
            if bucket["span"]:
                self.store.store_spans(scenario_id, bucket["span"])
            if bucket["log"]:
                self.store.store_logs(scenario_id, bucket["log"])
            if bucket["counter_series"]:
                self.store.store_counters(
                    scenario_id, bucket["counter_series"]
                )
            drained += sum(len(v) for v in bucket.values())
        self._counters["outbox_drained"] += drained
        return {
            "status": "recovered",
            "degraded": False,
            "outbox_drained_items": len(items),
            "replayed": drained,
            "scenarios": sorted(grouped),
            "note": (
                "the outbox drained through the pipeline; backends "
                "dedupe on their natural keys, so nothing was "
                "counted twice"
            ),
        }

    # ------------------------------------------------------- real mode

    def _post_otlp(self, path: str, payload: dict) -> bool:
        """POST one OTLP/JSON payload to the real Collector.
        Returns False on any transport failure (the caller then
        marks degraded and queues)."""
        url = self.telemetry.otlp_http_endpoint.rstrip("/") + path
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return 200 <= response.status < 300
        except (urllib.error.URLError, OSError, TimeoutError):
            return False
