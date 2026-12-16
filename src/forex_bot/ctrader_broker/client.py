"""Broker client — the ONLY sanctioned consumer path to cTrader on this server.

Owner 2026-11-17 15:36Z RULE #1 (CB1): ONE cTrader connection, ENTIRE
SERVER. Consumers NEVER open their own cTrader session; they talk to the
broker over its unix socket:

    from ctrader_broker import BrokerClient, BrokerUnavailableError

    client = BrokerClient()
    status = client.status()          # connected flag + token TTL

FAIL-CLOSED CONTRACT (AC-3):
  * Broker socket absent / refused / timeout  → :class:`BrokerUnavailableError`
    raised immediately (2s budget — fail fast, fail loud).
  * Broker answers an error envelope          → :class:`BrokerProtocolError`
    carrying the wire ``error_code``.
  * Shell consumers: :func:`broker_status_or_die` prints JSON + exit 0, or a
    loud stderr line + exit 3. There is NO retry-then-fallback, NO direct
    connection, NO cached/stale data anywhere in this module.

Import discipline (enforced by tests/unit/ctrader_broker/test_failclosed.py):
this module imports ONLY stdlib + protocol/errors/config siblings — never
the cTrader adapter stack.
"""

from __future__ import annotations

import json
import logging
import queue
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ctrader_broker import protocol
from ctrader_broker.config import default_socket_path
from ctrader_broker.errors import BrokerProtocolError, BrokerUnavailableError

logger = logging.getLogger("ayumi.broker.client")

__all__ = [
    "BrokerClient",
    "BrokerFeedClient",
    "BrokerProtocolError",
    "BrokerUnavailableError",
    "broker_status_or_die",
]

#: CB3-lite per-call auto-paging budget, in PAGES. 64 pages ×
#: protocol.MAX_TRENDBARS_PER_PAGE bars is the per-call ceiling; larger
#: windows are split and resumed. This is a client budget, NOT a
#: wire-contract limit — the exhaustion error says so.
DEFAULT_MAX_TRENDBARS_PAGES = 64

#: Card 21f19906 per-call auto-paging budget, in PAGES. 500 pages ×
#: protocol.MAX_DEALS_PER_PAGE deals is the per-call ceiling; larger
#: windows are split and resumed. Client budget, NOT a wire-contract
#: limit — the exhaustion error says so.
DEFAULT_MAX_DEALS_PAGES = 500


# ── per-account binding guard (card 3ebc5f12) ────────────────────────────────

def account_binding_ok(
    status: dict[str, Any], account_id: int
) -> tuple[bool, str]:
    """Fail-closed check (card 3ebc5f12): is ``account_id`` held AND connected?

    Pure function over the aggregate ``status`` payload (card adeb77e3
    shape: ``accounts_held`` sorted ids + ``accounts`` str(id) → snapshot
    with a ``connected`` flag). The roster's startup guard refuses to
    trade unless this returns ``(True, ...)`` — an unknown/unheld id, a
    held-but-disconnected id, or a status payload missing either field
    ALL fail closed (never fall back to the primary account).

    Returns ``(ok, reason)``; ``reason`` is a short machine-ish tag with
    context for the loud log on refusal.
    """
    held_raw = status.get("accounts_held")
    if not isinstance(held_raw, (list, tuple)):
        return False, "status_missing_accounts_held"
    try:
        held = {int(h) for h in held_raw}
    except (TypeError, ValueError):
        return False, "status_malformed_accounts_held"
    if int(account_id) not in held:
        return False, "account_not_held"
    accounts = status.get("accounts")
    if not isinstance(accounts, dict):
        return False, "status_missing_accounts_map"
    snap = accounts.get(str(int(account_id)))
    if not isinstance(snap, dict):
        return False, "account_snapshot_missing"
    if not snap.get("connected"):
        return False, "account_not_connected"
    return True, "account_held_and_connected"


