"""P0 2026-12-13 (incident 22:11Z): ladder reconcile must compare in ONE
unit — volume UNIT PROVENANCE.

Tonight's deploy made broker reconcile rows serve LOTS while
ladder_state.json snapshots written by the old code hold RAW units
(mixed per-snapshot). The startup reconcile compared state.remaining_volume
to the live broker volume with NO unit provenance:

  * 77.0 (raw) vs 0.77 (lots) → misread as an external close (drop 76.23).
  * pending slice 25.0 (raw) vs live 0.5 (lots) → misread as
    'already reflects pending slice — CONFIRMED' (wrong SL amends armed).

Fix under test: fail-closed unit gate in reconcile_volumes —
  (1) unit-unproven (no 'volume_unit': 'lots' marker) + values DIFFER →
      keep pending, one typed WARNING, no drop-as-external-close, no
      slice confirm, no volume sync.
  (2) unit-unproven + values EQUAL → proven identity: adopt 'lots',
      reconcile resumes (Friday shape stays green).
  (3) marked-lots states run the existing comparison unchanged.
"""

from __future__ import annotations

import logging
import inspect

import pytest

from forex_bot.adapters.ctrader.ladder import (
    L2_DEFAULT_CONFIG,
    LadderController,
    price_at_r,
)


def _make_controller(accessor):
    def closer(pid, vol, symbol=None):
        return True

    def amender(pid, sl, tp):
        return True

    return LadderController(
        L2_DEFAULT_CONFIG,
        closer,
        amender,
        positions_accessor=(lambda pid: accessor.get(str(pid))),
        time_fn=lambda: 1_000_000.0,
    )


def _base_snapshot(pid="308275571", remaining=77.0, **extra):
    snap = {
        "position_id": pid,
        "entry_price": 1.1000,
        "risk_dist": 0.0010,
        "side": "long",
        "original_volume": 100.0,
        "remaining_volume": remaining,
        "symbol": "EURUSD",
        "rungs_fired": [],
        "sl_r": None,
        "carried_pct": 0.0,
        "rung_actions": [],
        "pending_slice": None,
        "pending_amend": None,
        "ladder_managed": True,
        "gate_e2_clean_reads": 2,
    }
    snap.update(extra)
    return snap


class TestUnitUnprovenFailClosed:
    def test_legacy_raw_state_vs_lots_live_not_external_close(self, caplog):
        """(a) state 77.0 raw vs broker 0.77 lots ⇒ NOT external close:
        state kept pending, one typed WARNING, remaining NOT synced."""
        accessor = {"308275571": 0.77}
        ctrl = _make_controller(accessor)
        assert ctrl.restore([_base_snapshot(remaining=77.0)]) == 1
        with caplog.at_level(logging.WARNING, logger="forex_bot.adapters.ctrader.ladder"):
            ctrl.reconcile_volumes(dict(accessor), full_coverage=True)
        st = ctrl.state("308275571")
        assert st is not None, "unproven-unit drop must NOT drop the state"
        assert st.remaining_volume == 77.0, "volume must NOT sync across units"
        assert st.volume_unit is None, "diff ≠ proven; unit stays unproven"
        assert st.rung_actions == [], "no fired-rung attribution"
        assert st.pending_amend is None
        warns = [r for r in caplog.records
                 if r.levelno == logging.WARNING
                 and "unit-unproven" in r.getMessage()
                 and "fail-closed" in r.getMessage()]
        assert len(warns) == 1, "exactly one typed WARNING expected"

    def test_legacy_pending_slice_not_confirmed_from_volume_truth(
        self, caplog
    ):
        """(b) pending slice 25.0 raw vs live 0.5 lots ⇒ NOT 'confirmed':
        pending kept, no amend armed, no close/cancel IPC."""
        accessor = {"308275571": 0.5}
        ctrl = _make_controller(accessor)
        snap = _base_snapshot(
            remaining=25.5,
            pending_slice={"rung_index": 0, "volume": 25.0},
        )
        assert ctrl.restore([snap]) == 1
        with caplog.at_level(logging.WARNING, logger="forex_bot.adapters.ctrader.ladder"):
            ctrl.reconcile_volumes(dict(accessor), full_coverage=True)
        st = ctrl.state("308275571")
        assert st is not None
        assert st.pending_slice is not None, "pending leg must stay pending"
        assert st.remaining_volume == 25.5, "no cross-unit volume sync"
        assert st.pending_amend is None, "NO SL amend armed from wrong units"
        warns = [r for r in caplog.records
                 if r.levelno == logging.WARNING
                 and "unit-unproven" in r.getMessage()]
        assert len(warns) == 1


