"""CHA-BAGAN OPS AI — domain core.

Pure Python standard library only. No framework, database, HTTP or LLM
import is allowed here; tests/test_architecture.py enforces it.
"""

from .attribute import (
    STATUS_ATTRIBUTED,
    STATUS_NEEDS_REVIEW,
    Attribution,
    attribute,
)
from .blast import (
    SEV_1,
    SEV_2,
    SEV_3,
    SEV_UNATTRIBUTED,
    BlastResult,
    assess_blast,
)
from .burn import budget_consumed_pct, budget_total_failures, burn_rate, evaluate_tiers, page_decision
from .config import ExclusionConfig, PlatformConfig, SloConfig, Tier, parse_duration
from .sli import SliResult, compute_sli

__all__ = [
    "Attribution",
    "BlastResult",
    "ExclusionConfig",
    "PlatformConfig",
    "SEV_1",
    "SEV_2",
    "SEV_3",
    "SEV_UNATTRIBUTED",
    "STATUS_ATTRIBUTED",
    "STATUS_NEEDS_REVIEW",
    "SliResult",
    "SloConfig",
    "Tier",
    "assess_blast",
    "attribute",
    "budget_consumed_pct",
    "budget_total_failures",
    "burn_rate",
    "compute_sli",
    "evaluate_tiers",
    "page_decision",
    "parse_duration",
]
