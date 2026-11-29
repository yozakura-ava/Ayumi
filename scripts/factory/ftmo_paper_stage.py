#!/usr/bin/env python3
"""FTMO 1-Step Standard paper-staging gate — Strategy Factory candidates.

Reads a fanout ``run_summary.json`` (schema ``fanout_run_summary_v1``) plus
optional per-candidate artifacts, applies the FTMO 1-Step Standard
stageability gates, and emits:

- a machine-readable staging report (JSON), and
- a cTrader **paper-mode** config skeleton (``config/paper_ftmo_1step.yaml``)
  listing qualifying candidates (all disabled by default — enabling is a
  human decision).

FTMO 1-Step Standard account model: $10,000 baseline, 3% max daily loss,
10% max total drawdown. The staging gate is deliberately conservative and
PAPER-ONLY: nothing here deploys, restarts, or touches live trading.

Stageability gates (all must hold):
  G1  walk-forward go/no-go TRUE
  G2  mean Sharpe > 0
  G3  mean PF >= 1.15 (margin above breakeven after costs)
  G4  windows_passed >= 3 of 5 OOS windows
  G5  cost-model tradability: not every signal spread-blocked
      (blocked < n_signals)
  G6  risk fit: paper risk config bounds worst-case daily loss < 3% and
      cumulative < 10% of the $10k baseline (checked against the emitted
      config's own limits)

Exit codes: 0 = run processed (qualified or honest empty field),
2 = input/schema error.

Usage (repo root):
    python scripts/factory/ftmo_paper_stage.py \
        --summary data/bqes2/2026-10-26-strategy-production/run_summary.json \
        [--out-report PATH] [--out-config PATH] [--min-pf 1.15]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

# FTMO 1-Step Standard account model
FTMO_BASELINE_USD = 10_000.0
FTMO_DAILY_LOSS_PCT = 3.0
FTMO_TOTAL_DD_PCT = 10.0

DEFAULT_SUMMARY = REPO / "data" / "bqes2" / "2026-10-26-strategy-production" / "run_summary.json"
DEFAULT_REPORT = REPO / "data" / "factory" / "ftmo_paper_staging.json"
DEFAULT_CONFIG = REPO / "config" / "paper_ftmo_1step.yaml"

# Paper-mode risk limits (bounded well inside FTMO limits: G6)
PAPER_RISK_PER_TRADE_PCT = 0.5          # % of baseline risked per trade
PAPER_MAX_TRADES_PER_DAY = 4            # worst-case daily risk = 2.0% < 3%
PAPER_MAX_POSITIONS = 2                 # concurrent exposure cap
PAPER_MAX_CONSECUTIVE_LOSS_DD_PCT = 8.0  # cumulative guard < 10%


def ftmo_gates(c: dict, min_pf: float) -> dict:
    """Evaluate the stageability gates for one candidate summary row."""
    n_signals = int(c.get("n_signals") or 0)
    blocked = int(c.get("blocked") or 0)
    checks = {
        "G1_go_nogo": bool(c.get("go_nogo")),
        "G2_mean_sharpe_positive": float(c.get("mean_sharpe") or 0.0) > 0.0,
        "G3_mean_pf_margin": float(c.get("mean_pf") or 0.0) >= min_pf,
        "G4_windows_majority": int(c.get("windows_passed") or 0) * 2 > int(c.get("total_windows") or 1),
        "G5_cost_tradable": n_signals > 0 and blocked < n_signals,
    }
    return checks


def risk_fit_check() -> dict:
    """G6: paper risk bounds vs FTMO 1-Step Standard limits."""
    worst_daily = PAPER_RISK_PER_TRADE_PCT * PAPER_MAX_TRADES_PER_DAY
    return {
        "worst_case_daily_loss_pct": worst_daily,
        "ftmo_daily_limit_pct": FTMO_DAILY_LOSS_PCT,
        "daily_ok": worst_daily < FTMO_DAILY_LOSS_PCT,
        "cumulative_dd_guard_pct": PAPER_MAX_CONSECUTIVE_LOSS_DD_PCT,
        "ftmo_total_dd_pct": FTMO_TOTAL_DD_PCT,
        "total_ok": PAPER_MAX_CONSECUTIVE_LOSS_DD_PCT < FTMO_TOTAL_DD_PCT,
        "baseline_usd": FTMO_BASELINE_USD,
    }


CONFIG_TEMPLATE = """# FTMO 1-Step Standard — cTrader PAPER staging config (auto-generated)
# Generated: {generated}
# Source summary: {summary}
# PAPER MODE ONLY — no live trading, no deploy. Enabling any strategy is a
# human decision; everything ships disabled.
#
# FTMO 1-Step Standard account model
account:
  starting_balance: {baseline:.0f}
  currency: USD
  mode: paper            # cTrader paper account — NEVER live from this file

risk:
  daily_loss_limit_pct: 0.03     # FTMO 3% daily
  max_drawdown_pct: 0.10         # FTMO 10% total
  max_trades_per_day: {max_trades}       # bounds worst-case daily risk to {worst_daily:.1f}%
  risk_per_trade_pct: {risk_per_trade}   # % of baseline per trade
  max_concurrent_positions: {max_positions}

