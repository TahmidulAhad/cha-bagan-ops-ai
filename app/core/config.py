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
class PlatformConfig:
    slo: SloConfig
    exclusions: ExclusionConfig = field(default_factory=ExclusionConfig)
    tiers: tuple[Tier, ...] = ()
    long_window_prior: str = "clean"
    long_window_note: str = ""
    page_rule: str = "long_and_short"
