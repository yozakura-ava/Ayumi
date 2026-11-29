#!/usr/bin/env python3
"""Backfill historical bars from cTrader Open API into TimescaleDB.

Usage:
    source .venv/bin/activate
    python scripts/backfill_bars_to_timescaledb.py [--symbols GBPUSD,USDJPY] [--periods M1,M5,...] [--lookback-days 365]
    python scripts/backfill_bars_to_timescaledb.py --symbols XAUUSD --periods H1,M15,M5 --backfill-start 2024-10-01

Iterates symbol × period combinations, fetches bars in chunks (max 5000 per request),
and upserts into market_bars hypertable. Skips already-fetched ranges using the
latest bar timestamp per (symbol, timeframe, broker) in the DB.
"""

import argparse
import csv
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg2
from psycopg2.extras import execute_values

# Ensure project root is on path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src" / "forex_bot"))

from adapters.ctrader.open_api_client import CTraderOpenApiClient

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("backfill")

# ── Configuration ──────────────────────────────────────────────────────────────

SYMBOL_MAP = {
    "GBPUSD": 2,
    "USDJPY": 4,
    "EURUSD": 1,
    "XAUUSD": 41,  # verified 2026-10-24 via SymbolsListReq (card 7fc94c6b)
}

PERIOD_SECONDS = {
    "M1": 60,
    "M5": 300,
    "M15": 900,
    "M30": 1800,
    "H1": 3600,
    "H4": 14400,
    "D1": 86400,
    "W1": 604800,
}

MAX_BARS_PER_REQUEST = 5001  # conservative; API max is 5760
REQUEST_DELAY_SECONDS = 2.0  # rate limit buffer between API calls (2s to avoid 429s)
BROKER = "ctrader"
DEFAULT_LOOKBACK_DAYS = 365


def get_db_conn() -> psycopg2.extensions.connection:
    """Connect to TimescaleDB.

    DSN resolution (card e311c209-37b2-4359-86d8-0533cc1d65a5 ITEM B):
    1. $AYUMI_DATABASE_URL environment variable
    2. /etc/credstore/AYUMI_DATABASE_URL file (must be mode 600)
    No hardcoded DSN -- credentials never live in source.
    """
    dsn = os.getenv("AYUMI_DATABASE_URL")
    if not dsn:
        cred = Path("/etc/credstore/AYUMI_DATABASE_URL")
        if cred.exists():
            mode = cred.stat().st_mode & 0o777
            if mode != 0o600:
                raise RuntimeError(
                    f"{cred} must be mode 600, got {oct(mode)} -- refusing to read"
                )
            dsn = cred.read_text().strip()
    if not dsn:
        raise RuntimeError(
            "No TimescaleDB DSN: set $AYUMI_DATABASE_URL or create "
            "/etc/credstore/AYUMI_DATABASE_URL (mode 600)"
        )
    return psycopg2.connect(dsn)


def get_latest_bar_ts(conn, symbol: str, timeframe: str) -> datetime | None:
    """Return the latest open_time for a given symbol/timeframe/broker."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT MAX(open_time) FROM market_bars
            WHERE symbol = %s AND timeframe = %s AND broker = %s
            """,
            (symbol, timeframe, BROKER),
        )
        row = cur.fetchone()
        return row[0] if row and row[0] else None


def resolve_backfill_start(
    latest: datetime | None,
    force_start: datetime | None,
    lookback_days: int,
    now: datetime,
) -> tuple[datetime, str]:
    """Resolve the earliest bar timestamp to fetch (card a0165343 AC1).

    Returns ``(from_dt, mode)`` where mode is one of:

    * ``"force_start"`` -- deep-history mode: fetch backward from now down to
      ``force_start`` even when bars already exist. The overlap with stored
      bars is re-fetched idempotently (``ON CONFLICT DO NOTHING`` keeps
      existing rows untouched); only NEW earlier bars are inserted.
    * ``"resume"``      -- default: extend forward from the latest stored bar
      (the daily-updater path; ``lookback_days`` is ignored when data exists).
    * ``"lookback"``    -- empty range: start from ``now - lookback_days``.
    """
    if force_start is not None:
        return force_start, "force_start"
    if latest is not None:
        return latest, "resume"
    return now - timedelta(days=lookback_days), "lookback"


