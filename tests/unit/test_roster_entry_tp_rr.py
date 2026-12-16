"""Card f1f5dbad — roster runner passes the entry's tp_rr into the strategy.

AC1: an entry without tp_rr builds a config with the default 1.0 and its
first emitted target is entry +/- exactly one stop distance (long and short).
AC2: params {tp_rr: 1.5} → first target == 1.5 x stop distance (1e-9).
AC3: 1.5 accepted; 0, -1, "abc", NaN each SKIP the entry with one log line
naming candidate_id, field and value — no order, no fatal, run continues.
AC4: guard matrix — defect alone RED, guards removed with defect GREEN.

No network, no credentials, no writes under repo data/.
"""

from __future__ import annotations

import math
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(REPO_ROOT / "src" / "forex_bot"), str(REPO_ROOT / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import run_wave5_paper_demo as runner  # noqa: E402
from forex_bot.core.types import Bar, MarketState  # noqa: E402
from forex_bot.factory.templates.strategies_confluence import (  # noqa: E402
    DonchianRsiRegimeStrategy,
)


def _entry(tp_rr=None, cid="dc-rsi-m5-tprr-x01"):
    params = {"donchian_period": 20}
    if tp_rr is not ...:
        params["tp_rr"] = tp_rr
    entry = {
        "candidate_id": cid,
        "family": "donchian_rsi_grid_v5",
        "symbol": "XAUUSD",
        "tf": "M5",
        "params": params,
        "enabled": True,
    }
    return {
        "bar_period_minutes": 5,
        "strategies": [entry],
    }


def _build(cfg):
    strategies, symbols, bar, tf_map = runner._build_strategies_roster(cfg)
    return strategies, symbols


def _state():
    dt = datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)
    bars = [Bar(time=dt, open=2000.0, high=2001.0, low=1999.0, close=2000.0)]
    return MarketState(bars=bars)


def _emit(strategies, direction):
    strat = strategies[0]._inner
    assert isinstance(strat, DonchianRsiRegimeStrategy)
    return strat._signal(_state(), direction, 3.0, {}, "card-f1f5dbad")


# ── AC1: default is today (tp_rr 1.0, target = one stop distance) ───────────


def test_ac1_default_tp_rr_1_0_and_target_one_stop():
    strategies, symbols = _build(_entry(...))
    assert symbols == ["XAUUSD"]
    inner = strategies[0]._inner
    assert inner.config.tp_rr == 1.0
    for direction, sign in (("long", +1.0), ("short", -1.0)):
        sig = _emit(strategies, direction)
        dist = abs(sig.entry_price - sig.stop_loss)
        assert dist > 0
        assert sig.take_profit_1 == pytest.approx(
            sig.entry_price + sign * dist, abs=1e-9, rel=0
        )


# ── AC2: tp_rr 1.5 → target = 1.5 x stop distance (1e-9) ────────────────────


def test_ac2_tp_rr_1_5_target_is_1_5x_stop():
    strategies, _ = _build(_entry(1.5))
    inner = strategies[0]._inner
    assert inner.config.tp_rr == 1.5
    for direction, sign in (("long", +1.0), ("short", -1.0)):
        sig = _emit(strategies, direction)
        dist = abs(sig.entry_price - sig.stop_loss)
        assert sig.take_profit_1 == pytest.approx(
            sig.entry_price + sign * 1.5 * dist, abs=1e-9, rel=0
        )


# ── AC3: refusals skip-and-continue with one log line ───────────────────────


def test_ac3_tp_rr_1_5_accepted():
    strategies, _ = _build(_entry(1.5))
    assert len(strategies) == 1
    assert strategies[0]._inner.config.tp_rr == 1.5


