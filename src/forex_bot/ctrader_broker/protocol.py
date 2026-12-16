"""Broker wire protocol — newline-delimited JSON over a unix stream socket.

This module is TRANSPORT-ONLY and deliberately stdlib-only: it is imported
by both the broker IPC server and :mod:`ctrader_broker.client`. It must
NEVER import the cTrader adapter stack (enforced by
tests/unit/ctrader_broker/test_failclosed.py) — the client surface has no
direct-connect path by construction.

Frame format
------------
Request  ``{"v": 1, "id": "<corr>", "method": "status", "params": {}}\\n``
Response ``{"v": 1, "id": "<corr>", "ok": true,  "result": {...}}\\n``
         ``{"v": 1, "id": "<corr>", "ok": false, "error": {"code": "E_…",
          "message": "…"}}\\n``

Methods (CB1): ``status`` | ``positions`` | ``account`` | ``health`` |
``ping`` | ``orders``. ``account`` (card 165cc82f): trader snapshot — ``{account_id,
balance, currency, session_state, as_of}``; fields the wire does not
carry are ``None``, never fabricated (fail-closed E_NOT_CONNECTED when
the session is down).

Account surface (card adeb77e3): the broker may hold SEVERAL accounts
concurrently. Every method EXCEPT ``ping`` accepts an OPTIONAL
``params.account_id`` (int; default = primary) routing the request to
that account's own session; an unknown/malformed id is ``E_BAD_REQUEST``
naming the held accounts. ``status``/``health`` always return the
aggregate: legacy top-level fields stay PRIMARY-account truth, with
added ``accounts`` (str(id) → per-account snapshot) and ``accounts_held``
(sorted ids); ``health`` adds ``all_accounts_healthy``. Event frames
(bar/tick/positions/order) carry the ADDITIVE ``data.account_id``
field; ``subscribe-feed``'s optional ``account_id`` binds the client to
THAT account's stream (default primary — legacy consumers see exactly
today's event set). Order routes are keyed (account_id, order_id):
per-account ProtoOA order ids CAN collide.
Methods (CB2): ``subscribe-feed`` | ``unsubscribe-feed`` | ``send-order`` |
``auth-check``. Server→client streaming frames carry ``event`` instead of
``id``/``ok`` (see :func:`encode_event`).
Methods (card 51f6e373, D2): ``amend-position`` — amend ONE open
position's server-side SL/TP on THE owned session. Request params::

    {"position_id": <int>, "sl": <float>|null, "tp": <float>|null,
     "ref_price": <float>}

``ref_price`` is the caller-resolved current market reference used for
the FAIL-CLOSED protective-side gate (SL on the losing side is refused
with ``E_BAD_REQUEST`` — NOTHING is sent). The verdict is structural
(``submitted`` ack / ``rejected`` / ``indeterminate``) — amend fill
semantics are unverified on the live wire; callers re-verify via
``positions()`` (server truth).
Methods (CB3-lite, card 4347c1e3): ``fetch-trendbars`` — paged historical
bar pull over the bridge. Request params::

    {"symbol": "EURUSD", "timeframe": "M5", "start_ts": <epoch-s>,
     "end_ts": <epoch-s inclusive>, "limit": <1..MAX_TRENDBARS_PER_PAGE>}

Result::

    {"symbol", "timeframe", "start_ts", "end_ts",
     "bars": [{"ts", "open", "high", "low", "close", "volume"} …] ascending
     by period-start ``ts``, all within [start_ts, end_ts],
     "count": len(bars), "has_more": bool, "next_start_ts": int|null,
     "as_of": <ISO-8601 UTC>}

Paging contract (FROZEN — the drain runner depends on it): pages are
DISJOINT and ascending; when ``has_more`` is true ``next_start_ts`` is the
next page's ``start_ts`` (strictly greater than the previous page's
``start_ts``, ≤ ``end_ts``); when ``has_more`` is false ``next_start_ts``
MUST be null. Gaps inside the window are honestly EMPTY (a slot the broker
cannot serve simply never returns) — never fabricated. Request-shape
failures (empty symbol, unknown/empty timeframe, non-int timestamps,
``end_ts < start_ts``, ``limit`` out of range) raise ``E_BAD_REQUEST``;
session-down raises ``E_NOT_CONNECTED`` (transient).

Methods (card 21f19906): ``deals-history`` — paged deal-history pull over
the bridge (ProtoOADealListReq on THE owned session; single-session rule
holds — the one-shot consumer never touches Open API). Request params::

    {"from_ms": <epoch-ms>, "to_ms": <epoch-ms inclusive>,
     "limit": <1..MAX_DEALS_PER_PAGE>,          # limit optional
     "cursor_deal_id": <int>}                   # optional; page 2+ only

Result::

    {"from_ms", "to_ms",
     "deals": [{deal_id, order_id, position_id, volume, filled_volume,
                symbol_id, created_ms, executed_ms, last_update_ms,
                execution_price, trade_side, deal_status, commission,
                margin_rate, base_to_usd_conversion_rate, money_digits,
                close_position_detail: {...}|null} …] ascending by
                (executed_ms, deal_id), all within [from_ms, to_ms],
     "count": len(deals), "has_more": bool, "next_from_ms": int|null,
     "next_deal_id": int|null, "as_of": <ISO-8601 UTC>}

Paging contract (frozen-style, mirrors fetch-trendbars): KEYSET
pagination on the composite key ``(executed_ms, deal_id)`` — pages are
DISJOINT and ascending; page 2+ passes ``from_ms =`` the previous
page's ``next_from_ms`` plus ``cursor_deal_id =`` the previous page's
``next_deal_id``, and the server serves only rows whose key is
STRICTLY GREATER than ``(from_ms, cursor_deal_id)``. This is what lets
same-millisecond deals straddle a page boundary without being skipped
(a plain ``from_ms + 1`` cursor would drop them) or stalling (a plain
``from_ms`` cursor would re-serve the same prefix forever). When
``has_more`` is true ``next_from_ms``/``next_deal_id`` are the key of
the LAST deal of THIS page; when ``has_more`` is false BOTH MUST be
null. Request-shape failures (non-int timestamps, ``to_ms < from_ms``,
``limit`` out of range, ``cursor_deal_id`` non-int) raise
``E_BAD_REQUEST``; session-down raises ``E_NOT_CONNECTED`` (transient).
FAIL-CLOSED paging rules (card 21f19906 F2, sound under a CURSOR-BLIND
prefix provider — the wire carries no cursor field, so every provider
page is the first ``max_rows`` rows from ``from_ms``):
when the served prefix is FULL (clipped), ``has_more`` is ALWAYS true
(completeness is never claimed from a clipped page) and the cursor is
the last kept row's key; when the prefix is not full the window tail
was fully enumerated and ``has_more=false`` is honest even if rows
were consumed by the keyset drop; a FULL prefix entirely consumed by
the drop (ZERO survivors — the cursor cannot advance and the prefix
is stuck at the cluster start) raises ``E_INTERNAL``: completeness
past a same-millisecond cluster larger than one provider page is
UNPROVABLE and is never silently truncated. Provider-fact discipline
(card 21f19906 postmortem §2): the provider ordering/``hasMore``/
fromTimestamp-inclusivity assumptions behind this cursor scheme are
labeled UNVERIFIED until the live one-shot run; every counter-example
fails LOUD (server E_INTERNAL on a contradictory or stuck page,
client protocol violations on regressions), never silently.

Error codes
-----------
``E_BAD_REQUEST``   malformed frame / oversized / bad JSON; ALSO a
                    request-shape validation failure of a well-formed
                    frame (subscribe-feed/send-order params invalid — CB2
                    r2: distinct from E_NOT_CONNECTED so consumers can
                    tell "fix the request" from "retry later")
``E_UNKNOWN_METHOD`` method not in the CB1 surface
``E_NOT_CONNECTED`` broker-side session not operational (positions query)
``E_UNAVAILABLE``   client-side: socket absent/refused/timeout (broker down)
``E_INTERNAL``      dispatcher raised unexpectedly
"""

