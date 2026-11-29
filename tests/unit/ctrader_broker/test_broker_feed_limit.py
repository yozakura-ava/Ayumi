"""Card b761beaf — BrokerSpotFeed.new_order LIMIT surface + int-enum gate.

Incident regression: the SDK protoc enums are PLAIN INTS
(``ProtoOAOrderType.MARKET == 1``; ``hasattr(MARKET, 'name') == False``),
so the old ``getattr(order_type, 'name', str(order_type))`` gate turned
MARKET into ``"1"`` and refused EVERY order ("broker surface is market
open/close only"). These tests pin:

* raw int 1 → MARKET accepted (the incident regression),
* ProtoOAOrderType.LIMIT member AND raw int 2 → LIMIT params sent,
* limit without price → REJECTED ``broker_limit_price_required``,
* STOP (int 3) → REJECTED ``broker_order_type_unsupported``,
* naked limit (no sl/tp) → ``broker_naked_order_forbidden`` still enforced.
"""

from __future__ import annotations

import time
from typing import Any

from adapters.ctrader.broker_feed_adapter import BrokerSpotFeed
from adapters.ctrader.models import OrderStatus
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOAOrderType

_EURUSD_SID = 10_001  # feed-local id space (10_000 + idx)


class FakeClient:
    """Records the params dict BrokerSpotFeed forwards to send_order."""

    def __init__(self, **kw: Any) -> None:
        self.init_kw = kw
        self.params: dict | None = None

    def subscribe(self, channels, symbols) -> None:
        self.channels = channels
        self.symbols = symbols

    def send_order(self, params: dict, timeout_s: float | None = None) -> dict:
        self.params = dict(params)
        return {"order_id": "ord-1", "accepted": True, "status": "submitted"}

    def close(self) -> None:
        pass


def _make_feed() -> tuple[BrokerSpotFeed, FakeClient]:
    holder: dict = {}

    def factory(**kw: Any) -> FakeClient:
        client = FakeClient(**kw)
        holder["client"] = client
        return client

    feed = BrokerSpotFeed(
        ["EURUSD"], client_factory=factory, order_timeout_s=0.05,
    )
    assert feed.start(["EURUSD"])
    return feed, holder["client"]


def _submit(feed: BrokerSpotFeed, **kw) -> tuple[Any, dict | None, OrderStatus]:
    order = feed.new_order(_EURUSD_SID, 1, 100_000, **kw)
    client = feed._client
    deadline = time.monotonic() + 1.0
    while client.params is None and time.monotonic() < deadline:
        time.sleep(0.001)
    status_before_close = order.status
    params = getattr(client, "params", None)
    feed.close()
    return order, params, status_before_close


# ── Incident regression: raw int enums ──────────────────────────────────────


def test_raw_int_market_accepted_not_refused() -> None:
    """int 1 (MARKET) must NOT hit the old 'market open/close only' gate."""
    feed, client = _make_feed()
    order, params, status = _submit(
        feed, order_type=1, sl=1.08, tp=1.09, comment="incident-regression",
    )
    assert status != OrderStatus.REJECTED, order.reason
    assert params is not None and params["type"] == "market"
    assert params["sl"] == 1.08 and params["tp"] == 1.09


def test_limit_enum_member_sends_limit_params() -> None:
    feed, client = _make_feed()
    order, params, status = _submit(
        feed, order_type=ProtoOAOrderType.LIMIT, price=1.0855,
        sl=1.08, tp=1.09,
    )
    assert status != OrderStatus.REJECTED, order.reason
    assert params is not None
    assert params["type"] == "limit"
    assert params["price"] == 1.0855


def test_limit_raw_int_2_sends_limit_params() -> None:
    feed, client = _make_feed()
    order, params, status = _submit(
        feed, order_type=2, price=1.0855, sl=1.08, tp=1.09,
    )
    assert status != OrderStatus.REJECTED, order.reason
    assert params is not None
    assert params["type"] == "limit" and params["price"] == 1.0855


# ── LIMIT validation ────────────────────────────────────────────────────────


def test_limit_without_price_rejected() -> None:
    feed, client = _make_feed()
    order, params, status = _submit(feed, order_type=2, sl=1.08, tp=1.09)
    assert order.status is OrderStatus.REJECTED
    assert order.reason == "broker_limit_price_required"
    assert params is None, "no params may reach the client on refusal"


def test_stop_raw_int_rejected_unsupported() -> None:
    feed, client = _make_feed()
    order, params, status = _submit(feed, order_type=3, sl=1.08, tp=1.09)
    assert order.status is OrderStatus.REJECTED
    assert order.reason == "broker_order_type_unsupported: STOP"
    assert params is None


def test_naked_limit_still_forbidden() -> None:
    """Owner ruling (card b9f08e6f) survives the LIMIT surface: no sl AND
    no tp → broker_naked_order_forbidden."""
    feed, client = _make_feed()
    order, params, status = _submit(feed, order_type=2, price=1.0855)
    assert order.status is OrderStatus.REJECTED
    assert order.reason == "broker_naked_order_forbidden"
    assert params is None
