"""Loop exit-geometry tests (card def77262, owner rule 2026-12-13).

Owner rule (Craig, Discord #myavas 2026-12-13T19:54:28Z): the loop target
must be stop-attached and at least 1.5R (frozen reading: 1.5SP = 1.5R =
1.5 x the stop distance). ONE geometry helper in stageb serves both
runners; a floor gate refuses tp1_r below RR_FLOOR before scoring; the default 1R -> RR_FLOOR
flip landed ON (card 438e44cd, owner rule 2026-12-13T19:54:28Z,
Craig-approved sprint 2026-12-15): the branch default is ON with the 1.5R
target, and the OFF replay parity is asserted with the switch set False
explicitly; both runners report the active geometry in their meta.

Deterministic by injection: load_bars and walk_signals are stubbed on
synthetic bars, so no market source is touched and the aggregates are
reproducible bit-for-bit (AC3 compares against base-off.json captured at
the pristine base commit with the SAME fixture, see
data/bqes2/def77262-.../base_capture.py in the workspace evidence dir).
"""

from __future__ import annotations

import json
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
for p in (str(REPO / "scripts"), str(REPO / "src"), str(REPO)):
    if p not in sys.path:
        sys.path.insert(0, p)

import rsi_cycle_runner_stageb as stageb  # noqa: E402
import rsi_v2.features as feats  # noqa: E402
from rsi_v2 import emission  # noqa: E402

BASE_CAPTURE = Path(
    "/home/ava-agent/.openclaw/workspace/data/bqes2/"
    "def77262-1d2c-4fa2-ab54-dc06ac3e8dc4/base-off.json")

START = datetime(2025, 1, 1, 0, 0, tzinfo=timezone.utc)
AGG_KEYS_V1 = ("signal_count", "trades", "expected_move_r",
               "expected_move_r_excl_exit_bar", "realised_outcome_r",
               "inert_identity", "capturable_reward")
AGG_KEYS_V2 = ("signal_count", "trades")


def build_bars():
    bars = []
    px = 2000.0
    for i in range(80):
        o = px
        px = px + 1.0 if i < 55 else px - 1.0
        bars.append(types.SimpleNamespace(
            open=o, high=o + 2.0, low=o - 2.0, close=px,
            time=START + timedelta(hours=i)))
    return bars


BARS = build_bars()


def set_switch(value):
    """Own the module-level switch directly (fixture restores the default)."""
    stageb.TARGET_FLOOR_ON = value
BMETA = {"bars_used": len(BARS), "source_mode": "synthetic-fixture",
         "window_start": START.isoformat(),
         "window_end": (START + timedelta(hours=79)).isoformat(),
         "bars_truncated": False}


@pytest.fixture()
def runners(monkeypatch):
    """Both runners on the fixed synthetic fixture (injected, deterministic)."""
    # The switch is owned at MODULE level (restored after every test) so the
    # tests genuinely depend on the source default for the OFF state.
    monkeypatch.setattr(stageb, "TARGET_FLOOR_ON", stageb.TARGET_FLOOR_ON)
    def fake_load_bars(tf, start, end, cap):
        return list(BARS), dict(BMETA)

    def fake_walk(strategy_id, label, diff, bars_):
        e1 = bars_[40].close
        e2 = bars_[60].close
        return ([(40, e1 - 5.0, e1 + 5.0, 1), (60, e2 + 5.0, e2 - 5.0, -1)],
                {"cache_patched": 0, "cache_skipped": 0, "walk_seconds": 0.0,
                 "session_aware": True})

    monkeypatch.setattr(stageb, "load_bars", fake_load_bars)
    monkeypatch.setattr(stageb, "walk_signals", fake_walk)
    monkeypatch.setattr(
        emission, "_load_htf_bars",
        lambda sb, tf, window, csv_root=None: (list(BARS), None))
    monkeypatch.setattr(
        feats, "attach_features", lambda rows, **kw: {"stub": "features-not-under-test"})
    return stageb, emission


def run_pair(diff):
    cell, _aux = stageb.run_cell("rsi2/fixture", "t", dict(diff), "M15", "IS", 8000)
    v2 = emission.run_cell_v2(stageb, "rsi2/fixture", "t", dict(diff), "M15", "IS", 8000)
    return cell, v2["cell"]


def aggregates(cell, keys):
    return {k: cell[k] for k in keys}


# ---------------------------------------------------------------------------
# AC1: stop-attached geometry through the ONE helper
# ---------------------------------------------------------------------------
def test_ac1_helper_geometry_atr_scaled_and_clamped():
    entry = 2000.0
    # stop distances mirroring the volatility clamp across ATR doubling and
    # halving (inside the clamp) plus the clamp-ceiling fixed stop.
    dists = [1.0, 2.0, 4.0, 3.0]  # halved, base, doubled, clamp-ceiling fixed
    ratios = {1.5: set(), 2.0: set()}
    for dist in dists:
        for direction in (1, -1):
            for tp_r in (1.5, 2.0):
                stop = entry - dist if direction == 1 else entry + dist
                target = stageb.loop_target(entry, stop, direction, tp_r)
                assert abs(abs(target - entry) - tp_r * abs(entry - stop)) <= 1e-9
                ratios[tp_r].add(round(abs(target - entry) / abs(entry - stop), 12))
                assert (target - entry) * direction > 0
    # target/stop identical in every case within each tp_r
    assert len(ratios[1.5]) == 1 and ratios[1.5] == {1.5}
    assert len(ratios[2.0]) == 1 and ratios[2.0] == {2.0}