class BrokerClient:
    """Small request/response client over the broker's unix socket."""

    def __init__(
        self,
        socket_path: str | Path | None = None,
        *,
        timeout_s: float = protocol.DEFAULT_CLIENT_TIMEOUT_S,
    ) -> None:
        self._path = Path(socket_path) if socket_path is not None else default_socket_path()
        self._timeout = timeout_s

    # ── CB1 method surface ─────────────────────────────────────────────────

    def status(self) -> dict[str, Any]:
        """Broker/connection status: connected flag + token TTL (AC-1)."""
        return self.request("status")

    def positions(self, *, account_id: int | None = None) -> dict[str, Any]:
        """Live open positions; ``E_NOT_CONNECTED`` when session is down.

        Card adeb77e3: optional ``account_id`` targets one of the broker's
        concurrently held accounts (default = primary; legacy shape when
        omitted). Unknown id → ``E_BAD_REQUEST`` naming the held accounts.
        """
        params = {"account_id": account_id} if account_id is not None else None
        return self.request("positions", params)

    def orders(
        self,
        *,
        account_id: int | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Live pending orders for one account (card a87d5bc6).

        Read-only broker truth: LIMIT/STOP orders resting at the broker,
        with id, symbol, side, type, price, volume, SL/TP and creation
        time. ``E_NOT_CONNECTED`` when the session is down (transient;
        fail-closed — never a stale or empty list standing in for an
        unknown one). Optional ``account_id`` targets one of the
        broker's concurrently held accounts (default = primary);
        unknown id → ``E_BAD_REQUEST`` naming the held accounts.
        ``timeout_s`` narrows THIS call's budget only.
        """
        params: dict[str, Any] = {}
        if account_id is not None:
            params["account_id"] = account_id
        if timeout_s is not None:
            params["timeout"] = timeout_s
        return self.request("orders", params or None)

    def account(
        self,
        timeout_s: float | None = None,
        *,
        account_id: int | None = None,
    ) -> dict[str, Any]:
        """Trader snapshot: account balance (+ session context, as_of).

        ``E_NOT_CONNECTED`` when the broker session is down (transient;
        fail-closed — no stale/fabricated balance). ``timeout_s`` narrows
        THIS call's budget only (default: the constructor timeout).
        Card adeb77e3: optional ``account_id`` targets one of the broker's
        concurrently held accounts (default = primary).
        """
        params = {"account_id": account_id} if account_id is not None else None
        if timeout_s is None:
            return self.request("account", params)
        saved = self._timeout
        self._timeout = timeout_s
        try:
            return self.request("account", params)
        finally:
            self._timeout = saved

    def health(self) -> dict[str, Any]:
        """Composite health snapshot (session + token + ownership)."""
        return self.request("health")

    def ping(self) -> dict[str, Any]:
        """Liveness probe."""
        return self.request("ping")

    # ── CB3-lite (card 4347c1e3): paged history pull ───────────────────────

    def fetch_trendbars(
        self,
        symbol: str,
        timeframe: str,
        start_ts: int,
        end_ts: int,
        *,
        page_limit: int = protocol.MAX_TRENDBARS_PER_PAGE,
        timeout_s: float | None = None,
        max_pages: int = DEFAULT_MAX_TRENDBARS_PAGES,
    ) -> dict[str, Any]:
        """Pull historical trendbars for [start_ts, end_ts] (inclusive),
        auto-paging under the frozen wire contract (protocol.py docstring,
        CB3-lite card 4347c1e3).

        Returns one merged result::

            {"symbol", "timeframe", "start_ts", "end_ts",
             "bars": [...ascending...], "count": len(bars),
             "pages": <int>, "as_of": <ISO-8601 from last page>}

        Bars are returned exactly as served (empty where the broker has
        nothing — never fabricated client-side). Raises:

        - ``BrokerUnavailableError``: broker socket absent/refused/timeout.
        - ``BrokerProtocolError``: error envelope (wire ``error_code``), or
          a paging-contract violation from the server (non-monotonic
          ``next_start_ts``, out-of-window bars) — loud, never silently
          tolerated.
        """
        if page_limit < 1 or page_limit > protocol.MAX_TRENDBARS_PER_PAGE:
            raise BrokerProtocolError(
                f"page_limit must be 1..{protocol.MAX_TRENDBARS_PER_PAGE}, "
                f"got {page_limit}"
            )
        bars: list[dict[str, Any]] = []
        cursor: int | None = int(start_ts)
        pages = 0
        as_of: str | None = None
        # Per-call budget swap (mirrors account(timeout_s=…)): narrow THIS
        # pull's budget only — the constructor timeout is restored after.
        saved_timeout = self._timeout
        if timeout_s is not None:
            self._timeout = timeout_s
        try:
            while cursor is not None:
                if pages >= max_pages:
                    raise BrokerProtocolError(
                        "fetch-trendbars call budget exhausted: "
                        f"max_pages={max_pages} (ceiling ≈"
                        f"{max_pages * protocol.MAX_TRENDBARS_PER_PAGE} bars) "
                        f"for {symbol} {timeframe} [{start_ts},{end_ts}] — "
                        "split the window and resume; this is the client's "
                        "per-call paging budget, NOT a wire-contract violation"
                    )
                page = self.request(
                    "fetch-trendbars",
                    {
                        "symbol": str(symbol).strip().upper(),
                        "timeframe": str(timeframe).strip().upper(),
                        "start_ts": int(cursor),
                        "end_ts": int(end_ts),
                        "limit": int(page_limit),
                    },
                )
                pages += 1
                as_of = str(page.get("as_of", as_of or ""))
                page_bars = page.get("bars")
                if not isinstance(page_bars, list):
                    raise BrokerProtocolError(
                        "fetch-trendbars reply missing bars list — protocol violation"
                    )
                last_ts = bars[-1]["ts"] if bars else None
                for bar in page_bars:
                    ts = int(bar["ts"])
                    if ts < int(start_ts) or ts > int(end_ts):
                        raise BrokerProtocolError(
                            f"fetch-trendbars served bar ts={ts} outside requested "
                            f"window [{start_ts},{end_ts}] — protocol violation"
                        )
                    if last_ts is not None and ts <= int(last_ts):
                        raise BrokerProtocolError(
                            f"fetch-trendbars served non-ascending/duplicate ts={ts} "
                            "across pages — protocol violation"
                        )
                    bars.append(bar)
                    last_ts = ts
                if page.get("has_more"):
                    nxt = page.get("next_start_ts")
                    if not isinstance(nxt, int) or nxt <= int(cursor) or nxt > int(end_ts):
                        raise BrokerProtocolError(
                            "fetch-trendbars paging contract violation: has_more "
                            f"with invalid next_start_ts={nxt!r} (cursor={cursor}) "
                            "— protocol violation"
                        )
                    cursor = nxt
                else:
                    if page.get("next_start_ts") is not None:
                        raise BrokerProtocolError(
                            "fetch-trendbars paging contract violation: has_more "
                            "false but next_start_ts is not null — protocol violation"
                        )
                    cursor = None
        finally:
            self._timeout = saved_timeout
        return {
            "symbol": str(symbol).strip().upper(),
            "timeframe": str(timeframe).strip().upper(),
            "start_ts": int(start_ts),
            "end_ts": int(end_ts),
            "bars": bars,
            "count": len(bars),
            "pages": pages,
            "as_of": as_of or "",
        }

    # ── Transport ────────────────────────────────────────────────────────

    def deals_history(
        self,
        from_ms: int,
        to_ms: int,
        *,
        page_limit: int = protocol.MAX_DEALS_PER_PAGE,
        timeout_s: float | None = None,
        max_pages: int = DEFAULT_MAX_DEALS_PAGES,
        account_id: int | None = None,
    ) -> dict[str, Any]:
        """Pull server-truth deals for [from_ms, to_ms] (inclusive),
        auto-paging under the deals-history wire contract (protocol.py
        docstring, card 21f19906).

        Returns one merged result::

            {"from_ms", "to_ms",
             "deals": [... ascending by (executed_ms, deal_id) ...],
             "count": len(deals), "pages": <int>,
             "as_of": <ISO-8601 from last page>}

        Paging is KEYSET pagination on ``(executed_ms, deal_id)``: each
        continuation replays the last served key via ``from_ms`` +
        ``cursor_deal_id``, so same-millisecond deals straddle page
        boundaries without being skipped. Contract violations raise
        ``BrokerProtocolError`` (loud): reply missing ``deals`` list;
        deal outside [from_ms, to_ms] or non-ascending key;
        ``has_more`` with an invalid/absent next key (the composite key
        must be STRICTLY GREATER than the current cursor and ≤ ``to_ms``);
        ``has_more`` false with non-null next fields; a page
        contributing ZERO new ``deal_id``s while ``has_more`` (provider
        failed to advance — never loop); per-call ``max_pages`` budget
        exhausted (a client budget, NOT a wire-contract violation —
        split the window). Raises ``BrokerUnavailableError`` on socket
        trouble; ``BrokerProtocolError`` on error envelopes.
        """
        if page_limit < 1 or page_limit > protocol.MAX_DEALS_PER_PAGE:
            raise BrokerProtocolError(
                f"page_limit must be 1..{protocol.MAX_DEALS_PER_PAGE}, "
                f"got {page_limit}"
            )
        deals: list[dict[str, Any]] = []
        seen: set[int] = set()
        cursor_ms: int = int(from_ms)
        cursor_deal_id: int | None = None
        pages = 0
        as_of: str | None = None
        # Per-call budget swap (mirrors fetch_trendbars): narrow THIS
        # pull's budget only — the constructor timeout is restored after.
        saved_timeout = self._timeout
        if timeout_s is not None:
            self._timeout = timeout_s
        try:
            while True:
                if pages >= max_pages:
                    raise BrokerProtocolError(
                        "deals-history call budget exhausted: "
                        f"max_pages={max_pages} (ceiling ≈"
                        f"{max_pages * protocol.MAX_DEALS_PER_PAGE} deals) "
                        f"for window [{from_ms},{to_ms}] — split the window "
                        "and resume; this is the client's per-call paging "
                        "budget, NOT a wire-contract violation"
                    )
                params: dict[str, Any] = {
                    "from_ms": int(cursor_ms),
                    "to_ms": int(to_ms),
                    "limit": int(page_limit),
                }
                if cursor_deal_id is not None:
                    params["cursor_deal_id"] = int(cursor_deal_id)
                if account_id is not None:
                    params["account_id"] = int(account_id)
                page = self.request("deals-history", params)
                pages += 1
                as_of = str(page.get("as_of", as_of or ""))
                page_deals = page.get("deals")
                if not isinstance(page_deals, list):
                    raise BrokerProtocolError(
                        "deals-history reply missing deals list — protocol violation"
                    )
                new_this_page = 0
                last_key: tuple[int, int] = (cursor_ms, cursor_deal_id or 0)
                for deal_row in page_deals:
                    executed_ms = int(deal_row["executed_ms"])
                    deal_id = int(deal_row["deal_id"])
                    if executed_ms < int(from_ms) or executed_ms > int(to_ms):
                        raise BrokerProtocolError(
                            f"deals-history served deal_id={deal_id} executed_ms="
                            f"{executed_ms} outside requested window [{from_ms},"
                            f"{to_ms}] — protocol violation"
                        )
                    if deal_id in seen:
                        continue  # defensive: never duplicate a served deal
                    key = (executed_ms, deal_id)
                    if key <= last_key:
                        raise BrokerProtocolError(
                            f"deals-history served non-ascending deal key "
                            f"{key} — protocol violation"
                        )
                    seen.add(deal_id)
                    deals.append(deal_row)
                    last_key = key
                    new_this_page += 1
                if page.get("has_more"):
                    nxt_ms = page.get("next_from_ms")
                    nxt_id = page.get("next_deal_id")
                    if (
                        not isinstance(nxt_ms, int) or isinstance(nxt_ms, bool)
                        or not isinstance(nxt_id, int) or isinstance(nxt_id, bool)
                        or (nxt_ms, nxt_id) <= (cursor_ms, cursor_deal_id or 0)
                        or nxt_ms > int(to_ms)
                    ):
                        raise BrokerProtocolError(
                            "deals-history paging contract violation: has_more "
                            f"with invalid next key=({nxt_ms!r},{nxt_id!r}) "
                            f"(cursor=({cursor_ms},{cursor_deal_id})) — "
                            "protocol violation"
                        )
                    if new_this_page == 0:
                        raise BrokerProtocolError(
                            "deals-history paging contract violation: page "
                            f"contributed zero new deals at cursor="
                            f"({cursor_ms},{cursor_deal_id}) while has_more=true "
                            "(provider failed to advance) — protocol violation"
                        )
                    cursor_ms = nxt_ms
                    cursor_deal_id = nxt_id
                else:
                    if (
                        page.get("next_from_ms") is not None
                        or page.get("next_deal_id") is not None
                    ):
                        raise BrokerProtocolError(
                            "deals-history paging contract violation: has_more "
                            "false but next_from_ms/next_deal_id is not null — "
                            "protocol violation"
                        )
                    break
        finally:
            self._timeout = saved_timeout
        return {
            "from_ms": int(from_ms),
            "to_ms": int(to_ms),
            "deals": deals,
            "count": len(deals),
            "pages": pages,
            "as_of": as_of or "",
        }

    # ── Transport (wire) ────────────────────────────────────────────────────

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send one request frame; return the result payload.

        Raises:
            BrokerUnavailableError: socket missing/refused/timed out — the
                broker is DOWN. Loud by design; no fallback exists.
            BrokerProtocolError: broker replied with an error envelope
                (``error_code`` carries the wire code) or garbage.
        """
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(self._timeout)
            try:
                sock.connect(str(self._path))
            except FileNotFoundError as exc:
                raise BrokerUnavailableError(
                    f"broker socket absent at {self._path} — the cTrader "
                    "connection broker is DOWN; direct cTrader connections "
                    "are FORBIDDEN (RULE #1, CB1). Start the broker unit: "
                    "systemctl --user start ayumi-ctrader-broker"
                ) from exc
            except (ConnectionRefusedError, TimeoutError, ConnectionError) as exc:
                raise BrokerUnavailableError(
                    f"broker socket at {self._path} refused/timed out: {exc} — "
                    "fail-closed, no direct-connection fallback exists"
                ) from exc
            except OSError as exc:
                raise BrokerUnavailableError(
                    f"broker socket I/O error on {self._path}: {exc}"
                ) from exc

            sock.sendall(protocol.encode_request(method, params))
            return self._read_response(sock, method)

    # ── Internal ───────────────────────────────────────────────────────────

    def _read_response(self, sock: socket.socket, method: str) -> dict[str, Any]:
        buf = bytearray()
        while True:
            try:
                chunk = sock.recv(65536)
            except TimeoutError as exc:
                raise BrokerUnavailableError(
                    f"broker did not answer '{method}' within {self._timeout}s — "
                    "failing loud (no silent degradation)"
                ) from exc
            except OSError as exc:
                raise BrokerUnavailableError(
                    f"broker connection lost while awaiting '{method}': {exc}"
                ) from exc
            if not chunk:
                raise BrokerProtocolError(
                    f"broker closed the connection before answering '{method}'"
                )
            buf.extend(chunk)
            if len(buf) > protocol.MAX_MESSAGE_BYTES:
                raise BrokerProtocolError(
                    f"broker reply for '{method}' exceeds size cap — protocol violation"
                )
            idx = buf.find(b"\n")
            if idx != -1:
                return protocol.parse_response(bytes(buf[:idx]))


# ── CB2: streaming feed/order client (card d7776922) ─────────────────────


class BrokerFeedClient:
    """Persistent broker connection for feed streaming + order submission.

    Unlike :class:`BrokerClient` (one short-lived connection per request),
    a feed client holds ONE persistent socket: the broker assigns it a
    stable ``client_id`` at ``subscribe-feed`` time and multiplexes
    bar/tick/positions/order events back to THIS connection. Order fills
    and rejections are dispatched to the client that submitted the order.

    Fail-loud + recover contract (AC-5): when the socket dies (broker
    restart, drop), the reader thread invokes ``on_disconnect`` — LOUD,
    consumer decides its own posture — then automatically reconnects and
    RE-SUBSCRIBES with the same channels/symbols. The broker cleared the
    dead client's subscriptions at drop time (hub.drop), so recovery is
    clean: no zombie subscriptions, no duplicate streams.

    Import discipline: stdlib + protocol/errors/config siblings ONLY —
    never the cTrader adapter stack (fail-closed test enforces this).
    """

    def __init__(
        self,
        socket_path: str | Path | None = None,
        *,
        timeout_s: float = protocol.DEFAULT_CLIENT_TIMEOUT_S,
        reconnect_delay_s: float = 1.0,
        on_event: Callable[[str, dict], None] | None = None,
        on_disconnect: Callable[[str], None] | None = None,
        on_reconnect: Callable[[dict], None] | None = None,
    ) -> None:
        self._path = Path(socket_path) if socket_path is not None else default_socket_path()
        self._timeout = timeout_s
        self._reconnect_delay = reconnect_delay_s
        self._on_event = on_event
        self._on_disconnect = on_disconnect
        self._on_reconnect = on_reconnect
        self._sock: socket.socket | None = None
        self._reader: threading.Thread | None = None
        self._pending: dict[str, queue.Queue[bytes | Exception]] = {}
        self._pending_methods: dict[str, str] = {}
        self._sub_params: dict | None = None
        self._client_id: int | None = None
        self._closing = False
        self._id_counter = 0
        self._lock = threading.Lock()

    # ── Subscription lifecycle ─────────────────────────────────────────

    def subscribe(
        self,
        channels: list[str],
        symbols: list[str] | None = None,
        *,
        account_id: int | None = None,
    ) -> dict:
        """Connect + subscribe; start the reader thread.

        Card adeb77e3: optional ``account_id`` binds THIS stream to that
        account's events (default = primary — legacy consumers see exactly
        today's event set).

        Raises:
            BrokerUnavailableError: broker down (LOUD — no fallback).
            BrokerProtocolError: subscription refused (e.g. session not
                operational).
        """
        self._sub_params = {"channels": list(channels), "symbols": list(symbols or [])}
        if account_id is not None:
            self._sub_params["account_id"] = account_id
        self._connect_socket()
        # Start the reader BEFORE the subscribe handshake — the reply is
        # correlated through the same reader loop as events/other replies.
        self._reader = threading.Thread(
            target=self._read_loop, name="broker-feed-client", daemon=True,
        )
        self._reader.start()
        result = self._subscribe_on(self._sock)
        return result

    def send_order(self, params: dict[str, Any], *, timeout_s: float | None = None) -> dict:
        """Submit one order via the broker IPC; the broker routes it on THE
        session and dispatches fill/reject back to THIS client as ``order``
        events (correlated by ``order_id``).

        NOTE (consumer-side duty): RiskAuthority evaluation happens HERE,
        before submit — the broker performs no risk checks (CB2 ruling).
        """
        return self.request("send-order", params, timeout_s=timeout_s)

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Send a request on the persistent connection; await the reply.

        A dead connection raises :class:`BrokerUnavailableError` loudly
        (the reader thread is concurrently triggering on_disconnect +
        reconnect/resubscribe)."""
        sock = self._sock
        if sock is None:
            raise BrokerUnavailableError(
                f"broker feed client not connected ({self._path}) — failing loud"
            )
        with self._lock:
            self._id_counter += 1
            req_id = f"fc-{self._id_counter}"
            reply_q: queue.Queue[bytes] = queue.Queue(maxsize=1)
            self._pending[req_id] = reply_q
            self._pending_methods[req_id] = method
        try:
            sock.sendall(protocol.encode_request(method, params, req_id=req_id))
        except OSError as exc:
            with self._lock:
                self._pending.pop(req_id, None)
                self._pending_methods.pop(req_id, None)
            raise BrokerUnavailableError(
                f"broker connection lost while sending '{method}': {exc}"
            ) from exc
        try:
            raw = reply_q.get(timeout=timeout_s if timeout_s is not None else self._timeout)
        except queue.Empty as exc:
            with self._lock:
                self._pending.pop(req_id, None)
                self._pending_methods.pop(req_id, None)
            raise BrokerUnavailableError(
                f"broker did not answer '{method}' within timeout — failing loud"
            ) from exc
        if isinstance(raw, Exception):
            raise raw
        with self._lock:
            self._pending.pop(req_id, None)
            self._pending_methods.pop(req_id, None)
        return protocol.parse_response(raw)

    def close(self) -> None:
        """Close the connection and stop the reader (idempotent)."""
        self._closing = True
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if self._reader is not None and self._reader is not threading.current_thread():
            self._reader.join(timeout=3)
            self._reader = None

    @property
    def client_id(self) -> int | None:
        return self._client_id

    # ── Internals ──────────────────────────────────────────────────────

    def _connect_socket(self) -> None:
        # Close any abandoned previous socket FIRST: if a reconnect attempt
        # fails after the server already processed its subscription, the
        # half-open connection would otherwise linger as a zombie subscriber.
        old, self._sock = self._sock, None
        if old is not None:
            try:
                old.close()
            except OSError:
                pass
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self._timeout)
        try:
            sock.connect(str(self._path))
        except (OSError, TimeoutError) as exc:
            raise BrokerUnavailableError(
                f"broker socket at {self._path} unavailable: {exc} — the cTrader "
                "connection broker is DOWN; direct cTrader connections are "
                "FORBIDDEN (RULE #1). No fallback exists."
            ) from exc
        self._sock = sock

    def _connect_and_subscribe(self) -> dict:
        self._connect_socket()
        # inline=True: this runs on the reader thread during recovery.
        return self._subscribe_on(self._sock, inline=True)

    def _subscribe_on(self, sock: socket.socket, *, inline: bool = False) -> dict:
        """Subscribe handshake. ``inline`` reads the reply directly (used on
        the reconnect path, where THIS thread is the reader loop and could
        not otherwise fill its own reply queue)."""
        assert self._sub_params is not None
        with self._lock:
            self._id_counter += 1
            req_id = f"fc-{self._id_counter}"
            reply_q: queue.Queue[bytes] = queue.Queue(maxsize=1)
            self._pending[req_id] = reply_q
        sock.sendall(protocol.encode_request(
            "subscribe-feed", self._sub_params, req_id=req_id))
        if inline:
            raw = self._read_reply_inline(sock, req_id)
            with self._lock:
                self._pending.pop(req_id, None)
            result = protocol.parse_response(raw)
            self._client_id = int(result.get("client_id", 0)) or None
            return result
        try:
            raw = reply_q.get(timeout=self._timeout)
        except queue.Empty as exc:
            raise BrokerUnavailableError(
                "broker did not answer subscribe-feed within timeout — failing loud"
            ) from exc
        with self._lock:
            self._pending.pop(req_id, None)
        result = protocol.parse_response(raw)
        self._client_id = int(result.get("client_id", 0)) or None
        return result

    def _read_reply_inline(self, sock: socket.socket, req_id: str) -> bytes:
        import json as _json
        buf = bytearray()
        deadline = time.monotonic() + self._timeout
        while time.monotonic() < deadline:
            idx = buf.find(b"\n")
            if idx == -1:
                sock.settimeout(max(0.05, deadline - time.monotonic()))
                try:
                    chunk = sock.recv(65536)
                except TimeoutError:
                    continue
                except OSError as exc:
                    raise BrokerUnavailableError(
                        f"connection lost during subscribe handshake: {exc}") from exc
                if not chunk:
                    raise BrokerUnavailableError("broker closed during subscribe")
                buf.extend(chunk)
                continue
            frame = bytes(buf[:idx])
            del buf[: idx + 1]
            obj = _json.loads(frame.decode("utf-8"))
            if protocol.looks_like_event(obj) and self._on_event is not None:
                self._on_event(str(obj.get("event")), obj.get("data") or {})
                continue
            if str(obj.get("id", "")) == req_id:
                return frame
        raise BrokerUnavailableError("subscribe handshake timed out")

    def _read_loop(self) -> None:
        buf = bytearray()
        while not self._closing:
            sock = self._sock
            if sock is None:
                break
            try:
                chunk = sock.recv(65536)
            except TimeoutError:
                # recv timeout == IDLE, not death (unix socket death delivers
                # b""/ECONNRESET). A 2s silent gap must not tear down the
                # subscription — weekend/market-closed idle is normal.
                continue
            except (OSError, InterruptedError):
                chunk = b""
            if not chunk:
                self._handle_disconnect()
                continue
            buf.extend(chunk)
            while True:
                idx = buf.find(b"\n")
                if idx == -1:
                    break
                frame = bytes(buf[:idx])
                del buf[: idx + 1]
                self._handle_frame(frame)

    def _handle_frame(self, frame: bytes) -> None:
        try:
            obj = json.loads(frame.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            logger.info(
                "BrokerSpotFeed IPC frame: kind=unparsed req_id=<unparsed> "
                "parse=error:%s frame_len=%d", type(exc).__name__, len(frame),
            )
            return
        if protocol.looks_like_event(obj):
            if self._on_event is not None:
                try:
                    self._on_event(str(obj.get("event")), obj.get("data") or {})
                except Exception:  # noqa: BLE001 — consumer callback isolation
                    pass
            return
        req_id = str(obj.get("id", ""))
        with self._lock:
            reply_q = self._pending.get(req_id)
            method = self._pending_methods.get(req_id)
        if method == "send-order":
            logger.info(
                "BrokerSpotFeed IPC frame: kind=response req_id=%s parse=ok:%s "
                "frame_len=%d", req_id, bool(obj.get("ok")), len(frame),
            )
        elif reply_q is None:
            logger.info(
                "BrokerSpotFeed IPC frame: kind=unmatched req_id=%s parse=ok:%s "
                "frame_len=%d", req_id, bool(obj.get("ok")), len(frame),
            )
        if reply_q is not None:
            try:
                reply_q.put_nowait(frame)
            except queue.Full:
                pass

    def _handle_disconnect(self) -> None:
        reason = "broker connection lost"
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        error = BrokerUnavailableError(
            "broker connection lost while awaiting response; request was not replayed"
        )
        with self._lock:
            pending = list(self._pending.items())
            for req_id, reply_q in pending:
                self._pending.pop(req_id, None)
                self._pending_methods.pop(req_id, None)
                try:
                    reply_q.put_nowait(error)
                except queue.Full:
                    pass
        logger.info("BrokerSpotFeed IPC disconnect: pending_requests=%d", len(pending))
        if self._on_disconnect is not None:
            try:
                self._on_disconnect(reason)
            except Exception:  # noqa: BLE001
                pass
        # AC-5 recovery: re-subscribe until the broker returns. The broker
        # cleared this client's subscriptions at drop time (hub.drop), so
        # re-subscribing creates a FRESH subscription — no zombies.
        while not self._closing:
            time.sleep(self._reconnect_delay)
            try:
                result = self._connect_and_subscribe()
            except BrokerUnavailableError:
                # Abandon the attempt's socket (closed in _connect_socket on
                # the next round) — never leave a half-subscribed connection.
                sock, self._sock = self._sock, None
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                continue
            if self._on_reconnect is not None:
                try:
                    self._on_reconnect(result)
                except Exception:  # noqa: BLE001
                    pass
            return


def broker_status_or_die(
    socket_path: str | Path | None = None,
    *,
    out: Any = sys.stdout,
    err: Any = sys.stderr,
) -> int:
    """Shell-friendly status: JSON on stdout + exit 0, or loud stderr + exit 3.

    AC-3 evidence path: with the broker down this exits NONZERO — consumers
    must never silently degrade.
    """
    client = BrokerClient(socket_path)
    try:
        status = client.status()
    except BrokerUnavailableError as exc:
        print(f"BROKER DOWN: {exc}", file=err)  # noqa: T201 — CLI contract
        return 3
    except BrokerProtocolError as exc:
        print(f"BROKER PROTOCOL ERROR ({exc.error_code}): {exc}", file=err)  # noqa: T201
        return 3
    print(json.dumps(status, indent=2), file=out)  # noqa: T201 — CLI contract
    return 0
