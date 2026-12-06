"""Regression coverage for blend position mirroring and SL/TP closure.

The blend runner registers risk under a canonical strategy/timestamp identity.  A
paper execution callback can carry a synthetic default identity; the mapping
boundary must still resolve the canonical identity and make the position
visible to the paper order manager's price loop.
"""

from __future__ import annotations

import sys
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from adapters.ctrader.forward_test_engine import ForwardTestConfig, ForwardTestEngine
from adapters.ctrader.models import Position, PositionStatus, TradeDirection
from adapters.ctrader.paper_trader import PaperTrader
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOATradeSide
from forward_test.blend_runner import BlendForwardTestRunner

# Card 4ae2b460: broker transport is fail-closed without a configured
# account — house fake id (card b3a20b79 convention: synthetic, never a
# real account).
from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_B

FAKE_ACCT = int(SYNTHETIC_ACCOUNT_B)


def _runner(tmp_path) -> BlendForwardTestRunner:
    return BlendForwardTestRunner(
        config={
            "account_balance": 10_000.0,
            "risk_per_trade_pct": 0.005,
            "daily_risk_cap_pct": 0.05,
            "spread_pips": {},
            "state_path": str(tmp_path / "blend-risk.json"),
            "stats_log_path": str(tmp_path / "blend-stats.jsonl"),
        }
    )


def _signal_data(
    timestamp: datetime,
    *,
    direction: str = "LONG",
    entry: float = 3355.30,
    stop: float = 3350.37,
    target: float = 3365.00,
) -> dict:
    return {
        "strategy_id": "srmr_plus",
        "symbol": "XAUUSD",
        "direction": direction,
        "entry_price": entry,
        "stop_loss": stop,
        "take_profit": target,
        "confidence": 0.65,
        "spread": 0.5,
        "timestamp": timestamp,
    }


def test_blend_accepted_position_is_mirrored_and_closes_on_stop(tmp_path):
    """A synthetic callback identity still closes the accepted blend position."""
    runner = _runner(tmp_path)
    timestamp = datetime(2026, 9, 7, 17, 20, tzinfo=timezone.utc)
    order = runner.on_signal("srmr_plus", _signal_data(timestamp))
    assert not order.rejected

    adapted = runner._adapter.adapt_signal("srmr_plus", _signal_data(timestamp))
    canonical_id = runner.make_signal_id(adapted)
    position_id = "POS_PAPER_SYNTHETIC"
    paper_trader = PaperTrader(
        starting_balance=10_000.0,
        state_path=str(tmp_path / "paper-risk.json"),
        stats_log_path=str(tmp_path / "paper-stats.jsonl"),
    )

    runner.register_position_mapping(
        position_id,
        "_1788812400.0",
        paper_trader=paper_trader,
    )

    assert runner._position_id_to_signal_id[position_id] == canonical_id
    mirrored = paper_trader._order_manager.get_position(position_id)
    assert mirrored is not None
    assert mirrored.symbol == "XAUUSD"
    assert mirrored.direction == TradeDirection.LONG
    assert mirrored.volume == pytest.approx(order.lots)
    assert mirrored.entry_price == pytest.approx(3355.30)
    assert mirrored.stop_loss == pytest.approx(3350.37)
    assert mirrored.take_profit == pytest.approx(3365.00)

    # Card 9f051898: the SL guard evaluates the QUOTE SIDE (bid for LONG,
    # ask for SHORT); a zero/missing side is a no-quote sentinel that skips
    # the check. These tests drive a real SL cross, so pass the crossed
    # side explicitly instead of a bare mid.
    paper_trader.update_market_prices(
        {"XAUUSD": 3340.0}, bids={"XAUUSD": 3340.0}
    )
    closed = paper_trader._order_manager.get_position(position_id)
    assert closed is not None
    assert closed.status is PositionStatus.CLOSED

    runner.close_position(position_id, pnl=closed.closed_pnl)
    assert runner._sizer.open_risk == pytest.approx(0.0)
    assert canonical_id not in runner._open_positions


