"""Regression coverage for broker-closed ladder positions with no fill event.

DELEG-REF: 7cb01439-4ac9-4dfe-af64-c63284975581
"""

from unittest.mock import MagicMock

from forex_bot.adapters.ctrader.broker_feed_adapter import BrokerSpotFeed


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

