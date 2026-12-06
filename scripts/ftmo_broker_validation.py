#!/usr/bin/env python3
"""FTMO Broker Validation — empirical slippage / spread / requote measurement.

Connects to an FTMO demo account via cTrader Open API and executes a
structured series of test market orders across varying market conditions
to build an empirical cost model.

Credential Schema
=================
FTMO demo credentials live in a canonical store at
``data/.credentials.ftmo`` (0600, ``KEY=value`` lines, gitignored;
override with ``--credentials-store``). Keys:

    FTMO_CTRADER_CLIENT_ID        OAuth2 client ID for FTMO app
    FTMO_CTRADER_CLIENT_SECRET    OAuth2 client secret
    FTMO_CTRADER_ACCESS_TOKEN     Access token (initial or refreshed)
    FTMO_CTRADER_REFRESH_TOKEN    Refresh token for token lifecycle
    FTMO_CTRADER_ACCOUNT_ID       cTrader numeric account ID

The store feeds ``os.environ`` at load time; a variable already set in
the real environment always wins. Values never appear in error
messages — only paths, key names, and line numbers.

These mirror the existing Ayumi cTrader credential pattern
(``CTRADER_OPENAPI_*``) but are prefixed ``FTMO_`` to isolate the
demo account from any production connection.

Order Shape Requirement
=======================
Legs are FLAT BY CONSTRUCTION: every round opens one BUY and one SELL of
the SAME volume, then closes both. The per-pair order shape must
therefore be EVEN — ``orders_per_condition // len(pairs)`` must be even.
An odd per-pair shape is refused loudly BEFORE any order is sent
("odd per-pair order shape ... use an even shape") because truncating an
alternating loop leaves a NET RESIDUAL position (the 2026-11-27 defect).
Choose ``--orders`` and ``--pairs`` so that ``orders // conditions //
pairs`` is even.

Usage
=====
    # Dry run — no broker connection, generates synthetic data
    python scripts/ftmo_broker_validation.py --dry-run

    # Live execution (requires credentials)
    python scripts/ftmo_broker_validation.py --orders 100 --pairs EURUSD,GBPUSD,USDJPY

    # Specify market-condition windows
    python scripts/ftmo_broker_validation.py \\
        --conditions low_volatility,news,session_open

Output
======
Results are written to ``data/ftmo_broker_validation/results.json``.

Acceptance Criteria Mapping
===========================
This script framework satisfies:
    AC1: Script exists that can execute test orders on FTMO demo account
    AC6: No live funds at risk — demo/micro only (enforced by design)

Deferred (require live credentials):
    AC2: 100+ orders logged across ≥3 market conditions
    AC3: Slippage distribution calculated (mean, median, P95, P99)
    AC4: Spread widening events documented
    AC5: Results written to results.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import statistics
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv

load_dotenv(PROJECT_ROOT / ".env")

OUTPUT_DIR = PROJECT_ROOT / "data" / "ftmo_broker_validation"
RESULTS_FILE = OUTPUT_DIR / "results.json"
# Card 008ddaa6: one JSONL ledger row per validation leg so residual
# positions are explainable post-hoc (results.json alone was not enough).
LEDGER_FILE = OUTPUT_DIR / "validation_ledger.jsonl"

# ─── Close-verify contract (card 008ddaa6) ───────────────────────────
# 2026-11-27 incident: alternating buy/sell legs on a hedging account
# with NO close and NO close-verify left six residual positions that the
# owner closed by hand. Contract now:
#   * legs are FLAT BY CONSTRUCTION — one BUY and one SELL of the same
#     volume per round, both closed before the next round; odd per-pair
#     order shapes are refused loudly instead of silently truncated;
#   * every fill gets protective SL/TP amended immediately (post-fill
#     amend pattern of scripts/verify_demo_execution.py, card 0fa826ac);
#     an amend failure closes the position defensively and fails loud;
#   * after EVERY close, open positions are re-read (broker IPC
#     positions() when the daemon answers, else the script's own session
#     reconcile) and ANY residual on a tracked position id prints the
#     exact residual row (ids masked, HR55) and raises
#     ResidualPositionError — exit non-zero, never silent.
PIP_SIZES = {"EURUSD": 0.0001, "GBPUSD": 0.0001, "USDJPY": 0.01, "XAUUSD": 0.1}
DEFAULT_PIP_SIZE = 0.0001
#: Protective offsets (card 0fa826ac pattern: fixed pips from fill price).
DEFAULT_SL_PIPS = 300.0
DEFAULT_TP_PIPS = 300.0
#: verify via broker IPC read; reconcile fallback covers the validation
#: posture where the daemon holds no session (RULE #1 gate let the run
#: proceed precisely BECAUSE the daemon dial was proven unreachable).
EXIT_RESIDUAL_POSITIONS = 9


class ResidualPositionError(RuntimeError):
    """A tracked position survived its close — residual exposure left."""


def mask_id(value: Any) -> str:
    """HR55 display form for ANY 6+ digit id (account/position/order).

    5 digits or fewer pass through (test/synthetic ids stay readable);
    6+ digits collapse to ``****`` + last 2 digits.
    """
    raw = str(value)
    digits = raw.lstrip("+")
    if digits.isdigit() and len(digits) >= 6:
        return "****" + digits[-2:]
    return raw

# ─── FTMO credentials store (card 25030c8e) ──────────────────────────
# Canonical FTMO validation credential store: key=value lines, mode 0600,
# gitignored. ``load_ftmo_credentials`` injects the pairs into os.environ;
# an already-set real env var always wins. No secret VALUE ever appears
# in an exception message, log line, or repr — messages carry paths,
# key NAMES, and line numbers only.
DEFAULT_FTMO_STORE = PROJECT_ROOT / "data" / ".credentials.ftmo"
FTMO_STORE_REQUIRED_KEYS = (
    "FTMO_CTRADER_CLIENT_ID",
    "FTMO_CTRADER_CLIENT_SECRET",
    "FTMO_CTRADER_ACCESS_TOKEN",
    "FTMO_CTRADER_ACCOUNT_ID",
)
FTMO_STORE_KNOWN_KEYS = FTMO_STORE_REQUIRED_KEYS + (
    "FTMO_CTRADER_REFRESH_TOKEN",
    "FTMO_CTRADER_HOST",
    "FTMO_CTRADER_SSL_PORT",
)

# Feed seams the live validation loop assumes. Seam audit (card 25030c8e):
# OpenApiSpotFeed exposes NEITHER method today — the preflight refuses a
# window run loudly BEFORE connect instead of dying mid-orders on
# AttributeError. Wiring them is C5-class order-transport work.
REQUIRED_FEED_SEAMS = ("get_last_price", "send_market_order")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("ftmo_validation")

# ─── Market condition definitions ────────────────────────────────────

CONDITIONS = {
    "low_volatility": {
        "description": "Asian session, low spread, minimal news",
        "sessions": ["asia"],
        "expected_spread_pips": {
            "EURUSD": 0.5,
            "GBPUSD": 0.8,
            "USDJPY": 0.6,
            "XAUUSD": 15,
        },
    },
    "high_volatility": {
        "description": "London/NY overlap, elevated activity",
        "sessions": ["london_ny_overlap"],
        "expected_spread_pips": {
            "EURUSD": 1.2,
            "GBPUSD": 1.8,
            "USDJPY": 1.5,
            "XAUUSD": 30,
        },
    },
    "news": {
        "description": "Scheduled news release window (NFP, CPI, FOMC)",
        "sessions": ["news_window"],
        "expected_spread_pips": {
            "EURUSD": 3.0,
            "GBPUSD": 4.0,
            "USDJPY": 3.5,
            "XAUUSD": 80,
        },
    },
    "session_open": {
        "description": "London or NY session open (first 30 min)",
        "sessions": ["london_open", "ny_open"],
        "expected_spread_pips": {
            "EURUSD": 1.0,
            "GBPUSD": 1.5,
            "USDJPY": 1.2,
            "XAUUSD": 25,
        },
    },
    "session_close": {
        "description": "London or NY session close (last 30 min)",
        "sessions": ["london_close", "ny_close"],
        "expected_spread_pips": {
            "EURUSD": 0.8,
            "GBPUSD": 1.2,
            "USDJPY": 1.0,
            "XAUUSD": 20,
        },
    },
}

DEFAULT_PAIRS = ["EURUSD", "GBPUSD", "USDJPY"]
DEFAULT_LOT_SIZE = 0.01  # Micro — demo only


# ─── Data models ─────────────────────────────────────────────────────


@dataclass
class OrderRecord:
    """Single test order result."""

    timestamp: str
    pair: str
    condition: str
    side: str  # 'buy' or 'sell'
    requested_price: float
    fill_price: float
    slippage_pips: float
    spread_pips_at_execution: float
    volume_lots: float
    latency_ms: float
    status: str  # 'filled', 'requoted', 'partial_fill', 'rejected'
    requote_price: float | None = None
    partial_fill_volume: float | None = None


@dataclass
class SpreadSample:
    """Point-in-time spread measurement."""

    timestamp: str
    pair: str
    condition: str
    bid: float
    ask: float
    spread_pips: float


@dataclass
class SpreadEvent:
    """Detected spread widening event."""

    timestamp: str
    pair: str
    condition: str
    baseline_spread_pips: float
    peak_spread_pips: float
    widening_factor: float
    duration_seconds: float
    trigger: str  # 'news', 'session_transition', 'unknown'


@dataclass
class ValidationResult:
    """Complete validation session output."""

    session_start: str
    session_end: str
    total_orders: int
    orders: list[OrderRecord] = field(default_factory=list)
    spread_samples: list[SpreadSample] = field(default_factory=list)
    spread_events: list[SpreadEvent] = field(default_factory=list)
    slippage_stats: dict[str, Any] = field(default_factory=dict)
    spread_stats: dict[str, Any] = field(default_factory=dict)
    config: dict[str, Any] = field(default_factory=dict)
    dry_run: bool = False


# ─── Statistics ──────────────────────────────────────────────────────


def calculate_slippage_distribution(
    orders: list[OrderRecord],
) -> dict[str, dict[str, float]]:
    """Calculate slippage statistics per pair.

    Returns a dict keyed by pair name, each containing:
        mean, median, stdev, p95, p99, min, max, count
    """
    by_pair: dict[str, list[float]] = {}
    for o in orders:
        if o.status != "filled":
            continue
        by_pair.setdefault(o.pair, []).append(o.slippage_pips)

    stats: dict[str, dict[str, float]] = {}
    for pair, slips in by_pair.items():
        if not slips:
            continue
        slips_sorted = sorted(slips)
        n = len(slips_sorted)
        stats[pair] = {
            "mean": round(statistics.mean(slips_sorted), 4),
            "median": round(statistics.median(slips_sorted), 4),
            "stdev": round(statistics.stdev(slips_sorted), 4) if n > 1 else 0.0,
            "p95": round(_percentile(slips_sorted, 95), 4),
            "p99": round(_percentile(slips_sorted, 99), 4),
            "min": round(min(slips_sorted), 4),
            "max": round(max(slips_sorted), 4),
            "count": n,
        }
    return stats


def calculate_spread_stats(
    samples: list[SpreadSample],
) -> dict[str, dict[str, float]]:
    """Calculate spread statistics per pair."""
    by_pair: dict[str, list[float]] = {}
    for s in samples:
        by_pair.setdefault(s.pair, []).append(s.spread_pips)

    stats: dict[str, dict[str, float]] = {}
    for pair, spreads in by_pair.items():
        if not spreads:
            continue
        spreads_sorted = sorted(spreads)
        stats[pair] = {
            "mean": round(statistics.mean(spreads_sorted), 4),
            "median": round(statistics.median(spreads_sorted), 4),
            "stdev": round(statistics.stdev(spreads_sorted), 4) if len(spreads_sorted) > 1 else 0.0,
            "p95": round(_percentile(spreads_sorted, 95), 4),
            "p99": round(_percentile(spreads_sorted, 99), 4),
            "min": round(min(spreads_sorted), 4),
            "max": round(max(spreads_sorted), 4),
            "count": len(spreads_sorted),
        }
    return stats


def detect_spread_events(
    samples: list[SpreadSample],
    widening_threshold: float = 2.0,
    min_duration_seconds: float = 5.0,
) -> list[SpreadEvent]:
    """Detect spread widening events from spread samples.

    A widening event is when spread exceeds ``widening_threshold`` ×
    the running baseline (median of prior samples) for at least
    ``min_duration_seconds``.
    """
    if len(samples) < 3:
        return []

    events: list[SpreadEvent] = []
    by_pair: dict[str, list[SpreadSample]] = {}
    for s in samples:
        by_pair.setdefault(s.pair, []).append(s)

    for pair, pair_samples in by_pair.items():
        if len(pair_samples) < 3:
            continue

        # Compute baseline as median of first 20 samples (or all if < 20)
        baseline_window = pair_samples[: min(20, len(pair_samples))]
        baseline_spreads = [s.spread_pips for s in baseline_window]
        baseline = statistics.median(baseline_spreads)

        if baseline <= 0:
            continue

        in_event = False
        event_start: SpreadSample | None = None
        peak = 0.0

        for i, s in enumerate(pair_samples):  # noqa: B007
            factor = s.spread_pips / baseline
            if factor >= widening_threshold and not in_event:
                in_event = True
                event_start = s
                peak = s.spread_pips
            elif in_event:
                peak = max(peak, s.spread_pips)
                if factor < widening_threshold:
                    # Event ended
                    start_ts = _parse_ts(event_start.timestamp)
                    end_ts = _parse_ts(s.timestamp)
                    duration = (end_ts - start_ts).total_seconds()
                    if duration >= min_duration_seconds:
                        trigger = _classify_trigger(s.condition)
                        events.append(
                            SpreadEvent(
                                timestamp=event_start.timestamp,
                                pair=pair,
                                condition=s.condition,
                                baseline_spread_pips=round(baseline, 4),
                                peak_spread_pips=round(peak, 4),
                                widening_factor=round(peak / baseline, 2),
                                duration_seconds=round(duration, 1),
                                trigger=trigger,
                            )
                        )
                    in_event = False
                    event_start = None
                    peak = 0.0

    return events


# ─── Dry-run synthetic data generation ───────────────────────────────


def _dry_run_orders(
    pairs: list[str],
    conditions: list[str],
    orders_per_condition: int,
) -> list[OrderRecord]:
    """Generate realistic synthetic order records for dry-run mode."""
    import random

    random.seed(42)  # Deterministic for reproducible tests

    records: list[OrderRecord] = []
    base_prices = {
        "EURUSD": 1.0850,
        "GBPUSD": 1.2720,
        "USDJPY": 149.50,
        "XAUUSD": 2350.0,
    }
    pip_sizes = {"EURUSD": 0.0001, "GBPUSD": 0.0001, "USDJPY": 0.01, "XAUUSD": 0.1}

    for condition in conditions:
        cond_def = CONDITIONS.get(condition, CONDITIONS["low_volatility"])
        for i in range(orders_per_condition):
            pair = pairs[i % len(pairs)]
            base = base_prices.get(pair, 1.0000)
            pip = pip_sizes.get(pair, 0.0001)
            expected_spread = cond_def["expected_spread_pips"].get(pair, 1.0)

            # Simulate slippage: normally distributed around expected_spread/2
            slip_pips = max(0, random.gauss(expected_spread * 0.4, expected_spread * 0.3))
            spread = max(0.1, random.gauss(expected_spread, expected_spread * 0.2))
            latency = max(5, random.gauss(50, 30))

            side = random.choice(["buy", "sell"])  # noqa: S311
            req_price = base + random.uniform(-pip * 10, pip * 10)  # noqa: S311
            fill_price = req_price + (slip_pips * pip * (1 if side == "buy" else -1))

            # Simulate occasional requotes/partial fills (~5%)
            roll = random.random()  # noqa: S311
            if roll < 0.02:
                status = "rejected"
            elif roll < 0.05:
                status = "requoted"
                fill_price = req_price + (slip_pips * 1.5 * pip)
            elif roll < 0.08:
                status = "partial_fill"
            else:
                status = "filled"

            now = datetime.now(timezone.utc).isoformat()
            records.append(
                OrderRecord(
                    timestamp=now,
                    pair=pair,
                    condition=condition,
                    side=side,
                    requested_price=round(req_price, 6),
                    fill_price=round(fill_price, 6),
                    slippage_pips=round(slip_pips, 4),
                    spread_pips_at_execution=round(spread, 4),
                    volume_lots=DEFAULT_LOT_SIZE,
                    latency_ms=round(latency, 1),
                    status=status,
                    requote_price=round(fill_price, 6) if status == "requoted" else None,
                    partial_fill_volume=round(DEFAULT_LOT_SIZE * 0.5, 2) if status == "partial_fill" else None,
                )
            )
    return records


def _dry_run_spreads(
    pairs: list[str],
    conditions: list[str],
    samples_per_pair: int,
) -> list[SpreadSample]:
    """Generate synthetic spread samples for dry-run mode."""
    import random

    random.seed(99)

    samples: list[SpreadSample] = []
    base_prices = {
        "EURUSD": 1.0850,
        "GBPUSD": 1.2720,
        "USDJPY": 149.50,
        "XAUUSD": 2350.0,
    }
    pip_sizes = {"EURUSD": 0.0001, "GBPUSD": 0.0001, "USDJPY": 0.01, "XAUUSD": 0.1}

    for condition in conditions:
        cond_def = CONDITIONS.get(condition, CONDITIONS["low_volatility"])
        for pair in pairs:
            base = base_prices.get(pair, 1.0000)
            pip = pip_sizes.get(pair, 0.0001)
            expected = cond_def["expected_spread_pips"].get(pair, 1.0)

            for i in range(samples_per_pair):  # noqa: B007
                # Occasionally spike spread (simulate news/event)
                if random.random() < 0.05:  # noqa: S311
                    spread = expected * random.uniform(2.5, 4.0)  # noqa: S311
                else:
                    spread = max(0.1, random.gauss(expected, expected * 0.25))

                bid = base - (spread * pip / 2)
                ask = base + (spread * pip / 2)
                now = datetime.now(timezone.utc).isoformat()

                samples.append(
                    SpreadSample(
                        timestamp=now,
                        pair=pair,
                        condition=condition,
                        bid=round(bid, 6),
                        ask=round(ask, 6),
                        spread_pips=round(spread, 4),
                    )
                )
    return samples


class CredentialsNotAvailable(Exception):
    """Raised when FTMO demo credentials are not configured/usable."""


def load_ftmo_credentials(store_path: Path | str) -> list[str]:
    """Load FTMO_CTRADER_* pairs from a 0600 key=value store into os.environ.

    Contract (card 25030c8e):
    * missing store file -> ``CredentialsNotAvailable`` naming the path and
      the ``--credentials-store`` hint;
    * store mode other than 0o600 -> ``CredentialsNotAvailable`` naming the
      observed octal mode and the path (a world-readable secret file never
      reaches the environment);
    * lines are stripped; blank lines and ``#`` comments are skipped; each
      entry splits on the FIRST ``=`` only, so padded secrets (base64
      ``==`` tails) survive intact;
    * a key that is not a known ``FTMO_CTRADER_*`` key, a duplicate key, or
      a line without ``=`` fails loud, naming the store path and line
      number;
    * missing required keys fail loud naming every absent key;
    * values populate ``os.environ`` ONLY for keys not already set — the
      real process environment wins over the store.

    Returns the list of store key NAMES loaded (never values).
    """
    store_path = Path(store_path)
    if not store_path.is_file():
        raise CredentialsNotAvailable(
            f"FTMO credentials store not found at {store_path} — create it "
            "(0600, KEY=value lines) or pass --credentials-store <path>"
        )
    observed_mode = os.stat(store_path).st_mode & 0o777
    if observed_mode != 0o600:
        raise CredentialsNotAvailable(
            f"FTMO credentials store {store_path} has mode {oct(observed_mode)} "
            "— refusing (must be 0600); fix with: chmod 600 <store>"
        )

    parsed: dict[str, str] = {}
    first_seen_line: dict[str, int] = {}
    for lineno, raw in enumerate(
        store_path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise CredentialsNotAvailable(
                f"FTMO credentials store {store_path} line {lineno}: malformed "
                "entry (expected KEY=value)"
            )
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if key not in FTMO_STORE_KNOWN_KEYS:
            # No echo of the offending text (r1 L1): a fat-fingered secret
            # VALUE in key position must never surface via stderr — name the
            # line + the rule + the known keys only.
            raise CredentialsNotAvailable(
                f"FTMO credentials store {store_path} line {lineno}: unknown key "
                "(must be FTMO_CTRADER_*; known: "
                f"{', '.join(FTMO_STORE_KNOWN_KEYS)})"
            )
        if key in parsed:
            raise CredentialsNotAvailable(
                f"FTMO credentials store {store_path} line {lineno}: duplicate "
                f"key {key!r} (first seen on line {first_seen_line[key]})"
            )
        parsed[key] = value
        first_seen_line[key] = lineno

    absent = [k for k in FTMO_STORE_REQUIRED_KEYS if k not in parsed]
    if absent:
        raise CredentialsNotAvailable(
            f"FTMO credentials store {store_path} is missing required key(s): "
            f"{', '.join(absent)}"
        )

    loaded: list[str] = []
    for key, value in parsed.items():
        if key in os.environ:
            continue  # real env wins — never overwrite
        os.environ[key] = value
        loaded.append(key)
    return loaded


def _broker_status_probe() -> dict[str, Any] | None:
    """Lazy-import probe of the cTrader broker daemon's IPC status.

    Import order mirrors the dev repo (the broker package lives at
    src/forex_bot/ctrader_broker; the test suite's established pattern is
    ``from ctrader_broker.client import BrokerClient``, with the
    ``forex_bot.``-prefixed path as fallback). Tests monkeypatch this
    function.

    Returns the status payload when the daemon ANSWERS — any payload OR any
    error surfaced by a successful dial (``BrokerProtocolError`` error
    envelope or any other exception: an answering daemon still owns the
    session, marker ``{"probe": "answered-error", "error": <class name>}``).
    Returns ``None`` only when the dial is PROVEN-unreachable
    (``BrokerUnavailableError`` or any ``OSError`` — the
    supervised-cutover-window case).
    """
    try:
        from ctrader_broker.client import BrokerClient
        from ctrader_broker.errors import BrokerProtocolError, BrokerUnavailableError
    except ImportError:
        try:
            from forex_bot.ctrader_broker.client import BrokerClient
            from forex_bot.ctrader_broker.errors import (
                BrokerProtocolError,
                BrokerUnavailableError,
            )
        except ImportError:
            # Broker client stack not importable — no daemon to contend with.
            return None
    try:
        return BrokerClient().status()
    except (BrokerUnavailableError, OSError):
        # Proven-unreachable dial — supervised window case.
        return None
    except BrokerProtocolError as exc:
        # Daemon ANSWERED with an error envelope — it still owns the session.
        return {"probe": "answered-error", "error": type(exc).__name__}
    except Exception as exc:  # noqa: BLE001 — any other answered fault after
        # a successful dial: same refusal grade, never the window case.
        return {"probe": "answered-error", "error": type(exc).__name__}


def _rule1_gate() -> None:
    """CB1 RULE #1 guard — refuse a live dial while the daemon holds the session.

    The broker daemon is the sole owner of the server's cTrader sessions.
    If its IPC answers status (ANY payload, including an answered-error
    marker), a live validation dial would contend with an owned session:
    refuse with exit 2 naming EVERY held account (card adeb77e3: the
    daemon may hold several concurrently — ``accounts_held`` when present,
    else the legacy single ``account_id``; the answered-error class path
    unchanged) and the supervised-cutover requirement. Only a
    PROVEN-unreachable dial (``BrokerUnavailableError``/``OSError`` mapped
    to ``None`` by the probe) is the supervised window — proceed. The gate
    is FAIL-CLOSED (r1 M1): any exception escaping the probe is treated as
    an answered session and refused — no swallowed exception may lead to a
    live dial. Dry-run bypasses this gate entirely.
    """
    try:
        status = _broker_status_probe()
    except Exception as exc:  # noqa: BLE001 — fail-closed inversion: an
        # unexpected probe failure means refusal, never the window case.
        status = {"probe": "answered-error", "error": type(exc).__name__}
    if status is None:
        logger.info("RULE #1 gate passed — broker daemon unreachable (window case)")
        return
    held_ids = status.get("accounts_held")
    if isinstance(held_ids, (list, tuple)) and held_ids:
        held_desc = (
            "status payload accounts_held="
            + ",".join(str(a) for a in sorted(held_ids))
        )
    else:
        held = status.get("account_id")
        held_desc = (
            f"status payload account_id={held}"
            if held is not None
            else f"probe answered-error class={status.get('error', '<unavailable>')}"
        )
    print(
        f"RULE #1 REFUSAL: cTrader broker daemon holds the server-wide "
        f"session ({held_desc}) — a live validation dial would contend with "
        f"the owned session; supervised cutover window required "
        f"(docs/runbooks/ctrader-broker-runbook.md): stop "
        f"the broker daemon entirely, run the validation as the temporary "
        f"sole session, then restore.",
        file=sys.stderr,
    )
    raise SystemExit(2)


def validate_live_seams(feed_class: type | None = None) -> type:
    """Preflight the live feed interface BEFORE any connection (card 25030c8e).

    The live loop assumes ``feed.get_last_price`` + ``feed.send_market_order``.
    If the adapter lacks them, a window run would die mid-orders with
    AttributeError AFTER real orders began — refuse loudly instead, naming
    every absent seam. The seam wiring itself is C5-class order-transport
    work, out of card scope. Tests inject a stub class; production audits
    the same lazy ``OpenApiSpotFeed`` import ``connect()`` uses. Returns
    the audited feed class.
    """
    if feed_class is None:
        from adapters.ctrader.open_api_spot_feed import OpenApiSpotFeed  # mirror connect()

        feed_class = OpenApiSpotFeed
    missing = [name for name in REQUIRED_FEED_SEAMS if not hasattr(feed_class, name)]
    if missing:
        print(
            f"LIVE SEAM PREFLIGHT FAILED: feed class "
            f"{getattr(feed_class, '__name__', feed_class)!r} is missing required "
            f"seam(s): {', '.join(missing)} — seam wiring is C5-class "
            f"order-transport work, out of card scope",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return feed_class


# ─── Live broker connection (stub — activated when credentials exist) ─


class FTMOBrokerSession:
    """cTrader Open API session for FTMO demo account.

    This class encapsulates the broker connection. When credentials
    are provided via environment variables, it connects via the same
    ctrader_open_api stack used by the rest of Ayumi.

    ``credentials_store`` (card 25030c8e) defaults to the canonical store
    ``data/.credentials.ftmo``: when not None it is loaded FIRST (its pairs
    populate os.environ), then the env reads below run — so the store feeds
    the session while a real env var still wins. Pass None to use whatever
    the process environment already carries (legacy behavior).

    Until credentials are available, instantiation raises
    ``CredentialsNotAvailable`` so callers can fall back to dry-run.
    """

    def __init__(self, credentials_store: Path | None = DEFAULT_FTMO_STORE) -> None:
        if credentials_store is not None:
            load_ftmo_credentials(credentials_store)

        self.client_id = os.environ.get("FTMO_CTRADER_CLIENT_ID", "")
        self.client_secret = os.environ.get("FTMO_CTRADER_CLIENT_SECRET", "")
        self.access_token = os.environ.get("FTMO_CTRADER_ACCESS_TOKEN", "")
        self.refresh_token = os.environ.get("FTMO_CTRADER_REFRESH_TOKEN", "")
        account_id_raw = os.environ.get("FTMO_CTRADER_ACCOUNT_ID", "")

        if not all([self.client_id, self.client_secret, self.access_token, account_id_raw]):
            raise CredentialsNotAvailable(
                "FTMO demo credentials not found in environment. "
                "Set FTMO_CTRADER_CLIENT_ID, FTMO_CTRADER_CLIENT_SECRET, "
                "FTMO_CTRADER_ACCESS_TOKEN, FTMO_CTRADER_REFRESH_TOKEN, "
                "FTMO_CTRADER_ACCOUNT_ID to run live validation."
            )

        self.account_id = int(account_id_raw)
        self._feed = None
        self.credentials_store = credentials_store
        logger.info("FTMO broker session initialized for account %d", self.account_id)

    async def connect(self, pairs: list[str] | None = None) -> None:
        """Establish connection to FTMO cTrader demo server.

        ``pairs`` (card 5fb67498): symbols to subscribe AFTER start() so the
        feed's tick cache fills for the validation targets. Without a
        subscription the cache stays empty — get_last_price returns None for
        every pair, spread sampling records ZERO samples, and
        execute_market_order raises 'No spot price available' (the silent
        failure the 2026-11-27 supervised window exposed; live receipt
        card 80ac15ad validated the subscribe+settle design, 2/2 FILLED).
        """
        from adapters.ctrader.open_api_spot_feed import OpenApiSpotFeed

        # FTMO uses the same cTrader Open API — just different host/port
        host = os.environ.get("FTMO_CTRADER_HOST", "demo.ctraderapi.com")
        port = int(os.environ.get("FTMO_CTRADER_SSL_PORT", "5035"))

        # Build a lightweight credential store from env
        # (FTMO credentials are separate from production CTRADER_OPENAPI_*)
        class _FTMOCredStore:
            client_id = self.client_id
            client_secret = self.client_secret
            access_token = self.access_token
            refresh_token = self.refresh_token
            account_id = self.account_id
            trader_login = 0
            expires_at = None

        _store = _FTMOCredStore()
        self._feed = OpenApiSpotFeed(
            ctid_account_id=self.account_id,
            client_id=self.client_id,
            client_secret=self.client_secret,
            access_token=self.access_token,
            refresh_token=self.refresh_token or None,
            host=host,
            port=port,
            token_lifecycle=None,  # FTMO session manages its own lifecycle
        )
        # Card 88a18b2a: OpenApiSpotFeed.start() is SYNCHRONOUS (def start(...)
        # -> bool, open_api_spot_feed.py:548) — awaiting its bool return raised
        # TypeError 'bool' object can't be awaited on EVERY live run, masking the
        # real auth verdict. Call it per the feed's real sync contract, exactly
        # like the drain tool (scripts/close_all_demo_positions.py) does.
        ok = self._feed.start()
        if not ok:
            raise ConnectionError("Failed to connect to FTMO demo server")

        # Card 5fb67498 — subscribe the target pairs and let the tick cache
        # settle so quotes exist BEFORE any order/sampling. Ported from the
        # emergency window patch (supervised window 2026-11-27; validated
        # live 2/2 FILLED, receipt card 80ac15ad). Sleep only when a
        # subscription was requested: pairs=None keeps connect() fast for
        # callers and tests that need no quotes.
        for sym in pairs or []:
            self._feed.subscribe(sym)
        if pairs:
            await asyncio.sleep(3)

        # Card 0f35965c — consumer-side RiskAuthority wiring (CB2 ruling:
        # the risk gate stays consumer-side, pre-submit). risk_budget_pct
        # retires the 4-trades/day cap (card 455dac59 mechanism) so a
        # 100-order measurement run is not refused at order 5; the
        # daily-loss / total-DD / kill-switch gates stay live, and the
        # seam's hard 0.01-lot micro cap is the operational backstop.
        from ame_risk import RiskAuthority

        # Rin r1 L1: capture once — no duplicated env reads/defaults.
        initial_balance = float(
            os.environ.get("FTMO_VALIDATION_INITIAL_BALANCE", "100000")
        )
        risk_budget_pct = float(
            os.environ.get("FTMO_VALIDATION_RISK_BUDGET_PCT", "0.02")
        )
        risk_authority = RiskAuthority(
            initial_balance=initial_balance,
            risk_budget_pct=risk_budget_pct,
            open_positions_detail_provider=list,
        )
        self._feed.set_risk_authority(risk_authority)
        logger.info(
            "RiskAuthority wired on validation feed "
            "(initial_balance=%.2f risk_budget_pct=%.4f)",
            initial_balance,
            risk_budget_pct,
        )

    async def execute_market_order(
        self,
        pair: str,
        side: str,
        volume_lots: float,
    ) -> OrderRecord:
        """Execute a single market order and measure slippage.

        Returns an OrderRecord with measured execution metrics.
        """
        if not self._feed:
            raise RuntimeError("Broker session not connected — call connect() first")

        ts_start = time.monotonic()

        # Get current spot price as reference
        spot = self._feed.get_last_price(pair)
        if spot is None:
            raise ValueError(f"No spot price available for {pair}")

        bid = spot.get("bid", 0)
        ask = spot.get("ask", 0)
        spread_pips = ask - bid

        requested_price = ask if side == "buy" else bid

        # Execute market order — volume passes as LOTS; the feed seam
        # converts per-symbol via the volume calculator (card 0f35965c: the
        # former lots*100_000 FX assumption misconverted non-FX symbols
        # like XAUUSD/BTCUSD, and the seam's micro cap judges true lots).
        ok = self._feed.send_market_order(pair, side, volume_lots)

        latency_ms = (time.monotonic() - ts_start) * 1000

        # Record result
        now = datetime.now(timezone.utc).isoformat()
        if ok:
            fill_price = self._feed.get_last_price(pair)
            fill = fill_price.get("ask" if side == "buy" else "bid", requested_price)
            slippage = abs(fill - requested_price)
            return OrderRecord(
                timestamp=now,
                pair=pair,
                condition="",  # Set by caller
                side=side,
                requested_price=round(requested_price, 6),
                fill_price=round(fill, 6),
                slippage_pips=round(slippage, 4),
                spread_pips_at_execution=round(spread_pips, 4),
                volume_lots=volume_lots,
                latency_ms=round(latency_ms, 1),
                status="filled",
            )
        else:
            return OrderRecord(
                timestamp=now,
                pair=pair,
                condition="",
                side=side,
                requested_price=round(requested_price, 6),
                fill_price=0.0,
                slippage_pips=0.0,
                spread_pips_at_execution=round(spread_pips, 4),
                volume_lots=volume_lots,
                latency_ms=round(latency_ms, 1),
                status="rejected",
            )

    async def sample_spread(self, pair: str, duration_seconds: float = 30.0) -> list[SpreadSample]:
        """Sample bid/ask spread for a pair over a time window."""
        if not self._feed:
            raise RuntimeError("Broker session not connected")

        samples: list[SpreadSample] = []
        interval = 1.0  # Sample every second
        elapsed = 0.0

        while elapsed < duration_seconds:
            spot = self._feed.get_last_price(pair)
            if spot:
                bid = spot.get("bid", 0)
                ask = spot.get("ask", 0)
                spread_pips = ask - bid
                now = datetime.now(timezone.utc).isoformat()
                samples.append(
                    SpreadSample(
                        timestamp=now,
                        pair=pair,
                        condition="",  # Set by caller
                        bid=round(bid, 6),
                        ask=round(ask, 6),
                        spread_pips=round(spread_pips, 4),
                    )
                )
            await asyncio.sleep(interval)
            elapsed += interval

        if not samples:
            # Card 5fb67498 — fail LOUD: zero samples means the tick cache
            # was empty (pair never subscribed / no ticks arrived). The old
            # silent-empty return is what masked the missing subscription
            # in connect(); downstream, an empty sample set silently
            # degrades every spread statistic.
            raise RuntimeError(
                f"spread sampling recorded ZERO samples for {pair} over "
                f"{duration_seconds}s — tick cache empty; was the pair "
                "subscribed via connect(pairs)?"
            )

        return samples

    def disconnect(self) -> None:
        if self._feed:
            self._feed.stop()
            self._feed = None

    # ── Close-verify / flat-leg surface (card 008ddaa6) ─────────────

    async def execute_leg(
        self,
        pair: str,
        side: str,
        volume_lots: float,
        condition: str,
    ) -> tuple[OrderRecord, int | None]:
        """Execute one leg and capture its position id from the fill path."""
        record = await self.execute_market_order(pair=pair, side=side, volume_lots=volume_lots)
        record.condition = condition
        position_id: int | None = None
        if record.status == "filled" and self._feed is not None:
            try:
                journal = self._feed.seam_journal()
            except Exception:  # noqa: BLE001 — journal read is best-effort;
                journal = []    # a missing id fails loud in the verify step.
            for row in reversed(journal):
                if (
                    str(row.get("symbol", "")).upper() == pair.upper()
                    and str(row.get("side", "")).upper() == side.upper()
                    and str(row.get("status", "")).upper() == "FILLED"
                    and row.get("position_id") is not None
                ):
                    position_id = int(row["position_id"])
                    break
        return record, position_id

    def amend_protective_sl_tp(
        self,
        position_id: int,
        pair: str,
        side: str,
        fill_price: float,
    ) -> bool:
        """Amend protective SL/TP post-fill (verify_demo_execution pattern).

        Buy: SL below / TP above; sell inverted. Returns False when the
        feed refuses/limits the amend — the caller must close defensively.
        """
        if self._feed is None:
            raise RuntimeError("Broker session not connected — call connect() first")
        pip = PIP_SIZES.get(pair.upper(), DEFAULT_PIP_SIZE)
        sign = 1.0 if side.lower() == "buy" else -1.0
        sl = fill_price - sign * DEFAULT_SL_PIPS * pip
        tp = fill_price + sign * DEFAULT_TP_PIPS * pip
        symbol_id = None
        try:
            symbol_id = self._feed.name_to_id().get(pair.upper())
        except Exception:  # noqa: BLE001 — catalog is optional for the amend
            symbol_id = None
        ok = bool(self._feed.amend_sl_tp(position_id, sl, tp, symbol_id=symbol_id))
        if ok:
            logger.info(
                "protective SL/TP amended on position %s (%s %s @ %s: sl=%.6f tp=%.6f)",
                mask_id(position_id),
                pair,
                side,
                fill_price,
                sl,
                tp,
            )
        return ok

    def close_leg(self, position_id: int, pair: str, volume_lots: float) -> bool:
        """Close one leg position at the same volume it opened with."""
        if self._feed is None:
            raise RuntimeError("Broker session not connected — call connect() first")
        symbol_id = None
        try:
            symbol_id = self._feed.name_to_id().get(pair.upper())
        except Exception:  # noqa: BLE001
            symbol_id = None
        ok = bool(self._feed.close_position(position_id, volume_lots, symbol_id=symbol_id))
        logger.info("close_position(%s) %s -> %s", mask_id(position_id), pair, ok)
        return ok

    def read_open_positions(self) -> list[dict[str, Any]]:
        """Read open positions: broker IPC first, own-session reconcile fallback.

        The broker IPC read (card d6f9384d's fixed BrokerClient.positions()
        — real symbol names, per-symbol lotSize volumes) is authoritative
        when the daemon answers. In the validation posture the RULE #1 gate
        let this run proceed precisely because the daemon dial was proven
        unreachable — the script then owns the session, so its own feed
        reconcile is the fallback read (same dict shape as the IPC rows).
        """
        rows = _daemon_positions()
        if rows is not None:
            return rows
        if self._feed is None:
            raise RuntimeError("Broker session not connected — call connect() first")
        try:
            positions = self._feed.reconcile()
        except Exception as exc:  # noqa: BLE001 — a failed read must be loud
            raise RuntimeError(
                "close-verify position read failed on BOTH sources: broker IPC "
                f"unreachable and reconcile raised {type(exc).__name__}: {exc}") from exc
        return [
            {
                "position_id": getattr(p, "position_id", None),
                "symbol": getattr(p, "symbol", None),
                "side": getattr(p, "side", None),
                "volume_lots": str(getattr(p, "volume_lots", "")),
            }
            for p in positions
        ]

    def close_verify(self, tracked_ids: list[int]) -> None:
        """Fail loud if ANY position remains open after flat legs.

        Legs are flat by construction, so after a close round ANY open
        position on the account is residual exposure of this run —
        tracked (a close that didn't land) or untracked (hedging drift,
        the 2026-11-27 incident shape). Prints the exact residual rows
        (ids masked, HR55) and raises ResidualPositionError — no silent
        continuation, ever.
        """
        tracked = {int(pid) for pid in tracked_ids}
        open_positions = self.read_open_positions()
        if not open_positions:
            return
        residual = []
        for row in open_positions:
            try:
                row_pid = int(row.get("position_id"))
            except (TypeError, ValueError):
                row_pid = None
            residual.append((row_pid in tracked if row_pid is not None else False, row))
        for is_tracked, row in residual:
            logger.error(
                "RESIDUAL POSITION (%s): position_id=%s symbol=%s side=%s volume_lots=%s",
                "tracked-close-failed" if is_tracked else "unexpected-open",
                mask_id(row.get("position_id")),
                row.get("symbol"),
                row.get("side"),
                row.get("volume_lots"),
            )
        summary = "; ".join(
            f"position_id={mask_id(r.get('position_id'))} symbol={r.get('symbol')} "
            f"side={r.get('side')} volume_lots={r.get('volume_lots')}"
            for _, r in residual
        )
        raise ResidualPositionError(
            f"{len(residual)} residual position(s) remained open after close "
            f"— MANUAL CLEANUP REQUIRED: {summary}"
        )


# ─── Utilities ───────────────────────────────────────────────────────


def _percentile(sorted_data: list[float], pct: float) -> float:
    """Calculate percentile using nearest-rank method."""
    if not sorted_data:
        return 0.0
    n = len(sorted_data)
    if n == 1:
        return sorted_data[0]
    # Nearest-rank method
    rank = max(0, min(n - 1, int(round((pct / 100.0) * (n - 1)))))
    return sorted_data[rank]


def _parse_ts(ts: str) -> datetime:
    """Parse ISO timestamp, tolerant of trailing Z."""
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return datetime.now(timezone.utc)


def _classify_trigger(condition: str) -> str:
    """Classify the likely trigger of a spread event from condition label."""
    if "news" in condition.lower():
        return "news"
    if "session" in condition.lower():
        return "session_transition"
    return "unknown"


def _daemon_positions() -> list[dict[str, Any]] | None:
    """Best-effort broker IPC read of open positions (close-verify source).

    Lazy-import seam (mirrors ``_broker_status_probe``; tests monkeypatch
    this function — no real socket in tests). Returns the positions rows
    when the daemon ANSWERS, ``None`` when the dial is PROVEN-unreachable
    (``BrokerUnavailableError``/``OSError`` — the validation posture where
    the script owns the session). Any answered-error raises — a silent
    empty read could mask residual exposure. An ``ImportError`` also
    RAISES (card bdf8f33b LOW-2): a missing client module is a broken
    install, never a reason to silently fall back to the reconcile read.
    """
    try:
        from ctrader_broker.client import BrokerClient
        from ctrader_broker.errors import BrokerUnavailableError
    except ImportError as primary:
        try:
            from forex_bot.ctrader_broker.client import BrokerClient
            from forex_bot.ctrader_broker.errors import BrokerUnavailableError
        except ImportError as secondary:
            # Card bdf8f33b LOW-2: an ImportError is a BROKEN INSTALL, not
            # "the daemon is unreachable" — silently returning None routed
            # the close-verify read to the reconcile fallback and hid the
            # failure. Fail loud, naming both failed imports.
            raise RuntimeError(
                "close-verify position read is IMPOSSIBLE: importing "
                f"ctrader_broker.client failed ({type(primary).__name__}: "
                f"{primary}) and the fallback forex_bot.ctrader_broker.client "
                f"import failed too ({type(secondary).__name__}: {secondary}) — "
                "refusing to silently fall back to the reconcile read"
            ) from secondary
    try:
        payload = BrokerClient().positions()
    except (BrokerUnavailableError, OSError):
        return None
    positions = payload.get("positions") if isinstance(payload, dict) else None
    return list(positions) if isinstance(positions, list) else None


def _append_ledger(rows: list[dict[str, Any]], ledger_path: Path | None = None) -> None:
    """Append one JSONL row per validation leg (ids masked, HR55).

    The ledger is the post-hoc explainability source for residual
    positions — results.json alone was the 2026-11-27 blind spot.
    """
    if not rows:
        return
    ledger_path = ledger_path if ledger_path is not None else LEDGER_FILE
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with open(ledger_path, "a", encoding="utf-8") as f:
        for row in rows:
            masked = {
                k: (mask_id(v) if k.endswith("_id") and v is not None else v)
                for k, v in row.items()
            }
            f.write(json.dumps(masked, default=str) + "\n")
    logger.info("Ledger rows appended to %s", ledger_path)


def _drop_open_leg(open_legs: list[tuple[int, str]], position_id: int) -> None:
    """Remove a closed leg from the round's still-open set (idempotent)."""
    for entry in list(open_legs):
        if entry[0] == position_id:
            open_legs.remove(entry)


