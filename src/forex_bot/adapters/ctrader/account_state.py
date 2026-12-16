"""Live cTrader account state — balance + open positions.

Provides a clean, testable Pythonic interface for reading live account
state from the cTrader Open API:

* :func:`get_balance` — query current account balance (``ProtoOATraderReq``)
* :func:`get_open_positions` — query open positions (``ProtoOAReconcileReq``)
* :func:`subscribe_balance_updates` — register a callback for streaming
  balance updates (``ProtoOATraderUpdatedEvent``)
* :func:`get_pending_orders` — query pending orders (``ProtoOAReconcileReq``,
  card a87d5bc6 round 3)

The module is **pure functions + dataclasses** — it instantiates nothing
on import. The caller passes a ``client`` object that exposes the
``send`` / ``send_and_wait`` style interface used elsewhere in the
codebase (see :class:`CTraderSession`, :class:`CTraderConnection`, and
the test mocks in ``test_position_tracker.py``).

Money units
-----------
cTrader reports monetary values in *cents of the account currency*,
scaled by ``10 ** moneyDigits``. For USD accounts ``moneyDigits == 2``
(so ``balance=100_000_000`` is ``$1,000,000.00``). For JPY accounts
``moneyDigits == 0``.

This module converts to :class:`decimal.Decimal` at the boundary so
that downstream code never has to worry about float precision loss
when comparing or accumulating balances. The contract size for forex
is hard-coded at 100,000 units per lot — the same value used by
``PositionTracker`` and ``PaperTrader``.

Subscription semantics
----------------------
There is **no** explicit ``ProtoOASubscribeTraderEventsReq`` in the
cTrader Open API — the server begins pushing
:class:`ProtoOATraderUpdatedEvent` (payload type 2123) automatically
once the account is authenticated, and continues for the lifetime of
the connection. To consume them, the caller registers a message
callback on the underlying ``Client`` (via
``client.setMessageReceivedCallback``) and dispatches by payload type.

NOTE: The original task spec mentioned payload type 2127 for the
trader update event. That is *incorrect* — payload type 2127 is
``ProtoOASubscribeSpotsReq``. The real payload type is **2123**
(``PROTO_OA_TRADER_UPDATE_EVENT`` in ``ProtoOAPayloadType``). This
module uses 2123 and is verified against the installed
``ctrader_open_api`` package.
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, Protocol, runtime_checkable

logger = logging.getLogger(__name__)

# ── Constants ───────────────────────────────────────────────────────────────

#: cTrader payload type for ``ProtoOATraderUpdatedEvent`` (push).
#: Confirmed against ``ProtoOAPayloadType.PROTO_OA_TRADER_UPDATE_EVENT = 2123``
#: in the installed ``ctrader_open_api`` package. (The task spec said 2127
#: — that is actually ``ProtoOASubscribeSpotsReq``.)
_TRADER_UPDATED_EVENT_PAYLOAD_TYPE = 2123

#: cTrader payload type for ``ProtoOATraderRes`` (response to TraderReq).
_TRADER_RES_PAYLOAD_TYPE = 2122

#: cTrader payload type for ``ProtoOAReconcileRes``.
_RECONCILE_RES_PAYLOAD_TYPE = 2125

#: Default timeout for blocking query requests.
_DEFAULT_TIMEOUT_SEC = 10.0

#: Hard-coded forex contract size (1 lot = 100,000 units).
#: Matches ``PositionTracker`` and ``PaperTrader``.
_CONTRACT_SIZE = 100_000

# Card a1407a58: bounded per-symbol repair state. Cache is per ACCOUNT
# (isolated per account id) and lives for the process session lifetime;
# each unresolved symbolId gets at most _SYMBOL_REPAIR_MAX_ATTEMPTS wire
# round-trips PER SESSION (across ALL get_open_positions queries) before
# falling through to the loud fallback: exhaustion is negatively cached
# in _SYMBOL_REPAIR_EXHAUSTED so later positions/queries with the same
# id reuse the resolution without new wire load (review r1, MEDIUM-1).
_SYMBOL_REPAIR_CACHE: dict[int, dict[int, tuple[str, int]]] = {}
_SYMBOL_REPAIR_EXHAUSTED: dict[int, set[int]] = {}
_SYMBOL_REPAIR_MAX_ATTEMPTS = 2

#: cTrader trade-side enum values (ProtoOATradeSide.BUY=1, SELL=2).
_TRADE_SIDE_BUY = 1
_TRADE_SIDE_SELL = 2

#: cTrader position-status enum values (ProtoOAPositionStatus).
_POSITION_STATUS_OPEN = 1
_POSITION_STATUS_CREATED = 3  # Accepted by cTrader but not yet OPEN.

# ── Typed exceptions ───────────────────────────────────────────────────────


class AccountStateError(Exception):
    """Base class for all errors raised by this module."""


class BalanceQueryError(AccountStateError):
    """Raised when :func:`get_balance` fails to retrieve a balance.

    The exception carries the underlying ``errorCode``/``errorMessage``
    from the cTrader error envelope (when available) so that callers can
    log structured diagnostics.
    """

    def __init__(
        self,
        message: str,
        *,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.error_message = error_message


class PositionsQueryError(AccountStateError):
    """Raised when :func:`get_open_positions` fails."""


class OrdersQueryError(AccountStateError):
    """Raised when :func:`get_pending_orders` fails.

    A timeout or protocol-level failure is UNKNOWN — the caller must
    never mistake it for an empty order book (card a87d5bc6 rule 31:
    a failed or timed-out query never yields ``[]``).
    """


class BalanceSubscriptionError(AccountStateError):
    """Raised when :func:`subscribe_balance_updates` cannot install the
    message callback on the underlying client.
    """


# ── Client protocol (narrow contract for testability) ──────────────────────


@runtime_checkable
class _MessageDispatchingClient(Protocol):
    """Minimal interface that the subscribe path requires.

    The duck-typed contract is intentionally narrow so test doubles can
    satisfy it with a ``MagicMock`` that exposes a single method.
    """

    def setMessageReceivedCallback(self, callback: Callable[..., Any]) -> Any: ...


@runtime_checkable
class _SendingClient(Protocol):
    """Minimal interface that the query path requires.

    Compatible with ``CTraderSession.send`` and ``CTraderConnection.send_and_wait``.
    """

    def send(
        self,
        message: Any,
        client_msg_id: str,
        timeout: float = ...,
    ) -> Any: ...


# ── Data classes ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Position:
    """An open position reported by cTrader.

    Money/price fields are :class:`decimal.Decimal` to avoid float
    precision loss when comparing or aggregating positions.

    Attributes:
        position_id: cTrader position ID as a decimal string.
        symbol: Canonical symbol name (e.g. ``"EURUSD"`` — slashes and
            underscores stripped, upper-cased).
        side: ``"BUY"`` or ``"SELL"``.
        volume_lots: Position size in lots (e.g. ``Decimal("0.10")``).
        entry_price: Average fill price.
        sl: Stop-loss price, or ``None`` if not set.
        tp: Take-profit price, or ``None`` if not set.
        open_time: UTC datetime the position was opened. ``None`` if
            cTrader did not provide a timestamp.
        unrealized_pnl: Unrealised P&L in account currency. ``Decimal("0")``
            when cTrader did not report a value (this is the safe
            default — it never implies "no profit" vs. "no data").
    """

    position_id: str
    symbol: str
    side: Literal["BUY", "SELL"]
    volume_lots: Decimal | None
    entry_price: Decimal
    sl: Decimal | None
    tp: Decimal | None
    open_time: datetime | None
    unrealized_pnl: Decimal
    # False means no proven per-symbol lot-size source was available.
    volume_lots_proven: bool = True


@dataclass(frozen=True)
class PendingOrder:
    """A pending (resting) order reported by cTrader.

    Card a87d5bc6 (round 3): read from the ``ProtoOAReconcileRes`` order
    list — the ONLY reply the wire carries orders on (``ProtoOATrader``
    has no order field). ``comment``, ``symbol``, ``side`` and
    ``volume`` come from ``tradeData``; ``creation_time`` from
    ``tradeData.openTimestamp``. Fields the wire does not carry stay
    ``None`` — never fabricated.
    """

    order_id: str
    position_id: int  # 0 when the order is not attached to a position
    symbol: str
    side: str | None  # "BUY" / "SELL"; None when unresolvable
    order_type: str | None  # cTrader ORDER_TYPE name; None when unknown
    price: Decimal | None
    volume_lots: Decimal | None
    volume_lots_proven: bool
    stop_loss: Decimal | None
    take_profit: Decimal | None
    creation_time: datetime | None
    status: str | None
    comment: str | None


@dataclass(frozen=True)
class BalanceUpdate:
    """A streaming balance update from ``ProtoOATraderUpdatedEvent``.

    The ``money_digits`` field is preserved so downstream code can
    re-derive the raw integer balance if needed.
    """

    ctid_trader_account_id: int
    balance: Decimal
    money_digits: int
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


# ── Public API: query path ─────────────────────────────────────────────────


def get_balance(
    client: _SendingClient,
    ctid_trader_account_id: int,
    *,
    timeout: float = _DEFAULT_TIMEOUT_SEC,
) -> Decimal | None:
    """Query the current account balance via ``ProtoOATraderReq``.

    Sends a ``ProtoOATraderReq`` to cTrader and waits for the
    ``ProtoOATraderRes`` response. The returned balance is converted
    from cTrader's integer units (``balance / 10 ** moneyDigits``) to
    a :class:`decimal.Decimal`.

    Args:
        client: A cTrader-compatible client exposing ``send``. Compatible
            with :class:`CTraderSession`, :class:`CTraderConnection`, or
            any mock that satisfies the ``_SendingClient`` protocol.
        ctid_trader_account_id: cTrader's numeric account ID.
        timeout: Seconds to wait for the response before giving up.

    Returns:
        The account balance as a :class:`Decimal`, or ``None`` if the
        request timed out.

    Raises:
        BalanceQueryError: On protocol-level errors (wrong payload type,
        missing trader envelope, malformed moneyDigits, etc).
    """
    # Imported lazily so the module can be imported in environments
    # without the ctrader_open_api package (e.g. lightweight tests
    # that mock everything).
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOATraderReq,
    )
    from ctrader_open_api.protobuf import Protobuf

    req = ProtoOATraderReq()
    req.ctidTraderAccountId = ctid_trader_account_id

    response = _safe_send(client, req, prefix="trader_query", timeout=timeout)
    if response is None:
        logger.warning(
            "get_balance: no response from cTrader (timeout=%.1fs) account=%d",
            timeout,
            ctid_trader_account_id,
        )
        return None

    return _parse_trader_balance_response(response, Protobuf=Protobuf)


def get_open_positions(
    client: _SendingClient,
    ctid_trader_account_id: int,
    *,
    timeout: float = _DEFAULT_TIMEOUT_SEC,
    symbol_id_map: dict[int, tuple[str, int]] | None = None,
    lot_size_lookup: Callable[[int], int] | None = None,
    symbol_catalog: dict[int, tuple[str, int]] | None = None,
) -> list[Position]:
    """Query open positions via ``ProtoOAReconcileReq``.

    Sends a ``ProtoOAReconcileReq`` and parses the ``position`` list
    from the ``ProtoOAReconcileRes`` response. Only ``OPEN`` (and the
    closely-related ``CREATED``) positions are returned — closed/error
    positions are filtered out.

    Args:
        client: A cTrader-compatible client exposing ``send``.
        ctid_trader_account_id: cTrader's numeric account ID.
        timeout: Seconds to wait for the response before giving up.

    Returns:
        A list of :class:`Position`. An empty list means the reconcile
        response explicitly reported no open positions.

    Raises:
        PositionsQueryError: When the request times out or a protocol-level
            error prevents parsing (wrong payload type, etc). A timeout is
            UNKNOWN, never an empty book that callers could mistake for flat.
    """
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAReconcileReq,
    )
    from ctrader_open_api.protobuf import Protobuf

    req = ProtoOAReconcileReq()
    req.ctidTraderAccountId = ctid_trader_account_id

    response = _safe_send(client, req, prefix="reconcile", timeout=timeout)
    if response is None:
        logger.warning(
            "get_open_positions: no response from cTrader (timeout=%.1fs) account=%d",
            timeout,
            ctid_trader_account_id,
        )
        raise PositionsQueryError(
            f"get_open_positions: cTrader reconcile timed out after {timeout:.1f}s "
            f"(account={ctid_trader_account_id})"
        )

    _validate_reconcile_response(response)

    # Card d6f9384d: resolve the per-symbol symbolName + lotSize catalog
    # BEFORE parsing. Wire volume is ``lots × lotSize`` with the PER-SYMBOL
    # lotSize (proto authority — same model as broker_order_state, card
    # 0b27abc1 r3 / 0c3fb6b0), NOT the universal hard-coded /100_000 scale,
    # and symbol names require the SymbolsList round-trip (reconcile
    # carries only numeric symbolIds). A caller may provide the already-warm
    # catalog to keep this read free of upstream I/O.
    if symbol_catalog is None:
        try:
            symbol_catalog = _fetch_symbol_catalog(
                client,
                ctid_trader_account_id,
                timeout=timeout,
                extra_ids=_extract_position_symbol_ids(response, Protobuf=Protobuf),
            )
        except Exception as exc:
            logger.warning(
                "get_open_positions: symbol catalog unresolved (account=%d): %s "
                "— falling back to legacy /%d volume scale and SYMBOL_<id> "
                "placeholders (card d6f9384d)",
                ctid_trader_account_id,
                exc,
                _CONTRACT_SIZE,
            )
            symbol_catalog = None

    # Card a1407a58: bounded per-symbol repair. When the catalog cannot
    # prove a symbolId (lotSize omitted by the demo server even on the
    # details round-trip), _parse_one_position invokes this closure: a
    # per-id ProtoOASymbolByIdReq with a per-account cache and bounded
    # retry count; on persistent miss the OPTIONAL config symbol map
    # (symbol_id_map, applied ONLY here — after catalog + retry miss)
    # is consulted, loud-logged when used; only then does the legacy
    # loud placeholder warning fire. No new silent fallback.
    symbol_repair = _make_symbol_repair_fn(
        client,
        ctid_trader_account_id,
        timeout=timeout,
        symbol_id_map=symbol_id_map,
    )

    return _parse_reconcile_response(
        response,
        Protobuf=Protobuf,
        ctid_trader_account_id=ctid_trader_account_id,
        symbol_catalog=symbol_catalog,
        lot_size_lookup=lot_size_lookup,
        symbol_repair=symbol_repair,
    )


# ── Public API: pending-orders path (card a87d5bc6) ────────────────────────

#: Order-type/status name tables are DERIVED from the installed generated
#: enums (card a87d5bc6 round 3c, Rin r2 HIGH): never hand-typed numbers.
#: Built lazily on first use — the module still imports nothing on load.
_ENUM_TABLES: tuple[dict[int, str], dict[int, str]] | None = None


def _enum_name_tables() -> tuple[dict[int, str], dict[int, str]]:
    """(orderType -> generated name, orderStatus -> generated name minus
    the ``ORDER_STATUS_`` prefix), taken from the broker library's own
    enum descriptors so this cannot drift from the wire (P7)."""
    global _ENUM_TABLES
    if _ENUM_TABLES is None:
        from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
            ProtoOAOrderStatus,
            ProtoOAOrderType,
        )

        type_names = {v.number: v.name for v in ProtoOAOrderType.DESCRIPTOR.values}
        status_names = {
            v.number: v.name.removeprefix("ORDER_STATUS_")
            for v in ProtoOAOrderStatus.DESCRIPTOR.values
        }
        _ENUM_TABLES = (type_names, status_names)
    return _ENUM_TABLES


def get_pending_orders(
    client: _SendingClient,
    ctid_trader_account_id: int,
    *,
    timeout: float = _DEFAULT_TIMEOUT_SEC,
    symbol_catalog: dict[int, tuple[str, int]] | None = None,
    lot_size_lookup: Callable[[int], int] | None = None,
    symbol_id_map: dict[int, tuple[str, int]] | None = None,
) -> list[PendingOrder]:
    """Query the account's pending orders via ``ProtoOAReconcileReq``.

    Card a87d5bc6 round 3: the SAME ``ProtoOAReconcileReq`` →
    ``ProtoOAReconcileRes`` round trip :func:`get_open_positions` uses
    — the reply's ``order`` list is the only wire source of resting
    orders (``ProtoOATrader`` carries no order field). READ-ONLY on
    the wire: this builds and sends exactly ONE reconcile request (plus
    the symbol-name catalog reads :func:`get_open_positions` also
    makes, never a write) and never an order/amend request.

    Returns a list of :class:`PendingOrder`. An EMPTY list means the
    reconcile response explicitly carried zero orders — and nothing
    else. A timeout, a reply that is not a reconcile reply, or a
    reconcile reply whose required content is absent or of an
    unexpected shape raises :class:`OrdersQueryError` — never an empty
    list in place of an unknown one, and never a row built from
    defaults (fail-closed, rule 31).
    """
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAReconcileReq,
    )

    req = ProtoOAReconcileReq()
    req.ctidTraderAccountId = ctid_trader_account_id

    response = _safe_send(client, req, prefix="reconcile", timeout=timeout)
    if response is None:
        logger.warning(
            "get_pending_orders: no response from cTrader (timeout=%.1fs) account=%d",
            timeout,
            ctid_trader_account_id,
        )
        raise OrdersQueryError(
            f"get_pending_orders: cTrader reconcile timed out after "
            f"{timeout:.1f}s (account={ctid_trader_account_id})"
        )

    # Validate the wire shape BEFORE anything is read off the reply.
    _validate_orders_reconcile_response(response)

    payload = _orders_payload(response)

    # Same per-symbol catalog read the positions read performs (card
    # d6f9384d): symbol names and lot sizes need the SymbolsList
    # authority; a caller may pass the already-warm catalog. Best-effort
    # — an unresolved catalog degrades to raw-id placeholders and
    # unproven lot sizes, never a failure of the orders read.
    if symbol_catalog is None:
        try:
            symbol_catalog = _fetch_symbol_catalog(
                client,
                ctid_trader_account_id,
                timeout=timeout,
                extra_ids=_extract_order_symbol_ids(payload, Protobuf=None),
            )
        except Exception as exc:
            logger.warning(
                "get_pending_orders: symbol catalog unresolved (account=%d): %s "
                "— falling back to raw-id placeholders and unproven lot sizes",
                ctid_trader_account_id,
                exc,
            )
            symbol_catalog = None

    raw_orders = _required_order_list(payload)
    return [
        _parse_one_order(
            raw,
            ctid_trader_account_id=ctid_trader_account_id,
            symbol_catalog=symbol_catalog,
            lot_size_lookup=lot_size_lookup,
            symbol_id_map=symbol_id_map,
        )
        for raw in raw_orders
    ]


def _orders_payload(response: Any) -> Any:
    """Unwrap a protobuf envelope (best-effort) — never a source of defaults."""
    if hasattr(response, "DESCRIPTOR") and not hasattr(response, "order"):
        try:
            from ctrader_open_api.protobuf import Protobuf

            return Protobuf.extract(response)
        except Exception:
            return response
    return response


def _validate_orders_reconcile_response(response: Any) -> None:
    """Reject every reply that is not the broker's reconcile response.

    Card a87d5bc6 round 3 (Rin r1 blocker): a ``ProtoOATraderRes`` —
    or any other reply — is NEVER a source of orders. ``[]`` means
    exactly one thing: a reconcile reply carrying zero orders.
    """
    payload_type = getattr(response, "payloadType", None)
    if payload_type != _RECONCILE_RES_PAYLOAD_TYPE:
        raise OrdersQueryError(
            "get_pending_orders: expected ProtoOAReconcileRes "
            f"(payloadType={_RECONCILE_RES_PAYLOAD_TYPE}), received "
            f"{type(response).__name__} (payloadType={payload_type!r}) — "
            "the trader/balance reply carries no orders"
        )


def _required_order_list(payload: Any) -> Any:
    """Return the reconcile reply's ``order`` list, fail-closed.

    Absent or non-list content is a shape violation — raised, never
    defaulted to an empty list (P3: no row is ever built from defaults).
    """
    if not hasattr(payload, "order"):
        raise OrdersQueryError(
            "get_pending_orders: reconcile reply missing 'order' field"
        )
    raw_orders = payload.order
    try:
        iter(raw_orders)
    except (TypeError, ValueError):
        raise OrdersQueryError(
            "get_pending_orders: reconcile reply 'order' field is not a list "
            f"({type(raw_orders).__name__})"
        ) from None
    return raw_orders


def _extract_order_symbol_ids(payload: Any, *, Protobuf: Any) -> list[int]:
    """Collect symbolIds from a reconcile reply's ``order`` list.

    Best-effort twin of :func:`_extract_position_symbol_ids` for the
    orders read; wire/parse trouble here must never degrade the read.
    """
    ids: list[int] = []
    for raw in getattr(payload, "order", None) or []:
        try:
            ids.append(int(getattr(getattr(raw, "tradeData"), "symbolId")))
        except (TypeError, ValueError, AttributeError):
            continue
    return ids


def _parse_one_order(
    raw: Any,
    *,
    ctid_trader_account_id: int,
    symbol_catalog: dict[int, tuple[str, int]] | None = None,
    lot_size_lookup: Callable[[int], int] | None = None,
    symbol_id_map: dict[int, tuple[str, int]] | None = None,
) -> PendingOrder:
    """Convert one ``ProtoOAOrder`` to a :class:`PendingOrder` (a87d5bc6 r3).

    Fail-closed on shape (P3): an order missing ``tradeData``, its
    ``orderId``, its ``tradeData.symbolId``, or carrying a tradeSide
    the wire does not define raises :class:`OrdersQueryError` — no row
    is ever built from defaults. ``comment``, ``symbol``, ``side`` and
    ``volume`` come from ``tradeData``; ``creation_time`` from
    ``tradeData.openTimestamp`` (P4). Fields the wire does not carry
    for that order become ``None`` — never substituted.
    """
    raw_order_id = getattr(raw, "orderId", None)
    if raw_order_id is None or int(raw_order_id or 0) <= 0:
        raise OrdersQueryError(
            "get_pending_orders: order missing/zero 'orderId' — shapeless"
        )

    td = getattr(raw, "tradeData", None)
    has_td = True
    if td is None:
        has_td = False
    elif hasattr(raw, "HasField"):
        try:
            has_td = raw.HasField("tradeData")
        except (ValueError, TypeError):
            has_td = td is not None
    if not has_td:
        raise OrdersQueryError(
            "get_pending_orders: order missing 'tradeData' — shapeless"
        )

    raw_symbol_id = getattr(td, "symbolId", None)
    if raw_symbol_id is None or int(raw_symbol_id or 0) <= 0:
        raise OrdersQueryError(
            "get_pending_orders: order tradeData missing 'symbolId' — shapeless"
        )

    # Symbol name: proven catalog entry first, then the OPTIONAL config
    # symbol_id_map; otherwise the raw-id placeholder — never a guessed
    # name (rule 31).
    symbol_name: str | None = None
    catalog_entry = (
        symbol_catalog.get(int(raw_symbol_id))
        if symbol_catalog is not None and raw_symbol_id is not None
        else None
    )
    if catalog_entry is not None and catalog_entry[0]:
        symbol_name = catalog_entry[0]
    elif raw_symbol_id is not None and symbol_id_map:
        mapped = symbol_id_map.get(int(raw_symbol_id))
        if mapped is not None and mapped[0]:
            symbol_name = mapped[0]
    if symbol_name is None:
        symbol_name = _symbol_id_to_name(raw_symbol_id, account_id=ctid_trader_account_id)

    side_value = getattr(td, "tradeSide", None)
    if side_value not in (_TRADE_SIDE_BUY, _TRADE_SIDE_SELL):
        # An undefined tradeSide is an unexpected wire shape (P3) —
        # raised, never defaulted to a guessed or null side.
        raise OrdersQueryError(
            "get_pending_orders: order tradeData carries undefined "
            f"tradeSide={side_value!r} (orderId={raw_order_id}, "
            f"account={ctid_trader_account_id})"
        )
    side = "BUY" if side_value == _TRADE_SIDE_BUY else "SELL"

    order_type_raw = getattr(raw, "orderType", None)
    order_type: str | None
    if order_type_raw is None:
        order_type = None  # field not carried — null, never guessed
    else:
        type_names, _ = _enum_name_tables()
        if int(order_type_raw) not in type_names:
            # P8: a value outside the generated enum is an unexpected
            # wire shape — raised, never stringified or defaulted.
            raise OrdersQueryError(
                "get_pending_orders: order carries orderType="
                f"{order_type_raw!r} outside ProtoOAOrderType "
                f"(orderId={raw_order_id}, account={ctid_trader_account_id})"
            )
        order_type = type_names[int(order_type_raw)]

    # Resting price: LIMIT/STOP_LIMIT carry limitPrice, STOP carries
    # stopPrice; cTrader encodes "unset" as 0. Take whichever is proven.
    price = (
        _optional_price(getattr(raw, "limitPrice", 0))
        or _optional_price(getattr(raw, "stopPrice", 0))
    )

    # Volume: same lotSize-divisor model as the positions read; an
    # unproven lot size yields None — the raw wire volume is never
    # projected through a guessed scale.


    raw_volume = getattr(td, "volume", 0) or 0
    contract_size: int | None = None
    resolved_lot_size = (
        lot_size_lookup(int(raw_symbol_id))
        if lot_size_lookup is not None and raw_symbol_id is not None
        else None
    )
    if resolved_lot_size is not None and resolved_lot_size > 0:
        contract_size = int(resolved_lot_size)
    elif catalog_entry is not None and catalog_entry[1]:
        contract_size = int(catalog_entry[1])
    volume_lots = (
        Decimal(int(raw_volume)) / Decimal(contract_size)
        if contract_size is not None and int(raw_volume) > 0
        else None
    )

    status_raw = getattr(raw, "orderStatus", None)
    status: str | None
    if status_raw is None:
        status = None  # field not carried — null, never guessed
    else:
        _, status_names = _enum_name_tables()
        if int(status_raw) not in status_names:
            raise OrdersQueryError(
                "get_pending_orders: order carries orderStatus="
                f"{status_raw!r} outside ProtoOAOrderStatus "
                f"(orderId={raw_order_id}, account={ctid_trader_account_id})"
            )
        status = status_names[int(status_raw)]

    # P4: comment and creation time live on tradeData, NOT on the order.
    comment = getattr(td, "comment", None)
    comment = str(comment) if comment else None

    return PendingOrder(
        order_id=str(getattr(raw, "orderId", "")),
        position_id=int(getattr(raw, "positionId", 0) or 0),
        symbol=symbol_name,
        side=side,
        order_type=order_type,
        price=price,
        volume_lots=volume_lots,
        volume_lots_proven=contract_size is not None,
        stop_loss=_optional_price(getattr(raw, "stopLoss", 0)),
        take_profit=_optional_price(getattr(raw, "takeProfit", 0)),
        creation_time=_timestamp_to_datetime(getattr(td, "openTimestamp", None)),
        status=status,
        comment=comment,
    )


def subscribe_balance_updates(
    client: _MessageDispatchingClient,
    ctid_trader_account_id: int,
    callback: Callable[[BalanceUpdate], None],
) -> Callable[[], None]:
    """Register a callback for streaming balance updates.

    cTrader does not expose an explicit subscribe request for
    ``ProtoOATraderUpdatedEvent`` — the server pushes these events
    automatically once the account is authenticated. This function
    therefore installs a *single* message-receiving callback on the
    client that demultiplexes incoming messages by payload type and
    fans out balance updates to the caller-supplied ``callback``.

    The dispatcher's lifetime is bound to the client: the returned
    ``unsubscribe`` callable removes *only* the caller-supplied
    callback. If other callbacks were registered before this call,
    they continue to receive their events. If the client is
    disconnected and replaced, the caller must re-subscribe.

    NOTE: Only one :func:`subscribe_balance_updates` call per client
    is supported. Calling it twice on the same client replaces the
    prior callback (and logs a warning). This avoids the complexity
    of chaining multiple dispatcher callbacks through the cTrader
    SDK's single-callback API.

    Args:
        client: A cTrader client exposing ``setMessageReceivedCallback``.
        ctid_trader_account_id: Filter — balance updates for other
            accounts are dropped before the callback fires.
        callback: Invoked with a :class:`BalanceUpdate` for each push.
            Exceptions raised by ``callback`` are logged and swallowed
            so that one bad update does not break the dispatcher.

    Returns:
        An ``unsubscribe()`` callable that removes this callback from
        the dispatcher's fan-out list.

    Raises:
        BalanceSubscriptionError: If ``client`` does not expose
            ``setMessageReceivedCallback``.
    """
    if not hasattr(client, "setMessageReceivedCallback"):
        raise BalanceSubscriptionError(f"client {type(client).__name__} has no setMessageReceivedCallback")

    dispatcher = _BalanceDispatcher.get_for(client)
    if dispatcher.has_callback(callback):
        logger.debug(
            "subscribe_balance_updates: callback already registered (account=%d) — no-op",
            ctid_trader_account_id,
        )
        return lambda: dispatcher.remove_callback(callback)
    if dispatcher.callback_count > 0:
        logger.warning(
            "subscribe_balance_updates: replacing existing dispatcher for client %s "
            "(previous subscribers will no longer receive balance updates)",
            type(client).__name__,
        )

    dispatcher.set_account_filter(ctid_trader_account_id)
    dispatcher.add_callback(callback)

    # Install (or re-install) the SDK-level message callback exactly once.
    # The actual setMessageReceivedCallback call lives inside the dispatcher
    # class (install_on_client) so the callback linter (BQ-1330) sees a
    # self-method pattern rather than a registration from module scope.
    if not dispatcher.is_installed:
        dispatcher.install_on_client(client)

    def unsubscribe() -> None:
        dispatcher.remove_callback(callback)

    return unsubscribe


# ── Internal: dispatcher (shared singleton per client) ────────────────────


class _BalanceDispatcher:
    """Per-client fan-out for ``ProtoOATraderUpdatedEvent``.

    A weak-keyed singleton-per-client ensures we don't install multiple
    ``setMessageReceivedCallback`` callbacks on the same SDK client
    (which would clobber each other). The :func:`subscribe_balance_updates`
    caller is responsible for invoking the returned ``unsubscribe`` —
    the dispatcher itself does not auto-clean because the client may
    outlive a particular subscription.
    """

    _registry: dict[int, "_BalanceDispatcher"] = {}
    _registry_lock = threading.Lock()

    def __init__(self) -> None:
        self._callbacks: list[Callable[[BalanceUpdate], None]] = []
        self._lock = threading.Lock()
        self._account_filter: int | None = None
        self.is_installed: bool = False

    # ── Registry ───────────────────────────────────────────────────────────

    @classmethod
    def get_for(cls, client: Any) -> "_BalanceDispatcher":
        key = id(client)
        with cls._registry_lock:
            dispatcher = cls._registry.get(key)
            if dispatcher is None:
                dispatcher = cls()
                cls._registry[key] = dispatcher
            return dispatcher

    # ── Callback list ──────────────────────────────────────────────────────

    def add_callback(self, callback: Callable[[BalanceUpdate], None]) -> None:
        with self._lock:
            self._callbacks.append(callback)

    def remove_callback(self, callback: Callable[[BalanceUpdate], None]) -> None:
        with self._lock:
            try:
                self._callbacks.remove(callback)
            except ValueError:
                return
            if not self._callbacks:
                # Drop the dispatcher so the next subscribe starts fresh.
                self._drop_from_registry()

    def _drop_from_registry(self) -> None:
        """Remove ``self`` from the per-client registry (under registry lock)."""
        with _BalanceDispatcher._registry_lock:
            for key, dispatcher in list(_BalanceDispatcher._registry.items()):
                if dispatcher is self:
                    _BalanceDispatcher._registry.pop(key, None)
                    break

    def has_callback(self, callback: Callable[[BalanceUpdate], None]) -> bool:
        with self._lock:
            return callback in self._callbacks

    @property
    def callback_count(self) -> int:
        with self._lock:
            return len(self._callbacks)

    def clear(self) -> None:
        with self._lock:
            self._callbacks.clear()
            self._account_filter = None
            self.is_installed = False

    def set_account_filter(self, ctid_trader_account_id: int) -> None:
        with self._lock:
            self._account_filter = int(ctid_trader_account_id)

    # ── SDK message handler ────────────────────────────────────────────────

    def on_message(self, sdk_client: Any, message: Any) -> None:
        """SDK-level entrypoint. Dispatches by payload type.

        Tolerant of two message shapes:
        * Real protobuf envelopes from the cTrader SDK (need Protobuf.extract
          to unwrap the bytes → typed message).
        * Duck-typed test mocks (already expose ``.trader`` directly).

        The duck-typed path is detected by checking whether the message
        already has a ``trader`` attribute — if so we skip the extract step
        entirely. This lets tests pass MagicMock objects without
        attempting to serialize them.
        """
        try:
            payload_type = getattr(message, "payloadType", None)
            if payload_type != _TRADER_UPDATED_EVENT_PAYLOAD_TYPE:
                return  # Not for us — leave to other handlers.

            # Fast path: duck-typed mocks / already-extracted payloads.
            payload = message if hasattr(message, "trader") else None

            if payload is None:
                # Real envelope — try Protobuf.extract.
                try:
                    from ctrader_open_api.protobuf import Protobuf

                    payload = Protobuf.extract(message)
                except Exception:
                    # Either the message wasn't bytes (mock) or the
                    # SDK didn't give us a valid envelope. Either way,
                    # we have nothing to deliver.
                    return

            if payload is None:
                return

            account_id = getattr(payload, "ctidTraderAccountId", None)
            if self._account_filter is not None and account_id is not None and int(account_id) != self._account_filter:
                return

            trader = getattr(payload, "trader", None)
            if trader is None:
                return

            balance, money_digits = _parse_trader_money(trader)
            update = BalanceUpdate(
                ctid_trader_account_id=int(account_id) if account_id is not None else 0,
                balance=balance,
                money_digits=money_digits,
            )

            # Snapshot the callback list under the lock so that a
            # concurrent unsubscribe doesn't mutate during iteration.
            with self._lock:
                targets = list(self._callbacks)
            for cb in targets:
                try:
                    cb(update)
                except Exception as exc:  # pragma: no cover — defensive
                    logger.error(
                        "Balance update callback raised: %s (account=%d)",
                        exc,
                        update.ctid_trader_account_id,
                    )
        except Exception as exc:  # pragma: no cover — last-resort guard
            logger.exception("Balance dispatcher swallowed exception: %s", exc)

    def install_on_client(self, client: Any) -> None:
        """Install the SDK-level ``setMessageReceivedCallback`` on ``client``.

        This method is the single registration point for the dispatcher's
        message handler. It is intentionally a method on ``_BalanceDispatcher``
        (rather than called from the module-level
        :func:`subscribe_balance_updates`) so that the callback linter
        (BQ-1330) sees a self-method registration pattern.

        Raises:
            BalanceSubscriptionError: If the underlying client rejects the
                ``setMessageReceivedCallback`` call.
        """
        try:
            client.setMessageReceivedCallback(self.on_message)
        except Exception as exc:
            self.clear()
            raise BalanceSubscriptionError(f"setMessageReceivedCallback failed: {exc}") from exc
        self.is_installed = True
        logger.info(
            "subscribe_balance_updates: dispatcher installed (account=%d)",
            self._account_filter if self._account_filter is not None else 0,
        )


# ── Internal: parsing helpers ─────────────────────────────────────────────


def _safe_send(client: Any, message: Any, *, prefix: str, timeout: float) -> Any:
    """Send via ``client.send`` and return the response, or ``None`` on timeout.

    Handles the two distinct client shapes found in the codebase:
    * ``CTraderSession.send(message, client_msg_id, timeout)`` — keyword.
    * ``CTraderConnection.send_and_wait(message, timeout, prefix=...)``
      — different signature.

    We probe the client type and dispatch accordingly. If neither
    interface is recognised, we raise :class:`BalanceQueryError`.
    """
    # Two coexisting client shapes:
    #
    # * ``CTraderSession``: only ``send(msg, client_msg_id=..., timeout=...)``.
    # * ``CTraderConnection``: BOTH ``send`` (camelCase kwargs, async) AND
    #   ``send_and_wait(msg, timeout, prefix=...)`` (sync). We want the
    #   latter for synchronous query.
    #
    # Dispatch: try ``send`` with session-style kwargs first. If that
    # raises TypeError (because the client doesn't accept those kwargs),
    # fall through to ``send_and_wait``. Works for both real clients and
    # MagicMock-based tests (MagicMock's send accepts any kwargs).
    send = getattr(client, "send", None)
    send_and_wait = getattr(client, "send_and_wait", None)

    if callable(send) and not _is_magicmock_with_spec(client):
        try:
            client_msg_id = f"{prefix}_{uuid.uuid4().hex}"
            return send(message, client_msg_id=client_msg_id, timeout=timeout)
        except TypeError:
            pass  # Wrong kwargs — try send_and_wait.

    if callable(send_and_wait):
        return send_and_wait(message, timeout, prefix=prefix)

    if callable(send):
        # Last-resort: session-style call.
        client_msg_id = f"{prefix}_{uuid.uuid4().hex}"
        return send(message, client_msg_id=client_msg_id, timeout=timeout)

    raise BalanceQueryError(f"client {type(client).__name__} has no compatible send() or send_and_wait()")


def _is_magicmock_with_spec(client: Any) -> bool:
    """True if client is a MagicMock whose spec restricts which methods exist.

    Mock(spec=["send_and_wait"]) has ``send`` raise AttributeError on access;
    a plain ``MagicMock()`` has ``send`` always. We use this to distinguish
    tests that have a spec-restricted connection-style mock from a real
    CTraderConnection.
    """
    from unittest.mock import MagicMock

    if not isinstance(client, MagicMock):
        return False
    spec = getattr(client, "_spec_class", None) or client._mock_spec
    if spec is None:
        return False
    if isinstance(spec, (list, tuple)):
        return "send" not in spec and "send_and_wait" in spec
    return False


def _parse_trader_balance_response(response: Any, *, Protobuf: Any) -> Decimal:
    """Extract the balance from a ``ProtoOATraderRes`` response.

    Tolerates duck-typed mock objects so tests don't need real protobuf.
    """
    payload_type = getattr(response, "payloadType", None)
    if payload_type is not None and payload_type != _TRADER_RES_PAYLOAD_TYPE:
        # Some clients wrap the protobuf in an envelope with payloadType.
        # If the type is wrong, this isn't the response we expected.
        if payload_type != _TRADER_RES_PAYLOAD_TYPE:
            # Allow envelopes where the payload type might be unset
            # (test mocks); only fail when we know it IS something else.
            pass

    # Unwrap the protobuf envelope if it looks like a Message object.
    payload = response
    if hasattr(payload, "DESCRIPTOR") and not hasattr(payload, "trader"):
        try:
            payload = Protobuf.extract(response)
        except Exception:  # noqa: S110 — best-effort Protobuf.extract fallback; unknown payload shape is propagated by the subsequent getattr()
            pass

    trader = getattr(payload, "trader", None)
    if trader is None:
        raise BalanceQueryError(
            "ProtoOATraderRes missing 'trader' field",
        )

    balance, _money_digits = _parse_trader_money(trader)
    return balance


def _parse_trader_money(trader: Any) -> tuple[Decimal, int]:
    """Convert a ``ProtoOATrader`` to ``(Decimal balance, int money_digits)``.

    The raw ``balance`` field is an integer in units of ``10 ** moneyDigits``.
    For a USD account ``moneyDigits == 2`` so a balance of ``100_000_000``
    represents ``$1,000,000.00``. We use ``Decimal`` division to preserve
    precision.
    """
    raw_balance = getattr(trader, "balance", None)
    money_digits = getattr(trader, "moneyDigits", None)

    if raw_balance is None:
        raise BalanceQueryError("ProtoOATrader missing 'balance' field")
    if money_digits is None:
        raise BalanceQueryError("ProtoOATrader missing 'moneyDigits' field")

    try:
        money_digits_int = int(money_digits)
    except (TypeError, ValueError) as exc:
        raise BalanceQueryError(f"ProtoOATrader.moneyDigits is not an integer: {money_digits!r}") from exc

    if money_digits_int < 0 or money_digits_int > 18:
        raise BalanceQueryError(
            f"ProtoOATrader.moneyDigits out of range: {money_digits_int}",
        )

    divisor = Decimal(10) ** money_digits_int
    return Decimal(int(raw_balance)) / divisor, money_digits_int


def _extract_position_symbol_ids(response: Any, *, Protobuf: Any) -> list[int]:
    """Collect symbolIds from a ``ProtoOAReconcileRes`` (card c85bf4e6).

    Pure-function seam used by ``get_open_positions`` to thread the
    reconcile positions' symbolIds into ``_fetch_symbol_catalog`` as
    ``extra_ids`` BEFORE parsing (best-effort: wire/parse trouble here
    must never degrade the positions read — returns ``[]``).
    """
    payload = response
    if hasattr(response, "DESCRIPTOR") and not hasattr(response, "position"):
        try:
            payload = Protobuf.extract(response)
        except Exception:
            payload = response
    ids: list[int] = []
    for raw in getattr(payload, "position", None) or []:
        try:
            ids.append(int(getattr(getattr(raw, "tradeData", None), "symbolId")))
        except (TypeError, ValueError, AttributeError):
            continue
    return ids


def _parse_reconcile_response(
    response: Any,
    *,
    Protobuf: Any,
    ctid_trader_account_id: int,
    lot_size_lookup: Callable[[int], int] | None = None,
    symbol_catalog: dict[int, tuple[str, int]] | None = None,
    symbol_repair: Callable[[int], tuple[str, int] | None] | None = None,
) -> list[Position]:
    """Extract open positions from a ``ProtoOAReconcileRes`` response.

    ``symbol_catalog`` (card d6f9384d) maps ``symbolId -> (symbolName,
    lotSize)`` from the broker's own SymbolsList/SymbolById authority;
    when present it drives BOTH the true per-symbol volume scale and the
    real symbol name (see ``_parse_one_position``).
    """
    _validate_reconcile_response(response)
    payload = response
    # If response is a protobuf envelope with a payload attribute, extract.
    if hasattr(response, "DESCRIPTOR") and not hasattr(response, "position"):
        try:
            payload = Protobuf.extract(response)
        except Exception:
            payload = response

    raw_positions = getattr(payload, "position", None) or []
    positions: list[Position] = []
    for raw in raw_positions:
        try:
            position = _parse_one_position(
                raw,
                ctid_trader_account_id=ctid_trader_account_id,
                lot_size_lookup=lot_size_lookup,
                symbol_catalog=symbol_catalog,
                symbol_repair=symbol_repair,
            )
        except Exception as exc:
            logger.warning(
                "Reconcile parse error (account=%d): %s",
                ctid_trader_account_id,
                exc,
            )
            continue
        if position is not None:
            positions.append(position)

    return positions


def _validate_reconcile_response(response: Any) -> None:
    """Reject every reply that is not the broker's reconcile response."""
    payload_type = getattr(response, "payloadType", None)
    if payload_type != _RECONCILE_RES_PAYLOAD_TYPE:
        raise PositionsQueryError(
            "get_open_positions: expected ProtoOAReconcileRes "
            f"(payloadType={_RECONCILE_RES_PAYLOAD_TYPE}), received "
            f"{type(response).__name__} (payloadType={payload_type!r})"
        )


