"""Historical data backfill system for cTrader symbols.

Card b9da7de3 (single-connection rule): this module no longer opens its
own cTrader connection. Historical data comes from an injected
history_fetch(symbol, start, end) transport (the collector's shared
connection contract) or falls back to existing CSV files. A runtime
guard refuses to run while a live collector owns the shared feed.
"""

import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING
from pathlib import Path

import pandas as pd

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from adapters.ctrader.symbol_discovery import SymbolInfo

VALID_TIMEFRAMES = {"M1", "M5", "M15", "M30", "H1", "H4", "D1"}

# Hermetic test seam (card 14fea817, child A).
#
# The live collector daemon runs on the build host, so the /proc scan in
# ``ensure_no_live_collector`` always sees it. Unit tests that exercise the
# backfill code paths therefore need a documented way to run on such a host.
#
# AYUMI_TEST_HERMETIC=1 relaxes ONLY the *other-process* live-collector
# detection (the /proc scan). The in-process check (AYUMI_COLLECTOR=1 in
# THIS process) stays fail-closed in every mode — a process that IS the
# collector must never run the legacy backfill. With the flag unset the
# default stays fully fail-closed, exactly as before.
HERMETIC_ENV_FLAG = "AYUMI_TEST_HERMETIC"

TIMEFRAME_SECONDS = {
    "M1": 60,
    "M5": 300,
    "M15": 900,
    "M30": 1800,
    "H1": 3600,
    "H4": 14400,
    "D1": 86400,
}


class CollectorLiveError(RuntimeError):
    """Raised when legacy backfill would run alongside a live collector."""


def hermetic_mode_enabled() -> bool:
    """True when the hermetic test seam (AYUMI_TEST_HERMETIC=1) is active.

    The seam exists so unit tests can run on a host where the live collector
    daemon is running. It relaxes only the other-process detection in
    ``ensure_no_live_collector``; the in-process guard stays fail-closed.
    """
    return os.environ.get(HERMETIC_ENV_FLAG, "0") == "1"


def live_collector_pids() -> list[int]:
    """PIDs of other same-uid processes running with AYUMI_COLLECTOR=1.

    Best-effort /proc environ scan; this process is excluded. Extracted from
    ``ensure_no_live_collector`` so tests can patch the detection instead of
    depending on the host's live process table (hermetic seam).
    """
    mypid = os.getpid()
    found: list[int] = []
    proc = Path("/proc")
    try:
        entries = list(proc.iterdir())
    except OSError:
        return found
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == mypid:
            continue
        try:
            env = (entry / "environ").read_bytes()
        except (OSError, PermissionError):
            continue
        if b"AYUMI_COLLECTOR=1" in env.split(b"\x00"):
            found.append(pid)
    return found


def ensure_no_live_collector() -> None:
    """Refuse to run while a live collector owns the shared cTrader feed.

    Single-connection rule (card b9da7de3): the collector (AYUMI_COLLECTOR=1)
    is the only cTrader connection owner. Detects an in-process collector via
    the environment and other live same-uid processes via /proc environ scan
    (best effort; self is excluded).

    Hermetic seam (card 14fea817 child A): with AYUMI_TEST_HERMETIC=1 the
    other-process /proc scan is skipped so tests can run on a host that runs
    the live collector daemon. The in-process check below is NOT relaxed —
    a process that is itself the collector must always refuse.
    """
    if os.environ.get("AYUMI_COLLECTOR", "0") == "1":
        raise CollectorLiveError(
            "legacy backfill refused: AYUMI_COLLECTOR=1 in this process "
            "(collector owns the shared cTrader feed)"
        )

    if hermetic_mode_enabled():
        logger.info(
            "hermetic seam active (%s=1): skipping other-process live-collector "
            "detection (in-process guard still enforced)",
            HERMETIC_ENV_FLAG,
        )
        return

    pids = live_collector_pids()
    if pids:
        raise CollectorLiveError(
            f"legacy backfill refused: pid {pids[0]} runs with AYUMI_COLLECTOR=1 "
            "(live collector owns the shared cTrader feed)"
        )


