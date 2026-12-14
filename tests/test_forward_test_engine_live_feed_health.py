"""Live-feed health regressions for card 332f233c (AC5)."""

from datetime import datetime, timedelta, timezone
from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock

from forex_bot.adapters.ctrader.connection_state import (
    ConnectionState,
    ConnectionStateManager,
)
from forex_bot.adapters.ctrader.forward_test_engine import ForwardTestEngine, ForwardTestHealth


def _engine(feed, symbols=("EURUSD", "GBPUSD")):
    cfg = SimpleNamespace(
        symbols=list(symbols), stale_tick_threshold_sec=60.0,
        reconnect_delay_sec=0.0, sustained_ticks_window_sec=60.0,
        sustained_ticks_required=3, max_reconnect_attempts=5,
    )
    engine = ForwardTestEngine.__new__(ForwardTestEngine)
    engine._running = True
    engine._market_feed = feed
    engine._config = cfg
    engine._cfg_symbols_normalized = set(symbols)
    engine._health = ForwardTestHealth(
        last_tick_at=datetime.now(timezone.utc), reconnection_attempts=2,
    )
    engine._last_tick_by_symbol = {}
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


def test_real_feed_state_manager_subscribe_auth_tick_sequence_is_healthy():
    """Use the actual state machine sequence, not a CONNECTED-only mock."""
    state = ConnectionStateManager(name="recorded-live-feed")
    assert state.transition_to(ConnectionState.CONNECTING, "socket connected")
    assert state.transition_to(ConnectionState.CONNECTED, "transport ready")
    assert state.transition_to(ConnectionState.APP_AUTHENTICATING, "app auth")
    assert state.transition_to(ConnectionState.ACCT_AUTHENTICATING, "account auth")
    assert state.transition_to(ConnectionState.AUTHENTICATED, "auth response")
    assert state.transition_to(ConnectionState.SUBSCRIBING, "subscribe request")
    assert state.transition_to(ConnectionState.AUTHENTICATED, "subscribe response")

    now = datetime.now(timezone.utc)
    engine = _engine(SimpleNamespace(is_running=True, state_manager=state), ("EURUSD",))
    engine._health.last_tick_at = now
    engine._last_tick_by_symbol["EURUSD"] = now
    engine._check_connection_health()

    engine._attempt_reconnect.assert_not_called()
    assert engine._health.reconnection_attempts == 0


def test_recorded_multi_pair_stream_any_fresh_pair_is_healthy_but_dead_socket_reconnects():
    """Recorded multi-pair stream has one quiet pair; dead broker socket still trips."""
    now = datetime.now(timezone.utc)
    recorded_ticks = [
        ("EURUSD", now - timedelta(seconds=2)),
        ("EURUSD", now - timedelta(seconds=1)),
        ("GBPUSD", now - timedelta(seconds=120)),
    ]
    feed = SimpleNamespace(is_running=True, is_connected=True, _connection_failed=False)
    engine = _engine(feed)
    engine._health.last_tick_at = recorded_ticks[-2][1]
    engine._last_tick_by_symbol = dict(recorded_ticks)

    engine._check_connection_health()

    engine._attempt_reconnect.assert_not_called()
    assert engine._health.reconnection_attempts == 0

    feed._connection_failed = True
    engine._health.last_tick_at = now
    engine._check_connection_health()
    engine._attempt_reconnect.assert_called_once_with()
