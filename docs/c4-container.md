# C4 — Container diagram (CHA-BAGAN OPS AI)

The deployable pieces. In this VM the load balancer and the
Collector are stand-ins (labelled as such); on the laptop with
Docker the real nginx template (config/nginx.conf) and the real
OTel Collector run against the same ports. Render with any
Mermaid renderer.

```mermaid
C4Container
    title CHA-BAGAN OPS AI — Containers

    Person(operator, "Operator", "Runs the demo, sets autonomy, kill switch")

    System_Boundary(platform, "CHA-BAGAN OPS AI") {
        Container(lb, "Load balancer", "nginx template (config/nginx.conf) or stdlib stand-in (scripts/lb.py)", "Round-robin 8001/8002; passive health checks; retries the other instance on 502/503; /healthz")
        Container(api1, "API instance 1", "Python 3.12 + FastAPI, :8001", "Thin HTTP layer; all decisions live in the core")
        Container(api2, "API instance 2", "Python 3.12 + FastAPI, :8002", "Same code, same shared store; /ready reflects dependency state")
        Container(worker, "Worker", "Python, scripts/worker.py", "Heartbeat every 60 s (dead-man's switch); outbox drain on Collector recovery")
        ContainerDb(store, "Shared store", "SQLite (WAL) + outbox", "Incidents, history, executions, agent runs + trajectories, telemetry backends; one file shared by both instances and the worker")
        Container(collector, "OTel Collector", "Real (Docker) or stand-in pipeline", "OTLP + Prometheus receivers; memory_limiter / batch / resource / transform / tail_sampling; degraded mode labels itself")
        Container(ui, "Demo UI", "Plain HTML/JS served by the API", "Scenarios, SLI, attribution, plan, agent trajectory")
    }

    System_Boundary(core, "Domain core (app/core, pure stdlib)") {
        Container(agent, "Bounded agent", "app/core/agent.py", "Typed tools only; budgets; kill switch; full trajectory")
        Container(guardrails, "Guardrails", "app/core/guardrails.py", "Input / tool / output / policy / budget — code outside the model")
        Container(remediate, "Remediation + safety gate", "app/core/remediate.py", "Ladder, 8-guard chain, idempotent execution")
        Container(saga, "Revert saga", "app/core/saga.py", "Git-as-Saga: safety chain → PR → approval → sync → verify")
    }

    System_Ext(gemini, "Gemini (Google AI Studio)", "Optional LLM reasoning adapter")
    System_Ext(git, "Git", "Config history + revert PRs")

    Rel(operator, lb, "Uses the demo UI and API through :8080")
    Rel(lb, api1, "Proxies, retries on failure")
    Rel(lb, api2, "Proxies, retries on failure")
    Rel(api1, store, "Reads/writes (WAL)")
    Rel(api2, store, "Reads/writes (WAL)")
    Rel(worker, store, "Heartbeat + outbox drain")
    Rel(api1, collector, "Ingests telemetry into the backends")
    Rel(api2, collector, "Ingests telemetry into the backends")
    Rel(api1, agent, "Runs agent loops through the tools")
    Rel(agent, guardrails, "Every proposal validated before execution")
    Rel(agent, remediate, "Plans and actions go through the safety gate")
    Rel(agent, saga, "Reverts go through Git as a Saga")
    Rel(api1, gemini, "LLM adapter proposes tool calls (key from env)")
    Rel(api1, git, "Revert PRs")
```
