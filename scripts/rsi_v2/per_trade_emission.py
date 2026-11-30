#!/usr/bin/env python3
"""per_trade_emission.py — per-trade JSONL rows for the Stage-B cycle runner.

Card 1b852817 Part A: the cycle reviews keep per-cell aggregates only, which
made the step-1 part studies (Asia-range width, confluence -> MFE, regime /
bandwidth / MFI conditioning) untestable — see
docs/research/ayumi-part-studies-step1-2026-11-30.md.  This module builds one
JSONL row per simulated trade beside the existing per-cycle review JSON.

DESIGN RULES (card AC):
* Emission is PURELY ADDITIVE: rows are built from (bars, signals, trades,
  cost model) the cell already produced.  Nothing here feeds back into any
  aggregate; a pinned test proves per-cell dicts are identical with the sink
  on vs off.
* Features are read from bars ALREADY LOADED by the cell (cheap), computed at
  the entry bar.  Where the strategy family does not compute a feature, the
  field is ``null`` with a machine-readable ``reason`` — NEVER a fabricated
  value (card AC2).
* pip_dependent flags per docs/rsi/per-trade-emission-schema.md: gross R,
  MFE R, MAE R are price-distance ratios (pip-value independent); NET R,
  cost fields and lots depend on pip_value_per_lot / pip_size through
  ``tournament.harness._cost_fraction_for_trade`` (qty_lots sizing).
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_VERSION = "ayumi-per-trade-row-v1"

# Fields whose emitted value shifts if pip_size / pip_value_per_lot is wrong
# (PR #15 bug class).  Everything NOT listed here is a price level, a bar
# index/timestamp, or a dimensionless price-distance ratio.
PIP_DEPENDENT_FIELDS = frozenset({
    "realised_r", "cost_fraction_r", "lots",
})

CONFLUENCE_NULL_REASON = ("family does not build a ConfluenceScorer candidate; "
                          "score is produced only in the TTS-era strategy path")
REGIME_NULL_REASON = ("RegimeDetector is not invoked by this cycle's families "
                      "(requires HTF frames the walk-forward path never builds)")
HTF_NULL_REASON = ("no HTF alignment score computed: the walk-forward path "
                   "loads a single M15 frame only")

#: MFI state thresholds (documented in the schema doc).
MFI_OB, MFI_OS = 80.0, 20.0
#: bandwidth percentile window + squeeze threshold (schema-documented).
BW_WINDOW, BW_SQUEEZE_PCT = 200, 25.0
#: bars fed to AsiaSessionAnalyzer when locating the prior Asia session.
ASIA_LOOKBACK_BARS = 96 * 10  # ten M15 days of context


def repo_commit() -> str:
    """Short commit of the working tree emitting these rows (stamped per run;
    may be 'unknown' outside a git tree — never fabricated)."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=str(REPO_ROOT),
            capture_output=True, text=True, timeout=10, check=True)
        return out.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


# -- features -----------------------------------------------------------------
def _atr(bars, i, period: int = 14) -> float | None:
    if i < period:
        return None
    trs = []
    for k in range(i - period + 1, i + 1):
        prev_close = bars[k - 1].close if k > 0 else bars[k].open
        trs.append(max(bars[k].high - bars[k].low,
                       abs(bars[k].high - prev_close),
                       abs(bars[k].low - prev_close)))
    return sum(trs) / len(trs) if trs else None


def _asia_features(bars, i) -> dict[str, Any]:
    """Prior Asia-session range via the canonical analyzer, normalised by ATR."""
    out: dict[str, Any] = {
        "asia_range_width_atr": None, "asia_range_width_atr_reason": None,
        "asia_is_tradable": None, "asia_is_tradable_reason": None,
        "asia_is_consolidated": None, "asia_is_consolidated_reason": None,
    }
    lo = max(0, i - ASIA_LOOKBACK_BARS)
    dicts = [{"time": b.time, "high": b.high, "low": b.low}
             for b in bars[lo:i + 1]]
    if len(dicts) < 16:
        reason = "insufficient bar history before entry for AsiaSessionAnalyzer"
        for k in ("asia_range_width_atr_reason", "asia_is_tradable_reason",
                  "asia_is_consolidated_reason"):
            out[k] = reason
        return out
    from forex_bot.signal_engine.pattern_detector import AsiaSessionAnalyzer
    res = AsiaSessionAnalyzer().analyze_asia_range(dicts, bar_interval_minutes=15)
    atr = _atr(bars, i)
    if res is None:
        reason = "analyzer found no qualifying Asia window in the lookback"
        for k in ("asia_range_width_atr_reason", "asia_is_tradable_reason",
                  "asia_is_consolidated_reason"):
            out[k] = reason
        return out
    if atr is None or atr <= 0:
        out["asia_range_width_atr_reason"] = "ATR(14) unavailable at entry bar"
    else:
        out["asia_range_width_atr"] = round((res.asia_high - res.asia_low) / atr, 4)
    out["asia_is_tradable"] = bool(res.is_tradable)
    out["asia_is_consolidated"] = bool(res.is_consolidated)
    return out


