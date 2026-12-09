"""Card d23d3180 — slice-close symbol passthrough tests.

Pins: (1) the position symbol ARRIVES AT IPC PARAMS through
``BrokerSpotFeed.close_position`` (captured client.send_order params);
(2) old-schema ladder snapshots (no 'symbol' key) restore with symbol=None
and the executor resolves via ONE read-only positions() lookup, failing
closed loud when still unknown; (3) rung fire end-to-end carries the
symbol; (4) stale-pending clearance (bounded age-out + reconcile-volume
confirmation) preserves pending_slice semantics; (5) the 'slice close
FAILED' CRITICAL is rate-limited per (position, rung).
"""

from __future__ import annotations

import sys
import threading
import time
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT / "src" / "forex_bot"))

from adapters.ctrader.broker_feed_adapter import BrokerSpotFeed  # noqa: E402
from adapters.ctrader.forward_test_engine import ForwardTestEngine  # noqa: E402
from adapters.ctrader.ladder import (  # noqa: E402
    L2_DEFAULT_CONFIG,
    LadderController,
    LADDER_PENDING_SLICE_TIMEOUT_S,
)


# ── helpers ────────────────────────────────────────────────────────────────


def _make_feed(account_id=42) -> BrokerSpotFeed:
    feed = BrokerSpotFeed(
        symbols=["EURUSD"],
        account_id=account_id,
        client_factory=lambda **_kw: MagicMock(),
    )
    feed._client = MagicMock()
    feed._client.send_order.return_value = {"order_id": 99, "error_code": None}
    return feed


class _FakeFeed:
    """Minimal broker-surface double for the engine slice closer."""

    def __init__(self, positions_rows=None):
        self.calls: list[dict] = []
        self.positions_rows = positions_rows or []

    def close_position(self, position_id, volume, symbol=None):
        self.calls.append(
            {"position_id": position_id, "volume": volume, "symbol": symbol}
        )
        return True

    def reconcile_positions(self):
        return self.positions_rows


def _make_engine(tmp_path, fake_feed, *, executors=True):
    """Engine instance built WITHOUT __init__ — only what _setup_ladder
    and the ladder state path touch."""
    eng = ForwardTestEngine.__new__(ForwardTestEngine)
    eng._config = types.SimpleNamespace(
        ladder_variant="L2",
        ladder_rungs=None,
        ladder_far_tp_r=None,
        ladder_executors_enabled=executors,
        ladder_state_path=str(tmp_path / "ladder_state.json"),
    )
    eng._market_feed = fake_feed
    return eng


def _rung_ready_controller(tmp_path, feed_rows=None, *, symbol="EURUSD"):
    """Engine + controller with a registered position at rung-ready
    geometry (entry 2000, risk 10, L2 rung1 fires at bid >= 2005)."""
    fake_feed = _FakeFeed(feed_rows)
    eng = _make_engine(tmp_path, fake_feed)
    eng._setup_ladder()
    controller = eng._ladder
    controller.register(
        "777", 2000.0, 10.0, "long", 1.0, symbol=symbol
    )
    return eng, controller, fake_feed


# ── 1. symbol arrives at IPC params ───────────────────────────────────────


def test_close_position_symbol_reaches_ipc_params():
    feed = _make_feed()
    assert feed.close_position(12345, 0.5, symbol="EURUSD") is True
    args, kwargs = feed._client.send_order.call_args
    params = args[0] if args else kwargs["params"]
    assert params["symbol"] == "EURUSD"
    assert params["action"] == "close"
    assert params["position_id"] == 12345


def test_close_position_without_symbol_omits_param():
    feed = _make_feed()
    feed.close_position(12345, 0.5)
    params = feed._client.send_order.call_args[0][0]
    assert "symbol" not in params  # strict legacy path unchanged


# ── 2. snapshot / restore compat ──────────────────────────────────────────


def test_register_snapshot_restore_roundtrip_symbol():
    c = LadderController(L2_DEFAULT_CONFIG, None, None)
    c.register("777", 2000.0, 10.0, "long", 1.0, symbol="XAUUSD")
    snap = c.snapshot()
    assert snap[0]["symbol"] == "XAUUSD"

    c2 = LadderController(L2_DEFAULT_CONFIG, None, None)
    assert c2.restore(snap) == 1
    assert c2.state("777").symbol == "XAUUSD"


def test_old_schema_snapshot_restores_symbol_none():
    """Old ladder_state.json rows carry no 'symbol' key — must restore."""
    old_snap = [{
        "position_id": "777",
        "entry_price": 2000.0,
        "risk_dist": 10.0,
        "side": "long",
        "original_volume": 1.0,
        "remaining_volume": 1.0,
        "rungs_fired": [],
        "sl_r": None,
        "carried_pct": 0.0,
        "rung_actions": [],
        "pending_slice": None,
        "pending_amend": None,
    }]
    c = LadderController(L2_DEFAULT_CONFIG, None, None)
    assert c.restore(old_snap) == 1
    assert c.state("777").symbol is None


# ── 3. end-to-end rung fire carries symbol ────────────────────────────────


