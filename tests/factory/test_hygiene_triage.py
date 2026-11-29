"""Tests for survivor-hygiene triage (sprint 2026-10-26-strategy-production phase 3, card 3d75cfd8).

Scale semantics (Rin review F1 rework): the WF Sharpe is ANNUALIZED
(quant/walk_forward.py scales by sqrt(trades_per_year)); the DSR math is
per-observation. Trials carrying trades_per_year are de-annualized before
DSR. Trials without TPY never get a manufactured p-value: clear losers die
via the TPY>=1 monotone bound (basis="bound"), anything at/above
E[maxSR|null] without TPY is HELD (held_scale_unverifiable), never passed.
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src"
sys.path.insert(0, str(SRC))

from forex_bot.factory.hygiene_triage import (  # noqa: E402
    benjamini_hochberg,
    field_size_finding,
    lowo_mean_sharpes,
    triage,
)


def _trial(cid, family, tf, sr, go, wp=3, tw=5, pf=1.8, wr=0.56, sig=100, windows=None, tpy=None):
    return {
        "schema": "aggregate_proxy_row_v1",
        "candidate_id": cid,
        "family": family,
        "timeframe": tf,
        "status": "completed",
        "aggregated": {
            "mean_sharpe": sr,
            "mean_pf": pf,
            "mean_win_rate": wr,
            "windows_passed": wp,
            "total_windows": tw,
        },
        "go_nogo": go,
        "n_signals": sig,
        "windows": windows,
        "n_trades": None,
        "trades_per_year": tpy,
    }


def test_wave1_style_killzone_cell_dsr_kills_all_nine_via_bound():
    """The real wave-1 pattern: 9 go/no-go TRUE trials with near-zero Sharpe, no TPY.

    With cell trials = 9, compute_dsr_n_trials = max(160, 3*9) = 160 and
    E[maxSR|null] ~ 2.69. Every |SR| <= 0.515 < E[maxSR], so the TPY>=1
    monotone bound kills all nine without manufacturing a p-value.
    """
    trials = []
    for lbl, sr in (("lbl6", 0.063), ("lbl12", 0.047), ("lbl8", -0.515)):
        for srng in ("srng8", "srng15", "srng25"):
            trials.append(
                _trial(f"killzone-mom-m15-{lbl}-{srng}", "killzone_momentum_grid", "M15", sr, True)
            )
    result = triage(trials)
    assert result["funnel"]["trials_total"] == 9
    assert result["funnel"]["survivors"] == 0
    assert result["funnel"]["killed_dsr_deflation"] == 9
    for row in result["rows"]:
        assert row["dsr_pvalue"] is None
        assert row["dsr_basis"] == "bound"
    cell = result["per_cell"]["killzone_momentum_grid:M15"]
    assert cell["n_trials_rule"] == 160
    assert cell["noop_axes"] == ["srng"]  # srng axis is a no-op; lbl is live
    assert cell["distinct_metric_vectors"] == 3
    assert field_size_finding(0)["triggered"] is True


def test_deannualized_false_discovery_killed():
    """Rin F1 scenario: annualized SR 40 (< the old 100 artifact cut) would
    have passed raw; de-annualized by TPY=10000 the per-trade SR is 0.4 -> p~1."""
    trials = [_trial("fam-m15-x1", "mystery_family", "M15", 40.0, True, tpy=10000.0)]
    result = triage(trials)
    row = result["rows"][0]
    assert result["funnel"]["survivors"] == 0
    assert "killed_dsr_deflation" in row["kill_reasons"]
    assert row["dsr_basis"] == "deannualized"
    assert row["dsr_pvalue"] is not None and row["dsr_pvalue"] > 0.5
    assert row["sr_scale"] == "per_trade_deannualized"


def test_deannualized_genuine_survivor_survives_with_plateau():
    """A genuinely strong per-trade Sharpe with a WF-cleared grid neighbor survives."""
    trials = [
        _trial("fam-m15-dc20-adx20", "donchian_breakout_grid", "M15", 5.0, True, tpy=1.0),
        _trial("fam-m15-dc30-adx20", "donchian_breakout_grid", "M15", 0.2, True),
        _trial("fam-m15-dc40-adx20", "donchian_breakout_grid", "M15", -1.0, False),
    ]
    result = triage(trials)
    assert result["funnel"]["survivors"] == 1
    assert result["survivors"] == ["fam-m15-dc20-adx20"]
    row = result["rows"][0]
    assert row["verdict"] == "survivor"
    assert row["dsr_basis"] == "deannualized"
    assert row["dsr_pvalue"] is not None and row["dsr_pvalue"] < 0.05
    assert row["neighbors_wf_cleared"] == ["fam-m15-dc30-adx20"]


def test_requires_scale_alignment_holds_never_passes():
    """High annualized SR without TPY must be HELD, never counted as survivor."""
    trials = [_trial("fam-m15-x2", "mystery_family", "M15", 50.0, True)]
    result = triage(trials)
    row = result["rows"][0]
    assert result["funnel"]["survivors"] == 0
    assert "held_scale_unverifiable" in row["kill_reasons"]
    assert "requires_scale_alignment" in row["flags"]


def test_lone_spike_killed_by_plateau_rule():
    """A survivor whose immediate grid neighbors all fail WF is overfit by construction."""
    trials = [
        _trial("fam-m15-dc20-adx20", "donchian_breakout_grid", "M15", 5.0, True, tpy=1.0),
        _trial("fam-m15-dc30-adx20", "donchian_breakout_grid", "M15", -0.5, False),
        _trial("fam-m15-dc20-adx30", "donchian_breakout_grid", "M15", -0.7, False),
    ]
    result = triage(trials)
    assert result["funnel"]["survivors"] == 0
    row = next(r for r in result["rows"] if r["candidate_id"] == "fam-m15-dc20-adx20")
    assert "killed_no_plateau" in row["kill_reasons"]


def test_clone_collapse_keeps_single_representative():
    """Identical metric vectors are one trial for field purposes."""
    trials = [
        _trial("fam-m15-dc20-adx20-srng8", "donchian_breakout_grid", "M15", 5.0, True, tpy=1.0),
        _trial("fam-m15-dc20-adx20-srng15", "donchian_breakout_grid", "M15", 5.0, True, tpy=1.0),
        _trial("fam-m15-dc30-adx20", "donchian_breakout_grid", "M15", 0.2, True),
    ]
    result = triage(trials)
    assert result["funnel"]["survivors"] == 1
    assert result["funnel"]["collapsed_near_clone"] == 1
    assert result["survivors"] == ["fam-m15-dc20-adx20-srng8"]


def test_diversity_cap_cells():
    """More than MAX_PER_CELL survivors in one cell are capped by rank."""
    trials = [
        _trial("fam-m15-dc20-adx20", "donchian_breakout_grid", "M15", 6.0, True, tpy=1.0),
        _trial("fam-m15-dc30-adx20", "donchian_breakout_grid", "M15", 5.5, True, tpy=1.0),
        _trial("fam-m15-dc40-adx20", "donchian_breakout_grid", "M15", 5.0, True, tpy=1.0),
    ]
    result = triage(trials)
    assert result["funnel"]["survivors"] == 2
    assert result["funnel"]["dropped_diversity_cap"] == 1
    assert set(result["survivors"]) == {"fam-m15-dc20-adx20", "fam-m15-dc30-adx20"}


def test_window_fragile_lowo_kill():
    """A survivor carried by a single golden window dies on leave-one-window-out."""
    windows = [
        {"idx": 0, "sharpe": 40.0},
        {"idx": 1, "sharpe": -1.0},
        {"idx": 2, "sharpe": -1.0},
        {"idx": 3, "sharpe": -1.0},
        {"idx": 4, "sharpe": -1.0},
    ]
    trials = [_trial("solo-m15-x1", "mystery_family", "M15", 7.2, True, wp=3, windows=windows)]
    result = triage(trials)
    assert result["funnel"]["survivors"] == 0
    row = result["rows"][0]
    assert "killed_window_fragile_lowo" in row["kill_reasons"]
    assert min(lowo_mean_sharpes({"windows": windows})) == -1.0


def test_benjamini_hochberg_reference_case():
    qs = benjamini_hochberg([0.001, 0.002, 0.5, 0.9])
    assert qs == [0.004, 0.004, 0.666667, 0.9]


def test_engine_artifact_flag_counted_across_all_rows():
    """Implausible |Sharpe| is flagged wherever it appears (Rin F3: not stage-scoped)."""
    trials = [
        _trial("srmr-plus-m15-x1", "srmr_plus_grid_v1", "M15", 403.757, False),
        _trial("fam-m15-ok1", "srmr_plus_grid_v1", "M15", 5.0, True, tpy=1.0),
    ]
    result = triage(trials)
    flagged = next(r for r in result["rows"] if r["candidate_id"] == "srmr-plus-m15-x1")
    assert "suspected_engine_artifact" in flagged["flags"]
    assert "flag_engine_artifact_implausible_sharpe" in flagged["kill_reasons"]
    assert result["funnel"]["flag_engine_artifact"] == 1
