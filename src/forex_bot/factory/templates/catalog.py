"""Candidate catalog — the exact bounded grid for XAUUSD (grid v3, wave 2).

This module IS the grid-count artifact contract: :func:`build_candidate_catalog`
emits the exact candidate list (id, family, TF, params, geometry reference,
admission rule) that the phase-2 fan-out runner consumes as its input.  The
emission is deterministic (stable insertion order, no wall-clock, no I/O).

Grid math (council amendment, card 6fd20ef4)
--------------------------------------------
* Bounding rule: **≤ 3 params per family, ≤ 4 coarse values per axis.**
* Per-TF shape: **M15 carries the full 3-value axis grid** (primary scalp TF
  per Owner's 2026-10-26 ruling); **other TFs carry the endpoint 2 values
  per axis**.  Families emit only on their declared ``timeframes`` (card
  741308db: the five new wave-2 families are H1 + M15 only — "M5 only if
  admission-gated" resolved to NO M5 rows for the new families).
* Grid v1 emitted 51 candidates across 3 two-axis families.  Wave-2
  hardening (card ``7be928ff``) drops the axis-effectiveness-rejected
  dimensions, leaving: 7 (srmr-plus) + 7 (killzone-mom) + 17 (donchian-bo)
  = **31 candidates**.
* Template-library v2 (card ``741308db``, Owner's Oct 27 directive:
  expand the strategy list with confirmation/trend-aware families and
  emit confidence features) adds FIVE single-axis families on H1 + M15:
  killzone-trend (HTF-trend-gated killzone momentum), rsi-mom (RSI-14
  midline-floor confirmed momentum), mfi-conf (volume-weighted MFI
  confirmation), bb-meanrev (band-pierce fade with RSI context),
  bb-squeeze (bandwidth-percentile squeeze breakout).  Each carries 2
  (H1 endpoints) + 3 (M15 full) = 5 candidates → **25 new**.
* Totals: **56 candidates** inside the mandated 30–60 band; trial budget
  56 × 5 walk-forward windows = **280 trials**, well under the ~500–700
  ceiling.
* M5 admission gating (card ``a0165343-ddca-4070-ac68-bfe81c837ef5``):
  M5 rows (v1 families only) are emitted but flagged ``admission_gated``
  — the runner skips any (symbol, TF) whose post-backfill bar depth
  misses the admission rule, fail-loud.  Current rule values: H1 ≥ 8,000
  · M15 ≥ 20,000 · M5 ≥ 50,000 bars.
* Geometry is never gridded: every family fixes stops/targets/holding from
  the measured 2.5-pip XAUUSD spread profile (phase 0b ``d6748b27``);
  honesty floors (TP1 ≥ 4 × spread = 10 pips) are enforced downstream by
  the spread-cost gate.  Every v2-family signal also emits the six
  numeric confidence features (rsi, mfi, bb_z, bandwidth_pct,
  htf_trend_score, killzone_flag) — plumbing only, no learner wiring
  (card 741308db AC2).
* The new v2 families have NO prior-wave trial evidence, so the
  axis-effectiveness gate reports them ``unevaluated`` (no evidence is
  not negative evidence — card ``7be928ff`` rule); their axes are
  computed-indicator parameters (EMA period / RSI floor / MFI threshold /
  band sd / bandwidth percentile) that bind by construction.

Grid quality hardening (wave 2, card ``7be928ff``)
--------------------------------------------------
Wave-1 hygiene (card ``3d75cfd8``) found that only 32 of 51 nominal
trials produced distinct metric vectors, because two parameter axes
never altered a single metric vector on the wave-1 window (re-derived
2026-10-27 from ``run_summary.json``; hygiene tool semantics,
``metric_key``):

* ``srmr`` — ``session_range_min_pips`` — no-op in ALL three family
  cells → **rejected** by the axis-effectiveness rule (an axis must
  alter the metric vector in ≥ 1 family cell).
* ``srng`` — ``min_session_range_pips`` — no-op in 2 of 3 cells (the H1
  effect was interaction-only with the lookback axis) → dropped as a
  partial no-op to stop wasting trial budget.

The dropped axes are FROZEN at their strategies' production defaults
(10.0 / 8.0 pips respectively) inside the templates — the signal gates
keep working, the grid just stops spending trials on them.  Emission now
also DEDUPES identical param vectors before emitting candidates and
reports ``distinct_config_count`` (target: every emitted candidate
unique).
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Any, Callable

from forex_bot.factory.registry import FactoryRegistry
from forex_bot.factory.spread_costs import MEASURED_XAUUSD_SPREAD_PIPS
from forex_bot.factory.templates.bollinger_meanrev import BollingerMeanRevGridTemplate
from forex_bot.factory.templates.bollinger_squeeze import BollingerSqueezeGridTemplate
from forex_bot.factory.templates.killzone_trend import KillzoneTrendGridTemplate
from forex_bot.factory.templates.mean_reversion import SrmrPlusGridTemplate
from forex_bot.factory.templates.mfi_confirmation import MfiConfirmationGridTemplate
from forex_bot.factory.templates.momentum_killzone import KillzoneMomentumGridTemplate
from forex_bot.factory.templates.rsi_momentum import RsiMomentumGridTemplate
from forex_bot.factory.templates.volatility_breakout import DonchianBreakoutGridTemplate

# ---------------------------------------------------------------------------
# Constants — single source of truth for the grid math
# ---------------------------------------------------------------------------

#: MEASURED live XAUUSD spread profile (pips) — phase 0b profile (d6748b27).
#:
#: SCOPE: GEOMETRY ONLY.  This is the OBSERVED spread used to size the
#: grid's TP1 honesty floor (4 x spread) — it is NOT a cost and must never
#: be used as one.  The cost scope lives in
#: ``forex_bot.factory.spread_costs`` (``XAUUSD_COST_SPREAD_PIPS`` = 3.0
#: pips, the Liora ground rule, plus commission and slippage); the harness
#: cost model derives from there (card c0f284b8).  The two are deliberately
#: different scopes, and the deciding rule is the scope contract in
#: ``forex_bot.factory.spread_costs`` (card fd64fd9e): costs come from the
#: cost scope, geometry from the measured profile, and the cost scope is
#: never below the measured profile.  Pinned by
#: ``tests/forex_bot/factory/test_cost_consistency.py``.
XAUUSD_SPREAD_PIPS: float = MEASURED_XAUUSD_SPREAD_PIPS

#: Honesty floor: minimum TP1 distance in pips (4 × spread).
MIN_TP1_PIPS: float = 4.0 * XAUUSD_SPREAD_PIPS

#: Walk-forward windows used by the validated engine (phase 2 evidence).
WF_WINDOWS: int = 5

#: Council trial-budget ceiling (~500-700, never thousands).
TRIAL_BUDGET_CEILING: int = 700

#: Mandated candidate band (30-60).
CANDIDATE_COUNT_BAND: tuple[int, int] = (30, 60)

#: Crypto factory enablement (card b749ab36, Owner GO ruling 2026-11-27:
#: "Crypto is a go" — BTCUSD/ETHUSD approved for the FTMO track, FX-only
#: default superseded).  Single source of truth for the crypto fanout
#: admission tables; run_fanout.SYMBOL_PIP_SIZE / SYMBOL_ATR_BOUNDS merge
#: these in so a typo'd crypto symbol keeps failing loud (pip_size_for
#: SystemExit(2)) instead of silently running as XAUUSD.
#:
#: Pip sizes (PRICE units per pip, provisional convention — documented on
#: the card; spread stats carry ``pip_size`` so consumers can reconvert):
#: BTCUSD 1 pip = 1.0 price unit; ETHUSD 1 pip = 0.1 price unit (XAUUSD-style
#: digit-1 pip position; cTrader-style crypto quotes).
#:
#: ATR bounds are price-domain VolatilityGate sanity bounds derived from the
#: OKX 2y M15 exports (data/exports/market_bars_deep/{BTCUSD,ETHUSD}_M15_full.csv,
#: ATR14 computed exactly as run_fanout.atr14 / export_bars_csv.atr14_series,
#: warmup dropped): BTCUSD M15 ATR14 min 12.11 / p50 228.78 / max 2814.38 →
#: (10.0, 6000.0); ETHUSD min 0.77 / p50 10.63 / max 140.02 → (0.5, 300.0).
#: Bounds sit outside the observed range with margin on both sides
#: (lo below min, hi ~2x max), same convention as the FX/XAU rows.
CRYPTO_SYMBOL_PIP_SIZE: dict[str, float] = {
    "BTCUSD": 1.0,
    "ETHUSD": 0.1,
}
CRYPTO_SYMBOL_ATR_BOUNDS: dict[str, tuple[float, float]] = {
    "BTCUSD": (10.0, 6000.0),
    "ETHUSD": (0.5, 300.0),
}

#: Per-(symbol, TF) data-depth admission rule — card a0165343 (phase 0c).
#: M30 added by card 211aed5f: the M30 lane is DERIVED from the deep M15
#: exports via a deterministic 2-bar resample
#: (scripts/factory/derive_m30_from_m15.py), so its depth is exactly half
#: the M15 rule's: floor = 20_000 / 2 = 10_000 bars (~208 days of open
#: 30-min slots).  Derived CSVs carry their E6 admission audit beside them
#: (data/exports/market_bars_deep/audits/).
#:
#: Rerun-reproducibility note: the M30 floor admits against the DERIVED
#: file bytes, which are a pure function of the pinned M15 source CSV
#: (byte-identical reruns verified on card 211aed5f: sha256-stable across
#: independent runs).  A later REFRESH of the upstream M15 exports changes
#: the derived bytes and therefore can change admission — rerun the
#: derivation + audit and re-pin the new sha256 in the grid/receipt before
#: trusting a previously-frozen run_config for M30 cells.
ADMISSION_MIN_BARS: dict[str, int] = {
    "H1": 8_000, "M30": 10_000, "M15": 20_000, "M5": 50_000,
}
ADMISSION_SOURCE_CARD: str = "a0165343-ddca-4070-ac68-bfe81c837ef5"


#: Full-window experiment override card (M5 pre-flight, I-13).  See
#: :func:`evaluate_admission` below.
FULL_WINDOW_SOURCE_CARD: str = "aa278334-c595-4c9f-9d03-9d8a4b7c659c"


def evaluate_admission(
    timeframe: str,
    bar_count: int,
    window_months: float | None = None,
    *,
    full_window: bool = False,
) -> tuple[bool, list[str]]:
    """Evaluate the derived-CSV admission rule for one (symbol, TF) cell.

    Identical semantics to the engine site
    (:func:`forex_bot.data_admission.evaluate_rules`, card aa278334):
    passes if ``bar_count >= ADMISSION_MIN_BARS[timeframe]`` OR
    ``window_months >= MIN_WINDOW_MONTHS``; unknown timeframes fail
    closed. With ``full_window=True`` the bar-count floor for this cell is
    bypassed (the bar count is a cheap proxy for depth of time -- the cap
    existed so production walks never silently trained on a thin window)
    while the honest ``MIN_WINDOW_MONTHS`` time-depth floor is retained,
    and the result carries a loud ``FULL-WINDOW-BYPASS`` statement naming
    the bypassed floor so experiment runs can prove a full-window walk.
    ``ADMISSION_MIN_BARS`` itself is never mutated: engine defaults for
    live/paper lanes are unchanged.

    Implemented by delegating to the engine rule evaluator with THIS
    floor table, so both cap sites share one code path (no site drift).
    """
    from forex_bot.data_admission import evaluate_rules

    return evaluate_rules(
        timeframe,
        bar_count,
        window_months,
        full_window=full_window,
        min_bars=ADMISSION_MIN_BARS,
    )

#: M5 grids are conditional until the post-backfill depth passes admission.
M5_ADMISSION_GATED: bool = True

#: Timeframe order (deterministic emission order).
TIMEFRAMES: tuple[str, ...] = ("H1", "M15", "M5")

#: The full 3×3 coarse grid runs on the primary scalp TF only.
FULL_GRID_TF: str = "M15"


# ---------------------------------------------------------------------------
# Family grid declarations
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FamilyGrid:
    """One family's coarse axes + emission metadata."""

    template_factory: Callable[[], Any]
    axes: dict[str, tuple[Any, ...]] = field(default_factory=dict)
    family_slug: str = ""
    #: Short per-axis abbreviations used in candidate ids (same order as axes).
    axis_abbrevs: tuple[str, ...] = ()
    #: Timeframes this family emits on (card 741308db: new wave-2 families
    #: are H1 + M15 only — "M5 only if admission-gated" resolved to NOT
    #: emitting M5 rows for the new families at all).
    timeframes: tuple[str, ...] = TIMEFRAMES

    def __post_init__(self) -> None:
        if not self.axes:
            raise ValueError("FamilyGrid.axes must be non-empty")
        if len(self.axis_abbrevs) != len(self.axes):
            raise ValueError(
                "FamilyGrid.axis_abbrevs must match axes length "
                f"({len(self.axis_abbrevs)} != {len(self.axes)})"
            )
        if len(self.axes) > 3:
            raise ValueError(
                f"FamilyGrid {self.family_slug!r} exceeds the council bound "
                f"of 3 params per family ({len(self.axes)} axes)"
            )
        if not self.timeframes:
            raise ValueError("FamilyGrid.timeframes must be non-empty")
        unknown = [tf for tf in self.timeframes if tf not in TIMEFRAMES]
        if unknown:
            raise ValueError(
                f"FamilyGrid {self.family_slug!r} has unknown timeframes "
                f"{unknown!r}; expected subset of {TIMEFRAMES!r}"
            )
        for name, values in self.axes.items():
            if not 2 <= len(values) <= 4:
                raise ValueError(
                    f"FamilyGrid {self.family_slug!r} axis {name!r} carries "
                    f"{len(values)} values; the council bound is 3-4 coarse "
                    "values (2 allowed only on endpoint-reduced cells)"
                )


