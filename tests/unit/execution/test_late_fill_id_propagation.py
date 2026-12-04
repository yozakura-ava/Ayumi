"""Late-fill positionId propagation tests — card 06e90a1a.

The adapter's applied Order carries ``position_id`` (set in
``BrokerSpotFeed._apply_order_event``) even when the forwarded IPC dict
lacks the proto-style ``.positionId`` payloads the engine's extraction
loop parses — that shape mismatch is why id-dropped verdicts lost the id
entirely (568cdccf residual §4: fill rows under ``fill:late:<order_id>``
but no close rows and a sizer risk-slot leak).

These tests lock the propagation contract, driving the REAL
``_release_late`` callback with a REAL ``BlendForwardTestRunner``:

* AC1: the Order-object fallback feeds the engine mapping — a late fill
  whose message drops the id still registers position→signal;
* AC2: the terminal close then resolves and emits a close row with
  outcome_r + position link (lifecycle);
* AC3: the sizer risk slot releases on that close;
* AC5: ``ForwardTestConfig.late_fill_attach_sl_tp`` defaults to False and
  gates the late amend branch — OFF is pinned, ON is pinned;
* key convergence: a fill already written as ``fill:late:<order_id>``
  (568cdccf form) must never duplicate when the same fill re-emits under
  ``fill:<position_id>``.

RED-SIDE: pinned against pre-06e90a1a HEAD 3a2c047e — without the
Order-object fallback the mapping never registers, the row keys on order
identity instead of position, and the close cannot resolve.
"""

from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

WORKTREE = Path.cwd()
SRC_FOREX_BOT = WORKTREE / "src" / "forex_bot"
if str(SRC_FOREX_BOT) not in sys.path:
    sys.path.insert(0, str(SRC_FOREX_BOT))

from adapters.ctrader.forward_test_engine import (  # noqa: E402
    ForwardTestConfig,
    ForwardTestEngine,
)
from adapters.ctrader.models import CTraderTradeSignal, TradeDirection  # noqa: E402
from forward_test.blend_runner import BlendForwardTestRunner  # noqa: E402

POSITION_ID = 3060012345
ORDER_ID = "bk-idprop-001"
SIGNAL_TS = datetime(2026, 11, 24, 17, 0, 0, tzinfo=timezone.utc)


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


def _engine(runner: BlendForwardTestRunner, *, attach_flag: bool = False):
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
    # Card 51f6e373 (D4) state — newer on main than the backported commit;
    # the deferred SL verifier is out of scope here, so stub the verifier
    # body and keep the dedupe state real (main's late-fill path schedules
    # it unconditionally after a callback-resolved fill).
    engine._post_fill_sl_lock = threading.Lock()
    engine._post_fill_sl_verified = set()
    engine._verify_position_sl_post_fill = MagicMock()
    # Ladder controller is optional in the engine's live paths; real __init__
    # leaves it None until a broker feed wires it. Stale __new__-based
    # scaffolds must mirror that or the late-fill path raises AttributeError.
    engine._ladder = None
    engine._ladder_amend_executor = None
    # REAL config so the attach flag is honestly default-OFF (AC5).
    config = ForwardTestConfig()
    config.late_fill_attach_sl_tp = attach_flag
    engine._config = config
    engine._blend_runner = runner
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
        rationale="idprop_test",
        timestamp=SIGNAL_TS,
        strategy_id="ttc_late",
    )


def _capture_late_callback(engine, signal, position_id_on_order):
    """Register the late callbacks with an Order mock that carries
    ``position_id`` — the applied-Order state the fallback reads."""
    order = MagicMock()
    order.order_id = ORDER_ID
    order.position_id = position_id_on_order
    feed = MagicMock()
    registered = {}
    feed.register_callback = MagicMock(side_effect=lambda name, fn: registered.__setitem__(name, fn))
    feed.register_order_callbacks_atomic = None
    feed.resolve_symbol_id.return_value = 2
    feed.amend_sl_tp.return_value = True
    engine._market_feed = feed
    engine._register_late_fill_callbacks(order, signal, "ttc_late")
    assert "on_order_filled" in registered
    return registered["on_order_filled"], order


def _message_without_position_id() -> MagicMock:
    """The live-evidence shape: the forwarded dict has no usable id."""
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


def _accept_blend_order(runner: BlendForwardTestRunner, signal) -> str:
    """Create the tracked blend order through the REAL on_signal pipeline."""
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
    return signal_id


