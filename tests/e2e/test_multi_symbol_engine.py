"""Tests for multi-symbol forward test engine (AYU-BUILD-003)."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from adapters.ctrader.forward_test_engine import ForwardTestConfig, ForwardTestEngine

# ── AC1: Multi-symbol config validation ──────────────────────────────────────


class TestForwardTestConfig:
    def test_single_symbol_defaults_to_list(self):
        cfg = ForwardTestConfig(symbol="GBPUSD")
        assert cfg.symbols == ["GBPUSD"]

    def test_explicit_symbols_list(self):
        cfg = ForwardTestConfig(symbol="GBPUSD", symbols=["GBPUSD", "USDJPY"])
        assert cfg.symbols == ["GBPUSD", "USDJPY"]

    def test_backward_compat_symbol_field(self):
        cfg = ForwardTestConfig(symbol="EURUSD")
        assert cfg.symbol == "EURUSD"
        assert cfg.symbols == ["EURUSD"]


# ── AC5: H4 in allowed timeframes ────────────────────────────────────────────


class TestAllowedTimeframes:
    def test_h4_in_allowed(self):
        assert 240 in ForwardTestEngine._ALLOWED_TIMEFRAMES

    def test_h1_still_allowed(self):
        assert 60 in ForwardTestEngine._ALLOWED_TIMEFRAMES

    def test_m15_still_allowed(self):
        assert 15 in ForwardTestEngine._ALLOWED_TIMEFRAMES

    def test_invalid_tf_rejected(self):
        cfg = ForwardTestConfig(symbol="GBPUSD", bar_period_minutes=30)
        # Card b761beaf scope-note: the engine's whitelist fail-fast was
        # converted from ``assert`` to ``raise ValueError`` (asserts are
        # stripped under ``python -O``; see ForwardTestEngine.__init__).
        # The old test still expected AssertionError — test drift, now
        # aligned with the documented raise.
        with pytest.raises(ValueError, match="not in allowed whitelist"):
            ForwardTestEngine(config=cfg, strategies=[])

    def test_h4_accepted(self):
        cfg = ForwardTestConfig(symbol="GBPUSD", bar_period_minutes=240)
        engine = ForwardTestEngine(config=cfg, strategies=[])
        assert engine is not None


# ── AC2/AC3: Tick routing and bar building ───────────────────────────────────


def _make_tick(symbol_id=1, bid=1.0, ask=1.0001, timestamp=None):
    from adapters.ctrader.market_data_feed import Tick

    return Tick(
        symbol_id=symbol_id,
        bid=bid,
        ask=ask,
        timestamp=timestamp or datetime.now(timezone.utc),
    )


def _make_engine(config, strategies=None):
    engine = ForwardTestEngine(config=config, strategies=strategies or [])
    engine._market_feed = MagicMock()
    engine._market_feed.is_running = True
    engine._market_feed.symbols = {
        1: type("SymInfo", (), {"name": "GBP/USD"})(),
        2: type("SymInfo", (), {"name": "USD/JPY"})(),
    }
    engine._market_feed.name_to_id = {"GBP/USD": 1, "USD/JPY": 2}
    return engine


class TestMultiSymbolTickRouting:
    def test_tick_routes_to_correct_symbol(self):
        cfg = ForwardTestConfig(symbol="GBPUSD", symbols=["GBPUSD", "USDJPY"])
        engine = _make_engine(cfg)

        # GBPUSD tick should resolve
        tick = _make_tick(symbol_id=1)
        assert engine._resolve_symbol_name(tick) == "GBPUSD"

        # USDJPY tick should resolve
        tick2 = _make_tick(symbol_id=2)
        assert engine._resolve_symbol_name(tick2) == "USDJPY"

    def test_tick_from_unconfigured_symbol_ignored(self):
        cfg = ForwardTestConfig(symbol="GBPUSD", symbols=["GBPUSD"])
        engine = _make_engine(cfg)

        tick = _make_tick(symbol_id=2)  # USDJPY
        assert engine._resolve_symbol_name(tick) is None


# ── AC4/AC9: Strategy-pair matching ──────────────────────────────────────────


class TestStrategyPairMatching:
    def test_strategy_only_evaluates_registered_pairs(self):
        from adapters.ctrader.signal_adapter import cTraderLiveAdapter
        from backtest.strategies import ISignalStrategy

        # Strategy that declares symbols
        strat = MagicMock(spec=ISignalStrategy)
        strat.name = "TestStrat"
        strat.symbols = ["GBPUSD"]

        adapter = cTraderLiveAdapter(
            paper_trader=MagicMock(),
            strategies=[strat],
            symbols=["GBPUSD", "USDJPY"],
        )

        # Should have adapter for GBPUSD but not USDJPY
        assert adapter.get_adapter("TestStrat", "GBPUSD") is not None
        assert adapter.get_adapter("TestStrat", "USDJPY") is None

    def test_strategy_without_symbols_attr_creates_none_failclosed(self):
        """Card b761beaf AC3-1: a strategy WITHOUT a truthy ``symbols``
        attribute is NOT paired with every feed symbol (that permissive
        fallback was the USDJPY-on-EURUSD mispair root). Fail-closed:
        zero adapters + loud ERROR naming the strategy."""
        from adapters.ctrader.signal_adapter import cTraderLiveAdapter
        from backtest.strategies import ISignalStrategy

        strat = MagicMock(spec=ISignalStrategy)
        strat.name = "UniversalStrat"
        # No .symbols attribute — must NOT create for all (fail-closed)

        adapter = cTraderLiveAdapter(
            paper_trader=MagicMock(),
            strategies=[strat],
            symbols=["GBPUSD", "USDJPY"],
        )

        assert adapter.get_adapter("UniversalStrat", "GBPUSD") is None
        assert adapter.get_adapter("UniversalStrat", "USDJPY") is None

    def test_strategy_without_symbols_attr_logs_error(self, caplog):
        """Card b761beaf AC3-1: the fail-closed refusal is LOUD (ERROR)."""
        import logging as _logging

        from adapters.ctrader.signal_adapter import cTraderLiveAdapter
        from backtest.strategies import ISignalStrategy

        strat = MagicMock(spec=ISignalStrategy)
        strat.name = "UniversalStrat"
        with caplog.at_level(_logging.ERROR):
            cTraderLiveAdapter(
                paper_trader=MagicMock(),
                strategies=[strat],
                symbols=["GBPUSD", "USDJPY"],
            )
        assert any(
            "NOT paired (fail-closed)" in rec.getMessage()
            and "UniversalStrat" in rec.getMessage()
            for rec in caplog.records
            if rec.levelno >= _logging.ERROR
        )


# ── Card b761beaf rin-r1 MEDIUM-1: single-symbol default-fill ───────────────


class _NoSymbolsStrategy:
    """Duck strategy with NO .symbols attribute (production raw-strategy
    shape: the 7 roster classes declare none)."""

    name = "RawStrat"


def _seed_eval_bars(engine, symbol: str, tf: int, count: int) -> None:
    """Seed finalized bars so _evaluate_strategies passes the threshold."""
    from datetime import datetime, timedelta, timezone

    base = datetime(2026, 11, 19, tzinfo=timezone.utc)
    bars = [
        SimpleNamespace(
            time=base + timedelta(minutes=tf * i), open=1.0, high=1.1,
            low=0.9, close=1.05, volume=100,
        )
        for i in range(count)
    ]
    key = ForwardTestEngine._bar_key(symbol, tf)
    engine._bars[key] = bars
    engine._current_bar[key] = None


class TestSingleSymbolDefaultFill:
    def test_single_symbol_engine_fills_symbolless_strategy(self):
        """rin-r1 MEDIUM-1: a SINGLE-symbol engine default-fills a
        strategy lacking .symbols with its one symbol BEFORE adapter
        construction — the evaluate path then reaches the strategy (an
        adapter exists). Cannot mispair: exactly one symbol exists."""
        from unittest.mock import MagicMock as _M

        from adapters.ctrader.signal_adapter import cTraderLiveAdapter

        cfg = ForwardTestConfig(symbol="GBPUSD")
        strategy = _NoSymbolsStrategy()
        engine = ForwardTestEngine(config=cfg, strategies=[strategy])
        assert not hasattr(strategy, "symbols")

        filled = engine._default_fill_single_symbol_strategies()
        assert filled == ["RawStrat"]
        assert strategy.symbols == ["GBPUSD"]

        # The filled roster builds the adapter → evaluation reaches it.
        adapter = cTraderLiveAdapter(
            paper_trader=_M(), strategies=engine._strategies,
            symbols=cfg.symbols,
        )
        assert adapter.get_adapter("RawStrat", "GBPUSD") is not None

    def test_filled_strategy_is_evaluated_on_bar_close(self):
        """End-to-end through _evaluate_strategies: after the single-symbol
        fill, the per-bar path resolves an adapter for the strategy (was:
        strict pairing silently evaluated NOTHING)."""
        cfg = ForwardTestConfig(symbol="GBPUSD")
        strategy = _NoSymbolsStrategy()
        engine = ForwardTestEngine(config=cfg, strategies=[strategy])
        engine._default_fill_single_symbol_strategies()

        live_adapter = MagicMock()
        per_symbol_adapter = MagicMock()
        per_symbol_adapter.evaluate_and_trade.return_value = None
        live_adapter.get_adapter.return_value = per_symbol_adapter
        engine._live_adapter = live_adapter

        _seed_eval_bars(engine, "GBPUSD", cfg.bar_period_minutes,
                        cfg.min_bars_for_evaluation)
        engine._evaluate_strategies("GBPUSD")

        live_adapter.get_adapter.assert_called_with("RawStrat", "GBPUSD")
        per_symbol_adapter.evaluate_and_trade.assert_called_once()

    def test_multi_symbol_engine_keeps_fail_closed_no_fill(self):
        """rin-r1 MEDIUM-1: MULTI-symbol engines do NOT fill (mispair
        root stays closed) — symbol-less strategy keeps zero adapters."""
        from adapters.ctrader.signal_adapter import cTraderLiveAdapter

        cfg = ForwardTestConfig(symbol="GBPUSD", symbols=["GBPUSD", "USDJPY"])
        strategy = _NoSymbolsStrategy()
        engine = ForwardTestEngine(config=cfg, strategies=[strategy])

        assert engine._default_fill_single_symbol_strategies() == []
        assert not hasattr(strategy, "symbols")

        adapter = cTraderLiveAdapter(
            paper_trader=MagicMock(), strategies=engine._strategies,
            symbols=cfg.symbols,
        )
        assert adapter._adapters == {}

    def test_multi_symbol_dead_evaluation_warns_once(self, caplog):
        """rin-r1 MEDIUM-1: on a multi-symbol engine, a symbol-less
        strategy's dead evaluation path logs a WARNING (was DEBUG — the
        silence hid the blast radius), exactly ONCE per (strategy,
        symbol) — no per-bar log spam."""
        import logging as _logging

        cfg = ForwardTestConfig(symbol="GBPUSD", symbols=["GBPUSD", "USDJPY"])
        strategy = _NoSymbolsStrategy()
        engine = ForwardTestEngine(config=cfg, strategies=[strategy])
        engine._default_fill_single_symbol_strategies()  # no-op (multi)

        live_adapter = MagicMock()
        live_adapter.get_adapter.return_value = None
        engine._live_adapter = live_adapter
        _seed_eval_bars(engine, "GBPUSD", cfg.bar_period_minutes,
                        cfg.min_bars_for_evaluation)

        with caplog.at_level(_logging.WARNING, logger="ayumi.forward_test"):
            engine._evaluate_strategies("GBPUSD")
            engine._evaluate_strategies("GBPUSD")  # second bar-close

        warns = [
            rec for rec in caplog.records
            if rec.levelno == _logging.WARNING
            and "No adapter for RawStrat" in rec.getMessage()
        ]
        assert len(warns) == 1, (
            f"expected exactly one dead-evaluation WARNING, got {len(warns)}"
        )


# ── AC7: Regression — single GBPUSD still works ─────────────────────────────


class TestRegressionSingleSymbol:
    def test_single_gbpusd_config(self):
        cfg = ForwardTestConfig(symbol="GBPUSD")
        engine = ForwardTestEngine(config=cfg, strategies=[])
        assert engine._config.symbols == ["GBPUSD"]

    def test_single_symbol_tick_routing(self):
        cfg = ForwardTestConfig(symbol="GBPUSD")
        engine = _make_engine(cfg)

        tick = _make_tick(symbol_id=1)
        assert engine._resolve_symbol_name(tick) == "GBPUSD"

    def test_bar_key_format(self):
        assert ForwardTestEngine._bar_key("GBPUSD", 60) == "GBPUSD:60"
        assert ForwardTestEngine._bar_key("USDJPY", 15) == "USDJPY:15"
