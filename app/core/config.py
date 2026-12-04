"""Domain configuration model. Pure Python standard library only.

The YAML file is parsed by an adapter (``app.adapters.config_loader``)
and validated into these dataclasses. The core only ever sees this model,
so changing the config format never touches the core, and changing a
config value never needs a code change.

No framework, database, HTTP or LLM import is allowed in this package.
See tests/test_architecture.py, which enforces the boundary.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_DURATION_RE = re.compile(r"^(\d+)([smhd])$")
_DURATION_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(text: str) -> int:
    """Parse "5m" / "1h" / "1d" / "30s" into seconds.

    Raises ValueError on anything else, so a typo in config.yaml fails
    loudly at startup instead of silently changing a window.
    """
    match = _DURATION_RE.match(str(text).strip())
    if not match:
        raise ValueError(f"bad duration {text!r}: expected e.g. '5m', '1h', '1d'")
    amount, unit = match.groups()
    return int(amount) * _DURATION_SECONDS[unit]


@dataclass(frozen=True)
class Tier:
    """One rung of the multi-window burn-rate ladder (R1)."""

    name: str
    long_window: str
    short_window: str
    threshold: float
    burns_budget_in: str = ""

    @property
    def long_window_seconds(self) -> int:
        return parse_duration(self.long_window)

    @property
    def short_window_seconds(self) -> int:
        return parse_duration(self.short_window)


@dataclass(frozen=True)
class SloConfig:
    service: str
    objective: float  # e.g. 0.999 for 99.9%
    budget_window_days: int
    request_rate_per_second: float

    @property
    def allowed_error_rate(self) -> float:
        """The error rate the objective permits, e.g. 0.001 for 99.9%."""
        return 1.0 - self.objective


@dataclass(frozen=True)
class ExclusionConfig:
    canary: bool = True
    mesh_rate_limited: bool = True
    retried_attempts: bool = True


@dataclass(frozen=True)
class LadderLevel:
    """One rung of the R4 recovery ladder, with its safety
    classification (idempotency, reversibility, blast radius)."""

    level: str
    label: str
    idempotency: str = "idempotent"  # idempotent | non-idempotent | irreversible
    reversibility: str = "reversible"  # reversible | irreversible
    blast_radius: str = "route"  # request | pod | route | object | service | platform


@dataclass(frozen=True)
class SelfHealController:
    """One GitOps controller in the platform's standing registry
    (safety.self_heal_controllers). The gate fires only when a
    controller from this registry is ACTIVE on the target object in
    the incident's own context."""

    name: str
    path: str
    self_heal: bool = True


@dataclass(frozen=True)
class SafetyConfig:
    """R4 safety gate knobs, aligned with the official
    starter/config/slo.example.yaml."""

    human_change_hold_minutes: int = 30
    emergency_pattern: str = "^EMERGENCY-"
    self_heal_controllers: tuple[SelfHealController, ...] = ()


@dataclass(frozen=True)
class TimezoneConfig:
    """Timestamps are stored in UTC and displayed in +06:00."""

    store: str = "UTC"
    display: str = "+06:00"


@dataclass(frozen=True)
class RemediationConfig:
    """R4–R6 policy: the ladder the safety gate guards."""

    sync_window_minutes: int = 5
    autonomy_level: str = "L2"  # L0 observe | L1 suggest | L2 act with approval | L3 act within guardrails
    max_failed_verifications: int = 2
    ladder: tuple[LadderLevel, ...] = ()

    def level(self, name: str) -> LadderLevel | None:
        for item in self.ladder:
            if item.level == name:
                return item
        return None


@dataclass(frozen=True)
class TelemetryConfig:
    """R7 Collect: how telemetry reaches the platform.

    mode "real" talks OTLP/HTTP to a running Collector (the docker
    stack in pset_final/stack/); mode "stand-in" runs the same
    pipeline stages in-process because this VM has no docker.
    The mode is always reported honestly by GET /telemetry/status —
    a stand-in is never presented as a real Collector.
    """

    mode: str = "stand-in"  # stand-in | real
    config_file: str = "config/otel-collector.yaml"
    otlp_http_endpoint: str = "http://localhost:4318"
    memory_limit_mib: int = 512
    tail_sample_rest_pct: int = 10


@dataclass(frozen=True)
class Slo72Config:
    """R8 Observe: 72-hour SLO evaluation knobs (Section 18)."""

    latency_threshold_ms: int = 1000  # p99 above this = latency SLI fires
    latency_objective: float = 0.999  # share of requests within threshold
    budgeting_method: str = "occurrences"  # occurrences | timeslices
    low_traffic_min_requests: int = 100  # below this in a window: guard, no page
    merchant_recent_window_minutes: int = 120  # per-merchant "recent" window


@dataclass(frozen=True)
class VerifyConfig:
    """R12 Verify: cause-removed and symptom-resolved are two
    separate checks, with a hold period between them."""

    hold_minutes: int = 15  # minutes to observe after the cause is removed before judging the symptom


@dataclass(frozen=True)
class OwnSloConfig:
    """R13 Meta: the platform's own SLO — decision latency p95
    and heartbeat availability, evaluated from its own recorded
    telemetry like any other service."""

    decision_latency_p95_seconds: int = 300
    heartbeat_interval_seconds: int = 60
    deadman_max_gap_seconds: int = 180
    availability_objective: float = 0.999
    min_decision_samples: int = 3


