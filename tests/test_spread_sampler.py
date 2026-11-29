"""Targeted tests for the XAUUSD spread sampler + per-TF SpreadGate wiring
(card d6748b27, sprint 2026-10-26 phase 0b).

Covers:
- spread math (raw price decode, pip conversion, sanity bound)
- JSONL table append/read-back + stats computation (atomic stats write)
- GateConfig provisional per-symbol:timeframe spread defaults
- SpreadGate resolution order: per-symbol > symbol:timeframe > default
  (per-symbol precedence preserves RiskGuard's live ceilings untouched)
- ConfidenceEngine.score(timeframe=...) reaches the gate context
"""

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
sys.path.insert(0, str(PROJECT_ROOT / "src" / "forex_bot"))

from confidence.engine import ConfidenceEngine  # noqa: E402
from confidence.gates import (  # noqa: E402
    PROVISIONAL_SYMBOL_TF_SPREADS,
    GateConfig,
    SpreadGate,
)
from sample_spreads import (  # noqa: E402
    append_sample,
    build_record,
    compute_stats,
    derive_pip_size,
    percentile_nearest_rank,
    quote_is_sane,
    raw_to_price,
    read_samples,
    spread_pips,
    write_json_atomic,
)

TF_CONTEXT = ["M1", "M5", "M15", "M30", "H1"]


# ---------------------------------------------------------------------------
# Spread math
# ---------------------------------------------------------------------------


def test_raw_to_price_five_decimal_fixpoint():
    # cTrader stores raw prices at 5 decimals for display digits < 5.
    assert raw_to_price(400025000, 2) == 4000.25
    assert raw_to_price(100152340, 3) == 1001.5234


def test_raw_to_price_wide_digits_uses_own_scale():
    assert raw_to_price(123456, 6) == 0.123456


def test_spread_pips_xauusd_observed_profile():
    # Observed live XAUUSD profile: 0.25 price units at pip=0.1 -> 2.5 pips.
    assert spread_pips(4000.00, 4000.25, 0.1) == 2.5


def test_spread_pips_rejects_bad_pip_size():
    try:
        spread_pips(1.0, 1.1, 0.0)
    except ValueError:
        pass
    else:
        raise AssertionError("pip_size=0 must raise")


def test_quote_is_sane():
    assert quote_is_sane(4000.00, 4000.25)
    assert not quote_is_sane(4000.25, 4000.00)  # crossed
    assert not quote_is_sane(0.0, 1.0)  # degenerate
    assert not quote_is_sane(100.0, 102.0)  # 2% of mid > 1% bound


def test_derive_pip_size_display_digits_rule():
    # Universal rule pip = 10^(1-digits); gold 2-digit -> 0.1 matches the
    # house XAUUSD 2.5-pip observed profile (0.25 price units).
    assert derive_pip_size(5) == 0.0001
    assert derive_pip_size(3) == 0.01
    assert derive_pip_size(2) == 0.1


def test_derive_pip_size_rejects_degenerate_digits():
    try:
        derive_pip_size(1)
    except ValueError:
        pass
    else:
        raise AssertionError("digits=1 must raise")


# ---------------------------------------------------------------------------
# JSONL table + stats
# ---------------------------------------------------------------------------


def test_build_record_ok():
    rec = build_record(ts_utc="2026-10-26T20:00:00+00:00", symbol="XAUUSD",
                       timeframes=TF_CONTEXT, status="ok",
                       bid=4000.00, ask=4000.25, pip_size=0.1, digits=2,
                       account_id=10000002)
    assert rec["schema"] == "1"
    assert rec["spread_pips"] == 2.5
    assert rec["spread_price"] == 0.25
    assert rec["timeframes"] == TF_CONTEXT
    assert rec["status"] == "ok"
    assert rec["source"] == "ctrader_openapi_spot"


def test_build_record_no_quote_and_bad_status():
    rec = build_record(ts_utc="2026-10-25T10:00:00+00:00", symbol="XAUUSD",
                       timeframes=TF_CONTEXT, status="no_quote")
    assert rec["bid"] is None and rec["ask"] is None
    assert rec["spread_pips"] is None and rec["status"] == "no_quote"
    try:
        build_record(ts_utc="x", symbol="XAUUSD", timeframes=[], status="weird")
    except ValueError:
        pass
    else:
        raise AssertionError("unknown status must raise")


