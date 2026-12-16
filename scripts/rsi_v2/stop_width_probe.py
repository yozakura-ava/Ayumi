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
import math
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
#: two-sided 95% normal quantile (Wilson score interval)
WILSON_Z = 1.959963984540054
#: a cell with fewer trades than this is marked "too thin to read"
THIN_TRADES_THRESHOLD = 100
DIRECTION_MATCHED_NOTE = (
    "every family cell is split into a long half and a short half and is "
    "compared with the population cell of the SAME side (baseline-long / "
    "baseline-short); the POOLED baseline delta is kept alongside it so the "
    "previous comparison is not lost")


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
        "n_wins": len(wins),
        "hit_rate": (len(wins) / n) if n else None,
        "breakeven_hit_rate": 1.0 / (1.0 + tp_r),
        "expectancy_r": (statistics.mean(outcomes_r) if outcomes_r else None),
        "profit_factor": (gross_profit / gross_loss) if gross_loss > 0 else None,
        "time_stop_share": (sum(1 for t in trades if t["exit_reason"] == "max_hold") / n)
        if n else None,
        "trades_per_month": (n / months) if months > 0 else None,
    }


def wilson_ci(k: int, n: int, z: float = WILSON_Z) -> dict | None:
    """Wilson score interval for a binomial proportion (95% by default).

    Returns None when there are no trades (no interval is defined).  The
    interval is on the NET hit rate unless the caller says otherwise.
    """
    if n is None or n <= 0:
        return None
    p = k / n
    denom = 1.0 + z * z / n
    center = (p + z * z / (2.0 * n)) / denom
    half = z * math.sqrt(p * (1.0 - p) / n + z * z / (4.0 * n * n)) / denom
    return {"k": int(k), "n": int(n), "p": p,
            "lo": max(0.0, center - half), "hi": min(1.0, center + half),
            "z": z, "level": 0.95}


def breakeven_hit_rate_net(expectancy_r_gross, expectancy_r,
                           target_r: float | None = None) -> float | None:
    """Cost-inclusive break-even hit rate for one cell.

    With a 1.5R target the gross expectancy of a cell is exactly
    (1 + tp_r) * hit_rate - 1, so the NET expectancy is
    (1 + tp_r) * hit_rate - 1 - drag with drag = expectancy_r_gross -
    expectancy_r.  Setting the net expectancy to zero gives the hit rate the
    cell must reach to break even once costs are paid:

        breakeven_hit_rate_net = (1 + drag) / (1 + tp_r)

    The GEOMETRY-implied gross break-even (1/(1 + tp_r)) is kept as
    ``breakeven_hit_rate`` on every cell — both are published.
    """
    if expectancy_r_gross is None or expectancy_r is None:
        return None
    denom = (1.0 + target_r) if target_r is not None else (1.0 + stageb.RR_FLOOR)
    drag = expectancy_r_gross - expectancy_r
    return (1.0 + drag) / denom


def split_signals_by_side(signals: list) -> dict:
    """Split one family's emitted signals into long / short halves.

    Any signal whose direction is neither +1 nor -1 is reported under
    ``unknown`` — the probe refuses to publish a direction-matched delta for
    a cell it cannot split (no silent pooled fallback).
    """
    out: dict[str, list] = {"long": [], "short": [], "unknown": []}
    for s in signals:
        d = int(s[3])
        if d == 1:
            out["long"].append(s)
        elif d == -1:
            out["short"].append(s)
        else:
            out["unknown"].append(s)
    return out


