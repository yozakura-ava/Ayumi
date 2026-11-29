#!/usr/bin/env python3
"""Cycle 005 E6: data-admission / gap audit over the loaded M15 bars (card a488abcf).

Over data/exports/market_bars_deep/XAUUSD_M15_full.csv (the export the
stageb runner loads via load_bars) this reports, read-only:

1. First/last bar timestamps vs the WINDOWS config (IS 2024-09-06..2026-03-31
   and the card's audit OOS 2026-04-01..2026-10-27; the cycle-005 fresh-holdout
   OOS (2026-10-28..) is NOT touched — audit G1).
2. Bar counts per window vs EXPECTED calendar M15 slot counts, under the
   stated FX-week convention (closed Fri 21:00 UTC through Sun 21:59 UTC),
   with each missing slot classified by cause: dataset edge, the feed's
   weekly rollover/reopen hour drops (21:00 UTC Mon-Thu + part of hour 22),
   holiday/early-close days (<8 bars on the calendar date), and unexplained.
3. M15 FX-session-aware gap histogram: consecutive-bar deltas > 15 min with
   the weekend closure excluded from the anomaly set, bucketed by gap size,
   each bucket split by the session of the gap start (asian/london/ny_am/
   ny_pm/outside via forex_bot.engine.base.determine_session — the same
   session helper the harness wires into MarketState).

Level (a): read-only audit, writes only its JSON report.

Output: data/rsi/verify-e6-data-admission.json
(schema ayumi.rsi.verify-e6-data-admission.v1).

Concurrency note (card a488abcf, 2026-11-13): rebuilt by tsubaki after an
unattributed concurrent writer deleted the first version; a parallel
supplementary audit (data/rsi/verify-e6-gap-truncation.json, untracked) was
produced by that writer and is referenced from the report doc, not adopted
here because its schema/path diverge from this card's contract.
"""

import argparse
import csv
import json
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
CARD_ID = "a488abcf-c579-4615-b26f-ba4f975aa064"
CSV_PATH = REPO_ROOT / "data" / "exports" / "market_bars_deep" / "XAUUSD_M15_full.csv"
STEP = timedelta(minutes=15)

# Card's audit windows (cycle-004 era; the fresh-holdout OOS is NOT audited).
WINDOWS = {
    "IS": ("2024-09-06", "2026-03-31"),
    "OOS": ("2026-04-01", "2026-10-27"),
}
WEEKEND_NOTE = (
    "FX-week convention for EXPECTED slot counts: market closed Friday 21:00 "
    "UTC through Sunday 21:59 UTC. Missing slots are additionally classified: "
    "dataset_edge (before the export's first / after its last bar), "
    "weekly_rollover_reopen_hours (the feed drops the 21:00 UTC rollover "
    "hour Mon-Thu and part of the reopen hour 22/Sun-22 essentially every "
    "week), holiday_or_early_close_day (calendar date with <8 bars), and "
    "unexplained (true data loss; only unexplained>0 can fail admission). "
    "Reopen time varies by broker/DST."
)
GAP_BUCKETS = [
    ("15-30m", STEP, timedelta(minutes=30)),
    ("30m-1h", timedelta(minutes=30), timedelta(hours=1)),
    ("1-2h", timedelta(hours=1), timedelta(hours=2)),
    ("2-4h", timedelta(hours=2), timedelta(hours=4)),
    (">4h", timedelta(hours=4), None),
]


def _session(ts: datetime) -> str:
    for p in (str(REPO_ROOT / "src"), str(REPO_ROOT / "src" / "forex_bot")):
        if p not in sys.path:
            sys.path.insert(0, p)
    from forex_bot.engine.base import determine_session  # noqa: PLC0415
    return determine_session(ts)


def _is_closed_slot(ts: datetime) -> bool:
    wd = ts.weekday()  # Mon=0 .. Sun=6
    if wd == 5:  # Saturday
        return True
    if wd == 4 and ts.hour >= 21:  # Friday >= 21:00
        return True
    if wd == 6 and ts.hour < 22:  # Sunday < 22:00
        return True
    return False


def _expected_slots(start: str, end: str) -> list[datetime]:
    lo = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    hi = datetime.strptime(end, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1)
    out = []
    t = lo
    while t < hi:
        if not _is_closed_slot(t):
            out.append(t)
        t += STEP
    return out


