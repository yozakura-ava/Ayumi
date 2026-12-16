"""RSI2-1 per-trade emission (card 604bc6e7 m1) + AC6 determinism.

The v2 cell runner re-executes the v1 pipeline by IMPORTING its building
blocks (never modifying them) and captures the per-trade detail that v1's
``run_cell`` computes internally but drops, returning aggregates only —
the negative finding RSI2-1 answers.

Aggregate parity (RSI2-10 prerequisite): every v2 aggregate is computed by
the SAME expression over the SAME objects as ``run_cell``
(scripts/rsi_cycle_runner_stageb.py lines ~1006-1030):

    outcomes_r    = [t["pnl_fraction"] / RISK_PER_TRADE for t in trades]
    wins/losses   = split on r > 0 / r <= 0
    expectancy_r  = statistics.mean(outcomes_r)
    profit_factor = sum(wins) / -sum(losses)   (when gross_loss > 0)

Identical expressions over identical floats in identical order are
bit-identical, so the anchor regression can enforce 0-tolerance against the
recorded baselines.

Per-trade row (AC1): entry/exit ts, side, outcome_r (net + gross), MFE, MAE,
cell identity, exit metadata. MAE mirrors v1's ``_mfe_r`` exactly (adverse
excursion, bar-after-entry through exit bar inclusive, exit-bar-intrabar
caveat identical to MFE's — the exit-bar extreme may post-date an intrabar
exit, so both are bounds).

Determinism (AC6): the per-trade artifact payload contains ONLY data derived
from (code, bars, cell config): no wall-clock, no paths, no snapshot hashes.
json.dumps(sort_keys=True) + Python's stable float repr => byte-identical
re-runs; ``scripts/rsi_v2.replay`` proves it with cmp on real data.

CSV filename-mismatch workaround (throughput report 2026-11 §0.1 row 5 —
STILL OPEN): the legacy loader expects ``<SYMBOL>_<TF>.csv`` while the deep
exports are ``<SYMBOL>_<TF>_full.csv``; a bare fallback silently returns
empty. This module never constructs deep-CSV paths itself — all bar reads go
through stageb ``MarketBars`` (``_csv_path`` uses the ``_full.csv``
convention), so the defect cannot bite this code path.
"""

from __future__ import annotations

import json
import os
import statistics
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]

TRADES_ARTIFACT_NAME = "trades.json"
#: Higher-timeframe context for the RSI2-4 HTF alignment feature (spec: 200EMA H1).
HTF_TIMEFRAME = "H1"

_STAGEB: Any | None = None


def pin_windows_from_anchors(anchors: dict[str, tuple[str, str, int]]) -> None:
    """Pin RSI_* window envs from recorded anchors (c5 pattern, pre-import).

    MUST run before the first stageb import: ``WINDOWS`` is read at module
    import time. Refuses to override conflicting explicit envs.
    """
    mapping = {"IS": ("RSI_IS_START", "RSI_IS_END"), "OOS": ("RSI_OOS_START", "RSI_OOS_END")}
    for window, (env_start, env_end) in mapping.items():
        if window not in anchors:
            raise RuntimeError(f"no recorded anchor for window {window}")
        start, end, _cap = anchors[window]
        for env, val in ((env_start, start), (env_end, end)):
            cur = os.environ.get(env, "").strip()
            if cur and cur != val:
                raise RuntimeError(
                    f"env {env}={cur} conflicts with recorded anchor {val}; "
                    "unset it or run the baselines mode")
            os.environ[env] = val


def get_stageb(expected_windows: dict[str, tuple[str, str]] | None = None) -> Any:
    """Import + cache the v1 stageb runner (after env pinning).

    ``expected_windows`` (when given) is validated against the imported
    module's effective WINDOWS; a mismatch raises loudly instead of
    replaying against silently-different windows. Because WINDOWS binds at
    import, a second pin inside one interpreter cannot take effect —
    callers needing different windows must use a fresh interpreter (the
    replay CLI does).
    """
    global _STAGEB
    scripts_dir = str(Path(__file__).resolve().parents[1])
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    if _STAGEB is None:
        import rsi_cycle_runner_stageb as R  # noqa: PLC0415 — deliberate lazy import
        _STAGEB = R
    if expected_windows is not None:
        actual = {w: tuple(v) for w, v in _STAGEB.WINDOWS.items()}
        if actual != {w: tuple(v) for w, v in expected_windows.items()}:
            raise RuntimeError(
                f"stageb imported with WINDOWS={actual} but expected {expected_windows}; "
                "windows bind at import — pin envs BEFORE the first import or use "
                "a fresh interpreter (subprocess) for a different pin")
    return _STAGEB


