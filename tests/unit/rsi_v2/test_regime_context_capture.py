"""PartB-2 (card 9351d23d) regime/confidence context capture on trades.

Covers:
  * memo_meta_block carries a real regime_label with reason=None while
    entry_confidence STAYS null-with-reason (ConfluenceScorer deferred);
  * memo_meta_block degrades honestly (None + reason) when no label exists;
  * blend_runner folds M15 bars into a per-symbol H1 frame (4-by-count)
    and produces a RegimeDetector label matching an independent detector
    run on the same aggregated frame;
  * warm-up / insufficient history → label None (never a fabricated
    fallback such as the detector's QUIET default);
  * observational-only: label/detector failures never raise into the
    trading path and don't change orders;
  * the emitted fill row carries the regime label via sizing_meta.

Fixture-driven, no live services, tmp paths only (never the live ledger).
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

WORKTREE = Path.cwd()
SRC_FOREX_BOT = WORKTREE / "src" / "forex_bot"
if str(SRC_FOREX_BOT) not in sys.path:
    sys.path.insert(0, str(SRC_FOREX_BOT))

from forward_test.blend_runner import BlendForwardTestRunner  # noqa: E402
from rsi_v2.live_emission import memo_meta_block  # noqa: E402


# ── memo_meta_block contract ───────────────────────────────────────────

def test_memo_block_with_label_sets_regime_and_keeps_confidence_null():
    block = memo_meta_block(regime_label="trending")
    assert block["regime_label"] == "trending"
    assert block["regime_label_reason"] is None
    # PartB-3 deferral: entry_confidence stays machine-readable null.
    assert block["entry_confidence"] is None
    assert block["entry_confidence_reason"]


def test_memo_block_without_label_degrades_honestly():
    block = memo_meta_block()
    assert block["regime_label"] is None
    assert block["regime_label_reason"]  # honest reason string, not silent
    assert block["entry_confidence"] is None
    assert block["entry_confidence_reason"]


def test_memo_block_falsy_label_is_null_with_reason():
    block = memo_meta_block(regime_label="")
    assert block["regime_label"] is None
    assert block["regime_label_reason"]


# ── blend_runner H1 frame + label ──────────────────────────────────────

def _runner(tmp_path: Path) -> BlendForwardTestRunner:
    config = {
        "account_balance": 10_000.0,
        "risk_per_trade_pct": 0.005,
        "daily_risk_cap_pct": 0.03,
        "spread_pips": {},
        "state_path": str(tmp_path / "risk_state.json"),
        "stats_log_path": str(tmp_path / "signal_stats.jsonl"),
    }
    return BlendForwardTestRunner(config=config)


class _Bar:
    def __init__(self, ts, o, h, l, c, symbol="EURUSD"):
        self.time = ts
        self.open = o
        self.high = h
        self.low = l
        self.close = c
        self.symbol = symbol


def _m15_bars(n, start=100.0, slope=0.0, symbol="EURUSD",
              t0=datetime(2026, 11, 25, 0, 0, tzinfo=timezone.utc)):
    """Deterministic M15 bars; slope ramps the close upward (trend)."""
    bars = []
    px = start
    for i in range(n):
        px += slope
        bars.append(_Bar(t0 + timedelta(minutes=15 * i), px, px + 0.5,
                         px - 0.5, px, symbol))
    return bars


def test_h1_frame_aggregates_four_m15_bars_by_count(tmp_path):
    runner = _runner(tmp_path)
    bars = _m15_bars(12)
    runner.observe_bars_for_regime("EURUSD", bars)
    frame = runner._h1_frames["EURUSD"]
    assert len(frame["closes"]) == 3          # 12 M15 → 3 complete H1
    assert frame["part"] is None
    # H1 high = max of the 4-bar group; close = group's last close.
    assert frame["highs"][0] == max(b.high for b in bars[:4])
    assert frame["closes"][0] == bars[3].close


def test_repeated_windows_do_not_double_count(tmp_path):
    runner = _runner(tmp_path)
    bars = _m15_bars(12)
    runner.observe_bars_for_regime("EURUSD", bars)
    runner.observe_bars_for_regime("EURUSD", bars)  # same window again
    frame = runner._h1_frames["EURUSD"]
    assert len(frame["closes"]) == 3
    new_only = bars + _m15_bars(4, start=105.0,
                                t0=bars[-1].time + timedelta(minutes=15))
    runner.observe_bars_for_regime("EURUSD", new_only)  # overlapping window
    assert len(frame["closes"]) == 4


def test_regime_label_matches_independent_detector(tmp_path):
    from regime.detector import RegimeDetector
    runner = _runner(tmp_path)
    # 120 M15 bars → 30 H1 bars; steady uptrend exercises the classifier
    # without asserting WHICH regime — only that the runner's label equals
    # an independent detector run over the same aggregated frame.
    bars = _m15_bars(120, start=100.0, slope=0.05)
    runner.observe_bars_for_regime("EURUSD", bars)
    frame = runner._h1_frames["EURUSD"]
    expected_series = RegimeDetector().detect(
        frame["highs"], frame["lows"], frame["closes"])
    expected = str(expected_series.dropna().iloc[-1].value)
    label = runner._regime_label_for("EURUSD")
    assert label == expected
    assert label in {"trending", "choppy", "volatile", "quiet"}


def test_insufficient_history_gives_none_not_fabricated(tmp_path):
    runner = _runner(tmp_path)
    assert runner._regime_label_for("EURUSD") is None      # no frame at all
    runner.observe_bars_for_regime("EURUSD", _m15_bars(40))  # 10 H1 < 20
    assert runner._regime_label_for("EURUSD") is None
    assert runner._h1_frames["EURUSD"]["closes"]  # frame still maintained


def test_observational_failures_never_raise(tmp_path, monkeypatch):
    runner = _runner(tmp_path)
    # Broken detector import must not raise out of the label path.
    monkeypatch.setitem(sys.modules, "regime.detector", None)
    runner.observe_bars_for_regime("EURUSD", _m15_bars(120))
    assert runner._regime_label_for("EURUSD") is None
    # Malformed bars must not raise out of the frame update.
    runner.observe_bars_for_regime("EURUSD", [object(), "junk", None])
    runner.observe_bars_for_regime("EURUSD", [])
    assert runner._regime_label_for("EURUSD") is None


def test_entry_sizing_meta_carries_label_per_symbol(tmp_path):
    runner = _runner(tmp_path)
    runner.observe_bars_for_regime("EURUSD", _m15_bars(120, slope=0.05))
    meta = runner._entry_sizing_meta(risk_amount=50.0, lots=0.1,
                                     symbol="EURUSD")
    assert meta["regime_label"] is not None
    assert meta["regime_label_reason"] is None
    assert meta["entry_confidence"] is None          # PartB-3 deferral
    # Un-warmed symbol stays honest null-with-reason.
    meta2 = runner._entry_sizing_meta(risk_amount=50.0, lots=0.1,
                                      symbol="USDJPY")
    assert meta2["regime_label"] is None
    assert meta2["regime_label_reason"]
    # No symbol → honest null (never a cross-symbol label).
    meta3 = runner._entry_sizing_meta(risk_amount=50.0, lots=0.1)
    assert meta3["regime_label"] is None


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__])
