#!/usr/bin/env python3
"""Reconcile cTrader server-truth deals against the strategy trade ledger.

Card 21f19906 (AC3): join the deals export (scripts/ctrader_deal_history.py
output) with the ledger fills (services/ayumi-engine/data/rsi_v2/live/
tft_trade_v1.jsonl) by position_id; emit per-position TRUTH rows (entry/
exit prices, lots, realized PnL from the server, close reason slot) plus a
mismatch report. Read-only over both inputs; writes only to --out-dir.

Conventions (labeled, card 21f19906 postmortem):
  * VOLUME: wire deal volume is in 1/100 units (cents of units); 1 lot =
    100,000 units → lots = volume / 10_000_000. Unit semantics are not
    verifiable from protobuf descriptors — a wrong factor shows up as a
    loud lots-mismatch bucket here, never as a silent pass.
  * MONEY: closePositionDetail money fields are ints scaled by
    10**money_digits (2 ⇒ cents). Scaling happens ONCE, here, explicitly.
  * CLOSE REASON: ProtoOADeal carries NO close-reason field (verified
    descriptor, SDK on disk). truth rows emit close_reason: null with an
    explicit note — never fabricated (house rule).

Verdicts: match | mismatch | ledger_only | server_only (server_only rows
carry preledger=true when the position's first deal predates the ledger's
earliest entry — the known polluted Nov-24 pre-ledger block).

Usage:
    PYTHONPATH=src/forex_bot:src .venv/bin/python scripts/reconcile_trade_ledger.py \
        [--deals data/exports/ctrader_deals_ACCT_SLOT_A_<ts>.jsonl] \
        [--ledger services/ayumi-engine/data/rsi_v2/live/tft_trade_v1.jsonl] \
        [--out-dir data/reports]

Exit taxonomy: 0 reports written · 2 bad args · 3 missing input file(s) ·
1 unexpected (loud, never silent).
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]

SCHEMA = "ayumi.reconcile-trade-ledger"
SCHEMA_VERSION = 1

#: cTrader wire volume convention: 1/100 units, 1 lot = 100_000 units.
#: Cross-checked live by this harness (a wrong factor ⇒ lots mismatches).
VOLUME_WIRE_UNITS_PER_LOT = 10_000_000

#: A closing deal is one carrying close_position_detail.
CLOSE_DETAIL_KEY = "close_position_detail"

#: Ledger exit_ts vs server exit_last_ms tolerance (strategy-loop write
#: latency vs exchange execution clock — generous, labeled).
DEFAULT_TIME_TOL_MS = 60_000

#: Deals with these statuses have no position impact — counted, skipped.
TRADE_STATUS = "FILLED"

CLOSE_REASON_NOTE = (
    "close reason is NOT carried on the ProtoOADeal wire message "
    "(descriptor-verified, installed SDK) — never fabricated"
)
import os  # card b3a20b79
def _ayumi_reports_dir(*parts: str) -> Path:
    """Private P/L report root (card b3a20b79): AYUMI_REPORTS_DIR override."""
    root = os.environ.get("AYUMI_REPORTS_DIR") or str(Path.home() / "private" / "ayumi-reports")
    return Path(root).joinpath(*parts)


def _ts_to_ms(value: str) -> int:
    """Ledger timestamp → epoch-ms; naive strings are UTC by ledger
    convention (rsi_v2 tft_trade_v1 writes local-naive UTC) — never
    interpreted in the host's timezone (deterministic books)."""
    dt = datetime.fromisoformat(str(value))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Join cTrader deals ↔ ledger fills by position_id "
        "(card 21f19906 AC3); per-position truth rows + mismatch report.",
    )
    parser.add_argument("--deals", default=None, metavar="JSONL",
                        help="deals export (default: newest "
                             "data/exports/ctrader_deals_*.jsonl)")
    parser.add_argument(
        "--ledger", default=str(
            REPO / "services/ayumi-engine/data/rsi_v2/live/tft_trade_v1.jsonl"
        ),
        metavar="JSONL",
        help="ledger fills (default: the card-named live-service path)",
    )
    parser.add_argument("--out-dir", default=_ayumi_reports_dir("data/reports"),
                        metavar="DIR")
    parser.add_argument("--price-tol-abs", type=float, default=1e-4)
    parser.add_argument("--price-tol-frac", type=float, default=1e-6)
    parser.add_argument("--lots-tol", type=float, default=1e-6)
    parser.add_argument("--time-tol-ms", type=int, default=DEFAULT_TIME_TOL_MS)
    return parser.parse_args(argv)


# ── Loading ──────────────────────────────────────────────────────────────