# ---------------------------------------------------------------------------
# MAE — mirrors stageb._mfe_r exactly (documented caveat identical)
# ---------------------------------------------------------------------------
def compute_mae_r(bars: list, trade: dict, sig_by_bar: dict) -> float:
    """TRUE maximum adverse excursion of one trade, in R units (1R = stop distance).

    Mirror of stageb ``_mfe_r`` (cited): the most UNFAVOURABLE price reached
    during the trade's life (lows for longs, highs for shorts), bar AFTER the
    entry bar through the exit bar inclusive; the entry bar's own extremes
    precede the fill and are excluded. Clamped at >= 0 like MFE: a trade
    filled at the entry close that never moves against the position has
    MAE = 0. Same intrabar caveat as MFE: for an intrabar exit, the exit
    bar's opposite extreme may post-date the exit, so the exit-bar-inclusive
    number is an UPPER bound on the true excursion. Rounded to 4dp exactly
    like _mfe_r so the pair travels together.
    """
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


# ---------------------------------------------------------------------------
# per-trade row construction (AC1)
# ---------------------------------------------------------------------------
def build_trade_rows(bars: list, trades: list[dict], signals: list[tuple],
                     cell_id: str, family: str, label: str, symbol: str,
                     timeframe: str, window: str, risk_per_trade: float) -> list[dict]:
    """Build the durable per-trade records (RSI2-1 field set).

    Every trade gets: entry/exit ts, side, outcome_r (net + gross), MFE, MAE,
    cell identity (cell_id/family/label/symbol/timeframe/window), exit
    metadata, cost flags. ``features``/``provenance`` sections are reserved
    (populated by ``rsi_v2.features`` in m2; the TFT builder refuses rows
    whose sections are empty — fail-loud, never approximate).
    """
    from backtest.types import determine_session  # engine session taxonomy (v1 verdict path)

    sig_by_bar = {int(s[0]): s for s in signals}
    n_bars = len(bars)
    rows: list[dict] = []
    for idx, t in enumerate(trades):
        i0 = int(t["entry_bar"])
        sig = sig_by_bar.get(i0)
        if sig is None:  # structural invariant of the simulator: every trade has a signal
            raise RuntimeError(f"trade {idx} in {cell_id} has no matching signal — "
                               "emission refuses unattributable trades")
        direction = int(sig[3])
        held = int(t["bars_held"])
        exit_idx = min(i0 + max(held, 0), n_bars - 1)
        rows.append({
            "trade_id": f"{cell_id}/t{idx:06d}",
            "cell_id": cell_id,
            "family": family,
            "label": label or "baseline",
            "symbol": symbol,
            "timeframe": timeframe,
            "window": window,
            "entry_ts": bars[i0].time.isoformat(),
            "exit_ts": bars[exit_idx].time.isoformat(),
            "entry_bar_idx": i0,
            "exit_bar_idx": exit_idx,
            "bars_held": held,
            "side": direction,
            "session_at_entry": determine_session(bars[i0].time).value,
            "entry_price": round(float(bars[i0].close), 9),
            "sl_price": round(float(sig[1]), 9),
            "tp_price": round(float(sig[2]), 9),
            "exit_reason": t["exit_reason"],
            "outcome_r": t["pnl_fraction"] / risk_per_trade,
            "outcome_r_gross": t["pnl_fraction_gross"] / risk_per_trade,
            "cost_fraction": t.get("cost_fraction", 0.0),
            "cost_modeled": bool(t.get("cost_modeled", False)),
            "mfe_r": _mfe_via_stageb(bars, t, sig_by_bar),
            "mae_r": compute_mae_r(bars, t, sig_by_bar),
            "features": {},
            "provenance": {},
        })
    return rows


def _mfe_via_stageb(bars: list, trade: dict, sig_by_bar: dict) -> float:
    """Delegate MFE to the v1 function so the definition cannot drift."""
    stageb = get_stageb()
    return stageb._mfe_r(bars, trade, sig_by_bar)