from __future__ import annotations

import json
from typing import Any

PROTOCOL_VERSION = 1

#: Client connect/answer budget — fail FAST and LOUD, never hang.
DEFAULT_CLIENT_TIMEOUT_S = 2.0

#: Hard frame cap; oversize frames get ``E_BAD_REQUEST`` and a closed conn.
MAX_MESSAGE_BYTES = 64 * 1024

#: CB3-lite (card 4347c1e3): hard cap per fetch-trendbars PAGE. A 64 KB
#: frame fits ~700 typical bar dicts; 500 keeps the reply comfortably under
#: the cap so one page can never trip MAX_MESSAGE_BYTES on either side.
MAX_TRENDBARS_PER_PAGE = 500

#: Card 21f19906 (deals-history): hard cap per deals-history PAGE. Deal
#: rows (with close_position_detail) run ~300–600 B of JSON each — 100
#: keeps the largest realistic page well under MAX_MESSAGE_BYTES on both
#: sides of the socket (same frame-budget discipline as trendbars).
MAX_DEALS_PER_PAGE = 100

METHODS: tuple[str, ...] = (
    "status",
    "positions",
    "account",
    "health",
    "ping",
    # CB2 (card d7776922):
    "subscribe-feed",
    "unsubscribe-feed",
    "send-order",
    "auth-check",
    # CB3-lite (card 4347c1e3): paged historical bar pull over the bridge.
    "fetch-trendbars",
    # Card 51f6e373 (D2): amend one position's server-side SL/TP
    # (fail-closed protective-side gate at the broker; manual/notify
    # default, auto mode config-gated OFF — arming is Ava-only).
    "amend-position",
    # Card a87d5bc6: read-only pending-orders listing per account
    # (one ProtoOATraderReq round trip — never a write route).
    "orders",
    # Card 21f19906: paged deal-history pull over the bridge
    # (ProtoOADealListReq on THE owned session — no second Open API
    # session, ever).
    "deals-history",
)

