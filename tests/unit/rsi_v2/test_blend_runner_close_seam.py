"""Card df83a7e6 close-event seam — blend_runner/live_emission contract.

Fixture-driven, no live services, tmp paths only (never the live ledger).
Covers the checklist assertions:

  * close_row_emitted_once_with_outcome_r: one close → exactly ONE jsonl
    row, event=close, row_key=close:<position_id>, verdict_source=live,
    outcome_r = realized pnl / risk; replaying the same close adds no
    second row (emitter exactly-once) and no second stats verdict;
  * sizer_slot_released_on_live_close: open_risk returns to baseline for
    the mapped signal_id;
  * unmapped close (restart gap): position-linked degraded row still
    lands once, open_risk untouched (released-or-absent, never negative);
  * unknown realized pnl (broker wire exposes none for SL/TP closes):
    outcome_r honestly None, no fabricated tp_hit/sl_hit/0.0-R.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

WORKTREE = Path.cwd()
SRC_FOREX_BOT = WORKTREE / "src" / "forex_bot"
if str(SRC_FOREX_BOT) not in sys.path:
    sys.path.insert(0, str(SRC_FOREX_BOT))

from forward_test.blend_runner import BlendForwardTestRunner  # noqa: E402
from rsi_v2.contract import REQUIRED_TRADE_FIELDS, validate_row  # noqa: E402

SIGNAL_TS = datetime(2026, 11, 25, 18, 0, 0, tzinfo=timezone.utc)


def _build_runner(tmp_path: Path, *, live_dir: Path) -> BlendForwardTestRunner:
    config = {
        "account_balance": 10_000.0,
        "risk_per_trade_pct": 0.005,
        "daily_risk_cap_pct": 0.03,
        "spread_pips": {},
        "state_path": str(tmp_path / "risk_state.json"),
        "stats_log_path": str(tmp_path / "signal_stats.jsonl"),
        "rsi_v2_live_artifacts_dir": str(live_dir),
    }
    return BlendForwardTestRunner(config=config)


def _make_signal_data(strategy_id="srmr_plus", symbol="EURUSD", direction="LONG",
                      confidence=0.65) -> dict:
    return {
        "strategy_id": strategy_id,
        "symbol": symbol,
        "direction": direction,
        "entry_price": 1.09905,
        "stop_loss": 1.09806,
        "take_profit": 1.10005,
        "confidence": confidence,
        "spread": 0.5,
        "timestamp": SIGNAL_TS,
    }


def _open_mapped_position(runner: BlendForwardTestRunner, tmp_path: Path,
                          position_id: str = "pos-df83"):
    """Accept one signal through the real pipeline and map a broker
    position id onto it (the live fill-resolution point)."""
    live_dir = tmp_path / "live"
    signal_data = _make_signal_data()
    order = runner.on_signal("srmr_plus", signal_data)
    assert not order.rejected
    signal_id = runner.make_signal_id(
        runner._adapter.adapt_signal("srmr_plus", signal_data)
    )
    risk_amount = runner._open_positions[signal_id]["risk_amount"]
    runner.register_position_mapping(position_id, signal_id)
    return signal_id, risk_amount, live_dir


def _rows(live_dir: Path, event: str | None = None) -> list[dict]:
    path = live_dir / "tft_trade_v1.jsonl"
    if not path.exists():
        return []
    rows = [json.loads(line) for line in path.read_text().splitlines()
            if line.strip()]
    return [r for r in rows if event is None or r.get("event") == event]


def _stats_rows(tmp_path: Path) -> list[dict]:
    path = tmp_path / "signal_stats.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()
            if line.strip()]


# ── AC2: close row emitted once with outcome_r + position link ────────────

def test_close_row_emitted_once_with_outcome_r(tmp_path):
    runner = _build_runner(tmp_path, live_dir=tmp_path / "live")
    _signal_id, risk_amount, live_dir = _open_mapped_position(runner, tmp_path)

    # Card 4efc2be8: the roster explicitly requested this close → hint it
    runner.close_position("pos-df83", pnl=25.0, exit_reason_hint="manual")

    close_rows = _rows(live_dir, event="close")
    assert len(close_rows) == 1, f"expected ONE close row, got {len(close_rows)}"
    close = close_rows[0]
    assert close["verdict_source"] == "live"
    assert close["row_key"] == "close:pos-df83"
    assert close["trade_id"] == "live/pos-df83"
    assert close["position_id"] == "pos-df83"
    assert close["outcome_r"] == pytest.approx(25.0 / risk_amount)
    assert close["outcome_r_gross"] == pytest.approx(25.0 / risk_amount)
    # Card eb8063b8 (as merged by 4efc2be8): a close the roster itself
    # requested is a MANUAL exit — pass the request hint explicitly.
    assert close["exit_reason"] == "manual"
    assert "requested" in close["exit_ledger"]["exit_reason_basis"]
    assert close["risk_amount"] == pytest.approx(risk_amount)
    missing = [f for f in REQUIRED_TRADE_FIELDS if f not in close]
    assert missing == []
    validate_row(close, strict_features=False)

    # duplicate close delivery (broker redelivery / double delivery) is a
    # no-op: no second row, no second stats verdict, no sizer corruption
    stats_before = len(_stats_rows(tmp_path))
    runner.close_position("pos-df83", pnl=25.0)
    assert len(_rows(live_dir, event="close")) == 1
    assert len(_stats_rows(tmp_path)) == stats_before


# ── AC3: sizer slot release on live close ─────────────────────────────────

def test_sizer_slot_released_on_live_close(tmp_path):
    runner = _build_runner(tmp_path, live_dir=tmp_path / "live")
    baseline = runner._sizer.open_risk
    _signal_id, risk_amount, _live_dir = _open_mapped_position(runner, tmp_path)

    assert runner._sizer.open_risk == pytest.approx(baseline + risk_amount)
    assert risk_amount > 0

    runner.close_position("pos-df83", pnl=-15.0)

    assert runner._sizer.open_risk == pytest.approx(baseline)


# ── Edge case: unmapped close (restart gap) ───────────────────────────────

def test_unmapped_close_emits_degraded_row_without_risk_corruption(tmp_path):
    runner = _build_runner(tmp_path, live_dir=tmp_path / "live")
    baseline = runner._sizer.open_risk
    live_dir = tmp_path / "live"

    runner.close_position("pos-ghost", pnl=None,
                          exit_reason_hint="manual")  # no mapping, unknown pnl

    close_rows = _rows(live_dir, event="close")
    assert len(close_rows) == 1, "unmapped close must still land once"
    close = close_rows[0]
    assert close["row_key"] == "close:pos-ghost"
    assert close["trade_id"] == "live/pos-ghost"
    assert close["verdict_source"] == "live"
    assert close["position_id"] == "pos-ghost"
    assert close["outcome_r"] is None  # honest: no pnl, no risk denominator
    # Card eb8063b8 (as merged by 4efc2be8): the roster requested this
    # close → manual, even though the realized pnl is unknown (outcome
    # honesty untouched).
    assert close["exit_reason"] == "manual"
    missing = [f for f in REQUIRED_TRADE_FIELDS if f not in close]
    assert missing == []
    validate_row(close, strict_features=False)

    # sizer released-or-absent: unchanged, never negative
    assert runner._sizer.open_risk == pytest.approx(baseline)

    # replay (duplicate delivery of the same unmapped close) → no-op
    runner.close_position("pos-ghost", pnl=None)
    assert len(_rows(live_dir, event="close")) == 1
    assert runner._sizer.open_risk == pytest.approx(baseline)


# ── Edge case: mapped close with unknown realized pnl ─────────────────────

def test_mapped_close_unknown_pnl_stays_outcome_less(tmp_path):
    runner = _build_runner(tmp_path, live_dir=tmp_path / "live")
    _signal_id, risk_amount, live_dir = _open_mapped_position(runner, tmp_path)

    runner.close_position("pos-df83", pnl=None,
                          exit_reason_hint="manual")

    close_rows = _rows(live_dir, event="close")
    assert len(close_rows) == 1
    close = close_rows[0]
    assert close["row_key"] == "close:pos-df83"
    assert close["risk_amount"] == pytest.approx(risk_amount)
    assert close["outcome_r"] is None  # pnl unknown → never a fabricated 0.0-R
    assert close["exit_reason"] == "manual"  # roster-requested close (4efc2be8)
    validate_row(close, strict_features=False)
    # slot still releases (the AC3 point) despite the unknown pnl
    assert runner._sizer.open_risk == pytest.approx(0.0)
    # no fabricated v1 stats verdict for an unknown-pnl close
    outcomes = [r.get("outcome") for r in _stats_rows(tmp_path)]
    assert "tp_hit" not in outcomes and "sl_hit" not in outcomes


# ── Edge case: legacy on_fill close (no position id) keeps its key ────────

def test_legacy_on_fill_close_keeps_signal_id_key(tmp_path):
    """Backward compat: direct on_fill closes without a position identity
    keep the pre-card row_key form (signal_id) — restart-stable."""
    runner = _build_runner(tmp_path, live_dir=tmp_path / "live")
    signal_data = _make_signal_data()
    order = runner.on_signal("srmr_plus", signal_data)
    assert not order.rejected
    signal_id = runner.make_signal_id(
        runner._adapter.adapt_signal("srmr_plus", signal_data)
    )
    runner.on_fill(signal_id, fill_price=1.10005, pnl=20.0)

    close_rows = _rows(tmp_path / "live", event="close")
    assert len(close_rows) == 1
    assert close_rows[0]["row_key"] == signal_id
    assert close_rows[0]["outcome_r"] is not None