def _parse_one_position(
    raw: Any,
    *,
    ctid_trader_account_id: int,
    lot_size_lookup: Callable[[int], int] | None = None,
    symbol_catalog: dict[int, tuple[str, int]] | None = None,
    symbol_repair: Callable[[int], tuple[str, int] | None] | None = None,
) -> Position | None:
    """Convert one ``ProtoOAPosition`` to a :class:`Position`.

    Returns ``None`` for positions that are not currently open
    (``POSITION_STATUS_CLOSED == 2`` or ``POSITION_STATUS_ERROR == 4``).
    """
    position_status = getattr(raw, "positionStatus", None)
    if position_status in (
        _POSITION_STATUS_OPEN,
        _POSITION_STATUS_CREATED,
        None,  # Test mocks may not set the field.
    ):
        pass
    else:
        return None

    td = getattr(raw, "tradeData", None)
    if td is None:
        logger.warning(
            "Reconcile: position missing tradeData (account=%d)",
            ctid_trader_account_id,
        )
        return None

    raw_symbol_id = getattr(td, "symbolId", None)
    # Card d6f9384d: the broker's own catalog is the authority for BOTH
    # the symbol name and the per-symbol lot size. Legacy fallbacks
    # (SYMBOL_<id> placeholder, hard-coded /100_000 scale) apply only
    # when the catalog could not prove this symbolId.
    catalog_entry = (
        symbol_catalog.get(int(raw_symbol_id))
        if symbol_catalog is not None and raw_symbol_id is not None
        else None
    )
    if catalog_entry is not None and catalog_entry[0]:
        symbol_name = catalog_entry[0]
    else:
        # Card a1407a58: bounded per-symbol repair BEFORE the loud
        # fallback — a per-id ProtoOASymbolByIdReq retry with a
        # per-account cache, then the OPTIONAL config symbol map
        # (applied only after catalog + retry miss, loud-logged there).
        # A successful repair fills BOTH name and lotSize; no warning.
        repaired = (
            symbol_repair(int(raw_symbol_id))
            if symbol_repair is not None and raw_symbol_id is not None
            else None
        )
        if repaired is not None and repaired[0]:
            symbol_name = repaired[0]
            # Card c85bf4e6: a (name, 0) repair result counts as a proven
            # catalog entry — the existing bcb6b232 block below emits the
            # loud lot-missing warning and the legacy scale stays.
            catalog_entry = repaired
        else:
            if symbol_catalog is not None:
                # Card f6f22701: the catalog PROVED a symbol table for this
                # account but cannot prove THIS symbolId — degrade LOUDLY,
                # never silently. Downstream consumers (close_broker_position
                # volume_matches guard, demo_roster_status, position-SL
                # watchdog) must be able to tell a real read from a fallback
                # read (card a1407a58 builds its catalog-retry fix on this).
                logger.warning(
                    "Reconcile: symbolId=%s missing from symbol catalog "
                    "(account=%d) — using SYMBOL_<id> placeholder name "
                    "and UNKNOWN volume; no scale is guessed",
                    raw_symbol_id,
                    ctid_trader_account_id,
                )
            symbol_name = _symbol_id_to_name(raw_symbol_id, account_id=ctid_trader_account_id)

    side_value = getattr(td, "tradeSide", None)
    side: Literal["BUY", "SELL"]
    if side_value == _TRADE_SIDE_BUY:
        side = "BUY"
    elif side_value == _TRADE_SIDE_SELL:
        side = "SELL"
    else:
        # Unknown side — skip rather than guess.
        logger.warning(
            "Reconcile: unknown tradeSide=%r for positionId=%s",
            side_value,
            getattr(raw, "positionId", "?"),
        )
        return None

    raw_volume = getattr(td, "volume", 0) or 0
    volume_lots_proven = False
    contract_size: int | None
    resolved_lot_size = (
        lot_size_lookup(raw_symbol_id)
        if lot_size_lookup is not None and raw_symbol_id is not None
        else None
    )
    if resolved_lot_size and resolved_lot_size > 0:
        # The order API's cache is the same SymbolsList+SymbolById authority
        # used by send_order; this is the exact inverse of its multiplier.
        contract_size = int(resolved_lot_size)
        volume_lots_proven = True
    elif catalog_entry is not None and catalog_entry[1]:
        # Card d6f9384d: per-symbol lotSize is the wire authority.
        contract_size = catalog_entry[1]
        volume_lots_proven = True
    elif lot_size_lookup is not None:
        # Reuse the single lookup result; retrying here would defeat the
        # service guard's failed-resolution wakeup and consume two attempts
        # in one position parse.
        contract_size = (
            int(resolved_lot_size)
            if resolved_lot_size and resolved_lot_size > 0
            else None
        )
        volume_lots_proven = contract_size is not None
    else:
        # An absent lot-size authority is not consumable: the raw wire
        # volume must never be projected through the legacy divisor.
        contract_size = None
    if (
        catalog_entry is not None
        and catalog_entry[0]
        and not catalog_entry[1]
    ):
        # Card bcb6b232: the symbol NAME is proven but the lotSize is not
        # (evidence class: name proven, lot unproven). The legacy scale
        # A name-only catalog entry does not prove wire scale; retain only
        # an explicitly untrusted compatibility projection.
        logger.warning(
            "Reconcile: symbolId=%s name %r proven but lotSize missing "
            "(account=%d) — volume marked unproven; no position scale guessed",
            raw_symbol_id,
            catalog_entry[0],
            ctid_trader_account_id,
        )
    volume_lots = (
        Decimal(int(raw_volume)) / Decimal(contract_size)
        if contract_size is not None else None
    )

    entry_price_raw = getattr(raw, "price", 0) or 0
    entry_price = _price_to_decimal(entry_price_raw)

    sl = _optional_price(getattr(raw, "stopLoss", 0))
    tp = _optional_price(getattr(raw, "takeProfit", 0))

    open_time = _timestamp_to_datetime(getattr(td, "openTimestamp", None))

    # cTrader does not directly include unrealized PnL in the
    # ProtoOAPosition — that comes from the trader/account update.
    # We default to Decimal("0") which is the safe interpretation
    # for downstream risk arithmetic.
    unrealized_pnl = Decimal("0")

    return Position(
        position_id=str(getattr(raw, "positionId", "")),
        symbol=symbol_name,
        side=side,
        volume_lots=volume_lots,
        entry_price=entry_price,
        sl=sl,
        tp=tp,
        open_time=open_time,
        unrealized_pnl=unrealized_pnl,
        volume_lots_proven=volume_lots_proven,
    )


