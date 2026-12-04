"""Adapter: read config.yaml into the core's PlatformConfig.

This is the ONLY place that knows about YAML. The core receives plain
dataclasses, so the config format can change without touching the core.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from ..core.config import ExclusionConfig, PlatformConfig, SloConfig, Tier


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
    return PlatformConfig(
        slo=slo,
        exclusions=exclusions,
        tiers=tuple(tiers),
        long_window_prior=str(long_raw.get("prior", "clean")),
        long_window_note=str(long_raw.get("note", "")),
        page_rule=str(raw.get("page_decision", {}).get("rule", "long_and_short")),
    )
