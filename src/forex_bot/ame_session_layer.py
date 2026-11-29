"""AME SessionLayer — single-session ownership (REQ AME-1).

Composes the frozen shared components WITHOUT modifying them (REQ AME-16):
CredentialStore + TokenLifecycle + TokenManager + ConnectionManager +
OpenApiSpotFeed. One AME process owns the only cTrader session for one
account (ADR-1); a second authorization is rejected by the broker
(``ALREADY_LOGGED_IN``).

Slice A verifies the MOCK path only — session gate: account ACCT_SLOT_A is
held by legacy pid 34400 and the promo-gate clean-run clock is live; the
real acquisition path (credentials -> token -> endpoint pinning -> feed
start) lands in m3 with the fail-closed exit-code contract (REQ AME-10).

Exception -> exit-code mapping (REQ AME-10, raised in m3):
- ``CredentialError`` / ``EndpointViolationError`` -> human-required (2)
- ``TransientSessionError``       -> transient, restart with backoff (3)
"""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path

from adapters.ctrader.credential_store import CredentialStore
from adapters.ctrader.environment import Environment, _infer_environment
from adapters.ctrader.execution_event_handler import ExecutionEventHandler
from adapters.ctrader.models import OrderStatus, OrderType
from adapters.ctrader.position_tracker import PositionTracker
from adapters.ctrader.token_lifecycle import TokenLifecycle, TokenRefreshError
from adapters.ctrader.token_manager import TokenManager
from core.types import TradeDirection

logger = logging.getLogger("ayumi.ame.session_layer")

#: F4: repo root derived from THIS file's location
#: (src/forex_bot/ame_session_layer.py -> parents[2]) — never the CWD.
_REPO_ROOT = Path(__file__).resolve().parents[2]

#: F6 (card 279bb0e1-6413-4d96-a4d7-3de530197b4f) hermeticity knob: when set,
#: credential + token-state paths resolve from THIS directory instead of the
#: anchored repo root, and real credentials at the anchored path CANNOT
#: shadow it. Test fixtures set this (env/monkeypatch) so no test boot can
#: reach the live .env / token_state.json regardless of which checkout root
#: the run lives in. Precedence: explicit ``root`` argument (deliberate test
#: anchor) > this knob > the anchored repo root.
CREDENTIAL_ROOT_ENV = "AME_TEST_CREDENTIAL_ROOT"

#: Placeholder token values that must never reach a session open (mirrors
#: token_manager's placeholder semantics; the frozen module is not imported
#: for its private constant).
_PLACEHOLDER_TOKENS = frozenset(
    {"", "none", "null", "todo", "changeme", "***", "new-access", "new-refresh"}
)


def resolve_credential_paths(root: Path | None = None) -> tuple[Path, Path]:
    """F4: anchor credential + token-state paths to an explicit repo root.

    Slice A resolved ``CredentialStore(".env")`` and
    ``TokenManager(token_path="data/token_state.json")`` CWD-relative, so a
    run from any other directory silently skipped the advisory token-state
    validation (and failed credential loads with a confusing path). Both
    paths now resolve from ``root`` (explicit) or the repo root derived from
    this file's location: identical on-root, correct and loud off-root.

    F6 (card 279bb0e1): when ``root`` is None, the ``AME_TEST_CREDENTIAL_ROOT``
    env knob (:data:`CREDENTIAL_ROOT_ENV`) takes precedence over the anchored
    repo root, so a real ``.env`` at the anchored path can never shadow the
    test fixture — this is what keeps ``test_main_unreadable_credentials_exit2``
    hermetic on a checkout that carries live credentials (the F6 finding: the
    engine subprocess booted demo mode and performed a REAL login to
    demo.ctraderapi.com concurrent with legacy pid 34400).
    """
    if root is not None:
        base = Path(root)
    else:
        override = os.environ.get(CREDENTIAL_ROOT_ENV)
        base = Path(override) if override else _REPO_ROOT
    return base / ".env", base / "data" / "token_state.json"


class SessionLayerError(Exception):
    """Base class for session-layer faults."""


