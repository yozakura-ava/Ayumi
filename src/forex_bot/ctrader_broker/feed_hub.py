"""Broker feed hub — per-client subscriptions, event fanout, order routing.

CB2 (card d7776922). The hub lives ENTIRELY on the broker's single
supervisor thread (same contract as the IPC server): no locks, no threads.
It maps

* ``client_id`` → set of subscribed ``(channel, symbol)`` pairs + the
  bound account (card adeb77e3: ``subscribe-feed``'s optional
  ``account_id`` binds the client to THAT account's stream; per-account
  events are only delivered to clients bound to the same account), and
* ``(account_id, order_id)`` → ``client_id`` (fill/reject attribution —
  per-account ProtoOA order ids CAN collide, so routes are keyed by
  account first).

Account semantics: ``None`` account matches only ``None``-stamped events
(direct hub-level use); the broker's owner always stamps concrete account
ids on both sides in production.

Fanout pushes pre-encoded event frames through
:meth:`BrokerIPCServer.broadcast`; a client disconnect (or a slow-client
outbox drop) clears ALL of that client's state here via
:meth:`drop` — there is no such thing as a zombie subscription.

Symbol matching is case-insensitive; an empty symbol set on a channel means
"all symbols" for that channel.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable

from ctrader_broker import protocol

logger = logging.getLogger("ayumi.broker.feedhub")

Subscription = tuple[str, str]  # (channel, symbol)


class FeedHub:
    """Multiplexed bar/tick/positions/order fanout to IPC subscribers."""

    def __init__(self, broadcast_fn: Callable[[bytes, list[int]], int]) -> None:
        self._broadcast = broadcast_fn
        # cid → set of (channel, symbol-upper-or-"*")
        self._subs: dict[int, set[Subscription]] = {}
        # cid → bound account_id (card adeb77e3); None = account-less.
        self._cid_account: dict[int, int | None] = {}
        # (account_id-or-None, order_id str) → cid
        self._order_routes: dict[tuple[int | None, str], int] = {}
        self._order_routes_lock = threading.RLock()

    # ── Subscriptions ──────────────────────────────────────────────────────

    def subscribe(
        self,
        cid: int,
        channels: list[str],
        symbols: list[str],
        account_id: int | None = None,
    ) -> dict:
        """Register one client's subscriptions (validated by the caller).

        ``account_id`` binds the client to that account's stream (card
        adeb77e3): only events stamped with the SAME account id fan out to
        this client. Omitted (None) → account-less binding (legacy
        hub-level use); the broker owner always passes its concrete id.
        """
        sym_set = {s.strip().upper() for s in symbols if s and s.strip()} or {"*"}
        pairs: set[Subscription] = set()
        for channel in channels:
            for symbol in sym_set:
                pairs.add((channel, symbol))
        self._subs[cid] = pairs
        self._cid_account[cid] = account_id
        result = {
            "client_id": cid,
            "channels": sorted({c for c, _ in pairs}),
            "symbols": sorted(sym_set),
        }
        if account_id is not None:
            result["account_id"] = account_id
        return result

    def unsubscribe(self, cid: int) -> dict:
        self._subs.pop(cid, None)
        self._cid_account.pop(cid, None)
        return {"client_id": cid, "unsubscribed": True}

    def drop(self, cid: int) -> None:
        """Connection gone (or slow-dropped): clear subscriptions, the
        account binding AND any pending order routes — fills after a drop
        are not deliverable, and the client re-subscribes fresh on
        recovery."""
        if self._subs.pop(cid, None) is not None:
            logger.info("feed hub: dropped client cid=%d (subscriptions cleared)", cid)
        self._cid_account.pop(cid, None)
        with self._order_routes_lock:
            self._order_routes = {
                route: route_cid for route, route_cid in self._order_routes.items()
                if route_cid != cid
            }

    def subscriber_count(
        self, channel: str | None = None, *, account_id: int | None = None
    ) -> int:
        if channel is None:
            return len(self._subs)
        return sum(
            1
            for cid, pairs in self._subs.items()
            if (account_id is None or self._cid_account.get(cid) == account_id)
            and self._wants(pairs, channel, "*")
        )

    # ── Fanout ─────────────────────────────────────────────────────────────

    def fanout(
        self,
        channel: str,
        data: Any,
        *,
        symbol: str | None = None,
        account_id: int | None = None,
    ) -> int:
        """Push one event to every client subscribed to (channel, symbol)
        on the SAME account (card adeb77e3 account isolation)."""
        sym = (symbol or "*").strip().upper()
        targets = [
            cid
            for cid, pairs in self._subs.items()
            if self._cid_account.get(cid) == account_id
            and self._wants(pairs, channel, sym)
        ]
        if not targets:
            return 0
        payload: dict[str, Any] = dict(data) if isinstance(data, dict) else {"value": data}
        payload.setdefault("channel", channel)
        if symbol is not None:
            payload.setdefault("symbol", sym)
        return self._broadcast(protocol.encode_event(channel, payload), targets)

    # ── Order routing ──────────────────────────────────────────────────────

    def route_order(self, order_id: str, cid: int, *, account_id: int | None = None) -> None:
        """Attribute order_id to the submitting client (CB2 send-order).

        Keyed ``(account_id, order_id)`` — per-account ProtoOA order ids
        can collide across accounts, so the account is part of the key.
        """
        with self._order_routes_lock:
            self._order_routes[(account_id, str(order_id))] = cid

    def unroute_order(
        self, order_id: str, cid: int, *, account_id: int | None = None
    ) -> None:
        """Remove a provisional route without touching another client's route."""
        with self._order_routes_lock:
            key = (account_id, str(order_id))
            if self._order_routes.get(key) == cid:
                self._order_routes.pop(key, None)

    def emit_order_event(
        self, order_id: str, kind: str, data: dict, *, account_id: int | None = None
    ) -> bool:
        """Dispatch a fill/reject/ack event back to the submitting client.

        Returns False when no route exists (order submitted before CB2 or
        its client vanished) — logged loudly, never silently swallowed.
        """
        oid = str(order_id)
        with self._order_routes_lock:
            cid = self._order_routes.pop((account_id, oid), None)
        if cid is None or cid not in self._subs:
            logger.warning(
                "feed hub: no live route for order event %s (%s) — "
                "submitting client gone or route missing", oid, kind,
            )
            return False
        payload = dict(data)
        payload.setdefault("order_id", oid)
        payload.setdefault("kind", kind)
        if account_id is not None:
            payload["account_id"] = account_id
        payload["channel"] = "order"
        return bool(self._broadcast(protocol.encode_event("order", payload), [cid]))

    def pending_order_routes(self) -> int:
        with self._order_routes_lock:
            return len(self._order_routes)

    # ── Internals ──────────────────────────────────────────────────────────

    @staticmethod
    def _wants(pairs: set[Subscription], channel: str, symbol: str) -> bool:
        return (channel, "*") in pairs or (channel, symbol) in pairs
