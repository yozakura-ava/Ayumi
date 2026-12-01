"""Exit-event ledger tests — card eb8063b8 (PartB-1).

Fake broker event streams only: no live services, no broker, no cTrader
session. Deal rows mirror the ``ctrader_broker.service.session_deals_fn``
wire shape exactly (card 21f19906 as-served convention: raw money ints +
money_digits; close reason is NOT on the wire).

Covers card AC5:
  * fill→exit pair emitted;
  * exit while down → reconciled at startup from deal history;
  * manual close → ``manual`` reason;
  * features never silently default (null + machine-readable reason);
  * per-account ledger roots stay isolated (AC4).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from rsi_v2.contract import validate_row
from rsi_v2.exit_ledger import (
    EXIT_REASON_MANUAL,
    EXIT_REASON_SERVER_CLOSED,
    EXIT_REASON_SL,
    EXIT_REASON_TP,
    EXIT_REASON_UNKNOWN,
    build_exit_row,
    classify_exit_reason,
    is_closing_deal,
    startup_reconcile,
)
from rsi_v2.live_emission import LiveRunIdentity, LiveTradeEmitter, sizing_meta_block

RUN_START = datetime(2026, 11, 30, 13, 0, 0, tzinfo=timezone.utc)
IDENTITY = LiveRunIdentity(
    service="blend_forward_test", code_commit="dead123", run_start=RUN_START,
)
NOW = datetime(2026, 11, 30, 14, 40, 0, tzinfo=timezone.utc)


def _closing_deal(position_id=9001, *, exit_price=1.0850, executed_ms=None,
                  deal_id=555, symbol_id=1, gross_profit=15_000,
                  swap=-120, commission=-300, money_digits=5,
                  filled_volume=10_000, deal_status="FILLED",
                  trade_side="SELL") -> dict:
    """One closing deal row in the as-served wire shape (BUY position closed
    by a SELL deal: raw money ints at 5 digits; volume in raw units)."""
    return {
        "deal_id": deal_id,
        "order_id": 77001,
        "position_id": position_id,
        "volume": filled_volume,
        "filled_volume": filled_volume,
        "symbol_id": symbol_id,
        "created_ms": 1764500000000,
        "executed_ms": executed_ms or 1764501600000,
        "last_update_ms": 1764501600000,
        "execution_price": exit_price,
        "trade_side": trade_side,
        "deal_status": deal_status,
        "margin_rate": 0.02,
        "commission": commission,
        "base_to_usd_conversion_rate": 1.0,
        "money_digits": money_digits,
        "close_position_detail": {
            "entry_price": 1.0800,
            "gross_profit": gross_profit,
            "swap": swap,
            "commission": commission,
            "balance": 100_000_00000,
            "quote_to_deposit_conversion_rate": 1.0,
            "closed_volume": filled_volume,
            "balance_version": 1,
            "pnl_conversion_fee": 0,
            "money_digits": money_digits,
        },
    }


def _entry_deal(position_id=9001, deal_id=554, executed_ms=1764498000000) -> dict:
    deal = _closing_deal(position_id=position_id, deal_id=deal_id,
                         executed_ms=executed_ms)
    deal["trade_side"] = "BUY"
    deal["close_position_detail"] = None  # opening deals carry no close detail
    return deal


def _rows(live_dir: Path) -> list[dict]:
    path = live_dir / "tft_trade_v1.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


ENTRY_CTX = {
    "entry_ts": datetime(2026, 11, 30, 13, 0, 0, tzinfo=timezone.utc).isoformat(),
    "entry_price": 1.0800,
    "sl_price": 1.0750,   # 50 pips risk
    "tp_price": 1.0900,   # 100 pips reward
    "risk_amount": 100.0,
    "symbol": "EURUSD",
    "direction": "LONG",
    "strategy": "srmr_plus",
    "timeframe": "M15",
    "lots": 0.1,
}


# ---------------------------------------------------------------------------
# classification (pure)
# ---------------------------------------------------------------------------
def test_classify_manual_overrides_everything():
    reason, basis = classify_exit_reason(
        exit_price=1.0800, entry_price=1.0800, sl_price=1.0700, tp_price=1.0900,
        manual=True,
    )
    assert reason == EXIT_REASON_MANUAL
    assert "operator" in basis or "requested" in basis


def test_classify_tp_and_sl_by_price_match():
    reason_tp, _ = classify_exit_reason(
        exit_price=1.0901, entry_price=1.0800, sl_price=1.0750, tp_price=1.0900,
    )
    assert reason_tp == EXIT_REASON_TP
    reason_sl, _ = classify_exit_reason(
        exit_price=1.0751, entry_price=1.0800, sl_price=1.0750, tp_price=1.0900,
    )
    assert reason_sl == EXIT_REASON_SL


def test_classify_unmatched_server_close_and_unknown():
    reason, basis = classify_exit_reason(
        exit_price=1.0820, entry_price=1.0800, sl_price=1.0750, tp_price=1.0900,
        has_close_detail=True,
    )
    assert reason == EXIT_REASON_SERVER_CLOSED
    assert "not on the broker wire" in basis
    reason_u, _ = classify_exit_reason(has_close_detail=False)
    assert reason_u == EXIT_REASON_UNKNOWN


# ---------------------------------------------------------------------------
# exit-row construction from a fake broker event stream
# ---------------------------------------------------------------------------
def test_exit_row_from_closing_deal_is_contract_true():
    deal = _closing_deal(exit_price=1.0901)  # within tolerance of tracked TP
    row = build_exit_row(deal, run=IDENTITY, now=NOW, entry_ctx=dict(ENTRY_CTX))
    assert row["event"] == "close"
    assert row["row_key"] == "close:9001"
    assert row["symbol"] == "EURUSD"
    validate_row(row, strict_features=False)
    ledger = row["exit_ledger"]
    # net = (15000 - 120 - 300) * 1e-5 = 0.1458 (EXPLICIT scaling, basis recorded)
    assert ledger["realised_pnl"] == pytest.approx(0.1458)
    assert "gross_profit + swap + commission" in ledger["realised_pnl_basis"]
    assert ledger["volume_raw"] == 10_000
    assert ledger["volume_lots"] == 0.1  # from tracked ctx
    # R = 0.1458 / 100
    assert row["outcome_r"] == pytest.approx(0.001458)
    assert row["exit_reason"] == EXIT_REASON_TP  # matched tracked TP


def test_exit_row_exit_price_sl_match_and_honest_nones():
    deal = _closing_deal(exit_price=1.0751)
    row = build_exit_row(deal, run=IDENTITY, now=NOW, entry_ctx=dict(ENTRY_CTX))
    assert row["exit_reason"] == EXIT_REASON_SL
    ledger = row["exit_ledger"]
    assert ledger["mfe_r"] is None and "intrabar" in ledger["mfe_r_reason"]
    assert ledger["mae_r"] is None
    assert ledger["bars_held"] is None and ledger["bars_held_reason"]
    assert row["exit_ts"] == datetime.fromtimestamp(
        deal["executed_ms"] / 1000, tz=timezone.utc
    ).isoformat()


def test_exit_row_without_entry_ctx_never_fabricates():
    deal = _closing_deal(symbol_id=99)
    row = build_exit_row(deal, run=IDENTITY, now=NOW, entry_ctx=None)
    validate_row(row, strict_features=False)
    assert row["symbol"] == "symbol_id:99"  # honest wire fact, not a guess
    assert row["exit_reason"] == EXIT_REASON_SERVER_CLOSED
    assert row["outcome_r"] is None  # no tracked risk denominator
    assert row["exit_ledger"]["volume_lots"] is None
    assert "lotSize" in row["exit_ledger"]["volume_lots_reason"]
    # pnl IS on the wire here — the row stays realised-pnl-complete
    assert row["exit_ledger"]["realised_pnl"] == pytest.approx(0.1458)


def test_closing_deal_predicate():
    assert is_closing_deal(_closing_deal())
    assert not is_closing_deal(_entry_deal())  # opening deal
    rejected = _closing_deal(deal_status="REJECTED")
    assert not is_closing_deal(rejected)


# ---------------------------------------------------------------------------
# AC5 scenario 1: fill→exit pair over one emitter
# ---------------------------------------------------------------------------
def test_fill_exit_pair_emits_both(tmp_path):
    live_dir = tmp_path / "live"
    emitter = LiveTradeEmitter(live_dir, run=IDENTITY,
                               now_fn=lambda: NOW)
    assert emitter.emit_fill(
        row_key="9001", trade_id="live/9001", symbol="EURUSD",
        direction="LONG", entry_ts=ENTRY_CTX["entry_ts"], entry_price=1.0800,
        sl_price=1.0750, tp_price=1.0900, strategy="srmr_plus",
        risk_amount=100.0, lots=0.1,
        sizing_meta={
            **sizing_meta_block(
                sizing_source="tracked-order", pip_value_per_lot_used=None,
                risk_amount_target=100.0, risk_amount_implied=None,
            ),
            "entry_confidence": None,
            "entry_confidence_reason": "family does not build a ConfluenceScorer candidate; "
                                      "score is produced only in the TTS-era strategy path",
            "regime_label": None,
            "regime_label_reason": "RegimeDetector is not invoked by this cycle's families "
                                   "(requires HTF frames the walk-forward path never builds)",
        },
    )
    row = build_exit_row(_closing_deal(), run=IDENTITY, now=NOW,
                         entry_ctx=dict(ENTRY_CTX))
    assert emitter.emit_prebuilt("close", row)
    rows = _rows(live_dir)
    assert [r["event"] for r in rows] == ["fill", "close"]
    fill_row, close_row = rows
    # entry features carry the sizing block — never silently defaulted
    feats = fill_row["features"]
    assert feats["sizing_source"] == "tracked-order"
    assert feats["risk_amount_target"] == 100.0
    assert feats["pip_value_per_lot_used"] is None
    assert "not tracked" in feats["pip_value_per_lot_used_reason"]
    assert feats["entry_confidence"] is None and feats["entry_confidence_reason"]
    assert feats["regime_label"] is None and feats["regime_label_reason"]
    assert close_row["exit_ts"] and close_row["exit_price"] == pytest.approx(1.0850)


def test_sizing_meta_block_null_reasons_when_untracked():
    meta = sizing_meta_block()
    for key in ("sizing_source", "pip_value_per_lot_used",
                "risk_amount_target", "risk_amount_implied"):
        assert meta[key] is None
        assert meta[f"{key}_reason"]


# ---------------------------------------------------------------------------
# AC5 scenario 2: exit while down → reconciled at start (exactly-once)
# ---------------------------------------------------------------------------
def test_exit_while_down_reconciled_at_startup(tmp_path):
    live_dir = tmp_path / "live"
    # Roster filled pos-9001 while up, went DOWN, deal closed while down.
    emitter = LiveTradeEmitter(live_dir, run=IDENTITY, now_fn=lambda: NOW)
    emitter.emit_fill(row_key="9001", trade_id="live/9001", symbol="EURUSD",
                      direction="LONG", entry_ts=ENTRY_CTX["entry_ts"],
                      entry_price=1.0800, sl_price=1.0750, tp_price=1.0900,
                      strategy="srmr_plus", risk_amount=100.0, lots=0.1)
    # ...simulated downtime... next start reconciles from a deals pull:
    deals = [_entry_deal(), _closing_deal(exit_price=1.0901)]
    summary = startup_reconcile(
        deals, emitter=emitter, entry_ctx_by_position={"9001": dict(ENTRY_CTX)},
        now=NOW,
    )
    assert summary["closing_deals"] == 1
    assert summary["reconciled"] == 1
    assert summary["reconciled_position_ids"] == ["9001"]
    assert summary["dropped"] == 0
    rows = _rows(live_dir)
    assert len(rows) == 2  # fill + reconciled close — never dropped
    close = rows[-1]
    assert close["exit_ledger"]["reconciled"] is True
    assert close["exit_reason"] == EXIT_REASON_TP
    # restart again: the SAME pull re-served → reconcile is a no-op
    emitter2 = LiveTradeEmitter(live_dir, run=IDENTITY, now_fn=lambda: NOW)
    summary2 = startup_reconcile(
        deals, emitter=emitter2, entry_ctx_by_position={"9001": dict(ENTRY_CTX)},
        now=NOW,
    )
    assert summary2["reconciled"] == 0
    assert summary2["already_recorded"] == 1
    assert len(_rows(live_dir)) == 2


def test_reconcile_never_silently_drops_positionless_closing_deal(tmp_path):
    live_dir = tmp_path / "live"
    emitter = LiveTradeEmitter(live_dir, run=IDENTITY, now_fn=lambda: NOW)
    deal = _closing_deal(position_id=0)
    summary = startup_reconcile([deal], emitter=emitter, now=NOW)
    assert summary["no_position_id"] == 1
    assert summary["reconciled"] == 1
    row = _rows(live_dir)[-1]
    assert row["row_key"].startswith("close:deal:")
    assert row["exit_ledger"]["reconciled"] is True


# ---------------------------------------------------------------------------
# AC5 scenario 3: manual close → manual reason
# ---------------------------------------------------------------------------
def test_manual_close_reconciles_as_manual(tmp_path):
    live_dir = tmp_path / "live"
    emitter = LiveTradeEmitter(live_dir, run=IDENTITY, now_fn=lambda: NOW)
    deals = [_closing_deal(position_id=9002, exit_price=1.0820)]
    summary = startup_reconcile(
        deals, emitter=emitter, manual_position_ids={"9002"}, now=NOW,
    )
    assert summary["reconciled"] == 1
    row = _rows(live_dir)[-1]
    assert row["exit_reason"] == EXIT_REASON_MANUAL
    assert "requested" in row["exit_ledger"]["exit_reason_basis"]
    # manual with deal data available keeps the realised pnl
    assert row["exit_ledger"]["realised_pnl"] is not None


def test_manual_close_without_deal_data_stays_unknown_not_dropped(tmp_path):
    """Hand close where the broker served NO close detail: reason unknown +
    note, row still lands (AC2 'else unknown + note — never silently dropped')."""
    live_dir = tmp_path / "live"
    emitter = LiveTradeEmitter(live_dir, run=IDENTITY, now_fn=lambda: NOW)
    deal = _closing_deal(position_id=9003)
    deal["close_position_detail"] = None
    deal["execution_price"] = 0  # no price on the wire either
    # ...and the broker pull served NO closing deal for this position at all:
    summary = startup_reconcile(
        [], emitter=emitter, manual_position_ids={"9003"}, now=NOW,
    )
    assert summary["reconciled"] == 1
    assert summary.get("manual_no_deal_data") == 1
    row = _rows(live_dir)[-1]
    # AC2 tail case: unknown + note, never silently dropped
    assert row["exit_reason"] == EXIT_REASON_UNKNOWN
    assert row["exit_ledger"]["manual_reported_no_deal_data"] is True
    assert "no broker deal data" in row["exit_ledger"]["exit_reason_basis"]
    # pnl honestly None
    assert row["exit_ledger"]["realised_pnl"] is None
    assert row["outcome_r"] is None


# ---------------------------------------------------------------------------
# AC4: per-account ledger roots stay isolated
# ---------------------------------------------------------------------------
def test_per_account_ledger_roots_isolated(tmp_path):
    dir_a = tmp_path / "acctA"
    dir_b = tmp_path / "acctB"
    emitter_a = LiveTradeEmitter(dir_a, run=LiveRunIdentity(
        service="blend_forward_test_acctA", code_commit="dead123",
        run_start=RUN_START), now_fn=lambda: NOW)
    emitter_b = LiveTradeEmitter(dir_b, run=LiveRunIdentity(
        service="blend_forward_test_acctB", code_commit="dead123",
        run_start=RUN_START), now_fn=lambda: NOW)
    # the SAME position id filled under both accounts (cross-account risk)
    for em in (emitter_a, emitter_b):
        em.emit_fill(row_key="9001", trade_id="live/9001", symbol="EURUSD",
                     direction="LONG", entry_ts=ENTRY_CTX["entry_ts"],
                     entry_price=1.0800, sl_price=1.0750, tp_price=1.0900,
                     strategy="srmr_plus", risk_amount=100.0, lots=0.1)
    deals = [_closing_deal()]
    summary_a = startup_reconcile(deals, emitter=emitter_a,
                                  entry_ctx_by_position={"9001": dict(ENTRY_CTX)},
                                  now=NOW)
    summary_b = startup_reconcile(deals, emitter=emitter_b,
                                  entry_ctx_by_position={"9001": dict(ENTRY_CTX)},
                                  now=NOW)
    assert summary_a["reconciled"] == 1 and summary_b["reconciled"] == 1
    rows_a, rows_b = _rows(dir_a), _rows(dir_b)
    assert len(rows_a) == 2 and len(rows_b) == 2  # no cross-account bleed
    assert rows_a[0]["run_id"] != rows_b[0]["run_id"]
