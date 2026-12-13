"""SessionOrderApi — order submission on THE broker-owned cTrader session.

RULE #1 (Owner 2026-11-17T15:36Z): ONE cTrader connection, ENTIRE SERVER.
This module NEVER opens a session, builds credentials, or touches a
transport: it rides whichever duck-typed session object it is handed
(the same pattern as :mod:`adapters.ctrader.account_state`). It lives in
the ADAPTER package on purpose — the ``ctrader_broker`` package must stay
adapter-import-free (tests/unit/ctrader_broker/test_failclosed.py guards
that invariant).

Card b761beaf A4 surface (r2 rework per Rin r1):

* ``send_order(symbol, side, type, volume_lots, ...)`` — builds a real
  ``ProtoOANewOrderReq`` (market or limit, inline SL/TP), correlates the
  outcome via ``clientOrderId`` echoed inside the EXECUTION_EVENT /
  ORDER_ERROR_EVENT payloads (the proven pattern in
  ``adapters/ctrader/execution_event_handler.py``), and returns a plain
  dict verdict.
* ``register_order_callback("on_order_filled"|"on_order_rejected", cb)``
  — every TERMINAL execution/error event also fans out to the stored
  callbacks with ``(order_ns, payload)``; ``session_owner`` binds these
  to ``emit_order_filled`` / ``emit_order_rejected`` → hub → client.
* TERMINAL-ONLY resolution (rin-r1 HIGH-1): ONLY ORDER_FILLED / ORDER_ERROR
  resolve a pending entry (result + pop + waiter wake + callback).
  ORDER_ACCEPTED(2) / ORDER_PARTIAL_FILL(11) are PROGRESS — they update
  last-known state on the pending entry and the entry STAYS registered
  for the terminal event that follows (same contract as
  ``execution_event_handler.py``). A LIMIT lifecycle starts at
  ORDER_ACCEPTED, so resolving at ACCEPT time would drop every fill.

Wire facts (verified against the installed SDK at build time):
  payload types EXECUTION=2126, ORDER_ERROR=2132 (2151 is
  GET_CTID_PROFILE_BY_TOKEN_REQ — NOT an error event);
  ``ProtoOAExecutionType`` members are PLAIN INTS (ORDER_FILLED=3) and
  are resolved by NAME, never hardcoded;
  prices on the ORDER surface (NewOrderReq stopLoss/takeProfit/
  limitPrice, ExecutionEvent/Position price) are ABSOLUTE DOUBLES in
  this SDK generation (descriptor-verified 2026-11-20, card 0c3fb6b0
  r2: the old ×10**5 scaling sent SL=108350.0 and the server refused
  every order with TRADING_BAD_STOPS; spot events REMAIN ×10**5).

Card 0b27abc1 r3 (SEV-1, supersedes the b761beaf r3 ×10^7 ruling):
  wire VOLUME is ``lots × lotSize`` with the PER-SYMBOL lotSize from
  ProtoOASymbolsListRes — 100_000 units/lot for FX majors, 100 for
  XAUUSD, 5_000 for XAGUSD — NOT a universal ×10^7 proto-cents
  constant. Ground truth (live fills 2026-11-20 09:25-09:30Z, journal
  + relay corroborated): under ×10^7, 0.01 "lots" filled as 1.0 lot
  EURUSD and 0.74 "lots" as 74 lots USDJPY; the account_state relay
  decodes FX wire volume /10^5 and the closed-trade balance delta
  (+20.24) matches. Fail-closed: an order/close whose per-symbol lot
  size is unresolved is refused — NOTHING is sent.

Fail-loud semantics: handler-registration failures RAISE (no silent
naked path); naked orders (no sl AND no tp) are refused here too — the
owner ruling (card b9f08e6f) holds at every tier; an order whose
execution event never arrives returns the INDETERMINATE verdict
(``reason="indeterminate_no_execution_event"``) mirroring card ce6de98d
— never a fabricated fill.

Card af0b0301 (fill-ack gap): intent idempotency + late-terminal relay +
clean-shutdown sweep. An order intent (open or close) may carry a stable
``intent_id``; the broker keeps an intent registry keyed by it and a
same-id call NEVER routes a second wire request — it returns the
awaited/recorded verdict. Intent-keyed pending entries STAY correlated
after the waiter timeout, so a late terminal event still records its
verdict (relay callbacks fire exactly once) and resolves any future
same-intent caller with fill/reject + position_id. ``shutdown()`` wakes
every pending waiter immediately with an explicit indeterminate-shutdown
verdict (never a fabricated fill) so SIGTERM teardown completes clean.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Callable
from uuid import uuid4

from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAAmendPositionSLTPReq,
    ProtoOAClosePositionReq,
    ProtoOANewOrderReq,
    ProtoOAReconcileReq,
    ProtoOASymbolByIdReq,
    ProtoOASymbolsListReq,
)
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
    PROTO_OA_EXECUTION_EVENT,
    PROTO_OA_ORDER_ERROR_EVENT,
    ProtoOAExecutionType,
    ProtoOAOrderType,
    ProtoOATradeSide,
)
from ctrader_open_api.protobuf import Protobuf

# Request-class error for shape refusals (rin-r1 LOW-3): the naked-order
# gate must surface as wire E_BAD_REQUEST (BrokerBadRequestError.code),
# not E_INTERNAL. Import direction adapters → ctrader_broker.errors is
# safe: errors.py is stdlib-only and the fail-closed confinement guard
# (test_failclosed) restricts the REVERSE direction only.
from ctrader_broker.errors import BrokerBadRequestError, WrongSideSLRefused

logger = logging.getLogger("ayumi.broker.broker_order_state")

#: Raw-price wire encoding note (card 0c3fb6b0): price fields on the
#: ORDER surface (NewOrderReq.limitPrice/stopLoss/takeProfit, Position
#: .price, Deal.executionPrice) are ABSOLUTE DOUBLES in this SDK
#: generation — NO scaling is applied or needed (descriptor-verified;
#: see docs/diagnoses/0c3fb6b0-order-path.md). SpotEvent bid/ask remain
#: scaled uint64 ticks, not prices.
_SYMBOLS_TIMEOUT_S = 15.0
#: ONE reconcile round-trip bound for the close path (card 0b27abc1 r3):
#: resolves the position's symbolId + true wire volume for the per-symbol
#: lot-size lookup and the full-close equality guard.
_RECONCILE_TIMEOUT_S = 10.0
#: Full-close equality tolerance in lots (Decimal-safe, card 0b27abc1 r3):
#: requested vs reconcile-derived position lots must match within 1e-6.
_LOTS_EQUAL_TOL = Decimal("0.000001")

#: Terminal execution types resolved BY NAME at import (plain-int enums).
_ORDER_FILLED = ProtoOAExecutionType.Value("ORDER_FILLED")
_ORDER_REJECTED = ProtoOAExecutionType.Value("ORDER_REJECTED")
#: PROGRESS types (rin-r1 HIGH-1): update pending state, NEVER resolve.
_ORDER_ACCEPTED = ProtoOAExecutionType.Value("ORDER_ACCEPTED")
_ORDER_PARTIAL_FILL = ProtoOAExecutionType.Value("ORDER_PARTIAL_FILL")

_TERMINAL_CALLBACKS = ("on_order_filled", "on_order_rejected")

_SIDE_BY_VALUE = {1: "buy", 2: "sell"}


def _side_name(side: Any) -> str:
    """Normalize a trade side to 'buy'/'sell' (accepts ints, enums, str)."""
    if isinstance(side, bool):
        raise ValueError(f"invalid order side {side!r}")
    if isinstance(side, int):
        name = _SIDE_BY_VALUE.get(side)
    else:
        name = getattr(side, "name", None) or str(side)
        name = str(name).strip().lower()
    if name == "long":
        name = "buy"
    if name == "short":
        name = "sell"
    if name not in ("buy", "sell"):
        raise ValueError(f"invalid order side {side!r}")
    return name


def _first(*values: Any) -> Any:
    """First truthy value (proto zero-fields read as 0/''/None)."""
    for v in values:
        if v:
            return v
    return None


class SessionOrderApi:
    """Duck-typed order API over ONE cTrader session (no credentials).

    Mirrors the ``account_state`` module style: the session is passed in,
    nothing here connects, authenticates, or stores credentials.
    """

    def __init__(self, session: Any, account_id: int) -> None:
        self._session = session
        self._account_id = int(account_id)
        # name → symbolId; invalidated on reconnect (on_reconnect) and
        # lazily re-resolved when empty. Tests may seed this directly
        # (internal override seam) to skip the SymbolsList round-trip.
        self._symbol_ids: dict[str, int] = {}
        # Card 0b27abc1 r3: per-symbol lot sizes (wire authority, units
        # per 1.0 lot) populated from ProtoOASymbolsListRes alongside
        # _symbol_ids and keyed BOTH by the upper-normalized name (the
        # send_order path) AND by the int symbolId (the close reconcile
        # path, which knows only the id). Same invalidation contract as
        # _symbol_ids: cleared on reconnect, lazily re-filled.
        self._symbol_lots: dict[Any, int] = {}
        # Symbol display precision for order-side absolute-double prices.
        self._symbol_digits: dict[Any, int] = {}
        # Card 787e1cae cold-start instrumentation: monotonic construction
        # stamp + catalog-fill telemetry. ``catalog_cold_fill_s`` records
        # the wall time of the FIRST successful catalog round-trip;
        # ``catalog_fill_after_construction_s`` records how long after
        # SessionOrderApi construction that fill landed (restart-to-
        # first-signal evidence). ``catalog_fetch_count`` counts
        # SymbolsList round-trips so warm-path avoidance is provable.
        self._constructed_monotonic = time.monotonic()
        self.catalog_cold_fill_s: float | None = None
        self.catalog_fill_after_construction_s: float | None = None
        self.catalog_fetch_count = 0
        self._lock = threading.Lock()
        # clientOrderId → {"event": Event, "result": dict | None}
        self._pending: dict[str, dict] = {}
        # Card 0b27abc1: positionId → pending CLOSE entry. A close has no
        # clientOrderId of its own — execution/error events carry
        # positionId, so close correlation rides a separate map keyed by
        # int(positionId). Same entry shape as ``_pending``.
        self._pending_closes: dict[int, dict] = {}
        # Card d44d6e86: pending AMEND verdicts keyed by positionId.
        # The structural ack for a SL/TP amend arrives BEFORE a possible
        # ProtoOAOrderErrorEvent (payloadType 2132) for the same amend
        # (live incident T0 2026-12-07: TRADING_BAD_STOPS arrived after
        # the caller had already seen 'accepted'). amend_position_sltp
        # registers here post-ack and waits a bounded window for a
        # correlated rejection before reporting 'accepted'.
        self._pending_amends: dict[int, dict] = {}
        # rin-r2 (card d44d6e86): monotonically bumped on every
        # on_reconnect() — a fence closing the residual race an atomic
        # lock section alone cannot: an amend sent on the dying
        # connection that registers AFTER the reconnect sweep already
        # ran. Registration compares generations under the lock and
        # fail-closes a stale-flight amend immediately.
        self._reconnect_gen = 0
        # Card af0b0301: stable intent id → pending/resolved entry. A
        # retried intent (same id) never routes a second wire request; the
        # entry persists AFTER resolution so the recorded verdict answers
        # every later same-id call for the process lifetime.
        self._intents: dict[str, dict] = {}
        self._callbacks: dict[str, list[Callable]] = {
            "on_order_filled": [],
            "on_order_rejected": [],
        }
        # Correlation handlers on THE session. Registration failures
        # propagate (fail loud) — an order API without its event handlers
        # would be a silent naked path.
        self._session.register_message_handler(
            PROTO_OA_EXECUTION_EVENT, self._on_execution
        )
        self._session.register_message_handler(
            PROTO_OA_ORDER_ERROR_EVENT, self._on_order_error
        )

    # ── Public surface ─────────────────────────────────────────────────────

    def send_order(
        self,
        symbol: str,
        side: Any,
        type: str = "market",  # noqa: A002 — wire-param name (duck_order_submit)
        volume_lots: float = 0.0,
        *,
        price: float | None = None,
        sl: float | None = None,
        tp: float | None = None,
        comment: str = "broker-cb2",
        timeout: float = 25.0,
        intent_id: str | None = None,
        on_order_id: Callable[[str], None] | None = None,
    ) -> dict:
        """Submit ONE order on the session; return the resolved verdict.

        Returns ``{"order_id", "status", "accepted", "position_id",
        "filled_price", "reason"}`` with ``status`` in
        ``filled|submitted|rejected``. An order with no execution event
        inside ``timeout`` returns the indeterminate ``submitted`` verdict
        (the caller's order channel keeps listening for the late event).
        """
        otype = str(type or "market").strip().lower()
        if otype not in ("market", "limit"):
            raise ValueError(
                f"order type must be 'market' or 'limit', got {otype!r}"
            )
        lots = float(volume_lots)
        if not lots > 0:
            raise ValueError(f"volume_lots must be positive, got {volume_lots!r}")
        side_name = _side_name(side)
        # Owner ruling (card b9f08e6f): naked orders are forbidden at
        # EVERY tier. The adapter/IPC tiers gate earlier; this is the
        # innermost gate — refuse loud, never strip into a naked order.
        # rin-r1 LOW-3: a naked order is a REQUEST-SHAPE error → raise
        # BrokerBadRequestError (wire E_BAD_REQUEST), not a bare ValueError
        # that IPC would envelope as E_INTERNAL.
        if sl is None and tp is None:
            raise BrokerBadRequestError(
                "naked order forbidden (owner ruling b9f08e6f): sl and/or "
                "tp required"
            )
        # A limit order needs a positive price; the send path rounds via
        # round(float(price), digits) when building the request.
        if otype == "limit":
            if price is None or float(price) <= 0:
                raise ValueError(
                    f"limit order requires a positive price, got {price!r}"
                )

        # ── Card af0b0301 tier 1: idempotent fast path ───────────────
        # A retry of an ALREADY-REGISTERED intent returns the
        # awaited/recorded verdict before ANY broker round-trip (no
        # symbol resolution, no request build, no send).
        intent_key = str(intent_id).strip() if intent_id is not None else None
        if not intent_key:
            intent_key = None
        if intent_key is not None:
            with self._lock:
                existing = self._intents.get(intent_key)
            if existing is not None:
                logger.info(
                    "SessionOrderApi: intent %s already registered — "
                    "returning awaited/recorded verdict (no second wire "
                    "request)", intent_key,
                )
                return self._await_intent(entry=existing, timeout=timeout)

        symbol_id = self._resolve_symbol_id(str(symbol))

        # Card 0b27abc1 r3 (SEV-1): wire volume = lots × PER-SYMBOL
        # lotSize from ProtoOASymbolsListRes (10^5 FX majors, 100 XAUUSD,
        # 5_000 XAGUSD) — the universal ×10^7 constant is DEAD (live
        # fills 09:25-09:30Z filled 0.01 "lots" as 1.0 lot EURUSD).
        normalized_symbol = str(symbol).strip().upper().replace("/", "")
        lot_size = self._symbol_lots.get(normalized_symbol)
        if not lot_size:
            raise BrokerBadRequestError(
                f"wire lot size unresolved for {symbol!r} — "
                f"ProtoOASymbolsListRes gave no lotSize (fail-closed, "
                f"no order sent)"
            )

        client_order_id = f"bk-{uuid4().hex[:12]}"
        req = ProtoOANewOrderReq()
        req.ctidTraderAccountId = self._account_id
        req.symbolId = symbol_id
        req.orderType = ProtoOAOrderType.Value(
            "MARKET" if otype == "market" else "LIMIT"
        )
        req.tradeSide = ProtoOATradeSide.Value(side_name.upper())
        # r4 (rin r3 LOW-1): banker's rounding can land on 0 (gold 0.005
        # lots → round(0.5)=0) — refuse loud, never send a zero-volume
        # order.
        wire = int(round(lots * lot_size))
        if wire <= 0:
            raise BrokerBadRequestError(
                f"wire volume guard: int(round(lots * lot_size)) computes "
                f"non-positive wire volume {wire} for {lots} lots x "
                f"lot_size {lot_size} — refusing (no order sent)"
            )
        req.volume = wire
        digits = self._symbol_digits.get(normalized_symbol)
        if digits is None:
            raise BrokerBadRequestError(
                f"symbol precision unresolved for {symbol!r} "
                "(fail-closed, no order sent)"
            )
        if otype == "limit":
            req.limitPrice = round(float(price), digits)
        if sl is not None:
            req.stopLoss = round(float(sl), digits)
        if tp is not None:
            req.takeProfit = round(float(tp), digits)
        req.comment = str(comment or "")[:100]
        req.clientOrderId = client_order_id

        event = threading.Event()
        # Pending entry lifecycle (rin-r1 HIGH-1): ``result`` is set ONLY
        # by a terminal event (or the reconnect sweep); progress events
        # mutate ``accepted``/``partial_fill``/``last_*`` bookkeeping and
        # the entry stays registered until then.
        entry: dict = {
            "event": event,
            "result": None,
            "accepted": False,
            "_client_order_id": client_order_id,
        }
        with self._lock:
            # Card af0b0301 tier 2: atomic claim fence. Concurrent
            # first-calls with the same intent id: exactly ONE routes the
            # wire request; the loser awaits the winner's verdict and
            # never reaches send().
            if intent_key is not None:
                existing = self._intents.get(intent_key)
                if existing is None:
                    entry["_intent_id"] = intent_key
                    self._intents[intent_key] = entry
                    self._pending[client_order_id] = entry
                    routed = True
                else:
                    routed = False
            else:
                self._pending[client_order_id] = entry
                routed = True
        if not routed:
            logger.info(
                "SessionOrderApi: intent %s claimed concurrently — "
                "awaiting the routed request's verdict (no second wire "
                "request)", intent_key,
            )
            return self._await_intent(entry=existing, timeout=timeout)

        if on_order_id is not None:
            on_order_id(client_order_id)

        # The send may resolve with a generic ack, raise (deferred
        # errback), or time out — ALL three mean "await the execution
        # event". A send failure does NOT fail the order unless the
        # execution event already resolved it.
        try:
            send_response = self._session.send(req, client_order_id, timeout=timeout)
            logger.info(
                "SessionOrderApi: NewOrderReq response payloadType=%s "
                "clientOrderId=%s response=%s",
                getattr(send_response, "payloadType", None),
                client_order_id,
                send_response.__class__.__name__ if send_response is not None else "None",
            )
        except Exception as exc:  # noqa: BLE001 — deferred errback surfaces here
            with self._lock:
                already = entry["result"] is not None
            if not already:
                logger.error(
                    "SessionOrderApi: NewOrderReq send failed (%s: %s) for "
                    "clientOrderId=%s — awaiting execution event (loud)",
                    exc.__class__.__name__, exc, client_order_id,
                )

        if not event.wait(timeout):
            with self._lock:
                # Card af0b0301: intent-keyed entries STAY correlated after
                # the waiter departs — the late terminal event must still
                # find them, record its verdict, and resolve future
                # same-intent callers.
                if "_intent_id" not in entry:
                    self._pending.pop(client_order_id, None)
                late_result = entry["result"]
            if late_result is not None:
                # Terminal event raced the waiter timeout (rin-r1 INFO-2):
                # the resolved verdict wins — it is the same data the
                # callbacks already carried. Still never fabricated: only
                # a terminal event can set ``result``.
                return late_result
            logger.warning(
                "SessionOrderApi: no terminal execution event within %.1fs "
                "for %s — returning indeterminate (order may still fill)",
                timeout, client_order_id,
            )
            return {
                "order_id": client_order_id,
                "status": "submitted",
                "accepted": True,
                "position_id": None,
                "filled_price": None,
                "reason": "indeterminate_no_execution_event",
            }
        with self._lock:
            self._pending.pop(client_order_id, None)
            result = entry["result"]
        return result if result is not None else {
            "order_id": client_order_id,
            "status": "submitted",
            "accepted": True,
            "position_id": None,
            "filled_price": None,
            "reason": "indeterminate_no_execution_event",
        }

    def close_position(
        self,
        position_id: int,
        volume_lots: float,
        *,
        symbol: str | None = None,
        timeout: float = 25.0,
        intent_id: str | None = None,
    ) -> dict:
        """Close ONE open position by id; return the resolved verdict.

        Card 0b27abc1: mirrors send_order's pending machinery exactly —
        same try/except-await-event send semantics, same indeterminate
        timeout shape — but the pending entry lives in ``_pending_closes``
        keyed by int(position_id) (execution/error events carry positionId,
        not a close-specific clientOrderId). Returns the send_order dict
        shape with ``order_id = "close-<position_id>"``.

        r3 (SEV-1 wire-volume scale): the close wire volume is
        ``lots × lotSize`` with the PER-SYMBOL lotSize from
        ProtoOASymbolsListRes (10^5 FX majors, 100 XAUUSD, 5_000 XAGUSD).
        ``symbol`` given → the lot size comes from the name-keyed cache;
        ``symbol`` omitted → ONE ProtoOAReconcileReq round-trip resolves
        the position's tradeData.symbolId + true wire volume and the lot
        size comes from the id-keyed cache. Either way the full-close
        equality guard compares the requested lots against the position's
        reconcile-derived actual lots (Decimal-safe, 1e-6): requested >
        actual is REFUSED fail-closed on BOTH paths (card 8686af0e
        oversized-close containment — never sent); requested < actual is
        a request-shape error on the reconcile path and a LOUD WARNING on
        the explicit-symbol path (a legitimate partial close; the ops
        relay reports volumes on a universal /10^5 scale that disagrees
        with per-symbol lotSize for non-FX symbols).
        """
        if isinstance(position_id, bool) or not isinstance(position_id, int):
            raise ValueError(
                f"position_id must be a positive int, got {position_id!r}"
            )
        if position_id <= 0:
            raise ValueError(
                f"position_id must be a positive int, got {position_id!r}"
            )
        try:
            lots = float(volume_lots)
        except (TypeError, ValueError):
            raise ValueError(
                f"volume_lots must be a positive number, got {volume_lots!r}"
            ) from None
        # Card 0b27abc1 r2 (rin LOW-1): +inf passed ``not lots > 0`` and
        # OverflowError'd at the wire-volume rounding below — gate
        # finiteness at this single choke point (the ops script CLI
        # already isfinite-guards its args).
        if not lots > 0 or not math.isfinite(lots):
            raise ValueError(
                f"volume_lots must be a positive finite number, "
                f"got {volume_lots!r}"
            )

        pid = int(position_id)

        # ── Card af0b0301 tier 1: idempotent fast path — a retry of a
        # registered intent runs NO broker round-trip (checked before the
        # reconcile round-trip below) ───────────────────────────────
        intent_key = str(intent_id).strip() if intent_id is not None else None
        if not intent_key:
            intent_key = None
        if intent_key is not None:
            with self._lock:
                existing = self._intents.get(intent_key)
            if existing is not None:
                logger.info(
                    "SessionOrderApi: intent %s already registered — "
                    "returning awaited/recorded verdict (no second wire "
                    "request)", intent_key,
                )
                return self._await_intent(entry=existing, timeout=timeout)

        # ── Card 0b27abc1 r3: per-symbol wire scale + full-close guard ──
        # ONE ProtoOAReconcileReq round-trip resolves the position's true
        # wire volume (guard) and, when ``symbol`` was omitted, its
        # symbolId (lot-size cache key). Fail-closed: reconcile trouble
        # means NOTHING is sent.
        normalized_symbol = (
            str(symbol).strip().upper().replace("/", "") if symbol else None
        )
        lot_size = (
            self._symbol_lots.get(normalized_symbol)
            if normalized_symbol
            else None
        )
        pos_symbol_id, pos_volume_wire, _pos_trade_side = self._reconcile_position(pid)
        if not lot_size:
            # Reconcile handed us the authoritative symbolId — prefer its
            # id-keyed cache entry over failing on a cold name-keyed one.
            lot_size = self._symbol_lots.get(pos_symbol_id)
        if not lot_size:
            # r4 (rin r3 HIGH-1): cold caches are the NORMAL post-restart
            # state and close_position is the FIRST broker-side consumer
            # in a fresh daemon — self-heal with ONE ProtoOASymbolsListReq
            # round-trip filling BOTH cache spaces (name- and id-keyed),
            # then re-check before failing.
            lot_size = self._ensure_symbol_lots(
                name=normalized_symbol, symbol_id=pos_symbol_id
            )
        if not lot_size:
            raise BrokerBadRequestError(
                f"wire lot size unresolved for position {pid} "
                f"(symbol={symbol!r}, symbolId={pos_symbol_id}) — the "
                f"ProtoOASymbolsListReq round-trip ran and the broker "
                f"returned no usable lotSize for this key (fail-closed, "
                f"nothing sent)"
            )
        actual_lots = Decimal(pos_volume_wire) / Decimal(lot_size)
        requested_lots = Decimal(str(lots))
        if abs(requested_lots - actual_lots) > _LOTS_EQUAL_TOL:
            detail = (
                f"close volume mismatch for position {pid}: requested "
                f"{requested_lots} lots vs actual {actual_lots} lots "
                f"(wire {pos_volume_wire} / lotSize {lot_size})"
            )
            if requested_lots > actual_lots:
                # Card 8686af0e — oversized-close containment: a close
                # LARGER than the open position is never sent, whether or
                # not ``symbol`` was passed. The explicit-symbol path's
                # old warn-and-proceed posture existed to tolerate a
                # relay /10^5 scale read, but requested > actual is not
                # a unit artifact the broker forgives: it is an unfilled,
                # aging close that hard-caps into needs_verification.
                # Fail CLOSED here; a genuine full close is exact
                # (equality within tolerance) and never hits this branch.
                logger.error(
                    "SessionOrderApi: refused: close exceeds position — %s "
                    "(oversized-close containment, nothing sent)", detail,
                )
                raise BrokerBadRequestError(
                    f"refused: close exceeds position — {detail} "
                    f"(oversized-close containment: a close larger than "
                    f"the open position is never sent, symbol or not)"
                )
            if symbol is not None:
                # Explicit-symbol path, requested < actual: a legitimate
                # partial close (or a relay-scale read that came in
                # SMALLER). WARN loud, proceed — same posture as the ops
                # script's own VOLUME MISMATCH warning; never a silent
                # partial close.
                logger.warning(
                    "SessionOrderApi: %s — proceeding as a partial close "
                    "(symbol explicitly provided; relay /10^5 scale vs "
                    "per-symbol lotSize may disagree for non-FX symbols)",
                    detail,
                )
            else:
                raise BrokerBadRequestError(
                    f"{detail} (full-close guard: request-shape error, "
                    f"nothing sent)"
                )

        # r4 (rin r3 LOW-1): same wire guard as send_order — banker's
        # rounding (gold 0.005 lots → round(0.5)=0) must refuse loud,
        # never send a zero-volume close.
        wire = int(round(lots * lot_size))
        if wire <= 0:
            raise BrokerBadRequestError(
                f"wire volume guard: int(round(lots * lot_size)) computes "
                f"non-positive wire volume {wire} for {lots} lots x "
                f"lot_size {lot_size} — refusing (no close sent)"
            )
        req = ProtoOAClosePositionReq()
        req.ctidTraderAccountId = self._account_id
        req.positionId = pid
        req.volume = wire

        event = threading.Event()
        # Same lifecycle contract as send_order's pending entry (rin-r1
        # HIGH-1): ``result`` set ONLY by a terminal event (or the
        # reconnect sweep); progress events flip ``accepted`` and the
        # entry stays registered.
        entry: dict = {
            "event": event,
            "result": None,
            "accepted": False,
            "_position_id": pid,
        }
        with self._lock:
            # Card af0b0301 tier 2: atomic claim fence (mirrors send_order).
            if intent_key is not None:
                existing = self._intents.get(intent_key)
                if existing is None:
                    entry["_intent_id"] = intent_key
                    self._intents[intent_key] = entry
                    self._pending_closes[pid] = entry
                    routed = True
                else:
                    routed = False
            else:
                self._pending_closes[pid] = entry
                routed = True
        if not routed:
            logger.info(
                "SessionOrderApi: intent %s claimed concurrently — "
                "awaiting the routed close's verdict (no second wire "
                "request)", intent_key,
            )
            return self._await_intent(entry=existing, timeout=timeout)

        # The send may resolve with a generic ack, raise (deferred
        # errback), or time out — ALL three mean "await the execution
        # event" (identical semantics to send_order).
        try:
            self._session.send(req, f"close-{pid}", timeout=timeout)
        except Exception as exc:  # noqa: BLE001 — deferred errback surfaces here
            with self._lock:
                already = entry["result"] is not None
            if not already:
                logger.error(
                    "SessionOrderApi: ClosePositionReq send failed (%s: %s) "
                    "for position_id=%d — awaiting execution event (loud)",
                    type(exc).__name__, exc, pid,
                )

        if not event.wait(timeout):
            with self._lock:
                # Card af0b0301: intent-keyed close entries STAY correlated
                # after the waiter departs (late terminal resolution).
                if "_intent_id" not in entry:
                    self._pending_closes.pop(pid, None)
                late_result = entry["result"]
            if late_result is not None:
                # Terminal event raced the waiter timeout: the resolved
                # verdict wins (same data the callbacks already carried).
                return late_result
            logger.warning(
                "SessionOrderApi: no terminal execution event within %.1fs "
                "for close-%d — returning indeterminate (close may still "
                "land)",
                timeout, pid,
            )
            return {
                "order_id": f"close-{pid}",
                "status": "submitted",
                "accepted": True,
                "position_id": pid,
                "filled_price": None,
                "reason": "indeterminate_no_execution_event",
            }
        with self._lock:
            self._pending_closes.pop(pid, None)
            result = entry["result"]
        return result if result is not None else {
            "order_id": f"close-{pid}",
            "status": "submitted",
            "accepted": True,
            "position_id": pid,
            "filled_price": None,
            "reason": "indeterminate_no_execution_event",
        }

    def amend_position_sltp(
        self,
        position_id: int,
        *,
        sl: float | None = None,
        tp: float | None = None,
        ref_price: float,
        timeout: float = 25.0,
        error_event_wait: float = 2.0,
    ) -> dict:
        """Amend ONE open position's server-side SL/TP (card 51f6e373, D2).

        Rides THE owned session (same duck-typed contract as
        ``send_order``/``close_position`` — no transport, no credentials).

        Fail-closed gates, in order (ALL before ANY wire send):

        1. shape: positive-int ``position_id``; positive finite ``sl``/
           ``tp``/``ref_price``; at least one of ``sl``/``tp`` present
           (all refusals are :class:`BrokerBadRequestError` → wire
           ``E_BAD_REQUEST``).
        2. position existence: ONE ProtoOAReconcileReq round-trip resolves
           the position (missing/unusable → refused, nothing sent).
        3. protective-side gate: ``sl`` must sit on the PROTECTIVE side of
           ``ref_price`` for the position's tradeSide (buy: sl < ref,
           tp > ref; sell: sl > ref, tp < ref). A wrong-side SL would move
           protection to the LOSING side — refused loud (fail-closed),
           NOTHING sent. An unresolved tradeSide refuses too (cannot
           verify → refuse).

        VERDICT IS STRUCTURAL, NEVER A FABRICATED FILL: amend semantics
        are UNVERIFIED on the live wire (the vendored SDK pin carries
        ``ProtoOAAmendPositionSLTPReq`` but no ``Res`` message class, and
        per-symbol min-distance rules are unknown). ``submitted`` means
        "broker acked the request"; ``indeterminate`` means "no response
        inside ``timeout``"; ``rejected`` means the send failed OR a correlated
        ``ProtoOAOrderErrorEvent`` (2132) arrived within the bounded
        post-ack window (``error_event_wait``, default 2s — the error
        event arrives separately from the ack; card d44d6e86). The
        CALLER re-verifies via a subsequent ``positions()`` reconcile
        (server truth) — that verification is the contract, not the ack.

        Callers SHOULD pass BOTH ``sl`` and ``tp`` explicitly: proto
        fields left at their default (0) may mean "clear" on the live
        wire — the remediation script always supplies the preserved
        counterpart so an SL-only amend can never strip a live TP.
        Live amend EXECUTION is Ava-gated post-merge (auto mode is
        config-gated OFF; arming is Ava sign-off).
        """
        if isinstance(position_id, bool) or not isinstance(position_id, int) \
                or position_id <= 0:
            raise BrokerBadRequestError(
                f"position_id must be a positive int, got {position_id!r}"
            )
        for _name, _value in (("sl", sl), ("tp", tp)):
            if _value is not None and (
                isinstance(_value, bool)
                or not isinstance(_value, (int, float))
                or not math.isfinite(float(_value))
                or float(_value) <= 0
            ):
                raise BrokerBadRequestError(
                    f"{_name} must be a positive finite price, got {_value!r}"
                )
        if sl is None and tp is None:
            raise BrokerBadRequestError(
                "amend requires sl and/or tp — a no-op amend is refused "
                "(nothing sent)"
            )
        if isinstance(ref_price, bool) or not isinstance(ref_price, (int, float)) \
                or not math.isfinite(float(ref_price)) or float(ref_price) <= 0:
            raise BrokerBadRequestError(
                f"ref_price must be a positive finite price, got {ref_price!r}"
            )

        pid = int(position_id)
        symbol_id, _wire_volume, trade_side = self._reconcile_position(pid)
        digits = self._symbol_digits.get(symbol_id)
        if digits is None:
            # Cold-cache self-heal (same machinery as the close path, r4):
            # one catalog round-trip fills the digit cache; unresolved
            # digits then degrade to UNROUNDED absolute doubles (the
            # order-surface price facts, card 0c3fb6b0 r2) — never a
            # refusal over cosmetics.
            self._fetch_symbol_catalog()
            digits = self._symbol_digits.get(symbol_id)

        side_name = {1: "buy", 2: "sell"}.get(trade_side)
        if side_name is None:
            raise BrokerBadRequestError(
                f"position {pid} tradeSide unresolved ({trade_side!r}) — "
                "cannot verify the protective side; amend NOT sent "
                "(fail-closed)"
            )

        def _protective(field: str, value: float) -> bool:
            if field == "sl":
                return value < ref_price if side_name == "buy" \
                    else value > ref_price
            return value > ref_price if side_name == "buy" \
                else value < ref_price

        for _name, _value in (("sl", sl), ("tp", tp)):
            if _value is not None and not _protective(_name, float(_value)):
                # card 0afb8779: a PRICE-SIDE refusal is typed, not
                # free-text — the wire envelope carries E_WRONG_SIDE so
                # the ladder can back off instead of retrying per tick.
                raise WrongSideSLRefused(
                    f"wrong-side {_name} refused for position {pid} "
                    f"(side={side_name}, {_name}={_value}, "
                    f"ref_price={ref_price}) — placing it would move "
                    "protection to the LOSING side; fail-closed, NOTHING "
                    "sent (card 51f6e373)"
                )

        req = ProtoOAAmendPositionSLTPReq()
        req.ctidTraderAccountId = self._account_id
        req.positionId = pid
        if sl is not None:
            req.stopLoss = round(float(sl), digits) if digits else float(sl)
        if tp is not None:
            req.takeProfit = round(float(tp), digits) if digits else float(tp)

        tag = f"amend-{pid}-{uuid4().hex[:6]}"
        gen_at_send = self._reconnect_gen
        error_code: str | None = None
        try:
            response = self._session.send(req, tag, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 — deferred errback surfaces here
            logger.error(
                "SessionOrderApi: AmendPositionSLTP send failed (%s: %s) "
                "for position_id=%d tag=%s — verdict rejected (server "
                "truth must be re-verified via positions())",
                type(exc).__name__, exc, pid, tag,
            )
            return {
                "order_id": tag,
                "status": "rejected",
                "accepted": False,
                "position_id": pid,
                "sl": sl,
                "tp": tp,
                "error_code": None,
                "reason": f"{type(exc).__name__}: {exc}",
            }
        if response is None:
            logger.warning(
                "SessionOrderApi: no AmendPositionSLTP response within %.1fs "
                "for position_id=%d — indeterminate (amend may still have "
                "landed; re-verify via positions())",
                timeout, pid,
            )
            return {
                "order_id": tag,
                "status": "submitted",
                "accepted": True,
                "position_id": pid,
                "sl": sl,
                "tp": tp,
                "reason": "indeterminate_no_response_verify_server_side",
            }
        logger.info(
            "SessionOrderApi: AmendPositionSLTP acked for position_id=%d "
            "tag=%s response=%s — waiting %.1fs for a correlated "
            "ProtoOAOrderErrorEvent before accepting (card d44d6e86)",
            pid, tag,
            response.__class__.__name__ if response is not None else "None",
            max(0.0, float(error_event_wait)),
        )
        # Card d44d6e86: the structural ack is NOT the final verdict —
        # a ProtoOAOrderErrorEvent (2132) may arrive SEPARATELY after the
        # ack (live incident T0 2026-12-07: TRADING_BAD_STOPS after the
        # caller already saw 'accepted' → naked position). Register a
        # pending-amend entry under the positionId and wait a BOUNDED
        # window for a correlated rejection. Timeout with no error event
        # keeps the current structural-ack accepted semantics — we never
        # invent a rejection.
        amend_entry: dict = {"event": threading.Event(), "result": None}
        registered = True
        with self._lock:
            # rin-r2 generation fence: the reconnect (and its sweep) may
            # have happened while this amend was in flight on the wire.
            # If so, do NOT register — fail closed immediately; a stale
            # amend must never sit in the map consuming a post-
            # reconnect 2132 nor later time out as accepted.
            if self._reconnect_gen != gen_at_send:
                registered = False
                amend_entry["result"] = {
                    "status": "rejected",
                    "accepted": False,
                    "error_code": "CONNECTION_LOST",
                    "reason": (
                        "indeterminate_connection_lost — amend was in "
                        "flight across a reconnect; fail-closed, "
                        "re-verify via positions()"
                    ),
                }
            else:
                self._pending_amends[pid] = amend_entry
        if registered:
            try:
                amend_entry["event"].wait(max(0.0, float(error_event_wait)))
            finally:
                with self._lock:
                    if self._pending_amends.get(pid) is amend_entry:
                        self._pending_amends.pop(pid, None)
        amend_result = amend_entry["result"]
        if amend_result is not None:
            error_code = str(amend_result.get("error_code") or "UNKNOWN")
            logger.error(
                "SessionOrderApi: AmendPositionSLTP REJECTED POST-ACK for "
                "position_id=%d tag=%s errorCode=%s reason=%s — verdict "
                "rejected (naked-SL incident class, card d44d6e86)",
                pid, tag, error_code, amend_result.get("reason"),
            )
            return {
                "order_id": tag,
                "status": "rejected",
                "accepted": False,
                "position_id": pid,
                "sl": sl,
                "tp": tp,
                "error_code": error_code,
                "reason": amend_result.get("reason"),
            }
        return {
            "order_id": tag,
            "status": "submitted",
            "accepted": True,
            "position_id": pid,
            "sl": sl,
            "tp": tp,
            "reason": "ack_received_verify_server_side",
            "response_type": type(response).__name__,
            "error_code": None,
        }

    def _await_intent(self, *, entry: dict, timeout: float) -> dict:
        """Card af0b0301: return the verdict of an ALREADY-REGISTERED intent.

        Waits on the intent's terminal event (shared with the original
        waiter) and returns the recorded verdict; if the terminal event
        still has not arrived inside ``timeout``, returns the SAME
        indeterminate verdict shape as a first-call timeout ("order may
        still fill") — NEVER a fabricated fill, and NO wire request is
        built or sent on this path (the caller was deduped before the
        build phase).
        """
        is_close = "_position_id" in entry
        if entry["event"].wait(timeout):
            with self._lock:
                result = entry["result"]
            if result is not None:
                return result
        with self._lock:
            result = entry["result"]
        if result is not None:
            # Resolved between wait-expiry and the re-check — take it.
            return result
        logger.warning(
            "SessionOrderApi: intent %s still without terminal event after "
            "%.1fs — returning indeterminate (order may still fill)",
            entry.get("_intent_id"), timeout,
        )
        if is_close:
            pid = entry.get("_position_id")
            return {
                "order_id": f"close-{pid}",
                "status": "submitted",
                "accepted": True,
                "position_id": pid,
                "filled_price": None,
                "reason": "indeterminate_no_execution_event",
            }
        return {
            "order_id": str(entry.get("_client_order_id", "")),
            "status": "submitted",
            "accepted": True,
            "position_id": None,
            "filled_price": None,
            "reason": "indeterminate_no_execution_event",
        }

    def shutdown(self) -> None:
        """Card af0b0301: SIGTERM teardown sweep.

        Wakes EVERY pending waiter immediately with an explicit
        indeterminate-shutdown verdict (never a fabricated fill/reject) and
        clears the correlation maps so the broker process can exit clean
        instead of burning the full 25s waiter window at stop time.
        Resolved intents are dropped with the maps — a fresh process starts
        with an empty registry.
        """
        with self._lock:
            entries = list(self._pending.values()) \
                + list(self._pending_closes.values())
            for intent_entry in self._intents.values():
                if intent_entry not in entries:
                    entries.append(intent_entry)
            self._pending.clear()
            self._pending_closes.clear()
            self._intents.clear()
        for entry in entries:
            if entry.get("result") is None:
                if "_position_id" in entry:
                    pid = entry.get("_position_id")
                    entry["result"] = {
                        "order_id": f"close-{pid}",
                        "status": "submitted",
                        "accepted": True,
                        "position_id": pid,
                        "filled_price": None,
                        "reason": "indeterminate_shutdown",
                    }
                else:
                    entry["result"] = {
                        "order_id": str(entry.get("_client_order_id", "")),
                        "status": "submitted",
                        "accepted": True,
                        "position_id": None,
                        "filled_price": None,
                        "reason": "indeterminate_shutdown",
                    }
            try:
                entry["event"].set()
            except Exception:  # noqa: BLE001 — sweep must not die mid-way
                logger.debug(
                    "SessionOrderApi: shutdown sweep event-set failed",
                    exc_info=True,
                )
        if entries:
            logger.warning(
                "SessionOrderApi: shutdown sweep resolved %d pending "
                "waiter(s) (indeterminate_shutdown)", len(entries),
            )

    def register_order_callback(self, name: str, cb: Callable) -> None:
        """Register an 'on_order_filled' / 'on_order_rejected' callback.

        Callbacks receive ``(order_ns, payload)`` where ``order_ns`` is a
        ``SimpleNamespace(order_id, position_id, filled_price)`` and
        ``payload`` is the raw extracted proto payload.
        """
        if name not in _TERMINAL_CALLBACKS:
            raise ValueError(
                f"unknown order callback {name!r} — expected one of "
                f"{_TERMINAL_CALLBACKS}"
            )
        self._callbacks[name].append(cb)

    def on_reconnect(self) -> None:
        """Connection-drop cleanup (rin-r1 LOW-1).

        Wired from ``session.py::Session._on_tcp_disconnected`` (the
        observable reconnect hook). Semantics:

        * every IN-FLIGHT order resolves INDETERMINATE
          (``reason="indeterminate_connection_lost"``) — its fate on the
          dropped connection is unknown, never fabricated as a fill;
          waiters wake immediately instead of burning the full timeout;
        * the symbol cache clears — wire symbolIds must re-verify on the
          fresh connection;
        * pending AMENDS sweep FAIL-CLOSED (rin-r1 MEDIUM-2): in-flight
          amend verdicts resolve 'rejected'
          (``error_code="CONNECTION_LOST"``) — unknown fate must never
          read as accepted; callers re-verify via ``positions()``.

        Belt-and-braces: ``session_owner`` also drops the whole session
        object on connection loss (fresh session → fresh SessionOrderApi
        with empty caches), so an unwired drop degrades to the
        fresh-object safety, never to stale state.
        """
        with self._lock:
            self._symbol_ids.clear()
            # r3: lot sizes re-verify on the fresh connection too (same
            # cache lifecycle as _symbol_ids).
            self._symbol_lots.clear()
            self._symbol_digits.clear()
            pending = list(self._pending.values())
            self._pending.clear()
            # Card 0b27abc1: pending closes sweep identically — a close
            # whose connection died resolves INDETERMINATE, never as a
            # fabricated fill.
            close_pending = list(self._pending_closes.values())
            self._pending_closes.clear()
        # rin-r1 MEDIUM-2 (card d44d6e86) + r2 ATOMICITY fix: pending
        # AMENDS sweep happens INSIDE THE SAME lock section as the
        # orders/closes sweep. The earlier two-section version released
        # _lock between the order/close sweep and the amend sweep; an
        # amend completing its send and registering in that gap survived
        # the reconnect sweep (stale amend consuming a post-reconnect
        # 2132, or timing out as accepted). One section → no gap: any
        # amend registered before OR during the sweep is captured.
        # FAIL-CLOSED semantics (differs from orders/closes, which stay
        # 'submitted/accepted indeterminate'): an in-flight amend whose
        # connection died resolves 'rejected'
        # (``error_code="CONNECTION_LOST"``) — we do NOT know whether
        # the amend landed, so the verdict must never read as accepted;
        # the documented contract is that the caller re-verifies via
        # positions() (server truth) either way.
            amend_pending = list(self._pending_amends.values())
            self._pending_amends.clear()
            # rin-r2 generation fence: bump INSIDE the same atomic
            # section so any amend registering after this point (even
            # one whose send predated the reconnect) sees the new
            # generation and fail-closes at registration.
            self._reconnect_gen += 1
        for entry in pending:
            if entry.get("result") is None:
                entry["result"] = {
                    "order_id": str(entry.get("_client_order_id", "")),
                    "status": "submitted",
                    "accepted": True,
                    "position_id": None,
                    "filled_price": None,
                    "reason": "indeterminate_connection_lost",
                }
            try:
                entry["event"].set()
            except Exception:  # noqa: BLE001 — sweep must not die mid-way
                logger.debug(
                    "SessionOrderApi: reconnect sweep event-set failed",
                    exc_info=True,
                )
        for entry in close_pending:
            if entry.get("result") is None:
                pid = entry.get("_position_id")
                entry["result"] = {
                    "order_id": f"close-{pid}",
                    "status": "submitted",
                    "accepted": True,
                    "position_id": pid,
                    "filled_price": None,
                    "reason": "indeterminate_connection_lost",
                }
            try:
                entry["event"].set()
            except Exception:  # noqa: BLE001 — sweep must not die mid-way
                logger.debug(
                    "SessionOrderApi: reconnect sweep event-set failed",
                    exc_info=True,
                )
        # rin-r1 MEDIUM-2: resolve the swept amends (fail-closed).
        for amend_entry in amend_pending:
            if amend_entry.get("result") is None:
                amend_entry["result"] = {
                    "status": "rejected",
                    "accepted": False,
                    "error_code": "CONNECTION_LOST",
                    "reason": (
                        "indeterminate_connection_lost — in-flight amend "
                        "verdict unknown after reconnect; fail-closed, "
                        "re-verify via positions()"
                    ),
                }
            try:
                amend_entry["event"].set()
            except Exception:  # noqa: BLE001 — sweep must not die mid-way
                logger.debug(
                    "SessionOrderApi: reconnect amend sweep event-set "
                    "failed",
                    exc_info=True,
                )

    # ── Symbol resolution (ProtoOASymbolsListReq round-trip) ──────────────

    def _reconcile_position(self, position_id: int) -> tuple[int, int, int]:
        """ONE ProtoOAReconcileReq round-trip: resolve a position's
        symbolId + true wire volume + tradeSide (card 0b27abc1 r3 close
        path; card 51f6e373 adds tradeSide for the amend protective-side
        gate).

        Fail-closed: a timeout, an unusable payload, or a missing position
        all raise — a close/amend is NEVER built from guessed data.
        """
        req = ProtoOAReconcileReq()
        req.ctidTraderAccountId = self._account_id
        res = self._session.send(
            req, f"reconcile_close_{position_id}_{uuid4().hex[:6]}",
            timeout=_RECONCILE_TIMEOUT_S,
        )
        if res is None:
            raise TimeoutError(
                "SessionOrderApi: ProtoOAReconcileReq timed out resolving "
                f"position {position_id} (fail-closed, close not sent)"
            )
        payload = Protobuf.extract(res)
        for pos in (getattr(payload, "position", None) or []):
            if int(getattr(pos, "positionId", 0) or 0) != position_id:
                continue
            trade = getattr(pos, "tradeData", None)
            symbol_id = int(getattr(trade, "symbolId", 0) or 0)
            volume_wire = int(getattr(trade, "volume", 0) or 0)
            trade_side = int(getattr(trade, "tradeSide", 0) or 0)
            if symbol_id and volume_wire:
                return symbol_id, volume_wire, trade_side
            break
        raise BrokerBadRequestError(
            f"position {position_id} not found (or unusable tradeData) in "
            f"ProtoOAReconcileRes — close NOT sent (fail-closed)"
        )

    def _resolve_symbol_id(self, name: str) -> int:
        key = str(name).strip().upper().replace("/", "")
        with self._lock:
            cached = self._symbol_ids.get(key)
        if cached:
            return cached
        self._fetch_symbol_catalog()
        with self._lock:
            symbol_id = self._symbol_ids.get(key)
            known = sorted(self._symbol_ids)
        if not symbol_id:
            raise KeyError(
                f"symbol {name!r} not found on broker account "
                f"(known: {known})"
            )
        return symbol_id

    def _fetch_symbol_catalog(self) -> None:
        """ONE ProtoOASymbolsListReq round-trip; fills BOTH cache spaces.

        Extracted from _resolve_symbol_id (card 0b27abc1 r3) so the r4
        cold-cache self-heal (``_ensure_symbol_lots``) reuses the exact
        same machinery — the round-trip logic is NEVER duplicated.
        Entries without a usable lotSize cache nothing in ``_symbol_lots``
        (the caller's re-check then fail-closes truthfully).

        Card 787e1cae: instrumented — round-trip duration and the
        construction-relative cold-fill latency are recorded and logged
        once (the restart-to-first-signal evidence line).
        """
        fetch_begin = time.monotonic()
        self.catalog_fetch_count += 1
        req = ProtoOASymbolsListReq()
        req.ctidTraderAccountId = self._account_id
        # Card 0b27abc1 r3: request full symbol details so each entry
        # carries lotSize. The installed SDK's ProtoOASymbolsListReq has
        # NO includeSymbols field (descriptor-verified: only
        # includeArchivedSymbols) — set it only when the runtime proto
        # carries it; the plain ProtoOASymbolsListRes entries carry
        # lotSize either way.
        if req.DESCRIPTOR.fields_by_name.get("includeSymbols") is not None:
            req.includeSymbols = True
        res = self._session.send(
            req, f"symbols_list_order_api_{uuid4().hex[:6]}",
            timeout=_SYMBOLS_TIMEOUT_S,
        )
        if res is None:
            raise TimeoutError(
                "SessionOrderApi: ProtoOASymbolsListReq timed out — "
                "symbolId unresolved (fail-closed, no order sent)"
            )
        payload = Protobuf.extract(res)
        if payload is None or not hasattr(payload, "symbol"):
            raise RuntimeError(
                "SessionOrderApi: ProtoOASymbolsListRes unusable (fail-closed)"
            )
        resolved: dict[str, int] = {}
        lots: dict[Any, int] = {}
        digits: dict[Any, int] = {}
        for sym in payload.symbol:
            name_key = str(sym.symbolName).strip().upper().replace("/", "")
            resolved[name_key] = int(sym.symbolId)
            # r3: cache the per-symbol lot size keyed BOTH ways — by the
            # normalized name (send_order path) and by the int symbolId
            # (the close reconcile path, which knows only the id).
            sym_lot = int(getattr(sym, "lotSize", 0) or 0)
            if sym_lot:
                lots[name_key] = sym_lot
                lots[int(sym.symbolId)] = sym_lot
            sym_digits = int(getattr(sym, "digits", 0) or 0)
            if sym_digits > 0:
                digits[name_key] = sym_digits
                digits[int(sym.symbolId)] = sym_digits
        # Card 0c3fb6b0 (T0 2026-11-20): the vendored SDK's
        # ProtoOASymbolsListReq carries NO includeSymbols field
        # (descriptor-verified), so the list above is the LIGHT variant
        # and its entries arrive WITHOUT usable lotSize on the demo
        # server — the r3 assumption "the plain list carries lotSize
        # either way" is false, _symbol_lots stayed empty forever, and
        # EVERY send-order died at the fail-closed lot gate ("wire lot
        # size unresolved"; zero fills 16:49-20:00Z). Fetch full details
        # for the wanted ids via ProtoOASymbolByIdReq (SDK-supported;
        # ProtoOASymbol.lotSize descriptor-verified) and cache only what
        # the detail round-trip proves. Fail-closed preserved: a symbol
        # the detail fetch cannot prove stays uncached and the caller's
        # lot gate refuses (loud warning below).
        missing_ids = sorted(
            {sid for sid in resolved.values() if not lots.get(sid)}
        )
        if missing_ids:
            detail_req = ProtoOASymbolByIdReq()
            detail_req.ctidTraderAccountId = self._account_id
            detail_req.symbolId.extend(missing_ids)
            detail_res = self._session.send(
                detail_req, f"symbols_by_id_order_api_{uuid4().hex[:6]}",
                timeout=_SYMBOLS_TIMEOUT_S,
            )
            if detail_res is None:
                raise TimeoutError(
                    "SessionOrderApi: ProtoOASymbolByIdReq timed out — "
                    "lotSize unresolved (fail-closed, no order sent)"
                )
            detail_payload = Protobuf.extract(detail_res)
            if detail_payload is None or not hasattr(detail_payload, "symbol"):
                raise RuntimeError(
                    "SessionOrderApi: ProtoOASymbolByIdRes unusable "
                    "(fail-closed, no order sent)"
                )
            name_by_id = {sid: name for name, sid in resolved.items()}
            for sym in detail_payload.symbol:
                symbol_id = int(sym.symbolId)
                name_key = str(
                    getattr(sym, "symbolName", "") or name_by_id.get(symbol_id, "")
                ).strip().upper().replace("/", "")
                lot = int(getattr(sym, "lotSize", 0) or 0)
                if lot:
                    lots[symbol_id] = lot
                    if name_key:
                        lots[name_key] = lot
                sym_digits = int(getattr(sym, "digits", 0) or 0)
                if sym_digits > 0:
                    digits[symbol_id] = sym_digits
                    if name_key:
                        digits[name_key] = sym_digits
            # Mirror name keys too: the send_order lot gate looks up by
            # normalized NAME, the close reconcile path by symbolId.
            name_by_id = {sid: name for name, sid in resolved.items()}
            for sid, lot in list(lots.items()):
                if isinstance(sid, int):
                    name = name_by_id.get(sid)
                    if name and not lots.get(name):
                        lots[name] = lot
        still_missing = sorted(
            name for name, sid in resolved.items() if not lots.get(sid)
        )
        if still_missing:
            logger.warning(
                "SessionOrderApi: no lotSize provable for %s after "
                "SymbolsList+SymbolById — lot gate will refuse orders "
                "for them (fail-closed, card 0c3fb6b0)", still_missing,
            )
        with self._lock:
            self._symbol_ids.update(resolved)
            self._symbol_lots.update(lots)
            self._symbol_digits.update(digits)
        duration_s = time.monotonic() - fetch_begin
        first_fill = bool(lots) and self.catalog_cold_fill_s is None
        if first_fill:
            self.catalog_cold_fill_s = duration_s
            self.catalog_fill_after_construction_s = (
                time.monotonic() - self._constructed_monotonic
            )
            logger.info(
                "SessionOrderApi: catalog cold-fill %.3fs (T+%.3fs after "
                "construction) — card 787e1cae instrumentation",
                duration_s, self.catalog_fill_after_construction_s,
            )
        else:
            logger.info(
                "SessionOrderApi: catalog refresh %.3fs (fetch #%d)",
                duration_s, self.catalog_fetch_count,
            )

    def prefetch_symbol_catalog(self) -> bool:
        """Warm BOTH symbol cache spaces at session wiring (card 787e1cae).

        ONE catalog round-trip (via ``_fetch_symbol_catalog`` — shared
        machinery, never duplicated) BEFORE the first order arrives, so
        the synchronous send-order dispatch never pays the SymbolsList
        +SymbolById latency inline (triage 0c3fb6b0 fix-direction item 2).

        Contained by contract: ANY failure logs LOUD and returns False —
        the lazy self-heal paths remain the correctness backstop, so a
        failed warm never blocks the connect path. Returns True when the
        caches were (re)filled.
        """
        try:
            self._fetch_symbol_catalog()
            return True
        except Exception as exc:  # noqa: BLE001 — warm is best-effort
            logger.warning(
                "SessionOrderApi: catalog prefetch failed (%s: %s) — "
                "first order will pay the cold round-trip (self-heal "
                "remains; card 787e1cae)",
                type(exc).__name__, exc,
            )
            return False

    def _ensure_symbol_lots(
        self, *, name: str | None = None, symbol_id: int | None = None,
    ) -> int | None:
        """r4 (rin r3 HIGH-1) cold-cache self-heal for the close path.

        ONE ProtoOASymbolsListReq round-trip (via ``_fetch_symbol_catalog``
        — shared machinery, never duplicated) fills BOTH cache spaces
        (name- AND symbolId-keyed), then the requested keys are re-checked:
        ``name`` first (explicit-symbol path), then ``symbol_id``
        (reconcile-resolved). Returns the lot size when the round-trip
        resolved it, else None — the CALLER owns the fail-closed raise
        with its truthful message.
        """
        self._fetch_symbol_catalog()
        with self._lock:
            if name:
                lot = self._symbol_lots.get(
                    str(name).strip().upper().replace("/", "")
                )
                if lot:
                    return lot
            if symbol_id is not None:
                lot = self._symbol_lots.get(int(symbol_id))
                if lot:
                    return lot
        return None

    # ── Event correlation (reactor thread) ─────────────────────────────────

    def _on_execution(self, message: Any) -> None:
        self._handle_execution_payload(
            Protobuf.extract(message), payload_type=getattr(message, "payloadType", None)
        )

    def _on_order_error(self, message: Any) -> None:
        self._handle_order_error_payload(
            Protobuf.extract(message), payload_type=getattr(message, "payloadType", None)
        )

    def _match_pending(self, client_order_id: str, order_ref: str) -> dict | None:
        """Resolve the pending entry for an event.

        Primary key: the echoed clientOrderId. Fallback (single-session
        demo stream, proven pattern): exactly one pending entry matches
        it — logged, never guessed when several orders are in flight.
        """
        with self._lock:
            entry = self._pending.get(client_order_id)
            if entry is not None:
                return entry
            if len(self._pending) == 1:
                coid, entry = next(iter(self._pending.items()))
                logger.warning(
                    "SessionOrderApi: event without clientOrderId (order=%s) "
                    "matched sole in-flight order %s (fallback)",
                    order_ref, coid,
                )
                return entry
        return None

    def _pop_pending_entry(self, entry: dict) -> None:
        """Remove ONE pending entry from the correlation maps (by identity).

        Identity match (not key match): fallback-correlated events (no
        echoed clientOrderId) still carry the right entry object. Under
        the lock so a concurrent waiter-timeout pop cannot resurrect it.
        Card 0b27abc1: scans BOTH maps — open orders (_pending, keyed by
        clientOrderId) and pending closes (_pending_closes, keyed by
        positionId).
        """
        with self._lock:
            for key, value in self._pending.items():
                if value is entry:
                    self._pending.pop(key, None)
                    return
            for key, value in self._pending_closes.items():
                if value is entry:
                    self._pending_closes.pop(key, None)
                    return

    def _handle_execution_payload(self, payload: Any, *, payload_type: Any = None) -> None:
        order_msg = getattr(payload, "order", None)
        client_order_id = str(getattr(order_msg, "clientOrderId", "") or "")
        logger.info(
            "SessionOrderApi: execution payload payloadType=%s execType=%s "
            "orderId=%s clientOrderId=%s positionId=%s errorCode=%s",
            payload_type if payload_type is not None else getattr(payload, "payloadType", None),
            getattr(payload, "executionType", None),
            getattr(order_msg, "orderId", None),
            client_order_id,
            getattr(getattr(payload, "position", None), "positionId", None),
            getattr(payload, "errorCode", None),
        )
        order_ref = client_order_id or str(getattr(order_msg, "orderId", "") or "")
        # Card 0b27abc1: position_id computed UP-FRONT — a pending CLOSE
        # has no clientOrderId, so after the open-order correlation misses
        # we fall through to _pending_closes keyed by this positionId.
        position_msg = getattr(payload, "position", None)
        position_id = _first(
            getattr(position_msg, "positionId", None),
            getattr(order_msg, "positionId", None),
        )
        position_id = int(position_id) if position_id else None
        entry = self._match_pending(client_order_id, order_ref)
        is_close = False
        if entry is None and position_id is not None:
            with self._lock:
                close_entry = self._pending_closes.get(position_id)
            if close_entry is not None:
                entry = close_entry
                is_close = True
                logger.debug(
                    "SessionOrderApi: execution event correlated to pending "
                    "close position_id=%s", position_id,
                )
        if entry is None:
            logger.debug(
                "SessionOrderApi: execution event for unknown/completed "
                "order %s ignored", order_ref,
            )
            return

        exec_type = getattr(payload, "executionType", None)
        deal_msg = getattr(payload, "deal", None)
        # Filled price: position.price primary, deal.executionPrice
        # fallback — ABSOLUTE DOUBLE on the wire (card 0c3fb6b0 r2).
        # Absent ⇒ None (a fill price is NEVER fabricated).
        filled_price = None
        raw_price = _first(
            getattr(position_msg, "price", None),
            getattr(deal_msg, "executionPrice", None),
        )
        if raw_price:
            # Card 0c3fb6b0 r2: this SDK generation carries ORDER-side
            # prices as DOUBLES (descriptor-verified: ExecutionEvent.price,
            # NewOrderReq.stopLoss/takeProfit/limitPrice are proto double —
            # the old ×10**5 int64 wire facts are DEAD for the order
            # surface; SPOT events stay ×10**5, verified live 20:38Z).
            filled_price = float(raw_price)

        error_code = str(getattr(payload, "errorCode", "") or "")
        description = str(getattr(payload, "description", "") or "")

        # ── PROGRESS events (rin-r1 HIGH-1) ────────────────────────────
        # ORDER_ACCEPTED(2) / ORDER_PARTIAL_FILL(11) are PROGRESS, not
        # terminal — the same contract execution_event_handler.py
        # documents. They must NOT set the waiter result, NOT wake the
        # waiter, NOT pop the pending entry, NOT fire terminal callbacks.
        # They update last-known state on the (still-registered) pending
        # entry; the eventual terminal ORDER_FILLED(3) / ORDER_ERROR
        # event resolves it. (Pre-r2 these resolved the entry early, so
        # every LIMIT/partial-fill lifecycle lost its terminal callback.)
        if exec_type not in (_ORDER_FILLED, _ORDER_REJECTED) and not error_code:
            entry["accepted"] = True
            entry["last_exec_type"] = exec_type
            if exec_type == _ORDER_PARTIAL_FILL:
                entry["partial_fill"] = True
                part_vol = _first(
                    getattr(deal_msg, "volume", None),
                    getattr(order_msg, "volume", None),
                )
                if part_vol:
                    entry["filled_volume"] = int(part_vol)
            if position_id:
                entry["last_position_id"] = position_id
            if filled_price:
                entry["last_price"] = filled_price
            logger.info(
                "SessionOrderApi: progress event (execType=%s) for %s — "
                "pending entry kept, awaiting terminal event",
                exec_type, order_ref,
            )
            return

        # ── TERMINAL events ────────────────────────────────────────────
        if exec_type == _ORDER_FILLED:
            status = "filled"
            reason = ""
            accepted = True
            cb_name = "on_order_filled"
        else:
            # ORDER_REJECTED — or any execution event that carries an
            # errorCode — is terminal-rejected. rin-r1 LOW-2: the reason
            # is the human-readable errorCode + description pair, never
            # a bare str(proto) dump.
            status = "rejected"
            reason = f"{error_code}: {description}".strip(": ").strip()
            accepted = False
            cb_name = "on_order_rejected"

        result = {
            "order_id": (
                f"close-{position_id}" if is_close
                else (
                    # FeedHub routes terminal events by the generated
                    # clientOrderId. A cTrader execution event may omit
                    # that field while still carrying its numeric orderId;
                    # never expose the wire orderId as the callback route
                    # key or the submitting client will miss the fill.
                    str(entry.get("_client_order_id", "") or "")
                    or client_order_id
                    or order_ref
                )
            ),
            "status": status,
            "accepted": accepted,
            "position_id": position_id,
            "filled_price": filled_price,
            "reason": reason,
        }
        # Resolve ATOMICALLY from the map's perspective: pop BEFORE the
        # waiter wake so a duplicate terminal event finds no entry and
        # cannot double-fire callbacks (the woken waiter's own pop then
        # becomes a no-op).
        self._pop_pending_entry(entry)
        entry["result"] = result
        entry["event"].set()
        if is_close:
            # Card 0b27abc1: close resolution is the close_position()
            # caller's verdict — NO terminal callback fanout (those are
            # the open-order attribution path; hub routes closes by
            # their own IPC order_id, not by this adapter verdict).
            # r3: today's TRADING_BAD_VOLUME close rejection was invisible
            # in broker logs — log EVERY terminal close verdict.
            logger.info(
                "SessionOrderApi: close-%s terminal: status=%s reason=%s",
                position_id, status, reason,
            )
            return

        order_ns = SimpleNamespace(
            order_id=result["order_id"],
            position_id=position_id,
            filled_price=filled_price,
            # rin-r1 LOW-2: the namespace carries the verdict so
            # session_owner.emit_order_* reads real fields (status was
            # always "" before; rejected reason was str(proto)).
            status=status,
            reason=reason,
        )
        for cb in list(self._callbacks[cb_name]):
            try:
                cb(order_ns, payload)
            except Exception:  # noqa: BLE001 — one bad consumer must not kill the stream
                logger.exception("SessionOrderApi: %s callback raised", cb_name)

    def _handle_order_error_payload(self, payload: Any, *, payload_type: Any = None) -> None:
        logger.info(
            "SessionOrderApi: order-error payload payloadType=%s execType=%s "
            "orderId=%s clientOrderId=%s positionId=%s errorCode=%s "
            "description=%s",
            payload_type if payload_type is not None else getattr(payload, "payloadType", None),
            getattr(payload, "executionType", None),
            getattr(payload, "orderId", None),
            getattr(payload, "clientOrderId", None),
            getattr(payload, "positionId", None),
            getattr(payload, "errorCode", None),
            getattr(payload, "description", None),
        )
        # Card d44d6e86: correlate a pending AMEND first — the amend's
        # structural ack raced us (error events arrive AFTER the ack),
        # so no _pending/_pending_closes entry would match and the event
        # would be silently dropped, leaving a naked position reported
        # as 'accepted'. ProtoOAOrderErrorEvent carries positionId.
        #
        # rin-r1 MEDIUM-1 (card d44d6e86): identity analysis FIRST, per
        # the vendored descriptor (OpenApiMessages_pb2:
        # ProtoOAOrderErrorEvent = payloadType, ctidTraderAccountId,
        # errorCode, orderId, positionId, description) and the amend
        # send path (ProtoOAAmendPositionSLTPReq = positionId only; the
        # SessionClient-generated clientMsgId is NOT echoed on the error
        # event). There is NO amend-unique wire identity to exact-match.
        # Tightened attribution instead: the event belongs to the amend
        # ONLY when no other in-flight intent can claim it —
        #   * a pending OPEN ORDER entry matches (sole in-flight / id
        #     fallback in _match_pending), or
        #   * a pending CLOSE is registered for the same positionId.
        # In both cases we fall through to the normal correlation below.
        # Residual ambiguity (documented, accepted): a SECOND concurrent
        # amend on the SAME position is indistinguishable on the wire —
        # mitigated structurally because _pending_amends holds ONE slot
        # per positionId, so amend_position_sltp calls for a position
        # are effectively serialized (the second call overwrites the
        # slot; the first waiter's pop is identity-guarded).
        amend_pid = getattr(payload, "positionId", None)
        amend_pid = int(amend_pid) if amend_pid else None
        amend_order_id = str(getattr(payload, "orderId", "") or "")
        amend_claimed_elsewhere = False
        if amend_pid is not None:
            with self._lock:
                other_close = self._pending_closes.get(amend_pid) is not None
            other_order = self._match_pending("", amend_order_id) is not None
            amend_claimed_elsewhere = other_close or other_order
        if amend_pid is not None and not amend_claimed_elsewhere:
            with self._lock:
                amend_entry = self._pending_amends.get(amend_pid)
            if amend_entry is not None:
                _error_code = str(getattr(payload, "errorCode", "") or "")
                _description = str(getattr(payload, "description", "") or "")
                _reason = (
                    f"{_error_code}: {_description}".strip(": ").strip()
                    or "order_error"
                )
                amend_entry["result"] = {
                    "status": "rejected",
                    "accepted": False,
                    "error_code": _error_code or "UNKNOWN",
                    "reason": _reason,
                }
                amend_entry["event"].set()
                with self._lock:
                    if self._pending_amends.get(amend_pid) is amend_entry:
                        self._pending_amends.pop(amend_pid, None)
                logger.warning(
                    "SessionOrderApi: AMEND-ERROR correlated — position_id=%d "
                    "errorCode=%s reason=%s (2132 arrived after the amend "
                    "ack; verdict upgraded to rejected, card d44d6e86)",
                    amend_pid, _error_code or "UNKNOWN", _reason,
                )
                return
        # ProtoOAOrderErrorEvent carries orderId/positionId — NO
        # clientOrderId — so correlation rides the orderId a prior
        # execution event recorded, falling back to a sole in-flight order.
        order_id = str(getattr(payload, "orderId", "") or "")
        entry = self._match_pending("", order_id)
        is_close = False
        if entry is None:
            # Card 0b27abc1: ProtoOAOrderErrorEvent carries positionId —
            # a pending CLOSE correlates by it (no clientOrderId of its
            # own), same fallback as the execution-event path.
            err_pid = getattr(payload, "positionId", None)
            err_pid = int(err_pid) if err_pid else None
            if err_pid is not None:
                with self._lock:
                    close_entry = self._pending_closes.get(err_pid)
                if close_entry is not None:
                    entry = close_entry
                    is_close = True
        if entry is None:
            logger.debug(
                "SessionOrderApi: order error for unknown/completed "
                "order %s ignored", order_id,
            )
            return
        error_code = str(getattr(payload, "errorCode", "") or "")
        description = str(getattr(payload, "description", "") or "")
        coid = entry.get("_client_order_id", "")
        # rin-r1 LOW-2: reason from errorCode + description, not str(proto).
        reason = f"{error_code}: {description}".strip(": ").strip() \
            or "order_error"
        if is_close:
            pid = entry.get("_position_id")
            result = {
                "order_id": f"close-{pid}",
                "status": "rejected",
                "accepted": False,
                "position_id": pid,
                "filled_price": None,
                "reason": reason,
            }
        else:
            result = {
                "order_id": coid or order_id or str(
                    entry.get("_client_order_id", "") or ""
                ),
                "status": "rejected",
                "accepted": False,
                "position_id": None,
                "filled_price": None,
                "reason": reason,
            }
        self._pop_pending_entry(entry)
        entry["result"] = result
        entry["event"].set()
        if is_close:
            # r3: terminal close verdicts MUST be visible in broker logs
            # (the 09:38Z rejection was not).
            logger.info(
                "SessionOrderApi: close-%s terminal: status=%s reason=%s",
                pid, "rejected", reason,
            )
            return  # no terminal callback fanout for closes (card 0b27abc1)
        order_ns = SimpleNamespace(
            order_id=result["order_id"], position_id=None, filled_price=None,
            status="rejected", reason=reason,
        )
        for cb in list(self._callbacks["on_order_rejected"]):
            try:
                cb(order_ns, payload)
            except Exception:  # noqa: BLE001
                logger.exception("SessionOrderApi: on_order_rejected callback raised")