FAMILY_GRIDS: dict[str, FamilyGrid] = {
    # Axis-effectiveness note (card 7be928ff): the ``srmr`` axis
    # (session_range_min_pips) was no-op in all three wave-1 cells and the
    # ``srng`` axis (min_session_range_pips) in two of three — both dropped
    # from the GRID (frozen at production defaults in the templates).
    "srmr_plus_grid_v1": FamilyGrid(
        template_factory=SrmrPlusGridTemplate,
        axes={
            "entry_near_extreme_pips": (5.0, 8.0, 12.0),
        },
        family_slug="srmr-plus",
        axis_abbrevs=("ene",),
    ),
    "killzone_momentum_grid_v1": FamilyGrid(
        template_factory=KillzoneMomentumGridTemplate,
        axes={
            "breakout_lookback_bars": (6, 8, 12),
        },
        family_slug="killzone-mom",
        axis_abbrevs=("lbl",),
    ),
    "donchian_breakout_grid_v1": FamilyGrid(
        template_factory=DonchianBreakoutGridTemplate,
        axes={
            "donchian_period": (20, 30, 40),
            "adx_threshold": (20.0, 25.0, 30.0),
        },
        family_slug="donchian-bo",
        axis_abbrevs=("dc", "adx"),
    ),
    # ------------------------------------------------------------------
    # Template-library v2 families (card 741308db, wave 2).  H1 + M15
    # only ("M5 only if admission-gated" resolved to no M5 rows for the
    # new families); one tuned axis each — the candidate-count band
    # (30-60, council) is the binding budget and one honestly-binding
    # axis per family is the wave-2 honesty stance.  Every new family's
    # strategy emits the six confidence features per signal (card AC2).
    # ------------------------------------------------------------------
    "killzone_trend_grid_v2": FamilyGrid(
        template_factory=KillzoneTrendGridTemplate,
        axes={
            "htf_ema_period": (30, 50, 80),
        },
        family_slug="kz-trend",
        axis_abbrevs=("hem",),
        timeframes=("H1", "M15"),
    ),
    "rsi_momentum_grid_v2": FamilyGrid(
        template_factory=RsiMomentumGridTemplate,
        axes={
            "rsi_long_floor": (50.0, 55.0, 60.0),
        },
        family_slug="rsi-mom",
        axis_abbrevs=("rfl",),
        timeframes=("H1", "M15"),
    ),
    "mfi_confirmation_grid_v2": FamilyGrid(
        template_factory=MfiConfirmationGridTemplate,
        axes={
            "mfi_threshold": (55.0, 60.0, 65.0),
        },
        family_slug="mfi-conf",
        axis_abbrevs=("mth",),
        timeframes=("H1", "M15"),
    ),
    "bollinger_meanrev_grid_v2": FamilyGrid(
        template_factory=BollingerMeanRevGridTemplate,
        axes={
            "bb_std": (2.0, 2.5, 3.0),
        },
        family_slug="bb-meanrev",
        axis_abbrevs=("bsd",),
        timeframes=("H1", "M15"),
    ),
    "bollinger_squeeze_grid_v2": FamilyGrid(
        template_factory=BollingerSqueezeGridTemplate,
        axes={
            "bw_percentile": (10.0, 15.0, 20.0),
        },
        family_slug="bb-squeeze",
        axis_abbrevs=("bwp",),
        timeframes=("H1", "M15"),
    ),
}


