"""Card 0afb8779 — wrong-side SL amend back-off (ladder + adapter).

Pins:
  (1) a wrong-side (price-side) amend refusal keeps pending_amend ARMED,
      records last_amend_refused_ts, and the ladder does NOT retry until
      the AMEND_REFUSED_BACKOFF_S timer elapses (stale feed) or a FRESH
      ref price crosses to the permitted side of the SL level;
  (2) the INFO 'amend armed, wrong-side refusal' logs at most once per
      back-off window;
  (3) non-price refusals keep the fail-loud behavior (exception
      propagates, no back-off state written);
  (4) restart idempotency: a restored pending_amend with a fresh refusal
      ts honors the back-off; an old ts retries;
  (5) BrokerSpotFeed.amend_sl_tp re-types the wire E_WRONG_SIDE envelope
      as WrongSideSLRefused (structured error_code — never message
      sniffing) while other errors keep the log+False contract.

No sleeps: injectable time_fn + tick_ts_fn drive both paths.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_PROJECT_ROOT / "src" / "forex_bot"))

from ctrader_broker.errors import (  # noqa: E402
    BrokerProtocolError,
    WrongSideSLRefused,
)
from forex_bot.adapters.ctrader.broker_feed_adapter import BrokerSpotFeed  # noqa: E402
from tests.unit.adapters.ctrader.test_broker_feed_close_seam import (  # noqa: E402
    _open_and_fill,
)
from forex_bot.adapters.ctrader.ladder import (  # noqa: E402
    AMEND_REFUSED_BACKOFF_S,
    LadderConfig,
    LadderController,
    LadderRung,
)

MSG = "wrong-side log window"


class _Clock:
    """Injectable wall clock + tick freshness (no sleeps)."""

    def __init__(self, now=1000.0, tick_ts=None):
        self.now = now
        self.tick_ts = tick_ts

    def time(self):
        return self.now

    def tick_timestamp(self):
        return self.tick_ts


def _config():
    return LadderConfig(
        name="t",
        rungs=(LadderRung(trigger_r=1.0, close_pct=0.5, sl_r=0.0),),
        far_tp_r=2.0,
    )


def _arm_pending_amend(clock, amender, side="long"):
    """Controller with pending_amend armed (rung fired + close confirmed)."""
    c = LadderController(
        _config(), lambda pid, vol, sym=None: True, amender,
        time_fn=clock.time, tick_ts_fn=clock.tick_timestamp,
    )
    c.register("1001", 100.0, 1.0, side, 1.0)
    if side == "long":
        fire = (101.0, 101.05)
        # SL target = entry (100.0); bid below it ⇒ wrong side for long.
        wrong = (99.95, 100.0)
        permitted = (100.05, 100.1)
    else:  # short: entry 100, sl 99 → rung1 SL = 99.0; ask above ⇒ wrong
        fire = (99.0, 99.05)
        wrong = (99.95, 100.05)
        permitted = (98.9, 98.95)
    orders = c.on_tick({"1001": fire})
    assert len(orders) == 1
    assert c.resolve_close("1001", None)["kind"] == "partial"
    sl_target = c.state("1001").pending_amend["sl"]
    return c, sl_target, wrong, permitted


def test_wrong_side_refusal_backs_off_until_timer():
    """Exactly one amender call per refusal window; retry after back-off."""
    clock = _Clock()
    calls = []

    def amender(pid, sl, tp):
        calls.append((pid, sl, tp))
        raise WrongSideSLRefused("wrong-side sl refused (side=long)")

    c, sl_target, wrong, _ = _arm_pending_amend(clock, amender)

    c.on_tick({"1001": wrong})
    assert len(calls) == 1
    ts = c.state("1001").pending_amend["last_amend_refused_ts"]
    assert ts == pytest.approx(clock.now)
    # Still armed (never cleared on refusal).
    assert c.state("1001").pending_amend is not None

    # Multiple ticks inside the back-off window: NO further retries.
    clock.now += 10.0
    c.on_tick({"1001": wrong})
    clock.now += 10.0
    c.on_tick({"1001": wrong})
    assert len(calls) == 1, "no retry until the back-off timer elapses"

    # Timer elapses (stale feed ⇒ timer path governs) → retry resumes.
    clock.now += AMEND_REFUSED_BACKOFF_S
    c.on_tick({"1001": wrong})
    assert len(calls) == 2
    # The refusal ts refreshed for the next window.
    assert c.state("1001").pending_amend["last_amend_refused_ts"] == pytest.approx(clock.now)


def test_backoff_info_logged_once_per_window(caplog):
    clock = _Clock()
    calls = []

    def amender(pid, sl, tp):
        calls.append(1)
        raise WrongSideSLRefused("wrong-side sl refused (side=long)")

    c, _, wrong, _ = _arm_pending_amend(clock, amender)
    with caplog.at_level(logging.INFO, logger="forex_bot.adapters.ctrader.ladder"):
        c.on_tick({"1001": wrong})   # refusal → INFO once
        clock.now += 1.0
        c.on_tick({"1001": wrong})   # holding (debug only)
        clock.now += 1.0
        c.on_tick({"1001": wrong})   # holding (debug only)
    infos = [r for r in caplog.records
             if r.levelno == logging.INFO and "wrong-side refusal" in r.message]
    assert len(infos) == 1, "exactly one INFO per back-off window"
    assert "amend armed, wrong-side refusal — holding until price permits" \
        in infos[0].message
    assert len(calls) == 1


def test_fresh_ref_crossing_fires_amend_immediately():
    """A FRESH tick on the permitted side retries even inside the window."""
    clock = _Clock()
    calls = []

    def amender(pid, sl, tp):
        calls.append(sl)
        raise WrongSideSLRefused("wrong-side sl refused (side=long)")

    c, sl_target, wrong, permitted = _arm_pending_amend(clock, amender)
    amend_sl_r = c.state("1001").pending_amend["sl_r"]
    clock.tick_ts = clock.now  # fresh tick
    c.on_tick({"1001": wrong})          # refused, back-off armed
    assert len(calls) == 1

    # Second call succeeds (price now permits) — success path unchanged.
    def succeed(pid, sl, tp):
        calls.append(sl)
        return True
    c._sl_amender = succeed

    clock.now += 5.0
    clock.tick_ts = clock.now           # fresh
    # Price crossed to the permitted side (bid >= sl for long).
    c.on_tick({"1001": permitted})
    assert len(calls) == 2
    assert c.state("1001").pending_amend is None  # success path unchanged
    assert c.state("1001").sl_r == amend_sl_r


def test_stale_tick_does_not_authorize_permitted_side():
    """A stale tick price must NOT unlock the retry — timer governs."""
    clock = _Clock()
    calls = []

    def amender(pid, sl, tp):
        calls.append(sl)
        raise WrongSideSLRefused("wrong-side sl refused (side=long)")

    c, _, wrong, permitted = _arm_pending_amend(clock, amender)
    clock.tick_ts = clock.now
    c.on_tick({"1001": wrong})
    assert len(calls) == 1

    clock.now += 5.0
    clock.tick_ts = clock.now - 30.0    # STALE (> AMEND_REFUSED_TICK_FRESH_S)
    c.on_tick({"1001": permitted})      # price permits but tick is stale
    assert len(calls) == 1, "stale feed falls back to the timer"


def test_non_price_refusal_fails_loud():
    """Non-price refusals keep current fail-loud behavior; no back-off."""
    clock = _Clock()
    calls = []

    def amender(pid, sl, tp):
        calls.append(1)
        raise RuntimeError("session exploded")

    c, _, wrong, _ = _arm_pending_amend(clock, amender)
    with pytest.raises(RuntimeError):
        c.on_tick({"1001": wrong})
    assert len(calls) == 1
    pending = c.state("1001").pending_amend
    assert pending is not None
    assert "last_amend_refused_ts" not in pending, \
        "non-price refusal must not arm the back-off"


# ── restart idempotency ───────────────────────────────────────────────────


def _restore_with_pending_amend(clock, refused_ts, amender, side="long"):
    """Build → snapshot → restore a ladder whose pending_amend carries a
    persisted refusal timestamp (as a restart would)."""
    builder_clock = _Clock()
    c = LadderController(
        _config(), lambda pid, vol, sym=None: True, lambda *a: False,
        time_fn=builder_clock.time,
    )
    c.register("1001", 100.0, 1.0, side, 1.0)
    fire = (101.0, 101.05) if side == "long" else (99.0, 99.05)
    assert len(c.on_tick({"1001": fire})) == 1
    assert c.resolve_close("1001", None)["kind"] == "partial"
    c.on_tick({"1001": fire})  # amender False → amend stays armed
    snaps = c.snapshot()

    def real_amender(pid, sl, tp):
        amender_calls.append(1)
        raise WrongSideSLRefused("wrong-side sl refused")

    amender_calls: list = []
    c2 = LadderController(
        _config(), lambda pid, vol, sym=None: True, real_amender,
        time_fn=clock.time, tick_ts_fn=clock.tick_timestamp,
    )
    c2.restore(snaps)
    pending = c2.state("1001").pending_amend
    assert pending is not None, "precondition: amend restored armed"
    pending["last_amend_refused_ts"] = refused_ts
    return c2, amender_calls


def test_restart_fresh_refusal_ts_honors_backoff():
    clock = _Clock()
    c, calls = _restore_with_pending_amend(clock, refused_ts=clock.now, amender=None)
    assert calls == [], "restored fresh refusal ts must not retry immediately"
    clock.now += AMEND_REFUSED_BACKOFF_S
    c.on_tick({"1001": (99.95, 100.0)})
    assert len(calls) == 1, "retry resumes once the back-off elapses"


def test_restart_old_refusal_ts_retries():
    clock = _Clock()
    c, calls = _restore_with_pending_amend(
        clock, refused_ts=clock.now - 3600.0, amender=None)
    c.on_tick({"1001": (99.95, 100.0)})
    assert len(calls) == 1, "old refusal ts is outside the back-off window"


# ── adapter classification ────────────────────────────────────────────────


def _feed_with_wire(error_code, message):
    feed = BrokerSpotFeed(
        symbols=["EURUSD"], account_id=42,
        client_factory=lambda **_kw: MagicMock(),
    )
    feed._client = MagicMock()
    if error_code is None:
        feed._client.request.return_value = {"status": "submitted"}
    else:
        feed._client.request.side_effect = BrokerProtocolError(
            message, error_code=error_code)
    # Fresh local tick so the protective-side gate resolves ref_price.
    feed.get_tick = lambda _sym: SimpleNamespace(bid=160.808, ask=160.810)
    return feed


def test_adapter_retypes_wire_wrong_side(monkeypatch):
    feed = _feed_with_wire(
        "E_WRONG_SIDE", "wrong-side sl refused for position 308275571 "
        "(side=sell, sl=160.7855, ref_price=160.808)")
    with pytest.raises(WrongSideSLRefused):
        feed.amend_sl_tp(308275571, 160.7855, 162.0,
                         symbol="EURUSD", direction="short")


def test_adapter_other_wire_error_stays_fail_loud_false(caplog):
    feed = _feed_with_wire("E_PROTOCOL", "some other broker refusal")
    with caplog.at_level(logging.ERROR, logger="forex_bot.adapters.ctrader.broker_feed_adapter"):
        ok = feed.amend_sl_tp(1, 160.7855, 162.0,
                              symbol="EURUSD", direction="short")
    assert ok is False, "non-price refusals keep the log+False contract"


def test_adapter_ok_verdict_unchanged():
    feed = _feed_with_wire(None, "")
    assert feed.amend_sl_tp(1, 160.0, 162.0,
                            symbol="EURUSD", direction="short") is True


# ── engine wiring (card 0afb8779 r2 Rin MEDIUM regression) ────────────────
#
# The typed WrongSideSLRefused must survive the ENGINE's _sl_amender
# wrapper and reach ladder.py's back-off branch through the PRODUCTION
# wiring (engine closure → BrokerSpotFeed.amend_sl_tp → ladder). The
# unit tests above wire the amender directly and would pass even if the
# engine wrapper swallowed the exception — this test must not.


def test_engine_wrapper_lets_wrong_side_refusal_arm_ladder_backoff(
    tmp_path, monkeypatch
):
    """End-to-end through ForwardTestEngine._setup_ladder's _sl_amender
    closure: a wire E_WRONG_SIDE refusal raises out of the adapter, is
    NOT swallowed by the engine wrapper, and arms the ladder back-off."""
    from types import SimpleNamespace as _NS  # noqa: F401  (parity w/ above)

    from ctrader_broker.errors import BrokerProtocolError as _BPE
    from tests.unit.adapters.ctrader.test_broker_feed_close_seam import (
        _build_live_engine,
    )

    engine, feed, _closes = _build_live_engine(tmp_path, monkeypatch)
    engine._config.ladder_variant = "L1"
    engine._setup_ladder()
    ctl = engine._ladder
    assert ctl is not None

    # Managed position through the REAL feed registration path.
    position_id = 308275571
    entry = 100.0
    _open_and_fill(feed, position_id=position_id, fill_price=entry)
    ctl.register(str(position_id), entry, 1.0, "long", 1.0)

    # Broker refuses SL amends with the structured E_WRONG_SIDE envelope;
    # everything else (nothing else here) passes through.
    real_request = feed._client.request

    def wrong_side_request(method, params=None, **kw):
        if method == "amend-position":
            raise _BPE(
                "wrong-side sl refused for position "
                f"{position_id} (side=long, sl={params.get('sl')}, "
                "ref_price=99.95)",
                error_code="E_WRONG_SIDE",
            )
        if method == "close-position":
            return {"status": "submitted"}
        return real_request(method, params, **kw)

    feed._client.request = wrong_side_request
    # Fresh local tick so the adapter's protective-side gate resolves;
    # volume truth reports the full remaining volume (the fake close is
    # accepted but never filled — resolve_close classifies it partial).
    feed.get_tick = lambda _sym: _NS(bid=99.95, ask=100.0)
    feed.reconcile_positions = lambda timeout_s=30.0: [
        {"position_id": position_id, "symbol": "EURUSD", "volume": 1.0},
    ]

    # Rung fires → partial close → pending_amend armed (SL → entry).
    orders = ctl.on_tick({str(position_id): (101.0, 101.05)})
    assert len(orders) == 1
    assert ctl.resolve_close(str(position_id), None)["kind"] == "partial"
    sl_target = ctl.state(str(position_id)).pending_amend["sl"]
    assert sl_target == pytest.approx(entry)

    # Wrong-side tick: the engine wrapper must NOT swallow — the ladder
    # sees WrongSideSLRefused and arms the back-off.
    ctl.on_tick({str(position_id): (99.95, 100.0)})
    pending = ctl.state(str(position_id)).pending_amend
    assert pending is not None, "amend must stay armed after refusal"
    assert "last_amend_refused_ts" in pending, (
        "wrong-side refusal did not reach the ladder back-off branch — "
        "the engine wrapper swallowed the typed exception"
    )