def test_id_dropped_late_fill_maps_emits_and_closes(tmp_path):
    """AC1+2+3 (RED-SIDE on 3a2c047e): message drops the id, the applied
    Order carries it → mapping registers from the fallback, fill row keys
    on the position, close resolves with outcome_r + position link, and
    the sizer slot releases. Attach stays OFF (AC5 default)."""
    live_dir = tmp_path / "live"
    runner = _build_runner(tmp_path)
    engine = _engine(runner, attach_flag=False)
    signal = _make_signal()
    signal_id = _accept_blend_order(runner, signal)
    risk_amount = 100.0
    runner._open_positions[signal_id]["risk_amount"] = risk_amount
    pre_open_risk = runner._sizer.open_risk
    assert pre_open_risk > 0, "test setup: accepted order must reserve risk"

    callback, order = _capture_late_callback(engine, signal, position_id_on_order=POSITION_ID)
    callback(order, _message_without_position_id())

    # AC1: mapping registered from the propagated id.
    assert runner._position_id_to_signal_id.get(str(POSITION_ID)) == signal_id
    rows = _rows(live_dir)
    assert len(rows) == 1, f"expected 1 position-keyed fill row, got {rows}"
    fill_row = rows[0]
    assert fill_row["row_key"] == str(POSITION_ID)
    assert fill_row["position_id"] == POSITION_ID
    assert fill_row["order_id"] == ORDER_ID
    assert fill_row["verdict_source"] == "live"
    # AC5 (default OFF): no amend despite a usable id.
    engine._market_feed.amend_sl_tp.assert_not_called()

    # AC2+3: close resolves, close row lands with outcome_r + position
    # link, and the sizer slot releases.
    runner.close_position(str(POSITION_ID), 25.0)
    rows = _rows(live_dir)
    assert len(rows) == 2, f"expected fill + close rows, got {rows}"
    close_row = rows[1]
    assert close_row["event"] == "close"
    # Main's close-seam card (df83a7e6, post-dating the backported commit)
    # keys close rows close:<position_id> when position identity is known.
    assert close_row["row_key"] == f"close:{POSITION_ID}"
    assert close_row["position_id"] == str(POSITION_ID)
    assert close_row["outcome_r"] == pytest.approx(25.0 / risk_amount)
    # Card eb8063b8 called roster-requested closes MANUAL; card 4efc2be8
    # (post-dating, on main) now honors only an explicit
    # exit_reason_hint="manual" — an un-hinted close_position call lands
    # "broker" (never a silent manual).
    assert close_row["exit_reason"] == "broker"
    assert runner._sizer.open_risk == pytest.approx(0.0), (
        "sizer risk slot must release when a late-fill position closes")


def test_attach_flag_on_enables_amend(tmp_path):
    """AC5 explicit-enable pin: late_fill_attach_sl_tp=True engages the
    pre-existing amend branch (single call, same arguments as before this
    card — the flag adds gating, never a new amend path)."""
    runner = _build_runner(tmp_path)
    engine = _engine(runner, attach_flag=True)
    signal = _make_signal()
    _accept_blend_order(runner, signal)

    callback, order = _capture_late_callback(engine, signal, position_id_on_order=POSITION_ID)
    callback(order, _message_without_position_id())

    engine._market_feed.amend_sl_tp.assert_called_once()
    assert engine._market_feed.amend_sl_tp.call_args[0][0] == POSITION_ID


def test_key_convergence_old_order_row_never_duplicates(tmp_path):
    """A fill already written as fill:late:<order_id> (deployed 568cdccf
    form) must NOT duplicate when the same fill re-emits under
    fill:<position_id> after the id propagates (card convergence AC)."""
    live_dir = tmp_path / "live"
    runner1 = _build_runner(tmp_path)
    # 568cdccf-era emission: id dropped → order-keyed row.
    assert runner1.notify_late_fill(
        order_id=ORDER_ID, symbol="XAUUSD", direction="SHORT",
        entry_ts=SIGNAL_TS, strategy="ttc_late", position_id=None,
    ) is True
    assert len(_rows(live_dir)) == 1

    # New build: the same fill re-observed, now WITH the propagated id.
    runner2 = _build_runner(tmp_path)
    engine = _engine(runner2, attach_flag=False)
    signal = _make_signal()
    callback, order = _capture_late_callback(engine, signal, position_id_on_order=POSITION_ID)
    callback(order, _message_without_position_id())

    rows = _rows(live_dir)
    fill_rows = [r for r in rows if r["event"] == "fill"]
    assert len(fill_rows) == 1, (
        f"key convergence violated — order-keyed row duplicated as {rows}")
    assert fill_rows[0]["row_key"] == f"late:{ORDER_ID}"  # the ORIGINAL row survives
    assert runner2._live_emitter.stats()["duplicate_skips"] >= 1
