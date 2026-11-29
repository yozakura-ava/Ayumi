#!/usr/bin/env python3
"""RSI Stage-A cycle runner — CSV-backed tournament cycle (Ayumi RSI v1, A-REQ-3).

Card: ebde95c5-cf9a-4541-a068-56e0cc748146.
Spec: docs/specs/ayumi-rsi-v1-draft.md — STAGE A, A-REQ-3.

WHAT IT DOES
------------
Runs the repository's OWN tournament machinery over the git-tracked XAUUSD
bar exports and emits per-cell metrics as JSON:

  * tournament.harness._extract_signals_from_strategy  (signal walk)
  * tournament.harness._simulate_trades                (trade simulator)
  * tournament.harness.cost_model_for                  (FTMO cost model)
  * tournament.scorecard.build_scorecard_row           (scorecard metrics)

WHY IT EXISTS
-------------
The tournament harness CLI reads bars from DuckDB. This host has no
duckdb/pandas/numpy wheels and AGENTS.md forbids installing packages, so the
CLI cannot open a bar source here. This runner changes exactly ONE thing --
the bar source (CSV export instead of DuckDB) -- and reuses everything else.

It applies nothing: proposals-only mode (level (a)). It writes metrics only.

Usage:
    python3 scripts/rsi_cycle_runner.py --out /tmp/cycle1.json
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import statistics
import sys
import time
import types
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SYMBOL = "XAUUSD"
CYCLE_ID = "rsi-stage-a-cycle-001"
SPREAD_PIPS = 0.8  # data/spreads/xauusd_spread_stats.json p50, all timeframes
RISK_PER_TRADE = 0.005
#: Uniform per-cell bar budget.
#:
#: Every registered strategy in this cycle recomputes its indicators over the
#: WHOLE bar history on every bar (dual_tf_squeeze_pro::_calculate_adx,
#: rsi_threshold::_rsi_wilder, donchian_atr_trend_v2, bb_rsi_reversion), i.e.
#: O(N^2) in the number of bars. At the full 36k-bar in-sample window that is
#: hours of CPU per cell, so every cell is capped and the cap is recorded in
#: the cell output. The cap is identical for every strategy and timeframe, so
#: variant-vs-baseline comparisons stay like-for-like.
MAX_BARS_PER_CELL = 5000

# Windows: IS (derivation) and OOS (holdout), disjoint by construction.
WINDOWS = {
    "IS": ("2024-09-06", "2026-03-31"),
    "OOS": ("2026-04-01", "2026-10-27"),
}


@dataclass(frozen=True)
class Variant:
    """One (strategy, parameter-diff) cell of the cycle's search space."""

    label: str
    strategy_id: str
    config_module: str
    config_class: str
    overrides: dict[str, Any] = field(default_factory=dict)
    timeframes: tuple[str, ...] = ("M15",)
    hypothesis: str = ""
    #: Per-timeframe cap on the number of bars fed to the signal walk.
    #:
    #: dual_tf_squeeze_pro recomputes ADX over the WHOLE bar history on every
    #: bar (src/forex_bot/strategies/dual_tf_squeeze_pro.py::_calculate_adx),
    #: i.e. O(N^2). At the full 36k-bar window that is hours of CPU per cell,
    #: so this strategy is capped and the cap is recorded in every cell.
    max_bars: dict[str, int] = field(default_factory=dict)


