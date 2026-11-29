"""Per-trade emission unit tests (card 604bc6e7, AC1 + AC6).

Covers the RSI2-1 row field set, MAE/MFE semantics against hand-computed
excursions, aggregate parity with the v1 ``run_cell`` (the RSI2-10
prerequisite), and the deterministic per-trade artifact payload.
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import emission  # noqa: E402
from rsi_v2.artifacts import TRADES_SCHEMA, verify_json_artifact  # noqa: E402


# ---------------------------------------------------------------------------
# controlled mini-scenario: 2 hand signals, 2 trades, hand-checked excursions
# ---------------------------------------------------------------------------
def _mini_bars():
    """20 bars; long entry bar 5 (close 100, SL 99, TP 101) TP-fills at bar 7
    (high 101.30); short entry bar 10 (close 100, SL 101, TP 99) SL-fills at
    bar 12 (high 101.40). Deterministic OHLC, volume 100."""
    closes = [100.0, 100.1, 100.0, 99.9, 99.95, 100.0, 100.5, 101.2, 100.8, 100.2,
              100.0, 100.3, 101.1, 100.7, 100.1, 99.8, 99.6, 99.4, 99.2, 99.0]
    bars = []
    t = datetime(2024, 9, 6, 0, 0, tzinfo=timezone.utc)
    for i, c in enumerate(closes):
        if i == 6:
            h, lo = 100.60, 100.20
        elif i == 7:
            h, lo = 101.30, 100.90   # long TP fill bar
        elif i == 12:
            h, lo = 101.40, 100.60   # short SL fill bar
        else:
            h, lo = c + 0.20, c - 0.20
        bars.append(SimpleNamespace(time=t, open=c - 0.05, high=h, low=lo, close=c,
                                    volume=100.0))
        t += timedelta(minutes=15)
    return bars


def _mini_signals():
    return [(5, 99.0, 101.0, 1), (10, 101.0, 99.0, -1)]


def test_per_trade_rows_field_set_and_excursions(stageb):
    from tournament.harness import _simulate_trades

    bars = _mini_bars()
    frame_cols = {k: [getattr(b, k) for b in bars] for k in ("open", "high", "low", "close")}

    class _Col:
        def __init__(self, v): self.v = v
        @property
        def iloc(self): return self
        def __getitem__(self, i): return self.v[i]
        def __len__(self): return len(self.v)

    class _Frame:
        def __init__(self, cols): self.c = cols
        def __getitem__(self, k): return _Col(self.c[k])
        def __len__(self): return len(self.c["close"])

    from tournament.harness import cost_model_for
    trades = _simulate_trades(_Frame(frame_cols), _mini_signals(),
                              cost_model=cost_model_for("XAUUSD"),
                              risk_per_trade=0.005, rr_target=1.5)
    assert len(trades) == 2

    rows = emission.build_trade_rows(bars, trades, _mini_signals(), "mini@IS",
                                     "mini", "", "XAUUSD", "M15", "IS", 0.005)
    long_row, short_row = rows
    # AC1 field set: identity
    assert long_row["cell_id"] == "mini@IS" and long_row["family"] == "mini"
    assert long_row["symbol"] == "XAUUSD" and long_row["timeframe"] == "M15"
    assert long_row["trade_id"] == "mini@IS/t000000"
    # entry/exit timestamps from bar data
    assert long_row["entry_ts"] == "2024-09-06T01:15:00+00:00"   # bar 5
    assert long_row["exit_ts"] == "2024-09-06T01:45:00+00:00"    # bar 7 (entry+2)
    assert long_row["side"] == 1 and long_row["bars_held"] == 2
    assert long_row["exit_reason"] == "tp"
    # outcome_r identity with the simulator's net pnl
    assert long_row["outcome_r"] == pytest.approx(
        trades[0]["pnl_fraction"] / 0.005, abs=1e-12)
    assert long_row["cost_modeled"] is True
    # MFE: highs over bars 6..7 -> 101.30; entry 100.0, risk 1.0 -> 1.30
    assert long_row["mfe_r"] == pytest.approx(1.30, abs=1e-9)
    # MAE: lows over bars 6..7 (100.20, 100.90) never dip below entry -> 0.0
    assert long_row["mae_r"] == 0.0
    # short trade: entry 100.0, SL 101.0 filled at bar 12
    assert short_row["side"] == -1
    assert short_row["exit_reason"] in ("sl", "sl_first")
    assert short_row["outcome_r"] < 0  # stopped out
    # MAE for the short: window bars 11..12 highs (100.50, 101.40):
    # max adverse = 101.40 - 100.0 = 1.40 (price rose against the short)
    assert short_row["mae_r"] == pytest.approx(1.40, abs=1e-9)
    # MFE for the short: lows 100.10, 100.60 -> best favourable = 100.0 - 100.10
    # < 0 -> clamped to 0.0 (never favourable during its life)
    assert short_row["mfe_r"] == 0.0
    # feature sections exist (populated by attach_features in the runner path)
    assert long_row["features"] == {} and long_row["provenance"] == {}


# ---------------------------------------------------------------------------
# v1 parity: run_cell_v2 aggregates == run_cell aggregates, exactly
# ---------------------------------------------------------------------------
def test_run_cell_v2_parity_with_v1_lbo(stageb, synth_market):
    stageb.init_market_source(synth_market)
    v1_cell, _ = stageb.run_cell("lbo", "", {}, "M15", "IS", 60000)
    v2 = emission.run_cell_v2(stageb, "lbo", "", {}, "M15", "IS", 60000)
    assert v1_cell["trades"]["count"] >= 1, "fixture must produce at least one trade"
    for key in ("count", "expectancy_r", "profit_factor", "win_rate",
                "mean_win_r", "mean_loss_r", "all_cost_modeled"):
        assert v2["cell"]["trades"][key] == v1_cell["trades"][key], key
    assert v2["cell"]["bars"]["bars_used"] == v1_cell["bars"]["bars_used"]
    assert v2["cell"]["signal_count"] == v1_cell["signal_count"]
    # per-trade rows consistent with the aggregates
    rows = v2["rows"]
    assert len(rows) == v1_cell["trades"]["count"]
    outcomes = [r["outcome_r"] for r in rows]
    if outcomes:
        import statistics
        assert statistics.mean(outcomes) == v1_cell["trades"]["expectancy_r"]


# ---------------------------------------------------------------------------
# deterministic payload (AC6)
# ---------------------------------------------------------------------------
def test_trades_payload_bytes_deterministic(stageb, synth_market):
    stageb.init_market_source(synth_market)
    r1 = emission.run_cell_v2(stageb, "lbo", "", {}, "M15", "IS", 60000)
    r2 = emission.run_cell_v2(stageb, "lbo", "", {}, "M15", "IS", 60000)
    b1 = emission.json_bytes(emission.trades_payload(r1["cell"], r1["rows"]))
    b2 = emission.json_bytes(emission.trades_payload(r2["cell"], r2["rows"]))
    assert b1 == b2  # byte-identical
    payload = emission.trades_payload(r1["cell"], r1["rows"])
    assert payload["schema"] == TRADES_SCHEMA
    # no volatile fields at ANY level: recursive key scan for wall-clock and
    # timing keys (the walk's walk_seconds/cache timings live in the v1 cell,
    # which the payload deliberately drops — AC6 byte-identity)
    def _keys_deep(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                yield k
                yield from _keys_deep(v)
        elif isinstance(obj, list):
            for v in obj:
                yield from _keys_deep(v)
    keys = list(_keys_deep(payload))
    volatile_names = {"generated_at", "completed_at", "walk_seconds", "timestamp",
                      "quarantined_at", "claimed_at", "run_id"}
    volatile = [k for k in keys if k in volatile_names or k.endswith("_at_utc")]
    assert volatile == [], f"volatile fields leaked into the deterministic payload: {volatile}"


def test_trades_payload_differs_when_data_differs(stageb, synth_market):
    stageb.init_market_source(synth_market)
    r1 = emission.run_cell_v2(stageb, "lbo", "", {}, "M15", "IS", 60000)
    r2 = emission.run_cell_v2(stageb, "lbo", "x", {}, "M15", "IS", 60000)
    b1 = emission.json_bytes(emission.trades_payload(r1["cell"], r1["rows"]))
    b2 = emission.json_bytes(emission.trades_payload(r2["cell"], r2["rows"]))
    assert b1 != b2


# ---------------------------------------------------------------------------
# artifact write + verified readback + completion marker
# ---------------------------------------------------------------------------
def test_write_cell_artifacts_roundtrip(tmp_path, stageb, synth_market):
    stageb.init_market_source(synth_market)
    result = emission.run_cell_v2(stageb, "lbo", "", {}, "M15", "IS", 60000)
    record = emission.write_cell_artifacts(tmp_path, result["cell"], result["rows"])
    assert record["status"] == "run" and record["n_trades"] >= 1
    trades_path = tmp_path / "cells" / "lbo@IS" / "trades.json"
    payload = verify_json_artifact(trades_path, expected_schema=TRADES_SCHEMA,
                                   expected_sha256=record["trades_sha256"])
    assert payload["row_count"] == record["row_count"]
    assert payload["rows"][0]["features"], "features must be attached in the runner path"
    from rsi_v2.artifacts import read_complete_marker
    marker = read_complete_marker(tmp_path / "cells" / "lbo@IS")
    assert marker["artifact_sha256"] == record["trades_sha256"]


def test_get_stageb_window_mismatch_fails_loudly(stageb):
    from rsi_v2 import emission
    with pytest.raises(RuntimeError, match="windows bind at import"):
        emission.get_stageb(expected_windows={"IS": ("2000-01-01", "2000-01-02")})


# ---------------------------------------------------------------------------
# HTF composite refusal -> cited frozen-CSV fallback (real-data seam finding)
# ---------------------------------------------------------------------------
def test_htf_fallback_on_seam_refusal_is_cited(tmp_path, stageb, synth_csv_root,
                                               monkeypatch):
    """A stageb seam-verification failure on the H1 composite load must fall
    back to the frozen CSV WITH a citation — never silently, and never by
    swapping the M15 walked source."""
    from types import SimpleNamespace

    from rsi_v2 import emission

    monkeypatch.setattr(emission, "HTF_FALLBACK_CSV_ROOT", synth_csv_root)

    def _refuse(*_a, **_k):
        raise stageb.SnapshotError(
            "seam verification FAILED: 9097 overlap bar(s) differ between "
            "frozen CSV and duckdb snapshot")

    stub = SimpleNamespace(WINDOWS=stageb.WINDOWS, SnapshotError=stageb.SnapshotError,
                           MarketBars=stageb.MarketBars, load_bars=_refuse)
    bars, citation = emission._load_htf_bars(stub, "H1", "IS")
    assert len(bars) > 0                       # real context rows from the CSV
    assert citation and "seam" in citation     # cited, not silent

    # a NON-seam snapshot failure still fails the run loudly
    def _torn(*_a, **_k):
        raise stageb.SnapshotError("torn snapshot detected")

    stub_torn = SimpleNamespace(WINDOWS=stageb.WINDOWS,
                                SnapshotError=stageb.SnapshotError,
                                MarketBars=stageb.MarketBars, load_bars=_torn)
    with pytest.raises(stageb.SnapshotError, match="torn snapshot"):
        emission._load_htf_bars(stub_torn, "H1", "IS")


def test_htf_citation_marks_provenance_fallback(stageb):
    """With a cited HTF fallback, derivable HTF flags are fallback:<citation>,
    not primary (RSI2-16 — the source is documented on every row)."""
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from rsi_v2.features import attach_features

    bars = [
        SimpleNamespace(time=datetime(2024, 9, 6, tzinfo=timezone.utc) + timedelta(minutes=15 * i),
                        open=100.0, high=100.2, low=99.8, close=100.0 + (0.01 if i % 2 else 0.0),
                        volume=50.0) for i in range(400)]
    h1 = [SimpleNamespace(time=datetime(2024, 8, 1, tzinfo=timezone.utc) + timedelta(hours=i),
                          open=99.0, high=101.0, low=98.0, close=100.0 + (0.05 if i % 2 else 0.0),
                          volume=10.0) for i in range(1200)]
    rows = [{"trade_id": "c/t000000", "entry_bar_idx": 300, "side": 1}]
    meta = attach_features(rows, bars=bars, htf_bars=h1, stageb=stageb,
                           htf_citation="htf-h1-from-frozen-csv(seam-refused)")
    assert rows[0]["provenance"]["htf_alignment"].startswith(
        "fallback:htf-h1-from-frozen-csv")
    assert meta["htf_source"] == "htf-h1-from-frozen-csv(seam-refused)"