def _bandwidth_features(bars, i) -> dict[str, Any]:
    """Bandwidth percentile + squeeze state from bars already loaded."""
    from forex_bot.factory.templates.indicators import bollinger
    out: dict[str, Any] = {
        "bandwidth_pct": None, "bandwidth_pct_reason": None,
        "bandwidth_percentile_200": None, "bandwidth_percentile_200_reason": None,
        "squeeze_state": None, "squeeze_state_reason": None,
    }
    if i < 20:
        reason = "fewer than 20 bars before entry (bollinger warm-up)"
        for k in ("bandwidth_pct_reason", "bandwidth_percentile_200_reason",
                  "squeeze_state_reason"):
            out[k] = reason
        return out
    start = max(0, i - BW_WINDOW - 20 + 1)
    closes = [b.close for b in bars[start:i + 1]]
    bws: list[float] = []
    for j in range(20, len(closes) + 1):
        bb = bollinger(closes[:j], 20, 2.0)
        if bb:
            bws.append(bb["bandwidth_pct"])
    if not bws:
        for k in ("bandwidth_pct_reason", "bandwidth_percentile_200_reason",
                  "squeeze_state_reason"):
            out[k] = "bollinger produced no bandwidth over the window"
        return out
    cur = bws[-1]
    out["bandwidth_pct"] = round(cur, 6)
    hist = bws[:-1]
    if hist:
        pct = 100.0 * sum(1 for v in hist if v <= cur) / len(hist)
        out["bandwidth_percentile_200"] = round(pct, 2)
        out["squeeze_state"] = "squeeze" if pct <= BW_SQUEEZE_PCT else "expansion"
    else:
        out["bandwidth_percentile_200_reason"] = "no prior bandwidth history"
        out["squeeze_state_reason"] = "no prior bandwidth history"
    return out


def _mfi_features(bars, i) -> dict[str, Any]:
    from forex_bot.factory.templates.indicators import mfi
    out: dict[str, Any] = {"mfi_14": None, "mfi_state": None,
                           "mfi_state_reason": None}
    if i < 14:
        out["mfi_state_reason"] = "fewer than 14 bars before entry (mfi warm-up)"
        return out
    v = mfi(bars[: i + 1], 14)
    if v is None:
        out["mfi_state_reason"] = "mfi returned None at entry bar"
        return out
    out["mfi_14"] = round(v, 4)
    out["mfi_state"] = ("overbought" if v >= MFI_OB else
                        "oversold" if v <= MFI_OS else "neutral")
    return out


def _killzone_flag(bars, i) -> int:
    from backtest.types import determine_session
    return 1 if determine_session(bars[i].time) in (
        determine_session.__globals__["SessionType"].LONDON,
        determine_session.__globals__["SessionType"].NY_AM,
        determine_session.__globals__["SessionType"].NY_PM) else 0


def feature_block(bars, entry_bar: int) -> dict[str, Any]:
    """Per-trade feature block computed at the entry bar (card AC2)."""
    block: dict[str, Any] = {}
    block.update(_asia_features(bars, entry_bar))
    block.update(_bandwidth_features(bars, entry_bar))
    block.update(_mfi_features(bars, entry_bar))
    block["killzone_flag"] = _killzone_flag(bars, entry_bar)
    block["entry_confidence"] = None
    block["entry_confidence_reason"] = CONFLUENCE_NULL_REASON
    block["confluence_score"] = None
    block["confluence_score_reason"] = CONFLUENCE_NULL_REASON
    block["regime_label"] = None
    block["regime_label_reason"] = REGIME_NULL_REASON
    block["htf_alignment_score"] = None
    block["htf_alignment_score_reason"] = HTF_NULL_REASON
    return block


