#!/usr/bin/env python3
"""Daily XAUUSD spread sampler — one spot-quote observation per run (card d6748b27).

Records the live bid/ask spread from the cTrader Open API (READ-ONLY spot
subscription — places no orders) into a small JSONL table under
data/spreads/ plus a recomputed per-timeframe stats summary. The spread is
a tick-level property, so one observation is tagged as valid context for
every tracked timeframe (M1/M5/M15/M30/H1). The stats file is the intended
single source-of-truth spread table for BOTH the SpreadGate thresholds and
the cost model (council requirement on card d6748b27); the cost-model
reconciliation itself lands with sprint phase 0a/3.

Scheduling: piggybacks the market_bars updater window — sibling cron entry
/etc/cron.d/ayumi-spread-sampler, daily 06:25 Toronto (updater runs 06:10,
same <user> + .venv pattern). Weekend runs (market closed) record an
honest status="no_quote" row and exit 0; API errors append a fail-loud
alert to data/ops/spread_sampler_alerts.jsonl (ops-alert contract, card
88295aa0 lineage) and exit 1.

Usage:
    python scripts/sample_spreads.py                                  # XAUUSD, default TFs
    python scripts/sample_spreads.py --symbol XAUUSD --quote-wait-seconds 8
Exit codes: 0 sample recorded (ok or no_quote) | 1 error
"""

