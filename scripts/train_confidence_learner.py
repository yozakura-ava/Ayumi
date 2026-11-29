#!/usr/bin/env python3
"""One-shot confidence-learner training run on market_bars CSV exports.

Sprint 2026-10-26-ayumi-running-state phase 3 (card 51bed13f). Trains
ml.confidence_learner.ConfidenceLearner on a labeled signal-simulator
dataset built from a fresh market_bars CSV (legacy column format, e.g.
data/exports/market_bars/XAUUSD_H1_full.csv copied to
data/forex/historical/<SYM>_<TF>.csv), and writes a metrics JSON artifact.

CPU-only (sklearn RandomForest). No GPU, no DB access, no live trading.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(PROJECT_ROOT, "src", "forex_bot"))

import numpy as np  # noqa: E402

from ml.confidence_learner import ConfidenceLearner  # noqa: E402
from ml.features import build_feature_matrix, load_csv  # noqa: E402
from ml.signal_simulator import build_labeled_dataset  # noqa: E402
from ml.train_model import FEATURE_COLUMNS  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", required=True)
    ap.add_argument("--timeframe", default="H1")
    ap.add_argument("--data-dir", default=os.path.join(PROJECT_ROOT, "data", "forex"))
    ap.add_argument("--output", required=True)
    ap.add_argument("--max-holding-bars", type=int, default=50)
    ap.add_argument("--test-frac", type=float, default=0.2)
    args = ap.parse_args()

    csv_path = os.path.join(args.data_dir, "historical", f"{args.symbol}_{args.timeframe}.csv")
    df = load_csv(csv_path)
    features = build_feature_matrix(df)
    dataset = build_labeled_dataset(df, features, args.max_holding_bars)
    if dataset.empty:
        print("ERROR: no labeled trades generated", file=sys.stderr)
        return 2

    cols = [c for c in FEATURE_COLUMNS if c in dataset.columns]
    dataset = dataset.dropna(subset=cols).reset_index(drop=True)
    records = [
        {"features": [float(v) for v in row[cols].values], "outcome": int(row["outcome"])}
        for _, row in dataset.iterrows()
    ]
    n = len(records)
    if n < 40:
        print(f"ERROR: only {n} usable labeled trades", file=sys.stderr)
        return 2

    split = int(n * (1.0 - args.test_frac))
    train_records, test_records = records[:split], records[split:]

    learner = ConfidenceLearner(symbol=args.symbol, timeframe=args.timeframe, min_trades=20)
    learner.train(train_records, cols)

    y_true = np.array([r["outcome"] for r in test_records])
    y_prob = np.array([learner.predict_proba(r["features"]) for r in test_records])
    y_pred = (y_prob >= 0.5).astype(int)
    brier = float(np.mean((y_prob - y_true) ** 2))
    accuracy = float(np.mean(y_pred == y_true))

    artifact = {
        "card": "51bed13f-a5d3-43c2-ba62-99b7f4e6e7dd",
        "sprint": "2026-10-26-ayumi-running-state phase 3",
        "symbol": args.symbol,
        "timeframe": args.timeframe,
        "data_source": "market_bars (TimescaleDB) -> CSV export -> node-local copy",
        "csv_path": csv_path,
        "data_window": {
            "first_bar": str(df["date"].iloc[0]),
            "last_bar": str(df["date"].iloc[-1]),
            "n_bars": int(len(df)),
        },
        "execution": {"host": "ava-worker-local", "mode": "cpu-only", "gpu_used": False},
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "n_labeled_trades": n,
        "train_size": learner.train_size,
        "test_size": len(test_records),
        "test_win_rate": float(y_true.mean()),
        "test_accuracy": accuracy,
        "test_brier": brier,
        "top_features": learner.get_top_features(10),
        "learned_weights": learner.learned_weights,
    }
    os.makedirs(os.path.dirname(args.output), exist_ok=True)
    with open(args.output, "w") as f:
        json.dump(artifact, f, indent=2)
    print(f"metrics artifact: {args.output}")
    print(f"trades={n} train={learner.train_size} test={len(test_records)} "
          f"acc={accuracy:.3f} brier={brier:.4f} test_wr={y_true.mean():.3f}")
    print(f"top features: {learner.get_top_features(5)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
