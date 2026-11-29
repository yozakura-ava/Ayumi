"""Card 7138e4c9 — import-time pin of the cTrader SDK price-field wire types.

Card 0c3fb6b0 (order path down, TRADING_BAD_STOPS) hinged on the wire
types of the order-surface price fields: this SDK generation encodes
NewOrderReq.limitPrice/stopLoss/takeProfit, Position.price and
Deal.executionPrice as ABSOLUTE proto ``double`` (no scaling), while
SpotEvent.bid/ask are ``uint64`` 10^5-scaled ticks. These pins lock the
five order-surface fields (+ the two spot fields) by asserting them at
MODULE IMPORT (see ``_check_pins()`` call at the bottom of this file):
collecting this test file — or importing this module from anywhere —
raises immediately, so a future SDK bump that changes the encoding
fails LOUDLY at import time, in a named field with a named expected
type, not silently in production order sends.

Expected types are DERIVED from the installed descriptors, not trusted
from prose: the ground truth is the serialized proto in
ctrader_open_api/messages/OpenApiMessages_pb2.py and
OpenApiModelMessages_pb2.py (field descriptor lines):

  ProtoOANewOrderReq  limitPrice   tag 7  (\x18\x07 \x01(\x01)  -> proto type 1 = double
  ProtoOANewOrderReq  stopLoss     tag 11 (\x18\x0b \x01(\x01)  -> proto type 1 = double
  ProtoOANewOrderReq  takeProfit   tag 12 (\x18\x0c \x01(\x01)  -> proto type 1 = double
  ProtoOAPosition     price        tag 5  (\x18\x05 \x01(\x01)  -> proto type 1 = double
  ProtoOADeal         executionPrice tag 10 (\x18\n \x01(\x01) -> proto type 1 = double
  ProtoOASpotEvent    bid          tag 4  (\x18\x04 \x01(\x04)  -> proto type 4 = uint64
  ProtoOASpotEvent    ask          tag 5  (\x18\x05 \x01(\x04)  -> proto type 4 = uint64

(protobuf FieldDescriptor type codes: 1=double, 2=float, 3=int64,
4=uint64, 5=int32; see google.protobuf.descriptor.FieldDescriptor.)

A separate drift-proof test (``test_pin_fails_loudly_on_descriptor_drift``)
proves the pin logic actually fires when a wire type drifts.

No network, no transport, no credentials — descriptor introspection only.
"""

from __future__ import annotations

import pytest

from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOANewOrderReq,
    ProtoOASpotEvent,
)
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
    ProtoOADeal,
    ProtoOAPosition,
)

# protobuf FieldDescriptor type codes (google.protobuf.descriptor)
_PROTO_DOUBLE = 1
_PROTO_UINT64 = 4

#: (message class, field name, expected proto type code)
#: five order-surface price pins + the two spot-tick pins that contrast
#: with them (SpotEvent prices are NOT doubles — that asymmetry is the
#: whole card 0c3fb6b0 lesson).
_PINS: list[tuple[type, str, int]] = [
    (ProtoOANewOrderReq, "limitPrice", _PROTO_DOUBLE),
    (ProtoOANewOrderReq, "stopLoss", _PROTO_DOUBLE),
    (ProtoOANewOrderReq, "takeProfit", _PROTO_DOUBLE),
    (ProtoOAPosition, "price", _PROTO_DOUBLE),
    (ProtoOADeal, "executionPrice", _PROTO_DOUBLE),
    (ProtoOASpotEvent, "bid", _PROTO_UINT64),
    (ProtoOASpotEvent, "ask", _PROTO_UINT64),
]


def _field_type(msg_cls: type, field_name: str) -> int:
    """Return the proto type code for ``field_name`` on ``msg_cls``."""
    by_name = msg_cls.DESCRIPTOR.fields_by_name
    assert field_name in by_name, (
        f"descriptor drift: {msg_cls.DESCRIPTOR.name}.{field_name} "
        f"no longer exists (fields: {sorted(by_name)})"
    )
    return by_name[field_name].type


def _check_pins() -> None:
    """Assert every pin; called at module import (bottom of this file)."""
    for msg_cls, field_name, expected in _PINS:
        actual = _field_type(msg_cls, field_name)
        assert actual == expected, (
            f"descriptor drift: {msg_cls.DESCRIPTOR.name}.{field_name} "
            f"changed wire type: expected proto type {expected} "
            f"(double={_PROTO_DOUBLE}, uint64={_PROTO_UINT64}), got "
            f"{actual} — card 0c3fb6b0 absolute-double order prices / "
            f"uint64 spot ticks no longer hold; re-derive before "
            f"touching the order path"
        )


def test_sdk_order_surface_price_field_types() -> None:
    """Pin all five order-surface price fields (+ spot ticks) to their
    descriptor-derived wire types; fail loudly naming field + expected
    type on any drift. (The same check also runs at import time via
    ``_check_pins()`` below, per the card AC.)"""
    _check_pins()


def test_pin_fails_loudly_on_descriptor_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prove the pin logic actually fires: swap in a stand-in descriptor
    whose limitPrice carries a WRONG wire type and confirm the pin
    raises naming the field and the expected type."""
    real_by_name = dict(ProtoOANewOrderReq.DESCRIPTOR.fields_by_name)

    class FakeField:
        type = _PROTO_UINT64  # wrong on purpose (uint64 instead of double)

    class FakeDescriptor:
        name = "ProtoOANewOrderReq"
        fields_by_name = {**real_by_name, "limitPrice": FakeField()}

    monkeypatch.setattr(ProtoOANewOrderReq, "DESCRIPTOR", FakeDescriptor)
    with pytest.raises(AssertionError, match=r"limitPrice.*uint64=4"):
        _check_pins()


# Import-time enforcement (card 7138e4c9 AC): the pins must hold AT
# IMPORT — collecting this file or importing this module anywhere fails
# here, before any test runs, if the SDK descriptors drifted.
_check_pins()