# ---------------------------------------------------------------------------
# the v2 cell runner (aggregate parity with run_cell)
# ---------------------------------------------------------------------------
def run_cell_v2(stageb: Any, strategy_id: str, label: str, diff: dict,
                timeframe: str, window: str, cap: int) -> dict[str, Any]:
    """Execute one cell, returning aggregates (v1-parity) + per-trade rows.

    Replicates ``run_cell``'s pipeline expression-for-expression (see module
    docstring) while capturing the per-trade detail. ``stageb`` must be the
    imported v1 module (``get_stageb``) with the market source initialised.
    """
    from tournament.harness import _simulate_trades, cost_model_for

    bars, bmeta = stageb.load_bars(timeframe, *stageb.WINDOWS[window], cap)
    signals, walk_meta = stageb.walk_signals(strategy_id, label, diff, bars)

    # -- frame shim: copied from run_cell's internals (v1 defines these inside
    #    the function body; importing them is impossible without touching the
    #    v1 file, which is out of scope). Semantics identical, byte-for-byte
    #    copy of the three shim classes.
    frame_cols = {
        "open": [b.open for b in bars], "high": [b.high for b in bars],
        "low": [b.low for b in bars], "close": [b.close for b in bars],
    }

    # Proposal-space exit geometry (card def77262): delegated to the ONE
    # stageb helper (same site as run_cell) — floor gate + rescale + active
    # geometry; no duplicated arithmetic here.
    signals, loop_geometry = stageb.apply_loop_target(diff, signals,
                                                      frame_cols["close"])

    class _ILoc:
        def __init__(self, v): self.v = v
        def __getitem__(self, i): return self.v[i]

    class _Col:
        def __init__(self, v):
            self.v = v
            self.iloc = _ILoc(v)
        def __getitem__(self, i): return self.v[i]
        def __len__(self): return len(self.v)

    class _Frame:
        def __init__(self, cols): self.c = cols
        def __getitem__(self, k): return _Col(self.c[k])
        def __len__(self): return len(self.c["close"])

    trades = _simulate_trades(_Frame(frame_cols), signals,
                              cost_model=cost_model_for(stageb.SYMBOL),
                              risk_per_trade=stageb.RISK_PER_TRADE,
                              rr_target=stageb.RR_FLOOR)
    outcomes_r = [t["pnl_fraction"] / stageb.RISK_PER_TRADE for t in trades]
    wins = [r for r in outcomes_r if r > 0]
    losses = [r for r in outcomes_r if r <= 0]
    gross_profit = sum(r for r in wins)
    gross_loss = -sum(r for r in losses)
    cell_id = f"{stageb.family_of(strategy_id)}@{window}"

    rows = build_trade_rows(bars, trades, signals, cell_id,
                            stageb.family_of(strategy_id), label, stageb.SYMBOL,
                            timeframe, window, stageb.RISK_PER_TRADE)

    # features at emission (RSI2-4/16): entry-context features ride the same
    # bars the trades were simulated on. H1 context is loaded with a warmup
    # buffer (EMA200 + slope) ending at the window end; IS windows come from
    # the frozen CSV, OOS from the same composite loader — copy-then-read
    # via the SAME market source, never the live writer.
    htf_bars, htf_citation = _load_htf_bars(stageb, timeframe, window)
    from rsi_v2.features import attach_features
    feature_meta = attach_features(rows, bars=bars, htf_bars=htf_bars, stageb=stageb,
                                   htf_citation=htf_citation)

    cell = {
        "cell_id": cell_id,
        "strategy_id": strategy_id,
        "label": label or "baseline",
        "timeframe": timeframe,
        "window": window,
        "bars": bmeta,
        "signal_count": len(signals),
        "features_meta": feature_meta,
        # v1-parity aggregate block (same expressions, same order — see docstring)
        "trades": {
            "count": len(trades),
            "win_rate": (len(wins) / len(trades)) if trades else None,
            "profit_factor": (gross_profit / gross_loss) if gross_loss > 0 else None,
            "expectancy_r": statistics.mean(outcomes_r) if outcomes_r else None,
            "mean_win_r": statistics.mean(wins) if wins else None,
            "mean_loss_r": statistics.mean(losses) if losses else None,
            "all_cost_modeled": bool(trades) and all(t["cost_modeled"] for t in trades),
        },
        "walk": walk_meta,
        "htf_source": htf_citation or "run-snapshot-composite",
        "loop_geometry": loop_geometry,
    }
    return {"cell": cell, "rows": rows, "bars": bars, "signals": signals}


#: Fallback root for HTF context bars when the composite H1 load fails the
#: stageb seam check (see _load_htf_bars — the DuckDB H1 backfill disagrees
#: with the frozen H1 CSV; the frozen CSV is the cited fallback source).
HTF_FALLBACK_CSV_ROOT = REPO_ROOT / "data" / "exports" / "market_bars_deep"
HTF_FALLBACK_CITATION = (
    "htf-h1-from-frozen-csv: composite H1 load refused by stageb seam "
    "verification (DuckDB H1 backfill disagrees with the frozen deep CSV "
    "across 9097 overlap bars: volumes consistently 2x, at least one OHLC "
    "mismatch at 2024-09-05T22:00Z — data-lane finding routed to the "
    "orchestrator); M15 walked bars remain on the run's pinned snapshot "
    "source; entry-context HTF values use the audit-frozen CSV")


