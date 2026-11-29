"""Card 2079fe09 r1 rework regressions — mixed-tf / mixed-symbol roster.

F1 [BLOCKER]: ForwardTestEngine._required_timeframes must include the
base bar_period_minutes even when strategy_timeframes is non-empty —
otherwise the base-tf bar builder never runs and every base-tf roster
strategy silently stops evaluating.

F2 [MATERIAL]: the per-strategy loop must evaluate ONLY the current
strategy's adapter for the triggering symbol — never every adapter
against a foreign symbol's bars (the XAUUSD sanity bound admits forex
prices, so cross-symbol evaluation can fire wrong-symbol orders).

Engine-state tests only; no network, no credentials.

Run via:
    bash $AYUMI_ROOT/scripts/run_test_scope.sh \\
        tests/unit/adapters/ctrader/test_mixed_tf_roster_eval.py
"""

from __future__ import annotations

import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(REPO_ROOT / "src" / "forex_bot"), str(REPO_ROOT / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from adapters.ctrader.forward_test_engine import (  # noqa: E402
    ForwardTestConfig,
    ForwardTestEngine,
)
from backtest.engine import Bar  # noqa: E402


class _NamedFakeStrategy:
    """Minimal strategy stand-in: engine integration only needs .name and
    .config.symbol (the roster runner's _NamedStrategy inner strategies
    carry V2Config(symbol=...))."""

    def __init__(self, name: str, symbol: str = "USDJPY"):
        self.name = name
        self.config = type("Cfg", (), {"symbol": symbol})()

    def evaluate(self, state):
        return None


def _make_engine(strategies, strategy_timeframes=None, bar_minutes=5, min_bars=2):
    cfg = ForwardTestConfig(
        symbol="XAUUSD",
        symbols=["XAUUSD", "USDJPY"],
        bar_period_minutes=bar_minutes,
        min_bars_for_evaluation=min_bars,
        strategy_timeframes=strategy_timeframes,
        broker_feed=False,
        live_mode=False,
    )
    engine = ForwardTestEngine(config=cfg, strategies=strategies)
    return engine


def _bars(n, start=1.0, step=0.1):
    t0 = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
    return [
        Bar(time=t0 + timedelta(minutes=i), open=start, high=start + 0.2,
            low=start - 0.1, close=start + step, volume=100)
        for i in range(n)
    ]


# ── F1: base tf stays in the required set ────────────────────────────────────


def test_required_timeframes_include_base_tf_with_mixed_map():
    """Rin r1 F1: mapping only the M15 entry must NOT drop the M5 base —
    the 10 base strategies ride base bars via the strategy_tf_map default."""
    strategies = [
        _NamedFakeStrategy("m5-strategy [demo-roster]"),
        _NamedFakeStrategy("dc-rsi-htf-m15-dc26-htf80 [demo-roster]"),
    ]
    engine = _make_engine(
        strategies,
        strategy_timeframes={"dc-rsi-htf-m15-dc26-htf80 [demo-roster]": 15},
        bar_minutes=5,
    )
    assert engine._required_timeframes == {5, 15}


def test_required_timeframes_single_tf_unchanged():
    """No map -> exactly the base tf (pre-existing uniform-roster behavior)."""
    engine = _make_engine([_NamedFakeStrategy("a")], strategy_timeframes=None)
    assert engine._required_timeframes == {5}


# ── F2: no cross-symbol adapter evaluation ──────────────────────────────────


class _RecordingAdapter:
    def __init__(self, calls, strategy_name, symbol):
        self._calls = calls
        self._pair = (strategy_name, symbol)

    def evaluate_and_trade(self, state, spread=0.0, bid=0.0, ask=0.0):
        self._calls.append(self._pair)
        return None


class _RecordingAdapterBundle:
    def __init__(self):
        self.calls = []

    def get_adapter(self, strategy_name, symbol):
        return _RecordingAdapter(self.calls, strategy_name, symbol)


def _engine_ready_for_eval(engine, bars_per_key):
    with engine._lock:
        for key, bars in bars_per_key.items():
            engine._bars[key] = bars
            engine._current_bar[key] = None
    engine._live_adapter = _RecordingAdapterBundle()
    engine._rejection_cooldown_until = 0.0
    engine._eval_semaphore = threading.Semaphore(1)
    return engine


def test_eval_per_strategy_no_cross_symbol_contamination():
    """Rin r1 F2: a USDJPY M5 bar close evaluates ONLY the USDJPY M5
    strategy's adapter — the XAUUSD M15 adapter must never see USDJPY
    bars (and vice versa)."""
    m5 = _NamedFakeStrategy("m5-usdjpy [demo-roster]", symbol="USDJPY")
    m15 = _NamedFakeStrategy("dc-rsi-htf-m15-x [demo-roster]", symbol="XAUUSD")
    engine = _make_engine(
        [m5, m15],
        strategy_timeframes={"dc-rsi-htf-m15-x [demo-roster]": 15},
        bar_minutes=5,
    )
    engine = _engine_ready_for_eval(
        engine,
        {
            "USDJPY:5": _bars(10, start=150.0),
            "USDJPY:15": _bars(10, start=150.0),
            "XAUUSD:5": _bars(10, start=2600.0),
            "XAUUSD:15": _bars(10, start=2600.0),
        },
    )
    engine._evaluate_strategies("USDJPY")
    # Only the USDJPY strategy x USDJPY pair evaluated — once.
    assert engine._live_adapter.calls == [("m5-usdjpy [demo-roster]", "USDJPY")]

    engine._live_adapter.calls.clear()
    engine._evaluate_strategies("XAUUSD")
    assert engine._live_adapter.calls == [
        ("dc-rsi-htf-m15-x [demo-roster]", "XAUUSD")
    ]


def test_eval_missing_adapter_is_no_signal_not_cross_eval():
    """A strategy with no adapter for the triggering symbol yields a clean
    no-signal (eval counters still advance once) — never another adapter."""
    m5 = _NamedFakeStrategy("m5-usdjpy [demo-roster]", symbol="USDJPY")
    engine = _make_engine([m5], bar_minutes=5)
    engine = _engine_ready_for_eval(engine, {"USDJPY:5": _bars(10)})
    # Bundle returns None adapter for everything (simulating no pairs).
    engine._live_adapter = MagicMock()
    engine._live_adapter.get_adapter.return_value = None
    engine._evaluate_strategies("USDJPY")
    engine._live_adapter.get_adapter.assert_called_once_with(m5.name, "USDJPY")
    engine._live_adapter.evaluate_all_strategies.assert_not_called()
    assert engine._strategy_eval_counts[m5.name] == 1