class CredentialError(SessionLayerError):
    """Unreadable / missing / placeholder credentials — human-required (2)."""


class EndpointViolationError(SessionLayerError):
    """Endpoint/environment mismatch — human-required (2).

    E.g. a live cTrader host configured while mode is paper/demo: AME-13
    refuses any live endpoint, fail closed before any session is opened.
    """


class TransientSessionError(SessionLayerError):
    """Retryable session fault — transient (3), systemd restarts with backoff.

    Includes boot-time session-in-use / ``ALREADY_LOGGED_IN`` (council K5:
    retryable with backoff, NOT config-fatal) and network-class failures.
    """


@dataclass(frozen=True)
class SessionHandle:
    """Result of one successful session acquisition."""

    session_state: str  # "acquired" | "mock" | "paper-local"
    already_logged_in_count: int = 0
    feed: object | None = None
    connection_manager: object | None = None
    access_token: str | None = None
    token_status: dict = field(default_factory=dict)
    host: str = ""
    port: int = 0
    #: Slice E (card 3befa5e6): the composed CtraderOrderTransport for a real
    #: broker session; None on the mock / paper-local paths (no order path).
    order_transport: object | None = None


class SessionLayer:
    """Real session acquisition path (implemented in m3).

    Injectable factory seams (``store_factory`` / ``lifecycle_factory`` /
    ``feed_factory`` / ``connection_manager_factory``) exist so tests can
    exercise the fail-closed contract without any network or real
    credential IO.
    """

    def __init__(
        self,
        config,  # AMEConfig (avoids a circular import at module load)
        *,
        store_factory=None,
        lifecycle_factory=None,
        feed_factory=None,
        connection_manager_factory=None,
        root: Path | None = None,  # F4: explicit credential anchor (tests)
    ) -> None:
        self._config = config
        self._store_factory = store_factory
        self._lifecycle_factory = lifecycle_factory
        self._feed_factory = feed_factory
        self._connection_manager_factory = connection_manager_factory
        self._root = Path(root) if root is not None else None

    def acquire_session(self) -> SessionHandle:
        """Credentials -> token -> endpoint pin -> feed start (REQ AME-1/10).

        Fail-closed ordering: every human-required check (credentials,
        endpoint pin, account match) happens BEFORE any slot/hub wiring can
        observe a half-open session (REQ AME-10: no half-start).

        Fault classes:
        - ``CredentialError``            -> exit 2 (human-required)
        - ``EndpointViolationError``     -> exit 2 (AME-13 live refusal)
        - ``TransientSessionError``      -> exit 3 (systemd backoff restart)
        """
        cfg = self._config

        # -- credentials -----------------------------------------------------
        try:
            env_path, _token_state_path = resolve_credential_paths(self._root)
            store = (
                self._store_factory()
                if self._store_factory is not None
                else CredentialStore(str(env_path))
            )
            creds = store.get()
        except Exception as exc:
            raise CredentialError(f"unreadable or missing credentials: {exc}") from exc
        access_token_raw = (creds.access_token or "").strip()
        if access_token_raw.lower() in _PLACEHOLDER_TOKENS:
            raise CredentialError(
                "credentials carry a placeholder access token — human re-issue required"
            )
        if int(creds.account_id) != int(cfg.account_id):
            raise CredentialError(
                f"credential account {creds.account_id} does not match configured "
                f"account {cfg.account_id} (single-session ownership is per account)"
            )

        # -- endpoint pin (fail closed, AME-13) -------------------------------
        if cfg.mode == "demo":
            inferred = _infer_environment(cfg.host)
            if inferred is not Environment.DEMO:
                raise EndpointViolationError(
                    f"mode=demo requires a demo endpoint; host {cfg.host!r} "
                    f"classified {inferred.value} — refusing to start"
                )
        else:  # paper: local bookkeeping, no broker session — but a live
            # endpoint in the config is still a misconfiguration signal.
            if _infer_environment(cfg.host) is Environment.LIVE:
                raise EndpointViolationError(
                    f"mode=paper configured against live endpoint {cfg.host!r} "
                    "— refusing to start (AME-13)"
                )

        # -- token (proven TokenLifecycle path) --------------------------------
        try:
            lifecycle = (
                self._lifecycle_factory(store)
                if self._lifecycle_factory is not None
                else TokenLifecycle(store)
            )
            access_token = lifecycle.ensure_valid()
        except TokenRefreshError as exc:
            if getattr(exc, "retry", False):
                raise TransientSessionError(
                    f"token refresh failed (retryable): {exc}"
                ) from exc
            raise CredentialError(f"token unusable (non-retryable): {exc}") from exc
        except CredentialError:
            raise
        except Exception as exc:
            raise TransientSessionError(f"token acquisition failed: {exc}") from exc
        if not access_token:
            raise CredentialError("empty access token after credential load")

        # -- advisory token-state validation (never fatal on missing state) ----
        token_status: dict = {}
        try:
            mgr = TokenManager(token_path=_token_state_path, env_path=env_path)
            token_status = mgr.validate_on_startup(access_token)
            status_key = str(token_status.get("status", "")).lower()
            if status_key in ("placeholder", "expired"):
                raise CredentialError(
                    f"token state validation failed: {token_status}"
                )
            if status_key in ("warning", "critical"):
                logger.warning("[AME Session] token state: %s", token_status)
        except CredentialError:
            raise
        except Exception as exc:  # advisory only — lifecycle already gated
            logger.warning(
                "[AME Session] token-state advisory check skipped (token_state=%s): %s",
                _token_state_path, exc,
            )

        # -- paper mode stops here: local bookkeeping, no broker session ------
        if cfg.mode == "paper":
            logger.info(
                "[AME Session] paper-local session (no broker connection) account=%s",
                cfg.account_id,
            )
            return SessionHandle(
                session_state="paper-local",
                already_logged_in_count=0,
                access_token=access_token,
                token_status=token_status,
            )

        # -- feed construction + registration ---------------------------------
        from adapters.ctrader.connection_manager import ConnectionManager
        from adapters.ctrader.open_api_spot_feed import OpenApiSpotFeed

        already_logged_in = 0
        try:
            feed = (
                self._feed_factory(**{
                    "ctid_account_id": int(creds.account_id),
                    "client_id": creds.client_id,
                    "client_secret": creds.client_secret,
                    "access_token": access_token,
                    "refresh_token": creds.refresh_token or None,
                    "host": cfg.host,
                    "port": cfg.port,
                    "token_lifecycle": lifecycle,
                })
                if self._feed_factory is not None
                else OpenApiSpotFeed(
                    ctid_account_id=int(creds.account_id),
                    client_id=creds.client_id,
                    client_secret=creds.client_secret,
                    access_token=access_token,
                    refresh_token=creds.refresh_token or None,
                    host=cfg.host,
                    port=cfg.port,
                    token_lifecycle=lifecycle,
                )
            )
            feed.validate_wiring()
        except Exception as exc:
            # Construction/wiring faults are transient (systemd backoff restart):
            # credentials + endpoint already validated, so a human is NOT required.
            text = str(exc)
            if "ALREADY_LOGGED_IN" in text.upper():
                already_logged_in = 1
            raise TransientSessionError(
                f"feed construction failed account={cfg.account_id}: {exc}"
            ) from exc

        manager = (
            self._connection_manager_factory()
            if self._connection_manager_factory is not None
            else ConnectionManager()
        )
        manager.register("market_data", feed.state_manager)

        # -- session open (single attempt; faults are transient) ---------------
        try:
            started = feed.start(auto_subscribe=list(cfg.symbols))
        except Exception as exc:
            text = str(exc)
            if "ALREADY_LOGGED_IN" in text.upper():
                already_logged_in = 1
            # council K5: boot-time session-in-use is retryable with backoff,
            # NEVER config-fatal — systemd restarts with exponential backoff.
            raise TransientSessionError(
                f"session open failed account={cfg.account_id}: {exc}"
            ) from exc
        if not started:
            raise TransientSessionError(
                f"session open failed account={cfg.account_id}: feed.start returned False"
            )

        logger.info(
            "[AME Session] acquired account=%s mode=demo host=%s port=%d "
            "already_logged_in=%d",
            cfg.account_id, cfg.host, cfg.port, already_logged_in,
        )
        handle = SessionHandle(
            session_state="acquired",
            already_logged_in_count=already_logged_in,
            feed=feed,
            connection_manager=manager,
            access_token=access_token,
            token_status=token_status,
            host=cfg.host,
            port=cfg.port,
        )
        composed = compose_session_transport(handle)
        if composed is None:
            # Unreachable for state="acquired" + feed present — kept loud per
            # contract: a real session without an order path is a wiring fault.
            raise TransientSessionError(
                "real session acquired without an order path — transport "
                "composition returned no transport (wiring fault)"
            )
        return composed

    def shutdown(self, handle: SessionHandle) -> None:
        """Stop feed + connection manager cleanly (best-effort, idempotent)."""
        if handle.feed is not None and hasattr(handle.feed, "stop"):
            try:
                handle.feed.stop()
            except Exception as exc:  # shutdown is best-effort, never fatal
                logger.warning("[AME Session] feed stop error: %s", exc)
        if handle.connection_manager is not None and hasattr(
            handle.connection_manager, "stop"
        ):
            try:
                handle.connection_manager.stop()
            except Exception as exc:
                logger.warning("[AME Session] connection manager stop error: %s", exc)
        logger.info("[AME Session] session released")