# ---------------------------------------------------------------------------
# Candidate emission
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CandidateSpec:
    """One grid cell — the unit the phase-2 runner backtests."""

    candidate_id: str
    family: str
    family_slug: str
    timeframe: str
    params: dict[str, Any]
    geometry: dict[str, Any]
    anchor_strategy: str
    admission_min_bars: int
    admission_gated: bool
    admission_source_card: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "family": self.family,
            "family_slug": self.family_slug,
            "timeframe": self.timeframe,
            "params": dict(self.params),
            "geometry": dict(self.geometry),
            "anchor_strategy": self.anchor_strategy,
            "admission": {
                "min_bars": self.admission_min_bars,
                "gated": self.admission_gated,
                "source_card": self.admission_source_card,
            },
        }


def _coarse_values(values: tuple[Any, ...], timeframe: str) -> tuple[Any, ...]:
    """Full 3-4-value axis on the full-grid TF; endpoints elsewhere."""
    if timeframe == FULL_GRID_TF:
        return values
    return (values[0], values[-1])


def _format_param(value: Any) -> str:
    """Compact deterministic rendering for candidate ids (25 -> '25', 2.5 -> '2p5')."""
    if isinstance(value, float):
        return ("%g" % value).replace(".", "p")
    return str(value)


def dedupe_candidates(
    candidates: list[CandidateSpec],
) -> tuple[list[CandidateSpec], int]:
    """Drop duplicate (family, timeframe, params) configs BEFORE emission.

    Grid-quality hardening (card 7be928ff AC1): every emitted candidate is
    a unique param vector.  Returns ``(unique, duplicates_dropped)`` in
    stable first-seen order.
    """
    emitted: list[CandidateSpec] = []
    seen: set[tuple[str, str, tuple[tuple[str, Any], ...]]] = set()
    duplicates_dropped = 0
    for candidate in candidates:
        key = (
            candidate.family,
            candidate.timeframe,
            tuple(sorted(candidate.params.items())),
        )
        if key in seen:
            duplicates_dropped += 1
            continue
        seen.add(key)
        emitted.append(candidate)
    return emitted, duplicates_dropped


