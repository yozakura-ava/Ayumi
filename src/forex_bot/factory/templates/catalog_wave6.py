"""Wave-6 family-diversification candidate catalog — a SEPARATE wave grid.

Card 81c75486 (factory family-diversification wave 1, sprint
2026-11-16-ayumi-primary-factory): grow the candidate pool with EIGHT
council-ranked NEW-FAMILY templates, each a structurally distinct signal
shape (the dead set kz-adx / dc-rsi / bb-rsi / sq-vol / lbo is NOT
re-skinned, and no existing wave family's entry logic is replicated).

Families (slug -> one-line shape):
  * tf-donchian-h1      — H1 Donchian channel ride, slow-EMA side gate
  * session-london-bo   — London opening-range break, session-field gate
  * mom-roc-ma          — ROC-percent threshold + SMA trend side
  * pullback-htf        — consecutive-close pullback run resuming
                          trend-side, gated by the synthetic-H1 score
  * mr-quiet-h1         — z-score extreme fade in a quiet ATR regime
  * session-ny-fade     — fade of an ATR-multiple extension beyond the
                          NY opening range, session-field gate
  * bo-atr-confirm      — range break confirmed by an expansion candle
                          (bar range >= multiple x ATR)
  * mr-prev-day-range   — failed pierce of the previous UTC day's range,
                          pips-buffered recapture

Like wave 5, this grid is deliberately kept OUT of the canonical bounded
grid (catalog.py, council band 30-60): it is a wave artifact consumed by
the same fan-out runner — pass the emitted JSON artifact via
``run_fanout.py --grid``; both consumers (run_fanout and
optuna_walkforward) resolve these family ids through
``FAMILY_GRIDS_ALL`` = canonical + wave-5 + wave-6, with identical
schema and admission rules.  Deterministic and pure.  Calibration is
in-sample-only — emission references the walk-forward window COUNT for
trial-budget math and nothing else; frozen evaluation windows live in
run_config.json and are never referenced here.

Grid math: eight families x (full 3-value axis on M15, endpoint
2-value axis on other declared TFs).  M15-only families emit their full
axis once (3); H1-only families emit endpoints (2); H1+M15 families
emit 2 + 3 = 5.
  2 + 3 + 5 + 5 + 2 + 3 + 5 + 5 = **30 candidates**.
"""

from __future__ import annotations

import itertools
from typing import Any

from forex_bot.factory.templates.breakout_atr_confirm import (
    AtrConfirmedBreakoutGridTemplate,
)
from forex_bot.factory.templates.catalog import (  # noqa: F401
    ADMISSION_MIN_BARS,
    ADMISSION_SOURCE_CARD,
    FULL_GRID_TF,
    M5_ADMISSION_GATED,
    MIN_TP1_PIPS,
    WF_WINDOWS,
    XAUUSD_SPREAD_PIPS,
    CandidateSpec,
    FamilyGrid,
    _coarse_values,
    _format_param,
    dedupe_candidates,
)
from forex_bot.factory.templates.catalog_wave5 import FAMILY_GRIDS_WAVE5
from forex_bot.factory.templates.donchian_trend_h1 import (
    DonchianTrendH1GridTemplate,
)
from forex_bot.factory.templates.meanrev_prev_day_range import (
    PrevDayRangeMeanRevGridTemplate,
)
from forex_bot.factory.templates.meanrev_quiet_h1 import (
    QuietMeanRevH1GridTemplate,
)
from forex_bot.factory.templates.momentum_roc_ma import RocMaMomentumGridTemplate
from forex_bot.factory.templates.pullback_htf import HtfPullbackGridTemplate
from forex_bot.factory.templates.session_breakout_london import (
    LondonOpeningRangeGridTemplate,
)
from forex_bot.factory.templates.session_fade_ny import (
    NyOpeningRangeFadeGridTemplate,
)

FAMILY_GRIDS_WAVE6: dict[str, FamilyGrid] = {
    "tf_donchian_h1_grid_v6": FamilyGrid(
        template_factory=DonchianTrendH1GridTemplate,
        axes={"breakout_period": (40, 55, 70)},
        family_slug="tf-donchian-h1",
        axis_abbrevs=("bp",),
        timeframes=("H1",),
    ),
    "session_london_bo_grid_v6": FamilyGrid(
        template_factory=LondonOpeningRangeGridTemplate,
        axes={"opening_range_bars": (3, 4, 6)},
        family_slug="session-london-bo",
        axis_abbrevs=("orb",),
        timeframes=("M15",),
    ),
    "mom_roc_ma_grid_v6": FamilyGrid(
        template_factory=RocMaMomentumGridTemplate,
        axes={"roc_threshold_pct": (0.5, 0.8, 1.1)},
        family_slug="mom-roc-ma",
        axis_abbrevs=("roc",),
        timeframes=("H1", "M15"),
    ),
    "pullback_htf_grid_v6": FamilyGrid(
        template_factory=HtfPullbackGridTemplate,
        axes={"pullback_bars": (2, 3, 4)},
        family_slug="pullback-htf",
        axis_abbrevs=("pb",),
        timeframes=("H1", "M15"),
    ),
    "mr_quiet_h1_grid_v6": FamilyGrid(
        template_factory=QuietMeanRevH1GridTemplate,
        axes={"z_entry": (2.0, 2.5, 3.0)},
        family_slug="mr-quiet-h1",
        axis_abbrevs=("ze",),
        timeframes=("H1",),
    ),
    "session_ny_fade_grid_v6": FamilyGrid(
        template_factory=NyOpeningRangeFadeGridTemplate,
        axes={"fade_atr_multiple": (0.5, 1.0, 1.5)},
        family_slug="session-ny-fade",
        axis_abbrevs=("fam",),
        timeframes=("M15",),
    ),
    "bo_atr_confirm_grid_v6": FamilyGrid(
        template_factory=AtrConfirmedBreakoutGridTemplate,
        axes={"expansion_multiple": (1.2, 1.5, 2.0)},
        family_slug="bo-atr-confirm",
        axis_abbrevs=("exm",),
        timeframes=("H1", "M15"),
    ),
    "mr_prev_day_range_grid_v6": FamilyGrid(
        template_factory=PrevDayRangeMeanRevGridTemplate,
        axes={"revert_buffer_pips": (5.0, 8.0, 12.0)},
        family_slug="mr-prev-day-range",
        axis_abbrevs=("rbp",),
        timeframes=("H1", "M15"),
    ),
}