class MockSessionLayer:
    """Offline mock backend — boot verification with zero network IO.

    Satisfies the engine's session seam without constructing any real
    cTrader component. Reports ``already_logged_in_count=0`` by contract:
    the mock never contends for the account session.
    """

    def acquire_session(self) -> SessionHandle:
        logger.info("[AME Session] mock backend acquired (no network IO)")
        return SessionHandle(session_state="mock", already_logged_in_count=0)

    def shutdown(self, handle: SessionHandle) -> None:
        logger.info("[AME Session] mock backend released (no network)")


class CtraderOrderTransport:
    """The ExecutionGateway transport seam (Slice E, card 3befa5e6).

    Composes the LIVE cTrader feed OBJECT (duck-typed — no client/manager
    module is imported; the AME-15 boundary stays inside SessionLayer/EG)
    into the ``payload -> broker response`` callable the gateway consumes.
    ``feed.send_order`` blocks internally on the broker reply (the feed's
    ``new_order`` waits on the response event) so one call yields one
    terminal ``Order``.

    Owns the order-event fan-out: the feed's fill / reject / cancel events
    are routed to the PositionTracker, the composed ExecutionEventHandler,
    and — only when a JournalBus is injected — transport-observability
    journal rows. Engine-level order attribution + journaling remains
    ExecutionGateway's job (the injected bus here is optional telemetry).
    """

    def __init__(
        self,
        *,
        feed,  # OpenApiSpotFeed (or duck-typed equivalent)
        journal_bus=None,  # optional ame_journal.JournalBus (observability)
        position_tracker=None,  # PositionTracker injection seam (tests)
        exec_handler=None,  # ExecutionEventHandler injection seam (tests)
        on_handler_filled=None,  # handler-level fill observer (OrderResult)
        on_handler_rejected=None,  # handler-level rejection observer
    ) -> None:
        self._feed = feed
        self._journal = journal_bus
        self.position_tracker = (
            position_tracker if position_tracker is not None else PositionTracker(feed)
        )
        self.execution_event_handler = (
            exec_handler
            if exec_handler is not None
            else ExecutionEventHandler(
                stats_recorder=None,
                on_filled=on_handler_filled,
                on_rejected=on_handler_rejected,
            )
        )
        # submit-time attribution, keyed by broker client order id, so later
        # events can attribute their observability rows (fallback: system).
        self._attribution: dict[str, dict] = {}
        self._attr_lock = threading.Lock()
        register = getattr(feed, "register_callback", None)
        if callable(register):
            register("on_order_filled", self._on_order_filled)
            register("on_order_rejected", self._on_order_rejected)
            register("on_order_cancelled", self._on_order_cancelled)
        else:
            # Market-data-only feed (e.g. boot-test fakes): compose without an
            # event surface; a submit through it still fails loudly at
            # send_order. A real OpenApiSpotFeed always carries the seam.
            logger.warning(
                "[AME transport] feed exposes no register_callback — "
                "order-event routing not wired (market-data-only feed?)"
            )

    # ── EG transport seam: payload -> broker terminal result ───────────────

    def __call__(self, payload: dict) -> dict:
        """Submit one market order; return the terminal broker response.

        payload keys: label, strategy_id, symbol, tf, side, volume (LOTS,
        e.g. 0.01), risk_fraction, reason, ts. The response carries
        ``order_id`` (position id when filled, else the client order id),
        ``status`` ('filled' | 'rejected' | the OrderStatus value string),
        ``filled_price`` when filled, ``reason`` when rejected.
        """
        symbol = str(payload["symbol"])
        symbol_id = self._feed.resolve_symbol_id(symbol)
        side = str(payload.get("side", "")).upper()
        direction = TradeDirection.LONG if side == "BUY" else TradeDirection.SHORT
        volume_lots = float(payload.get("volume", 0.0))
        label = str(payload.get("label", ""))
        order = self._feed.send_order(
            symbol, direction, OrderType.MARKET, volume_lots,
            comment=label[:100],  # cTrader caps comments at 100 chars
        )
        with self._attr_lock:
            self._attribution[str(getattr(order, "order_id", ""))] = {
                "strategy_id": str(payload.get("strategy_id", "")) or "system:order-transport",
                "symbol": symbol,
                "tf": int(payload.get("tf", 0) or 0),
                "label": label or "ame:order-transport",
            }
        status = getattr(order, "status", None)
        response: dict = {
            "order_id": getattr(order, "position_id", None)
            or getattr(order, "order_id", None)
        }
        if status is OrderStatus.FILLED:
            response["status"] = "filled"
            if getattr(order, "filled_price", None) is not None:
                response["filled_price"] = float(order.filled_price)
        elif status is OrderStatus.REJECTED:
            response["status"] = "rejected"
            response["reason"] = (
                getattr(order, "reason", None)
                or getattr(order, "comment", None)
                or "rejected"
            )
        else:
            # Terminal-odd state (e.g. pending after a broker-reply timeout —
            # the feed's late-fill registry keeps it correlatable).
            response["status"] = str(getattr(status, "value", status))
        return response

    # ── explicit close passthrough ──────────────────────────────────────────

    def close_position(self, position_id, *, lots: float, symbol: str) -> bool:
        """Close (fully/partially) by position id; ``lots`` float passthrough."""
        symbol_id = self._feed.resolve_symbol_id(str(symbol))
        return bool(
            self._feed.close_position(position_id, float(lots), symbol_id=symbol_id)
        )

    # ── order-event fan-out (feed callbacks) ────────────────────────────────

    def _attribution_for(self, order) -> dict:
        with self._attr_lock:
            attr = self._attribution.get(str(getattr(order, "order_id", "")))
        if attr is not None:
            return attr
        return {
            "strategy_id": "system:order-transport",
            "symbol": str(getattr(order, "symbol", "(unknown)")),
            "tf": 0,
            "label": "ame:order-transport",
        }

    def _on_order_filled(self, order, message) -> None:
        """Route a broker fill: position tracker + observability row + handler."""
        position_id = getattr(order, "position_id", None)
        if position_id is not None:
            try:
                self.position_tracker.on_position_opened(
                    position_id=int(position_id),
                    symbol=str(order.symbol),
                    direction=str(getattr(order.direction, "value", order.direction)),
                    volume=float(order.volume),
                    entry_price=float(
                        order.filled_price
                        if getattr(order, "filled_price", None) is not None
                        else (getattr(order, "price", None) or 0.0)
                    ),
                    sl=getattr(order, "stop_loss", None),
                    tp=getattr(order, "take_profit", None),
                )
            except Exception as exc:  # observability routing never blocks the order path
                logger.error("[AME transport] position-tracker routing failed: %s", exc)
        if self._journal is not None:
            attr = self._attribution_for(order)
            try:
                # open_position=False: ExecutionGateway's submit row already
                # claims the position — a second True row would double-count
                # the AME-15 reconciliation denominator.
                self._journal.journal_order(
                    strategy_id=attr["strategy_id"], symbol=attr["symbol"],
                    tf=attr["tf"], reason="broker fill confirmed",
                    label=attr["label"], order_ref=str(position_id or order.order_id),
                    open_position=False,
                    detail={
                        "event": "on_order_filled",
                        "filled_price": getattr(order, "filled_price", None),
                        "volume": getattr(order, "volume", None),
                    },
                )
            except Exception as exc:
                logger.error("[AME transport] fill journal row failed: %s", exc)
        self._route_to_handler(message)

    def _on_order_rejected(self, order, message, reason=None) -> None:
        self._journal_rejection_row(order, reason, gate="broker_rejection",
                                    kind="broker_rejection")
        self._route_to_handler(message)

    def _on_order_cancelled(self, order, message) -> None:
        self._journal_rejection_row(
            order, getattr(order, "reason", None) or "order_cancelled",
            gate="broker_cancelled", kind="broker_cancellation",
        )
        self._route_to_handler(message)

    def _journal_rejection_row(self, order, reason, *, gate: str, kind: str) -> None:
        if self._journal is None:
            return
        attr = self._attribution_for(order)
        try:
            self._journal.journal_rejection(
                strategy_id=attr["strategy_id"], symbol=attr["symbol"],
                tf=attr["tf"], reason=str(reason or getattr(order, "reason", None)
                                          or kind),
                gate=gate, kind=kind,
                detail={"order_id": str(getattr(order, "order_id", ""))},
            )
        except Exception as exc:
            logger.error("[AME transport] %s journal row failed: %s", kind, exc)

    def _route_to_handler(self, message) -> None:
        if message is None:
            return
        try:
            self.execution_event_handler.route(message)
        except Exception as exc:  # handler routing is observability, never fatal
            logger.error("[AME transport] execution-event routing failed: %s", exc)