# -- rows ---------------------------------------------------------------------
def _exit_price(bars, sig: tuple, trade: dict) -> float | None:
    """Faithful reconstruction of the fill the harness booked (same bar, same
    price: SL wins same-bar worst case; max_hold closes at the exit bar's open)."""
    i0 = int(trade["entry_bar"])
    held = int(trade["bars_held"])
    reason = trade["exit_reason"]
    sl = float(sig[1])
    tp = float(sig[2])
    exit_bar = min(i0 + held, len(bars) - 1)
    if reason in ("sl", "sl_first"):
        return sl
    if reason == "tp":
        return tp
    if reason == "max_hold":
        return float(bars[exit_bar].open)
    if reason == "eod":
        return float(bars[-1].close)
    return None  # unknown future reason: null, never guessed


def build_trade_row(*, cell_id: str, family: str, symbol: str, timeframe: str,
                    window: str, bars, sig: tuple, trade: dict, mfe_r: float,
                    mae_r: float, cost_model, risk_per_trade: float,
                    code_commit: str) -> dict[str, Any]:
    i0 = int(trade["entry_bar"])
    direction = int(sig[3])
    entry = float(bars[i0].close)
    sl = float(sig[1])
    held = int(trade["bars_held"])
    exit_bar = min(i0 + held, len(bars) - 1)
    exit_px = _exit_price(bars, sig, trade)
    sl_dist = abs(entry - sl)
    gross_r = (round((float(trade["pnl_fraction_gross"])) / risk_per_trade, 6)
               if risk_per_trade else None)
    realised_r = (round(float(trade["pnl_fraction"]) / risk_per_trade, 6)
                  if risk_per_trade else None)
    cost_fraction = float(trade.get("cost_fraction") or 0.0)
    lots: float | None = None
    if cost_model is not None and sl_dist > 0:
        sl_pips = sl_dist / float(cost_model.pip_size)
        pip_value = float(cost_model.pip_value_per_lot)
        if sl_pips > 0 and pip_value > 0:
            lots = round(risk_per_trade / (sl_pips * pip_value), 6)
    row: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "cell_id": cell_id,
        "family": family,
        "symbol": symbol,
        "timeframe": timeframe,
        "window": window,
        "is_oos": "OOS" if window.upper().startswith("OOS") else "IS",
        "entry_ts": bars[i0].time.isoformat(),
        "exit_ts": bars[exit_bar].time.isoformat(),
        "entry_fill_note": "filled at entry bar close (harness convention)",
        "direction": "long" if direction >= 0 else "short",
        "lots": lots,
        "entry": round(entry, 9),
        "sl": round(sl, 9),
        "tp": round(float(sig[2]), 9),
        "exit": (round(exit_px, 9) if exit_px is not None else None),
        "exit_reason": trade["exit_reason"],
        "bars_held": held,
        "realised_r": realised_r,
        "realised_r_gross": gross_r,
        "mfe_r": round(float(mfe_r), 4),
        "mae_r": round(float(mae_r), 4),
        "cost_fraction": cost_fraction,
        "cost_modeled": bool(trade.get("cost_modeled", False)),
        "code_commit": code_commit,
        "pip_dependent_fields": sorted(PIP_DEPENDENT_FIELDS),
        "features": feature_block(bars, i0),
    }
    return row


def true_mae_r(bars, trade, sig_by_bar) -> float:
    """TRUE maximum ADVERSE excursion in R — mirror of the runner's _mfe_r
    (bar extremes from the bar after entry through the exit bar inclusive)."""
    i0 = int(trade["entry_bar"])
    sig = sig_by_bar.get(i0)
    if sig is None:
        return 0.0
    sl_price = float(sig[1])
    direction = int(sig[3])
    entry_price = float(bars[i0].close)
    risk = abs(entry_price - sl_price)
    if risk <= 0:
        return 0.0
    exit_bar = min(i0 + max(int(trade["bars_held"]), 0), len(bars) - 1)
    window = bars[i0 + 1: exit_bar + 1]
    if not window:
        return 0.0
    if direction >= 0:
        adverse = entry_price - min(b.low for b in window)
    else:
        adverse = max(b.high for b in window) - entry_price
    return round(max(adverse, 0.0) / risk, 4)


def write_rows(path: Path, rows: list[dict]) -> int:
    """Append rows as JSONL (one per line) — atomic-enough single write."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, sort_keys=True) + "\n")
    os.replace(tmp, path)
    return len(rows)