def _close_open_legs_defensively(
    session: FTMOBrokerSession,
    open_legs: list[tuple[int, str]],
    pair: str,
) -> None:
    """Close every still-open leg of the aborted round, defensively.

    Card bdf8f33b LOW-1: an abort (unfilled leg, failed protective amend,
    failed close) must not leave a HALF-OPEN validation position behind.
    Each still-open leg is closed at the volume it opened with; a close
    that does not land is logged LOUDLY so the residual stays visible to
    the operator and to close-verify. The caller still raises.
    """
    for position_id, side in list(open_legs):
        logger.error(
            "ABORT PATH: closing half-open leg %s (%s %s) defensively",
            mask_id(position_id), pair, side,
        )
        try:
            ok = session.close_leg(position_id, pair, DEFAULT_LOT_SIZE)
        except Exception as exc:  # noqa: BLE001 — a failed defensive close
            # must not mask the abort reason the caller is about to raise.
            logger.error(
                "defensive close of %s raised %s: %s",
                mask_id(position_id), type(exc).__name__, exc,
            )
            continue
        if not ok:
            logger.error(
                "defensive close FAILED for %s (%s %s) — residual exposure "
                "survives the abort", mask_id(position_id), pair, side,
            )
    open_legs.clear()


async def _run_flat_legs(
    session: FTMOBrokerSession,
    pairs: list[str],
    conditions: list[str],
    orders_per_condition: int,
) -> list[OrderRecord]:
    """Flat-by-construction live legs (card 008ddaa6).

    Per (condition, pair): exactly ``orders_per_condition // len(pairs)``
    orders in BUY/SELL pairs of the SAME volume; each pair is opened,
    protected (post-fill SL/TP amend), closed, and CLOSE-VERIFIED before
    the next round. An odd per-pair shape is refused loudly BEFORE any
    order — truncating an alternating loop is the 2026-11-27 defect.

    Card bdf8f33b LOW-1: an abort INSIDE a round (a leg that did not
    fill cleanly, a failed protective amend, a failed close) defensively
    closes every leg already opened in that round before refusing, so
    no half-open validation position survives an abort.
    """
    per_pair = orders_per_condition // len(pairs)
    if per_pair % 2 != 0:
        raise RuntimeError(
            f"odd per-pair order shape: {orders_per_condition} orders over "
            f"{len(pairs)} pair(s) = {per_pair} per pair — alternating legs "
            "would leave a NET RESIDUAL position; use an even shape"
        )
    rounds = per_pair // 2
    orders: list[OrderRecord] = []
    ledger_rows: list[dict[str, Any]] = []

    for condition in conditions:
        logger.info("Executing orders for condition: %s", condition)
        for pair in pairs:
            for _ in range(rounds):
                legs: list[tuple[OrderRecord, int | None]] = []
                # (position_id, side) of every leg opened in THIS round that
                # is still open — the abort path closes them all.
                open_legs: list[tuple[int, str]] = []
                for side in ("buy", "sell"):
                    record, position_id = await session.execute_leg(
                        pair=pair, side=side, volume_lots=DEFAULT_LOT_SIZE,
                        condition=condition,
                    )
                    if record.status != "filled" or position_id is None:
                        # A half-open leg is residual exposure by definition —
                        # close what this round already opened BEFORE refusing.
                        _close_open_legs_defensively(session, open_legs, pair)
                        raise RuntimeError(
                            f"leg not filled cleanly: {pair} {side} status="
                            f"{record.status} position_id={position_id!r} — "
                            "refusing to continue with a possibly-naked leg"
                        )
                    open_legs.append((position_id, side))
                    if not session.amend_protective_sl_tp(
                        position_id, pair, side, record.fill_price
                    ):
                        logger.error(
                            "protective SL/TP amend failed on %s (%s) — closing "
                            "defensively", mask_id(position_id), pair,
                        )
                        session.close_leg(position_id, pair, DEFAULT_LOT_SIZE)
                        _drop_open_leg(open_legs, position_id)
                        _close_open_legs_defensively(session, open_legs, pair)
                        raise RuntimeError(
                            f"protective SL/TP amend failed on position "
                            f"{mask_id(position_id)} ({pair} {side}) — closed "
                            "defensively; run refused"
                        )
                    legs.append((record, position_id))
                    await asyncio.sleep(0.5)  # Throttle

                for _record, position_id in legs:
                    if not session.close_leg(position_id, pair, DEFAULT_LOT_SIZE):
                        # LOW-1: a failed close must not leave the sibling leg
                        # open — close every still-open leg before refusing.
                        _close_open_legs_defensively(session, open_legs, pair)
                        raise RuntimeError(
                            f"close failed for position {mask_id(position_id)} "
                            f"({pair}) — refusing; close-verify will confirm"
                        )
                    _drop_open_leg(open_legs, position_id)
                # Close-verify after EVERY leg-pair close (read-only).
                session.close_verify([pid for _, pid in legs])

                for record, position_id in legs:
                    orders.append(record)
                    ledger_rows.append(
                        {
                            "timestamp": record.timestamp,
                            "condition": condition,
                            "pair": pair,
                            "side": record.side,
                            "position_id": position_id,
                            "fill_price": record.fill_price,
                            "slippage_pips": record.slippage_pips,
                            "spread_pips_at_execution": record.spread_pips_at_execution,
                            "volume_lots": record.volume_lots,
                            "status": record.status,
                            "closed": True,
                            "close_verified": True,
                        }
                    )
    _append_ledger(ledger_rows)
    return orders


