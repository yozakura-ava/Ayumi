"""Late-fill live-emission integration tests — card 568cdccf.

Drives the REAL ``_release_late`` callback closure of ``ForwardTestEngine``
(construction bypassed, mirroring ``tests/unit/execution/test_late_fill_positionid.py``)
with a REAL ``BlendForwardTestRunner`` wired as ``_blend_runner`` and its
B1a artifacts dir pointed at tmp_path — asserting rows land in the actual
``tft_trade_v1.jsonl`` through the real writer.

Red-side (fails on pre-fix code): before card 568cdccf, a late fill whose
verdict message dropped the cTrader positionId never emitted (the
``_register_blend_position_mapping`` call is a silent no-op without a
usable id, and the fill-row hook lives inside
``BlendForwardTestRunner.register_position_mapping`` which the late path
either never reaches or reaches without tracked order context).

SL/TP attach is NOT asserted as changed: the attach branch keeps its exact
pre-existing gating (``ctrader_position_id`` valid int + stop_loss +
take_profit_1 + market_feed); these tests only verify the emission seam
and the close-row path for late-fill positions.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

WORKTREE = Path.cwd()
SRC_FOREX_BOT = WORKTREE / "src" / "forex_bot"
if str(SRC_FOREX_BOT) not in sys.path:
    sys.path.insert(0, str(SRC_FOREX_BOT))

from adapters.ctrader.forward_test_engine import ForwardTestEngine  # noqa: E402
from adapters.ctrader.models import CTraderTradeSignal, TradeDirection  # noqa: E402
from forward_test.blend_runner import BlendForwardTestRunner  # noqa: E402

POSITION_ID = 3060012345  # mirrors the live evidence shape (bk-d08b7735fdd9)
ORDER_ID = "bk-test-late-001"


def _build_runner(tmp_path: Path) -> BlendForwardTestRunner:
    return BlendForwardTestRunner(config={
        "account_balance": 10_000.0,
        "risk_per_trade_pct": 0.005,
        "daily_risk_cap_pct": 0.03,
        "spread_pips": {},
        "state_path": str(tmp_path / "risk_state.json"),
        "stats_log_path": str(tmp_path / "signal_stats.jsonl"),
        "rsi_v2_live_artifacts_dir": str(tmp_path / "live"),
    })


def _engine_with_runner(runner: BlendForwardTestRunner):
    """Minimal ForwardTestEngine (init bypassed) with a REAL blend runner."""
    with patch.object(ForwardTestEngine, "__init__", return_value=None):
        engine = ForwardTestEngine.__new__(ForwardTestEngine)
    engine._lock = MagicMock()
    engine._pending_outcome_keys = set()
    engine._live_fill_count = 0
    engine._health = MagicMock()
    engine._health.live_fills = 0
    engine._health.signals_traded = 0
    engine._health.signals_pending = 1
    engine._health.signals_failed_live = 0
    engine._correlation_gate = None
    engine._demo_judge = None
    engine._trade_logger = None
    engine._config = MagicMock()
    engine._blend_runner = runner
    # Ladder controller is optional in live paths (real __init__ leaves it
    # None); __new__-based scaffolds must mirror that.
    engine._ladder = None
    engine._ladder_amend_executor = None
    return engine


def _make_signal() -> CTraderTradeSignal:
    return CTraderTradeSignal(
        symbol="XAUUSD",
        direction=TradeDirection.SHORT,
        entry_price=2400.0,
        stop_loss=2405.0,
        take_profit_1=2390.0,
        take_profit_2=2385.0,
        take_profit_3=2380.0,
        volume=0.05,
        confidence=0.65,
        rationale="latefill_emission_test",
        timestamp=datetime(2026, 11, 24, 16, 0, 1, tzinfo=timezone.utc),
        strategy_id="ttc_late",
    )


def _capture_late_callback(engine, signal):
    order = MagicMock()
    order.order_id = ORDER_ID
    order.position_id = None  # explicit: these tests mean NO id anywhere
    feed = MagicMock()
    registered = {}
    feed.register_callback = MagicMock(side_effect=lambda name, fn: registered.__setitem__(name, fn))
    # MagicMock auto-creates this attr; pin it off so the per-event
    # registration path (which our capture intercepts) is taken.
    feed.register_order_callbacks_atomic = None
    feed.resolve_symbol_id.return_value = 2
    feed.amend_sl_tp.return_value = True
    engine._market_feed = feed
    engine._register_late_fill_callbacks(order, signal, "ttc_late")
    assert "on_order_filled" in registered
    return registered["on_order_filled"], order


def _message_with_position_id() -> MagicMock:
    message = MagicMock()
    message.order = MagicMock()
    message.order.positionId = str(POSITION_ID)  # numeric string, as the proto carries
    message.position = MagicMock()
    message.position.positionId = None
    message.deal = MagicMock()
    message.deal.positionId = None
    return message


def _message_without_position_id() -> MagicMock:
    message = MagicMock()
    message.order = MagicMock()
    message.order.positionId = None
    message.position = MagicMock()
    message.position.positionId = None
    message.deal = MagicMock()
    message.deal.positionId = None
    return message


def _rows(live_dir: Path) -> list[dict]:
    path = live_dir / "tft_trade_v1.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_late_fill_with_position_id_emits_row_and_close_row(tmp_path):
    """RED-SIDE on pre-fix code: the mapping hook cannot emit here (no
    tracked blend order context → loud skip), so the fill row was missing.
    Post-fix the emission-only notify lands the row AND the registered
    mapping lets the terminal close emit its row (card AC 1+2+3).

    The blend order is created through the REAL on_signal pipeline so the
    close row exercises the full OrchestratedOrder context path."""
    live_dir = tmp_path / "live"
    runner = _build_runner(tmp_path)
    engine = _engine_with_runner(runner)
    signal = _make_signal()

    # Roster state: the blend order was accepted pre-fill via the real
    # pipeline; its canonical signal_id must match make_signal_id(signal)
    # so the late path's mapping lands on the tracked order.
    signal_data = {
        "strategy_id": signal.strategy_id, "symbol": signal.symbol,
        "direction": "SHORT", "entry_price": signal.entry_price,
        "stop_loss": signal.stop_loss, "take_profit": signal.take_profit_1,
        "confidence": signal.confidence, "spread": 0.5,
        "timestamp": signal.timestamp,
    }
    order = runner.on_signal(signal.strategy_id, signal_data)
    assert not order.rejected
    signal_id = runner.make_signal_id(runner._adapter.adapt_signal(signal.strategy_id, signal_data))
    assert signal_id == runner.make_signal_id(signal)

    callback, _order = _capture_late_callback(engine, signal)
    callback(_order, _message_with_position_id())

    rows = _rows(live_dir)
    assert len(rows) == 1, f"expected exactly 1 fill row, got {rows}"
    fill_row = rows[0]
    assert fill_row["event"] == "fill"
    assert fill_row["verdict_source"] == "live"
    assert fill_row["position_id"] == POSITION_ID
    assert fill_row["row_key"] == str(POSITION_ID)
    assert fill_row["order_id"] == ORDER_ID
    assert fill_row["symbol"] == "XAUUSD"
    assert fill_row["side"] == -1

    # Exactly-once at the runner level (mapping hook + notify share the key).
    assert runner._live_emitter.stats()["duplicate_skips"] == 1
    # SL/TP attach untouched: the pre-existing gating still amend'd via the feed.
    engine._market_feed.amend_sl_tp.assert_called_once()

    # Close path (AC2): the mapping registered at fill time lets the
    # terminal close resolve signal_id → close row emits with position link.
    risk_amount = 100.0
    runner._open_positions[signal_id]["risk_amount"] = risk_amount
    runner.close_position(str(POSITION_ID), 25.0)
    rows = _rows(live_dir)
    assert len(rows) == 2, f"expected fill + close rows, got {rows}"
    close_row = rows[1]
    assert close_row["event"] == "close"
    assert close_row["verdict_source"] == "live"
    # Card df83a7e6: close rows delivered through the position-aware seam
    # key close:<position_id> (exactly-once by position identity, mirroring
    # the fill-side position-key form); the position link stays on the row.
    assert close_row["row_key"] == f"close:{POSITION_ID}"
    assert close_row["position_id"] == str(POSITION_ID)
    assert close_row["outcome_r"] == pytest.approx(25.0 / risk_amount)
    # Card eb8063b8 made roster-requested closes MANUAL, but card 4efc2be8
    # (post-dating, on main) reclassified the taxonomy: only an explicit
    # exit_reason_hint="manual" is honored; an un-hinted close_position call
    # is ambiguous and lands "broker" — never a silent manual.
    assert close_row["exit_reason"] == "broker"


def test_late_fill_without_position_id_emits_order_keyed_row(tmp_path):
    """The LIVE-evidence reproduction (both 16:00Z fills): the verdict
    message dropped the positionId entirely. RED-SIDE on pre-fix code —
    no mapping call, no hook, zero rows. Post-fix the row lands keyed on
    ORDER identity (card AC1, dominant fill mode)."""
    live_dir = tmp_path / "live"
    runner = _build_runner(tmp_path)
    engine = _engine_with_runner(runner)
    signal = _make_signal()

    callback, order = _capture_late_callback(engine, signal)
    callback(order, _message_without_position_id())

    rows = _rows(live_dir)
    assert len(rows) == 1, f"expected 1 order-keyed fill row, got {rows}"
    row = rows[0]
    assert row["event"] == "fill"
    assert row["verdict_source"] == "live"
    assert row["row_key"] == f"late:{ORDER_ID}"
    assert row["order_id"] == ORDER_ID
    assert row["position_id"] is None
    assert row["symbol"] == "XAUUSD"
    # SL/TP skipped exactly as before (no usable id) — attach unchanged.
    engine._market_feed.amend_sl_tp.assert_not_called()


def test_late_fill_reobserve_is_exactly_once(tmp_path):
    """A re-observed late event (restart redelivery of the same order
    event) must not duplicate the row — emitter key set rebuilt from disk."""
    live_dir = tmp_path / "live"
    runner = _build_runner(tmp_path)
    engine = _engine_with_runner(runner)
    signal = _make_signal()

    callback, order = _capture_late_callback(engine, signal)
    message = _message_without_position_id()
    callback(order, message)
    # Simulated restart: fresh runner on the same artifacts dir re-observes.
    runner2 = _build_runner(tmp_path)
    engine2 = _engine_with_runner(runner2)
    callback2, order2 = _capture_late_callback(engine2, signal)
    callback2(order2, message)

    rows = _rows(live_dir)
    assert len(rows) == 1, f"restart re-observation duplicated the fill row: {rows}"
    assert rows[0]["row_key"] == f"late:{ORDER_ID}"
    assert runner2._live_emitter.stats()["duplicate_skips"] == 1