def test_rung_fire_slice_carries_symbol(tmp_path):
    eng, _controller, fake_feed = _rung_ready_controller(tmp_path)
    fired = eng._ladder.on_tick({"777": (2005.0, 2005.2)})
    assert len(fired) == 1
    assert fake_feed.calls[0]["symbol"] == "EURUSD"
    # pending_slice semantics preserved
    st = eng._ladder.state("777")
    assert st.pending_slice is not None
    assert st.pending_slice["rung_index"] == 0
    assert st.remaining_volume == 1.0  # untouched until confirm
    # resolve_close confirms and preserves old semantics
    verdict = eng._ladder.resolve_close("777", None)
    assert verdict["kind"] == "partial"
    st = eng._ladder.state("777")
    assert st.pending_slice is None
    assert st.remaining_volume == pytest.approx(0.5)
    assert st.pending_amend is not None


def test_rung_fire_symbol_none_resolves_via_one_lookup(tmp_path):
    rows = [{"position_id": 777, "symbol": "EURUSD", "volume": 1.0}]
    eng, _controller, fake_feed = _rung_ready_controller(tmp_path, rows, symbol=None)
    fired = eng._ladder.on_tick({"777": (2005.0, 2005.2)})
    assert len(fired) == 1
    assert fake_feed.calls[0]["symbol"] == "EURUSD"


def test_symbol_unknown_after_lookup_fails_closed_loud(tmp_path, caplog):
    eng, _controller, fake_feed = _rung_ready_controller(
        tmp_path, feed_rows=[], symbol=None
    )
    import logging

    with caplog.at_level(logging.CRITICAL, logger="adapters.ctrader.forward_test_engine"):
        fired = eng._ladder.on_tick({"777": (2005.0, 2005.2)})
    assert len(fired) == 1  # attempted, not confirmed
    assert fake_feed.calls == []  # close_position NEVER called without symbol
    assert any(
        "symbol UNKNOWN" in rec.message and rec.levelno == logging.CRITICAL
        for rec in caplog.records
    )
    # state untouched — retry flow intact
    st = eng._ladder.state("777")
    assert st.pending_slice is None
    assert st.rungs_fired == set()


# ── 4. stale pending_slice clearance ─────────────────────────────────────


def test_pending_slice_age_out_needs_verification_no_resend(tmp_path, caplog):
    """Card 68254338 (Phase 5a): the 300s age-out NEVER authorizes a
    re-send — it flips the leg to needs_verification and stays pending
    (fail-closed, no second slice)."""
    eng, controller, fake_feed = _rung_ready_controller(tmp_path)
    eng._ladder.on_tick({"777": (2005.0, 2005.2)})
    st = controller.state("777")
    st.pending_slice["sent_ts"] = time.time() - LADDER_PENDING_SLICE_TIMEOUT_S - 5
    import logging

    with caplog.at_level(logging.CRITICAL, logger="adapters.ctrader.ladder"):
        out = controller.on_tick({"777": (2005.0, 2005.2)})
    # needs_verification logged loudly; NO re-send, pending leg kept.
    assert any("needs_verification" in r.message for r in caplog.records)
    assert len(fake_feed.calls) == 1  # exactly one slice ever sent
    st = controller.state("777")
    assert st.pending_slice is not None  # stays pending — no re-send
    assert 0 not in st.rungs_fired
    assert out == []


def test_pending_slice_without_sent_ts_stays_blocked(tmp_path):
    """Old-schema pending leg (no sent_ts) keeps the double-close guard."""
    eng, controller, fake_feed = _rung_ready_controller(tmp_path)
    eng._ladder.on_tick({"777": (2005.0, 2005.2)})
    st = controller.state("777")
    st.pending_slice.pop("sent_ts")
    out = controller.on_tick({"777": (2005.0, 2005.2)})
    assert out == []
    assert st.pending_slice is not None
    assert len(fake_feed.calls) == 1


def test_reconcile_confirms_slice_when_volume_shows_it_gone(tmp_path):
    eng, controller, _fake = _rung_ready_controller(tmp_path)
    eng._ladder.on_tick({"777": (2005.0, 2005.2)})
    st = controller.state("777")
    pending_vol = st.pending_slice["volume"]
    assert st.pending_amend is None
    # broker live volume already reflects the slice leaving
    controller.reconcile_volumes({"777": 1.0 - pending_vol})
    assert st.pending_slice is None
    assert 0 in st.rungs_fired
    assert st.pending_amend is not None
    assert st.remaining_volume == pytest.approx(1.0 - pending_vol)
    # amend retry path drives on the next tick
    amend_sent = []
    controller._sl_amender = lambda pid, sl, tp: amend_sent.append((pid, sl, tp)) or True
    controller.on_tick({"777": (2005.0, 2005.2)})
    assert amend_sent


# ── 5. CRITICAL rate-limit ────────────────────────────────────────────────


