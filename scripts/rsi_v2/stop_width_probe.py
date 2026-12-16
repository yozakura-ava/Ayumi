#!/usr/bin/env python3
"""Stop-width probe — card 1abba3cf (BQES-SH, delegated build for Reina).

Measures the four anchor families (stageb.FAMILIES) beside an every-bar
baseline (long and short as separate cells, entry at every bar close) under
two stop rules:

  (a) the strategy's own emitted stop — sl_pips = clamp(1.5 * ATR14, 10, 30)
      pips, exactly what strategies_v2 emit;
  (b) 1 x the ATR14 the strategy itself used, UNCAPPED. AC8/AC9 note: the
    strategies do NOT carry the raw ATR14 on the signal — but the value is
    fully recoverable: MarketState.atr (forex_bot/backtest/types.py) is a
    pure property of the trailing 15-bar window, which is exactly the value
    _signal() reads as ``state.atr``.  This probe recomputes it from the
    same bars (atr14_at), never approximates.

Target = 1.5R in EVERY cell through the loop's own helpers
(stageb.apply_loop_target -> stageb.loop_target); the driver NEVER
recomputes the target itself.  Windows come from stageb.WINDOWS; IS is the
default and only permitted window — any other window is refused BEFORE any
bar is read unless --allow-burnt-oos is passed (output then labelled
"burnt").  No code path reads the holdout.

Usage:
    python3 scripts/rsi_v2/stop_width_probe.py \
        --families kz-adx --stop-rules b --timeframes M15 --window IS \
        --out data/rsi/spot-checks/stop-width-probe.json [--report report.md]
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(REPO_ROOT / "src"), str(REPO_ROOT / "src" / "forex_bot"),
           str(REPO_ROOT / "scripts"), str(Path(__file__).resolve().parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import rsi_cycle_runner_stageb as stageb  # noqa: E402
from forex_bot.factory.templates.indicators import pip_size  # noqa: E402
from tournament.harness import _simulate_trades, cost_model_for  # noqa: E402

SCHEMA = "stop-width-probe-v1"
SYMBOL = stageb.SYMBOL
WARMUP_BARS = 30  # walk_signals convention: len(window) < 30 emits nothing
MAX_BARS_HELD = 100  # _simulate_trades default; stageb.run_cell also uses it
STOP_RULE_A = "a: clamp(1.5 * ATR14, 10, 30) pips (strategy's own emitted stop)"
STOP_RULE_B = "b: 1 x ATR14, uncapped (the ATR14 the strategy itself used)"
STOP_RULES = {"a": STOP_RULE_A, "b": STOP_RULE_B}
BREAKEVEN_NOTE = ("break-even hit rate is the GEOMETRY-implied gross rate "
                  "1/(1 + tp_r); costs are not folded in")


# -- AC8 recovery: the ATR14 the strategy itself used -------------------------
def atr14_at(bars, i: int) -> float:
    """The exact ``state.atr`` the strategy saw at bar ``i``.

    Byte-equivalent to ``MarketState.atr`` (forex_bot/backtest/types.py):
    the mean of the last 14 true ranges over bars[i-14..i]; 0.0001 when the
    window has < 15 bars (walk_signals' 30-bar warm-up makes that branch
    unreachable here, kept for semantic identity only).
    """
    if i + 1 < 15:
        return 0.0001
    tr_sum = 0.0
    for k in range(i - 13, i + 1):
        if k > 0:
            tr = max(
                bars[k].high - bars[k].low,
                max(abs(bars[k].high - bars[k - 1].close),
                    abs(bars[k].low - bars[k - 1].close)),
            )
            tr_sum += tr
    return tr_sum / 14


def stop_dist_a(entry: float, atr: float, direction: int) -> float:
    """Stop rule (a) distance in PRICE units: strategies_v2._signal math,
    clamp(1.5 * ATR14 / pip, 10, 30) pips * pip."""
    pip = pip_size(SYMBOL)
    sl_pips = min(max(atr * stageb_v2_mult() / pip, 10.0), 30.0)
    return sl_pips * pip


def stageb_v2_mult() -> float:
    """sl_atr_multiplier of the strategies' V2Config (1.5)."""
    from forex_bot.factory.templates.strategies_v2 import V2Config
    return float(V2Config().sl_atr_multiplier)


def stop_dist_b(atr: float) -> float:
    """Stop rule (b) distance: 1 x the ATR14 the strategy used, UNCAPPED."""
    return atr