def test_mapping_skips_cancelled_signal_when_synthetic_identity_arrives(tmp_path):
    """A rejected/cancelled older signal is not selected for a later fill."""
    runner = _runner(tmp_path)
    first_ts = datetime(2026, 9, 7, 17, 20, tzinfo=timezone.utc)
    second_ts = datetime(2026, 9, 7, 17, 21, tzinfo=timezone.utc)
    first = runner.on_signal("srmr_plus", _signal_data(first_ts))
    second = runner.on_signal("srmr_plus", _signal_data(second_ts))
    assert not first.rejected
    assert not second.rejected

    first_id = runner.make_signal_id(runner._adapter.adapt_signal("srmr_plus", _signal_data(first_ts)))
    second_id = runner.make_signal_id(runner._adapter.adapt_signal("srmr_plus", _signal_data(second_ts)))
    runner.cancel_risk(first_id, risk_amount=first.risk_amount)

    runner.register_position_mapping("POS_PAPER_ONLY_OPEN", "_1788812460.0")
    assert runner._position_id_to_signal_id["POS_PAPER_ONLY_OPEN"] == second_id
    assert first_id in runner._open_positions
    assert second_id in runner._open_positions
    assert first_id not in runner._sizer.open_positions

    runner.on_fill(second_id, fill_price=3355.30, pnl=0.0)
    assert second_id not in runner._open_positions
    assert runner._sizer.open_risk == pytest.approx(0.0)


def test_display_alias_cancel_risk_resolves_canonical_signal_id(tmp_path):
    """Launcher display-name aliases still release the canonical risk slot."""
    runner = _runner(tmp_path)
    timestamp = datetime(2026, 9, 7, 17, 20, tzinfo=timezone.utc)
    runner.on_signal("srmr_plus", _signal_data(timestamp))
    canonical_id = runner.make_signal_id(runner._adapter.adapt_signal("srmr_plus", _signal_data(timestamp)))
    display_id = f"SRMR Plus_{timestamp.timestamp()}"

    runner.cancel_risk(display_id, risk_amount=25.0)

    assert canonical_id not in runner._sizer.open_positions
    # The runner entry remains as a historical close record; future
    # resolution filters it because the sizer no longer reserves it.


def test_existing_paper_position_is_not_overwritten(tmp_path):
    """A normal paper fill retains its fill price and position identity."""
    runner = _runner(tmp_path)
    timestamp = datetime(2026, 9, 7, 17, 20, tzinfo=timezone.utc)
    runner.on_signal("srmr_plus", _signal_data(timestamp))

    paper_trader = PaperTrader(
        starting_balance=10_000.0,
        state_path=str(tmp_path / "paper-risk.json"),
        stats_log_path=str(tmp_path / "paper-stats.jsonl"),
    )
    existing = Position(
        position_id="POS_PAPER_EXISTING",
        symbol="XAUUSD",
        direction=TradeDirection.LONG,
        volume=0.07,
        entry_price=3356.25,
        current_price=3356.25,
        stop_loss=3350.37,
        take_profit=3365.00,
    )
    paper_trader._order_manager._positions[existing.position_id] = existing

    runner.bind_paper_trader(paper_trader)
    canonical_id = runner.make_signal_id(runner._adapter.adapt_signal("srmr_plus", _signal_data(timestamp)))
    runner.register_position_mapping(existing.position_id, "_1788812400.0")

    assert runner._position_id_to_signal_id[existing.position_id] == canonical_id
    assert paper_trader._order_manager.get_position(existing.position_id) is existing


# ---------------------------------------------------------------------------
# SHORT-mirroring regression (card aa2d0a90-7940-4022-af35-6ad6e47d8352,
# Rin REWORK verdict): the previous direction derivation did
#     str(signal.direction).upper()  ->  TradeDirection(value)
# but ``OrchestratorTradeSignal.direction`` is the uppercase string
# ``"LONG"``/``"SHORT"`` and ``TradeDirection`` is a ``StrEnum`` with
# lowercase members, so every branch raised ValueError and the fallback
# silently produced ``TradeDirection.LONG``.  Mirrored SHORT positions were
# therefore registered as LONG, with SL/TP semantics reversed and the
# eventual PnL sign inverted.  These tests pin the corrected mapping.
# ---------------------------------------------------------------------------


