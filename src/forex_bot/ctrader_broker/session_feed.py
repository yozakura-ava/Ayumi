"""Broker session feed source — cTrader spot events → tick/bar fanout (card 49ede470).

Closes the CB2/CB3 gap diagnosed in ``data/bug-diagnoses/49ede470-*.md``:
``build_components`` used to pass ``feed_source=None``, so the broker accepted
IPC feed subscriptions but never produced a single bar/tick event — every
subscriber (engine BrokerSpotFeed, LiveWriter) starved with hub=0.

This module composes the EXISTING, proven primitives on THE single broker-owned
cTrader session (RULE #1 — no second connection, no credential custody here):

* ``cTraderSession.register_message_handler(PROTO_OA_SPOT_EVENT, ...)`` —
  spot events land on the reactor thread.
* ``cTraderSession.subscribe_market_data(symbol_ids)`` — spot subscription on
  THE session (symbol ids resolved via ``ProtoOASymbolsListReq``).
* ``ame_market_hub.MarketHub`` (frozen ``BarBuilder`` composition) — ticks →
  per-symbol/timeframe closed bars keyed ``"SYMBOL:<minutes>"``.

Duck-typed surface expected by ``SessionOwner._wire_feed_source`` (CB2 contract):
``on_tick(cb)`` / ``on_bar_closed(cb)`` — the owner registers its emit_* methods,
which enqueue onto the supervisor-loop queue, keeping every hub/IPC selector
mutation on the loop thread. The reactor-thread paths here touch ONLY
thread-safe state (MarketHub's internal lock + the owner's queue), so the
CB2 r2 threading contract holds.

Price decoding follows the universal cTrader rule already documented in the
adapter's spot-event handler: raw bid/ask are encoded at 5-decimal
precision regardless of display digits (forced divisor 10**5; display digits
never exceed 5 for the symbols this broker serves). No direct-connect stack
is imported or referenced here — this module rides THE owned session only.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Callable

from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOASymbolsListReq
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
    PROTO_OA_SPOT_EVENT,
)
from ctrader_open_api.protobuf import Protobuf

from ame_market_hub import MarketHub

logger = logging.getLogger("ayumi.broker.session_feed")

#: Universal raw-price divisor (cTrader encodes bid/ask at 5 decimals).
_PRICE_DIVISOR = 10**5


class SessionFeedSource:
    """Produces tick + closed-bar events from THE owned cTrader session.

    Wire order (production): construct with symbol/timeframe config →
    ``SessionOwner.start()`` registers ``self`` as the duck-typed feed source
    (``_wire_feed_source`` binds emit callbacks) → ``attach(session, account_id)``
    on every successful connect (reconnect-safe: handlers are per-session).
    """

    def __init__(self, symbols: list[str], timeframes: list[int]) -> None:
        norm = [str(s).strip().upper() for s in symbols if s and s.strip()]
        if not norm:
            raise ValueError("SessionFeedSource: empty symbol list (loud config error)")
        if not timeframes or any(int(t) <= 0 for t in timeframes):
            raise ValueError("SessionFeedSource: invalid timeframes (loud config error)")
        self._symbols = norm
        self._timeframes = [int(t) for t in timeframes]
        self._hub = MarketHub()
        for symbol in self._symbols:
            self._hub.attach_symbol(symbol, tuple(self._timeframes))
        self._hub.register_bar_callback(self.hub_bar_callback)
        self._tick_cb: Callable[[Any], None] | None = None
        self._bar_cb: Callable[[str, dict], None] | None = None
        self._session: Any = None
        self._symbol_ids: dict[int, str] = {}
        self._pending_symbol_ids: dict[int, str] = {}
        #: Diagnostics for status/logging (thread-safe read of build-time state).
        self.attached_session = None
        self.subscribed_symbol_ids: list[int] = []

    # ── CB2 duck-typed registration surface ────────────────────────────────

    def on_tick(self, cb: Callable[[Any], None]) -> None:
        self._tick_cb = cb

    def on_bar_closed(self, cb: Callable[[str, dict], None]) -> None:
        self._bar_cb = cb

    # ── Attach (per successful connect) ────────────────────────────────────

    def attach(self, session: Any, account_id: int) -> bool:
        """Register the spot handler + subscribe market data on THE session.

        Returns True when subscribed; False is LOUD (logged) but never raises
        into the connect path — the writer's attach-stall guard remains the
        backstop for a session that connects but yields no feed.
        """
        self._session = session
        self.attached_session = session
        # Fail-closed (card 49ede470 Rin F1): drop any prior session's symbol
        # map at attach entry so a failed attach can never leave stale ids or
        # names observable via subscribed_symbol_names().
        self._symbol_ids = {}
        self.subscribed_symbol_ids = []
        session.register_message_handler(PROTO_OA_SPOT_EVENT, self._on_spot_message)
        ids = self._resolve_symbol_ids(session, int(account_id))
        if not ids:
            logger.error(
                "feed source: no requested symbols resolved (wanted=%s) — "
                "no spot subscription issued (loud)",
                self._symbols,
            )
            return False
        if not session.subscribe_market_data(ids):
            logger.error(
                "feed source: subscribe_market_data failed for ids=%s (loud)", ids
            )
            return False
        # Publish resolved ids ONLY after subscribe_market_data succeeds so
        # subscribed_symbol_names() stays empty on any failed attach (fail-closed).
        self._symbol_ids = self._pending_symbol_ids
        self.subscribed_symbol_ids = list(ids)
        logger.info(
            "feed source: spot subscription live symbols=%s ids=%s timeframes=%s",
            self._symbols, ids, self._timeframes,
        )
        return True

    # ── Reactor thread: spot event ingestion ───────────────────────────────

    def _on_spot_message(self, message: Any) -> None:
        """PROTO_OA_SPOT_EVENT handler (reactor thread).

        Touches only thread-safe state: MarketHub (locked) and the owner's
        emit_* callbacks (queue-backed per CB2 r2).
        """
        payload = Protobuf.extract(message)
        if payload is None:
            return
        symbol = self._symbol_ids.get(int(payload.symbolId))
        if symbol is None:
            return  # not a subscribed symbol (or map not yet resolved)
        raw_bid, raw_ask = int(payload.bid), int(payload.ask)
        if raw_bid == 0 and raw_ask == 0:
            return
        ts_raw = int(payload.timestamp) / 1000
        ts = datetime.fromtimestamp(
            ts_raw if ts_raw > 0 else datetime.now(timezone.utc).timestamp(),
            tz=timezone.utc,
        )
        bid, ask = raw_bid / _PRICE_DIVISOR, raw_ask / _PRICE_DIVISOR
        if raw_bid == 0 or raw_ask == 0 or bid >= ask:
            return
        if self._tick_cb is not None:
            try:
                self._tick_cb({"symbol": symbol, "ts": ts, "bid": bid, "ask": ask})
            except Exception:  # noqa: BLE001 — one bad event must not kill the stream
                logger.exception("tick callback raised (loud, event dropped)")
        hub_tick = SimpleNamespace(timestamp=ts, bid=bid, ask=ask, mid=(bid + ask) / 2)
        self._hub.ingest_tick(hub_tick, symbol)

    # ── Symbol-attach verification accessor (card 003367a8) ──────────

    def subscribed_symbol_names(self) -> list[str]:
        """Live spot-subscription set (post-attach) for loud attach checks.

        Empty before a successful attach — but subscribe-feed is refused
        while the session is not operational, so an empty set is never
        observable by a subscriber in production.
        """
        return sorted(set(self._symbol_ids.values()))

    # ── Internals ──────────────────────────────────────────────────────────

    def _resolve_symbol_ids(self, session: Any, account_id: int) -> list[int]:
        """Resolve wanted symbol names → cTrader ids via ProtoOASymbolsListReq."""
        req = ProtoOASymbolsListReq()
        req.ctidTraderAccountId = account_id
        try:
            res = session.send(req, "symbols_list_feed_source", timeout=15)
        except Exception as exc:  # noqa: BLE001 — classified upstream on reconnect
            logger.error("feed source: SymbolsListReq failed: %s (loud)", exc)
            return []
        if res is None:
            logger.error("feed source: SymbolsListReq timed out (loud)")
            return []
        payload = Protobuf.extract(res)
        if payload is None or not hasattr(payload, "symbol"):
            logger.error("feed source: SymbolsListRes unusable (loud)")
            return []
        wanted = set(self._symbols)
        resolved: dict[int, str] = {}
        for sym in payload.symbol:
            name = str(sym.symbolName).strip().upper()
            if name in wanted:
                resolved[int(sym.symbolId)] = name
        missing = sorted(wanted - set(resolved.values()))
        if missing:
            logger.error(
                "feed source: symbols not found on broker account: %s (loud)", missing
            )
        # Held locally; attach() publishes to self._symbol_ids only after the
        # market-data subscription succeeds (fail-closed, Rin F1).
        self._pending_symbol_ids = resolved
        return sorted(resolved)

    # ── MarketHub fan-out seam (called by MarketHub on ingest thread) ──────

    def hub_bar_callback(self, bar_key: str, bar: dict) -> None:
        """Adapt MarketHub's ``"SYM:<minutes>"`` keys to owner emit_bar.

        Owner ``emit_bar`` derives ``period_minutes`` from an ``M``-prefixed
        suffix, and the LiveWriter rebuilds ``"SYM:<minutes>"`` keys from it —
        so the key is re-prefixed here (``SYM:15`` → ``SYM:M15``) and the bar
        dict gains ``symbol`` for the writer's rebuild path.
        """
        if self._bar_cb is None:
            return
        symbol, _, minutes = str(bar_key).partition(":")
        payload = dict(bar)
        payload["symbol"] = symbol
        try:
            self._bar_cb(f"{symbol}:M{int(minutes)}", payload)
        except Exception:  # noqa: BLE001 — contained (MarketHub also guards)
            logger.exception("bar callback raised (loud, event dropped)")
