#!/usr/bin/env python3
"""Cycle 005 Stage B (card 0e9463ca): baseline regression guard + fresh-holdout A1 regime-gate proposals.

Modes (exactly one required):
- regression        Re-run the recorded cycle-003/004 BASELINE cells (4 families,
                    default geometry, diff={}) on the windows recorded in
                    data/rsi/cycle-003-review.json -- RSI_* envs are pinned from
                    that JSON's per-cell anchors, then 0-tolerance trade-count,
                    expectancy_r and bar-count match is enforced per cell
                    (regression guard; audit debt 3, half 1).  No dates are
                    hardcoded: anchors come from the recorded review JSON.
- baselines         Env-driven baseline re-run (RSI_* envs; spec defaults point
                    at the fresh holdout) writing the cycle-005 baseline cells
                    used for old-vs-new window deltas and proposal comparisons.
- proposals         A1 regime-gate overlay proposal cells on the env-driven
                    windows (fresh holdout per spec rev 3 section 10.1).  Refuses
                    to run unless the bar CSV covers the OOS start (data for
                    2026-10-28+ is delivered externally to card 0e9463ca).
                    PROPOSALS-ONLY (autonomy level a): nothing here applies to
                    live config, runs no tournaments, flips no config.

A1 (tj-stocks-hypothesis-fold-2026-11-11, next-cycle priority 1): trade
breakout entries only when the instrument is above its 200-period MA
(longs) / below it (shorts) and an ATR-expansion regime is active
(ATR above its own 20-period SMA).  Implemented as a post-signal filter
over the EXISTING family baselines (overlay; cheapest test per spec).
Two cells per family: regimeA1 (MA+ATR) and regimeA1-ma (MA only, ablation).

Windows stay env-parameterized exactly like the stageb runner
(RSI_IS_START/RSI_IS_END/RSI_OOS_START/RSI_OOS_END).  floor_version_hash is
UNCHANGED; the RR floor anchor is re-read from the governing spec via the
stageb runner (never rotated here).
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
CARD_ID = "0e9463ca-79c4-49d4-b4f4-aa7503791b65"
TIMEFRAME = "M15"  # matches cycle-003/004 convention
BASELINE_REVIEW = REPO_ROOT / "data" / "rsi" / "cycle-003-review.json"


def _load_json(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


# --------------------------------------------------------------------------
# regression mode
# --------------------------------------------------------------------------
def _recorded_anchors(cells: dict[str, Any]) -> dict[str, tuple[str, str, int]]:
    """Extract per-window anchors recorded in the baseline review cells."""
    anchors: dict[str, tuple[str, str, int]] = {}
    for key, cell in cells.items():
        if "@" not in key or key.count("@") != 1:
            continue
        window = key.rsplit("@", 1)[1]
        bars = cell.get("bars", {})
        start, end = bars.get("window_start"), bars.get("window_end")
        if start and end and window not in anchors:
            anchors[window] = (start, end, int(bars.get("bar_cap", 0) or 0))
    return anchors


def _pin_env_from_anchors(anchors: dict[str, tuple[str, str, int]]) -> None:
    mapping = {"IS": ("RSI_IS_START", "RSI_IS_END"), "OOS": ("RSI_OOS_START", "RSI_OOS_END")}
    for window, (env_start, env_end) in mapping.items():
        if window not in anchors:
            raise SystemExit(f"regression: recorded JSON has no {window} anchor")
        start, end, _cap = anchors[window]
        for env, val in ((env_start, start), (env_end, end)):
            cur = os.environ.get(env, "").strip()
            if cur and cur != val:
                raise SystemExit(
                    f"regression: env {env}={cur} conflicts with recorded anchor {val}; "
                    "unset it or use the baselines/proposals modes"
                )
            os.environ[env] = val


def _cell_fingerprint(cell: dict[str, Any]) -> dict[str, Any]:
    t = cell.get("trades", {})
    b = cell.get("bars", {})
    return {
        "n_trades": t.get("count"),
        "expectancy_r": t.get("expectancy_r"),
        "profit_factor": t.get("profit_factor"),
        "bars_used": b.get("bars_used"),
        "window_start": b.get("window_start"),
        "window_end": b.get("window_end"),
        "bars_truncated": b.get("bars_truncated"),
    }


def _matches(rec: dict[str, Any], rerun: dict[str, Any]) -> dict[str, bool]:
    ok = {
        "trade_count_exact": rec["n_trades"] == rerun["n_trades"],
        "expectancy_exact": rec["expectancy_r"] == rerun["expectancy_r"],
        "profit_factor_exact": rec["profit_factor"] == rerun["profit_factor"],
        "bars_used_exact": rec["bars_used"] == rerun["bars_used"],
    }
    ok["all"] = all(ok.values())
    return ok


def mode_regression(cap_override: int | None, out_path: Path) -> int:
    recorded = _load_json(BASELINE_REVIEW)
    bcells = recorded["cells"]
    anchors = _recorded_anchors(bcells)
    _pin_env_from_anchors(anchors)

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import rsi_cycle_runner_stageb as R  # noqa: E402  (import AFTER env pinning)

    cap = cap_override or next((c for (_s, _e, c) in anchors.values() if c), 60000)
    results: dict[str, Any] = {}
    all_ok = True
    for fam in R.FAMILIES:
        for window in ("IS", "OOS"):
            key = f"{fam}@{window}"
            rec_fp = _cell_fingerprint(bcells[key])
            cell, _bars = R.run_cell(fam, "baseline", {}, TIMEFRAME, window, cap)
            rerun_fp = _cell_fingerprint(cell)
            match = _matches(rec_fp, rerun_fp)
            all_ok = all_ok and match["all"]
            results[key] = {"recorded": rec_fp, "rerun": rerun_fp, "match": match}
            print(f"[c5-reg] {key}: n {rec_fp['n_trades']}->{rerun_fp['n_trades']} "
                  f"expR {rec_fp['expectancy_r']}->{rerun_fp['expectancy_r']} "
                  f"match={match['all']}", flush=True)

    report = {
        "schema": "ayumi-rsi-cycle5-baseline-regression-v1",
        "cycle_id": "rsi-stage-b-cycle-005",
        "card": CARD_ID,
        "mode": "regression",
        "generated_at": _now(),
        "recorded_source": str(BASELINE_REVIEW.relative_to(REPO_ROOT)),
        "recorded_generated_at": recorded.get("generated_at"),
        "windows": {w: {"start": s, "end": e, "bar_cap": c} for w, (s, e, c) in anchors.items()},
        "rr_floor_anchor": R._rr_floor_anchor(),
        "tolerance": "0 (exact equality on trade count, expectancy_r, profit_factor, bars_used)",
        "cells": results,
        "verdict": "PASS" if all_ok else "FAIL",
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, sort_keys=True)
    print(f"[c5-reg] verdict={report['verdict']} -> {out_path}", flush=True)
    return 0 if all_ok else 1


# --------------------------------------------------------------------------
# CSV coverage gate (fresh holdout)
# --------------------------------------------------------------------------
def _csv_last_date() -> str:
    csv_path = REPO_ROOT / "data" / "exports" / "market_bars_deep" / f"{'XAUUSD'}_{TIMEFRAME}_full.csv"
    if not csv_path.exists():
        raise SystemExit(f"proposals: bar CSV missing: {csv_path}")
    with csv_path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - 4096))
        tail = fh.read().decode("utf-8", "replace").strip().splitlines()
    last = tail[-1].split(",")[0].strip()
    return last[:10]


def _csv_covers_oos_start() -> None:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import rsi_cycle_runner_stageb as R  # noqa: E402
    oos_start = R.WINDOWS["OOS"][0]
    last = _csv_last_date()
    if last < oos_start:
        raise SystemExit(
            f"BLOCKED: bar CSV last date {last} does not cover the fresh holdout start "
            f"{oos_start}. Bars 2026-10-28+ are delivered externally (card {CARD_ID}); "
            "do NOT hand-roll acquisition. Re-run once the CSV lands."
        )


# --------------------------------------------------------------------------
# A1 regime gate shim
# --------------------------------------------------------------------------
def _install_regime_shim(R: Any) -> None:
    """Patch R.walk_signals to apply the A1 regime-gate overlay.

    diff keys consumed here (never forwarded to the strategy constructor):
      regime_mode:        "ma+atr" | "ma"
      regime_ma_period:   SMA lookback over closes (A1: 200)
      regime_atr_period:  ATR lookback over true ranges (A1: 14)
      regime_atr_sma_period: SMA of ATR for the expansion test (A1: 20)
    A signal is kept iff expansion is active AND side agrees with the MA
    regime (long above MA, short below MA); regime_mode "ma" drops the ATR test.
    """
    orig = R.walk_signals

    def _regime_walk(strategy_id, label, diff, bars):
        clean = {k: v for k, v in (diff or {}).items() if not k.startswith("regime_")}
        signals, meta = orig(strategy_id, label, clean, bars)
        mode = (diff or {}).get("regime_mode", "ma+atr")
        ma_p = int((diff or {}).get("regime_ma_period", 200))
        atr_p = int((diff or {}).get("regime_atr_period", 14))
        atr_sma_p = int((diff or {}).get("regime_atr_sma_period", 20))
        n = len(bars)
        closes = [float(b.close) for b in bars]
        tr = [0.0] * n
        for i in range(1, n):
            h, l, pc = float(bars[i].high), float(bars[i].low), float(bars[i - 1].close)
            tr[i] = max(h - l, abs(h - pc), abs(l - pc))
        atr = [None] * n
        for i in range(atr_p, n):
            atr[i] = sum(tr[i - atr_p + 1:i + 1]) / atr_p
        kept, seen = [], 0
        for (i, sl, tp, d) in signals:
            seen += 1
            if i >= n or i + 1 < ma_p:
                continue
            ma = sum(closes[i - ma_p + 1:i + 1]) / ma_p
            c = closes[i]
            side_ok = (c > ma) if d > 0 else (c < ma)
            if not side_ok:
                continue
            if mode == "ma+atr":
                a = atr[i] if i < n else None
                j = min(i, n - 1)
                if j + 1 < atr_sma_p or a is None:
                    continue
                atr_hist = [atr[k] for k in range(j - atr_sma_p + 1, j + 1)]
                if any(v is None for v in atr_hist):
                    continue
                if a <= sum(atr_hist) / len(atr_hist):
                    continue
            kept.append((i, sl, tp, d))
        meta = dict(meta)
        meta["regime_gate"] = {
            "mode": mode, "ma_period": ma_p, "atr_period": atr_p,
            "atr_sma_period": atr_sma_p, "signals_seen": seen, "signals_kept": len(kept),
        }
        return kept, meta

    R.walk_signals = _regime_walk


# --------------------------------------------------------------------------
# baselines / proposals modes (env-driven windows)
# --------------------------------------------------------------------------
def _run_cells(R: Any, plans, cap: int) -> dict[str, Any]:
    cells: dict[str, Any] = {}
    for fam, label, diff in plans:
        sid = fam if label == "baseline" else f"{fam}/{label}"
        for window in ("IS", "OOS"):
            key = f"{sid}@{window}"
            cell, _bars = R.run_cell(sid, label, diff, TIMEFRAME, window, cap)
            cells[key] = cell
            t = cell["trades"]
            print(f"[c5] {key}: n={t['count']} PF={t['profit_factor']} "
                  f"expR={t['expectancy_r']}", flush=True)
    return cells


def mode_baselines(cap: int, out_path: Path) -> int:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import rsi_cycle_runner_stageb as R  # noqa: E402
    _csv_covers_oos_start()
    plans = [(fam, "baseline", {}) for fam in R.FAMILIES]
    cells = _run_cells(R, plans, cap)
    old = _load_json(BASELINE_REVIEW)["cells"]
    deltas = {}
    for fam in R.FAMILIES:
        rec, rer = old.get(f"{fam}@OOS"), cells.get(f"{fam}@OOS")
        if rec and rer:
            deltas[fam] = {
                "old_window_n": rec["trades"]["count"],
                "new_window_n": rer["trades"]["count"],
                "old_window_expR": rec["trades"]["expectancy_r"],
                "new_window_expR": rer["trades"]["expectancy_r"],
                "old_window_pf": rec["trades"]["profit_factor"],
                "new_window_pf": rer["trades"]["profit_factor"],
            }
    report = {
        "schema": "ayumi-rsi-cycle5-baselines-v1",
        "cycle_id": "rsi-stage-b-cycle-005",
        "card": CARD_ID,
        "mode": "baselines",
        "autonomy_level": "a-proposals-only",
        "generated_at": _now(),
        "windows": {w: {"start": R.WINDOWS[w][0], "end": R.WINDOWS[w][1]} for w in R.WINDOWS},
        "bar_cap_per_cell": cap,
        "rr_floor_anchor": R._rr_floor_anchor(),
        "old_vs_new_deltas_oos": deltas,
        "cells": cells,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, sort_keys=True)
    print(f"[c5-base] -> {out_path}", flush=True)
    return 0


REGIME_PLANS: list[tuple[str, str, dict]] = []


def _regime_plan() -> list[tuple[str, str, dict]]:
    plans = []
    for fam_k in ("kz-adx", "dc-rsi", "sq-vol", "lbo"):
        plans.append((fam_k, "regimeA1", {
            "regime_mode": "ma+atr", "regime_ma_period": 200,
            "regime_atr_period": 14, "regime_atr_sma_period": 20}))
        plans.append((fam_k, "regimeA1-ma", {
            "regime_mode": "ma", "regime_ma_period": 200}))
    return plans


def mode_proposals(cap: int, out_path: Path) -> int:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import rsi_cycle_runner_stageb as R  # noqa: E402
    _csv_covers_oos_start()
    _install_regime_shim(R)
    base_path = out_path.parent / "cycle-005-baselines.json"
    if not base_path.exists():
        raise SystemExit(f"proposals: baseline re-run artifact missing: {base_path} "
                         "(run the baselines mode first)")
    base_cells = _load_json(base_path)["cells"]
    floor_anchor = R._rr_floor_anchor()
    cells = _run_cells(R, _regime_plan(), cap)
    proposals = []
    for fam, label, diff in _regime_plan():
        sid = f"{fam}/{label}"
        var_is, var_oos = cells[f"{sid}@IS"], cells[f"{sid}@OOS"]
        base_oos = base_cells.get(f"{fam}@OOS")
        cap_r = var_is["capturable_reward"]["mean_gross_win_r"]
        cap_rr = round(cap_r, 4) if cap_r is not None else None
        floor_ok = cap_rr is not None and cap_rr >= R.RR_FLOOR
        proposals.append({
            "id": f"P-{sid}-{TIMEFRAME}", "family": fam, "label": label, "diff": diff,
            "cap_rr": cap_rr, "floor": {"value": R.RR_FLOOR, "ok": floor_ok},
            "floor_anchor": floor_anchor,
            "oos": {
                "n": var_oos["trades"]["count"],
                "pf": var_oos["trades"]["profit_factor"],
                "expR": var_oos["trades"]["expectancy_r"],
                "delta_pf_vs_baseline": (round(var_oos["trades"]["profit_factor"] -
                                               base_oos["trades"]["profit_factor"], 4)
                                         if base_oos and var_oos["trades"]["profit_factor"] is not None
                                         and base_oos["trades"]["profit_factor"] is not None else None),
                "delta_expR_vs_baseline": (round(var_oos["trades"]["expectancy_r"] -
                                                 base_oos["trades"]["expectancy_r"], 4)
                                           if base_oos and var_oos["trades"]["expectancy_r"] is not None
                                           and base_oos["trades"]["expectancy_r"] is not None else None),
                "absolute_floor_expR_ok": (var_oos["trades"]["expectancy_r"] is not None
                                           and var_oos["trades"]["expectancy_r"] > 0),
            },
            "regime_gate": var_oos.get("walk", {}).get("regime_gate"),
            "permutation_context": "not run in-cycle (heavy block is a separate verification pass; E1 null machinery)",
        })
    report = {
        "schema": "ayumi-rsi-cycle5-review-v1",
        "cycle_id": "rsi-stage-b-cycle-005",
        "card": CARD_ID,
        "stage": "B",
        "autonomy_level": "a-proposals-only",
        "generated_at": _now(),
        "symbol": R.SYMBOL,
        "timeframes": [TIMEFRAME],
        "bar_cap_per_cell": cap,
        "knob": {"name": "A1-regime-gate-overlay",
                 "definition": "entries kept only when close vs 200-SMA agrees with side "
                               "(long above / short below) and ATR(14) > SMA20(ATR) (full gate); "
                               "regimeA1-ma = MA test only (ablation)",
                 "source": "docs/specs/tj-stocks-hypothesis-fold-2026-11-11.md A1; "
                           "docs/specs/ayumi-rsi-v1-stage-b-draft.md rev3 next-cycle priority"},
        "rr_floor": {"value": R.RR_FLOOR, "owner": "Owner (K7)", "anchor": floor_anchor},
        "floor_version_hash": floor_anchor.get("version_hash"),
        "baselines_source": str(base_path.relative_to(REPO_ROOT)),
        "windows": {w: {"start": R.WINDOWS[w][0], "end": R.WINDOWS[w][1]} for w in R.WINDOWS},
        "cells": cells,
        "proposals": proposals,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, sort_keys=True)
    print(f"[c5-prop] -> {out_path}", flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("mode", choices=["regression", "baselines", "proposals"])
    ap.add_argument("--out", default=None)
    ap.add_argument("--max-bars", type=int, default=60000)
    ap.add_argument("--smoke", action="store_true")
    ap.add_argument("--cap", type=int, default=None, help="override bar cap (regression: only for wiring smoke, breaks 0-tolerance)")
    args = ap.parse_args()
    cap = 300 if args.smoke else (args.cap or args.max_bars)
    default_out = {
        "regression": "data/rsi/cycle-005-baseline-regression.json",
        "baselines": "data/rsi/cycle-005-baselines.json",
        "proposals": "data/rsi/cycle-005-review.json",
    }[args.mode]
    out_path = REPO_ROOT / (args.out or default_out)
    if args.mode == "regression":
        return mode_regression(args.cap, out_path)
    if args.mode == "baselines":
        return mode_baselines(cap, out_path)
    return mode_proposals(cap, out_path)


if __name__ == "__main__":
    raise SystemExit(main())