def _load_htf_bars(stageb: Any, timeframe: str, window: str,
                   csv_root: Path | None = None) -> tuple[list, str | None]:
    """Load the HTF (H1) bar context for one cell window, with a 30-day
    lookback buffer so EMA200 + slope are defined from the window start.

    Primary path: the run's OWN market source (same snapshot, same
    copy-then-read contract as the M15 load). If the composite H1 window
    is refused by the stageb seam check, the HTF context falls back to the
    FROZEN deep CSV via an explicit csv-justified source (card ddc7e36f
    note 4) and the fallback citation is returned so every derived feature
    carries ``fallback:<citation>`` provenance (RSI2-16 — never a silent
    source swap). The M15 walked rows ALWAYS come from the run's source.

    Returns (htf_bars, fallback_citation_or_None). The HTF load never
    carries a cap (context series, not the walked rows).
    """
    from datetime import datetime as _dt
    from datetime import timedelta as _td
    from datetime import timezone as _tz

    start, end = stageb.WINDOWS[window]
    buffered = (_dt.strptime(start, "%Y-%m-%d").replace(tzinfo=_tz.utc)
                - _td(days=30)).strftime("%Y-%m-%d")
    try:
        bars, _meta = stageb.load_bars(HTF_TIMEFRAME, buffered, end, None)
        return bars, None
    except stageb.SnapshotError as exc:
        if "seam verification FAILED" not in str(exc):
            raise  # torn snapshots / missing db still fail the run loudly
        print(f"[emission] HTF composite refused for {window}: {str(exc)[:160]}...; "
              "falling back to the frozen deep CSV (cited, fail-loud)",
              file=sys.stderr, flush=True)
        csv_market = stageb.MarketBars(
            source="csv",
            csv_root=str(csv_root or HTF_FALLBACK_CSV_ROOT),
            csv_justification=HTF_FALLBACK_CITATION)
        bars, meta = csv_market.load_window(HTF_TIMEFRAME, buffered, end, None)
        return bars, HTF_FALLBACK_CITATION


# ---------------------------------------------------------------------------
# deterministic per-trade artifact (AC1 + AC6)
# ---------------------------------------------------------------------------
def trades_payload(cell: dict, rows: list[dict]) -> dict[str, Any]:
    """The deterministic per-trade artifact payload (NO volatile fields)."""
    return {
        "schema": "rsi_v2_trades_v1",
        "cell_id": cell["cell_id"],
        "cell": {
            "strategy_id": cell["strategy_id"],
            "label": cell["label"],
            "timeframe": cell["timeframe"],
            "window": cell["window"],
            "bars_used": cell["bars"]["bars_used"],
            "window_start": cell["bars"]["window_start"],
            "window_end": cell["bars"]["window_end"],
            "bars_truncated": cell["bars"]["bars_truncated"],
            "source_mode": cell["bars"].get("source_mode"),
        },
        "signal_count": cell["signal_count"],
        "features_meta": cell.get("features_meta", {}),
        "aggregates": cell["trades"],
        "row_count": len(rows),
        "rows": rows,
    }


def write_cell_artifacts(run_dir: Path, cell: dict, rows: list[dict]) -> dict[str, Any]:
    """Write trades.json + sidecar atomically, then the COMPLETE marker.

    Returns the record for the run manifest (status, checksum, row count).
    Refuses to write over an existing verified COMPLETE marker without an
    explicit caller decision (resume logic owns that).
    """
    from rsi_v2.artifacts import (
        TRADES_SCHEMA,
        write_checksum_sidecar,
        write_complete_marker,
        write_json_atomic,
    )
    cell_id = cell["cell_id"]
    cell_dir = Path(run_dir) / "cells" / cell_id
    payload = trades_payload(cell, rows)
    if payload.get("schema") != TRADES_SCHEMA:
        raise RuntimeError("payload schema drift — refusing to write")
    trades_path = cell_dir / TRADES_ARTIFACT_NAME
    sha = write_json_atomic(trades_path, payload)
    write_checksum_sidecar(trades_path)
    # verify-what-you-wrote: read back through the verifier before marking complete
    from rsi_v2.artifacts import verify_json_artifact
    verify_json_artifact(trades_path, expected_schema=TRADES_SCHEMA, expected_sha256=sha)
    write_complete_marker(cell_dir, cell_id, TRADES_ARTIFACT_NAME, sha, TRADES_SCHEMA)
    return {"status": "run", "trades_sha256": sha, "row_count": len(rows),
            "n_trades": cell["trades"]["count"]}


def load_cell_rows(trades_path: Path, expected_sha256: str | None = None) -> dict:
    """Verified read of a per-trade artifact (schema-checked, checksum-checked)."""
    from rsi_v2.artifacts import TRADES_SCHEMA, verify_json_artifact
    return verify_json_artifact(trades_path, expected_schema=TRADES_SCHEMA,
                                expected_sha256=expected_sha256)


def json_bytes(payload: Any) -> bytes:
    """Canonical serialization used for artifact bytes (determinism contract)."""
    return (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
