#!/usr/bin/env python3
"""Wave-4: Optuna walk-forward optimization pass (owner directive 2026-11-01).

Every strategy gets an honest walk-forward optimization pass:

  * Optuna (TPE) tunes family parameters on the TRAIN region ONLY —
    the frozen last-20% holdout of each timeframe is NEVER shown to the
    optimizer, the objective, or the search (leak guard: holdout bars
    are sliced off before the study runs and evaluated exactly once per
    candidate with the final chosen params).
  * The tuned variant is re-gated through the same FTMO 1-Step
    stageability pipeline (via ``ftmo_paper_stage.py`` consuming the
    emitted ``fanout_run_summary_v1`` summary).
  * Overfit guards are mandatory and recorded per candidate:
      - train-vs-test divergence (train WF Sharpe vs holdout WF Sharpe);
      - quarantine with a named reason when the tuned variant is
        out-of-sample negative, below breakeven PF, or shows
        curve-fit divergence (precedent: ttc_xauusd brief's honest
        Optuna over-fit note);
      - a tuned variant only displaces/augments its baseline if it beats
        the baseline's OUT-OF-SAMPLE result.
  * Paper staging stays DISABLED; enabling is a human gate. No live
    trading, no deploy, no restarts, no cron changes.

Usage (repo root):
  PYTHONPATH=src .venv/bin/python scripts/factory/optuna_walkforward.py \
      --candidates-dir data/bqes2/2026-11-01-wave3-spread-aware/candidates \
      --out-dir data/bqes2/2026-11-02-wave4-optuna \
      [--families killzone_momentum_grid_v1,donchian_breakout_grid_v1|all] \
      [--trials 24]

--families defaults to ``all`` (every family in FAMILY_GRIDS_ALL, including the
wave-5 confluence and wave-6 diversification families).  Card b7c57464: the
hopper runner invokes this stage without --families, and the old
wave-4-scoped default FATALed (rc=2) on waves whose go-no-go qualifiers came
from other families. A selection of ZERO tunable
candidates is an HONEST EMPTY outcome (same convention as ftmo_paper_stage):
an ``optuna_empty_receipt.json`` with per-gate counts is written to --out-dir
and the stage exits 0. rc=2 stays reserved for real errors (unknown family,
missing data file).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import optuna

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(_REPO_ROOT / "scripts" / "factory"), str(_REPO_ROOT / "src" / "forex_bot"), str(_REPO_ROOT / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import run_fanout as rf  # noqa: E402  (reuse validated loader/WF constants/spread ONE-table)
from backtest.fill_model import SlippageConfig  # noqa: E402
from backtest.walk_forward_runner import run_strategy_walk_forward  # noqa: E402

from forex_bot.factory.templates.catalog_wave6 import all_family_grids  # noqa: E402

FAMILY_GRIDS_ALL = all_family_grids()

SYMBOL = rf.SYMBOL  # legacy default; per-artifact symbol resolution in main()
DEFAULT_STATS = rf.DEFAULT_STATS
DEFAULT_CANDIDATES_DIR = _REPO_ROOT / "data/bqes2/2026-11-01-wave3-spread-aware/candidates"
DEFAULT_OUT = _REPO_ROOT / "data/bqes2/2026-11-02-wave4-optuna"

# Overfit quarantine thresholds (recorded, fail-conservative)
QUARANTINE_MIN_TEST_SHARPE = 0.0     # OOS Sharpe must be positive
QUARANTINE_MIN_TEST_PF = 1.0         # OOS PF must clear breakeven
OOS_MIN_TRADES = 10                  # below this the OOS read is annualization noise
CURVE_FIT_DIVERGENCE_RATIO = 0.3     # test < 30% of train → suspicious
CURVE_FIT_MIN_DIVERGENCE = 1.0       # and absolute divergence > 1.0 Sharpe

# Tuning ranges: bounded around the council grid (± extension), never wild.
RANGE_OVERRIDES = {
    "breakout_lookback_bars": (4, 16),      # grid coarse: 6/8/12
    "min_session_range_pips": (5.0, 25.0),  # frozen-grid param, honest re-test
    "donchian_period": (10, 60),            # grid coarse: 20/30/40
    "adx_threshold": (15.0, 35.0),          # grid coarse: 20/25/30
}


def search_space(family: str) -> dict[str, tuple[str, tuple]]:
    """Optuna suggest-spec per axis, bounded by RANGE_OVERRIDES/grid axes.

    ``min_session_range_pips`` is grid-frozen in the catalog (wave-2
    axis-effectiveness rejection) but varies across the emitted v1
    candidates (8/15/25) and is a real strategy input — re-tested honestly
    here inside its emitted range.
    """
    axes = dict(FAMILY_GRIDS_ALL[family].axes)
    if family == "killzone_momentum_grid_v1":
        axes.setdefault("min_session_range_pips", (8.0, 25.0))
    space = {}
    for axis, values in axes.items():
        lo, hi = RANGE_OVERRIDES.get(axis, (min(values), max(values)))
        if isinstance(values[0], int) and not isinstance(values[0], bool):
            space[axis] = ("int", (int(lo), int(hi)))
        else:
            space[axis] = ("float", (float(lo), float(hi)))
    return space


def suggest_params(trial: optuna.Trial, family: str) -> dict:
    out = {}
    for axis, (kind, (lo, hi)) in search_space(family).items():
        if kind == "int":
            out[axis] = trial.suggest_int(axis, lo, hi)
        else:
            out[axis] = trial.suggest_float(axis, lo, hi)
    return out


def wf_eval(bars: list, family: str, params: dict, spread_pips: float,
            symbol: str = SYMBOL, n_windows: int = rf.WF_WINDOWS) -> dict:
    """One walk-forward evaluation — the ONLY metric path in this script."""
    template = FAMILY_GRIDS_ALL[family].template_factory()
    try:
        wf = run_strategy_walk_forward(
            bars=bars,
            strategy_factory=lambda: template.build_strategy(params, symbol),
            pair=symbol,
            n_windows=n_windows,
            train_ratio=rf.TRAIN_RATIO,
            val_ratio=rf.VAL_RATIO,
            overlap_ratio=rf.OVERLAP_RATIO,
            initial_balance=rf.INITIAL_BALANCE,
            spread_pips=spread_pips,
            commission_per_lot=rf.COMMISSION_PER_LOT,
            min_confidence=rf.MIN_CONFIDENCE,
            fill_model_config=SlippageConfig(),
        )
    except Exception as exc:  # noqa: BLE001 — an invalid param combo is a failed trial, not a crash
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    agg = wf.aggregated
    n_trades = sum(w.trade_count for w in wf.per_window)
    return {
        "ok": True,
        "go_nogo": bool(wf.go_nogo),
        "mean_sharpe": float(agg.mean_sharpe_ratio) if agg else 0.0,
        "mean_pf": float(agg.mean_profit_factor) if agg else 0.0,
        "windows_passed": int(agg.windows_passed) if agg else 0,
        "total_windows": int(agg.total_windows) if agg else n_windows,
        "n_trades": int(n_trades),
    }


def quarantine_reasons(train: dict, test: dict) -> list[str]:
    """Named overfit reasons; empty list = not quarantined."""
    reasons = []
    if not test.get("ok") or test.get("n_trades", 0) == 0:
        return ["oos_no_trades"]
    if test.get("n_trades", 0) < OOS_MIN_TRADES:
        # Degenerate-window Sharpe/PF explode on 1-3 trades (annualization
        # artifact) — such an OOS read is noise, never evidence (cf. the
        # runner's own minimum-15-trades warnings).
        return ["oos_insufficient_trades"]
    if test["mean_sharpe"] <= QUARANTINE_MIN_TEST_SHARPE:
        reasons.append("oos_negative_sharpe")
    if test["mean_pf"] < QUARANTINE_MIN_TEST_PF:
        reasons.append("oos_pf_below_breakeven")
    ts, te = train.get("mean_sharpe", 0.0), test["mean_sharpe"]
    if ts > 0 and te < CURVE_FIT_DIVERGENCE_RATIO * ts and (ts - te) > CURVE_FIT_MIN_DIVERGENCE:
        reasons.append("curve_fit_divergence")
    return reasons


def optimize_candidate(cand: dict, bars: list, spread_pips: float,
                       trials: int, seed: int, symbol: str = SYMBOL) -> dict:
    """Train-region Optuna study + single-shot holdout evaluation."""
    family = cand["family"]
    cid = cand["candidate_id"]
    holdout_bars = int(len(bars) * rf.HOLDOUT_FRAC)
    train_bars = bars[: len(bars) - holdout_bars]
    holdout = bars[len(bars) - holdout_bars:]  # never shown to the study

    sampler = optuna.samplers.TPESampler(seed=seed)
    study = optuna.create_study(direction="maximize", sampler=sampler,
                                study_name=f"wave4-{cid}")

    def objective(trial: optuna.Trial) -> float:
        params = suggest_params(trial, family)
        res = wf_eval(train_bars, family, params, spread_pips, symbol)
        if not res["ok"]:
            raise optuna.TrialPruned(res.get("error", "wf_error"))
        if res["n_trades"] < 10:
            return -10.0  # untradable in-sample: not a tuning signal
        trial.set_user_attr("train_result", json.dumps(res))
        return res["mean_sharpe"]

    t0 = time.perf_counter()
    study.optimize(objective, n_trials=trials, show_progress_bar=False)
    wall = time.perf_counter() - t0

    best = study.best_trial
    best_params = {k: best.params[k] for k in search_space(family)}
    train_res = json.loads(best.user_attrs.get("train_result") or "{}")

    # Baseline OOS reference (same holdout, factory-grid params)
    base_test = wf_eval(holdout, family, cand["params"], spread_pips, symbol)

    # Single-shot holdout evaluation of the tuned winner
    test_res = wf_eval(holdout, family, best_params, spread_pips, symbol)
    reasons = quarantine_reasons(train_res, test_res)

    tuned_beats_baseline = (
        not reasons
        and base_test.get("ok")
        and test_res.get("ok")
        and test_res["mean_sharpe"] > base_test.get("mean_sharpe", float("-inf"))
    )

    return {
        "candidate_id": cid,
        "family": family,
        "timeframe": cand["timeframe"],
        "baseline_params": cand["params"],
        "tuned_params": best_params,
        "trials": trials,
        "study_wall_seconds": round(wall, 1),
        "train": train_res,
        "test_tuned": test_res,
        "test_baseline": base_test,
        "divergence": {
            "train_sharpe": train_res.get("mean_sharpe"),
            "test_sharpe": test_res.get("mean_sharpe") if test_res.get("ok") else None,
            "abs_divergence": (
                round(train_res.get("mean_sharpe", 0.0) - test_res.get("mean_sharpe", 0.0), 4)
                if test_res.get("ok") else None
            ),
        },
        "quarantine_reasons": reasons,
        "tuned_beats_baseline_oos": tuned_beats_baseline,
    }


def staged_summary_row(cid: str, tf: str, res: dict) -> dict:
    """fanout_run_summary_v1-shaped row so ftmo_paper_stage.py can re-gate."""
    test = res["test_tuned"] if res["tuned_beats_baseline_oos"] else res["test_baseline"]
    return {
        "candidate_id": cid,
        "timeframe": tf,
        "go_nogo": bool(test.get("go_nogo")),
        "mean_sharpe": test.get("mean_sharpe"),
        "mean_pf": test.get("mean_pf"),
        "windows_passed": test.get("windows_passed"),
        "total_windows": test.get("total_windows"),
        # G5 cost-tradability: the walk-forward fill model costs every trade
        # with the ONE-table effective spread; zero spread-blocked signals by
        # construction, recorded honestly as trades executed vs attempted.
        "n_signals": test.get("n_trades", 0),
        "blocked": 0,
        "source": "wave4_optuna_holdout",
        "params": res["tuned_params"] if res["tuned_beats_baseline_oos"] else res["baseline_params"],
        "quarantine_reasons": res["quarantine_reasons"],
    }


def select_candidates(artifacts: dict, families: list[str], staged_ids: set[str],
                      killzone_policy: str = "all") -> list[dict]:
    """Wave-4 qualifier selection with a flag-gated killzone policy.

    ``wave3_staged_only`` preserves the historical wave-4 behavior (unstaged
    ``killzone_momentum_grid_v1`` qualifiers excluded — only ids present in
    the wave-3 staged file tuned).  ``all`` (default, card 929ae3b9) tunes
    every go/no-go qualifier in the selected families: fresh killzone
    candidates on new symbols would otherwise be silently skipped from
    tuning.  Teething card b7c57464 flagged this exact follow-up.
    """
    def _select(a: dict) -> bool:
        if a.get("family") not in families:
            return False
        if a["candidate_id"] in staged_ids:      # staged (e.g. the 6 killzone-mom M15)
            return True
        if (a["family"] == "killzone_momentum_grid_v1"
                and killzone_policy == "wave3_staged_only"):
            return False
        return True

    return [a for a in artifacts.values() if _select(a)]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--candidates-dir", type=Path, default=DEFAULT_CANDIDATES_DIR)
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--data-dir", type=Path, default=_REPO_ROOT / "data/exports/market_bars_deep")
    ap.add_argument("--spread-stats", type=Path, default=_REPO_ROOT / DEFAULT_STATS)
    ap.add_argument("--families", default="all",
                    help="comma-separated family ids, or 'all' (every FAMILY_GRIDS_ALL family)")
    ap.add_argument("--killzone-policy", choices=("all", "wave3_staged_only"), default="all",
                    help="'all' tunes every qualifier; 'wave3_staged_only' keeps the "
                         "historical wave-4 exclusion of unstaged killzone candidates")
    ap.add_argument("--trials", type=int, default=24)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args(argv)

    optuna.logging.set_verbosity(optuna.logging.WARNING)

    families = [f.strip() for f in args.families.split(",") if f.strip()]
    if families == ["all"]:
        families = sorted(FAMILY_GRIDS_ALL)
    for f in families:
        if f not in FAMILY_GRIDS_ALL:
            print(f"FATAL: unknown family {f!r}; known: {sorted(FAMILY_GRIDS_ALL)}", file=sys.stderr)
            return 2

    stats_path = args.spread_stats
    symbol = "XAUUSD"  # refined from artifacts below (card 929ae3b9)
    stats = json.loads(stats_path.read_text())
    artifacts = {}
    for art_path in sorted(args.candidates_dir.glob("*.json")):
        if art_path.name == "run_config.json":
            continue
        try:
            a = json.loads(art_path.read_text())
        except json.JSONDecodeError:
            continue
        if (a.get("schema") == "fanout_candidate_v1" and a.get("status") == "completed"
            and a.get("walk_forward", {}).get("go_nogo")):
            artifacts[a["candidate_id"]] = a
    # Card 929ae3b9: resolve the wave symbol from the artifacts themselves —
    # mixed-symbol candidates dirs are an operator error, fail-loud.
    art_symbols = {a.get("symbol") or "XAUUSD" for a in artifacts.values()}
    if len(art_symbols) > 1:
        print(f"FATAL: mixed-symbol candidates dir {sorted(art_symbols)} — "
              "run one symbol per wave", file=sys.stderr)
        return 2
    if art_symbols:
        symbol = art_symbols.pop()
    if str(stats_path) == str(_REPO_ROOT / rf.DEFAULT_STATS) and symbol != "XAUUSD":
        # Default --spread-stats points at the legacy XAUUSD table; a
        # non-XAUUSD wave gets its per-symbol ONE-table file.
        stats_path = _REPO_ROOT / rf.stats_path_for(symbol)
        stats = json.loads(stats_path.read_text())
        print(f"spread stats: per-symbol table -> {stats_path}", flush=True)
    staged_path = _REPO_ROOT / "data/factory/ftmo_paper_staging_wave3.json"
    staged_ids: set[str] = set()
    if staged_path.exists():
        staged_ids = set(json.loads(staged_path.read_text()).get("qualified") or [])

    selected = select_candidates(artifacts, families, staged_ids, args.killzone_policy)
    if not selected:
        # Honest empty (card b7c57464): zero tunable candidates is a legitimate
        # wave outcome, not a failure — same honesty convention as
        # ftmo_paper_stage. Record counts at each gate and exit 0 so the hopper
        # wave COMPLETES instead of failing.
        empty = {
            "schema": "wave4_optuna_empty_v1",
            "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "reason": "no tunable go-no-go candidates in selected families",
            "counts": {
                "completed_go_nogo_artifacts": len(artifacts),
                "selected": 0,
                "staged_ids_known": len(staged_ids),
                "families": families,
            },
            "outcome": {"trials_run": 0, "quarantined": 0, "tuned_advancing": 0,
                        "staged": 0},
        }
        args.out_dir.mkdir(parents=True, exist_ok=True)
        (args.out_dir / "optuna_empty_receipt.json").write_text(
            json.dumps(empty, indent=2) + "\n", encoding="utf-8"
        )
        print(f"HONEST EMPTY: 0 tunable go-no-go candidates selected "
              f"(completed go-no-go artifacts: {len(artifacts)}; families: {families}); "
              f"nothing to tune — receipt written, wave completes with zero staged")
        return 0
    print(f"wave-4 Optuna pass: {len(selected)} candidates in {families}, "
          f"{args.trials} trials each (train-only tuning, frozen 20% holdout)", flush=True)

    bars_by_tf: dict[str, list] = {}
    spread_by_tf: dict[str, float] = {}
    for tf in sorted({a["timeframe"] for a in selected}):
        csv = args.data_dir / f"{symbol}_{tf}_full.csv"
        if not csv.exists():
            print(f"FATAL: missing data file {csv}", file=sys.stderr)
            return 2
        bars_by_tf[tf] = rf.load_bars(csv)
        spread_by_tf[tf] = rf.spread_for_tf(stats, tf, symbol)["effective_pips"]
        print(f"loaded {tf}: {len(bars_by_tf[tf])} bars, effective spread "
              f"{spread_by_tf[tf]:.2f} pips", flush=True)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    results, quarantined = [], []
    for i, cand in enumerate(selected, 1):
        cid = cand["candidate_id"]
        print(f"[{i}/{len(selected)}] optimizing {cid} ...", flush=True)
        res = optimize_candidate(cand, bars_by_tf[cand["timeframe"]],
                                 spread_by_tf[cand["timeframe"]], args.trials, args.seed,
                                 symbol)
        art = {"schema": "wave4_optuna_candidate_v1",
               "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "symbol": symbol,
               **res}
        (args.out_dir / f"{cid}-opt.json").write_text(json.dumps(art, indent=2))
        results.append(res)
        if res["quarantine_reasons"]:
            quarantined.append({"candidate_id": cid, "reasons": res["quarantine_reasons"]})
            print(f"    QUARANTINED: {', '.join(res['quarantine_reasons'])}", flush=True)
        elif res["tuned_beats_baseline_oos"]:
            print(f"    TUNED ADVANCES: test Sharpe {res['test_tuned']['mean_sharpe']:.3f} "
                  f"vs baseline {res['test_baseline'].get('mean_sharpe', float('nan')):.3f}", flush=True)
        else:
            print("    baseline retained (tuned variant did not beat it OOS)", flush=True)
        (args.out_dir / "progress.json").write_text(json.dumps(
            {"done": i, "total": len(selected), "quarantined": quarantined}, indent=2))

    rows = [staged_summary_row(r["candidate_id"] + "-opt", r["timeframe"], r)
            for r in results]
    summary = {
        "schema": "fanout_run_summary_v1",
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "card": "wave4-optuna-walkforward",
        "sprint": "2026-11-02-wave4-optuna",
        "mode": "paper_only",
        "invocation": {"families": families, "trials": args.trials,
                       "seed": args.seed,
                       "holdout": "frozen last 20% per TF, train-only tuning"},
        "candidates": rows,
    }
    summary_path = args.out_dir / "run_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2))
    print(f"summary: {summary_path}", flush=True)
    print(f"quarantined: {len(quarantined)}/{len(results)}; "
          f"tuned-advancing: {sum(1 for r in results if r['tuned_beats_baseline_oos'])}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
