"""CHA-BAGAN OPS AI — domain core.

Pure Python standard library only. No framework, database, HTTP or LLM
import is allowed here; tests/test_architecture.py enforces it.
"""

from .burn import budget_consumed_pct, budget_total_failures, burn_rate, evaluate_tiers, page_decision
from .config import ExclusionConfig, PlatformConfig, SloConfig, Tier, parse_duration
from .sli import SliResult, compute_sli

__all__ = [
    "ExclusionConfig",
    "PlatformConfig",
    "SloConfig",
    "Tier",
    "SliResult",
    "budget_consumed_pct",
    "budget_total_failures",
    "burn_rate",
    "compute_sli",
    "evaluate_tiers",
    "page_decision",
    "parse_duration",
]