def upsert_bars(conn, symbol: str, timeframe: str, bars: list[dict]) -> int:
    """Upsert bars into market_bars. Returns count of rows attempted."""
    if not bars:
        return 0

    values = []
    for b in bars:
        values.append(
            (
                symbol,
                timeframe,
                BROKER,
                b["timestamp"],  # datetime
                b["close_time"],  # datetime
                b["open"],
                b["high"],
                b["low"],
                b["close"],
                b.get("volume", 0),
            )
        )

    sql = """
        INSERT INTO market_bars
            (symbol, timeframe, broker, open_time, close_time,
             open_price, high_price, low_price, close_price, volume)
        VALUES %s
        ON CONFLICT (symbol, timeframe, broker, open_time) DO NOTHING
    """
    with conn.cursor() as cur:
        execute_values(cur, sql, values, fetch=False)
    conn.commit()
    return len(values)


def write_bars_csv(path: Path, bars: list[dict]) -> int:
    """Write bars to a legacy-format CSV (Date,Open,High,Low,Close,Volume).

    Same column contract as the market_bars export consumed by CsvDataLoader
    (card a0165343 AC4: --to-csv bulk path for hosts without DB access).
    Rows are sorted ascending by open time.
    """
    ordered = sorted(bars, key=lambda b: b["timestamp"])
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Date", "Open", "High", "Low", "Close", "Volume"])
        for b in ordered:
            ts = b["timestamp"]
            if ts.tzinfo is not None:
                ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
            w.writerow(
                [
                    ts.strftime("%Y-%m-%d %H:%M:%S"),
                    b["open"],
                    b["high"],
                    b["low"],
                    b["close"],
                    b.get("volume", 0),
                ]
            )
    tmp.replace(path)
    return len(ordered)


