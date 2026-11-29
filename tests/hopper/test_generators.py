"""Tests for G2 Regime-Gap Finder and G5 Forward-Test Anomaly Detector (Wave 1)."""

import datetime as dt

from forex_bot.hopper.generators import ForwardTestAnomalyDetector, RegimeGapFinder
from forex_bot.hopper.generators.g2_regime_gap import find_regime_gaps
from forex_bot.hopper.generators.g5_forward_test_anomaly import detect_anomalies

NOW = dt.datetime(2026, 11, 1, 20, 0, tzinfo=dt.timezone.utc)


def test_g2_finds_empty_and_below_threshold_regimes():
    rows = [
        {"strategy": "srmr_plus", "regime": "TRENDING", "pf": 1.8, "trades": 200},
        {"strategy": "bb_rsi", "regime": "CHOPPY", "pf": 0.9, "trades": 80},
    ]
    gaps = find_regime_gaps(rows)
    regimes = {g.regime: g for g in gaps}
    assert set(regimes) == {"CHOPPY"}
    assert regimes["CHOPPY"].status == "below-threshold"
    assert regimes["CHOPPY"].best_pf == 0.9


def test_g2_qualified_regime_not_flagged():
    rows = [{"strategy": "s", "regime": "R", "pf": 1.5, "trades": 40}]
    assert find_regime_gaps(rows) == []


def test_g2_emits_linted_brief(tmp_path):
    rows = [{"strategy": "s", "regime": "CHOPPY", "pf": 0.8, "trades": 50}]
    briefs = RegimeGapFinder().emit_briefs(rows, provenance="test", now=NOW, write_dir=str(tmp_path))
    assert len(briefs) == 1
    name, text = briefs[0]
    assert name == "regime-gap-choppy.md"
    assert (tmp_path / name).exists()
    assert "trigger: date >=" in text
    assert "Does NOT touch production" in text


def test_g2_dedupes_known_slugs():
    rows = [{"strategy": "s", "regime": "CHOPPY", "pf": 0.8, "trades": 50}]
    f = RegimeGapFinder()
    first = f.emit_briefs(rows, provenance="t", now=NOW, known_slugs={"regime-gap-choppy.md"})
    assert first == []


def test_g5_sharpe_decay_detected():
    snap = {"strategy": "x", "baseline_sharpe": 1.2, "trailing_sharpe": 0.4}
    kinds = {a.kind for a in detect_anomalies(snap)}
    assert "sharpe_decay" in kinds


def test_g5_no_anomaly_on_healthy_snapshot():
    snap = {
        "strategy": "x",
        "baseline_sharpe": 1.2,
        "trailing_sharpe": 1.1,
        "session_win_rates": {"london": 58},
        "session_baselines": {"london": 60},
        "drawdown_30d_pct": 3.0,
        "recent_session_trade_counts": [30, 28, 31, 29, 30],
        "backtest_trade_rate": 30,
    }
    assert detect_anomalies(snap) == []


def test_g5_all_anomaly_types():
    snap = {
        "strategy": "y",
        "baseline_sharpe": 1.0,
        "trailing_sharpe": 0.3,
        "session_win_rates": {"london": 35},
        "session_baselines": {"london": 60},
        "drawdown_30d_pct": 7.5,
        "recent_session_trade_counts": [5, 4, 6, 5, 3],
        "backtest_trade_rate": 30,
    }
    kinds = {a.kind for a in detect_anomalies(snap)}
    assert kinds == {"sharpe_decay", "session_wr_divergence", "drawdown_breach", "trade_count_starvation"}


def test_g5_emits_linted_briefs(tmp_path):
    snaps = [{"strategy": "y", "baseline_sharpe": 1.0, "trailing_sharpe": 0.3}]
    briefs = ForwardTestAnomalyDetector().emit_briefs(snaps, now=NOW, write_dir=str(tmp_path))
    assert len(briefs) == 1
    name, text = briefs[0]
    assert name == "ft-anomaly-y-sharpe-decay.md"
    assert (tmp_path / name).exists()
    assert "trigger: date >=" in text


def test_g5_dedupes_known_strategy_kind_pairs():
    snaps = [{"strategy": "y", "baseline_sharpe": 1.0, "trailing_sharpe": 0.3}]
    briefs = ForwardTestAnomalyDetector().emit_briefs(
        snaps, now=NOW, known_keys={"y:sharpe_decay"}
    )
    assert briefs == []
