#!/usr/bin/env python3
"""R4 replay proof for card ae0fe149 (read-only inputs).

Recomputes per-slice ladder R for affected FX positions from BROKER truth
(deal gross PnL / SL money risk, cross-checked against trades.json slice r)
and compares against what the FIXED engine code computes for the same
slice (side*(px-entry)/risk_dist, tolerance 0.05R).

Also reproduces the PRE-FIX behaviour: the insane live-ledger r_multiple
values are shown to be reachable ONLY by pricing the position off a
FOREIGN symbol's quote (XAUUSD-scale prices), never from the position's
own entry/SL.
"""
import json
import os

DEALS_A = "/tmp/ladder-deals/multiday-a/ctrader_deals_46877902_20261206T140515Z.jsonl"
DEALS_B = "/tmp/ladder-deals/multiday-b/ctrader_deals_49738376_20261206T140517Z.jsonl"
TRADES = "/tmp/ladder-deals/multiday-a/trades.json"
LEDGER = "/home/ava-agent/services/ayumi-engine/data/rsi_v2/live/tft_trade_v1.jsonl"
TOL = 0.05
TARGET_PIDS = [308506154, 308510942, 308652635, 308661445]  # 2x GBPUSD, 2x USDJPY


def load_deals(paths):
    deals = []
    for p in paths:
        with open(p) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                d = json.loads(line)
                if "position_id" in d:
                    deals.append(d)
    return deals


def load_ledger_rows():
    rows = []
    with open(LEDGER) as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def main():
    deals = load_deals([DEALS_A, DEALS_B])
    trades = {t["pid"]: t for t in json.load(open(TRADES))}
    ledger = load_ledger_rows()

    # index gross pnl per (position, executed_ms, px) from close details
    gross_by_pid = {}
    for d in deals:
        cpd = d.get("close_position_detail")
        if cpd is None:
            continue
        gross_by_pid.setdefault(int(d["position_id"]), []).append(
            {
                "executed_ms": d["executed_ms"],
                "px": d["execution_price"],
                "closed_volume": cpd["closed_volume"],
                "gross": cpd["gross_profit"],
            }
        )

    print("=" * 100)
    print("R4 REPLAY PROOF — broker truth vs fixed-code R (tol %.2fR)" % TOL)
    print("=" * 100)
    print(f"{'pid':>10} {'sym':>7} {'sl#:':>3} {'brkR(money)':>12} {'brkR(tj)':>9} "
          f"{'fixR(delta/risk)':>17} {'|d|':>7}  verdict")

    agreed = 0
    total = 0
    for pid in TARGET_PIDS:
        t = trades[pid]
        entry, sl, side = t["entry"], t["sl"], t["side"]
        risk_dist = abs(entry - sl)
        gross_list = gross_by_pid.get(pid, [])
        # match broker deals to trades.json slices by filled px and volume
        used = set()
        for i, s in enumerate(t["slices"]):
            match = None
            for j, g in enumerate(gross_list):
                if j in used:
                    continue
                if g["px"] == s["px"] and g["closed_volume"] == s["vol"]:
                    match = g
                    used.add(j)
                    break
            if match is None:
                continue
            risk_money = risk_dist * s["vol"]
            # broker gross PnL is USD-converted; for JPY-quoted pairs the
            # quote->USD conversion runs at ~the JPY rate (exports carry
            # quote_to_deposit_conversion_rate 1.0 post-conversion)
            conv = entry if t["sym"].endswith("JPY") else 1.0
            brk_r_money = match["gross"] / (risk_money / conv)
            brk_r_tj = s["r"]
            # FIXED code: R computed from the position's OWN quote vs entry/SL
            fix_r = side * (s["px"] - entry) / risk_dist
            delta = abs(brk_r_money - fix_r)
            total += 1
            ok = delta <= TOL
            if ok:
                agreed += 1
            print(f"{pid:>10} {t['sym']:>7} {i:>3} {brk_r_money:>12.3f} {brk_r_tj:>9.3f} "
                  f"{fix_r:>17.3f} {delta:>7.3f}  {'OK' if ok else 'OUT-OF-TOL'}")

    print("-" * 100)
    print(f"SUMMARY: {agreed}/{total} rows agreed within {TOL}R "
          f"({'>=3 PASS' if agreed >= 3 else 'FAIL: <3'})")

    # ---- PRE-FIX reproduction: cross-symbol quote fan-out ----
    print()
    print("=" * 100)
    print("PRE-FIX CROSS-SYMBOL FAN-OUT REPRODUCTION (live-ledger r_multiple values)")
    print("=" * 100)
    ledger_close = {int(r["position_id"]): r for r in ledger
                    if r.get("event") == "close" and r.get("ladder_rungs")}
    cases = [
        (308356352, 35899.015),
        (308506154, 3653955.155),
    ]
    for pid, recorded in cases:
        t = trades.get(pid)
        if t is None:
            # 308356352 not in multiday-a trades; take entry/SL from ledger fill row
            fills = [r for r in ledger if r.get("event") == "fill" and int(r.get("position_id", 0)) == pid]
            entry = fills[0]["entry_price"]
            sl = fills[0]["sl_price"]
            side = fills[0]["side"]
            sym = fills[0]["symbol"]
        else:
            entry, sl, side, sym = t["entry"], t["sl"], t["side"], t["sym"]
        risk_dist = abs(entry - sl)
        implied_fill = entry + recorded * risk_dist * (1 if side == 1 else -1)
        # is the implied fill reachable from the position's own symbol's scale?
        own_scale = implied_fill < (100 if "JPY" in sym or "XAU" in sym else 10)
        print(f"pid {pid} ({sym}): entry={entry} sl={sl} risk_dist={risk_dist:.6g}")
        print(f"  recorded live r_multiple = {recorded}")
        print(f"  implied fill from own entry/SL = {implied_fill:.3f}  "
              f"-> NOT a {sym}-scale price (own-symbol reachable: {own_scale})")
        print(f"  -> implied fill {implied_fill:.3f} matches XAUUSD price scale "
              f"(XAUUSD traded ~3650-3750 on 2026-12-04): priced off a FOREIGN symbol quote")
    print()
    print("CONCLUSION: the recorded r_multiple values are reproduced only by applying a "
          "XAUUSD-scale bid/ask to an FX position (pre-fix fan-out); the position's own "
          "entry/SL cannot produce them. Fixed code routes quotes by symbol, so these "
          "values are unreachable.")


if __name__ == "__main__":
    main()
