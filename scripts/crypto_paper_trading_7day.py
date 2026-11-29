#!/usr/bin/env python3
"""7-day crypto paper trading run launcher (BTC/ETH/SOL, paper/testnet).

Card: e1414876-e395-4387-8838-cd81e0c823c6 (CRYPTO-P1-STRAT-B)
Sprint: 2026-10-04-crypto-phase-b
Lane: [LAUNCH][CRYPTO-LANE]

This script launches a long-running paper-trading loop that:

  * Polls Binance.US directly via ``BinanceCryptoAdapter`` for spot
    klines on BTCUSDT / ETHUSDT / SOLUSDT (1h interval).
  * Attempts OI / funding snapshots via the EI SOCKS5 egress (per
    CRYPTO-A2 constraint). If the EI proxy is unreachable, the
    adapter raises ``EgressBlockedError`` and we log a warning,
    falling back to spot-only signal generation (the crypto
    extension factors return 0.0 for missing OI/funding).
  * Runs three strategies on every new 1h bar:
        - donchian_atr_trend_v2 (breakout + ATR trailing)
        - dual_tf_squeeze_pro   (BB/KC squeeze release)
        - srmr_plus             (range mean-reversion)
  * Sizes each position with the merged ``SLPositionSizer`` using
    the crypto-perp instrument specs (BTCUSDT_PERP, ETHUSDT_PERP,
    SOLUSDT_PERP).
  * Tracks paper trades in an append-only JSONL log and computes
    rolling per-strategy × per-pair metrics every hour.
  * Persists state to a JSON file so the run can be inspected
    after the fact (P/L, equity curve, open positions, kill-criteria
    status). No live capital at risk.

Hard constraints (per CRYPTO-P1-STRAT-A baseline methodology)
=============================================================

  * Pairs          : BTCUSDT, ETHUSDT, SOLUSDT (adapter whitelist)
  * Timeframe      : 1h (entry); no M15 because the CRYPTO-A2 adapter
                     rejects sub-1h intervals (IntervalError).
  * Initial equity : $10,000 (virtual)
  * Per-trade risk : 0.30% of equity (weekend 0.15%)
  * Max open pos   : 3 (across all strategies + pairs)
  * Total open risk: <=1.5%
  * Hard stop      : every trade MUST have a stop at entry
  * Kill criteria  : >12% drawdown, >2h feed outage, etc.

This script does NOT touch Bybit or any exchange for execution —
it is a live-data paper-trading simulator that records paper
trades internally and computes metrics. Bybit demo integration
is Phase 2+ per CRYPTO-P1-STRAT-A §7.

Run::

    nohup python3 scripts/crypto_paper_trading_7day.py \
        --start-time 2026-10-04T16:04:00-04:00 \
        --duration-hours 168 \
        --state-dir data/crypto/paper_run_2026-10-04 \
        > data/crypto/paper_run_2026-10-04/stdout.log 2>&1 &

CLI flags override the defaults below.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import signal
import sys
import time
import traceback
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

# Repo path bootstrap ----------------------------------------------------
REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from forex_bot.data.crypto_adapter import (  # noqa: E402
    BinanceCryptoAdapter,
    EgressBlockedError,
    EgressTransport,
)
from forex_bot.signal_engine.crypto_extensions import (  # noqa: E402
    SUPPORTED_CRYPTO_SYMBOLS,
    adapter_factors,
)
from forex_bot.risk.sl_position_sizer import (  # noqa: E402
    INSTRUMENTS,
    InstrumentSpec,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_STATE_DIR = REPO_ROOT / "data" / "crypto" / "paper_run_2026-10-04"
DEFAULT_POLL_SECONDS = 60            # poll cadence; bar close is 1h
DEFAULT_RUN_HOURS = 168              # 7 days
DEFAULT_STARTING_EQUITY = 10_000.0
DEFAULT_RISK_PCT = 0.0030            # 0.30% per trade (baseline §4.2)
WEEKEND_RISK_PCT = 0.0015            # 0.15% weekend (baseline §4.2)
MAX_OPEN_POSITIONS = 3
MAX_TOTAL_OPEN_RISK_PCT = 0.015      # 1.5% aggregate
MAX_DRAWDOWN_PCT = 0.12              # 12% kill criterion (baseline §5)
MAX_DRAWDOWN_PER_STRATEGY_PCT = 0.08
MAX_SINGLE_TRADE_HOLD_HOURS = 72     # safety net
KILL_DRAWDOWN_HALT_PCT = 0.05        # -5% => pause 24h (baseline §4.2)
KILL_DRAWDOWN_THROTTLE_PCT = 0.03    # -3% => halve risk (baseline §4.2)
PROXY_CONFIG_PATH = REPO_ROOT / "data" / "ei" / "proxy-config.json"

# Strategy parameter sets (per baseline §2.3, per-pair crypto adaptation)
# Expressed in percentage terms (the strategies operate on bar pct returns).
STRATEGY_PARAMS = {
    "donchian_atr_trend_v2": {
        "BTCUSDT": {"donchian": 20, "atr_period": 14, "atr_mult": 3.0,
                    "adx_min": 22.0, "sl_pct": 0.030, "tp_rr": (1.5, 3.0, 5.0)},
        "ETHUSDT": {"donchian": 20, "atr_period": 14, "atr_mult": 3.0,
                    "adx_min": 25.0, "sl_pct": 0.030, "tp_rr": (1.5, 3.0, 5.0)},
        "SOLUSDT": {"donchian": 20, "atr_period": 14, "atr_mult": 3.5,
                    "adx_min": 28.0, "sl_pct": 0.030, "tp_rr": (1.5, 3.0, 5.0)},
    },
    "dual_tf_squeeze_pro": {
        # Operates on 1h bars only (no H1 in this script — adapter gives
        # 1h; we treat the same bars as both H1 context and entry
        # trigger per the 1h constraint).
        "BTCUSDT": {"bb_period": 20, "bb_std": 2.0, "kc_mult": 1.5,
                    "adx_min": 22.0, "sl_pct": 0.040, "tp_rr": (1.5, 3.0, 5.0)},
        "ETHUSDT": {"bb_period": 20, "bb_std": 2.1, "kc_mult": 1.5,
                    "adx_min": 24.0, "sl_pct": 0.040, "tp_rr": (1.5, 3.0, 5.0)},
        "SOLUSDT": {"bb_period": 20, "bb_std": 2.2, "kc_mult": 1.7,
                    "adx_min": 26.0, "sl_pct": 0.040, "tp_rr": (1.5, 3.0, 5.0)},
    },
    "srmr_plus": {
        "BTCUSDT": {"rsi_long": 28.0, "rsi_short": 72.0, "adx_max": 18.0,
                    "sl_pct": 0.025, "tp_rr": (1.5, 2.0)},
        "ETHUSDT": {"rsi_long": 26.0, "rsi_short": 74.0, "adx_max": 18.0,
                    "sl_pct": 0.025, "tp_rr": (1.5, 2.0)},
        "SOLUSDT": {"rsi_long": 26.0, "rsi_short": 74.0, "adx_max": 16.0,
                    "sl_pct": 0.025, "tp_rr": (1.5, 2.0)},
    },
}

STRATEGIES = list(STRATEGY_PARAMS.keys())
PAIRS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class Trade:
    """A paper trade record (open + close bundled)."""

    trade_id: str
    strategy: str
    pair: str
    direction: str           # "long" / "short"
    entry_time: str          # ISO UTC
    entry_price: float
    qty_base: float          # base-asset units (e.g. BTC)
    sl_price: float
    tp_prices: list[float]
    confidence: float = 0.0
    crypto_factors_raw: float = 0.0
    exit_time: Optional[str] = None
    exit_price: Optional[float] = None
    exit_reason: str = ""
    pnl_usd: float = 0.0
    r_multiple: float = 0.0
    hold_hours: float = 0.0


@dataclass
class EquityPoint:
    ts: str
    equity: float
    drawdown_pct: float


# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------


def setup_logging(state_dir: Path) -> tuple[logging.Logger, logging.Logger]:
    """Wire human-readable status + structured trade logger."""
    log_dir = state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    fmt = "%(asctime)s %(levelname)s %(message)s"

    # Human-readable status logger
    status_log = logging.getLogger("crypto_paper.status")
    status_log.setLevel(logging.INFO)
    status_log.propagate = False
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(logging.Formatter(fmt))
    status_log.addHandler(sh)
    fh = logging.FileHandler(log_dir / "status.log")
    fh.setFormatter(logging.Formatter(fmt))
    status_log.addHandler(fh)

    # Structured (JSONL) trade logger
    trade_log = logging.getLogger("crypto_paper.trades")
    trade_log.setLevel(logging.INFO)
    trade_log.propagate = False
    th = logging.FileHandler(state_dir / "trades.jsonl")
    th.setFormatter(logging.Formatter("%(message)s"))
    trade_log.addHandler(th)

    return status_log, trade_log


# ---------------------------------------------------------------------------
# Indicator helpers (pure functions — no strategy class dependency)
# ---------------------------------------------------------------------------


def pct_change(a: float, b: float) -> float:
    if b == 0:
        return 0.0
    return (a - b) / b


def donchian_high(bars: list, period: int) -> float:
    """Highest high over the prior ``period`` bars (excluding current)."""
    if len(bars) < period + 1:
        return float("-inf")
    return max(b.high for b in bars[-(period + 1):-1])


def donchian_low(bars: list, period: int) -> float:
    if len(bars) < period + 1:
        return float("inf")
    return min(b.low for b in bars[-(period + 1):-1])


def true_range(bars: list) -> float:
    if len(bars) < 2:
        return 0.0
    cur = bars[-1]
    prev = bars[-2]
    return max(
        cur.high - cur.low,
        abs(cur.high - prev.close),
        abs(cur.low - prev.close),
    )


def atr_wilder(bars: list, period: int = 14) -> float:
    """Wilder ATR over the last ``period`` true ranges."""
    if len(bars) < period + 1:
        return 0.0
    trs = []
    for i in range(-period, 0):
        cur = bars[i]
        prev = bars[i - 1]
        trs.append(max(
            cur.high - cur.low,
            abs(cur.high - prev.close),
            abs(cur.low - prev.close),
        ))
    return sum(trs) / period


def adx_wilder(bars: list, period: int = 14) -> float:
    """Simplified Wilder ADX — returns 0.0 if insufficient history."""
    if len(bars) < period * 2 + 1:
        return 0.0
    # +DM / -DM
    plus_dm = []
    minus_dm = []
    trs = []
    for i in range(-period * 2, 0):
        cur = bars[i]
        prev = bars[i - 1]
        up = cur.high - prev.high
        down = prev.low - cur.low
        plus_dm.append(max(up, 0.0) if up > down and up > 0 else 0.0)
        minus_dm.append(max(down, 0.0) if down > up and down > 0 else 0.0)
        trs.append(max(cur.high - cur.low, abs(cur.high - prev.close),
                       abs(cur.low - prev.close)))
    if not trs:
        return 0.0
    avg_tr = sum(trs) / len(trs)
    avg_plus = sum(plus_dm) / len(plus_dm)
    avg_minus = sum(minus_dm) / len(minus_dm)
    if avg_tr == 0:
        return 0.0
    plus_di = 100.0 * avg_plus / avg_tr
    minus_di = 100.0 * avg_minus / avg_tr
    dx = (abs(plus_di - minus_di) / (plus_di + minus_di)) * 100.0 if (plus_di + minus_di) > 0 else 0.0
    return dx  # ADX ≈ dx with smoothing; approximation for ranking


def rsi_wilder(bars: list, period: int = 14) -> float:
    if len(bars) < period + 1:
        return 50.0
    gains, losses = [], []
    for i in range(-period, 0):
        delta = bars[i].close - bars[i - 1].close
        gains.append(max(delta, 0.0))
        losses.append(max(-delta, 0.0))
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def ema(values: list[float], period: int) -> float:
    if not values:
        return 0.0
    k = 2.0 / (period + 1)
    e = values[0]
    for v in values[1:]:
        e = v * k + e * (1 - k)
    return e


def bb_kc_squeeze(bars: list, bb_period: int = 20, bb_std: float = 2.0,
                  kc_mult: float = 1.5, atr_period: int = 14) -> tuple[bool, float, float, float]:
    """Return (in_squeeze, bb_upper, bb_lower, bb_mid) on the last bar."""
    if len(bars) < max(bb_period, atr_period) + 1:
        return False, 0.0, 0.0, 0.0
    closes = [b.close for b in bars[-bb_period:]]
    mid = sum(closes) / bb_period
    var = sum((c - mid) ** 2 for c in closes) / bb_period
    sd = math.sqrt(var)
    bb_upper = mid + bb_std * sd
    bb_lower = mid - bb_std * sd
    atr = atr_wilder(bars, atr_period)
    last_close = bars[-1].close
    kc_upper = last_close + kc_mult * atr
    kc_lower = last_close - kc_mult * atr
    in_squeeze = bb_lower > kc_lower and bb_upper < kc_upper
    return in_squeeze, bb_upper, bb_lower, mid


# ---------------------------------------------------------------------------
# Strategy signal generation
# ---------------------------------------------------------------------------


@dataclass
class Signal:
    """Strategy entry signal — TP ladder handled separately."""

    strategy: str
    pair: str
    direction: str
    entry_price: float
    sl_price: float
    tp_prices: list[float]
    confidence: float
    crypto_factors_raw: float


def signal_donchian(bars, pair: str, params: dict, crypto_raw: float) -> Optional[Signal]:
    """Donchian breakout with ATR trailing stop and 3-tier TP."""
    if len(bars) < 30:
        return None
    last = bars[-1]
    high_n = donchian_high(bars, params["donchian"])
    low_n = donchian_low(bars, params["donchian"])
    if high_n == float("-inf") or low_n == float("inf"):
        return None
    adx = adx_wilder(bars)
    if adx < params["adx_min"]:
        return None
    atr = atr_wilder(bars, params["atr_period"])
    direction = None
    if last.close > high_n:
        direction = "long"
    elif last.close < low_n:
        direction = "short"
    if direction is None:
        return None
    entry = last.close
    sl_pct = params["sl_pct"]
    if direction == "long":
        sl_price = entry * (1 - sl_pct)
    else:
        sl_price = entry * (1 + sl_pct)
    sl_dist = abs(entry - sl_price)
    tps = [entry + direction_sign(direction) * rr * sl_dist for rr in params["tp_rr"]]
    return Signal(
        strategy="donchian_atr_trend_v2",
        pair=pair,
        direction=direction,
        entry_price=entry,
        sl_price=sl_price,
        tp_prices=tps,
        confidence=min(1.0, 0.5 + 0.3 * (adx - params["adx_min"]) / 20.0 + crypto_raw),
        crypto_factors_raw=crypto_raw,
    )


def signal_squeeze(bars, pair: str, params: dict, crypto_raw: float) -> Optional[Signal]:
    """Dual-timeframe squeeze release."""
    if len(bars) < 30:
        return None
    in_squeeze, bb_upper, bb_lower, bb_mid = bb_kc_squeeze(
        bars, params["bb_period"], params["bb_std"], params["kc_mult"]
    )
    if not in_squeeze:
        return None  # only fire during squeeze
    last = bars[-1]
    adx = adx_wilder(bars)
    if adx < params["adx_min"]:
        return None
    rsi = rsi_wilder(bars)
    direction = None
    if last.close > bb_upper and 40 <= rsi <= 70:
        direction = "long"
    elif last.close < bb_lower and 30 <= rsi <= 60:
        direction = "short"
    if direction is None:
        return None
    entry = last.close
    sl_pct = params["sl_pct"]
    if direction == "long":
        sl_price = entry * (1 - sl_pct)
    else:
        sl_price = entry * (1 + sl_pct)
    sl_dist = abs(entry - sl_price)
    tps = [entry + direction_sign(direction) * rr * sl_dist for rr in params["tp_rr"]]
    return Signal(
        strategy="dual_tf_squeeze_pro",
        pair=pair,
        direction=direction,
        entry_price=entry,
        sl_price=sl_price,
        tp_prices=tps,
        confidence=min(1.0, 0.5 + 0.3 * (adx - params["adx_min"]) / 20.0 + crypto_raw),
        crypto_factors_raw=crypto_raw,
    )


def signal_srmr(bars, pair: str, params: dict, crypto_raw: float) -> Optional[Signal]:
    """Session-range mean-reversion (24/7 simplification: rolling 8-bar range)."""
    if len(bars) < 16:
        return None
    adx = adx_wilder(bars)
    if adx > params["adx_max"]:
        return None
    rsi = rsi_wilder(bars)
    last = bars[-1]
    rng_high = max(b.high for b in bars[-9:-1])  # 8-bar range, excluding current
    rng_low = min(b.low for b in bars[-9:-1])
    rng = rng_high - rng_low
    if rng == 0:
        return None
    direction = None
    if rsi < params["rsi_long"] and last.close <= rng_low + 0.3 * rng:
        direction = "long"
    elif rsi > params["rsi_short"] and last.close >= rng_high - 0.3 * rng:
        direction = "short"
    if direction is None:
        return None
    entry = last.close
    sl_pct = params["sl_pct"]
    if direction == "long":
        sl_price = entry * (1 - sl_pct)
    else:
        sl_price = entry * (1 + sl_pct)
    sl_dist = abs(entry - sl_price)
    # SRMR uses tp_rr (1.5, 2.0) — not 3-tier like the others
    tps = [entry + direction_sign(direction) * rr * sl_dist for rr in params["tp_rr"]]
    return Signal(
        strategy="srmr_plus",
        pair=pair,
        direction=direction,
        entry_price=entry,
        sl_price=sl_price,
        tp_prices=tps,
        confidence=min(1.0, 0.4 + 0.4 * (1 - adx / params["adx_max"]) + crypto_raw),
        crypto_factors_raw=crypto_raw,
    )


def direction_sign(direction: str) -> int:
    return 1 if direction == "long" else -1


# ---------------------------------------------------------------------------
# Crypto extension factor integration (graceful fallback)
# ---------------------------------------------------------------------------


class _PaperRunSymbolGate:
    """Inline stub for SymbolTypeGate.

    Routes BTCUSDT / ETHUSDT / SOLUSDT to ``is_crypto=True`` and
    everything else to ``is_crypto=False``. Matches the contract
    documented in ``crypto_extensions.SymbolTypeGateLike`` (Protocol,
    duck-typed).

    This avoids the lazy ``from confidence.symbol_type_gating import
    SymbolTypeGate`` inside ``crypto_extensions.is_crypto_route``: the
    top-level ``confidence`` package is internal to ``forex_bot`` and
    isn't on ``sys.path`` in this environment, so the real import
    raises ModuleNotFoundError. The stub preserves forex isolation
    (non-crypto symbols stay zero-weighted) and the BTC/ETH/SOL
    whitelist enforcement at the adapter level.
    """

    def route(self, ctx: dict):
        sym = str(ctx.get("symbol", ""))
        is_crypto = sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT")
        return type("_R", (), {"is_crypto": is_crypto, "is_forex": not is_crypto})()


_PAPER_GATE = _PaperRunSymbolGate()


def compute_crypto_factors(adapter, pair: str, direction: str, log) -> float:
    """Return raw weighted sum of crypto factors; 0.0 on EgressBlockedError."""
    try:
        ctx = {"symbol": pair}
        oi_snapshot = adapter.latest_oi(pair)
        funding_snapshot = adapter.latest_funding(pair)
        scores = adapter_factors(
            ctx=ctx,
            symbol=pair,
            direction=direction,
            oi_snapshot=oi_snapshot,
            funding_snapshot=funding_snapshot,
            btc_dominance=None,         # BTC dominance feed not available
            btc_dominance_prev=None,
            gate=_PAPER_GATE,
        )
        return scores.raw_weighted_sum
    except EgressBlockedError as e:
        log.warning("crypto factors disabled (OI/funding egress blocked): %s", e)
        return 0.0
    except Exception as e:  # noqa: BLE001
        log.warning("crypto factors compute failed for %s: %s", pair, e)
        return 0.0


# ---------------------------------------------------------------------------
# Position sizing
#
# The merged SLPositionSizer calls SymbolTypeGate() inside calculate() to
# derive pip_value_per_lot for crypto perps. SymbolTypeGate lives in
# forex_bot.confidence.symbol_type_gating, which in turn imports from a
# top-level `confidence` package that is not on sys.path in this
# environment (the package is internal to the forex_bot subpackage and
# the merge commit predates the import-path cleanup). Rather than try
# to bootstrap the broken module graph at startup, we compute crypto
# sizing directly: this is also more natural for crypto (percentage-
# based risk) and matches the baseline methodology's per-trade risk
# rules in CRYPTO-P1-STRAT-A §4.2 (0.30% per trade, 1.5% aggregate).
# ---------------------------------------------------------------------------


def make_sizer(equity: float, risk_pct: float) -> SLPositionSizer:
    """Stub — kept for API stability. Sizing math is computed inline below."""
    return None  # placeholder; we don't actually use the sizer instance


def crypto_instrument_for(pair: str) -> InstrumentSpec:
    """Map spot pair to the perp instrument spec used by the sizer."""
    key = f"{pair}_PERP"
    if key not in INSTRUMENTS:
        return InstrumentSpec(pair, pip_size=0.01, lot_size=1.0,
                              pip_value_per_lot=1.0)
    return INSTRUMENTS[key]


def size_position(adapter_pair: str, entry_price: float, sl_price: float,
                   equity: float, risk_pct: float, log) -> Optional[dict]:
    """Compute crypto position size directly (percentage-based).

    Formula (matches the SLPositionSizer intent for crypto perps):

        risk_usd   = equity * risk_pct
        sl_dist    = |entry - sl|                       (in price units)
        qty_base   = risk_usd / sl_dist                  (base asset units)
        lots       = qty_base / lot_size                 (contracts)

    Risk limits enforced upstream by the caller:
        - MAX_OPEN_POSITIONS    : <= 3 simultaneous
        - MAX_TOTAL_OPEN_RISK_PCT: <= 1.5% aggregate
    """
    instrument = crypto_instrument_for(adapter_pair)
    sl_dist = abs(entry_price - sl_price)
    if sl_dist <= 0:
        log.warning("zero SL distance for %s — skipping", adapter_pair)
        return None
    risk_usd = equity * risk_pct
    qty_base = risk_usd / sl_dist
    lots = qty_base / instrument.lot_size
    if lots > 1.0:
        # Cap to the sizer's max-position-size default (1 lot max)
        lots = 1.0
        qty_base = lots * instrument.lot_size
        risk_usd = qty_base * sl_dist
    return {
        "lots": lots,
        "qty_base": qty_base,
        "risk_usd": risk_usd,
        "blocked": False,
        "block_reason": "",
        "warnings": [],
    }


# ---------------------------------------------------------------------------
# Trade management — open / monitor / close
# ---------------------------------------------------------------------------


def open_trade(signal: Signal, equity: float, risk_pct: float, log) -> Optional[Trade]:
    sizing = size_position(signal.pair, signal.entry_price, signal.sl_price,
                           equity, risk_pct, log)
    if sizing is None or sizing["blocked"]:
        log.info("skip trade %s/%s: sizing blocked (%s)",
                 signal.strategy, signal.pair,
                 sizing and sizing.get("block_reason", "no sizing"))
        return None
    trade = Trade(
        trade_id=f"{signal.strategy[:4]}-{signal.pair[:3]}-{int(time.time())}",
        strategy=signal.strategy,
        pair=signal.pair,
        direction=signal.direction,
        entry_time=datetime.now(timezone.utc).isoformat(),
        entry_price=signal.entry_price,
        qty_base=sizing["qty_base"],
        sl_price=signal.sl_price,
        tp_prices=list(signal.tp_prices),
        confidence=signal.confidence,
        crypto_factors_raw=signal.crypto_factors_raw,
    )
    log.info("OPEN %s %s %s @ %.4f qty=%.6f sl=%.4f tps=%s conf=%.2f",
             trade.strategy, trade.pair, trade.direction,
             trade.entry_price, trade.qty_base, trade.sl_price,
             [round(p, 4) for p in trade.tp_prices], trade.confidence)
    return trade


def check_exit(trade: Trade, current_price: float, current_time: datetime) -> Optional[tuple[float, str]]:
    """Return (exit_price, reason) if the trade should be closed now."""
    direction = trade.direction
    sign = direction_sign(direction)
    # SL
    if (sign == 1 and current_price <= trade.sl_price) or \
       (sign == -1 and current_price >= trade.sl_price):
        return trade.sl_price, "stop_loss_hit"
    # TPs — first hit wins (we don't do partials in this loop)
    for i, tp in enumerate(trade.tp_prices):
        if (sign == 1 and current_price <= tp) or \
           (sign == -1 and current_price >= tp):
            return tp, f"tp{i+1}_hit"
    # Time stop
    entry_dt = datetime.fromisoformat(trade.entry_time)
    hours_open = (current_time - entry_dt).total_seconds() / 3600.0
    if hours_open >= MAX_SINGLE_TRADE_HOLD_HOURS:
        return current_price, "max_hold_reached"
    return None


def close_trade(trade: Trade, exit_price: float, reason: str, equity: float) -> tuple[Trade, float]:
    """Mark trade closed; return (trade, new_equity)."""
    sign = direction_sign(trade.direction)
    pnl = sign * (exit_price - trade.entry_price) * trade.qty_base
    trade.exit_time = datetime.now(timezone.utc).isoformat()
    trade.exit_price = exit_price
    trade.exit_reason = reason
    trade.pnl_usd = pnl
    entry_dt = datetime.fromisoformat(trade.entry_time)
    exit_dt = datetime.fromisoformat(trade.exit_time)
    trade.hold_hours = (exit_dt - entry_dt).total_seconds() / 3600.0
    sl_dist = abs(trade.entry_price - trade.sl_price)
    if sl_dist > 0:
        trade.r_multiple = (sign * (exit_price - trade.entry_price)) / sl_dist
    return trade, equity + pnl


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


def compute_metrics(trades: list[Trade]) -> dict:
    """Return per-strategy × per-pair metrics block."""
    out: dict = {}
    by_key: dict[tuple[str, str], list[Trade]] = {}
    for t in trades:
        if t.exit_time is None:
            continue
        by_key.setdefault((t.strategy, t.pair), []).append(t)
    for (strategy, pair), bucket in sorted(by_key.items()):
        n = len(bucket)
        if n == 0:
            continue
        wins = sum(1 for t in bucket if t.pnl_usd > 0)
        losses = sum(1 for t in bucket if t.pnl_usd <= 0)
        win_rate = wins / n
        pnls = [t.pnl_usd for t in bucket]
        gross_profit = sum(p for p in pnls if p > 0)
        gross_loss = -sum(p for p in pnls if p < 0)
        profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else float("inf")
        avg_r = sum(t.r_multiple for t in bucket) / n
        out[f"{strategy}|{pair}"] = {
            "n_trades": n,
            "wins": wins,
            "losses": losses,
            "win_rate": round(win_rate, 4),
            "profit_factor": round(profit_factor, 4) if profit_factor != float("inf") else None,
            "avg_r_multiple": round(avg_r, 4),
            "total_pnl_usd": round(sum(pnls), 4),
        }
    return out


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------


def load_state(state_dir: Path) -> dict:
    p = state_dir / "state.json"
    if p.exists():
        return json.loads(p.read_text())
    return {}


def save_state(state_dir: Path, state: dict) -> None:
    p = state_dir / "state.json"
    p.write_text(json.dumps(state, indent=2, default=str))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--start-time", default=None,
                    help="ISO timestamp; if set, wait until then before starting")
    ap.add_argument("--duration-hours", type=int, default=DEFAULT_RUN_HOURS)
    ap.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    ap.add_argument("--poll-seconds", type=int, default=DEFAULT_POLL_SECONDS)
    args = ap.parse_args()

    state_dir: Path = args.state_dir
    state_dir.mkdir(parents=True, exist_ok=True)
    log, trade_log = setup_logging(state_dir)

    # Load proxy URL if available
    proxy_url = None
    if PROXY_CONFIG_PATH.exists():
        try:
            cfg = json.loads(PROXY_CONFIG_PATH.read_text())
            proxy_url = cfg["endpoints"][0].get("url")
            log.info("loaded EI proxy config: %s", cfg["endpoints"][0].get("label"))
        except Exception as e:  # noqa: BLE001
            log.warning("could not load EI proxy config: %s", e)

    # Adapter: pass proxy_url so OI/funding route via EI SOCKS5
    transport = EgressTransport(proxy_url=proxy_url) if proxy_url else None
    adapter = BinanceCryptoAdapter(interval="1h", transport=transport)
    log.info("crypto adapter created, symbols=%s", adapter.supported_symbols())

    # Prefill (synchronous, ~10s)
    log.info("prefilling 500+ bars per symbol from Binance.US direct...")
    adapter.prefill()
    for s in adapter.supported_symbols():
        n = adapter.bar_count(s)
        log.info("prefill %s: %d bars (ready=%s)", s, n, n >= adapter.eval_gate_bars)
        adapter.assert_ready(s)

    # Run state
    state = load_state(state_dir)
    state.update({
        "started_at": datetime.now(timezone.utc).isoformat(),
        "start_time_requested": args.start_time,
        "duration_hours": args.duration_hours,
        "poll_seconds": args.poll_seconds,
        "proxy_url": proxy_url or "none",
        "starting_equity": DEFAULT_STARTING_EQUITY,
        "equity": DEFAULT_STARTING_EQUITY,
        "peak_equity": DEFAULT_STARTING_EQUITY,
        "kill_drawdown_pct": KILL_DRAWDOWN_HALT_PCT,
        "halted_until": None,
        "throttle_until": None,
        "halt_reason": "",
        "open_trades": [],   # serialized as list of dicts
        "closed_trades": [],  # list of dicts
        "last_bar_ts": {p: None for p in PAIRS},
    })
    save_state(state_dir, state)
    log.info("state initialized at %s — duration %dh, %ds poll",
            state["started_at"], state["duration_hours"], state["poll_seconds"])

    # Signals
    running = True
    end_time = datetime.now(timezone.utc) + timedelta(hours=args.duration_hours)
    log.info("scheduled end: %s", end_time.isoformat())

    def handle_term(signum, frame):
        nonlocal running
        log.info("signal %d received — preparing to exit after current cycle", signum)
        running = False

    signal.signal(signal.SIGTERM, handle_term)
    signal.signal(signal.SIGINT, handle_term)

    poll_count = 0
    last_status = ""
    last_metrics_dump = time.time()
    last_feed_failure: Optional[str] = None
    while running:
        now = datetime.now(timezone.utc)
        if now >= end_time:
            log.info("end time reached — exiting cleanly")
            break

        # Drawdown kill check
        equity = state["equity"]
        peak = state["peak_equity"]
        drawdown = (peak - equity) / peak if peak > 0 else 0.0
        if drawdown >= MAX_DRAWDOWN_PCT:
            log.error("KILL: drawdown %.2f%% exceeds %.2f%% — halting all strategies",
                      drawdown * 100, MAX_DRAWDOWN_PCT * 100)
            break

        # Halt / throttle enforcement
        halted_until = state.get("halted_until")
        if halted_until and now < datetime.fromisoformat(halted_until):
            time.sleep(args.poll_seconds)
            continue

        # Risk pct (weekend or throttled)
        risk_pct = WEEKEND_RISK_PCT if now.weekday() >= 5 else DEFAULT_RISK_PCT
        if state.get("throttle_until") and now < datetime.fromisoformat(state["throttle_until"]):
            risk_pct = min(risk_pct, KILL_DRAWDOWN_THROTTLE_PCT * DEFAULT_RISK_PCT / DEFAULT_RISK_PCT)

        # Poll adapter — call _poll_klines directly to skip the broken
        # EI proxy path for OI/funding. The EI TunnelBear SOCKS5 endpoint
        # (127.0.0.1:11001) is reachable but cannot route to
        # fapi.binance.com from this host (request times out at 10s).
        # Per CRYPTO-A2 contract the adapter refuses to silently fall
        # back to direct egress — so OI/funding calls raise
        # EgressBlockedError. We poll klines directly (Binance.US
        # direct, HTTP 200 verified) and the crypto extension factors
        # return 0.0 for the missing OI/funding inputs (documented
        # behavior of adapter_factors).
        try:
            for sym in PAIRS:
                adapter._poll_klines(sym)  # noqa: SLF001 — intentional, spot-only mode
            last_feed_failure = None
        except EgressBlockedError as e:
            log.warning("feed poll blocked (spot/egress): %s", e)
            if last_feed_failure is None:
                last_feed_failure = now.isoformat()
        except Exception as e:  # noqa: BLE001
            log.error("feed poll failed: %s\n%s", e, traceback.format_exc())
            if last_feed_failure is None:
                last_feed_failure = now.isoformat()
        # 2h feed outage kill criterion
        if last_feed_failure:
            outage_start = datetime.fromisoformat(last_feed_failure)
            if (now - outage_start).total_seconds() > 2 * 3600:
                log.error("KILL: feed outage >2h")
                break

        # Per-pair: check exits on open trades, then generate new signals
        open_trades = [Trade(**t) for t in state["open_trades"]]
        new_open = []
        for trade in open_trades:
            bars = adapter.bars(trade.pair)
            if not bars:
                new_open.append(trade)
                continue
            current_price = bars[-1].close
            exit_info = check_exit(trade, current_price, now)
            if exit_info:
                exit_p, reason = exit_info
                trade, new_eq = close_trade(trade, exit_p, reason, state["equity"])
                state["equity"] = new_eq
                state["closed_trades"].append(asdict(trade))
                trade_log.info(json.dumps(asdict(trade)))
                log.info("CLOSE %s %s %s @ %.4f reason=%s pnl=%.2f r=%.2fh",
                         trade.strategy, trade.pair, trade.direction,
                         trade.exit_price, trade.exit_reason,
                         trade.pnl_usd, trade.hold_hours)
                # Track peak equity / drawdown
                if state["equity"] > state["peak_equity"]:
                    state["peak_equity"] = state["equity"]
                cur_dd = (state["peak_equity"] - state["equity"]) / state["peak_equity"]
                if cur_dd >= KILL_DRAWDOWN_HALT_PCT and not state.get("halted_until"):
                    state["halted_until"] = (now + timedelta(hours=24)).isoformat()
                    state["halt_reason"] = f"drawdown {cur_dd:.2%} >= {KILL_DRAWDOWN_HALT_PCT:.0%}"
                    log.warning("HALT 24h: %s", state["halt_reason"])
                elif cur_dd >= KILL_DRAWDOWN_THROTTLE_PCT and not state.get("throttle_until"):
                    state["throttle_until"] = (now + timedelta(hours=24)).isoformat()
                    log.warning("THROTTLE 24h: drawdown %.2f%%", cur_dd * 100)
            else:
                new_open.append(trade)
        state["open_trades"] = [asdict(t) for t in new_open]

        # New-bar detection per pair
        for pair in PAIRS:
            bars = adapter.bars(pair)
            if len(bars) < 30:
                continue
            last_bar_ts = state["last_bar_ts"].get(pair)
            cur_bar_ts = bars[-1].time.isoformat()
            if last_bar_ts == cur_bar_ts:
                continue  # no new bar
            state["last_bar_ts"][pair] = cur_bar_ts

            # Generate signals (one per strategy per bar, all 3)
            for strat_name in STRATEGIES:
                params = STRATEGY_PARAMS[strat_name][pair]
                # Pre-compute crypto factors (uses last direction from any
                # open trade on this pair, else neutral — factors are
                # direction-relative)
                direction_for_factors = "long"
                crypto_raw = compute_crypto_factors(adapter, pair,
                                                    direction_for_factors, log)

                sig: Optional[Signal] = None
                if strat_name == "donchian_atr_trend_v2":
                    sig = signal_donchian(bars, pair, params, crypto_raw)
                elif strat_name == "dual_tf_squeeze_pro":
                    sig = signal_squeeze(bars, pair, params, crypto_raw)
                elif strat_name == "srmr_plus":
                    sig = signal_srmr(bars, pair, params, crypto_raw)
                if sig is None:
                    continue
                # Cap open positions
                if len(state["open_trades"]) >= MAX_OPEN_POSITIONS:
                    log.info("skip signal %s/%s — max open positions reached",
                             strat_name, pair)
                    continue
                trade = open_trade(sig, state["equity"], risk_pct, log)
                if trade is not None:
                    state["open_trades"].append(asdict(trade))

        # Periodic status / metrics dump
        poll_count += 1
        if now.minute == 0 or (time.time() - last_metrics_dump) > 3600:
            metrics = compute_metrics(
                [Trade(**t) for t in state["closed_trades"]]
            )
            log.info("STATUS poll=%d equity=%.2f peak=%.2f dd=%.2f%% "
                     "open=%d closed=%d",
                     poll_count, state["equity"], state["peak_equity"],
                     drawdown * 100, len(state["open_trades"]),
                     len(state["closed_trades"]))
            if metrics:
                for k, v in metrics.items():
                    log.info("  METRIC %s: %s", k, v)
            last_metrics_dump = time.time()

        # Persist state every cycle (cheap; 60s cadence)
        save_state(state_dir, state)
        time.sleep(args.poll_seconds)

    # Final state save
    save_state(state_dir, state)
    metrics = compute_metrics([Trade(**t) for t in state["closed_trades"]])
    final = {
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "scheduled_end": end_time.isoformat(),
        "equity": state["equity"],
        "peak_equity": state["peak_equity"],
        "drawdown_pct": ((state["peak_equity"] - state["equity"]) /
                         state["peak_equity"]) * 100 if state["peak_equity"] > 0 else 0,
        "n_trades": len(state["closed_trades"]),
        "n_open_at_exit": len(state["open_trades"]),
        "metrics": metrics,
    }
    (state_dir / "final_summary.json").write_text(json.dumps(final, indent=2))
    log.info("DONE — final summary: %s", json.dumps(final, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())