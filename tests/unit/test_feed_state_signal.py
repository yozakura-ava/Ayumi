"""Card 5bc7e9dd — honest LiveWriter feed-state signal tests.

Pins the sustained per-symbol M5 freshness predicate (FeedStateTracker),
the time-since-CLOSE semantics (beaea2e7 measurement correction), the
tri-state log-signal shape, and the untouched instantaneous circuit
breakers (disconnect exit budget). Constants align to
scripts/rsi_v2/clean_boundary.py by import (see market_duckdb_writer).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src" / "forex_bot"))

_SRC = REPO_ROOT / "src" / "forex_bot"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from storage.market_duckdb_writer import (  # noqa: E402
    FeedStateTracker,
    _close_ages_log_view,
    _outage_exit_due,
)


def close_entry(close_epoch: float, now: float) -> dict:
    return {"close_epoch": close_epoch, "close_age_s": round(now - close_epoch, 1)}


def observe_span(tracker: FeedStateTracker, *, start: float, minutes: float,
                 step_s: float, ages: dict[str, float], connected: bool = True):
    """Feed heartbeat observations for ``minutes`` with per-symbol close
    ages taken from ``ages``; returns the final signal snapshot."""
    t = start
    end = start + minutes * 60
    last = None
    while t <= end:
        m5 = {sym: close_entry(t - age, t) for sym, age in ages.items()}
        tracker.observe(t, m5)
        last = tracker.state(connected=connected, now=t)
        t += step_s
    return last


BASE = 1_000_000_000


def test_fresh_bars_ok():
    """Healthy M5 stream, closes on 5-min boundaries observed 12s after
    close, held past the sustain floor: ok, close-age < 330s, stale_s 0."""
    tracker = FeedStateTracker()
    symbols = {f"S{i}": 12.0 for i in range(6)}
    t0 = BASE - (BASE % 300) + 12  # first observation just after a boundary
    sig = observe_span(tracker, start=t0, minutes=35, step_s=30, ages=symbols)
    assert sig is not None
    assert sig["feed_ok"] is True
    assert sig["feed_state"] == FeedStateTracker.STATE_HEALTHY
    assert sig["stale_symbols"] == {}
    assert sig["stale_s"] == 0
    # sustained predicate satisfied per symbol — no symbol in the stale map
    assert sig["symbols_ok"] == sig["symbols_total"] == len(symbols)


def test_connected_but_stale_not_ok():
    """beaea2e7 shape: connection up, bars 385-535s stale by CLOSE-age —
    feed_ok must be False, the stale symbol named with its close-age, and
    outage_s accumulating from the last all-fresh observation."""
    tracker = FeedStateTracker()
    t0 = BASE
    # all-fresh warmup so outage_s has a last-all-fresh anchor
    observe_span(tracker, start=t0, minutes=32, step_s=30,
                 ages={"EURUSD": 20.0, "GBPUSD": 20.0})
    # feed stalls: bars age out to 385-535s while connection stays up
    stalled_t = t0 + 32 * 60
    last = None
    for i in range(6):
        t = stalled_t + i * 30
        age = 385 + i * 30  # 385..535s close-age
        tracker.observe(t, {"EURUSD": close_entry(t - age, t),
                            "GBPUSD": close_entry(t - age, t)})
        last = tracker.state(connected=True, now=t)
    assert last is not None
    assert last["feed_ok"] is False
    assert last["connected"] is True
    assert last["feed_state"] == FeedStateTracker.STATE_STALLED
    for sym in ("EURUSD", "GBPUSD"):
        assert sym in last["stale_symbols"]
        assert 385 <= last["stale_symbols"][sym]["close_age_s"] <= 535
    assert last["stale_s"] > 0


def test_single_fresh_reading_stays_stale():
    """Burst-deception defeat: after a ~40-min stale gap one isolated fresh
    reading must NOT flip the sustained state to ok; the instantaneous
    close-age diagnostic still reports the fresh value."""
    tracker = FeedStateTracker()
    t0 = BASE - (BASE % 300) + 12
    observe_span(tracker, start=t0, minutes=32, step_s=30, ages={"EURUSD": 20.0})
    # 40 minutes stale (close-age grows past the ceiling)
    stale_t = t0 + 32 * 60
    for i in range(8):
        t = stale_t + i * 30
        tracker.observe(t, {"EURUSD": close_entry(t - 600, t)})
    sig_stale = tracker.state(connected=True, now=stale_t + 7 * 30)
    assert sig_stale["feed_ok"] is False
    # one isolated fresh reading after the ~40min gap
    burst_t = stale_t + 40 * 60
    tracker.observe(burst_t, {"EURUSD": close_entry(burst_t - 20, burst_t)})
    sig = tracker.state(connected=True, now=burst_t)
    assert sig["feed_ok"] is False  # sustained window not re-established
    assert sig["stale_symbols"]["EURUSD"]["close_age_s"] == 20.0  # diagnostic


def test_one_stale_symbol_blocks_state():
    """State ok only when EVERY symbol satisfies the predicate; one stale
    symbol among six keeps not-ok and is named in the stale map."""
    tracker = FeedStateTracker()
    ages = {f"S{i}": 15.0 for i in range(5)}
    ages["XAUUSD"] = 400.0
    t0 = BASE - (BASE % 300) + 12
    sig = observe_span(tracker, start=t0, minutes=35, step_s=30, ages=ages)
    assert sig is not None
    assert sig["feed_ok"] is False
    assert sig["symbols_ok"] == 5
    assert sig["symbols_total"] == 6
    assert "XAUUSD" in sig["stale_symbols"]
    assert set(sig["stale_symbols"]) == {"XAUUSD"}


def test_disconnected_state_distinguishable():
    """Tri-state: disconnected is distinct from connected_but_stalled and
    healthy; missing M5 bars are a staleness refusal; and the disconnect
    exit budget keeps its instantaneous connection-based trigger."""
    tracker = FeedStateTracker()
    t0 = BASE
    m5 = {"EURUSD": close_entry(t0 - 20, t0), "GBPUSD": None}
    tracker.observe(t0, m5)
    sig_disc = tracker.state(connected=False, now=t0 + 60)
    assert sig_disc["feed_state"] == FeedStateTracker.STATE_DISCONNECTED
    assert sig_disc["feed_ok"] is False
    assert "GBPUSD" in sig_disc["stale_symbols"]  # no M5 bar at all

    tracker2 = FeedStateTracker()
    t1 = BASE
    tracker2.observe(t1, {"EURUSD": close_entry(t1 - 400, t1)})
    sig_stall = tracker2.state(connected=True, now=t1 + 60)
    assert sig_stall["feed_state"] == FeedStateTracker.STATE_STALLED
    assert sig_stall["feed_state"] != sig_disc["feed_state"]

    tracker3 = FeedStateTracker()
    t2 = BASE - (BASE % 300) + 12
    observe_span(tracker3, start=t2, minutes=35, step_s=30, ages={"EURUSD": 15.0})
    sig_ok = tracker3.state(connected=True, now=t2 + 35 * 60)
    assert sig_ok["feed_state"] == FeedStateTracker.STATE_HEALTHY
    assert len({sig_disc["feed_state"], sig_stall["feed_state"],
                sig_ok["feed_state"]}) == 3

    # exit-budget parity: instantaneous, connection-based, unchanged shape
    assert _outage_exit_due(None, t0, 600.0) is False
    assert _outage_exit_due(t0, t0 + 599.0, 600.0) is False
    assert _outage_exit_due(t0, t0 + 601.0, 600.0) is True


def test_heartbeat_survives_lock_timeout_sentinel():
    """r1 MEDIUM-1 regression: the heartbeat log view must not raise
    TypeError when m5_close_age returns the ``_lock_timeout`` sentinel
    (a bool value, not a per-symbol entry dict)."""
    sentinel = {"_lock_timeout": True}
    # must not raise, and must produce a loggable mapping
    view = _close_ages_log_view(sentinel)
    assert view == {"_lock_timeout": None}
    # mixed shape: real entries, None (no M5 bar), and the sentinel together
    now = BASE
    mixed = {
        "EURUSD": close_entry(now - 20, now),
        "GBPUSD": None,
        "_lock_timeout": True,
    }
    view = _close_ages_log_view(mixed)
    assert view["EURUSD"] == 20.0
    assert view["GBPUSD"] is None
    assert view["_lock_timeout"] is None
    # one heartbeat iteration shape: sentinel short-circuits observe, and
    # formatting the log arguments does not raise
    tracker = FeedStateTracker()
    close_ages = {"_lock_timeout": True}
    if not close_ages.get("_lock_timeout"):
        tracker.observe(now, close_ages)
    formatted = "%s" % (_close_ages_log_view(close_ages),)
    assert "_lock_timeout" in formatted


def test_empty_observations_not_healthy():
    """r1 LOW-1 regression: zero observed symbols must NOT yield
    feed_ok=True even when connected (vacuous-healthy refusal)."""
    tracker = FeedStateTracker()
    sig = tracker.state(connected=True, now=BASE)
    assert sig["symbols_total"] == 0
    assert sig["feed_ok"] is False


def test_constants_align_with_clean_boundary():
    """Engine constants import from the shared predicate module (single
    source of truth, card 217e0657)."""
    from storage import market_duckdb_writer as w

    from scripts.rsi_v2.clean_boundary import (
        M5_BOUNDARY_SECONDS as CB_M5,
    )
    from scripts.rsi_v2.clean_boundary import (
        MAX_FRESHNESS_SECONDS,
        ON_SCHEDULE_TOLERANCE_SECONDS,
        REQUIRED_ON_SCHEDULE_CLOSES,
        SUSTAIN_MINUTES,
    )

    assert MAX_FRESHNESS_SECONDS == w.MAX_FRESHNESS_SECONDS == 330
    assert SUSTAIN_MINUTES == w.SUSTAIN_MINUTES == 30
    assert ON_SCHEDULE_TOLERANCE_SECONDS == w.ON_SCHEDULE_TOLERANCE_SECONDS == 30
    assert REQUIRED_ON_SCHEDULE_CLOSES == w.REQUIRED_ON_SCHEDULE_CLOSES == 2
    assert CB_M5 == w.M5_BOUNDARY_SECONDS == 300


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__]))
