"""Template library v1 — bounded grid + candidate catalog (card 6fd20ef4).

Sprint 2026-10-26 strategy-production phase 1; wave-2 hardening per card
7be928ff dropped the two axis-effectiveness-rejected session-range axes
(wave-1 hygiene: zero metric-vector variation), leaving 31 total XAUUSD
candidates (30-60 band), 155 walk-forward trials (≤700 ceiling), M5 rows
admission-gated per card a0165343, geometry fixed from the 2.5-pip
XAUUSD spread profile, and every candidate loading through the bridge
without shims (a0c1b5d3).  Grid-quality specifics live in
``tests/factory/test_grid_quality.py``.
"""

from __future__ import annotations

import json

import pytest

from forex_bot.factory.bridge import BridgeError, build_strategy_from_template
from forex_bot.factory.registry import TemplateRegistryError
from forex_bot.factory.templates import (
    DonchianBreakoutGridTemplate,
    SrmrPlusGridTemplate,
    build_candidate_catalog,
    default_template_registry,
)
from forex_bot.factory.templates.catalog import (
    ADMISSION_MIN_BARS,
    ADMISSION_SOURCE_CARD,
    CANDIDATE_COUNT_BAND,
    FAMILY_GRIDS,
    MIN_TP1_PIPS,
    TRIAL_BUDGET_CEILING,
    WF_WINDOWS,
    XAUUSD_SPREAD_PIPS,
    candidates_for_family,
)

EXPECTED_FAMILIES = (
    "srmr_plus_grid_v1",
    "killzone_momentum_grid_v1",
    "donchian_breakout_grid_v1",
)


# ---------------------------------------------------------------------------
# Grid math
# ---------------------------------------------------------------------------


def test_catalog_candidate_count_in_band() -> None:
    catalog = build_candidate_catalog()
    count = catalog["grid_math"]["candidate_count"]
    lo, hi = CANDIDATE_COUNT_BAND
    assert lo <= count <= hi, f"{count} candidates outside mandated band {lo}-{hi}"
    assert count == 56  # 31 v1-family + 25 v2-family (card 741308db)


def test_trial_budget_within_ceiling() -> None:
    catalog = build_candidate_catalog()
    total_trials = catalog["grid_math"]["total_trials"]
    assert total_trials == catalog["grid_math"]["candidate_count"] * WF_WINDOWS
    assert total_trials <= TRIAL_BUDGET_CEILING
    assert total_trials == 280


def test_families_expose_at_most_three_params() -> None:
    for family_id, grid in FAMILY_GRIDS.items():
        template = grid.template_factory()
        assert len(template.param_space) <= 3, family_id
        for name, values in grid.axes.items():
            assert len(values) <= 4, (family_id, name)
            assert len(values) >= 2, (family_id, name)


def test_every_family_covers_all_three_timeframes() -> None:
    catalog = build_candidate_catalog()
    by_family_tf: dict[tuple[str, str], int] = {}
    for row in catalog["candidates"]:
        key = (row["family"], row["timeframe"])
        by_family_tf[key] = by_family_tf.get(key, 0) + 1
    # Wave-2 grid: single-axis v1 families carry 2/3/2 (endpoint-reduced /
    # full on M15); the two-axis donchian family keeps 4/9/4; v2 families
    # (card 741308db) are H1+M15 only (2/3, no M5 rows).
    expected = {
        "srmr_plus_grid_v1": {"H1": 2, "M15": 3, "M5": 2},
        "killzone_momentum_grid_v1": {"H1": 2, "M15": 3, "M5": 2},
        "donchian_breakout_grid_v1": {"H1": 4, "M15": 9, "M5": 4},
        "killzone_trend_grid_v2": {"H1": 2, "M15": 3},
        "rsi_momentum_grid_v2": {"H1": 2, "M15": 3},
        "mfi_confirmation_grid_v2": {"H1": 2, "M15": 3},
        "bollinger_meanrev_grid_v2": {"H1": 2, "M15": 3},
        "bollinger_squeeze_grid_v2": {"H1": 2, "M15": 3},
    }
    for family_id, per_tf in expected.items():
        for tf, n in per_tf.items():
            assert by_family_tf[(family_id, tf)] == n, (family_id, tf)


