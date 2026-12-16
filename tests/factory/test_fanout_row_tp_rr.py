"""Card 6ff7e3e3: the factory applies a grid row's geometry.tp_rr.

Chokepoints under test (the ONLY build sites in the run path):
``run_fanout._init_tp_rr_holder`` (holder resolution) and
``run_fanout._construct_strategy`` (sole strategy construction: apply,
read back from the BUILT strategy's config, stop on mismatch).

All measurements are on the built strategy object, never on the template
class (AC2/Rin brief item a).  Default rows must build exactly what the
pre-card code built (AC1 / Rin brief item d); no other geometry field of
a row is newly applied (Rin brief item e).
"""

from __future__ import annotations

import math
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "factory"
sys.path.insert(0, str(SCRIPTS))

import run_fanout  # noqa: E402
from backtest.types import Bar, MarketState  # noqa: E402

FAMILY = "donchian_rsi_grid_v5"
SYMBOL = "EURUSD"
PARAMS = {"donchian_period": 26}


def _template():
    return run_fanout.FAMILY_GRIDS_ALL[FAMILY].template_factory()


def _bars(n: int = 20):
    t0 = __import__("datetime").datetime(2025, 9, 1, 0, 0)
    return [
        Bar(time=t0 + timedelta(minutes=5 * i), open=1.1000, high=1.1010,
            low=1.0990, close=1.1005)
        for i in range(n)
    ]


# ---------------------------------------------------------------- AC1


def test_ac1_default_row_builds_template_value():
    t = _template()
    holder = run_fanout._init_tp_rr_holder(t)
    from forex_bot.factory.templates.strategies_v2 import resolve_tp_rr
    assert holder["tp_rr"] == resolve_tp_rr(t.geometry)
    assert holder["tp_rr"] == 1.0  # template geometry tp1_rr fallback
    strategy = run_fanout._construct_strategy(
        t, PARAMS, SYMBOL, holder, candidate_id="ac1-default")
    assert strategy.config.tp_rr == 1.0
    assert holder["tp_rr"] == 1.0  # recorded == read-back


def test_ac1_empty_row_geometry_is_default():
    t = _template()
    holder = run_fanout._init_tp_rr_holder(t, {})
    assert holder["tp_rr"] == 1.0


# ---------------------------------------------------------------- AC2


def _target_ratio(strategy, direction: str) -> float:
    """First-target multiple of stop distance, on the BUILT strategy."""
    sig = strategy._signal(MarketState(bars=_bars()), direction, 1.0, {}, "ac2")
    dist = abs(sig.entry_price - sig.stop_loss)
    ratio = abs(sig.take_profit_1 - sig.entry_price) / dist
    return ratio if abs(ratio - 1.5) > 1e-9 else 1.5


def test_ac2_row_tp_rr_applied_long_and_short():
    t = _template()
    holder = run_fanout._init_tp_rr_holder(t, {"tp_rr": 1.5})
    assert holder["tp_rr"] == 1.5
    strategy = run_fanout._construct_strategy(
        t, PARAMS, SYMBOL, holder, candidate_id="ac2-tp15")
    assert strategy.config.tp_rr == 1.5
    assert holder["tp_rr"] == 1.5  # read-back recorded
    assert _target_ratio(strategy, "long") == 1.5
    assert _target_ratio(strategy, "short") == 1.5


def test_ac2_row_tp_rr_is_finite_positive_only():
    t = _template()
    for bad in (0.0, -1.0, float("nan")):
        try:
            run_fanout._init_tp_rr_holder(t, {"tp_rr": bad})
        except ValueError:
            pass
        else:
            raise AssertionError(f"tp_rr {bad!r} must fail resolution")


# ---------------------------------------------------------------- scope


def test_row_tp1_rr_is_not_read():
    t = _template()
    holder = run_fanout._init_tp_rr_holder(t, {"tp1_rr": 2.5})
    assert holder["tp_rr"] == 1.0  # template fallback, row tp1_rr ignored


def test_no_other_geometry_field_is_applied():
    t = _template()
    row = {"tp_rr": 1.5, "rsi_period": 99, "sl_atr_multiplier": 9.9}
    holder = run_fanout._init_tp_rr_holder(t, row)
    strategy = run_fanout._construct_strategy(
        t, PARAMS, SYMBOL, holder, candidate_id="scope-geometry")
    # Only tp_rr moved; the strategy keeps template geometry everywhere else
    assert strategy.config.tp_rr == 1.5
    assert strategy.rsi_period == 14  # template geometry, not the row's 99
    assert t.geometry["rsi_period"] == 14  # template itself untouched
    assert strategy.config.sl_atr_multiplier == 1.5  # template value


# ---------------------------------------------------------------- AC3


class _DefectConfig:
    """A built config that IGNORES the applied knob (the card's defect).

    Assignment succeeds but the read-back still carries the template
    value — exactly what the pre-card build did with a row tp_rr.
    """

    def __init__(self) -> None:
        self._applied = None

    @property
    def tp_rr(self) -> float:
        return 1.0

    @tp_rr.setter
    def tp_rr(self, value: float) -> None:
        self._applied = value  # swallowed: read-back never changes


class _DefectTemplate:
    geometry = {"tp1_rr": 1.0, "tp2_rr": 2.0, "tp3_rr": 3.0}

    def build_strategy(self, params, pair):
        return SimpleNamespace(config=_DefectConfig(), name="defect")


def test_ac3_mismatch_stops_before_recording():
    holder = {"tp_rr": 1.5}
    try:
        run_fanout._construct_strategy(
            _DefectTemplate(), {}, SYMBOL, holder, candidate_id="ac3-cand")
    except run_fanout.TpRrMismatchError as exc:
        msg = str(exc.code if isinstance(exc.code, str) else exc)
        assert "ac3-cand" in msg
        assert "1.5" in msg  # requested
        assert "1.0" in msg  # built
    else:
        raise AssertionError("mismatch must stop the run")
    # Nothing recorded for the candidate: holder still holds the request,
    # not the (wrong) built value.
    assert holder["tp_rr"] == 1.5


def test_ac3_mismatch_error_escapes_exception_handlers():
    # The run loop's night-run resilience handlers catch Exception and
    # would write an error artifact + trials row.  AC3 requires the run
    # to stop with NOTHING written: the guard must escape them.
    assert issubclass(run_fanout.TpRrMismatchError, SystemExit)


def test_ac3_default_path_never_mismatches():
    t = _template()
    for row in ({}, {"tp_rr": 1.5}, {"tp_rr": 2.0}):
        holder = run_fanout._init_tp_rr_holder(t, row)
        strategy = run_fanout._construct_strategy(
            t, PARAMS, SYMBOL, holder, candidate_id="ac3-ok")
        assert strategy.config.tp_rr == holder["tp_rr"]
