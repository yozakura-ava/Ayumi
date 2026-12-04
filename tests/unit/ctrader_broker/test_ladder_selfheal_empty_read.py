"""Card d27e80e2 — ladder empty-read self-heal (typed successful-empty +
two-consecutive-read gate at the positions-IPC boundary).

DEFECT (RCA 2026-12-03): the ladder never dropped tracked positions when
the broker reported ZERO open positions — the preflight ``and positions``
guard skipped reconcile_volumes in exactly the state where it matters most
(every tracked position closed broker-side while the engine was down).

COUNCIL REQUIREMENT (binding): a TYPED successful-empty result
(EMPTY_POSITIONS — a distinct successful-empty value, NOT None/error/
exception) at the IPC boundary, confirmed on TWO CONSECUTIVE successful
reads, is required before any tracked entry is dropped; a transient single
empty read, an error, or a disconnect reply keeps entries FAIL-CLOSED
(kept).

R1 matrix driven here (every case through the REAL BrokerSpotFeed class
with recorded IPC wire shapes where applicable):
  (a) two consecutive successful empties -> zero-book reconcile allowed
  (b) empty then non-empty              -> no drop
  (c) empty then error/disconnect       -> no drop (fail-closed)
  (d) error then empty                  -> no drop (counter resets)
  (e) typed result — a bare None/exception never counts as successful-empty
"""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_PROJECT_ROOT / "src" / "forex_bot"))
sys.path.insert(0, str(_PROJECT_ROOT / "scripts"))

import launch_blend_forward_test as _launcher  # noqa: E402
from adapters.ctrader.broker_feed_adapter import (  # noqa: E402
    BrokerSpotFeed,
)
from adapters.ctrader.forward_test_engine import (  # noqa: E402
    EMPTY_POSITIONS,
    SuccessfulEmptyPositions,
    _EmptyReadGate,
)
from adapters.ctrader.ladder import (  # noqa: E402
    L2_DEFAULT_CONFIG,
    LadderController,
)


# ── Recorded IPC wire shapes (session_owner `_position_to_dict`: ALL
#    numeric fields arrive as raw strings on the wire) ──────────────────

def _wire_row(pid: str = "308275571", vol: str = "0.71") -> dict:
    return {
        "position_id": pid,
        "symbol": "EURUSD",
        "side": "BUY",
        "volume_lots": vol,
        "entry_price": "1.0842",
        "sl": "1.08",
        "tp": "1.095",
        "open_time": "2026-12-03T00:00:00Z",
    }


_WIRE_EMPTY = {"positions": []}
_WIRE_ONE = {"positions": [_wire_row()]}


class _ScriptedIpcClient:
    """Replays recorded `positions` IPC snapshots in order (last repeats);
    entries may be Exception instances to raise (disconnect/error shape)."""

    def __init__(self, script: list) -> None:
        self._script = list(script)
        self._idx = 0
        self.positions_calls = 0

    def subscribe(self, channels, symbols) -> None:
        pass

    def request(self, method: str, params: dict, timeout_s=None):
        if method == "account":
            return {"balance": "100000.00"}
        assert method == "positions", method
        self.positions_calls += 1
        item = self._script[min(self._idx, len(self._script) - 1)]
        self._idx += 1
        if isinstance(item, Exception):
            raise item
        return dict(item)

    def send_order(self, params, timeout_s=None):
        return {"order_id": "ord-1", "accepted": True, "status": "submitted"}

    def close(self) -> None:
        pass


def _make_feed(script: list) -> tuple[BrokerSpotFeed, _ScriptedIpcClient]:
    holder: dict = {}

    def factory(**kw):
        client = _ScriptedIpcClient(script)
        holder["client"] = client
        return client

    feed = BrokerSpotFeed(["EURUSD"], client_factory=factory)
    assert feed.start(["EURUSD"])
    return feed, holder["client"]


def _build_engine(monkeypatch, feed):
    cfg = _launcher.ForwardTestConfig(live_mode=False, broker_feed=True)
    engine = _launcher.BlendForwardTestEngine(config=cfg, strategies=[])
    monkeypatch.setattr(
        engine, "_start_market_feed", lambda auto_subscribe=None: True
    )
    engine._market_feed = feed
    engine._blend_runner = MagicMock()
    engine._seed_existing_positions = MagicMock()
    engine._rehydrate_startup_positions = MagicMock()
    return engine


# ── (a)–(e) gate state machine ──────────────────────────────────────────

def test_a_two_consecutive_empties_allow_zero_book() -> None:
    gate = _EmptyReadGate()
    assert gate.observe(EMPTY_POSITIONS) is False  # one empty is NOT enough
    assert gate.observe(EMPTY_POSITIONS) is True   # second consecutive → allow


