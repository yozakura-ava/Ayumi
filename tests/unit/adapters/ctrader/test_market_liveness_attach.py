"""Card 003367a8 — crypto monitor symbols attach validation + data-flow liveness.

Three seams added on the cTrader-native build (Owner correction
2026-11-15T15:47:26Z):

1. ``_missing_broker_symbols`` — empirical availability check: a configured
   symbol the broker did not subscribe must fail LOUDLY at attach (exit 2),
   never silently write zero bars forever.
2. ``ConnectionManager.record_market_liveness`` — any tick on the shared
   feed resets the watchdog's MARKET_DATA silence tracker, so weekend
   crypto tick flow stops the exit-3 idle cycle (AC5) while a truly dead
   feed still escalates.
3. Unit-file contract: ``deploy/systemd/ayumi-engine.service`` carries the
   six-symbol book including BTCUSD,ETHUSD on the same session (15/30/60).

Also guards the rider disposition: scripts/discover_symbols.py is REMOVED
(dead import of the never-merged adapters.ctrader.symbol_discovery) and
stays removed with no runtime-import danglers.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from adapters.ctrader.connection_manager import ConnectionManager
from adapters.ctrader.connection_state import (
    ConnectionState,
    ConnectionStateManager,
)
from storage.market_duckdb_writer import _missing_broker_symbols

REPO_ROOT = Path(__file__).resolve().parents[4]


# ── seam 1: empirical attach validation ──────────────────────────────────────


class _FakeFeed:
    def __init__(self, subscribed: set[str] | None):
        self._subscribed = subscribed

    def subscribed_symbol_names(self) -> set[str]:
        assert self._subscribed is not None
        return set(self._subscribed)


class _FakeFeedNoAccessor:
    """Feed predating the accessor — cannot be verified -> fail loud."""


def test_attach_check_all_subscribed_passes():
    feed = _FakeFeed({"EURUSD", "GBPUSD", "USDJPY", "XAUUSD", "BTCUSD", "ETHUSD"})
    assert _missing_broker_symbols(
        feed, ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD", "BTCUSD", "ETHUSD")
    ) == []


def test_attach_check_reports_missing_crypto_only():
    feed = _FakeFeed({"EURUSD", "GBPUSD", "USDJPY", "XAUUSD"})
    assert _missing_broker_symbols(feed, ("EURUSD", "BTCUSD", "ETHUSD")) == [
        "BTCUSD",
        "ETHUSD",
    ]


def test_attach_check_without_accessor_fails_loud_not_silent():
    # A feed that cannot report its subscription must NOT pass silently:
    # unverifiable == every configured symbol missing (loud exit upstream).
    assert _missing_broker_symbols(_FakeFeedNoAccessor(), ("BTCUSD",)) == ["BTCUSD"]


def test_run_mode_broker_subscription_is_feed_attach_check(monkeypatch, tmp_path):
    """CB2 (card d7776922): run mode is a broker feed CLIENT — there is no
    consumer-side session/attach seam anymore. Subscription happens via the
    broker IPC; the broker refuses an inoperable session (fail-closed).
    The old direct-feed symbol-attach check (_missing_broker_symbols) above
    remains as a unit seam for the CB3 broker-side source wiring."""
    import types

    refused: dict = {}

    class _RefusingClient:
        def __init__(self, **kw):
            pass

        def subscribe(self, channels, symbols):
            refused["channels"] = channels
            refused["symbols"] = list(symbols)
            raise __import__(
                "ctrader_broker", fromlist=["BrokerProtocolError"]
            ).BrokerProtocolError("session not operational", error_code="E_NOT_CONNECTED")

        def close(self):
            pass

    import ctrader_broker as broker_pkg
    monkeypatch.setattr(broker_pkg, "BrokerFeedClient", _RefusingClient)
    from storage.market_duckdb_writer import run_live_acquisition

    rc = run_live_acquisition(
        ["--db", str(tmp_path / "unused.duckdb"), "--symbols", "EURUSD,BTCUSD"]
    )
    assert rc == 3  # transient: supervisor retries once the broker session is up
    assert refused["channels"] == ["bar", "tick"]
    assert {s.upper() for s in refused["symbols"]} == {"EURUSD", "BTCUSD"}


# ── seam 2: data-flow liveness stops the silence escalation ─────────────────


def _authenticated_manager() -> tuple[ConnectionManager, ConnectionStateManager]:
    mgr = ConnectionManager()
    state = ConnectionStateManager("market_data-test")
    for step in (
        ConnectionState.CONNECTING,
        ConnectionState.CONNECTED,
        ConnectionState.APP_AUTHENTICATING,
        ConnectionState.ACCT_AUTHENTICATING,
        ConnectionState.AUTHENTICATED,
    ):
        assert state.transition_to(step, reason="test-drive"), step
    mgr.register("market_data", state)
    return mgr, state


def test_watchdog_without_liveness_escalates_to_failed():
    """Regression anchor: the pre-card behavior — tracker silence grows from
    registration, DEGRADED then FAILED fire, and the writer loop reads
    failed=True (the weekend exit-3 cycle)."""
    mgr, state = _authenticated_manager()
    mgr.start_watchdog(degraded_threshold=0.3, failed_threshold=0.8, poll_interval=0.05)
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if state.state is ConnectionState.FAILED:
                break
            time.sleep(0.05)
        assert state.state is ConnectionState.FAILED
    finally:
        mgr.stop_watchdog()


def test_record_market_liveness_keeps_connection_authenticated():
    """AC5 semantics: tick-flow liveness (crypto 24/7) resets the tracker so
    no DEGRADED/FAILED ever fires and the writer loop never exits 3."""
    mgr, state = _authenticated_manager()
    mgr.start_watchdog(degraded_threshold=0.3, failed_threshold=0.8, poll_interval=0.05)
    stop = threading.Event()

    def feed_ticks():
        while not stop.wait(0.05):
            mgr.record_market_liveness()

    thread = threading.Thread(target=feed_ticks, daemon=True)
    thread.start()
    try:
        time.sleep(1.5)  # >> failed_threshold(0.8s) without liveness
        assert state.state is ConnectionState.AUTHENTICATED
        assert state.is_operational
    finally:
        stop.set()
        thread.join(timeout=1.0)
        mgr.stop_watchdog()


def test_record_market_liveness_noop_without_watchdog():
    mgr, _state = _authenticated_manager()
    # No start_watchdog(): must not raise, must not create a watchdog.
    mgr.record_market_liveness()
    assert mgr._watchdog is None


# ── seam 3: unit file carries the crypto symbol extension ────────────────────


def test_unit_file_symbols_include_crypto_on_same_session():
    unit = (REPO_ROOT / "deploy" / "systemd" / "ayumi-engine.service").read_text(
        encoding="utf-8"
    )
    exec_line = next(
        line for line in unit.splitlines() if line.startswith("ExecStart=")
    )
    assert "--symbols EURUSD,GBPUSD,USDJPY,XAUUSD,BTCUSD,ETHUSD" in exec_line
    assert "--timeframes 15,30,60" in exec_line
    # Same single unit/process/session: no second writer process anywhere.
    assert exec_line.count("market_duckdb_writer") == 1
    # Live service checkout untouched: unit still runs FROM wt/36b7e91f-service.
    assert "wt/36b7e91f-service" in unit


# ── rider: discover_symbols.py removed, stays removed ────────────────────────


def test_rider_discover_symbols_script_removed():
    assert not (REPO_ROOT / "scripts" / "discover_symbols.py").exists()


def test_rider_no_runtime_import_danglers():
    """backfill.py's symbol_discovery reference is TYPE_CHECKING-only and the
    old discovery tests are module-level skips — both import cleanly."""
    from forex_bot.data import backfill  # must import without symbol_discovery

    assert hasattr(backfill, "VALID_TIMEFRAMES")
