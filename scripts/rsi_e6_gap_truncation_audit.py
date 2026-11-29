#!/usr/bin/env python3
"""E6 data-admission / gap-truncation audit — cards a488abcf / 5095c0ca.

Audit over the LOADED XAUUSD M15 bars (the CSV the cycle path actually reads:
data/exports/market_bars_deep/XAUUSD_M15_full.csv via the stageb runner's
load_bars), reporting:

  1. M15 FX-session-aware gap histogram (weekend closure, daily maintenance
     break, and unexpected intraday gaps).
  2. Per IS/OOS window: observed bar count vs expected calendar M15 slots,
     first/last bar timestamps vs the WINDOWS config (RSI_IS_START /
     RSI_IS_END / RSI_OOS_START / RSI_OOS_END env overrides — no hardcoded
     dates in this script).
  3. The 60,000-bar cap truncation check: does the cap interact with the
     IS/OOS boundaries or silently shorten a window?
  4. Wire-or-flag: src/forex_bot/data_admission.assert_admitted() is NOT
     called on the cycle path (stageb load_bars) — the wiring recommendation
     is recorded here as a follow-up card candidate; this card changes NO
     live runner behavior.

Central-DB cross-check: the ayumi-rsi-runner image's duckdb cannot open
data/ayumi_market.duckdb (file version 999 > 68 supported) — the attempted
check and its failure are RECORDED, not fabricated. The CSV is the honest
loaded input.

Usage (inside ayumi-rsi-runner, repo at /work/ayumi):
    python3 scripts/rsi_e6_gap_truncation_audit.py \
        --out data/rsi/verify-e6-gap-truncation.json
"""
from __future__ import annotations

import argparse
import csv
import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(REPO_ROOT / "src"), str(REPO_ROOT / "src" / "forex_bot")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

SCHEMA = "ayumi.rsi.verify-e6-gap-truncation.v1"
CARD_IDS = ["a488abcf-c579-4615-b26f-ba4f975aa064", "5095c0ca-8ef7-45a6-aa83-bd8e93ae32ea"]
CSV_PATH = REPO_ROOT / "data" / "exports" / "market_bars_deep" / "XAUUSD_M15_full.csv"
DB_PATH = REPO_ROOT / "data" / "ayumi_market.duckdb"
SYMBOL = "XAUUSD"
TIMEFRAME = "M15"
STEP = timedelta(minutes=15)
BAR_CAP = 60000
# XAUUSD closure model — EMPIRICALLY derived from the loaded bars (gap
# endpoints), not assumed: the venue's maintenance break anchors to 5pm New
# York, so in UTC it is 4 M15 slots (21:00-21:59) in US-DST months and 8
# slots (21:00-22:59) in US-EST months (approx here as Nov-Mar). Weekend:
# Friday stops after 20:45 (EST) / 21:45 (DST); Sunday reopens 23:00 (EST)
# / 22:00 (DST).
WINTER_MONTHS = {1, 2, 3, 11, 12}
GAP_WEEKEND = "weekend_closure"
GAP_DAILY = "daily_maintenance"
GAP_UNEXPECTED = "unexpected_intraday"


def _slot_in_weekend(ts: datetime) -> bool:
    """Inside the Friday-close -> Sunday-reopen closure (observed model)."""
    fri_close = 21 if ts.month in WINTER_MONTHS else 22
    sun_open = 23 if ts.month in WINTER_MONTHS else 22
    if ts.weekday() == 4 and ts.hour >= fri_close:
        return True
    if ts.weekday() == 5:
        return True
    if ts.weekday() == 6 and ts.hour < sun_open:
        return True
    return False


def _slot_in_daily_break(ts: datetime) -> bool:
    break_hours = (21, 22) if ts.month in WINTER_MONTHS else (21,)
    return ts.weekday() <= 3 and ts.hour in break_hours  # Mon-Thu


