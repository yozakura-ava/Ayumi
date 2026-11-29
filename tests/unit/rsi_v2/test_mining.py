"""Mining core tests (B2-1, design §5; RSI2-5).

Covers: cohort minimums (>=100 cohort, >=30 split) with honest below_minimum
reports, contract exclusion consultation per contributing cell (a pooled
cohort inherits the most conservative admissibility), split enumeration over
the 11 PROVENANCE_KEYS axes, per-split statistics correctness, H1/H2 flag
correctness (stable / unstable / insufficient-halves), two-sided direction
enumeration, and deterministic sorted output.
"""

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import mining as M  # noqa: E402
from rsi_v2.features import PROVENANCE_KEYS  # noqa: E402


def _row(i: int, cell: str, family: str, entry_hour: int, outcome_r: float,
         *, value_overrides: dict | None = None, entry_day: int = 6,
         window: str = "IS") -> dict:
    feats = {
        "session": "london", "day_of_week": "Mon", "entry_hour_utc": entry_hour,
        "atr14": 1.0, "atr14_tercile": "T2", "atr_vs_sma20": 1.05,
        "atr_regime": "expanding", "spread_percentile": None,
        "htf_state": "up", "htf_alignment": "aligned",
        "vwap255_side": "premium", "vwap255_dist_atr": 0.4,
        "rsi14": 55.0, "rsi14_state": "neutral", "adx14": 24.0,
        "adx14_direction": "up", "streak_length": 1,
    }
    prov = {g: "primary" for g in PROVENANCE_KEYS}
    prov["spread_percentile"] = "blocked:no-per-bar-spread-series"
    feats["spread_percentile"] = None
    for k, v in (value_overrides or {}).items():
        feats[k] = v
    return {
        "schema": "tft_trade_v1", "trade_id": f"{cell}/t{i:06d}", "cell_id": cell,
        "family": family, "label": "baseline", "symbol": "XAUUSD",
        "timeframe": "M15", "window": window,
        "entry_ts": f"2024-09-{entry_day:02d}T{entry_hour:02d}:15:00+00:00",
        "exit_ts": f"2024-09-{entry_day:02d}T{entry_hour:02d}:45:00+00:00",
        "entry_bar_idx": i, "exit_bar_idx": i + 4, "bars_held": 4,
        "side": 1, "exit_reason": "tp", "outcome_r": outcome_r,
        "outcome_r_gross": outcome_r + 0.1, "mfe_r": 1.2, "mae_r": -0.4,
        "cost_modeled": True, "features": feats, "provenance": prov,
    }


def _header(cells: list[str], excluded: dict[str, list[str]] | None = None) -> dict:
    return {
        "schema": "ayumi-tft-header-v1", "tft_schema": "tft_trade_v1",
        "coverage": {c: {} for c in cells}, "provenance_notes": {},
        "cells": {c: {"trades_sha256": "sha", "gate_source": "g"} for c in cells},
        "excluded_features": excluded or {c: ["spread_percentile"] for c in cells},
    }


def _pooled_cohort(n: int, *, family: str = "dc-rsi", entry_hour: int = 8,
                   loser_value: str | None = None, day_spread: bool = False) -> list[dict]:
    """n rows for one family. Without ``loser_value``: outcomes cycle
    +0.2 (i%3!=0) / −0.1 (i%3==0). With ``loser_value``: even i carry the
    loser value + r=−1.0; odd i keep the cycling outcomes (complement mean
    = 0.1 for n=120: 40×0.2 + 20×−0.1 over 60 rows)."""
    rows = []
    for i in range(n):
        overrides = {}
        r_value = 0.2 if i % 3 else -0.1
        if loser_value and i % 2 == 0:
            overrides["rsi14_state"] = loser_value
            r_value = -1.0
        rows.append(_row(i, f"{family}@IS", family,
                         entry_hour if not day_spread else (6 + i % 6),
                         r_value, value_overrides=overrides,
                         entry_day=6 + (i % 2 if day_spread else 0)))
    return rows


# ---------------------------------------------------------------------------
# cohort minimums (Q1: family-pool default; honest below_minimum)
# ---------------------------------------------------------------------------
def test_cohort_below_100_reported_and_excluded():
    rows = _pooled_cohort(99)
    out = M.aggregate(rows, _header(["dc-rsi@IS"]))
    assert out["splits"] == []
    rec = out["below_minimum"][0]
    assert rec["cohort"] == "dc-rsi" and rec["n"] == 99 and "100" in rec["reason"]


