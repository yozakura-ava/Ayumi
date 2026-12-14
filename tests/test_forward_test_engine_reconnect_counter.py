"""Focused regressions for quiet-feed reconnect and breaker recovery (AC1-AC3)."""
from datetime import datetime, timedelta, timezone
from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock

from forex_bot.adapters.ctrader.forward_test_engine import ForwardTestEngine, ForwardTestHealth


def _engine(*, symbols=("EURUSD", "GBPUSD"), ages=None, attempts=0):
    now = datetime.now(timezone.utc)
    cfg = SimpleNamespace(
        symbols=list(symbols), stale_tick_threshold_sec=60.0,
        reconnect_delay_sec=0.0, sustained_ticks_window_sec=60.0,
        sustained_ticks_required=3,
    )
    feed = SimpleNamespace(is_running=True)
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
    engine = _engine(ages={"EURUSD": 120, "GBPUSD": 120})
    with caplog.at_level("WARNING", logger="ayumi.forward_test"):
        engine._check_connection_health()
    engine._attempt_reconnect.assert_called_once_with()
    assert "reconnecting" in caplog.text
    assert "CRITICAL" not in caplog.text  # existing reconnect path owns this log


def test_later_ticks_reset_counter_after_reconnect_window_expired():
    engine = _engine(symbols=("EURUSD",), ages={"EURUSD": 10}, attempts=13)
    engine._post_reconnect_at = 0.0
    engine._post_reconnect_ticks = [0.0]
    engine._check_connection_health()
    assert engine._health.reconnection_attempts == 0
    assert engine._post_reconnect_at is None


def test_threshold_remains_configurable():
    engine = _engine(symbols=("EURUSD",), ages={"EURUSD": 75})
    engine._config.stale_tick_threshold_sec = 120.0
    engine._check_connection_health()
    engine._attempt_reconnect.assert_not_called()
