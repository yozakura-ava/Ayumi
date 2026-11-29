#!/usr/bin/env python3
"""Daily broker-bar updater for market_bars (TimescaleDB).

Card 2b270de6-3eb1-46bd-aef4-ddf80d6ad6e3 (sprint 2026-10-26-ayumi-running-state
phase 1). Reuses the cTrader ingestion path from
scripts/backfill_bars_to_timescaledb.py unchanged -- broker bars only for bar
refresh (Owner ruling 2026-10-26); Dukascopy is reserved for tick data and is
ONLY the manual deep-history fallback (see docs/runbooks/data-pipeline.md).

What it does, per run:
  1. UPDATE  -- for each symbol x timeframe, resume from the latest stored bar
     and upsert new bars (PK symbol,timeframe,broker,open_time; ON CONFLICT DO
     NOTHING => idempotent, append-only).
  2. GATE    -- freshness check: max(open_time) per combo must be within
     --max-age-hours (default 48). On breach: fail-loud JSONL alert to
     data/ops/market_bars_freshness_alerts.jsonl (same ops-alert contract as
     the workspace ayumi_watchdog alerts, card 88295aa0 fail-loud lineage) and
     exit code 2.
  3. EXPORT  -- node delivery: recent bars are also written as compact CSV to
     data/exports/market_bars/<SYMBOL>_<TF>_recent.csv (atomic tmp+rename).
     Decision (council amendment on card 2b270de6): direct TimescaleDB access
     from ava-worker-local is NOT assumed (phase-0 reachability card 7c3e72bd
     was not found on the board, so no pass evidence exists); the CSV export
     is the node-delivery contract. The node fetches these files via
     file.fetch over the tailnet; see the runbook section in
     docs/runbooks/data-pipeline.md.

Usage:
    python scripts/update_market_bars.py                    # update+gate+export
    python scripts/update_market_bars.py --gate-only        # freshness check only
    python scripts/update_market_bars.py --symbols XAUUSD   # single symbol
Exit codes: 0 ok | 1 error | 2 freshness gate failed
"""

import argparse
import csv
import json
import logging
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("update_market_bars")

# XAUUSD first (owner priority), then the remaining tracked FX pairs.
DEFAULT_SYMBOLS = ["XAUUSD", "GBPUSD", "USDJPY", "EURUSD"]
DEFAULT_PERIODS = ["M1", "M5", "M15", "M30", "H1"]
DEFAULT_MAX_AGE_HOURS = 48.0
BROKER = "ctrader"  # keep in sync with backfill_bars_to_timescaledb.BROKER

OPS_ALERTS_FILE = PROJECT_ROOT / "data" / "ops" / "market_bars_freshness_alerts.jsonl"
DEFAULT_EXPORT_DIR = PROJECT_ROOT / "data" / "exports" / "market_bars"
EXPORT_DAYS = 7


def staleness_hours(latest: datetime | None, now: datetime) -> float | None:
    """Hours since the latest bar, or None when no bars exist at all."""
    if latest is None:
        return None
    if latest.tzinfo is None:
        latest = latest.replace(tzinfo=timezone.utc)
    return (now - latest).total_seconds() / 3600.0


def detect_stale(
    latest_map: dict[tuple[str, str], datetime | None],
    now: datetime,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
) -> list[tuple[str, str, float | None]]:
    """Return (symbol, timeframe, staleness_hours) for every combo breaching
    the freshness gate. Pure function -- trivially testable."""
    stale = []
    for (symbol, timeframe), latest in sorted(latest_map.items()):
        age = staleness_hours(latest, now)
        if age is None or age > max_age_hours:
            stale.append((symbol, timeframe, age))
    return stale


def fetch_latest_map(conn, symbols: list[str], periods: list[str]) -> dict[tuple[str, str], datetime | None]:
    """max(open_time) per (symbol, timeframe) for the broker partition."""
    latest: dict[tuple[str, str], datetime | None] = {}
    with conn.cursor() as cur:
        cur.execute("SET statement_timeout='30s'")
        for symbol in symbols:
            for timeframe in periods:
                cur.execute(
                    """
                    SELECT MAX(open_time) FROM market_bars
                    WHERE symbol = %s AND timeframe = %s AND broker = %s
                    """,
                    (symbol, timeframe, BROKER),
                )
                row = cur.fetchone()
                latest[(symbol, timeframe)] = row[0] if row else None
    return latest


