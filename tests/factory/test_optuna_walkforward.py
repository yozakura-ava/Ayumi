"""Wave-4 Optuna walk-forward optimizer — unit tests (train-only tuning contract)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "optuna_walkforward", REPO / "scripts" / "factory" / "optuna_walkforward.py"
)
ow = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault("optuna_walkforward", ow)
_SPEC.loader.exec_module(ow)


# ---------------------------------------------------------------- search space
def test_search_space_bounded_and_typed():
    space = ow.search_space("killzone_momentum_grid_v1")
    assert space["breakout_lookback_bars"] == ("int", (4, 16))
    assert space["min_session_range_pips"] == ("float", (5.0, 25.0))
    d = ow.search_space("donchian_breakout_grid_v1")
    assert d["donchian_period"] == ("int", (10, 60))
    assert d["adx_threshold"] == ("float", (15.0, 35.0))


def test_suggest_params_respects_space():
    import optuna

    sampler = optuna.samplers.TPESampler(seed=7)
    study = optuna.create_study(direction="maximize", sampler=sampler)
    trial = study.ask()
    params = ow.suggest_params(trial, "donchian_breakout_grid_v1")
    assert 10 <= params["donchian_period"] <= 60
    assert 15.0 <= params["adx_threshold"] <= 35.0


# ---------------------------------------------------------------- quarantine
def _res(ok=True, sharpe=1.0, pf=1.5, trades=30):
    return {"ok": ok, "mean_sharpe": sharpe, "mean_pf": pf, "n_trades": trades}


def test_quarantine_empty_when_oos_healthy():
    assert ow.quarantine_reasons(_res(sharpe=1.0), _res(sharpe=0.8, pf=1.3)) == []


def test_quarantine_oos_negative_sharpe():
    assert "oos_negative_sharpe" in ow.quarantine_reasons(_res(), _res(sharpe=-0.2))


def test_quarantine_oos_pf_below_breakeven():
    assert "oos_pf_below_breakeven" in ow.quarantine_reasons(_res(), _res(pf=0.9))


def test_quarantine_insufficient_trades_is_noise_not_evidence():
    # Degenerate 1-3 trade windows explode Sharpe; must quarantine, not advance.
    reasons = ow.quarantine_reasons(_res(), _res(sharpe=371872.0, pf=2.0, trades=8))
    assert reasons == ["oos_insufficient_trades"]


def test_quarantine_curve_fit_divergence():
    reasons = ow.quarantine_reasons(_res(sharpe=3.0), _res(sharpe=0.5, pf=1.2))
    assert "curve_fit_divergence" in reasons


def test_quarantine_no_trades():
    assert ow.quarantine_reasons(_res(), {"ok": True, "n_trades": 0}) == ["oos_no_trades"]
    assert ow.quarantine_reasons(_res(), {"ok": False}) == ["oos_no_trades"]


# ---------------------------------------------------------------- summary row
def test_staged_summary_row_uses_baseline_when_tuned_not_advancing():
    res = {
        "candidate_id": "x",
        "timeframe": "M15",
        "tuned_beats_baseline_oos": False,
        "tuned_params": {"breakout_lookback_bars": 5},
        "baseline_params": {"breakout_lookback_bars": 6},
        "test_baseline": {"go_nogo": True, "mean_sharpe": 0.4, "mean_pf": 1.3,
                          "windows_passed": 3, "total_windows": 5, "n_trades": 20},
        "test_tuned": {"go_nogo": False, "mean_sharpe": -1, "mean_pf": 0.5,
                       "windows_passed": 0, "total_windows": 5, "n_trades": 2},
        "quarantine_reasons": ["oos_negative_sharpe"],
    }
    row = ow.staged_summary_row("x-opt", "M15", res)
    assert row["candidate_id"] == "x-opt"
    assert row["go_nogo"] is True                       # baseline re-gated, not the quarantined variant
    assert row["params"] == {"breakout_lookback_bars": 6}
    assert row["quarantine_reasons"] == ["oos_negative_sharpe"]


def test_staged_summary_row_uses_tuned_when_advancing():
    res = {
        "candidate_id": "y",
        "timeframe": "M15",
        "tuned_beats_baseline_oos": True,
        "tuned_params": {"breakout_lookback_bars": 5},
        "baseline_params": {"breakout_lookback_bars": 6},
        "test_baseline": {"go_nogo": True, "mean_sharpe": 0.4, "mean_pf": 1.3,
                          "windows_passed": 3, "total_windows": 5, "n_trades": 20},
        "test_tuned": {"go_nogo": True, "mean_sharpe": 0.9, "mean_pf": 1.6,
                       "windows_passed": 4, "total_windows": 5, "n_trades": 25},
        "quarantine_reasons": [],
    }
    row = ow.staged_summary_row("y-opt", "M15", res)
    assert row["params"] == {"breakout_lookback_bars": 5}
    assert row["mean_sharpe"] == 0.9
