#!/usr/bin/env python3
"""hopper_calibrate — W1->W2 gate evidence: scorer vs human ranking on docs/edges/ briefs.

Scores the hand-written edge briefs with the six-dim rubric and compares the
machine ranking to a supplied human ranking (rank agreement + good/bad
inversion check). Calibration mode: this NEVER promotes anything — it only
produces the gate report.

Usage:
    python scripts/hopper_calibrate.py --human-order "bb_rsi_reversion,ttc_xauusd,..."
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "src" / "forex_bot"))

from forex_bot.hopper.brief_schema import Brief  # noqa: E402
from forex_bot.hopper.log import HopperLog  # noqa: E402
from forex_bot.hopper.scorer import has_good_bad_inversion, rank_agreement, score_brief  # noqa: E402

EDGES_DIR = REPO / "docs" / "edges"


def load_edge_briefs() -> dict[str, str]:
    out: dict[str, str] = {}
    for p in sorted(EDGES_DIR.glob("*-hypothesis.md")):
        out[p.name.removesuffix("-hypothesis.md")] = p.read_text(encoding="utf-8")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--human-order",
        required=True,
        help="comma-separated brief names, best first (subset of docs/edges briefs)",
    )
    ap.add_argument("--good", default="", help="comma-separated names counted as 'good'")
    ap.add_argument("--bad", default="", help="comma-separated names counted as 'bad'")
    args = ap.parse_args()

    briefs = load_edge_briefs()
    human = [n.strip() for n in args.human_order.split(",") if n.strip()]
    missing = [n for n in human if n not in briefs]
    if missing:
        print(f"unknown brief names: {missing}", file=sys.stderr)
        return 2

    now = dt.datetime.now(dt.timezone.utc)
    scores: dict[str, float] = {}
    for name, text in briefs.items():
        pseudo = Brief(
            name=name,
            uuid="calibration",
            source_generator="G1",
            generated_at=now.isoformat(timespec="seconds"),
            kill_trigger="trigger: date >= 2099-01-01",
            initial_score=0.0,
            body=text,
        )
        scores[name] = score_brief(pseudo, now=now, calibration_mode=True).total
    machine = sorted(scores, key=lambda n: -scores[n])
    ranked_common = [n for n in human if n in machine]

    agreement = rank_agreement(human, machine)
    good = [n.strip() for n in args.good.split(",") if n.strip()]
    bad = [n.strip() for n in args.bad.split(",") if n.strip()]
    inversion = has_good_bad_inversion(good, bad, machine) if good and bad else None

    report = {
        "generated_at": now.isoformat(timespec="seconds"),
        "machine_ranking": machine,
        "human_ranking": human,
        "rank_agreement": round(agreement, 4),
        "gate_threshold": 0.80,
        "gate_pass_rank": agreement >= 0.80,
        "good_bad_inversion": inversion,
        "scores": {k: round(v, 4) for k, v in sorted(scores.items(), key=lambda kv: -kv[1])},
    }
    print(json.dumps(report, indent=2))
    HopperLog().append("calibration_report", {"rank_agreement": report["rank_agreement"]})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