def write_freshness_alert(
    stale: list[tuple[str, str, float | None]],
    alerts_path: Path = OPS_ALERTS_FILE,
    now: datetime | None = None,
) -> Path:
    """Fail-loud alert via the ops JSONL contract (card 88295aa0 lineage:
    alerts are append-only JSONL under data/ops/, keyed on positive evidence)."""
    now = now or datetime.now(timezone.utc)
    alerts_path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": now.isoformat(),
        "source": "update_market_bars",
        "severity": "HIGH",
        "category": "market_bars_freshness_breach",
        "max_age_hours": DEFAULT_MAX_AGE_HOURS,
        "stale": [
            {"symbol": s, "timeframe": tf, "staleness_hours": (round(h, 2) if h is not None else None)}
            for s, tf, h in stale
        ],
    }
    with alerts_path.open("a") as f:
        f.write(json.dumps(entry) + "\n")
    logger.critical("FRESHNESS GATE FAILED: %s (alert -> %s)", entry["stale"], alerts_path)
    return alerts_path


def update_bars(symbols: list[str], periods: list[str]) -> dict[tuple[str, str], int]:
    """Pull new bars via the existing cTrader backfill ingestion path.
    Returns bars-fetched count per combo (upserts are ON CONFLICT DO NOTHING)."""
    # Imported lazily: pulls psycopg2 + the cTrader Twisted client.
    from backfill_bars_to_timescaledb import (  # noqa: PLC0415
        SYMBOL_MAP,
        backfill_symbol_period,
        get_db_conn,
    )

    from dotenv import load_dotenv  # noqa: PLC0415

    # .env is gitignored, so linked worktrees under .worktrees/ don't have it;
    # fall back to the main checkout's .env (same creds, same broker account).
    env_file = PROJECT_ROOT / ".env"
    if not env_file.exists():
        env_file = PROJECT_ROOT.parent.parent / ".env"
    load_dotenv(env_file)

    from adapters.ctrader.credential_store import CredentialStore  # noqa: PLC0415
    from adapters.ctrader.credentials import CredentialError  # noqa: PLC0415
    from adapters.ctrader.open_api_client import CTraderOpenApiClient  # noqa: PLC0415
    from ctrader_broker.config import default_root  # noqa: PLC0415

    # Credentials come from the canonical store (RULE #2) — env vars are a
    # legacy bootstrap surface and are never read here (card a41a7329). The
    # store anchors to the canonical broker root (AYUMI_BROKER_ROOT override,
    # else /home/<user>/projects/Ayumi) — the same store the broker reads.
    # Missing/empty store fails loudly — no silent empty-value fallthrough.
    store = CredentialStore(env_path=str(default_root() / ".env"))
    try:
        creds = store.get()
    except (RuntimeError, CredentialError) as exc:
        raise SystemExit(
            f"cTrader credentials unavailable (credential store load failed): {exc}"
        )
    _missing = [
        name
        for name in ("client_id", "client_secret", "access_token")
        if not getattr(creds, name)
    ]
    if _missing or not creds.account_id:
        raise SystemExit(
            f"cTrader credential store incomplete: missing {', '.join(_missing or ['account_id'])}"
        )

    client = CTraderOpenApiClient(
        client_id=creds.client_id,
        client_secret=creds.client_secret,
        access_token=creds.access_token,
        account_id=creds.account_id,
    )
    logger.info("Connecting to cTrader Open API...")
    client.connect()

    conn = get_db_conn()
    fetched: dict[tuple[str, str], int] = {}
    try:
        for symbol in symbols:
            if symbol not in SYMBOL_MAP:
                raise SystemExit(f"Unknown symbol: {symbol}. Known: {sorted(SYMBOL_MAP)}")
            for period in periods:
                logger.info("Updating %s/%s", symbol, period)
                fetched[(symbol, period)] = backfill_symbol_period(
                    client, conn, symbol, SYMBOL_MAP[symbol], period, lookback_days=10
                )
    finally:
        conn.close()
        client.disconnect()
    return fetched