def test_slice_send_failed_critical_rate_limited(tmp_path, caplog):
    eng, controller, _fake = _rung_ready_controller(tmp_path, feed_rows=[], symbol=None)
    import logging

    with caplog.at_level(logging.CRITICAL, logger="adapters.ctrader.ladder"):
        for _ in range(5):
            controller.on_tick({"777": (2005.0, 2005.2)})
    criticals = [
        r for r in caplog.records
        if r.levelno == logging.CRITICAL and r.name == "adapters.ctrader.ladder"
    ]
    assert len(criticals) == 1  # 5 retries → exactly one CRITICAL burst


# ── card c25adf0c: ladder SL amend live path (rehydrated pids) ────────────


class _RecordingLock:
    """Wraps a real lock; records acquire/release so tests can prove the
    seed happens under the feed lock (not _amend_lock)."""

    def __init__(self):
        self._lock = threading.Lock()
        self.events: list[str] = []

    def __enter__(self):
        self._lock.acquire()
        self.events.append("enter")
        return self

    def __exit__(self, *exc):
        self._lock.release()
        self.events.append("exit")
        return False


class _AmendFeed(_FakeFeed):
    """_FakeFeed + an amend_sl_tp surface for the engine's _sl_amender."""

    def __init__(self, positions_rows=None, tracked=None):
        super().__init__(positions_rows)
        self.amend_calls: list[tuple] = []
        self.reconcile_count = 0
        self._tracked_positions = tracked  # None → getattr miss in the amender

    def amend_sl_tp(self, position_id, sl, tp, symbol=None, direction=None):
        self.amend_calls.append(
            (str(position_id), float(sl), float(tp), symbol, direction)
        )
        return True

    def reconcile_positions(self):
        self.reconcile_count += 1
        return self.positions_rows


def _amend_engine(tmp_path, feed):
    eng = _make_engine(tmp_path, feed)
    eng._setup_ladder()
    return eng


def test_amend_rehydrated_pid_reaches_ipc_with_resolved_symbol(tmp_path):
    """Amend-side twin of test_rung_fire_symbol_none_resolves_via_one_lookup:
    a rehydrated pid (no order event, no tracked entry) still reaches IPC
    with the symbol resolved via ONE reconcile lookup."""
    feed = _AmendFeed(
        positions_rows=[
            {"position_id": 777, "symbol": "EURUSD", "direction": "long"}
        ]
    )
    eng = _amend_engine(tmp_path, feed)
    assert eng._ladder_amend_executor("777", 2000.0, 2100.0) is True
    assert feed.amend_calls == [("777", 2000.0, 2100.0, "EURUSD", "long")]
    assert feed.reconcile_count == 1  # exactly ONE lookup


def test_amend_known_tracked_pid_skips_reconcile_lookup(tmp_path):
    """When the feed already tracks the pid, the amender must NOT burn a
    reconcile IPC — it uses the tracked symbol/direction."""
    feed = _AmendFeed(
        positions_rows=[{"position_id": 777, "symbol": "WRONG", "direction": "x"}],
        tracked={777: {"symbol": "XAUUSD", "direction": "long"}},
    )
    eng = _amend_engine(tmp_path, feed)
    assert eng._ladder_amend_executor("777", 2000.0, 2100.0) is True
    assert feed.reconcile_count == 0
    assert feed.amend_calls == [("777", 2000.0, 2100.0, "XAUUSD", "long")]


def test_amend_lookup_empty_fails_closed_loud(tmp_path, caplog):
    import logging

    feed = _AmendFeed(positions_rows=[])
    eng = _amend_engine(tmp_path, feed)
    with caplog.at_level(logging.CRITICAL, logger="adapters.ctrader.forward_test_engine"):
        assert eng._ladder_amend_executor("777", 2000.0, 2100.0) is False
    assert feed.amend_calls == [], "no amend IPC without a resolved symbol"
    assert any(
        "symbol UNKNOWN" in r.message and r.levelno == logging.CRITICAL
        for r in caplog.records
    )


def test_amend_placeholder_row_symbol_fails_closed(tmp_path, caplog):
    import logging

    feed = _AmendFeed(
        positions_rows=[{"position_id": 777, "symbol": "4", "direction": "long"}]
    )
    eng = _amend_engine(tmp_path, feed)
    with caplog.at_level(logging.CRITICAL, logger="adapters.ctrader.forward_test_engine"):
        assert eng._ladder_amend_executor("777", 2000.0, 2100.0) is False
    assert feed.amend_calls == []
    assert any("symbol UNKNOWN" in r.message for r in caplog.records)


def test_amend_reconcile_failure_fails_closed(tmp_path, caplog):
    import logging

    feed = _AmendFeed(positions_rows=[{"position_id": 777, "symbol": "EURUSD"}])

    def _boom():
        raise RuntimeError("reconcile IPC down")

    feed.reconcile_positions = _boom
    eng = _amend_engine(tmp_path, feed)
    with caplog.at_level(logging.ERROR, logger="adapters.ctrader.forward_test_engine"):
        assert eng._ladder_amend_executor("777", 2000.0, 2100.0) is False
    assert feed.amend_calls == []
    assert any("symbol lookup failed" in r.message for r in caplog.records)


# ── card c25adf0c: BrokerSpotFeed.amend_sl_tp seeding surface ─────────────


