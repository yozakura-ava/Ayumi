"""Card 882bb953 (card F): the PER-TICK live-volume accessor must never
serve a feed-loss / disconnected empty read as broker truth 0.0.

BrokerSpotFeed.reconcile_positions replies [] while its IPC client is
None (feed loss, pre-connect). The ladder's per-tick fill confirmation
used to read that [] as "position closed broker-side externally" and
dropped the ladder state — killing exit management (SL moves / partial
closes) for positions still open at the broker.

Contract pinned here (tri-state accessor + ladder behavior):
  - feed-loss / disconnected empty reply  → None (UNKNOWN, fail-closed)
  - connected read matching the pid       → live volume (lots)
  - connected read missing the pid        → 0.0 (genuine external close)
  - connected genuinely-empty book        → 0.0 (unchanged broker truth)
One WARNING per position per outage; exit management resumes on the
next valid read, and the periodic readopt sweep re-adopts anything a
legacy drop already lost.
"""

import logging
import time
from types import SimpleNamespace

import pytest

from forex_bot.adapters.ctrader.forward_test_engine import ForwardTestEngine
from forex_bot.adapters.ctrader.ladder import LadderController

PID = "2001"


class TriStateFakeFeed:
    """BrokerSpotFeed-shaped: `_client` None ⇒ reconcile_positions
    replies [] (disconnect reply), exactly like the real adapter."""

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self._client: object | None = object()

    @property
    def is_connected(self) -> bool:
        return self._client is not None

    def reconcile_positions(self, timeout_s: float = 30.0) -> list[dict]:
        if self._client is None:
            return []
        return list(self.rows)


def build_engine(feed: TriStateFakeFeed) -> ForwardTestEngine:
    engine = object.__new__(ForwardTestEngine)
    engine._config = SimpleNamespace(
        ladder_variant="L2",
        ladder_rungs=None,
        ladder_far_tp_r=None,
        ladder_executors_enabled=True,
    )
    engine._market_feed = feed
    engine._ladder_telemetry = lambda row: None
    engine._persist_ladder_state = lambda: None
    engine._restore_ladder_state = lambda: None
    engine._blend_runner = None
    engine._setup_ladder()
    return engine


def register_state(controller: LadderController, volume: float = 1.0):
    controller.register(PID, 100.0, 1.0, "long", volume, symbol="EURUSD")
    return controller.state(PID)


def test_feed_loss_keeps_exit_management_and_recovery_confirms(caplog):
    """Feed loss mid-slice: the UNKNOWN read must NOT drop the state,
    cancel the leg, or re-send; on recovery the next valid read resumes
    exit management (rung confirmed exactly once, SL amend armed)."""
    feed = TriStateFakeFeed()
    feed.rows = [{"position_id": PID, "volume": 1.0, "symbol": "EURUSD"}]
    engine = build_engine(feed)
    controller = engine._ladder
    st = register_state(controller)

    slices: list = []
    controller._slice_closer = lambda pid, vol, symbol=None: (
        slices.append((pid, vol)) or True
    )
    controller.on_tick({PID: (100.5, 100.6)})
    assert st.pending_slice is not None
    assert len(slices) == 1

    # ── FEED LOSS: client dropped → reconcile replies [] ──
    feed._client = None
    feed.rows = []
    with caplog.at_level(logging.WARNING):
        out = controller.on_tick({PID: (100.5, 100.6)})
        out2 = controller.on_tick({PID: (100.5, 100.6)})
    assert out == [] and out2 == []
    # Exit management intact: state kept, leg kept, NO re-send, NO drop.
    assert controller.is_managed(PID)
    assert st.pending_slice is not None
    assert len(slices) == 1, "feed loss must never re-send or cancel the leg"
    assert len(st.rung_actions) == 0, "no rung may fire on an UNKNOWN read"
    # One WARNING per position per outage (two ticks → still one).
    unknown_warnings = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and "UNKNOWN" in r.getMessage()
        and PID in r.getMessage()
    ]
    assert len(unknown_warnings) == 1, unknown_warnings

    # ── RECOVERY: broker truth shows the slice left (0.5 left) ──
    feed._client = object()
    feed.rows = [{"position_id": PID, "volume": 0.5, "symbol": "EURUSD"}]
    orders = controller.on_tick({PID: (100.5, 100.6)})
    assert st.pending_slice is None
    assert 0 in st.rungs_fired
    assert st.remaining_volume == pytest.approx(0.5)
    assert len(st.rung_actions) == 1
    assert st.rung_actions[0]["source"] == "per_tick_reconcile"
    assert len(slices) == 1, "recovery confirms the close — never a re-send"


