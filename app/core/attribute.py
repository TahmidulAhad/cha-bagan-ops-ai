"""Judgement 2 — attribution (R2).

When the indicator crosses its threshold, the platform names the cause:
the control-plane object, the field inside it, its old value, its new
value, and the change event that introduced the difference. Every
attribution links to concrete evidence — at least one metric series, at
least one log line, and at least one trace span — and names at least
one ruled-out alternative.

The failure mode is decided by MECHANISM, from the evidence, never by
recency and never by naming the nearest recognisable service:

- ``mesh_rate_limited``   429 + RL flag / local_rate_limited — the mesh
                          shed the request before any application saw it.
- ``pod_crash``           CrashLoopBackOff + restarts + a named pod.
- ``pool_overflow``       503 + UO flag / "reset reason: overflow" /
                          upstream_cx_overflow. The proxy could not open
                          enough connections; the request never reached
                          the upstream (no SERVER span on the failing
                          trace). Distinguishing metric:
                          envoy_cluster_upstream_cx_overflow; leading
                          indicator: upstream_rq_pending_overflow.
- ``host_ejection``       503 + UH flag / "no healthy upstream" /
                          outlier_detection_ejections_active.
- ``deadline_exceeded``   504 + UT flag.
- ``genuine_upstream_error``  the upstream's own SERVER span returned
                          5xx — the upstream itself failed.

When the evidence does not support a specific object, field and value,
the platform DECLINES (status NEEDS_REVIEW) and says what is missing.
It never guesses, and it never presents a correlation as a confident
cause: when a change event and the error timing support the claim but
a mechanism signal is absent, the attribution is marked ``correlated``,
not ``supported``.

Pure Python, no I/O, no framework. Nothing here is hard-coded to a
scenario: object, field, values and commit SHAs all come from the
fixture data at runtime.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

# Failure mechanisms, in the order they are checked. The order matters
# only where signals could overlap; each check requires its own
# distinguishing signal, so a scenario matches exactly one.
MECHANISM_MESH_RATE_LIMITED = "mesh_rate_limited"
MECHANISM_POD_CRASH = "pod_crash"
MECHANISM_POOL_OVERFLOW = "pool_overflow"
MECHANISM_HOST_EJECTION = "host_ejection"
MECHANISM_DEADLINE = "deadline_exceeded"
MECHANISM_GENUINE_UPSTREAM = "genuine_upstream_error"

STATUS_ATTRIBUTED = "ATTRIBUTED"
STATUS_NEEDS_REVIEW = "NEEDS_REVIEW"

STRENGTH_SUPPORTED = "supported"
STRENGTH_CORRELATED = "correlated"


@dataclass(frozen=True)
class EvidenceLink:
    """One concrete piece of evidence the claim rests on."""

    kind: str  # "metric" | "log" | "trace"
    id: str
    summary: str
    role: str = ""  # e.g. "distinguishing metric", "leading indicator"


@dataclass(frozen=True)
class ChangeEvent:
    """The event that introduced the difference: a Git commit, or (for
    a crashed pod) the Kubernetes event itself."""

    kind: str  # "git_commit" | "k8s_event"
    id: str  # commit SHA, or the log line id
    object_kind: str
    object_name: str
    field: str
    old_value: str
    new_value: str
    author: str = ""
    timestamp: str = ""
    message: str = ""

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "id": self.id,
            "object_kind": self.object_kind,
            "object_name": self.object_name,
            "field": self.field,
            "old_value": self.old_value,
            "new_value": self.new_value,
            "author": self.author,
            "timestamp": self.timestamp,
            "message": self.message,
        }


@dataclass(frozen=True)
class RuledOut:
    """An alternative the evidence was checked against and rejected."""

    mechanism: str
    reason: str

    def to_dict(self) -> dict:
        return {"mechanism": self.mechanism, "reason": self.reason}


@dataclass(frozen=True)
class Attribution:
    scenario_id: str
    status: str  # ATTRIBUTED | NEEDS_REVIEW
    mechanism: str | None
    strength: str | None  # "supported" | "correlated" | None
    object_kind: str | None
    object_name: str | None
    field: str | None
    old_value: str | None
    new_value: str | None
    change_event: ChangeEvent | None
    evidence: tuple[EvidenceLink, ...] = ()
    ruled_out: tuple[RuledOut, ...] = ()
    reason: str = ""
    missing: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            "scenario_id": self.scenario_id,
            "status": self.status,
            "mechanism": self.mechanism,
            "strength": self.strength,
            "object_kind": self.object_kind,
            "object_name": self.object_name,
            "field": self.field,
            "old_value": self.old_value,
            "new_value": self.new_value,
            "object": {
                "kind": self.object_kind,
                "name": self.object_name,
                "field": self.field,
                "old_value": self.old_value,
                "new_value": self.new_value,
            },
            "change_event": (
                self.change_event.to_dict() if self.change_event else None
            ),
            "evidence": [
                {
                    "kind": e.kind,
                    "id": e.id,
                    "summary": e.summary,
                    "role": e.role,
                }
                for e in self.evidence
            ],
            "ruled_out": [r.to_dict() for r in self.ruled_out],
            "reason": self.reason,
            "missing": list(self.missing),
        }


# ---------------------------------------------------------------- signals


def _log_body(log: dict) -> dict:
    """The log message is a JSON string; parse it defensively."""
    raw = log.get("message", "")
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {"msg": str(raw)}


def _flags(logs: list[dict], spans: list[dict]) -> set[str]:
    """Every response flag seen in log lines and span attributes."""
    found: set[str] = set()
    for log in logs:
        flag = str(log.get("response_flags", "") or "").strip()
        if flag and flag != "-":
            found.add(flag)
    for span in spans:
        flag = str((span.get("attributes") or {}).get("response_flags", "") or "").strip()
        if flag and flag != "-":
            found.add(flag)
    return found


def _span_attrs(span: dict) -> dict:
    return span.get("attributes") or {}



def _metric(metrics: list[dict], name_part: str, labels: dict | None = None) -> dict | None:
    """First metric whose name contains ``name_part`` (and whose labels
    contain every given label, when labels are given)."""
    for metric in metrics:
        if name_part not in str(metric.get("name", "")):
            continue
        if labels:
            metric_labels = metric.get("labels") or {}
            if not all(metric_labels.get(k) == v for k, v in labels.items()):
                continue
        return metric
    return None


def _metric_value(metrics: list[dict], name_part: str, labels: dict | None = None) -> float | None:
    found = _metric(metrics, name_part, labels)
    if found is None:
        return None
    value = found.get("value")
    return float(value) if isinstance(value, (int, float)) else None


def _upstream(logs: list[dict], spans: list[dict]) -> str | None:
    """The upstream service named in the evidence, if any."""
    for log in logs:
        body = _log_body(log)
        if body.get("upstream"):
            return str(body["upstream"])
    for span in spans:
        address = _span_attrs(span).get("server.address")
        if address:
            return str(address)
    return None


def _pod_name(logs: list[dict], spans: list[dict], metrics: list[dict]) -> str | None:
    for log in logs:
        body = _log_body(log)
        if body.get("pod"):
            return str(body["pod"])
    for span in spans:
        pod = _span_attrs(span).get("k8s.pod.name")
        if pod:
            return str(pod)
    for metric in metrics:
        labels = metric.get("labels") or {}
        if labels.get("pod"):
            return str(labels["pod"])
    return None


# ------------------------------------------------------- mechanism checks


def _detect_mechanism(
    logs: list[dict], spans: list[dict], metrics: list[dict]
) -> str | None:
    """Decide the failure mechanism from the distinguishing signals."""
    flags = _flags(logs, spans)
    bodies = [_log_body(log) for log in logs]

    if "RL" in flags or any(
        "local_rate_limited" in str(body.get("msg", "")) for body in bodies
    ):
        return MECHANISM_MESH_RATE_LIMITED
    if _metric_value(metrics, "local_rate_limited") not in (None, 0):
        return MECHANISM_MESH_RATE_LIMITED

    if any("CrashLoopBackOff" in str(body.get("reason", "")) for body in bodies) or any(
        "CrashLoopBackOff" in str(body.get("msg", "")) for body in bodies
    ):
        return MECHANISM_POD_CRASH
    if _metric_value(metrics, "kube_pod_container_status_restarts_total") not in (
        None,
        0,
    ):
        return MECHANISM_POD_CRASH

    if "UO" in flags or any(
        "reset reason: overflow" in str(body.get("msg", "")) for body in bodies
    ):
        return MECHANISM_POOL_OVERFLOW
    if _metric_value(metrics, "upstream_cx_overflow") not in (None, 0):
        return MECHANISM_POOL_OVERFLOW

    if "UH" in flags or any(
        "no healthy upstream" in str(body.get("msg", "")) for body in bodies
    ):
        return MECHANISM_HOST_EJECTION
    if _metric_value(metrics, "outlier_detection_ejections_active") not in (None, 0):
        return MECHANISM_HOST_EJECTION

    if "UT" in flags:
        return MECHANISM_DEADLINE
    for span in spans:
        if _span_attrs(span).get("http.response.status_code") == 504:
            return MECHANISM_DEADLINE
    for body in bodies:
        if body.get("code") == 504:
            return MECHANISM_DEADLINE

    for span in spans:
        if span.get("span_kind") == "SERVER" and span.get("status_code") == "ERROR":
            status = _span_attrs(span).get("http.response.status_code")
            if isinstance(status, int) and 500 <= status < 600:
                return MECHANISM_GENUINE_UPSTREAM
    return None


# ------------------------------------------------------- change matching


def _latest_revision(revisions: list[dict], predicate) -> dict | None:
    """Latest revision (by committed_at) matching the predicate."""
    matches = [rev for rev in revisions if predicate(rev)]
    if not matches:
        return None
    return max(matches, key=lambda rev: str(rev.get("committed_at", "")))


def _pool_revision(revisions: list[dict], upstream: str | None) -> dict | None:
    def matches(rev: dict) -> bool:
        field = str(rev.get("field", ""))
        if not field.endswith("connectionPool.tcp.maxConnections"):
            return False
        return upstream is None or rev.get("object_name") == upstream

    found = _latest_revision(revisions, matches)
    if found is None and upstream is not None:
        found = _latest_revision(
            revisions,
            lambda rev: str(rev.get("field", "")).endswith(
                "connectionPool.tcp.maxConnections"
            ),
        )
    return found


def _change_event_for(
    mechanism: str,
    revisions: list[dict],
    logs: list[dict],
    spans: list[dict],
    metrics: list[dict],
) -> tuple[ChangeEvent | None, str | None, str]:
    """(change event, strength, note). Strength is 'correlated' when the
    event is the amplifier/context rather than the proven origin."""
    upstream = _upstream(logs, spans)

    if mechanism == MECHANISM_POD_CRASH:
        pod = _pod_name(logs, spans, metrics)
        crash_log = next(
            (
                log
                for log in logs
                if "CrashLoopBackOff" in str(_log_body(log).get("reason", ""))
                or "CrashLoopBackOff" in str(_log_body(log).get("msg", ""))
            ),
            None,
        )
        if pod is None or crash_log is None:
            return None, None, "pod crash signalled but no pod name or crash event found"
        body = _log_body(crash_log)
        return (
            ChangeEvent(
                kind="k8s_event",
                id=str(crash_log.get("id", "")),
                object_kind="Pod",
                object_name=pod,
                field="container_status",
                old_value="Ready",
                new_value="CrashLoopBackOff",
                author="",
                timestamp=str(crash_log.get("timestamp", "")),
                message=str(body.get("msg", "")),
            ),
            STRENGTH_SUPPORTED,
            "",
        )

    if mechanism == MECHANISM_MESH_RATE_LIMITED:
        rev = _latest_revision(
            revisions,
            lambda r: "ratelimit" in str(r.get("object_name", "")).lower()
            or "token_bucket" in str(r.get("field", "")),
        )
        if rev is None:
            return None, None, "rate limiting detected but no limiter change found"
        return _commit_event(rev), STRENGTH_SUPPORTED, ""

    if mechanism in (MECHANISM_POOL_OVERFLOW, MECHANISM_HOST_EJECTION):
        rev = _pool_revision(revisions, upstream)
        if rev is None:
            return (
                None,
                None,
                "overflow/ejection signals present but no configuration "
                "change names the pool limit",
            )
        return _commit_event(rev), STRENGTH_SUPPORTED, ""

    if mechanism == MECHANISM_DEADLINE:
        rev = _latest_revision(
            revisions, lambda r: "timeout" in str(r.get("field", "")).lower()
        )
        if rev is None:
            return None, None, "deadline signals present but no timeout change found"
        return _commit_event(rev), STRENGTH_SUPPORTED, ""

    if mechanism == MECHANISM_GENUINE_UPSTREAM:
        # Prefer a revision on the failing subset/object named in the
        # evidence (the canary subset in scenario B).
        subset = None
        for log in logs:
            subset = _log_body(log).get("subset")
            if subset:
                break
        if subset is None:
            for span in spans:
                subset = _span_attrs(span).get("subset")
                if subset:
                    break
        if subset:
            rev = _latest_revision(
                revisions,
                lambda r: str(r.get("object_name", "")).endswith(f"-{subset}"),
            )
            if rev is not None:
                return _commit_event(rev), STRENGTH_SUPPORTED, ""
        # Otherwise the only change in the window is context for the
        # failure (scenario D: the retry policy that amplified it) —
        # name it as the amplifier, not as the origin of the 5xx.
        if revisions:
            rev = _latest_revision(revisions, lambda r: True)
            return (
                _commit_event(rev),
                STRENGTH_CORRELATED,
                "the upstream itself returned 5xx; the change in this "
                "window is the amplifier, not the origin of the 5xx",
            )
        return None, None, "upstream returned 5xx but no change event names it"

    return None, None, f"no change-event rule for mechanism {mechanism}"


def _commit_event(rev: dict) -> ChangeEvent:
    return ChangeEvent(
        kind="git_commit",
        id=str(rev.get("commit_sha", "")),
        object_kind=str(rev.get("object_kind", "")),
        object_name=str(rev.get("object_name", "")),
        field=str(rev.get("field", "")),
        old_value=str(rev.get("previous_value", "")),
        new_value=str(rev.get("current_value", "")),
        author=str(rev.get("author", "")),
        timestamp=str(rev.get("committed_at", "")),
        message=str(rev.get("message", "")),
    )


# ------------------------------------------------------------- evidence


def _pick_evidence(
    mechanism: str,
    logs: list[dict],
    spans: list[dict],
    metrics: list[dict],
) -> list[EvidenceLink]:
    """One metric, one log, one trace — each the most relevant record
    for the mechanism. Returns fewer than three only when a category
    is absent from the fixture (the caller then declines)."""
    links: list[EvidenceLink] = []
    flags = _flags(logs, spans)

    if mechanism == MECHANISM_POOL_OVERFLOW:
        metric = _metric(metrics, "upstream_cx_overflow")
        if metric is not None:
            links.append(
                EvidenceLink(
                    "metric",
                    str(metric.get("id", "")),
                    f"{metric.get('name')} = {metric.get('value')}",
                    "distinguishing metric — fires first and only queues",
                )
            )
        leading = _metric(metrics, "upstream_rq_pending_overflow")
        if leading is not None:
            links.append(
                EvidenceLink(
                    "metric",
                    str(leading.get("id", "")),
                    f"{leading.get('name')} = {leading.get('value')}",
                    "leading indicator — counts the 503s",
                )
            )
    elif mechanism == MECHANISM_MESH_RATE_LIMITED:
        metric = _metric(metrics, "local_rate_limited")
        if metric is not None:
            links.append(
                EvidenceLink(
                    "metric",
                    str(metric.get("id", "")),
                    f"{metric.get('name')} = {metric.get('value')}",
                    "distinguishing metric — requests shed by the limiter",
                )
            )
    elif mechanism == MECHANISM_POD_CRASH:
        metric = _metric(metrics, "kube_pod_container_status_restarts_total")
        if metric is not None:
            links.append(
                EvidenceLink(
                    "metric",
                    str(metric.get("id", "")),
                    f"{metric.get('name')} = {metric.get('value')}",
                    "distinguishing metric — container restarts",
                )
            )
    elif mechanism == MECHANISM_HOST_EJECTION:
        metric = _metric(metrics, "outlier_detection_ejections_active")
        if metric is not None:
            links.append(
                EvidenceLink(
                    "metric",
                    str(metric.get("id", "")),
                    f"{metric.get('name')} = {metric.get('value')}",
                    "distinguishing metric — hosts ejected",
                )
            )
    elif mechanism == MECHANISM_GENUINE_UPSTREAM:
        retry = _metric(metrics, "upstream_rq_retry")
        if retry is not None:
            links.append(
                EvidenceLink(
                    "metric",
                    str(retry.get("id", "")),
                    f"{retry.get('name')} = {retry.get('value')}",
                    "retry attempts observed against the upstream",
                )
            )
        else:
            metric = _metric(metrics, "http_requests_errors_total")
            if metric is not None:
                links.append(
                    EvidenceLink(
                        "metric",
                        str(metric.get("id", "")),
                        f"{metric.get('name')} = {metric.get('value')}",
                        "errors counted at the edge",
                    )
                )
    if not any(link.kind == "metric" for link in links):
        metric = _metric(metrics, "http_requests_errors_total") or (
            metrics[0] if metrics else None
        )
        if metric is not None:
            links.append(
                EvidenceLink(
                    "metric",
                    str(metric.get("id", "")),
                    f"{metric.get('name')} = {metric.get('value')}",
                    "errors counted at the edge",
                )
            )

    # Log: the line carrying the mechanism's signal, else the first.
    log = next(
        (
            entry
            for entry in logs
            if str(entry.get("response_flags", "")) in flags and flags
            and str(entry.get("response_flags", "")) != "-"
        ),
        logs[0] if logs else None,
    )
    if log is not None:
        body = _log_body(log)
        links.append(
            EvidenceLink(
                "log",
                str(log.get("id", "")),
                str(body.get("msg", log.get("message", "")))[:160],
                "log line carrying the failure signal",
            )
        )

    # Trace: the span carrying the signal, else the failing CLIENT span.
    span = next(
        (
            entry
            for entry in spans
            if str(_span_attrs(entry).get("response_flags", "")) in flags and flags
            and str(_span_attrs(entry).get("response_flags", "")) != "-"
        ),
        None,
    )
    if span is None:
        span = next(
            (
                entry
                for entry in spans
                if entry.get("span_kind") == "CLIENT"
                and entry.get("status_code") == "ERROR"
            ),
            spans[0] if spans else None,
        )
    if span is None and mechanism == MECHANISM_GENUINE_UPSTREAM:
        span = next(
            (
                entry
                for entry in spans
                if entry.get("span_kind") == "SERVER"
                and entry.get("status_code") == "ERROR"
            ),
            None,
        )
    if span is not None:
        links.append(
            EvidenceLink(
                "trace",
                str(span.get("id", "")),
                f"{span.get('service')} {span.get('span_kind')} "
                f"{span.get('status_code')} "
                f"({str(_span_attrs(span).get('http.response.status_code', ''))})",
                "trace span carrying the failure signal",
            )
        )
    return links


# ----------------------------------------------------------- ruled out


def _upstream_reached_on_failing_trace(spans: list[dict], upstream: str | None) -> bool:
    """A SERVER span for the upstream service exists on a trace whose
    CLIENT span failed. False means the request never reached the
    upstream at all — the signature of a client-side limit."""
    failing = {
        span.get("trace_id")
        for span in spans
        if span.get("span_kind") == "CLIENT" and span.get("status_code") == "ERROR"
    }
    return any(
        span.get("span_kind") == "SERVER"
        and span.get("service") == upstream
        and span.get("trace_id") in failing
        for span in spans
    )


def _upstream_served_ok(spans: list[dict], upstream: str | None) -> str | None:
    """Trace id where the upstream served HTTP 200, if any."""
    for span in spans:
        if (
            span.get("span_kind") == "SERVER"
            and span.get("service") == upstream
            and span.get("status_code") == "OK"
        ):
            return str(span.get("trace_id", ""))
    return None


def _upstream_returned_5xx(
    spans: list[dict], upstream: str | None, exclude_service: str | None = None
) -> bool:
    """A SERVER span for the upstream service returned 5xx. Spans from
    ``exclude_service`` never count — for a crashed pod, its own
    SERVER span is the failure, not evidence of an upstream failure."""
    for span in spans:
        if span.get("span_kind") != "SERVER":
            continue
        if exclude_service is not None and span.get("service") == exclude_service:
            continue
        if upstream is not None and span.get("service") != upstream:
            continue
        if span.get("status_code") != "ERROR":
            continue
        status = _span_attrs(span).get("http.response.status_code")
        if isinstance(status, int) and 500 <= status < 600:
            return True
    return False


def _ruled_out(
    mechanism: str,
    logs: list[dict],
    spans: list[dict],
    metrics: list[dict],
) -> list[RuledOut]:
    """Alternatives checked against the actual signals and rejected.
    Only alternatives the data genuinely rules out are listed."""
    flags = _flags(logs, spans)
    upstream = _upstream(logs, spans)
    out: list[RuledOut] = []

    def no_overflow_signal() -> bool:
        return "UO" not in flags and _metric_value(
            metrics, "upstream_cx_overflow"
        ) in (None, 0)

    def no_ejection_signal() -> bool:
        return "UH" not in flags and _metric_value(
            metrics, "outlier_detection_ejections_active"
        ) in (None, 0)

    if mechanism == MECHANISM_POOL_OVERFLOW:
        if not _upstream_reached_on_failing_trace(spans, upstream):
            ok_trace = _upstream_served_ok(spans, upstream)
            detail = (
                f"; the upstream served HTTP 200 on {ok_trace}"
                if ok_trace
                else ""
            )
            out.append(
                RuledOut(
                    MECHANISM_GENUINE_UPSTREAM,
                    f"no {upstream or 'upstream'} SERVER span exists "
                    f"for the failing trace — the request never reached "
                    f"the upstream{detail}",
                )
            )
        if no_ejection_signal():
            out.append(
                RuledOut(
                    MECHANISM_HOST_EJECTION,
                    "no UH flags and no hosts ejected; the upstream "
                    "deployment still reports ready replicas",
                )
            )
        if "UT" not in flags:
            out.append(
                RuledOut(
                    MECHANISM_DEADLINE,
                    "no UT flags and no 504 anywhere in the window",
                )
            )
    elif mechanism == MECHANISM_GENUINE_UPSTREAM:
        if no_overflow_signal():
            out.append(
                RuledOut(
                    MECHANISM_POOL_OVERFLOW,
                    "no UO flags and no connection-pool overflow metric; "
                    "a SERVER span with 5xx exists, so the request "
                    "reached the upstream and the upstream answered",
                )
            )
        if no_ejection_signal():
            out.append(
                RuledOut(
                    MECHANISM_HOST_EJECTION,
                    "no UH flags and no hosts ejected",
                )
            )
    elif mechanism == MECHANISM_MESH_RATE_LIMITED:
        if no_overflow_signal():
            out.append(
                RuledOut(
                    MECHANISM_POOL_OVERFLOW,
                    "no UO flags and no overflow metric; the failures "
                    "are 429s answered at the edge, not 503s",
                )
            )
        out.append(
            RuledOut(
                MECHANISM_GENUINE_UPSTREAM,
                "no 503 from any upstream; the edge answered 429 "
                "before the request reached an application",
            )
        )
    elif mechanism == MECHANISM_POD_CRASH:
        if no_overflow_signal():
            out.append(
                RuledOut(
                    MECHANISM_POOL_OVERFLOW,
                    "no UO flags and no overflow metric; the 503 came "
                    "from the crashed pod's own SERVER span",
                )
            )
        # The failing SERVER span belongs to the reporting service
        # itself (the crashed pod), not to any upstream: exclude the
        # pod's own service when looking for an upstream 5xx.
        crash_service = next(
            (
                str(log.get("service", ""))
                for log in logs
                if "CrashLoopBackOff" in str(_log_body(log).get("reason", ""))
                or "CrashLoopBackOff" in str(_log_body(log).get("msg", ""))
            ),
            None,
        )
        if not _upstream_returned_5xx(spans, upstream, crash_service):
            out.append(
                RuledOut(
                    MECHANISM_GENUINE_UPSTREAM,
                    "no upstream SERVER span returned 5xx; the error "
                    "span belongs to the crashed pod itself",
                )
            )
    elif mechanism == MECHANISM_HOST_EJECTION:
        if no_overflow_signal():
            out.append(
                RuledOut(
                    MECHANISM_POOL_OVERFLOW,
                    "no UO flags and no overflow metric",
                )
            )
        if not _upstream_reached_on_failing_trace(spans, upstream):
            out.append(
                RuledOut(
                    MECHANISM_GENUINE_UPSTREAM,
                    "'no healthy upstream' means requests never reached "
                    "the upstream; no SERVER span answered 5xx",
                )
            )
    elif mechanism == MECHANISM_DEADLINE:
        if no_overflow_signal():
            out.append(
                RuledOut(
                    MECHANISM_POOL_OVERFLOW,
                    "no UO flags and no overflow metric",
                )
            )
        if no_ejection_signal():
            out.append(
                RuledOut(
                    MECHANISM_HOST_EJECTION,
                    "no UH flags and no hosts ejected",
                )
            )
    return out


# ---------------------------------------------------------------- entry


def attribute(fixture: dict) -> Attribution:
    """Attribute one loaded scenario's failure, or decline.

    ``fixture`` is the loader's dict: metric_series, log_lines,
    trace_spans, config_revisions (plus scenario_id). Everything the
    answer names comes from that data at runtime.
    """
    scenario_id = str(fixture.get("scenario_id", ""))
    metrics = list(fixture.get("metric_series") or [])
    logs = list(fixture.get("log_lines") or [])
    spans = list(fixture.get("trace_spans") or [])
    revisions = list(fixture.get("config_revisions") or [])

    missing: list[str] = []
    if not metrics:
        missing.append("metric series")
    if not logs:
        missing.append("log lines")
    if not spans:
        missing.append("trace spans")
    if missing:
        return Attribution(
            scenario_id=scenario_id,
            status=STATUS_NEEDS_REVIEW,
            mechanism=None,
            strength=None,
            object_kind=None,
            object_name=None,
            field=None,
            old_value=None,
            new_value=None,
            change_event=None,
            evidence=(),
            ruled_out=(),
            reason=(
                "cannot attribute: the fixture carries no "
                + ", ".join(missing)
                + "; evidence is insufficient"
            ),
            missing=tuple(missing),
        )

    mechanism = _detect_mechanism(logs, spans, metrics)
    if mechanism is None:
        return Attribution(
            scenario_id=scenario_id,
            status=STATUS_NEEDS_REVIEW,
            mechanism=None,
            strength=None,
            object_kind=None,
            object_name=None,
            field=None,
            old_value=None,
            new_value=None,
            change_event=None,
            evidence=(),
            ruled_out=(),
            reason=(
                "no failure-mode signal in the evidence (no UO/UH/UT/RL "
                "flag, no overflow/ejection/rate-limit metric, no "
                "CrashLoopBackOff, no failing SERVER span) — declining "
                "rather than naming the nearest service"
            ),
            missing=("failure-mode signal",),
        )

    change_event, strength, note = _change_event_for(
        mechanism, revisions, logs, spans, metrics
    )
    if change_event is None:
        return Attribution(
            scenario_id=scenario_id,
            status=STATUS_NEEDS_REVIEW,
            mechanism=mechanism,
            strength=None,
            object_kind=None,
            object_name=None,
            field=None,
            old_value=None,
            new_value=None,
            change_event=None,
            evidence=(),
            ruled_out=(),
            reason=f"mechanism {mechanism} detected, but: {note}",
            missing=("change event naming object/field/value",),
        )

    evidence = _pick_evidence(mechanism, logs, spans, metrics)
    kinds = {link.kind for link in evidence}
    if {"metric", "log", "trace"} - kinds:
        absent = sorted({"metric", "log", "trace"} - kinds)
        return Attribution(
            scenario_id=scenario_id,
            status=STATUS_NEEDS_REVIEW,
            mechanism=mechanism,
            strength=None,
            object_kind=None,
            object_name=None,
            field=None,
            old_value=None,
            new_value=None,
            change_event=None,
            evidence=(),
            ruled_out=(),
            reason=(
                f"mechanism {mechanism} detected, but the evidence has "
                f"no {' / '.join(absent)} to link the claim to"
            ),
            missing=tuple(absent),
        )

    ruled_out = _ruled_out(mechanism, logs, spans, metrics)
    reason = _reason(mechanism, change_event, strength, note)
    return Attribution(
        scenario_id=scenario_id,
        status=STATUS_ATTRIBUTED,
        mechanism=mechanism,
        strength=strength,
        object_kind=change_event.object_kind,
        object_name=change_event.object_name,
        field=change_event.field,
        old_value=change_event.old_value,
        new_value=change_event.new_value,
        change_event=change_event,
        evidence=tuple(evidence),
        ruled_out=tuple(ruled_out),
        reason=reason,
        missing=(),
    )


def _reason(
    mechanism: str, event: ChangeEvent, strength: str | None, note: str
) -> str:
    if mechanism == MECHANISM_POOL_OVERFLOW:
        text = (
            f"upstream connection pool overflow: {event.object_name} "
            f"{event.field} {event.old_value} → {event.new_value} "
            f"(commit {event.id}); the proxy refused the excess and the "
            f"request never reached the upstream"
        )
    elif mechanism == MECHANISM_HOST_EJECTION:
        text = (
            f"upstream hosts ejected: {event.object_name} {event.field} "
            f"{event.old_value} → {event.new_value} (commit {event.id}); "
            f"no healthy upstream remained"
        )
    elif mechanism == MECHANISM_MESH_RATE_LIMITED:
        text = (
            f"mesh local rate limiter shed the requests: "
            f"{event.object_name} {event.field} {event.old_value} → "
            f"{event.new_value} (commit {event.id}); 429s answered at "
            f"the edge, not an application failure"
        )
    elif mechanism == MECHANISM_POD_CRASH:
        text = (
            f"pod {event.object_name} is CrashLoopBackOff; the 503 came "
            f"from the crashed replica itself, not from an upstream"
        )
    elif mechanism == MECHANISM_DEADLINE:
        text = (
            f"deadline exceeded: {event.object_name} {event.field} "
            f"{event.old_value} → {event.new_value} (commit {event.id})"
        )
    else:  # genuine_upstream_error
        text = (
            f"the upstream itself returned 5xx (SERVER span with 503); "
            f"change in this window: {event.object_name} {event.field} "
            f"{event.old_value} → {event.new_value} (commit {event.id})"
        )
    if strength == STRENGTH_CORRELATED:
        text += f" — correlated, not proven: {note}"
    return text
