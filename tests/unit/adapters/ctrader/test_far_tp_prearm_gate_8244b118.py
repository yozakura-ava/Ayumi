"""Card 8244b118 — far-TP gate C: per-session pre-arm smoke (R1 matrix).

Option C of the Craig-APPROVED reachability design: a read-only startup
smoke that must pass ALL conditions before the ladder variant is enabled
for the session; ANY failure runs the session with the variant DISABLED,
loud. Every broker-truth read goes through the REAL ``BrokerSpotFeed``
class with recorded IPC payload shapes — no sockets, no broker service.

Matrix: success path / reconcile-error / zero-seeded-positions /
missing relocation wire evidence / disconnect-reply / disabled-session
never relocates (variant fully inert) / gate A untouched when C passes.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

from forex_bot.adapters.ctrader.broker_feed_adapter import BrokerSpotFeed
from forex_bot.adapters.ctrader.forward_test_engine import ForwardTestEngine
from forex_bot.adapters.ctrader.ladder import L2_DEFAULT_CONFIG, LadderController
from forex_bot.adapters.ctrader.models import CTraderTradeSignal, TradeDirection

# ── Recorded live IPC shapes (BrokerSpotFeed.reconcile_positions) ──────────

ENTRY = 150.123
SL = 151.0
RISK = abs(ENTRY - SL)
FAR_TP = ENTRY + 3.0 * RISK


class FakePositionsClient:
    """Fake BrokerFeedClient: replays recorded `positions` IPC payloads,
    or raises to record an IPC error."""

    def __init__(self, snapshots=None, error=None):
        self._snapshots = list(snapshots) if snapshots is not None else [[]]
        self._error = error
        self.calls = 0

    def request(self, method, params, timeout_s=None):
        self.calls += 1
        if self._error is not None:
            raise self._error
        idx = min(self.calls - 1, len(self._snapshots) - 1)
        return {"positions": list(self._snapshots[idx])}

    def close(self):
        pass


def _row(pid=424242, symbol="EURUSD", tp=None):
    """One recorded IPC position row (raw string Decimals, as live)."""
    def s(v):
        return None if v is None else str(v)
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


def make_feed(snapshots=None, error=None) -> BrokerSpotFeed:
    feed = BrokerSpotFeed(["EURUSD"], lot_size=100_000)
    feed._client = FakePositionsClient(snapshots, error=error)
    return feed


def make_engine(feed, seeded=1, controller=None):
    """__new__ engine mock carrying the REAL feed read path + ladder."""
    eng = ForwardTestEngine.__new__(ForwardTestEngine)
    eng._lock = MagicMock()
    eng._market_feed = feed
    eng._health = SimpleNamespace(
        seeded_positions=seeded,
        ticks_received=0,
        bars_built=0,
        signals_generated=0,
        signals_traded=0,
        evaluation_errors=0,
        signals_rejected=0,
        signals_indeterminate=0,
    )
    eng._ladder = controller or LadderController(L2_DEFAULT_CONFIG, None, None)
    eng._config = SimpleNamespace(ladder_variant="L2")
    eng._ladder_session_dispatches = 0
    eng._ladder_session_relocations = 0
    return eng


def _signal():
    return CTraderTradeSignal(
        symbol="EURUSD",
        direction=TradeDirection.LONG,
        entry_price=ENTRY,
        stop_loss=SL,
        take_profit_1=ENTRY + RISK,
        take_profit_2=ENTRY + 0.5 * RISK,
        take_profit_3=ENTRY + 2.0 * RISK,
        volume=0.10,
        confidence=0.65,
        rationale="test_far_tp_prearm",
        strategy_id="strat-unit",
    )


# ── Matrix ────────────────────────────────────────────────────────────────


def test_success_path_enables_variant(caplog):
    """One seeded position + clean read + no unexplained dispatches → PASS."""
    feed = make_feed([[_row()]])
    eng = make_engine(feed, seeded=1)
    with caplog.at_level(logging.INFO):
        eng._run_ladder_prearm_smoke()
    assert eng._ladder_session_disabled is False
    assert eng._ladder is not None
    assert "pre-arm smoke PASSED" in caplog.text


def test_reconcile_error_disables(caplog):
    """IPC error → condition 1 fails → DISABLED, loud, conditions named."""
    feed = make_feed(error=RuntimeError("ipc boom"))
    eng = make_engine(feed, seeded=1)
    with caplog.at_level(logging.ERROR):
        eng._run_ladder_prearm_smoke()
    assert eng._ladder_session_disabled is True
    assert eng._ladder is None
    assert "DISABLED" in caplog.text
    assert "reconcile_positions read failed" in caplog.text


def test_nonempty_broker_read_with_zero_seeded_disables(caplog):
    """Broker positions are not a flat book when seeding returned none."""
    feed = make_feed([[_row()]])
    eng = make_engine(feed, seeded=0)
    with caplog.at_level(logging.ERROR):
        eng._run_ladder_prearm_smoke()
    assert eng._ladder_session_disabled is True
    assert eng._ladder is None
    assert "positions returned but none were seeded" in caplog.text
    assert "flat book at startup" not in caplog.text


def test_zero_seeded_positions_enables_flat_book(caplog):
    """Successful-but-empty book is flat and leaves the variant enabled."""
    feed = make_feed([[]])
    eng = make_engine(feed, seeded=0)
    with caplog.at_level(logging.INFO):
        eng._run_ladder_prearm_smoke()
    assert eng._ladder_session_disabled is False
    assert eng._ladder is not None
    assert "flat book at startup" in caplog.text
    assert "per-trade gate A governs" in caplog.text


def test_typed_empty_read_is_flat_even_if_seed_counter_nonzero(caplog):
    """The broker's typed empty answer, not the seed counter, defines flatness."""
    feed = make_feed([[]])
    eng = make_engine(feed, seeded=1)
    with caplog.at_level(logging.INFO):
        eng._run_ladder_prearm_smoke()
    assert eng._ladder_session_disabled is False
    assert "flat book at startup" in caplog.text
    assert "per-trade gate A governs" in caplog.text