def test_amend_sl_tp_symbol_kwarg_seeds_tracked_and_reaches_ipc():
    import logging

    feed = _make_feed()
    feed._client.request.return_value = {"status": "submitted", "error_code": None}
    feed.get_tick = lambda name: types.SimpleNamespace(bid=2000.0, ask=2000.5)
    lock = _RecordingLock()
    feed._lock = lock
    ok = feed.amend_sl_tp(
        12345, 2000.0, 2100.0,
        symbol="EURUSD", direction="long", symbol_id=99,
    )
    assert ok is True
    args, kwargs = feed._client.request.call_args
    assert args[0] == "amend-position"
    params = args[1]
    assert params["position_id"] == 12345
    assert params["ref_price"] == pytest.approx(2000.0)  # bid — long
    assert params["sl"] == pytest.approx(2000.0)
    assert params["tp"] == pytest.approx(2100.0)
    assert kwargs.get("timeout_s") == 25.0
    # seeded under the feed lock
    seeded = feed._tracked_positions[12345]
    assert seeded["symbol"] == "EURUSD"
    assert seeded["direction"] == "long"
    assert seeded["order_id"] == "amend-seed-12345"
    assert seeded["opened_monotonic"] <= time.monotonic() - 100.0
    assert "enter" in lock.events, "seed must acquire self._lock"


def test_amend_sl_tp_rehydrated_short_first_amend_ref_price_uses_ask():
    """MEDIUM-1 rework: the first amend of a rehydrated SHORT (seeded via
    the symbol/direction kwargs in this same call) must use the provided
    direction for ref-price side selection — ask, not bid off a stale
    empty tracked dict."""
    feed = _make_feed()
    feed._client.request.return_value = {"status": "submitted", "error_code": None}
    feed.get_tick = lambda name: types.SimpleNamespace(bid=2000.0, ask=2001.0)
    ok = feed.amend_sl_tp(
        12345, 2002.0, 1900.0,
        symbol="EURUSD", direction="short", symbol_id=99,
    )
    assert ok is True
    args, _ = feed._client.request.call_args
    params = args[1]
    assert params["position_id"] == 12345
    assert params["ref_price"] == pytest.approx(2001.0)  # ask — short
    # seeded for later amends
    assert feed._tracked_positions[12345]["symbol"] == "EURUSD"
    assert feed._tracked_positions[12345]["direction"] == "short"


def test_amend_sl_tp_placeholder_symbol_never_seeded():
    feed = _make_feed()
    feed._client.request.return_value = {"status": "submitted", "error_code": None}
    feed.get_tick = lambda name: types.SimpleNamespace(bid=2000.0, ask=2000.5)
    for placeholder in ("4", "SYMBOL_4", ""):
        assert feed.amend_sl_tp(12345, 2000.0, 2100.0, symbol=placeholder) is False
    assert 12345 not in feed._tracked_positions
    assert feed._client.request.call_count == 0, "no wire send on placeholder"


def test_amend_sl_tp_no_symbol_kwarg_keeps_fail_closed_refusal(caplog):
    import logging

    feed = _make_feed()
    feed.get_tick = lambda name: types.SimpleNamespace(bid=2000.0, ask=2000.5)
    with caplog.at_level(logging.ERROR, logger="adapters.ctrader.broker_feed_adapter"):
        assert feed.amend_sl_tp(12345, 2000.0, 2100.0) is False
    assert feed._client.request.call_count == 0
    assert any("no ref price" in r.message for r in caplog.records)


def test_amend_sl_tp_symbol_id_kwarg_accepted_alone():
    """Existing callers (forward_test_engine :3235/:4136, position_monitor
    :485) forward symbol_id=... — accepted and ignored, no TypeError."""
    feed = _make_feed()
    feed._client.request.return_value = {"status": "submitted", "error_code": None}
    feed._tracked_positions[12345] = {
        "symbol": "EURUSD", "direction": "long",
        "opened_monotonic": time.monotonic() - 120.0,
    }
    feed.get_tick = lambda name: types.SimpleNamespace(bid=2000.0, ask=2000.5)
    assert feed.amend_sl_tp(12345, 2000.0, 2100.0, symbol_id=99) is True


# ── card c25adf0c: mid-restart re-track seam (unchanged, pinned) ──────────


def test_partial_close_setrack_seeds_symbol_mid_restart(tmp_path):
    """The partial-close re-track seam (forward_test_engine :5840-5858)
    still seeds _tracked_positions with the position's symbol — the
    mid-restart origin of the matrix."""
    eng, controller, _fake = _rung_ready_controller(tmp_path)
    fired = eng._ladder.on_tick({"777": (2005.0, 2005.2)})
    assert len(fired) == 1
    # swap in a REAL tracked surface (no order event this process run)
    real_feed = _make_feed()
    eng._market_feed = real_feed
    position = types.SimpleNamespace(
        position_id="777", volume=None, symbol="XAUUSD",
        entry_price=2000.0, closed_pnl=0.0, direction="long",
    )
    eng._on_position_closed(position)
    seeded = real_feed._tracked_positions.get(777)
    assert seeded is not None
    assert seeded["symbol"] == "XAUUSD"
    assert seeded["order_id"] == "ladder-partial-777"
    assert seeded["opened_monotonic"] <= time.monotonic() - 100.0