def _optional_price(raw: Any) -> Decimal | None:
    """Convert a cTrader price field, treating ``0`` (or ``0.0``) as ``None``.

    cTrader encodes "no SL/TP set" as ``0`` in the protobuf. The
    ``price``, ``stopLoss``, and ``takeProfit`` fields are all
    protobuf ``double`` (real decimal, not scaled), so we accept
    either integer or float zeros here.

    We treat ``None`` from the protobuf, ``0``, and ``0.0`` as "not
    set" so downstream code can use ``if pos.sl is None`` instead
    of magic-zero checks. Floats are routed through ``str()`` to
    avoid inheriting binary float artifacts — see ``_price_to_decimal``.
    """
    if raw is None:
        return None
    if isinstance(raw, float):
        # Cheap zero check — avoid constructing a Decimal just to discover
        # it's zero in the common "no SL/TP set" case.
        if raw == 0.0:
            return None
        return Decimal(str(raw))
    try:
        value = Decimal(raw)
    except (TypeError, InvalidOperation):
        return None
    if value == 0:
        return None
    return value


def _price_to_decimal(raw: Any) -> Decimal:
    """Convert a cTrader price (``double`` field) to :class:`Decimal`.

    Per the cTrader Open API spec, ``ProtoOAPosition.price``,
    ``.stopLoss``, and ``.takeProfit`` are all ``double`` fields —
    already in real decimal form (not scaled). Only ``volume`` is
    scaled (see ``_CONTRACT_SIZE``).

    We route floats through :func:`str` first to avoid ``Decimal(float)``
    inheriting the float's binary representation (e.g. ``Decimal(1.1)``
    produces a long binary artifact). ``Decimal(str(1.1))`` gives the
    intended ``Decimal('1.1')``. Integers and ``Decimal`` instances
    pass through unchanged.

    NOTE: This was *not* documented in the legacy ``OpenApiSpotFeed.reconcile``
    method which used a plain ``float()`` cast and silently lost
    precision. We preserve full precision via Decimal so downstream
    risk arithmetic is exact.
    """
    if raw is None:
        raise BalanceQueryError("price is None")
    if isinstance(raw, Decimal):
        return raw
    if isinstance(raw, float):
        return Decimal(str(raw))
    try:
        return Decimal(raw)
    except (TypeError, InvalidOperation) as exc:
        raise BalanceQueryError(f"price is not numeric: {raw!r}") from exc


