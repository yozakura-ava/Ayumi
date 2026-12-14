#!/usr/bin/env python3
"""Canonical per-trade emitter — server-truth dataset for demo account ACCT_SLOT_A.

Builds data/exports/canonical_trades_v1.jsonl (+ .sha256 sidecar) by merging:
  - cTrader deal-history export (server truth)
  - local tft_trade_v1 ledger (strategy context: family, sl/tp, cell)
and flags every approximate/quarantined row explicitly. Read-only on inputs.

Provenance flags (mandatory, never silently mixed):
  preledger-unvalidated : entry_ts < PRELEDGER_CUTOVER (2026-11-24T20:30Z)
  contested             : position 306395478 (ledger fill with no server deals)
  netted                : netting-account position where a second entry fill merged
  netted-partial        : real entry fills where closed volume != entry volume
  entry-unconfirmed     : entry fills absent from the export; entry fields derived
                          from close_position_detail, never silent zeros
  reconstructed         : ledger-only row, no server deals (bar-walk-only)
"""
from __future__ import annotations

import hashlib
import json
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from rsi_v2.exit_ledger import active_ledger_rows

REPO = Path(__file__).resolve().parent.parent
DATA_REPO = Path.home() / "projects/Ayumi"  # data/ is gitignored; exports live in the main checkout

def _resolve_default_account() -> int:
    """Resolve ACCT_SLOT_A to the real demo account id (card b3a20b79)."""
    sys.path.insert(0, str(REPO / "src"))
    from forex_bot.slot_accounts import resolve_account

    return int(resolve_account(REPO, "ACCT_SLOT_A"))

ACCOUNT_ID = _resolve_default_account()  # slot alias -> gitignored local config
DEALS_GLOBS = [REPO / f"data/exports/ctrader_deals_{ACCOUNT_ID}_*.jsonl",
               DATA_REPO / f"data/exports/ctrader_deals_{ACCOUNT_ID}_*.jsonl"]
LEDGER_PATH = Path.home() / "services/ayumi-engine/data/rsi_v2/live/tft_trade_v1.jsonl"
OUT_JSONL = REPO / "data/exports/canonical_trades_v1.jsonl"
OUT_SHA = OUT_JSONL.with_suffix(".jsonl.sha256")



PRELEDGER_CUTOVER = datetime(2026, 11, 24, 20, 30, 0, tzinfo=timezone.utc)
CONTESTED_POSITIONS = {306395478}
SYMBOL_ID_FALLBACK = {2: "EURUSD", 4: "USDJPY", 5: "XAUUSD"}  # verified vs ledger joins; extend as needed


def ms_to_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def parse_ts(s: str):
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def load_deals():
    src = next((f for g in DEALS_GLOBS for f in sorted(g.parent.glob(g.name))[ -1:] ), None)
    if src is None:
        sys.exit(f"no deals export matching {[str(g) for g in DEALS_GLOBS]}")
    rows = []
    with src.open() as fh:
        header = json.loads(fh.readline())
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return header, src, rows


def load_ledger():
    by_pos = defaultdict(list)
    if not LEDGER_PATH.exists():
        return by_pos
    with LEDGER_PATH.open() as fh:
        rows = [json.loads(line) for line in fh if line.strip()]
    for r in active_ledger_rows(rows):
        if r.get("position_id") is not None:
            by_pos[r["position_id"]].append(r)
    return by_pos


def build_symbol_map(deals, ledger):
    """symbol_id -> name, from ledger joins (authoritative) then static fallback."""
    m = dict(SYMBOL_ID_FALLBACK)
    for d in deals:
        pid = d["position_id"]
        if pid in ledger:
            m.setdefault(d["symbol_id"], ledger[pid][0]["symbol"])
    return m


def close_reason_for(row, ledger_row):
    if ledger_row:
        er = ledger_row[0].get("exit_reason")
        if er and er != "open":
            return er
    return "open"