def test_readopt_sweep_re_adopts_position_after_legacy_drop():
    """A position whose ladder state was already dropped (legacy
    corruption) is re-adopted by the periodic readopt sweep once the
    feed recovers and broker truth shows the position open."""
    feed = TriStateFakeFeed()
    feed._client = None  # outage
    engine = build_engine(feed)
    controller = engine._ladder
    register_state(controller)
    controller.on_tick({PID: (100.5, 100.6)})
    assert controller.is_managed(PID)

    # Legacy-style loss (what the old 0.0-serving code did): state gone
    # while the broker still holds the position.
    controller._states.pop(PID)
    assert not controller.is_managed(PID)

    # Feed recovers; broker truth: the position is OPEN.
    feed._client = object()
    feed.rows = [{
        "position_id": PID, "symbol": "EURUSD", "direction": "long",
        "volume": 1.0, "entry_price": 100.0, "stop_loss": 99.0,
        "take_profit": 105.0,
    }]

    def register(signal, position_id, filled_volume=None, **kwargs):
        controller.register(
            str(position_id), signal.entry_price,
            abs(signal.entry_price - signal.stop_loss),
            str(signal.direction), filled_volume, symbol=signal.symbol,
        )

    engine._register_ladder_position_live = register
    engine._unmanaged_position_ids = {}
    engine._deferred_position_ids = {}
    engine._retryable_registration_ids = {}
    engine._periodic_readopt_ladder_positions()
    assert controller.is_managed(PID), "recovery must re-adopt the open position"


def test_connected_zero_volume_row_still_drops_externally(caplog):
    """AC3 regression: a genuine zero-volume verdict on a CONNECTED feed
    (successful read lacking the pid) still drops the state and cancels
    the leg exactly as today — UNKNOWN never suppressed real truth."""
    feed = TriStateFakeFeed()
    feed.rows = [{"position_id": PID, "volume": 1.0, "symbol": "EURUSD"}]
    engine = build_engine(feed)
    controller = engine._ladder
    st = register_state(controller)
    slices: list = []
    controller._slice_closer = lambda pid, vol, symbol=None: (
        slices.append((pid, vol)) or True
    )
    controller.on_tick({PID: (100.5, 100.6)})
    assert st.pending_slice is not None

    # Feed STAYS connected; broker truth: position gone (empty book).
    feed.rows = []
    with caplog.at_level(logging.WARNING):
        controller.on_tick({PID: (100.5, 100.6)})
    assert not controller.is_managed(PID), (
        "a connected missing-pid read is broker truth — state must drop"
    )
    assert len(slices) == 1, "the accepted leg is never re-sent"
    unknown_warnings = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and "UNKNOWN" in r.getMessage()
    ]
    assert unknown_warnings == [], "a genuine close is not UNKNOWN"


def test_pin_stale_closed_state_cannot_suppress_unknown_reads():
    """Pin: the wired accessor itself can never return 0.0 from a feed
    loss — 0.0 is the value that drives _drop_externally_closed_locked,
    so a stale/disconnected read must yield None (UNKNOWN), while a
    connected missing-pid read still yields 0.0."""
    feed = TriStateFakeFeed()
    feed.rows = [{"position_id": PID, "volume": 1.0, "symbol": "EURUSD"}]
    engine = build_engine(feed)
    accessor = engine._ladder._positions_accessor
    assert accessor is not None

    # Connected + row present → live volume.
    assert accessor(PID) == 1.0
    # Connected, position genuinely gone → 0.0 broker truth.
    feed.rows = []
    assert accessor(PID) == 0.0
    # Connected empty book → still 0.0 (unchanged truth semantics).
    assert accessor(PID) == 0.0
    # FEED LOSS: client None, same [] reply → UNKNOWN, NEVER 0.0.
    feed._client = None
    unknown = accessor(PID)
    assert unknown is None, (
        "feed loss must be UNKNOWN (None), never 0.0 — 0.0 drops live "
        "positions' exit management"
    )
    # Recovery clears back to truth.
    feed._client = object()
    feed.rows = [{"position_id": PID, "volume": 0.5}]
    assert accessor(PID) == 0.5