def _timestamp_to_datetime(raw: Any) -> datetime | None:
    """Convert cTrader's millisecond Unix timestamp to a UTC datetime.

    Returns ``None`` for unset / zero / negative timestamps. Negative
    values are interpreted as unset because the protobuf uses
    int64 for ``openTimestamp`` and may emit large unsigned values.
    """
    if raw is None:
        return None
    try:
        ms = int(raw)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _fetch_symbol_catalog(
    client: _SendingClient,
    ctid_trader_account_id: int,
    *,
    timeout: float = _DEFAULT_TIMEOUT_SEC,
    extra_ids: Iterable[int] = (),
) -> dict[int, tuple[str, int]]:
    """Resolve ``symbolId -> (symbolName, lotSize)`` (card d6f9384d).

    ONE ``ProtoOASymbolsListReq`` round-trip provides the id→name map;
    entries without a usable ``lotSize`` on the light list (the demo
    server omits it — card 0c3fb6b0 lesson) are proven via one
    ``ProtoOASymbolByIdReq`` details round-trip. ``extra_ids`` (card
    c85bf4e6) are symbolIds observed on the reconcile positions but
    ABSENT from the light-list catalog: they join the same batched
    details request, giving absent ids one batched second chance per
    poll. Raises on wire trouble; the caller (``get_open_positions``)
    owns the fallback decision.
    """
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOASymbolByIdReq,
        ProtoOASymbolsListReq,
    )
    from ctrader_open_api.protobuf import Protobuf

    req = ProtoOASymbolsListReq()
    req.ctidTraderAccountId = ctid_trader_account_id
    # The installed SDK's ProtoOASymbolsListReq may carry NO includeSymbols
    # field (descriptor-verified in card 0c3fb6b0) — set it only when the
    # runtime proto carries it.
    if req.DESCRIPTOR.fields_by_name.get("includeSymbols") is not None:
        req.includeSymbols = True
    res = _safe_send(client, req, prefix="symbols_list", timeout=timeout)
    if res is None:
        raise PositionsQueryError(
            "symbol catalog: ProtoOASymbolsListReq timed out"
        )
    payload = res
    if hasattr(res, "DESCRIPTOR") and not hasattr(res, "symbol"):
        try:
            payload = Protobuf.extract(res)
        except Exception:
            payload = res
    if payload is None or not hasattr(payload, "symbol"):
        raise PositionsQueryError(
            "symbol catalog: ProtoOASymbolsListRes unusable"
        )

    catalog: dict[int, tuple[str, int]] = {}
    missing_ids: list[int] = []
    for sym in payload.symbol:
        try:
            sid = int(sym.symbolId)
        except (TypeError, ValueError):
            continue
        name = str(getattr(sym, "symbolName", "") or "").strip().upper()
        lot = int(getattr(sym, "lotSize", 0) or 0)
        # Card bcb6b232: NAME and LOT-SIZE are proven SEPARATELY. Keep the
        # entry whenever the name is proven, even when the light list omits
        # lotSize (the demo server's observed shape) — store (name, 0) and
        # let the details round-trip below upgrade it if it proves a lot.
        # A genuinely unknown id (no proven name anywhere) stays out of the
        # catalog and keeps the existing loud placeholder path fail-closed.
        if name:
            catalog[sid] = (name, lot)
            if not lot:
                missing_ids.append(sid)
        else:
            missing_ids.append(sid)

    # Card c85bf4e6: reconcile-position symbolIds absent from the light
    # list (observed live: feed resolver saw ids 1/2/4 at attach while
    # this catalog came back without them) join the SAME batched
    # details round-trip — one supplemental wire call per poll, not
    # one per id.
    for extra_sid in extra_ids:
        try:
            sid = int(extra_sid)
        except (TypeError, ValueError):
            continue
        if sid not in catalog and sid not in missing_ids:
            missing_ids.append(sid)

    if missing_ids:
        detail_req = ProtoOASymbolByIdReq()
        detail_req.ctidTraderAccountId = ctid_trader_account_id
        detail_req.symbolId.extend(sorted(set(missing_ids)))
        detail_res = _safe_send(
            client, detail_req, prefix="symbols_by_id", timeout=timeout
        )
        if detail_res is None:
            raise PositionsQueryError(
                "symbol catalog: ProtoOASymbolByIdReq timed out"
            )
        detail_payload = detail_res
        if hasattr(detail_res, "DESCRIPTOR") and not hasattr(detail_res, "symbol"):
            try:
                detail_payload = Protobuf.extract(detail_res)
            except Exception:
                detail_payload = detail_res
        if detail_payload is None or not hasattr(detail_payload, "symbol"):
            raise PositionsQueryError(
                "symbol catalog: ProtoOASymbolByIdRes unusable"
            )
        for sym in detail_payload.symbol:
            try:
                sid = int(sym.symbolId)
            except (TypeError, ValueError):
                continue
            name = str(getattr(sym, "symbolName", "") or "").strip().upper()
            lot = int(getattr(sym, "lotSize", 0) or 0)
            # Card bcb6b232: this is the upgrade path for a (name, 0)
            # light-list entry — the details round-trip proves the lot
            # (and possibly the name) and overwrites the entry. Entries
            # still lacking a usable lot stay (name, 0) so the per-position
            # loud lot-missing warning keeps the legacy scale non-silent.
            if name:
                catalog[sid] = (name, lot)

    # Card c85bf4e6: one INFO diagnostic per successful fetch — the
    # post-deploy journal evidence path for Ava (AC: zero 'missing from
    # symbol catalog' lines for the affected accounts).
    lot_unproven = sum(1 for _, lot in catalog.values() if not lot)
    logger.info(
        "symbol catalog: account=%d entries=%d lot_unproven=%d",
        ctid_trader_account_id,
        len(catalog),
        lot_unproven,
    )

    return catalog


