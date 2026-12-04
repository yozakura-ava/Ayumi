"""Card 1e954c2e — far-TP gate A R1 matrix.

Per-trade E1+E2+E3 gate before the ladder may manage a position
(design: ayumi-far-tp-reachability-evidence-design.md, Option A,
Craig-APPROVED). Every broker-truth read goes through the REAL
``BrokerSpotFeed.reconcile_positions`` class with RECORDED IPC payload
shapes (raw string Decimals, ``SYMBOL_<id>`` placeholders, empty
snapshots) — no sockets, no broker service.

Matrix (card dispatch):
  granted / deferred-E2-unknown / deferred-SL-missing / placeholder-row /
  single-empty-read-no-promote / two-reads-promote / rehydrate-branch /
  recheck promotion + fail-closed tick enforcement.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from forex_bot.adapters.ctrader.broker_feed_adapter import BrokerSpotFeed
from forex_bot.adapters.ctrader.forward_test_engine import ForwardTestEngine
from forex_bot.adapters.ctrader.ladder import (
    L2_DEFAULT_CONFIG,
    LadderController,
    LadderState,
)
from forex_bot.adapters.ctrader.models import CTraderTradeSignal, TradeDirection

# ── Recorded live IPC shapes (BrokerSpotFeed.reconcile_positions) ──────────

ENTRY = 150.123
SL = 151.0
RISK = abs(ENTRY - SL)  # 0.877
FAR_TP = ENTRY + 3.0 * RISK  # L2 far_tp_r = 3.0, long


class FakePositionsClient:
    """Fake BrokerFeedClient: replays recorded `positions` IPC payloads."""

    def __init__(self, snapshots):
        # snapshots: list of payload lists; each request() pops the next
        # (repeats the last once exhausted) — recorded transient shapes.
        self._snapshots = list(snapshots) or [[]]
        self.calls: list[dict] = []

    def request(self, method, params, timeout_s=None):
        self.calls.append({"method": method, "params": dict(params)})
        idx = min(len(self.calls) - 1, len(self._snapshots) - 1)
        return {"positions": list(self._snapshots[idx])}

    def close(self):
        pass


def _row(pid=424242, symbol="EURUSD", tp=None, raw=True):
    """One recorded IPC position row (raw string Decimals, as live)."""
    def s(v):
        return None if v is None else (str(v) if raw else v)
    return {
        "position_id": s(pid),
        "symbol": s(symbol),
        "side": "BUY",
        "volume_lots": s(0.71),
        "entry_price": s(ENTRY),
        "sl": s(SL),
        "tp": s(tp if tp is not None else FAR_TP),
        "open_time": "2026-12-03T17:54:00Z",
    }


def make_feed(snapshots) -> BrokerSpotFeed:
    feed = BrokerSpotFeed(["EURUSD"], lot_size=100_000)
    feed._client = FakePositionsClient(snapshots)  # recorded-IPC injection
    return feed


def gate_row_reader(feed: BrokerSpotFeed):
    """Mirror of the engine's per-pid closure (forward_test_engine
    _setup_ladder): pid → reconcile row dict | None over the REAL feed
    read."""
    def _read(position_id: str):
        for row in feed.reconcile_positions():
            if str(row.get("position_id", "")) == str(position_id):
                return row
        return None
    return _read


def make_engine(feed, controller=None):
    """__new__ engine mock (test_ladder_live_registration pattern) with a
    REAL LadderController whose gate row reader is the REAL feed read."""
    eng = ForwardTestEngine.__new__(ForwardTestEngine)
    eng._lock = MagicMock()
    eng._ladder = controller or LadderController(
        L2_DEFAULT_CONFIG, None, None,
        gate_row_reader=gate_row_reader(feed),
    )
    eng._ladder_gate_row_reader = gate_row_reader(feed)
    return eng


def _signal(**overrides):
    kwargs = dict(
        symbol="EURUSD",
        direction=TradeDirection.LONG,
        entry_price=ENTRY,
        stop_loss=SL,
        take_profit_1=ENTRY + RISK,
        take_profit_2=ENTRY + 0.5 * RISK,
        take_profit_3=ENTRY + 2.0 * RISK,
        volume=0.10,
        confidence=0.65,
        rationale="test_far_tp_gate",
        strategy_id="strat-unit",
    )
    kwargs.update(overrides)
    return CTraderTradeSignal(**kwargs)


# ── A. Registration-time gate matrix (engine seam, real feed) ──────────────


class TestRegistrationGate:
    def test_granted(self, caplog):
        """E1 (wire tp == far_tp) + E2 (broker row tp == far_tp) + E3 →
        GRANTED, ladder_managed=True."""
        feed = make_feed([[_row(tp=FAR_TP)]])
        eng = make_engine(feed)
        with caplog.at_level(logging.INFO):
            eng._register_ladder_position_live(
                _signal(), 424242, filled_volume=0.10, wire_tp=FAR_TP,
            )
        state = eng._ladder.state("424242")
        assert state is not None and state.ladder_managed is True
        assert any("ladder gate: GRANTED pid=424242" in r.message
                   for r in caplog.records)
        assert eng._ladder.is_managed("424242")

    def test_deferred_e2_unknown_empty_read(self, caplog):
        """Empty IPC snapshot ⇒ E2-unknown → fail-closed DEFERRED
        (tracked but NOT managed)."""
        feed = make_feed([[]])
        eng = make_engine(feed)
        with caplog.at_level(logging.WARNING):
            eng._register_ladder_position_live(
                _signal(), 424242, filled_volume=0.10, wire_tp=FAR_TP,
            )
        state = eng._ladder.state("424242")
        assert state is not None  # tracked
        assert state.ladder_managed is False
        assert any(
            "ladder gate: DEFERRED pid=424242 reason=e2_unknown" in r.message
            for r in caplog.records
        )

    def test_deferred_sl_missing(self, caplog):
        """E3: SL missing ⇒ no ladder registration at all (F1 fallback,
        the 5c SL-missing defer shape)."""
        feed = make_feed([[_row()]])
        eng = make_engine(feed)
        with caplog.at_level(logging.WARNING):
            eng._register_ladder_position_live(
                _signal(stop_loss=None), 424242, filled_volume=0.10,
                wire_tp=FAR_TP,
            )
        assert eng._ladder.state("424242") is None
        assert any("cannot register position 424242" in r.message
                   for r in caplog.records)

    def test_deferred_placeholder_row(self, caplog):
        """a1407a58: SYMBOL_<id> placeholder rows carry no usable truth ⇒
        E2-unknown fail-closed (Option B stays PAPER-ONLY)."""
        feed = make_feed([[_row(symbol="SYMBOL_424242")]])
        eng = make_engine(feed)
        with caplog.at_level(logging.WARNING):
            eng._register_ladder_position_live(
                _signal(), 424242, filled_volume=0.10, wire_tp=FAR_TP,
            )
        state = eng._ladder.state("424242")
        assert state.ladder_managed is False
        assert any("reason=e2_unknown_placeholder" in r.message
                   for r in caplog.records)

    def test_e1_missing_deferred(self, caplog):
        """No wire TP evidence (relocation never reached the dispatch) ⇒
        E1-unknown DEFERRED even with clean broker truth."""
        feed = make_feed([[_row()]])
        eng = make_engine(feed)
        with caplog.at_level(logging.WARNING):
            eng._register_ladder_position_live(
                _signal(), 424242, filled_volume=0.10, wire_tp=None,
            )
        assert eng._ladder.state("424242").ladder_managed is False
        assert any("reason=e1_unknown" in r.message for r in caplog.records)

    def test_e2_mismatch_deferred(self):
        """Broker TP still at the stale +1R entry TP (the C3 failure
        class) ⇒ E2-mismatch DEFERRED."""
        stale_tp = ENTRY + RISK  # +1R, NOT far_tp
        feed = make_feed([[_row(tp=stale_tp)]])
        eng = make_engine(feed)
        eng._register_ladder_position_live(
            _signal(), 424242, filled_volume=0.10, wire_tp=FAR_TP,
        )
        assert eng._ladder.state("424242").ladder_managed is False

    def test_wire_tp_outside_tolerance_is_e1_fail(self):
        """Wire TP far from far_tp (> 0.5 × risk_dist) ⇒ E1 fail."""
        feed = make_feed([[_row()]])
        eng = make_engine(feed)
        eng._register_ladder_position_live(
            _signal(), 424242, filled_volume=0.10,
            wire_tp=ENTRY + 10 * RISK,  # nowhere near far_tp
        )
        assert eng._ladder.state("424242").ladder_managed is False


# ── B. Tick-drive: fail-closed enforcement + E2 recheck (controller) ───────


class _TimeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt


def make_controller(feed, clock, sent=None):
    def closer(pid, vol, symbol=None):
        sent.append((pid, vol))
        return True

    return LadderController(
        L2_DEFAULT_CONFIG, closer, None,
        gate_row_reader=gate_row_reader(feed),
        time_fn=clock,
    )


class TestTickRecheck:
    def _deferred_controller(self, snapshots):
        feed = make_feed(snapshots)
        clock = _TimeClock()
        sent: list = []
        ctrl = make_controller(feed, clock, sent)
        ctrl.register("424242", ENTRY, RISK, "long", 0.10,
                      ladder_managed=False)
        return feed, clock, ctrl, sent

    def test_deferred_position_never_fires_rungs(self):
        """Fail-closed tick enforcement: a DEFERRED position at a
        deep-profit price produces NO slice, NO executor call."""
        feed, clock, ctrl, sent = self._deferred_controller([[]])
        profit_bid = ENTRY + 2.0 * RISK  # far past rung 1 (0.5R)
        orders = ctrl.on_tick({"424242": (profit_bid, profit_bid + 0.0002)})
        assert orders == []
        assert sent == []

    def test_single_empty_read_never_promotes(self):
        """One transient empty read inside the streak resets it — two
        clean reads AROUND an empty read do NOT promote."""
        feed, clock, ctrl, sent = self._deferred_controller(
            [[_row()], [], [_row()], [_row()]]
        )
        bid = ENTRY + 2.0 * RISK
        ctrl.on_tick({"424242": (bid, bid)})   # clean read 1
        assert ctrl.state("424242").ladder_managed is False
        clock.advance(6.0)
        ctrl.on_tick({"424242": (bid, bid)})   # transient empty → reset
        assert ctrl.state("424242").ladder_managed is False
        clock.advance(6.0)
        ctrl.on_tick({"424242": (bid, bid)})   # clean 1 (again)
        clock.advance(6.0)
        ctrl.on_tick({"424242": (bid, bid)})   # clean 2 → GRANTED
        assert ctrl.state("424242").ladder_managed is True

    def test_two_clean_reads_promote_and_then_drive(self, caplog):
        """Recheck promotion: two consecutive clean E2 reads → GRANTED log,
        and the rung machinery drives on the SAME tick it promotes."""
        feed, clock, ctrl, sent = self._deferred_controller(
            [[_row()], [_row()], [_row()]]
        )
        bid = ENTRY + 2.0 * RISK
        ctrl.on_tick({"424242": (bid, bid)})   # clean 1 — still deferred
        assert ctrl.state("424242").ladder_managed is False
        clock.advance(6.0)
        with caplog.at_level(logging.INFO):
            orders = ctrl.on_tick({"424242": (bid, bid)})  # clean 2 → grant
        assert any("ladder gate: GRANTED pid=424242" in r.message
                   for r in caplog.records)
        # promoted THIS tick: rung 1 (50% @ +0.5R... bid at +2R) fires
        assert len(orders) == 1 and orders[0].rung_index == 0
        assert sent and sent[0][0] == "424242"

    def test_recheck_amortized_one_ipc_per_window(self):
        """The blocking reconcile read runs at most once per recheck
        window, not once per tick."""
        feed, clock, ctrl, sent = self._deferred_controller([[]])
        n_after_first = None
        bid = ENTRY + 2.0 * RISK
        ctrl.on_tick({"424242": (bid, bid)})
        n_after_first = len(feed._client.calls)
        ctrl.on_tick({"424242": (bid, bid)})  # same window → no new IPC
        assert len(feed._client.calls) == n_after_first
        clock.advance(6.0)
        ctrl.on_tick({"424242": (bid, bid)})  # new window → one new IPC
        assert len(feed._client.calls) == n_after_first + 1

    def test_mismatch_read_resets_streak(self):
        """A clean read then a MISMATCHING broker TP resets the streak."""
        feed, clock, ctrl, sent = self._deferred_controller(
            [[_row()], [_row(tp=ENTRY + RISK)]]
        )
        bid = ENTRY + 2.0 * RISK
        ctrl.on_tick({"424242": (bid, bid)})       # clean 1
        clock.advance(6.0)
        ctrl.on_tick({"424242": (bid, bid)})       # mismatch → reset
        assert ctrl.state("424242").ladder_managed is False
        clock.advance(6.0)
        ctrl.on_tick({"424242": (bid, bid)})       # clean 1 (again)
        assert ctrl.state("424242").ladder_managed is False


# ── C. Rehydrate branch (R2 seam 2) ────────────────────────────────────────


class TestRehydrateBranch:
    def test_rehydrate_defers_with_snapshot_clean_e2_seeding_streak(self, caplog):
        """Pre-restart positions rehydrate DEFERRED (no wire evidence);
        a clean snapshot TP seeds the streak (1/2) and ONE clean live
        recheck read promotes."""
        feed = make_feed([[_row()]])
        eng = make_engine(feed)
        with caplog.at_level(logging.WARNING):
            eng._register_ladder_position_live(
                _signal(), 424242, filled_volume=0.10,
                wire_tp=None,
                gate_snapshot_tp=FAR_TP,
                gate_snapshot_symbol="EURUSD",
            )
        state = eng._ladder.state("424242")
        assert state.ladder_managed is False
        assert state.gate_e2_clean_reads == 1
        assert any("reason=e1_unknown_rehydrate" in r.message
                   for r in caplog.records)
        # one clean live read promotes
        clock = _TimeClock()
        eng._ladder._time_fn = clock
        bid = ENTRY + 2.0 * RISK
        eng._ladder.on_tick({"424242": (bid, bid)})
        assert eng._ladder.state("424242").ladder_managed is True

    def test_rehydrate_with_stale_snapshot_tp_stays_at_zero(self):
        """Stale pre-restart entry TP (+1R) in the snapshot ⇒ no streak
        seed, fail-closed at 0."""
        feed = make_feed([[]])
        eng = make_engine(feed)
        eng._register_ladder_position_live(
            _signal(), 424242, filled_volume=0.10,
            wire_tp=None,
            gate_snapshot_tp=ENTRY + RISK,  # stale +1R
            gate_snapshot_symbol="EURUSD",
        )
        state = eng._ladder.state("424242")
        assert state.ladder_managed is False
        assert state.gate_e2_clean_reads == 0


# ── D. Snapshot/restore + certification-counter linkage ────────────────────


class TestPersistenceAndCloseAttribution:
    def test_gate_verdict_rides_snapshot(self):
        feed = make_feed([[]])
        eng = make_engine(feed)
        eng._register_ladder_position_live(
            _signal(), 424242, filled_volume=0.10, wire_tp=FAR_TP,
        )
        snap = eng._ladder.snapshot()
        assert snap[0]["ladder_managed"] is False
        ctrl2 = LadderController(L2_DEFAULT_CONFIG, None, None)
        assert ctrl2.restore(snap) == 1
        assert ctrl2.state("424242").ladder_managed is False

    def test_legacy_snapshot_restores_deferred_and_self_heals(self):
        """Card 1e954c2e R2 (Rin F1 regression): a pre-gate snapshot with
        NO gate flag restores DEFERRED (fail-closed), never reaches the
        rung/SL machinery before GRANTED, and the amortized E2 recheck
        promotes it after two consecutive clean broker-truth reads."""
        feed = make_feed([[_row()], [_row()], [_row()]])
        clock = _TimeClock()
        sent: list = []
        ctrl = make_controller(feed, clock, sent)
        legacy_snap = [{
            "position_id": "424242", "entry_price": ENTRY,
            "risk_dist": RISK, "side": "long",
            "original_volume": 0.10, "remaining_volume": 0.10,
            # deliberately no ladder_managed / gate_e2_clean_reads
        }]
        assert ctrl.restore(legacy_snap) == 1
        st = ctrl.state("424242")
        assert st.ladder_managed is False
        assert st.gate_e2_clean_reads == 0
        # fail-closed at a deep-profit price: no slice, no executor call
        bid = ENTRY + 2.0 * RISK
        assert ctrl.on_tick({"424242": (bid, bid)}) == []   # clean read 1
        assert sent == []
        clock.advance(6.0)
        orders = ctrl.on_tick({"424242": (bid, bid)})       # clean 2 → grant
        assert ctrl.state("424242").ladder_managed is True
        # promoted THIS tick: rung machinery drives immediately after
        assert len(orders) == 1 and orders[0].rung_index == 0
        assert sent and sent[0][0] == "424242"

    def test_terminal_close_carries_gate_granted_flag(self):
        """L1 certification counter (card 5845f164) linkage: managed
        closes carry gate_granted=True; a DEFERRED position's terminal
        close carries gate_granted=False — the counter counts only the
        former."""
        ctrl = LadderController(L2_DEFAULT_CONFIG, None, None)
        st: LadderState = ctrl.register("9", ENTRY, RISK, "long", 0.10)
        st.ladder_managed = False  # deferred
        verdict = ctrl.resolve_close("9", None)  # full close, no pending
        assert verdict["kind"] == "terminal"
        assert verdict["gate_granted"] is False

        ctrl2 = LadderController(L2_DEFAULT_CONFIG, None, None)
        ctrl2.register("10", ENTRY, RISK, "long", 0.10)  # granted
        verdict2 = ctrl2.resolve_close("10", None)
        assert verdict2["kind"] == "terminal"
        assert verdict2["gate_granted"] is True


# ── E. Real-feed IPC plumbing sanity ───────────────────────────────────────


class TestFeedIPC:
    def test_reconcile_positions_coerces_recorded_string_shapes(self):
        """Real BrokerSpotFeed parses the recorded raw-string payload."""
        feed = make_feed([[_row(pid="424242", tp="152.754")]])
        rows = feed.reconcile_positions()
        assert rows == [{
            "position_id": 424242,
            "symbol": "EURUSD",
            "direction": "long",
            "side": "BUY",
            "volume": 0.71,
            "entry_price": ENTRY,
            "stop_loss": SL,
            "take_profit": 152.754,
            "open_time": "2026-12-03T17:54:00Z",
        }]

    def test_granted_read_hits_the_positions_ipc_exactly(self):
        """The gate's only broker surface is the sanctioned read-only
        `positions` request — nothing else on the wire."""
        feed = make_feed([[_row()]])
        eng = make_engine(feed)
        eng._register_ladder_position_live(
            _signal(), 424242, filled_volume=0.10, wire_tp=FAR_TP,
        )
        assert [c["method"] for c in feed._client.calls] == ["positions"]