@dataclass(frozen=True)
class AlertRule:
    """One Section 14B alert: a condition, an observation window
    (the condition must hold this long before the alert fires)
    and a recovery window (it must be absent this long before
    the alert clears)."""

    id: str
    name: str
    observation_window: str = "1h"
    recovery_window: str = "1h"
    # Worker-stall alert only: heartbeat older than this is a
    # stalled worker; the oldest queued item older than this is
    # a queue too old.
    worker_stall_seconds: int = 300
    queue_age_threshold_seconds: int = 600

    @property
    def observation_window_seconds(self) -> int:
        return parse_duration(self.observation_window)

    @property
    def recovery_window_seconds(self) -> int:
        return parse_duration(self.recovery_window)


@dataclass(frozen=True)
class AlertsConfig:
    """The three Section 14B alerts (Part II makes them required,
    not stretch)."""

    page_burn: AlertRule = field(
        default_factory=lambda: AlertRule(
            id="page-burn-threshold",
            name="Indicator crosses the page burn threshold",
        )
    )
    worker_stall: AlertRule = field(
        default_factory=lambda: AlertRule(
            id="worker-stall-queue-age",
            name="Worker stalls or action queue age exceeds threshold",
            observation_window="5m",
            recovery_window="5m",
        )
    )
    self_heal_revert: AlertRule = field(
        default_factory=lambda: AlertRule(
            id="self-heal-revert",
            name="A self-healing controller reverts a platform action",
        )
    )


@dataclass(frozen=True)
class ReasoningLlmConfig:
    """The LLM adapter's connection details (R15). The API key is
    NEVER here — it comes from the GEMINI_API_KEY environment
    variable only, read by the adapter at call time."""

    provider: str = "gemini"  # gemini (Google AI Studio, free tier)
    model: str = "gemini-2.5-flash"
    endpoint: str = "https://generativelanguage.googleapis.com/v1beta"
    timeout_seconds: int = 30


@dataclass(frozen=True)
class ReasoningConfig:
    """Which Reasoning adapter drives the agent (R15, Section 19):
    rules (deterministic, always available), llm (Gemini via
    Google AI Studio — needs GEMINI_API_KEY in the environment),
    fault (replays fixtures/agentic/llm-faults.json, scenario R)."""

    adapter: str = "rules"  # rules | llm | fault
    llm: ReasoningLlmConfig = field(default_factory=ReasoningLlmConfig)


@dataclass(frozen=True)
class AutonomyConfig:
    """Autonomy levels (R15, Section 20 + agent.example.yaml).
    L0 observe, L1 suggest, L2 act with approval, L3 act within
    guardrails. The kill switch drops every incident to L0."""

    default: str = "L1"  # L0 | L1 | L2 | L3
    per_action: dict = field(default_factory=dict)
    kill_switch: bool = False


@dataclass(frozen=True)
class AgentBudgets:
    """Per-incident budgets (R15/R16, agent.example.yaml). Any
    breach stops the agent and escalates with the trajectory."""

    max_agent_steps: int = 12
    max_tool_calls: int = 30
    max_tokens: int = 60000
    max_wall_clock_seconds: int = 300
    max_identical_plans: int = 2
    max_actions_per_hour: int = 3  # whole platform


@dataclass(frozen=True)
class AgentApprovals:
    """Approval timeout (R15): a timeout escalates, never
    auto-approves."""

    timeout_minutes: int = 10
    on_timeout: str = "escalate"  # escalate (never auto-approve)


@dataclass(frozen=True)
class LbConfig:
    """R17: the load balancer in front of the API instances —
    mode 'nginx' (the real template, config/nginx.conf) or
    'stand-in' (the stdlib reverse proxy, scripts/lb.py).
    The mode is reported honestly wherever it is surfaced."""

    mode: str = "stand-in"
    listen: int = 8080
    health_check_seconds: int = 5
    max_fails: int = 2
    fail_timeout_seconds: int = 10
    upstreams: tuple[str, ...] = ("127.0.0.1:8001", "127.0.0.1:8002")


@dataclass(frozen=True)
class AgentConfig:
    """R15/R16: the bounded agent's reasoning, autonomy, budgets
    and approval policy — all in configuration, enforced by code."""

    reasoning: ReasoningConfig = field(default_factory=ReasoningConfig)
    autonomy: AutonomyConfig = field(default_factory=AutonomyConfig)
    budgets: AgentBudgets = field(default_factory=AgentBudgets)
    approvals: AgentApprovals = field(default_factory=AgentApprovals)


@dataclass(frozen=True)
class PlatformConfig:
    slo: SloConfig
    exclusions: ExclusionConfig = field(default_factory=ExclusionConfig)
    tiers: tuple[Tier, ...] = ()
    long_window_prior: str = "clean"
    long_window_note: str = ""
    page_rule: str = "long_and_short"
    remediation: RemediationConfig = field(default_factory=RemediationConfig)
    safety: SafetyConfig = field(default_factory=SafetyConfig)
    timezone: TimezoneConfig = field(default_factory=TimezoneConfig)
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)
    slo72: Slo72Config = field(default_factory=Slo72Config)
    verify: VerifyConfig = field(default_factory=VerifyConfig)
    own_slo: OwnSloConfig = field(default_factory=OwnSloConfig)
    alerts: AlertsConfig = field(default_factory=AlertsConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    lb: LbConfig = field(default_factory=LbConfig)