def rewrite_signals_stop_b(bars, signals: list) -> list:
    """Replace each signal's emitted (clamped) stop with 1 x ATR14 uncapped.

    The ATR14 is recovered per entry bar exactly as the strategy computed
    it (atr14_at); targets are NOT touched here — apply_loop_target
    re-derives them from the new stop afterwards.
    """
    out = []
    for bar_idx, _sl, _tp, direction in signals:
        entry = bars[bar_idx].close
        dist = stop_dist_b(atr14_at(bars, int(bar_idx)))
        sl = entry - dist if direction == 1 else entry + dist
        out.append((bar_idx, sl, _tp, direction))
    return out


# -- baseline signals (every bar close, long and short separate) --------------
def baseline_signals(bars, direction: int, stop_rule: str) -> list:
    """Entry at every bar close from the 30-bar warm-up, one direction.

    Stop rule (a) replicates the strategies' clamp; stop rule (b) is the
    same 1 x ATR14 uncapped rule the family cells use — ONE rule for family
    and baseline alike (card scope 3).  Targets are placeholders;
    apply_loop_target derives them from the stop.
    """
    sigs = []
    for i in range(WARMUP_BARS - 1, len(bars)):
        entry = bars[i].close
        atr = atr14_at(bars, i)
        if stop_rule == "b":
            dist = stop_dist_b(atr)
        else:
            dist = stop_dist_a(entry, atr, direction)
        sl = entry - dist if direction == 1 else entry + dist
        sigs.append((i, sl, entry, direction))
    return sigs


# -- simulator plumbing (mirrors stageb.run_cell's frame adapters) ------------
class _ILoc:
    def __init__(self, v): self.v = v

    def __getitem__(self, i): return self.v[i]


class _Col:
    def __init__(self, v):
        self.v = v
        self.iloc = _ILoc(v)

    def __getitem__(self, i): return self.v[i]

    def __len__(self): return len(self.v)


class _Frame:
    def __init__(self, cols): self.c = cols

    def __getitem__(self, k): return _Col(self.c[k])

    def __len__(self): return len(self.c["close"])


def cell_metrics(trades: list, tp_r: float, months: float) -> dict:
    """Metrics from one trade list (same conventions as stageb.run_cell).

    Called twice per cell: once GROSS (cost_model=None) and once NET (the
    loop's own cost model).  ``months`` is the span actually run.
    time-stop share counts exit_reason == 'max_hold'.
    """
    outcomes_r = [t["pnl_fraction"] / stageb.RISK_PER_TRADE for t in trades]
    wins = [r for r in outcomes_r if r > 0]
    losses = [r for r in outcomes_r if r <= 0]
    gross_profit = sum(wins)
    gross_loss = -sum(losses)
    n = len(trades)
    return {
        "n_trades": n,
        "hit_rate": (len(wins) / n) if n else None,
        "breakeven_hit_rate": 1.0 / (1.0 + tp_r),
        "expectancy_r": (statistics.mean(outcomes_r) if outcomes_r else None),
        "profit_factor": (gross_profit / gross_loss) if gross_loss > 0 else None,
        "time_stop_share": (sum(1 for t in trades if t["exit_reason"] == "max_hold") / n)
        if n else None,
        "trades_per_month": (n / months) if months > 0 else None,
    }


