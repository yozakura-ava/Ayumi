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


def test_refusal_backs_off_until_timer():
    """Card df80b01b rebase: a refusal (typed, at a permitted-side price —
    e.g. a stale-price race) keeps exactly one amender call per window;
    WRONG-side ticks are held by the pre-send gate and never send; the
    retry resumes only on a permitted-side price after the back-off."""
    clock = _Clock()
    calls = []

    def amender(pid, sl, tp):
        calls.append((pid, sl, tp))
        raise WrongSideSLRefused("wrong-side sl refused (side=long)")

    c, sl_target, wrong, permitted = _arm_pending_amend(clock, amender)

    c.on_tick({"1001": permitted})
    assert len(calls) == 1
    ts = c.state("1001").pending_amend["last_amend_refused_ts"]
    assert ts == pytest.approx(clock.now)
    # Still armed (never cleared on refusal).
    assert c.state("1001").pending_amend is not None

    # Multiple ticks inside the back-off window: NO further retries
    # (wrong-side: the df80b01b gate holds; no send at all).
    clock.now += 10.0
    c.on_tick({"1001": wrong})
    clock.now += 10.0
    c.on_tick({"1001": wrong})
    assert len(calls) == 1, "no retry until the back-off timer elapses"

    # Card df80b01b: timer elapsed but the price is STILL on the wrong
    # side — the gate holds; a known-refused amend is never sent.
    clock.now += AMEND_REFUSED_BACKOFF_S
    c.on_tick({"1001": wrong})
    assert len(calls) == 1

    # Timer elapses AND price permits → retry resumes; ts refreshed.
    clock.now += AMEND_REFUSED_BACKOFF_S
    c.on_tick({"1001": permitted})
    assert len(calls) == 2
    assert c.state("1001").pending_amend["last_amend_refused_ts"] == pytest.approx(clock.now)


def test_backoff_info_logged_once_per_window(caplog):
    clock = _Clock()
    calls = []

    def amender(pid, sl, tp):
        calls.append(1)
        raise WrongSideSLRefused("wrong-side sl refused (side=long)")

    c, _, wrong, permitted = _arm_pending_amend(clock, amender)
    with caplog.at_level(logging.INFO, logger="forex_bot.adapters.ctrader.ladder"):
        c.on_tick({"1001": permitted})  # gate passes; typed refusal → INFO once
        clock.now += 1.0
        c.on_tick({"1001": wrong})      # gate holds (debug only, no send)
        clock.now += 1.0
        c.on_tick({"1001": wrong})      # gate holds (debug only, no send)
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
    c.on_tick({"1001": permitted})      # gate passes; refused, back-off armed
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
    c.on_tick({"1001": permitted})      # gate passes; typed refusal
    assert len(calls) == 1

    clock.now += 5.0
    clock.tick_ts = clock.now - 30.0    # STALE (> AMEND_REFUSED_TICK_FRESH_S)
    # Card df80b01b: the pre-send gate holds a WRONG-side price regardless
    # of tick freshness — a known-refused amend is never sent.
    c.on_tick({"1001": wrong})
    assert len(calls) == 1, "gate holds the wrong-side amend (stale or not)"


def test_non_price_refusal_fails_loud():
    """Non-price refusals keep current fail-loud behavior; no back-off."""
    clock = _Clock()
    calls = []

    def amender(pid, sl, tp):
        calls.append(1)
        raise RuntimeError("session exploded")

    c, _, wrong, permitted = _arm_pending_amend(clock, amender)
    with pytest.raises(RuntimeError):
        c.on_tick({"1001": permitted})  # gate passes; non-price refusal fails loud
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
    c.on_tick({"1001": (100.05, 100.1)})  # permitted side → gate passes
    assert len(calls) == 1, "retry resumes once the back-off elapses"


def test_restart_old_refusal_ts_retries():
    clock = _Clock()
    c, calls = _restore_with_pending_amend(
        clock, refused_ts=clock.now - 3600.0, amender=None)
    c.on_tick({"1001": (100.05, 100.1)})  # permitted side → gate passes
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


def test_adapter_retypes_free_text_wrong_side_no_error_code():
    """Card df80b01b: the broker SERVICE's refusal crosses IPC as a
    free-text BrokerProtocolError with NO E_WRONG_SIDE error_code — the
    exact live 2026-12-04 storm shape. It must re-type to
    WrongSideSLRefused so the ladder back-off engages."""
    feed = _feed_with_wire(
        "E_PROTOCOL",  # live shape: default/untyped error_code
        "wrong-side sl refused for position 308349595 (side=sell, "
        "sl=160.9125, ref_price=161.029) — placing it would move "
        "protection to the LOSING side; fail-closed, NOTHING sent "
        "(card 51f6e373)")
    with pytest.raises(WrongSideSLRefused):
        feed.amend_sl_tp(308349595, 160.9125, 160.5,
                         symbol="EURUSD", direction="short")


def test_adapter_free_text_non_price_stays_error_false(caplog):
    """A free-text error that is NOT a protective-side refusal keeps the
    fail-loud ERROR + False contract (no over-matching)."""
    feed = _feed_with_wire(
        "E_PROTOCOL",
        "wrong-side of the moon refused — protection unclear")
    with caplog.at_level(logging.ERROR, logger="forex_bot.adapters.ctrader.broker_feed_adapter"):
        ok = feed.amend_sl_tp(1, 160.7855, 162.0,
                              symbol="EURUSD", direction="short")
    assert ok is False
    assert any(r.levelno == logging.ERROR for r in caplog.records)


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
    # Fresh local tick ON THE PERMITTED SIDE so the adapter send goes out
    # (df80b01b: a wrong-side price is gated pre-send and the wire path
    # would never be exercised); the broker still refuses E_WRONG_SIDE.
    feed.get_tick = lambda _sym: _NS(bid=100.05, ask=100.1)
    feed.reconcile_positions = lambda timeout_s=30.0: [
        {"position_id": position_id, "symbol": "EURUSD", "volume": 1.0},
    ]

    # Rung fires → partial close → pending_amend armed (SL → entry).
    orders = ctl.on_tick({str(position_id): (101.0, 101.05)})
    assert len(orders) == 1
    assert ctl.resolve_close(str(position_id), None)["kind"] == "partial"
    sl_target = ctl.state(str(position_id)).pending_amend["sl"]
    assert sl_target == pytest.approx(entry)

    # Permitted-side tick: the gate passes, the wire E_WRONG_SIDE refusal
    # crosses, the engine wrapper must NOT swallow — the ladder sees
    # WrongSideSLRefused and arms the back-off.
    ctl.on_tick({str(position_id): (100.05, 100.1)})
    pending = ctl.state(str(position_id)).pending_amend
    assert pending is not None, "amend must stay armed after refusal"
    assert "last_amend_refused_ts" in pending, (
        "wrong-side refusal did not reach the ladder back-off branch — "
        "the engine wrapper swallowed the typed exception"
    )
