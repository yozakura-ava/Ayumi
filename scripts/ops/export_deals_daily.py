#!/usr/bin/env python3
"""Ingest runner for the local deal store (card 95fb2ff9).

Pulls narrow windows for both cTrader accounts through the existing READ-ONLY
export path (scripts/ctrader_deal_history.py via the broker IPC surface; no
second cTrader session is ever opened), upserts by deal_id into the append-only
store, links deals to ledger trades, and fails LOUD:

  * a window that still answers the ~101-deal per-response cap at max split
    depth -> exit 4
  * any pull error / non-zero exporter exit -> exit 3
  * an EMPTY pull inside the live lookback window -> exit 5 unless
    --allow-empty is passed (never silently succeed)

The broker limit is PER RESPONSE (Ava 2026-12-04 00:50Z amendment): 12h
windows with automatic halving on a clipped response recover everything, so a
daily cadence is sufficient. The scheduled job that runs this is a separate
HR49 card — out of scope here.

Usage:
    PYTHONPATH=src/forex_bot:src .venv/bin/python scripts/ops/export_deals_daily.py \
        [--accounts 46877902,49738376] [--window-hours 12] [--lookback-hours 24] \
        [--data-dir data/deals] [--allow-empty]

Seed (one-time, from the recorded backfill/statement exports, no broker call):
    ... export_deals_daily.py --seed data/exports/backfill/deals_backfill_46877902.jsonl:46877902 \
        --seed data/exports/backfill/deals_backfill_49738376.jsonl:49738376
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(REPO, "src", "forex_bot"))
sys.path.insert(0, os.path.join(REPO, "src"))

from forex_bot.adapters.ctrader.deal_store import DealStore  # noqa: E402

PY = os.path.join(REPO, ".venv", "bin", "python")
if not os.path.exists(PY):
    PY = sys.executable
CLIP = 101  # a response with this many rows is treated as clipped
MAX_DEPTH = 5


def parse_iso(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def pull_window(acct: int, a: datetime, b: datetime, tmp: str):
    """One exporter call; returns row list, or None when the response is clipped."""
    try:
        return _pull_window_inner(acct, a, b, tmp)
    except PullError:
        raise
    except Exception as e:  # timeouts, malformed lines, missing files: loud, classified
        raise PullFailure(f"pull failed acct={acct} {a:%Y-%m-%dT%H:%M}Z->{b:%H:%M}Z: "
                          f"{type(e).__name__}: {e}")


def _pull_window_inner(acct: int, a: datetime, b: datetime, tmp: str):
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(
        [os.path.join(REPO, "src", "forex_bot"), os.path.join(REPO, "src")]))
    r = subprocess.run(
        [PY, os.path.join(REPO, "scripts", "ctrader_deal_history.py"),
         "--from", a.strftime("%Y-%m-%dT%H:%M:%SZ"), "--to", b.strftime("%Y-%m-%dT%H:%M:%SZ"),
         "--account", str(acct), "--out-dir", tmp, "--max-pages", "50"],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=120)
    files = sorted((os.path.join(tmp, f) for f in os.listdir(tmp) if f.endswith(".jsonl")),
                   key=os.path.getmtime)
    if r.returncode != 0 or not files:
        raise PullFailure(f"pull failed acct={acct} {a:%Y-%m-%dT%H:%M}Z->{b:%H:%M}Z "
                          f"rc={r.returncode} stderr={r.stderr[-300:]}")
    rows = []
    with open(files[-1]) as fh:
        for i, line in enumerate(fh):
            d = json.loads(line)
            if i == 0:
                # a response AT the per-response cap (~101) is assumed clipped;
                # a genuinely full window just costs one idempotent re-pull
                if int(d.get("count", 0)) >= CLIP:
                    for f in os.listdir(tmp):
                        os.remove(os.path.join(tmp, f))
                    return None  # clipped -> caller splits
            else:
                rows.append(d)
    for f in os.listdir(tmp):
        os.remove(os.path.join(tmp, f))
    return rows


class PullError(RuntimeError):
    pass


class ClipError(PullError):
    """Window still answers the per-response cap at max split depth."""

    exit_code = 4


class PullFailure(PullError):
    """Exporter call failed (non-zero exit, malformed output, timeout)."""

    exit_code = 3


def window(acct: int, a: datetime, b: datetime, tmp: str, depth: int = 0):
    """Narrow-window pull with automatic halving on a clipped response."""
    rows = pull_window(acct, a, b, tmp)
    if rows is None:
        if depth >= MAX_DEPTH:
            raise ClipError(f"window still clipped at split depth {depth}: "
                            f"acct={acct} {a:%Y-%m-%dT%H:%M}Z -> {b:%Y-%m-%dT%H:%M}Z")
        m = a + (b - a) / 2
        return window(acct, a, m, tmp, depth + 1) + window(acct, m, b, tmp, depth + 1)
    return rows


def seed_file(path: str) -> list:
    rows = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            d = json.loads(line)
            if "deal_id" in d:  # tolerate header/metadata lines
                rows.append(d)
    if not rows:
        raise PullError(f"seed file {path} yielded 0 deals")
    return rows


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--accounts", default="",
                   help="comma-separated account ids; empty when only seeding")
    p.add_argument("--window-hours", type=float, default=12.0)
    p.add_argument("--lookback-hours", type=float, default=24.0,
                   help="pull from watermark minus this overlap (re-pulls are free: dedupe by deal_id)")
    p.add_argument("--data-dir", default=os.path.join(REPO, "data", "deals"))
    p.add_argument("--ledger", default=os.path.join(REPO, "data", "rsi_v2", "live", "tft_trade_v1.jsonl"))
    p.add_argument("--to", default=None, help="ISO-UTC pull end (default: now)")
    p.add_argument("--allow-empty", action="store_true")
    p.add_argument("--seed", action="append", default=[],
                   help="PATH:ACCOUNT one-time seed import (no broker call); repeatable")
    p.add_argument("--dry-run", action="store_true", help="plan + watermark only, no pulls")
    ns = p.parse_args(argv)
    os.makedirs(ns.data_dir, exist_ok=True)
    ledger = ns.ledger if os.path.exists(ns.ledger) else None
    store = DealStore(ns.data_dir, ledger_path=ledger)
    accounts = [int(a) for a in ns.accounts.split(",") if a.strip()]

    # ---- one-time seed import -----------------------------------------
    for spec in ns.seed:
        path, _, acct = spec.rpartition(":")
        rows = seed_file(path)
        if ns.dry_run:
            # --dry-run: plan only — zero appends, zero watermark writes
            print(f"DRY-RUN SEED {path} acct={acct}: would append up to {len(rows)} rows "
                  f"(dedupe may reduce), would advance watermark if later (no writes)")
            continue
        n = store.append_deals(int(acct), rows)
        last = max(r["executed_ms"] for r in rows)
        prev_wm = store.get_watermark(int(acct))
        if last > prev_wm:
            store.set_watermark(int(acct), last, len(store.load_deals(int(acct))))
        print(f"SEED {path} acct={acct}: {len(rows)} rows, {n} new appended, "
              f"store now {len(store.load_deals(int(acct)))} deals")

    if ns.dry_run:
        for acct in accounts:
            wm = store.get_watermark(acct)
            print(f"DRY-RUN acct={acct} watermark={wm} ({datetime.fromtimestamp(wm / 1000, timezone.utc):%Y-%m-%dT%H:%M:%SZ})"
                  if wm else f"DRY-RUN acct={acct} watermark=0 (fresh store)")
        return 0

    if not ns.seed and not accounts:
        print("nothing to do: pass --accounts and/or --seed", file=sys.stderr)
        return 2

    # ---- live pulls ----------------------------------------------------
    end = parse_iso(ns.to) if ns.to else datetime.now(timezone.utc)
    rc = 0
    for acct in accounts:
        existing = store.load_deals(acct)
        wm = store.get_watermark(acct)
        start = datetime.fromtimestamp(wm / 1000, timezone.utc) - timedelta(hours=ns.lookback_hours) if wm \
            else end - timedelta(hours=ns.lookback_hours)
        with tempfile.TemporaryDirectory() as tmp:
            try:
                rows = window(acct, start, end, tmp)
            except PullError as e:
                print(f"FAIL acct={acct}: {e}", file=sys.stderr)
                rc = getattr(e, "exit_code", 3)  # 3 pull error, 4 clipped-at-depth
                continue
        if not rows:
            if ns.allow_empty:
                print(f"EMPTY acct={acct} {start:%Y-%m-%dT%H:%M}Z -> {end:%Y-%m-%dT%H:%M}Z (allowed)")
            else:
                print(f"FAIL acct={acct}: empty pull over "
                      f"{start:%Y-%m-%dT%H:%M}Z -> {end:%Y-%m-%dT%H:%M}Z (use --allow-empty to permit)",
                      file=sys.stderr)
                rc = 5
            continue
        n = store.append_deals(acct, rows)
        total = len(store.load_deals(acct))
        if any("executed_ms" not in r for r in rows):
            print(f"FAIL acct={acct}: pulled rows missing executed_ms", file=sys.stderr)
            rc = 3
            continue
        last_ms = max(r["executed_ms"] for r in rows)
        if last_ms > store.get_watermark(acct):
            store.set_watermark(acct, last_ms, total)
        print(f"OK acct={acct} {start:%Y-%m-%dT%H:%M}Z -> {end:%Y-%m-%dT%H:%M}Z: "
              f"{len(rows)} pulled, {n} new appended, store now {total} deals "
              f"(unlinked positions: "
              f"{sum(1 for p in store.positions(acct) if p['link_status'] == 'unlinked')})")
    return rc


if __name__ == "__main__":
    sys.exit(main())