def run_probe_cell(bars, signals: list, timeframe: str, window: str,
                   months: float, cost_model=None) -> tuple[dict, dict]:
    """One cell: apply the loop target through stageb, simulate, measure.

    The target is 1.5R via stageb.apply_loop_target ONLY — never recomputed
    here (AC3).  rr_target passed to _simulate_trades matches stageb's
    run_cell call.

    COSTED (card 3d6ed333 scope 2 / AC7): the cell is simulated TWICE —
    once gross (cost_model=None) and once net (the loop's own cost model,
    tournament.harness.cost_model_for(SYMBOL) — exactly what stageb.run_cell
    passes).  Both are stored: expectancy_r_gross/profit_factor_gross AND
    expectancy_r/profit_factor (net).  ``months`` is the span of the bars
    actually run, so trades_per_month divides by it (scope 3 / AC4).
    """
    frame_cols = {
        "open": [b.open for b in bars], "high": [b.high for b in bars],
        "low": [b.low for b in bars], "close": [b.close for b in bars],
    }
    signals, loop_geometry = stageb.apply_loop_target({}, signals, frame_cols["close"])

    def _sim(model):
        return _simulate_trades(
            _Frame(frame_cols), signals, cost_model=model,
            risk_per_trade=stageb.RISK_PER_TRADE, rr_target=stageb.RR_FLOOR,
            max_bars_held=MAX_BARS_HELD)

    gross = cell_metrics(_sim(None), loop_geometry["tp_r"], months)
    net = cell_metrics(_sim(cost_model), loop_geometry["tp_r"], months)
    metrics = {
        "n_trades": net["n_trades"],
        "hit_rate_gross": gross["hit_rate"],
        "hit_rate": net["hit_rate"],
        "breakeven_hit_rate": gross["breakeven_hit_rate"],
        "expectancy_r_gross": gross["expectancy_r"],
        "expectancy_r": net["expectancy_r"],
        "profit_factor_gross": gross["profit_factor"],
        "profit_factor": net["profit_factor"],
        "time_stop_share": gross["time_stop_share"],
        "trades_per_month": net["trades_per_month"],
        "cost_modeled": cost_model is not None,
    }
    return metrics, {"loop_geometry": loop_geometry, "signal_count": len(signals)}


COST_MODEL_NAME = ("Liora FTMO table via "
                   "tournament.harness.cost_model_for('XAUUSD')")
COVERAGE_START_SLACK_DAYS = 60
COVERAGE_END_SLACK_DAYS = 7


