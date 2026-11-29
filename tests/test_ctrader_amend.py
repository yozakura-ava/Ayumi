"""Card 51f6e373 D2 — amend-position wire path + gated remediation.

Structural/payload tests ONLY: amend semantics are UNVERIFIED on the live
wire (the SDK pin carries ProtoOAAmendPositionSLTPReq but no Res class).
NO live amend calls anywhere — the "session" is an in-process fake and the
script-level tests inject a fake BrokerClient.

Pinned:
* wrong-side SL refusal (short, SL below market) with NO wire send;
* AmendPositionSLTPReq payload shape (account, positionId, rounded SL/TP);
* indeterminate/rejected/ack verdict honesty (never a fabricated fill);
* protocol METHODS + session_owner dispatch (injected seam);
* auto mode refuses while the config gate is OFF (zero amend calls);
* manual mode never sends (plan only).
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from ctrader_broker import protocol
from ctrader_broker.config import BrokerConfig
from ctrader_broker.errors import (
    BrokerBadRequestError,
    BrokerNotConnectedError,
)
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAAmendPositionSLTPReq,
    ProtoOAReconcileReq,
    ProtoOASymbolByIdReq,
    ProtoOASymbolsListReq,
)
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
    PROTO_OA_AMEND_POSITION_SLTP_REQ,
)

import adapters.ctrader.broker_order_state as boa  # noqa: E402
from adapters.ctrader.broker_order_state import SessionOrderApi  # noqa: E402

SCRIPTS_OPS = Path(__file__).resolve().parent.parent / "scripts" / "ops"
if str(SCRIPTS_OPS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_OPS))

import remediate_position_sl as remed  # noqa: E402

_ACCOUNT_ID = 12345


class FakeAmendSession:
    """Duck-typed session: reconcile store carries tradeSide; the amend
    send is captured (never a real wire)."""

    def __init__(
        self,
        positions: dict[int, tuple[int, int, int]],
        *,
        amend_response: object = SimpleNamespace(_fake="amend_ack"),
        amend_error: Exception | None = None,
    ) -> None:
        # position_id → (symbolId, wire volume, tradeSide 1=BUY 2=SELL)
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
        if isinstance(req, ProtoOASymbolByIdReq):
            wanted = {int(i) for i in req.symbolId}
            return SimpleNamespace(
                _fake="by_id",
                symbol=[
                    SimpleNamespace(
                        symbolId=sid, lotSize=100_000,
                        symbolName=name, digits=5,
                    )
                    for name, sid in {"EURUSD": 3}.items()
                    if sid in wanted
                ],
            )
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


@pytest.fixture()
def extract_identity(monkeypatch):
    monkeypatch.setattr(boa.Protobuf, "extract", staticmethod(lambda m: m))


# ── Wrong-side refusal: fail-closed, NOTHING sent ────────────────────────


def test_wrong_side_short_sl_below_market_refused_no_wire_send(extract_identity) -> None:
    session = FakeAmendSession({42: (3, 50_000, 2)})  # short 0.5 lots
    api = SessionOrderApi(session, _ACCOUNT_ID)
    api._symbol_lots = {3: 100_000}
    api._symbol_digits = {3: 5}
    with pytest.raises(BrokerBadRequestError, match="wrong-side sl"):
        api.amend_position_sltp(42, sl=1.09000, ref_price=1.09593)
    assert not [
        r for r, _ in session.sent if isinstance(r, ProtoOAAmendPositionSLTPReq)
    ], "wrong-side refusal must NOT reach the wire"


def test_wrong_side_long_sl_above_market_refused(extract_identity) -> None:
    session = FakeAmendSession({42: (3, 50_000, 1)})  # long
    api = SessionOrderApi(session, _ACCOUNT_ID)
    api._symbol_digits = {3: 5}
    with pytest.raises(BrokerBadRequestError, match="wrong-side sl"):
        api.amend_position_sltp(42, sl=1.10000, ref_price=1.09593)
    assert not [r for r, _ in session.sent
                if isinstance(r, ProtoOAAmendPositionSLTPReq)]


def test_unknown_trade_side_refused_fail_closed(extract_identity) -> None:
    session = FakeAmendSession({42: (3, 50_000, 0)})
    api = SessionOrderApi(session, _ACCOUNT_ID)
    api._symbol_digits = {3: 5}
    with pytest.raises(BrokerBadRequestError, match="tradeSide unresolved"):
        api.amend_position_sltp(42, sl=1.09693, ref_price=1.09593)
    assert not [r for r, _ in session.sent
                if isinstance(r, ProtoOAAmendPositionSLTPReq)]


# ── Payload shape: the AmendPositionSLTPReq that WOULD be sent ───────────


def test_amend_payload_shape_and_ack_verdict(extract_identity) -> None:
    session = FakeAmendSession({42: (3, 50_000, 2)})  # short
    api = SessionOrderApi(session, _ACCOUNT_ID)
    api._symbol_digits = {3: 5}
    result = api.amend_position_sltp(
        42, sl=1.09693, tp=1.09493, ref_price=1.09593
    )
    reqs = [r for r, _ in session.sent if isinstance(r, ProtoOAAmendPositionSLTPReq)]
    assert len(reqs) == 1, "exactly one amend wire request"
    req = reqs[0]
    assert req.ctidTraderAccountId == _ACCOUNT_ID
    assert req.positionId == 42
    assert req.stopLoss == pytest.approx(1.09693)
    assert req.takeProfit == pytest.approx(1.09493)
    # Structural ack verdict — NEVER a fabricated "filled".
    assert result["status"] == "submitted"
    assert result["reason"] == "ack_received_verify_server_side"
    assert result["accepted"] is True


def test_indeterminate_when_no_response(extract_identity) -> None:
    session = FakeAmendSession({42: (3, 50_000, 2)}, amend_response=None)
    api = SessionOrderApi(session, _ACCOUNT_ID)
    api._symbol_digits = {3: 5}
    result = api.amend_position_sltp(42, sl=1.09693, ref_price=1.09593, timeout=0.05)
    assert result["status"] == "submitted"
    assert result["reason"] == "indeterminate_no_response_verify_server_side"


def test_send_error_is_rejected_verdict(extract_identity) -> None:
    session = FakeAmendSession(
        {42: (3, 50_000, 2)}, amend_error=RuntimeError("TRADING_BAD_STOPS: too close")
    )
    api = SessionOrderApi(session, _ACCOUNT_ID)
    api._symbol_digits = {3: 5}
    result = api.amend_position_sltp(42, sl=1.09693, ref_price=1.09593)
    assert result["status"] == "rejected"
    assert "TRADING_BAD_STOPS" in result["reason"]


def test_shape_gates_refuse_before_reconcile(extract_identity) -> None:
    session = FakeAmendSession({42: (3, 50_000, 2)})
    api = SessionOrderApi(session, _ACCOUNT_ID)
    with pytest.raises(BrokerBadRequestError):
        api.amend_position_sltp(42, ref_price=1.09593)  # no sl/tp
    with pytest.raises(BrokerBadRequestError):
        api.amend_position_sltp(42, sl=1.09693, ref_price=-1.0)
    with pytest.raises(BrokerBadRequestError):
        api.amend_position_sltp(0, sl=1.09693, ref_price=1.09593)
    assert session.sent == [], "shape refusals must not touch the session"


# ── Wire registration: protocol METHODS + session_owner dispatch ─────────


def test_amend_position_is_a_legal_method() -> None:
    method, params, req_id = protocol.parse_request(
        protocol.encode_request(
            "amend-position",
            {"position_id": 42, "sl": 1.1, "tp": None, "ref_price": 1.09},
        )
    )
    assert method == "amend-position"
    assert req_id == "c1"
    assert "amend-position" in protocol.METHODS


def _make_owner(session, *, amend_fn=None):
    from datetime import datetime, timezone
    from unittest.mock import MagicMock

    from ctrader_broker.session_owner import BrokerSessionOwner

    config = BrokerConfig(root=Path("/tmp"), token_check_interval_s=3600.0)
    store = MagicMock()
    store.get.return_value = SimpleNamespace(
        client_id="c", client_secret="s", access_token="t",
        refresh_token="r", account_id=_ACCOUNT_ID,
        trader_login=_ACCOUNT_ID, expires_at=None,
    )
    lifecycle = MagicMock()
    lifecycle.expires_at = datetime.now(timezone.utc)
    return BrokerSessionOwner(
        config,
        session_factory=lambda: session,
        credential_store=store,
        token_lifecycle=lifecycle,
        amend_fn=amend_fn,
        halt_cb=None,
    )


def test_owner_dispatch_injected_seam() -> None:
    calls: list[tuple] = []

    def fake_amend(position_id, *, sl, tp, ref_price, timeout=25.0):
        calls.append((position_id, sl, tp, ref_price))
        return {"status": "submitted", "position_id": position_id}

    owner = _make_owner(None, amend_fn=fake_amend)
    owner._session = SimpleNamespace(is_operational=True)
    result = owner.build_dispatcher()(
        "amend-position",
        {"position_id": 42, "sl": 1.09693, "tp": None, "ref_price": 1.09593},
    )
    assert result["status"] == "submitted"
    assert calls == [(42, 1.09693, None, 1.09593)]


def test_owner_dispatch_down_session_fails_closed() -> None:
    owner = _make_owner(None, amend_fn=lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("must not be called")))
    owner._session = None
    with pytest.raises(BrokerNotConnectedError):
        owner.build_dispatcher()(
            "amend-position",
            {"position_id": 42, "sl": 1.1, "ref_price": 1.09},
        )


def test_owner_dispatch_shape_errors() -> None:
    owner = _make_owner(None, amend_fn=lambda *a, **k: {"status": "x"})
    owner._session = SimpleNamespace(is_operational=True)
    dispatch = owner.build_dispatcher()
    with pytest.raises(BrokerBadRequestError, match="ref_price"):
        dispatch("amend-position", {"position_id": 42, "sl": 1.1})
    with pytest.raises(BrokerBadRequestError, match="position_id"):
        dispatch("amend-position", {"position_id": -1, "sl": 1.1, "ref_price": 1.0})
    with pytest.raises(BrokerBadRequestError, match="sl and/or tp"):
        dispatch("amend-position", {"position_id": 42, "ref_price": 1.0})


# ── Remediation script: manual/notify default; auto config-gated OFF ─────


class FakeIpcClient:
    """BrokerClient stand-in for the script surface (never the socket)."""

    def __init__(self, socket_path=None, timeout_s=30.0, rows=None,
                 m1_close=None) -> None:
        self.rows = rows or []
        self.m1_close = m1_close
        self.requests: list[tuple[str, dict]] = []

    def positions(self) -> dict:
        self.requests.append(("positions", {}))
        return {"count": len(self.rows), "positions": self.rows,
                "as_of": "2026-11-25T02:30:00+00:00"}

    def fetch_trendbars(self, symbol, timeframe, start_ts, end_ts, **kw):
        assert kw.get("timeout_s", 0) >= 25, "degraded feed needs timeout_s>=25"
        assert timeframe == "M1"
        return {"bars": [{"ts": end_ts - 60, "close": self.m1_close}],
                "count": 1, "has_more": False, "next_start_ts": None}

    def request(self, method, params=None):
        self.requests.append((method, params))
        if method == "amend-position":
            return {"status": "submitted", "position_id": params["position_id"]}
        raise AssertionError(f"unexpected request {method}")


def _naked_short_row() -> dict:
    return {
        "position_id": 777,
        "symbol": "SYMBOL_1",
        "side": "sell",
        "volume_lots": 0.5,
        "entry_price": 1.09593,
        "sl": None,
        "tp": 1.09493,
        "unrealized_pnl": "-5.0",
    }


def test_auto_mode_off_refuses_with_zero_calls(tmp_path, monkeypatch) -> None:
    config = tmp_path / "cfg.json"
    config.write_text(json.dumps({"auto_arm": False}))
    fake = FakeIpcClient()
    monkeypatch.setattr(remed, "BrokerClient", lambda *a, **k: fake)
    out = io.StringIO()
    code = remed.run(
        ["--position-id", "777", "--mode", "auto", "--config", str(config),
         "--ledger", str(tmp_path / "no-ledger.jsonl"),
         "--alerts", str(tmp_path / "a.jsonl"), "--timeout-s", "25"],
        out=out,
    )
    out = out.getvalue()
    assert code == 2, out
    assert "AUTO REMEDIATION REFUSED" in out
    assert "auto_arm" in out
    assert fake.requests == [], "the OFF gate must fire before ANY IPC call"


def test_manual_mode_never_sends(tmp_path, monkeypatch) -> None:
    fake = FakeIpcClient(rows=[_naked_short_row()], m1_close=1.09550)
    monkeypatch.setattr(remed, "BrokerClient", lambda *a, **k: fake)
    out = io.StringIO()
    code = remed.run(
        ["--position-id", "777", "--mode", "manual",
         "--ledger", str(tmp_path / "no-ledger.jsonl"),
         "--alerts", str(tmp_path / "a.jsonl"), "--timeout-s", "25"],
        out=out,
    )
    out = out.getvalue()
    assert code == 0, out
    assert "NOTHING sent" in out
    assert not any(m in ("amend-position", "close-position") for m, _ in fake.requests), \
        "manual mode must never request amend/close"
    assert '"action": "amend"' in out
    # Short naked @1.09593, current 1.09550, no ledger intent → market cap
    # 20 bps ABOVE current: 1.09550 * 1.002 = 1.097691.
    assert '"target_basis": "market_cap_beyond_current"' in out


def test_notify_mode_alerts_but_sends_nothing(tmp_path, monkeypatch) -> None:
    fake = FakeIpcClient(rows=[_naked_short_row()], m1_close=1.09550)
    monkeypatch.setattr(remed, "BrokerClient", lambda *a, **k: fake)
    alerts = tmp_path / "a.jsonl"
    out = io.StringIO()
    code = remed.run(
        ["--position-id", "777", "--mode", "notify",
         "--ledger", str(tmp_path / "no-ledger.jsonl"),
         "--alerts", str(alerts), "--timeout-s", "25"],
        out=out,
    )
    out = out.getvalue()
    assert code == 0, out
    assert not any(m in ("amend-position", "close-position") for m, _ in fake.requests)
    rows = [json.loads(line) for line in alerts.read_text().splitlines()]
    assert rows and rows[0]["category"] == "position_sl_remediation_notify"
    assert rows[0]["sent"] is False


def test_intended_sl_used_when_still_protective(tmp_path, monkeypatch) -> None:
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(
        json.dumps({"position_id": 777, "sl_price": 1.09693,
                    "exit_reason": "open"}) + "\n",
        encoding="utf-8",
    )
    fake = FakeIpcClient(rows=[_naked_short_row()], m1_close=1.09550)
    monkeypatch.setattr(remed, "BrokerClient", lambda *a, **k: fake)
    out = io.StringIO()
    code = remed.run(
        ["--position-id", "777", "--mode", "manual", "--ledger", str(ledger),
         "--alerts", str(tmp_path / "a.jsonl"), "--timeout-s", "25"],
        out=out,
    )
    out = out.getvalue()
    assert code == 0, out
    assert '"target_sl": 1.09693' in out
    assert '"target_basis": "intended_still_protective"' in out


def test_auto_armed_sends_and_reverifies(tmp_path, monkeypatch) -> None:
    config = tmp_path / "cfg.json"
    config.write_text(json.dumps({"auto_arm": True}))
    fake = FakeIpcClient(rows=[_naked_short_row()], m1_close=1.09550)
    monkeypatch.setattr(remed, "BrokerClient", lambda *a, **k: fake)
    out = io.StringIO()
    code = remed.run(
        ["--position-id", "777", "--mode", "auto", "--config", str(config),
         "--ledger", str(tmp_path / "no-ledger.jsonl"),
         "--alerts", str(tmp_path / "a.jsonl"), "--timeout-s", "25"],
        out=out,
    )
    out = out.getvalue()
    amend_calls = [r for r in fake.requests if r[0] == "amend-position"]
    assert code == 1, out  # fake never serves a real SL → re-verify fails loud
    assert len(amend_calls) == 1
    sent = amend_calls[0][1]
    assert sent["position_id"] == 777
    assert sent["sl"] == pytest.approx(1.097691)
    assert sent["ref_price"] == pytest.approx(1.09550)
    assert "INVESTIGATE" in out  # unverified after amend → loud


def test_three_x_past_stop_recommends_close_not_executes(tmp_path, monkeypatch) -> None:
    """Entry 3542.725, intended SL 3545.725 (3.0 stop distance), price
    3552.725 = 3.33x past → close RECOMMENDATION only; still amend-sent
    in auto (protection first), never a close."""
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(
        json.dumps({"position_id": 777, "sl_price": 3545.725,
                    "exit_reason": "open"}) + "\n",
        encoding="utf-8",
    )
    row = dict(_naked_short_row(), entry_price=3542.725, tp=3539.725)
    fake = FakeIpcClient(rows=[row], m1_close=3552.725)
    monkeypatch.setattr(remed, "BrokerClient", lambda *a, **k: fake)
    alerts = tmp_path / "a.jsonl"
    out = io.StringIO()
    code = remed.run(
        ["--position-id", "777", "--mode", "auto", "--config",
         str(_armed_config(tmp_path)), "--ledger", str(ledger),
         "--alerts", str(alerts), "--timeout-s", "25"],
        out=out,
    )
    out = out.getvalue()
    assert '"close_recommended": true' in out
    assert "CLOSE-AT-MARKET RECOMMENDATION" in out
    assert not any(m == "close-position" for m, _ in fake.requests)
    methods = [m for m, _ in fake.requests]
    assert methods == ["positions", "amend-position", "positions"]


def _armed_config(tmp_path: Path) -> Path:
    config = tmp_path / "armed.json"
    config.write_text(json.dumps({"auto_arm": True}))
    return config