def test_b_empty_then_non_empty_no_drop() -> None:
    gate = _EmptyReadGate()
    gate.observe(EMPTY_POSITIONS)
    assert gate.observe([_wire_row()]) is False
    assert gate.streak == 0


def test_c_empty_then_error_disconnect_no_drop() -> None:
    gate = _EmptyReadGate()
    gate.observe(EMPTY_POSITIONS)
    # None is the classified shape of an error, an exception, or a
    # disconnect reply — never a success, streak resets.
    assert gate.observe(None) is False
    assert gate.streak == 0


def test_d_error_then_empty_no_drop_counter_resets() -> None:
    gate = _EmptyReadGate()
    gate.observe(None)  # error first: counter at/reset
    assert gate.observe(EMPTY_POSITIONS) is False  # single empty post-error
    assert gate.streak == 1


def test_e_typed_identity_bare_none_never_counts() -> None:
    # The typed value is a distinct singleton — not None, not a list.
    assert EMPTY_POSITIONS is not None
    assert not isinstance(EMPTY_POSITIONS, list)
    assert isinstance(EMPTY_POSITIONS, SuccessfulEmptyPositions)
    gate = _EmptyReadGate()
    assert gate.observe(None) is False
    assert gate.observe(object()) is False
    assert gate.observe([]) is False  # bare list is NOT the typed empty
    assert gate.streak == 0


# ── Typed classification through the REAL BrokerSpotFeed ────────────────

def test_typed_read_successful_empty_real_feed(monkeypatch) -> None:
    feed, client = _make_feed([_WIRE_EMPTY])
    engine = _build_engine(monkeypatch, feed)
    try:
        assert engine._read_positions_typed(feed) is EMPTY_POSITIONS
        assert client.positions_calls == 1
    finally:
        engine._market_feed = None
        feed.close()


def test_typed_read_non_empty_real_feed(monkeypatch) -> None:
    feed, _client = _make_feed([_WIRE_ONE])
    engine = _build_engine(monkeypatch, feed)
    try:
        rows = engine._read_positions_typed(feed)
        assert isinstance(rows, list) and len(rows) == 1
        assert rows is not EMPTY_POSITIONS
    finally:
        engine._market_feed = None
        feed.close()


def test_typed_read_ipc_exception_is_none_real_feed(monkeypatch) -> None:
    feed, _client = _make_feed([RuntimeError("ipc down")])
    engine = _build_engine(monkeypatch, feed)
    try:
        # (e) an exception is NEVER a successful-empty — typed read → None
        assert engine._read_positions_typed(feed) is None
    finally:
        engine._market_feed = None
        feed.close()


def test_typed_read_disconnect_reply_is_none_real_feed(monkeypatch) -> None:
    # A BrokerSpotFeed that never connected replies [] from
    # reconcile_positions (client None) — that is a DISCONNECT reply,
    # classified None (fail-closed), never EMPTY_POSITIONS.
    feed = BrokerSpotFeed(["EURUSD"])  # never started → _client is None
    engine = _build_engine(monkeypatch, feed)
    assert feed.reconcile_positions() == []
    assert engine._read_positions_typed(feed) is None


# ── Engine preflight integration (real feed + real shapes) ──────────────

def test_preflight_two_consecutive_empties_zero_book_reconcile(
    monkeypatch,
) -> None:
    # (a) empty + empty → reconcile_volumes({}, full_coverage=True)
    feed, client = _make_feed([_WIRE_EMPTY, _WIRE_EMPTY])
    engine = _build_engine(monkeypatch, feed)
    engine._ladder = MagicMock()
    monkeypatch.setattr(time, "sleep", lambda s: None)  # confirmation settle
    try:
        assert engine.start() is True
        engine._ladder.reconcile_volumes.assert_called_once_with(
            {}, full_coverage=True
        )
        assert client.positions_calls == 2  # preflight + confirmation read
    finally:
        engine.stop()
        feed.close()


def test_preflight_empty_then_non_empty_no_drop(monkeypatch) -> None:
    # (b) empty then non-empty → book repopulated; reconcile uses the
    # NEWER non-empty rows, never the zero-book drop path.
    feed, _client = _make_feed([_WIRE_EMPTY, _WIRE_ONE])
    engine = _build_engine(monkeypatch, feed)
    engine._ladder = MagicMock()
    monkeypatch.setattr(time, "sleep", lambda s: None)
    try:
        assert engine.start() is True
        args, kwargs = engine._ladder.reconcile_volumes.call_args
        assert kwargs.get("full_coverage") is True
        live_vols = args[0]
        assert live_vols == {"308275571": 0.71}  # from the confirming read
    finally:
        engine.stop()
        feed.close()


