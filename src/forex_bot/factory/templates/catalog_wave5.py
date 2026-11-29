"""Wave-5 confluence candidate catalog — a SEPARATE wave grid.

Owner directive (wave 5): grow the FTMO-qualifying pool with 2-3 factor
confluence families on M15/M5 XAUUSD.  This grid is deliberately kept
OUT of the canonical bounded grid (catalog.py, council band 30-60): it
is a wave artifact consumed by the same fan-out runner via ``--grid``,
with identical schema and admission rules.  Deterministic and pure.

Grid math: three families x (M15 full 3-value axis + M5 endpoint
2-value axis) = 3 x 5 = **15 candidates**.
"""

from __future__ import annotations

import itertools
from typing import Any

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
from forex_bot.factory.templates.confluence_grids import (
    DonchianRsiGridTemplate,
    KillzoneAdxGridTemplate,
    SqueezeVolumeGridTemplate,
)

FAMILY_GRIDS_WAVE5: dict[str, FamilyGrid] = {
    "killzone_adx_grid_v5": FamilyGrid(
        template_factory=KillzoneAdxGridTemplate,
        axes={"adx_threshold": (20.0, 23.0, 26.0)},
        family_slug="kz-adx",
        axis_abbrevs=("adx",),
        timeframes=("M15", "M5"),
    ),
    "donchian_rsi_grid_v5": FamilyGrid(
        template_factory=DonchianRsiGridTemplate,
        axes={"donchian_period": (20, 26, 32)},
        family_slug="dc-rsi",
        axis_abbrevs=("dc",),
        timeframes=("M15", "M5"),
    ),
    "squeeze_volume_grid_v5": FamilyGrid(
        template_factory=SqueezeVolumeGridTemplate,
        axes={"mfi_floor": (50.0, 55.0, 60.0)},
        family_slug="sq-vol",
        axis_abbrevs=("mfl",),
        timeframes=("M15", "M5"),
    ),
}


def all_family_grids() -> dict[str, FamilyGrid]:
    """Canonical grid families MERGED with wave-5 confluence families."""
    from forex_bot.factory.templates.catalog import FAMILY_GRIDS

    return {**FAMILY_GRIDS, **FAMILY_GRIDS_WAVE5}


def build_wave5_catalog() -> dict[str, Any]:
    """Emit the wave-5 confluence candidate list (deterministic, pure)."""
    candidates: list[CandidateSpec] = []
    for family_id, grid in FAMILY_GRIDS_WAVE5.items():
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
        raise ValueError("wave-5 candidate id collision")
    return {
        "version": "template_grid_wave5_confluence_v1",
        "symbol": "XAUUSD",
        "grid_math": {
            "bounding_rule": (
                "wave grid (outside the canonical 30-60 council band): "
                "1 tuned axis per confluence family, full 3-value grid on "
                "M15, endpoint-reduced on M5"
            ),
            "family_count": len(FAMILY_GRIDS_WAVE5),
            "per_family_timeframes": {
                fid: list(grid.timeframes) for fid, grid in FAMILY_GRIDS_WAVE5.items()
            },
            "candidates_per_family": {
                fid: sum(1 for c in emitted if c.family == fid)
                for fid in FAMILY_GRIDS_WAVE5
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
    "FAMILY_GRIDS_WAVE5",
    "all_family_grids",
    "build_wave5_catalog",
]