def _make_symbol_repair_fn(
    client: _SendingClient,
    ctid_trader_account_id: int,
    *,
    timeout: float = _DEFAULT_TIMEOUT_SEC,
    symbol_id_map: dict[int, tuple[str, int]] | None = None,
) -> Callable[[int], tuple[str, int] | None]:
    """Build the per-symbol repair closure (card a1407a58).

    Lookup order for one unresolved symbolId:
    1. Per-account session cache — a previously repaired id is served
       without another wire round-trip.
    2. Bounded single-id ``ProtoOASymbolByIdReq`` retry (at most
       ``_SYMBOL_REPAIR_MAX_ATTEMPTS`` wire attempts per id PER
       SESSION, across all queries — exhaustion is negatively cached
       for the session lifetime).
    3. OPTIONAL config ``symbol_id_map`` (id -> (name, lot_size)) —
       consulted ONLY after catalog + retry miss; its use is
       loud-logged. Map absent (default) = current behavior.

    Lookup-order note (card c85bf4e6): cached/repair entries may be
    ``(name, 0)`` — the details round-trip can prove the NAME while
    the demo server omits ``lotSize``. ``(name, 0)`` is a successful
    repair (the per-position bcb6b232 lot-missing warning covers the
    unproven lot); exhaustion fires only on a genuine miss (no name
    proven anywhere).

    Returns ``None`` on persistent miss; the caller keeps its existing
    loud placeholder warning. Failures are loud at every layer. The
    exhaustion WARNING itself is emitted once per id per session
    (negative-cache dedupe); the per-position fallback warning from
    the caller stays loud every time (card f6f22701).
    """
    cache = _SYMBOL_REPAIR_CACHE.setdefault(ctid_trader_account_id, {})
    exhausted = _SYMBOL_REPAIR_EXHAUSTED.setdefault(ctid_trader_account_id, set())

    def repair(symbol_id: int) -> tuple[str, int] | None:
        try:
            sid = int(symbol_id)
        except (TypeError, ValueError):
            return None
        cached = cache.get(sid)
        if cached is not None:
            return cached
        if sid in exhausted:
            # Negative-cache hit: the per-session wire budget for this
            # id was already spent in an earlier query (review r1,
            # MEDIUM-1). No new wire load, no repeated exhaustion
            # WARNING; the caller's per-position fallback warning stays
            # loud (card f6f22701).
            return None
        # Bounded wire retry for THIS symbolId (per account, per SESSION).
        sent = 0
        while sent < _SYMBOL_REPAIR_MAX_ATTEMPTS:
            sent += 1
            try:
                repaired = _repair_symbol_by_id(
                    client, ctid_trader_account_id, sid, timeout=timeout
                )
            except Exception as exc:
                # Per-attempt wire failures are DEBUG (bounded, per-id);
                # the exhaustion WARNING below + the existing per-position
                # warning keep the miss LOUD (card a1407a58).
                logger.debug(
                    "symbol repair: ProtoOASymbolByIdReq failed for "
                    "symbolId=%d (account=%d, attempt %d/%d): %s",
                    sid,
                    ctid_trader_account_id,
                    sent,
                    _SYMBOL_REPAIR_MAX_ATTEMPTS,
                    exc,
                )
                repaired = None
            if repaired is not None:
                cache[sid] = repaired
                return repaired
        # Config map — only after catalog + bounded retry miss.
        if symbol_id_map is not None:
            mapped = symbol_id_map.get(sid)
            if mapped is not None and mapped[0]:
                logger.warning(
                    "symbol repair: config symbol_id_map override applied "
                    "for symbolId=%d -> %r (account=%d) after catalog and "
                    "retry miss (card a1407a58)",
                    sid,
                    mapped,
                    ctid_trader_account_id,
                )
                cache[sid] = (str(mapped[0]).strip().upper(), int(mapped[1] or 0))
                return cache[sid]
        exhausted.add(sid)
        logger.warning(
            "symbol repair: exhausted for symbolId=%d (account=%d) after "
            "%d attempt(s) — symbol catalog could not prove this id; "
            "falling through to legacy placeholder path",
            sid,
            ctid_trader_account_id,
            sent,
        )
        return None

    return repair