def months_in(lo: str, hi: str) -> float:
    d0 = datetime.strptime(lo, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    d1 = datetime.strptime(hi, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return (d1 - d0).total_seconds() / (30.4375 * 86400.0)


def months_between(d0: datetime, d1: datetime) -> float:
    """Months covered by the bars actually run (scope 3)."""
    return (d1 - d0).total_seconds() / (30.4375 * 86400.0)


# -- window guard (AC4) --------------------------------------------------------
def guard_window(window: str, allow_burnt_oos: bool = False) -> dict:
    """Refuse any non-IS window BEFORE any bar is read (raises SystemExit).

    With --allow-burnt-oos the run proceeds and the output is labelled
    'burnt'.  No code path in this module reads the holdout by default.
    """
    if window == "IS":
        return {"burnt": False, "window": window}
    if window not in stageb.WINDOWS:
        raise SystemExit(f"unknown window '{window}' (known: {list(stageb.WINDOWS)})")
    if not allow_burnt_oos:
        raise SystemExit(
            f"window '{window}' is a burnt/holdout window and is REFUSED "
            "(only IS 2024-09-06..2026-03-31 is permitted by default; pass "
            "--allow-burnt-oos to override — the output will be labelled burnt)")
    return {"burnt": True, "window": window}


# -- full probe ----------------------------------------------------------------
def run_probe(families: list[str], stop_rules: list[str], timeframes: list[str],
              window: str, burnt: dict, cap: int | None, lo: str, hi: str,
              cost_model, allow_partial: bool = False) -> tuple[dict, str]:
    """Full probe over the requested cells.

    cost_model is REQUIRED (scope 2): a None model refuses the run BEFORE
    any bar is read — an unmodeled run must never masquerade as a result.
    cap=None means the FULL window (scope 1); a cap marks the artifact
    ``truncated: true`` and the report says so on its first line (AC5).
    """
    if cost_model is None:
        raise SystemExit(
            f"no cost model for {SYMBOL} "
            "(tournament.harness.cost_model_for returned None) — refusing an "
            "UNMODELED (gross) run: the probe must cost every cell exactly "
            "like the loop's own cells (stageb.run_cell)")
    months = months_in(lo, hi)
    wlo = datetime.strptime(lo, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    whi = datetime.strptime(hi, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    cells: dict[str, dict] = {}
    family_cells: dict[tuple, dict] = {}
    baseline_cells: dict[tuple, dict] = {}
    bar_windows: dict[str, dict] = {}
    loaded: dict[str, list] = {}

    def _loaded(tf: str):
        # Scope 1/3/4: record the run's span (first/last bar, bars used,
        # months covered) from the bars ACTUALLY run; guard coverage.
        if tf not in loaded:
            bars, _meta = stageb.load_bars(tf, lo, hi, cap)
            times = [b.time for b in bars]
            first, last = (min(times), max(times)) if times else (None, None)
            months_covered = months_between(first, last) if first else 0.0
            entry = {
                "first_bar_utc": first.isoformat() if first else None,
                "last_bar_utc": last.isoformat() if last else None,
                "bars_used": len(bars),
                "months_covered": months_covered,
                "inside_window": bool(times) and first >= wlo and last <= whi,
            }
            coverage_ok = bool(times) and (
                first <= wlo + timedelta(days=COVERAGE_START_SLACK_DAYS)
                and last >= whi - timedelta(days=COVERAGE_END_SLACK_DAYS))
            entry["coverage_ok"] = coverage_ok
            if not coverage_ok:
                msg = (
                    f"coverage guard REFUSED {tf}: bars span "
                    f"{entry['first_bar_utc']}..{entry['last_bar_utc']} which is "
                    f"outside the window {lo}..{hi} tolerance "
                    f"(start +{COVERAGE_START_SLACK_DAYS}d / end "
                    f"-{COVERAGE_END_SLACK_DAYS}d); pass --allow-partial to "
                    "override")
                if not allow_partial:
                    raise SystemExit(msg)
                entry["coverage_partial_allowed"] = True
            bar_windows[tf] = {
                **entry}
            loaded[tf] = bars
        return loaded[tf]

    for tf in timeframes:
        for rule in stop_rules:
            bars_tf = _loaded(tf)
            months_covered = bar_windows[tf]["months_covered"]
            # baseline cells first (cheap; no strategy walk)
            for direction, dname in ((1, "long"), (-1, "short")):
                key = f"baseline-{dname}|{rule}|{tf}"
                bars = bars_tf
                sigs = baseline_signals(bars, direction, rule)
                metrics, meta = run_probe_cell(
                    bars, sigs, tf, window, months_covered, cost_model)
                metrics["cell"] = key
                metrics["kind"] = f"baseline-{dname}"
                metrics["stop_rule"] = STOP_RULES[rule]
                metrics["timeframe"] = tf
                metrics["verdict"] = _verdict(meta["loop_geometry"])
                cells[key] = metrics
                baseline_cells[(rule, tf, dname)] = metrics

            for fam in families:
                key = f"{fam}|{rule}|{tf}"
                bars = bars_tf
                strategy_id = fam  # stageb convention: "<family>" = baseline cell (fam/label = proposals)
                sigs, _walk = stageb.walk_signals(strategy_id, fam, {}, bars)
                if rule == "b":
                    sigs = rewrite_signals_stop_b(bars, sigs)
                metrics, meta = run_probe_cell(
                    bars, sigs, tf, window, months_covered, cost_model)
                metrics["cell"] = key
                metrics["kind"] = "family"
                metrics["family"] = fam
                metrics["strategy_id"] = strategy_id
                metrics["stop_rule"] = STOP_RULES[rule]
                metrics["timeframe"] = tf
                metrics["verdict"] = _verdict(meta["loop_geometry"])
                cells[key] = metrics
                family_cells[(fam, rule, tf)] = metrics

    deltas = _deltas(families, stop_rules, timeframes, family_cells, baseline_cells)
    artifact = {
        "schema": SCHEMA,
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "symbol": SYMBOL,
        "window": window,
        "window_bounds": {"lo": lo, "hi": hi},
        "burnt": burnt,
        "truncated": cap is not None,
        "max_bars": cap,
        "geometry": {
            "stop_rules": {k: v for k, v in STOP_RULES.items() if k in stop_rules},
            "tp_r": stageb.RR_FLOOR,
            "floor_met": stageb.TARGET_FLOOR_ON and stageb.RR_FLOOR >= 1.5,
            "target_source": "stageb.apply_loop_target -> stageb.loop_target",
            "breakeven_note": BREAKEVEN_NOTE,
            "cost_model": COST_MODEL_NAME,
            "cost_modeled": True,
        },
        "atr_recovery_note": (
            "stop rule (b) uses ATR14 recovered per entry bar via "
            "stop_width_probe.atr14_at, byte-equivalent to MarketState.atr — "
            "the exact ATR14 the strategy itself used; strategies_v2 emit only "
            "the clamped stop but the raw value is recoverable from the bars"),
        "cells": cells,
        "bar_windows": bar_windows,
        "family_minus_baseline_deltas": deltas,
    }
    return artifact, _report_md(artifact, families, stop_rules, timeframes)


def _verdict(loop_geometry: dict) -> str:
    if loop_geometry.get("floor_met") and loop_geometry.get("tp_r", 0) >= stageb.RR_FLOOR:
        return (f"clears the 1.5R floor geometry "
                f"(tp_r={loop_geometry['tp_r']}, stop_rule={loop_geometry['stop_rule']})")
    return (f"below the 1.5R floor geometry "
            f"(tp_r={loop_geometry.get('tp_r')}, "
            f"stop_rule={loop_geometry.get('stop_rule')})")


def _pooled_baseline(baseline_cells: dict, rule: str, tf: str) -> dict:
    long_m = baseline_cells[(rule, tf, "long")]
    short_m = baseline_cells[(rule, tf, "short")]
    n = long_m["n_trades"] + short_m["n_trades"]
    if not n:
        return {"n_trades": 0, "hit_rate": None, "expectancy_r": None,
                "profit_factor": None, "trades_per_month": None}
    exp = ((long_m["expectancy_r"] or 0.0) * long_m["n_trades"]
           + (short_m["expectancy_r"] or 0.0) * short_m["n_trades"]) / n
    hit = sum((m["hit_rate"] or 0.0) * m["n_trades"] for m in (long_m, short_m)) / n
    return {"n_trades": n, "hit_rate": hit, "expectancy_r": exp,
            "profit_factor": None,  # PF does not pool additively; see cells
            "trades_per_month": long_m["trades_per_month"] + short_m["trades_per_month"]}


def _deltas(families, stop_rules, timeframes, family_cells, baseline_cells) -> dict:
    out = {}
    for tf in timeframes:
        for rule in stop_rules:
            base = _pooled_baseline(baseline_cells, rule, tf)
            for fam in families:
                fm = family_cells[(fam, rule, tf)]
                def d(field):
                    if fm[field] is None or base[field] is None:
                        return None
                    return fm[field] - base[field]
                out[f"{fam}|{rule}|{tf}"] = {
                    "family_cell": fm["cell"],
                    "baseline_pooled": {
                        "kind": "baseline-long+short pooled (n-weighted)",
                        "n_trades": base["n_trades"],
                        "hit_rate": base["hit_rate"],
                        "expectancy_r": base["expectancy_r"],
                        "trades_per_month": base["trades_per_month"]},
                    "d_n_trades": fm["n_trades"] - base["n_trades"],
                    "d_hit_rate": d("hit_rate"),
                    "d_expectancy_r": d("expectancy_r"),
                    "d_profit_factor": d("profit_factor"),
                    "d_trades_per_month": d("trades_per_month"),
                }
    return out


# -- markdown report -----------------------------------------------------------
_DELTA_COLS = [("d_hit_rate", "d hit rate"), ("d_expectancy_r", "d expectancy R"),
               ("d_profit_factor", "d PF"), ("d_trades_per_month", "d trades/mo")]


def _report_md(artifact: dict, families, stop_rules, timeframes) -> str:
    lines = []
    if artifact["truncated"]:
        lines.append(
            f"TRUNCATED RUN: every cell was capped at "
            f"{artifact['max_bars']} bars (--max-bars); the metrics below "
            f"cover the capped span only, not the full window.")
    lines += [
        f"# stop-width probe report — {artifact['symbol']} {artifact['window']}",
        "",
        f"schema `{artifact['schema']}`; target 1.5R via the loop's own "
        f"`apply_loop_target`; burnt={artifact['burnt']['burnt']}; "
        f"cost model: {artifact['geometry']['cost_model']} "
        f"(net columns are NET of costs; gross columns are before costs).",
        "",
    ]
    for tf in timeframes:
        for rule in stop_rules:
            bw = artifact["bar_windows"][tf]
            lines += [f"## {tf} — stop rule {artifact['geometry']['stop_rules'][rule]}",
                      "",
                      f"span: {bw['first_bar_utc']} .. {bw['last_bar_utc']} — "
                      f"{bw['bars_used']} bars used, "
                      f"{bw['months_covered']:.2f} months covered.",
                      ""]
            keys = [c for c in artifact["cells"] if c.endswith(f"|{rule}|{tf}")]
            lines += ["| cell | n | hit rate | BE hit rate | exp R gross | exp R net | "
                      "PF gross | PF net | time-stop | trades/mo | verdict |",
                      "|---|---|---|---|---|---|---|---|---|---|---|"]
            for k in keys:
                c = artifact["cells"][k]
                fmt = lambda v: ("—" if v is None else f"{v:.4f}")
                lines.append(
                    f"| {k} | {c['n_trades']} | {fmt(c['hit_rate'])} | "
                    f"{fmt(c['breakeven_hit_rate'])} | "
                    f"{fmt(c['expectancy_r_gross'])} | {fmt(c['expectancy_r'])} | "
                    f"{fmt(c['profit_factor_gross'])} | {fmt(c['profit_factor'])} | "
                    f"{fmt(c['time_stop_share'])} | "
                    f"{fmt(c['trades_per_month'])} | {c['verdict']} |")
            lines += ["", "Family minus pooled baseline:",
                      ""]
            dkeys = [k for k in artifact["family_minus_baseline_deltas"]
                     if k.endswith(f"|{rule}|{tf}")]
            lines += ["| family | d n | d hit rate | d expectancy R | d PF | d trades/mo |",
                      "|---|---|---|---|---|---|"]
            for k in dkeys:
                d = artifact["family_minus_baseline_deltas"][k]
                fmt = lambda v: ("—" if v is None else f"{v:+.4f}")
                lines.append(
                    f"| {k} | {d['d_n_trades']:+d} | {fmt(d['d_hit_rate'])} | "
                    f"{fmt(d['d_expectancy_r'])} | {fmt(d['d_profit_factor'])} | "
                    f"{fmt(d['d_trades_per_month'])} |")
            lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    # WINDOW GUARD (AC4): refuse any non-IS window BEFORE any bar is read.
    burnt = guard_window(args.window, allow_burnt_oos=args.allow_burnt_oos)

    # COST GUARD (scope 2): resolve the loop's own cost model FIRST; a None
    # model refuses the run before any bar is read.
    cost_model = cost_model_for(SYMBOL)
    if cost_model is None:
        raise SystemExit(
            f"no cost model for {SYMBOL} "
            "(tournament.harness.cost_model_for returned None) — refusing an "
            "UNMODELED (gross) run")

    families = [f for f in args.families.split(",") if f]
    stop_rules = [r for r in args.stop_rules.split(",") if r]
    timeframes = [t for t in args.timeframes.split(",") if t]
    unknown = [f for f in families if f not in stageb.FAMILIES]
    if unknown:
        raise SystemExit(f"unknown families: {unknown} (known: {list(stageb.FAMILIES)})")
    bad_rules = [r for r in stop_rules if r not in STOP_RULES]
    if bad_rules:
        raise SystemExit(f"unknown stop rules: {bad_rules} (known: {list(STOP_RULES)})")
    bad_tf = [t for t in timeframes if t not in ("M15", "H1")]
    if bad_tf:
        raise SystemExit(f"unsupported timeframes: {bad_tf} (M15, H1 only)")

    lo, hi = stageb.WINDOWS[args.window]
    market = stageb.MarketBars(source="csv", csv_justification=(
        "stop-width probe (cards 1abba3cf/3d6ed333): the frozen git-tracked "
        "deep CSV data/exports/market_bars_deep/ is the card-designated "
        "bar source"))
    stageb.init_market_source(market)
    artifact, report_md = run_probe(
        families=families, stop_rules=stop_rules, timeframes=timeframes,
        window=args.window, burnt=burnt, cap=args.max_bars, lo=lo, hi=hi,
        cost_model=cost_model, allow_partial=args.allow_partial)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(artifact, indent=2), encoding="utf-8")
    print(f"artifact: {out}")
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(report_md, encoding="utf-8")
        print(f"report: {args.report}")
    return 0


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--families", default=",".join(stageb.FAMILIES),
                    help="comma-separated family keys (default: all four)")
    ap.add_argument("--stop-rules", default="a,b", help="a and/or b (default: a,b)")
    ap.add_argument("--timeframes", default="M15,H1", help="M15 and/or H1")
    ap.add_argument("--window", default="IS", help="IS only unless --allow-burnt-oos")
    ap.add_argument("--allow-partial", action="store_true",
                    help="permit a cell whose bar span misses the coverage "
                         "guard (start +60d / end -7d tolerance)")
    ap.add_argument("--allow-burnt-oos", action="store_true",
                    help="permit a non-IS (burnt/holdout) window; output labelled burnt")
    ap.add_argument("--max-bars", type=int, default=None,
                    help="per-cell bar cap (default: NONE — full window; "
                         "a cap marks the run truncated)")
    ap.add_argument("--out", required=True, help="JSON artifact path")
    ap.add_argument("--report", default=None, help="markdown report path")
    return ap.parse_args(argv)


if __name__ == "__main__":
    sys.exit(main())
