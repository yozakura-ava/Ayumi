"""Card 8686af0e — oversized-close containment at the broker close seam.

The live defect: after a restart the ladder carried remaining_volume and
live reads 100x too large, and close_position's full-close guard failed
OPEN whenever ``symbol`` was passed (warn-and-proceed), so a 25.0-lot
close on a 0.25-lot position went to cTrader, never filled, aged out,
re-armed, and hard-capped into needs_verification.

Card B (fcb18b60) pinned the READ-side unit boundary (one lots boundary
in the reconcile parser). This file pins the SEND-side containment:

  * requested > actual  → refused, NOTHING sent, symbol or not
    ("refused: close exceeds position", distinct from the mismatch warn);
  * requested < actual  → legitimate partial close, still sends;
  * requested == actual → genuine full close, still sends;
  * a restart-straddling read of the same position returns identical
    lots (built on top of card B's _parse_one_position boundary).

RULE #1: FAKE session only — no cTrader connection, no credentials, no
live services.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from types import SimpleNamespace

import pytest
from adapters.ctrader.account_state import _parse_one_position
from adapters.ctrader.broker_order_state import SessionOrderApi
from ctrader_broker.errors import BrokerBadRequestError
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAClosePositionReq,
    ProtoOAReconcileReq,
    ProtoOASymbolsListReq,
)

_ACCOUNT_ID = 12345


class FakeSymbolsPayload:
    """Minimal symbols-list payload for the fake extract seam."""

    def __init__(self, lots: dict[str, int]) -> None:
        self._lots = lots


class FakeSession:
    """Duck-typed cTraderSession (same shape as
    tests/unit/ctrader_broker/test_session_order_api.py): captures sent
    requests; answers SymbolsListReq via the extract seam and
    ReconcileReq from ``positions`` (pid → (symbolId, wire volume));
    ClosePositionReq gets NO sync ack (execution event drives the
    verdict, timeout returns the indeterminate dict)."""

    def __init__(self, positions: dict[int, tuple[int, int]]) -> None:
        self.positions = positions
        self.sent: list[tuple[object, str]] = []

    def register_message_handler(self, payload_type, handler) -> None:
        pass

    def send(self, req, client_msg_id, timeout=30):
        self.sent.append((req, client_msg_id))
        if isinstance(req, ProtoOAReconcileReq):
            return SimpleNamespace(position=[
                SimpleNamespace(
                    positionId=pid,
                    tradeData=SimpleNamespace(symbolId=sid, volume=vol),
                )
                for pid, (sid, vol) in self.positions.items()
            ])
        return None  # SymbolsListReq (extract seam) / ClosePositionReq


def _oversize_api(monkeypatch) -> tuple[SessionOrderApi, FakeSession]:
    """API seeded for gold: XAUUSD lotSize=100, position 888 = 0.5 lots
    (wire 50) — the live defect's shape at a sane scale."""
    import adapters.ctrader.broker_order_state as boa

    monkeypatch.setattr(
        boa.Protobuf, "extract",
        staticmethod(
            lambda m: FakeSymbolsPayload({"XAUUSD": 100})
            if getattr(m, "_fake", None) == "res" else m
        ),
    )
    session = FakeSession({888: (7, 50)})
    api = SessionOrderApi(session, _ACCOUNT_ID)
    api._symbol_ids = {"XAUUSD": 7}
    api._symbol_lots = {"XAUUSD": 100, 7: 100}
    api._symbol_digits = {"XAUUSD": 2}
    return api, session


def _close_reqs(session: FakeSession) -> list:
    return [r for r, _ in session.sent if isinstance(r, ProtoOAClosePositionReq)]


def test_oversized_close_refused_with_symbol(monkeypatch) -> None:
    """AC(3): requested 25.0 vs actual 0.5, explicit symbol — the exact
    live defect shape. Refused fail-closed; NOTHING sent, nothing
    pending, symbol or not."""
    api, session = _oversize_api(monkeypatch)
    with pytest.raises(BrokerBadRequestError,
                       match="refused: close exceeds position"):
        api.close_position(888, 25.0, symbol="XAUUSD", timeout=0.1)
    assert not _close_reqs(session), "an oversized close must never be sent"
    assert api._pending_closes == {}


def test_oversized_close_refused_without_symbol(monkeypatch) -> None:
    """AC(3), other leg: same refusal when symbol is omitted (the guard
    must not depend on the routing)."""
    api, session = _oversize_api(monkeypatch)
    with pytest.raises(BrokerBadRequestError,
                       match="refused: close exceeds position"):
        api.close_position(888, 25.0, timeout=0.1)
    assert not _close_reqs(session)
    assert api._pending_closes == {}