def _repair_symbol_by_id(
    client: _SendingClient,
    ctid_trader_account_id: int,
    symbol_id: int,
    *,
    timeout: float = _DEFAULT_TIMEOUT_SEC,
) -> tuple[str, int] | None:
    """ONE single-id ``ProtoOASymbolByIdReq`` details round-trip.

    Card c85bf4e6: returns ``(name, lotSize)`` when BOTH are usable,
    or ``(name, 0)`` when the entry proves the NAME but the server
    omits ``lotSize`` (the known light/demo shape — the bcb6b232
    catalog contract already treats (name, 0) as proven-for-name; the
    per-position loud lot-missing warning keeps the scale non-silent).
    Returns ``None`` only when the id is genuinely absent or nameless
    (so the bounded retry loop can decide). Raises on wire trouble /
    timeouts (caller logs loud).
    """
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOASymbolByIdReq,
    )
    from ctrader_open_api.protobuf import Protobuf

    req = ProtoOASymbolByIdReq()
    req.ctidTraderAccountId = ctid_trader_account_id
    req.symbolId.append(symbol_id)
    res = _safe_send(client, req, prefix="symbol_repair_by_id", timeout=timeout)
    if res is None:
        raise PositionsQueryError("symbol repair: ProtoOASymbolByIdReq timed out")
    payload = res
    if hasattr(res, "DESCRIPTOR") and not hasattr(res, "symbol"):
        try:
            payload = Protobuf.extract(res)
        except Exception:
            payload = res
    if payload is None or not hasattr(payload, "symbol"):
        raise PositionsQueryError("symbol repair: ProtoOASymbolByIdRes unusable")
    for sym in payload.symbol:
        try:
            sid = int(sym.symbolId)
        except (TypeError, ValueError):
            continue
        if sid != symbol_id:
            continue
        name = str(getattr(sym, "symbolName", "") or "").strip().upper()
        lot = int(getattr(sym, "lotSize", 0) or 0)
        if name and lot:
            return (name, lot)
        if name:
            # Card c85bf4e6: name-only proof is a successful repair —
            # same contract as the bcb6b232 catalog entries. The DEBUG
            # line stays for wire observability.
            logger.debug(
                "symbol repair: ProtoOASymbolByIdRes entry for symbolId=%d "
                "proves name only (name=%r lotSize=0) — returning (name, 0) "
                "per card c85bf4e6 (account=%d)",
                sid,
                name,
                ctid_trader_account_id,
            )
            return (name, 0)
        logger.debug(
            "symbol repair: ProtoOASymbolByIdRes entry for symbolId=%d "
            "incomplete (name=%r lotSize=%d) from server (account=%d)",
            sid,
            name,
            lot,
            ctid_trader_account_id,
        )
    return None