def require_direction_split(fam: str, rule: str, tf: str, sides: dict,
                             pooled_n: int, split: dict | None = None) -> None:
    """AC4: fail LOUD when a family cell has no usable per-side split.

    A pooled comparison of a one-sided family misreads the result, so the
    probe refuses to run (non-zero exit, clear message) instead of silently
    falling back to the pooled baseline.  A side with ZERO trades is not a
    failure — that is a genuine one-sided family; what fails is a side whose
    metrics are missing/undefined while it has trades, a side cell that was
    never produced, a signal with an unknown direction, or a split whose
    trade counts do not sum to the family cell's own count.
    """
    problems = []
    if split and split.get("unknown"):
        problems.append(
            f"{len(split.get('unknown', []))} signal(s) carry a direction that is "
            "neither long (+1) nor short (-1)")
    total = 0
    for side in ("long", "short"):
        m = sides.get(side)
        if m is None:
            problems.append(f"the {side} side cell was not produced")
            continue
        if "n_trades" not in m or "hit_rate" not in m:
            problems.append(f"the {side} side cell lacks per-side metrics")
            continue
        n = m["n_trades"]
        total += n
        if n and m["hit_rate"] is None:
            problems.append(f"the {side} side hit rate is unavailable")
        if n and m.get("hit_rate_gross") is None:
            problems.append(f"the {side} side gross hit rate is unavailable")
    if pooled_n is not None and total != pooled_n:
        problems.append(
            f"the side trade counts ({total}) do not sum to the family cell's "
            f"own count ({pooled_n})")
    if problems:
        raise SystemExit(
            f"direction split UNAVAILABLE for family cell {fam}|{rule}|{tf}: "
            + "; ".join(problems)
            + " — refusing to fall back to the POOLED baseline (a pooled "
              "comparison misreads a one-sided family; no silent fallback)")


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
        "n_wins": net["n_wins"],
        "breakeven_hit_rate_net": breakeven_hit_rate_net(
            gross["expectancy_r"], net["expectancy_r"]),
        "wilson_ci_95": wilson_ci(net["n_wins"], net["n_trades"]),
        "too_thin": net["n_trades"] < THIN_TRADES_THRESHOLD,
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
    family_side_cells: dict[tuple, dict] = {}
    baseline_cells: dict[tuple, dict] = {}
    bar_windows: dict[str, dict] = {}
    loaded: dict[str, list] = {}
    named_gaps: list[dict] = []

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
                if metrics["n_trades"] == 0:
                    # Named gap (card scope 3 / Rin rework finding 1): a
                    # family cell that emitted NO trades over the window has
                    # no hit rate to read — it is recorded here explicitly
                    # (artifact + report), never as a silent empty row.
                    named_gaps.append({
                        "kind": "zero_trade_family_cell",
                        "family": fam,
                        "stop_rule": rule,
                        "timeframe": tf,
                        "cell": key,
                        "n_trades": 0,
                        "reason": (
                            f"family {fam} emitted no trades on {tf} with "
                            f"stop rule {rule} over the window — there is no "
                            "hit rate to read; recorded as a named gap, not "
                            "silently dropped"),
                    })

                # -- per-side (direction-matched) halves of the same cell --
                # Each half is simulated on its OWN so the family side can be
                # compared with the population cell of the SAME side
                # (baseline-long / baseline-short).  AC4: if the split cannot
                # be computed the run REFUSES (no silent pooled fallback).
                split = split_signals_by_side(sigs)
                side_metrics = {}
                for side in ("long", "short"):
                    skey = f"{fam}|{side}|{rule}|{tf}"
                    s_metrics, s_meta = run_probe_cell(
                        bars, split[side], tf, window, months_covered, cost_model)
                    s_metrics["cell"] = skey
                    s_metrics["kind"] = "family-side"
                    s_metrics["family"] = fam
                    s_metrics["side"] = side
                    s_metrics["strategy_id"] = strategy_id
                    s_metrics["stop_rule"] = STOP_RULES[rule]
                    s_metrics["timeframe"] = tf
                    s_metrics["verdict"] = _verdict(s_meta["loop_geometry"])
                    # A side with NO trades is not published as a cell: a cell
                    # with no trades has no hit rate to read (and no
                    # expectancy).  It is still recorded in the delta table
                    # (n_trades = 0, reason) so the split stays auditable.
                    if s_metrics["n_trades"] > 0:
                        cells[skey] = s_metrics
                    side_metrics[side] = s_metrics
                require_direction_split(fam, rule, tf, side_metrics,
                                        metrics["n_trades"], split=split)
                family_side_cells[(fam, rule, tf)] = side_metrics

    deltas = _deltas(families, stop_rules, timeframes, family_cells,
                     baseline_cells, family_side_cells)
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
            "breakeven_net_note": (
                "breakeven_hit_rate_net = (1 + drag) / (1 + tp_r) with drag = "
                "expectancy_r_gross - expectancy_r: the hit rate the cell must "
                "reach to break even once costs are paid; the gross geometry "
                "rate breakeven_hit_rate = 1/(1 + tp_r) is kept beside it"),
            "thin_trades_threshold": THIN_TRADES_THRESHOLD,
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
        "direction_matched_note": DIRECTION_MATCHED_NOTE,
        "named_gaps": named_gaps,
        "named_gaps_note": (
            "explicit named gaps for family cells the probe cannot evaluate "
            "(e.g. a wave-6 family that emitted zero trades over the window); "
            "a gap is recorded here and in the report, never a silent empty "
            "row"),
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


