"""Adapter: load advanced fixtures (Part II, scenarios I–Q + variants).

An advanced fixture is one JSON file per scenario::

    {"scenario": "I", "title": "Two changes at once",
     "window": {"start": ..., "end": ..., "step_seconds": 60, "points": 4320},
     "context": {...}, "notes": [...],
     "counters": [{"name": "istio_requests_total",
                   "labels": {"reporter": "destination", ...},
                   "type": "counter",          # or "gauge"
                   "values": [3268, 6500, ..., null, ...]}],
     "otlp": {"traces": {"resourceSpans": [...]},
              "logs": {"resourceLogs": [...]}},
     "change_events": [{"source": "git", "at": ..., "sha": ..., ...}]}

Conventions (Appendix A.2 / FIXTURE_FORMAT.md, verified against the
files themselves):

- counters are CUMULATIVE at 1-minute resolution; ``type: "gauge"``
  marks a gauge (read as-is, never differenced); ``null`` marks a
  scrape gap — it is NOT a zero and must never be filled as one.
- otlp traces/logs are OTLP JSON: resourceSpans → scopeSpans →
  spans, with attributes as [{"key": ..., "value": {"stringValue" |
  "intValue": ...}}]. The loader flattens them into named-field
  dicts and keeps the raw attribute keys verbatim; the Collector
  pipeline (R7) does the normalisation (http.status_code →
  http.response.status_code, Service_Name → service.name), never
  the loader — a loader that silently rewrites data hides the
  very faults R7 must notice.
- change_events come from four sources: git, gitops, k8s_audit,
  feature_flag. Most are unrelated, as in production.

Nothing here is hard-coded to a scenario id: ids, titles, files and
counts all come from advanced/index.json and the files themselves.
"""

from __future__ import annotations

import json
from pathlib import Path

from .fixture_loader import FixtureError


def _otlp_value(value: dict):
    """One OTLP attribute value → a plain Python value."""
    if not isinstance(value, dict):
        return value
    if "stringValue" in value:
        return value["stringValue"]
    if "intValue" in value:
        try:
            return int(value["intValue"])
        except (TypeError, ValueError):
            return value["intValue"]
    if "doubleValue" in value:
        return value["doubleValue"]
    if "boolValue" in value:
        return value["boolValue"]
    return value


def flatten_attributes(attributes: list | None) -> dict:
    """OTLP attribute list → {key: value} dict, keys verbatim."""
    out: dict = {}
    for item in attributes or []:
        key = item.get("key")
        if key is not None:
            out[key] = _otlp_value(item.get("value", {}))
    return out


class AdvancedFixtureLoader:
    """Reads fixtures/advanced/ (scenarios I–Q) and its variants."""

    def __init__(self, advanced_dir: str | Path):
        self.dir = Path(advanced_dir)
        if not self.dir.is_dir():
            raise FixtureError(f"advanced fixtures directory not found: {self.dir}")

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

    def list_variants(self) -> list[str]:
        variants_dir = self.dir / "variants"
        if not variants_dir.is_dir():
            return []
        return sorted(p.name for p in variants_dir.glob("*.json"))

    def load_variant(self, name: str) -> dict:
        path = self.dir / "variants" / name
        if not path.exists():
            raise FixtureError(f"variant file missing: {path}")
        with path.open(encoding="utf-8") as fh:
            return json.load(fh)

    def load_advanced(self, scenario_id: str) -> dict:
        """Full advanced fixture for one scenario id (e.g. 'I')."""
        scenarios = {s["id"]: s for s in self.list_scenarios()}
        meta = scenarios.get(scenario_id)
        if meta is None:
            known = ", ".join(sorted(scenarios))
            raise FixtureError(
                f"unknown advanced scenario {scenario_id!r}; "
                f"known scenarios: {known}"
            )
        path = self.dir / meta["file"]
        if not path.exists():
            raise FixtureError(f"advanced fixture file missing: {path}")
        with path.open(encoding="utf-8") as fh:
            data = json.load(fh)
        return self._normalise(scenario_id, meta, data)

    @staticmethod
    def _normalise(scenario_id: str, meta: dict, data: dict) -> dict:
        window = data.get("window", {})
        counters = []
        for series in data.get("counters", []):
            counters.append(
                {
                    "name": str(series.get("name", "")),
                    "labels": dict(series.get("labels", {}) or {}),
                    "type": str(series.get("type", "counter")),
                    "values": list(series.get("values", [])),
                }
            )
        spans = []
        for resource_span in (data.get("otlp", {}) or {}).get("traces", {}).get(
            "resourceSpans", []
        ):
            service = flatten_attributes(
                (resource_span.get("resource") or {}).get("attributes")
            ).get("service.name", "")
            for scope_span in resource_span.get("scopeSpans", []):
                for span in scope_span.get("spans", []):
                    attrs = flatten_attributes(span.get("attributes"))
                    spans.append(
                        {
                            "trace_id": str(span.get("traceId", "")),
                            "span_id": str(span.get("spanId", "")),
                            "parent_span_id": str(span.get("parentSpanId", "")),
                            "name": str(span.get("name", "")),
                            "kind": int(span.get("kind", 0)),
                            "service": str(service),
                            "status_code": int(
                                (span.get("status") or {}).get("code", 0)
                            ),
                            "start_ns": str(span.get("startTimeUnixNano", "")),
                            "end_ns": str(span.get("endTimeUnixNano", "")),
                            "attributes": attrs,
                        }
                    )
        logs = []
        for resource_log in (data.get("otlp", {}) or {}).get("logs", {}).get(
            "resourceLogs", []
        ):
            service = flatten_attributes(
                (resource_log.get("resource") or {}).get("attributes")
            ).get("service.name", "")
            for scope_log in resource_log.get("scopeLogs", []):
                for record in scope_log.get("logRecords", []):
                    body = record.get("body", {})
                    logs.append(
                        {
                            "time_ns": str(record.get("timeUnixNano", "")),
                            "severity": str(record.get("severityText", "")),
                            "body": (
                                body.get("stringValue", "")
                                if isinstance(body, dict)
                                else str(body)
                            ),
                            "trace_id": str(record.get("traceId", "")),
                            "service": str(service),
                            "attributes": flatten_attributes(
                                record.get("attributes")
                            ),
                        }
                    )
        return {
            "scenario_id": scenario_id,
            "title": meta.get("title", data.get("title", "")),
            "file": meta.get("file", ""),
            "window": {
                "start": window.get("start", ""),
                "end": window.get("end", ""),
                "step_seconds": int(window.get("step_seconds", 60)),
                "points": int(window.get("points", 0)),
            },
            "context": data.get("context", {}) or {},
            "notes": list(data.get("notes", [])),
            "counters": counters,
            "spans": spans,
            "logs": logs,
            "change_events": list(data.get("change_events", [])),
        }