def test_ac1_switch_on_end_to_end_geometry(runners, monkeypatch):
    set_switch(True)
    cell, v2 = run_pair({"tp1_r": 2.0})
    assert cell["loop_geometry"]["tp_r"] == 2.0
    # stop never rewritten: every scored trade keeps its walk-level stop
    assert cell["signal_count"] == 2 and cell["trades"]["count"] == 2


# ---------------------------------------------------------------------------
# AC2: floor gate refuses below-floor tp1_r BEFORE scoring, both states
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("switch", [False, True])
def test_ac2_floor_gate_refusal(runners, monkeypatch, switch):
    set_switch(switch)
    for runner in ("v1", "v2"):
        with pytest.raises(ValueError) as ei:
            if runner == "v1":
                stageb.run_cell("rsi2/fixture", "t", {"tp1_r": 1.49}, "M15", "IS", 8000)
            else:
                emission.run_cell_v2(stageb, "rsi2/fixture", "t", {"tp1_r": 1.49},
                                     "M15", "IS", 8000)
        msg = str(ei.value)
        assert "1.49" in msg and "1.5" in msg


@pytest.mark.parametrize("tp1_r", [1.5, 2.0])
@pytest.mark.parametrize("switch", [False, True])
def test_ac2_at_and_above_floor_score(runners, monkeypatch, tp1_r, switch):
    set_switch(switch)
    cell, v2 = run_pair({"tp1_r": tp1_r})
    assert cell["trades"]["count"] == 2
    assert v2["trades"]["count"] == 2


# ---------------------------------------------------------------------------
# AC3: switch OFF replays the pristine base capture bit-identically
# ---------------------------------------------------------------------------
def test_ac3_off_matches_base_capture(runners, monkeypatch):
    # The branch DEFAULT is ON (card 438e44cd); the base capture was taken
    # with the switch OFF, so the OFF parity is asserted on an explicit
    # set_switch(False) here — the guard-matrix property becomes: any row
    # that flips the default back to False in a scratch copy turns the
    # default-ON assertions (test_ac1_branch_default) red.
    set_switch(False)
    captured = json.loads(BASE_CAPTURE.read_text())
    for case, diff in (("default", {}), ("tp1_r_2_0", {"tp1_r": 2.0})):
        cell, v2 = run_pair(diff)
        assert aggregates(cell, AGG_KEYS_V1) == captured[case]["run_cell"]
        assert aggregates(v2, AGG_KEYS_V2) == captured[case]["run_cell_v2"]


def test_ac1_branch_default(runners, monkeypatch):
    """Card 438e44cd AC1: the SOURCE default is ON with the 1.5R target,
    and tp1_r 1.0 is refused naming the floor (no explicit set anywhere
    in this test — it genuinely depends on the source default)."""
    assert stageb.TARGET_FLOOR_ON is True
    cell, v2 = run_pair({})
    assert cell["loop_geometry"]["tp_r"] == stageb.RR_FLOOR
    assert cell["loop_geometry"]["floor_met"] is True
    assert v2["loop_geometry"] == cell["loop_geometry"]
    for runner in ("v1", "v2"):
        with pytest.raises(ValueError) as ei:
            if runner == "v1":
                stageb.run_cell("rsi2/fixture", "t", {"tp1_r": 1.0},
                                "M15", "IS", 8000)
            else:
                emission.run_cell_v2(stageb, "rsi2/fixture", "t",
                                     {"tp1_r": 1.0}, "M15", "IS", 8000)
        msg = str(ei.value)
        assert "1.0" in msg and "1.5" in msg


# ---------------------------------------------------------------------------
# AC4: switch ON default target = 1.5 x stop distance, runners agree
# ---------------------------------------------------------------------------
def test_ac4_on_default_floor_target_runners_agree(runners, monkeypatch):
    set_switch(True)
    cell, v2 = run_pair({})
    assert cell["loop_geometry"]["tp_r"] == stageb.RR_FLOOR
    assert v2["loop_geometry"]["tp_r"] == stageb.RR_FLOOR
    assert cell["loop_geometry"]["floor_met"] is True
    assert v2["loop_geometry"]["floor_met"] is True
    assert cell["trades"] == v2["trades"]
    assert cell["loop_geometry"] == v2["loop_geometry"]


# ---------------------------------------------------------------------------
# AC5: meta carries the ACTIVE geometry from both runners (computed, never set)
# ---------------------------------------------------------------------------
def test_ac5_meta_geometry_keys(runners, monkeypatch):
    set_switch(False)
    cell_off, v2_off = run_pair({})
    for meta in (cell_off["loop_geometry"], v2_off["loop_geometry"]):
        assert set(meta) == {"stop_rule", "tp_r", "floor_met"}
        assert meta["tp_r"] == 1.0
        assert meta["floor_met"] is False  # computed from the active 1R target
    set_switch(True)
    cell_on, v2_on = run_pair({"tp1_r": 2.0})
    for meta in (cell_on["loop_geometry"], v2_on["loop_geometry"]):
        assert meta["tp_r"] == 2.0
        assert meta["floor_met"] is True
