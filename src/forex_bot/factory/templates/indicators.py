"""Pure indicator + confidence-feature math for template-library v2 (card 741308db).

Single source for the six numeric confidence features every wave-2 signal
emits — ``rsi, mfi, bb_z, bandwidth_pct, htf_trend_score, killzone_flag``
— and for the indicator math the five new factory strategies gate on
(RSI, MFI, Bollinger bands/bandwidth, synthetic-HTF trend).

Design constraints:

* PURE and deterministic — no wall-clock, no I/O, no randomness; the same
  bars always produce the same features (byte-identical regen depends on
  this only via the grid, but testability depends on it everywhere).
* Backtest-only: this module is factory-side plumbing for template
  strategies; the live trading strategies are untouched (card rule: NO
  live-trading changes).
* All feature values are plain floats (NaN is never emitted — missing
  indicator state degrades to documented neutral values).
* MFI volume fallback: when every bar in the MFI window carries zero
  volume (some XAUUSD exports have none), the Money Flow Index uses
  ``|close - open|`` as a documented range-weighted pseudo-volume so the
  family stays testable and comparable; the fallback is per-window and
  never mixes with real volume.
"""

from __future__ import annotations

import math
from typing import Sequence

from backtest.types import Bar, SessionType

__all__ = [
    "FEATURE_KEYS",
    "PIP_SIZES",
    "adx",
    "bandwidth_percentile_rank",
    "bollinger",
    "bollinger_bandwidth_series",
    "compute_feature_vector",
    "ema_series",
    "htf_trend_score",
    "infer_tf_minutes",
    "killzone_flag",
    "mfi",
    "pip_size",
    "rsi",
]

#: The six numeric confidence features emitted with every wave-2 signal.
FEATURE_KEYS: tuple[str, ...] = (
    "rsi",
    "mfi",
    "bb_z",
    "bandwidth_pct",
    "htf_trend_score",
    "killzone_flag",
)

#: Per-symbol pip resolution (mirrors strategies' _resolve_pip_size).
#: USDJPY (JPY quote, digits=3 pip position 2) = 0.01 — card 412d4fa3:
#: the 0.0001 default made every USDJPY v2 SL 10x too tight (0.3 real pips),
#: lot ~16.6k, margin > balance -> 100% of WF trades dropped pre-costing.
PIP_SIZES: dict[str, float] = {"XAUUSD": 0.1, "USDJPY": 0.01}

#: Sessions treated as killzones for ``killzone_flag`` (determine_session).
KILLZONE_SESSIONS = frozenset(
    {SessionType.LONDON, SessionType.NY_AM, SessionType.NY_PM}
)


def pip_size(symbol: str) -> float:
    return PIP_SIZES.get(symbol.upper(), 0.0001)


def ema_series(values: Sequence[float], period: int) -> list[float]:
    """EMA with an SMA seed; empty until ``period`` values are available."""
    if period <= 0 or len(values) < period:
        return []
    out = [sum(values[:period]) / period]
    k = 2.0 / (period + 1.0)
    for v in values[period:]:
        out.append(out[-1] + k * (v - out[-1]))
    return out


def adx(bars: Sequence[Bar], period: int = 14) -> float | None:
    """Wilder ADX (trend-strength, directionless).

    ``None`` before warmup (needs ``2 * period`` bars for the first
    smoothed DX value).  Pure and deterministic; range is 0..100 with
    the conventional 20/25 thresholds meaning developing/strong trend.
    """
    n = len(bars)
    if period <= 0 or n < 2 * period + 1:
        return None
    trs: list[float] = []
    plus_dms: list[float] = []
    minus_dms: list[float] = []
    for i in range(1, n):
        hi, lo = bars[i].high, bars[i].low
        prev_hi, prev_lo = bars[i - 1].high, bars[i - 1].low
        prev_close = bars[i - 1].close
        tr = max(hi - lo, abs(hi - prev_close), abs(lo - prev_close))
        up = hi - prev_hi
        down = prev_lo - lo
        plus_dm = up if up > down and up > 0 else 0.0
        minus_dm = down if down > up and down > 0 else 0.0
        trs.append(tr)
        plus_dms.append(plus_dm)
        minus_dms.append(minus_dm)
    # Wilder smoothing (simple running sums with decay).
    tr_s = sum(trs[:period])
    pdm_s = sum(plus_dms[:period])
    mdm_s = sum(minus_dms[:period])
    dxs: list[float] = []
    for i in range(period, len(trs)):
        tr_s = tr_s - tr_s / period + trs[i]
        pdm_s = pdm_s - pdm_s / period + plus_dms[i]
        mdm_s = mdm_s - mdm_s / period + minus_dms[i]
        if tr_s <= 0:
            dxs.append(0.0)
            continue
        pdi = 100.0 * pdm_s / tr_s
        mdi = 100.0 * mdm_s / tr_s
        denom = pdi + mdi
        dxs.append(100.0 * abs(pdi - mdi) / denom if denom > 0 else 0.0)
    if not dxs:
        return None
    adx_val = sum(dxs[:period]) / period
    for dx in dxs[period:]:
        adx_val = (adx_val * (period - 1) + dx) / period
    return adx_val