#: Dead families (card 81c75486 hard guard) — wave-6 slugs must stay
#: disjoint from these AND from every existing wave's slugs.
DEAD_FAMILY_SLUGS: frozenset[str] = frozenset(
    {"kz-adx", "dc-rsi", "bb-rsi", "sq-vol", "lbo"}
)


def all_family_grids() -> dict[str, FamilyGrid]:
    """Canonical grid families MERGED with wave-5/6/7 families.

    Wave-7 (card 48006252 HTF-alignment batch) merges lazily to avoid a
    circular import (catalog_wave7 imports this module's FAMILY_GRIDS_WAVE6).
    """
    from forex_bot.factory.templates.catalog import FAMILY_GRIDS
    from forex_bot.factory.templates.catalog_wave7 import FAMILY_GRIDS_WAVE7

    return {
        **FAMILY_GRIDS,
        **FAMILY_GRIDS_WAVE5,
        **FAMILY_GRIDS_WAVE6,
        **FAMILY_GRIDS_WAVE7,
    }


def build_wave6_catalog() -> dict[str, Any]:
    """Emit the wave-6 candidate list (deterministic, pure)."""
    candidates: list[CandidateSpec] = []
    for family_id, grid in FAMILY_GRIDS_WAVE6.items():
        template = grid.template_factory()
        for timeframe in grid.timeframes:
            axes = {
                name: _coarse_values(values, timeframe)
                for name, values in grid.axes.items()
            }
            for combo in itertools.product(*axes.values()):
                params = dict(zip(axes, combo, strict=True))
                tail = "-".join(
                    f"{abbrev}{_format_param(value)}"
                    for abbrev, value in zip(grid.axis_abbrevs, combo, strict=True)
                )
                candidate_id = f"{grid.family_slug}-{timeframe.lower()}-{tail}"
                candidates.append(
                    CandidateSpec(
                        candidate_id=candidate_id,
                        family=family_id,
                        family_slug=grid.family_slug,
                        timeframe=timeframe,
                        params=params,
                        geometry=dict(template.geometry),
                        anchor_strategy=template.anchor_strategy,
                        admission_min_bars=ADMISSION_MIN_BARS[timeframe],
                        admission_gated=(timeframe == "M5"),
                        admission_source_card=ADMISSION_SOURCE_CARD,
                    )
                )
    emitted, duplicates_dropped = dedupe_candidates(candidates)
    ids = [c.candidate_id for c in emitted]
    if len(ids) != len(set(ids)):
        raise ValueError("wave-6 candidate id collision")
    return {
        "version": "template_grid_wave6_family_diversification_v1",
        "symbol": "XAUUSD",
        "grid_math": {
            "bounding_rule": (
                "wave grid (outside the canonical 30-60 council band): "
                "<= 3 params per family (one tuned axis each), full "
                "3-value axis on M15, endpoint-reduced on other TFs; "
                "in-sample-only calibration"
            ),
            "family_count": len(FAMILY_GRIDS_WAVE6),
            "per_family_timeframes": {
                fid: list(grid.timeframes) for fid, grid in FAMILY_GRIDS_WAVE6.items()
            },
            "candidates_per_family": {
                fid: sum(1 for c in emitted if c.family == fid)
                for fid in FAMILY_GRIDS_WAVE6
            },
            "candidate_count": len(emitted),
            "candidate_count_band": None,
            "distinct_config_count": len(emitted),
            "duplicate_configs_dropped": duplicates_dropped,
            "unique_configs_enforced": True,
            "walk_forward_windows": WF_WINDOWS,
            "total_trials": len(emitted) * WF_WINDOWS,
            "trial_budget_ceiling": None,
            "spread_profile_pips": XAUUSD_SPREAD_PIPS,
            "min_tp1_pips_floor": MIN_TP1_PIPS,
            "dead_family_slugs_excluded": sorted(DEAD_FAMILY_SLUGS),
        },
        "admission_rules": {
            "min_bars_by_timeframe": dict(ADMISSION_MIN_BARS),
            "source_card": ADMISSION_SOURCE_CARD,
            "m5_admission_gated": True,
            "enforcement": "runner skips non-qualifying (symbol, TF) fail-loud",
        },
        "candidates": [c.to_dict() for c in emitted],
    }


__all__ = [
    "DEAD_FAMILY_SLUGS",
    "FAMILY_GRIDS_WAVE6",
    "all_family_grids",
    "build_wave6_catalog",
]