def compose_session_transport(
    handle: SessionHandle, *, journal_bus=None
) -> SessionHandle | None:
    """Compose + attach the CtraderOrderTransport for a REAL acquired session.

    Slice E composition seam (card 3befa5e6; ADR-1 one process / one
    session): composes ``CtraderOrderTransport(feed=handle.feed,
    journal_bus=journal_bus)``, attaches it to the handle (frozen dataclass —
    returns the ``replace``d handle) and registers it as the process-wide
    ExecutionGateway transport source.

    Non-broker handles (mock / paper-local: no feed) compose nothing and
    register NOTHING — returns None. A real acquired session that cannot
    compose is a wiring fault: raises :class:`TransientSessionError` loud.
    """
    if handle.session_state != "acquired" or handle.feed is None:
        logger.info(
            "[AME Session] no order transport composed (state=%s, feed=%s)",
            handle.session_state, "present" if handle.feed is not None else "none",
        )
        return None
    import ame_execution_gateway as aegw  # lazy: avoids the import cycle

    try:
        transport = CtraderOrderTransport(feed=handle.feed, journal_bus=journal_bus)
    except Exception as exc:
        raise TransientSessionError(
            f"order transport composition failed on a real session: {exc}"
        ) from exc
    handle = replace(handle, order_transport=transport)
    aegw.register_transport_source(lambda: handle.order_transport)
    logger.info("[AME Session] order transport composed + registered (Slice E)")
    return handle


def build_session_layer(config, *, mock: bool = False):
    """Wire the session layer for a boot: mock backend or real acquisition.

    ``mock=True`` is the ONLY legal path while legacy pid 34400 holds the
    account ACCT_SLOT_A cTrader session (session gate, card d758a7e0).
    """
    return MockSessionLayer() if mock else SessionLayer(config)