staging:
  gate: ftmo_1step_standard
  qualified_candidates: {n_qualified}
  note: >
    Candidates below passed WF go/no-go + FTMO stageability gates on the
    source fanout run. They are staged DISABLED for cTrader paper mode;
    enable one at a time and re-verify daily/total DD telemetry before
    considering the next.

strategies:
{strategy_blocks}"""


def strategy_block(c: dict, idx: int) -> str:
    cid = c["candidate_id"]
    return f"""  {cid}:
    enabled: false                    # paper staging — disabled by default
    source: fanout {cid}
    symbol: {c.get('symbol') or 'XAUUSD'}
    timeframe: {c.get('timeframe')}
    mean_sharpe: {float(c.get('mean_sharpe') or 0):.4f}
    mean_pf: {float(c.get('mean_pf') or 0):.4f}
    windows_passed: {c.get('windows_passed')}/{c.get('total_windows')}
"""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--summary", type=Path, default=DEFAULT_SUMMARY)
    ap.add_argument("--out-report", type=Path, default=DEFAULT_REPORT)
    ap.add_argument("--out-config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--min-pf", type=float, default=1.15)
    args = ap.parse_args(argv)

    if not args.summary.exists():
        print(f"summary not found: {args.summary}", file=sys.stderr)
        return 2
    data = json.loads(args.summary.read_text(encoding="utf-8"))
    if data.get("schema") != "fanout_run_summary_v1":
        print(f"unexpected schema: {data.get('schema')!r}", file=sys.stderr)
        return 2

    now = dt.datetime.now(dt.timezone.utc)
    risk = risk_fit_check()
    if not (risk["daily_ok"] and risk["total_ok"]):
        print("paper risk config does not fit FTMO limits — refusing to stage", file=sys.stderr)
        return 2

    results = []
    seen_ids: set[str] = set()
    for c in data.get("candidates", []):
        cid = c.get("candidate_id")
        if cid in seen_ids:
            # Card 929ae3b9: staging receipts are keyed by candidate_id — a
            # duplicate id (possible when two symbols' grids merge into one
            # summary) would silently collide; fail-loud instead.
            print(f"FATAL: duplicate candidate_id in summary: {cid!r} "
                  "(cross-symbol grids must embed the symbol in candidate ids)",
                  file=sys.stderr)
            return 2
        seen_ids.add(cid)
        checks = ftmo_gates(c, args.min_pf)
        results.append({"candidate_id": cid,
                        "symbol": c.get("symbol") or "XAUUSD",
                        "checks": checks, "qualified": all(checks.values())})
    qualified = [r for r in results if r["qualified"]]
    cand_by_id = {c.get("candidate_id"): c for c in data.get("candidates", [])}

    report = {
        "schema": "ftmo_paper_staging_v1",
        "generated_at": now.isoformat(timespec="seconds"),
        "summary_source": str(args.summary),
        "fanout_generated_utc": data.get("generated_utc"),
        "ftmo_model": {"baseline_usd": FTMO_BASELINE_USD, "daily_loss_pct": FTMO_DAILY_LOSS_PCT,
                       "total_dd_pct": FTMO_TOTAL_DD_PCT},
        "mode": "paper_only",
        "symbols": sorted({r["symbol"] for r in results}),
        "risk_fit": risk,
        "gates": {"G1": "go_nogo", "G2": "mean_sharpe>0", "G3": f"mean_pf>={args.min_pf}",
                  "G4": "windows_passed>total/2", "G5": "blocked<n_signals",
                  "G6": "paper risk bounds inside FTMO limits"},
        "candidates_evaluated": len(results),
        "qualified": [r["candidate_id"] for r in qualified],
        "results": results,
    }
    args.out_report.parent.mkdir(parents=True, exist_ok=True)
    args.out_report.write_text(json.dumps(report, indent=2), encoding="utf-8")

    blocks = "".join(strategy_block(cand_by_id[r["candidate_id"]], i) for i, r in enumerate(qualified))
    cfg = CONFIG_TEMPLATE.format(
        generated=now.isoformat(timespec="seconds"),
        summary=args.summary,
        baseline=FTMO_BASELINE_USD,
        max_trades=PAPER_MAX_TRADES_PER_DAY,
        worst_daily=risk["worst_case_daily_loss_pct"],
        risk_per_trade=PAPER_RISK_PER_TRADE_PCT / 100.0,
        max_positions=PAPER_MAX_POSITIONS,
        n_qualified=len(qualified),
        strategy_blocks=blocks or "  # (none qualified — honest empty field; config kept as scaffold)\n",
    )
    args.out_config.parent.mkdir(parents=True, exist_ok=True)
    args.out_config.write_text(cfg, encoding="utf-8")

    print(f"evaluated {len(results)} candidates -> {len(qualified)} qualified for FTMO paper staging")
    for r in qualified:
        print(f"  QUALIFIED: {r['candidate_id']}")
    if not qualified:
        print("honest empty field: no candidate met the FTMO 1-Step Standard staging gates")
    print(f"report: {args.out_report}")
    print(f"paper config: {args.out_config} (PAPER MODE ONLY)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