# ── card c25adf0c Rework 2: startup placeholder-symbol resolution ─────────

from adapters.ctrader.placeholder_symbol_resolver import (  # noqa: E402
    PlaceholderSymbolResolver,
    is_placeholder_symbol,
)


def _resolver_engine(tmp_path, feed, symbols):
    eng = _make_engine(tmp_path, feed)
    eng._config.symbols = list(symbols)
    eng._setup_ladder()
    return eng


def _real_feed_with_ipc(positions_row, deals_rows):
    """REAL BrokerSpotFeed + a captured fake IPC client: request() is
    dispatched per method and every call is recorded in ipc_calls."""
    feed = _make_feed()
    ipc_calls: list[tuple] = []

    def _ipc(method, params=None, **kw):
        ipc_calls.append((method, params))
        if method == "positions":
            return {"positions": [positions_row]}
        if method == "deals-history":
            return {
                "from_ms": 0, "to_ms": 0, "deals": deals_rows,
                "count": len(deals_rows), "has_more": False,
                "next_from_ms": None, "next_deal_id": None, "as_of": "",
            }
        if method == "amend-position":
            return {"status": "submitted", "error_code": None}
        raise AssertionError(f"unexpected IPC method {method}")

    feed._client.request.side_effect = _ipc
    # card c25adf0c iteration 5: the resolver prefers a typed
    # deals_history method when present — these tests pin the RAW
    # deals-history wire path (request()-only, R3 limit bounds), so
    # explicitly null the typed attr the MagicMock would auto-create.
    feed._client.deals_history = None
    return feed, ipc_calls


def _trendbar(symbol, ts, low, high, close):
    return {"symbol": symbol, "timeframe": "M1", "start_ts": ts, "end_ts": ts,
            "bars": [{"ts": ts, "open": low, "high": high, "low": low,
                      "close": close, "volume": 1}],
            "count": 1, "pages": 1, "as_of": ""}


def _deals_symbol_setup(feed, *, exec_price=155.0, symbol_ids=None):
    """Trendbar responses: USDJPY agrees with exec_price; EURUSD never.
    Deals row: pid 777, latest execution at now-120s."""
    exec_ms = int(time.time() * 1000) - 120_000
    exec_s = exec_ms // 1000
    symbol_ids = symbol_ids or {}
    deal = {
        "deal_id": 1, "order_id": 1, "position_id": 777, "volume": 100000,
        "filled_volume": 100000, "symbol_id": 4, "created_ms": exec_ms,
        "executed_ms": exec_ms, "last_update_ms": exec_ms,
        "execution_price": exec_price, "trade_side": "BUY",
        "deal_status": "DEAL_STATUS_FILLED", "margin_rate": 0.0,
        "commission": 0, "base_to_usd_conversion_rate": 1.0,
        "money_digits": 2, "close_position_detail": None,
    }
    if 777 in symbol_ids:
        deal = dict(deal, symbol_id=symbol_ids[777])
    feed._client.fetch_trendbars = MagicMock(
        side_effect=lambda sym, tf, s, e, **kw: (
            _trendbar(sym, exec_s - 60, 154.5, 155.3, 155.1)
            if sym == "USDJPY"
            else _trendbar(sym, exec_s - 60, 1.0800, 1.0900, 1.0850)
        )
    )
    return deal


def test_placeholder_row_resolved_via_deals_and_trendbars_reaches_amend(tmp_path):
    """Placeholder SYMBOL_4 row → deals-history + trendbars resolve
    USDJPY → the amend IPC carries ref_price from the USDJPY tick."""
    positions_row = {
        "position_id": "777", "symbol": "SYMBOL_4", "side": "BUY",
        "volume_lots": "1.0", "entry_price": "155.0", "sl": None,
        "tp": None, "open_time": None,
    }
    feed, ipc_calls = _real_feed_with_ipc(positions_row, [])
    deal = _deals_symbol_setup(feed)

    def _dispatch(method, params=None, **kw):
        ipc_calls.append((method, params))
        if method == "positions":
            return {"positions": [positions_row]}
        if method == "deals-history":
            return {"deals": [deal], "count": 1, "has_more": False,
                    "next_from_ms": None, "next_deal_id": None, "as_of": ""}
        if method == "amend-position":
            return {"status": "submitted", "error_code": None}
        raise AssertionError(method)

    feed._client.request.side_effect = _dispatch
    feed.get_tick = lambda name: types.SimpleNamespace(bid=155.0, ask=155.02)

    eng = _resolver_engine(tmp_path, feed, ["EURUSD", "USDJPY"])
    assert eng._ladder_amend_executor("777", 154.0, 157.0) is True

    amend_params = [
        p for m, p in ipc_calls if m == "amend-position"
    ]
    assert len(amend_params) == 1
    assert amend_params[0]["position_id"] == 777
    assert amend_params[0]["ref_price"] == pytest.approx(155.0)  # bid — long
    assert amend_params[0]["sl"] == pytest.approx(154.0)
    assert amend_params[0]["tp"] == pytest.approx(157.0)
    # the resolved symbol was seeded on the REAL feed for later amends
    assert feed._tracked_positions[777]["symbol"] == "USDJPY"
    assert feed._tracked_positions[777]["direction"] == "long"
    # exactly one deals-history page and one trendbar sweep per symbol
    assert sum(1 for m, _ in ipc_calls if m == "deals-history") == 1
    # card c25adf0c R3 hotfix: broker hard-validates deals-history limit in
    # 1..100 — every captured request must carry limit<=100 (R3 live smoke
    # caught limit=200 → BrokerProtocolError in production)
    for m, p in ipc_calls:
        if m == "deals-history":
            assert 1 <= p["limit"] <= 100, p
    assert feed._client.fetch_trendbars.call_count == 2