def build_candidate_catalog() -> dict[str, Any]:
    """Emit the exact bounded candidate list (deterministic, pure).

    Returns the runner-input artifact as plain data — the CLI writer
    (``scripts/factory/emit_template_grid.py``) serializes it verbatim.
    """
    candidates: list[CandidateSpec] = []
    for family_id, grid in FAMILY_GRIDS.items():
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
                        admission_gated=(
                            M5_ADMISSION_GATED if timeframe == "M5" else False
                        ),
                        admission_source_card=ADMISSION_SOURCE_CARD,
                    )
                )

    # Grid-quality hardening (card 7be928ff AC1): dedupe identical param
    # vectors BEFORE candidate emission — every emitted candidate is a
    # unique (family, timeframe, params) config.
    emitted, duplicates_dropped = dedupe_candidates(candidates)

    candidate_ids = [c.candidate_id for c in emitted]
    if len(candidate_ids) != len(set(candidate_ids)):
        dupes = sorted({i for i in candidate_ids if candidate_ids.count(i) > 1})
        raise ValueError(f"candidate id collision after dedupe: {dupes!r}")

    total_trials = len(emitted) * WF_WINDOWS
    return {
        "version": "template_grid_v3",
        "symbol": "XAUUSD",
        "grid_math": {
            "bounding_rule": (
                "<= 3 params per family, <= 4 coarse values per axis; full "
                "grid on M15 (primary scalp TF), endpoint-reduced on H1/M5"
            ),
            "family_count": len(FAMILY_GRIDS),
            "per_family_timeframes": {
                fid: list(grid.timeframes) for fid, grid in FAMILY_GRIDS.items()
            },
            "candidates_per_family": {
                fid: sum(1 for c in emitted if c.family == fid)
                for fid in FAMILY_GRIDS
            },
            "candidate_count": len(emitted),
            "candidate_count_band": list(CANDIDATE_COUNT_BAND),
            "distinct_config_count": len(emitted),
            "duplicate_configs_dropped": duplicates_dropped,
            "unique_configs_enforced": True,
            "axis_effectiveness": {
                "rule": "an axis must alter the metric vector in >= 1 family "
                "cell where it varies; fully no-op axes are rejected at "
                "definition time (card 7be928ff)",
                "tool": "forex_bot.factory.axis_effectiveness",
                "dropped_axes": {
                    "srmr_plus_grid_v1": {
                        "session_range_min_pips": "no-op in 3/3 wave-1 cells "
                        "(rejected; frozen at production default 10.0 pips)"
                    },
                    "killzone_momentum_grid_v1": {
                        "min_session_range_pips": "no-op in 2/3 wave-1 cells, "
                        "H1 interaction-only (dropped; frozen at production "
                        "default 8.0 pips)"
                    },
                },
            },
            "walk_forward_windows": WF_WINDOWS,
            "total_trials": total_trials,
            "trial_budget_ceiling": TRIAL_BUDGET_CEILING,
            "spread_profile_pips": XAUUSD_SPREAD_PIPS,
            "min_tp1_pips_floor": MIN_TP1_PIPS,
        },
        "admission_rules": {
            "min_bars_by_timeframe": dict(ADMISSION_MIN_BARS),
            "source_card": ADMISSION_SOURCE_CARD,
            "m5_admission_gated": M5_ADMISSION_GATED,
            "enforcement": "runner skips non-qualifying (symbol, TF) fail-loud",
        },
        "candidates": [c.to_dict() for c in emitted],
    }