def test_preflight_empty_then_error_keeps_entries(monkeypatch) -> None:
    # (c) empty then error/disconnect → NO reconcile at all (fail-closed).
    feed, _client = _make_feed([_WIRE_EMPTY, RuntimeError("ipc dropped")])
    engine = _build_engine(monkeypatch, feed)
    engine._ladder = MagicMock()
    monkeypatch.setattr(time, "sleep", lambda s: None)
    try:
        assert engine.start() is True
        engine._ladder.reconcile_volumes.assert_not_called()
    finally:
        engine.stop()
        feed.close()


def test_preflight_error_then_empty_keeps_entries(monkeypatch) -> None:
    # (d) error on the preflight read itself → loud-skip path + gate reset;
    # the NEXT preflight's single empty read fires a confirmation read
    # that errors → streak reset to 0 → NO zero-book reconcile. Two
    # start() passes on one engine instance prove the counter reset.
    feed, client = _make_feed(
        [RuntimeError("ipc down"), _WIRE_EMPTY, RuntimeError("ipc down")]
    )
    engine = _build_engine(monkeypatch, feed)
    engine._ladder = MagicMock()
    monkeypatch.setattr(time, "sleep", lambda s: None)
    try:
        # First start: preflight read fails after retries → loud skip.
        # (engine.start() returns True; the failure path continues startup.)
        assert engine.start() is True
        engine._ladder.reconcile_volumes.assert_not_called()
        assert engine._empty_read_gate.streak == 0  # reset by the error
        engine._running = False  # allow a second start() pass
        engine.stop()
        assert engine.start() is True
        # Second preflight: empty read #1 (streak 1) → confirmation read
        # errors → streak reset → NO reconcile, entries kept fail-closed.
        engine._ladder.reconcile_volumes.assert_not_called()
        assert engine._empty_read_gate.streak == 0
    finally:
        engine.stop()
        feed.close()


# ── Real LadderController end-to-end (both registration origins) ────────

def _clock(start: float = 1_000_000.0):
    box = {"now": start}
    return lambda: box["now"], box


def _real_ladder(box) -> LadderController:
    return LadderController(
        L2_DEFAULT_CONFIG,
        slice_closer=None,
        sl_amender=None,
        time_fn=lambda: box["now"],
    )


def test_real_ladder_register_origin_kept_then_dropped(monkeypatch) -> None:
    # Registration origin 1: live register(). Two consecutive successful
    # empties start bounded absence tracking — the entry is KEPT
    # (fail-closed) inside the window; a later full-coverage empty read
    # past LADDER_ABSENT_DROP_BOUND_S drops it.
    from adapters.ctrader.ladder import LADDER_ABSENT_DROP_BOUND_S

    clock, box = _clock()
    ctrl = _real_ladder(box)
    ctrl.register("308275571", 1.0842, 0.0020, "long", 0.71, symbol="EURUSD")

    feed, _client = _make_feed([_WIRE_EMPTY, _WIRE_EMPTY])
    engine = _build_engine(monkeypatch, feed)
    engine._ladder = ctrl
    monkeypatch.setattr(time, "sleep", lambda s: None)
    try:
        assert engine.start() is True
        # Fail-closed KEPT: bounded window started, nothing dropped yet.
        assert ctrl.is_managed("308275571")
        state = ctrl.state("308275571")
        assert state.first_absent_ts is not None  # absence tracking armed
        # Past the bound, the NEXT full-coverage empty read drops it.
        box["now"] += LADDER_ABSENT_DROP_BOUND_S + 1.0
        ctrl.reconcile_volumes({}, full_coverage=True)
        assert not ctrl.is_managed("308275571")
    finally:
        engine.stop()
        feed.close()


def test_real_ladder_restore_origin_kept_then_dropped(monkeypatch) -> None:
    # Registration origin 2: restore-from-snapshot (restart path). Same
    # verdicts: kept on the two-read confirmation, dropped only past the
    # bound on a subsequent full-coverage empty read.
    from adapters.ctrader.ladder import LADDER_ABSENT_DROP_BOUND_S

    clock, box = _clock()
    src = _real_ladder(box)
    src.register("308275572", 1.0842, 0.0020, "short", 0.5, symbol="EURUSD")
    snaps = src.snapshot()

    ctrl = _real_ladder(box)
    assert ctrl.restore(snaps) == 1

    feed, _client = _make_feed([_WIRE_EMPTY, _WIRE_EMPTY])
    engine = _build_engine(monkeypatch, feed)
    engine._ladder = ctrl
    monkeypatch.setattr(time, "sleep", lambda s: None)
    try:
        assert engine.start() is True
        assert ctrl.is_managed("308275572")  # fail-closed KEPT
        box["now"] += LADDER_ABSENT_DROP_BOUND_S + 1.0
        ctrl.reconcile_volumes({}, full_coverage=True)
        assert not ctrl.is_managed("308275572")
    finally:
        engine.stop()
        feed.close()
