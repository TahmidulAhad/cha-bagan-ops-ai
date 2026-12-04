"""Adapter: read config.yaml into the core's PlatformConfig.

This is the ONLY place that knows about YAML. The core receives plain
dataclasses, so the config format can change without touching the core.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from ..core.config import (
    AgentApprovals,
    AgentBudgets,
    AgentConfig,
    AlertRule,
    AlertsConfig,
    AutonomyConfig,
    ExclusionConfig,
    LadderLevel,
    LbConfig,
    OwnSloConfig,
    PlatformConfig,
    ReasoningConfig,
    ReasoningLlmConfig,
    RemediationConfig,
    SafetyConfig,
    SelfHealController,
    Slo72Config,
    SloConfig,
    TelemetryConfig,
    Tier,
    TimezoneConfig,
    VerifyConfig,
)


class ConfigError(ValueError):
    """Raised when config.yaml is missing a value or has a bad one."""


def _lb_upstream(value) -> str:
    """One lb upstream as "host:port" — config.yaml writes them as
    {host, port} mappings, config/lb.yaml as plain strings."""
    if isinstance(value, dict):
        return f"{value.get('host', '127.0.0.1')}:{value.get('port', 8001)}"
    return str(value)


def load_config(path: str | Path) -> PlatformConfig:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"config file not found: {path}")
    with path.open(encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    try:
        slo_raw = raw["slo"]
        slo = SloConfig(
            service=str(slo_raw["service"]),
            objective=float(slo_raw["objective"]),
            budget_window_days=int(slo_raw["budget_window_days"]),
            request_rate_per_second=float(slo_raw["request_rate_per_second"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ConfigError(f"config.yaml: bad or missing 'slo' section: {exc}") from exc
    if not 0.0 < slo.objective < 1.0:
        raise ConfigError(
            f"config.yaml: slo.objective must be between 0 and 1, got {slo.objective}"
        )

    excl_raw = raw.get("exclusions", {})
    exclusions = ExclusionConfig(
        canary=bool(excl_raw.get("canary", True)),
        mesh_rate_limited=bool(excl_raw.get("mesh_rate_limited", True)),
        retried_attempts=bool(excl_raw.get("retried_attempts", True)),
    )

    tiers = []
    for item in raw.get("burn_rate", {}).get("tiers", []):
        try:
            tiers.append(
                Tier(
                    name=str(item["name"]),
                    long_window=str(item["long_window"]),
                    short_window=str(item["short_window"]),
                    threshold=float(item["threshold"]),
                    burns_budget_in=str(item.get("burns_budget_in", "")),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigError(f"config.yaml: bad burn_rate tier {item!r}: {exc}") from exc
    if not tiers:
        raise ConfigError("config.yaml: burn_rate.tiers must list at least one tier")

    long_raw = raw.get("long_window_assumption", {})

    rem_raw = raw.get("remediation", {})
    ladder = []
    for item in rem_raw.get("ladder", []):
        try:
            ladder.append(
                LadderLevel(
                    level=str(item["level"]),
                    label=str(item.get("label", item["level"])),
                    idempotency=str(item.get("idempotency", "idempotent")),
                    reversibility=str(item.get("reversibility", "reversible")),
                    blast_radius=str(item.get("blast_radius", "route")),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigError(
                f"config.yaml: bad remediation ladder entry {item!r}: {exc}"
            ) from exc
    remediation = RemediationConfig(
        sync_window_minutes=int(rem_raw.get("sync_window_minutes", 5)),
        autonomy_level=str(rem_raw.get("autonomy_level", "L2")),
        max_failed_verifications=int(rem_raw.get("max_failed_verifications", 2)),
        ladder=tuple(ladder),
    )

    safety_raw = raw.get("safety", {})
    controllers = []
    for item in safety_raw.get("self_heal_controllers", []):
        try:
            controllers.append(
                SelfHealController(
                    name=str(item["name"]),
                    path=str(item["path"]),
                    self_heal=bool(item.get("self_heal", True)),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigError(
                f"config.yaml: bad safety.self_heal_controllers entry {item!r}: {exc}"
            ) from exc
    safety = SafetyConfig(
        human_change_hold_minutes=int(
            safety_raw.get("human_change_hold_minutes", 30)
        ),
        emergency_pattern=str(
            safety_raw.get("emergency_pattern", "^EMERGENCY-")
        ),
        self_heal_controllers=tuple(controllers),
    )

    tz_raw = raw.get("timezone", {})
    timezone = TimezoneConfig(
        store=str(tz_raw.get("store", "UTC")),
        display=str(tz_raw.get("display", "+06:00")),
    )

    tel_raw = raw.get("telemetry", {}).get("collector", {})
    telemetry = TelemetryConfig(
        mode=str(tel_raw.get("mode", "stand-in")),
        config_file=str(tel_raw.get("config_file", "config/otel-collector.yaml")),
        otlp_http_endpoint=str(
            tel_raw.get("otlp_http_endpoint", "http://localhost:4318")
        ),
        memory_limit_mib=int(tel_raw.get("memory_limit_mib", 512)),
        tail_sample_rest_pct=int(tel_raw.get("tail_sample_rest_pct", 10)),
    )
    if telemetry.mode not in ("stand-in", "real"):
        raise ConfigError(
            f"config.yaml: telemetry.collector.mode must be "
            f"'stand-in' or 'real', got {telemetry.mode!r}"
        )

    slo72_raw = raw.get("slo72", {})
    slo72 = Slo72Config(
        latency_threshold_ms=int(slo72_raw.get("latency_threshold_ms", 1000)),
        latency_objective=float(slo72_raw.get("latency_objective", 0.999)),
        budgeting_method=str(slo72_raw.get("budgeting_method", "occurrences")),
        low_traffic_min_requests=int(
            slo72_raw.get("low_traffic_min_requests", 100)
        ),
        merchant_recent_window_minutes=int(
            slo72_raw.get("merchant_recent_window_minutes", 120)
        ),
    )
    if slo72.budgeting_method not in ("occurrences", "timeslices"):
        raise ConfigError(
            "config.yaml: slo72.budgeting_method must be 'occurrences' "
            f"or 'timeslices', got {slo72.budgeting_method!r}"
        )

    verify_raw = raw.get("verify", {})
    verify = VerifyConfig(
        hold_minutes=int(verify_raw.get("hold_minutes", 15)),
    )

    own_raw = raw.get("own_slo", {})
    own_slo = OwnSloConfig(
        decision_latency_p95_seconds=int(
            own_raw.get("decision_latency_p95_seconds", 300)
        ),
        heartbeat_interval_seconds=int(
            own_raw.get("heartbeat_interval_seconds", 60)
        ),
        deadman_max_gap_seconds=int(
            own_raw.get("deadman_max_gap_seconds", 180)
        ),
        availability_objective=float(
            own_raw.get("availability_objective", 0.999)
        ),
        min_decision_samples=int(own_raw.get("min_decision_samples", 3)),
    )

    def _alert_rule(key: str, default_id: str, default_name: str) -> AlertRule:
        item = (raw.get("alerts", {}) or {}).get(key, {}) or {}
        return AlertRule(
            id=str(item.get("id", default_id)),
            name=str(item.get("name", default_name)),
            observation_window=str(item.get("observation_window", "1h")),
            recovery_window=str(item.get("recovery_window", "1h")),
            worker_stall_seconds=int(item.get("worker_stall_seconds", 300)),
            queue_age_threshold_seconds=int(
                item.get("queue_age_threshold_seconds", 600)
            ),
        )

    alerts = AlertsConfig(
        page_burn=_alert_rule(
            "page_burn",
            "page-burn-threshold",
            "Indicator crosses the page burn threshold",
        ),
        worker_stall=_alert_rule(
            "worker_stall",
            "worker-stall-queue-age",
            "Worker stalls or action queue age exceeds threshold",
        ),
        self_heal_revert=_alert_rule(
            "self_heal_revert",
            "self-heal-revert",
            "A self-healing controller reverts a platform action",
        ),
    )

    # R15/R16: the bounded agent (Section 20 + agent.example.yaml).
    # Budgets and autonomy are enforced by code, never by a prompt.
    agent_raw = raw.get("agent", {}) or {}
    reasoning_raw = agent_raw.get("reasoning", {}) or {}
    llm_raw = reasoning_raw.get("llm", {}) or {}
    reasoning = ReasoningConfig(
        adapter=str(reasoning_raw.get("adapter", "rules")),
        llm=ReasoningLlmConfig(
            provider=str(llm_raw.get("provider", "gemini")),
            model=str(llm_raw.get("model", "gemini-2.5-flash")),
            endpoint=str(
                llm_raw.get(
                    "endpoint",
                    "https://generativelanguage.googleapis.com/v1beta",
                )
            ),
            timeout_seconds=int(llm_raw.get("timeout_seconds", 30)),
        ),
    )
    if reasoning.adapter not in ("rules", "llm", "fault"):
        raise ConfigError(
            "config.yaml: agent.reasoning.adapter must be 'rules', "
            f"'llm' or 'fault', got {reasoning.adapter!r}"
        )
    autonomy_raw = agent_raw.get("autonomy", {}) or {}
    per_action = {
        str(k): str(v)
        for k, v in (autonomy_raw.get("per_action", {}) or {}).items()
    }
    autonomy = AutonomyConfig(
        default=str(autonomy_raw.get("default", "L1")),
        per_action=per_action,
        kill_switch=bool(autonomy_raw.get("kill_switch", False)),
    )
    if autonomy.default not in ("L0", "L1", "L2", "L3"):
        raise ConfigError(
            "config.yaml: agent.autonomy.default must be L0–L3, got "
            f"{autonomy.default!r}"
        )
    budgets_raw = agent_raw.get("budgets", {}) or {}
    budgets = AgentBudgets(
        max_agent_steps=int(budgets_raw.get("max_agent_steps", 12)),
        max_tool_calls=int(budgets_raw.get("max_tool_calls", 30)),
        max_tokens=int(budgets_raw.get("max_tokens", 60000)),
        max_wall_clock_seconds=int(
            budgets_raw.get("max_wall_clock_seconds", 300)
        ),
        max_identical_plans=int(budgets_raw.get("max_identical_plans", 2)),
        max_actions_per_hour=int(budgets_raw.get("max_actions_per_hour", 3)),
    )
    approvals_raw = agent_raw.get("approvals", {}) or {}
    approvals = AgentApprovals(
        timeout_minutes=int(approvals_raw.get("timeout_minutes", 10)),
        on_timeout=str(approvals_raw.get("on_timeout", "escalate")),
    )
    if approvals.on_timeout != "escalate":
        raise ConfigError(
            "config.yaml: agent.approvals.on_timeout must be "
            "'escalate' — an approval timeout never auto-approves"
        )
    agent = AgentConfig(
        reasoning=reasoning,
        autonomy=autonomy,
        budgets=budgets,
        approvals=approvals,
    )

    # R17: the load balancer in front of the API instances. The
    # mode must be "nginx" (real template) or "stand-in" (the
    # stdlib reverse proxy) — it is reported honestly, never
    # presented as the other one.
    lb_raw = raw.get("lb", {}) or {}
    lb_mode = str(lb_raw.get("mode", "stand-in"))
    if lb_mode not in ("nginx", "stand-in"):
        raise ConfigError(
            "config.yaml: lb.mode must be 'nginx' or 'stand-in', got "
            f"{lb_mode!r}"
        )
    lb = LbConfig(
        mode=lb_mode,
        listen=int(lb_raw.get("listen", lb_raw.get("listen_port", 8080))),
        health_check_seconds=int(
            lb_raw.get(
                "health_check_seconds",
                lb_raw.get("health_check_interval_seconds", 5),
            )
        ),
        max_fails=int(lb_raw.get("max_fails", 2)),
        fail_timeout_seconds=int(lb_raw.get("fail_timeout_seconds", 10)),
        upstreams=tuple(
            _lb_upstream(u)
            for u in (
                lb_raw.get("upstreams")
                or ["127.0.0.1:8001", "127.0.0.1:8002"]
            )
        ),
    )

    return PlatformConfig(
        slo=slo,
        exclusions=exclusions,
        tiers=tuple(tiers),
        long_window_prior=str(long_raw.get("prior", "clean")),
        long_window_note=str(long_raw.get("note", "")),
        page_rule=str(raw.get("page_decision", {}).get("rule", "long_and_short")),
        remediation=remediation,
        safety=safety,
        timezone=timezone,
        telemetry=telemetry,
        slo72=slo72,
        verify=verify,
        own_slo=own_slo,
        alerts=alerts,
        agent=agent,
        lb=lb,
    )