def _write_results(result: ValidationResult, output_path: Path) -> None:
    """Write validation results to JSON."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    data = asdict(result)
    with open(output_path, "w") as f:
        json.dump(data, f, indent=2, default=str)

    logger.info("Results written to %s", output_path)


# ─── Main execution ──────────────────────────────────────────────────


async def run_validation(
    pairs: list[str],
    conditions: list[str],
    orders_per_condition: int,
    spread_sampling_duration: int,
    dry_run: bool,
    credentials_store: Path | None = DEFAULT_FTMO_STORE,
) -> ValidationResult:
    """Run the full validation pipeline.

    In dry-run mode, generates synthetic data through the same
    statistics pipeline so downstream consumers are identical.

    Live mode gate order (card 25030c8e): load credentials (store -> env,
    real env wins) -> RULE #1 broker-session gate -> live-seam preflight
    -> connect. ``--dry-run`` bypasses all three gates.
    """
    session_start = datetime.now(timezone.utc).isoformat()
    logger.info(
        "Starting FTMO broker validation | dry_run=%s | pairs=%s | conditions=%s | orders/condition=%d",
        dry_run,
        pairs,
        conditions,
        orders_per_condition,
    )

    orders: list[OrderRecord] = []
    spread_samples: list[SpreadSample] = []

    if dry_run:
        logger.info("DRY RUN — generating synthetic data (no broker connection)")
        orders = _dry_run_orders(pairs, conditions, orders_per_condition)
        spread_samples = _dry_run_spreads(pairs, conditions, samples_per_pair=30)
    else:
        try:
            # Gate 1 — credentials: the store load populates env inside
            # FTMOBrokerSession.__init__ (real env still wins), then the env
            # reads above validate the required keys.
            session = FTMOBrokerSession(credentials_store=credentials_store)
            # Gate 2 — RULE #1: never dial while the broker daemon holds the
            # server-wide session.
            _rule1_gate()
            # Gate 3 — seam preflight: refuse before connect when the feed
            # interface lacks the order-transport seams.
            validate_live_seams()
            await session.connect(pairs=pairs)

            orders = await _run_flat_legs(session, pairs, conditions, orders_per_condition)

            # Sample spreads between order batches (post-legs, still live)
            for condition in conditions:
                for pair in pairs:
                    samples = await session.sample_spread(pair, spread_sampling_duration)
                    for s in samples:
                        s.condition = condition
                    spread_samples.extend(samples)

            session.disconnect()
        except CredentialsNotAvailable as e:
            logger.error("Cannot run live validation: %s", e)
            logger.info("Use --dry-run to exercise the pipeline without credentials")
            sys.exit(1)

    # Calculate statistics
    slippage_stats = calculate_slippage_distribution(orders)
    spread_stats = calculate_spread_stats(spread_samples)
    spread_events = detect_spread_events(spread_samples)

    session_end = datetime.now(timezone.utc).isoformat()

    result = ValidationResult(
        session_start=session_start,
        session_end=session_end,
        total_orders=len(orders),
        orders=orders,
        spread_samples=spread_samples,
        spread_events=spread_events,
        slippage_stats=slippage_stats,
        spread_stats=spread_stats,
        config={
            "pairs": pairs,
            "conditions": conditions,
            "orders_per_condition": orders_per_condition,
            "spread_sampling_duration": spread_sampling_duration,
            "lot_size": DEFAULT_LOT_SIZE,
        },
        dry_run=dry_run,
    )

    _write_results(result, RESULTS_FILE)

    # Print summary
    logger.info("=" * 60)
    logger.info("FTMO Broker Validation Summary")
    logger.info("=" * 60)
    logger.info("Mode: %s", "DRY RUN" if dry_run else "LIVE")
    logger.info("Total orders: %d", len(orders))
    filled = [o for o in orders if o.status == "filled"]
    rejected = [o for o in orders if o.status == "rejected"]
    requoted = [o for o in orders if o.status == "requoted"]
    partial = [o for o in orders if o.status == "partial_fill"]
    logger.info(
        "  Filled: %d | Rejected: %d | Requoted: %d | Partial: %d",
        len(filled),
        len(rejected),
        len(requoted),
        len(partial),
    )
    logger.info("Spread samples: %d", len(spread_samples))
    logger.info("Spread events detected: %d", len(spread_events))
    for pair, stats in slippage_stats.items():
        logger.info(
            "  %s slippage: mean=%.4f pips, P95=%.4f pips, P99=%.4f pips",
            pair,
            stats["mean"],
            stats["p95"],
            stats["p99"],
        )
    logger.info("Results file: %s", RESULTS_FILE)

    return result


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="FTMO broker validation — empirical slippage/spread/requote measurement",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Generate synthetic data without broker connection",
    )
    parser.add_argument(
        "--orders",
        type=int,
        default=100,
        help=(
            "Total test orders across all conditions (default: 100). The "
            "per-pair shape MUST be even: orders // conditions // pairs must "
            "be even, otherwise the run is refused before any order "
            "(an odd shape would leave a net residual position)."
        ),
    )
    parser.add_argument(
        "--pairs",
        type=str,
        default=",".join(DEFAULT_PAIRS),
        help=(
            "Comma-separated list of pairs to test. The per-pair order shape "
            "MUST be even: orders // conditions // pairs must be even, "
            "otherwise the run is refused before any order."
        ),
    )
    parser.add_argument(
        "--conditions",
        type=str,
        default="low_volatility,news,session_open",
        help="Comma-separated condition keys: " + ", ".join(CONDITIONS.keys()),
    )
    parser.add_argument(
        "--spread-sampling-duration",
        type=int,
        default=30,
        help="Seconds of spread sampling per pair per condition (default: 30)",
    )
    parser.add_argument(
        "--credentials-store",
        type=str,
        default="data/.credentials.ftmo",
        help=(
            "FTMO credentials store path (0600, KEY=value lines); relative "
            "paths resolve against the project root (default: data/.credentials.ftmo)"
        ),
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    pairs = [p.strip().upper() for p in args.pairs.split(",")]
    conditions = [c.strip() for c in args.conditions.split(",")]

    # Validate condition names
    invalid = [c for c in conditions if c not in CONDITIONS]
    if invalid:
        logger.error("Unknown condition(s): %s. Valid: %s", invalid, list(CONDITIONS.keys()))
        sys.exit(1)

    orders_per_condition = args.orders // len(conditions)

    credentials_store = Path(args.credentials_store).expanduser()
    if not credentials_store.is_absolute():
        credentials_store = PROJECT_ROOT / credentials_store

    asyncio.run(
        run_validation(
            pairs=pairs,
            conditions=conditions,
            orders_per_condition=orders_per_condition,
            spread_sampling_duration=args.spread_sampling_duration,
            dry_run=args.dry_run,
            credentials_store=credentials_store,
        )
    )


if __name__ == "__main__":
    main()
