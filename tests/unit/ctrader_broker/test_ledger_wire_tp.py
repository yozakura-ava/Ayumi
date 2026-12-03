"""Card 87a0d80a — the live ledger fill row must record the WIRE SL/TP.

T0 (2026-12-03): data/rsi_v2/live/tft_trade_v1.jsonl fill rows recorded
``tp_price`` = the strategy +1R target (``signal.take_profit_1``), while
the broker actually received the ladder-relocated far-TP (card 5ffe2472
C3 relocation at ``_live_entry_tp``). The fix threads the inline wire
values that ``new_order`` received (``inline_sl`` / ``inline_tp``)
through ``_register_late_fill_callbacks`` so the late-fill emission seam
(``notify_late_fill``) writes what the broker holds, not the strategy
target.

These tests drive the REAL ``_execute_signal_live`` → ``new_order``
(capture its ``tp=``/``sl=`` kwargs) → SENT branch → late-fill callback
→ real ``BlendForwardTestRunner`` emission, and assert the landed
``tft_trade_v1.jsonl`` fill row equals the captured ``new_order`` args.
"""

import json
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"
for p in (str(SRC / "forex_bot"), str(SRC)):
    if p not in sys.path:
        sys.path.insert(0, p)

from adapters.ctrader.forward_test_engine import ForwardTestEngine  # noqa: E402
from adapters.ctrader.models import CTraderTradeSignal, TradeDirection  # noqa: E402
from forward_test.blend_runner import BlendForwardTestRunner  # noqa: E402

POSITION_ID = 3060098765
ORDER_ID = "bk-wiretp-001"

# Relocation math (SHORT): entry=2400.0, sl=2405.0 → risk_dist=5.0;
# far_tp_r=3.0 → wire TP = 2400 - 15 = 2385.0 ≠ strategy tp1 2390.0.
WIRE_TP = 2385.0


def _make_signal() -> CTraderTradeSignal:
    return CTraderTradeSignal(
        symbol="XAUUSD",
        direction=TradeDirection.SHORT,
        entry_price=2400.0,
        stop_loss=2405.0,
        take_profit_1=2390.0,
        take_profit_2=None,
        take_profit_3=None,
        volume=0.05,
        confidence=0.65,
        rationale="wire_tp_ledger_test",
        timestamp=datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc),
        strategy_id="wiretp_test",
    )


def _build_runner(tmp_path: Path) -> BlendForwardTestRunner:
    return BlendForwardTestRunner(config={
        "account_balance": 10_000.0,
        "risk_per_trade_pct": 0.005,
        "daily_risk_cap_pct": 0.03,
        "spread_pips": {},
        "state_path": str(tmp_path / "risk_state.json"),
        "stats_log_path": str(tmp_path / "signal_stats.jsonl"),
        "rsi_v2_live_artifacts_dir": str(tmp_path / "live"),
        "position_context_path": str(tmp_path / "blend_position_context.jsonl"),
    })


def _engine_with_runner(runner: BlendForwardTestRunner):
    """Minimal ForwardTestEngine (init bypassed), real late-fill seam."""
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
    engine._stats_retry_max = 1
    engine._stats_fail_count = 0
    engine._last_known_good_confidence = signal_confidence_default = 0.5
    engine._post_fill_sl_verified = set()
    engine._post_fill_sl_lock = threading.Lock()
    # ladder_variant set → _live_entry_tp relocates to far_tp (3R below
    # entry for this SHORT); _ladder is only read for config.far_tp_r here.
    engine._config = SimpleNamespace(
        ladder_variant="rsi2_ladder",
        late_fill_threshold_s=0.05,
    )
    engine._kill_switch = MagicMock()
    engine._kill_switch.is_active.return_value = False
    engine._ladder = MagicMock()
    engine._ladder.config.far_tp_r = 3.0
    engine._blend_runner = runner
    return engine


def _rows(live_dir: Path) -> list[dict]:
    path = live_dir / "tft_trade_v1.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _message_with_position_id() -> MagicMock:
    message = MagicMock()
    message.order = MagicMock()
    message.order.positionId = str(POSITION_ID)
    message.position = MagicMock()
    message.position.positionId = None
    message.deal = MagicMock()
    message.deal.positionId = None
    return message