class HistoricalDataBackfill:
    """Backfill historical bar data from cTrader for discovered symbols.

    Primary: ticks from the injected history_fetch transport (shared
    collector connection), aggregated into bars here.
    Fallback: existing CSV files for gap-filling when live data is unavailable.
    """

    def __init__(self, history_fetch=None, data_dir: str = "data/forex/historical"):
        # history_fetch(symbol, start_dt, end_dt) -> [{"ts", "bid", "ask", ...}]
        # Same contract as the collector's injected transport. This module never
        # opens its own connection: without an injected transport we fall back
        # to existing CSV files only.
        self._history_fetch = history_fetch
        self._data_dir = Path(data_dir)

    def close(self):
        """No-op: this module owns no connection (kept for call-site compat)."""
        return None


    def backfill_symbol(
        self,
        symbol: str,
        timeframe: str = "H1",
        start_date: str | None = None,
        end_date: str | None = None,
        symbol_id: int | None = None,
    ) -> pd.DataFrame:
        """Backfill historical data for a symbol/timeframe.

        Args:
            symbol: e.g. "EUR/USD"
            timeframe: "M1", "M5", "M15", "M30", "H1", "H4", "D1"
            start_date: ISO date string (default: 6 months ago)
            end_date: ISO date string (default: now)
            symbol_id: cTrader numeric symbol ID (required for Open API)

        Returns:
            DataFrame with columns: timestamp, open, high, low, close, volume
        """
        if timeframe not in VALID_TIMEFRAMES:
            raise ValueError(f"Invalid timeframe '{timeframe}'. Must be one of {VALID_TIMEFRAMES}")

        ensure_no_live_collector()

        now = datetime.now(timezone.utc)
        end_dt = datetime.fromisoformat(end_date) if end_date else now
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=timezone.utc)
        start_dt = datetime.fromisoformat(start_date) if start_date else end_dt - timedelta(days=180)
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=timezone.utc)

        df = pd.DataFrame()

        # Shared transport backfill (no symbol_id needed: the injected
        # history_fetch transport is keyed by symbol name).
        df = self._backfill_via_history_fetch(symbol, symbol_id, timeframe, start_dt, end_dt)

        if df.empty:
            # Fallback: load existing CSV
            df = self._load_existing_csv(symbol, timeframe, start_dt, end_dt)

        if df.empty:
            logger.warning(f"No historical data available for {symbol} {timeframe}")
            return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])

        # Filter to requested range
        df["timestamp"] = pd.to_datetime(df["timestamp"])
        df = df[(df["timestamp"] >= start_dt) & (df["timestamp"] <= end_dt)]
        df = df.drop_duplicates(subset=["timestamp"]).sort_values("timestamp").reset_index(drop=True)

        return df

    def backfill_multiple(
        self,
        symbols: list[str] | dict[str, int],
        timeframe: str = "H1",
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> dict[str, str]:
        """Backfill multiple symbols. Returns {symbol: output_path}.

        Args:
            symbols: list of symbol names (e.g. ["EUR/USD"]) or
                     dict of {name: symbol_id} for Open API lookups
            timeframe: Bar period
            start_date: ISO date string
            end_date: ISO date string

        CPU-metered: one symbol at a time, with pauses between.
        """
        results = {}

        # Normalize to dict
        if isinstance(symbols, list):
            symbol_map = {s: None for s in symbols}
        else:
            symbol_map = symbols

        ensure_no_live_collector()

        try:
            for i, (name, sid) in enumerate(symbol_map.items()):
                logger.info(f"Backfilling {name} {timeframe} ({i + 1}/{len(symbol_map)})")
                try:
                    df = self.backfill_symbol(
                        name,
                        timeframe,
                        start_date=start_date,
                        end_date=end_date,
                        symbol_id=sid,
                    )
                except Exception as e:
                    logger.error(f"Failed to backfill {name}: {e}")
                    continue

                if not df.empty:
                    path = self._save_csv(df, name, timeframe)
                    results[name] = path
                    logger.info(f"  -> {path} ({len(df)} bars)")

                if i < len(symbol_map) - 1:
                    time.sleep(1.0)  # Pause between symbols
        finally:
            self.close()

        return results

    def get_missing_symbols(
        self,
        discovered: "dict[int, SymbolInfo]",
        timeframe: str = "H1",
    ) -> list[str]:
        """Check which discovered symbols don't have historical data yet."""
        missing = []
        for info in discovered.values():
            filename = self._csv_filename(info.name, timeframe)
            if not (self._data_dir / filename).exists():
                missing.append(info.name)
        return sorted(missing)

    def _backfill_via_history_fetch(
        self,
        symbol: str,
        symbol_id: int | None,
        timeframe: str,
        start_dt: datetime,
        end_dt: datetime,
    ) -> pd.DataFrame:
        """Fetch history over the injected shared transport and build bars.

        The transport contract is the collector's: history_fetch(symbol,
        start_dt, end_dt) -> [{"ts", "bid", "ask", ...}] tick rows issued over
        the shared collector connection. No connection is opened here.
        """
        if self._history_fetch is None:
            logger.warning(
                "No injected history_fetch transport for %s; falling back to CSV "
                "(single-connection rule forbids a private cTrader connection)",
                symbol,
            )
            return pd.DataFrame()

        try:
            ticks = self._history_fetch(symbol, start_dt, end_dt) or []
        except Exception as e:  # transport errors degrade to CSV fallback
            logger.warning(f"history_fetch transport failed for {symbol}: {e}")
            return pd.DataFrame()

        if not ticks:
            return pd.DataFrame()

        df = pd.DataFrame(ticks)
        if "ts" not in df.columns or "bid" not in df.columns:
            logger.warning(f"history_fetch returned unexpected shape for {symbol}")
            return pd.DataFrame()
        df["ts"] = pd.to_datetime(df["ts"], utc=True)
        df["mid"] = (df["bid"].astype(float) + df["ask"].astype(float)) / 2.0
        df = df.set_index("ts").sort_index()
        rule = {"M1": "1min", "M5": "5min", "M15": "15min", "M30": "30min",
                "H1": "1h", "H4": "4h", "D1": "1D"}.get(timeframe)
        if rule is None:
            logger.warning(f"Unknown timeframe {timeframe} for tick aggregation")
            return pd.DataFrame()
        agg = df["mid"].resample(rule, label="left", closed="left").agg(
            ["first", "max", "min", "last"]
        ).dropna()
        agg = agg[(agg.index >= start_dt) & (agg.index <= end_dt)]
        if agg.empty:
            return pd.DataFrame()
        out = pd.DataFrame({
            "timestamp": agg.index,
            "open": agg["first"].values,
            "high": agg["max"].values,
            "low": agg["min"].values,
            "close": agg["last"].values,
            "volume": 0.0,  # tick volume not provided by the shared transport
        })
        return out


    def _load_existing_csv(
        self,
        symbol: str,
        timeframe: str,
        start_dt: datetime,
        end_dt: datetime,
    ) -> pd.DataFrame:
        """Load data from existing CSV file."""
        filename = self._csv_filename(symbol, timeframe)
        path = self._data_dir / filename

        if not path.exists():
            return pd.DataFrame()

        try:
            df = pd.read_csv(path)
            # Normalize column names
            df.columns = [c.strip().lower() for c in df.columns]
            # Map 'date' to 'timestamp'
            if "date" in df.columns and "timestamp" not in df.columns:
                df = df.rename(columns={"date": "timestamp"})
            df["timestamp"] = pd.to_datetime(df["timestamp"])
            # Ensure required columns
            for col in ["open", "high", "low", "close", "volume"]:
                if col not in df.columns:
                    df[col] = 0.0
            return df[["timestamp", "open", "high", "low", "close", "volume"]]
        except Exception as e:
            logger.error(f"Failed to load CSV {path}: {e}")
            return pd.DataFrame()

    def _csv_filename(self, symbol: str, timeframe: str) -> str:
        """Generate standard CSV filename."""
        return f"{symbol.replace('/', '')}_{timeframe}.csv"

    def _save_csv(self, df: pd.DataFrame, symbol: str, timeframe: str) -> str:
        """Save DataFrame to CSV in standard format."""
        self._data_dir.mkdir(parents=True, exist_ok=True)
        filename = self._csv_filename(symbol, timeframe)
        path = self._data_dir / filename

        out = df.copy()
        out["timestamp"] = pd.to_datetime(out["timestamp"])
        out = out.rename(columns={"timestamp": "Date"})
        # Capitalize column names to match existing format
        for col in ["open", "high", "low", "close", "volume"]:
            if col in out.columns:
                out = out.rename(columns={col: col.capitalize()})
        out = out[["Date", "Open", "High", "Low", "Close", "Volume"]]
        out.to_csv(path, index=False)
        logger.info(f"Saved {len(out)} bars to {path}")
        return str(path)
