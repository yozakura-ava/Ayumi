"""Per-trade emission tests (card 1b852817 Part A).

HR5-scoped: exercises only the new emission surface —
``scripts/rsi_v2/per_trade_emission.py`` and the additive ``trade_sink``
wiring in ``scripts/rsi_cycle_runner_stageb.py:run_cell``.  Fully synthetic
bars; no DuckDB, no real-data cycle.

Core invariant (card AC3): emission is ADDITIVE — the per-cell dict must be
byte-identical (minus wall-clock ``seconds``) with the sink on vs off.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
for _p in (str(REPO / "scripts"), str(REPO / "src"), str(REPO / "src" / "forex_bot")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

Bar = namedtuple("Bar", "time open high low close volume")


def _load_runner():
    spec = importlib.util.spec_from_file_location(
        "stageb_runner_emission", REPO / "scripts" / "rsi_cycle_runner_stageb.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _synth_bars(n: int = 80) -> list[Bar]:
    """Deterministic M15 bars: drift up from 2000.0; bar 50 spikes to hit a
    long TP placed 1.5R above a 40-bar entry."""
    t0 = datetime(2024, 9, 2, 0, 0, tzinfo=timezone.utc)
    bars = []
    price = 2000.0
    for i in range(n):
        if i == 50:
            o, h, lo, c = price, price + 8.0, price - 0.2, price + 7.5
            price += 7.5
        elif i == 51:
            o, h, lo, c = price, price + 0.5, price - 0.5, price
        else:
            o, h, lo, c = price, price + 0.3, price - 0.3, price + 0.1
            price += 0.1
        bars.append(Bar(t0 + timedelta(minutes=15 * i), o, h, lo, c, 100.0))
    return bars


SIGNALS = [(40, 1999.0, 2004.1 + 1.5 * (2004.1 - 1999.0), 1)]  # entry@close(40)=2004.1, SL 5.1 away, TP 1.5R


def _run(monkeypatch, sink):
    R = _load_runner()
    bars = _synth_bars()
    monkeypatch.setattr(R, "load_bars", lambda tf, a, b, cap: (bars, {"n": len(bars)}))
    monkeypatch.setattr(R, "walk_signals",
                        lambda sid, label, diff, bars, session_aware=False: (list(SIGNALS),
                                                                             {"walk_seconds": 0.0}))
    cell, _ctx = R.run_cell("kz-adx", "baseline", {}, "M15", "OOS", 300, trade_sink=sink)
    return R, cell


def test_emission_does_not_change_cell_aggregates(monkeypatch):
    off_cell = _run(monkeypatch, None)[1]
    sink: list[dict] = []
    on_cell = _run(monkeypatch, sink)[1]
    off_cell.pop("seconds", None), on_cell.pop("seconds", None)
    assert sink, "emission produced no rows"
    assert len(sink) == off_cell["trades"]["count"]
    assert off_cell == on_cell, "per-cell aggregates changed when emission was on"


def test_row_schema_and_values(monkeypatch):
    R = _load_runner()
    sink: list[dict] = []
    _run(monkeypatch, sink)
    row = sink[0]
    required = {"schema", "cell_id", "family", "symbol", "timeframe", "window",
                "is_oos", "entry_ts", "exit_ts", "direction", "lots", "entry",
                "sl", "tp", "exit", "exit_reason", "bars_held", "realised_r",
                "realised_r_gross", "mfe_r", "mae_r", "cost_fraction",
                "cost_modeled", "code_commit", "features"}
    missing = required - set(row)
    assert not missing, f"row missing fields: {sorted(missing)}"
    assert row["schema"] == "ayumi-per-trade-row-v1"
    assert row["cell_id"] == "kz-adx@OOS"
    assert row["is_oos"] == "OOS"
    assert row["direction"] == "long"
    assert row["entry"] == 2004.1  # close of bar 40
    assert row["sl"] == 1999.0
    assert row["exit_reason"] == "tp"
    # tp = entry + 1.5 * |entry - sl| = 2004.1 + 7.65
    assert row["tp"] == 2011.75
    assert row["exit"] == row["tp"]
    assert row["mfe_r"] >= 0 and row["mae_r"] >= 0
    assert row["mfe_r"] >= 1.5  # TP hit means at least the TP move was offered
    assert isinstance(row["code_commit"], str) and row["code_commit"]
    # pip-value dependency flags (card AC4): net R + cost + lots are flagged
    assert {"realised_r", "cost_fraction_r", "lots"} <= set(row["pip_dependent_fields"])
    assert "mfe_r" not in row["pip_dependent_fields"]
    assert "realised_r_gross" not in row["pip_dependent_fields"]


def test_lots_match_cost_model_sizing(monkeypatch):
    from tournament.harness import cost_model_for
    R = _load_runner()
    sink: list[dict] = []
    _run(monkeypatch, sink)
    row = sink[0]
    cm = cost_model_for("XAUUSD")
    assert cm is not None
    sl_pips = abs(row["entry"] - row["sl"]) / cm.pip_size
    expected = R.RISK_PER_TRADE / (sl_pips * cm.pip_value_per_lot)
    assert abs(row["lots"] - expected) < 1e-4


def test_feature_block_nulls_carry_reasons(monkeypatch):
    R = _load_runner()
    sink: list[dict] = []
    _run(monkeypatch, sink)
    feats = sink[0]["features"]
    for key in ("entry_confidence", "confluence_score", "regime_label",
                "htf_alignment_score"):
        assert feats[key] is None, f"{key} must be null (family does not compute it)"
        assert feats.get(f"{key}_reason"), f"{key} null without a reason"
    computed = ("asia_range_width_atr", "bandwidth_pct", "bandwidth_percentile_200",
                "squeeze_state", "mfi_14", "mfi_state")
    for key in computed:
        assert feats[key] is not None, f"{key} should be computable from loaded bars"
        assert not feats.get(f"{key}_reason")
    assert feats["killzone_flag"] in (0, 1)
    assert feats["asia_is_tradable"] in (True, False)
    assert feats["asia_is_consolidated"] in (True, False)


def test_write_rows_jsonl_roundtrip(tmp_path):
    from rsi_v2 import per_trade_emission as PTE
    row = {"schema": PTE.SCHEMA_VERSION, "a": 1, "b": {"c": 2.0}}
    p = tmp_path / "cycle-999-trades.jsonl"
    assert PTE.write_rows(p, [row, dict(row, a=2)]) == 2
    lines = p.read_text().strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[1])["a"] == 2
    assert not p.with_suffix(".jsonl.tmp").exists()


def test_true_mae_r_mirrors_mfe_convention():
    from rsi_v2 import per_trade_emission as PTE
    bars = _synth_bars()
    sig_by_bar = {int(s[0]): s for s in SIGNALS}
    trade = {"entry_bar": 40, "bars_held": 11, "exit_reason": "tp"}
    mae = PTE.true_mae_r(bars, trade, sig_by_bar)
    # adverse excursion = entry(2004) - min low over bars 41..51; bar 41's low
    # is 2004.2-0.5... computed strictly >= 0 and below the 1R stop distance
    assert 0.0 <= mae <= 1.0


def test_exit_price_eod_reconstructs_last_close():
    """MEDIUM-1 fix: harness force-close at data end ('eod') must reconstruct
    the booked fill (last bar's CLOSE) instead of yielding exit=null."""
    emission = importlib.util.spec_from_file_location(
        "per_trade_emission_eod",
        REPO / "scripts" / "rsi_v2" / "per_trade_emission.py")
    mod = importlib.util.module_from_spec(emission)
    emission.loader.exec_module(mod)
    bars = _synth_bars(60)
    trade = {"entry_bar": 40, "bars_held": 25, "exit_reason": "eod"}
    assert trade["entry_bar"] + trade["bars_held"] >= len(bars) - 1
    px = mod._exit_price(bars, SIGNALS[0], trade)
    assert px is not None
    assert px == float(bars[-1].close)