# ── The cycle's proposal candidates ─────────────────────────────────────────
# Every entry is a PARAMETER DIFF against the strategy's shipped defaults.
# The repo's own research (docs/research/strategy-optimization-research.md
# §A.6) marks bb_rsi_reversion deprecated and names dual_tf_squeeze_pro as
# the replacement, so that pair carries the first hypotheses.
VARIANTS: tuple[Variant, ...] = (
    Variant(
        "dual_tf_squeeze_pro", "dual_tf_squeeze_pro",
        "strategies.dual_tf_squeeze_pro", "DualTFSqueezeProConfig",
        {}, ("M15", "H1"),
        "baseline: shipped defaults",
        {"M15": 5000, "H1": 4000},
    ),
    Variant(
        "dual_tf_squeeze_pro/cooldown20", "dual_tf_squeeze_pro",
        "strategies.dual_tf_squeeze_pro", "DualTFSqueezeProConfig",
        {"cooldown_bars_m15": 20}, ("M15",),
        "H1: the 10-bar cooldown lets the strategy re-enter the same move; "
        "doubling it should cut correlated re-entries.",
        {"M15": 5000},
    ),
    Variant(
        "dual_tf_squeeze_pro/adx22", "dual_tf_squeeze_pro",
        "strategies.dual_tf_squeeze_pro", "DualTFSqueezeProConfig",
        {"adx_min_h1": 22.0}, ("M15",),
        "H1: the H1 ADX confirmation gate at 18 admits chop; raising it to 22 "
        "should cut false breakouts.",
        {"M15": 5000},
    ),
    Variant(
        "dual_tf_squeeze_pro/rsi_zone", "dual_tf_squeeze_pro",
        "strategies.dual_tf_squeeze_pro", "DualTFSqueezeProConfig",
        {"rsi_zone_min": 45.0, "rsi_zone_max": 55.0}, ("M15",),
        "H1: narrow the M15 RSI confirmation zone 40-60 -> 45-55 so only "
        "neutral-to-extreme momentum qualifies.",
        {"M15": 5000},
    ),
    Variant(
        "donchian_atr_trend_v2", "donchian_atr_trend_v2",
        "strategies.donchian_atr_trend_v2", "DonchianATRConfig",
        {}, ("M15", "H1"),
        "baseline: shipped defaults",
    ),
    Variant(
        "donchian_atr_trend_v2/donchian30", "donchian_atr_trend_v2",
        "strategies.donchian_atr_trend_v2", "DonchianATRConfig",
        {"donchian_period": 30}, ("M15",),
        "H2: a 20-bar Donchian break on XAUUSD M15 is noise-dominated; 30 "
        "should raise signal quality.",
    ),
    Variant(
        "donchian_atr_trend_v2/trail3", "donchian_atr_trend_v2",
        "strategies.donchian_atr_trend_v2", "DonchianATRConfig",
        {"atr_trail_multiplier": 3.0}, ("M15",),
        "H3: a 2.5-ATR trail exits XAUUSD trends prematurely; 3.0 should let "
        "winners run.",
    ),
    Variant(
        "rsi_threshold", "rsi_threshold",
        "strategies.rsi_threshold", "RSIThresholdConfig",
        {}, ("M15", "H1"),
        "baseline: shipped defaults",
    ),
    Variant(
        "rsi_threshold/zone25_75", "rsi_threshold",
        "strategies.rsi_threshold", "RSIThresholdConfig",
        {"oversold": 25.0, "overbought": 75.0}, ("M15",),
        "H4: 20/80 RSI crosses fire on ordinary pullbacks; 25/75 should cut "
        "low-quality signals.",
    ),
    Variant(
        "rsi_threshold/period21", "rsi_threshold",
        "strategies.rsi_threshold", "RSIThresholdConfig",
        {"rsi_period": 21}, ("M15",),
        "H5: a 21-period RSI reacts slower and should cut whipsaw crosses.",
    ),
    Variant(
        "bb_rsi_reversion", "bb_rsi_reversion",
        "strategies.bb_rsi_reversion", "BBRSIConfig",
        {}, ("M15",),
        "baseline only: the strategy is deprecated (PF < 0.3 per research "
        "section A.6) -- measured here to document its state, not to improve it.",
    ),
)


# ── Runtime bootstrap ───────────────────────────────────────────────────────
def bootstrap_runtime() -> None:
    """Make the repo importable with no duckdb/pandas/numpy wheels.

    Three narrow shims:
      * duckdb / pandas / pyarrow are stub modules. tournament.harness imports
        them at module scope for the DuckDB bar reader and type hints; the CSV
        bar path never reaches them.
      * ``backtest`` and ``backtest.strategies`` are registered as namespace
        packages so their __init__ files do not run. backtest/__init__.py
        imports a numpy-dependent scalper strategy; the strategy modules used
        here import backtest.strategies.isignal_strategy directly.
    """
    for name in ("src", "src/forex_bot"):
        p = str(REPO_ROOT / name)
        if p not in sys.path:
            sys.path.insert(0, p)
    for name in ("duckdb", "pandas", "pyarrow"):
        if name not in sys.modules:
            stub = types.ModuleType(name)
            stub.__getattr__ = lambda attr: None  # type: ignore[attr-defined]
            sys.modules[name] = stub
    for name, rel in (
        ("backtest", "src/forex_bot/backtest"),
        ("backtest.strategies", "src/forex_bot/backtest/strategies"),
    ):
        if name not in sys.modules:
            mod = types.ModuleType(name)
            mod.__path__ = [str(REPO_ROOT / rel)]  # type: ignore[attr-defined]
            sys.modules[name] = mod


# ── Minimal frame: the slice of the pandas API the harness actually uses ───
class _ILoc:
    def __init__(self, values: list[Any]) -> None:
        self._values = values

    def __getitem__(self, idx: int) -> Any:
        return self._values[idx]