def test_append_readback_and_stats(tmp_path):
    path = tmp_path / "xauusd_spread_samples.jsonl"
    for i, spread in enumerate([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]):
        rec = build_record(ts_utc=f"2026-10-2{i % 10}T12:00:00+00:00",
                           symbol="XAUUSD", timeframes=TF_CONTEXT, status="ok",
                           bid=1.0, ask=1.0 + spread * 0.1, pip_size=0.1)
        rec["spread_pips"] = spread  # exact synthetic values for stats math
        append_sample(path, rec)
    nq = build_record(ts_utc="2026-10-25T12:00:00+00:00", symbol="XAUUSD",
                      timeframes=TF_CONTEXT, status="no_quote")
    append_sample(path, nq)

    samples = read_samples(path)
    assert len(samples) == 11
    stats = compute_stats(samples, "XAUUSD", TF_CONTEXT,
                          generated_utc="2026-10-26T20:00:00+00:00")
    assert stats["n_samples"] == 10
    assert stats["n_no_quote"] == 1
    assert stats["collection_window_utc"]["first"] == "2026-10-20T12:00:00+00:00"
    assert stats["collection_window_utc"]["last"] == "2026-10-29T12:00:00+00:00"
    for tf in TF_CONTEXT:
        d = stats["per_timeframe"][tf]
        assert d["n"] == 10
        assert d["spread_pips"]["p50"] == 5.0
        assert d["spread_pips"]["p90"] == 9.0
        assert d["spread_pips"]["p99"] == 10.0
        assert d["spread_pips"]["max"] == 10.0
        assert d["spread_pips"]["mean"] == 5.5


def test_percentile_nearest_rank_known_values():
    vals = sorted([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0])
    assert percentile_nearest_rank(vals, 0.5) == 5.0
    assert percentile_nearest_rank(vals, 0.9) == 9.0
    assert percentile_nearest_rank([], 0.9) is None


def test_write_json_atomic(tmp_path):
    target = tmp_path / "stats" / "xauusd_spread_stats.json"
    write_json_atomic(target, {"n_samples": 3})
    assert json.loads(target.read_text())["n_samples"] == 3
    assert not list(target.parent.glob("*.tmp"))


# ---------------------------------------------------------------------------
# GateConfig provisional per-TF bootstrap + SpreadGate resolution
# ---------------------------------------------------------------------------


def test_gateconfig_defaults_provisional_xauusd_tf():
    cfg = GateConfig()
    assert set(cfg.symbol_tf_max_spreads) == {f"XAUUSD:{tf}" for tf in TF_CONTEXT}
    assert all(v == 3.0 for v in cfg.symbol_tf_max_spreads.values())


def test_gateconfig_explicit_empty_and_override_respected():
    assert GateConfig(symbol_tf_max_spreads={}).symbol_tf_max_spreads == {}
    custom = {f"XAUUSD:{tf}": 4.5 for tf in TF_CONTEXT}
    assert GateConfig(symbol_tf_max_spreads=custom).symbol_tf_max_spreads == custom


def test_spreadgate_tf_threshold_passes_observed_profile():
    gate = SpreadGate(GateConfig())
    ok = gate.check({"symbol": "XAUUSD", "timeframe": "M5", "spread": 2.5})
    assert ok.passed
    blocked = gate.check({"symbol": "XAUUSD", "timeframe": "M5", "spread": 3.5})
    assert not blocked.passed
    assert "3.0" in blocked.reason


def test_spreadgate_symbol_precedence_preserves_risk_guard():
    # RiskGuard constructs per-symbol entries (XAUUSD 30.0); per-symbol MUST
    # keep precedence over symbol:timeframe so live-guard behavior is unchanged.
    cfg = GateConfig(symbol_max_spreads={"XAUUSD": 30.0})
    gate = SpreadGate(cfg)
    assert gate.check({"symbol": "XAUUSD", "timeframe": "M1", "spread": 10.0}).passed
    assert not gate.check({"symbol": "XAUUSD", "timeframe": "M1", "spread": 31.0}).passed


def test_spreadgate_no_timeframe_falls_back_to_default():
    # Legacy path (no timeframe in ctx): default 2.0 — unchanged behavior.
    gate = SpreadGate(GateConfig())
    result = gate.check({"symbol": "XAUUSD", "spread": 2.5})
    assert not result.passed


def test_spreadgate_unknown_symbol_unknown_tf_uses_default():
    gate = SpreadGate(GateConfig())
    assert not gate.check({"symbol": "NZDUSD", "timeframe": "M15", "spread": 2.5}).passed
    assert gate.check({"symbol": "NZDUSD", "timeframe": "M15", "spread": 1.5}).passed


def test_provisional_constant_documented_scope():
    # Provisional bootstrap is XAUUSD-only (Owner ruling: wave 1).
    assert all(k.startswith("XAUUSD:") for k in PROVISIONAL_SYMBOL_TF_SPREADS)


# ---------------------------------------------------------------------------
# ConfidenceEngine wiring: timeframe reaches the gate context
# ---------------------------------------------------------------------------


def test_engine_timeframe_enables_tf_threshold():
    engine = ConfidenceEngine()  # default GateConfig -> provisional XAUUSD TF map
    result = engine.score(0.8, symbol="XAUUSD", spread=2.5, timeframe="M5",
                          hour_utc=14)
    assert not result.blocked, result.block_reason
    result = engine.score(0.8, symbol="XAUUSD", spread=3.5, timeframe="M5",
                          hour_utc=14)
    assert result.blocked
    assert "spread" in result.gates_failed


def test_engine_without_timeframe_keeps_default_threshold():
    engine = ConfidenceEngine()
    result = engine.score(0.8, symbol="XAUUSD", spread=2.5, hour_utc=14)
    assert result.blocked  # default 2.0 still applies on the legacy path
