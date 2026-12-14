"""Focused regression tests for broker closes after roster rehydration."""

import json
from types import SimpleNamespace

from forward_test.blend_runner import BlendForwardTestRunner


def _runner(tmp_path):
    return BlendForwardTestRunner(
        config={
            "account_balance": 10_000.0,
            "risk_per_trade_pct": 0.005,
            "daily_risk_cap_pct": 0.05,
            "spread_pips": {},
            "state_path": str(tmp_path / "blend-risk.json"),
            "stats_log_path": str(tmp_path / "blend-stats.jsonl"),
            "position_context_path": str(tmp_path / "position-context.jsonl"),
            "rsi_v2_live_artifacts_dir": str(tmp_path / "live"),
        }
    )


def test_rehydrated_broker_close_records_and_clears_tracking(tmp_path):
    runner = _runner(tmp_path)
    position_id = "310487046"
    signal_id = f"seeded_{position_id}"
    runner._sizer.register(signal_id, 25.0)

    broker_position = SimpleNamespace(
        position_id=position_id,
        symbol="XAUUSD",
        entry_price=161.900,
        stop_loss=161.500,
        take_profit=162.500,
    )
    assert runner.rehydrate_open_positions([broker_position]) == {
        "rebuilt": 1,
        "skipped": 0,
        "errors": 0,
    }
    assert runner._open_positions[signal_id]["order"] is None

    # The pre-fix path raised AttributeError at pos["order"].signal here.
    runner.close_position(position_id, pnl=None, exit_price=161.415)

    rows_path = tmp_path / "live" / "tft_trade_v1.jsonl"
    rows = [json.loads(line) for line in rows_path.read_text().splitlines() if line]
    close_rows = [row for row in rows if row.get("event") == "close"]
    assert len(close_rows) == 1
    assert close_rows[0]["symbol"] == "XAUUSD"

    assert signal_id not in runner._open_positions
    assert position_id not in runner._position_id_to_signal_id
    assert runner._sizer.open_risk == 0.0
