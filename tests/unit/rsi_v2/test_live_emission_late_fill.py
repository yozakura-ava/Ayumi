"""BlendRunner.notify_late_fill unit tests — card 568cdccf (late-fill emission).

The engine's late-fill FILLED branch calls ``notify_late_fill`` on every
late verdict because the B1a fill-row hook at register_position_mapping is
unreachable when the verdict message drops the cTrader positionId (the
dominant post-non-blocking-IPC fill mode). These tests lock the seam:

* position_id available → row keyed ``fill:<position_id>`` — the SAME key
  the mapping hook emits under, so the pair stays exactly-once;
* position_id dropped → row keyed ``fill:late:<order_id>`` (order identity);
* emission disabled → no-op; poisoned emitter → LOUD drop, no raise.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

WORKTREE = Path.cwd()
SRC_FOREX_BOT = WORKTREE / "src" / "forex_bot"
if str(SRC_FOREX_BOT) not in sys.path:
    sys.path.insert(0, str(SRC_FOREX_BOT))

from forward_test.blend_runner import BlendForwardTestRunner  # noqa: E402
from rsi_v2.contract import validate_row  # noqa: E402

SIGNAL_TS = datetime(2026, 11, 24, 16, 0, 1, tzinfo=timezone.utc)


def _identity():
    """LiveRunIdentity for direct-emitter tests (card 06e90a1a additions)."""
    from rsi_v2.live_emission import LiveRunIdentity
    return LiveRunIdentity(
        service="blend_forward_test", code_commit="test1", run_start=SIGNAL_TS,
    )


def _fixed_clock():
    return SIGNAL_TS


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


def _rows(live_dir: Path) -> list[dict]:
    path = live_dir / "tft_trade_v1.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _notify_kwargs(position_id=None, order_id="bk-d08b7735fdd9") -> dict:
    return dict(
        order_id=order_id,
        symbol="XAUUSD",
        direction="SHORT",
        entry_ts=SIGNAL_TS,
        strategy="ttc_late",
        position_id=position_id,
        entry_price=2400.0,
        sl_price=2405.0,
        tp_price=2390.0,
        risk_amount=None,  # CTraderTradeSignal carries no risk_amount — honest None
        lots=0.05,
    )


def test_late_fill_with_position_id_emits_row(tmp_path):
    runner = _build_runner(tmp_path)
    live_dir = tmp_path / "live"
    assert runner.notify_late_fill(**_notify_kwargs(position_id=3060012345)) is True

    rows = _rows(live_dir)
    assert len(rows) == 1
    row = rows[0]
    assert row["event"] == "fill"
    assert row["verdict_source"] == "live"
    assert row["row_key"] == "3060012345"
    assert row["position_id"] == 3060012345
    assert row["order_id"] == "bk-d08b7735fdd9"
    assert row["trade_id"] == "live/3060012345"
    assert row["side"] == -1
    assert row["exit_reason"] == "open"
    validate_row(row, strict_features=False)


def test_late_fill_without_position_id_keys_on_order(tmp_path):
    """The live-dominant mode: verdict message dropped the positionId —
    the row still lands, keyed by ORDER identity (card 568cdccf AC1)."""
    runner = _build_runner(tmp_path)
    live_dir = tmp_path / "live"
    assert runner.notify_late_fill(**_notify_kwargs(position_id=None)) is True

    row = _rows(live_dir)[0]
    assert row["row_key"] == "late:bk-d08b7735fdd9"
    assert row["trade_id"] == "live/order/bk-d08b7735fdd9"
    assert row["order_id"] == "bk-d08b7735fdd9"
    assert row["position_id"] is None
    validate_row(row, strict_features=False)


def test_notify_and_mapping_hook_share_key_exactly_once(tmp_path):
    """With a usable positionId both paths can fire (mapping hook via
    register_position_mapping + notify_late_fill) — the shared
    ``fill:<position_id>`` key must keep exactly ONE row."""
    runner = _build_runner(tmp_path)
    live_dir = tmp_path / "live"

    signal_data = {
        "strategy_id": "srmr_plus", "symbol": "XAUUSD", "direction": "LONG",
        "entry_price": 2000.0, "stop_loss": 1995.0, "take_profit": 2010.0,
        "confidence": 0.65, "spread": 0.5, "timestamp": SIGNAL_TS,
    }
    order = runner.on_signal("srmr_plus", signal_data)
    assert not order.rejected
    signal_id = runner.make_signal_id(runner._adapter.adapt_signal("srmr_plus", signal_data))
    runner.register_position_mapping("3060012345", signal_id)  # mapping hook → row

    assert runner.notify_late_fill(**_notify_kwargs(position_id=3060012345)) is False

    rows = _rows(live_dir)
    assert len(rows) == 1, "mapping + notify must dedupe to exactly one row"
    assert rows[0]["row_key"] == "3060012345"
    assert runner._live_emitter.stats()["duplicate_skips"] == 1


def test_notify_disabled_is_noop(tmp_path, monkeypatch):
    monkeypatch.delenv("RSI_V2_LIVE_ARTIFACTS_DIR", raising=False)
    runner = BlendForwardTestRunner(config={
        "account_balance": 10_000.0, "spread_pips": {},
        "state_path": str(tmp_path / "risk_state.json"),
        "stats_log_path": str(tmp_path / "signal_stats.jsonl"),
    })
    assert runner.notify_late_fill(**_notify_kwargs()) is False
    assert not (tmp_path / "live").exists()


def test_notify_poisoned_emitter_is_loud_nonfatal(tmp_path, monkeypatch, caplog):
    runner = _build_runner(tmp_path)
    records = []
    lg = logging.getLogger("ayumi.forward_test")

    class _Trap(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    monkeypatch.setattr(lg, "handlers", [*lg.handlers, _Trap(level=logging.ERROR)])

    def _poisoned():
        return SimpleNamespace(emit_fill=lambda **kw: (_ for _ in ()).throw(
            RuntimeError("planted emitter failure")))

    monkeypatch.setattr(runner, "_get_live_emitter", _poisoned)
    assert runner.notify_late_fill(**_notify_kwargs()) is False  # no raise
    errors = [r for r in records if r.levelno == logging.ERROR
              and "late-fill emission hook failed" in r.getMessage()]
    assert errors, "poisoned emitter must log a visible ERROR (LOUD)"


# ---------------------------------------------------------------------------
# card 06e90a1a: key convergence — fill:<position_id> vs fill:late:<order_id>
# ---------------------------------------------------------------------------
def test_emitter_alias_order_row_blocks_position_row(tmp_path):
    """Old-form row (fill:late:<order_id>) on disk; new-form emit with the
    propagated id + alias must dedupe, never duplicate (card convergence AC)."""
    from rsi_v2.live_emission import LiveTradeEmitter

    emitter1 = LiveTradeEmitter(tmp_path, _identity(), now_fn=_fixed_clock)
    assert emitter1.emit_fill(
        row_key="late:o-1", trade_id="live/order/o-1", symbol="XAUUSD",
        direction="SHORT", entry_ts=SIGNAL_TS, entry_price=2400.0,
        sl_price=2405.0, tp_price=2390.0, strategy="ttc_late",
        order_id="o-1", position_id=None,
    ) is True

    emitter2 = LiveTradeEmitter(tmp_path, _identity(), now_fn=_fixed_clock)
    assert emitter2.emit_fill(
        row_key="3060012345", trade_id="live/3060012345", symbol="XAUUSD",
        direction="SHORT", entry_ts=SIGNAL_TS, entry_price=2400.0,
        sl_price=2405.0, tp_price=2390.0, strategy="ttc_late",
        order_id="o-1", position_id=3060012345,
        alias_row_key="late:o-1",
    ) is False
    rows = _rows(tmp_path)
    assert len(rows) == 1 and rows[0]["row_key"] == "late:o-1"
    assert emitter2.duplicate_skips == 1


def test_emitter_alias_success_retires_both_keys(tmp_path):
    from rsi_v2.live_emission import LiveTradeEmitter

    emitter = LiveTradeEmitter(tmp_path, _identity(), now_fn=_fixed_clock)
    assert emitter.emit_fill(
        row_key="3060012345", trade_id="live/3060012345", symbol="XAUUSD",
        direction="SHORT", entry_ts=SIGNAL_TS, entry_price=2400.0,
        sl_price=2405.0, tp_price=2390.0, strategy="ttc_late",
        order_id="o-1", position_id=3060012345,
        alias_row_key="late:o-1",
    ) is True
    # Reverse direction: the order-key form is now retired by the alias.
    assert emitter.emit_fill(
        row_key="late:o-1", trade_id="live/order/o-1", symbol="XAUUSD",
        direction="SHORT", entry_ts=SIGNAL_TS, entry_price=2400.0,
        sl_price=2405.0, tp_price=2390.0, strategy="ttc_late",
        order_id="o-1", position_id=None,
    ) is False
    assert len(_rows(tmp_path)) == 1
    assert emitter.duplicate_skips == 1
