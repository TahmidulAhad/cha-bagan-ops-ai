# ADR-004 — The OpenTelemetry Collector is a local stand-in (R7)

- **Status:** Accepted (Phase 4, 4 Dec 2026)
- **Context:** R7 requires a real OpenTelemetry Collector pipeline
  (otlp + prometheus receivers; processors memory_limiter, batch,
  resource, transform, tail_sampling) feeding one backend per signal,
  as specified in `~/workspace/pset_final/stack/otel-collector.yaml`
  and `stack/docker-compose.yml`. The statement accepts local
  stand-ins for infrastructure, and no real Kubernetes / Istio /
  Prometheus is required.
- **Decision:** The Collector runs as an in-process stand-in
  (`app/adapters/otel_collector.py`, class `CollectorPipeline`).
  It parses the real `config/otel-collector.yaml` (a verbatim copy
  of the organiser's file) and implements each stage in order —
  memory_limiter (512 MiB, drop + record when over), resource
  (upsert `deployment.environment`), transform (copy
  `http.status_code` → `http.response.status_code`, so the mixed
  Envoy/SDK attribute names normalise to one key), tail_sampling
  (error traces always kept; the rest kept by a deterministic
  `hash(trace_id) % 100 < 10`), batch, and exporters (one backend
  per signal in SQLite). The pipeline reports its mode as
  `stand-in` on `GET /telemetry/status`; `telemetry.collector.mode`
  in `config.yaml` selects `"stand-in"` or `"real"`.
- **Why a stand-in, not the real Collector:** this VM has no
  Docker (`docker: command not found`, verified 4 Dec 2026), so
  the organiser's `docker-compose.yml` (otel-collector-contrib,
  Prometheus, Loki, Tempo, Grafana) cannot run here. The stand-in
  is the honest local alternative the statement allows.
- **Real mode (for the laptop / judge workstation):** when
  `mode: real`, the pipeline checks the OTLP endpoint with a real
  socket connect and POSTs the ingested spans/logs as OTLP/HTTP
  JSON to `telemetry.collector.otlp_http_endpoint`
  (default `http://localhost:4318`). If the endpoint is
  unreachable it reports `unreachable` and refuses to claim
  success — it never silently pretends the data landed.
- **Degraded mode:** when the Collector is out (simulated by
  `POST /telemetry/collector/outage`, mirroring
  `stack/faults/collector_outage.sh`), the platform sets
  `telemetry_state` to degraded, queues new telemetry in the
  outbox (dedupe keys, no double count), and keeps serving
  stored data with the response labelled `COLLECTOR_DEGRADED`.
  `POST /telemetry/collector/recover` drains the outbox once.
- **Consequences:**
  - The Collector's observable behaviour (config shape, stage
    order, tail-sampling rule, degraded labelling) matches the
    real one, so swapping in the real Collector is a config
    change, not a rewrite.
  - The stand-in is NOT the real Collector and is never labelled
    as one anywhere in the code, API, UI, or docs.
  - On a machine with Docker, run the organiser's stack and set
    `mode: real` to demonstrate the real pipeline end to end.
- **Related:** ADR-001 (fixtures as the source of truth),
  ADR-002 (hexagonal ports), ADR-003 (safety chain).