def test_fill_row_records_wire_tp_not_strategy_target(tmp_path):
    """The ledger fill row equals what new_order received on the wire.

    new_order kwargs are CAPTURED off the mocked feed; the row landed in
    tft_trade_v1.jsonl must match them (including the ladder-relocated
    far TP), NOT the strategy +1R target."""
    live_dir = tmp_path / "live"
    runner = _build_runner(tmp_path)
    engine = _engine_with_runner(runner)
    signal = _make_signal()

    feed = MagicMock()
    feed.broker_routed = True
    feed._state_mgr = None
    feed.resolve_symbol_id.return_value = 2
    feed.lots_to_volume.return_value = 5000
    feed.register_order_callbacks_atomic = None  # legacy per-event capture
    registered = {}
    feed.register_callback.side_effect = (
        lambda name, fn: registered.__setitem__(name, fn)
    )
    order = MagicMock()
    order.order_id = ORDER_ID
    order.status = MagicMock()  # PENDING → classifier fallthrough = SENT
    order.reason = ""
    order.position_id = None
    feed.new_order.return_value = order
    engine._market_feed = feed
    engine._calculate_live_volume = lambda sig: 0.05

    outcome = engine._execute_signal_live(signal, "wiretp_test")
    assert outcome is not None and outcome.status.name == "SENT"

    # The broker wire: capture exactly what new_order received.
    assert feed.new_order.called
    wire = feed.new_order.call_args.kwargs
    assert wire["tp"] == pytest.approx(WIRE_TP)
    assert wire["tp"] != signal.take_profit_1  # relocation actually ran
    assert wire["sl"] == pytest.approx(signal.stop_loss)

    # Late fill resolves via the registered callback seam.
    assert "on_order_filled" in registered
    cb_order = MagicMock()
    cb_order.order_id = ORDER_ID
    registered["on_order_filled"](cb_order, _message_with_position_id())

    rows = _rows(live_dir)
    fill_rows = [r for r in rows if r.get("event") == "fill"]
    assert fill_rows, f"expected a fill row, got {rows}"
    fill_row = fill_rows[0]
    # THE REGRESSION: the row carries the WIRE values, not the strategy target.
    assert fill_row["tp_price"] == pytest.approx(wire["tp"])
    assert fill_row["tp_price"] != pytest.approx(signal.take_profit_1)
    assert fill_row["sl_price"] == pytest.approx(wire["sl"])


def test_legacy_seam_without_wire_values_falls_back_to_signal(tmp_path):
    """Callers of _register_late_fill_callbacks that do not thread wire
    values (legacy seams / direct tests) keep the pre-fix behaviour."""
    live_dir = tmp_path / "live"
    runner = _build_runner(tmp_path)
    engine = _engine_with_runner(runner)
    signal = _make_signal()

    feed = MagicMock()
    feed.resolve_symbol_id.return_value = 2
    feed.amend_sl_tp.return_value = True
    feed.register_order_callbacks_atomic = None
    registered = {}
    feed.register_callback.side_effect = (
        lambda name, fn: registered.__setitem__(name, fn)
    )
    engine._market_feed = feed

    order = MagicMock()
    order.order_id = ORDER_ID
    order.position_id = None
    engine._register_late_fill_callbacks(order, signal, "wiretp_test")
    cb_order = MagicMock()
    cb_order.order_id = ORDER_ID
    registered["on_order_filled"](cb_order, _message_with_position_id())

    rows = _rows(live_dir)
    fill_rows = [r for r in rows if r.get("event") == "fill"]
    assert fill_rows, f"expected a fill row, got {rows}"
    assert fill_rows[0]["tp_price"] == pytest.approx(signal.take_profit_1)
    assert fill_rows[0]["sl_price"] == pytest.approx(signal.stop_loss)


# ── Card 87a0d80a r2: strategy_tp_price / strategy_sl_price ──────────

def _tracked_order(signal: CTraderTradeSignal):
    """Minimal tracked blend order (orchestrator order duck-type: .signal/.lots)."""
    return SimpleNamespace(signal=signal, lots=signal.volume)


def test_sync_fill_row_records_wire_plus_strategy(tmp_path):
    """Sync-FILLED path: register_position_mapping with threaded wire args
    records tp_price/sl_price = WIRE values, strategy_* = signal targets."""
    live_dir = tmp_path / "live"
    runner = _build_runner(tmp_path)
    engine = _engine_with_runner(runner)
    signal = _make_signal()
    signal_id = runner.make_signal_id(signal)
    runner._open_positions[signal_id] = {
        "order": _tracked_order(signal),
        "risk_amount": 50.0,
    }

    engine._register_blend_position_mapping(
        signal, POSITION_ID, wire_sl=2405.0, wire_tp=WIRE_TP,
    )

    rows = _rows(live_dir)
    fill_rows = [r for r in rows if r.get("event") == "fill"]
    assert fill_rows, f"expected a fill row, got {rows}"
    row = fill_rows[0]
    # wire truth (what new_order sent — incl. ladder-relocated far TP)
    assert row["tp_price"] == pytest.approx(WIRE_TP)
    assert row["sl_price"] == pytest.approx(2405.0)
    # strategy intent (pre-relocation signal targets)
    assert row["strategy_tp_price"] == pytest.approx(signal.take_profit_1)
    assert row["strategy_sl_price"] == pytest.approx(signal.stop_loss)


def test_sync_fill_row_falls_back_to_signal_without_wire(tmp_path):
    """Legacy seam (no wire args): row falls back to signal values —
    never the old silent-0.0 ``take_profit`` attr (doesn't exist on
    CTraderTradeSignal)."""
    live_dir = tmp_path / "live"
    runner = _build_runner(tmp_path)
    engine = _engine_with_runner(runner)
    signal = _make_signal()
    signal_id = runner.make_signal_id(signal)
    runner._open_positions[signal_id] = {
        "order": _tracked_order(signal),
        "risk_amount": 50.0,
    }

    engine._register_blend_position_mapping(signal, POSITION_ID)

    rows = _rows(live_dir)
    fill_rows = [r for r in rows if r.get("event") == "fill"]
    assert fill_rows, f"expected a fill row, got {rows}"
    row = fill_rows[0]
    assert row["tp_price"] == pytest.approx(signal.take_profit_1)
    assert row["sl_price"] == pytest.approx(signal.stop_loss)
    assert row["strategy_tp_price"] == pytest.approx(signal.take_profit_1)
    assert row["strategy_sl_price"] == pytest.approx(signal.stop_loss)
