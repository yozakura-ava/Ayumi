"""B3 restart replay: do not turn still-open positions into close rows."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
import sys

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "scripts"), str(REPO / "src")]

from rsi_v2.exit_ledger import build_exit_row, startup_reconcile  # noqa: E402
from rsi_v2.live_emission import LiveRunIdentity, LiveTradeEmitter  # noqa: E402
from forward_test.blend_runner import BlendForwardTestRunner  # noqa: E402


SAMPLES = Path("/tmp/ayumi-restart-2026-12-14/samples")
OPEN_IDS = {
    "310864672", "310864927", "310865741", "310873133", "310873688",
    "310875764", "310877152", "310877975", "310879209", "310874289",
    "310874725", "310881098", "310879972", "310895549",
}
NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
RUN = LiveRunIdentity("b3-replay", "test", NOW)


def _deal(row: dict, pid: str, deal_id: int) -> dict:
    cents = round(float(row.get("exit_ledger", {}).get("realised_pnl") or 0) * 100)
    return {
        "deal_id": deal_id, "position_id": pid, "deal_status": "FILLED",
        "execution_price": row.get("exit_price") or 1.0,
        "executed_ms": 1765700000000, "trade_side": "SELL",
        "filled_volume": 2_000_000,
        "close_position_detail": {"gross_profit": cents, "swap": 0,
                                   "commission": 0, "money_digits": 2},
    }


def test_b3_replay_skips_all_positions_still_open_at_broker(tmp_path):
    state = json.loads((SAMPLES / "state-B3.json").read_text())
    capture = json.loads((SAMPLES / "capture-B3.json").read_text())
    ledger = [json.loads(line) for line in
              (SAMPLES / "ledger-B-tft_trade_v1.jsonl").read_text().splitlines()]
    assert OPEN_IDS <= {str(p["position_id"]) for p in capture["positions"]}
    assert {str(p["position_id"]) for p in state["snapshots"]} >= OPEN_IDS

    source_rows = {str(r["position_id"]): r for r in ledger
                   if r.get("event") == "close" and r.get("position_id")}
    closed_ids = [pid for pid in source_rows if pid not in OPEN_IDS][:2]
    deals = [_deal(source_rows.get(pid, {}), pid, i) for i, pid in
             enumerate(sorted(OPEN_IDS | set(closed_ids)), 1)]
    emitter = LiveTradeEmitter(tmp_path / "live", run=RUN, now_fn=lambda: NOW)
    summary = startup_reconcile(
        deals, emitter=emitter,
        broker_open_positions={pid: {"volume_lots": 0.2} for pid in OPEN_IDS},
        now=NOW,
    )
    rows = [json.loads(line) for line in
            (tmp_path / "live" / "tft_trade_v1.jsonl").read_text().splitlines()]
    assert summary["open_positions_skipped"] == len(OPEN_IDS)
    assert {str(r.get("position_id")) for r in rows} == set(closed_ids)
    assert not ({str(r.get("position_id")) for r in rows} & OPEN_IDS)


def test_wrong_context_risk_is_none_with_reason():
    deal = _deal({"exit_ledger": {"realised_pnl": 80.8}}, "9101", 1)
    row = build_exit_row(
        deal, run=RUN, now=NOW,
        entry_ctx={"position_id": "other-position", "risk_amount": 1.0},
        reconciled=True,
    )
    assert row["outcome_r"] is None
    assert "risk amount belongs to position" in row["exit_ledger"]["outcome_r_reason"]


def test_production_blend_reconcile_passes_broker_open_snapshot(tmp_path):
    """The production runner seam must apply the broker-open skip guard."""
    runner = object.__new__(BlendForwardTestRunner)
    emitter = LiveTradeEmitter(tmp_path / "live", run=RUN, now_fn=lambda: NOW)
    runner._position_id_to_signal_id = {}
    runner._open_positions = {}
    runner._get_live_emitter = lambda: emitter
    runner._get_position_context_store = lambda: {}
    deal = _deal({"exit_ledger": {"realised_pnl": 80.8}}, "9101", 1)

    summary = runner.reconcile_exits_from_deals(
        [deal], broker_open_positions={"9101": {"volume": 0.2}}
    )

    assert summary["open_positions_skipped"] == 1
    ledger_path = tmp_path / "live" / "tft_trade_v1.jsonl"
    assert not ledger_path.exists()


def test_production_durable_context_mismatch_withholds_outcome_r(tmp_path):
    """A durable context joined under the wrong position cannot set R."""
    runner = object.__new__(BlendForwardTestRunner)
    emitter = LiveTradeEmitter(tmp_path / "live", run=RUN, now_fn=lambda: NOW)
    runner._position_id_to_signal_id = {}
    runner._open_positions = {}
    runner._get_live_emitter = lambda: emitter
    runner._get_position_context_store = lambda: {
        "9101": {
            "position_id": "wrong-position",
            "risk_amount": 10.0,
            "symbol": "EURUSD",
        }
    }
    summary = runner.reconcile_exits_from_deals(
        [_deal({"exit_ledger": {"realised_pnl": 80.8}}, "9101", 1)]
    )
    assert summary["reconciled"] == 1
    row = json.loads((tmp_path / "live" / "tft_trade_v1.jsonl").read_text())
    assert row["outcome_r"] is None
    assert "risk amount belongs to position" in row["exit_ledger"]["outcome_r_reason"]
