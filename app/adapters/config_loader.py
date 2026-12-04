"""Adapter: read config.yaml into the core's PlatformConfig.

This is the ONLY place that knows about YAML. The core receives plain
dataclasses, so the config format can change without touching the core.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from ..core.config import (
    AlertRule,
    AlertsConfig,
    ExclusionConfig,
    LadderLevel,
    OwnSloConfig,
    PlatformConfig,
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
    )