def backfill_symbol_period(
    client: CTraderOpenApiClient,
    conn,
    symbol: str,
    symbol_id: int,
    period: str,
    lookback_days: int,
    force_start: datetime | None = None,
    csv_dir: Path | None = None,
) -> int:
    """Backfill one symbol × period combination. Returns total bars inserted.

    Pagination strategy: BACKWARD from present to lookback_start.
    The cTrader API returns the most recent N bars in a [from_ts, to_ts] window.
    So we start at the present and work backwards by moving to_ts to just before
    the earliest bar in each chunk.
    """
    period_secs = PERIOD_SECONDS[period]
    period_ms = period_secs * 1000
    total_inserted = 0
    total_fetched = 0
    csv_accum: list[dict] = []

    # Determine the lookback start (earliest data we want)
    latest = None if csv_dir is not None else get_latest_bar_ts(conn, symbol, period)
    from_dt, mode = resolve_backfill_start(latest, force_start, lookback_days, datetime.now(timezone.utc))
    from_ts = int(from_dt.timestamp() * 1000)
    if mode == "resume":
        logger.info(f"  Resuming from {from_dt.isoformat()}")
    elif mode == "force_start":
        logger.info(
            f"  FORCED deep-history start {from_dt.isoformat()} "
            "(existing rows kept; overlap re-fetch is idempotent)"
        )
    else:
        logger.info(f"  Starting from {from_dt.isoformat()} ({lookback_days}d lookback)")

    cursor_end = int(datetime.now(timezone.utc).timestamp() * 1000)
    iteration = 0
    MAX_RETRIES = 5
    retry_delays = [10, 20, 40, 80, 160]  # exponential backoff in seconds

    # Fetch in chunks, paginating BACKWARDS
    while cursor_end > from_ts:
        iteration += 1
        raw_bars = None
        for retry in range(MAX_RETRIES):
            try:
                raw_bars = client.get_trendbars(
                    symbol_id=symbol_id,
                    period=period,
                    from_ts=from_ts,
                    to_ts=cursor_end,
                    max_bars=MAX_BARS_PER_REQUEST,
                )
                break  # success
            except Exception as e:
                err_str = str(e).lower()
                if "rate" in err_str or "429" in err_str or "limit" in err_str or "blocked" in err_str:
                    wait = retry_delays[retry] if retry < len(retry_delays) else 160
                    logger.warning(f"  Rate limited, retry {retry + 1}/{MAX_RETRIES}, waiting {wait}s...")
                    time.sleep(wait)
                    continue
                logger.error(f"  API error: {e}")
                break
        else:
            logger.error("  Max retries exceeded, skipping this chunk")
            break

        if raw_bars is None:
            break

        if not raw_bars:
            logger.info("  No bars returned — gap or end of data")
            break

        # Convert timestamps from ms (int) to datetime objects
        bars = []
        for b in raw_bars:
            ts_ms = b["timestamp"]
            if isinstance(ts_ms, (int, float)):
                ts_dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
            else:
                ts_dt = ts_ms
            bars.append(
                {
                    "timestamp": ts_dt,
                    "close_time": ts_dt + timedelta(seconds=period_secs),
                    "open": b["open"],
                    "high": b["high"],
                    "low": b["low"],
                    "close": b["close"],
                    "volume": b.get("volume", 0),
                }
            )

        # Sort bars ascending by timestamp (earliest first)
        bars.sort(key=lambda b: b["timestamp"])

        if csv_dir is not None:
            csv_accum.extend(bars)
            total_inserted += len(bars)
            total_fetched += len(bars)
        else:
            count = upsert_bars(conn, symbol, period, bars)
            total_inserted += count
            total_fetched += len(bars)

            # Log actual insert count
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*) FROM market_bars WHERE symbol = %s AND timeframe = %s AND broker = %s AND open_time >= %s",  # noqa: E501
                    (symbol, period, BROKER, bars[0]["timestamp"]),
                )
                actual_count = cur.fetchone()[0]

        # Move cursor backwards: set cursor_end to just before the earliest bar
        earliest_bar_ts = bars[0]["timestamp"]
        new_cursor_end = int(earliest_bar_ts.timestamp() * 1000) - period_ms

        # No hasMore field on TrendbarsRes — use cursor movement as pagination signal
        # The API consistently returns (count - 1) bars, so len-based threshold is unreliable.
        # Rely on: (1) empty response, (2) cursor not moving backwards, or (3) past lookback start.
        if new_cursor_end <= from_ts:
            logger.info("  Reached lookback start — done")
            break
        if new_cursor_end >= cursor_end:
            logger.info(f"  Cursor didn't move backwards (got {len(bars)} bars) — all data fetched")
            break
        cursor_end = new_cursor_end

        logger.info(
            f"  Chunk {iteration}: {len(bars)} bars"
            + ("" if csv_dir is not None else f" (actual in DB: {actual_count})")
            + f", earliest={earliest_bar_ts.strftime('%Y-%m-%d %H:%M')}, "
            f"total: {total_fetched}"
        )

        time.sleep(REQUEST_DELAY_SECONDS)

    if csv_dir is not None:
        out = csv_dir / f"{symbol}_{period}_full.csv"
        total_inserted = write_bars_csv(out, csv_accum)
        logger.info(f"  wrote {out} rows={total_inserted}")

    logger.info(f"  ✅ {symbol}/{period}: {total_fetched} fetched, ~{total_inserted} inserted")
    return total_inserted


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Backfill historical bars into TimescaleDB")
    parser.add_argument(
        "--symbols",
        default="GBPUSD,USDJPY",
        help="Comma-separated symbols (default: GBPUSD,USDJPY)",
    )
    parser.add_argument(
        "--periods",
        default="M1,M5,M15,M30,H1,H4,D1,W1",
        help="Comma-separated periods (default: M1,M5,M15,M30,H1,H4,D1,W1)",
    )
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=DEFAULT_LOOKBACK_DAYS,
        help=f"Days of history to fetch (default: {DEFAULT_LOOKBACK_DAYS})",
    )
    parser.add_argument(
        "--backfill-start",
        type=str,
        default=None,
        help=(
            "Force a deep-history start (YYYY-MM-DD, UTC): fetch backward from now "
            "to this date even when bars already exist (card a0165343 AC1). "
            "Default: resume forward from the latest stored bar."
        ),
    )
    parser.add_argument(
        "--to-csv",
        type=str,
        default=None,
        metavar="DIR",
        help=(
            "Fetch-only mode: write the bars to <DIR>/<SYMBOL>_<PERIOD>_full.csv "
            "(legacy column format) instead of TimescaleDB -- for hosts without "
            "DB access, e.g. the worker node (card a0165343 AC4)."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Connect to API but don't write to DB",
    )
    return parser


def main():
    args = _build_parser().parse_args()

    symbols = [s.strip().upper() for s in args.symbols.split(",")]
    periods = [p.strip().upper() for p in args.periods.split(",")]

    # Validate
    for sym in symbols:
        if sym not in SYMBOL_MAP:
            logger.error(f"Unknown symbol: {sym}. Known: {list(SYMBOL_MAP.keys())}")
            sys.exit(1)
    for p in periods:
        if p not in PERIOD_SECONDS:
            logger.error(f"Unknown period: {p}. Known: {list(PERIOD_SECONDS.keys())}")
            sys.exit(1)

    force_start: datetime | None = None
    if args.backfill_start:
        try:
            force_start = datetime.strptime(args.backfill_start, "%Y-%m-%d").replace(
                tzinfo=timezone.utc
            )
        except ValueError as e:
            logger.error(f"Invalid --backfill-start {args.backfill_start!r}: {e} (expected YYYY-MM-DD)")
            sys.exit(1)
        if force_start >= datetime.now(timezone.utc):
            logger.error("--backfill-start must be in the past")
            sys.exit(1)

    logger.info(f"Backfill: {len(symbols)} symbols × {len(periods)} periods = {len(symbols) * len(periods)} combos")
    logger.info(f"Symbols: {symbols}")
    logger.info(f"Periods: {periods}")
    logger.info(f"Lookback: {args.lookback_days} days")
    if force_start is not None:
        logger.info(f"Deep-history mode: forcing start {force_start.date().isoformat()} (lookback ignored)")
    logger.info(f"{'DRY RUN — no writes' if args.dry_run else 'LIVE — writing to TimescaleDB'}")

    csv_dir: Path | None = None
    if args.to_csv:
        csv_dir = Path(args.to_csv)
        csv_dir.mkdir(parents=True, exist_ok=True)
        logger.info(f"CSV mode: writing bars under {csv_dir} (no DB access needed)")

    # Load .env from project root
    from dotenv import load_dotenv

    load_dotenv(PROJECT_ROOT / ".env")

    # Credentials come from the canonical store (RULE #2) — env vars are a
    # legacy bootstrap surface and are never read here (card a41a7329). The
    # store anchors to the canonical broker root (AYUMI_BROKER_ROOT override,
    # else /home/<user>/projects/Ayumi) — the same store the broker reads.
    # Missing/empty store fails loudly — no silent empty-value fallthrough.
    from adapters.ctrader.credential_store import CredentialStore  # noqa: PLC0415
    from adapters.ctrader.credentials import CredentialError  # noqa: PLC0415
    from ctrader_broker.config import default_root  # noqa: PLC0415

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

    # Connect to cTrader
    client = CTraderOpenApiClient(
        client_id=creds.client_id,
        client_secret=creds.client_secret,
        access_token=creds.access_token,
        account_id=creds.account_id,
    )
    logger.info("Connecting to cTrader Open API...")
    client.connect()
    logger.info("Connected to cTrader ✅")

    # Connect to TimescaleDB (skipped in --to-csv mode)
    conn = None if csv_dir is not None else get_db_conn()
    if conn is not None:
        logger.info("Connected to TimescaleDB ✅")

    grand_total = 0
    combos = len(symbols) * len(periods)
    completed = 0

    for symbol in symbols:
        symbol_id = SYMBOL_MAP[symbol]
        for period in periods:
            completed += 1
            logger.info(f"\n[{completed}/{combos}] {symbol}/{period}")
            try:
                if not args.dry_run:
                    count = backfill_symbol_period(
                        client,
                        conn,
                        symbol,
                        symbol_id,
                        period,
                        args.lookback_days,
                        force_start=force_start,
                        csv_dir=csv_dir,
                    )
                    grand_total += count
                else:
                    logger.info("  (dry run — skipping)")
            except Exception as e:
                logger.error(f"  ❌ Failed: {e}")
                if conn is not None:
                    conn.rollback()
                continue

    if conn is not None:
        conn.close()
    client.disconnect()
    logger.info(f"\n🏁 Done. Total bars inserted: {grand_total}")


if __name__ == "__main__":
    main()