def rsi(closes: Sequence[float], period: int = 14) -> float | None:
    """Wilder RSI; ``None`` before warmup (period+1 closes)."""
    if len(closes) < period + 1:
        return None
    gains = losses = 0.0
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0.0)
        losses += max(-d, 0.0)
    avg_gain = gains / period
    avg_loss = losses / period
    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(d, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-d, 0.0)) / period
    if avg_loss == 0.0:
        return 100.0 if avg_gain > 0.0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def mfi(bars: Sequence[Bar], period: int = 14) -> float | None:
    """Money Flow Index over the last ``period+1`` bars.

    Zero-volume fallback: if NO bar in the window carries volume, the
    index is computed on ``|close - open|`` as pseudo-volume (documented
    in the module docstring); if real volume exists anywhere in the
    window it is used as-is (zero-volume bars contribute zero flow).
    """
    if len(bars) < period + 1:
        return None
    window = list(bars[-(period + 1):])
    use_real_volume = any(b.volume > 0 for b in window)

    def _vol(b: Bar) -> float:
        return b.volume if use_real_volume else abs(b.close - b.open)

    pos = neg = 0.0
    for i in range(1, len(window)):
        tp_prev = (window[i - 1].high + window[i - 1].low + window[i - 1].close) / 3.0
        tp = (window[i].high + window[i].low + window[i].close) / 3.0
        v = _vol(window[i])
        if tp > tp_prev:
            pos += v
        elif tp < tp_prev:
            neg += v
    if pos + neg == 0.0:
        return 50.0
    return 100.0 * pos / (pos + neg)


def bollinger(
    closes: Sequence[float], period: int = 20, ndev: float = 2.0
) -> dict[str, float] | None:
    """Bollinger band snapshot at the last close; ``None`` before warmup
    or on a degenerate (zero-deviation) window."""
    if len(closes) < period:
        return None
    window = closes[-period:]
    mid = sum(window) / period
    sd = math.sqrt(sum((c - mid) ** 2 for c in window) / period)
    if sd <= 0.0 or mid == 0.0:
        return None
    upper = mid + ndev * sd
    lower = mid - ndev * sd
    last = closes[-1]
    return {
        "mid": mid,
        "upper": upper,
        "lower": lower,
        "sd": sd,
        "bb_z": (last - mid) / sd,
        "bandwidth_pct": (upper - lower) / mid * 100.0,
    }


def bollinger_bandwidth_series(
    bars: Sequence[Bar], period: int = 20, ndev: float = 2.0, limit: int = 150
) -> list[float]:
    """Bandwidth series over the most recent ``limit`` bar ends (capped —
    keeps per-evaluate cost bounded)."""
    closes = [b.close for b in bars]
    start = max(period, len(closes) - limit)
    out: list[float] = []
    for i in range(start, len(closes) + 1):
        bb = bollinger(closes[:i], period, ndev)
        if bb is not None:
            out.append(bb["bandwidth_pct"])
    return out


def bandwidth_percentile_rank(
    bandwidths: Sequence[float], value: float
) -> float | None:
    """Percentile rank (0-100) of ``value`` within ``bandwidths``."""
    if len(bandwidths) < 2:
        return None
    below = sum(1 for b in bandwidths if b <= value)
    return 100.0 * below / len(bandwidths)


def infer_tf_minutes(bars: Sequence[Bar]) -> int:
    """Median bar spacing in minutes over the last ~20 deltas (>= 1)."""
    if len(bars) < 3:
        return 1
    deltas: list[float] = []
    for a, b in zip(bars[-21:-1], bars[-20:], strict=False):
        d = (b.time - a.time).total_seconds() / 60.0
        if d > 0:
            deltas.append(d)
    if not deltas:
        return 1
    deltas.sort()
    return max(1, int(round(deltas[len(deltas) // 2])))


def htf_trend_score(
    bars: Sequence[Bar], tf_minutes: int, htf_period: int = 50
) -> int:
    """Synthetic higher-TF trend: aggregate the working TF into H1-sized
    buckets (``factor = 60 // tf_minutes``, H1 itself → 1), take the EMA
    (``htf_period``) of bucket closes, and score the last close's side
    AND the EMA slope: +1 above a rising EMA, −1 below a falling EMA,
    0 otherwise (including warmup)."""
    if tf_minutes <= 0:
        return 0
    factor = max(1, 60 // tf_minutes)
    closes = [b.close for b in bars]
    n_buckets = len(closes) // factor
    if n_buckets < htf_period + 2:
        return 0
    bucket_closes = [closes[(i + 1) * factor - 1] for i in range(n_buckets)]
    ema = ema_series(bucket_closes, htf_period)
    if len(ema) < 2:
        return 0
    last_close = bucket_closes[-1]
    rising = ema[-1] > ema[-2]
    if last_close > ema[-1] and rising:
        return 1
    if last_close < ema[-1] and not rising:
        return -1
    return 0


def killzone_flag(session: SessionType) -> int:
    return 1 if session in KILLZONE_SESSIONS else 0


def compute_feature_vector(
    bars: Sequence[Bar],
    session: SessionType,
    tf_minutes: int = 15,
    htf_period: int = 50,
) -> dict[str, float]:
    """The six numeric confidence features at the last bar (card AC2).

    Neutral degradations (all numeric, never NaN): indicators before
    warmup emit RSI/MFI 50.0, bb_z/bandwidth_pct 0.0; HTF trend emits 0
    before its synthetic-H1 warmup.
    """
    closes = [b.close for b in bars]
    r = rsi(closes, 14)
    m = mfi(bars, 14)
    bb = bollinger(closes, 20, 2.0)
    score = htf_trend_score(bars, tf_minutes, htf_period)
    return {
        "rsi": round(r, 6) if r is not None else 50.0,
        "mfi": round(m, 6) if m is not None else 50.0,
        "bb_z": round(bb["bb_z"], 6) if bb else 0.0,
        "bandwidth_pct": round(bb["bandwidth_pct"], 6) if bb else 0.0,
        "htf_trend_score": float(score),
        "killzone_flag": float(killzone_flag(session)),
    }
