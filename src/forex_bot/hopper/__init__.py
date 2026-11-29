"""R&D Hopper Engine — Wave 1 (calibration mode).

Wave 1 of the hopper build (roadmap rev 9.x, ``rd-hopper-engine-design.md``):

* :mod:`.brief_schema`   — brief schema parsing + lint (kill-date boolean enforced)
* :mod:`.scorer`         — six-dimension scoring rubric (0.00–1.00) with
                            **calibration mode** (zero auto-promotion enforced)
* :mod:`.generators.g2_regime_gap`   — Regime-Gap Finder
* :mod:`.generators.g5_forward_test_anomaly` — Forward-Test Anomaly Detector
* :mod:`.log`            — append-only ``hopper_log.jsonl`` audit trail

Tenet 1 of the design: generate freely, promote with a gate. In Wave 1 the
promotion gate is *permanently closed* — ``calibration_mode=True`` is the
default and no code path may auto-promote while it is set.
"""

from forex_bot.hopper.brief_schema import Brief, BriefLintError, lint_brief, parse_brief
from forex_bot.hopper.log import HopperLog
from forex_bot.hopper.scorer import ScoreBreakdown, score_brief, triage_band

__all__ = [
    "Brief",
    "BriefLintError",
    "HopperLog",
    "ScoreBreakdown",
    "lint_brief",
    "parse_brief",
    "score_brief",
    "triage_band",
]
