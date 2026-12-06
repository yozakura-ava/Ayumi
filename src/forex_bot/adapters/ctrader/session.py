"""cTrader session — TCP connection lifecycle with reactor bridge.

Lifecycle: DISCONNECTED → CONNECTING → AUTHENTICATING → CONNECTED → SUBSCRIBED
On error: → RECONNECTING → (back to CONNECTING)

The reactor bridge pattern (Amendment A1):
- Caller thread: session.send(msg) → reactor.callFromThread(do_send) → event.wait(30s)
- Reactor thread: do_send → d = client.send(msg) → d.addCallback(on_success) → d.addErrback(on_error)
- BOTH callback and errback call event.set()

Reference: BQ-1043 Phase 2a, Amendment A1 (Reactor Bridge Pattern)
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Optional

from ctrader_open_api import Client
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAAccountAuthReq,
    ProtoOAApplicationAuthReq,
    ProtoOASubscribeSpotsReq,
)
from ctrader_open_api.protobuf import Protobuf
from twisted.application.internet import ClientService as _TwistedClientService
from twisted.internet import reactor

from .credential_store import CredentialStore
from .protocols import SessionState
from .reactor_manager import ReactorManager, build_ctrader_client
from .token_lifecycle import TokenLifecycle

logger = logging.getLogger("ayumi.session")

# ── Payload type constants ─────────────────────────────────────────────────

_APP_AUTH_RES = 2101
_ACCT_AUTH_RES = 2103

# ── Exceptions ─────────────────────────────────────────────────────────────


class SendError(Exception):
    """Raised when a reactor-bridged send fails (errback fires)."""


class SessionAuthError(Exception):
    """Raised when app or account authentication fails."""


def _stop_client_retries(client: Any) -> None:
    """Card 5e9afde7: stop an SDK client's socket-level retry loop.

    The vendored SDK's ``Client.stopService`` is gated on
    ``self.running and self.isConnected`` — while the socket is DOWN it is a
    silent no-op, so a dropped session's Twisted ``ClientService``
    auto-retries the raw socket forever (live evidence: the 2026-12-05
    19:14Z → 2026-12-06 05:00Z ConnectionDone storm, ~294k
    'reconnecting → reconnecting' events while the state pinned at
    'reconnecting'). A raw socket retry can never produce a working
    session — app/account auth is session-level state lost on drop — so
    the retry machine is stopped unconditionally via the Twisted base
    class. Session-level recovery stays the owner's job (drop → fresh
    session object → full re-auth).

    Must run on the reactor thread (schedule with
    ``reactor.callFromThread``). Never raises.
    """
    try:
        _TwistedClientService.stopService(client)
    except Exception:  # noqa: BLE001 — teardown must never raise here
        logger.debug("client retry-loop stop raised (contained)", exc_info=True)


# ── cTraderSession ─────────────────────────────────────────────────────────


class cTraderSession:
    """Manages a single TCP connection to cTrader.

    Owns the TCP socket and the reactor bridge. Does NOT handle
    order execution logic, market data processing, or health monitoring.

    Responsibilities:
        - TCP connect/disconnect
        - App auth + account auth
        - Reactor bridge for thread-safe send/receive
        - Message routing to registered handlers

    Lifecycle::
        DISCONNECTED → CONNECTING → AUTHENTICATING → CONNECTED → SUBSCRIBED
    """

    def __init__(
        self,
        token_lifecycle: TokenLifecycle,
        credential_store: CredentialStore,
        host: str = "demo.ctraderapi.com",
        port: int = 5035,
    ):
        self._token_lifecycle = token_lifecycle
        self._credential_store = credential_store
        self._host = host
        self._port = port

        # SDK client — created on connect
        self._client: Optional[Client] = None

        # State machine
        self._state = SessionState.DISCONNECTED
        self._state_lock = threading.Lock()

        # TCP connection synchronisation
        self._tcp_connected = threading.Event()

        # Message handlers: payload_type → list of handlers
        self._handlers: dict[int, list[Callable]] = {}
        # Wire/callback routing counters (a23dd0dd §8 invariant, card
        # 49ede470 r2): wire>0 with callbacks==0 ⇒ handler-registration
        # problem; wire==0 ⇒ cTrader is not sending that payloadType at all.
        self._wire_counts: dict[int, int] = {}
        self._handler_counts: dict[int, int] = {}

        # Account ID from credential store
        creds = credential_store.get()
        self._account_id: int = creds.account_id

        # Card b761beaf A4: lazily-created SessionOrderApi (adapters/
        # broker_order_state.py) — created on first send_order so handler
        # registration happens only when the order surface is used.
        self._order_api: Any = None

    # ── Properties ─────────────────────────────────────────────────────────

    @property
    def state(self) -> SessionState:
        """Current session state."""
        return self._state

    @property
    def is_operational(self) -> bool:
        """True when CONNECTED or SUBSCRIBED."""
        return self._state in (SessionState.CONNECTED, SessionState.SUBSCRIBED)

    @property
    def client(self) -> Optional[Client]:
        """Underlying SDK client (for modules that need it)."""
        return self._client

    # ── State machine ──────────────────────────────────────────────────────

    def _set_state(self, new_state: SessionState) -> None:
        with self._state_lock:
            old = self._state
            self._state = new_state
        logger.info("State: %s → %s", old.value, new_state.value)

    # ── Connection lifecycle ───────────────────────────────────────────────

    def connect(self) -> bool:
        """TCP connect + app auth + account auth.

        Returns True on success, False on failure.
        Fails fast on any error with a logged reason.
        """
        try:
            return self._do_connect()
        except Exception as exc:
            logger.error("Connection failed: %s", exc, exc_info=True)
            self._set_state(SessionState.FAILED)
            return False

    def _do_connect(self) -> bool:
        # ── Step 1: TCP connect ────────────────────────────────────────────
        self._set_state(SessionState.CONNECTING)
        self._tcp_connected.clear()

        # Card 5e9afde7: stop any PRIOR client's retry loop before replacing
        # it — an unstopped ClientService keeps retrying the socket forever.
        prior = self._client
        if prior is not None:
            reactor.callFromThread(_stop_client_retries, prior)
        self._client = build_ctrader_client(self._host, self._port)
        self._client.setConnectedCallback(self._on_tcp_connected)
        self._client.setDisconnectedCallback(self._on_tcp_disconnected)

        ReactorManager().ensure_running()
        if not reactor.running:
            raise RuntimeError("reactor must be running before connect")

        reactor.callFromThread(self._client.startService)

        if not self._tcp_connected.wait(timeout=15):
            logger.error("TCP connect timeout to %s:%d", self._host, self._port)
            self._set_state(SessionState.FAILED)
            return False

        logger.info("TCP connected to %s:%d", self._host, self._port)

        # ── Step 2: App auth ───────────────────────────────────────────────
        self._set_state(SessionState.AUTHENTICATING)

        creds = self._credential_store.get()
        app_req = ProtoOAApplicationAuthReq(
            clientId=creds.client_id,
            clientSecret=creds.client_secret,
        )
        app_res = self.send(app_req, "app_auth", timeout=15)
        if app_res is None:
            self._set_state(SessionState.FAILED)
            raise SessionAuthError("App auth timed out")
        if not self._is_auth_response(app_res, _APP_AUTH_RES, "app"):
            self._set_state(SessionState.FAILED)
            raise SessionAuthError("App auth rejected")

        logger.info("App auth successful")

        # ── Step 3: Account auth (with valid token) ────────────────────────
        access_token = self._token_lifecycle.ensure_valid()

        acct_req = ProtoOAAccountAuthReq(
            ctidTraderAccountId=self._account_id,
            accessToken=access_token,
        )
        acct_res = self.send(acct_req, "acct_auth", timeout=15)
        if acct_res is None:
            self._set_state(SessionState.FAILED)
            raise SessionAuthError("Account auth timed out")
        if not self._is_auth_response(acct_res, _ACCT_AUTH_RES, "account"):
            self._set_state(SessionState.FAILED)
            raise SessionAuthError("Account auth rejected")

        logger.info("Account auth successful (account_id=%d)", self._account_id)

        # ── Register message callback ──────────────────────────────────────
        self._client.setMessageReceivedCallback(self._on_message)

        self._set_state(SessionState.CONNECTED)
        return True

    def subscribe_market_data(self, symbol_ids: list[int]) -> bool:
        """Subscribe to spot events for the given symbol IDs.

        Returns True on success, False on failure.
        """
        if not self.is_operational:
            logger.error(
                "Cannot subscribe: session not operational (state=%s)",
                self._state.value,
            )
            return False

        if not symbol_ids:
            logger.warning("subscribe_market_data called with empty symbol_ids")
            return False

        req = ProtoOASubscribeSpotsReq()
        req.ctidTraderAccountId = self._account_id
        for sid in symbol_ids:
            req.symbolId.append(sid)
        req.subscribeToSpotTimestamp = True

        res = self.send(req, "subscribe_spots", timeout=15)
        if res is None:
            logger.error("Subscribe market data timed out")
            return False

        self._set_state(SessionState.SUBSCRIBED)
        logger.info("Subscribed to %d symbols", len(symbol_ids))
        # Routing invariant (a23dd0dd §8): log the payloadType counters after
        # subscribe so a dead spot stream is triaged as wire==0 (cTrader not
        # sending) vs callbacks==0 (registration) without a redeploy.
        self.log_message_counters("after subscribe_market_data")
        return True

    # ── Reactor bridge send ────────────────────────────────────────────────

    def send(
        self,
        message: Any,
        client_msg_id: str,
        timeout: float = 30.0,
    ) -> Any:
        """Send a protobuf message via the reactor bridge and wait for response.

        Dispatches ``client.send()`` to the reactor thread, then blocks the
        caller until the deferred fires (success or error) or the timeout
        expires.

        Args:
            message: Protobuf request message.
            client_msg_id: Unique ID for request correlation.
            timeout: Seconds to wait before returning None.

        Returns:
            Response protobuf on success, None on timeout.

        Raises:
            SendError: If the deferred errback fires.
        """
        if self._client is None:
            raise SendError("No client — not connected")

        event = threading.Event()
        result_holder: list[Any] = [None]
        error_holder: list[str | None] = [None]

        def do_send() -> None:
            try:
                d = self._client.send(
                    message,
                    clientMsgId=client_msg_id,
                    responseTimeoutInSeconds=timeout,
                )

                def on_success(res: Any) -> None:
                    result_holder[0] = res
                    event.set()

                def on_error(failure: Any) -> None:
                    logger.warning("Send failed (msg_id=%s): %s", client_msg_id, failure)
                    error_holder[0] = str(failure)
                    event.set()  # MUST fire on BOTH paths

                d.addCallbacks(on_success, on_error)
            except Exception as exc:
                error_holder[0] = str(exc)
                event.set()

        reactor.callFromThread(do_send)

        if not event.wait(timeout=timeout):
            logger.warning("Send timed out (msg_id=%s, timeout=%.1fs)", client_msg_id, timeout)
            return None

        if error_holder[0] is not None:
            raise SendError(error_holder[0])
        return result_holder[0]

    # ── Card b761beaf A4: session order API (thin delegation) ──────────

    def _get_order_api(self) -> Any:
        """Lazily build SessionOrderApi on THIS session (self, account_id).

        All order logic lives in broker_order_state.py — this stays a
        ~10-line delegation by design. Registration failures propagate
        (fail loud, no silent naked path).
        """
        if self._order_api is None:
            from .broker_order_state import SessionOrderApi

            self._order_api = SessionOrderApi(self, self._account_id)
        return self._order_api

    def send_order(self, symbol, side, type="market", volume_lots=0.0, **kw):
        """Submit ONE order on THE session (delegates to SessionOrderApi)."""
        return self._get_order_api().send_order(symbol, side, type, volume_lots, **kw)

    def close_position(self, position_id, volume_lots, **kw):
        """Close ONE open position by id (delegates to SessionOrderApi)."""
        return self._get_order_api().close_position(position_id, volume_lots, **kw)

    def register_order_callback(self, name, cb):
        """Passthrough: on_order_filled / on_order_rejected fan-out."""
        self._get_order_api().register_order_callback(name, cb)

    def prefetch_order_catalog(self) -> bool:
        """Warm the symbol catalog at session wiring (card 787e1cae).

        Contained (SessionOrderApi.prefetch_symbol_catalog never raises);
        the lazy cold-cache self-heal remains the correctness backstop.
        """
        return self._get_order_api().prefetch_symbol_catalog()

    # ── Message routing ────────────────────────────────────────────────────

    def register_message_handler(
        self,
        payload_type: int,
        handler: Callable,
    ) -> None:
        """Register a handler for a specific payload type.

        Multiple handlers may be registered for the same payload type;
        all will be called on receipt.

        Used by ExecutionEventHandler, MarketDataFeed, etc.
        """
        self._handlers.setdefault(payload_type, []).append(handler)

    def message_counter_summary(self) -> dict[int, tuple[int, int]]:
        """{payloadType: (wire_count, handler_callback_count)} for routing triage."""
        return {
            pt: (self._wire_counts.get(pt, 0), self._handler_counts.get(pt, 0))
            for pt in sorted(set(self._wire_counts) | set(self._handler_counts))
        }

    def log_message_counters(self, context: str) -> None:
        """Permanent routing-invariant log: wire vs handler callback counts."""
        summary = self.message_counter_summary()
        logger.info("message counters (%s): %s", context, summary or "none yet")

    def _on_message(self, client: Any, message: Any) -> None:
        """Route incoming messages to registered handlers by payload type.

        This method is called by the SDK on the reactor thread.
        """
        payload_type = message.payloadType
        self._wire_counts[payload_type] = self._wire_counts.get(payload_type, 0) + 1
        handlers = self._handlers.get(payload_type, [])
        for handler in handlers:
            self._handler_counts[payload_type] = (
                self._handler_counts.get(payload_type, 0) + 1
            )
            try:
                handler(message)
            except Exception:
                logger.exception(
                    "Handler %s raised for payloadType=%d",
                    getattr(handler, "__name__", handler),
                    payload_type,
                )

    # ── Callbacks from SDK ─────────────────────────────────────────────────

    def _on_tcp_connected(self, _: Any = None) -> None:
        """Called by SDK when TCP connection is established."""
        self._tcp_connected.set()

    def _on_tcp_disconnected(self, _: Any = None, reason: Any = None) -> None:
        """Called by SDK when TCP connection is lost."""
        logger.warning("TCP disconnected: %s", reason)
        self._tcp_connected.clear()
        if self._state != SessionState.DISCONNECTED:
            self._set_state(SessionState.RECONNECTING)
        # Card 5e9afde7: kill the SDK's socket-level auto-retry loop — left
        # alive it storms ConnectionDone forever without ever re-authing
        # (the pinned-'reconnecting' reconnect-loop wedge). Deferred to the
        # next reactor iteration so the stop never re-enters the disconnect
        # callback; recovery is the owner's job (fresh session, full auth).
        client = getattr(self, "_client", None)
        if client is not None:
            reactor.callFromThread(_stop_client_retries, client)
        # Card b761beaf rin-r1 LOW-1: the drop is the observable reconnect
        # hook. Pending orders resolve INDETERMINATE (fate on the dropped
        # connection unknown, never fabricated) and the symbol cache
        # clears so wire symbolIds re-verify on the fresh connection.
        order_api = getattr(self, "_order_api", None)
        if order_api is not None:
            try:
                order_api.on_reconnect()
            except Exception:  # noqa: BLE001 — never mask the drop itself
                logger.warning(
                    "order-api reconnect cleanup failed", exc_info=True
                )

    # ── Disconnect ─────────────────────────────────────────────────────────

    def disconnect(self) -> None:
        """Cleanly disconnect from cTrader.

        Stops the SDK client service and resets state.
        """
        client = self._client
        if client is not None:
            self._client = None
            try:
                ReactorManager().ensure_running()
                # Card 5e9afde7: Twisted base stop — the SDK's override is a
                # no-op while disconnected, which wedged the retry storm.
                reactor.callFromThread(_stop_client_retries, client)
            except Exception:
                logger.debug("Error stopping client service", exc_info=True)

        self._tcp_connected.clear()
        self._set_state(SessionState.DISCONNECTED)
        logger.info("Session disconnected")

    # ── Internal helpers ───────────────────────────────────────────────────

    @staticmethod
    def _is_auth_response(response: Any, expected_type: int, stage: str) -> bool:
        """Check whether an auth response is a success.

        Auth responses have no explicit ``errorCode`` field on success.
        If ``errorCode`` is present and non-empty, auth failed.
        """
        if response is None:
            return False
        try:
            payload = Protobuf.extract(response)
        except Exception:
            logger.error("%s auth: failed to extract payload", stage)
            return False

        error_code = getattr(payload, "errorCode", None)
        if error_code:
            logger.error("%s auth rejected: errorCode=%s", stage, error_code)
            return False
        return True
