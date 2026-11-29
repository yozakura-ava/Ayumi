"""Fill-model passthrough in walk-forward (card 323564c1).

Sprint 2026-10-26 strategy-production phase 2.  Targeted tests for the
cost-aware fan-out change: ``run_strategy_walk_forward`` accepts
``fill_model_config`` and applies REPLACE semantics — the legacy flat
``slippage_pips`` charge is zeroed and the restored slippage fill model's
per-trade slippage is deducted in the trade-record pass — mirroring
``EnhancedBacktestEngine._calculate_pnl`` (card 71e7b0b1 wiring).
"""

from __future__ import annotations

import inspect
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from forex_bot.backtest.engine import TradeDirection
from forex_bot.backtest.fill_model import (
    SlippageConfig,
    SlippageContext,
    TradeSide,
    _pip_size_for_price,
    compute_slippage_pips,
)
from forex_bot.backtest.types import BacktestConfig, Bar
from forex_bot.backtest.walk_forward_runner import (
    _apply_fill_model_to_trade,
    run_strategy_walk_forward,
)

# ---------------------------------------------------------------------------
# Helpers


def _trade(pnl=100.0, entry=2400.0, lots=0.5, direction=TradeDirection.LONG):
    return SimpleNamespace(
        profit_loss=pnl, entry_price=entry, lot_size=lots, direction=direction
    )


def _config_with_fill(fill=None) -> BacktestConfig:
    cfg = BacktestConfig(starting_balance=10_000, spread_pips=3.0, pair="XAUUSD")
    cfg.slippage_pips = 0.5
    if fill is not None:
        cfg.fill_model_config = fill
        cfg.slippage_pips = 0.0
    return cfg


# ---------------------------------------------------------------------------
# _apply_fill_model_to_trade


def test_no_fill_config_passthrough():
    out, applied = _apply_fill_model_to_trade(_trade(pnl=123.5), _config_with_fill(None))
    assert applied is False
    assert out == pytest.approx(123.5)


def test_fixed_model_deduction_exact():
    fill = SlippageConfig()  # FIXED, base 0.2 pips
    trade = _trade(pnl=100.0, entry=2400.0, lots=0.5, direction=TradeDirection.LONG)
    expected_pips = compute_slippage_pips(
        fill, SlippageContext(price=2400.0, side=TradeSide.BUY, trade_lots=0.5)
    )
    expected = 100.0 - expected_pips * _pip_size_for_price(2400.0) * 0.5
    out, applied = _apply_fill_model_to_trade(trade, _config_with_fill(fill))
    assert applied is True
    assert abs(out - expected) < 1e-12
    # XAUUSD pip size at 2400.0 is 0.01, so the deduction must be strictly
    # positive and small relative to the trade PnL.
    assert 0.0 < 100.0 - out < 1.0


def test_short_side_uses_sell_context():
    fill = SlippageConfig()
    short_trade = _trade(pnl=80.0, direction=TradeDirection.SHORT)
    expected_pips = compute_slippage_pips(
        fill, SlippageContext(price=2400.0, side=TradeSide.SELL, trade_lots=0.5)
    )
    expected = 80.0 - expected_pips * _pip_size_for_price(2400.0) * 0.5
    out, applied = _apply_fill_model_to_trade(short_trade, _config_with_fill(fill))
    assert applied is True
    assert abs(out - expected) < 1e-12


def test_string_direction_long_accepted():
    out, applied = _apply_fill_model_to_trade(
        _trade(direction="long"), _config_with_fill(SlippageConfig())
    )
    assert applied is True
    assert out < 100.0


def test_missing_lot_size_passthrough():
    out, applied = _apply_fill_model_to_trade(
        _trade(lots=0.0), _config_with_fill(SlippageConfig())
    )
    assert applied is False
    assert out == pytest.approx(100.0)


# ---------------------------------------------------------------------------
# run_strategy_walk_forward surface


def test_signature_accepts_fill_model_config_default_none():
    params = inspect.signature(run_strategy_walk_forward).parameters
    assert "fill_model_config" in params
    assert params["fill_model_config"].default is None


def test_walk_forward_smoke_with_fill_config_no_crash():
    """Zero-signal WF run with a fill config exercises the replace-semantics
    config path end-to-end (flat slippage zeroed, record pass deducts 0
    trades) without changing window bookkeeping."""

    class _NoSignalStrategy:
        name = "nosignal"

        def reset(self):
            pass

        def evaluate(self, state):
            return None

    start = datetime(2026, 1, 5, tzinfo=timezone.utc)
    bars = [
        Bar(
            time=start + timedelta(hours=i),
            open=2400.0 + 0.1 * (i % 10),
            high=2401.5 + 0.1 * (i % 10),
            low=2398.5 + 0.1 * (i % 10),
            close=2400.5 + 0.1 * (i % 10),
            volume=1000.0,
        )
        for i in range(180)
    ]
    results = run_strategy_walk_forward(
        bars=bars,
        strategy_factory=lambda: _NoSignalStrategy(),
        pair="XAUUSD",
        n_windows=3,
        spread_pips=3.0,
        commission_per_lot=3.5,
        fill_model_config=SlippageConfig(),
    )
    assert results is not None
    assert len(results.per_window) == 3

