"""Adapter: read config.yaml into the core's PlatformConfig.

This is the ONLY place that knows about YAML. The core receives plain
dataclasses, so the config format can change without touching the core.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from ..core.config import (
    ExclusionConfig,
    LadderLevel,
    PlatformConfig,
    RemediationConfig,
    SafetyConfig,
    SelfHealController,
    SloConfig,
    Tier,
    TimezoneConfig,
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
    )