def test_cohort_at_minimum_mines():
    rows = _pooled_cohort(120, loser_value="oversold")
    out = M.aggregate(rows, _header(["dc-rsi@IS"]))
    assert out["splits"], "120-row cohort must mine"
    assert out["cohorts"] == {"dc-rsi": 120}


def test_pooled_family_cohort_spans_cells():
    rows = _pooled_cohort(60) + [
        _row(1000 + i, "dc-rsi@OOS", "dc-rsi", 8, 0.2, window="OOS")
        for i in range(60)]
    header = _header(["dc-rsi@IS", "dc-rsi@OOS"])
    out = M.aggregate(rows, header)
    assert out["cohorts"]["dc-rsi"] == 120  # pooled across its two cells
    assert out["cohort_boundaries"]["dc-rsi"].startswith("2024-09-06T")


def test_below_minimum_split_reported_not_ranked():
    # 100 rows: one rsi_state value gets only 29 rows -> reported, not ranked
    rows = []
    for i in range(100):
        state = "neutral"
        if i < 29:
            state = "oversold"
        rows.append(_row(i, "dc-rsi@IS", "dc-rsi", 8, 0.2,
                         value_overrides={"rsi14_state": state}))
    out = M.aggregate(rows, _header(["dc-rsi@IS"]))
    split_recs = [b for b in out["below_minimum"] if b.get("value") is not None]
    assert any(b["value"] == "oversold" and b["n"] == 29 for b in split_recs)
    assert not any(s["value"] == "oversold" for s in out["splits"])


# ---------------------------------------------------------------------------
# contract consultation: excluded axis contributes NO splits (pooled rule)
# ---------------------------------------------------------------------------
def test_excluded_axis_contributes_no_splits_pooled_conservative():
    # htf_alignment admissible in cell A but EXCLUDED in cell B -> the pooled
    # family cohort gets NO htf splits (most conservative inheritance); an
    # admissible axis with two observed values (rsi_state) still mines.
    rows = [_row(i, "dc-rsi@IS", "dc-rsi", 8, 0.2,
                 value_overrides={"rsi14_state":
                                  "neutral" if i % 2 else "overbought"})
            for i in range(60)] + [
        _row(500 + i, "dc-rsi@OOS", "dc-rsi", 8, 0.2,
             value_overrides={"rsi14_state": "neutral" if i % 2 else "overbought"},
             window="OOS")
        for i in range(60)]
    header = _header(["dc-rsi@IS", "dc-rsi@OOS"],
                     excluded={"dc-rsi@IS": ["spread_percentile"],
                               "dc-rsi@OOS": ["spread_percentile", "htf_alignment"]})
    out = M.aggregate(rows, header)
    assert not any(s["feature_group"] == "htf_alignment" for s in out["splits"])
    assert any(b.get("feature_group") == "htf_alignment" for b in out["below_minimum"])
    assert any(s["feature_group"] == "rsi_state" for s in out["splits"])


def test_blocked_feature_values_are_skipped_per_row():
    rows = _pooled_cohort(120)
    out = M.aggregate(rows, _header(["dc-rsi@IS"]))
    assert not any(s["feature_group"] == "spread_percentile" for s in out["splits"])


# ---------------------------------------------------------------------------
# per-split statistics + direction + H1/H2
# ---------------------------------------------------------------------------
def test_split_statistics_and_direction_correct():
    # 120 rows, even i -> oversold loser (-1.0), odd i -> neutral (+0.2)
    rows = _pooled_cohort(120, loser_value="oversold")
    out = M.aggregate(rows, _header(["dc-rsi@IS"]))
    recs = {(s["feature_group"], str(s["value"]), s["direction"]): s
            for s in out["splits"] if s["feature_group"] == "rsi_state"}
    below = recs[("rsi_state", "oversold", "below")]
    assert below["n"] == 60
    assert below["mean_r"] == pytest.approx(-1.0)
    # complement = the 60 non-oversold rows: 40×+0.2 + 20×−0.1 -> mean 0.1
    assert below["effect_r"] == pytest.approx(-1.1)
    assert below["win_rate"] == 0.0
    assert below["t_stat"] is not None and below["t_stat"] < 0
    above = recs[("rsi_state", "oversold", "above")]
    assert above["effect_r"] == below["effect_r"]  # same two-sided statistic
    assert below["complement_n"] == 60