def test_resolve_mirror_direction_accepts_short_string():
    """The helper maps 'SHORT' to TradeDirection.SHORT, not LONG."""
    from forward_test.blend_runner import BlendForwardTestRunner

    sentinel_signal = type("S", (), {"direction": "SHORT"})()
    resolved = BlendForwardTestRunner._resolve_mirror_direction(
        sentinel_signal, TradeDirection, type("D", (), {"LONG": "L", "SHORT": "S"})
    )
    assert resolved is TradeDirection.SHORT

    long_signal = type("S", (), {"direction": "LONG"})()
    resolved_long = BlendForwardTestRunner._resolve_mirror_direction(
        long_signal, TradeDirection, type("D", (), {"LONG": "L", "SHORT": "S"})
    )
    assert resolved_long is TradeDirection.LONG

    # Lower-case strings must also be accepted (defensive against future
    # adapters that bypass the strategy_adapter upper-casing).
    lower_signal = type("S", (), {"direction": "short"})()
    resolved_lower = BlendForwardTestRunner._resolve_mirror_direction(
        lower_signal, TradeDirection, type("D", (), {"LONG": "L", "SHORT": "S"})
    )
    assert resolved_lower is TradeDirection.SHORT


def test_blend_short_position_is_mirrored_as_short_and_closes_on_take_profit(tmp_path):
    """A SHORT blend-accepted order mirrors as SHORT and closes on TP hit.

    Pin against the regression where every mirrored SHORT silently became
    LONG (reversed SL/TP semantics + inverted PnL).  The mirrored position
    must carry TradeDirection.SHORT, and a price move below the TP must
    close the position with a positive realized PnL.
    """
    runner = _runner(tmp_path)
    timestamp = datetime(2026, 9, 7, 17, 30, tzinfo=timezone.utc)
    # SHORT entry: SL above, TP below.  The earlier test only covered the
    # LONG case; this is the canonical SHORT geometry.
    order = runner.on_signal(
        "srmr_plus",
        _signal_data(
            timestamp,
            direction="SHORT",
            entry=3355.30,
            stop=3360.00,
            target=3345.00,
        ),
    )
    assert not order.rejected

    adapted = runner._adapter.adapt_signal(
        "srmr_plus",
        _signal_data(
            timestamp,
            direction="SHORT",
            entry=3355.30,
            stop=3360.00,
            target=3345.00,
        ),
    )
    canonical_id = runner.make_signal_id(adapted)
    position_id = "POS_PAPER_SYNTHETIC_SHORT"
    paper_trader = PaperTrader(
        starting_balance=10_000.0,
        state_path=str(tmp_path / "paper-risk.json"),
        stats_log_path=str(tmp_path / "paper-stats.jsonl"),
    )

    runner.register_position_mapping(
        position_id,
        "_1788814200.0",
        paper_trader=paper_trader,
    )

    assert runner._position_id_to_signal_id[position_id] == canonical_id
    mirrored = paper_trader._order_manager.get_position(position_id)
    assert mirrored is not None
    # Critical: direction must be SHORT, not LONG.  This is the regression
    # that the previous round-trip silently inverted.
    assert mirrored.direction is TradeDirection.SHORT
    assert mirrored.symbol == "XAUUSD"
    assert mirrored.volume == pytest.approx(order.lots)
    assert mirrored.entry_price == pytest.approx(3355.30)
    # SL/TP semantics for SHORT preserved: stop above entry, target below.
    assert mirrored.stop_loss == pytest.approx(3360.00)
    assert mirrored.take_profit == pytest.approx(3345.00)
    # Sanity: the mirrored SL/TP must NOT match the LONG geometry of the
    # same entry — otherwise the bug has reappeared.
    assert mirrored.stop_loss > mirrored.entry_price
    assert mirrored.take_profit < mirrored.entry_price

    # Drive price below the SHORT take-profit and assert closure with
    # a positive realized PnL.  If the bug had returned, the position
    # would be tagged LONG with TP=3345 above entry, so 3340 would have
    # been below the (mirrored LONG) SL and produced a negative PnL.
    # TP check does not need a quote side (TP evaluates on the mid), but
    # pass the bid anyway for consistency with the 9f051898 sentinel rule.
    paper_trader.update_market_prices(
        {"XAUUSD": 3340.0}, bids={"XAUUSD": 3340.0}
    )
    closed = paper_trader._order_manager.get_position(position_id)
    assert closed is not None
    assert closed.status is PositionStatus.CLOSED
    assert closed.closed_pnl > 0.0, (
        f"SHORT TP-hit must yield positive PnL; got {closed.closed_pnl}. "
        "Direction likely inverted back to LONG."
    )

    runner.close_position(position_id, pnl=closed.closed_pnl)
    assert runner._sizer.open_risk == pytest.approx(0.0)
    assert canonical_id not in runner._open_positions


