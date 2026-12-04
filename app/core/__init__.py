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
from .config import (
    ExclusionConfig,
    LadderLevel,
    PlatformConfig,
    RemediationConfig,
    SafetyConfig,
    SelfHealController,
    SloConfig,
    Tier,
    TimezoneConfig,
    parse_duration,
)
from .execute import (
    STATUS_EXECUTED,
    STATUS_REPLAYED,
    STATUS_REFUSED,
    ExecutionResult,
    execute_action,
)
from .incident import (
    EVENT_TYPES,
    Incident,
    closure_allowed,
    transition,
    verify_recovery,
)
from .remediate import (
    PLAN_AUTO,
    PLAN_AWAITING_APPROVAL,
    PLAN_ESCALATE_ONLY,
    PLAN_REFUSED,
    PriorAttempt,
    RemediationAction,
    RemediationPlan,
    build_plan,
    evaluate_gate,
    gate_outcome,
    post_attempt_indicator,
)
from .sli import SliResult, compute_sli

__all__ = [
    "Attribution",
    "BlastResult",
    "ExclusionConfig",
    "ExecutionResult",
    "EVENT_TYPES",
    "Incident",
    "LadderLevel",
    "PlatformConfig",
    "PLAN_AUTO",
    "PLAN_AWAITING_APPROVAL",
    "PLAN_ESCALATE_ONLY",
    "PLAN_REFUSED",
    "PriorAttempt",
    "RemediationAction",
    "RemediationConfig",
    "RemediationPlan",
    "SafetyConfig",
    "SelfHealController",
    "SEV_1",
    "SEV_2",
    "SEV_3",
    "SEV_UNATTRIBUTED",
    "STATUS_ATTRIBUTED",
    "STATUS_EXECUTED",
    "STATUS_NEEDS_REVIEW",
    "STATUS_REPLAYED",
    "STATUS_REFUSED",
    "SliResult",
    "SloConfig",
    "Tier",
    "TimezoneConfig",
    "assess_blast",
    "attribute",
    "budget_consumed_pct",
    "budget_total_failures",
    "build_plan",
    "burn_rate",
    "closure_allowed",
    "compute_sli",
    "evaluate_gate",
    "evaluate_tiers",
    "execute_action",
    "gate_outcome",
    "page_decision",
    "parse_duration",
    "post_attempt_indicator",
    "transition",
    "verify_recovery",
]