def load_deals(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Read an AC2 export → (header, deals) — header schema validated."""
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines:
        raise ValueError(f"{path}: empty deals export")
    header = json.loads(lines[0])
    if header.get("schema") != "ayumi.ctrader-deals":
        raise ValueError(
            f"{path}: not a deals export (schema={header.get('schema')!r})"
        )
    deals = [json.loads(line) for line in lines[1:] if line.strip()]
    return header, deals


def load_ledger(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("event") == "fill":
            rows.append(row)
    return rows


def ledger_symbol(row: dict[str, Any]) -> str | None:
    """cell_id 'live:...@XAUUSD' → 'XAUUSD' (last @-suffix)."""
    cell = str(row.get("cell_id") or "")
    return cell.rsplit("@", 1)[-1] if "@" in cell else None


# ── Server-truth aggregation (per position_id) ──────────────────────────


def _scaled(money: int | float | None, money_digits: int) -> float | None:
    """Wire money int → currency units, scaled EXACTLY once."""
    if money is None:
        return None
    return float(money) / float(10 ** int(money_digits))


def build_server_truth(
    deals: list[dict[str, Any]],
) -> tuple[dict[int, dict[str, Any]], int]:
    """Group FILLED deals by position_id → per-position server truth.

    Returns (truth_by_position, skipped_nonfilled_count).
    """
    by_position: dict[int, list[dict[str, Any]]] = {}
    skipped = 0
    for d in deals:
        if str(d.get("deal_status")) != TRADE_STATUS:
            skipped += 1
            continue
        pid = int(d.get("position_id") or 0)
        by_position.setdefault(pid, []).append(d)

    truth: dict[int, dict[str, Any]] = {}
    for pid, rows in by_position.items():
        rows.sort(key=lambda r: (int(r["executed_ms"]), int(r["deal_id"])))
        first = rows[0]
        closes = [r for r in rows if r.get(CLOSE_DETAIL_KEY)]
        entry_lots = int(first["volume"]) / VOLUME_WIRE_UNITS_PER_LOT
        exit_volume_sum = sum(int(r["volume"]) for r in closes)
        exit_lots = exit_volume_sum / VOLUME_WIRE_UNITS_PER_LOT
        if closes and exit_volume_sum > 0:
            exit_vwap = sum(
                float(r["execution_price"]) * int(r["volume"]) for r in closes
            ) / exit_volume_sum
        else:
            exit_vwap = None

        gross = swap = commission = fee = 0.0
        balance_after: float | None = None
        money_digits = int(first.get("money_digits", 2))
        for r in closes:
            c = r[CLOSE_DETAIL_KEY]
            md = int(c.get("money_digits", money_digits))
            gross += _scaled(c.get("gross_profit"), md) or 0.0
            swap += _scaled(c.get("swap"), md) or 0.0
            commission += _scaled(c.get("commission"), md) or 0.0
            fee += _scaled(c.get("pnl_conversion_fee"), md) or 0.0
            balance_after = _scaled(c.get("balance"), md)  # last close wins

        entry_price_server = (
            _scaled_close_entry(closes[-1][CLOSE_DETAIL_KEY])
            if closes else float(first["execution_price"])
        )
        truth[pid] = {
            "position_id": pid,
            "symbol_id": int(first.get("symbol_id") or 0),
            "deal_count": len(rows),
            "entry_price": entry_price_server,
            "entry_executed_ms": int(first["executed_ms"]),
            "entry_side": str(first.get("trade_side")),
            "entry_lots": entry_lots,
            "exit_lots": exit_lots,
            "exit_vwap": exit_vwap,
            "exit_last_ms": (
                int(closes[-1]["executed_ms"]) if closes else None
            ),
            "realized": {
                "gross": gross,
                "swap": swap,
                "commission": commission,
                "pnl_conversion_fee": fee,
                "net": gross + swap + commission + fee,
                "balance_after": balance_after,
                "money_digits": money_digits,
            },
            "close_reason": None,
            "close_reason_note": CLOSE_REASON_NOTE,
            "closed": bool(closes),
        }
    return truth, skipped


def _scaled_close_entry(close_detail: dict[str, Any]) -> float:
    # closePositionDetail.entryPrice is a DOUBLE on the wire (already in
    # price units — descriptor field type 1, not a scaled money int).
    return float(close_detail.get("entry_price"))


# ── Reconciliation ───────────────────────────────────────────────────────


def _price_off(a: float, b: float, abs_tol: float, frac_tol: float) -> bool:
    return abs(a - b) > max(abs_tol, frac_tol * abs(b))


def reconcile(
    deals: list[dict[str, Any]],
    ledger_rows: list[dict[str, Any]],
    *,
    price_tol_abs: float = 1e-4,
    price_tol_frac: float = 1e-6,
    lots_tol: float = 1e-6,
    time_tol_ms: int = DEFAULT_TIME_TOL_MS,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """Join deals ↔ ledger by position_id.

    Returns (truth_rows, mismatch_rows, bucket_counts).
    """
    server_truth, skipped = build_server_truth(deals)

    ledger_by_pid: dict[int, list[dict[str, Any]]] = {}
    for row in ledger_rows:
        pid = int(row.get("position_id") or 0)
        ledger_by_pid.setdefault(pid, []).append(row)

    min_ledger_entry_ms: int | None = None
    for row in ledger_rows:
        ts = row.get("entry_ts")
        if ts:
            ms = _ts_to_ms(ts)
            min_ledger_entry_ms = (
                ms if min_ledger_entry_ms is None
                else min(min_ledger_entry_ms, ms)
            )

    truth_rows: list[dict[str, Any]] = []
    mismatch_rows: list[dict[str, Any]] = []
    counts: dict[str, int] = {
        "match": 0, "mismatch": 0, "ledger_only": 0, "server_only": 0,
        "server_only_preledger": 0, "ledger_rows_per_position_multi": 0,
        "deals_skipped_nonfilled": skipped,
    }

    def mismatch(pid: int, field: str, ledger_val: Any, server_val: Any,
                 delta: Any = None) -> None:
        mismatch_rows.append({
            "position_id": pid,
            "field": field,
            "ledger": ledger_val,
            "server": server_val,
            "delta": delta,
        })

    for pid in sorted(set(server_truth) | set(ledger_by_pid)):
        server = server_truth.get(pid)
        lrows = ledger_by_pid.get(pid)
        if len(lrows or ()) > 1:
            counts["ledger_rows_per_position_multi"] += 1
        ledger = lrows[0] if lrows else None

        ledger_view = None
        if ledger is not None:
            ledger_view = {
                "entry_price": ledger.get("entry_price"),
                "entry_ts": ledger.get("entry_ts"),
                "exit_price": ledger.get("exit_price"),
                "exit_ts": ledger.get("exit_ts"),
                "exit_reason": ledger.get("exit_reason"),
                "lots": ledger.get("lots"),
                "order_id": ledger.get("order_id"),
                "cell_id": ledger.get("cell_id"),
            }
        server_view = None
        mismatches: list[dict[str, Any]] = []

        if server is not None and ledger is None:
            counts["server_only"] += 1
            preledger = (
                min_ledger_entry_ms is not None
                and server["entry_executed_ms"] < min_ledger_entry_ms
            )
            if preledger:
                counts["server_only_preledger"] += 1
            server_view = server
            verdict = "server_only"
            mismatch(pid, "no_ledger_row", None,
                     {"entry_executed_ms": server["entry_executed_ms"],
                      "preledger": preledger})
        elif server is None and ledger is not None:
            counts["ledger_only"] += 1
            verdict = "ledger_only"
            mismatch(pid, "no_server_deals", ledger.get("entry_ts"), None)
        elif server is not None and ledger is not None:
            server_view = server
            # entry price
            lp = float(ledger.get("entry_price") or 0.0)
            sp = float(server["entry_price"])
            if _price_off(lp, sp, price_tol_abs, price_tol_frac):
                mismatch(pid, "entry_price", lp, sp, sp - lp)
            # lots (volume-convention cross-check lives HERE)
            ll = float(ledger.get("lots") or 0.0)
            sl = float(server["entry_lots"])
            if abs(ll - sl) > lots_tol:
                mismatch(pid, "lots", ll, sl, sl - ll)
            # exit price (only when BOTH sides claim a close)
            lex = ledger.get("exit_price")
            if lex is not None and server["exit_vwap"] is not None:
                lex = float(lex)
                if _price_off(lex, float(server["exit_vwap"]),
                              price_tol_abs, price_tol_frac):
                    mismatch(pid, "exit_price", lex,
                             server["exit_vwap"],
                             float(server["exit_vwap"]) - lex)
            # instrumentation gap: ledger says open, server shows closed
            if lex is None and server["closed"]:
                mismatch(pid, "ledger_open_server_closed",
                         {"exit_price": None, "exit_ts": ledger.get("exit_ts")},
                         {"exit_vwap": server["exit_vwap"],
                          "exit_last_ms": server["exit_last_ms"]})
            # and the reverse: ledger closed, server never closed it
            if lex is not None and not server["closed"]:
                mismatch(pid, "ledger_closed_server_open",
                         {"exit_price": lex, "exit_ts": ledger.get("exit_ts")},
                         None)
            # exit timing, when both sides have it
            let = ledger.get("exit_ts")
            if let is not None and server["exit_last_ms"] is not None:
                let_ms = _ts_to_ms(let)
                delta = server["exit_last_ms"] - let_ms
                if abs(delta) > time_tol_ms:
                    mismatch(pid, "exit_time_ms", let,
                             server["exit_last_ms"], delta)
            verdict = "mismatch" if mismatch_rows and any(
                m["position_id"] == pid for m in mismatch_rows
            ) else "match"
            counts[verdict] += 1
        else:  # pragma: no cover — pid from neither side is impossible
            continue

        truth_rows.append({
            "schema": SCHEMA,
            "version": SCHEMA_VERSION,
            "position_id": pid,
            "symbol": ledger_symbol(ledger) if ledger else None,
            "verdict": verdict,
            "ledger": ledger_view,
            "server": server_view,
            "mismatches": [m for m in mismatch_rows if m["position_id"] == pid],
        })

    return truth_rows, mismatch_rows, counts


# ── Report writing ───────────────────────────────────────────────────────


def write_reports(
    out_dir: Path,
    stamp: str,
    truth_rows: list[dict[str, Any]],
    mismatch_rows: list[dict[str, Any]],
    counts: dict[str, int],
    *,
    deals_path: Path,
    ledger_path: Path,
) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    truth_path = out_dir / f"reconcile_trade_ledger_{stamp}.truth.jsonl"
    mism_path = out_dir / f"reconcile_trade_ledger_{stamp}.mismatches.json"
    summary_path = out_dir / f"reconcile_trade_ledger_{stamp}.summary.md"

    with truth_path.open("w", encoding="utf-8", newline="\n") as fh:
        for row in truth_rows:
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
    mism_path.write_text(
        json.dumps({
            "schema": SCHEMA, "version": SCHEMA_VERSION,
            "deals_source": str(deals_path),
            "ledger_source": str(ledger_path),
            "buckets": counts,
            "mismatches": mismatch_rows,
        }, indent=2) + "\n",
        encoding="utf-8",
    )

    lines = [
        "# Trade-ledger reconciliation summary (card 21f19906 AC3)",
        "",
        f"- deals source: `{deals_path}`",
        f"- ledger source: `{ledger_path}`",
        f"- buckets: {json.dumps(counts, sort_keys=True)}",
        f"- mismatch fields: {len(mismatch_rows)}",
        "",
        "| position_id | verdict | field | ledger | server | delta |",
        "|---|---|---|---|---|---|",
    ]
    for m in mismatch_rows:
        lines.append(
            f"| {m['position_id']} | — | {m['field']} | "
            f"`{json.dumps(m['ledger'])}` | `{json.dumps(m['server'])}` | "
            f"`{json.dumps(m['delta'])}` |"
        )
    summary_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return [truth_path, mism_path, summary_path]


# ── Entry point ──────────────────────────────────────────────────────────

EXIT_OK = 0
EXIT_ARGS = 2
EXIT_MISSING_INPUT = 3
EXIT_INTERNAL = 1


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    deals_path = (
        Path(args.deals) if args.deals
        else newest_deals_export(REPO / "data" / "exports")
    )
    if deals_path is None or not deals_path.is_file():
        looked = args.deals or "newest data/exports/ctrader_deals_*.jsonl"
        print(
            f"reconcile: deals export not found (pass --deals; looked for {looked})",
            file=sys.stderr,
        )
        return EXIT_MISSING_INPUT
    ledger_path = Path(args.ledger)
    if not ledger_path.is_file():
        print(
            f"reconcile: ledger fills not found: {ledger_path} "
            "(pass --ledger with the live-service path)",
            file=sys.stderr,
        )
        return EXIT_MISSING_INPUT

    try:
        _header, deals = load_deals(deals_path)
        ledger_rows = load_ledger(ledger_path)
        truth_rows, mismatch_rows, counts = reconcile(
            deals,
            ledger_rows,
            price_tol_abs=args.price_tol_abs,
            price_tol_frac=args.price_tol_frac,
            lots_tol=args.lots_tol,
            time_tol_ms=args.time_tol_ms,
        )
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        written = write_reports(
            Path(args.out_dir), stamp, truth_rows, mismatch_rows, counts,
            deals_path=deals_path, ledger_path=ledger_path,
        )
    except ValueError as exc:
        print(f"reconcile: bad input: {exc}", file=sys.stderr)
        return EXIT_ARGS

    print(
        f"reconcile: {len(truth_rows)} positions "
        f"({counts['match']} match, {counts['mismatch']} mismatch, "
        f"{counts['ledger_only']} ledger_only, {counts['server_only']} "
        f"server_only [{counts['server_only_preledger']} preledger]) → "
        + ", ".join(str(p) for p in written)
    )
    return EXIT_OK


def newest_deals_export(exports_dir: Path) -> Path | None:
    candidates = sorted(exports_dir.glob("ctrader_deals_*.jsonl"))
    return candidates[-1] if candidates else None


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 — loud, never silent
        print(f"reconcile: unexpected failure: {exc}", file=sys.stderr)
        raise SystemExit(EXIT_INTERNAL)