def candidates_for_family(family_id: str) -> list[CandidateSpec]:
    """Return one family's candidate specs; raises ``KeyError`` on unknown ids."""
    if family_id not in FAMILY_GRIDS:
        raise KeyError(
            f"unknown family {family_id!r}; known: {sorted(FAMILY_GRIDS)!r}"
        )
    catalog = build_candidate_catalog()
    return [
        CandidateSpec(
            candidate_id=row["candidate_id"],
            family=row["family"],
            family_slug=row["family_slug"],
            timeframe=row["timeframe"],
            params=dict(row["params"]),
            geometry=dict(row["geometry"]),
            anchor_strategy=row["anchor_strategy"],
            admission_min_bars=row["admission"]["min_bars"],
            admission_gated=row["admission"]["gated"],
            admission_source_card=row["admission"]["source_card"],
        )
        for row in catalog["candidates"]
        if row["family"] == family_id
    ]


def default_template_registry() -> FactoryRegistry:
    """Factory registry pre-loaded with the three grid-v1 families."""
    registry = FactoryRegistry()
    for grid in FAMILY_GRIDS.values():
        registry.register(grid.template_factory())
    return registry


__all__ = [
    "ADMISSION_MIN_BARS",
    "ADMISSION_SOURCE_CARD",
    "CANDIDATE_COUNT_BAND",
    "CRYPTO_SYMBOL_ATR_BOUNDS",
    "CRYPTO_SYMBOL_PIP_SIZE",
    "CandidateSpec",
    "FAMILY_GRIDS",
    "FamilyGrid",
    "FULL_GRID_TF",
    "FULL_WINDOW_SOURCE_CARD",
    "MIN_TP1_PIPS",
    "M5_ADMISSION_GATED",
    "TIMEFRAMES",
    "TRIAL_BUDGET_CEILING",
    "WF_WINDOWS",
    "XAUUSD_SPREAD_PIPS",
    "build_candidate_catalog",
    "candidates_for_family",
    "default_template_registry",
    "dedupe_candidates",
    "evaluate_admission",
]
