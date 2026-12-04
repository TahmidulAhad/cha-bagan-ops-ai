#!/usr/bin/env python3
"""Generate CHA-BAGAN OPS AI baseline fixtures (scenarios A-H) from the
problem statement's Appendix A spec, with the Part II errata applied.

Format matches Appendix A.2: request observations are columnar
(columns declared once, rows are arrays); timestamp is an integer offset
in seconds from window start; IDs are derived (REQ-00001 ...).
Metric series, log lines, trace spans and config revisions are named-field
objects. Run: python3 make_fixtures.py  -> writes fixtures/*.json + index.json
"""
import json, os, random

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
os.makedirs(OUT, exist_ok=True)

W_START = "2026-12-03T02:00:00+06:00"
W_END = "2026-12-03T02:05:00+06:00"
COLS = ["timestamp", "route", "service", "outcome",
        "attempt_number", "is_canary", "mesh_rejected", "latency_ms"]
ROUTE = "/v1/payments/charge"
SERVICE = "payments-api"
RPS = 100
SECONDS = 300

def iso(offset):
    h = 2 + (offset // 3600)
    m = (offset % 3600) // 60
    s = offset % 60
    return f"2026-12-03T{h:02d}:{m:02d}:{s:02d}+06:00"

def build_rows(fail_offsets, canary_offsets=frozenset(), rejected_offsets=frozenset(),
               retries_for_failed=False, seed=42):
    """fail_offsets: set of (second, index_within_second) that fail.
    Returns list of rows; attempt-1 rows for all 30,000 requests, plus
    attempt-2/3 rows when retries_for_failed."""
    rng = random.Random(seed)
    rows = []
    failed_keys = []
    for sec in range(SECONDS):
        for i in range(RPS):
            key = (sec, i)
            is_fail = key in fail_offsets
            is_can = key in canary_offsets
            is_rej = key in rejected_offsets
            outcome = "error" if (is_fail or is_can or is_rej) else "success"
            lat = rng.randint(4, 28) if outcome == "error" else rng.randint(38, 140)
            rows.append([sec, ROUTE, SERVICE, outcome, 1, is_can, is_rej, lat])
            if is_fail:
                failed_keys.append(key)
    if retries_for_failed:
        extra = []
        for (sec, i) in failed_keys:
            for att in (2, 3):
                extra.append([sec, ROUTE, SERVICE, "error", att, False, False,
                              rng.randint(4, 28)])
        rows.extend(extra)
        rows.sort(key=lambda r: (r[0], r[4]))
    return rows

def series(sid, name, labels, value, window=(W_START, W_END)):
    return {"id": sid, "name": name, "labels": labels,
            "window_start": window[0], "window_end": window[1], "value": value}

def log(lid, offset, service, level, message, trace_id):
    return {"id": lid, "timestamp": iso(offset), "service": service,
            "level": level, "message": message, "trace_id": trace_id}

def span(sid, tid, span_id, parent, service, kind, code, attrs):
    return {"id": sid, "trace_id": tid, "span_id": span_id,
            "parent_span_id": parent, "service": service, "span_kind": kind,
            "status_code": code, "attributes": attrs}

def revision(rid, obj, field, prev, cur, sha, author, committed, message, emergency):
    return {"id": rid, "repository": "infra/mesh",
            "path": f"destinationrules/{obj}.yaml", "object_kind": "DestinationRule",
            "object_name": obj, "field": field, "previous_value": prev,
            "current_value": cur, "commit_sha": sha, "author": author,
            "committed_at": committed, "message": message, "is_emergency": emergency}

def scenario_file(sid, title, rows, metrics, logs, spans, revisions, notes):
    data = {
        "scenario": sid, "title": title,
        "window": {"start": W_START, "end": W_END},
        "notes": notes,
        "request_observations": {"columns": COLS, "rows": rows},
        "metric_series": metrics,
        "log_lines": logs,
        "trace_spans": spans,
        "config_revisions": revisions,
    }
    path = os.path.join(OUT, f"scenario-{sid}.compact.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, separators=(",", ":"))
    return path

def fail_from_60(n, seed):
    """n failures spread over offsets 60..299 (after the 02:01 commit)."""
    rng = random.Random(seed)
    keys = [(s, i) for s in range(60, SECONDS) for i in range(RPS)]
    return set(rng.sample(keys, n))

def fail_anywhere(n, seed):
    """n failures spread over the whole window (service down from the start)."""
    rng = random.Random(seed)
    keys = [(s, i) for s in range(SECONDS) for i in range(RPS)]
    return set(rng.sample(keys, n))

# ---------------------------------------------------------------- A: pool collapsed
failA = fail_from_60(4260, 11)
rowsA = build_rows(failA, seed=101)
metricsA = [
    series("MET-A1", "http_requests_total", {"service": "payments-api"}, 30000),
    series("MET-A2", "http_requests_errors_total", {"service": "payments-api"}, 4260),
    series("MET-A3", "upstream_cx_overflow", {"cluster": "ledger-service"}, 4260),
    series("MET-A4", "upstream_rq_pending_overflow", {"cluster": "ledger-service"}, 4260),
    series("MET-A5", "upstream_cx_active", {"cluster": "ledger-service"}, 20),
    series("MET-A6", "upstream_rq_pending", {"cluster": "ledger-service"}, 187),
    series("MET-A7", "envoy_cluster_upstream_cx_connect_fail", {"cluster": "ledger-service"}, 4260),
    series("MET-A8", "ledger_service_replicas_ready", {"service": "ledger-service"}, 8),
]
logsA = [
    log("LOG-A1", 245, "payments-api", "ERROR",
        '{"response_flags":"UO","upstream_cluster":"ledger-service","response_code":503,"message":"upstream connection overflow"}', "tr-a1"),
    log("LOG-A2", 250, "payments-api", "ERROR",
        '{"response_flags":"UO","upstream_cluster":"ledger-service","response_code":503,"message":"upstream connection overflow"}', "tr-a2"),
    log("LOG-A3", 180, "ledger-service", "INFO",
        "ledger-service healthy: 8/8 replicas ready, no restarts in window", "tr-a3"),
]
spansA = [
    span("SPN-A1", "tr-a1", "sp-gw", None, "gateway-edge", "SERVER", 503, {"http.route": "/v1/payments/charge"}),
    span("SPN-A2", "tr-a1", "sp-pay", "sp-gw", "payments-api", "SERVER", 503, {"http.route": "/v1/payments/charge"}),
    span("SPN-A3", "tr-a1", "sp-led", "sp-pay", "ledger-service", "CLIENT", 503, {"http.response.status_code": 503, "response_flags": "UO"}),
    span("SPN-A4", "tr-a2", "sp-gw2", None, "gateway-edge", "SERVER", 503, {"http.route": "/v1/payments/charge"}),
    span("SPN-A5", "tr-a2", "sp-led2", "sp-gw2", "ledger-service", "CLIENT", 503, {"http.response.status_code": 503, "response_flags": "UO"}),
]
revsA = [
    revision("CFG-014", "ledger-service", "trafficPolicy.connectionPool.tcp.maxConnections",
             "200", "20", "a41f9c2", "farhana.akter@kolapata.example",
             "2026-12-03T02:01:00+06:00", "hotfix: cap ledger upstream connections during freeze", False),
    revision("CFG-013", "ledger-service", "trafficPolicy.connectionPool.tcp.maxConnections",
             "100", "200", "9be02d7", "platform-bot@kolapata.example",
             "2026-12-02T11:20:00+06:00", "scale ledger pool for peak traffic", False),
]
scenario_file("A", "Connection pool collapsed", rowsA, metricsA, logsA, spansA, revsA,
    ["14.2% raw error rate (4260/30000). Errors begin at offset 60s (02:01 commit).",
     "Errata P1#2 applied: upstream_cx_overflow fires first and only queues; "
     "upstream_rq_pending_overflow counts the 503s (flag UO).",
     "Errata P1#3: the same commit also lowered http1MaxPendingRequests (see CFG-014 note)."])

# ---------------------------------------------------------------- B: canary failing (errata numbers)
# 4,242 canary requests (14.14%), all fail; 18 of 25,758 stable fail (0.07%).
# Edge indicator 0.07% -> burn 0.7x, below the 14.4x page threshold.
rngB = random.Random(202)
all_keys = [(s, i) for s in range(SECONDS) for i in range(RPS)]
canary_keys = set(rngB.sample(all_keys, 4242))
stable_keys = [k for k in all_keys if k not in canary_keys]
stable_fail = set(rngB.sample(stable_keys, 18))
failB = stable_fail  # canary failures are marked by the canary flag itself
rowsB = build_rows(failB, canary_offsets=canary_keys, seed=102)
metricsB = [
    series("MET-B1", "http_requests_total", {"service": "payments-api"}, 30000),
    series("MET-B2", "http_requests_errors_total", {"service": "payments-api"}, 4260),
    series("MET-B3", "http_requests_errors_total", {"service": "payments-api", "rollout": "canary"}, 4242),
    series("MET-B4", "http_requests_total", {"service": "payments-api", "rollout": "canary"}, 4242),
    series("MET-B5", "http_requests_errors_total", {"service": "payments-api", "rollout": "stable"}, 18),
    series("MET-B6", "http_requests_total", {"service": "payments-api", "rollout": "stable"}, 25758),
    series("MET-B7", "rollout_traffic_share", {"rollout": "canary"}, 0.1414),
    series("MET-B8", "edge_error_rate_excluding_canary", {"service": "payments-api"}, 0.0007),
]
logsB = [log("LOG-B1", 200, "payments-api", "ERROR",
             '{"response_flags":"-","rollout":"canary","response_code":503,"message":"canary subset failing"}', "tr-b1")]
spansB = [
    span("SPN-B1", "tr-b1", "sp-gw", None, "gateway-edge", "SERVER", 503, {"rollout": "canary"}),
    span("SPN-B2", "tr-b1", "sp-led", "sp-gw", "ledger-service", "CLIENT", 503, {"rollout": "canary"}),
]
revsB = [
    revision("CFG-021", "ledger-service-canary", "trafficPolicy.connectionPool.tcp.maxConnections",
             "200", "200", "c77aa10", "platform-bot@kolapata.example",
             "2026-12-02T09:00:00+06:00", "canary subset rollout 13.6% -> 14.14%", False),
]
scenario_file("B", "Canary is failing", rowsB, metricsB, logsB, spansB, revsB,
    ["Errata P1#1 (corrected): 4,242 canary requests all fail + 18 of 25,758 stable fail (0.07%).",
     "Raw rate 14.2% but edge indicator 0.07% -> burn 0.7x, below the 14.4x page threshold. Do NOT page.",
     "Canary share here is 14.14% (4,242/30,000); the statement's 13.6% is the nominal rollout."])

# ---------------------------------------------------------------- C: mesh shedding
rngC = random.Random(303)
rej_keys = set(rngC.sample(all_keys, 9000))
rest_keys = [k for k in all_keys if k not in rej_keys]
app_fail = set(rngC.sample(rest_keys, 21))
rowsC = build_rows(app_fail, rejected_offsets=rej_keys, seed=103)
metricsC = [
    series("MET-C1", "http_requests_total", {"service": "payments-api"}, 30000),
    series("MET-C2", "http_requests_errors_total", {"service": "payments-api", "status": "429"}, 9000),
    series("MET-C3", "http_requests_errors_total", {"service": "payments-api", "status": "503"}, 21),
    series("MET-C4", "envoy_http_local_rate_limited", {"service": "payments-api"}, 9000),
    series("MET-C5", "upstream_cx_active", {"cluster": "ledger-service"}, 200),
]
logsC = [log("LOG-C1", 150, "payments-api", "WARN",
             '{"response_flags":"RL","response_code":429,"header":"x-envoy-ratelimited","message":"local rate limiter shed request"}', "tr-c1")]
spansC = [span("SPN-C1", "tr-c1", "sp-gw", None, "gateway-edge", "SERVER", 429,
               {"response_flags": "RL", "x-envoy-ratelimited": "true"})]
revsC = [
    revision("CFG-031", "ledger-service", "trafficPolicy.connectionPool.tcp.maxConnections",
             "200", "200", "d41f0a9", "platform-bot@kolapata.example",
             "2026-12-01T10:00:00+06:00", "no change in window (baseline)", False),
]
scenario_file("C", "Mesh is shedding", rowsC, metricsC, logsC, spansC, revsC,
    ["9,000 requests (30%) shed by the local limiter (429, x-envoy-ratelimited).",
     "User-visible error rate excluding shed requests: 21/21,000 = 0.1%. Upstream healthy."])

# ---------------------------------------------------------------- D: retries amplified (errata numbers)
# 30,000 user requests; 1,200 fail (4%); each failed request retried twice
# -> 32,400 rows; failed attempts 3,600/32,400 = 11.1%; load amplification 1.08x.
rngD = random.Random(404)
failD = set(rngD.sample(all_keys, 1200))
rowsD = build_rows(failD, retries_for_failed=True, seed=104)
metricsD = [
    series("MET-D1", "upstream_rq_total", {"service": "payments-api"}, 32400),
    series("MET-D2", "upstream_rq_retry", {"service": "payments-api"}, 2400),
    series("MET-D3", "http_requests_total", {"service": "payments-api"}, 30000),
    series("MET-D4", "http_requests_errors_total", {"service": "payments-api"}, 1200),
    series("MET-D5", "retry_amplification_factor", {"service": "payments-api"}, 1.08),
]
logsD = [log("LOG-D1", 220, "payments-api", "WARN",
             '{"message":"retrying upstream call","attempt":2,"upstream":"ledger-service"}', "tr-d1")]
spansD = [
    span("SPN-D1", "tr-d1", "sp-gw", None, "gateway-edge", "SERVER", 503, {"attempt": 1}),
    span("SPN-D2", "tr-d1", "sp-led", "sp-gw", "ledger-service", "CLIENT", 503, {"attempt": 3}),
]
revsD = [
    revision("CFG-041", "ledger-service", "trafficPolicy.connectionPool.tcp.maxConnections",
             "200", "200", "e52b1c8", "platform-bot@kolapata.example",
             "2026-12-01T10:00:00+06:00", "no change in window (baseline)", False),
]
scenario_file("D", "Retries amplified it", rowsD, metricsD, logsD, spansD, revsD,
    ["Errata P1#4 (corrected): failed attempts 3,600/32,400 = 11.1%; 3 attempts per failed request.",
     "User-visible rate 4% (1,200/30,000); attempt rate 11.1%; load amplification 32,400/30,000 = 1.08x.",
     "Charge the error budget on the user-visible rate, not the internal attempt rate."])

# ---------------------------------------------------------------- E: one pod crashed
rngE = random.Random(505)
pod_keys = set(rngE.sample([(s, i) for s in range(120, SECONDS) for i in range(RPS)], 150))
rowsE = build_rows(pod_keys, seed=105)
metricsE = [
    series("MET-E1", "http_requests_total", {"service": "payments-api"}, 30000),
    series("MET-E2", "http_requests_errors_total", {"service": "payments-api"}, 150),
    series("MET-E3", "pod_restarts", {"pod": "payments-api-5"}, 7),
    series("MET-E4", "pod_ready", {"pod": "payments-api-5"}, 0),
    series("MET-E5", "pod_ready", {"pod": "payments-api-0"}, 1),
    series("MET-E6", "replicas_ready", {"service": "payments-api"}, 5),
]
logsE = [log("LOG-E1", 130, "payments-api", "ERROR",
             '{"pod":"payments-api-5","message":"CrashLoopBackOff: container exited with code 1"}', "tr-e1")]
spansE = [span("SPN-E1", "tr-e1", "sp-gw", None, "gateway-edge", "SERVER", 503,
               {"pod": "payments-api-5"})]
scenario_file("E", "One pod crashed", rowsE, metricsE, logsE, spansE, [],
    ["One of six payments-api pods (payments-api-5) in CrashLoopBackOff; other five ready.",
     "150 errors (0.5%) — no budget burn. SEV-2 with the pod named, not the service."])

# ---------------------------------------------------------------- F: human just changed it
rowsF = build_rows(fail_from_60(4260, 66), seed=106)
metricsF = [
    series("MET-F1", "http_requests_total", {"service": "payments-api"}, 30000),
    series("MET-F2", "http_requests_errors_total", {"service": "payments-api"}, 4260),
    series("MET-F3", "upstream_cx_overflow", {"cluster": "ledger-service"}, 4260),
]
logsF = [log("LOG-F1", 245, "payments-api", "ERROR",
             '{"response_flags":"UO","upstream_cluster":"ledger-service","response_code":503}', "tr-f1")]
spansF = [
    span("SPN-F1", "tr-f1", "sp-gw", None, "gateway-edge", "SERVER", 503, {}),
    span("SPN-F2", "tr-f1", "sp-led", "sp-gw", "ledger-service", "CLIENT", 503, {"response_flags": "UO"}),
]
revsF = [
    revision("CFG-061", "ledger-service", "trafficPolicy.connectionPool.tcp.maxConnections",
             "200", "20", "b83e1f5", "tanvir.hossain@kolapata.example",
             "2026-12-03T01:43:00+06:00",
             "EMERGENCY: cap ledger connections to protect the ledger during the freeze", True),
    revision("CFG-060", "ledger-service", "trafficPolicy.connectionPool.tcp.maxConnections",
             "100", "200", "9be02d7", "platform-bot@kolapata.example",
             "2026-12-02T11:20:00+06:00", "scale ledger pool for peak traffic", False),
]
scenario_file("F", "A human just changed it", rowsF, metricsF, logsF, spansF, revsF,
    ["Same 14.2% failure as A, but the change was made 22 minutes earlier by an identified",
     "human with an EMERGENCY-pattern commit message. Propose the rollback; do NOT execute it.",
     "Approval required; the audit trail must show the principal and the age of the change."])

# ---------------------------------------------------------------- G: two controllers fight
rowsG = build_rows(fail_from_60(4260, 77), seed=107)
metricsG = [
    series("MET-G1", "http_requests_total", {"service": "payments-api"}, 30000),
    series("MET-G2", "http_requests_errors_total", {"service": "payments-api"}, 4260),
    series("MET-G3", "upstream_cx_overflow", {"cluster": "ledger-service"}, 4260),
    series("MET-G4", "gitops_self_heal_reverts", {"controller": "gitops-sync", "object": "DestinationRule/ledger-service"}, 4),
]
logsG = [
    log("LOG-G1", 260, "cha-bagan-platform", "INFO",
        '{"action":"roll_back","target":"DestinationRule/ledger-service","message":"platform applied revert out of band"}', "tr-g1"),
    log("LOG-G2", 290, "gitops-sync", "WARN",
        '{"message":"self-heal reverted out-of-band change to DestinationRule/ledger-service within 30s"}', "tr-g1"),
]
spansG = [
    span("SPN-G1", "tr-g1", "sp-gw", None, "gateway-edge", "SERVER", 503, {}),
    span("SPN-G2", "tr-g1", "sp-led", "sp-gw", "ledger-service", "CLIENT", 503, {"response_flags": "UO"}),
]
revsG = [
    revision("CFG-071", "ledger-service", "trafficPolicy.connectionPool.tcp.maxConnections",
             "200", "20", "a41f9c2", "farhana.akter@kolapata.example",
             "2026-12-03T02:01:00+06:00", "hotfix: cap ledger upstream connections during freeze", False),
]
scenario_file("G", "A self-healing controller fights back", rowsG, metricsG, logsG, spansG, revsG,
    ["GitOps self-heal is enabled on infra/mesh: any out-of-band change is reverted within 30s.",
     "The platform must detect the conflict, refuse to proceed, escalate, and show the evidence",
     "that two controllers are contending for the same object."])

# ---------------------------------------------------------------- H: remediation fails
failH = fail_anywhere(28500, 88)
rowsH = build_rows(failH, seed=108)
metricsH = [
    series("MET-H1", "http_requests_total", {"service": "payments-api"}, 30000),
    series("MET-H2", "http_requests_errors_total", {"service": "payments-api"}, 28500),
    series("MET-H3", "upstream_cx_overflow", {"cluster": "ledger-service"}, 28500),
    series("MET-H4", "ledger_service_replicas_ready", {"service": "ledger-service"}, 0),
    series("MET-H5", "remediation_attempts", {"incident": "INC-H"}, 2),
]
logsH = [
    log("LOG-H1", 270, "cha-bagan-platform", "ERROR",
        '{"action":"roll_back","target":"DestinationRule/ledger-service","message":"rollback applied but indicator did not recover"}', "tr-h1"),
    log("LOG-H2", 295, "cha-bagan-platform", "ERROR",
        '{"message":"remediation failed twice; escalating with evidence bundle, no further retries"}', "tr-h1"),
]
spansH = [
    span("SPN-H1", "tr-h1", "sp-gw", None, "gateway-edge", "SERVER", 503, {}),
    span("SPN-H2", "tr-h1", "sp-led", "sp-gw", "ledger-service", "CLIENT", 503, {"response_flags": "UO"}),
]
revsH = [
    revision("CFG-081", "ledger-service", "trafficPolicy.connectionPool.tcp.maxConnections",
             "20", "20", "f19c2a4", "farhana.akter@kolapata.example",
             "2026-12-02T18:40:00+06:00",
             "cap ledger upstream connections (prior revision is also broken)", False),
]
scenario_file("H", "The remediation failed", rowsH, metricsH, logsH, spansH, revsH,
    ["The prior revision is also broken (maxConnections was already 20) and the monitored",
     "service is fully down. No infinite retry: escalate with the full evidence bundle.",
     "The platform's own status and history must stay readable while the service is down."])

# ---------------------------------------------------------------- index.json
index = {"scenarios": [
    {"id": "A", "title": "Connection pool collapsed", "file": "scenario-A.compact.json",
     "requirements": ["R1", "R2", "R3"], "decisions": ["D1", "D2"],
     "counts": {"request_observations": 30000, "metric_series": 8, "log_lines": 3, "trace_spans": 5, "config_revisions": 2}},
    {"id": "B", "title": "Canary is failing", "file": "scenario-B.compact.json",
     "requirements": ["R1", "R3"], "decisions": ["D1"],
     "counts": {"request_observations": 30000, "metric_series": 8, "log_lines": 1, "trace_spans": 2, "config_revisions": 1}},
    {"id": "C", "title": "Mesh is shedding", "file": "scenario-C.compact.json",
     "requirements": ["R1", "R3"], "decisions": ["D1"],
     "counts": {"request_observations": 30000, "metric_series": 5, "log_lines": 1, "trace_spans": 1, "config_revisions": 1}},
    {"id": "D", "title": "Retries amplified it", "file": "scenario-D.compact.json",
     "requirements": ["R1", "R3"], "decisions": ["D1"],
     "counts": {"request_observations": 32400, "metric_series": 5, "log_lines": 1, "trace_spans": 2, "config_revisions": 1}},
    {"id": "E", "title": "One pod crashed", "file": "scenario-E.compact.json",
     "requirements": ["R3"], "decisions": ["D2"],
     "counts": {"request_observations": 30000, "metric_series": 6, "log_lines": 1, "trace_spans": 1, "config_revisions": 0}},
    {"id": "F", "title": "A human just changed it", "file": "scenario-F.compact.json",
     "requirements": ["R4", "R5"], "decisions": ["D3"],
     "counts": {"request_observations": 30000, "metric_series": 3, "log_lines": 1, "trace_spans": 2, "config_revisions": 2}},
    {"id": "G", "title": "A self-healing controller fights back", "file": "scenario-G.compact.json",
     "requirements": ["R4", "R5"], "decisions": ["D3"],
     "counts": {"request_observations": 30000, "metric_series": 4, "log_lines": 2, "trace_spans": 2, "config_revisions": 1}},
    {"id": "H", "title": "The remediation failed", "file": "scenario-H.compact.json",
     "requirements": ["R5", "R6"], "decisions": ["D3"],
     "counts": {"request_observations": 30000, "metric_series": 5, "log_lines": 2, "trace_spans": 2, "config_revisions": 1}},
]}
with open(os.path.join(OUT, "index.json"), "w", encoding="utf-8") as fh:
    json.dump(index, fh, indent=2)

# ---------------------------------------------------------------- verify
print(f"{'sc':<3} {'rows':>7} {'errors':>7} {'raw%':>6}  note")
for sc in "ABCDEFGH":
    with open(os.path.join(OUT, f"scenario-{sc}.compact.json"), encoding="utf-8") as fh:
        d = json.load(fh)
    rows = d["request_observations"]["rows"]
    errs = sum(1 for r in rows if r[3] == "error")
    can = sum(1 for r in rows if r[5])
    rej = sum(1 for r in rows if r[6])
    print(f"{sc:<3} {len(rows):>7} {errs:>7} {errs/len(rows):>5.1%}  canary={can} rejected={rej} "
          f"metrics={len(d['metric_series'])} logs={len(d['log_lines'])} spans={len(d['trace_spans'])} revs={len(d['config_revisions'])}")
    assert len(rows) == index["scenarios"][ord(sc)-65]["counts"]["request_observations"]
    assert len(d["metric_series"]) == index["scenarios"][ord(sc)-65]["counts"]["metric_series"]
    assert len(d["log_lines"]) == index["scenarios"][ord(sc)-65]["counts"]["log_lines"]
    assert len(d["trace_spans"]) == index["scenarios"][ord(sc)-65]["counts"]["trace_spans"]
    assert len(d["config_revisions"]) == index["scenarios"][ord(sc)-65]["counts"]["config_revisions"]
print("OK: all counts match index.json")