def test_h1_h2_flags_stable_unstable_insufficient():
    # stable: oversold rows land in BOTH halves (day 6 AND day 7) with the
    # same-sign mean; day = 6 + (i%2), oversold = ((i//2) % 2 == 0) puts
    # oversold pairs on both days
    rows = []
    for i in range(120):
        oversold = ((i // 2) % 2 == 0)
        rows.append(_row(i, "dc-rsi@IS", "dc-rsi", 8,
                         -1.0 if oversold else 0.2,
                         value_overrides={"rsi14_state":
                                          "oversold" if oversold else "neutral"},
                         entry_day=6 + (i % 2)))
    out = M.aggregate(rows, _header(["dc-rsi@IS"]))
    oversold_recs = [s for s in out["splits"]
                     if s["feature_group"] == "rsi_state" and s["value"] == "oversold"]
    assert oversold_recs, "oversold split must mine (60 rows)"
    assert all(s["h1_h2_flag"] == "stable" for s in oversold_recs)
    assert all(s["n_h1"] > 0 and s["n_h2"] > 0 for s in oversold_recs)

    # unstable: split rows land in BOTH halves but the mean SIGN flips
    # (regime change): oversold rows score -1.0 in H1 and +0.5 in H2
    rows2 = []
    for i in range(120):
        h1 = i < 60
        oversold = (i % 2 == 0)
        r = (-1.0 if (oversold and h1) else (0.5 if oversold else 0.2))
        rows2.append(_row(i, "kz-adx@IS", "kz-adx", 8, r,
                          value_overrides={"rsi14_state":
                                           "oversold" if oversold else "neutral"},
                          entry_day=6 if h1 else 7))
    out2 = M.aggregate(rows2, _header(["kz-adx@IS"]))
    kz = [s for s in out2["splits"]
          if s["feature_group"] == "rsi_state" and s["value"] == "oversold"]
    assert kz and all(s["h1_h2_flag"] == "unstable" for s in kz)
    assert all(s["n_h1"] == 30 and s["n_h2"] == 30 for s in kz)
    rec = kz[0]
    assert rec["h1_mean_r"] < 0 < rec["h2_mean_r"]

    # insufficient-halves: all rows in ONE hour of one day -> boundary puts
    # everything in H2 (entries before boundary exist only if span > 0; a
    # zero-width span puts every entry >= boundary -> H1 empty)
    rows3 = [_row(i, "sq-vol@IS", "sq-vol", 8, 0.2,
                  value_overrides={"rsi14_state": "neutral"})
             for i in range(120)]
    out3 = M.aggregate(rows3, _header(["sq-vol@IS"]))
    sv = [s for s in out3["splits"] if s["feature_group"] == "rsi_state"]
    assert all(s["h1_h2_flag"] == "insufficient-halves" for s in sv)
    assert all(s["n_h1"] == 0 and s["n_h2"] == 120 for s in sv)


# ---------------------------------------------------------------------------
# enumeration + determinism
# ---------------------------------------------------------------------------
def test_enumeration_covers_all_admissible_axes_both_directions_sorted():
    rows = _pooled_cohort(120)
    out = M.aggregate(rows, _header(["dc-rsi@IS"]))
    groups = {s["feature_group"] for s in out["splits"]}
    # spread_percentile is excluded; session has ONE value -> one value x 2
    # directions; every other admissible axis mines its observed values
    assert "spread_percentile" not in groups
    for s in out["splits"]:
        assert s["direction"] in ("below", "above")
    keys = [(s["cohort"], s["feature_group"], str(s["value"]), s["direction"])
            for s in out["splits"]]
    assert keys == sorted(keys)
    assert len(keys) == len(set(keys))  # no duplicate identity tuples


def test_unknown_cohort_mode_and_axis_fail_loud():
    with pytest.raises(M.MiningError, match="cohort_mode"):
        M.MiningConfig(cohort_mode="banana")
    with pytest.raises(M.MiningError, match="no discretionary new axes"):
        M.MiningConfig(split_axes=("atr14",))  # continuous raw value: NOT an axis