def build_rows(deals, ledger, symbol_map):
    """Emit canonical rows + stats dicts from raw deal rows and ledger fills."""
    by_pos = defaultdict(list)
    for d in deals:
        by_pos[d["position_id"]].append(d)

    rows = []
    stats = defaultdict(int)

    for pid, ds in sorted(by_pos.items()):
        ds.sort(key=lambda d: d["executed_ms"])
        entries = [d for d in ds if not d.get("close_position_detail")]
        closes = [d for d in ds if d.get("close_position_detail")]
        first = ds[0]
        side = "buy" if first["trade_side"] == "BUY" else "sell"
        lrow = ledger.get(pid)
        symbol = symbol_map.get(first.get("symbol_id"), f"symid-{first.get('symbol_id')}")
        family = lrow[0].get("family", "unknown") if lrow else "unknown"

        flags = []
        entry_ts_iso = ms_to_iso(first["executed_ms"])
        if parse_ts(entry_ts_iso) < PRELEDGER_CUTOVER:
            flags.append("preledger-unvalidated")
        if pid in CONTESTED_POSITIONS:
            flags.append("contested")

        entry_vol = sum(d["filled_volume"] for d in entries)
        lots = entry_vol / 10_000_000.0
        entry_price = round(sum(d["execution_price"] * d["filled_volume"] for d in entries)
                            / max(entry_vol, 1), 6)

        if closes:
            exit_d = closes[-1]
            cpd = exit_d["close_position_detail"]
            exit_ts_iso = ms_to_iso(exit_d["executed_ms"])
            # H1 (r2): the closing deal's OWN execution price, not the position's
            # entry VWAP carried in close_position_detail['entry_price'].
            exit_price = exit_d["execution_price"]
            net_cents = cpd.get("gross_profit", 0) + cpd.get("swap", 0) + cpd.get("commission", 0)
            pnl = round(net_cents / 100.0, 2)
            closed_vol = cpd.get("closed_volume", 0)
            # H2 (r2): entry fills absent from the export — derive entry fields from
            # the close detail and quarantine explicitly; never emit silent zeros or
            # a false netted-partial flag.
            if not entries:
                entry_ts_iso = exit_ts_iso
                entry_price = round(cpd.get("entry_price", 0.0), 6)
                lots = round(cpd.get("closed_volume", 0) / 10_000_000.0, 4)
                entry_vol = cpd.get("closed_volume", 0)
                flags.append("entry-unconfirmed")
                stats["entry-unconfirmed"] += 1
            # netting: a second entry fill merged into the same server position —
            # reserved for real multi-fill merges only.
            if len(entries) > 1:
                flags.append("netted")
                stats["netted"] += 1
            elif entries and closed_vol != entry_vol:
                flags.append("netted-partial")
                stats["netted-partial"] += 1
            reason = close_reason_for(None, lrow)
            if reason == "open":
                reason = "close" if closed_vol >= entry_vol else "netting-partial"
            stats["closed"] += 1
        else:
            exit_ts_iso = None
            exit_price = None
            pnl = 0.0
            reason = "open"
            stats["open"] += 1

        rows.append({
            "position_id": pid,
            "account_id": ACCOUNT_ID,
            "symbol": symbol,
            "side": side,
            "family": family,
            "entry_ts": entry_ts_iso,
            "entry_price": entry_price,
            "exit_ts": exit_ts_iso,
            "exit_price": exit_price,
            "lots": round(lots, 4),
            "realized_pnl_usd": pnl,
            "close_reason": reason,
            "source": "server",
            "provenance": flags,
        })

    # Ledger-only rows: fills the server export never confirms -> reconstructed
    server_pids = set(by_pos)
    for pid, lrows in sorted(ledger.items()):
        if pid in server_pids:
            continue
        lr = lrows[0]
        flags = ["reconstructed"]
        ts = parse_ts(lr.get("entry_ts"))
        if ts and ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if ts and ts < PRELEDGER_CUTOVER:
            flags.append("preledger-unvalidated")
        if pid in CONTESTED_POSITIONS:
            flags.append("contested")
        closed = lr.get("exit_reason") not in (None, "", "open")
        rows.append({
            "position_id": pid,
            "account_id": ACCOUNT_ID,
            "symbol": lr.get("symbol", "unknown"),
            "side": "buy" if lr.get("side", -1) == 1 else "sell",
            "family": lr.get("family", "unknown"),
            "entry_ts": lr.get("entry_ts"),
            "entry_price": lr.get("entry_price"),
            "exit_ts": lr.get("exit_ts"),
            "exit_price": lr.get("exit_price"),
            "lots": lr.get("lots"),
            "realized_pnl_usd": 0.0,
            "close_reason": lr.get("exit_reason", "open"),
            "source": "reconstructed",
            "provenance": flags,
        })
        stats["reconstructed"] += 1

    rows.sort(key=lambda r: (r["entry_ts"] or "", r["position_id"]))
    return rows, stats


def main():
    header, deals_src, deals = load_deals()
    ledger = load_ledger()
    symbol_map = build_symbol_map(deals, ledger)
    rows, stats = build_rows(deals, ledger, symbol_map)

    OUT_JSONL.parent.mkdir(parents=True, exist_ok=True)
    with OUT_JSONL.open("w") as fh:
        for r in rows:
            fh.write(json.dumps(r, sort_keys=False) + "\n")
    digest = hashlib.sha256(OUT_JSONL.read_bytes()).hexdigest()
    OUT_SHA.write_text(f"{digest}  {OUT_JSONL.name}\n")

    server_pnl = round(sum(r["realized_pnl_usd"] for r in rows if r["source"] == "server"), 2)
    summary = {
        "rows": len(rows),
        "server": len(rows) - stats["reconstructed"],
        "reconstructed": stats["reconstructed"],
        "netted": stats["netted"],
        "netted-partial": stats["netted-partial"],
        "entry-unconfirmed": stats["entry-unconfirmed"],
        "open": stats["open"],
        "server_realized_pnl_usd": server_pnl,
        "deals_header_count": header.get("count"),
        "deals_source": str(deals_src),
    }
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
