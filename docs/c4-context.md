# C4 — Context diagram (CHA-BAGAN OPS AI)

The platform, its users, and the world it watches. Render with any
Mermaid renderer (mermaid.live, the Mermaid CLI, or a Markdown
previewer).

```mermaid
C4Context
    title CHA-BAGAN OPS AI — System Context

    Person(oncall, "On-call engineer", "Receives pages, approves reverts, closes incidents")
    Person(operator, "Platform operator", "Runs the demo, sets autonomy, presses the kill switch")
    Person(judge, "Judging panel", "Checkpoint review, code freeze, 3-minute demo + Q&A")

    System(cha_bagan, "CHA-BAGAN OPS AI", "Agentic AI incident commander for Kolapata Pay: observes the edge SLI, attributes the cause, decides, remediates through Git, verifies, learns")

    System_Ext(kolapata, "Kolapata Pay", "Fictional payments platform: gateway-edge, payments-api, ledger-service, kyc-service, fx-rates-service, settlement + notification services")
    System_Ext(mesh, "Service mesh + GitOps", "Istio DestinationRules / VirtualServices in Git (infra/mesh); a sync controller applies them, self-heal mode on")
    System_Ext(git, "Git", "Config history: the change events the platform attributes against")
    System_Ext(gemini, "Gemini (Google AI Studio)", "Optional LLM reasoning adapter; free tier, Gemini Flash. Key in .env, never in the repo")

    Rel(oncall, cha_bagan, "Approves / rejects / escalates plans and revert PRs")
    Rel(operator, cha_bagan, "Runs scenarios, sets autonomy, kill switch")
    Rel(judge, cha_bagan, "Reviews repo, watches the live demo")
    Rel(cha_bagan, kolapata, "Reads metrics, logs, traces at the edge (read-only)")
    Rel(cha_bagan, mesh, "Reads mesh objects; never writes them out-of-band")
    Rel(cha_bagan, git, "Opens revert PRs through the R11 saga")
    Rel(cha_bagan, gemini, "Proposes the next tool call (guardrailed; rules adapter is the fallback)")
```