def test_blend_short_position_closes_with_negative_pnl_on_stop_loss(tmp_path):
    """A SHORT hit on its SL must close with negative realized PnL.

    Complements the TP test by exercising the other side of the SL/TP
    asymmetry.  If the mirrored direction were silently flipped to LONG,
    a price above the (mirrored) SL would NOT trigger and the position
    would remain open, or the realized PnL would be positive.
    """
    runner = _runner(tmp_path)
    timestamp = datetime(2026, 9, 7, 17, 31, tzinfo=timezone.utc)
    order = runner.on_signal(
        "srmr_plus",
        _signal_data(
            timestamp,
            direction="SHORT",
            entry=3355.30,
            stop=3360.00,
            target=3345.00,
        ),
    )
    assert not order.rejected

    paper_trader = PaperTrader(
        starting_balance=10_000.0,
        state_path=str(tmp_path / "paper-risk-short-sl.json"),
        stats_log_path=str(tmp_path / "paper-stats-short-sl.jsonl"),
    )
    runner.register_position_mapping(
        "POS_PAPER_SHORT_SL",
        "_1788814260.0",
        paper_trader=paper_trader,
    )

    mirrored = paper_trader._order_manager.get_position("POS_PAPER_SHORT_SL")
    assert mirrored is not None
    assert mirrored.direction is TradeDirection.SHORT

    # Drive price above the SHORT stop-loss — should trigger closure with
    # negative PnL for a genuine SHORT. Card 9f051898: SHORT SL evaluates
    # the ASK side; pass it explicitly (a bare mid is the no-quote
    # sentinel that skips the check).
    paper_trader.update_market_prices(
        {"XAUUSD": 3365.0}, asks={"XAUUSD": 3365.0}
    )
    closed = paper_trader._order_manager.get_position("POS_PAPER_SHORT_SL")
    assert closed is not None
    assert closed.status is PositionStatus.CLOSED
    assert closed.closed_pnl < 0.0, (
        f"SHORT SL-hit must yield negative PnL; got {closed.closed_pnl}."
    )


# ---------------------------------------------------------------------------
# Broker-side close seam, None pnl/exit (card 0bc49387): a reconcile-absent
# close (the BrokerSpotFeed sweep payload: closed_pnl=None, closed_price=None,
# reason="reconcile_absent") must pass through the engine's close seam into
# blend_runner.close_position WITHOUT raising, and the terminal ledger row
# must still land. Pre-fix, classify_close_exit_reason's bare
# ``from rsi_v2.exit_ledger import ...`` raised ImportError on the production
# PYTHONPATH (src + src/forex_bot only — rsi_v2 lives under <repo>/scripts),
# the engine seam contained the traceback, and NO terminal row was written.
# ---------------------------------------------------------------------------


class _FakeFeedClient:
    """Minimal BrokerFeedClient fake (same contract as the adapter tests):
    subscribe/send_order/request with a mutable positions() snapshot."""

    def __init__(self, *args, **kwargs):
        self.kwargs = dict(kwargs)
        self.sent: list[dict] = []
        self.requests: list[str] = []
        self.positions_rows: list[dict] = []
        self.client_id = 7
        self.account_id = None

    def subscribe(self, channels, symbols=None, *, account_id=None):
        self.account_id = account_id
        self.subscribed = (list(channels), list(symbols or []))
        return {"client_id": self.client_id, "channels": channels}

    def send_order(self, params, *, timeout_s=None):
        self.sent.append(dict(params))
        return {"order_id": f"ord-{len(self.sent)}", "status": "submitted",
                "accepted": True}

    def request(self, method, params=None, *, timeout_s=None):
        self.requests.append(method)
        if method == "positions":
            return {"count": len(self.positions_rows),
                    "positions": list(self.positions_rows)}
        if method == "status":
            return {"accounts_held": [FAKE_ACCT],
                    "accounts": {str(FAKE_ACCT): {"connected": True}}}
        return {}

    def close(self):
        pass


