#!/usr/bin/env python3
"""Research observation report — per-strategy performance from the research store.

Card 0edac594-cfd8-481f-bf5e-2b4e5d079f14 (sprint 2026-11-26-ava-ftmo-dreaming
P4-C1, parent 80ac15ad). Sibling of ``research_account_ingest.py``: the ingest
CLI owns the DuckDB bars+fills schema; this CLI only READS that store and
renders the per-strategy observation report — re-renderable any number of
times without re-ingesting.

ONE command -> markdown + JSON (``scripts/demo_roster_status.py`` --out/--json
precedent): markdown prints to stdout by default; ``--out`` additionally
writes the markdown report; ``--json`` additionally writes the JSON report.

Per-strategy rows (strategy_id, from the fills table):
* trade_count  — number of fill rows for the strategy
* pnl          — sum of realized (non-NULL) pnl; 0.0 when no decided fills
* win_rate     — wins (pnl > 0) / decided (pnl IS NOT NULL); 0.0 when the
  strategy has no decided fills
* max_drawdown — max peak-to-trough drop of the cumulative realized-pnl
  equity series ordered by ts; zero-length and single-row series return 0.0
  (never a division by an empty window)

Honesty rule (C7 precedent): an empty store is a FIRST-CLASS zero state —
the report prints an explicit zero-state summary and exits 0. Nothing is
invented; no live receipts exist in this phase (mock-only re-scope).

Exit codes: 0 ok (including the empty-store zero state) · 2 input/validation.

CLI:
    python3 scripts/factory/research_observation_report.py \
        --store <path/to/research-account.duckdb> \
        [--account-id <id>] [--out MD_PATH] [--json JSON_PATH]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]  # scripts/factory/ -> repo root
_FACTORY_DIR = REPO_ROOT / "scripts" / "factory"
for _p in (REPO_ROOT / "src", REPO_ROOT / "src" / "forex_bot", _FACTORY_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import research_account_ingest as ingest

REPORT_SCHEMA = "research_observation_report_v1"

EXIT_OK = 0
EXIT_INPUT = 2


def max_drawdown(pnl_series: list[float]) -> float:
    """Max peak-to-trough drop of the cumulative realized-pnl equity series.

    Zero-length and single-row series return 0.0 by definition (checklist
    edge case: no empty-window division).
    """
    if len(pnl_series) < 2:
        return 0.0
    equity = 0.0
    peak = 0.0
    dd = 0.0
    for pnl in pnl_series:
        equity += pnl
        peak = max(peak, equity)
        dd = max(dd, peak - equity)
    return dd


def strategy_metrics(fills: list[dict]) -> dict:
    """Metrics for one strategy from its ts-ordered fill rows."""
    trade_count = len(fills)
    pnls = [float(f["pnl"]) for f in fills if f.get("pnl") is not None]
    decided = len(pnls)
    wins = sum(1 for p in pnls if p > 0)
    return {
        "trade_count": trade_count,
        "decided_trades": decided,
        "pnl": sum(pnls),
        "win_rate": (wins / decided) if decided else 0.0,
        "max_drawdown": max_drawdown(pnls),
    }


def build_report(store_path: str | Path, *, account_id: str | None = None) -> dict:
    """Read the store and build the report document (no rendering)."""
    store = ingest.ResearchAccountStore(store_path)
    stats = store.stats(account_id=account_id)
    fills = store.fetch_fills(account_id=account_id)
    by_strategy: dict[str, list[dict]] = {}
    for f in fills:
        by_strategy.setdefault(f["strategy_id"], []).append(f)
    strategies = []
    for sid in sorted(by_strategy):
        rows = sorted(by_strategy[sid], key=lambda r: (r["ts"], r["fill_id"]))
        strategies.append({"strategy_id": sid, **strategy_metrics(rows)})
    zero_state = stats["bars_total"] == 0 and stats["fills_total"] == 0
    return {
        "schema": REPORT_SCHEMA,
        "store": str(Path(store_path).resolve()),
        "account_filter": account_id,
        "accounts": stats["accounts"],
        "bars_total": stats["bars_total"],
        "bars_by_symbol": stats["bars_by_symbol"],
        "fills_total": stats["fills_total"],
        "strategies": strategies,
        "zero_state": zero_state,
    }


def render_markdown(report: dict) -> str:
    """Render the report document as markdown (deterministic row order)."""
    symbol_census = ""
    if report["bars_by_symbol"]:
        symbol_census = " — by symbol: " + ", ".join(
            f"{s}={n}" for s, n in sorted(report["bars_by_symbol"].items())
        )
    lines = [
        "# Research observation report",
        "",
        f"- store: `{report['store']}`",
        f"- account filter: {report['account_filter'] or '(all accounts)'}",
        "- accounts: "
        + (", ".join(report["accounts"]) if report["accounts"] else "(none)"),
        f"- bars: {report['bars_total']} total{symbol_census}",
        f"- fills: {report['fills_total']} total",
        "",
    ]
    if report["zero_state"]:
        lines += [
            "**zero-state: no bars and no fills are ingested for this "
            "store/filter yet** — honest zero, nothing invented (mock-only "
            "re-scope phase; live receipts do not exist).",
            "",
        ]
    if report["strategies"]:
        lines += [
            "| strategy_id | trades | decided | pnl | win_rate | max_drawdown |",
            "|---|---:|---:|---:|---:|---:|",
        ]
        for s in report["strategies"]:
            lines.append(
                f"| {s['strategy_id']} | {s['trade_count']} | "
                f"{s['decided_trades']} | {s['pnl']:.2f} | "
                f"{s['win_rate'] * 100:.1f}% | {s['max_drawdown']:.2f} |"
            )
        lines.append("")
    else:
        lines += [
            "No strategies with fills in this store/filter — nothing to observe.",
            "",
        ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="research_observation_report",
        description=(
            "Per-strategy observation report (trade count, PnL, win rate, max "
            "drawdown) from a research-account DuckDB store. Empty store is an "
            "explicit zero state — exit 0."
        ),
    )
    parser.add_argument(
        "--store",
        required=True,
        type=Path,
        help="DuckDB store path written by research_account_ingest.py.",
    )
    parser.add_argument(
        "--account-id",
        default=None,
        help="Optional account filter (default: all accounts in the store).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Additionally write the markdown report here.",
    )
    parser.add_argument(
        "--json",
        type=Path,
        default=None,
        help="Additionally write the JSON report here.",
    )
    args = parser.parse_args(argv)

    account_filter: str | None = None
    if args.account_id is not None:
        account_filter = args.account_id.strip() or None
        if account_filter is None:
            print(
                "RESEARCH_REPORT REJECT: --account-id must be a non-empty string",
                file=sys.stderr,
            )
            return EXIT_INPUT

    try:
        doc = build_report(args.store, account_id=account_filter)
    except ValueError as exc:
        print(f"RESEARCH_REPORT REJECT: {exc}", file=sys.stderr)
        return EXIT_INPUT

    markdown = render_markdown(doc)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(markdown, encoding="utf-8")
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(
            json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    print(markdown, end="")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
