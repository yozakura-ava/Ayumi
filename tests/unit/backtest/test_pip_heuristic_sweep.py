"""Card 21d36232-3249-419c-b620-d31b51089ca1 — sweep remaining inline pip heuristics.

Step A (69d44a16, merged 6bf2710b) plumbed ``symbol`` to the engine P&L
point.  This card sweeps the remaining inline price-magnitude heuristics on
the Rin-listed family paths to the canonical source
(``PipCalculator.pip_size`` -> ``utils.pip_value.pip_value_for_symbol``):

* ``backtest/multi_strategy_engine.py`` — ``_open_trade_kelly`` sizing.
* ``backtest/runner.py`` — the four inline ``0.0001 if price < 50 else 0.01``
  sites in ``_run_window_backtest``.
* ``backtest/fill_model.py`` — ``_pip_size_for_price`` (now delegating).
* ``backtest/walk_forward_runner.py`` — the fill-model PnL deduction.
* ``backtest/vaps_engine.py`` — re-derived: the only ``0.0001`` on that file
  is ``_compute_atr``'s too-few-bars ATR default, NOT a pip heuristic; no
  change needed there.

Rin's step-A LOW is also closed here: the end-to-end test proves the symbol
survives ``run_strategy_walk_forward`` -> ``MultiStrategyBacktestEngine`` ->
``SimulatedTrade`` with XAUUSD pips on the canonical 0.1 gold pip basis.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SRC_FOREX_BOT = REPO / "src" / "forex_bot"
if str(SRC_FOREX_BOT) not in sys.path:
    sys.path.insert(0, str(SRC_FOREX_BOT))

from backtest.engine import Bar  # noqa: E402
from backtest.fill_model import _pip_size_for_price  # noqa: E402
from backtest import walk_forward_runner  # noqa: E402
from backtest.walk_forward_runner import (  # noqa: E402
    _apply_fill_model_to_trade,
    run_strategy_walk_forward,
)
from core.config import BacktestConfig  # noqa: E402
from core.pip import PipCalculator  # noqa: E402
from core.types import SimulatedTrade, StrategySignal, TradeDirection  # noqa: E402
from backtest.multi_strategy_engine import MultiStrategyBacktestEngine  # noqa: E402

XAU_PIP = 0.1  # canonical gold pip (utils/pip_value.py)
JPY_PIP = 0.01


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _RecordingSizer:
    """Stub ConfidencePositionSizer capturing the sizing basis."""

    def __init__(self) -> None:
        self.captured: list[tuple[float, float]] = []  # (stop_pips, pip_size)

    def get_risk_amount(self, confidence: float) -> float:
        return 100.0

    def get_lot_size(self, confidence: float, stop_pips: float, pip_size: float) -> float:
        self.captured.append((stop_pips, pip_size))
        return 0.01


def _xau_signal(entry: float = 2000.0, sl: float = 1990.0, tp1: float = 2010.0) -> StrategySignal:
    return StrategySignal(
        direction=TradeDirection.LONG,
        confidence=0.9,
        entry_price=entry,
        stop_loss=sl,
        take_profit_1=tp1,
        take_profit_2=tp1 + 5.0,
        take_profit_3=tp1 + 10.0,
        rationale="card 21d36232 synthetic signal",
    )


def _bar(close: float, at: datetime) -> Bar:
    return Bar(
        time=at,
        open=close,
        high=close,
        low=close,
        close=close,
        volume=1000.0,
    )


# ---------------------------------------------------------------------------
# 1. multi_strategy_engine._open_trade_kelly — symbol-aware sizing
# ---------------------------------------------------------------------------


class TestOpenTradeKellySizing:
    def test_uses_engine_symbol_not_price_heuristic(self) -> None:
        from backtest.strategies import ISignalStrategy

        class _Noop(ISignalStrategy):
            name = "noop"

            def evaluate(self, state):  # noqa: ANN001
                return None

        config = BacktestConfig()
        config.symbol = "XAUUSD"
        config.fill_model_config = object()  # truthy sentinel; slippage is stubbed
        engine = MultiStrategyBacktestEngine(config, [_Noop()], risk_sizer=_RecordingSizer())
        sizer = engine.risk_sizer
        at = datetime(2024, 1, 2, 12, 0, tzinfo=timezone.utc)
        trade = engine._open_trade_kelly(_xau_signal(), _bar(2000.0, at), 50)

        assert trade is not None
        assert sizer.captured, "sizing must have been consulted"
        stop_pips, pip_size = sizer.captured[0]
        # Canonical gold pip, NOT the legacy price>=50 heuristic (0.01).
        assert pip_size == pytest.approx(XAU_PIP)
        # risk 10.0 / 0.1 -> 100 stop pips (legacy would report 1000).
        assert stop_pips == pytest.approx(10.0 / XAU_PIP)

    def test_no_symbol_keeps_legacy_fallback(self) -> None:
        from backtest.strategies import ISignalStrategy

        class _Noop(ISignalStrategy):
            name = "noop"

            def evaluate(self, state):  # noqa: ANN001
                return None

        engine = MultiStrategyBacktestEngine(
            BacktestConfig(), [_Noop()], risk_sizer=_RecordingSizer()
        )
        sizer = engine.risk_sizer
        at = datetime(2024, 1, 2, 12, 0, tzinfo=timezone.utc)
        trade = engine._open_trade_kelly(_xau_signal(), _bar(2000.0, at), 50)

        assert trade is not None
        _, pip_size = sizer.captured[0]
        assert pip_size == pytest.approx(0.01)  # documented legacy fallback


# ---------------------------------------------------------------------------
# 2. fill_model._pip_size_for_price — canonical delegation
# ---------------------------------------------------------------------------


class TestFillModelPipSize:
    @pytest.mark.parametrize(
        ("price", "symbol", "expected"),
        [
            (2000.0, "XAUUSD", XAU_PIP),
            (2000.0, "GOLD", XAU_PIP),
            (150.0, "USDJPY", JPY_PIP),
            (1.1, "EURUSD", 0.0001),
            (50000.0, "BTCUSD", 1.0),
        ],
    )
    def test_symbol_aware(self, price: float, symbol: str, expected: float) -> None:
        assert _pip_size_for_price(price, symbol) == pytest.approx(expected)
        assert PipCalculator.pip_size(price, symbol) == pytest.approx(expected)

    def test_no_symbol_legacy_fallback(self) -> None:
        # Documented fallback: same branches as the removed inline heuristic.
        assert _pip_size_for_price(2000.0) == pytest.approx(0.01)
        assert _pip_size_for_price(1.1) == pytest.approx(0.0001)


# ---------------------------------------------------------------------------
# 3. walk_forward_runner fill-model deduction — symbol-aware basis
# ---------------------------------------------------------------------------


class TestApplyFillModelSymbol:
    def test_trade_symbol_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(walk_forward_runner, "compute_slippage_pips", lambda cfg, ctx: 2.0)
        config = BacktestConfig()
        config.symbol = "EURUSD"
        config.fill_model_config = object()  # truthy sentinel; slippage is stubbed
        trade = SimulatedTrade(
            entry_bar_index=0,
            direction=TradeDirection.LONG,
            entry_price=2000.0,
            lot_size=1.0,
            profit_loss=100.0,
            symbol="XAUUSD",
        )
        adjusted, applied = _apply_fill_model_to_trade(trade, config)
        assert applied
        # 2.0 pips at the XAUUSD 0.1 pip -> 0.2 price units per lot.
        assert adjusted == pytest.approx(100.0 - 2.0 * XAU_PIP * 1.0)

    def test_config_symbol_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(walk_forward_runner, "compute_slippage_pips", lambda cfg, ctx: 2.0)
        config = BacktestConfig()
        config.symbol = "XAUUSD"
        config.fill_model_config = object()  # truthy sentinel; slippage is stubbed
        trade = SimulatedTrade(
            entry_bar_index=0,
            direction=TradeDirection.LONG,
            entry_price=2000.0,
            lot_size=1.0,
            profit_loss=100.0,
        )
        adjusted, applied = _apply_fill_model_to_trade(trade, config)
        assert applied
        assert adjusted == pytest.approx(100.0 - 2.0 * XAU_PIP * 1.0)


# ---------------------------------------------------------------------------
# 4. Source invariants — no inline heuristic remains on the B file list
# ---------------------------------------------------------------------------

_B_FILES = [
    "src/forex_bot/backtest/multi_strategy_engine.py",
    "src/forex_bot/backtest/runner.py",
    "src/forex_bot/backtest/fill_model.py",
    "src/forex_bot/backtest/walk_forward_runner.py",
    "src/forex_bot/backtest/vaps_engine.py",
]


class TestSourceInvariants:
    def test_no_pipcalculator_pip_value_calls(self) -> None:
        for rel in _B_FILES:
            src = (REPO / rel).read_text()
            assert "PipCalculator.pip_value(" not in src, f"{rel} still calls the legacy heuristic"

    def test_no_inline_price50_pip_heuristic(self) -> None:
        for rel in _B_FILES:
            src = (REPO / rel).read_text()
            assert "0.0001 if" not in src, f"{rel} still carries an inline pip heuristic"

    def test_fill_model_delegates_to_canonical(self) -> None:
        src = (REPO / "src/forex_bot/backtest/fill_model.py").read_text()
        assert "return PipCalculator.pip_size(price, symbol)" in src

    def test_runner_uses_symbol_aware_lookup(self) -> None:
        src = (REPO / "src/forex_bot/backtest/runner.py").read_text()
        assert "PipCalculator.pip_size(" in src
        assert "_pip_symbol" in src

    def test_validation_runner_passes_symbol(self) -> None:
        src = (REPO / "src/forex_bot/factory/validation_runner.py").read_text()
        assert "symbol=candidate.pair" in src


# ---------------------------------------------------------------------------
# 5. End-to-end through the walk-forward hop (Rin step-A LOW)
# ---------------------------------------------------------------------------


class TestWalkForwardHop:
    def test_symbol_reaches_engine_and_trades(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from backtest.strategies import ISignalStrategy

        captured: dict = {}

        class _AlwaysLong(ISignalStrategy):
            name = "always_long_21d36232"

            def evaluate(self, state):  # noqa: ANN001
                return _xau_signal()

        class _RecordingEngine(MultiStrategyBacktestEngine):
            def run_all_strategies(self, bars):
                result = super().run_all_strategies(bars)
                captured["config_symbol"] = self.config.symbol
                trades = []
                for res in result.values():
                    trades.extend(res.metrics.trades)
                captured["trades"] = trades
                return result

        monkeypatch.setattr(
            walk_forward_runner, "MultiStrategyBacktestEngine", _RecordingEngine
        )

        start = datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc)
        # 2000 hourly bars; every bar after the first spans 1988..2012 so any
        # open long hits TP1 (2010) or SL (1990) and closes with a nonzero
        # pip span resolved on the XAUUSD 0.1 basis.
        bars = [
            Bar(
                time=start + timedelta(hours=i),
                open=2000.0,
                high=2012.0 if i > 0 else 2000.0,
                low=1988.0 if i > 0 else 2000.0,
                close=2000.0,
                volume=1000.0,
            )
            for i in range(2000)
        ]

        sizer = _RecordingSizer()
        result = run_strategy_walk_forward(
            bars=bars,
            strategy_factory=_AlwaysLong,
            pair="XAUUSD",
            n_windows=3,
            initial_balance=10_000.0,
            risk_sizer=sizer,
        )

        assert result is not None
        # The hop: validation-side symbol lands on the engine config...
        assert captured.get("config_symbol") == "XAUUSD"
        # ...and on the SimulatedTrade, with pips on the 0.1 gold basis.
        trades = captured.get("trades") or []
        assert trades, "expected at least one closed trade through the hop"
        trade = trades[0]
        assert getattr(trade, "symbol", None) == "XAUUSD"
        if trade.exit_price:
            pip_span = trade.exit_price - trade.entry_price
            if trade.direction == TradeDirection.LONG:
                expected_pips = pip_span / XAU_PIP
            else:
                expected_pips = -pip_span / XAU_PIP
            assert trade.pips == pytest.approx(expected_pips, rel=1e-6)