def test_ambiguous_trendbar_match_fails_closed_no_cache_no_amend(tmp_path, caplog):
    """Both configured symbols' bars agree → ambiguous: cache NOTHING,
    loud CRITICAL, no amend; retry after backoff burns no extra IPC."""
    import logging

    positions_row = {
        "position_id": "777", "symbol": "SYMBOL_4", "side": "BUY",
        "volume_lots": "1.0", "entry_price": "155.0", "sl": None,
        "tp": None, "open_time": None,
    }
    feed, ipc_calls = _real_feed_with_ipc(positions_row, [])
    deal = _deals_symbol_setup(feed)
    exec_s = (int(time.time() * 1000) - 120_000) // 1000
    # BOTH symbols now agree with the execution price → ambiguous
    feed._client.fetch_trendbars = MagicMock(
        side_effect=lambda sym, tf, s, e, **kw: _trendbar(
            sym, exec_s - 60, 154.5, 155.3, 155.1
        )
    )

    def _dispatch(method, params=None, **kw):
        ipc_calls.append((method, params))
        if method == "positions":
            return {"positions": [positions_row]}
        if method == "deals-history":
            return {"deals": [deal], "count": 1, "has_more": False,
                    "next_from_ms": None, "next_deal_id": None, "as_of": ""}
        if method == "amend-position":
            return {"status": "submitted", "error_code": None}
        raise AssertionError(method)

    feed._client.request.side_effect = _dispatch

    eng = _resolver_engine(tmp_path, feed, ["EURUSD", "USDJPY"])
    with caplog.at_level(
        logging.CRITICAL, logger="adapters.ctrader.placeholder_symbol_resolver"
    ):
        assert eng._ladder_amend_executor("777", 154.0, 157.0) is False
    assert any("AMBIGUOUS OR ZERO MATCH" in r.message for r in caplog.records)
    assert [m for m, _ in ipc_calls if m == "amend-position"] == []
    # nothing cached — and the retry (second attempt) hits the backoff,
    # so NO second deals-history call either (no tight loop)
    assert sum(1 for m, _ in ipc_calls if m == "deals-history") == 1
    assert eng._ladder_amend_executor("777", 154.0, 157.0) is False
    assert sum(1 for m, _ in ipc_calls if m == "deals-history") == 1


def test_symbol_id_flip_on_reconcile_invalidates_cache(tmp_path, caplog):
    """Cache says (pid, symbol_id=4, USDJPY); a later reconcile row shows
    symbol_id=7 → cached entry dropped (logged), re-resolution picks up
    the NEW pairing."""
    import logging

    positions_row = {
        "position_id": "777", "symbol": "SYMBOL_4", "side": "BUY",
        "volume_lots": "1.0", "entry_price": "155.0", "sl": None,
        "tp": None, "open_time": None, "symbol_id": 4,
    }
    feed, ipc_calls = _real_feed_with_ipc(positions_row, [])
    deal = _deals_symbol_setup(feed)
    current_symbol_id = [4]

    def _dispatch(method, params=None, **kw):
        ipc_calls.append((method, params))
        if method == "positions":
            row = dict(positions_row, symbol_id=current_symbol_id[0])
            return {"positions": [row]}
        if method == "deals-history":
            fresh = dict(deal, symbol_id=current_symbol_id[0])
            return {"deals": [fresh], "count": 1, "has_more": False,
                    "next_from_ms": None, "next_deal_id": None, "as_of": ""}
        if method == "amend-position":
            return {"status": "submitted", "error_code": None}
        raise AssertionError(method)

    feed._client.request.side_effect = _dispatch
    feed.get_tick = lambda name: types.SimpleNamespace(bid=155.0, ask=155.02)

    eng = _resolver_engine(tmp_path, feed, ["EURUSD", "USDJPY"])
    assert eng._ladder_amend_executor("777", 154.0, 157.0) is True

    # Broker flips the pid to symbol_id 7. The engine keeps its resolver
    # private, so validate the invalidation + re-resolution behavior on a
    # resolver built over the SAME captured IPC surface.
    current_symbol_id[0] = 7
    r = PlaceholderSymbolResolver(feed, ["EURUSD", "USDJPY"])
    with caplog.at_level(
        logging.WARNING, logger="adapters.ctrader.placeholder_symbol_resolver"
    ):
        assert r.resolve(777) == "USDJPY"
        assert r._cache[777]["symbol_id"] == 7
        # a LATER reconcile shows symbol_id 4 again (flip) → invalidated
        assert r.invalidate(777, observed_symbol_id=4) is True
    assert r.cached(777) == (None, None, False), "cache must be empty after flip"
    # re-resolve picks up the CURRENT pairing again
    current_symbol_id[0] = 4
    assert r.resolve(777) == "USDJPY"
    assert r._cache[777]["symbol_id"] == 4