#: Feed channels a client can subscribe to (CB2).
FEED_CHANNELS: tuple[str, ...] = ("bar", "tick", "positions", "order")

E_BAD_REQUEST = "E_BAD_REQUEST"
E_UNKNOWN_METHOD = "E_UNKNOWN_METHOD"
E_NOT_CONNECTED = "E_NOT_CONNECTED"
E_UNAVAILABLE = "E_UNAVAILABLE"
E_INTERNAL = "E_INTERNAL"


class ProtocolViolation(Exception):
    """Server-side malformed frame; carries the wire error code to reply."""

    def __init__(self, message: str, *, code: str = E_BAD_REQUEST) -> None:
        super().__init__(message)
        self.code = code


# ── Encoding ───────────────────────────────────────────────────────────────


def encode_request(method: str, params: dict[str, Any] | None = None, req_id: str = "c1") -> bytes:
    """Encode one client request frame."""
    frame: dict[str, Any] = {"v": PROTOCOL_VERSION, "id": req_id, "method": method}
    if params is not None:
        frame["params"] = params
    return (json.dumps(frame, separators=(",", ":")) + "\n").encode("utf-8")


def encode_response_ok(result: Any, req_id: str = "c1") -> bytes:
    """Encode one success response frame."""
    frame = {"v": PROTOCOL_VERSION, "id": req_id, "ok": True, "result": result}
    return (json.dumps(frame, separators=(",", ":")) + "\n").encode("utf-8")


def encode_response_error(code: str, message: str, req_id: str = "c1") -> bytes:
    """Encode an error response frame."""
    frame = {
        "v": PROTOCOL_VERSION,
        "id": req_id,
        "ok": False,
        "error": {"code": code, "message": message},
    }
    return (json.dumps(frame, separators=(",", ":")) + "\n").encode("utf-8")


# ── Encoding (server→client events, CB2) ─────────────────────────────────


def encode_event(event: str, data: Any) -> bytes:
    """Encode one server-push event frame (streaming feed/orders/positions)."""
    frame = {"v": PROTOCOL_VERSION, "event": event, "data": data}
    return (json.dumps(frame, separators=(",", ":")) + "\n").encode("utf-8")


def looks_like_event(obj: Any) -> bool:
    """True when a decoded client-side frame is a server-push event."""
    return isinstance(obj, dict) and "event" in obj and "ok" not in obj


# ── Decoding (server side) ─────────────────────────────────────────────────


def parse_request(raw: bytes) -> tuple[str, dict[str, Any], str]:
    """Parse a request frame → ``(method, params, req_id)``.

    Raises:
        ProtocolViolation: on bad JSON, bad shape, wrong version, unknown
            method, or oversize frame.
    """
    if len(raw) > MAX_MESSAGE_BYTES:
        raise ProtocolViolation("frame exceeds MAX_MESSAGE_BYTES", code=E_BAD_REQUEST)
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolViolation(f"invalid JSON: {exc}", code=E_BAD_REQUEST) from exc
    if not isinstance(obj, dict):
        raise ProtocolViolation("request must be a JSON object", code=E_BAD_REQUEST)
    if obj.get("v") != PROTOCOL_VERSION:
        raise ProtocolViolation(
            f"unsupported protocol version: {obj.get('v')!r}", code=E_BAD_REQUEST
        )
    method = obj.get("method")
    if not isinstance(method, str) or not method:
        raise ProtocolViolation("missing method", code=E_BAD_REQUEST)
    if method not in METHODS:
        raise ProtocolViolation(f"unknown method: {method}", code=E_UNKNOWN_METHOD)
    params = obj.get("params", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ProtocolViolation("params must be an object", code=E_BAD_REQUEST)
    req_id = obj.get("id", "c1")
    if not isinstance(req_id, str):
        req_id = str(req_id)
    return method, params, req_id


# ── Decoding (client side) ─────────────────────────────────────────────────


def parse_response(raw: bytes) -> dict[str, Any]:
    """Parse a response frame; return the result payload on success.

    Raises:
        ctrader_broker.errors.BrokerProtocolError: lazily imported to keep
            the import graph acyclic; on ``ok: false`` the exception carries
            the wire ``error.code``.
    """
    from ctrader_broker.errors import BrokerProtocolError  # local: avoid cycle

    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BrokerProtocolError(f"unparseable broker reply: {exc}") from exc
    if not isinstance(obj, dict) or "ok" not in obj:
        raise BrokerProtocolError("broker reply missing ok/result envelope")
    if obj["ok"] is True:
        result = obj.get("result")
        if not isinstance(result, dict):
            raise BrokerProtocolError("ok reply missing result object")
        return result
    err = obj.get("error") or {}
    code = str(err.get("code", E_INTERNAL))
    message = str(err.get("message", "broker error"))
    raise BrokerProtocolError(message, error_code=code)
