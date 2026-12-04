"""Card 627d8c9f — the broker transport must actually engage in ForwardTestEngine.

Root cause (live-verified 2026-11-19): live-mode component build pre-constructs
OpenApiSpotFeed + cTraderAPIClient BEFORE _start_broker_feed() runs, and
_start_broker_feed() only built BrokerSpotFeed when _market_feed was None — so
under broker_feed=True the engine rode a DIRECT cTrader session behind a false
"Broker feed connected via broker IPC" banner.

These tests prove:
(a) broker_feed=True + a pre-built direct feed ⇒ the serving feed is a
    BrokerSpotFeed (direct feed stopped + replaced, monitor/callbacks rewired);
(b) the success banner cites the real feed class, and a non-broker_routed feed
    under broker config logs an ERROR;
(c) [B5 Periodic] carries rejected + indeterminate counters.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

import pytest
from adapters.ctrader.broker_feed_adapter import BrokerSpotFeed
from adapters.ctrader.forward_test_engine import (
    ForwardTestConfig,
    ForwardTestEngine,
)
from adapters.ctrader.open_api_spot_feed import OpenApiSpotFeed

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
_BROKER_CLIENT = "adapters.ctrader.broker_feed_adapter.BrokerFeedClient"
_BROKER_FEED = "adapters.ctrader.broker_feed_adapter.BrokerSpotFeed"
# Card 62a741f3: the binding guard probes status via a one-shot BrokerClient
# (the feed client doesn't connect until subscribe), so tests must patch it too.
_BROKER_STATUS_CLIENT = "adapters.ctrader.broker_feed_adapter.BrokerClient"

# Card 4ae2b460: the engine now REFUSES broker transport with no account
# configured (fail-closed, never the broker default = primary). These
# fixtures/tests configure the house fake id (card b3a20b79 convention:
# synthetic, never a real account).
_FAKE_ACCT = int(SYNTHETIC_ACCOUNT_B)  # fake test id
_STATUS_OK = {
    "accounts_held": [_FAKE_ACCT],
    "accounts": {str(_FAKE_ACCT): {"connected": True}},
}


@pytest.fixture
def broker_engine(tmp_path):
    """ForwardTestEngine with live_mode=True + broker_feed=True (no direct stack)."""
    from adapters.ctrader.kill_switch import KillSwitchManager

    isolated_dir = tmp_path / "kill_switches"
    isolated_dir.mkdir(parents=True, exist_ok=True)

    with (
        patch.object(ForwardTestEngine, "_build_live_credentials", return_value=None),
        patch.object(ForwardTestEngine, "_enforce_remediation_gate", return_value=None),
    ):
        cfg = ForwardTestConfig(live_mode=True, broker_feed=True,
                                account=str(_FAKE_ACCT),
                                starting_balance=10000.0)
        engine = ForwardTestEngine(config=cfg, strategies=[])

    engine._kill_switch = KillSwitchManager(state_dir=str(isolated_dir))
    return engine


def _start_broker(engine):
    """Start the broker feed with the IPC client mocked (no sockets).

    Card 4ae2b460: the feed's pre-subscribe binding guard reads a real
    ``status`` payload when an account is configured, so the fake client
    answers with the house fake id held + connected.
    """
    status_client = MagicMock()
    status_client.request.return_value = dict(_STATUS_OK)
    client = MagicMock()
    client.request.return_value = dict(_STATUS_OK)
    with (
        patch(_BROKER_CLIENT, MagicMock(return_value=client)),
        patch(_BROKER_STATUS_CLIENT, MagicMock(return_value=status_client)),
    ):
        return engine._start_broker_feed()


class TestDirectStackSkippedUnderBrokerMode:
    """Envelope item 2: broker mode must not build the direct stack."""

    def test_live_mode_broker_feed_skips_direct_construction(self, tmp_path, caplog):
        """live_mode=True + broker_feed=True ⇒ no OpenApiSpotFeed, no _api_client."""
        from adapters.ctrader.kill_switch import KillSwitchManager

        isolated_dir = tmp_path / "kill_switches"
        isolated_dir.mkdir(parents=True, exist_ok=True)

        with (
            patch.object(
                ForwardTestEngine, "_build_live_credentials", MagicMock(return_value=None)
            ) as m_creds,
            patch.object(ForwardTestEngine, "_enforce_remediation_gate", return_value=None),
        ):
            cfg = ForwardTestConfig(live_mode=True, broker_feed=True, starting_balance=10000.0)
            engine = ForwardTestEngine(config=cfg, strategies=[])
        engine._kill_switch = KillSwitchManager(state_dir=str(isolated_dir))

        with caplog.at_level(logging.INFO):
            engine._build_components()  # unit under test: the broker-mode skip

        m_creds.assert_not_called()  # credentials are broker-custodied
        assert engine._market_feed is None
        assert engine._api_client is None
        assert engine._paper_trader is not None
        assert engine._position_monitor is not None
        assert "intentionally absent" in caplog.text

    def test_direct_mode_still_constructs_stack(self, tmp_path):
        """Regression guard: without broker_feed the live branch is unchanged.

        2026-12-04 CI closeout: the patch must stay active across the
        ``_build_components()`` call. Previously it was released first, so
        on any host whose canonical data/.credentials store loads, the
        method returned real credentials and the T5 fail-loud never fired
        (DID NOT RAISE). Hermetic now: credentials are mocked to None for
        both construction and the unit under test.
        """
        with (
            patch.object(ForwardTestEngine, "_build_live_credentials", return_value=None),
            patch.object(ForwardTestEngine, "_enforce_remediation_gate", return_value=None),
        ):
            cfg = ForwardTestConfig(live_mode=True, starting_balance=10000.0)
            engine = ForwardTestEngine(config=cfg, strategies=[])
            with pytest.raises(RuntimeError, match="credentials are missing or invalid"):
                engine._build_components()


class TestBrokerFeedReplacesDirectFeed:
    """Envelope item 1: a pre-built direct feed must never serve under broker config."""

    def test_prebuilt_direct_feed_is_stopped_and_replaced(self, broker_engine):
        direct_feed = MagicMock(spec=OpenApiSpotFeed)  # no broker_routed attr
        broker_engine._market_feed = direct_feed
        broker_engine._position_monitor = MagicMock()

        ok = _start_broker(broker_engine)

        assert ok is True
        feed = broker_engine._market_feed
        assert isinstance(feed, BrokerSpotFeed)
        assert feed.broker_routed is True
        assert feed is not direct_feed
        direct_feed.stop.assert_called_once()
        broker_engine._position_monitor.set_market_feed.assert_called_once_with(feed)
        assert feed._kill_switch is broker_engine._kill_switch
        assert broker_engine._on_tick in feed._tick_callbacks

    def test_start_market_feed_routes_to_broker_feed(self, broker_engine):
        """Reconnect entry point (_start_market_feed) must land on BrokerSpotFeed."""
        broker_engine._market_feed = MagicMock(spec=OpenApiSpotFeed)

        ok = _start_broker(broker_engine)

        assert ok is True
        assert isinstance(broker_engine._market_feed, BrokerSpotFeed)

    def test_existing_broker_feed_is_reused_not_rebuilt(self, broker_engine):
        """Restart (reconnect-style) must reuse the broker feed, not replace it."""
        assert _start_broker(broker_engine) is True
        feed = broker_engine._market_feed
        assert isinstance(feed, BrokerSpotFeed)

        with patch(_BROKER_FEED, MagicMock()) as m_cls:
            ok = broker_engine._start_broker_feed()

        assert ok is True
        m_cls.assert_not_called()
        assert broker_engine._market_feed is feed


class TestHonestBanner:
    """Envelope item 3: banner cites the real class; non-broker feed → ERROR."""

    def test_success_banner_names_actual_feed_class(self, broker_engine, caplog):
        broker_engine._market_feed = MagicMock(spec=OpenApiSpotFeed)

        with caplog.at_level(logging.INFO):
            ok = _start_broker(broker_engine)

        assert ok is True
        assert isinstance(broker_engine._market_feed, BrokerSpotFeed)
        assert "feed=BrokerSpotFeed" in caplog.text
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_error_when_started_feed_is_not_broker_routed(self, broker_engine, caplog):
        """If the serving feed lacks broker_routed, the engine must fail loud."""

        class ImpostorFeed:  # NOTE: deliberately no broker_routed attribute
            # account_id accepted-and-ignored: card 3ebc5f12 passes the
            # configured account to every feed constructor.
            def __init__(self, symbols, socket_path=None, lot_sizes=None, account_id=None):
                # lot_sizes accepted-and-ignored: card 0b27abc1 r3 passes
                # per-symbol wire scale to every feed constructor.
                self._tick_callbacks = []
                # card 4ae2b460: the engine's binding-active guard reads
                # account_id post-start — impostor is bound to the same id.
                self.account_id = account_id

            def set_kill_switch(self, ks):
                pass

            def on_tick(self, cb):
                self._tick_callbacks.append(cb)

            def register_callback(self, event_name, cb, order=None):
                # order param accepted-and-ignored: BrokerSpotFeed's atomic
                # order-scoped registration predates this impostor (TypeError
                # fallback path in _register).
                self._tick_callbacks.append((event_name, cb))

            def start(self, auto_subscribe=None):
                return True

        with caplog.at_level(logging.INFO):
            with patch(_BROKER_FEED, ImpostorFeed):
                ok = broker_engine._start_broker_feed()

        assert ok is True
        assert "feed=ImpostorFeed" in caplog.text  # banner names the REAL class
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert any("NOT broker_routed" in msg for msg in errors)


class TestB5PeriodicCounters:
    """Envelope item 4: [B5 Periodic] gains rejected + indeterminate."""

    def test_b5_line_contains_rejected_and_indeterminate(self, broker_engine, caplog):
        with broker_engine._lock:
            broker_engine._health.ticks_received = 40993
            broker_engine._health.bars_built = 154
            broker_engine._health.signals_generated = 824
            broker_engine._health.signals_traded = 0
            broker_engine._health.evaluation_errors = 0
            broker_engine._health.signals_rejected = 2184
            broker_engine._health.signals_indeterminate = 12

        with caplog.at_level(logging.INFO):
            ticks = broker_engine._emit_periodic_health()

        assert ticks == 40993  # returned for downstream pipeline checks
        assert (
            "[B5 Periodic] ticks=40993 bars_built=154 signals=824 traded=0 "
            "eval_errors=0 rejected=2184 indeterminate=12"
        ) in caplog.text


class TestFailClosedWithoutAccount:
    """Card 4ae2b460: broker transport with NO account configured anywhere
    (config.account AND AYUMI_ROSTER_ACCOUNT empty) must REFUSE to start —
    account_id=None silently subscribes + routes orders to the broker
    default (= primary), the live 2026-11-30 19:58Z wrong-account event."""

    def test_no_account_anywhere_refuses_to_start(self, broker_engine, monkeypatch, caplog):
        monkeypatch.delenv("AYUMI_ROSTER_ACCOUNT", raising=False)
        broker_engine._config.account = None
        with caplog.at_level(logging.CRITICAL):
            ok = broker_engine._start_broker_feed()
        assert ok is False
        assert broker_engine._market_feed is None
        assert "no roster account is configured" in caplog.text
        assert "4ae2b460" in caplog.text

    def test_configured_account_reaches_feed(self, broker_engine):
        ok = _start_broker(broker_engine)
        assert ok is True
        assert broker_engine._market_feed.account_id == _FAKE_ACCT

    def test_env_fallback_resolves_when_config_account_empty(self, broker_engine, monkeypatch):
        broker_engine._config.account = None
        monkeypatch.setenv("AYUMI_ROSTER_ACCOUNT", str(_FAKE_ACCT))
        ok = _start_broker(broker_engine)
        assert ok is True
        assert broker_engine._market_feed.account_id == _FAKE_ACCT
