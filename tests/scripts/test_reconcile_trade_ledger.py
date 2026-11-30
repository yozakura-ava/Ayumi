"""Targeted tests for card 21f19906 — trade-ledger reconcile harness.

Scope (HR5): the 21f19906 m3 delta only —
  * volume convention: wire cents → lots (constant pinned; wrong factor
    shows up as a loud lots mismatch, never a silent pass);
  * money scaling: wire ints scaled by 10**money_digits EXACTLY once;
  * close_reason: honest null + not-on-wire note (descriptor-verified);
  * per-position server truth: entry/exit/vwap over partial closes,
    entry price from closePositionDetail, balance_after;
  * buckets: match / mismatch / ledger_only / server_only (+preledger);
  * mismatch fields: entry_price, lots, exit_price, ledger-open-vs-
    server-closed instrumentation gap, exit timing;
  * non-FILLED deals skipped (counted, never in truth rows);
  * end-to-end main(): truth JSONL + mismatches.json + summary.md.

Fully offline: tmp JSONL fixtures only. No live broker, no live ledger,
no cTrader session (the live service checkout is READ-ONLY for this
build; tests exercise synthetic rows).
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
_REPO = Path(__file__).resolve().parents[2]
_SRC = str(_REPO / "src" / "forex_bot")
_SCRIPTS = str(_REPO / "scripts")
for _p in (_SRC, _SCRIPTS):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import reconcile_trade_ledger as rtl  # noqa: E402

ACCT_SLOT_A = int(SYNTHETIC_ACCOUNT_A)  # fake test id (card b3a20b79: real numbers never in tracked files)

UTC = timezone.utc

#: 2026-11-25T21:00:00Z in epoch-ms — realistic exit timestamps so the
#: exit-timing comparison (vs ledger exit_ts) behaves like production.
EXIT_MS_2026_11_25_2100 = int(
    datetime(2026, 11, 25, 21, 0, tzinfo=UTC).timestamp() * 1000
)


def export_line(row: dict) -> str:
    return json.dumps(row, separators=(",", ":"))


def make_deal(deal_id: int, executed_ms: int, position_id: int, *,
              price: float = 3551.5, side: str = "BUY",
              volume: int = 1_700_000, status: str = "FILLED",
              close_detail: dict | None = None, money_digits: int = 2) -> dict:
    return {
        "deal_id": deal_id, "order_id": deal_id * 10,
        "position_id": position_id, "volume": volume,
        "filled_volume": volume, "symbol_id": 2864,
        "created_ms": executed_ms - 50, "executed_ms": executed_ms,
        "last_update_ms": executed_ms, "execution_price": price,
        "trade_side": side, "deal_status": status,
        "margin_rate": 0.0, "commission": -35,
        "base_to_usd_conversion_rate": 1.0,
        "money_digits": money_digits,
        "close_position_detail": close_detail,
    }


def make_close_detail(entry_price: float, gross: int, *, balance: int = 100_000,
                      closed_volume: int = 1_700_000, money_digits: int = 2,
                      swap: int = 0, commission: int = 0) -> dict:
    return {
        "entry_price": entry_price, "gross_profit": gross,
        "swap": swap, "commission": commission, "balance": balance,
        "quote_to_deposit_conversion_rate": 1.0,
        "closed_volume": closed_volume, "balance_version": 1,
        "pnl_conversion_fee": 0, "money_digits": money_digits,
    }


def make_ledger_row(position_id: int, *, entry_price: float = 3551.5,
                    lots: float = 0.17, exit_price: float | None = None,
                    exit_reason: str = "open", symbol: str = "XAUUSD",
                    entry_ts: str = "2026-11-25T20:30:00",
                    exit_ts: str | None = None) -> dict:
    return {
        "event": "fill", "position_id": position_id,
        "row_key": str(position_id), "lots": lots,
        "entry_price": entry_price, "entry_ts": entry_ts,
        "exit_price": exit_price, "exit_ts": exit_ts,
        "exit_reason": exit_reason,
        "order_id": f"bk-{position_id:09d}",
        "cell_id": f"live:dc-rsi-htf-m15-dc26-htf80 [demo-roster]@{symbol}",
        "run_id": "live-wave5_live_roster-2026-11-24T20:30:14Z",
    }


def write_deals_export(tmp_path: Path, deals: list[dict]) -> Path:
    header = {
        "schema": "ayumi.ctrader-deals", "version": 1,
        "account_id": ACCT_SLOT_A, "count": len(deals),
        "pages": 1, "as_of": "x", "source": "broker-ipc:deals-history",
    }
    path = tmp_path / "deals.jsonl"
    path.write_text(
        "\n".join([export_line(header)] + [export_line(d) for d in deals]) + "\n",
        encoding="utf-8",
    )
    return path


def write_ledger(tmp_path: Path, rows: list[dict]) -> Path:
    path = tmp_path / "ledger.jsonl"
    path.write_text(
        "\n".join(export_line(r) for r in rows) + "\n", encoding="utf-8"
    )
    return path


# ── Conventions ──────────────────────────────────────────────────────────


def test_volume_convention_constant_pinned() -> None:
    # 1 lot = 100_000 units; wire volume is 1/100 units. 0.17 lots must
    # equal 1_700_000 wire cents — the ledger cross-check depends on it.
    assert rtl.VOLUME_WIRE_UNITS_PER_LOT == 10_000_000
    assert 1_700_000 / rtl.VOLUME_WIRE_UNITS_PER_LOT == pytest.approx(0.17)


def test_money_scaling_exact_once() -> None:
    assert rtl._scaled(-1234, 2) == pytest.approx(-12.34)
    assert rtl._scaled(1_000_000, 2) == pytest.approx(10_000.0)
    assert rtl._scaled(None, 2) is None


def test_close_reason_honest_null() -> None:
    deals = [make_deal(1, 1000, 11)]
    truth, _skipped = rtl.build_server_truth(deals)
    row = truth[11]
    assert row["close_reason"] is None
    assert "NOT carried" in row["close_reason_note"]
    assert row["closed"] is False


# ── Server truth ─────────────────────────────────────────────────────────


def test_entry_price_from_close_detail_and_realized_pnl() -> None:
    deals = [
        make_deal(1, 1000, 11, price=3551.0),          # entry fill
        make_deal(2, 9000, 11, price=3552.0, side="SELL",
                  close_detail=make_close_detail(
                      entry_price=3551.0, gross=1234, swap=-10,
                      commission=-35, balance=98_765)),
    ]
    truth, _ = rtl.build_server_truth(deals)
    row = truth[11]
    # Server's own record of the position's ENTRY price (not the exit
    # fill's execution price).
    assert row["entry_price"] == pytest.approx(3551.0)
    assert row["exit_vwap"] == pytest.approx(3552.0)
    assert row["closed"] is True
    assert row["realized"]["gross"] == pytest.approx(12.34)
    assert row["realized"]["swap"] == pytest.approx(-0.10)
    assert row["realized"]["commission"] == pytest.approx(-0.35)
    assert row["realized"]["net"] == pytest.approx(12.34 - 0.10 - 0.35)
    assert row["realized"]["balance_after"] == pytest.approx(987.65)


def test_exit_vwap_over_partial_closes() -> None:
    cd1 = make_close_detail(entry_price=100.0, gross=0)
    cd2 = make_close_detail(entry_price=100.0, gross=0)
    deals = [
        make_deal(1, 1000, 12, price=100.0),
        make_deal(2, 2000, 12, price=101.0, side="SELL", volume=850_000,
                  close_detail=cd1),
        make_deal(3, 3000, 12, price=103.0, side="SELL", volume=850_000,
                  close_detail=cd2),
    ]
    truth, _ = rtl.build_server_truth(deals)
    row = truth[12]
    expected = (101.0 * 850_000 + 103.0 * 850_000) / 1_700_000
    assert row["exit_vwap"] == pytest.approx(expected)
    assert row["exit_lots"] == pytest.approx(0.17)
    assert row["exit_last_ms"] == 3000


def test_nonfilled_deals_skipped_and_counted() -> None:
    deals = [
        make_deal(1, 1000, 13),
        make_deal(2, 1100, 13, status="REJECTED"),
    ]
    truth, skipped = rtl.build_server_truth(deals)
    assert skipped == 1
    assert set(truth) == {13}
    assert truth[13]["deal_count"] == 1


# ── Reconcile buckets + mismatch fields ──────────────────────────────────


def test_matched_position_verdict_match(tmp_path) -> None:
    deals = [
        make_deal(1, EXIT_MS_2026_11_25_2100 - 8_000_000, 21, price=3551.5),
        make_deal(2, EXIT_MS_2026_11_25_2100, 21, price=3550.0, side="SELL",
                  close_detail=make_close_detail(3551.5, -500, swap=-10,
                                                 commission=-35)),
    ]
    ledger = [make_ledger_row(21, entry_price=3551.5, lots=0.17,
                              exit_price=3550.0, exit_reason="tp",
                              exit_ts="2026-11-25T21:00:00")]
    truth, mism, counts = rtl.reconcile(deals, ledger, time_tol_ms=3_600_000)
    assert counts["match"] == 1
    row = next(r for r in truth if r["position_id"] == 21)
    assert row["verdict"] == "match"
    assert row["symbol"] == "XAUUSD"
    assert mism == []


def test_entry_price_mismatch(tmp_path) -> None:
    deals = [make_deal(1, 1000, 22, price=3551.5)]
    ledger = [make_ledger_row(22, entry_price=3553.0, lots=0.17)]
    _t, mism, counts = rtl.reconcile(deals, ledger)
    assert counts["mismatch"] == 1
    fields = {m["field"] for m in mism}
    assert "entry_price" in fields
    m = next(m for m in mism if m["field"] == "entry_price")
    assert m["ledger"] == pytest.approx(3553.0)
    assert m["server"] == pytest.approx(3551.5)


def test_lots_factor_mismatch_is_loud(tmp_path) -> None:
    # The live volume-convention cross-check: if the wire-volume factor
    # assumption were wrong (e.g. off by 100), THIS is where it shows.
    deals = [make_deal(1, 1000, 23, volume=17_000)]  # 0.0017 lots
    ledger = [make_ledger_row(23, lots=0.17)]
    _t, mism, counts = rtl.reconcile(deals, ledger)
    assert counts["mismatch"] == 1
    lots_m = [m for m in mism if m["field"] == "lots"]
    assert lots_m and lots_m[0]["ledger"] == pytest.approx(0.17)
    assert lots_m[0]["server"] == pytest.approx(0.0017)


def test_ledger_only_and_server_only_buckets() -> None:
    deals = [
        # 24: in both (match); 25: ledger only; 26: server only, preledger
        make_deal(1, 1000, 24, price=100.0),
        make_deal(2, 500, 26, price=200.0),  # predates ledger's earliest
    ]
    ledger = [
        make_ledger_row(24, entry_price=100.0, lots=0.17, symbol="XAUUSD",
                        entry_ts="2026-11-25T20:30:00"),
        make_ledger_row(25, entry_price=150.0, lots=0.5, symbol="USDJPY"),
    ]
    truth, mism, counts = rtl.reconcile(deals, ledger, time_tol_ms=3_600_000)
    assert counts["match"] == 1
    assert counts["ledger_only"] == 1
    assert counts["server_only"] == 1
    assert counts["server_only_preledger"] == 1
    verdicts = {r["position_id"]: r["verdict"] for r in truth}
    assert verdicts == {24: "match", 25: "ledger_only", 26: "server_only"}
    assert any(m["field"] == "no_ledger_row" and m["position_id"] == 26
               for m in mism)
    assert any(m["field"] == "no_server_deals" and m["position_id"] == 25
               for m in mism)


def test_ledger_open_server_closed_instrumentation_gap() -> None:
    deals = [
        make_deal(1, 1000, 27, price=100.0),
        make_deal(2, 2000, 27, price=99.0, side="SELL",
                  close_detail=make_close_detail(100.0, -250)),
    ]
    ledger = [make_ledger_row(27, entry_price=100.0, lots=0.17)]  # exit null
    _t, mism, counts = rtl.reconcile(deals, ledger)
    assert counts["mismatch"] == 1
    assert any(m["field"] == "ledger_open_server_closed" for m in mism)


def test_exit_price_mismatch_when_both_closed() -> None:
    deals = [
        make_deal(1, 1000, 28, price=100.0),
        make_deal(2, 2000, 28, price=101.0, side="SELL",
                  close_detail=make_close_detail(100.0, 500)),
    ]
    ledger = [make_ledger_row(28, entry_price=100.0, lots=0.17,
                              exit_price=105.0, exit_reason="sl",
                              exit_ts="2026-11-25T20:35:00")]
    _t, mism, counts = rtl.reconcile(deals, ledger, time_tol_ms=3_600_000)
    assert counts["mismatch"] == 1
    assert any(m["field"] == "exit_price" for m in mism)


def test_ledger_closed_server_open_gap() -> None:
    deals = [make_deal(1, 1000, 29, price=100.0)]
    ledger = [make_ledger_row(29, entry_price=100.0, lots=0.17,
                              exit_price=99.0, exit_reason="sl",
                              exit_ts="2026-11-25T20:35:00")]
    _t, mism, counts = rtl.reconcile(deals, ledger)
    assert counts["mismatch"] == 1
    assert any(m["field"] == "ledger_closed_server_open" for m in mism)


# ── End-to-end main() ────────────────────────────────────────────────────


def test_main_writes_three_reports(tmp_path, capsys) -> None:
    deals = [
        make_deal(1, EXIT_MS_2026_11_25_2100 - 8_000_000, 31, price=3551.5),
        make_deal(2, EXIT_MS_2026_11_25_2100, 31, price=3550.0, side="SELL",
                  close_detail=make_close_detail(3551.5, -500, swap=-10,
                                                 commission=-35)),
        make_deal(3, 500, 32, price=159.0),  # server-only preledger
    ]
    ledger = [
        make_ledger_row(31, entry_price=3551.5, lots=0.17,
                        exit_price=3550.0, exit_reason="tp",
                        exit_ts="2026-11-25T21:00:00"),
        make_ledger_row(33, entry_price=1.31, lots=0.5, symbol="GBPUSD"),
    ]
    deals_path = write_deals_export(tmp_path, deals)
    ledger_path = write_ledger(tmp_path, ledger)
    out_dir = tmp_path / "reports"
    rc = rtl.main([
        "--deals", str(deals_path),
        "--ledger", str(ledger_path),
        "--out-dir", str(out_dir),
        "--time-tol-ms", "3600000",
    ])
    assert rc == 0
    truth_files = list(out_dir.glob("*.truth.jsonl"))
    mism_files = list(out_dir.glob("*.mismatches.json"))
    summary_files = list(out_dir.glob("*.summary.md"))
    assert len(truth_files) == len(mism_files) == len(summary_files) == 1

    truth = [json.loads(l) for l in
             truth_files[0].read_text(encoding="utf-8").splitlines()]
    verdicts = {r["position_id"]: r["verdict"] for r in truth}
    assert verdicts == {31: "match", 32: "server_only", 33: "ledger_only"}
    row31 = next(r for r in truth if r["position_id"] == 31)
    assert row31["server"]["realized"]["net"] == pytest.approx(-5.45)
    assert row31["server"]["close_reason"] is None

    payload = json.loads(mism_files[0].read_text(encoding="utf-8"))
    assert payload["buckets"]["match"] == 1
    assert payload["buckets"]["server_only_preledger"] == 1
    assert "buckets" in payload and "mismatches" in payload

    summary = summary_files[0].read_text(encoding="utf-8")
    assert "reconciliation summary" in summary
    # Mismatch table renders the non-match position ids (32 server_only,
    # 33 ledger_only); the matched 31 stays out of the table.
    assert "| 32 |" in summary and "| 33 |" in summary
    assert "| 31 |" not in summary

    out = capsys.readouterr().out
    assert "3 positions" in out and "match" in out


def test_main_missing_ledger_exit3(tmp_path, capsys) -> None:
    deals_path = write_deals_export(tmp_path, [make_deal(1, 1000, 41)])
    rc = rtl.main([
        "--deals", str(deals_path),
        "--ledger", str(tmp_path / "nope.jsonl"),
        "--out-dir", str(tmp_path),
    ])
    assert rc == 3
    assert "ledger fills not found" in capsys.readouterr().err


def test_main_missing_deals_exit3(tmp_path, capsys) -> None:
    ledger_path = write_ledger(tmp_path, [make_ledger_row(42)])
    rc = rtl.main([
        "--deals", str(tmp_path / "nope.jsonl"),
        "--ledger", str(ledger_path),
        "--out-dir", str(tmp_path),
    ])
    assert rc == 3
    assert "deals export not found" in capsys.readouterr().err


def test_main_bad_export_schema_exit2(tmp_path, capsys) -> None:
    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"schema": "something-else", "version": 1}\n', encoding="utf-8")
    ledger_path = write_ledger(tmp_path, [make_ledger_row(43)])
    rc = rtl.main([
        "--deals", str(bad),
        "--ledger", str(ledger_path),
        "--out-dir", str(tmp_path),
    ])
    assert rc == 2
    assert "bad input" in capsys.readouterr().err
