"""Card d44d6e86 — amend-position verdict semantics + SL remediation.

Covers the live incident class (T0 2026-12-07 22:00-22:10Z, position
309032215): the ProtoOAOrderErrorEvent (payloadType 2132) for a rejected
SL amend arrives SEPARATELY from the structural amend ack, so the caller
previously saw 'accepted' and the position stayed naked (TRADING_BAD_STOPS).

Pinned:
* 2132 after the ack → verdict status='rejected' + errorCode surfaced
  (and through the session_owner IPC envelope, additive keys only);
* no 2132 inside the bounded window → structural-ack 'accepted' preserved
  (never a fabricated rejection);
* wire send failure → rejected, fail-closed;
* TRADING_BAD_STOPS fallback: widened protective SL from entry, capped,
  retried EXACTLY ONCE, then re-verified via positions();
* SYMBOL_<id> placeholder resolution — typed refusal, never E_INTERNAL,
  never a hardcoded symbol map.

NO live wire, NO live socket — in-process fakes only.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAAmendPositionSLTPReq,
    ProtoOAReconcileReq,
    ProtoOASymbolsListReq,
)
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
    PROTO_OA_ORDER_ERROR_EVENT,
)

import adapters.ctrader.broker_order_state as boa  # noqa: E402
from adapters.ctrader.broker_order_state import SessionOrderApi  # noqa: E402

SCRIPTS_OPS = Path(__file__).resolve().parents[3] / "scripts" / "ops"
if str(SCRIPTS_OPS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_OPS))

import remediate_position_sl as remed  # noqa: E402

_ACCOUNT_ID = 12345


class FakeAmendSession:
    """Duck-typed session (mirrors tests/test_ctrader_amend.py fake):
    reconcile store carries tradeSide; the amend send is captured."""

    def __init__(
        self,
        positions: dict[int, tuple[int, int, int]],
        *,
        amend_response: object = SimpleNamespace(_fake="amend_ack"),
        amend_error: Exception | None = None,
    ) -> None:
        self.positions = positions
        self.amend_response = amend_response
        self.amend_error = amend_error
        self.handlers: dict[int, list] = {}
        self.sent: list[tuple[object, str]] = []

    def register_message_handler(self, payload_type, handler) -> None:
        self.handlers.setdefault(payload_type, []).append(handler)

    def send(self, req, client_msg_id, timeout=30):
        self.sent.append((req, client_msg_id))
        if isinstance(req, ProtoOASymbolsListReq):
            return SimpleNamespace(_fake="res")
        if isinstance(req, ProtoOAReconcileReq):
            return SimpleNamespace(position=[
                SimpleNamespace(
                    positionId=pid,
                    tradeData=SimpleNamespace(
                        symbolId=sid, volume=vol, tradeSide=side
                    ),
                )
                for pid, (sid, vol, side) in self.positions.items()
            ])
        if isinstance(req, ProtoOAAmendPositionSLTPReq):
            if self.amend_error is not None:
                raise self.amend_error
            return self.amend_response
        return None

    def fire_order_error(self, position_id: int, error_code: str) -> None:
        """Deliver a 2132 ProtoOAOrderErrorEvent through the registered
        handler — exactly the post-ack path from the live incident."""
        for handler in self.handlers.get(PROTO_OA_ORDER_ERROR_EVENT, []):
            handler(
                SimpleNamespace(
                    payloadType=PROTO_OA_ORDER_ERROR_EVENT,
                    positionId=position_id,
                    errorCode=error_code,
                    description="invalid stop loss",
                )
            )


@pytest.fixture()
def extract_identity(monkeypatch):
    monkeypatch.setattr(boa.Protobuf, "extract", staticmethod(lambda m: m))


def _fire_after(delay: float, session: FakeAmendSession, pid: int, code: str):
    t = threading.Timer(
        delay, lambda: session.fire_order_error(pid, code)
    )
    t.start()
    return t


# ── 1. 2132 after ack → rejected + errorCode ─────────────────────────────


def test_order_error_after_ack_upgrades_verdict_to_rejected(
    extract_identity,
) -> None:
    session = FakeAmendSession({309032215: (3, 50_000, 2)})  # short
    api = SessionOrderApi(session, _ACCOUNT_ID)
    api._symbol_digits = {3: 5}
    timer = _fire_after(0.05, session, 309032215, "TRADING_BAD_STOPS")
    try:
        verdict = api.amend_position_sltp(
            309032215, sl=1.30051, ref_price=1.29971,
            error_event_wait=2.0,
        )
    finally:
        timer.join()
    assert verdict["status"] == "rejected"
    assert verdict["accepted"] is False
    assert verdict["error_code"] == "TRADING_BAD_STOPS"
    assert "invalid stop loss" in (verdict["reason"] or "")
    assert verdict["position_id"] == 309032215


# ── 2. No 2132 in window → structural-ack accepted preserved ─────────────


def test_no_order_error_keeps_structural_ack_accepted(extract_identity) -> None:
    session = FakeAmendSession({42: (3, 50_000, 2)})
    api = SessionOrderApi(session, _ACCOUNT_ID)
    api._symbol_digits = {3: 5}
    verdict = api.amend_position_sltp(
        42, sl=1.30051, ref_price=1.29971, error_event_wait=0.05
    )
    assert verdict["status"] == "submitted"
    assert verdict["accepted"] is True
    assert verdict["error_code"] is None


def test_unrelated_position_error_does_not_reject(extract_identity) -> None:
    session = FakeAmendSession({42: (3, 50_000, 2)})
    api = SessionOrderApi(session, _ACCOUNT_ID)
    api._symbol_digits = {3: 5}
    timer = _fire_after(0.05, session, 999999, "TRADING_BAD_STOPS")
    try:
        verdict = api.amend_position_sltp(
            42, sl=1.30051, ref_price=1.29971, error_event_wait=0.15
        )
    finally:
        timer.join()
    assert verdict["accepted"] is True, "unrelated 2132 must NOT reject"


# ── 3. Wire send failure still fails closed ───────────────────────────────


# ── rin-r1 MEDIUM-1: misattribution guard ─────────────────────────────────


def test_error_for_pending_close_same_position_does_not_reject_amend(
    extract_identity,
) -> None:
    """A 2132 for a pending CLOSE on the same position must NOT be
    stolen by the amend correlation (rin-r1 MEDIUM-1): the close gets
    the rejection; the amend keeps its structural-ack verdict."""
    session = FakeAmendSession({42: (3, 50_000, 2)})
    api = SessionOrderApi(session, _ACCOUNT_ID)
    api._symbol_digits = {3: 5}
    close_entry = {
        "event": threading.Event(),
        "result": None,
        "_position_id": 42,
    }
    with api._lock:
        api._pending_closes[42] = close_entry
    timer = _fire_after(0.05, session, 42, "TRADING_BAD_STOPS")
    try:
        verdict = api.amend_position_sltp(
            42, sl=1.30051, ref_price=1.29971, error_event_wait=0.15
        )
    finally:
        timer.join()
    assert verdict["accepted"] is True, (
        "2132 belonging to an in-flight CLOSE must NOT reject the amend"
    )
    assert close_entry["result"] is not None
    assert close_entry["result"]["status"] == "rejected"


def test_error_matching_inflight_order_does_not_reject_amend(
    extract_identity,
) -> None:
    """A 2132 for a different ORDER (sole in-flight fallback) on the
    same connection must NOT be attributed to the pending amend."""
    session = FakeAmendSession({42: (3, 50_000, 2)})
    api = SessionOrderApi(session, _ACCOUNT_ID)
    api._symbol_digits = {3: 5}
    order_entry = {
        "event": threading.Event(),
        "result": None,
        "_client_order_id": "ord-1",
    }
    with api._lock:
        api._pending["ord-1"] = order_entry
    timer = _fire_after(0.05, session, 42, "TRADING_BAD_STOPS")
    try:
        verdict = api.amend_position_sltp(
            42, sl=1.30051, ref_price=1.29971, error_event_wait=0.15
        )
    finally:
        timer.join()
    assert verdict["accepted"] is True, (
        "2132 belonging to an in-flight ORDER must NOT reject the amend"
    )
    assert order_entry["result"] is not None


def test_amend_still_rejected_with_no_competing_intent(extract_identity) -> None:
    """Guard the tightening itself: with NO pending order/close, the
    same-position 2132 still upgrades the amend verdict to rejected."""
    session = FakeAmendSession({42: (3, 50_000, 2)})
    api = SessionOrderApi(session, _ACCOUNT_ID)
    api._symbol_digits = {3: 5}
    timer = _fire_after(0.05, session, 42, "TRADING_BAD_STOPS")
    try:
        verdict = api.amend_position_sltp(
            42, sl=1.30051, ref_price=1.29971, error_event_wait=0.15
        )
    finally:
        timer.join()
    assert verdict["status"] == "rejected"
    assert verdict["error_code"] == "TRADING_BAD_STOPS"


# ── rin-r1 MEDIUM-2: reconnect sweep of pending amends ──────────────────


def test_on_reconnect_sweeps_pending_amend_fail_closed(
    extract_identity,
) -> None:
    """A pending amend whose connection drops resolves FAIL-CLOSED
    ('rejected', CONNECTION_LOST) — never accepted, never hanging, and
    the pending map is empty afterwards (cannot consume a post-
    reconnect 2132)."""
    session = FakeAmendSession({42: (3, 50_000, 2)})
    api = SessionOrderApi(session, _ACCOUNT_ID)
    api._symbol_digits = {3: 5}
    verdict_box: dict = {}

    def _run() -> None:
        verdict_box["v"] = api.amend_position_sltp(
            42, sl=1.30051, ref_price=1.29971, error_event_wait=2.0
        )

    t = threading.Thread(target=_run)
    t.start()
    try:
        import time

        time.sleep(0.05)
        api.on_reconnect()
    finally:
        t.join(timeout=3)
    assert not t.is_alive(), "amend waiter must wake on reconnect"
    verdict = verdict_box["v"]
    assert verdict["status"] == "rejected"
    assert verdict["accepted"] is False
    assert verdict["error_code"] == "CONNECTION_LOST"
    assert "re-verify" in (verdict["reason"] or "")
    with api._lock:
        assert api._pending_amends == {}, "no stale pending amend"


def test_on_reconnect_sweeps_amend_registered_in_sweep_section(
    extract_identity,
) -> None:
    """rin-r2 MEDIUM (card d44d6e86): reconnect cleanup is ATOMIC.

    Hooks the reconnect lock section and registers an amend exactly
    while the sweep holds the lock — the old two-section layout swept
    orders/closes, released the lock, and only then swept amends, so an
    amend landing in between survived. One atomic section must capture
    it (or the generation fence must reject it) — either way the stale
    entry must never outlive the reconnect."""
    session = FakeAmendSession({42: (3, 50_000, 2)})
    api = SessionOrderApi(session, _ACCOUNT_ID)
    api._symbol_digits = {3: 5}

    gap_amend = {
        "_position_id": 42,
        "result": None,
        "event": threading.Event(),
    }
    real_lock = threading.Lock()
    entered = threading.Event()

    class _GapLock:
        """Wraps _lock; registers an amend on the FIRST entry of the
        reconnect cleanup section (before its captures run)."""

        def __enter__(self):
            real_lock.__enter__()
            if not entered.is_set():
                entered.set()
                api._pending_amends[42] = gap_amend

        def __exit__(self, *exc):
            return real_lock.__exit__(*exc)

    api._lock = _GapLock()
    api.on_reconnect()

    assert gap_amend["event"].is_set(), (
        "amend registered while the reconnect sweep runs must be "
        "captured by the same atomic cleanup section"
    )
    assert gap_amend["result"] is not None
    assert gap_amend["result"]["status"] == "rejected"
    assert gap_amend["result"]["accepted"] is False
    assert gap_amend["result"]["error_code"] == "CONNECTION_LOST"
    with real_lock:
        assert api._pending_amends == {}, "no stale pending amend"


def test_amend_in_flight_across_reconnect_fenced_fail_closed(
    extract_identity,
) -> None:
    """rin-r2 generation fence (card d44d6e86): an amend whose WIRE
    SEND spans the reconnect registers only AFTER the reconnect sweep
    already ran — the atomic lock section alone cannot catch it. The
    generation counter must make the registration fail closed
    (CONNECTION_LOST) instead of sitting stale and later timing out as
    accepted."""
    send_gate = threading.Event()
    send_entered = threading.Event()

    class _BlockingAmendSession(FakeAmendSession):
        def send(self, req, client_msg_id, timeout=30):
            if isinstance(req, ProtoOAAmendPositionSLTPReq):
                send_entered.set()
                send_gate.wait(timeout=10)
            return super().send(req, client_msg_id, timeout)

    session = _BlockingAmendSession({42: (3, 50_000, 2)})
    api = SessionOrderApi(session, _ACCOUNT_ID)
    api._symbol_digits = {3: 5}
    verdict_box: dict = {}

    def _run() -> None:
        verdict_box["v"] = api.amend_position_sltp(
            42, sl=1.30051, ref_price=1.29971, error_event_wait=2.0
        )

    t = threading.Thread(target=_run)
    t.start()
    try:
        assert send_entered.wait(timeout=5), "amend send never started"
        # Reconnect fires WHILE the amend is in flight on the wire.
        api.on_reconnect()
        send_gate.set()
    finally:
        t.join(timeout=10)
    assert not t.is_alive(), "fenced amend must resolve immediately"
    verdict = verdict_box["v"]
    assert verdict["status"] == "rejected"
    assert verdict["accepted"] is False
    assert verdict["error_code"] == "CONNECTION_LOST"
    assert "reconnect" in (verdict["reason"] or "")
    with api._lock:
        assert api._pending_amends == {}, (
            "fenced amend must never register as a stale pending entry"
        )


# ── 3. Wire send failure still fails closed ──────────────────────────────


def test_wire_send_failure_rejected_fail_closed(extract_identity) -> None:
    session = FakeAmendSession(
        {42: (3, 50_000, 2)}, amend_error=RuntimeError("deferred errback")
    )
    api = SessionOrderApi(session, _ACCOUNT_ID)
    api._symbol_digits = {3: 5}
    verdict = api.amend_position_sltp(
        42, sl=1.30051, ref_price=1.29971, error_event_wait=0.05
    )
    assert verdict["status"] == "rejected"
    assert verdict["accepted"] is False
    assert verdict["error_code"] is None
    assert "RuntimeError" in (verdict["reason"] or "")


# ── 4. session_owner IPC envelope surfaces the errorCode ─────────────────


def test_session_owner_envelope_carries_error_code(tmp_path) -> None:
    """Additive-key pass-through: the IPC reply keeps status='rejected'
    and the errorCode the remediation ladder keys on."""
    from ctrader_broker.config import BrokerConfig
    from ctrader_broker.session_owner import BrokerSessionOwner

    captured: dict = {}

    def amend_fn(pid, **kwargs):
        captured["pid"] = pid
        captured["kwargs"] = kwargs
        return {
            "order_id": f"amend-{pid}-test",
            "status": "rejected",
            "accepted": False,
            "position_id": pid,
            "error_code": "TRADING_BAD_STOPS",
            "reason": "TRADING_BAD_STOPS: invalid stop loss",
        }

    store = SimpleNamespace(
        get=lambda *_a, **_k: SimpleNamespace(
            client_id="c", client_secret="s", access_token="t",
            refresh_token="r", account_id=_ACCOUNT_ID,
            trader_login=_ACCOUNT_ID, expires_at=None,
        )
    )
    lifecycle = SimpleNamespace(
        expires_at=None, ensure_valid=lambda *_a, **_k: "t"
    )
    owner = BrokerSessionOwner(
        BrokerConfig(root=tmp_path),
        session_factory=lambda: SimpleNamespace(is_operational=True),
        credential_store=store,
        token_lifecycle=lifecycle,
        amend_fn=amend_fn,
    )
    owner._session = SimpleNamespace(is_operational=True)
    result = owner.amend_position(
        {"position_id": 309032215, "sl": 1.299615, "ref_price": 1.29971}
    )
    assert result["status"] == "rejected"
    assert result["error_code"] == "TRADING_BAD_STOPS"
    assert captured["pid"] == 309032215


# ── 5. TRADING_BAD_STOPS fallback: widen from entry, capped, retry once ──


class FakeBrokerClient:
    """IPC seam mock: records amend-position requests, serves positions()."""

    def __init__(self, positions_rows, reject_first_with=None):
        self.rows = positions_rows
        self.reject_first_with = reject_first_with
        self.amend_calls: list[dict] = []

    def positions(self):
        return {"positions": self.rows}

    def request(self, method, params):
        assert method == "amend-position"
        self.amend_calls.append(params)
        if len(self.amend_calls) == 1 and self.reject_first_with:
            return {
                "status": "rejected",
                "accepted": False,
                "error_code": self.reject_first_with,
                "reason": "TRADING_BAD_STOPS: invalid stop loss",
            }
        return {
            "status": "submitted",
            "accepted": True,
            "error_code": None,
            "reason": "ack_received_verify_server_side",
        }

    def fetch_trendbars(self, *a, **k):
        raise AssertionError("fetch_trendbars not expected in fallback tests")


def test_compute_fallback_sl_widens_from_entry_capped() -> None:
    # short: entry 1.29971, cap 20 bps → 2x cap = 40 bps above entry
    sl, basis = remed.compute_fallback_sl(
        "sell", 1.29971, 1.29971 + 0.0001, 1.299615, 20.0
    )
    assert sl is not None
    assert sl == pytest.approx(1.29971 * (1 + 40 / 10_000.0))
    assert basis.startswith("bad_stops_widen_40bps")
    # capped at FALLBACK_MAX_WIDEN_BPS
    sl2, _ = remed.compute_fallback_sl("sell", 1.29971, 1.3000, 1.28, 999.0)
    assert sl2 == pytest.approx(1.29971 * (1 + 50 / 10_000.0))
    # never protective → refused
    sl3, basis3 = remed.compute_fallback_sl("sell", 1.29971, 1.31, None, 20.0)
    assert sl3 is None
    assert basis3 == "fallback_refused_not_protective"
    # no entry → refused
    sl4, basis4 = remed.compute_fallback_sl("sell", None, 1.3, None, 20.0)
    assert sl4 is None and basis4 == "fallback_refused_no_entry"


def test_bad_stops_fallback_retries_once_then_verifies() -> None:
    plan = {
        "position_id": 309032215,
        "symbol": "GBPUSD",
        "side": "sell",
        "entry_price": 1.29971,
        "cap_bps": 20.0,
        "ref_price": 1.29980,
        "target_sl": 1.299615,
        "target_basis": "intended_still_protective",
        "preserve_tp": 1.29362,
    }
    client = FakeBrokerClient(
        [{"position_id": 309032215, "sl": 1.30051, "tp": 1.29362}],
        reject_first_with="TRADING_BAD_STOPS",
    )
    result = remed.execute_amend_with_fallback(client, plan, timeout_s=25.0)
    assert len(client.amend_calls) == 2, "fallback retries EXACTLY ONCE"
    fb = result["bad_stops_fallback"]
    assert fb["attempted"] is True
    retried_sl = client.amend_calls[1]["sl"]
    assert retried_sl == pytest.approx(1.29971 * (1 + 40 / 10_000.0))
    assert result["sl_verified"] is True
    assert result["sl_after"] == 1.30051  # server truth after retry


def test_bad_stops_fallback_refused_fail_closed_no_retry() -> None:
    plan = {
        "position_id": 1,
        "symbol": "GBPUSD",
        "side": "sell",
        "entry_price": None,  # no entry → fallback refused
        "cap_bps": 20.0,
        "ref_price": 1.29980,
        "target_sl": 1.299615,
        "target_basis": "market_cap_beyond_current",
        "preserve_tp": None,
    }
    client = FakeBrokerClient(
        [{"position_id": 1, "sl": None, "tp": None}],
        reject_first_with="TRADING_BAD_STOPS",
    )
    result = remed.execute_amend_with_fallback(client, plan, timeout_s=25.0)
    assert len(client.amend_calls) == 1, "refused fallback sends NO retry"
    assert result["bad_stops_fallback"]["attempted"] is False


def test_non_bad_stops_rejection_triggers_no_fallback() -> None:
    plan = {
        "position_id": 1,
        "symbol": "GBPUSD",
        "side": "sell",
        "entry_price": 1.29971,
        "cap_bps": 20.0,
        "ref_price": 1.29980,
        "target_sl": 1.299615,
        "target_basis": "intended_still_protective",
        "preserve_tp": None,
    }
    client = FakeBrokerClient(
        [{"position_id": 1, "sl": None, "tp": None}],
        reject_first_with="MARKET_CLOSED",
    )
    result = remed.execute_amend_with_fallback(client, plan, timeout_s=25.0)
    assert len(client.amend_calls) == 1
    assert "bad_stops_fallback" not in result


# ── 6. SYMBOL_<id> placeholder resolution (card c85bf4e6 class) ──────────


def test_resolve_symbol_row_placeholder() -> None:
    assert remed.resolve_symbol_row({"symbol": "SYMBOL_2"}) == (
        None, 2, True
    )
    assert remed.resolve_symbol_row({"symbol": "GBPUSD"}) == (
        "GBPUSD", None, False
    )
    assert remed.resolve_symbol_row({"symbol": ""}) == (None, None, False)


def test_placeholder_position_fails_typed_not_e_internal(
    monkeypatch, tmp_path
) -> None:
    from ctrader_broker.errors import BrokerProtocolError

    client = FakeBrokerClient(
        [{"position_id": 309032215, "symbol": "SYMBOL_2", "side": "sell",
          "sl": None, "tp": None, "entry_price": 1.29971}]
    )
    seen: dict = {}

    def fake_ref(_client, symbol, _timeout):
        seen["symbol"] = symbol
        return 1.29971

    monkeypatch.setattr(remed, "current_price_reference", fake_ref)
    # real symbol resolves → plan builds; markers assert the strip
    plan = remed.build_plan(
        client, 309032215,
        ledger_path=tmp_path / "nope.jsonl",
        cap_bps=20.0, timeout_s=30.0,
    )
    assert seen["symbol"] == "2"
    assert plan["symbol_placeholder"] is True

    # placeholder + UNRESOLVABLE price → typed refusal (not E_INTERNAL)
    def failing_ref(_client, symbol, _timeout):
        seen["fail_symbol"] = symbol
        raise RuntimeError("symbol not found")

    monkeypatch.setattr(remed, "current_price_reference", failing_ref)
    with pytest.raises(BrokerProtocolError, match="SYMBOL_2"):
        remed.build_plan(
            client, 309032215,
            ledger_path=tmp_path / "nope.jsonl",
            cap_bps=20.0, timeout_s=30.0,
        )
    assert seen["fail_symbol"] == "2", "never sent the raw placeholder"


def test_placeholder_position_with_resolvable_ref_builds_plan(monkeypatch) -> None:
    """Strip-to-id trendbar lookup succeeds → plan carries the loud
    placeholder markers, never a hardcoded name."""
    client = FakeBrokerClient(
        [{"position_id": 309032215, "symbol": "SYMBOL_2", "side": "sell",
          "sl": None, "tp": None, "entry_price": 1.29971}]
    )
    seen: dict = {}

    def fake_ref(_client, symbol, _timeout):
        seen["symbol"] = symbol
        return 1.29971

    monkeypatch.setattr(remed, "current_price_reference", fake_ref)
    plan = remed.build_plan(
        client, 309032215,
        ledger_path=Path("/nonexistent.jsonl"),
        cap_bps=20.0, timeout_s=30.0,
    )
    assert seen["symbol"] == "2", "stripped placeholder id used for lookup"
    assert plan["symbol_placeholder"] is True
    assert plan["placeholder_symbol_id"] == 2
    assert plan["target_basis"] == "market_cap_beyond_current"
