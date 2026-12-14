"""Regression coverage for broker-closed ladder positions with no fill event.

DELEG-REF: a0f238b6-eaa6-44c4-8aa2-6116ab6822cb
"""

from unittest.mock import MagicMock
from types import SimpleNamespace

from forex_bot.adapters.ctrader.broker_feed_adapter import BrokerSpotFeed
from forex_bot.adapters.ctrader.forward_test_engine import ForwardTestEngine
from forex_bot.adapters.ctrader.ladder import LadderController, L2_DEFAULT_CONFIG


def _feed(snapshots, caplog=None):
    feed = BrokerSpotFeed(
        symbols=["XAUUSD"], account_id=46877902,
        client_factory=lambda **_: MagicMock(),
    )
    feed._client = MagicMock()
    feed._client.request.side_effect = snapshots
    feed._running = True
    # Simulate the ladder's rehydration path: no order-event fill occurred.
    feed.track_position_for_reconcile(
        310850661, symbol="XAUUSD", entry_price=3712.44,
        direction="short", opened_monotonic=0.0,
    )
    return feed


def test_two_absent_reads_surface_terminal_once_and_stop_retry(caplog):
    """Guard AC2/AC4: two clean absences terminalize, exactly one watch log."""
    feed = _feed([{"positions": []}, {"positions": []}, {"positions": []}])
    surfaced = []
    feed.register_callback("on_position_closed", surfaced.append)

    with caplog.at_level("WARNING"):
        assert feed._reconcile_once() == []  # first absence: fail closed
        payloads = feed._reconcile_once()
        assert len(payloads) == 1
        assert feed._reconcile_once() == []  # removed: no later close attempt

    assert surfaced[0]["position_id"] == 310850661
    lines = [r for r in caplog.records if "close surfaced by two consecutive" in r.message]
    assert len(lines) == 1
    assert "310850661" in lines[0].message


def test_absent_then_present_resets_terminal_streak():
    """Guard AC3: a transient absence must not become a terminal close."""
    feed = _feed([
        {"positions": []},
        {"positions": [{"position_id": 310850661}]},
        {"positions": []},
        {"positions": []},
    ])
    surfaced = []
    feed.register_callback("on_position_closed", surfaced.append)

    assert feed._reconcile_once() == []
    assert feed._reconcile_once() == []  # present resets the streak
    assert feed._reconcile_once() == []
    assert len(feed._reconcile_once()) == 1
    assert len(surfaced) == 1


def test_unknown_read_resets_absence_streak():
    """Guard AC3: an unproven-lot read is UNKNOWN, not a clean absence."""
    feed = _feed([
        {"positions": []},
        {"positions": [{"position_id": 310850661,
                        "volume_lots_proven": False}]},
        {"positions": []},
        {"positions": []},
    ])
    surfaced = []
    feed.register_callback("on_position_closed", surfaced.append)

    assert feed._reconcile_once() == []
    assert feed._reconcile_once() == []  # UNKNOWN resets, no close
    assert feed._reconcile_once() == []
    assert len(feed._reconcile_once()) == 1
    assert len(surfaced) == 1


def test_restored_managed_ladder_position_seeds_reconcile_identity():
    """Restored state still enters the adapter's absence-tracking set."""
    class _Controller:
        def is_managed(self, pid):
            return str(pid) == "310850661"

        def state(self, pid):
            return SimpleNamespace(ladder_managed=True)

    class _Feed:
        def __init__(self):
            self.calls = []

        def track_position_for_reconcile(self, *args, **kwargs):
            self.calls.append((args, kwargs))

    engine = object.__new__(ForwardTestEngine)
    engine._blend_runner = None
    engine._ladder = _Controller()
    engine._market_feed = _Feed()
    positions = [SimpleNamespace(
        position_id=310850661, symbol="XAUUSD", entry_price=3712.44,
        direction="short", stop_loss=3714.0, volume=0.5,
    )]

    assert engine._rehydrate_startup_positions(positions) == 0
    assert engine._market_feed.calls == [
        ((310850661,), {
            "symbol": "XAUUSD", "entry_price": 3712.44,
            "direction": "short",
        })
    ]


def test_restored_pending_slice_absent_two_reads_stops_three_tick_retries():
    """AC4: absent restore blocks the actual failed-send retry path."""
    close_attempts = []
    controller = LadderController(
        L2_DEFAULT_CONFIG,
        lambda pid, volume, symbol=None: close_attempts.append((pid, volume)) or False,
        None,
    )
    controller.restore([{
        "position_id": 310850661,
        "entry_price": 3712.44,
        "risk_dist": 1.56,
        "side": "short",
        "original_volume": 0.08,
        "remaining_volume": 0.08,
        "volume_unit": "lots",
        "symbol": "XAUUSD",
        "ladder_managed": True,
    }])
    controller.reconcile_volumes({}, full_coverage=True)
    controller.on_tick({"310850661": (3709.0, 3710.0)})
    assert close_attempts == []
    assert controller.is_managed("310850661")
    controller.reconcile_volumes({}, full_coverage=True)
    controller.on_tick({"310850661": (3709.0, 3710.0)})
    assert close_attempts == []
    assert not controller.is_managed("310850661")


def test_absent_once_then_present_keeps_restored_ladder_leg():
    """A transient full-book absence must not discard the ladder state."""
    controller = LadderController(
        L2_DEFAULT_CONFIG,
        lambda pid, volume, symbol=None: False,
        None,
    )
    controller.restore([{
        "position_id": 310850661,
        "entry_price": 3712.44,
        "risk_dist": 1.56,
        "side": "short",
        "original_volume": 0.08,
        "remaining_volume": 0.08,
        "volume_unit": "lots",
        "symbol": "XAUUSD",
        "ladder_managed": True,
    }])

    controller.reconcile_volumes({}, full_coverage=True)
    assert controller.is_managed("310850661")
    controller.reconcile_volumes({"310850661": 0.08}, full_coverage=True)
    assert controller.is_managed("310850661")
    assert controller.state("310850661").absent_reconcile_reads == 0