def test_volume_truth_confirmation_logs_info_at_both_sites():
    """AC2 pin: routine confirmation must never emit CRITICAL.

    Keep both call sites pinned: the per-tick caller and the helper's own
    confirmation record are routine INFO; only confirmation faults are loud.
    """
    helper = inspect.getsource(LadderController._confirm_pending_slice)
    assert "logger.info(" in helper
    assert "logger.critical(" not in helper

    reconcile = inspect.getsource(LadderController._drive_one_locked)
    marker = "per-tick volume truth"
    start = reconcile.index(marker)
    window = reconcile[max(0, start - 350): start + 450]
    assert "logger.info(" in window
    assert "logger.critical(" not in window


class TestIdentityAdoption:
    def test_friday_shape_equal_values_stays_green(self, caplog):
        """(c) legacy state 77.0 vs broker 77.0 (equal) ⇒ unchanged green:
        kept, unit proven lots, no WARNING, reconcile resumes."""
        accessor = {"308275571": 77.0}
        ctrl = _make_controller(accessor)
        assert ctrl.restore([_base_snapshot(remaining=77.0)]) == 1
        with caplog.at_level(logging.WARNING, logger="forex_bot.adapters.ctrader.ladder"):
            ctrl.reconcile_volumes(dict(accessor), full_coverage=True)
        st = ctrl.state("308275571")
        assert st is not None
        assert st.remaining_volume == 77.0
        assert st.volume_unit == "lots", "identity proves the unit"
        assert not [r for r in caplog.records
                    if r.levelno >= logging.WARNING]
        # second pass runs the normal (lots) path cleanly
        ctrl.reconcile_volumes(dict(accessor), full_coverage=True)
        assert ctrl.state("308275571").remaining_volume == 77.0

    def test_marked_lots_equal_is_green(self, caplog):
        """(d) marked-lots state 0.77 vs broker 0.77 ⇒ green, no WARNING."""
        accessor = {"308275571": 0.77}
        ctrl = _make_controller(accessor)
        snap = _base_snapshot(remaining=0.77, volume_unit="lots")
        assert ctrl.restore([snap]) == 1
        with caplog.at_level(logging.WARNING, logger="forex_bot.adapters.ctrader.ladder"):
            ctrl.reconcile_volumes(dict(accessor), full_coverage=True)
        st = ctrl.state("308275571")
        assert st is not None
        assert st.remaining_volume == 0.77
        assert st.volume_unit == "lots"
        assert not [r for r in caplog.records
                    if r.levelno >= logging.WARNING]


class TestMarkedLotsUnchanged:
    def test_reconcile_amend_tp_is_capped_at_stored_target(self):
        """Lost close events must arm the strategy TP, not config far_tp_r."""
        accessor = {"308275571": 0.5}
        ctrl = _make_controller(accessor)
        snap = _base_snapshot(
            remaining=1.0, original_volume=1.0, volume_unit="lots",
            target_r=1.0,
        )
        assert ctrl.restore([snap]) == 1
        ctrl.reconcile_volumes(dict(accessor), full_coverage=True)
        st = ctrl.state("308275571")
        assert st is not None and st.pending_amend is not None
        assert st.pending_amend["tp"] == pytest.approx(
            price_at_r(1.1, .001, "long", 1.0)
        )

    def test_marked_lots_external_close_still_drops(self, caplog):
        """(e) marked-lots state, genuine external close (drop matches no
        rung) ⇒ still drops as today: remaining synced to live."""
        # drop 4.23 vs L2 rung slices (50/25 of 100 = 50.0/25.0) matches
        # no rung → plain external-close path.
        accessor = {"308275571": 72.77}
        ctrl = _make_controller(accessor)
        snap = _base_snapshot(remaining=77.0, volume_unit="lots")
        assert ctrl.restore([snap]) == 1
        with caplog.at_level(logging.INFO, logger="forex_bot.adapters.ctrader.ladder"):
            ctrl.reconcile_volumes(dict(accessor), full_coverage=True)
        st = ctrl.state("308275571")
        assert st is not None
        assert st.remaining_volume == 72.77, "lots-vs-lots reconciles as today"
        assert st.volume_unit == "lots"
        infos = [r for r in caplog.records
                 if "matches no rung" in r.getMessage()
                 or "external" in r.getMessage()]
        assert infos, "external-close INFO path expected"

    def test_snapshot_roundtrip_carries_unit_marker(self):
        """New writes persist 'volume_unit': 'lots'; restore honors it."""
        ctrl = _make_controller({})
        ctrl.register("42", 1.1000, 0.0010, "long", 0.5, symbol="EURUSD")
        snaps = ctrl.snapshot()
        assert snaps[0]["volume_unit"] == "lots"
        ctrl2 = _make_controller({"42": 0.5})
        assert ctrl2.restore(snaps) == 1
        assert ctrl2.state("42").volume_unit == "lots"
