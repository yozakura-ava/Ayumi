"""BrokerSpotFeed — ForwardTestEngine market+order feed riding broker IPC (CB3).

RULE #1 (Owner 2026-11-17T15:36Z): ONE cTrader connection, ENTIRE SERVER.
This adapter is a BROKER FEED CLIENT (mirrors the market_duckdb_writer
"live acquisition VIA BROKER" pattern, card d7776922): it never opens a
cTrader session, never builds credentials, never constructs the direct
adapter stack. Ticks arrive via ``BrokerFeedClient`` (channels ``tick`` +
``order``); orders are routed by the broker's ``send-order`` on THE owned
session (session_owner.py) with fill/reject events correlated back to this
client.

Fail-closed semantics:
  * Broker socket absent at start → loud failure (start() False), no
    direct-connect fallback exists here by construction.
  * Order submit without the broker → Order REJECTED (reason carries the
    BrokerError), never a fabricated ack, never a silent drop.
  * SL/TP gate (owner ruling, card b9f08e6f): NAKED demo orders are
    forbidden at every tier. An order carrying ``sl`` and/or ``tp`` is
    forwarded to the broker (``duck_order_submit`` forwards them inline;
    a session that cannot carry them fails loud). An order with NEITHER
    is refused (status REJECTED, reason ``broker_naked_order_forbidden``)
    — there is no opt-out.

Import discipline: ctrader_broker (stdlib-only transport) + adapter model
types only — same rule as the broker package itself (tests/unit/
ctrader_broker/test_failclosed.py guards the reverse direction).
"""

from __future__ import annotations

import hashlib
import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from ctrader_broker import BrokerClient, BrokerError, BrokerFeedClient
from ctrader_broker.client import account_binding_ok
from ctrader_broker.config import default_socket_path
from ctrader_broker.errors import BrokerProtocolError, WrongSideSLRefused

from .market_data_feed import SymbolInfo, Tick
from .models import Order, OrderStatus, OrderType, TradeDirection

logger = logging.getLogger("ayumi.broker.broker_feed_adapter")

_ORDER_TIMEOUT_SEC = 30.0
# Card 3ebc5f12 (boot race, fold cbab32c7): bounded subscribe retry — the
# second roster may reach start() before the broker socket is serving.
# Total bound ≈ 8 attempts with exponential backoff 5→10→20→40→60→60→60 s
# ≈ 255 s of sleep budget (~4 min), then fail loud (one-shot fail was the
# cbab32c7 outage shape). Card dae76d21: exponential backoff replaces the
# flat 6 × 5 s schedule (broker cold-start can exceed 30 s).
_SUBSCRIBE_ATTEMPTS = 8
_SUBSCRIBE_RETRY_BASE_DELAY_S = 5.0
_SUBSCRIBE_RETRY_MAX_DELAY_S = 60.0


def _subscribe_retry_delay_s(attempt: int) -> float:
    """Exponential backoff after failed subscribe ``attempt`` (1-based).

    5 s → 10 s → 20 s → 40 s → 60 s (capped). Card dae76d21.
    """
    return min(
        _SUBSCRIBE_RETRY_MAX_DELAY_S,
        _SUBSCRIBE_RETRY_BASE_DELAY_S * (2 ** max(0, attempt - 1)),
    )

_INDETERMINATE_REASON = "indeterminate_awaiting_event"
_TIMEOUT_ESCALATION_THRESHOLD = 3
# Card 05b0d356: terminal verdicts that win over a stale tracker timeout.
# An order event that already applied (to THIS pair, or to a sibling pair
# keyed under the same broker order id) is authoritative — the post-wait
# timeout block must reconcile against it before downgrading to
# indeterminate (T0: fill applied 00:30:03Z, orphaned waiter stamped
# indeterminate at 00:30:33Z with real latency <1s).
_TERMINAL_ORDER_STATUSES = (
    OrderStatus.FILLED,
    OrderStatus.REJECTED,
    OrderStatus.CANCELLED,
)


def derive_intent_id(*parts: Any) -> str:
    """Stable broker intent id from a trade intent's identity content
    (card af0b0301).

    The roster re-dispatches the SAME trade intent on its evaluation
    cadence while the previous attempt stays unresolved — each dispatch
    used to mint a fresh broker clientOrderId, so the broker routed a
    DUPLICATE wire order (T0: USDJPY opened 3× at an exact 30s cadence).
    Keying the id on the signal's stable content (strategy, symbol,
    direction, entry/SL/TP) makes every re-dispatch of the same intent
    collapse onto ONE broker-side intent registry entry: the broker routes
    the wire request exactly once and hands back the awaited/recorded
    verdict. Content-equivalence is intentional: a same-content dispatch
    after RESOLUTION receives the recorded verdict (never a second wire
    order) — that is the designed duplicate-kill semantics of card
    af0b0301.
    """
    payload = "|".join("" if p is None else str(p) for p in parts)
    return "sig-" + hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


def _parse_ts(ts: Any) -> Optional[datetime]:
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(float(ts), tz=timezone.utc)
    if isinstance(ts, str):
        try:
            parsed = datetime.fromisoformat(ts)
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None  # type: ignore[return-value]


_SIDE_BY_VALUE = {1: "buy", 2: "sell"}


def _coerce_position_id(value: Any) -> Optional[int]:
    """Best-effort position-id coercion for close-seam matching (card
    df83a7e6). Wire payloads carry ints; tolerate numeric strings. None when
    absent/unusable — an event without a position id can never be resolved
    to a tracked position."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _is_fill_like(data: dict) -> bool:
    """True when an order event carries a terminal-fill verdict (same
    predicate _apply_order_event maps to OrderStatus.FILLED)."""
    kind = str(data.get("kind", ""))
    status = str(data.get("status", "")).lower()
    return kind == "filled" or status in ("filled", "executed")


def _first_number(value: Any) -> Optional[float]:
    """Float coercion that keeps absence honest (None stays None — never a
    fabricated 0.0)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None

# Card b761beaf: the SDK protoc enums are PLAIN INTS (verified:
# ``hasattr(ProtoOAOrderType.MARKET, 'name') == False``), so the old
# ``getattr(order_type, 'name', str(order_type))`` gate turned MARKET
# (int 1) into the string "1" and refused EVERY order ("broker surface is
# market open/close only"). Resolve names through the wire-value map
# first; enum-like objects and raw strings are handled as fallbacks.
_PROTO_ORDER_TYPE_NAMES = {
    1: "MARKET",
    2: "LIMIT",
    3: "STOP",
    4: "STOP_LOSS_TAKE_PROFIT",
    5: "MARKET_RANGE",
    6: "STOP_LIMIT",
}


def _order_type_name(order_type: Any) -> str:
    """Resolve an order type to its canonical cTrader name.

    Accepts ``ProtoOAOrderType`` members (plain ints on this SDK), raw
    wire ints, enum-like objects with ``.name``, and plain strings.
    """
    if isinstance(order_type, bool):
        return str(order_type).strip().upper()
    if isinstance(order_type, int):
        return _PROTO_ORDER_TYPE_NAMES.get(order_type, str(order_type).strip().upper())
    name = getattr(order_type, "name", None)
    if name is None:
        try:
            return _PROTO_ORDER_TYPE_NAMES.get(int(order_type), str(order_type).strip().upper())
        except (TypeError, ValueError):
            return str(order_type).strip().upper()
    return str(name).strip().upper()


def _side_to_wire(side: Any) -> str:
    # ctrader_open_api pb2 enums surface as plain ints (BUY=1, SELL=2);
    # accept ints, enum-ish objects, and plain strings.
    if isinstance(side, bool):
        raise ValueError(f"invalid order side {side!r}")
    if isinstance(side, int):
        wire = _SIDE_BY_VALUE.get(side)
    else:
        name = getattr(side, "name", None)
        if name is None:
            try:
                wire = _SIDE_BY_VALUE.get(int(side))
            except (TypeError, ValueError):
                wire = None
        else:
            wire = str(name).strip().lower()
    if wire not in ("buy", "sell", "long", "short"):
        raise ValueError(f"invalid order side {side!r}")
    return wire