import argparse
import json
import logging
import math
import os
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
# src/forex_bot on sys.path for adapters.* lazy imports (mirrors
# backfill_bars_to_timescaledb.py:26).
sys.path.insert(0, str(PROJECT_ROOT / "src" / "forex_bot"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("sample_spreads")

DEFAULT_SYMBOL = "XAUUSD"
DEFAULT_TIMEFRAMES = ["M1", "M5", "M15", "M30", "H1"]
SOURCE = "ctrader_openapi_spot"
SCHEMA_VERSION = "1"

# cTrader Open API: ProtoOASpotEvent payload type; prices arrive as raw
# integers fixed-point at 5 decimals (see open_api_spot_feed._handle_spot_event).
SPOT_EVENT_PAYLOAD_TYPE = 2131
RAW_PRICE_DIGITS = 5
# Sanity bound mirrored from the live spot feed: reject crossed quotes and
# spreads wider than 1% of mid (bad ticks).
MAX_SPREAD_MID_FRACTION = 0.01

DEFAULT_SAMPLES_DIR = PROJECT_ROOT / "data" / "spreads"
OPS_ALERTS_FILE = PROJECT_ROOT / "data" / "ops" / "spread_sampler_alerts.jsonl"
# .env is gitignored; linked/external worktrees fall back to the main checkout
# (same creds, same broker account) — mirrors update_market_bars.py.
FALLBACK_ENV_FILE = Path("/home/<user>/projects/Ayumi/.env")


class SamplerError(RuntimeError):
    """Fatal sampler failure (connect, symbol lookup, missing SDK handle)."""


def resolve_env_file() -> Path:
    env_file = PROJECT_ROOT / ".env"
    if not env_file.exists() and FALLBACK_ENV_FILE.exists():
        return FALLBACK_ENV_FILE
    return env_file


def raw_to_price(raw: int, digits: int) -> float:
    """Decode a cTrader raw fixed-point price at `digits` decimals.

    Mirrors the live feed's tick decode: display digits < 5 are stored at
    5-decimal precision, so use divisor 10^5; only wider-digit symbols use
    their own scale.
    """
    tick_digits = RAW_PRICE_DIGITS if digits < RAW_PRICE_DIGITS else digits
    return raw / (10 ** tick_digits)


def derive_pip_size(digits: int) -> float:
    """Universal display-digits pip rule: pip = 10^(1-digits).

    FX 5-digit -> 1e-4, JPY 3-digit -> 0.01, gold 2-digit -> 0.1. This matches
    the Ayumi pip convention across the evidence base (XAUUSD 2.5-pip observed
    profile = 0.25 price units). cTrader's per-symbol pipPosition is recorded
    in the sample row for audit but NOT used for the math: live SymbolsListReq
    proved unreliable for XAUUSD (digits=5, pip 1e-4 -> a 0.20 spread read as
    2000 "pips"), so the sampler derives from authoritative SymbolByIdReq
    display digits instead.
    """
    if digits < 2:
        raise ValueError(f"digits must be >= 2 for pip derivation, got {digits}")
    return 10.0 ** (1 - digits)


def spread_pips(bid: float, ask: float, pip_size: float) -> float:
    """Spread in pips: (ask - bid) / pip_size. XAUUSD pip = 0.1 price units."""
    if pip_size <= 0:
        raise ValueError(f"pip_size must be > 0, got {pip_size}")
    return (ask - bid) / pip_size


def quote_is_sane(bid: float, ask: float) -> bool:
    """Reject crossed quotes and spreads wider than 1% of mid (bad ticks)."""
    if bid <= 0 or ask <= 0:
        return False
    if bid >= ask:
        return False
    mid = (bid + ask) / 2.0
    return (ask - bid) <= mid * MAX_SPREAD_MID_FRACTION


def build_record(
    *,
    ts_utc: str,
    symbol: str,
    timeframes: list[str],
    status: str,
    bid: float | None = None,
    ask: float | None = None,
    pip_size: float | None = None,
    digits: int | None = None,
    pip_position: int | None = None,
    account_id: int | None = None,
    source: str = SOURCE,
    run_id: str | None = None,
) -> dict:
    """One JSONL row. status="ok" carries bid/ask/spread; "no_quote" carries
    nulls so the week's sample count stays honest (weekend runs)."""
    if status not in ("ok", "no_quote"):
        raise ValueError(f"unknown status: {status}")
    spread_price = spread = None
    if status == "ok":
        if bid is None or ask is None or pip_size is None:
            raise ValueError("status=ok requires bid, ask and pip_size")
        spread_price = round(ask - bid, 10)
        spread = round(spread_pips(bid, ask, pip_size), 2)
    return {
        "schema": SCHEMA_VERSION,
        "run_id": run_id or uuid.uuid4().hex,
        "ts_utc": ts_utc,
        "symbol": symbol,
        "bid": bid,
        "ask": ask,
        "spread_price": spread_price,
        "spread_pips": spread,
        "pip_size": pip_size,
        "digits": digits,
        "pip_position": pip_position,
        "timeframes": list(timeframes),
        "source": source,
        "account_id": account_id,
        "status": status,
    }


def append_sample(path: Path, record: dict) -> Path:
    """Append one JSONL row (fail-loud on I/O error; parent dirs created)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(json.dumps(record) + "\n")
    return path


def read_samples(path: Path) -> list[dict]:
    """Read back the JSONL table, skipping malformed lines with a warning."""
    if not path.exists():
        return []
    samples: list[dict] = []
    with path.open() as f:
        for line_no, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                samples.append(json.loads(line))
            except json.JSONDecodeError:
                logger.warning("%s:%d malformed JSONL line skipped", path, line_no)
    return samples


def percentile_nearest_rank(sorted_vals: list[float], q: float) -> float | None:
    """Nearest-rank percentile on a pre-sorted list (deterministic)."""
    if not sorted_vals:
        return None
    idx = max(0, math.ceil(q * len(sorted_vals)) - 1)
    return sorted_vals[idx]


def compute_stats(
    samples: list[dict],
    symbol: str,
    timeframes: list[str],
    generated_utc: str | None = None,
) -> dict:
    """Per-timeframe spread distribution over all status="ok" rows.

    One observation per run is tagged for every TF (tick-level property), so
    the per-TF numbers are identical until per-TF sampling granularity lands;
    the per-TF keying is kept so derived p90 gate thresholds and the cost
    model can consume the same file (council: ONE source-of-truth table).
    """
    ok = sorted(
        (s["spread_pips"] for s in samples
         if s.get("status") == "ok" and s.get("spread_pips") is not None),
    )
    no_quote = sum(1 for s in samples if s.get("status") == "no_quote")
    tss = sorted(s["ts_utc"] for s in samples if s.get("ts_utc"))
    dist = {
        "n": len(ok),
        "spread_pips": {
            "p50": percentile_nearest_rank(ok, 0.50),
            "p90": percentile_nearest_rank(ok, 0.90),
            "p99": percentile_nearest_rank(ok, 0.99),
            "max": (ok[-1] if ok else None),
            "mean": (round(sum(ok) / len(ok), 4) if ok else None),
        },
    }
    return {
        "schema": SCHEMA_VERSION,
        "symbol": symbol,
        "generated_utc": generated_utc or datetime.now(timezone.utc).isoformat(),
        "n_samples": len(ok),
        "n_no_quote": no_quote,
        "collection_window_utc": {
            "first": (tss[0] if tss else None),
            "last": (tss[-1] if tss else None),
        },
        "per_timeframe": {tf: dict(dist) for tf in timeframes},
        "note": (
            "ONE source-of-truth spread table for SpreadGate thresholds + cost "
            "model (council, card d6748b27); cost-model reconciliation lands "
            "phase 0a/3. Provisional gate thresholds live in code: "
            "confidence/gates.py PROVISIONAL_SYMBOL_TF_SPREADS — recompute "
            "p90-based after >=1 week of samples."
        ),
    }


def write_json_atomic(path: Path, obj: dict) -> Path:
    """Atomic tmp+rename write, world-readable (cron runs as <user>)."""
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, indent=2)
            f.write("\n")
        os.replace(tmp_name, path)
        os.chmod(path, 0o644)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return path


def append_alert(alerts_path: Path, error: str) -> Path:
    """Fail-loud alert via the ops JSONL contract (positive evidence only)."""
    alerts_path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "source": "sample_spreads",
        "severity": "HIGH",
        "category": "spread_sampler_error",
        "error": error,
    }
    with alerts_path.open("a") as f:
        f.write(json.dumps(entry) + "\n")
    logger.critical("SPREAD SAMPLER ERROR: %s (alert -> %s)", error, alerts_path)
    return alerts_path


def connect_and_sample(
    symbol: str,
    timeframes: list[str],
    quote_wait_seconds: float,
    account_id: int | None,
) -> tuple[dict, dict]:
    """Connect, subscribe spot (read-only), collect one quote.

    Returns (record, meta). Heavy imports stay lazy so tests can import the
    pure helpers without the cTrader/Twisted stack. account_id=None resolves
    from the canonical credential store AFTER load_dotenv (argparse defaults are
    captured before the store loads — do not resolve it at parse time).
    """
    from adapters.ctrader.open_api_client import CTraderOpenApiClient  # noqa: PLC0415
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (  # noqa: PLC0415
        ProtoOASubscribeSpotsReq,
        ProtoOAUnsubscribeSpotsReq,
    )
    from ctrader_open_api.protobuf import Protobuf  # noqa: PLC0415
    from dotenv import load_dotenv  # noqa: PLC0415
    from twisted.internet import reactor  # noqa: PLC0415

    load_dotenv(resolve_env_file())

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
    if account_id is None:
        account_id = creds.account_id
    client = CTraderOpenApiClient(
        client_id=creds.client_id,
        client_secret=creds.client_secret,
        access_token=creds.access_token,
        account_id=account_id,
    )
    logger.info("Connecting to cTrader Open API (read-only spot)...")
    if not client.connect():
        raise SamplerError("cTrader connect failed")
    sdk_client = None  # narrowed after the handle check; guards the finally
    try:
        symbols = client.get_all_symbols()
        match = next((s for s in symbols if s.get("name") == symbol), None)
        if match is None:
            raise SamplerError(f"symbol {symbol} not found in SymbolsListReq")
        symbol_id = int(match["symbol_id"])
        # SymbolsListReq digits/pipSize proved unreliable for XAUUSD (live:
        # digits=5, pip 1e-4 -> a 0.20 spread read as 2000 "pips"). Use the
        # authoritative SymbolByIdReq details + the display-digits pip rule;
        # pip_position is recorded in the row for audit only.
        details = client.get_symbol_details(symbol_id) or {}
        digits = int(details.get("digits") or match.get("digits") or 5)
        pip_position = details.get("pip_position")
        pip_size = derive_pip_size(digits)
        logger.info("%s: symbol_id=%s digits=%s pip_position=%s pip_size=%s",
                    symbol, symbol_id, digits, pip_position, pip_size)

        events: list[dict] = []
        ev_lock = threading.Lock()

        def _on_message(_client, message) -> None:
            try:
                if getattr(message, "payloadType", None) != SPOT_EVENT_PAYLOAD_TYPE:
                    return
                payload = Protobuf.extract(message)
                with ev_lock:
                    events.append(
                        {
                            "bid": getattr(payload, "bid", 0),
                            "ask": getattr(payload, "ask", 0),
                            "timestamp": getattr(payload, "timestamp", 0),
                        }
                    )
            except Exception as exc:  # a bad event must never kill the reactor thread
                logger.warning("spot event parse error: %s", exc)

        # Register AFTER get_all_symbols() — every _send_and_wait re-registers
        # the client's own callback and would clobber ours.
        sdk_client = getattr(client, "_client", None)
        if sdk_client is None:
            raise SamplerError("CTraderOpenApiClient exposes no SDK client handle")
        sdk_client.setMessageReceivedCallback(_on_message)

        req = ProtoOASubscribeSpotsReq()
        req.ctidTraderAccountId = account_id
        req.symbolId.append(symbol_id)
        req.subscribeToSpotTimestamp = True
        reactor.callFromThread(sdk_client.send, req)  # type: ignore[attr-defined]
        logger.info("Subscribed to spot for %s (id=%s); collecting %.0fs...",
                    symbol, symbol_id, quote_wait_seconds)
        time.sleep(quote_wait_seconds)

        with ev_lock:
            usable = [e for e in events if e["bid"] != 0 and e["ask"] != 0]
        now_iso = datetime.now(timezone.utc).isoformat()
        meta = {"symbol_id": symbol_id, "digits": digits, "pip_size": pip_size,
                "n_events": len(events), "n_usable": len(usable)}

        if not usable:
            logger.warning("No usable spot quote within %.0fs (market closed?)", quote_wait_seconds)
            return build_record(ts_utc=now_iso, symbol=symbol, timeframes=timeframes,
                                status="no_quote", account_id=account_id), meta

        last = usable[-1]
        bid = raw_to_price(last["bid"], digits)
        ask = raw_to_price(last["ask"], digits)
        if last.get("timestamp"):
            ts_iso = datetime.fromtimestamp(last["timestamp"] / 1000, tz=timezone.utc).isoformat()
        else:
            ts_iso = now_iso
        if not quote_is_sane(bid, ask):
            logger.warning("Quote failed sanity (bid=%s ask=%s) — recording no_quote", bid, ask)
            return build_record(ts_utc=ts_iso, symbol=symbol, timeframes=timeframes,
                                status="no_quote", pip_size=pip_size, digits=digits,
                                pip_position=pip_position, account_id=account_id), meta

        record = build_record(ts_utc=ts_iso, symbol=symbol, timeframes=timeframes,
                              status="ok", bid=bid, ask=ask, pip_size=pip_size,
                              digits=digits, pip_position=pip_position,
                              account_id=account_id)
        return record, meta
    finally:
        try:
            if sdk_client is not None:
                unsub = ProtoOAUnsubscribeSpotsReq()
                unsub.ctidTraderAccountId = account_id
                unsub.symbolId.append(symbol_id)
                reactor.callFromThread(sdk_client.send, unsub)  # type: ignore[attr-defined]
        except Exception:  # noqa: S110 — best-effort unsubscribe during teardown
            pass
        client.disconnect()


def main() -> int:
    parser = argparse.ArgumentParser(description="Daily XAUUSD spread sampler (card d6748b27)")
    parser.add_argument("--symbol", default=DEFAULT_SYMBOL)
    parser.add_argument("--timeframes", default=",".join(DEFAULT_TIMEFRAMES))
    parser.add_argument("--account-id", type=int, default=None,
                        help="cTrader account id (default: the account_id in the "
                             "canonical credential store, resolved after dotenv load)")
    parser.add_argument("--quote-wait-seconds", type=float, default=8.0)
    parser.add_argument("--samples-dir", default=str(DEFAULT_SAMPLES_DIR))
    parser.add_argument("--alerts-file", default=str(OPS_ALERTS_FILE))
    args = parser.parse_args()

    symbol = args.symbol.upper()
    timeframes = [t.strip().upper() for t in args.timeframes.split(",")]
    samples_dir = Path(args.samples_dir)

    try:
        record, meta = connect_and_sample(symbol, timeframes, args.quote_wait_seconds, args.account_id)
    except Exception as exc:
        append_alert(Path(args.alerts_file), f"{type(exc).__name__}: {exc}")
        return 1

    samples_path = samples_dir / f"{symbol.lower()}_spread_samples.jsonl"
    append_sample(samples_path, record)
    stats = compute_stats(read_samples(samples_path), symbol, timeframes)
    write_json_atomic(samples_dir / f"{symbol.lower()}_spread_stats.json", stats)

    spread_txt = record.get("spread_pips")
    logger.info(
        "SAMPLE %s status=%s spread=%s pips (events=%d usable=%d) -> %s (+ %s)",
        symbol, record["status"], spread_txt, meta["n_events"], meta["n_usable"],
        samples_path, samples_dir / f"{symbol.lower()}_spread_stats.json",
    )
    return 0


if __name__ == "__main__":
    _code = main()
    # The cTrader client's Twisted reactor runs a NON-daemon thread that does
    # not always exit on disconnect() (observed live, card 2b270de6) — hard-exit
    # after flushing so the cron job never hangs; exit code is captured either way.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(_code)