def _build_live_seam(tmp_path, monkeypatch, close_rows, ledger_rows):
    """Real engine + real BrokerSpotFeed over a fake IPC client, wired to a
    REAL BlendForwardTestRunner (not a stub). ``close_rows`` records the
    RSI v2 close rows emitted by the runner; ``ledger_rows`` records the
    trading.db rows the engine's terminal persistence writes."""
    import adapters.ctrader.broker_feed_adapter as bfa
    monkeypatch.setattr(bfa, "BrokerFeedClient", _FakeFeedClient)

    def fake_status_client(*a, **k):
        return SimpleNamespace(
            request=lambda method: {"accounts_held": [FAKE_ACCT],
                                    "accounts": {str(FAKE_ACCT): {"connected": True}}})

    monkeypatch.setattr(bfa, "BrokerClient", fake_status_client)

    cfg = ForwardTestConfig(
        symbols=["EURUSD"], broker_feed=True, live_mode=True,
        account=str(FAKE_ACCT),
        log_dir=str(tmp_path / "logs"),
    )
    engine = ForwardTestEngine(config=cfg, strategies=[])

    runner = _runner(tmp_path)
    timestamp = datetime(2026, 12, 3, 21, 0, tzinfo=timezone.utc)
    runner.on_signal("srmr_plus", _signal_data(timestamp))
    canonical_id = runner.make_signal_id(
        runner._adapter.adapt_signal("srmr_plus", _signal_data(timestamp))
    )
    runner.register_position_mapping("4242", canonical_id)

    # Record RSI v2 close rows via a stubbed emitter (no artifacts dir in
    # the test env — the real emitter returns None; a stub lets us assert
    # the row contract: pnl passes through UNCOERCED).
    def _record_emit_close(**kw):
        close_rows.append(kw)
        return True

    runner._get_live_emitter = lambda: SimpleNamespace(emit_close=_record_emit_close)

    engine._blend_runner = runner
    import data.trading_db as trading_db

    def _record_insert(**kw):
        ledger_rows.append(kw)
        return True

    monkeypatch.setattr(trading_db, "insert_closed_trade", _record_insert)
    monkeypatch.setattr(engine, "_validate_credentials", lambda: True)
    monkeypatch.setattr(engine, "_enforce_remediation_gate", lambda *a, **k: None)
    monkeypatch.setattr(engine, "_build_components", lambda: None)
    monkeypatch.setattr(engine, "_wire_callbacks", lambda: None)
    assert engine._start_broker_feed() is True
    feed = engine._market_feed
    # Card a30e15de: register on the shared registry so the autouse
    # _bounded_broker_feed_teardown in tests/conftest.py closes this feed
    # even when the test fails before its inline close path.
    from tests.conftest import track_broker_feed

    track_broker_feed(feed)
    assert getattr(feed, "broker_routed", False)
    return engine, feed, runner, canonical_id


def _open_and_fill_seam(feed, *, position_id=4242, fill_price=1.09905):
    """Open + fill one tracked position through the real feed delivery path."""
    from adapters.ctrader.models import OrderStatus

    feed._dispatch_order_event({
        "order_id": "ord-1", "kind": "filled", "status": "filled",
        "filled_price": fill_price, "position_id": position_id,
    })
    order = feed.new_order(10_001, ProtoOATradeSide.BUY, 100_000,
                           sl=1.09, tp=1.10)
    deadline = time.monotonic() + 5.0
    while (order.status not in (OrderStatus.FILLED, OrderStatus.REJECTED)
           and time.monotonic() < deadline):
        time.sleep(0.005)
    assert order.status is OrderStatus.FILLED, order.status
    deadline = time.monotonic() + 5.0
    while (int(position_id) not in feed._tracked_positions
           and time.monotonic() < deadline):
        time.sleep(0.005)
    assert int(position_id) in feed._tracked_positions