class BrokerSpotFeed:
    """Drop-in engine feed: broker-IPC ticks in, broker-routed orders out.

    Implements the OpenApiSpotFeed subset ForwardTestEngine consumes:
    ``start(auto_subscribe=...)`` / ``stop`` / ``is_running`` /
    ``symbols`` / ``name_to_id`` / ``resolve_symbol_id`` /
    ``lots_to_volume`` / ``on_tick`` / ``new_order`` /
    ``set_kill_switch`` / ``validate_wiring``.
    """

    #: Engine gate (card b9f08e6f): marks this as a broker-routed feed so
    #: order paths accept it beside OpenApiSpotFeed.
    broker_routed = True

    def __init__(
        self,
        symbols: list[str],
        *,
        socket_path: str | Path | None = None,
        lot_size: int = 100_000,
        lot_sizes: dict[str, int] | None = None,
        pip_size: float = 0.0001,
        digits: int = 5,
        order_timeout_s: float = _ORDER_TIMEOUT_SEC,
        client_factory: Callable[..., Any] | None = None,
        status_client_factory: Callable[[], Any] | None = None,
        reconcile_interval_s: float = 30.0,
        account_id: int | str | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        # Card dae76d21: test-injectable sleep seam for the bounded
        # subscribe backoff; production default is time.sleep.
        self._sleep = sleep or time.sleep
        # Card 3ebc5f12: per-account routing — the roster's configured
        # account id binds subscribe-feed AND every order/position route
        # on THE single shared broker connection (RULE #1). None = legacy
        # primary binding (behavior unchanged). Digit-strings (slot-token
        # resolution output) coerce to int; anything non-numeric fails
        # loud — the wire contract is params.account_id: int.
        if account_id is None:
            self._account_id: int | None = None
        else:
            _text = str(account_id).strip()
            if not _text.isdigit():
                raise ValueError(
                    f"BrokerSpotFeed: unsafe account_id {_text!r} — must be a "
                    "numeric ctid account id (card 3ebc5f12 fail-closed)"
                )
            self._account_id = int(_text)
        self._symbol_names = [s.upper().replace("/", "") for s in symbols]
        # Card 0b27abc1 r3: per-symbol lot sizes (units per 1.0 lot,
        # normalized-name keys) — the engine-side mirror of the broker's
        # ProtoOASymbolsListRes lotSize (wire authority). A symbol absent
        # from the map falls back to the scalar ``lot_size`` (100_000 FX
        # default) and logs LOUD below so a metals-on-default wiring
        # mistake can never hide.
        normalized_lots = {
            str(k).strip().upper().replace("/", ""): int(v)
            for k, v in (lot_sizes or {}).items()
        }
        seen: set[str] = set()
        self._symbols_by_id: dict[int, SymbolInfo] = {}
        self._name_to_id: dict[str, int] = {}
        for idx, name in enumerate(self._symbol_names, start=1):
            if name in seen:
                raise ValueError(f"duplicate feed symbol {name!r}")
            seen.add(name)
            sid = 10_000 + idx  # engine-local id space; broker uses names
            effective_lot = normalized_lots.get(name, lot_size)
            self._symbols_by_id[sid] = SymbolInfo(
                symbol_id=sid, name=name, pip_size=pip_size,
                digits=digits, lot_size=effective_lot,
            )
            self._name_to_id[name] = sid
            # r4 (rin r3 LOW-2): warn ONLY for symbols the caller did NOT
            # map — an explicit lot_sizes entry (even 100_000) is a
            # deliberate config, not a default; warning on it was noise
            # that drowned the real wiring-mistake signal.
            if name not in normalized_lots:
                logger.warning(
                    "BrokerSpotFeed: %s lot_size defaulted to 100000 (FX) — "
                    "verify against the broker's ProtoOASymbolsListRes.lotSize "
                    "(card 0b27abc1: XAUUSD=100, XAGUSD=5000)", name,
                )
        self._socket_path = Path(socket_path) if socket_path else default_socket_path()
        self._lot_size = lot_size
        self._order_timeout = order_timeout_s
        self._client_factory = client_factory or BrokerFeedClient
        # Card 62a741f3: the binding guard's one-shot status probe runs on
        # a REAL BrokerClient (fresh connection per probe) — the feed
        # client does NOT connect its socket until subscribe(), so asking
        # the feed client pre-subscribe always failed loud with
        # 'broker feed client not connected' (live-verified 2026-11-30).
        # Injectable for tests; production default is the real client.
        self._status_client_factory = status_client_factory or (
            lambda: BrokerClient(self._socket_path, timeout_s=30.0)
        )
        self._client: Any = None
        self._running = False
        self._closed = False
        self._executors_closed = False
        self._connection_failed = False
        self._connection_epoch = 0
        self._tick_callbacks: list[Callable[[Tick], None]] = []
        # Card df83a7e6: "on_position_closed" carries broker-side close
        # verdicts for TRACKED positions (close-class order events whose
        # order id was never engine-submitted, and reconcile-sweep
        # detections) — the live-mode close path the paper_trader bypass
        # leaves otherwise unreachable (engine _register_blend_position_
        # mapping docstring).
        self._callbacks: dict[str, list[Callable[..., None]]] = {
            "on_order_filled": [],
            "on_order_rejected": [],
            "on_order_cancelled": [],
            "on_position_closed": [],
        }
        # Order-scoped callbacks serialize registration with terminal event
        # application under _lock. Keys use object identity so pending orders
        # remain correlated across broker-id assignment/re-keying.
        self._order_callbacks: dict[int, dict[str, list[Callable[..., None]]]] = {}
        # Card df83a7e6 close-event seam: position_id → open-position meta
        # for fills this feed observed. Broker-forged SL/TP close orders
        # carry NEW order ids (never in _pending), so close-class events are
        # resolved against THIS set (by position identity, not order id).
        # Entries are removed on close delivery; the bounded reconcile sweep
        # (below) is the seam that works against today's broker wire, where
        # the close execution events are dropped broker-session-side
        # (broker_order_state._handle_execution_payload unknown-entry branch).
        self._tracked_positions: dict[int, dict] = {}
        # Consecutive successful open-set reads are required before an
        # absent position is surfaced as broker-closed.  This is deliberately
        # separate from the age grace: rehydrated ladder positions may already
        # be old, while one transient roster omission must remain fail-closed.
        self._reconcile_absent_reads: dict[int, int] = {}
        self._reconcile_interval_s = float(reconcile_interval_s)
        self._reconcile_stop = threading.Event()
        self._reconcile_thread: threading.Thread | None = None
        # Consecutive UNKNOWN position reads are retained for the periodic
        # health block; an unknown book is never treated as flat.
        self._reconcile_failures = 0
        self._kill_switch: Any = None
        self._lock = threading.Lock()
        # Serializes amend-position requests (protective-side gate uses a
        # point-in-time ref price — phase 2d, card 42c968e7).
        self._amend_lock = threading.Lock()
        # order_id → (Order, threading.Event)
        self._pending: dict[str, tuple[Order, threading.Event]] = {}
        # fill/reject events that raced ahead of the submit response
        self._early: dict[str, dict] = {}
        # Consecutive same-intent waits are tracked so a deduped roster retry
        # cannot churn silently forever after the first timeout.
        self._intent_timeout_counts: dict[str, int] = {}
        # Card c133ccfa: consecutive still-pending LIMIT timeouts (slow
        # fills) tracked separately from genuinely missing terminal events.
        self._intent_slow_fill_counts: dict[str, int] = {}
        # Strategy callbacks run on the IPC reader thread. Keep blocking
        # order submission off that thread so replies and ticks remain
        # deliverable while the broker waits for a verdict.
        self._order_submitter = ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="broker-order-submit"
        )
        self._tick_dispatchers = tuple(
            ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"broker-tick-{idx}")
            for idx in range(4)
        )
        self._tick_capacity = tuple(threading.BoundedSemaphore(32) for _ in range(4))
        # Card c25adf0c: last-seen tick per normalized symbol, so get_tick()
        # can serve a fail-closed ref price. Freshness clock is cache-time
        # time.monotonic() — tick.timestamp is broker time, not local.
        # (symbol, (tick, cached_monotonic))
        self._last_tick: dict[str, tuple[Tick, float]] = {}
        # Card 24e030b9: order events are applied on an ORDERED single-worker
        # executor instead of inline on the IPC reader thread. The reader
        # thread (BrokerFeedClient._read_loop → _handle_frame) also delivers
        # send-order replies (reply_q correlation) and tick fanout; running
        # slow fill/reject callbacks inline there serializes verdict
        # application against reply delivery — at bar closes (N intents + N
        # verdicts + M ticks in one burst) every concurrent send-order
        # waiter's measured latency inflates toward its 30s timeout even
        # when the broker answered instantly (T0: BrokerUnavailableError
        # "did not answer within timeout" with the broker healthy).
        # Single worker preserves wire arrival order (verdict authority);
        # stop()/close() drain/shutdown it like the other feed executors.
        self._order_event_dispatcher = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="broker-order-events"
        )
        # Bench/diagnostic opt-out (card 24e030b9): forces the pre-card
        # inline application path so the contention window is measurable
        # A/B. Production default is the dispatched (mitigated) path.
        self._inline_order_events = (
            os.environ.get("AYUMI_INLINE_ORDER_EVENTS", "") == "1"
        )

    # ── Lifecycle ──────────────────────────────────────────────────────────

    def start(self, auto_subscribe: list[str] | None = None) -> bool:
        if self._running:
            return True
        if self._closed:
            logger.error("BrokerSpotFeed: refusing start after close")
            return False
        wanted = [s.upper().replace("/", "") for s in (auto_subscribe or self._symbol_names)]
        unknown = [s for s in wanted if s not in self._name_to_id]
        if unknown:
            logger.error("BrokerSpotFeed: refusing unknown subscribe symbols %s", unknown)
            return False
        with self._lock:
            self._connection_epoch += 1
            self._connection_failed = False
        self._client = self._client_factory(
            socket_path=self._socket_path,
            on_event=self._on_event,
            on_disconnect=self._on_disconnect,
            on_reconnect=self._on_reconnect,
        )
        # Card 3ebc5f12: fail-closed account binding guard — BEFORE the
        # subscribe handshake, verify the configured account is in the
        # broker's accounts_held AND connected. Anything else (unknown id,
        # held-but-disconnected, status missing the aggregate fields) is a
        # LOUD refusal with start() False — never a silent fallback to the
        # broker default (primary). That fallback is exactly the
        # research-account cross-trade this guard exists to prevent.
        if self._account_id is not None and not self._verify_account_binding(self._client):
            try:
                self._client.close()
            except Exception:  # noqa: BLE001 — best-effort teardown
                pass
            self._client = None
            with self._lock:
                self._connection_failed = True
            return False
        # Card 3ebc5f12 (fold cbab32c7): bounded subscribe retry instead of
        # one-shot fail — transport-level trouble (socket absent/refused/
        # timeout) is retried within the bound above; a broker PROTOCOL
        # refusal (e.g. unknown symbols) is NOT retried (fail loud now).
        last_exc: Exception | None = None
        for attempt in range(1, _SUBSCRIBE_ATTEMPTS + 1):
            try:
                # tick + order channels: bars are engine-built from ticks.
                if self._account_id is not None:
                    self._client.subscribe(
                        ["tick", "order"], wanted, account_id=self._account_id)
                else:
                    self._client.subscribe(["tick", "order"], wanted)
                last_exc = None
                break
            except BrokerProtocolError as exc:
                # Card 3ebc5f12 + CI regression fix: a broker PROTOCOL refusal
                # is NOT retried and stays LOUD-FALSE (the pre-existing
                # guarded contract, test_feed_subscription_refusal_is_loud_false)
                # — critical log, teardown, start() False. Never re-raised
                # past the roster loop, never a fallback to primary.
                logger.critical(
                    "BrokerSpotFeed: broker refused subscription (protocol, "
                    "fail-closed, no direct-connect fallback): %s: %s",
                    type(exc).__name__, exc,
                )
                try:
                    self._client.close()
                except Exception:  # noqa: BLE001 — best-effort teardown
                    pass
                self._client = None
                with self._lock:
                    self._connection_failed = True
                return False
            except (BrokerError, OSError) as exc:
                last_exc = exc
                if attempt < _SUBSCRIBE_ATTEMPTS:
                    _delay_s = _subscribe_retry_delay_s(attempt)
                    logger.warning(
                        "BrokerSpotFeed: subscribe attempt %d/%d failed (%s: %s) "
                        "— retrying in %ss (bounded exponential backoff, "
                        "cards 3ebc5f12/dae76d21)",
                        attempt, _SUBSCRIBE_ATTEMPTS, type(exc).__name__, exc,
                        _delay_s,
                    )
                    self._sleep(_delay_s)
        if last_exc is not None:
            logger.critical(
                "BrokerSpotFeed: broker refused subscription after %d attempts "
                "(fail-closed, no direct-connect fallback): %s: %s",
                _SUBSCRIBE_ATTEMPTS, type(last_exc).__name__, last_exc,
            )
            self._client = None
            self._connection_failed = True
            return False
        self._running = True
        logger.info("BrokerSpotFeed: subscribed via broker IPC %s (symbols=%s, "
                    "client_id=%s, account_id=%s) — no direct cTrader session exists",
                    self._socket_path, wanted, getattr(self._client, "client_id", None),
                    self._account_id)
        # Card df83a7e6: bounded reconcile sweep — the live seam that detects
        # broker-side SL/TP closes on today's broker wire (close execution
        # events are dropped broker-session-side before the hub ever fans
        # them out). One positions() request per interval on the SAME
        # persistent IPC connection (RULE #1: no second cTrader session).
        if self._reconcile_interval_s > 0:
            self._reconcile_stop.clear()
            self._reconcile_thread = threading.Thread(
                target=self._reconcile_loop, name="broker-reconcile", daemon=True,
            )
            self._reconcile_thread.start()
        return True

    def stop(self) -> None:
        self._running = False
        # Card df83a7e6: stop the reconcile sweep before tearing the client
        # down so a sweep in flight cannot race the socket close.
        self._reconcile_stop.set()
        thread, self._reconcile_thread = self._reconcile_thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3)
        client, self._client = self._client, None
        # Card 24e030b9: drain queued order events BEFORE failing pending
        # orders below, so a verdict already in flight from the broker wins
        # over the synthetic feed_stopped rejection.
        # Card 24e030b9: drain queued order events BEFORE failing pending
        # orders below, so a verdict already in flight from the broker wins
        # over the synthetic feed_stopped rejection. drain_order_events logs
        # LOUDLY itself if the drain times out (Rin r1 LOW-1).
        self.drain_order_events(timeout_s=5.0)
        # Executors belong to the feed object, not one broker connection.
        # Reconnects reuse them; only close() shuts them down.
        with self._lock:
            self._connection_failed = True
            self._connection_epoch += 1
        # Close the client first so an in-flight request can fail fast before
        # pending orders are marked and close() joins the workers.
        if client is not None:
            try:
                client.close()
            except Exception as exc:  # noqa: BLE001 — shutdown best-effort
                logger.warning("BrokerSpotFeed: close error: %s", exc)
        with self._lock:
            pending = tuple(self._pending.values())
            for order, event in pending:
                if order.status not in (OrderStatus.FILLED, OrderStatus.REJECTED):
                    order.status = OrderStatus.REJECTED
                    order.reason = "feed_stopped"
                event.set()
            self._pending.clear()

    def close(self) -> None:
        """Permanently close the feed and its feed-lifetime executors."""
        with self._lock:
            if self._executors_closed:
                return
            self._closed = True
        self.stop()
        self._order_submitter.shutdown(wait=True, cancel_futures=True)
        for dispatcher in self._tick_dispatchers:
            dispatcher.shutdown(wait=True, cancel_futures=True)
        self._order_event_dispatcher.shutdown(wait=True, cancel_futures=True)
        self._executors_closed = True

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:  # noqa: BLE001 — interpreter shutdown is best-effort
            logger.debug("BrokerSpotFeed: destructor cleanup failed", exc_info=True)
    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def account_id(self) -> int | None:
        """The account this feed is bound to (None = legacy primary)."""
        return self._account_id

    def _verify_account_binding(self, client: Any) -> bool:
        """Fail-closed pre-subscribe guard (card 3ebc5f12).

        One ``status`` request via a ONE-SHOT BrokerClient on the same
        socket path (card 62a741f3): the feed client does not connect
        until subscribe(), so the probe must own its own connection.
        The configured account must be in ``accounts_held`` AND its
        snapshot must carry ``connected == true``. Refusal is LOUD
        (critical) and the caller fails the start — no fallback to the
        broker default (primary).
        """
        try:
            status_client = self._status_client_factory()
            status = status_client.request("status")
        except (BrokerError, OSError) as exc:
            logger.critical(
                "BrokerSpotFeed: account binding guard could not read broker "
                "status (fail-closed, refusing to trade): %s: %s",
                type(exc).__name__, exc,
            )
            return False
        ok, why = account_binding_ok(status, self._account_id)
        if not ok:
            logger.critical(
                "BrokerSpotFeed: account binding REFUSED (fail-closed, card "
                "3ebc5f12): configured account is %s — this roster would "
                "otherwise silently trade the broker default (primary). "
                "Fix the roster config / broker holdings; do NOT restart "
                "around this guard.", why,
            )
            return False
        logger.info(
            "BrokerSpotFeed: account binding verified (card 3ebc5f12): "
            "account held + connected (%s)", why,
        )
        return True

    @property
    def is_connected(self) -> bool:
        return self._running and self._client is not None

    def _on_disconnect(self, reason: str) -> None:
        # AC-5 fail-loud; BrokerFeedClient auto-reconnects + re-subscribes.
        with self._lock:
            self._connection_failed = True
            self._connection_epoch += 1
            disconnect_reason = f"broker_disconnected: {reason}"
            pending = tuple(self._pending.items())
            self._pending.clear()
            for key, (order, event) in pending:
                if order.status not in (OrderStatus.FILLED, OrderStatus.REJECTED):
                    order.status = OrderStatus.REJECTED
                    # Queued submissions have no wire order yet; retain the
                    # epoch-specific reason so a later reconnect cannot send.
                    order.reason = (
                        "stale_submission_epoch"
                        if key.startswith("pending-")
                        else disconnect_reason
                    )
                event.set()
        logger.critical(
            "BrokerSpotFeed: BROKER FEED DISCONNECTED (%s) — in-flight orders "
            "failed closed; ticks stall until re-subscribe; no direct-connect "
            "fallback exists (RULE #1)", reason,
        )

    def _on_reconnect(self, result: dict) -> None:
        with self._lock:
            self._connection_failed = False
            self._connection_epoch += 1
        logger.warning("BrokerSpotFeed: broker feed RECOVERED (client_id=%s)",
                       result.get("client_id"))

    # ── Symbol surface ─────────────────────────────────────────────────────

    @property
    def symbols(self) -> dict[int, SymbolInfo]:
        return self._symbols_by_id

    @property
    def name_to_id(self) -> dict[str, int]:
        return self._name_to_id

    def resolve_symbol_id(self, name: str) -> int:
        key = str(name).upper().replace("/", "")
        sid = self._name_to_id.get(key)
        if sid is None:
            raise ValueError(
                f"Symbol '{name}' not found. Known: {sorted(self._name_to_id.keys())}"
            )
        return sid

    def lots_to_volume(self, symbol_id: int, lots: float) -> int:
        # Card 0b27abc1 r3: PER-SYMBOL lot size (info.lot_size); the
        # scalar _lot_size survives only as the unknown-symbol fallback.
        info = self._symbols_by_id.get(symbol_id)
        lot = info.lot_size if info is not None else self._lot_size
        return int(lots * lot)

    def set_kill_switch(self, kill_switch: Any) -> None:
        self._kill_switch = kill_switch

    def validate_wiring(self) -> None:
        """No-op: wiring is validated structurally at subscribe time."""

    TICK_FRESHNESS_S = 120.0

    def get_tick(self, symbol_name: str) -> Optional[Tick]:
        # Card c25adf0c: serve the last tick _dispatch_tick cached, fresh
        # against cache-time monotonic (broker ts is not a local clock).
        # Fail-closed: unknown symbol or stale tick → None.
        key = str(symbol_name).upper().replace("/", "")
        with self._lock:
            cached = self._last_tick.get(key)
        if cached is None:
            return None
        tick, cached_at = cached
        if time.monotonic() - cached_at > self.TICK_FRESHNESS_S:
            return None
        return tick

    # ── Tick fan-in ────────────────────────────────────────────────────────

    def on_tick(self, callback: Callable[[Tick], None]) -> None:
        self._tick_callbacks.append(callback)

    def register_callback(
        self,
        event_name: str,
        fn: Callable[..., None],
        *,
        order: Order | None = None,
    ) -> None:
        """Register a global or atomically order-scoped callback.

        Order-scoped registration and terminal event application share
        _lock. If the order is already terminal, the matching callback is
        replayed after releasing the lock; otherwise it is stored by Order
        identity until the terminal event dispatch consumes it.
        """
        callback_now = False
        with self._lock:
            if order is None:
                existing = self._callbacks.setdefault(event_name, [])
                if fn not in existing:
                    existing.append(fn)
                return

            terminal_event = {
                OrderStatus.FILLED: "on_order_filled",
                OrderStatus.REJECTED: "on_order_rejected",
                OrderStatus.CANCELLED: "on_order_cancelled",
            }.get(order.status)
            if terminal_event == event_name:
                callback_now = True
            elif terminal_event is None:
                by_event = self._order_callbacks.setdefault(id(order), {})
                existing = by_event.setdefault(event_name, [])
                if fn not in existing:
                    existing.append(fn)

        if callback_now:
            self._invoke_order_callback(event_name, fn, order, {})

    def register_order_callbacks_atomic(
        self, callbacks: dict[str, Callable[..., None]], order: Order
    ) -> None:
        """Install all callbacks while terminal-state application is locked."""
        replay: tuple[str, Callable[..., None]] | None = None
        with self._lock:
            terminal_event = {
                OrderStatus.FILLED: "on_order_filled",
                OrderStatus.REJECTED: "on_order_rejected",
                OrderStatus.CANCELLED: "on_order_cancelled",
            }.get(order.status)
            if terminal_event is not None:
                callback = callbacks.get(terminal_event)
                if callback is not None:
                    replay = (terminal_event, callback)
            else:
                by_event = self._order_callbacks.setdefault(id(order), {})
                for event_name, callback in callbacks.items():
                    existing = by_event.setdefault(event_name, [])
                    if callback not in existing:
                        existing.append(callback)
        if replay is not None:
            self._invoke_order_callback(replay[0], replay[1], order, {})

    def _invoke_order_callback(
        self,
        event_name: str,
        callback: Callable[..., None],
        order: Order,
        data: dict,
    ) -> None:
        try:
            callback(order, data)
        except Exception:  # noqa: BLE001 — one observer must not break IPC
            logger.exception(
                "BrokerSpotFeed: %s callback raised for order %s",
                event_name,
                getattr(order, "order_id", ""),
            )

    def _emit_order_callback(self, event_name: str, order: Order, data: dict) -> None:
        with self._lock:
            callbacks = list(self._callbacks.get(event_name, ()))
            by_event = self._order_callbacks.get(id(order), {})
            callbacks.extend(by_event.get(event_name, ()))
            if event_name in by_event:
                self._order_callbacks.pop(id(order), None)
        for callback in callbacks:
            self._invoke_order_callback(event_name, callback, order, data)

    def _on_event(self, kind: str, data: dict) -> None:
        if kind == "tick":
            self._dispatch_tick(data)
        elif kind == "order":
            # Card 24e030b9: keep verdict application off the reader thread
            # (ordered single worker — wire arrival order preserved). See
            # the executor comment in __init__ for the contention window.
            if self._inline_order_events:
                self._dispatch_order_event(data)
                return
            try:
                self._order_event_dispatcher.submit(
                    self._safe_dispatch_order_event, data
                )
            except RuntimeError:
                # Executor already shut down (post-close teardown) — inline
                # fallback can never lose a verdict to a missing queue.
                self._safe_dispatch_order_event(data)
        # "bar"/"positions": engine builds bars from ticks; positions fanout
        # unused by this adapter (positions channel not subscribed).

    def _safe_dispatch_order_event(self, data: dict) -> None:
        """Apply one order event on the dispatcher worker; failures are
        logged LOUDLY instead of dying silently on the worker thread."""
        try:
            self._dispatch_order_event(data)
        except Exception:  # noqa: BLE001 — one event must not kill the worker
            logger.exception("BrokerSpotFeed: order-event application failed (loud)")

    def drain_order_events(self, timeout_s: float = 5.0) -> bool:
        """Block until every queued order event has been applied.

        Returns True when the queue drained (or dispatch is disabled /
        already shut down), False on timeout or when the CALLER runs on the
        dispatcher worker itself (a worker can never join its own executor
        — callers there must use the queue's own completion semantics).
        """
        if self._inline_order_events:
            return True
        if threading.current_thread().name.startswith("broker-order-events"):
            return False
        try:
            self._order_event_dispatcher.submit(lambda: None).result(
                timeout=timeout_s
            )
            return True
        except RuntimeError:
            return True  # shut down: shutdown(wait=True) already drained
        except Exception:  # noqa: BLE001 — timeout, interpreter teardown
            # Card 24e030b9 (Rin r1 LOW-1): a drain timeout means queued verdicts
            # can be silently cancelled by close()'s shutdown(cancel_futures=True)
            # — log LOUDLY so the potential loss is visible. Two cases are NOT
            # failures and must stay quiet: the caller-on-worker False above (no
            # executor join happens), and teardown where the executor workers are
            # already gone (no workers ⇒ no queued verdicts exist to lose; this
            # covers GC'd feeds during interpreter shutdown, where
            # sys.is_finalizing() is still False after threading._register_atexit
            # joined the workers).
            if sys.is_finalizing() or not any(
                t.is_alive() and t.name.startswith("broker-order-events")
                for t in threading.enumerate()
            ):
                return False
            with self._lock:
                pending_n = len(self._pending)
            logger.error(
                "BrokerSpotFeed: order-event drain TIMED OUT after %.1fs; "
                "up to %d queued verdict(s) may be dropped by executor "
                "shutdown (pending orders will be failed feed_stopped)",
                timeout_s,
                pending_n,
            )
            return False

    def _dispatch_tick(self, data: dict) -> None:
        symbol = str(data.get("symbol", "")).upper().replace("/", "")
        sid = self._name_to_id.get(symbol)
        if sid is None:
            logger.error("BrokerSpotFeed: tick for unsubscribed symbol %r rejected", symbol)
            return
        bid = data.get("bid")
        ask = data.get("ask")
        price = data.get("price")
        if bid is None:
            bid = price
        if ask is None:
            ask = price
        if bid is None or ask is None:
            logger.error("BrokerSpotFeed: malformed tick (no bid/ask) for %s rejected", symbol)
            return
        ts = _parse_ts(data.get("ts", data.get("timestamp")))
        tick = Tick(
            symbol_id=sid,
            bid=float(bid),
            ask=float(ask),
            timestamp=ts or datetime.now(timezone.utc),
        )
        # Card c25adf0c: cache the tick for get_tick() freshness lookups.
        with self._lock:
            self._last_tick[symbol] = (tick, time.monotonic())
        shard = sid % len(self._tick_dispatchers)
        dispatcher = self._tick_dispatchers[shard]
        capacity = self._tick_capacity[shard]
        for cb in list(self._tick_callbacks):
            if not capacity.acquire(blocking=False):
                logger.warning(
                    "BrokerSpotFeed: dropping tick under callback backpressure "
                    "(shard=%d symbol=%s depth=32)", shard, symbol,
                )
                continue
            dispatcher.submit(self._run_tick_callback, cb, tick, capacity)

    @staticmethod
    def _run_tick_callback(
        cb: Callable[[Tick], None], tick: Tick, capacity: threading.BoundedSemaphore
    ) -> None:
        try:
            cb(tick)
        except Exception:  # noqa: BLE001 — one bad consumer must not kill the stream
            logger.exception("BrokerSpotFeed: tick callback raised")
        finally:
            capacity.release()

    # ── Orders (routed on THE broker session) ─────────────────────────────

    def new_order(
        self,
        symbol_id: int,
        side: Any,
        volume: int,
        *,
        order_type: Any = OrderType.MARKET,
        price: float | None = None,
        sl: float | None = None,
        tp: float | None = None,
        time_in_force: Any = None,
        comment: str = "",
        timeout: float | None = None,
        intent_id: str | None = None,
    ) -> Order:
        info = self._symbols_by_id.get(symbol_id)
        if info is None:
            raise ValueError(f"unknown symbol_id {symbol_id}")
        wire_side = _side_to_wire(side)
        direction = TradeDirection.LONG if wire_side in ("buy", "long") else TradeDirection.SHORT
        ot_name = _order_type_name(order_type)
        if ot_name not in ("MARKET", "LIMIT"):
            # Card b761beaf: MARKET and LIMIT are the supported surface;
            # anything else is refused LOUD (no silent coercion to market).
            order = self._make_order(info, direction, ot_name, volume, price, sl, tp, comment)
            order.status = OrderStatus.REJECTED
            order.reason = f"broker_order_type_unsupported: {ot_name}"
            logger.error("BrokerSpotFeed: %s order refused (broker surface is "
                         "market + limit only)", ot_name)
            return order
        if ot_name == "LIMIT" and (price is None or float(price) <= 0):
            order = self._make_order(info, direction, ot_name, volume, price, sl, tp, comment)
            order.status = OrderStatus.REJECTED
            order.reason = "broker_limit_price_required"
            logger.error("BrokerSpotFeed: LIMIT order for %s refused — a "
                         "positive limit price is required", info.name)
            return order

        order = self._make_order(info, direction, ot_name, volume, price, sl, tp, comment)
        if sl is None and tp is None:
            # Owner ruling (card b9f08e6f): naked orders are NOT acceptable
            # at any tier. duck_order_submit forwards inline sl/tp, so a
            # protected order submits cleanly; an unprotected one fails
            # closed here. No opt-out exists.
            order.status = OrderStatus.REJECTED
            order.reason = "broker_naked_order_forbidden"
            logger.error(
                "BrokerSpotFeed: order for %s REFUSED — naked orders are "
                "forbidden (owner ruling); signal must carry sl and/or tp",
                info.name,
            )
            return order

        params: dict[str, Any] = {
            "action": "open",
            "symbol": info.name,
            "side": wire_side,
            "type": "market" if ot_name == "MARKET" else "limit",
            # Card 0b27abc1 r3: lots via the PER-SYMBOL lot size (matches
            # lots_to_volume and _make_order on this instance).
            "volume_lots": volume / info.lot_size,
            "comment": comment or "engine-cb3",
        }
        if ot_name == "LIMIT":
            params["price"] = float(price)
        if sl is not None:
            params["sl"] = float(sl)
        if tp is not None:
            params["tp"] = float(tp)
        # Card af0b0301: forward the stable intent id when the caller
        # derived one — the broker-side registry dedupes re-dispatches of
        # the same trade intent (no second wire order, ever).
        if intent_id:
            params["intent_id"] = str(intent_id)
        # Card 3ebc5f12: per-account routing — every order rides the feed's
        # configured account (never the broker default = primary).
        if self._account_id is not None:
            params["account_id"] = self._account_id

        placeholder = f"pending-{id(order)}-{params['volume_lots']}"
        event = threading.Event()
        with self._lock:
            connection_epoch = self._connection_epoch
            self._pending[placeholder] = (order, event)
        try:
            self._order_submitter.submit(
                self._submit_and_await,
                order,
                event,
                placeholder,
                params,
                timeout or self._order_timeout,
                intent_id,
                connection_epoch,
            )
        except RuntimeError as exc:
            with self._lock:
                self._pending.pop(placeholder, None)
                if order.status not in (OrderStatus.FILLED, OrderStatus.REJECTED):
                    order.status = OrderStatus.REJECTED
                    order.reason = f"feed_stopped: {exc}"
                event.set()
            logger.error("BrokerSpotFeed: order submit unavailable: %s", exc)
        return order

    # ── Ladder executor surfaces (card 42c968e7 phase 2d) ────────────
    # Slice close rides the SAME IPC send-order surface as entries
    # (action="close", explicit volume_lots — card 0b27abc1) on THE
    # broker session; SL amend rides amend-position (card 51f6e373).
    # Both are SYNCHRONOUS-VERDICT / ASYNC-FILL: a True return means the
    # broker accepted the request, NOT that the fill landed — callers
    # must treat the fill as confirmed only via the position close/
    # positions() truth (the ladder controller does exactly that).
    def track_position_for_reconcile(
        self, position_id, *, symbol="", entry_price=None,
        direction=None, opened_monotonic=None,
    ) -> None:
        """Register a rehydrated/ladder position for close reconciliation.

        Order-event fills normally seed ``_tracked_positions``.  Ladder
        rehydration can legitimately have no such event, so it uses this
        explicit identity seam instead of reaching into adapter state.
        """
        try:
            pid = int(position_id)
        except (TypeError, ValueError):
            return
        if not pid:
            return
        with self._lock:
            current = self._tracked_positions.get(pid)
            self._tracked_positions[pid] = {
                "order_id": (current or {}).get("order_id", f"ladder-seed-{pid}"),
                "symbol": symbol or (current or {}).get("symbol", ""),
                "entry_price": entry_price if entry_price is not None else (current or {}).get("entry_price"),
                "direction": direction or (current or {}).get("direction"),
                "opened_monotonic": (
                    opened_monotonic if opened_monotonic is not None
                    else (current or {}).get("opened_monotonic", time.monotonic() - 120.0)
                ),
            }
            self._reconcile_absent_reads.pop(pid, None)

    def close_position(self, position_id, volume_lots,
                       symbol: str | None = None) -> bool:
        """Partial-close ``volume_lots`` of broker position ``position_id``
        via broker IPC (RULE #1: THE single owned session). Returns True
        only on an accepted submit verdict; any transport/shape error is
        logged and False returned (ladder retries next tick, fail-closed).
        ``symbol`` (card d23d3180) rides the IPC params when provided so
        the relay can route the partial close."""
        client = self._client
        if client is None:
            logger.error("BrokerSpotFeed.close_position: no broker client")
            return False
        try:
            params: dict[str, Any] = {
                "action": "close",
                "position_id": int(position_id),
                "volume_lots": float(volume_lots),
                "comment": "ladder-rung",
            }
            if symbol:
                params["symbol"] = str(symbol)
            if self._account_id is not None:
                params["account_id"] = self._account_id
            result = client.send_order(params, timeout_s=self._order_timeout)
            ok = bool(result.get("order_id")) and not result.get("error_code")
            if not ok:
                logger.error(
                    "BrokerSpotFeed.close_position: rejected verdict for %s "
                    "(%.4f lots): %r", position_id, volume_lots, result,
                )
            return ok
        except Exception as exc:  # noqa: BLE001 — fail-closed, retried by caller
            logger.error(
                "BrokerSpotFeed.close_position failed for %s (%.4f lots): %r",
                position_id, volume_lots, exc,
            )
            return False

    def amend_sl_tp(self, position_id, sl, tp, *, symbol=None,
                    direction=None, symbol_id=None) -> bool:
        """Amend ONE position's server-side SL/TP via broker IPC
        (amend-position, card 51f6e373). ``ref_price`` is resolved from
        the freshest local tick on the position's symbol (protective-side
        gate input); serialized — concurrent amends corrupt the gate.

        c25adf0c: ``symbol``/``direction`` are optional kwargs for
        rehydrated positions (no order event this run → no
        ``_tracked_positions`` entry). A real (non-empty, non-placeholder)
        symbol seeds the tracked entry so this and later amends/slices
        resolve; ``symbol_id`` is accepted and ignored (kwarg compat with
        existing callers). No valid symbol → unchanged fail-closed refusal.
        """
        client = self._client
        if client is None:
            logger.error("BrokerSpotFeed.amend_sl_tp: no broker client")
            return False
        pid = int(position_id)
        tracked = self._tracked_positions.get(pid) or {}
        symbol_name = str(tracked.get("symbol") or "")
        if not symbol_name:
            sym_arg = str(symbol or "").strip()
            # Real-symbol guard: empty, all-digit, or SYMBOL_N placeholder
            # labels are not broker symbols — never seed them.
            if sym_arg and not sym_arg.isdigit() \
                    and not sym_arg.upper().startswith("SYMBOL_"):
                with self._lock:
                    if pid not in self._tracked_positions:
                        self._tracked_positions[pid] = {
                            "order_id": f"amend-seed-{pid}",
                            "symbol": sym_arg,
                            "direction": direction,
                            "opened_monotonic": time.monotonic() - 120.0,
                        }
                symbol_name = sym_arg
        # MEDIUM-1 rework: re-read AFTER the seed block — the pre-seed
        # read above returned {} for rehydrated positions, and deriving
        # direction from that stale dict sent a rehydrated SHORT's first
        # amend ref_price=bid instead of ask.
        tracked = self._tracked_positions.get(pid) or {}
        if not direction:
            direction = tracked.get("direction")
        with self._amend_lock:
            try:
                ref_price: float | None = None
                tick = self.get_tick(symbol_name) if symbol_name else None
                if tick is not None:
                    direction = str(tracked.get("direction") or "").lower()
                    bid = float(getattr(tick, "bid", 0.0) or 0.0)
                    ask = float(getattr(tick, "ask", 0.0) or 0.0)
                    # Protective side of ref for the gate: buy → SL < ref,
                    # sell → SL > ref; use the conservative fillable side.
                    ref_price = bid if direction == "long" else (
                        ask if direction == "short" else (bid or ask)
                    )
                if not ref_price:
                    logger.warning(
                        "BrokerSpotFeed.amend_sl_tp: no ref price for %s "
                        "(symbol=%r) — refusing (fail-closed, shape error "
                        "otherwise)", position_id, symbol_name,
                    )
                    return False
                params: dict[str, Any] = {
                    "position_id": pid,
                    "ref_price": ref_price,
                }
                if sl is not None:
                    params["sl"] = float(sl)
                if tp is not None:
                    params["tp"] = float(tp)
                if self._account_id is not None:
                    params["account_id"] = self._account_id
                result = client.request(
                    "amend-position", params, timeout_s=25.0
                )
                status = str(result.get("status", result.get("verdict", "")))
                ok = status in ("submitted", "accepted", "ok") and not result.get("error_code")
                if not ok:
                    logger.error(
                        "BrokerSpotFeed.amend_sl_tp: non-accept verdict for "
                        "%s (sl=%s tp=%s): %r", position_id, sl, tp, result,
                    )
                return ok
            except WrongSideSLRefused:
                raise  # card 0afb8779: typed, never swallowed
            except BrokerProtocolError as exc:
                # card 0afb8779 + df80b01b: a wrong-side refusal is
                # re-typed HERE so the ladder can classify the refusal as
                # PRICE-SIDE and back off. Two wire shapes match:
                #   - structured error_code == "E_WRONG_SIDE"; and
                #   - the broker SERVICE's free-text refusal (no
                #     error_code on the envelope — the live 2026-12-04
                #     storm): "wrong-side sl/tp refused ... would move
                #     protection to the LOSING side". Match its stable
                #     tokens, not the variable position/sl/ref fields.
                # Everything else keeps the fail-loud log + False contract.
                _msg = str(exc)
                if (
                    str(getattr(exc, "error_code", "") or "") == "E_WRONG_SIDE"
                    or ("wrong-side" in _msg and "refused" in _msg
                        and "protection to the" in _msg)
                ):
                    raise WrongSideSLRefused(_msg) from exc
                logger.error(
                    "BrokerSpotFeed.amend_sl_tp failed for %s: %r",
                    position_id, exc,
                )
                return False
            except Exception as exc:  # noqa: BLE001 — fail-closed, retried by caller
                logger.error(
                    "BrokerSpotFeed.amend_sl_tp failed for %s: %r",
                    position_id, exc,
                )
                return False

    def _submit_and_await(
        self,
        order: Order,
        event: threading.Event,
        placeholder: str,
        params: dict[str, Any],
        wait_s: float,
        intent_id: str | None,
        connection_epoch: int,
    ) -> None:
        """Submit and await one order without occupying a tick worker."""
        def reject_stale_locked() -> bool:
            if order.status in (OrderStatus.FILLED, OrderStatus.REJECTED):
                event.set()
                return False
            order.status = OrderStatus.REJECTED
            order.reason = "stale_submission_epoch"
            event.set()
            return True

        try:
            with self._lock:
                client = self._client
                stale = (
                    client is None
                    or self._connection_failed
                    or self._connection_epoch != connection_epoch
                )
                if stale:
                    reject_stale_locked()
                    return

            # The epoch check immediately before the wire call prevents a
            # queued task from sending after disconnect/reconnect.
            result = client.send_order(params, timeout_s=wait_s)
            with self._lock:
                if (
                    self._connection_failed
                    or self._connection_epoch != connection_epoch
                    or self._client is not client
                ):
                    reject_stale_locked()
                    return
            order_id = str(result.get("order_id", "") or "")
            accepted = bool(result.get("accepted", bool(order_id))) and bool(order_id)
            if not accepted:
                with self._lock:
                    if order.status not in (OrderStatus.FILLED, OrderStatus.REJECTED):
                        order.status = OrderStatus.REJECTED
                        order.reason = str(result.get("status") or "submit_refused")
                logger.error("BrokerSpotFeed: broker refused order (status=%s)", order.reason)
                return

            order.order_id = order_id
            with self._lock:
                self._pending.pop(placeholder, None)
                # Re-check the epoch after the send await before publishing
                # the order id or accepting an early terminal event.
                if (
                    self._connection_failed
                    or self._connection_epoch != connection_epoch
                    or self._client is not client
                ):
                    reject_stale_locked()
                    return
                early = self._early.pop(order_id, None)
                # Card 05b0d356: a duplicate dispatch resolved by the
                # broker-side intent registry returns the SAME verdict
                # dict (same order_id) to every waiter. The second
                # registration used to blindly REPLACE the pair already
                # keyed under the wire order id, orphaning the first
                # waiter's event (T0 00:30:03Z: two same-intent dispatches,
                # one hub order event, one orphan timed out 'indeterminate'
                # at 00:30:33Z). When the keyed sibling is ALREADY terminal,
                # mirror its applied verdict onto THIS order and wake THIS
                # waiter instead of displacing it — no second callback
                # emission (the wire event fired on_order_filled exactly
                # once for the pair that consumed it).
                existing = self._pending.get(order_id)
                if (
                    existing is not None
                    and existing[0] is not order
                    and existing[0].status in _TERMINAL_ORDER_STATUSES
                ):
                    if early is not None:
                        logger.info(
                            "BrokerSpotFeed: duplicate early event for order %s "
                            "dropped — verdict already applied to keyed dispatch",
                            order_id,
                        )
                    self._mirror_terminal_locked(order, existing[0], event)
                    callback_event = None
                else:
                    self._pending[order_id] = (order, event)
                    if early is not None:
                        callback_event = self._apply_order_event(order, event, early)
                        if callback_event == "on_order_filled" and getattr(order, "position_id", None):
                            self._tracked_positions[int(order.position_id)] = {
                                "order_id": order_id,
                                "symbol": getattr(order, "symbol", ""),
                                "entry_price": getattr(order, "filled_price", None),
                                "direction": getattr(order, "direction", None),
                                "opened_monotonic": time.monotonic(),
                            }
                    else:
                        callback_event = None

            if callback_event is not None:
                self._emit_order_callback(callback_event, order, early)

            timed_out = not event.wait(wait_s)
            with self._lock:
                # Fail-closed epoch precedence is UNCHANGED (card 05b0d356):
                # a stale submission after disconnect/reconnect is rejected
                # BEFORE any reconciliation — a resolved order is never
                # resurrected past a connection epoch change.
                if (
                    self._connection_failed
                    or self._connection_epoch != connection_epoch
                ):
                    reject_stale_locked()
                    self._pending.pop(order_id, None)
                    return
                if timed_out:
                    # Card 05b0d356: reconcile against APPLIED order events
                    # BEFORE downgrading. The timed_out flag was decided
                    # outside this lock, and the wire order's verdict may
                    # already have applied — to THIS pair (the event raced
                    # the wait boundary) or to a sibling pair keyed under
                    # the same broker order id (duplicate dispatch whose
                    # registration displaced this pair). An applied verdict
                    # wins; only a genuinely unapplied order downgrades to
                    # indeterminate (real stalls are never masked).
                    if self._reconcile_applied_locked(order, order_id, event):
                        if intent_id:
                            self._intent_timeout_counts.pop(str(intent_id), None)
                            self._intent_slow_fill_counts.pop(str(intent_id), None)
                    else:
                        if intent_id:
                            intent_key = str(intent_id)
                            # Card c133ccfa (sig-9059772a893c): a still-pending
                            # LIMIT entry at the wait boundary is a SLOW FILL,
                            # not a missing terminal event — the fill can land
                            # long after wait_s (observed 98.994s vs a 30s
                            # threshold). It must not feed the missing-terminal
                            # 3-strike escalation; it counts toward a separate
                            # slow-fill signal instead. MARKET orders fill or
                            # reject near-instantly, so a timeout there still
                            # means a genuinely lost terminal event and keeps
                            # the original escalation unchanged.
                            if getattr(order, "order_type", None) is OrderType.LIMIT:
                                count = self._intent_slow_fill_counts.get(intent_key, 0) + 1
                                self._intent_slow_fill_counts[intent_key] = count
                                if count >= _TIMEOUT_ESCALATION_THRESHOLD:
                                    logger.warning(
                                        "BrokerSpotFeed: slow-fill signal — intent %s has %d "
                                        "consecutive still-pending LIMIT timeouts (terminal "
                                        "event not missing; likely slow-filling limit order)",
                                        intent_key, count,
                                    )
                            else:
                                count = self._intent_timeout_counts.get(intent_key, 0) + 1
                                self._intent_timeout_counts[intent_key] = count
                                if count >= _TIMEOUT_ESCALATION_THRESHOLD:
                                    logger.error(
                                        "BrokerSpotFeed: escalation — intent %s has %d "
                                        "consecutive terminal-event timeouts (deduped retry "
                                        "loop requires operator investigation)",
                                        intent_key, count,
                                    )
                        # Indeterminate semantics mirror OpenApiSpotFeed (card ce6de98d):
                        # the fill may still arrive via a later order event.
                        order.reason = _INDETERMINATE_REASON
                        logger.warning(
                            "BrokerSpotFeed: no fill/reject event within %.1fs for order %s "
                            "(status left PENDING, indeterminate)", wait_s, order_id,
                        )
                elif intent_id:
                    self._intent_timeout_counts.pop(str(intent_id), None)
                    self._intent_slow_fill_counts.pop(str(intent_id), None)
        except BrokerError as exc:
            with self._lock:
                if order.status not in (OrderStatus.FILLED, OrderStatus.REJECTED):
                    order.status = OrderStatus.REJECTED
                    order.reason = f"{type(exc).__name__}: {exc}"
            logger.error("BrokerSpotFeed: order submit failed (fail-closed): %s", order.reason)
        except OSError as exc:
            with self._lock:
                if order.status not in (OrderStatus.FILLED, OrderStatus.REJECTED):
                    order.status = OrderStatus.REJECTED
                    order.reason = f"broker_socket_error: {exc}"
            logger.error("BrokerSpotFeed: order submit socket error: %s", order.reason)
        except Exception as exc:  # noqa: BLE001 — preserve errors on the Order
            with self._lock:
                if order.status not in (OrderStatus.FILLED, OrderStatus.REJECTED):
                    order.status = OrderStatus.REJECTED
                    order.reason = f"{type(exc).__name__}: {exc}"
            logger.exception("BrokerSpotFeed: order submit failed unexpectedly")
        finally:
            if order.status is OrderStatus.REJECTED:
                event.set()
            with self._lock:
                self._pending.pop(placeholder, None)

    @staticmethod
    def _make_order(info: SymbolInfo, direction: Any, ot_name: str, volume: int,
                    price: float | None, sl: float | None, tp: float | None,
                    comment: str) -> Order:
        # Card b761beaf: resolved canonical name drives the model mapping
        # (LIMIT → OrderType.LIMIT; MARKET → OrderType.MARKET; unsupported
        # names fall back to LIMIT — the order is rejected before this
        # mapping can reach the broker).
        return Order(
            order_id="",
            symbol=info.name,
            direction=direction,
            order_type=OrderType.MARKET if ot_name == "MARKET" else OrderType.LIMIT,
            volume=volume / info.lot_size,
            price=price,
            stop_loss=sl,
            take_profit=tp,
            comment=comment or "",
        )

    def _emit_position_closed(self, payload: dict) -> None:
        """Fan out one close verdict for a TRACKED position (card df83a7e6).

        Callbacks run OUTSIDE the adapter lock: a consumer that re-enters
        the feed (order submission, registration) must not deadlock against
        a concurrent fill applying under the same lock.
        """
        with self._lock:
            callbacks = list(self._callbacks.get("on_position_closed", ()))
        logger.info(
            "BrokerSpotFeed: position close surfaced: position_id=%s reason=%s "
            "closed_price=%s closed_pnl=%s",
            payload.get("position_id"), payload.get("reason"),
            payload.get("closed_price"), payload.get("closed_pnl"),
        )
        for callback in callbacks:
            try:
                callback(payload)
            except Exception:  # noqa: BLE001 — one observer must not break IPC
                logger.exception("BrokerSpotFeed: on_position_closed callback raised")

    # ── Reconcile sweep (card df83a7e6) ────────────────────────────────────

    def reconcile_positions(self, timeout_s: float = 30.0) -> list[dict]:
        """READ-ONLY open-positions snapshot via the sanctioned broker IPC
        ``positions`` request (card bd99ac11).

        Same IPC class as :meth:`_reconcile_once` — the one positions()
        wire request the broker sanctions for reads. ZERO write-order
        calls: this method issues exactly one ``positions`` request and
        parses the snapshot; it never sends/amends/closes anything.

        Returns rows in the same position shape OpenApiSpotFeed.reconcile
        exposes downstream (position_id / symbol / direction / volume /
        entry_price / stop_loss / take_profit) so the engine's preflight
        seed/ladder/rehydrate consumers need no shape branch.
        """
        client = self._client
        if client is None:
            return []
        snap = client.request(
            "positions",
            {"account_id": self._account_id} if self._account_id is not None else {},
            timeout_s=timeout_s,
        )
        rows = [r for r in (snap.get("positions") or []) if isinstance(r, dict)]
        out: list[dict] = []
        for row in rows:
            unproven_volume = row.get("volume_lots_proven") is False
            if unproven_volume:
                logger.warning(
                    "BrokerSpotFeed.reconcile_positions: position %s has "
                    "unproven volume; fail-closed UNKNOWN",
                    row.get("position_id"),
                )
                raise ValueError(
                    f"position {row.get('position_id')} has unproven volume"
                )
            # The IPC payload carries RAW STRING values (session_owner's
            # _position_to_dict str()ifies Decimals: "0.71", "160.791", …).
            # Coerce EVERY numeric field here — downstream seed/rehydrate
            # does float arithmetic and would otherwise raise TypeError
            # (live: 'float' - 'str' preflight crash, bd99ac11 r3).
            try:
                position_id = int(str(row.get("position_id")).strip())
            except (TypeError, ValueError):
                logger.warning(
                    "BrokerSpotFeed.reconcile_positions: skipping row with "
                    "non-numeric position_id %r",
                    row.get("position_id"),
                )
                continue

            def _to_float(value, field):
                if value is None:
                    return None
                try:
                    return float(str(value).strip())
                except (TypeError, ValueError):
                    raise ValueError(f"{field}={value!r}")

            try:
                volume = _to_float(row.get("volume_lots"), "volume_lots") or 0.0
                entry_price = _to_float(row.get("entry_price"), "entry_price") or 0.0
                stop_loss = _to_float(row.get("sl"), "sl")
                take_profit = _to_float(row.get("tp"), "tp")
            except ValueError as exc:
                logger.warning(
                    "BrokerSpotFeed.reconcile_positions: skipping position %s "
                    "— non-numeric field (%s)",
                    position_id,
                    exc,
                )
                continue

            side = str(row.get("side") or "").upper()
            direction = {"BUY": "long", "SELL": "short"}.get(side, side.lower() or None)
            out.append(
                {
                    "position_id": position_id,
                    "symbol": row.get("symbol"),
                    "direction": direction,
                    "side": side or None,
                    "volume": volume,
                    "volume_lots_proven": not unproven_volume,
                    "entry_price": entry_price,
                    "stop_loss": stop_loss,
                    "take_profit": take_profit,
                    "open_time": row.get("open_time"),
                }
            )
        return out

    def account_balance(self, timeout_s: float = 15.0) -> float | None:
        """READ-ONLY live account balance via the sanctioned broker IPC
        ``account`` request (card 051109bb).

        Same sanctioned read-only class as :meth:`reconcile_positions`:
        one ``account`` request on the persistent feed client, answered by
        the broker session_owner's ``account_snapshot`` (adapter
        ``account_state.get_balance`` on the owned session). ZERO write
        calls. BrokerSpotFeed has no ``.connection`` / ``.ctid_account_id``,
        so this accessor is the ONLY sanctioned balance path in broker mode.

        Returns the live balance as float, or None when the client is not
        connected or the IPC answered without a balance — the engine logs
        the gap loudly and keeps the starting balance (fail-soft).
        """
        client = self._client
        if client is None:
            return None
        snap = client.request(
            "account",
            {"account_id": self._account_id} if self._account_id is not None else {},
            timeout_s=timeout_s,
        )
        balance = snap.get("balance") if isinstance(snap, dict) else None
        if balance is None:
            return None
        try:
            return float(balance)
        except (TypeError, ValueError):
            return None

    def _reconcile_loop(self) -> None:
        """Periodic tracked-position sweep against the broker snapshot.

        Bounded by construction: ONE positions() request per interval on the
        persistent feed connection, timeout-capped; failures are contained
        (LOUD log, sweep continues — a broker restart must not kill the feed
        or the sweeper).
        """
        interval = max(1.0, self._reconcile_interval_s)
        while not self._reconcile_stop.wait(interval):
            try:
                self._reconcile_once()
            except Exception:  # noqa: BLE001 — the sweep never kills the feed
                logger.exception("BrokerSpotFeed: reconcile sweep failed (contained)")

    def _reconcile_once(self) -> list[dict]:
        """Run ONE reconcile pass; return the close payloads dispatched.

        Lock discipline (the concurrent close+fill edge): the adapter lock
        is taken ONLY for short state copies/mutations — the positions()
        wire call runs entirely OUTSIDE it, so a fill applying under the
        lock while the sweep waits on the socket cannot deadlock, and a
        fill landing mid-sweep re-registers its position before the lock-
        guarded absence decision can drop it.
        """
        client = self._client
        if client is None or not self._running:
            return []
        with self._lock:
            candidates = {
                pid: dict(meta) for pid, meta in self._tracked_positions.items()
            }
        if not candidates:
            return []
        try:
            snap = client.request(
                "positions",
                {"account_id": self._account_id} if self._account_id is not None else {},
                timeout_s=30.0,
            )
        except Exception as exc:  # noqa: BLE001 — UNKNOWN must not close state
            self._reconcile_failures += 1
            # An unknown roster cannot prove either presence or absence.
            # Discard any partial absence streak so a later clean read must
            # provide two consecutive absences before surfacing a close.
            with self._lock:
                for pid in candidates:
                    self._reconcile_absent_reads.pop(pid, None)
            logger.warning(
                "BrokerSpotFeed: position reconcile UNKNOWN for account=%s "
                "(consecutive_failures=%d, interval=%.1fs): %s — no closes",
                self._account_id, self._reconcile_failures,
                self._reconcile_interval_s, exc,
            )
            return []
        self._reconcile_failures = 0
        rows = [r for r in (snap.get("positions") or []) if isinstance(r, dict)]
        if any(r.get("volume_lots_proven") is False for r in rows):
            self._reconcile_failures += 1
            # Unproven lot metadata makes the whole open-set read UNKNOWN;
            # it must not sit between two absent reads and preserve a
            # terminal-close streak.
            with self._lock:
                for pid in candidates:
                    self._reconcile_absent_reads.pop(pid, None)
            logger.warning(
                "BrokerSpotFeed: position reconcile UNKNOWN for account=%s "
                "(unproven lot size) — no closes",
                self._account_id,
            )
            return []
        live_ids = {str(r.get("position_id")) for r in rows}
        # Grace window: a position must have survived at least two sweep
        # intervals before its absence is believed — a fill whose broker
        # position is not visible YET (submit/fill race) is never a close.
        grace_s = max(2.0 * self._reconcile_interval_s, 60.0)
        now = time.monotonic()
        closed: list[tuple[int, dict]] = []
        with self._lock:
            for pid, meta in candidates.items():
                if str(pid) in live_ids:
                    self._reconcile_absent_reads.pop(pid, None)
                    continue
                if now - float(meta.get("opened_monotonic", 0.0)) < grace_s:
                    continue
                absent_reads = self._reconcile_absent_reads.get(pid, 0) + 1
                self._reconcile_absent_reads[pid] = absent_reads
                if absent_reads < 2:
                    continue
                if self._tracked_positions.pop(pid, None) is not None:
                    self._reconcile_absent_reads.pop(pid, None)
                    closed.append((pid, meta))
        payloads: list[dict] = []
        for pid, meta in closed:
            payload = {
                "position_id": pid,
                "order_id": str(meta.get("order_id", "") or ""),
                "symbol": meta.get("symbol", ""),
                "entry_price": meta.get("entry_price"),
                "direction": meta.get("direction"),
                "closed_price": None,
                "closed_pnl": None,
                "reason": "reconcile_absent",
            }
            payloads.append(payload)
            logger.warning(
                "BrokerSpotFeed: position close surfaced by two consecutive "
                "absent open-set reads (position_id=%s reason=reconcile_absent)",
                pid,
            )
            self._emit_position_closed(payload)
        return payloads

    def health_snapshot(self) -> dict[str, Any]:
        """Return the periodic feed health block, including UNKNOWN reads."""
        return {
            "reconcile": {
                "consecutive_failures": self._reconcile_failures,
                "interval_s": self._reconcile_interval_s,
                "line": (
                    f"position reconcile consecutive failures="
                    f"{self._reconcile_failures} interval="
                    f"{self._reconcile_interval_s:.1f}s"
                ),
            }
        }

    def _dispatch_order_event(self, data: dict) -> None:
        oid = str(data.get("order_id", "") or "")
        if not oid:
            logger.error("BrokerSpotFeed: order event without order_id rejected")
            return
        close_payload: dict | None = None
        order: Order | None = None
        callback_event: str | None = None
        with self._lock:
            entry = self._pending.get(oid)
            if entry is None:
                # Card df83a7e6 close-event seam: an event for an order id
                # this feed never submitted is a BROKER-FORGED close (SL/TP
                # hit) when its position_id matches a tracked open position,
                # the id differs from the tracked entry's own order id (equal
                # id ⇒ redelivery of the entry fill itself), and the event is
                # fill-like. Surface it as on_position_closed instead of
                # parking it forever in _early (pre-fix behavior — the live
                # close path never ran because such events never surfaced).
                pid = _coerce_position_id(data.get("position_id"))
                tracked = self._tracked_positions.get(pid) if pid is not None else None
                if (
                    tracked is not None
                    and oid != str(tracked.get("order_id", "") or "")
                    and _is_fill_like(data)
                ):
                    self._tracked_positions.pop(pid, None)
                    close_payload = {
                        "position_id": pid,
                        "order_id": oid,
                        "symbol": tracked.get("symbol", ""),
                        "entry_price": tracked.get("entry_price"),
                        "direction": tracked.get("direction"),
                        "closed_price": _first_number(data.get("filled_price")),
                        "closed_pnl": _first_number(
                            data.get("closed_pnl", data.get("pnl"))
                        ),
                        "reason": "broker_close_event",
                    }
                    logger.info(
                        "BrokerSpotFeed: broker-forged close surfaced "
                        "(position_id=%s close_order_id=%s)", pid, oid,
                    )
                else:
                    if tracked is not None:
                        # A rejected/cancelled close leaves the position
                        # open — LOUD, then park (no state change).
                        logger.warning(
                            "BrokerSpotFeed: non-fill close-class event for "
                            "tracked position %s (order_id=%s) — position "
                            "kept open", pid, oid,
                        )
                    self._early[oid] = data
                    return
            else:
                order, event = entry
                # Keep disconnect fail-closed terminal state authoritative. The
                # event and disconnect are serialized under the same lock.
                callback_event = self._apply_order_event(order, event, data)
                # Card df83a7e6: a FILLED verdict with a position id registers
                # a tracked open position (this feed only submits opens) — the
                # identity close-class events and the reconcile sweep resolve
                # against.
                if callback_event == "on_order_filled" and getattr(order, "position_id", None):
                    self._tracked_positions[int(order.position_id)] = {
                        "order_id": oid,
                        "symbol": getattr(order, "symbol", ""),
                        "entry_price": getattr(order, "filled_price", None),
                        "direction": getattr(order, "direction", None),
                        "opened_monotonic": time.monotonic(),
                    }
        if close_payload is not None:
            self._emit_position_closed(close_payload)
        elif callback_event is not None:
            self._emit_order_callback(callback_event, order, data)

    def _reconcile_applied_locked(
        self, order: Order, order_id: str, event: threading.Event
    ) -> bool:
        """Card 05b0d356: reconcile a timed-out waiter against applied verdicts.

        Called under ``self._lock`` from the post-wait timeout branch ONLY.
        Returns True when an already-applied verdict wins over the stale
        timeout (order goes home terminal, never indeterminate):

        * same-pair race — ``order.status`` is already terminal: the order
          event applied between ``event.wait``'s timeout decision and this
          lock (the flag is stale, the verdict is not);
        * displaced-pair race (the T0 journal shape) — the pair currently
          keyed under ``order_id`` is a SIBLING dispatch whose verdict
          already applied: the single hub order event resolved it, leaving
          this waiter's event unset; the applied verdict is mirrored onto
          THIS order.

        A genuinely unapplied order (real stall: no event anywhere) returns
        False and the caller downgrades to indeterminate as before.
        """
        if order.status in _TERMINAL_ORDER_STATUSES:
            event.set()
            return True
        entry = self._pending.get(order_id)
        if entry is not None and entry[0] is not order:
            sibling = entry[0]
            if sibling.status in _TERMINAL_ORDER_STATUSES:
                self._mirror_terminal_locked(order, sibling, event)
                return True
        return False

    def _mirror_terminal_locked(
        self, dst: Order, src: Order, event: threading.Event
    ) -> None:
        """Mirror a sibling dispatch's applied terminal verdict onto ``dst``.

        Called under ``self._lock``. The wire order resolved once — this
        duplicate waiter receives the SAME terminal state (status, fill
        fields, reason) and its event is set so ``event.wait`` returns
        True. NO callback emission runs here: the wire event already fired
        ``on_order_filled`` exactly once for the pair that consumed it.
        """
        dst.status = src.status
        dst.reason = getattr(src, "reason", None)
        dst.filled_price = src.filled_price
        dst.position_id = src.position_id
        dst.filled_at = src.filled_at
        event.set()
        logger.info(
            "BrokerSpotFeed: duplicate dispatch reconciled — order %s mirrors "
            "terminal verdict %s already applied to the keyed dispatch",
            getattr(dst, "order_id", ""),
            getattr(dst.status, "value", dst.status),
        )

    def _apply_order_event(
        self, order: Order, event: threading.Event, data: dict
    ) -> str | None:
        if order.status is OrderStatus.REJECTED:
            event.set()
            return None
        if order.status is OrderStatus.FILLED:
            event.set()
            return None
        kind = str(data.get("kind", ""))
        status = str(data.get("status", "")).lower()
        if kind == "filled" or status in ("filled", "executed"):
            order.status = OrderStatus.FILLED
            order.filled_at = datetime.now(timezone.utc)
            fp = data.get("filled_price")
            order.filled_price = float(fp) if fp is not None else None
            pid = data.get("position_id")
            order.position_id = int(pid) if pid is not None else None
            # Card 05b0d356: a real fill verdict clears any stale tracker
            # stamp — a fill that arrives after the wait window (the
            # indeterminate downgrade) must not carry the indeterminate
            # reason onto its FILLED state.
            order.reason = None
            callback_event = "on_order_filled"
        elif kind in ("cancelled", "canceled") or status in ("cancelled", "canceled"):
            order.status = OrderStatus.CANCELLED
            order.reason = str(data.get("reason") or data.get("status") or f"kind={kind}")
            callback_event = "on_order_cancelled"
        else:
            order.status = OrderStatus.REJECTED
            order.reason = str(data.get("reason") or data.get("status") or f"kind={kind}")
            callback_event = "on_order_rejected"
        event.set()
        logger.info(
            "order event applied: order_id=%s status=%s position_id=%s",
            getattr(order, "order_id", ""),
            order.status.value,
            getattr(order, "position_id", None),
        )
        return callback_event