def test_missing_relocation_evidence_disables(caplog):
    """Dispatches without matching 'ladder entry TP relocated' lines →
    condition 3 fails → DISABLED (resumed-session shape)."""
    feed = make_feed([[_row()]])
    eng = make_engine(feed, seeded=1)
    eng._ladder_session_dispatches = 2
    eng._ladder_session_relocations = 1
    with caplog.at_level(logging.ERROR):
        eng._run_ladder_prearm_smoke()
    assert eng._ladder_session_disabled is True
    assert eng._ladder is None
    assert "ladder entry TP relocated" in caplog.text


def test_disconnect_reply_is_not_a_success(caplog):
    """Client-disconnect [] reply classifies NOT-success → DISABLED
    (fail-closed, card d27e80e2 semantics)."""
    feed = BrokerSpotFeed(["EURUSD"], lot_size=100_000)
    feed._client = None  # BrokerSpotFeed replies [] when _client is None
    eng = make_engine(feed, seeded=1)
    with caplog.at_level(logging.ERROR):
        eng._run_ladder_prearm_smoke()
    assert eng._ladder_session_disabled is True
    assert eng._ladder is None


def test_all_conditions_named_together():
    """Every unmet condition appears in one loud verdict."""
    feed = make_feed(error=RuntimeError("down"))
    eng = make_engine(feed, seeded=1)
    eng._ladder_session_dispatches = 1
    eng._ladder_session_relocations = 0
    failed = eng.evaluate_ladder_prearm(
        reconcile_ok=False, seeded_count=1,
        dispatch_count=1, relocation_count=0,
    )
    assert len(failed) == 2


def test_disabled_session_variant_is_fully_inert():
    """After gate-C disable, _live_entry_tp falls back to take_profit_1 —
    the variant never relocates TPs (never silently manages)."""
    feed = make_feed(error=RuntimeError("down"))
    eng = make_engine(feed, seeded=1)
    eng._run_ladder_prearm_smoke()
    assert eng._ladder is None
    sig = _signal()
    assert eng._live_entry_tp(sig) == sig.take_profit_1


def test_passing_gate_c_leaves_gate_a_machinery_untouched():
    """Interplay: C passing must not disturb the per-trade gate — the
    controller survives with its E2 recheck intact (gate A governs)."""
    feed = make_feed([[_row()]])
    eng = make_engine(feed, seeded=1)
    eng._run_ladder_prearm_smoke()
    assert eng._ladder_session_disabled is False
    assert eng._ladder is not None
    # gate A evidence accessor still wired on the controller
    assert eng._ladder.config is not None


def test_wire_evidence_counters_track_relocation():
    """_live_entry_tp increments dispatch + relocation counters only when
    the relocation actually happens (ladder present, geometry valid)."""
    feed = make_feed([[_row()]])
    eng = make_engine(feed, seeded=1)
    sig = _signal()
    eng._live_entry_tp(sig)
    assert eng._ladder_session_dispatches == 1
    assert eng._ladder_session_relocations == 1
    # geometry-invalid signal: dispatch counted, relocation NOT (E1 unknown)
    bad = _signal()
    bad.stop_loss = None
    eng._live_entry_tp(bad)
    assert eng._ladder_session_dispatches == 2
    assert eng._ladder_session_relocations == 1


def test_disabled_state_repeats_in_periodic_health(caplog):
    """A disabled gate-C state is visible in every B5 health cycle."""
    feed = make_feed(error=RuntimeError("down"))
    eng = make_engine(feed, seeded=1)
    eng._config.health_monitor_interval_sec = 45
    eng._run_ladder_prearm_smoke()
    with caplog.at_level(logging.INFO):
        eng._emit_periodic_health()
    assert "[B5 Periodic] FAR-TP GATE C" in caplog.text
    assert "repeated every 60s diagnostic interval" in caplog.text


def test_enabled_state_has_no_periodic_disable_warning(caplog):
    """An enabled gate-C state does not emit the repeated disable warning."""
    eng = make_engine(make_feed([[]]), seeded=0)
    eng._config.health_monitor_interval_sec = 45
    eng._run_ladder_prearm_smoke()
    caplog.clear()
    with caplog.at_level(logging.INFO):
        eng._emit_periodic_health()
    assert "FAR-TP GATE C" not in caplog.text