def test_partial_close_still_sends_with_symbol(monkeypatch, caplog) -> None:
    """AC(4): requested 0.25 < actual 0.5 — a legitimate partial close
    still sends (with the loud mismatch warning), even on the
    explicit-symbol path."""
    api, session = _oversize_api(monkeypatch)
    with caplog.at_level(logging.WARNING):
        result = api.close_position(888, 0.25, symbol="XAUUSD", timeout=0.1)
    assert any(
        "close volume mismatch" in r.getMessage()
        and r.levelno == logging.WARNING
        for r in caplog.records
    ), "partial close must keep the LOUD mismatch warning"
    reqs = _close_reqs(session)
    assert reqs and reqs[-1].volume == 25  # 0.25 lots x lotSize 100
    assert result["order_id"] == "close-888"


def test_exact_full_close_still_sends(monkeypatch) -> None:
    """AC(5): requested == actual — a genuine full close must never hit
    the containment branch and still sends."""
    api, session = _oversize_api(monkeypatch)
    result = api.close_position(888, 0.5, symbol="XAUUSD", timeout=0.1)
    reqs = _close_reqs(session)
    assert reqs and reqs[-1].volume == 50  # exact full close, 0.5 x 100
    assert result["order_id"] == "close-888"


def test_exact_full_close_without_symbol_still_sends(monkeypatch) -> None:
    """AC(5), reconcile path: exact full close with symbol omitted also
    sends (equality is not a mismatch)."""
    api, session = _oversize_api(monkeypatch)
    result = api.close_position(888, 0.5, timeout=0.1)
    reqs = _close_reqs(session)
    assert reqs and reqs[-1].volume == 50
    assert result["order_id"] == "close-888"


def test_refusal_log_distinct_from_mismatch_warning(
    monkeypatch, caplog,
) -> None:
    """AC(6): the log distinguishes 'refused: close exceeds position'
    (an ERROR on the containment branch) from the existing mismatch
    WARNING that proceeds on a partial close. One scenario each, same
    caplog, disjoint phrases and levels."""
    api, session = _oversize_api(monkeypatch)
    with caplog.at_level(logging.DEBUG):
        # Oversized: containment refusal (error, nothing sent).
        with pytest.raises(BrokerBadRequestError):
            api.close_position(888, 25.0, symbol="XAUUSD", timeout=0.1)
        refused = [
            r for r in caplog.records
            if "refused: close exceeds position" in r.getMessage()
        ]
        assert refused and all(
            r.levelno == logging.ERROR for r in refused
        ), "containment refusal must log ERROR with its own phrase"
        assert not any(
            "proceeding as a partial close" in r.getMessage()
            for r in caplog.records
        )
        # Partial: existing mismatch warning, distinct phrase.
        result = api.close_position(888, 0.25, symbol="XAUUSD", timeout=0.1)
        warned = [
            r for r in caplog.records
            if "close volume mismatch" in r.getMessage()
            and "proceeding as a partial close" in r.getMessage()
        ]
        assert warned and all(
            r.levelno == logging.WARNING for r in warned
        ), "partial close must keep the mismatch WARNING"
        assert reqs_volumes(session) == [25], "only the partial close sent"
        assert result["order_id"] == "close-888"


def reqs_volumes(session: FakeSession) -> list[int]:
    return [r.volume for r in _close_reqs(session)]


# ── AC(2): restart-straddling read of the same position ──────────────


def _raw_position(volume: int, symbol_id: int = 7):
    return SimpleNamespace(
        positionId="310662949",
        positionStatus=1,
        price=1.29,
        stopLoss=1.28,
        takeProfit=1.30,
        tradeData=SimpleNamespace(
            symbolId=symbol_id,
            volume=volume,
            tradeSide=1,
            openTimestamp=1_764_500_000_000,
        ),
    )


def test_restart_straddling_read_returns_identical_lots():
    """AC(2): the same position parsed before and after a restart (two
    independent _parse_one_position calls over the identical broker wire
    row, as the reconcile parser serves on every boot) returns identical
    lots — the card-B unit boundary holds across the restart seam, so
    the ladder never inherits a re-scaled read."""
    catalog = {7: ("XAUUSD", 100)}
    pre = _parse_one_position(
        _raw_position(50), ctid_trader_account_id=_ACCOUNT_ID,
        symbol_catalog=catalog,
    )
    post = _parse_one_position(
        _raw_position(50), ctid_trader_account_id=_ACCOUNT_ID,
        symbol_catalog=catalog,
    )
    assert pre is not None and post is not None
    assert pre.volume_lots == post.volume_lots == Decimal("0.50")
    assert pre.volume_lots_proven and post.volume_lots_proven