def test_reconcile_absent_none_pnl_close_no_raise_terminal_row(tmp_path, monkeypatch):
    """R1 (card 0bc49387): the REAL recorded reconcile-absent IPC shape
    (closed_pnl=None, closed_price=None, reason='reconcile_absent') through
    the real feed → engine close seam → the real blend close path must
    (a) not raise, (b) write the terminal ledger row, (c) record pnl per
    the existing row contract (trading.db 0.0 convention; RSI row honest
    None)."""
    close_rows: list[dict] = []
    ledger_rows: list[dict] = []
    engine, feed, runner, canonical_id = _build_live_seam(
        tmp_path, monkeypatch, close_rows, ledger_rows)
    client = feed._client
    _open_and_fill_seam(feed, position_id=4242)

    # Age past the adapter grace window, then make the position vanish
    # broker-side — the exact production reconcile-absence scenario.
    feed._tracked_positions[4242]["opened_monotonic"] -= 120.0
    client.positions_rows = []
    payloads = feed._reconcile_once()
    assert len(payloads) == 1
    payload = payloads[0]
    assert payload["reason"] == "reconcile_absent"
    assert payload["closed_pnl"] is None
    assert payload["closed_price"] is None

    # The close is delivered through the REAL registered callback path
    # (feed._emit_position_closed → engine._on_broker_position_closed →
    # blend close seam) during _reconcile_once — no direct handler call.
    # The engine's seam contains exceptions by design, so the observable
    # contract is the terminal row + slot release, not a raised error.

    # (b) terminal ledger row written; (c) pnl per the existing row
    # contract (None realized pnl → paper-convention 0.0, exit_price None).
    assert len(ledger_rows) == 1, ledger_rows
    row = ledger_rows[0]
    assert row["trade_id"] == "4242"
    assert row["pnl"] == 0.0
    assert row["exit_price"] is None
    assert row["source"] == "live"

    # RSI v2 close row: honest None pnl, exactly one.
    assert len(close_rows) == 1, close_rows
    assert close_rows[0]["pnl"] is None
    assert close_rows[0]["row_key"] == "close:4242"

    # Slot released: the blend mapping + open position are consumed.
    assert "4242" not in runner._position_id_to_signal_id
    assert canonical_id not in runner._open_positions
    assert runner._sizer.open_risk == pytest.approx(0.0)


def test_close_seam_none_pnl_survives_production_pythonpath(tmp_path, monkeypatch):
    """The exact live defect (card 0bc49387): with the production PYTHONPATH
    (src + src/forex_bot only — no <repo>/scripts), the broker-side close
    path (close_position → classify_close_exit_reason) must not raise on
    pnl=None / exit_price=None, and the close row must still land."""
    runner = _runner(tmp_path)
    timestamp = datetime(2026, 12, 3, 21, 10, tzinfo=timezone.utc)
    runner.on_signal("srmr_plus", _signal_data(timestamp))
    canonical_id = runner.make_signal_id(
        runner._adapter.adapt_signal("srmr_plus", _signal_data(timestamp))
    )
    runner.register_position_mapping("4242", canonical_id)

    close_rows: list[dict] = []

    def _record_emit_close(**kw):
        close_rows.append(kw)
        return True

    runner._get_live_emitter = lambda: SimpleNamespace(emit_close=_record_emit_close)

    # Reproduce production import surface: scrub the scripts dir and any
    # already-imported rsi_v2 modules (pytest.ini's pythonpath puts
    # <repo>/scripts on sys.path; production does not).
    saved_path = list(sys.path)
    saved_modules = {
        name: mod for name, mod in sys.modules.items()
        if name == "rsi_v2" or name.startswith("rsi_v2.")
    }
    for name in saved_modules:
        del sys.modules[name]
    sys.path[:] = [p for p in sys.path
                   if not p.rstrip("/").endswith("/scripts")]
    try:
        # The exact call the engine seam makes for a reconcile-absent close.
        runner.close_position("4242", None, exit_price=None)
    finally:
        sys.path[:] = saved_path
        sys.modules.update(saved_modules)

    assert "4242" not in runner._position_id_to_signal_id
    assert canonical_id not in runner._open_positions
    assert runner._sizer.open_risk == pytest.approx(0.0)
    assert len(close_rows) == 1
    assert close_rows[0]["pnl"] is None
    assert close_rows[0]["exit_price"] is None


def test_strategy_initiated_close_unchanged_real_pnl(tmp_path, monkeypatch):
    """Regression guard (card 0bc49387 d): a close with a REAL pnl and a
    wire exit price keeps the existing contract — pnl passes through to
    both the RSI row and the terminal ledger row, slot released."""
    close_rows: list[dict] = []
    ledger_rows: list[dict] = []
    engine, feed, runner, canonical_id = _build_live_seam(
        tmp_path, monkeypatch, close_rows, ledger_rows)

    # Strategy-initiated close: the runner's own close seam with a known
    # realized pnl and the wire-verified exit price (the historical shape).
    runner.close_position("4242", -12.5, exit_price=1.09806)

    assert canonical_id not in runner._open_positions
    assert runner._sizer.open_risk == pytest.approx(0.0)
    assert len(close_rows) == 1
    assert close_rows[0]["pnl"] == pytest.approx(-12.5)
    assert close_rows[0]["exit_price"] == pytest.approx(1.09806)
    # No reconcile-absent close ran here, so the engine wrote nothing.
    assert ledger_rows == []
