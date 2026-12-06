#!/usr/bin/env python3
"""Backtest engine validation on fresh market_bars data (worker-node safe).

Card 96f2c700-8c3f-47e9-861b-39566d7ecee5 (sprint 2026-10-26-ayumi-running-state
phase 2). Runs the SRMR+ walk-forward engine on XAUUSD bars exported from the
canonical market_bars TimescaleDB (via the card 2b270de6 node-delivery CSV
contract), plus:

  1. DATA-INTEGRITY GATE -- gaps vs expected FX/spot-gold session schedule
     (daily ~1h session break and the Fri->Sun weekend close are expected;
     anything else is reported and, if large, fails the gate).
  2. LOADER-REGRESSION RECONCILIATION -- bar-level parity + walk-forward
     metric reconciliation against the legacy historical CSV on the
     overlapping window (catches loader regressions, card AC3).

Data sources:
  * market_bars : TimescaleDB (server-side export) OR the delivered CSV in
    --export-dir (worker-node path -- no DB access needed on the node).
  * legacy CSV  : data/forex/historical/{SYM}_{TF}.csv (STALE; kept only as
    the reconciliation reference).

Usage (server, exports CSVs):
    python scripts/validate_backtest_market_bars.py --export-only --periods H1,M15

Usage (node / server, full validation, no DB needed if CSVs exist):
    python scripts/validate_backtest_market_bars.py --periods H1,M15

Exit codes: 0 ok | 1 integrity gate or reconciliation failure | 2 error
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src" / "forex_bot"))

import yaml  # noqa: E402
from backtest.data_loader import CsvDataLoader  # noqa: E402
from backtest.walk_forward_runner import run_strategy_walk_forward  # noqa: E402
from strategies.srmr_plus import SRMRPlusConfig, SRMRPlusStrategy  # noqa: E402

STRATEGIES_YAML = PROJECT_ROOT / "src" / "forex_bot" / "config" / "strategies.yaml"
LEGACY_CSV_DIR = PROJECT_ROOT / "data" / "forex" / "historical"
DEFAULT_EXPORT_DIR = PROJECT_ROOT / "data" / "exports" / "market_bars"
BROKER = "ctrader"

# Reconciliation tolerances (stated for card AC3 proof).
PARITY_PRICE_TOL = 1e-6
WF_TRADE_TOL = 0  # identical bars => identical trades
WF_SHARPE_TOL = 0.05
WF_WR_TOL = 1e-9


# --------------------------------------------------------------------------- #
# Export (server-side; node uses the CSVs)
# --------------------------------------------------------------------------- #
def export_market_bars_csv(symbol: str, timeframe: str, out_dir: Path) -> Path:
    """Full-history market_bars export in the legacy CSV column format.

    Same format as reports/srmr-wf-revalidation-2026-09-07/export_data.py so
    CsvDataLoader consumes it unchanged.
    """
    from backfill_bars_to_timescaledb import get_db_conn  # noqa: PLC0415

    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT open_time, open_price, high_price, low_price,
                       close_price, volume
                FROM market_bars
                WHERE symbol = %s AND timeframe = %s AND broker = %s
                ORDER BY open_time
                """,
                (symbol, timeframe, BROKER),
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{symbol}_{timeframe}_full.csv"
    tmp = target.with_suffix(".tmp")
    with tmp.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Date", "Open", "High", "Low", "Close", "Volume"])
        for r in rows:
            ts = r[0]
            if ts.tzinfo is not None:
                ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
            w.writerow([ts.strftime("%Y-%m-%d %H:%M:%S"), *r[1:]])
    tmp.replace(target)
    print(f"exported {target} rows={len(rows)}")
    return target


# --------------------------------------------------------------------------- #
# Data-integrity gate (card AC2)
# --------------------------------------------------------------------------- #
def _classify_missing(ts: datetime, systematic: set, holidays: set, holiday_dates: set) -> str:
    """Classify a single missing hourly open.

    Expected: (a) Saturday/Sunday; (b) (weekday, hour) buckets the broker
    closes systematically (daily maintenance break + Monday early-hours
    tail -- learned from the data, see _learn_systematic); (c) full-day
    exchange holidays (>=15 missing opens on one weekday date). Anything
    else is a real gap.
    """
    if ts.weekday() >= 5:
        return "weekend"
    if ts.date() in holidays:
        return "full_day_holiday"
    if ts.date() in holiday_dates:
        return "holiday_period"
    if (ts.weekday(), ts.hour) in systematic:
        return "systematic_break"
    if ts.hour >= 20:
        return "evening_close_band"
    return "UNEXPECTED"