def _deltas(families, stop_rules, timeframes, family_cells, baseline_cells,
            family_side_cells=None) -> dict:
    """Delta table.

    Every family cell publishes BOTH comparisons:
      * the POOLED baseline delta (kept from the previous card — nothing is
        lost), and
      * the DIRECTION-MATCHED delta: each side of the family against the
        population cell of the SAME side (baseline-long / baseline-short),
        with the long/short trade split, each side's hit rate and a Wilson
        95% CI.
    """
    family_side_cells = family_side_cells or {}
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
                sides = family_side_cells.get((fam, rule, tf), {})
                matched = {}
                for side in ("long", "short"):
                    sm = sides.get(side)
                    bm = baseline_cells[(rule, tf, side)]
                    if sm is None:
                        matched[side] = {
                            "available": False,
                            "reason": "no per-side cell was produced for this side",
                            "baseline_cell": bm["cell"]}
                        continue

                    def _d(a, b):
                        if a is None or b is None:
                            return None
                        return a - b

                    matched[side] = {
                        "available": True,
                        "cell": sm["cell"],
                        "published_as_cell": sm["n_trades"] > 0,
                        "baseline_cell": bm["cell"],
                        "n_trades": sm["n_trades"],
                        "n_wins": sm.get("n_wins"),
                        "hit_rate": sm["hit_rate"],
                        "hit_rate_gross": sm.get("hit_rate_gross"),
                        "wilson_ci_95": sm.get("wilson_ci_95"),
                        "breakeven_hit_rate_net": sm.get("breakeven_hit_rate_net"),
                        "too_thin": sm.get("too_thin"),
                        "baseline_n_trades": bm["n_trades"],
                        "baseline_hit_rate": bm["hit_rate"],
                        "baseline_hit_rate_gross": bm.get("hit_rate_gross"),
                        "d_hit_rate": _d(sm["hit_rate"], bm["hit_rate"]),
                        "d_expectancy_r": _d(sm["expectancy_r"], bm["expectancy_r"]),
                        "d_profit_factor": _d(sm["profit_factor"], bm["profit_factor"]),
                        "d_trades_per_month": _d(sm["trades_per_month"],
                                                bm["trades_per_month"]),
                    }
                    if sm["n_trades"] == 0:
                        # a genuine one-sided family: the side has no trades,
                        # so it has no hit rate to compare.  Recorded (not
                        # hidden), and the run already refused if the split
                        # itself was unavailable.
                        matched[side]["available"] = False
                        matched[side]["reason"] = (
                            "the family emitted no trades on this side "
                            "(one-sided or empty family) — there is no hit "
                            "rate to compare with the same-side baseline cell")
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
                    # -- direction-matched block (AC1) --
                    "direction_matched": matched,
                    "long_short_split": {
                        "long": sides.get("long", {}).get("n_trades", 0),
                        "short": sides.get("short", {}).get("n_trades", 0),
                    },
                    "hit_rate_gross": fm.get("hit_rate_gross"),
                    "wilson_ci_95": fm.get("wilson_ci_95"),
                    "breakeven_hit_rate_net": fm.get("breakeven_hit_rate_net"),
                    "too_thin": fm.get("too_thin"),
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
            lines += ["| cell | n | hit rate net | hit rate gross | BE hit rate gross | "
                      "BE hit rate net | exp R gross | exp R net | "
                      "PF gross | PF net | Wilson 95% CI (hit rate net) | "
                      "time-stop share gross | trades/mo net | verdict | readability |",
                      "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
            for k in keys:
                c = artifact["cells"][k]
                fmt = lambda v: ("—" if v is None else f"{v:.4f}")
                ci = c.get("wilson_ci_95")
                ci_txt = ("—" if not ci else
                          f"[{ci['lo']:.4f}, {ci['hi']:.4f}]")
                thin = ("too thin to read (n < "
                        f"{artifact.get('thin_trades_threshold', THIN_TRADES_THRESHOLD)})"
                        if c.get("too_thin") else "ok")
                lines.append(
                    f"| {k} | {c['n_trades']} | {fmt(c['hit_rate'])} | "
                    f"{fmt(c.get('hit_rate_gross'))} | "
                    f"{fmt(c['breakeven_hit_rate'])} | "
                    f"{fmt(c.get('breakeven_hit_rate_net'))} | "
                    f"{fmt(c['expectancy_r_gross'])} | {fmt(c['expectancy_r'])} | "
                    f"{fmt(c['profit_factor_gross'])} | {fmt(c['profit_factor'])} | "
                    f"{ci_txt} | "
                    f"{fmt(c['time_stop_share'])} | "
                    f"{fmt(c['trades_per_month'])} | {c['verdict']} | {thin} |")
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
            lines += ["",
                      "Family minus DIRECTION-MATCHED (same-side) baseline:",
                      "",
                      "Each family side is compared with the population cell of "
                      "the SAME side (baseline-long / baseline-short); the "
                      "pooled delta above is kept for continuity.",
                      ""]
            lines += ["| family | side | n | hit rate net | hit rate gross | "
                      "Wilson 95% CI (hit rate net) | BE hit rate net | "
                      "d hit rate net (same-side) | d expectancy R net (same-side) | "
                      "baseline cell | readability |",
                      "|---|---|---|---|---|---|---|---|---|---|---|"]
            for k in dkeys:
                d = artifact["family_minus_baseline_deltas"][k]
                for side in ("long", "short"):
                    m = d.get("direction_matched", {}).get(side, {})
                    if not m.get("available"):
                        lines.append(
                            f"| {k} | {side} | — | — | — | — | — | — | — | "
                            f"{m.get('baseline_cell', '—')} | "
                            f"no per-side split ({m.get('reason', 'unavailable')}) |")
                        continue
                    fmt = lambda v: ("—" if v is None else f"{v:.4f}")
                    sfmt = lambda v: ("—" if v is None else f"{v:+.4f}")
                    ci = m.get("wilson_ci_95")
                    ci_txt = ("—" if not ci else
                              f"[{ci['lo']:.4f}, {ci['hi']:.4f}]")
                    thin = ("too thin to read (n < "
                            f"{artifact.get('thin_trades_threshold', THIN_TRADES_THRESHOLD)})"
                            if m.get("too_thin") else "ok")
                    lines.append(
                        f"| {k} | {side} | {m['n_trades']} | {fmt(m['hit_rate'])} | "
                        f"{fmt(m.get('hit_rate_gross'))} | {ci_txt} | "
                        f"{fmt(m.get('breakeven_hit_rate_net'))} | "
                        f"{sfmt(m.get('d_hit_rate'))} | "
                        f"{sfmt(m.get('d_expectancy_r'))} | "
                        f"{m.get('baseline_cell', '—')} | {thin} |")
            lines.append("")
    lines += ["## Named gaps", ""]
    if artifact.get("named_gaps"):
        for g in artifact["named_gaps"]:
            lines.append(f"- {g['cell']}: ZERO-TRADE family cell — {g['reason']}")
    else:
        lines.append("- None.")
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