@pytest.mark.parametrize(
    "bad",
    [0, -1, "abc", "1.5", True, None, float("nan"), float("inf")],
)
def test_ac3_invalid_tp_rr_skips_entry_with_log(bad, caplog):
    # a good companion entry proves skip-and-continue: the run proceeds
    # with the other entries (an all-skipped roster fails closed later,
    # pre-existing "no roster strategies built" guard — unchanged).
    cfg = _entry(bad)
    good = dict(cfg["strategies"][0])
    good["candidate_id"] = "dc-rsi-m5-tprr-x02"
    good["params"] = {"donchian_period": 20, "tp_rr": 2.0}
    cfg["strategies"] = [cfg["strategies"][0], good]
    with caplog.at_level("ERROR", logger=runner.logger.name):
        strategies, symbols = _build(cfg)
    # bad entry skipped, good entry carried: exactly one strategy built
    assert [s.name for s in strategies] == ["dc-rsi-m5-tprr-x02 [demo-roster]"]
    assert symbols == ["XAUUSD"]
    # exactly one log line naming candidate_id, field, value
    lines = [r for r in caplog.records if "tp_rr" in r.getMessage()]
    assert len(lines) == 1
    msg = lines[0].getMessage()
    assert "dc-rsi-m5-tprr-x01" in msg  # candidate_id
    assert "tp_rr" in msg  # field
    if isinstance(bad, float) and math.isnan(bad):
        assert "nan" in msg.lower()
    else:
        assert repr(bad) in msg or str(bad) in msg


def test_ac3_run_continues_after_skip():
    cfg = _entry(0)
    good = dict(cfg["strategies"][0])
    good["candidate_id"] = "dc-rsi-m5-tprr-x02"
    good["params"] = {"donchian_period": 20, "tp_rr": 2.0}
    cfg["strategies"] = [cfg["strategies"][0], good]
    strategies, symbols = _build(cfg)
    assert [s.name for s in strategies] == [
        "dc-rsi-m5-tprr-x02 [demo-roster]"
    ]
    assert strategies[0]._inner.config.tp_rr == 2.0


# ── AC4: guard matrix (rule 29 overlapping form) ────────────────────────────
#
# defect = "runner ignores params.tp_rr" (pre-card 5bf68225 behavior).
# guards = the builder's tp_rr validation + pass-through.
#
# RED row ("defect alone"): the AC2/AC3 assertions run against the defective
# build (runner call sites temporarily patched back to bare
# V2Config(symbol=...) — guards intact but unused). Executed out-of-band;
# test_ac2 and the AC3 rows went RED. Full command + observed failures:
# data/bqes2/f1f5dbad-2cf1-4964-9dea-88542c781c5d/ac4-guard-matrix.md
#
# GREEN row (below): every guard removed together, defect standing — the
# observable behavior collapses to the pre-card default geometry, so the
# AC2-shaped assertion passes.


def test_ac4_guards_removed_defect_standing_green(monkeypatch):
    """Guards removed together + defect standing → GREEN.

    monkeypatches the runner builder so (a) the tp_rr validation guard is
    removed (tp_rr plucked from params before the builder sees it) and
    (b) the defect stands (any remaining value would be ignored). The
    observable behavior is the pre-card default geometry, so the
    AC2-shaped assertion below passes.
    """
    orig = runner._roster_entry_v2config

    def guards_removed_defect_builder(cid, symbol, params):
        params = {k: v for k, v in (params or {}).items() if k != "tp_rr"}
        return orig(cid, symbol, params)

    monkeypatch.setattr(runner, "_roster_entry_v2config",
                        guards_removed_defect_builder)
    strategies, _ = _build(_entry(1.5))
    inner = strategies[0]._inner
    assert inner.config.tp_rr == 1.0  # defect + guards removed → default
    for direction, sign in (("long", +1.0), ("short", -1.0)):
        sig = _emit(strategies, direction)
        dist = abs(sig.entry_price - sig.stop_loss)
        assert sig.take_profit_1 == pytest.approx(
            sig.entry_price + sign * 1.0 * dist, abs=1e-9, rel=0
        )