def test_cached_path_one_deals_history_call_no_per_tick_repeats(tmp_path):
    """The cached path serves repeat amends with ZERO additional
    deals-history calls (one IPC page per pid per process)."""
    positions_row = {
        "position_id": "777", "symbol": "SYMBOL_4", "side": "BUY",
        "volume_lots": "1.0", "entry_price": "155.0", "sl": None,
        "tp": None, "open_time": None,
    }
    feed, ipc_calls = _real_feed_with_ipc(positions_row, [])
    deal = _deals_symbol_setup(feed)

    def _dispatch(method, params=None, **kw):
        ipc_calls.append((method, params))
        if method == "positions":
            return {"positions": [positions_row]}
        if method == "deals-history":
            return {"deals": [deal], "count": 1, "has_more": False,
                    "next_from_ms": None, "next_deal_id": None, "as_of": ""}
        if method == "amend-position":
            return {"status": "submitted", "error_code": None}
        raise AssertionError(method)

    feed._client.request.side_effect = _dispatch
    feed.get_tick = lambda name: types.SimpleNamespace(bid=155.0, ask=155.02)

    eng = _resolver_engine(tmp_path, feed, ["EURUSD", "USDJPY"])
    assert eng._ladder_amend_executor("777", 154.0, 157.0) is True
    assert sum(1 for m, _ in ipc_calls if m == "deals-history") == 1
    # per-tick repeats: cached path — no new deals-history, no re-sweep
    for _ in range(5):
        assert eng._ladder_amend_executor("777", 154.0, 157.0) is True
    assert sum(1 for m, _ in ipc_calls if m == "deals-history") == 1
    assert feed._client.fetch_trendbars.call_count == 2


# ── card c25adf0c iteration 5 hotfix: raw request()-only client surface ───


class _RequestOnlyClient:
    """Mimics the DEPLOYED BrokerFeedClient IPC surface: ONLY request().
    No fetch_trendbars / deals_history typed methods at all — attribute
    access raises AttributeError, exactly like production."""

    def __init__(self, dispatch):
        self._dispatch = dispatch
        self.calls: list[tuple] = []

    def request(self, method, params=None, *, timeout_s=None):
        self.calls.append((method, params, timeout_s))
        return self._dispatch(method, params)


def test_resolver_request_only_client_resolves_identically(tmp_path):
    """Resolver driven through a client exposing ONLY request() must
    resolve identically to the typed path: raw 'deals-history' +
    'fetch-trendbars' wire shapes, limits bounded, amend carries the
    resolved symbol's ref price."""
    positions_row = {
        "position_id": "777", "symbol": "SYMBOL_4", "side": "BUY",
        "volume_lots": "1.0", "entry_price": "155.0", "sl": None,
        "tp": None, "open_time": None,
    }
    feed, _typed_ipc = _real_feed_with_ipc(positions_row, [])
    deal = _deals_symbol_setup(feed)
    exec_s = (int(time.time() * 1000) - 120_000) // 1000
    raw_calls: list[tuple] = []
    ipc_calls: list[tuple] = []

    def _dispatch(method, params):
        raw_calls.append((method, params))
        ipc_calls.append((method, params))
        if method == "positions":
            return {"positions": [positions_row]}
        if method == "deals-history":
            return {"deals": [deal], "count": 1, "has_more": False,
                    "next_from_ms": None, "next_deal_id": None, "as_of": ""}
        if method == "fetch-trendbars":
            sym = params["symbol"]
            if sym == "USDJPY":
                bar = _trendbar(sym, exec_s - 60, 154.5, 155.3, 155.1)
            else:
                bar = _trendbar(sym, exec_s - 60, 1.0800, 1.0900, 1.0850)
            return bar
        if method == "amend-position":
            return {"status": "submitted", "error_code": None}
        raise AssertionError(method)

    raw_client = _RequestOnlyClient(_dispatch)
    feed._client = raw_client
    feed.get_tick = lambda name: types.SimpleNamespace(bid=155.0, ask=155.02)

    eng = _resolver_engine(tmp_path, feed, ["EURUSD", "USDJPY"])
    assert eng._ladder_amend_executor("777", 154.0, 157.0) is True

    # resolved identically: amend went out with the resolved symbol
    amend_params = [p for m, p in ipc_calls if m == "amend-position"]
    assert len(amend_params) == 1
    assert amend_params[0]["ref_price"] == pytest.approx(155.0)
    assert feed._tracked_positions[777]["symbol"] == "USDJPY"
    # exactly one deals-history request, bounded limit 1..100
    deals_reqs = [p for m, p in raw_calls if m == "deals-history"]
    assert len(deals_reqs) == 1
    assert 1 <= deals_reqs[0]["limit"] <= 100
    assert set(deals_reqs[0]) == {"from_ms", "to_ms", "limit"}
    # ONE fetch-trendbars request per configured symbol, frozen wire shape
    tb_reqs = [p for m, p in raw_calls if m == "fetch-trendbars"]
    assert sorted(p["symbol"] for p in tb_reqs) == ["EURUSD", "USDJPY"]
    for p in tb_reqs:
        assert set(p) == {"symbol", "timeframe", "start_ts", "end_ts", "limit"}
        assert 1 <= p["limit"] <= 500
        assert p["timeframe"] == "M1"
        assert p["start_ts"] < p["end_ts"]
    # NO typed-method attribute access ever happened (would AttributeError
    # on the real BrokerFeedClient): raw request() carried everything
    assert not hasattr(raw_client, "fetch_trendbars")
    assert not hasattr(raw_client, "deals_history")


