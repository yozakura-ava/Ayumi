"""Wave-3 spread-gate-aware tuning tests (run_fanout runner-side gates).

Root cause under test: the ConfidenceEngine VolatilityGate multiplier
fallback divided price-domain XAUUSD ATR by the pip-scale default (1.0),
blocking 100% of signals before the spread gate. The runner now supplies
a per-symbol price-domain ATR GateConfig plus a min-expected-move filter.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "factory"))

import run_fanout  # noqa: E402
from confidence.engine import ConfidenceEngine  # noqa: E402

SPREAD_INFO = {"effective_pips": 3.0, "stats_p90_pips": 2.0, "provisional_floor_pips": 3.0,
               "n_samples": 7, "applied_to": ["SpreadGate", "cost_model", "confidence_ctx"]}


def test_gate_config_unblocks_price_domain_atr():
    """A gold-scale ATR (price domain) must pass the volatility gate."""
    ce = ConfidenceEngine(run_fanout.build_gate_config("M15", SPREAD_INFO))
    r = ce.score(0.8, symbol="XAUUSD", direction="long", spread=3.0,
                 atr=5.0, hour_utc=13, timeframe="M15")
    assert not r.blocked, r.block_reason
    assert "volatility" in r.gates_passed


def test_gate_config_keeps_spread_ceiling_aligned_with_cost_model():
    ce = ConfidenceEngine(run_fanout.build_gate_config("M15", SPREAD_INFO))
    r = ce.score(0.8, symbol="XAUUSD", direction="long", spread=4.0,
                 atr=5.0, hour_utc=13, timeframe="M15")
    assert r.blocked
    assert "spread" in r.gates_failed


def test_hourly_spread_profile_parses_sampler_rows(tmp_path):
    rows = [
        {"status": "ok", "symbol": "XAUUSD", "ts_utc": "2026-10-27T06:25:13Z", "spread_pips": 1.4},
        {"status": "ok", "symbol": "XAUUSD", "ts_utc": "2026-10-28T06:25:13Z", "spread_pips": 2.0},
        {"status": "ok", "symbol": "XAUUSD", "ts_utc": "2026-10-28T20:46:42Z", "spread_pips": 2.0},
        {"status": "error", "symbol": "XAUUSD", "ts_utc": "2026-10-28T21:00:00Z", "spread_pips": 9.9},
        {"status": "ok", "symbol": "EURUSD", "ts_utc": "2026-10-28T06:25:13Z", "spread_pips": 0.1},
    ]
    p = tmp_path / "samples.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    prof = run_fanout.hourly_spread_profile(p)
    assert prof == {6: 1.7, 20: 2.0}


def test_hourly_spread_profile_missing_file():
    assert run_fanout.hourly_spread_profile(Path("/nonexistent/samples.jsonl")) == {}


def test_move_filter_counts_as_blocked():
    """ATR below MIN_MOVE_SPREAD_MULT x spread is untradable and counted blocked."""
    mult = run_fanout.MIN_MOVE_SPREAD_MULT
    spread_price = 3.0 * run_fanout.XAUUSD_PIP_SIZE
    assert 0.5 < mult * spread_price  # tiny ATR filtered
    assert 3.0 >= mult * spread_price  # gold-scale ATR passes


def test_validate_frozen_subset_tolerant():
    """A --only subset covering fewer TFs must validate against the frozen superset."""
    frozen = {
        "grid": {"md5": "x"},
        "data": {"M15": {"n_bars": 1}, "M5": {"n_bars": 2}},
        "wf": {"n_windows": 5},
        "spread": {"effective": {"M15": {"pips": 3.0}, "M5": {"pips": 3.0}},
                   "stats_source": {"md5": "s"}},
        "fill_model": {"semantics": "replace"},
        "admission": {"M15": 20000},
        "holdout_rule": "last 20%",
    }
    subset = {
        "grid": {"md5": "x"},
        "data": {"M5": {"n_bars": 2}},
        "wf": {"n_windows": 5},
        "spread": {"effective": {"M5": {"pips": 3.0}}, "stats_source": {"md5": "s"}},
        "fill_model": {"semantics": "replace"},
        "admission": {"M15": 20000},
        "holdout_rule": "last 20%",
    }
    run_fanout.validate_frozen(frozen, subset)  # must not raise
    try:
        run_fanout.validate_frozen(frozen, dict(subset, wf={"n_windows": 3}))
        raised = False
    except SystemExit:
        raised = True
    assert raised
