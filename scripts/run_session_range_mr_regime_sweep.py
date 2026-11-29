#!/usr/bin/env python3
"""
Parameter Sweep + Walk-Forward for Session Range MR with Regime Filter (H1)

Runs a parameter sweep for SessionRangeMRWithRegimeFilter strategy on EURUSD and GBPUSD H1 data,
selects top parameter sets per pair, then runs full 5-window walk-forward validation.

Usage:
    python scripts/run_session_range_mr_regime_sweep.py
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

project_root = Path(__file__).parent.parent
scripts_dir = Path(__file__).parent
sys.path.insert(0, str(project_root / "src"))
sys.path.insert(0, str(project_root / "src" / "forex_bot"))
sys.path.insert(0, str(scripts_dir))

from backtest import CsvDataLoader
from backtest.engine import BacktestConfig
from backtest.parameter_sweep.grid import ParameterGrid
from common.resource_limits import add_resource_args, run_limited
from strategies.session_range_mean_reversion import (
    SessionRangeMRWithRegimeFilter,
    SessionRangeMRWithRegimeFilterConfig,
)
from volatility_sweep_runner import SweepRunner

import os  # card b3a20b79
def _ayumi_reports_dir(*parts: str) -> Path:
    """Private P/L report root (card b3a20b79): AYUMI_REPORTS_DIR override."""
    root = os.environ.get("AYUMI_REPORTS_DIR") or str(Path.home() / "private" / "ayumi-reports")
    return Path(root).joinpath(*parts)

EURUSD_PATH = "data/forex/historical/EURUSD_H1.csv"
GBPUSD_PATH = "data/forex/historical/GBPUSD_H1.csv"
REPORT_DIR = _ayumi_reports_dir("reports") / "parameter_sweeps"
WALKFORWARD_REPORT_DIR = _ayumi_reports_dir("reports") / "walk_forward"


PARAM_GRID = {
    "adx_skip_threshold": [25.0, 30.0, 35.0],
    "adx_transition_low": [15.0, 20.0, 25.0],
    "transition_min_confidence": [0.60, 0.65, 0.70],
    "base_min_confidence": [0.45, 0.50, 0.55],
}

SWEEP_BARS_SUBSET = 5000


def run_sweep(
    bars: list,
    pair: str,
    param_grid: dict[str, list[Any]],
    report_path: Path | None = None,
    max_workers: int = 2,  # F821 fix (card 9cdbfd0a): was `args.max_workers` (undefined in this scope)
) -> dict:
    sweep_bars = bars[:SWEEP_BARS_SUBSET]

    config = BacktestConfig(
        starting_balance=10000.0,
        spread_pips=1.5,
        commission_per_lot=3.5,
        pair=pair,
        min_bars_before_signal=50,
    )

    def strategy_factory(point):
        return SessionRangeMRWithRegimeFilter(
            config=SessionRangeMRWithRegimeFilterConfig(
                adx_skip_threshold=point.params["adx_skip_threshold"],
                adx_transition_low=point.params["adx_transition_low"],
                transition_min_confidence=point.params["transition_min_confidence"],
                base_min_confidence=point.params["base_min_confidence"],
            )
        )

    grid = ParameterGrid(param_grid)
    runner = SweepRunner(
        config=config,
        bars=sweep_bars,
        strategy_factory=strategy_factory,
        max_workers=max_workers,
    )
    result = runner.run(grid)

    print(f"\n  Swept {len(grid)} parameter combinations on {len(sweep_bars)} bars")
    print(f"  Generated {len(result)} results with trades")

    trade_results = [row for row in result if row.trade_count > 0]
    print(f"  Results with trades: {len(trade_results)}")

    if report_path:
        REPORT_DIR.mkdir(parents=True, exist_ok=True)
        data = {
            "pair": pair,
            "total_combinations": len(grid),
            "sweep_bars_used": len(sweep_bars),
            "results_with_trades": len(trade_results),
            "all_results": [
                {
                    "params": row.params,
                    "win_rate": row.win_rate,
                    "profit_factor": row.profit_factor,
                    "max_dd": row.max_dd,
                    "sharpe_ratio": row.sharpe_ratio,
                    "trade_count": row.trade_count,
                    "total_return": row.total_return,
                }
                for row in result
            ],
            "results_with_trades_list": [
                {
                    "params": row.params,
                    "win_rate": row.win_rate,
                    "profit_factor": row.profit_factor,
                    "max_dd": row.max_dd,
                    "sharpe_ratio": row.sharpe_ratio,
                    "trade_count": row.trade_count,
                    "total_return": row.total_return,
                }
                for row in trade_results
            ],
        }
        with open(report_path, "w") as f:
            json.dump(data, f, indent=2, default=str)
        print(f"  Sweep report saved: {report_path}")

    return {
        "all_results": result,
        "trade_results": trade_results,
    }


def run_walkforward_on_params(
    bars: list,
    pair: str,
    params: dict,
    n_windows: int = 5,
    train_ratio: float = 0.7,
) -> dict:
    from backtest.walk_forward_runner import run_strategy_walk_forward

    def strategy_factory():
        return SessionRangeMRWithRegimeFilter(
            config=SessionRangeMRWithRegimeFilterConfig(
                adx_skip_threshold=params["adx_skip_threshold"],
                adx_transition_low=params["adx_transition_low"],
                transition_min_confidence=params["transition_min_confidence"],
                base_min_confidence=params["base_min_confidence"],
            )
        )

    results = run_strategy_walk_forward(
        bars=bars,
        strategy_factory=strategy_factory,
        pair=pair,
        n_windows=n_windows,
        train_ratio=train_ratio,
    )

    return results


def filter_min_trades_per_window(
    all_results: list,
    bars: list,
    pair: str,
    min_trades: int = 5,
    n_windows: int = 5,
) -> list:

    filtered = []
    for row in all_results:
        params = row.params
        wf_result = run_walkforward_on_params(
            bars=bars,
            pair=pair,
            params=params,
            n_windows=n_windows,
        )
        min_trades_in_windows = min(w.trade_count for w in wf_result.per_window if w is not None)
        if min_trades_in_windows >= min_trades:
            filtered.append((row, wf_result))
        else:
            print(f"    Rejected {params}: min trades {min_trades_in_windows} < {min_trades}")

    return filtered


def top_n_with_scores(trade_results, n: int = 5) -> list:
    scored = []
    for row in trade_results:
        score = 0.0
        if row.win_rate > 0:
            score += row.win_rate * 0.3
        if row.profit_factor > 0:
            score += min(row.profit_factor / 3.0, 1.0) * 0.3
        if row.max_dd > 0:
            score += (1.0 - min(row.max_dd / 0.10, 1.0)) * 0.2
        if row.sharpe_ratio > 0:
            score += min(row.sharpe_ratio / 2.0, 1.0) * 0.2
        scored.append((score, row))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [row for _, row in scored[:n]]


def main() -> None:
    parser = argparse.ArgumentParser(description="Session Range MR with Regime Filter sweep + walk-forward")
    add_resource_args(parser)
    parser.add_argument("--max-workers", type=int, default=2, help="ProcessPoolExecutor max workers")
    args = parser.parse_args()

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    WALKFORWARD_REPORT_DIR.mkdir(parents=True, exist_ok=True)

    loader = CsvDataLoader()

    pairs = [
        ("EURUSD", EURUSD_PATH),
        ("GBPUSD", GBPUSD_PATH),
    ]

    all_sweep_results = {}
    all_top_params = {}

    for pair, csv_path in pairs:
        print(f"\n{'=' * 70}")
        print(f"  PARAMETER SWEEP: Session Range MR with Regime Filter on {pair}")
        print(f"{'=' * 70}")

        bars = loader.load(csv_path)
        print(f"  Loaded {len(bars)} bars: {bars[0].time} -> {bars[-1].time}")

        sweep_report_path = REPORT_DIR / f"{pair}_session_range_mr_regime_sweep.json"
        sweep_result = run_sweep(
            bars=bars,
            pair=pair,
            param_grid=PARAM_GRID,
            report_path=sweep_report_path,
            max_workers=args.max_workers,
        )

        trade_results = sweep_result["trade_results"]
        if not trade_results:
            print(f"\n  WARNING: No trades generated for {pair} with any parameter combination!")
            all_sweep_results[pair] = {"trade_results": [], "all_results": []}
            all_top_params[pair] = []
            continue

        top5 = top_n_with_scores(trade_results, n=5)
        all_top_params[pair] = top5
        all_sweep_results[pair] = sweep_result

        print(f"\n  Top 5 parameter sets for {pair}:")
        for i, row in enumerate(top5):
            print(
                f"    {i + 1}. adx_skip={row.params['adx_skip_threshold']}, "
                f"adx_trans={row.params['adx_transition_low']}, "
                f"trans_conf={row.params['transition_min_confidence']}, "
                f"base_conf={row.params['base_min_confidence']}"
            )
            print(
                f"       WR={row.win_rate:.1%}, PF={row.profit_factor:.2f}, "
                f"DD={row.max_dd:.1%}, Sharpe={row.sharpe_ratio:.2f}, Trades={row.trade_count}"
            )

    print(f"\n{'=' * 70}")
    print("  WALK-FORWARD VALIDATION: Top params per pair")
    print(f"{'=' * 70}")

    walkforward_results = {}

    for pair, top5 in all_top_params.items():
        if not top5:
            print(f"\n  Skipping {pair} - no parameter sets with trades")
            walkforward_results[pair] = {
                "go_nogo": False,
                "per_window": [],
                "top_results": [],
            }
            continue

        bars = loader.load(EURUSD_PATH if pair == "EURUSD" else GBPUSD_PATH)
        print(f"\n  Running 5-window walk-forward for {pair} top params on {len(bars)} bars...")

        pair_wf_results = []
        for i, row in enumerate(top5[:3]):
            params = row.params
            print(
                f"\n    [{i + 1}/3] Testing: adx_skip={params['adx_skip_threshold']}, "
                f"adx_trans={params['adx_transition_low']}, "
                f"trans_conf={params['transition_min_confidence']}, "
                f"base_conf={params['base_min_confidence']}"
            )

            wf_result = run_walkforward_on_params(bars, pair, params)

            go_status = "GO" if wf_result.go_nogo else "NO-GO"
            passed = sum(1 for m in wf_result.per_window if m.passed_go_nogo)
            total = len(wf_result.per_window)

            if wf_result.aggregated:
                print(f"       {go_status} ({passed}/{total} windows)")
                print(
                    f"       WR={wf_result.aggregated.mean_win_rate:.1%}, "
                    f"PF={wf_result.aggregated.mean_profit_factor:.2f}, "
                    f"DD={wf_result.aggregated.mean_max_drawdown:.1%}, "
                    f"Sharpe={wf_result.aggregated.mean_sharpe_ratio:.2f}"
                )
            else:
                print("       NO-GO (no aggregated metrics)")

            pair_wf_results.append(
                {
                    "params": params,
                    "go_nogo": wf_result.go_nogo,
                    "aggregated": wf_result.aggregated,
                    "per_window": wf_result.per_window,
                }
            )

        any_go = any(r["go_nogo"] for r in pair_wf_results)
        print(f"\n  {pair} Summary: {'AT LEAST ONE PARAM SET PASSED' if any_go else 'ALL PARAM SETS FAILED'}")

        walkforward_results[pair] = {
            "go_nogo": any_go,
            "top_results": pair_wf_results,
        }

    combined_sweep_path = REPORT_DIR / "combined_session_range_mr_regime_sweep.json"
    with open(combined_sweep_path, "w") as f:
        json.dump(all_sweep_results, f, indent=2, default=str)
    print(f"\n  Combined sweep report: {combined_sweep_path}")

    print(f"\n{'=' * 70}")
    print("  FINAL SUMMARY: Session Range MR with Regime Filter Walk-Forward")
    print(f"{'=' * 70}")

    for pair, wf_result in walkforward_results.items():
        go_nogo = wf_result["go_nogo"]
        top_results = wf_result.get("top_results", [])

        best_params = None
        best_windows_passed = 0
        for r in top_results:
            if r["aggregated"]:
                passed = r["aggregated"].windows_passed
                if passed > best_windows_passed:
                    best_windows_passed = passed
                    best_params = r["params"]

        status = "GO" if go_nogo else "NO-GO"
        print(f"\n  {pair}: {status}")
        if best_params:
            print(
                f"    Best: adx_skip={best_params['adx_skip_threshold']}, "
                f"adx_trans={best_params['adx_transition_low']}, "
                f"trans_conf={best_params['transition_min_confidence']}, "
                f"base_conf={best_params['base_min_confidence']}"
            )
            print(f"    Windows passed: {best_windows_passed}/5")

    overall_go = any(r["go_nogo"] for r in walkforward_results.values())
    print(f"\n  OVERALL: {'GO' if overall_go else 'NO-GO'}")

    final_report = {
        "strategy": "SessionRangeMRWithRegimeFilter",
        "pairs": list(walkforward_results.keys()),
        "overall_go": overall_go,
        "pair_results": walkforward_results,
    }

    final_report_path = WALKFORWARD_REPORT_DIR / "session_range_mr_regime_sweep_walkforward_results.json"
    with open(final_report_path, "w") as f:
        json.dump(final_report, f, indent=2, default=str)
    print(f"\n  Final report saved: {final_report_path}")


if __name__ == "__main__":
    _p = argparse.ArgumentParser(add_help=False)
    add_resource_args(_p)
    _known, _unknown = _p.parse_known_args()

    @run_limited(cpu_percent=_known.max_cpu, memory_mb=_known.max_memory_mb)
    def _run():
        main()

    _run()