def export_recent_csv(
    conn,
    symbols: list[str],
    periods: list[str],
    out_dir: Path = DEFAULT_EXPORT_DIR,
    days: int = EXPORT_DAYS,
) -> list[Path]:
    """Node delivery: compact CSV of the last `days` days per combo
    (council amendment on card 2b270de6 -- the export is the contract the
    worker node consumes via file.fetch; direct node->DB is not assumed)."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    with conn.cursor() as cur:
        for symbol in symbols:
            for timeframe in periods:
                cur.execute(
                    """
                    SELECT open_time, open_price, high_price, low_price,
                           close_price, volume
                    FROM market_bars
                    WHERE symbol = %s AND timeframe = %s AND broker = %s
                      AND open_time >= %s
                    ORDER BY open_time
                    """,
                    (symbol, timeframe, BROKER, cutoff),
                )
                rows = cur.fetchall()
                target = out_dir / f"{symbol}_{timeframe}_recent.csv"
                fd, tmp_name = tempfile.mkstemp(dir=out_dir, suffix=".tmp")
                try:
                    with os.fdopen(fd, "w", newline="") as f:
                        w = csv.writer(f)
                        w.writerow(["open_time", "open", "high", "low", "close", "volume"])
                        w.writerows(rows)
                    os.replace(tmp_name, target)
                    os.chmod(target, 0o644)  # cron runs as <user>; keep readable
                finally:
                    if os.path.exists(tmp_name):
                        os.unlink(tmp_name)
                written.append(target)
                logger.info("Exported %s (%d rows)", target, len(rows))
    return written


def main() -> int:
    parser = argparse.ArgumentParser(description="Daily market_bars updater + freshness gate")
    parser.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    parser.add_argument("--periods", default=",".join(DEFAULT_PERIODS))
    parser.add_argument("--max-age-hours", type=float, default=DEFAULT_MAX_AGE_HOURS)
    parser.add_argument("--gate-only", action="store_true", help="Skip API update; run gate + export")
    parser.add_argument("--skip-export", action="store_true")
    parser.add_argument("--export-dir", default=str(DEFAULT_EXPORT_DIR))
    args = parser.parse_args()

    symbols = [s.strip().upper() for s in args.symbols.split(",")]
    periods = [p.strip().upper() for p in args.periods.split(",")]

    from backfill_bars_to_timescaledb import PERIOD_SECONDS, get_db_conn  # noqa: PLC0415

    for p in periods:
        if p not in PERIOD_SECONDS:
            raise SystemExit(f"Unknown period: {p}. Known: {sorted(PERIOD_SECONDS)}")

    if not args.gate_only:
        fetched = update_bars(symbols, periods)
        total = sum(fetched.values())
        logger.info("Update complete: %d bars fetched across %d combos", total, len(fetched))

    conn = get_db_conn()
    try:
        now = datetime.now(timezone.utc)
        latest_map = fetch_latest_map(conn, symbols, periods)
        stale = detect_stale(latest_map, now, args.max_age_hours)

        if not args.skip_export:
            export_recent_csv(conn, symbols, periods, Path(args.export_dir))

        for (symbol, timeframe), latest in sorted(latest_map.items()):
            logger.info("GATE %s/%s latest=%s", symbol, timeframe, latest)
    finally:
        conn.close()

    if stale:
        write_freshness_alert(stale)
        return 2
    logger.info("FRESHNESS GATE PASSED: all %d combos within %.0fh", len(latest_map), args.max_age_hours)
    return 0


if __name__ == "__main__":
    _code = main()
    # The cTrader client's Twisted reactor runs a NON-daemon thread that does
    # not always exit on disconnect() -- observed live (card 2b270de6): all
    # work completes, exports written, process futex-waits forever. Hard-exit
    # after flushing; cron captures the exit code either way.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(_code)
