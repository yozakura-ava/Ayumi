"""Symbol-aware pip sizing in the engine (card 69d44a16-0745-4bc8-9a10-4559171d08fb).

The engine used to size pips with the legacy price-magnitude heuristic
(``price >= 50 -> 0.01``), which mis-classifies XAUUSD (~2000 -> 0.01
instead of the cTrader gold pip 0.1).  Card 69d44a16 plumbs the instrument
symbol into the engine so the canonical lookup
(``utils.pip_value.pip_value_for_symbol``) decides the pip size.

Precedence implemented by this card:

* ``engine.base.EngineCore._close_trade``  -> trade symbol, else engine
  symbol (from config), else the legacy price heuristic.
* ``engine.mixins.ProgressiveSLMixin._pip_size_for`` -> trade symbol, else
  config symbol, else the legacy price heuristic.

The tests below pin that precedence, prove XAUUSD uses the canonical gold
pip, and prove the legacy fallback is preserved when no symbol is known.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from backtest.types import BacktestConfig
from core.config import BacktestConfig as CoreBacktestConfig
from core.types import Bar, ExitReason, SimulatedTrade, TradeDirection
from engine.base import EngineCore
from engine.mixins import ProgressiveSLMixin

# Canonical pip sizes (utils/pip_value.py).
XAU_PIP = 0.1
JPY_PIP = 0.01
EUR_PIP = 0.0001


def _trade(
    *,
    symbol: str | None = None,
    entry: float = 2000.0,
    lot: float = 100_000.0,
    direction: TradeDirection = TradeDirection.LONG,
) -> SimulatedTrade:
    """A trade with an explicit (or missing) instrument symbol."""
    return SimulatedTrade(
        entry_bar_index=0,
        direction=direction,
        entry_price=entry,
        stop_loss=entry - 1.0,
        take_profit_1=entry + 1.0,
        take_profit_2=entry + 2.0,
        take_profit_3=entry + 3.0,
        lot_size=lot,
        symbol=symbol,
    )


def _close(engine: EngineCore, trade: SimulatedTrade, exit_price: float) -> None:
    engine._close_trade(
        trade,
        bar_index=1,
        exit_time=datetime(2024, 1, 2, 10, 0, tzinfo=timezone.utc),
        exit_price=exit_price,
        reason=ExitReason.TAKE_PROFIT_1,
    )


def _bar(close: float, high: float | None = None, low: float | None = None) -> Bar:
    return Bar(
        time=datetime(2024, 1, 2, 10, 0, tzinfo=timezone.utc),
        open=close,
        high=high if high is not None else close,
        low=low if low is not None else close,
        close=close,
        volume=1000.0,
    )


# ---------------------------------------------------------------------------
# 1. Engine P&L: canonical symbol-aware pip sizing
# ---------------------------------------------------------------------------


class TestEnginePipSizing:
    def test_xauusd_uses_canonical_gold_pip(self) -> None:
        """XAUUSD at ~2000 must use pip 0.1 (10 pips), not the legacy 0.01.

        The legacy heuristic classified any price >= 50 as a JPY pair, so
        gold produced 10x the pip count it should have.
        """
        core = EngineCore(BacktestConfig(symbol="XAUUSD"))
        trade = _trade(symbol=None)

        _close(core, trade, exit_price=2010.0)

        assert trade.pips == pytest.approx(100.0)  # 10.0 / 0.1
        assert trade.pips != pytest.approx(1000.0)  # legacy heuristic

    def test_engine_symbol_used_when_trade_has_none(self) -> None:
        """Engine-level symbol (from config) is the fallback for the trade."""
        core = EngineCore(BacktestConfig(symbol="XAUUSD"))
        trade = _trade(symbol=None)

        _close(core, trade, exit_price=2010.0)

        assert trade.pips == pytest.approx(100.0)

    def test_trade_symbol_overrides_engine_symbol(self) -> None:
        """A trade-level symbol wins over the engine-level symbol."""
        core = EngineCore(BacktestConfig(symbol="EURUSD"))
        trade = _trade(symbol="XAUUSD")

        _close(core, trade, exit_price=2010.0)

        assert trade.pips == pytest.approx(100.0)  # XAUUSD pip 0.1, not EUR 0.0001

    def test_trade_symbol_overrides_engine_symbol_in_reverse(self) -> None:
        """Engine XAUUSD + trade EURUSD -> the trade's own symbol wins."""
        core = EngineCore(BacktestConfig(symbol="XAUUSD"))
        trade = _trade(symbol="EURUSD", entry=1.1000)

        _close(core, trade, exit_price=1.1010)

        assert trade.pips == pytest.approx(10.0)  # EURUSD pip 0.0001

    def test_jpy_pair_uses_canonical_jpy_pip(self) -> None:
        core = EngineCore(BacktestConfig(symbol="USDJPY"))
        trade = _trade(symbol=None, entry=150.0)

        _close(core, trade, exit_price=150.30)

        assert trade.pips == pytest.approx(30.0)  # 0.30 / 0.01

    def test_eurusd_unchanged(self) -> None:
        core = EngineCore(BacktestConfig(symbol="EURUSD"))
        trade = _trade(symbol=None, entry=1.1000)

        _close(core, trade, exit_price=1.1010)

        assert trade.pips == pytest.approx(10.0)

    def test_missing_symbol_preserves_legacy_fallback(self) -> None:
        """No symbol anywhere -> the legacy price heuristic is kept."""
        core = EngineCore(CoreBacktestConfig())
        trade = _trade(symbol=None)

        _close(core, trade, exit_price=2010.0)

        # Legacy heuristic: price >= 50 -> pip 0.01 -> 1000 pips.
        assert trade.pips == pytest.approx(1000.0)

    def test_spread_cost_uses_symbol_aware_pip(self) -> None:
        """The per-trade spread/slippage charge uses the symbol-aware pip.

        ``spread_dollars = (spread_pips + slippage_pips) * pip_size *
        lot_size``.  With the canonical gold pip (0.1) a 1-lot XAUUSD trade
        pays 2.0 pips * 0.1 * 100_000 = 20_000; the legacy heuristic (0.01)
        would have charged 2_000 — a 10x under-charge on every gold trade.
        """
        core = EngineCore(BacktestConfig(symbol="XAUUSD"))
        trade = _trade(symbol=None)

        _close(core, trade, exit_price=2010.0)

        assert core.total_spread_cost == pytest.approx(2.0 * XAU_PIP * 100_000.0)

    def test_profit_loss_is_consistent_with_symbol_aware_pip(self) -> None:
        """The dollar P&L stays consistent with the resolved pip size.

        ``profit_loss = pips * standard_lots * pip_size * UNITS_PER_LOT``
        with ``pips = (exit - entry) / pip_size``, i.e. the price move
        priced out at the standard-lot notional.
        """
        core = EngineCore(BacktestConfig(symbol="XAUUSD"))
        trade = _trade(symbol=None)

        _close(core, trade, exit_price=2010.0)

        expected = 100.0 * 1.0 * XAU_PIP * 100_000.0 - 3.5
        assert trade.profit_loss == pytest.approx(expected)


