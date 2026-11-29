"""Confidence-unification scoring package (spec slice I1+).

Import convention (spec §4.1): top-level form — ``from scoring.unified_score
import ...`` with ``src/forex_bot/`` on ``sys.path``, mirroring
``confidence/__init__.py``.  Nothing under this package may import from
``tournament/`` or ``backtest/``, or call the legacy overfit predicate
(§5.2 hard requirement, §8 M3 grep-guard + AST-walk test).
"""

from scoring.unified_score import (
    NOT_APPLICABLE,
    PBO_TIER_CONDITIONAL_MAX,
    PBO_TIER_PROMOTE_MAX,
    MetaAxis,
    SignalAxis,
    TierLabel,
    UnifiedCellScore,
    ValidityAxis,
    ValiditySource,
    block_rate,
    classify_dsr_pvalue,
    pbo_tier,
)

__all__ = [
    "NOT_APPLICABLE",
    "PBO_TIER_CONDITIONAL_MAX",
    "PBO_TIER_PROMOTE_MAX",
    "MetaAxis",
    "SignalAxis",
    "TierLabel",
    "UnifiedCellScore",
    "ValidityAxis",
    "ValiditySource",
    "block_rate",
    "classify_dsr_pvalue",
    "pbo_tier",
]