def test_is_placeholder_symbol_matrix():
    for value in ("", "4", "12345", "SYMBOL_4", "symbol_9", None):
        assert is_placeholder_symbol(value), value
    for value in ("EURUSD", "USDJPY", "XAU_USD", "GER40"):
        assert not is_placeholder_symbol(value), value

# ── card c25adf0c: get_tick last-tick cache (live hotfix) ─────────────────


def _make_usdjpy_feed() -> BrokerSpotFeed:
    feed = BrokerSpotFeed(
        symbols=["USDJPY"],
        account_id=42,
        client_factory=lambda **_kw: MagicMock(),
    )
    feed._client = MagicMock()
    feed._client.request.return_value = {"status": "submitted", "error_code": None}
    return feed


def test_get_tick_returns_tick_after_dispatch():
    feed = _make_usdjpy_feed()
    assert feed.get_tick("USDJPY") is None  # no tick yet
    feed._dispatch_tick({"symbol": "USDJPY", "bid": 157.10, "ask": 157.14})
    tick = feed.get_tick("USDJPY")
    assert tick is not None
    assert tick.bid == pytest.approx(157.10)
    assert tick.ask == pytest.approx(157.14)


def test_get_tick_stale_beyond_freshness_returns_none(monkeypatch):
    feed = _make_usdjpy_feed()
    feed._dispatch_tick({"symbol": "USDJPY", "bid": 157.10, "ask": 157.14})
    assert feed.get_tick("USDJPY") is not None
    base = time.monotonic()
    monkeypatch.setattr(
        "adapters.ctrader.broker_feed_adapter.time.monotonic",
        lambda: base + BrokerSpotFeed.TICK_FRESHNESS_S + 1.0,
    )
    assert feed.get_tick("USDJPY") is None  # stale → fail-closed


def test_get_tick_unknown_symbol_returns_none():
    feed = _make_usdjpy_feed()
    feed._dispatch_tick({"symbol": "USDJPY", "bid": 157.10, "ask": 157.14})
    assert feed.get_tick("EURUSD") is None
    assert feed.get_tick("usdjpy") is not None  # normalization: case + slash


def test_amend_sl_tp_uses_cached_tick_ref_price_end_to_end():
    """Rehydrated+resolved pid: symbol seeded from a prior amend, tick from
    _dispatch_tick — amend reaches IPC amend-position with the cached
    tick's protective-side ref_price (long → bid)."""
    feed = _make_usdjpy_feed()
    feed._tracked_positions[777] = {
        "order_id": "amend-seed-777",
        "symbol": "USDJPY",
        "direction": "long",
        "opened_monotonic": time.monotonic() - 120.0,
    }
    feed._dispatch_tick({"symbol": "USDJPY", "bid": 157.10, "ask": 157.14})
    assert feed.amend_sl_tp(777, 156.0, 160.0) is True
    args, kwargs = feed._client.request.call_args
    assert args[0] == "amend-position"
    params = args[1] if args else kwargs["params"]
    assert params["position_id"] == 777
    assert params["ref_price"] == pytest.approx(157.10)
    assert params["sl"] == pytest.approx(156.0)
    assert params["tp"] == pytest.approx(160.0)


def test_ladder_tick_routes_one_quote_only_to_matching_fx_symbol(tmp_path):
    """A real feed tick must not fire an FX rung using another symbol's quote.

    This is the live D2 shape: GBPUSD/USDJPY positions coexist and the engine
    receives one BrokerSpotFeed tick at a time.  The matching position may
    close; the foreign position must remain pending until its own quote.
    """
    eng, controller, fake_feed = _rung_ready_controller(tmp_path, symbol="GBPUSD")
    controller.register("888", 161.142, 0.098, "long", 1.0, symbol="USDJPY")

    tick = types.SimpleNamespace(bid=2005.5, ask=2005.7)
    eng._ladder_on_tick("GBPUSD", tick)

    assert [call["position_id"] for call in fake_feed.calls] == ["777"]
    assert controller.state("777").pending_slice is not None
    assert controller.state("888").pending_slice is None