# ---------------------------------------------------------------------------
# 2. Progressive stop: symbol-aware pip size
# ---------------------------------------------------------------------------


class _SLHost(EngineCore, ProgressiveSLMixin):
    def __init__(self, config) -> None:
        EngineCore.__init__(self, config)
        ProgressiveSLMixin.__init__(self, config)


class TestProgressiveStopPipSizing:
    def test_break_even_stop_uses_canonical_gold_pip(self) -> None:
        host = _SLHost(BacktestConfig(symbol="XAUUSD"))
        trade = _trade(symbol=None)
        trade.take_profit_1 = 2000.5

        host._progressive_sl_update(trade, _bar(close=2000.4, high=2000.6, low=2000.3))

        # entry + 1 canonical gold pip (0.1), not entry + 0.01.
        assert trade.stop_loss == pytest.approx(2000.1)

    def test_break_even_stop_legacy_without_symbol(self) -> None:
        host = _SLHost(CoreBacktestConfig())
        trade = _trade(symbol=None)
        trade.take_profit_1 = 2000.5

        host._progressive_sl_update(trade, _bar(close=2000.4, high=2000.6, low=2000.3))

        assert trade.stop_loss == pytest.approx(2000.01)

    def test_pip_size_precedence_trade_then_config_then_legacy(self) -> None:
        host = _SLHost(BacktestConfig(symbol="XAUUSD"))

        # Trade symbol wins.
        assert host._pip_size_for(_trade(symbol="USDJPY", entry=150.0)) == pytest.approx(JPY_PIP)
        # Config symbol is the fallback.
        assert host._pip_size_for(_trade(symbol=None)) == pytest.approx(XAU_PIP)

        legacy_host = _SLHost(CoreBacktestConfig())
        # Legacy price heuristic when nothing is known.
        assert legacy_host._pip_size_for(_trade(symbol=None)) == pytest.approx(0.01)

    def test_config_symbol_used_when_trade_has_none(self) -> None:
        host = _SLHost(BacktestConfig(symbol="EURUSD"))

        assert host._pip_size_for(_trade(symbol=None, entry=1.1000)) == pytest.approx(EUR_PIP)
