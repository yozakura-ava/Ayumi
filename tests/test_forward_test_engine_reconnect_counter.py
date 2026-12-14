"""Focused regressions for quiet-feed reconnect and breaker recovery (AC1-AC3)."""
from datetime import datetime, timedelta, timezone
from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock

from forex_bot.adapters.ctrader.forward_test_engine import ForwardTestEngine, ForwardTestHealth
from forex_bot.adapters.ctrader.connection_state import ConnectionState


def _engine(*, symbols=("EURUSD", "GBPUSD"), ages=None, attempts=0):
    now = datetime.now(timezone.utc)
    cfg = SimpleNamespace(
        symbols=list(symbols), stale_tick_threshold_sec=60.0,
        reconnect_delay_sec=0.0, sustained_ticks_window_sec=60.0,
        sustained_ticks_required=3,
        max_reconnect_attempts=5,
    )
    feed = SimpleNamespace(
        is_running=True,
        state_manager=SimpleNamespace(state=ConnectionState.CONNECTED),
    )
    engine = ForwardTestEngine.__new__(ForwardTestEngine)
    engine._running = True
    engine._market_feed = feed
    engine._config = cfg
    engine._cfg_symbols_normalized = {s.replace("/", "") for s in symbols}
    engine._health = ForwardTestHealth(
        last_tick_at=now, reconnection_attempts=attempts
    )
    engine._last_tick_by_symbol = {
        symbol.replace("/", ""): now - timedelta(seconds=age)
        for symbol, age in (ages or {}).items()
    }
    engine._lock = RLock()
    engine._reconnect_delay = 0.0
    engine._last_reconnect_attempt_at = 0.0
    engine._post_reconnect_at = None
    engine._post_reconnect_ticks = []
    engine._reconnect_stuck_at = None
    engine._stuck_reconnect_threshold_sec = 60.0
    engine._last_feed_quiet_warning_at = 0.0
    engine._attempt_reconnect = Mock()
    return engine


def test_one_fresh_pair_is_quiet_warning_not_reconnect(caplog):
    engine = _engine(ages={"EURUSD": 10, "GBPUSD": 120}, attempts=4)
    with caplog.at_level("WARNING", logger="ayumi.forward_test"):
        engine._check_connection_health()
    assert not engine._attempt_reconnect.called
    assert engine._health.reconnection_attempts == 0
    assert "WARNING FEED QUIET" in caplog.text
    assert "CRITICAL" not in caplog.text


def test_fully_silent_subscriptions_still_reconnect(caplog):
    engine = _engine(ages={"EURUSD": 120, "GBPUSD": 120}, attempts=4)
    engine._attempt_reconnect = ForwardTestEngine._attempt_reconnect.__get__(engine)
    with caplog.at_level("WARNING", logger="ayumi.forward_test"):
        engine._check_connection_health()
    assert engine._health.reconnection_attempts == 5
    assert engine._running is False
    assert "reconnecting" in caplog.text
    assert any(record.levelname == "CRITICAL" for record in caplog.records)


def test_fresh_cached_tick_does_not_bypass_when_session_is_not_connected():
    engine = _engine(symbols=("EURUSD",), ages={"EURUSD": 10}, attempts=2)
    engine._market_feed.state_manager.state = ConnectionState.RECONNECTING
    engine._check_connection_health()
    engine._attempt_reconnect.assert_called_once_with()
    assert engine._health.reconnection_attempts == 2


def test_authenticated_fresh_ticks_do_not_reconnect_or_reset_counter():
    engine = _engine(symbols=("EURUSD",), ages={"EURUSD": 10})
    engine._market_feed.state_manager.state = ConnectionState.AUTHENTICATED

    engine._check_connection_health()

    engine._attempt_reconnect.assert_not_called()
    assert engine._health.reconnection_attempts == 0


def test_authenticated_fully_silent_subscriptions_still_reconnect(caplog):
    engine = _engine(
        symbols=("EURUSD",), ages={"EURUSD": 120}, attempts=4
    )
    engine._market_feed.state_manager.state = ConnectionState.AUTHENTICATED
    engine._attempt_reconnect = ForwardTestEngine._attempt_reconnect.__get__(engine)

    with caplog.at_level("WARNING", logger="ayumi.forward_test"):
        engine._check_connection_health()

    assert engine._health.reconnection_attempts == 5
    assert engine._running is False
    assert "reconnecting" in caplog.text
    assert any(record.levelname == "CRITICAL" for record in caplog.records)


def test_real_ticks_after_reconnect_window_expiry_reset_counter_and_rate_limit_warning(caplog):
    engine = _engine(symbols=("EURUSD",), ages={"EURUSD": 120}, attempts=2)
    engine._health.last_tick_at = datetime.now(timezone.utc) - timedelta(seconds=120)
    engine._post_reconnect_at = __import__("time").monotonic() - 61.0
    engine._post_reconnect_ticks = [0.0]

    # The first health pass takes the real silent-feed reconnect path.
    engine._check_connection_health()
    engine._market_feed.state_manager.state = ConnectionState.CONNECTED
    engine._post_reconnect_at = __import__("time").monotonic() - 61.0

    engine._required_timeframes = []
    engine._tick_timestamps = []
    engine._tick_rate_window_sec = 10.0
    engine._resolve_symbol_name = Mock(return_value="EURUSD")
    engine._update_paper_trader_prices = Mock()
    engine._position_monitor = None
    engine._ladder = None
    engine._config.symbols = ["EURUSD"]
    engine._config.bar_period_minutes = 1
    engine._config.min_bars_for_evaluation = 999
    engine._bars = {}
    engine._current_bar = {}
    engine._bar_completed = {}
    tick = SimpleNamespace(
        timestamp=datetime.now(timezone.utc), bid=1.1, ask=1.1002,
        mid=1.1001, spread=0.0002,
    )
    engine._on_tick(tick)

    with caplog.at_level("WARNING", logger="ayumi.forward_test"):
        engine._check_connection_health()
        engine._check_connection_health()
    assert engine._health.reconnection_attempts == 0
    assert sum("WARNING FEED QUIET" in r.getMessage() for r in caplog.records) == 1


def test_threshold_remains_configurable():
    engine = _engine(symbols=("EURUSD",), ages={"EURUSD": 75})
    engine._config.stale_tick_threshold_sec = 120.0
    engine._check_connection_health()
    engine._attempt_reconnect.assert_not_called()