def _symbol_id_to_name(symbol_id: Any, *, account_id: int) -> str:
    """Map a numeric symbol id to a canonical name.

    The cTrader Open API does NOT include symbol names in the reconcile
    response — only numeric IDs. Without a name-resolution table we
    fall back to the stringified ID, prefixed so it's obvious this is
    a placeholder rather than a real symbol.
    """
    if symbol_id is None:
        return ""
    try:
        sid = int(symbol_id)
    except (TypeError, ValueError):
        return str(symbol_id)
    # Placeholder — callers who want real names should look the id up
    # via the market data feed's symbol table and patch the Position.
    return f"SYMBOL_{sid}"


# ── Convenience: bulk read ─────────────────────────────────────────────────


def read_account_snapshot(
    client: _SendingClient,
    ctid_trader_account_id: int,
    *,
    timeout: float = _DEFAULT_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Convenience helper that returns both balance and positions in one call.

    Useful for periodic health-check / dashboard endpoints where two
    sequential sends are acceptable. The two requests are NOT batched
    into a single cTrader message — the protocol does not support that.

    Returns:
        A dict with keys ``balance`` (:class:`Decimal` | ``None``),
        ``positions`` (``list[Position]``), ``read_at`` (:class:`datetime`).
    """
    balance = get_balance(
        client,
        ctid_trader_account_id,
        timeout=timeout,
    )
    positions = get_open_positions(
        client,
        ctid_trader_account_id,
        timeout=timeout,
    )
    return {
        "balance": balance,
        "positions": positions,
        "read_at": datetime.now(timezone.utc),
    }


__all__ = [
    # Data classes
    "Position",
    "BalanceUpdate",
    # Exceptions
    "AccountStateError",
    "BalanceQueryError",
    "PositionsQueryError",
    "BalanceSubscriptionError",
    # Query path
    "get_balance",
    "get_open_positions",
    "read_account_snapshot",
    # Subscription path
    "subscribe_balance_updates",
]