class _Column:
    def __init__(self, values: list[Any]) -> None:
        self._values = values

    def __len__(self) -> int:
        return len(self._values)

    def tolist(self) -> list[Any]:
        return list(self._values)

    def fillna(self, value: Any) -> "_Column":
        return _Column([value if v is None else v for v in self._values])

    @property
    def iloc(self) -> _ILoc:
        return _ILoc(self._values)


class _Frame:
    """Duck-typed stand-in for the harness's pandas DataFrame argument."""

    def __init__(self, columns: dict[str, list[Any]]) -> None:
        self._columns = columns

    def __len__(self) -> int:
        return len(self._columns["time_utc"])

    def __getitem__(self, name: str) -> _Column:
        return _Column(self._columns[name])


_BAR_CACHE: dict[tuple[str, str, str], "_Frame"] = {}


def load_bars(timeframe: str, start: str, end: str) -> _Frame:
    """Load a window of XAUUSD bars from the git-tracked CSV export (cached)."""
    key = (timeframe, start, end)
    cached = _BAR_CACHE.get(key)
    if cached is not None:
        return cached
    path = (
        REPO_ROOT / "data" / "exports" / "market_bars_deep"
        / f"{SYMBOL}_{timeframe}_full.csv"
    )
    if not path.is_file():
        raise FileNotFoundError(path)
    lo = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    hi = datetime.strptime(end, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    cols: dict[str, list[Any]] = {
        "time_utc": [], "date_utc": [], "open": [], "high": [],
        "low": [], "close": [], "volume": [], "spread_pips": [],
    }
    with path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            ts = datetime.strptime(row["Date"], "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc
            )
            if ts < lo or ts >= hi:
                continue
            cols["time_utc"].append(ts)
            cols["date_utc"].append(ts.date())
            cols["open"].append(float(row["Open"]))
            cols["high"].append(float(row["High"]))
            cols["low"].append(float(row["Low"]))
            cols["close"].append(float(row["Close"]))
            cols["volume"].append(float(row["Volume"]))
            cols["spread_pips"].append(SPREAD_PIPS)
    if not cols["time_utc"]:
        raise ValueError(f"no {SYMBOL} {timeframe} bars in {start}..{end}")
    frame = _Frame(cols)
    _BAR_CACHE[key] = frame
    return frame


# ── Cell execution ──────────────────────────────────────────────────────────
def _cap_for(variant: "Variant | None", timeframe: str) -> int | None:
    """Effective bar cap for a cell: the stricter of the global budget and
    any per-variant cap."""
    caps = [MAX_BARS_PER_CELL]
    if variant is not None:
        per = variant.max_bars.get(timeframe)
        if per is not None:
            caps.append(per)
    return min(caps)


def run_cell(harness, scorecard, variant: Variant, timeframe: str,
             window: str) -> dict[str, Any]:
    """Run one (variant, timeframe, window) cell through the repo's harness."""
    import importlib

    start, end = WINDOWS[window]
    frame = load_bars(timeframe, start, end)
    cap = _cap_for(variant, timeframe)
    bars_loaded = len(frame)
    truncated = False
    if cap is not None and bars_loaded > cap:
        # Keep the MOST RECENT bars of the window (the holdout end), so the
        # cap truncates history rather than the evaluation period.
        # A NEW frame is built on purpose: the cached frame is shared by every
        # cell, and mutating it in place would silently cap every later cell
        # on this timeframe as well.
        frame = _Frame({k: v[-cap:] for k, v in frame._columns.items()})
        truncated = True
    bars_used = len(frame)

    mod = importlib.import_module(variant.config_module)
    cfg_cls = getattr(mod, variant.config_class)
    cfg = cfg_cls(**variant.overrides)

    strategy_module, strategy_class = harness.STRATEGY_CLASS_MAP[
        variant.strategy_id
    ].split(":", 1)
    cls = getattr(importlib.import_module(strategy_module), strategy_class)
    instance = cls(config=cfg)

    original = harness._build_strategy_instance
    harness._build_strategy_instance = lambda _sid, symbol=None: instance
    try:
        signals = harness._extract_signals_from_strategy(
            variant.strategy_id, frame, symbol=SYMBOL
        )
    finally:
        harness._build_strategy_instance = original

    cost_model = harness.cost_model_for(SYMBOL)
    trades = harness._simulate_trades(
        frame, signals, cost_model=cost_model, starting_equity=1.0
    )
    row = scorecard.build_scorecard_row(
        strategy_id=variant.strategy_id,
        symbol=SYMBOL,
        timeframe=timeframe,
        starting_equity=1.0,
        trades=trades,
        dates=[d.isoformat() for d in frame["date_utc"].tolist()],
        trade_entry_bars=[t["entry_bar"] for t in trades],
        source=f"csv:data/exports/market_bars_deep/{SYMBOL}_{timeframe}_full.csv",
    )
    return {
        "variant": variant.label,
        "strategy_id": variant.strategy_id,
        "timeframe": timeframe,
        "window": window,
        "window_start": start,
        "window_end": end,
        "bars": bars_used,
        "bars_available": bars_loaded,
        "bars_truncated": truncated,
        "bar_cap": cap,
        "signals": len(signals),
        "overrides": dict(variant.overrides),
        "hypothesis": variant.hypothesis,
        "metrics": summarize(trades, row),
        # Per-trade ledger, persisted so the gate review can rebuild the
        # evidence projection without re-running the backtest.
        "trades": [
            {
                "entry_bar": t["entry_bar"],
                "bars_held": t["bars_held"],
                "pnl_fraction": t["pnl_fraction"],
                "pnl_fraction_gross": t.get("pnl_fraction_gross"),
                "exit_reason": t.get("exit_reason"),
                "cost_modeled": t.get("cost_modeled"),
            }
            for t in trades
        ],
    }


def summarize(trades: list[dict], row) -> dict[str, Any]:
    """Cycle metrics for one cell (derived from the harness's trade list)."""
    out: dict[str, Any] = {
        "trade_count": row.trade_count,
        "return_pct": row.return_pct,
        "max_dd_pct": row.max_dd_pct,
        "daily_dd_breaches": row.daily_dd_breaches,
        "total_dd_breaches": row.total_dd_breaches,
        "cost_modeled": row.cost_modeled,
        "source": row.source,
    }
    if not trades:
        out.update({
            "win_rate": None, "profit_factor": None, "expectancy_r": None,
            "pnl_mean": None, "pnl_std": None, "sharpe_per_trade": None,
            "max_consecutive_losses": 0, "exit_reasons": {}, "gross_profit_factor": None,
        })
        return out
    pnls = [float(t["pnl_fraction"]) for t in trades]
    gross = [float(t.get("pnl_fraction_gross", 0.0)) for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    gsum = sum(p for p in gross if p > 0)
    gloss = abs(sum(p for p in gross if p < 0))
    reasons: dict[str, int] = {}
    streak = worst_streak = 0
    for t in trades:
        r = str(t.get("exit_reason", "unknown"))
        reasons[r] = reasons.get(r, 0) + 1
        if float(t["pnl_fraction"]) <= 0:
            streak += 1
            worst_streak = max(worst_streak, streak)
        else:
            streak = 0
    mean = statistics.fmean(pnls)
    std = statistics.pstdev(pnls) if len(pnls) > 1 else 0.0
    out.update({
        "win_rate": len(wins) / len(pnls),
        "profit_factor": (sum(wins) / abs(sum(losses))) if losses else None,
        "gross_profit_factor": (gsum / gloss) if gloss else None,
        "expectancy_r": (mean / RISK_PER_TRADE) if RISK_PER_TRADE else None,
        "pnl_mean": mean,
        "pnl_std": std,
        "sharpe_per_trade": (mean / std) if std else None,
        "max_consecutive_losses": worst_streak,
        "exit_reasons": reasons,
    })
    return out


# ── Append-safe cycle log (REQ-1.5 / REQ-3.3) ──────────────────────────────
CYCLE_LOG_SCHEMA = "rsi-cycle-log-v1"
GENESIS_HASH = "0" * 64


def _log_entry(sequence: int, event: str, payload: dict[str, Any],
               prev_hash: str, recorded_at: str) -> dict[str, Any]:
    body = {
        "schema": CYCLE_LOG_SCHEMA,
        "sequence": sequence,
        "recorded_at": recorded_at,
        "cycle_id": CYCLE_ID,
        "event": event,
        "payload": payload,
        "prev_hash": prev_hash,
    }
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    body["entry_hash"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return body


def append_cycle_log(path: Path, event: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Append ONE event to the cycle log. Append-only, hash-chained, fsynced.

    The chain makes truncation, reordering and in-place edits detectable: each
    line carries prev_hash (the previous line's entry_hash) and entry_hash
    (sha256 over the canonical JSON of every other field). An existing file
    is verified before anything is appended, so a corrupt log fails closed
    instead of being extended on top of damage.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    sequence = 0
    prev_hash = GENESIS_HASH
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            entry = json.loads(line)
            expected = _log_entry(
                entry["sequence"], entry["event"], entry["payload"],
                entry["prev_hash"], entry["recorded_at"],
            )
            if expected["entry_hash"] != entry["entry_hash"]:
                raise ValueError(
                    f"cycle log chain broken at sequence {entry['sequence']} -- refusing to append"
                )
            sequence = int(entry["sequence"])
            prev_hash = str(entry["entry_hash"])
    entry = _log_entry(
        sequence + 1, event, payload, prev_hash,
        datetime.now(timezone.utc).isoformat(),
    )
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return entry


# ── Analysis: rank proposals, then review each one through the Cabal gate ───
def _gate_trades(cell: dict[str, Any], timeframe: str,
                 variant: "Variant | None", signal: Any) -> list[Any]:
    """Rebuild the gate's trade projection from a cell's persisted trade list.

    The gate reads a projection of closed trades; the cell persisted the
    harness's trade events (entry bar, bars held, net P&L), which is enough to
    rebuild it exactly, so the gate never has to re-run the backtest.
    """
    from cabal_gate import types as ct

    frame = load_bars(timeframe, cell["window_start"], cell["window_end"])
    cap = _cap_for(variant, timeframe)
    if cap is not None and len(frame) > cap:
        frame = _Frame({k: v[-cap:] for k, v in frame._columns.items()})
    times = frame["time_utc"].tolist()
    trades: list[Any] = []
    for t in cell.get("trades", []):
        idx = min(int(t["entry_bar"]) + int(t["bars_held"]), len(times) - 1)
        trades.append(ct.Trade(
            signal=signal,
            closed_at=times[idx],
            is_win=float(t["pnl_fraction"]) > 0,
            net_pnl=float(t["pnl_fraction"]),
            # The harness's signal projection does not carry per-signal
            # confidence, so every trade qualifies against the threshold.
            confidence=1.0,
        ))
    return trades


def _bar_for(baseline_trades: list[Any], baseline_is: dict[str, Any],
             signal: Any) -> Any:
    """Build the CANDIDATE bar the gate would compare a proposal against.

    The thresholds are anchored to the UNMODIFIED strategy's own in-sample
    result on the same timeframe, so the bar asks "does the variant at least
    match what the shipped default already achieved, out of sample?".

    The win-rate and drawdown thresholds are computed with the GATE'S OWN
    metric functions, not with the tournament harness's daily-equity-curve
    numbers: the two are different constructions, and comparing a bar
    threshold in one unit against an evidence metric in another is exactly the
    unit mismatch the gate refuses.

    The bar is deliberately NOT ratified: ratifying a threshold set is a
    Owner-lane act (spec §5 / A-REQ-2). It exists only to give the gate a
    threshold to compare against inside this dry-run cycle.
    """
    from cabal_gate import evidence as ce
    from cabal_gate import types as ct

    stats = ct.SignalStats(
        signal=signal,
        fp_baseline=0.0,
        confidence_threshold=0.0,
        calibrated_win_rate=None,
        max_drawdown=None,
        heartbeat_age_seconds=None,
        heartbeat_source_present=True,
    )
    win_rate = 0.0
    max_dd = 1.0
    if baseline_trades:
        wr = ce.compute_fp_adjusted_win_rate(baseline_trades, stats)
        dd = ce.compute_max_drawdown(
            baseline_trades, ct.DrawdownUnit.FRACTION_OF_PEAK
        )
        win_rate = float(wr.value) if wr.value is not None else 0.0
        max_dd = float(dd.value) if dd.value is not None else 1.0
    return ct.BarVersion(
        version="cycle-001-candidate-unratified",
        min_trade_count=len(baseline_trades),
        min_win_rate=win_rate,
        max_drawdown=max_dd,
        derived_from="cycle-001 baseline in-sample window",
        derived_window=ct.EvidenceWindow(
            label="cycle-001-IS",
            start=datetime.strptime(
                baseline_is["window_start"], "%Y-%m-%d"
            ).replace(tzinfo=timezone.utc),
            end=datetime.strptime(
                baseline_is["window_end"], "%Y-%m-%d"
            ).replace(tzinfo=timezone.utc),
        ),
        created_at=datetime.now(timezone.utc),
        temporal=ct.TemporalContract(),
        best_of_n_power=1.0,
        drawdown_unit=ct.DrawdownUnit.FRACTION_OF_PEAK,
    )


def gate_review(variant: Variant, oos_cell: dict[str, Any],
                baseline_is: dict[str, Any], timeframe: str) -> dict[str, Any]:
    """Run one proposal through the repository's real Cabal gate modules."""
    from cabal_gate import bar as cb
    from cabal_gate import case as cc
    from cabal_gate import evidence as ce
    from cabal_gate import types as ct

    now = datetime.now(timezone.utc)
    signal = ct.SignalRef(
        token=f"rsi-cycle-001-{variant.label}-{timeframe}",
        strategy=variant.strategy_id,
        direction="both",
    )
    frame = load_bars(timeframe, oos_cell["window_start"], oos_cell["window_end"])
    cap = _cap_for(variant, timeframe)
    if cap is not None and len(frame) > cap:
        frame = _Frame({k: v[-cap:] for k, v in frame._columns.items()})
    times = frame["time_utc"].tolist()

    trades: list[Any] = []
    for t in oos_cell.get("trades", []):
        idx = min(int(t["entry_bar"]) + int(t["bars_held"]), len(times) - 1)
        trades.append(ct.Trade(
            signal=signal,
            closed_at=times[idx],
            is_win=float(t["pnl_fraction"]) > 0,
            net_pnl=float(t["pnl_fraction"]),
            # The harness's signal projection does not carry per-signal
            # confidence, so every trade qualifies against the threshold.
            confidence=1.0,
        ))
    baseline_trades = _gate_trades(
        baseline_is, timeframe, variant, signal
    )

    stats = ct.SignalStats(
        signal=signal,
        fp_baseline=0.0,
        confidence_threshold=0.0,
        calibrated_win_rate=oos_cell["metrics"].get("win_rate"),
        max_drawdown=oos_cell["metrics"].get("max_dd_pct"),
        heartbeat_age_seconds=None,
        heartbeat_source_present=True,
    )
    window = ct.EvidenceWindow(
        label=f"cycle-001-{timeframe}-OOS",
        start=datetime.strptime(
            oos_cell["window_start"], "%Y-%m-%d"
        ).replace(tzinfo=timezone.utc),
        end=datetime.strptime(
            oos_cell["window_end"], "%Y-%m-%d"
        ).replace(tzinfo=timezone.utc),
    )
    evidence = ce.compile_evidence(
        signal, trades, stats, window, candidates_considered=1,
        drawdown_unit=ct.DrawdownUnit.FRACTION_OF_PEAK,
    )
    bar = _bar_for(baseline_trades, baseline_is, signal)
    holdout_ok = True
    holdout_error = None
    try:
        ce.assert_holdout_disjoint(window, bar.derived_window)
    except ce.HoldoutViolation as exc:
        holdout_ok = False
        holdout_error = str(exc)

    decision = cb.evaluate_evidence_against_bar(evidence, bar, now=now)
    case_text = None
    case_error = None
    try:
        case = cc.build_case(evidence, decision, bar, stats, now=now)
        case_text = case.to_text() if hasattr(case, "to_text") else repr(case)
    except Exception as exc:  # noqa: BLE001
        case_error = f"{type(exc).__name__}: {exc}"

    # Threshold probe: the numeric comparison the gate WOULD have made had
    # the candidate bar been ratified. This is NOT a gate decision.
    ev_trades = evidence.trade_count.value
    ev_wr = evidence.win_rate.value
    ev_dd = evidence.max_drawdown.value
    probe = [
        {
            "metric": "trade_count",
            "observed": ev_trades,
            "threshold": bar.min_trade_count,
            "direction": "min",
            "passes": (ev_trades is not None and ev_trades >= bar.min_trade_count),
        },
        {
            "metric": "win_rate",
            "observed": ev_wr,
            "threshold": bar.required_win_rate(1),
            "direction": "min",
            "passes": (ev_wr is not None and ev_wr >= bar.required_win_rate(1)),
        },
        {
            "metric": "max_drawdown",
            "observed": ev_dd,
            "threshold": bar.max_drawdown,
            "direction": "max",
            "passes": (ev_dd is not None and ev_dd <= bar.max_drawdown),
        },
    ]
    return {
        "gate_modules_used": [
            "cabal_gate.evidence.compile_evidence",
            "cabal_gate.evidence.assert_holdout_disjoint",
            "cabal_gate.bar.evaluate_evidence_against_bar",
            "cabal_gate.case.build_case",
        ],
        "bar_version": bar.version,
        "bar_ratified": bar.is_ratified,
        "holdout_disjoint": holdout_ok,
        "holdout_error": holdout_error,
        "evidence": {
            "trade_count": evidence.trade_count.value,
            "trade_count_status": evidence.trade_count.status.value,
            "win_rate": ev_wr,
            "win_rate_status": evidence.win_rate.status.value,
            "max_drawdown": ev_dd,
            "max_drawdown_status": evidence.max_drawdown.status.value,
            "drawdown_unit": evidence.drawdown_unit.value,
        },
        "decision": {
            "outcome": decision.outcome.value,
            "reason": decision.reason.value if decision.reason else None,
            "detail": decision.detail,
            "recommendation": decision.recommendation,
            "bar_version": decision.bar_version,
        },
        "threshold_probe_not_a_gate_decision": probe,
        "case_text": case_text,
        "case_error": case_error,
    }


def analyze(cells_path: Path, out_path: Path) -> dict[str, Any]:
    """Rank the cycle's proposals and review each through the Cabal gate."""
    cells = [
        json.loads(line)
        for line in cells_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    by_key = {
        (c["variant"], c["timeframe"], c["window"]): c for c in cells
    }
    baselines = {
        (v.strategy_id, tf): v.label
        for v in VARIANTS if not v.overrides for tf in v.timeframes
    }

    ranked: list[dict[str, Any]] = []
    for variant in VARIANTS:
        if not variant.overrides:
            continue
        for timeframe in variant.timeframes:
            is_cell = by_key.get((variant.label, timeframe, "IS"))
            oos_cell = by_key.get((variant.label, timeframe, "OOS"))
            base_label = baselines.get((variant.strategy_id, timeframe))
            base_is = by_key.get((base_label, timeframe, "IS")) if base_label else None
            base_oos = by_key.get((base_label, timeframe, "OOS")) if base_label else None
            if not (is_cell and oos_cell and base_is and base_oos):
                continue
            if "error" in oos_cell or "error" in is_cell:
                continue
            im, om = is_cell["metrics"], oos_cell["metrics"]
            bim, bom = base_is["metrics"], base_oos["metrics"]
            ranked.append({
                "proposal_id": f"P-{variant.label}-{timeframe}",
                "variant_label": variant.label,
                "strategy_id": variant.strategy_id,
                "timeframe": timeframe,
                "hypothesis": variant.hypothesis,
                "parameter_diff": variant.overrides,
                "baseline_variant": base_label,
                "in_sample": {
                    "window": [is_cell["window_start"], is_cell["window_end"]],
                    "bars": is_cell["bars"],
                    "bar_cap": is_cell.get("bar_cap"),
                    "bars_truncated": is_cell.get("bars_truncated"),
                    "metrics": im,
                },
                "out_of_sample": {
                    "window": [oos_cell["window_start"], oos_cell["window_end"]],
                    "bars": oos_cell["bars"],
                    "bar_cap": oos_cell.get("bar_cap"),
                    "bars_truncated": oos_cell.get("bars_truncated"),
                    "metrics": om,
                },
                "baseline_out_of_sample": {
                    "window": [base_oos["window_start"], base_oos["window_end"]],
                    "bars": base_oos["bars"],
                    "metrics": bom,
                },
                "expected_metric_deltas": {
                    "oos_expectancy_r": _delta(om.get("expectancy_r"), bom.get("expectancy_r")),
                    "oos_win_rate": _delta(om.get("win_rate"), bom.get("win_rate")),
                    "oos_profit_factor": _delta(om.get("profit_factor"), bom.get("profit_factor")),
                    "oos_return_pct": _delta(om.get("return_pct"), bom.get("return_pct")),
                    "oos_max_dd_pct": _delta(om.get("max_dd_pct"), bom.get("max_dd_pct")),
                    "oos_trade_count": _delta(om.get("trade_count"), bom.get("trade_count")),
                },
                "_sort": (
                    om.get("expectancy_r") if om.get("expectancy_r") is not None else -1e9
                ),
                "_oos": om,
            })

    ranked.sort(key=lambda r: (r["_sort"], r["out_of_sample"]["metrics"].get("trade_count") or 0), reverse=True)
    for i, r in enumerate(ranked, start=1):
        r["rank"] = i
        r["gate_review"] = gate_review(
            next(v for v in VARIANTS if v.label == r["variant_label"]),
            by_key[(r["variant_label"], r["timeframe"], "OOS")],
            by_key[(r["baseline_variant"], r["timeframe"], "IS")],
            r["timeframe"],
        )
        r["rollback_note"] = _rollback_note(r)
        r.pop("_sort", None)
        r.pop("_oos", None)

    payload = {
        "schema": "rsi_cycle_review_v1",
        "cycle_id": CYCLE_ID,
        "card_id": "ebde95c5-cf9a-4541-a068-56e0cc748146",
        "spec": "docs/specs/ayumi-rsi-v1-draft.md (STAGE A, A-REQ-3)",
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "data_scope": {
            "symbol": SYMBOL,
            "reason": "fx bars in-repo are stale (EURUSD/GBPUSD 2026-07-10, "
                      "USDJPY 2026-09-15) and the import gate is a separate card "
                      "(eb9b192a); cycle 1 is scoped to XAUUSD only",
            "windows": WINDOWS,
            "bar_source": "data/exports/market_bars_deep/XAUUSD_{M15,H1}_full.csv",
            "spread_model": "Liora FTMO cost model (spread 3.0 pips, commission "
                            "3.5 USD/lot, slippage 0.2 pips) via "
                            "tournament.harness.cost_model_for",
        },
        "proposals": ranked,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    return payload


def _delta(new: Any, old: Any) -> Any:
    if new is None or old is None:
        return None
    try:
        return round(float(new) - float(old), 6)
    except (TypeError, ValueError):
        return None


def _rollback_note(proposal: dict[str, Any]) -> str:
    diff = proposal["parameter_diff"]
    name = proposal["strategy_id"]
    return (
        f"Rollback: revert {name} to its shipped defaults (the parameter diff "
        f"{diff} is the ONLY change proposed); the cycle makes no change to any "
        f"trading configuration, so rollback is 'discard the proposal'. No "
        f"config file, risk limit, or registry entry is touched by this cycle."
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", help="JSON output path")
    ap.add_argument("--only", default="", help="substring filter on variant label")
    ap.add_argument("--log", help="append one cycle-log event to this path")
    ap.add_argument("--jsonl", help="append each finished cell to this JSONL file")
    ap.add_argument("--event", default="", help="cycle-log event name")
    ap.add_argument("--payload", default="{}", help="cycle-log event payload (JSON)")
    ap.add_argument("--analyze", help="rank proposals from this cells JSONL file")
    ap.add_argument("--analyze-out", help="review JSON output path")
    args = ap.parse_args()

    if args.analyze:
        bootstrap_runtime()
        payload = analyze(Path(args.analyze), Path(args.analyze_out or "/tmp/rsi_review.json"))
        print(json.dumps({
            "proposals": len(payload["proposals"]),
            "ranking": [
                {
                    "rank": p["rank"],
                    "id": p["proposal_id"],
                    "gate": p["gate_review"]["decision"]["outcome"],
                    "reason": p["gate_review"]["decision"]["reason"],
                }
                for p in payload["proposals"]
            ],
        }, indent=2))
        return 0

    if args.log:
        entry = append_cycle_log(
            Path(args.log), args.event or "note", json.loads(args.payload)
        )
        print(json.dumps(entry, sort_keys=True))
        return 0

    if not args.out:
        ap.error("--out is required unless --log is used")

    bootstrap_runtime()
    from tournament import harness, scorecard  # noqa: PLC0415

    results: list[dict[str, Any]] = []
    jsonl = Path(args.jsonl) if args.jsonl else None
    if jsonl is not None:
        jsonl.parent.mkdir(parents=True, exist_ok=True)
    done_keys: set[tuple[str, str, str]] = set()
    if jsonl is not None and jsonl.is_file():
        # Resume: cells already checkpointed are not re-run.
        for line in jsonl.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            prior = json.loads(line)
            done_keys.add(
                (prior["variant"], prior["timeframe"], prior["window"])
            )
        if done_keys:
            print(f"resuming: {len(done_keys)} cells already done", flush=True)
    for variant in VARIANTS:
        if args.only and args.only not in variant.label:
            continue
        for timeframe in variant.timeframes:
            for window in ("IS", "OOS"):
                if (variant.label, timeframe, window) in done_keys:
                    continue
                started = time.time()
                try:
                    cell = run_cell(harness, scorecard, variant, timeframe, window)
                except Exception as exc:  # noqa: BLE001
                    cell = {
                        "variant": variant.label,
                        "strategy_id": variant.strategy_id,
                        "timeframe": timeframe,
                        "window": window,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                cell["elapsed_seconds"] = round(time.time() - started, 1)
                results.append(cell)
                if jsonl is not None:
                    # Checkpoint every finished cell so a killed run keeps its work.
                    with jsonl.open("a", encoding="utf-8") as handle:
                        handle.write(json.dumps(cell, sort_keys=True) + "\n")
                        handle.flush()
                        os.fsync(handle.fileno())
                print(
                    f"done {variant.label} {timeframe} {window} "
                    f"in {cell['elapsed_seconds']}s",
                    flush=True,
                )

    payload = {
        "schema": "rsi_cycle_cells_v1",
        "symbol": SYMBOL,
        "windows": WINDOWS,
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "cells": results,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    print(f"wrote {out} ({len(results)} cells)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
