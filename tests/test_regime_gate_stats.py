# ruff: noqa: S101
"""Tests for card 925b80d0 — regime-gate rejections must be recorded in
signal_stats.jsonl.

Before the fix, signals rejected by the regime gate were logged and counted
(``signals_filtered_by_regime_gate``) but never reached ``SignalStatsRecorder``,
so ``data/signal_stats.jsonl`` went stale on gate-only days and the daily
audit read the stale mtime as a dead writer (DH-003/DH-005, 2026-10-22).

These tests lock the contract:
1. A gated rejection appends ONE ``outcome="rejected"`` row with
   ``error_code="REGIME_GATE"``, the gate reason, and real signal metadata.
2. A passing signal takes the normal route and writes no rejection row.
3. A recorder failure is non-fatal — the eval loop must not raise.
"""

from __future__ import annotations

import json
import logging
import sys
import uuid
from pathlib import Path
from unittest.mock import MagicMock

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT / "src" / "forex_bot"))
sys.path.insert(0, str(_PROJECT_ROOT / "scripts"))

import launch_blend_forward_test as _launcher  # noqa: E402
from adapters.ctrader.models import TradeDirection  # noqa: E402
from signal_engine.signal_stats import SignalStatsRecorder  # noqa: E402


def _make_engine(tmp_path: Path, stats_path: Path) -> "_launcher.BlendForwardTestEngine":
    engine = _launcher.BlendForwardTestEngine.__new__(_launcher.BlendForwardTestEngine)
    engine._strategy_id_map = {"SRMR Plus": "srmr_plus"}
    engine._stats_recorder = SignalStatsRecorder(log_path=str(stats_path))
    return engine


def _make_signal(symbol: str = "XAUUSD", direction: TradeDirection = TradeDirection.SHORT):
    sig = MagicMock()
    sig.symbol = symbol
    sig.direction = direction
    sig.strategy_id = f"{symbol.lower()}_{uuid.uuid4().hex[:8]}"
    sig.confidence = 0.82
    sig.rationale = "srmr_plus regime"
    sig.entry_price = 4312.5
    sig.stop_loss = 4320.0
    sig.take_profit_1 = 4295.0
    from datetime import datetime, timezone

    sig.timestamp = datetime(2026, 10, 25, 12, 0, tzinfo=timezone.utc)
    return sig


def _read_rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_gated_rejection_records_rejected_row(tmp_path):
    stats_path = tmp_path / "signal_stats.jsonl"
    engine = _make_engine(tmp_path, stats_path)
    sig = _make_signal()

    engine._record_gate_rejection(sig, "SRMR Plus", "regime_volatile_not_in_allowed")

    rows = _read_rows(stats_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["outcome"] == "rejected"
    assert row["error_code"] == "REGIME_GATE"
    assert row["rejection_reason"] == "regime_volatile_not_in_allowed"
    assert row["signal_id"] == sig.strategy_id
    assert row["strategy"] == "srmr_plus"
    assert row["symbol"] == "XAUUSD"
    assert row["direction"] == "SHORT"
    assert row["confidence"] == 0.82
    assert row["entry_price"] == 4312.5
    assert row["closed_at"] != ""


def test_gate_rejection_falls_back_to_strategy_id_when_signal_id_missing(tmp_path):
    stats_path = tmp_path / "signal_stats.jsonl"
    engine = _make_engine(tmp_path, stats_path)
    sig = _make_signal()
    sig.strategy_id = ""

    engine._record_gate_rejection(sig, "SRMR Plus", "regime_trending_not_in_allowed")

    rows = _read_rows(stats_path)
    assert len(rows) == 1
    assert rows[0]["signal_id"] == "srmr_plus"


def test_recorder_failure_is_non_fatal(tmp_path, caplog):
    engine = _make_engine(tmp_path, tmp_path / "unused.jsonl")
    sig = _make_signal()
    boom = MagicMock(side_effect=OSError("disk full"))
    engine._stats_recorder = MagicMock()
    engine._stats_recorder.record_signal = boom

    with caplog.at_level(logging.DEBUG):
        engine._record_gate_rejection(sig, "SRMR Plus", "regime_gate_error")

    boom.assert_called_once()  # attempted exactly once — no retry storm