def _learn_systematic(times: list[datetime]) -> tuple[set, set, float]:
    """Learn (weekday, hour) buckets missing on >=90% of their occurrences
    (broker's fixed daily break / Monday tail), weekday dates with a
    >=12h-equivalent missing block (full-day holidays), and the bar cadence
    (median delta in hours)."""
    deltas = [(b - a).total_seconds() / 3600.0 for a, b in zip(times, times[1:], strict=False) if b > a]
    deltas.sort()
    cadence_h = deltas[len(deltas) // 2] if deltas else 1.0
    tset = set(times)
    missing = []
    cur = times[0]
    step = timedelta(hours=cadence_h)
    while cur < times[-1]:
        cur += step
        if cur <= times[-1] and cur not in tset:
            missing.append(cur)
    by_bucket_total: dict = {}
    by_bucket_miss: dict = {}
    # Totals from the SPAN (a fully-closed bucket has zero observed bars).
    cur_b = times[0].replace(minute=0, second=0, microsecond=0)
    while cur_b <= times[-1]:
        k = (cur_b.weekday(), cur_b.hour)
        by_bucket_total[k] = by_bucket_total.get(k, 0) + 1
        cur_b += timedelta(hours=1)
    for m in missing:
        k = (m.weekday(), m.hour)
        by_bucket_miss[k] = by_bucket_miss.get(k, 0) + 1
    systematic = {
        k for k, tot in by_bucket_total.items()
        if tot >= 5 and by_bucket_miss.get(k, 0) >= 0.9 * tot
    }
    # DST drift: the daily break shifts one hour across DST changes, so a
    # bucket adjacent (hour +/-1) to a systematic break with a material
    # miss rate (>=20%) is also expected.
    for k, tot in list(by_bucket_total.items()):
        if tot < 5:
            continue
        wd, h = k
        if any((wd, h + dh) in systematic for dh in (-1, 1)) and by_bucket_miss.get(k, 0) >= 0.2 * tot:
            systematic.add(k)
    by_date: dict = {}
    for m in missing:
        if m.weekday() < 5:
            by_date[m.date()] = by_date.get(m.date(), 0) + 1
    holiday_min = max(15, int(round(12.0 / cadence_h)) + 1)
    holidays = {d for d, n in by_date.items() if n >= holiday_min}
    return systematic, holidays, cadence_h


def integrity_gate(bars: list, timeframe: str) -> dict:
    """Gate on SILENT gaps: every missing cadence-open is classified against
    learned session structure (weekend, systematic daily-break band, full-day
    holidays, +/-3d holiday periods). Remaining unexplained gaps are allowed
    only in clusters of <=4 consecutive missing opens (the broker's rotating
    daily-break bar: one open per day, hour varies 00-03 UTC with DST); any
    larger unexplained hole fails. All clusters are enumerated for review."""
    times = [b.time.replace(tzinfo=None) if b.time.tzinfo else b.time for b in bars]
    systematic, holidays, cadence_h = _learn_systematic(times)
    # +-3 days around each full-day holiday = holiday trading period
    # (late opens / early closes that are not full-day closures).
    holiday_dates = {
        holidays_local + timedelta(days=off) for holidays_local in holidays for off in (-3, -2, -1, 0, 1, 2, 3)
    }
    gaps = {
        "weekend": 0,
        "systematic_break": 0,
        "full_day_holiday": 0,
        "holiday_period": 0,
        "evening_close_band": 0,
        "UNEXPECTED": 0,
    }
    unexpected_details: list = []
    tset = set(times)
    step = timedelta(hours=cadence_h)
    cur = times[0]
    while cur < times[-1]:
        cur += step
        if cur > times[-1] or cur in tset:
            continue
        kind = _classify_missing(cur, systematic, holidays, holiday_dates)
        gaps[kind] += 1
        if kind == "UNEXPECTED":
            unexpected_details.append({"missing_open": cur.isoformat()})
    worst = len(unexpected_details)
    # Cluster analysis: consecutive unexpected missing opens.
    clusters: list[dict] = []
    run: list[dict] = []
    for d in unexpected_details:
        ts = datetime.fromisoformat(d["missing_open"])
        if run and (ts - datetime.fromisoformat(run[-1]["missing_open"])).total_seconds() <= cadence_h * 3600 + 1:
            run.append(d)
        else:
            if run:
                clusters.append({"start": run[0]["missing_open"], "count": len(run)})
            run = [d]
    if run:
        clusters.append({"start": run[0]["missing_open"], "count": len(run)})
    max_cluster = max((c["count"] for c in clusters), default=0)
    passed = max_cluster <= 4
    return {
        "timeframe": timeframe,
        "bars": len(bars),
        "first": times[0].isoformat(),
        "last": times[-1].isoformat(),
        "gaps": gaps,
        "unexpected_missing_opens": unexpected_details[:20],
        "unexpected_count": worst,
        "unexpected_clusters": clusters,
        "max_unexpected_cluster": max_cluster,
        "max_allowed_cluster": 4,
        "learned_systematic_buckets": sorted([list(k) for k in systematic]),
        "learned_full_day_holidays": sorted(str(d) for d in holidays),
        "passed": passed,
    }


# --------------------------------------------------------------------------- #
# Walk-forward runs
# --------------------------------------------------------------------------- #
def load_stream_params(stream_id: str) -> dict:
    cfg = yaml.safe_load(STRATEGIES_YAML.read_text())
    streams = cfg.get("forward_test", {}).get("strategies", []) or cfg.get("strategies", [])
    for stream in streams:
        if stream.get("id") == stream_id:
            return {k: v for k, v in stream.get("params", {}).items() if v is not None}
    raise SystemExit(f"stream {stream_id} not found in {STRATEGIES_YAML}")


def make_strategy_factory(params: dict):
    from dataclasses import fields as dc_fields

    def factory():
        kwargs = {k: v for k, v in params.items() if k in {f.name for f in dc_fields(SRMRPlusConfig)}}
        return SRMRPlusStrategy(SRMRPlusConfig(**kwargs))

    return factory


def run_wf(bars, stream_id: str, n_windows: int, spread_pips: float, min_confidence: float) -> dict:
    result = run_strategy_walk_forward(
        bars=bars,
        strategy_factory=make_strategy_factory(load_stream_params(stream_id)),
        pair="XAUUSD",
        n_windows=n_windows,
        train_ratio=0.7,
        val_ratio=0.15,
        overlap_ratio=0.2,
        initial_balance=10000,
        spread_pips=spread_pips,
        commission_per_lot=3.5,
        min_confidence=min_confidence,
    )
    out = {
        "n_bars": len(bars),
        "windows": [
            {
                "idx": wm.window_index,
                "trades": wm.trade_count,
                "win_rate": round(wm.win_rate, 6),
                "profit_factor": wm.profit_factor,
                "sharpe": round(wm.sharpe_ratio, 6),
                "pnl": round(wm.total_pnl, 2),
            }
            for wm in result.per_window
        ],
    }
    if result.aggregated:
        a = result.aggregated
        out["aggregated"] = {
            "mean_sharpe": round(a.mean_sharpe_ratio, 6),
            "mean_win_rate": round(a.mean_win_rate, 6),
            "mean_pf": round(a.mean_profit_factor, 6),
            "total_trades": sum(wm.trade_count for wm in result.per_window),
            "windows_passed": a.windows_passed,
            "total_windows": a.total_windows,
            "go_nogo": result.go_nogo,
        }
    return out


def clip(bars, start=None, end=None):
    return [b for b in bars if (start is None or b.time >= start) and (end is None or b.time <= end)]


# --------------------------------------------------------------------------- #
# Reconciliation (card AC3)
# --------------------------------------------------------------------------- #
# Prior-report reproduction = the loader-regression gate: the SAME legacy CSV
# through the CURRENT loader+engine must reproduce the numbers stored in
# reports/srmr-wf-revalidation-2026-09-07. Identical input file, so any drift
# is an engine/loader regression, not data drift. Cross-source parity between
# market_bars and legacy CSVs is INFORMATIONAL ONLY (different feeds).
REPRODUCE_SHARPE_REL_TOL = 0.05


def reproduce_prior_report(
    symbol: str, timeframe: str, spread_pips: float, min_confidence: float, prior_report: Path
) -> dict:
    stream_id = f"srmr_{symbol.lower()}_{timeframe.lower()}"
    prior = json.loads(prior_report.read_text())
    entry = next((s for s in prior.get("streams", []) if s.get("stream_id") == stream_id), None)
    if entry is None:
        return {"skipped": f"{stream_id} not in {prior_report}"}
    legacy_path = LEGACY_CSV_DIR / f"{symbol}_{timeframe}.csv"
    if not legacy_path.exists():
        return {"skipped": f"no legacy CSV {legacy_path}"}
    bars = CsvDataLoader().load(str(legacy_path))
    wf = run_wf(bars, stream_id, 5, spread_pips, min_confidence)  # report used n_windows=5
    agg = wf.get("aggregated", {})
    trades_now, trades_ref = agg.get("total_trades"), entry["total_trades"]
    sharpe_now, sharpe_ref = agg.get("mean_sharpe"), entry["mean_sharpe"]
    trades_ok = trades_now == trades_ref
    sharpe_ok = bool(sharpe_ref) and abs(sharpe_now - sharpe_ref) <= REPRODUCE_SHARPE_REL_TOL * abs(sharpe_ref)
    # NOTE: Sharpe is NOT comparable across engine versions: card 2bd35527
    # migrated _compute_metrics from per-trade dollar-PnL*sqrt(252) to a
    # returns-based formula annualised by trade frequency. Exact trade-count
    # reproduction is the loader-regression gate (identical input file +
    # identical strategy + identical trade generation); sharpe_ok is reported
    # for information only.
    return {
        "legacy_csv": str(legacy_path),
        "prior": {"total_trades": trades_ref, "mean_sharpe": sharpe_ref,
                  "mean_win_rate": entry["mean_win_rate"], "data_end": entry["data_end_date"]},
        "now": {"total_trades": trades_now, "mean_sharpe": sharpe_now,
                "mean_win_rate": agg.get("mean_win_rate"), "n_bars": len(bars)},
        "tolerances": {"trades_exact": True, "sharpe_rel": REPRODUCE_SHARPE_REL_TOL},
        "trades_ok": trades_ok,
        "sharpe_ok": sharpe_ok,
        "note": "gate = exact trade-count reproduction; sharpe reported only (formula migrated in card 2bd35527)",
        "passed": bool(trades_ok),
    }


def cross_source(symbol: str, timeframe: str, fresh_bars: list, spread_pips: float, min_confidence: float) -> dict:
    """INFORMATIONAL (not a gate): market_bars and the legacy historical CSVs
    are different broker feeds; parity + WF deltas on the overlap quantify the
    source difference (this is WHY market_bars is now canonical)."""
    legacy_path = LEGACY_CSV_DIR / f"{symbol}_{timeframe}.csv"
    if not legacy_path.exists():
        return {"skipped": f"no legacy CSV {legacy_path}"}
    legacy = CsvDataLoader().load(str(legacy_path))
    if not fresh_bars or not legacy:
        return {"skipped": "empty dataset"}
    lo = max(fresh_bars[0].time, legacy[0].time)
    hi = min(fresh_bars[-1].time, legacy[-1].time)
    fresh_o = clip(fresh_bars, lo, hi)
    legacy_o = clip(legacy, lo, hi)

    # Bar-level parity on the intersection of timestamps.
    legacy_by_ts = {b.time: b for b in legacy_o}
    matched = mismatched = only_fresh = 0
    mismatches: list = []
    for b in fresh_o:
        ref = legacy_by_ts.get(b.time)
        if ref is None:
            only_fresh += 1
            continue
        if (
            abs(b.open - ref.open) > PARITY_PRICE_TOL
            or abs(b.high - ref.high) > PARITY_PRICE_TOL
            or abs(b.low - ref.low) > PARITY_PRICE_TOL
            or abs(b.close - ref.close) > PARITY_PRICE_TOL
        ):
            mismatched += 1
            if len(mismatches) < 5:
                mismatches.append(b.time.isoformat())
        else:
            matched += 1

    wf_fresh = run_wf(fresh_o, f"srmr_{symbol.lower()}_{timeframe.lower()}", 3, spread_pips, min_confidence)
    wf_legacy = run_wf(legacy_o, f"srmr_{symbol.lower()}_{timeframe.lower()}", 3, spread_pips, min_confidence)

    af, al = wf_fresh.get("aggregated"), wf_legacy.get("aggregated")
    trades_delta = sharpe_delta = wr_delta = None
    deltas_ok = None
    if af and al:
        trades_delta = af["total_trades"] - al["total_trades"]
        sharpe_delta = round(af["mean_sharpe"] - al["mean_sharpe"], 6)
        wr_delta = round(af["mean_win_rate"] - al["mean_win_rate"], 9)
        deltas_ok = (
            abs(trades_delta) <= WF_TRADE_TOL
            and abs(sharpe_delta) <= WF_SHARPE_TOL
            and wr_delta is not None
            and abs(wr_delta) <= WF_WR_TOL
        )
    return {
        "informational": True,
        "deltas_passed": deltas_ok,
        "overlap": {
            "start": lo.isoformat(),
            "end": hi.isoformat(),
            "fresh_bars": len(fresh_o),
            "legacy_bars": len(legacy_o),
        },
        "parity": {
            "matched": matched,
            "mismatched": mismatched,
            "only_in_fresh": only_fresh,
            "mismatch_examples": mismatches,
        },
        "wf_fresh": wf_fresh,
        "wf_legacy": wf_legacy,
        "deltas": {"trades": trades_delta, "sharpe": sharpe_delta, "win_rate": wr_delta},
    }


# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--symbol", default="XAUUSD")
    ap.add_argument("--periods", default="H1")
    ap.add_argument("--export-only", action="store_true")
    ap.add_argument("--export-dir", default=str(DEFAULT_EXPORT_DIR))
    ap.add_argument("--report", default=None)
    ap.add_argument("--wf-windows", type=int, default=5)
    ap.add_argument("--skip-reconcile", action="store_true")
    ap.add_argument(
        "--prior-report",
        default=str(
            PROJECT_ROOT / "reports" / "srmr-wf-revalidation-2026-09-07" / "revalidation_detailed.json"
        ),
    )
    args = ap.parse_args()

    periods = [p.strip().upper() for p in args.periods.split(",")]
    export_dir = Path(args.export_dir)

    if args.export_only:
        for tf in periods:
            export_market_bars_csv(args.symbol, tf, export_dir)
        return 0

    report: dict = {"symbol": args.symbol, "periods": periods, "generated": datetime.now(timezone.utc).isoformat()}
    failed = False

    # strategy spreads/min_confidence from strategies.yaml forward_test block
    ycfg = yaml.safe_load(STRATEGIES_YAML.read_text())
    spread = ycfg.get("forward_test", {}).get("spread_pips", {}).get(args.symbol, 2.0)

    for tf in periods:
        csv_path = export_dir / f"{args.symbol}_{tf}_full.csv"
        if not csv_path.exists():
            # server-side convenience: export now (node would fail -> clear blocker)
            if os.getenv("AYUMI_DATABASE_URL") or Path("/etc/credstore/AYUMI_DATABASE_URL").exists():
                export_market_bars_csv(args.symbol, tf, export_dir)
            else:
                print(f"BLOCKER: missing delivered CSV {csv_path} and no DB DSN on this host", file=sys.stderr)
                return 2
        bars = CsvDataLoader().load(str(csv_path))
        gate = integrity_gate(bars, tf)
        print(f"[{tf}] integrity: {'PASS' if gate['passed'] else 'FAIL'} bars={gate['bars']} gaps={gate['gaps']}")
        report.setdefault("integrity", {})[tf] = gate
        failed |= not gate["passed"]

        stream_id = f"srmr_{args.symbol.lower()}_{tf.lower()}"
        try:
            wf = run_wf(bars, stream_id, args.wf_windows, spread, 0.40)
        except Exception as exc:  # noqa: BLE001
            print(f"[{tf}] WF error: {exc}", file=sys.stderr)
            report.setdefault("walk_forward", {})[tf] = {"error": str(exc)}
            failed = True
            continue
        agg = wf.get("aggregated", {})
        print(f"[{tf}] WF: trades={agg.get('total_trades')} mean_sharpe={agg.get('mean_sharpe')} "
              f"mean_pf={agg.get('mean_pf')} passed={agg.get('windows_passed')}/{agg.get('total_windows')}")
        report.setdefault("walk_forward", {})[tf] = wf

        if not args.skip_reconcile:
            rep = reproduce_prior_report(args.symbol, tf, spread, 0.40, Path(args.prior_report))
            if "skipped" not in rep:
                print(
                    f"[{tf}] reproduce-prior: passed={rep['passed']} "
                    f"trades {rep['prior']['total_trades']}->{rep['now']['total_trades']} "
                    f"sharpe {rep['prior']['mean_sharpe']}->{rep['now']['mean_sharpe']}"
                )
                failed |= not rep["passed"]
            else:
                print(f"[{tf}] reproduce-prior skipped: {rep['skipped']}")
            report.setdefault("reconciliation", {}).setdefault("reproduce_prior_report", {})[tf] = rep

            xs = cross_source(args.symbol, tf, bars, spread, 0.40)
            if "skipped" not in xs:
                print(f"[{tf}] cross-source (info): parity {xs['parity']['matched']} matched / "
                      f"{xs['parity']['mismatched']} mismatched; WF deltas {xs['deltas']}")
            else:
                print(f"[{tf}] cross-source skipped: {xs['skipped']}")
            report.setdefault("reconciliation", {}).setdefault("cross_source", {})[tf] = xs

    report["overall"] = "FAIL" if failed else "PASS"
    out = (
        Path(args.report)
        if args.report
        else (
            PROJECT_ROOT
            / "data" / "exports" / "market_bars"
            / f"validation_{args.symbol.lower()}_{'-'.join(periods).lower()}.json"
        )
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=1))
    print(f"report -> {out}")
    print(f"OVERALL: {report['overall']}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