def _bucket(dt: timedelta) -> str | None:
    for name, lo, hi in GAP_BUCKETS:
        if dt >= lo and (hi is None or dt < hi):
            return name
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default=str(REPO_ROOT / "data" / "rsi" / "verify-e6-data-admission.json"))
    args = ap.parse_args()

    stamps: list[datetime] = []
    with CSV_PATH.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            stamps.append(datetime.strptime(row["Date"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc))
    stamps.sort()
    stamp_set = set(stamps)

    windows: dict[str, Any] = {}
    for name, (start, end) in WINDOWS.items():
        lo = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        hi = datetime.strptime(end, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1)
        actual = sum(1 for t in stamps if lo <= t < hi)
        slots = _expected_slots(start, end)
        expected = len(slots)
        bars_per_date = Counter(t.date() for t in stamps if lo <= t < hi)
        cause = Counter()
        dataset_first, dataset_last = stamps[0], stamps[-1]
        for t in slots:
            if t in stamp_set:
                continue
            if t < dataset_first or t > dataset_last:
                cause["dataset_edge"] += 1
            elif (t.weekday() == 6 and t.hour == 22) or (t.weekday() in (0, 1, 2, 3) and t.hour in (21, 22)):
                # the 21:00 UTC rollover hour and the DST-varying reopen hour
                # are dropped by the feed essentially every week (audit finding)
                cause["weekly_rollover_reopen_hours"] += 1
            elif bars_per_date.get(t.date(), 0) < 8:
                cause["holiday_or_early_close_day"] += 1
            else:
                cause["unexplained"] += 1
        unexplained = cause["unexplained"]
        windows[name] = {
            "window_start": start, "window_end": end,
            "actual_bars": actual,
            "expected_calendar_m15_slots": expected,
            "missing_vs_expected": expected - actual,
            "missing_causes": dict(cause),
            "unexplained_missing": unexplained,
            "admission_ratio": round(actual / expected, 6) if expected else None,
            "first_bar_in_window": next((t.isoformat() for t in stamps if t >= lo), None),
            "last_bar_in_window": next((t.isoformat() for t in reversed(stamps) if t < hi), None),
            "verdict": "PASS" if unexplained == 0 else (
                "REVIEW" if unexplained / expected < 0.005 else "FAIL"),
        }

    # Gap audit over consecutive bars.
    gaps = []
    for a, b in zip(stamps, stamps[1:]):
        dt = b - a
        if dt > STEP:
            gaps.append((a, dt, _is_closed_slot(a) or _is_closed_slot(
                a + timedelta(minutes=15))))
    non_weekend = [g for g in gaps if not g[2]]
    hist: dict[str, dict[str, int]] = {}
    for name, _lo, _hi in GAP_BUCKETS:
        hist[name] = {"total": 0, "by_session": {}}
    for a, dt, _wknd in non_weekend:
        bk = _bucket(dt)
        if bk is None:
            continue
        hist[bk]["total"] += 1
        sess = _session(a)
        hist[bk]["by_session"][sess] = hist[bk]["by_session"].get(sess, 0) + 1
    weekend_gap_count = len(gaps) - len(non_weekend)
    largest = max(non_weekend, key=lambda g: g[1]) if non_weekend else None

    first_last = {
        "csv_first_bar": stamps[0].isoformat(),
        "csv_last_bar": stamps[-1].isoformat(),
        "total_bars": len(stamps),
        "windows_config_note": (
            "runner WINDOWS (scripts/rsi_cycle_runner_stageb.py) defaults "
            "IS=2024-09-06..2026-03-31 and OOS start 2026-10-28 (cycle-005 "
            "fresh holdout, NOT audited here per audit G1); the card's E6 "
            "audit OOS window is the cycle-004-era 2026-04-01..2026-10-27."
        ),
    }

    report = {
        "schema": "ayumi.rsi.verify-e6-data-admission.v1",
        "card": CARD_ID,
        "experiment": "E6 data-admission / gap audit",
        "source_csv": str(CSV_PATH.relative_to(REPO_ROOT)),
        "loaded_bars": first_last,
        "windows": windows,
        "weekend_convention": WEEKEND_NOTE,
        "gap_audit": {
            "expected_step_minutes": 15,
            "non_weekend_gaps_total": len(non_weekend),
            "weekend_closure_gaps_total": weekend_gap_count,
            "histogram_by_size_and_session": hist,
            "largest_non_weekend_gap": {
                "starts": largest[0].isoformat(),
                "duration_minutes": largest[1].total_seconds() / 60,
                "session_of_start": _session(largest[0]),
            } if largest else None,
            "supplementary": "data/rsi/verify-e6-gap-truncation.json (untracked "
                             "concurrent-writer audit, DST-aware closure model; "
                             "schema diverges from this card's contract)",
        },
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1)
        fh.write("\n")
    print(f"[e6] wrote {out}: bars={len(stamps)} "
          + " ".join(f"{k}={v['actual_bars']}/{v['expected_calendar_m15_slots']}"
                     f"(unexplained={v['unexplained_missing']},{v['verdict']})"
                     for k, v in windows.items())
          + f" non_weekend_gaps={len(non_weekend)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