def expected_slots(start: datetime, end: datetime) -> int:
    """Expected M15 calendar slots in [start, end) minus closure slots."""
    n = 0
    cur = start
    while cur < end:
        if not _slot_in_weekend(cur) and not _slot_in_daily_break(cur):
            n += 1
        cur += STEP
    return n


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default="data/rsi/verify-e6-gap-truncation.json")
    args = ap.parse_args()

    spec = importlib.util.spec_from_file_location(
        "rsi_cycle_runner_stageb", REPO_ROOT / "scripts" / "rsi_cycle_runner_stageb.py")
    R = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(R)

    timestamps: list[datetime] = []
    with CSV_PATH.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            timestamps.append(datetime.strptime(
                row["Date"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc))
    timestamps.sort()
    total = len(timestamps)

    # -- 1. gap histogram (session-aware) ------------------------------------
    gaps: dict[str, int] = {GAP_WEEKEND: 0, GAP_DAILY: 0, GAP_UNEXPECTED: 0}
    gap_sizes_in_slots: dict[str, int] = {}  # slot-multiple -> count, unexpected only
    unexpected_examples: list[dict[str, Any]] = []
    for a, b in zip(timestamps, timestamps[1:]):
        slots = int((b - a).total_seconds() // STEP.total_seconds())
        missing = slots - 1
        if missing <= 0:
            continue
        if _slot_in_weekend(a) or _slot_in_weekend(b - STEP):
            gaps[GAP_WEEKEND] += 1
        elif _slot_in_daily_break(a) or _slot_in_daily_break(b - STEP):
            gaps[GAP_DAILY] += 1
        else:
            gaps[GAP_UNEXPECTED] += 1
            gap_sizes_in_slots[str(missing)] = gap_sizes_in_slots.get(str(missing), 0) + 1
            if len(unexpected_examples) < 20:
                unexpected_examples.append({
                    "from": a.isoformat(), "to": b.isoformat(),
                    "missing_slots": missing,
                })

    # -- 2/3. per-window counts, boundaries, cap truncation -------------------
    windows_out: dict[str, Any] = {}
    truncation_interacts = False
    for window in ("IS", "OOS"):
        w_start, w_end = R.WINDOWS[window]
        lo = datetime.strptime(w_start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        hi = datetime.strptime(w_end, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        in_win = [t for t in timestamps if lo <= t < hi]
        exp = expected_slots(lo, hi)
        first, last = (in_win[0], in_win[-1]) if in_win else (None, None)
        # cap simulation identical to load_bars: keep the most recent `cap`
        avail = len(in_win)
        kept = in_win[-BAR_CAP:] if avail > BAR_CAP else in_win
        truncated = avail > BAR_CAP
        cap_first, cap_last = (kept[0], kept[-1]) if kept else (None, None)
        cap_shortens_start = bool(cap_first and first and cap_first > first)
        if truncated and cap_last is not None and cap_last < hi - STEP:
            truncation_interacts = True
        bars_via_runner, runner_meta = R.load_bars(TIMEFRAME, w_start, w_end, BAR_CAP)
        windows_out[window] = {
            "window_config": {"start": w_start, "end": w_end,
                              "source": "rsi_cycle_runner_stageb.WINDOWS "
                                        "(RSI_* env overrides; unset = spec defaults)"},
            "observed_bar_count": avail,
            "expected_calendar_slots": exp,
            "observed_minus_expected": avail - exp,
            "coverage_ratio": round(avail / exp, 4) if exp else None,
            "first_bar": first.isoformat() if first else None,
            "last_bar": last.isoformat() if last else None,
            "first_bar_vs_window_start": {"on_first_slot": bool(first and first == lo),
                                          "delta_minutes": int((first - lo).total_seconds() / 60) if first else None},
            "last_bar_vs_window_end": {"is_last_slot": bool(last and last + STEP == hi),
                                       "delta_minutes": int((hi - last - STEP).total_seconds() / 60) if last else None},
            "cap_truncation": {
                "bar_cap": BAR_CAP,
                "bars_available": avail,
                "bars_truncated": truncated,
                "runner_load_bars_meta": runner_meta,
                "runner_and_csv_count_agree": bool(runner_meta["bars_available_in_window"] == avail
                                                   and runner_meta["bars_used"] == len(bars_via_runner)),
                "cap_shortens_window_start": cap_shortens_start,
                "cap_shortens_window_end": bool(cap_last and last and cap_last < last),
                "truncation_keeps_most_recent": True,  # load_bars rows[-cap:]
                "note": ("the cap keeps the MOST RECENT bars, so it can only clip a "
                         "window's START; OOS-end clipping would require bars after the "
                         "window end, which the filter excludes"),
            },
        }

    # -- 4. wire-or-flag: assert_admitted on the cycle path -------------------
    runner_src = (REPO_ROOT / "scripts" / "rsi_cycle_runner_stageb.py").read_text()
    wired = "assert_admitted" in runner_src
    db_check: dict[str, Any] = {"attempted": False, "ok": None, "error": None}
    if DB_PATH.exists():
        db_check["attempted"] = True
        try:
            import duckdb  # noqa: PLC0415
            conn = duckdb.connect(str(DB_PATH), read_only=True)
            db_check["ok"] = True
            db_check["db_rows"] = conn.execute(
                "select count(*) from market_bars where symbol=? and timeframe=?",
                [SYMBOL, TIMEFRAME]).fetchone()[0]
            conn.close()
        except Exception as exc:  # recorded, never fabricated
            db_check["ok"] = False
            db_check["error"] = f"{type(exc).__name__}: {exc}"

    admission_check = {
        "assert_admitted_called_on_cycle_path": wired,
        "evidence": ("grep of scripts/rsi_cycle_runner_stageb.py: stageb load_bars() reads "
                     "the CSV directly and never consults "
                     "src/forex_bot/data_admission.py assert_admitted()"),
        "recommendation_followup_card": (
            "Wire assert_admitted(conn, SYMBOL, 'M15') (or a CSV-equivalent depth check) "
            "into the stageb cycle load path as a fail-loud pre-run gate; candidate for a "
            "follow-up [BUILD] card — NOT changed in this card"),
        "central_db_cross_check": db_check,
    }

    out = {
        "schema": SCHEMA,
        "card_ids": CARD_IDS,
        "experiment": "E6 data-admission / gap-truncation audit (XAUUSD M15 loaded bars)",
        "autonomy_level": "a) proposals-only — audit + follow-up recommendation only",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "symbol": SYMBOL, "timeframe": TIMEFRAME,
        "input": {
            "csv": str(CSV_PATH.relative_to(REPO_ROOT)),
            "total_bars": total,
            "first_bar": timestamps[0].isoformat(),
            "last_bar": timestamps[-1].isoformat(),
            "note": "bars end at the last loaded bar — that is the honest input; "
                    "no external data was fetched",
        },
        "gap_histogram": {
            "counts": gaps,
            "unexpected_gap_size_histogram_slots": gap_sizes_in_slots,
            "unexpected_gap_examples": unexpected_examples,
            "classification": {
                "weekend_closure": "Fri 20:45/21:45 -> Sun 23:00/22:00 UTC "
                                   "(US-EST/DST months, observed model)",
                "daily_maintenance": "Mon-Thu 21:00-21:59 UTC, 21:00-22:59 in "
                                     "US-EST months (observed model)",
                "unexpected_intraday": "anything else >= 1 missing slot",
            },
        },
        "windows": windows_out,
        "truncation_interacts_with_boundaries": truncation_interacts,
        "admission_wiring_check": admission_check,
        "flag": bool(gaps[GAP_UNEXPECTED] > 0 or truncation_interacts),
    }
    out_path = REPO_ROOT / args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, indent=2) + "\n")
    print(f"[e6] wrote {out_path} flag={out['flag']} "
          f"unexpected_gaps={gaps[GAP_UNEXPECTED]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
