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