def test_m5_candidates_admission_gated() -> None:
    catalog = build_candidate_catalog()
    for row in catalog["candidates"]:
        admission = row["admission"]
        assert admission["min_bars"] == ADMISSION_MIN_BARS[row["timeframe"]]
        assert admission["source_card"] == ADMISSION_SOURCE_CARD
        if row["timeframe"] == "M5":
            assert admission["gated"] is True
            assert admission["min_bars"] == 50_000
        else:
            assert admission["gated"] is False
    # card 211aed5f: M30 floor added (derived 2-bar resample of M15 ->
    # half the M15 rule); H1/M15/M5 unchanged from card a0165343.
    assert ADMISSION_MIN_BARS == {
        "H1": 8_000, "M30": 10_000, "M15": 20_000, "M5": 50_000}


def test_candidate_ids_unique() -> None:
    catalog = build_candidate_catalog()
    ids = [row["candidate_id"] for row in catalog["candidates"]]
    assert len(ids) == len(set(ids))


def test_catalog_deterministic() -> None:
    assert json.dumps(build_candidate_catalog()) == json.dumps(build_candidate_catalog())


def test_candidates_for_family_rejects_unknown() -> None:
    with pytest.raises(KeyError, match="unknown family"):
        candidates_for_family("no_such_family_v9")
    assert len(candidates_for_family("srmr_plus_grid_v1")) == 7  # wave-2 single axis


# ---------------------------------------------------------------------------
# Bridge load path (no shims — a0c1b5d3 on main)
# ---------------------------------------------------------------------------


def test_every_candidate_builds_via_bridge() -> None:
    catalog = build_candidate_catalog()
    built = 0
    for row in catalog["candidates"]:
        template = FAMILY_GRIDS[row["family"]].template_factory()
        strategy = build_strategy_from_template(
            template, row["params"], "XAUUSD"
        )
        assert strategy.name, row["candidate_id"]
        assert callable(strategy.evaluate), row["candidate_id"]
        built += 1
    assert built == catalog["grid_math"]["candidate_count"]


def test_pair_symbol_wired_into_config() -> None:
    for family_id in EXPECTED_FAMILIES:
        template = FAMILY_GRIDS[family_id].template_factory()
        params = template.default_params()
        for pair in ("XAUUSD", "xauusd"):
            strategy = build_strategy_from_template(template, params, pair)
            assert strategy.config.symbol == pair.upper(), (family_id, pair)


def test_off_grid_params_rejected() -> None:
    template = SrmrPlusGridTemplate()
    # Off-grid VALUE on the surviving axis.
    with pytest.raises(BridgeError, match="rejected params"):
        build_strategy_from_template(
            template,
            {"entry_near_extreme_pips": 17.5},
            "XAUUSD",
        )
    # The dropped no-op axis (card 7be928ff) is now an EXTRA param — also
    # rejected by the exact-set bridge contract.
    with pytest.raises(BridgeError, match="rejected params"):
        build_strategy_from_template(
            template,
            {"session_range_min_pips": 10.0, "entry_near_extreme_pips": 8.0},
            "XAUUSD",
        )


def test_default_template_registry_registers_three_families() -> None:
    registry = default_template_registry()
    for family_id in EXPECTED_FAMILIES:
        assert registry.get(family_id) is not None
    with pytest.raises(TemplateRegistryError, match="already registered"):
        registry.register(DonchianBreakoutGridTemplate())


def test_geometry_floors_respect_spread_profile() -> None:
    assert MIN_TP1_PIPS == pytest.approx(4.0 * XAUUSD_SPREAD_PIPS)
    assert XAUUSD_SPREAD_PIPS == 2.5
    for family_id, grid in FAMILY_GRIDS.items():
        template = grid.template_factory()
        assert template.geometry["min_tp1_pips_floor"] == MIN_TP1_PIPS, family_id
        # Target multiples stay at or above 1R so the TP1 floor is reachable.
        for rr_name in ("tp1_rr", "tp2_rr", "tp3_rr"):
            if rr_name in template.geometry:
                assert template.geometry[rr_name] >= 1.0, (family_id, rr_name)
        # Stops are hard-capped — no runaway stop geometry on gold.
        assert template.geometry["hard_cap_sl_pips"] > 0, family_id
