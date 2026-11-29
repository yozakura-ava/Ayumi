"""RSI2-4/RSI2-16 entry-context features + provenance (card 604bc6e7 m2).

Attaches the v1.0.0 TFT feature list to each per-trade row AT EMISSION (the
bars are in hand there; features travel with the trade under the same
integrity checksums), each feature group carrying a provenance flag with
EXACTLY the RSI2-16 grammar:

    primary | fallback:<citation> | blocked

Feature groups (spec RSI2-4, v1.0.0 list) -> row fields:
    session          -> features["session"]            (SessionType value)
    day-of-week      -> features["day_of_week"]        Mon..Sun
    entry hour       -> features["entry_hour_utc"]     0..23
    ATR(14) tercile  -> features["atr14"], ["atr14_tercile"] (T1|T2|T3,
                        within-cell terciles, deterministic integer cuts;
                        ties fall to the lower tercile)
    ATR-vs-SMA20(ATR)-> features["atr_vs_sma20"], ["atr_regime"]
                        (expanding iff ratio > 1.0)
    spread percentile-> features["spread_percentile"]  — BLOCKED today: the
                        only spread data is a static n=8 summary
                        (data/spreads/xauusd_spread_stats.json) and the bar
                        readers pin spread_pips to its p50 constant (stageb
                        ``_read_csv``/``_read_duckdb``), so no per-trade
                        spread observation exists. A constant is not a
                        percentile; per RSI2-16 ("carry-blocked features
                        never proxy silently") the flag is ``blocked`` and
                        the TFT coverage report excludes the feature.
                        Data-lane fix (M30 samples + lane-local M15 fallback
                        with citation) is the spec §6 interface — when it
                        lands, this becomes primary/fallback without a
                        schema change.
    HTF alignment    -> features["htf_state"], ["htf_alignment"] — EMA200 on
                        H1 + 5-bar slope; ``up`` iff close>EMA and slope>0,
                        ``down`` iff close<EMA and slope<0, else ``mixed``;
                        ``aligned`` iff the trade side matches htf_state.
                        H1-gap fallback: the freshest H1 bar may be older
                        than the entry (gap) — the last-KNOWN EMA state is
                        used with ``fallback:last-known-h1-ema(<gap>)``;
                        no H1 history at all -> ``blocked``.
    VWAP-255         -> features["vwap255_side"], ["vwap255_dist_atr"] —
                        rolling 255-bar VWAP BEFORE the entry bar (typical
                        price x volume); premium/discount side + distance
                        in ATR(14) units. Warmup (<255 bars) -> blocked.
    RSI state        -> features["rsi14"], ["rsi14_state"] — Wilder RSI(14),
                        oversold(<30)/neutral/overbought(>70); series is
                        prefix-identical to ``indicators.rsi`` (sampled
                        equivalence recorded in the cell's features_meta).
    ADX              -> features["adx14"], ["adx14_direction"] — Wilder
                        ADX(14) via stageb ``_adx_series`` (prefix-identical
                        to ``indicators.adx``), direction from the DI+/DI-
                        series (same smoothing constants; sampled ADX
                        equivalence vs ``_adx_series`` recorded).
    streak           -> features["streak_length"] — consecutive same-side
                        trades ending at this trade within the cell (>= 1).

All series are O(N) over the walked bars (per-trade recomputation would be
O(N x trades) — the OOM/heat rule forbids it). Determinism: features derive
only from bar data + row sequence -> per-trade artifacts stay byte-stable
(AC6). Every warmup/absence is a row-level ``blocked`` provenance, never a
silent proxy (RSI2-13 fail-loud).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

ATR_PERIOD = 14
ATR_SMA_PERIOD = 20
RSI_PERIOD = 14
ADX_PERIOD = 14
VWAP_LOOKBACK = 255
HTF_EMA_PERIOD = 200
HTF_SLOPE_BARS = 5
#: An H1 bar older than this (hours) at an entry is a GAP -> fallback citation.
HTF_GAP_MAX_HOURS = 6.0

FEATURE_KEYS = (
    "session", "day_of_week", "entry_hour_utc", "atr14", "atr14_tercile",
    "atr_vs_sma20", "atr_regime", "spread_percentile", "htf_state",
    "htf_alignment", "vwap255_side", "vwap255_dist_atr", "rsi14", "rsi14_state",
    "adx14", "adx14_direction", "streak_length",
)
PROVENANCE_KEYS = (
    "session", "day_of_week", "entry_hour", "atr_tercile", "atr_vs_sma20",
    "spread_percentile", "htf_alignment", "vwap255", "rsi_state", "adx", "streak",
)


def _true_range_series(bars: list) -> list[float]:
    """TR[i] = max(h-l, |h-prev_c|, |l-prev_c|); TR[0] = h-l (no prev bar)."""
    out: list[float] = [bars[0].high - bars[0].low]
    for i in range(1, len(bars)):
        h, lo, pc = bars[i].high, bars[i].low, bars[i - 1].close
        out.append(max(h - lo, abs(h - pc), abs(lo - pc)))
    return out


def atr_series(bars: list, period: int = ATR_PERIOD) -> list[float | None]:
    """Simple rolling mean of TR over ``period`` bars ending at i.

    Mirrors ``MarketState.atr`` (backtest/types.py) semantics — the engine's
    own ATR notion: mean of the TRs of the last ``period`` bars (index>0
    guard matches its loop). None before warmup (index < period).
    """
    trs = _true_range_series(bars)
    out: list[float | None] = [None] * len(bars)
    if len(bars) < period + 1:
        return out
    rolling = sum(trs[1: period + 1])  # TRs 1..period — warmup identical to MarketState.atr
    out[period] = rolling / period
    for i in range(period + 1, len(bars)):
        rolling += trs[i] - trs[i - period]
        out[i] = rolling / period
    return out


def rsi_series(closes: list[float], period: int = RSI_PERIOD) -> list[float | None]:
    """Wilder RSI series, prefix-identical to ``indicators.rsi``.

    Same seed (mean of the first ``period`` deltas) and the same recursion;
    the library function recomputes the whole prefix per call (O(N^2) across
    a walk), the series walks once (O(N)). Equivalence is sampled per cell
    and recorded in features_meta — measured, not assumed.
    """
    n = len(closes)
    out: list[float | None] = [None] * n
    if n < period + 1:
        return out
    gains = losses = 0.0
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0.0)
        losses += max(-d, 0.0)
    avg_gain = gains / period
    avg_loss = losses / period

    def _val(ag: float, al: float) -> float:
        if al == 0.0:
            return 100.0 if ag > 0.0 else 50.0
        rs = ag / al
        return 100.0 - 100.0 / (1.0 + rs)

    out[period] = _val(avg_gain, avg_loss)
    for i in range(period + 1, n):
        d = closes[i] - closes[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(d, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-d, 0.0)) / period
        out[i] = _val(avg_gain, avg_loss)
    return out


def di_series(bars: list, period: int = ADX_PERIOD) -> tuple[list[float | None], list[float | None]]:
    """Wilder-smoothed DI+/DI- series with the same constants as stageb's
    ``_adx_series`` (which the v2 harness reuses for the ADX LEVEL).

    Returns (pdi, mdi); None through index ``period`` (Wilder seed accumulates
    the first ``period`` TR/DM values, exactly as ``_adx_series`` does),
    present from ``period + 1``. NOTE: the ADX LEVEL built from these DIs has
    its own 2*period warmup (``_adx_series``/``indicators.adx``) — consumers
    needing the level must honor that separately.
    """
    n = len(bars)
    pdi_out: list[float | None] = [None] * n
    mdi_out: list[float | None] = [None] * n
    if n < 2 * period + 1:
        return pdi_out, mdi_out
    tr_s = pdm_s = mdm_s = 0.0
    for b in range(1, n):
        hi, lo = bars[b].high, bars[b].low
        prev = bars[b - 1]
        tr = max(hi - lo, abs(hi - prev.close), abs(lo - prev.close))
        up = hi - prev.high
        down = prev.low - lo
        plus_dm = up if up > down and up > 0 else 0.0
        minus_dm = down if down > up and down > 0 else 0.0
        if b <= period:  # Wilder seed: first `period` TR/DM values (as _adx_series)
            tr_s += tr
            pdm_s += plus_dm
            mdm_s += minus_dm
            continue
        tr_s = tr_s - tr_s / period + tr
        pdm_s = pdm_s - pdm_s / period + plus_dm
        mdm_s = mdm_s - mdm_s / period + minus_dm
        if tr_s > 0:
            pdi_out[b] = 100.0 * pdm_s / tr_s
            mdi_out[b] = 100.0 * mdm_s / tr_s
    return pdi_out, mdi_out


def vwap255_series(bars: list, lookback: int = VWAP_LOOKBACK) -> list[float | None]:
    """Rolling ``lookback``-bar VWAP BEFORE bar i (window [i-lookback, i)).

    Typical price (h+l+c)/3, volume-weighted. None while fewer than
    ``lookback`` bars precede i. Rolling sums keep it O(N).
    """
    n = len(bars)
    out: list[float | None] = [None] * n
    if n <= lookback:
        return out
    tpv = [(b.high + b.low + b.close) / 3.0 * (b.volume or 0.0) for b in bars]
    vols = [(b.volume or 0.0) for b in bars]
    num = sum(tpv[0:lookback])
    den = sum(vols[0:lookback])
    for i in range(lookback, n):
        if den > 0:
            out[i] = num / den
        num += tpv[i] - tpv[i - lookback]
        den += vols[i] - vols[i - lookback]
    return out


def _sma_series(values: list[float | None], period: int) -> list[float | None]:
    """Rolling simple mean over the last ``period`` PRESENT values; None until
    ``period`` consecutive present values end at i (warmup-honest)."""
    out: list[float | None] = [None] * len(values)
    window: list[float] = []
    for i, v in enumerate(values):
        window.append(v)  # type: ignore[arg-type] — callers pass present-only or check below
        if v is None:
            window = []
            continue
        if len(window) > period:
            window.pop(0)
        if len(window) == period:
            out[i] = sum(window) / period
    return out


def _ema_at(h1_bars: list, period: int, entry_ts: datetime) -> dict[str, Any] | None:
    """EMA(period) state on H1 bars at the last H1 bar <= entry_ts.

    Uses ``indicators.ema_series`` (SMA-seeded EMA, the library definition).
    Returns {"ema", "slope", "bar_ts", "lag_hours"} or None when no H1 bar
    precedes the entry.
    """
    from forex_bot.factory.templates.indicators import ema_series

    if not h1_bars:
        return None
    idx = None
    for i in range(len(h1_bars) - 1, -1, -1):
        if h1_bars[i].time <= entry_ts:
            idx = i
            break
    if idx is None:
        return None
    closes = [b.close for b in h1_bars[: idx + 1]]
    emas = ema_series(closes, period)
    if len(emas) < 1 + HTF_SLOPE_BARS:
        return {"ema": None, "slope": None, "bar_ts": h1_bars[idx].time.isoformat(),
                "lag_hours": (entry_ts - h1_bars[idx].time).total_seconds() / 3600.0}
    k = len(emas) - 1
    return {"ema": emas[k], "slope": emas[k] - emas[k - HTF_SLOPE_BARS],
            "bar_ts": h1_bars[idx].time.isoformat(),
            "lag_hours": (entry_ts - h1_bars[idx].time).total_seconds() / 3600.0}


def _equivalence_sample(series: list, lib_at, sample_idx: list[int]) -> dict[str, Any]:
    """Sampled max-abs-diff of a fast series vs the reference per-index call."""
    checked = 0
    max_diff = 0.0
    for i in sample_idx:
        ref = lib_at(i)
        fast = series[i]
        if ref is None or fast is None:
            continue
        max_diff = max(max_diff, abs(ref - fast))
        checked += 1
    return {"checked": checked, "max_abs_diff": max_diff}


# ---------------------------------------------------------------------------
# terciles (within-cell, deterministic)
# ---------------------------------------------------------------------------
def tercile_bounds(values: list[float]) -> tuple[float, float] | None:
    """Deterministic tercile cut points (q1 <= q2) for a non-empty value list."""
    if not values:
        return None
    s = sorted(values)
    n = len(s)
    q1 = s[(n - 1) // 3]
    q2 = s[(2 * (n - 1)) // 3]
    return q1, q2


def attach_features(rows: list[dict], *, bars: list, htf_bars: list | None,
                    stageb: Any, htf_citation: str | None = None) -> dict[str, Any]:
    """Attach entry-context features + provenance to rows IN PLACE (m2).

    Deterministic; mutates each row's ``features``/``provenance`` sections
    and returns the cell's features_meta (series warmups + sampled
    equivalence checks + tercile bounds) for the artifact header.

    ``htf_citation`` (when set) marks the HTF context source as a cited
    FALLBACK (RSI2-16): the composite H1 load was refused (seam verification)
    and the frozen CSV supplied the context instead — every derivable HTF
    flag becomes ``fallback:<citation>`` instead of ``primary``.
    """
    from backtest.types import determine_session

    n = len(bars)
    closes = [b.close for b in bars]
    atr = atr_series(bars)
    rsi_s = rsi_series(closes)
    adx_s = stageb._adx_series(bars, ADX_PERIOD)
    pdi_s, mdi_s = di_series(bars)
    vwap_s = vwap255_series(bars)
    atr_sma = _sma_series(atr, ATR_SMA_PERIOD)

    # sampled equivalence: fast series vs per-index library/stageb reference
    sample = sorted(set(min(n - 1, max(0, s)) for s in
                        (n // 7, n // 5, n // 3, n // 2, (2 * n) // 3, n - 2, n - 1)))
    eq_rsi = _equivalence_sample(
        rsi_s, lambda i: _lib_rsi(closes[: i + 1]), sample) if n else {"checked": 0, "max_abs_diff": 0.0}
    eq_adx = _equivalence_sample(
        adx_s, lambda i: _stageb_adx_at(stageb, bars, i), sample) if n else {"checked": 0, "max_abs_diff": 0.0}
    eq_atr = _equivalence_sample(
        atr, lambda i: _marketstate_atr(bars[: i + 1]), sample) if n else {"checked": 0, "max_abs_diff": 0.0}

    # terciles over present ATR values (deterministic integer cuts)
    bounds = tercile_bounds([a for a in atr if a is not None])
    q1, q2 = bounds if bounds else (None, None)

    for i, row in enumerate(rows):
        i0 = row["entry_bar_idx"]
        ts = bars[i0].time
        feats: dict[str, Any] = {}
        prov: dict[str, str] = {}

        # -- session / day-of-week / entry hour (primary: bar-derived) -----
        feats["session"] = determine_session(ts).value
        prov["session"] = "primary"
        feats["day_of_week"] = ts.strftime("%a")
        prov["day_of_week"] = "primary"
        feats["entry_hour_utc"] = int(ts.hour)
        prov["entry_hour"] = "primary"

        # -- ATR(14) + tercile --------------------------------------------
        a = atr[i0] if i0 < n else None
        if a is None:
            feats["atr14"] = None
            feats["atr14_tercile"] = None
            prov["atr_tercile"] = "blocked:warmup-<15-bars"
        else:
            feats["atr14"] = round(a, 10)
            if q1 is not None:
                feats["atr14_tercile"] = "T1" if a <= q1 else ("T2" if a <= q2 else "T3")
                prov["atr_tercile"] = "primary"
            else:  # no present values at all in this cell
                feats["atr14_tercile"] = None
                prov["atr_tercile"] = "blocked:no-atr-values-in-cell"

        # -- ATR vs SMA20(ATR) --------------------------------------------
        sma = atr_sma[i0] if i0 < n else None
        if a is not None and sma is not None and sma > 0:
            ratio = a / sma
            feats["atr_vs_sma20"] = round(ratio, 10)
            feats["atr_regime"] = "expanding" if ratio > 1.0 else "contracting"
            prov["atr_vs_sma20"] = "primary"
        else:
            feats["atr_vs_sma20"] = None
            feats["atr_regime"] = None
            prov["atr_vs_sma20"] = "blocked:warmup-<34-bars"

        # -- spread percentile: BLOCKED (no per-bar spread series exists;
        #    see module docstring — never proxy the p50 constant silently).
        feats["spread_percentile"] = None
        prov["spread_percentile"] = "blocked:no-per-bar-spread-series"

        # -- HTF alignment (EMA200 H1 + slope) ----------------------------
        htf = _ema_at(htf_bars or [], HTF_EMA_PERIOD, ts)
        close_i = closes[i0] if i0 < n else None
        if htf is None:
            feats["htf_state"] = None
            feats["htf_alignment"] = None
            prov["htf_alignment"] = "blocked:no-h1-history-at-entry"
        elif htf.get("ema") is None or htf.get("slope") is None:
            feats["htf_state"] = None
            feats["htf_alignment"] = None
            prov["htf_alignment"] = "blocked:ema200-warmup-incomplete"
        else:
            gap = htf["lag_hours"]
            up = close_i > htf["ema"] and htf["slope"] > 0
            down = close_i < htf["ema"] and htf["slope"] < 0
            feats["htf_state"] = "up" if up else ("down" if down else "mixed")
            side = row["side"]
            feats["htf_alignment"] = ("aligned" if
                                      (side > 0 and up) or (side < 0 and down)
                                      else "against")
            # provenance: fresh primary source, cited frozen-CSV fallback, or
            # a stale last-known bar (gap fallback) — RSI2-16 grammar
            if htf_citation:
                prov["htf_alignment"] = "fallback:htf-h1-from-frozen-csv(seam-refused)"
            elif gap <= HTF_GAP_MAX_HOURS:
                prov["htf_alignment"] = "primary"
            else:
                prov["htf_alignment"] = (
                    f"fallback:last-known-h1-ema(gap={gap:.1f}h)")

        # -- VWAP-255 ------------------------------------------------------
        v = vwap_s[i0] if i0 < n else None
        if v is None:
            feats["vwap255_side"] = None
            feats["vwap255_dist_atr"] = None
            prov["vwap255"] = "blocked:warmup-<255-bars"
        elif a is None or a <= 0:
            feats["vwap255_side"] = None
            feats["vwap255_dist_atr"] = None
            prov["vwap255"] = "blocked:atr-unavailable-for-distance"
        else:
            dist = (close_i - v) / a
            feats["vwap255_side"] = "premium" if close_i > v else ("discount" if close_i < v else "at")
            feats["vwap255_dist_atr"] = round(dist, 6)
            prov["vwap255"] = "primary"

        # -- RSI state ------------------------------------------------------
        r = rsi_s[i0] if i0 < n else None
        if r is None:
            feats["rsi14"] = None
            feats["rsi14_state"] = None
            prov["rsi_state"] = "blocked:warmup-<15-bars"
        else:
            feats["rsi14"] = round(r, 6)
            feats["rsi14_state"] = ("oversold" if r < 30.0 else
                                    ("overbought" if r > 70.0 else "neutral"))
            prov["rsi_state"] = "primary"

        # -- ADX level + direction ------------------------------------------
        ad = adx_s[i0] if i0 < n else None
        p, m = (pdi_s[i0], mdi_s[i0]) if i0 < n else (None, None)
        if ad is None or p is None or m is None:
            feats["adx14"] = None
            feats["adx14_direction"] = None
            prov["adx"] = "blocked:warmup-<29-bars"
        else:
            feats["adx14"] = round(ad, 6)
            feats["adx14_direction"] = ("up" if p > m else ("down" if m > p else "flat"))
            prov["adx"] = "primary"

        # -- consecutive-direction streak (cell-local trade sequence) -------
        streak = 1
        for j in range(i - 1, -1, -1):
            if rows[j]["side"] == row["side"]:
                streak += 1
            else:
                break
        feats["streak_length"] = streak
        prov["streak"] = "primary"

        # exact grammar check before attach (fail-loud on token drift)
        for key, flag in prov.items():
            if flag != "primary" and not (
                    flag == "blocked" or flag.startswith("blocked:")
                    or flag.startswith("fallback:")):
                raise RuntimeError(f"provenance token {flag!r} on {key} violates the "
                                   "RSI2-16 grammar (primary|fallback:<citation>|blocked)")
        row["features"] = feats
        row["provenance"] = prov

    return {
        "series_warmups": {"atr14": ATR_PERIOD, "atr_vs_sma20": ATR_PERIOD + ATR_SMA_PERIOD - 1,
                           "rsi14": RSI_PERIOD, "adx14": 2 * ADX_PERIOD,
                           "vwap255": VWAP_LOOKBACK, "htf_ema200": HTF_EMA_PERIOD + HTF_SLOPE_BARS},
        "equivalence": {"rsi_series_vs_indicators_rsi": eq_rsi,
                        "adx_series_vs_stageb_adx": eq_adx,
                        "atr_series_vs_marketstate_atr": eq_atr},
        "tercile_bounds": {"q1": q1, "q2": q2} if q1 is not None else None,
        "htf_source": htf_citation or "run-snapshot-composite",
    }


def _lib_rsi(closes: list[float]) -> float | None:
    from forex_bot.factory.templates.indicators import rsi
    return rsi(closes)


def _stageb_adx_at(stageb: Any, bars: list, i: int) -> float | None:
    from forex_bot.factory.templates.indicators import adx
    return adx(bars[: i + 1], ADX_PERIOD)


def _marketstate_atr(bars: list) -> float | None:
    """MarketState.atr semantics over a prefix (the engine's ATR notion)."""
    n = len(bars)
    if n < 15:
        return 0.0001
    tr_sum = 0.0
    count = 0
    for i in range(n - 14, n):
        if i > 0:
            tr = max(bars[i].high - bars[i].low,
                     max(abs(bars[i].high - bars[i - 1].close),
                         abs(bars[i].low - bars[i - 1].close)))
            tr_sum += tr
            count += 1
    return tr_sum / count if count else 0.0001
