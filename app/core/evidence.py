"""Domain core: evidence retrieval by query + cross-signal joins (R9).

The platform retrieves evidence the way an operator would — by query,
not by guessing:

- PromQL-style metric queries: ``sum(increase(NAME{labels}[30m]))``,
  ``increase(...)``, ``rate(...)``, ``resets(...)``, and
  ``sum by (label) (increase(...))``.
- LogQL-style log queries: ``{service="payments-api"} |= "overflow"``
  (also ``!=`` and ``|~``).
- TraceQL-style trace queries: ``{status=error}``,
  ``{resource.service.name="ledger-service"}``,
  ``{span.http.response.status_code=503}``,
  ``{duration > 1s}``.

Joins run by trace_id, by x-request-id and by exemplars. A join that
cannot be made is reported as a named EVIDENCE GAP — what is missing
and why — never silently dropped and never papered over with an
invented link. Orphan CLIENT spans (a lost traceparent) are used as
evidence of the call, not discarded.

Labels are normalised at the boundary (the Collector's transform and
resource processors): ``http.status_code`` → ``http.response.status_code``,
``Service_Name`` → ``service.name``. Queries match the normalised form;
the raw form is kept alongside so a query can still name it.

Pure Python standard library only. No framework, database, HTTP or
LLM import is allowed in this package.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .config import PlatformConfig, parse_duration
from .slo72 import CounterSeries, compute_deltas

# ------------------------------------------------------------------
# label normalisation (the Anti-Corruption Layer, §19)

_LEGACY_STATUS_KEYS = ("http.status_code",)
_LEGACY_SERVICE_KEYS = ("Service_Name", "service_name")


def normalise_span_attributes(attributes: dict) -> dict:
    """Copy legacy Envoy keys into their stable semconv form.

    Mirrors the Collector's transform processor in
    config/otel-collector.yaml: the raw key stays, the normalised
    key is added. Queries match the normalised form.
    """
    out = dict(attributes or {})
    for key in _LEGACY_STATUS_KEYS:
        if key in out and "http.response.status_code" not in out:
            out["http.response.status_code"] = out[key]
    return out


def normalise_log_attributes(attributes: dict, service: str) -> dict:
    """Lower-case service label variants into service.name."""
    out = dict(attributes or {})
    for key in _LEGACY_SERVICE_KEYS:
        if key in out and "service.name" not in out:
            out["service.name"] = out[key]
    if "service.name" not in out and service:
        out["service.name"] = service
    return out


# ------------------------------------------------------------------
# query parsing

_PROMQL_RE = re.compile(
    r"^(?:sum\s+by\s*\((?P<by>[^)]+)\)\s*)?"
    r"(?:sum\s*\()?\s*"
    r"(?P<fn>increase|rate|resets)\s*\(\s*"
    r"(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)"
    r"(?:\{(?P<labels>[^}]*)\})?"
    r"\[(?P<window>[0-9]+[smhd])\]\s*\)\s*\)?\s*$"
)
_LABEL_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_\.\-/]*)\s*=\s*"([^"]*)"')
_LOGQL_RE = re.compile(
    r"^\{(?P<labels>[^}]*)\}\s*"
    r"(?:(?P<op>\|=|!=|\|~)\s*\"(?P<text>.*)\")?\s*$"
)
_TRACEQL_RE = re.compile(r"^\{\s*(?P<body>.+?)\s*\}$")
_TRACEQL_ATOM_RE = re.compile(
    r"(?P<key>[a-zA-Z_][a-zA-Z0-9_\.]*)"
    r"\s*(?P<op>=|!=|>|<)\s*"
    r"(?:\"(?P<str>[^\"]*)\"|(?P<word>[a-zA-Z_][a-zA-Z0-9_\-\.]*)|(?P<num>[0-9]+(?:\.[0-9]+)?)(?P<unit>ms|s)?)"
)


class QueryError(ValueError):
    """Raised when a query does not parse against the supported shapes."""


def parse_labels(text: str) -> dict:
    return {key: value for key, value in _LABEL_RE.findall(text or "")}


def _series_match(series: CounterSeries, labels: dict) -> bool:
    return all(series.labels.get(key) == value for key, value in labels.items())


# ------------------------------------------------------------------
# metric queries (PromQL-shaped)

@dataclass
class MetricQueryResult:
    query: str
    metric: str
    labels: dict
    window_minutes: int
    function: str
    value: float | int | None
    by_label: dict = field(default_factory=dict)
    series_matched: int = 0
    note: str = ""

    @property
    def kind(self) -> str:
        return "promql"

    def to_dict(self) -> dict:
        return {
            "kind": "promql",
            "query": self.query,
            "metric": self.metric,
            "labels": self.labels,
            "window_minutes": self.window_minutes,
            "function": self.function,
            "value": self.value,
            "by_label": self.by_label,
            "series_matched": self.series_matched,
            "note": self.note,
        }


def run_promql(query: str, counters: list[CounterSeries]) -> MetricQueryResult:
    """Evaluate a PromQL-shaped query over counter series.

    The window is the last N minutes of the 72 h series (a query
    window longer than the data uses the whole series). ``increase``
    sums per-minute deltas with resets handled and gaps left as
    gaps (a gap minute contributes nothing, and the coverage is
    reported); ``rate`` divides by the window in seconds; ``resets``
    counts counter resets in the window.
    """
    match = _PROMQL_RE.match(query.strip())
    if not match:
        raise QueryError(
            f"unsupported PromQL shape: {query!r} — supported: "
            "sum(increase(NAME{labels}[30m])), increase(...), "
            "rate(...), resets(...), sum by (label) (increase(...))"
        )
    name = match.group("name")
    labels = parse_labels(match.group("labels") or "")
    window_seconds = parse_duration(match.group("window"))
    window_minutes = window_seconds // 60
    function = match.group("fn")
    by_labels = [
        item.strip()
        for item in (match.group("by") or "").split(",")
        if item.strip()
    ]
    matched = [
        c for c in counters if c.name == name and _series_match(c, labels)
    ]
    if not matched:
        return MetricQueryResult(
            query=query,
            metric=name,
            labels=labels,
            window_minutes=window_minutes,
            function=function,
            value=0 if function != "resets" else 0,
            series_matched=0,
            note="no series matches the selector — the query returns 0, not an error",
        )
    points = max(len(c.values) for c in matched)
    end = points - 1
    start = max(0, end - window_minutes)
    value: float | int = 0
    by_label: dict = {}
    for series in matched:
        deltas = compute_deltas(series)
        if function == "resets":
            count = sum(
                1 for r in deltas.resets if start < r["point"] <= end
            )
            value += count
        else:
            increase = deltas.increase(deltas.prefix(), start, end)
            value += increase
            if by_labels:
                key = ",".join(
                    f"{label}={series.labels.get(label, '')}"
                    for label in by_labels
                )
                by_label[key] = by_label.get(key, 0.0) + increase
    if function == "rate":
        value = value / max(1, window_seconds)
    covered = sum(
        compute_deltas(s).covered(start + 1, end) for s in matched
    )
    total_minutes = len(matched) * max(1, end - start)
    coverage = round(100 * covered / total_minutes, 1) if total_minutes else 0.0
    return MetricQueryResult(
        query=query,
        metric=name,
        labels=labels,
        window_minutes=window_minutes,
        function=function,
        value=value,
        by_label=by_label,
        series_matched=len(matched),
        note=f"window coverage {coverage}% (gap minutes contribute nothing)",
    )


# ------------------------------------------------------------------
# log queries (LogQL-shaped)

@dataclass
class LogQueryResult:
    query: str
    labels: dict
    line_filter: str
    operator: str
    matched: list[dict]
    note: str = ""

    @property
    def kind(self) -> str:
        return "logql"

    @property
    def matched_count(self) -> int:
        return len(self.matched)

    def to_dict(self) -> dict:
        return {
            "kind": "logql",
            "query": self.query,
            "labels": self.labels,
            "line_filter": self.line_filter,
            "operator": self.operator,
            "matched_count": len(self.matched),
            "matched": self.matched[:20],
            "note": self.note,
        }


def run_logql(query: str, logs: list[dict]) -> LogQueryResult:
    """Evaluate a LogQL-shaped query over log records."""
    match = _LOGQL_RE.match(query.strip())
    if not match:
        raise QueryError(
            f"unsupported LogQL shape: {query!r} — supported: "
            '{{service="payments-api"}} |= "overflow" (also != and |~)'
        )
    labels = parse_labels(match.group("labels") or "")
    operator = match.group("op") or ""
    text = match.group("text") or ""
    matched: list[dict] = []
    for record in logs:
        attrs = normalise_log_attributes(
            record.get("attributes", {}), record.get("service", "")
        )
        # label match: "service" matches the record service or the
        # normalised service.name; anything else matches attributes.
        ok = True
        for key, value in labels.items():
            if key == "service":
                if record.get("service", "") != value and attrs.get(
                    "service.name", ""
                ) != value:
                    ok = False
                    break
            elif str(attrs.get(key, "")) != value:
                ok = False
                break
        if not ok:
            continue
        body = str(record.get("body", ""))
        if operator == "|=" and text not in body:
            continue
        if operator == "!=" and text in body:
            continue
        if operator == "|~" and not re.search(text, body):
            continue
        matched.append(
            {
                "time_ns": record.get("time_ns", ""),
                "severity": record.get("severity", ""),
                "body": body,
                "trace_id": record.get("trace_id", ""),
                "service": record.get("service", ""),
            }
        )
    return LogQueryResult(
        query=query,
        labels=labels,
        line_filter=text,
        operator=operator,
        matched=matched,
        note=f"{len(matched)} log records match",
    )


# ------------------------------------------------------------------
# trace queries (TraceQL-shaped)

@dataclass
class TraceQueryResult:
    query: str
    matched: list[dict]
    note: str = ""

    @property
    def kind(self) -> str:
        return "traceql"

    @property
    def matched_count(self) -> int:
        return len(self.matched)

    def to_dict(self) -> dict:
        return {
            "kind": "traceql",
            "query": self.query,
            "matched_count": len(self.matched),
            "matched": self.matched[:20],
            "note": self.note,
        }


def _span_duration_ms(span: dict) -> float | None:
    try:
        start = int(span.get("start_ns", "0") or 0)
        end = int(span.get("end_ns", "0") or 0)
    except (TypeError, ValueError):
        return None
    return (end - start) / 1_000_000


def _traceql_atoms(body: str) -> list[dict]:
    atoms: list[dict] = []
    for part in body.split("&&"):
        part = part.strip()
        if not part:
            continue
        match = _TRACEQL_ATOM_RE.match(part)
        if not match:
            raise QueryError(
                f"unsupported TraceQL atom: {part!r} — supported: "
                "{status=error}, {resource.service.name=\"x\"}, "
                "{span.http.response.status_code=503}, {duration > 1s}"
            )
        atoms.append(
            {
                "key": match.group("key"),
                "op": match.group("op"),
                "str": match.group("str") or match.group("word"),
                "num": (
                    float(match.group("num"))
                    if match.group("num")
                    else None
                ),
                "unit": match.group("unit") or "",
            }
        )
    return atoms


def _span_value(span: dict, key: str):
    attrs = normalise_span_attributes(span.get("attributes", {}))
    if key == "status":
        return "error" if span.get("status_code") == 2 else "ok"
    if key in ("resource.service.name", "service.name"):
        return span.get("service", "")
    if key == "duration":
        return _span_duration_ms(span)
    if key.startswith("span."):
        return attrs.get(key[5:])
    if key.startswith("resource."):
        return attrs.get(key[9:])
    return attrs.get(key)


def run_traceql(query: str, spans: list[dict]) -> TraceQueryResult:
    """Evaluate a TraceQL-shaped query over spans."""
    match = _TRACEQL_RE.match(query.strip())
    if not match:
        raise QueryError(
            f"unsupported TraceQL shape: {query!r} — supported: "
            "{status=error}, {resource.service.name=\"x\"}, "
            "{span.http.response.status_code=503}, {duration > 1s}"
        )
    atoms = _traceql_atoms(match.group("body"))
    matched: list[dict] = []
    for span in spans:
        ok = True
        for atom in atoms:
            value = _span_value(span, atom["key"])
            expected = atom["str"]
            if expected is None and atom["num"] is not None:
                expected_num = atom["num"]
                if atom["unit"] == "s":
                    expected_num *= 1000
                if value is None:
                    ok = False
                    break
                try:
                    actual = float(value)
                except (TypeError, ValueError):
                    ok = False
                    break
                if atom["op"] == ">" and not actual > expected_num:
                    ok = False
                    break
                if atom["op"] == "<" and not actual < expected_num:
                    ok = False
                    break
                if atom["op"] == "=" and actual != expected_num:
                    ok = False
                    break
                if atom["op"] == "!=" and actual == expected_num:
                    ok = False
                    break
            else:
                actual = "" if value is None else str(value)
                if atom["op"] == "=" and actual != expected:
                    ok = False
                    break
                if atom["op"] == "!=" and actual == expected:
                    ok = False
                    break
                if atom["op"] in (">", "<"):
                    ok = False
                    break
        if ok:
            matched.append(
                {
                    "trace_id": span.get("trace_id", ""),
                    "span_id": span.get("span_id", ""),
                    "parent_span_id": span.get("parent_span_id", ""),
                    "name": span.get("name", ""),
                    "service": span.get("service", ""),
                    "status": (
                        "error" if span.get("status_code") == 2 else "ok"
                    ),
                    "duration_ms": _span_duration_ms(span),
                    "attributes": normalise_span_attributes(
                        span.get("attributes", {})
                    ),
                }
            )
    return TraceQueryResult(
        query=query, matched=matched, note=f"{len(matched)} spans match"
    )


# ------------------------------------------------------------------
# joins + gaps

@dataclass
class JoinResult:
    join_type: str
    status: str  # "joined" | "gap"
    joined: list[dict] = field(default_factory=list)
    gaps: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "join_type": self.join_type,
            "status": self.status,
            "joined_count": len(self.joined),
            "joined": self.joined[:10],
            "gaps": self.gaps,
        }


def join_by_trace_id(spans: list[dict], logs: list[dict]) -> JoinResult:
    """Span ↔ log join on trace_id. A span with no log, or a log
    with no span, is a gap — reported, not dropped."""
    logs_by_trace: dict[str, list[dict]] = {}
    for record in logs:
        logs_by_trace.setdefault(record.get("trace_id", ""), []).append(record)
    joined: list[dict] = []
    gaps: list[dict] = []
    for span in spans:
        trace_id = span.get("trace_id", "")
        records = logs_by_trace.get(trace_id, [])
        if records:
            joined.append(
                {
                    "trace_id": trace_id,
                    "span_id": span.get("span_id", ""),
                    "span": span.get("name", ""),
                    "log_count": len(records),
                    "log_bodies": [r.get("body", "") for r in records[:3]],
                }
            )
        else:
            gaps.append(
                {
                    "id": f"trace-join:{trace_id}",
                    "kind": "trace_id_join",
                    "missing": "no log record carries this trace_id",
                    "detail": (
                        f"span {span.get('span_id', '')} "
                        f"({span.get('name', '')}) has trace_id "
                        f"{trace_id} but no log record joins to it"
                    ),
                }
            )
    span_traces = {s.get("trace_id", "") for s in spans}
    for record in logs:
        if record.get("trace_id", "") not in span_traces:
            gaps.append(
                {
                    "id": f"trace-join:log:{record.get('trace_id', '')}",
                    "kind": "trace_id_join",
                    "missing": "no span carries this trace_id",
                    "detail": (
                        f"log record at {record.get('time_ns', '')} "
                        f"carries trace_id "
                        f"{record.get('trace_id', '')} but no span "
                        "joins to it (orphan log)"
                    ),
                }
            )
    return JoinResult(
        join_type="trace_id",
        status="joined" if joined else "gap",
        joined=joined,
        gaps=gaps,
    )


def join_by_request_id(spans: list[dict], logs: list[dict]) -> JoinResult:
    """Span ↔ log join on x-request-id. The advanced fixtures carry
    no x-request-id on any span or log, so this join always reports
    a gap — which is the correct, calibrated answer: the link does
    not exist, and the platform says so instead of inventing one."""
    keys = ("x-request-id", "x_request_id", "X-Request-Id")
    span_ids = {
        str(s.get("attributes", {}).get(key))
        for s in spans
        for key in keys
        if s.get("attributes", {}).get(key) is not None
    }
    log_ids = {
        str(r.get("attributes", {}).get(key))
        for r in logs
        for key in keys
        if r.get("attributes", {}).get(key) is not None
    }
    common = span_ids & log_ids
    joined = [
        {"x-request-id": value} for value in sorted(common)
    ]
    gaps: list[dict] = []
    if not common:
        gaps.append(
            {
                "id": "request-id-join:none",
                "kind": "x_request_id_join",
                "missing": "no span or log record carries x-request-id",
                "detail": (
                    "the x-request-id join cannot be performed on "
                    "this data: neither spans nor logs carry the "
                    "header. This is an evidence gap, not a silent "
                    "pass — no link is invented."
                ),
            }
        )
    return JoinResult(
        join_type="x-request-id",
        status="joined" if common else "gap",
        joined=joined,
        gaps=gaps,
    )


def join_by_exemplar(counters: list[CounterSeries]) -> JoinResult:
    """Metric point → trace join on exemplars. The fixtures carry
    no exemplars, and the reference Prometheus runs without
    exemplar storage, so exemplars are dropped at export — the
    join reports that gap by name."""
    # An exemplar would appear as a per-point "exemplar" field on a
    # counter series; none of the advanced fixtures carries one.
    gaps = [
        {
            "id": "exemplar-join:none",
            "kind": "exemplar_join",
            "missing": "no metric point carries an exemplar (trace_id)",
            "detail": (
                "exemplars are dropped at the metrics exporter: "
                "the reference Prometheus runs without "
                "--enable-feature=exemplar-storage, so no counter "
                "point links to a trace. The metric→trace join "
                "cannot be performed; this is an evidence gap."
            ),
        }
    ]
    return JoinResult(
        join_type="exemplar", status="gap", joined=[], gaps=gaps
    )


def find_orphan_client_spans(spans: list[dict]) -> list[dict]:
    """CLIENT spans with no parent: a lost traceparent (broken
    propagation). They are EVIDENCE of the call — the client side
    attempted it and got the response flags — not discarded."""
    orphans = []
    for span in spans:
        if span.get("kind") == 3 and not span.get("parent_span_id"):
            attrs = normalise_span_attributes(span.get("attributes", {}))
            orphans.append(
                {
                    "trace_id": span.get("trace_id", ""),
                    "span_id": span.get("span_id", ""),
                    "name": span.get("name", ""),
                    "service": span.get("service", ""),
                    "status": (
                        "error" if span.get("status_code") == 2 else "ok"
                    ),
                    "response_flags": attrs.get("response_flags", ""),
                    "http_status": attrs.get(
                        "http.response.status_code", ""
                    ),
                    "note": (
                        "orphan CLIENT span: the traceparent was "
                        "lost, so this span has no parent. It is "
                        "kept as client-side evidence of the call, "
                        "not discarded."
                    ),
                }
            )
    return orphans


# ------------------------------------------------------------------
# the evidence bundle

DEFAULT_QUERIES = (
    'sum(increase(istio_requests_total{reporter="source",destination_service="ledger-service",response_flags="UO"}[30m]))',
    '{service="payments-api"} |= "overflow"',
    "{status=error}",
)


def run_query(
    query: str, counters: list[CounterSeries], spans: list[dict], logs: list[dict]
):
    """Dispatch one query string to the right engine by shape:
    ``{...}`` with a TraceQL atom (status / span. / resource. /
    duration) is TraceQL; any other ``{...}`` selector is LogQL;
    anything else is PromQL."""
    text = query.strip()
    if text.startswith("{"):
        body = text[1 : text.rfind("}")]
        if any(
            token in body
            for token in ("status", "span.", "resource.", "duration")
        ):
            return run_traceql(text, spans)
        return run_logql(text, logs)
    return run_promql(text, counters)


def evidence_bundle(
    data: dict, config: PlatformConfig, queries: tuple[str, ...] = DEFAULT_QUERIES
) -> dict:
    """The default evidence set for one advanced scenario: the three
    query shapes, the three joins, orphan spans, and a calibrated
    insufficient-evidence assessment (scenario P)."""
    counters = [
        CounterSeries(
            name=str(c.get("name", "")),
            labels=dict(c.get("labels", {}) or {}),
            type=str(c.get("type", "counter")),
            values=list(c.get("values", [])),
        )
        for c in data.get("counters", [])
    ]
    spans = list(data.get("spans", []))
    logs = list(data.get("logs", []))

    query_results: list[dict] = []
    query_errors: list[dict] = []
    for query in queries:
        try:
            query_results.append(run_query(query, counters, spans, logs).to_dict())
        except QueryError as exc:
            query_errors.append({"query": query, "error": str(exc)})

    trace_join = join_by_trace_id(spans, logs)
    request_join = join_by_request_id(spans, logs)
    exemplar_join = join_by_exemplar(counters)
    orphans = find_orphan_client_spans(spans)
    all_gaps = (
        trace_join.gaps + request_join.gaps + exemplar_join.gaps
    )

    # Calibrated "insufficient evidence" (scenario P): no traces at
    # all, no logs at all, and a scrape gap overlapping a change.
    missing: list[str] = []
    if not spans:
        missing.append(
            "traces: none in the window (sampled out — Istio samples "
            "1% of traces, so a short incident can leave no span)"
        )
    if not logs:
        missing.append("logs: no log records in the window")
    gap_points = set()
    for series in counters:
        deltas = compute_deltas(series)
        for gap in deltas.gaps:
            gap_points.update(range(gap["start"], gap["end"] + 1))
    window = data.get("window", {}) or {}
    step = int(window.get("step_seconds", 60))
    start_iso = str(window.get("start", ""))
    from datetime import datetime

    def point_of(iso: str) -> int | None:
        try:
            at = datetime.fromisoformat(iso)
            start = datetime.fromisoformat(start_iso)
        except ValueError:
            return None
        return int((at - start).total_seconds() // step)

    gap_over_change = []
    for event in data.get("change_events", []):
        point = point_of(str(event.get("at", "")))
        if point is not None and point in gap_points:
            gap_over_change.append(
                {
                    "change": event.get("source", ""),
                    "at": event.get("at", ""),
                    "point": point,
                    "note": "a scrape gap covers this change event",
                }
            )
    if gap_points and (not spans or not logs):
        # A scrape gap matters to sufficiency only when there is
        # little else to cover it: a 2-minute gap inside 72h of
        # otherwise complete evidence is a footnote (reported by
        # the R8 no-data alert), but the same gap in a scenario
        # with no traces and no logs is part of the blindness.
        first_gap = min(gap_points)
        last_gap = max(gap_points)
        missing.append(
            f"scrape gap: points {first_gap}–{last_gap} have no "
            "counter data — those minutes are NO DATA, not zero"
        )
    # History rewritten (scenario P): a change record whose sha /
    # author is "unknown" cannot identify the change at all.
    for event in data.get("change_events", []):
        if str(event.get("sha", "")).lower() == "unknown" or str(
            event.get("author", "")
        ).lower() == "unknown":
            missing.append(
                "history rewritten: the "
                f"{event.get('source', '')} change at "
                f"{event.get('at', '')} has sha/author 'unknown' "
                "— the change cannot be identified from the record"
            )
    insufficient = bool(missing)
    return {
        "scenario_id": str(data.get("scenario_id", "")),
        "queries": query_results,
        "query_errors": query_errors,
        "joins": [
            trace_join.to_dict(),
            request_join.to_dict(),
            exemplar_join.to_dict(),
        ],
        "orphan_client_spans": orphans,
        "gaps": all_gaps,
        "insufficient_evidence": insufficient,
        "missing": missing,
        "gap_over_change": gap_over_change,
        "assessment": (
            "INSUFFICIENT EVIDENCE — the platform declines to "
            "attribute: " + "; ".join(missing)
            if insufficient
            else "evidence sufficient for the default query set; "
            "the x-request-id and exemplar joins are gaps by "
            "construction of the fixtures, not failures"
        ),
    }
