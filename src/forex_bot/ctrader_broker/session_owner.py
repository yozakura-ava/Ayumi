"""Broker session owner — composition root and connection lifecycle.

Composes the C-series adapter stack (CB1 card notes: "broker composes YOUR
modules"):

* :class:`adapters.ctrader.credential_store.CredentialStore` — canonical
  ``.env`` store (RULE #2). The broker is its ONLY process reader; token
  writes flow TokenLifecycle → ``CredentialStore.update_tokens`` ONLY.
* :class:`adapters.ctrader.token_lifecycle.TokenLifecycle` — the 30d-TTL /
  <5d-buffer refresh pattern. The broker drives ``ensure_valid()`` from its
  own event loop on a 5-minute cadence instead of arming TokenLifecycle's
  internal timer thread, keeping all supervision single-threaded (design
  note: explicit event loop, no per-client threads).
* session factory (production: :class:`adapters.ctrader.session.cTraderSession`)
* :class:`adapters.ctrader.connection_manager.ConnectionManager` +
  :class:`adapters.ctrader.reconnect_strategy.ReconnectStrategy` — backoff
  decisions (transient → capped-jitter retry; auth/system → loud exit 2) and
  the registered-market-client single-session invariant.

Reconnect contract (AC-5): a drop is detected by the watch job, the error is
classified via ``ConnectionManager._exception_to_error_code``, and
``ReconnectStrategy.decide`` routes it: TIER_1/2 → retry after decorrelated
jitter (reset on success); NO_RETRY/HALT → ``halt_cb`` → process exit 2
(systemd ``RestartPreventExitStatus=2`` keeps the unit down for a human).
"""

from __future__ import annotations

import logging
import math
import os
import queue
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable

from adapters.ctrader.account_state import (
    BalanceQueryError,
    OrdersQueryError,
    PositionsQueryError,
    get_balance,
    get_pending_orders,
)
from adapters.ctrader.broker_order_state import SessionOrderApi
from adapters.ctrader.connection_manager import ConnectionManager
from adapters.ctrader.connection_state import ConnectionState, ConnectionStateManager
from adapters.ctrader.error_classifier import ErrorTier
from adapters.ctrader.reconnect_strategy import ReconnectAction, ReconnectStrategy
from ctrader_broker.config import BrokerConfig
from ctrader_broker.errors import BrokerBadRequestError, BrokerNotConnectedError, BrokerUnavailableError

logger = logging.getLogger("ayumi.broker.owner")

#: Legal connection-state chain from CONNECTING to fully authenticated
#: (matches the ConnectionStateManager transition table).
_CONNECT_OK_CHAIN = (
    ConnectionState.CONNECTED,
    ConnectionState.APP_AUTHENTICATING,
    ConnectionState.ACCT_AUTHENTICATING,
    ConnectionState.AUTHENTICATED,
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


#: Account-query default budget — mirrors ``positions_timeout_s`` (8.0s);
#: BrokerConfig has no account-specific field and config.py is outside the
#: card 165cc82f manifest, so the default lives here.
_DEFAULT_ACCOUNT_TIMEOUT_S = 8.0

#: CB3-lite (card 4347c1e3): legal fetch-trendbars timeframes — mirrors
#: adapters.ctrader.open_api_client.PERIOD_MAP, kept local so the broker
#: owner never imports the OpenAPI SDK at module load.
_TRENDBARS_PERIODS = ("M1", "M5", "M15", "M30", "H1", "H4", "D1", "W1")

#: Minimum gap between two "positions push skipped" warnings (card 6b0887e3).
#: A full query lane skips every push tick (5 s by default), so one line per
#: outage stretch shows the skip without flooding the journal.
_POSITIONS_PUSH_SKIP_WARN_INTERVAL_S = 60.0


class _Timer:
    """One scheduled job on the supervisor loop."""

    __slots__ = ("name", "next_due", "interval_s", "fn")

    def __init__(
        self,
        name: str,
        next_due: float,
        fn: Callable[[], None],
        interval_s: float | None = None,
    ) -> None:
        self.name = name
        self.next_due = next_due
        self.fn = fn
        self.interval_s = interval_s


class BrokerSessionOwner:
    """Owns THE cTrader session; exposes status/health/positions snapshots.

    Threading: every public method runs on the supervisor thread that drives
    :meth:`fire_due` / :meth:`next_deadline` — no internal locks are needed
    (the adapter stack's own threads — Twisted reactor, session events —
    communicate through thread-safe adapter APIs only).
    """

    def __init__(
        self,
        config: BrokerConfig,
        *,
        session_factory: Callable[[], Any],
        credential_store: Any,
        token_lifecycle: Any,
        connection_manager: ConnectionManager | None = None,
        strategy: ReconnectStrategy | None = None,
        positions_fn: Callable[..., list] | None = None,
        balance_fn: Callable[..., Any] | None = None,
        # Card a87d5bc6: pending-orders read seam — same injected-fn
        # pattern as positions_fn/balance_fn. Default wiring is the
        # in-module get_pending_orders so production composition needs
        # no service.py change for the fn itself.
        orders_fn: Callable[..., list] | None = None,
        account_id: int | None = None,
        halt_cb: Callable[[int], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        hub: Any = None,
        order_submit_fn: Callable[[Any, int, dict], dict] | None = None,
        amend_fn: Callable[..., dict] | None = None,
        app_auth_fn: Callable[[Any], dict] | None = None,
        feed_source: Any = None,
        trendbars_fn: Callable[..., list] | None = None,
        # Card 21f19906: injected deals-history seam — same pattern as
        # trendbars_fn. Called as deals_fn(session, from_ms, to_ms,
        # max_rows=n) → list of wire-shape deal dicts (JSON-safe); asks
        # for one MORE than the page size so len-based has_more works
        # alongside the provider flag. Unwired → E_NOT_CONNECTED config
        # error (transient).
        deals_fn: Callable[..., list] | None = None,
        role: str = "primary",
    ) -> None:
        if role not in ("primary", "secondary"):
            raise ValueError(
                f"account role must be 'primary' or 'secondary', got {role!r}"
            )
        self._role = role
        self._config = config
        self._clock = clock
        self._session: Any = None
        self._session_factory = session_factory
        self._store = credential_store
        self._lifecycle = token_lifecycle
        self._positions_fn = positions_fn
        self._balance_fn = balance_fn
        self._orders_fn = orders_fn
        self._halt_cb = halt_cb
        self._hub = hub
        self._order_submit_fn = order_submit_fn
        # Card 51f6e373 (D2): injected amend seam (testable); unwired → the
        # in-module SessionOrderApi default below (same posture as the
        # account path's get_balance default).
        self._amend_fn = amend_fn
        self._default_order_api: Any | None = None
        self._app_auth_fn = app_auth_fn
        self._feed_source = feed_source
        # CB3-lite (card 4347c1e3): injected trendbars seam — same pattern as
        # positions_fn. Unwired → E_NOT_CONNECTED config error (transient).
        self._trendbars_fn = trendbars_fn
        self._deals_fn = deals_fn
        self._account_id = account_id if account_id is not None else getattr(
            credential_store.get(), "account_id", 0
        )

        self._manager = connection_manager or ConnectionManager()
        self._conn_state = ConnectionStateManager("broker-market")
        self._manager.register("market_data", self._conn_state)
        self._strategy = strategy or ReconnectStrategy(
            base_sleep=config.reconnect_base_s,
            cap_sleep=config.reconnect_cap_s,
            max_attempts=config.reconnect_max_attempts,
        )

        # Lifecycle bookkeeping
        self._started_at: datetime = _utcnow()
        self._connected_since: datetime | None = None
        self._was_operational = False
        self._attempt = 0
        self._last_error_code: str | None = None
        self._last_error: str | None = None
        self._last_drop_at: datetime | None = None
        self._last_backoff_s: float | None = None
        self._last_refresh_at: datetime | None = None
        self._refresh_count = 0
        self._refresh_failures = 0
        self._positions_read_failures = 0
        # Card a87d5bc6: pending-orders read failure counter (same
        # reset-on-success pattern; not part of the health aggregate —
        # orders is a pull-only surface).
        self._orders_read_failures = 0
        self._timers: list[_Timer] = []
        self._stop_requested = False
        # Card adeb77e3 (M3): SECONDARY permanent-halt state — loud, NON-fatal
        # (the process keeps serving other accounts). PRIMARY halts stay
        # fatal via halt_cb (exit 2) exactly as before.
        self._halted = False
        self._halted_reason: str | None = None
        self._recent_drops: deque[dict] = deque(maxlen=20)
        # Injected by service.py for the status payload (ipc server stats).
        self.ipc_stats_cb: Callable[[], dict] = lambda: {}
        self.lifecycle_gate_cb: Callable[..., Any] | None = None
        # Timer-triggered positions reads are dispatched by the IPC query lane;
        # the supervisor only schedules work and drains the resulting event.
        self.positions_push_dispatch_cb: Callable[["BrokerSessionOwner"], bool] | None = None
        # Monotonic time of the last lane-full push-skip warning (rate-limited).
        self._positions_push_skip_warned_at: float = float("-inf")
        self._order_api_lock = threading.Lock()
        self._amend_inflight: set[int] = set()
        self._amend_inflight_lock = threading.Lock()
        # CB2 r2 (rin M3): adapter-thread event emitters NEVER touch the hub
        # or the IPC selector cross-thread. emit_* enqueue zero-arg closures
        # here; the supervisor loop drains them via drain_events() so ALL
        # outbox/selector mutation stays on the loop thread (selectors is
        # not thread-safe; a concurrent register/unregister can strand
        # outbox frames or drop healthy clients).
        self._event_queue: "queue.Queue[Callable[[], None]]" = queue.Queue()

    # ── Lifecycle ──────────────────────────────────────────────────────────

    def start(self) -> None:
        """Schedule the initial connect + periodic jobs."""
        now = self._clock()
        self._schedule(_Timer("connect", now, self._connect_job))
        self._schedule(_Timer(
            "watch", now + self._config.watch_interval_s, self._watch_job,
            interval_s=self._config.watch_interval_s))
        self._schedule(_Timer(
            "token", now + self._config.token_check_interval_s, self._token_job,
            interval_s=self._config.token_check_interval_s))
        # CB2 (card d7776922): positions streaming — push snapshots to
        # "positions" subscribers on a fixed cadence while anyone listens.
        self._schedule(_Timer(
            "positions-push", now + self._config.positions_push_interval_s,
            self._positions_push_job, interval_s=self._config.positions_push_interval_s))
        self._wire_feed_source()
        logger.info(
            "Broker owner started (role=%s account=%d host=%s:%d)",
            self._role, self._account_id, self._config.host, self._config.port,
        )

    def fire_due(self) -> None:
        """Run every job whose deadline has passed (supervisor thread).

        A permanently-halted owner runs NO jobs (card adeb77e3 M3: its
        reconnects/token checks stop; snapshots keep serving).
        """
        if self._halted:
            return
        now = self._clock()
        due = [t for t in self._timers if t.next_due <= now]
        for timer in due:
            if timer.interval_s is None:
                self._timers.remove(timer)
            else:
                timer.next_due = now + timer.interval_s
            try:
                if self.lifecycle_gate_cb is not None and timer.name in {"connect", "watch"}:
                    transition = self.lifecycle_gate_cb(try_only=True)
                    if transition is None:
                        # Never wait on the supervisor thread. A short retry
                        # bounds deferral to 100ms once pooled work is idle.
                        timer.next_due = now + 0.1
                        continue
                    with transition:
                        timer.fn()
                else:
                    timer.fn()
            except Exception:  # noqa: BLE001 — a job failure must not kill the loop
                logger.exception("supervisor job %s raised", timer.name)

    def next_deadline(self) -> float | None:
        """Earliest pending timer deadline (monotonic), or None."""
        if not self._timers:
            return None
        return min(t.next_due for t in self._timers)

    def request_shutdown(self) -> None:
        self._stop_requested = True

    @property
    def stop_requested(self) -> bool:
        return self._stop_requested

    # ── Supervisor jobs ────────────────────────────────────────────────────

    def _connect_job(self) -> None:
        """Attempt (re)connect; route failure through ReconnectStrategy."""
        if self._halted:
            return
        if self._session is not None and self._session.is_operational:
            return
        logger.info("Connect attempt #%d", self._attempt + 1)
        self._conn_begin_connect()
        if self._session is None:
            self._session = self._session_factory()
            try:
                self._manager.register_market_client(self._session, owner="ctrader-broker")
            except Exception as exc:
                # AC-2 in-process: a second market-client registration inside
                # the broker refuses LOUD (single-connection invariant).
                logger.critical("Second market-client registration refused: %s", exc)
                self._halt(2)
                return
        error_code: str | None = None
        error_text: str | None = None
        try:
            ok = bool(self._session.connect())
            if not ok:
                # cTraderSession.connect returns False on TCP-level timeout.
                error_code, error_text = "REQUEST_TIMEOUT", "session.connect() returned False"
        except Exception as exc:  # noqa: BLE001 — classified below, then retried/halted
            ok = False
            error_text = f"{type(exc).__name__}: {exc}"
            error_code = ConnectionManager._exception_to_error_code(exc)

        if ok:
            self._attempt = 0
            self._strategy.reset()
            self._last_error = None
            self._last_error_code = None
            self._last_backoff_s = None
            self._connected_since = _utcnow()
            self._was_operational = True
            self._conn_drive_chain(_CONNECT_OK_CHAIN, reason="connect ok")
            self._manager.record_auth_success()
            logger.info(
                "Session CONNECTED (account=%d) — broker owns THE cTrader session",
                self._account_id,
            )
            self._attach_feed_source()
            return

        self._attempt += 1
        self._last_error = error_text
        self._last_error_code = error_code
        self._conn_state.transition_to(ConnectionState.FAILED, reason=error_code or "connect failed")
        self._manager.observe_error(self._tier_of(error_code))
        decision = self._strategy.decide(error_code or "UNKNOWN", attempt=self._attempt)
        logger.warning(
            "Connect attempt #%d failed (%s: %s) → %s",
            self._attempt, error_code, error_text, decision.reason,
        )
        if decision.action in (ReconnectAction.NO_RETRY, ReconnectAction.HALT):
            # Loud halt (AC-2/AC-3 spirit): auth/system failures must page a
            # human, never loop silently. systemd keeps exit-2 units down.
            logger.critical(
                "Reconnect decision %s — permanent halt (%s account %d)",
                decision.reason, self._role, self._account_id,
            )
            self._halt(2, reason=f"connect: {decision.reason}")
            return
        self._last_backoff_s = decision.sleep_seconds
        self._schedule_next_connect(decision.sleep_seconds)

    def _attach_feed_source(self) -> None:
        """Wire the feed source onto the freshly connected session (49ede470).

        Called on EVERY successful connect (drop → fresh session object →
        re-attach). Failure is loud but contained: the connect path stays
        healthy, the writer's attach-stall guard remains the backstop.

        Card b761beaf A4: the session's ORDER callbacks (fill/reject) are
        wired onto the hub fan-out here too — independent of feed-source
        attach success (guarded; one INFO line when wired).
        """
        # Card b761beaf A4: SessionOrderApi callback fan-out → emit_* → hub.
        # Session without the capability (no register_order_callback) is
        # fine (older session objects); a RAISING registration is logged
        # loud but never kills the connect path.
        reg = getattr(self._session, "register_order_callback", None)
        if callable(reg):
            try:
                reg("on_order_filled", self.emit_order_filled)
                reg("on_order_rejected", self.emit_order_rejected)
                logger.info("session order callbacks wired: fill/reject → order fanout")
            except Exception:  # noqa: BLE001 — contained, connect path must live
                logger.exception("register_order_callback wiring raised (loud, contained)")
        # Card 787e1cae: warm the symbol catalog on EVERY successful
        # connect (startup AND post-reconnect re-attach) so the first
        # order after a restart never pays the SymbolsList+SymbolById
        # round-trips inside the synchronous send-order dispatch.
        # Contained: prefetch never raises; a failed warm is loud and
        # leaves the lazy self-heal paths as the correctness backstop.
        warm = getattr(self._session, "prefetch_order_catalog", None)
        if callable(warm):
            warm_begin = time.monotonic()
            try:
                warmed = bool(warm())
            except Exception:  # noqa: BLE001 — older session objects
                logger.exception("prefetch_order_catalog raised (loud, contained)")
                warmed = False
            logger.info(
                "catalog prefetch %s in %.3fs (card 787e1cae)",
                "ok" if warmed else "FAILED (cold self-heal backstops)",
                time.monotonic() - warm_begin,
            )
        fs = self._feed_source
        attach = getattr(fs, "attach", None)
        if not callable(attach):
            return
        try:
            ok = bool(attach(self._session, self._account_id))
        except Exception:  # noqa: BLE001 — never kill the connect path
            logger.exception("feed source attach raised (loud, contained)")
            return
        if not ok:
            logger.error(
                "feed source attach failed — no bar/tick fanout until reconnect (loud)"
            )

    def _watch_job(self) -> None:
        """Detect silent drops between connect attempts (AC-5 trigger)."""
        if self._halted:
            return
        session = self._session
        if session is None:
            return
        operational = bool(session.is_operational)
        if operational:
            if not self._was_operational and self._connected_since is None:
                # Reconnected without passing through _connect_job (edge).
                self._was_operational = True
                self._connected_since = _utcnow()
            return
        if self._was_operational:
            # LIVE → DROPPED: record the drop and let the strategy decide.
            now = _utcnow()
            self._was_operational = False
            self._connected_since = None
            self._last_drop_at = now
            self._attempt += 1
            reason = str(getattr(session.state, "value", session.state))
            self._recent_drops.append({"at": _iso(now), "reason": reason})
            self._last_error_code = "CONNECTION_LOST"
            self._last_error = f"session state dropped to {reason}"
            self._conn_state.transition_to(ConnectionState.RECONNECTING, reason=f"drop:{reason}")
            self._manager.handle_disconnect("market_data")
            self._manager.observe_error(ErrorTier.TIER_1_TRANSIENT)
            decision = self._strategy.decide("CONNECTION_LOST", attempt=self._attempt)
            logger.warning(
                "Network drop detected (session → %s); reconnect attempt #%d in %.1fs (%s)",
                reason, self._attempt, decision.sleep_seconds, decision.reason,
            )
            if decision.action in (ReconnectAction.NO_RETRY, ReconnectAction.HALT):
                self._halt(2, reason=f"drop: {decision.reason}")
                return
            self._last_backoff_s = decision.sleep_seconds
            # Drop the dead session object; the next connect builds a fresh one.
            # Card 5e9afde7: STOP the orphaned session's client BEFORE dropping
            # the reference — an orphan keeps its Twisted ClientService retry
            # loop alive forever (the 2026-12-05 19:14Z ConnectionDone storm
            # that pinned state at 'reconnecting' for ~10h). disconnect() is
            # bounded and contained; recovery always proceeds.
            old_session = self._session
            self._session = None
            if old_session is not None:
                try:
                    old_session.disconnect()
                except Exception:  # noqa: BLE001 — recovery must proceed
                    logger.warning(
                        "orphaned-session disconnect failed (contained)",
                        exc_info=True,
                    )
            self._manager.unregister_market_client()
            self._schedule_next_connect(decision.sleep_seconds)

    def _token_job(self) -> None:
        """Proactive token refresh via TokenLifecycle (30d TTL, <5d buffer).

        AC-4: a refresh writes ONLY through the account's own CredentialStore
        (``update_tokens`` inside TokenLifecycle). Nothing else in the
        broker touches credential material.
        """
        if self._halted:
            return
        try:
            before = self._store.get()
            token = self._lifecycle.ensure_valid()
            after = self._store.get()
            self._refresh_failures = 0
            if after.access_token != before.access_token or after.expires_at != before.expires_at:
                self._refresh_count += 1
                self._last_refresh_at = _utcnow()
                logger.info(
                    "Token refreshed via CredentialStore; new expires_at=%s",
                    _iso(after.expires_at),
                )
            else:
                logger.debug("Token check: still valid (no refresh needed)")
        except Exception as exc:  # noqa: BLE001
            self._refresh_failures += 1
            retryable = bool(getattr(exc, "retry", False))
            logger.error(
                "Token refresh failed (%s, retryable=%s) failure #%d",
                exc, retryable, self._refresh_failures,
            )
            if not retryable or self._refresh_failures >= 5:
                # Permanent OAuth failure (invalid grant) or a sustained
                # outage: halt loud, keep the unit down for a human.
                self._halt(
                    2,
                    reason=(
                        f"sustained token refresh failure "
                        f"({type(exc).__name__} x{self._refresh_failures})"
                    ),
                )

    # ── Snapshots (IPC handlers) ────────────────────────────────────────────

    def status_snapshot(self) -> dict:
        """AC-1 payload: connected flag + token TTL, plus reconnect state.

        Card adeb77e3 additive fields: ``role``, ``halted``,
        ``halted_reason`` — per-account identity for the aggregate
        ``status.accounts`` map. Legacy keys are unchanged.
        """
        lifecycle = self._lifecycle
        expires_at = getattr(lifecycle, "expires_at", None)
        ttl_s = None
        if expires_at is not None:
            ttl_s = max(0.0, (expires_at - _utcnow()).total_seconds())
        next_retry_in = None
        if self._last_backoff_s is not None and not self.connected:
            next_retry_in = max(0.0, self._last_backoff_s)
        return {
            "v": 1,
            "broker": "ctrader-broker",
            "pid": os.getpid(),
            "connected": self.connected,
            "session_state": self._session_state_str(),
            "account_id": self._account_id,
            "role": self._role,
            "halted": self._halted,
            "halted_reason": self._halted_reason,
            "host": self._config.host,
            "port": self._config.port,
            "started_at": _iso(self._started_at),
            "uptime_s": (_utcnow() - self._started_at).total_seconds(),
            "token": {
                "expires_at": _iso(expires_at),
                "ttl_s": ttl_s,
                "last_refresh_at": _iso(self._last_refresh_at),
                "refresh_count": self._refresh_count,
                "consecutive_refresh_failures": self._refresh_failures,
            },
            "reconnect": {
                "attempt": self._attempt,
                "last_error_code": self._last_error_code,
                "last_error": self._last_error,
                "last_drop_at": _iso(self._last_drop_at),
                "next_retry_in_s": next_retry_in,
                "last_backoff_s": self._last_backoff_s,
                "recent_drops": list(self._recent_drops),
            },
            "ipc": self.ipc_stats_cb(),
            # CB2: live feed subscribers (hub-tracked; excludes this very
            # status requester, unlike ipc.clients_connected).
            "feed": {
                "subscribers": self._hub.subscriber_count() if self._hub else 0,
                "bar_tick_subscribers": self._hub.subscriber_count("bar") if self._hub else 0,
                "pending_order_routes": self._hub.pending_order_routes() if self._hub else 0,
            },
        }

    def health_snapshot(self) -> dict:
        """Composite health: session + token + ownership + manager view.

        Card adeb77e3: a permanently-halted account is UNHEALTHY (checks
        carry the additive ``halted`` flag); legacy check keys unchanged.
        """
        session_ok = self.connected
        expires_at = getattr(self._lifecycle, "expires_at", None)
        token_ok = expires_at is None or expires_at > _utcnow()
        return {
            "healthy": session_ok and token_ok and not self._halted,
            "checks": {
                "session": session_ok,
                "token": token_ok,
                "ownership": True,  # we cannot be running without the lock
                "halted": not self._halted,
                "positions_reconcile": {
                    "consecutive_failures": self._positions_read_failures,
                    "interval_s": self._config.positions_push_interval_s,
                    "line": (
                        f"position reconcile consecutive failures="
                        f"{self._positions_read_failures} cadence="
                        f"{self._config.positions_push_interval_s:.1f}s push + on-demand"
                    ),
                },
            },
            "account_id": self._account_id,
            "role": self._role,
            "halted": self._halted,
            "halted_reason": self._halted_reason,
            "session_state": self._session_state_str(),
            "connection_manager": {
                "market_data": self._conn_state.state.value,
                "fully_operational": self._manager.is_fully_operational,
            },
            "uptime_s": (_utcnow() - self._started_at).total_seconds(),
            "pid": os.getpid(),
        }

    def positions_snapshot(self, *, timeout: float | None = None) -> dict:
        """Live open positions via the adapter reconcile path.

        Fail-closed: a non-operational session raises BrokerNotConnectedError
        — the IPC layer turns that into an ``E_NOT_CONNECTED`` envelope, and
        NO stale or fabricated snapshot is ever served.
        """
        if not self.connected or self._session is None:
            raise BrokerNotConnectedError(
                "session not operational — no positions served (fail-closed)"
            )
        if self._positions_fn is None:
            raise BrokerNotConnectedError("positions query not wired (CB1 config error)")
        timeout_s = timeout if timeout is not None else self._config.positions_timeout_s
        try:
            rows = self._positions_fn(self._session, self._account_id, timeout=timeout_s)
        except PositionsQueryError as exc:
            self._positions_read_failures += 1
            raise BrokerNotConnectedError(
                f"positions query UNKNOWN for account={self._account_id}: {exc}"
            ) from exc
        self._positions_read_failures = 0
        return {"count": len(rows), "positions": [self._position_to_dict(r) for r in rows]}

    def account_snapshot(self, *, timeout: float | None = None) -> dict:
        """Live trader snapshot via the adapter balance path (card 165cc82f).

        Calls the EXISTING ``adapters/ctrader/account_state.get_balance``
        (``ProtoOATraderReq`` → ``ProtoOATraderRes``) on THE owned session —
        the same injected-fn seam as ``positions_fn``; the default wiring is
        in-module so production composition needs no service.py change.

        Fail-closed: a non-operational session raises
        :class:`BrokerNotConnectedError` (wire ``E_NOT_CONNECTED``, transient)
        — never a stale or fabricated snapshot. A wire-level query failure
        (:class:`BalanceQueryError`) is transient under the same contract and
        re-raised in that class; a query that answered with NO balance
        (timeout → ``None``) is reported honestly as ``balance: None``.

        Payload: ``{account_id, balance, currency, session_state, as_of}`` —
        ``currency`` is not carried on the get_balance path and stays ``None``
        (never fabricated).
        """
        if not self.connected or self._session is None:
            raise BrokerNotConnectedError(
                "session not operational — no account snapshot served (fail-closed)"
            )
        balance_fn = self._balance_fn if self._balance_fn is not None else get_balance
        timeout_s = timeout if timeout is not None else _DEFAULT_ACCOUNT_TIMEOUT_S
        try:
            balance = balance_fn(self._session, self._account_id, timeout=timeout_s)
        except BalanceQueryError as exc:
            raise BrokerNotConnectedError(f"account query failed: {exc}") from exc
        return {
            "account_id": int(self._account_id),
            "balance": float(balance) if balance is not None else None,
            "currency": None,  # not on the get_balance wire path — never fabricated
            "session_state": self._session_state_str(),
            "as_of": _iso(_utcnow()),
        }

    def orders_snapshot(self, *, timeout: float | None = None) -> dict:
        """Live pending orders via the adapter reconcile path (a87d5bc6 r3).

        Calls ``get_pending_orders`` (``ProtoOAReconcileReq`` →
        ``ProtoOAReconcileRes`` — the same round trip the positions read
        uses; the reply's ``order`` list is the only wire source of
        resting orders) on THE owned session through the injected
        ``orders_fn`` seam. READ-ONLY: one reconcile request and the
        symbol-name catalog reads; no order or amend request can be
        built on this path.

        Fail-closed: a non-operational session raises
        :class:`BrokerNotConnectedError` — never a stale list, never an
        empty list in place of an unknown one (a wire-level query
        failure is UNKNOWN and re-raised as E_NOT_CONNECTED, rule 31).
        An honest empty response yields ``count: 0`` with ``orders: []``.
        """
        if not self.connected or self._session is None:
            raise BrokerNotConnectedError(
                "session not operational — no orders served (fail-closed)"
            )
        orders_fn = self._orders_fn if self._orders_fn is not None else get_pending_orders
        timeout_s = timeout if timeout is not None else _DEFAULT_ACCOUNT_TIMEOUT_S
        try:
            rows = orders_fn(self._session, self._account_id, timeout=timeout_s)
        except OrdersQueryError as exc:
            self._orders_read_failures += 1
            raise BrokerNotConnectedError(
                f"orders query UNKNOWN for account={self._account_id}: {exc}"
            ) from exc
        self._orders_read_failures = 0
        return {
            "account_id": int(self._account_id),
            "count": len(rows),
            "orders": [self._order_to_dict(r) for r in rows],
        }

    def build_dispatcher(self) -> Callable[[str, dict, int], dict]:
        """Method table for the IPC server (CB1 + CB2 surface).

        CB2 dispatchers receive the caller's IPC ``client_id`` so
        ``subscribe-feed`` / ``send-order`` can be attributed per
        connection (feed fanout and fill/reject routing).
        """

        def dispatch(method: str, params: dict, client_id: int = 0) -> dict:
            if method == "status":
                return self.status_snapshot()
            if method == "health":
                return self.health_snapshot()
            if method == "positions":
                return self.positions_snapshot(timeout=params.get("timeout"))
            if method == "account":
                return self.account_snapshot(timeout=params.get("timeout"))
            if method == "orders":
                return self.orders_snapshot(timeout=params.get("timeout"))
            if method == "ping":
                return {"pong": True, "connected": self.connected}
            # ── CB2 surface (card d7776922) ──
            if method == "subscribe-feed":
                return self.subscribe_feed(params, client_id)
            if method == "unsubscribe-feed":
                return self.unsubscribe_feed(client_id)
            if method == "send-order":
                return self.submit_order(params, client_id)
            if method == "amend-position":
                return self.amend_position(params)
            if method == "auth-check":
                return self.auth_check()
            # ── CB3-lite surface (card 4347c1e3) ──
            if method == "fetch-trendbars":
                return self.fetch_trendbars(params)
            # ── Deals-history surface (card 21f19906) ──
            if method == "deals-history":
                return self.deals_history(params)
            raise BrokerNotConnectedError(f"unhandled method {method}")  # unreachable

        return dispatch

    # ── CB2: feed subscription / order routing / auth-check ────────────────

    def subscribe_feed(self, params: dict, client_id: int) -> dict:
        """subscribe-feed: per-client bar/tick/positions/order subscriptions.

        Request-SHAPE errors (unknown channel, bad symbols, unsupported
        symbol) raise :class:`BrokerBadRequestError` → wire ``E_BAD_REQUEST``
        (fix-your-request; config-shaped, consumer exits 2).
        Session-STATE errors (session not operational) raise
        :class:`BrokerNotConnectedError` → ``E_NOT_CONNECTED`` (transient;
        retry later). Consumers MUST be able to distinguish the two
        (CB2 r2, rin M1).

        Requires an operational session at subscribe time (fail-closed: a
        subscription against a dead session would produce a silent zombie).
        Clients re-subscribe after a broker restart — that is the designed
        AC-5 recovery path.

        Symbol-attach verification (card 003367a8 semantics, restored CB2
        r2 — rin M2): when a feed source is wired, every requested symbol
        must be present in its live subscription set. An unsupported or
        unverifiable symbol refuses the subscription LOUDLY — never a
        silent zero-bar stream. With no feed source wired (CB2 production
        composition until CB3) verification is impossible, so the writer's
        attach-stall guard is the backstop (see runbook).
        """
        if self._hub is None:
            raise BrokerNotConnectedError("feed hub not wired (config error)")
        channels = params.get("channels")
        if not isinstance(channels, list) or not channels:
            raise BrokerBadRequestError(
                "subscribe-feed requires channels: [bar|tick|positions|order]"
            )
        from ctrader_broker import protocol as _p
        for ch in channels:
            if ch not in _p.FEED_CHANNELS:
                raise BrokerBadRequestError(
                    f"unknown feed channel {ch!r} (allowed: {list(_p.FEED_CHANNELS)})"
                )
        symbols = params.get("symbols") or []
        if not isinstance(symbols, list):
            raise BrokerBadRequestError("symbols must be a list")
        if not self.connected:
            raise BrokerNotConnectedError(
                "session not operational — refusing feed subscription (fail-closed; "
                "clients must re-subscribe after broker recovery)"
            )
        self._verify_symbols_attach([str(s).strip().upper() for s in symbols if str(s).strip()])
        result = self._hub.subscribe(
            client_id,
            [str(c) for c in channels],
            [str(s) for s in symbols],
            account_id=self._account_id,
        )
        logger.info(
            "feed subscription cid=%d account=%d channels=%s symbols=%s",
            client_id, self._account_id, result["channels"], result["symbols"],
        )
        return result

    def _verify_symbols_attach(self, symbols: list[str]) -> None:
        """Loud symbol-attach verification (card 003367a8; CB2 r2 rin M2).

        Empty list = all symbols (nothing to verify). With a wired feed
        source: every requested symbol must be in its live subscription
        set; a feed source WITHOUT the accessor cannot be verified and
        refuses (missing-verification is a failure, never silent). No feed
        source wired (CB2 production until CB3) → the check is impossible
        here; logged once, and the writer-side attach-stall guard covers
        the silent-zero-bar failure mode.
        """
        if not symbols:
            return
        if self._feed_source is None:
            logger.warning(
                "symbol-attach verification unavailable (no feed source wired "
                "until CB3) — writer attach-stall guard is the backstop for %s",
                symbols,
            )
            return
        getter = getattr(self._feed_source, "subscribed_symbol_names", None)
        if not callable(getter):
            raise BrokerBadRequestError(
                "cannot verify symbol attach: wired feed source exposes no "
                f"subscribed_symbol_names — refusing unverifiable symbols {symbols} "
                "(card 003367a8: unsupported symbols must fail loud, not "
                "silently yield zero bars)"
            )
        try:
            subscribed = {str(s).upper() for s in getter()}
        except AttributeError:
            # Accessor present on the class but the source does not really
            # provide it — same as missing: cannot verify → refuse loud.
            raise BrokerBadRequestError(
                f"cannot verify symbol attach for {symbols}: feed source "
                "provides no live subscription set (loud, card 003367a8)"
            ) from None
        missing = [s for s in symbols if s not in subscribed]
        if missing:
            raise BrokerBadRequestError(
                f"symbols not subscribed on the live feed: {missing} — "
                "unsupported/invalid for the account; refusing subscription "
                "(loud attach verification, card 003367a8)"
            )

    def unsubscribe_feed(self, client_id: int) -> dict:
        if self._hub is None:
            raise BrokerNotConnectedError("feed hub not wired (config error)")
        return self._hub.unsubscribe(client_id)

    def submit_order(self, params: dict, client_id: int) -> dict:
        """send-order: route ONE order on THE session; attribute fill/reject
        events back to the submitting client.

        RiskAuthority stays CONSUMER-SIDE pre-submit (CB2 ruling): the
        broker performs NO risk evaluation — it validates shape, requires
        an operational session, routes on the single session, and
        multiplexes the outcome to ``client_id``.
        """
        if self._hub is None:
            raise BrokerNotConnectedError("feed hub not wired (config error)")
        if not isinstance(params, dict):
            raise BrokerBadRequestError("send-order params must be an object")
        action = str(params.get("action", "open"))
        if action not in ("open", "close"):
            raise BrokerBadRequestError("action must be 'open' or 'close'")
        if action == "open":
            if not str(params.get("symbol", "")).strip():
                raise BrokerBadRequestError("send-order requires symbol")
            volume = params.get("volume_lots")
            if not isinstance(volume, (int, float)) or volume <= 0:
                raise BrokerBadRequestError("send-order requires positive volume_lots")
            if str(params.get("side", "")).strip().lower() not in ("buy", "sell", "long", "short"):
                raise BrokerBadRequestError("send-order requires side buy/sell")
            # Card b761beaf A3: the IPC order surface is MARKET + LIMIT.
            # LIMIT requires a positive price. Shape errors are
            # E_BAD_REQUEST — distinguishable from session-state failures.
            otype = str(params.get("type", "market")).strip().lower()
            if otype not in ("market", "limit"):
                raise BrokerBadRequestError(
                    f"send-order type must be 'market' or 'limit', got {otype!r}"
                )
            if otype == "limit":
                price = params.get("price")
                if not isinstance(price, (int, float)) or isinstance(price, bool) \
                        or float(price) <= 0:
                    raise BrokerBadRequestError(
                        "limit order requires a positive numeric 'price'"
                    )
        else:
            pid = params.get("position_id")
            if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
                raise BrokerBadRequestError("close requires integer position_id")
            # Card 0b27abc1: explicit positive volume at the IPC edge too
            # (E_BAD_REQUEST) — kills the silent 0.01 partial-close
            # default before it can reach the session.
            volume = params.get("volume_lots")
            if not isinstance(volume, (int, float)) or isinstance(volume, bool) \
                    or float(volume) <= 0:
                raise BrokerBadRequestError(
                    "close requires explicit positive volume_lots"
                )
        if not self.connected or self._session is None:
            raise BrokerNotConnectedError(
                "session not operational — order NOT submitted (fail-closed)"
            )
        if self._order_submit_fn is None:
            raise BrokerNotConnectedError("order submit not wired (config error)")
        submit_params = dict(params)
        provisional_routes: set[str] = set()

        def route_order(order_id: str) -> None:
            oid = str(order_id)
            provisional_routes.add(oid)
            self._hub.route_order(oid, client_id, account_id=self._account_id)

        submit_params["_route_order"] = route_order
        try:
            result = self._order_submit_fn(self._session, self._account_id, submit_params)
        except Exception:
            for oid in provisional_routes:
                self._hub.unroute_order(oid, client_id, account_id=self._account_id)
            raise
        order_id = str(result.get("order_id", ""))
        if not order_id:
            for oid in provisional_routes:
                self._hub.unroute_order(oid, client_id, account_id=self._account_id)
            raise BrokerNotConnectedError(
                "order submit returned no order_id — refusing unattributable order"
            )
        for oid in provisional_routes:
            if oid != order_id:
                self._hub.unroute_order(oid, client_id, account_id=self._account_id)
        if order_id not in provisional_routes:
            self._hub.route_order(order_id, client_id, account_id=self._account_id)
        logger.info(
            "send-order routed: order_id=%s cid=%d account=%d action=%s symbol=%s",
            order_id, client_id, self._account_id, action, params.get("symbol"),
        )
        return result

    # ── Card 51f6e373 (D2): amend-position ────────────────────────────

    def _resolve_amend_fn(self) -> Callable[..., dict]:
        """Injected amend seam, else the in-module SessionOrderApi default.

        The default instance is cached per SESSION OBJECT (a reconnect
        builds a fresh session → fresh SessionOrderApi with empty symbol
        caches, mirroring session_owner's drop-then-reconnect posture).
        """
        if self._amend_fn is not None:
            return self._amend_fn
        with self._order_api_lock:
            cached = self._default_order_api
            if cached is None or getattr(cached, "_session", None) is not self._session:
                cached = SessionOrderApi(self._session, self._account_id)
                self._default_order_api = cached
        return cached.amend_position_sltp

    def amend_position(self, params: dict) -> dict:
        """amend-position: amend ONE open position's server-side SL/TP on
        THE session (card 51f6e373, D2).

        Request params: ``{position_id, sl?, tp?, ref_price, timeout?}``.
        ``ref_price`` is the CALLER-resolved current market reference for
        the protective-side gate — the broker does not fetch quotes for
        this path, so an absent/ref_price-less request is a shape error
        (``E_BAD_REQUEST``), never a guessed check. The adapter layer
        (``SessionOrderApi.amend_position_sltp``) enforces the fail-closed
        protective-side gate + position existence BEFORE any wire send;
        shape errors surface as ``E_BAD_REQUEST``, session-state errors as
        ``E_NOT_CONNECTED`` (same split as send-order, CB2 r2).

        The verdict is STRUCTURAL (submitted ack / rejected /
        indeterminate) — amend fill semantics are unverified on the live
        wire; callers re-verify via ``positions()`` (server truth). Auto
        remediation is config-gated OFF (arming is Ava-only, post-merge);
        this wire method itself carries no policy — policy lives in
        ``scripts/ops/remediate_position_sl.py``.
        """
        if not isinstance(params, dict):
            raise BrokerBadRequestError("amend-position params must be an object")
        pid = params.get("position_id")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            raise BrokerBadRequestError(
                "amend-position requires a positive integer position_id"
            )
        sl = params.get("sl")
        tp = params.get("tp")
        for name, value in (("sl", sl), ("tp", tp)):
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or float(value) <= 0
            ):
                raise BrokerBadRequestError(
                    f"amend-position {name} must be a positive finite price"
                )
        if sl is None and tp is None:
            raise BrokerBadRequestError(
                "amend-position requires sl and/or tp — nothing to amend"
            )
        ref_price = params.get("ref_price")
        if (
            isinstance(ref_price, bool)
            or not isinstance(ref_price, (int, float))
            or not math.isfinite(float(ref_price))
            or float(ref_price) <= 0
        ):
            raise BrokerBadRequestError(
                "amend-position requires a positive finite ref_price "
                "(the protective-side check reference — never guessed "
                "broker-side)"
            )
        if not self.connected or self._session is None:
            raise BrokerNotConnectedError(
                "session not operational — amend NOT sent (fail-closed)"
            )
        fn = self._resolve_amend_fn()
        timeout = params.get("timeout")
        kwargs: dict[str, Any] = {
            "sl": float(sl) if sl is not None else None,
            "tp": float(tp) if tp is not None else None,
            "ref_price": float(ref_price),
        }
        if timeout is not None:
            kwargs["timeout"] = float(timeout)
        with self._amend_inflight_lock:
            if int(pid) in self._amend_inflight:
                raise BrokerUnavailableError(
                    f"amend already in flight for position {pid}"
                )
            self._amend_inflight.add(int(pid))
        try:
            result = fn(int(pid), **kwargs)
        finally:
            with self._amend_inflight_lock:
                self._amend_inflight.discard(int(pid))
        logger.info(
            "amend-position handled: position_id=%s status=%s sl=%s tp=%s "
            "error_code=%s",
            pid, result.get("status"), sl, tp, result.get("error_code"),
        )
        return result

    # ── CB3-lite: paged history pull (card 4347c1e3) ────────────────────────

    def fetch_trendbars(self, params: dict) -> dict:
        """fetch-trendbars: ONE page of historical bars (frozen contract).

        Server side of the FROZEN wire contract documented in the
        ``ctrader_broker.protocol`` docstring (CB3-lite, card 4347c1e3).

        Request params: ``{symbol, timeframe, start_ts, end_ts, limit}``.
        Result: ``{symbol, timeframe, start_ts, end_ts, bars, count,
        has_more, next_start_ts, as_of}`` — bars ascending by period-start
        ``ts``, all inside ``[start_ts, end_ts]``, at most ``limit`` of
        them. Pages are DISJOINT and ascending because the client cursor
        (``next_start_ts``) is the ts of the first UNSERVED bar (strictly
        greater than this page's ``start_ts``, ``≤ end_ts``); when
        ``has_more`` is false ``next_start_ts`` is ``None``. Gaps inside
        the window are honestly EMPTY — never fabricated.

        Request-SHAPE failures (empty symbol, unknown/empty timeframe,
        non-int timestamps, ``end_ts < start_ts``, ``limit`` outside
        1..MAX_TRENDBARS_PER_PAGE) raise :class:`BrokerBadRequestError` →
        wire ``E_BAD_REQUEST`` (fix-your-request). Session-STATE failures
        (session not operational, or no trendbars source wired) raise
        :class:`BrokerNotConnectedError` → ``E_NOT_CONNECTED`` (transient,
        retry later) — the same shape/state split as subscribe-feed
        (CB2 r2).

        Bars come from the injected ``trendbars_fn`` seam (same pattern as
        ``positions_fn``; production wiring is a composition decision, not
        this file's). The seam is called as ``trendbars_fn(session, symbol,
        timeframe, start_ts, end_ts, limit=n)`` where ``n`` is one MORE
        than the requested page size — it must return at most ``n``
        wire-shape bar dicts ``{ts, open, high, low, close, volume}``
        (JSON-safe numbers, ``ts`` = period-start epoch seconds, ascending)
        from within the window; out-of-window rows are dropped here and the
        remainder is ordered defensively, so the frozen paging invariants
        hold no matter what the source serves.
        """
        from ctrader_broker import protocol as _p  # lazy, mirrors subscribe-feed

        symbol = params.get("symbol")
        if not isinstance(symbol, str) or not symbol.strip():
            raise BrokerBadRequestError(
                "fetch-trendbars requires non-empty symbol"
            )
        symbol = symbol.strip().upper()
        timeframe = params.get("timeframe")
        if not isinstance(timeframe, str) or not timeframe.strip():
            raise BrokerBadRequestError(
                "fetch-trendbars requires a timeframe (one of "
                f"{list(_TRENDBARS_PERIODS)})"
            )
        timeframe = timeframe.strip().upper()
        if timeframe not in _TRENDBARS_PERIODS:
            raise BrokerBadRequestError(
                f"unknown timeframe {timeframe!r} "
                f"(allowed: {list(_TRENDBARS_PERIODS)})"
            )
        start_ts = params.get("start_ts")
        end_ts = params.get("end_ts")
        if (
            not isinstance(start_ts, int) or isinstance(start_ts, bool)
            or not isinstance(end_ts, int) or isinstance(end_ts, bool)
        ):
            raise BrokerBadRequestError(
                "fetch-trendbars start_ts/end_ts must be integers "
                "(epoch seconds)"
            )
        if end_ts < start_ts:
            raise BrokerBadRequestError(
                f"fetch-trendbars end_ts={end_ts} < start_ts={start_ts}"
            )
        limit = params.get("limit")
        if limit is None:
            limit = _p.MAX_TRENDBARS_PER_PAGE
        if (
            not isinstance(limit, int) or isinstance(limit, bool)
            or limit < 1 or limit > _p.MAX_TRENDBARS_PER_PAGE
        ):
            raise BrokerBadRequestError(
                f"fetch-trendbars limit must be 1..{_p.MAX_TRENDBARS_PER_PAGE}, "
                f"got {limit!r}"
            )
        if not self.connected or self._session is None:
            raise BrokerNotConnectedError(
                "session not operational — no trendbars served (fail-closed)"
            )
        if self._trendbars_fn is None:
            raise BrokerNotConnectedError(
                "trendbars query not wired (CB3-lite config error)"
            )
        rows = self._trendbars_fn(
            self._session, symbol, timeframe, start_ts, end_ts,
            limit=limit + 1,  # one extra → has_more detection
        )
        windowed = sorted(
            (r for r in (rows or []) if start_ts <= int(r["ts"]) <= end_ts),
            key=lambda r: int(r["ts"]),
        )
        has_more = len(windowed) > limit
        bars = windowed[:limit]
        return {
            "symbol": symbol,
            "timeframe": timeframe,
            "start_ts": start_ts,
            "end_ts": end_ts,
            "bars": bars,
            "count": len(bars),
            "has_more": has_more,
            "next_start_ts": int(windowed[limit]["ts"]) if has_more else None,
            "as_of": _iso(_utcnow()),
        }

    # ── Deals-history: paged deal pull (card 21f19906) ──────────────

    def deals_history(self, params: dict) -> dict:
        """deals-history: ONE page of server-truth deals (frozen contract).

        Server side of the wire contract documented in the
        ``ctrader_broker.protocol`` docstring (card 21f19906).

        Request params: ``{from_ms, to_ms, limit?, cursor_deal_id?}`` —
        epoch-ms window, inclusive; ``cursor_deal_id`` is the KEYSET
        continuation token (page 2+: only rows with key strictly
        greater than ``(from_ms, cursor_deal_id)`` are served). Result:
        ``{from_ms, to_ms, deals, count, has_more, next_from_ms,
        next_deal_id, as_of}`` — deals ascending by ``(executed_ms,
        deal_id)``, at most ``limit`` of them. Pages are disjoint and
        ascending because the client replays the LAST SERVED KEY as the
        next cursor — same-millisecond deals straddle a page boundary
        without being skipped (a plain ``+1ms`` cursor would drop them)
        or stalling (a plain ``from_ms`` cursor would re-serve the same
        prefix forever). When ``has_more`` is false BOTH ``next_from_ms``
        and ``next_deal_id`` are ``None``.

        Request-SHAPE failures (non-int timestamps, ``to_ms < from_ms``,
        ``limit`` outside 1..MAX_DEALS_PER_PAGE, non-int
        ``cursor_deal_id``) raise :class:`BrokerBadRequestError` →
        ``E_BAD_REQUEST``. Session-STATE failures (session down / seam
        unwired) raise :class:`BrokerNotConnectedError` →
        ``E_NOT_CONNECTED`` — the same shape/state split as
        subscribe-feed (CB2 r2) and fetch-trendbars.

        Deals come from the injected ``deals_fn`` seam (same pattern as
        ``trendbars_fn``), called as ``deals_fn(session, from_ms,
        to_ms, max_rows=limit + 1)`` — it must return at most that many
        wire-shape deal dicts within the window. Out-of-window rows and
        rows at-or-before the keyset cursor are dropped here; ordering
        is defensive, so paging invariants hold regardless of provider
        ordering. Soundness under a CURSOR-BLIND prefix provider (F2):
        a FULL prefix (clipped at max_rows) always yields
        ``has_more=true`` — completeness is never claimed from a
        clipped page; a non-full prefix means the tail was fully
        enumerated and ``has_more=false`` is honest; a FULL prefix
        entirely consumed by the keyset drop (zero survivors — cursor
        underivable, prefix stuck) raises here → ``E_INTERNAL`` — as
        does a contradictory provider page (``hasMore`` signaled while
        fewer rows than asked are served, raised inside the seam).
        Loud, never silently truncated (card 21f19906 postmortem §2 /
        Rin r1 F2).
        """
        from ctrader_broker import protocol as _p  # lazy, mirrors subscribe-feed

        from_ms = params.get("from_ms")
        to_ms = params.get("to_ms")
        if (
            not isinstance(from_ms, int) or isinstance(from_ms, bool)
            or not isinstance(to_ms, int) or isinstance(to_ms, bool)
        ):
            raise BrokerBadRequestError(
                "deals-history from_ms/to_ms must be integers (epoch ms)"
            )
        if to_ms < from_ms:
            raise BrokerBadRequestError(
                f"deals-history to_ms={to_ms} < from_ms={from_ms}"
            )
        cursor_deal_id = params.get("cursor_deal_id")
        if cursor_deal_id is not None and (
            not isinstance(cursor_deal_id, int) or isinstance(cursor_deal_id, bool)
        ):
            raise BrokerBadRequestError(
                "deals-history cursor_deal_id must be an integer when present"
            )
        limit = params.get("limit")
        if limit is None:
            limit = _p.MAX_DEALS_PER_PAGE
        if (
            not isinstance(limit, int) or isinstance(limit, bool)
            or limit < 1 or limit > _p.MAX_DEALS_PER_PAGE
        ):
            raise BrokerBadRequestError(
                f"deals-history limit must be 1..{_p.MAX_DEALS_PER_PAGE}, "
                f"got {limit!r}"
            )
        if not self.connected or self._session is None:
            raise BrokerNotConnectedError(
                "session not operational — no deals served (fail-closed)"
            )
        if self._deals_fn is None:
            raise BrokerNotConnectedError(
                "deals-history query not wired (card 21f19906 config error)"
            )
        rows = self._deals_fn(
            self._session, from_ms, to_ms,
            max_rows=limit + 1,  # one extra → has_more detection
        )

        def _key(r: dict) -> tuple[int, int]:
            return (int(r.get("executed_ms", 0)), int(r.get("deal_id", 0)))

        raw_served = len(rows or [])
        windowed = [
            r for r in (rows or [])
            if from_ms <= int(r.get("executed_ms", 0)) <= to_ms
        ]
        if cursor_deal_id is not None:
            cursor_key = (from_ms, int(cursor_deal_id))
            kept = [r for r in windowed if _key(r) > cursor_key]
            dropped = len(windowed) - len(kept)
        else:
            kept = list(windowed)
            dropped = 0
        kept.sort(key=_key)

        # F2 (Rin r1) — soundness with a CURSOR-BLIND prefix provider.
        # The provider wire has NO cursor field: every call returns the
        # first max_rows rows from from_ms (a prefix fetch). Three
        # facts drive the logic:
        #   * raw_served < max_rows  → the prefix reached the window
        #     tail; everything from cursor_ms onward was enumerated →
        #     has_more=false is HONEST even when rows were dropped.
        #   * raw_served >= max_rows (FULL prefix) → rows MAY exist
        #     beyond the served prefix → has_more MUST be true (never
        #     claim completeness from a clipped page), cursor = last
        #     kept row's key.
        #   * FULL prefix + every served row consumed by the keyset
        #     drop (kept == 0) → the cursor cannot advance AND the
        #     prefix is stuck at the cluster start — completeness past
        #     this same-millisecond cluster is UNPROVABLE → FAIL
        #     CLOSED (loud), never a false has_more=false.
        raw_full = raw_served >= limit + 1
        if raw_full and dropped > 0 and not kept:
            raise RuntimeError(
                "deals-history: keyset continuation dropped "
                f"{dropped} served rows from a FULL provider prefix "
                f"({raw_served} rows, maxRows={limit + 1}) with ZERO "
                "survivors — the provider wire has no cursor field, so "
                "completeness past this same-millisecond cluster "
                "boundary is UNPROVABLE (card 21f19906 F2: fail-closed, "
                "never silently truncated)"
            )
        has_more = raw_full or len(kept) > limit
        deals = kept[:limit]
        if has_more and not deals:
            # Unreachable under limit >= 1 (has_more ⇒ len(windowed) >
            # limit ≥ 1); kept as a loud structural guard.
            raise RuntimeError(
                "deals-history: has_more with empty page — structural "
                "invariant violated"
            )
        last = deals[-1] if deals else None
        return {
            "from_ms": from_ms,
            "to_ms": to_ms,
            "deals": deals,
            "count": len(deals),
            "has_more": has_more,
            "next_from_ms": int(last["executed_ms"]) if has_more else None,
            "next_deal_id": int(last["deal_id"]) if has_more else None,
            "as_of": _iso(_utcnow()),
        }

    def auth_check(self) -> dict:
        """auth-check: verified authentication evidence via THE session.

        CB2 migration of the credential probe's verdict check: the probe
        no longer opens its own transport; it asks the broker. The
        injected ``app_auth_fn`` performs a real ProtoOAApplicationAuth
        round-trip on the owned session when the adapter supports it;
        otherwise the broker's own authenticated state (AC-1 chain) is
        reported with an explicit ``mode`` so the evidence class is
        never ambiguous.
        """
        if not self.connected:
            raise BrokerNotConnectedError("session not operational — auth-check fails closed")
        if self._app_auth_fn is not None:
            out = dict(self._app_auth_fn(self._session))
            out.setdefault("authenticated", True)
            out.setdefault("mode", "app_auth_roundtrip")
            out["account_id"] = self._account_id
            return out
        # No app-auth probe wired: report the session's own authenticated
        # state (connection chain drove to AUTHENTICATED at connect).
        authenticated = (
            getattr(self._conn_state, "state", None) is not None
            and str(getattr(self._conn_state.state, "value", "")) == "authenticated"
        )
        if not authenticated:
            raise BrokerNotConnectedError(
                "session connection state is not AUTHENTICATED — auth-check fails closed"
            )
        return {
            "authenticated": True,
            "mode": "session_authenticated_state",
            "account_id": self._account_id,
        }

    # ── CB2: feed-source wiring + event emitters ───────────────────────────

    def _wire_feed_source(self) -> None:
        """Duck-typed wiring of the broker's market/order EVENT SOURCE.

        THREADING CONTRACT (CB2 r2 — rin M3; the previous "safe for that"
        claim was FALSE): feed-source callbacks (the emit_* methods below)
        run on ADAPTER threads, and the hub/IPC selectors arm/flush state
        machine is NOT thread-safe — a concurrent register/unregister can
        downgrade a WRITE mask and strand outbox frames, or trip the
        double-register guard and drop a healthy client. Therefore emit_*
        NEVER touch the hub cross-thread: they enqueue closures on a
        thread-safe :class:`queue.Queue`, and the supervisor loop drains
        it (meth:`drain_events`) so every hub fanout and selector mutation
        happens on the loop thread.

        CB3 will re-point the engine's feed; today ``feed_source`` may be
        None (no live fanout — subscriptions still validate) and every
        hook below is optional on the source object.
        """
        fs = self._feed_source
        if fs is None:
            logger.info("feed source: none wired (no live bar/tick fanout until CB3)")
            return
        on_tick = getattr(fs, "on_tick", None)
        if callable(on_tick):
            on_tick(self.emit_tick)
        reg = getattr(fs, "register_callback", None)
        if callable(reg):
            reg("on_order_filled", self.emit_order_filled)
            reg("on_order_rejected", self.emit_order_rejected)
        on_bar = getattr(fs, "on_bar_closed", None)
        if callable(on_bar):
            on_bar(self.emit_bar)
        logger.info("feed source wired: %s", type(fs).__name__)

    # ── CB2 r2: thread-safe event hand-off into the supervisor loop ────────

    def _enqueue_event(self, fn: Callable[[], None]) -> None:
        """Marshal one adapter-thread event onto the supervisor loop.

        The queue is the ONLY cross-thread surface (thread-safe by
        construction); the closure runs later on the loop thread via
        :meth:`drain_events`. A full/unbounded queue cannot strand frames:
        queue.Queue is unbounded by design and drain_events runs every
        loop turn (sub-poll-time latency).
        """
        self._event_queue.put(fn)

    def drain_events(self, limit: int = 256) -> int:
        """Run queued adapter-thread events ON THE SUPERVISOR THREAD.

        Called by the service loop once per turn (before ipc.poll).
        Returns the number of events drained. A failing event is logged
        loudly and dropped — one malformed event must not wedge the loop
        (a dropped bar is recoverable via the writer's gap ledger; a wedged
        loop would strand every outbox).
        """
        drained = 0
        while drained < limit:
            try:
                fn = self._event_queue.get_nowait()
            except queue.Empty:
                break
            drained += 1
            try:
                fn()
            except Exception:  # noqa: BLE001 — loud log, loop must live on
                logger.exception("queued feed event failed — dropped (loud)")
        return drained

    def emit_bar(self, bar_key: str, bar: dict) -> None:
        """Fan out one closed bar (adapter thread → queue → loop).

        Datetime-safe JSON: ISO timestamps. The payload is serialized
        HERE (producer thread) so the loop-side closure only touches the
        hub."""
        if self._hub is None:
            return
        from datetime import datetime as _dt
        key = str(bar_key)
        symbol = str(bar.get("symbol", key.partition(":")[0]))
        data: dict[str, Any] = {}
        for k, v in bar.items():
            data[k] = v.isoformat() if isinstance(v, _dt) else v
        data["bar_key"] = key
        # Period minutes so consumers can rebuild 'SYMBOL:minutes' keys.
        period = key.partition(":")[2]
        if period.startswith("M") and period[1:].isdigit():
            data.setdefault("period_minutes", int(period[1:]))
        # Card adeb77e3: additive account_id on every event frame.
        data["account_id"] = self._account_id
        symbol = str(bar.get("symbol", key.partition(":")[0]))
        self._enqueue_event(
            lambda hub=self._hub, data=data, symbol=symbol, acct=self._account_id:
            hub.fanout("bar", data, symbol=symbol, account_id=acct)
        )

    def emit_tick(self, tick: Any) -> None:
        if self._hub is None:
            return
        data = tick if isinstance(tick, dict) else {
            k: getattr(tick, k) for k in ("symbol", "ts", "bid", "ask", "price", "volume")
            if getattr(tick, k, None) is not None
        }
        # Datetime-safe JSON (card 49ede470 round 2): mirror emit_bar — the
        # payload is json.dumps'd in FeedHub.fanout → protocol.encode_event,
        # and a raw datetime (SessionFeedSource tick ``ts``) raised
        # TypeError: not JSON serializable, dropping EVERY tick at fanout.
        from datetime import datetime as _dt
        data = {
            k: (v.isoformat() if isinstance(v, _dt) else v)
            for k, v in data.items()
        }
        symbol = str(data.get("symbol", ""))
        if not symbol:
            logger.error("feed source emitted symbol-less tick — fanout refused (loud)")
            return
        # Card adeb77e3: additive account_id on every event frame.
        data["account_id"] = self._account_id
        self._enqueue_event(
            lambda hub=self._hub, data=data, symbol=symbol, acct=self._account_id:
            hub.fanout("tick", data, symbol=symbol, account_id=acct)
        )

    def emit_order_filled(self, order: Any, message: Any = None) -> None:
        if self._hub is None:
            return
        order_id = str(getattr(order, "order_id", "") or "")
        payload = {
            "status": str(getattr(order, "status", "")),
            "position_id": getattr(order, "position_id", None),
            "filled_price": getattr(order, "filled_price", None),
            "account_id": self._account_id,
        }
        self._enqueue_event(
            lambda hub=self._hub, oid=order_id, payload=payload, acct=self._account_id:
            hub.emit_order_event(oid, "filled", payload, account_id=acct)
        )

    def emit_order_rejected(self, order: Any, message: Any = None, reason: Any = None) -> None:
        if self._hub is None:
            return
        order_id = str(getattr(order, "order_id", "") or "")
        # Card b761beaf rin-r1 LOW-2: SessionOrderApi builds the reason
        # from the error event's errorCode + description on ``order`` —
        # prefer it over ``message`` (which binds the raw proto payload;
        # str(proto) is a verbose dump, not a reason).
        reason_text = (
            reason if reason is not None
            else (getattr(order, "reason", None) or message or "unknown")
        )
        payload = {
            "status": str(getattr(order, "status", "")),
            "reason": str(reason_text),
            "account_id": self._account_id,
        }
        self._enqueue_event(
            lambda hub=self._hub, oid=order_id, payload=payload, acct=self._account_id:
            hub.emit_order_event(oid, "rejected", payload, account_id=acct)
        )

    def emit_position(self, position: dict) -> None:
        if self._hub is None:
            return
        row = dict(position)
        row["account_id"] = self._account_id
        symbol = str(row.get("symbol", "*"))
        self._enqueue_event(
            lambda hub=self._hub, row=row, symbol=symbol, acct=self._account_id:
            hub.fanout("positions", row, symbol=symbol, account_id=acct)
        )

    def _positions_push_job(self) -> None:
        """Schedule positions I/O off the supervisor and publish on drain."""
        if self._hub is None or self._hub.subscriber_count(
            "positions", account_id=self._account_id
        ) == 0:
            return
        if self.positions_push_dispatch_cb is not None:
            if self.positions_push_dispatch_cb(self):
                return
            # A full query lane is fail-loud (rate-limited to one warning per
            # interval); the next periodic push catches up.
            now = self._clock()
            if now - self._positions_push_skip_warned_at >= _POSITIONS_PUSH_SKIP_WARN_INTERVAL_S:
                self._positions_push_skip_warned_at = now
                logger.warning(
                    "positions push skipped for account %d: IPC query lane full; "
                    "the next periodic push catches up",
                    self._account_id,
                )
            return
        logger.error("positions push dispatcher is not wired; skipping push")

    def _publish_positions_push(self, snap: dict | None) -> None:
        if self._hub is None:
            return
        if snap is None:
            self._hub.fanout(
                "positions", {"state": "disconnected", "account_id": self._account_id},
                account_id=self._account_id,
            )
            return
        for row in snap.get("positions", []):
            self._hub.fanout(
                "positions", {"state": "live", "account_id": self._account_id, **row},
                symbol=str(row.get("symbol", "*")), account_id=self._account_id,
            )

    # ── Properties / helpers ───────────────────────────────────────────────

    @property
    def account_id(self) -> int:
        """THE owned account id (card adeb77e3: IPC account routing key)."""
        return int(self._account_id)

    @property
    def role(self) -> str:
        """'primary' | 'secondary' (halt semantics differ by role)."""
        return self._role

    @property
    def halted(self) -> bool:
        """True after a SECONDARY permanent halt (non-fatal; process lives)."""
        return self._halted

    @property
    def halted_reason(self) -> str | None:
        return self._halted_reason

    @property
    def connected(self) -> bool:
        return bool(self._session is not None and self._session.is_operational)

    @property
    def session(self) -> Any:
        """The owned session object (for teardown only — NEVER handed to
        consumers as a direct-connect path)."""
        return self._session

    def _conn_begin_connect(self) -> None:
        """Drive the ConnectionStateManager to CONNECTING via legal steps."""
        state = self._conn_state.state
        if state is ConnectionState.FAILED:
            self._conn_state.reset()  # FAILED → DISCONNECTED (table-legal)
        if self._conn_state.state is not ConnectionState.CONNECTING:
            self._conn_state.transition_to(ConnectionState.DISCONNECTED, reason="begin_connect")
            self._conn_state.transition_to(ConnectionState.CONNECTING, reason="begin_connect")

    def _conn_drive_chain(self, chain: tuple[ConnectionState, ...], *, reason: str) -> None:
        for step in chain:
            if not self._conn_state.transition_to(step, reason=reason):
                break  # rejected (e.g. intermediate already applied) — stop

    def _session_state_str(self) -> str:
        if self._session is None:
            return "disconnected"
        state = getattr(self._session, "state", None)
        return str(getattr(state, "value", state))

    def _tier_of(self, code: str | None) -> ErrorTier:
        if code in ("NOT_LOGGED_IN", "AUTH_EXPIRED", "TOKEN_INVALIDATED", "ACCOUNT_DISABLED"):
            return ErrorTier.TIER_3B_SYSTEM
        if code in ("SERVER_NOT_READY", "REQUEST_TIMEOUT", "TOO_MANY_REQUESTS"):
            return ErrorTier.TIER_2_BACKOFF
        return ErrorTier.TIER_1_TRANSIENT

    def _schedule_next_connect(self, delay_s: float) -> None:
        self._schedule(_Timer("connect", self._clock() + max(0.05, delay_s), self._connect_job))

    def _schedule(self, timer: _Timer) -> None:
        self._timers = [t for t in self._timers if t.name != timer.name]
        self._timers.append(timer)

    def _halt(self, exit_code: int, *, reason: str | None = None) -> None:
        """Permanent halt, role-dependent (card adeb77e3 design decision 6).

        PRIMARY: today's contract, unchanged — ``halt_cb(exit_code)`` → the
        process exits (2 = human-required; systemd keeps the unit down).
        SECONDARY: LOUD and NON-fatal — CRITICAL log, ``halted`` recorded,
        ALL timers cleared (reconnects/token checks stop), the process
        keeps serving every other account, ``status.accounts[id]`` shows
        ``halted``/``halted_reason``, and health aggregates unhealthy.
        """
        if self._role != "primary":
            self._halted = True
            self._halted_reason = reason or f"halt-exit-{exit_code}"
            self._timers.clear()
            logger.critical(
                "SECONDARY account %d PERMANENT HALT (%s) — NON-FATAL: broker "
                "keeps serving remaining accounts; this account's reconnects "
                "are stopped (card adeb77e3 design decision 6)",
                self._account_id, self._halted_reason,
            )
            return
        self._stop_requested = True
        if self._halt_cb is not None:
            self._halt_cb(exit_code)

    @staticmethod
    def _position_to_dict(row: Any) -> dict:
        """Serialize an account_state.Position (Decimal-safe) to JSON."""
        from decimal import Decimal

        out: dict[str, Any] = {}
        for key, value in (
            ("position_id", getattr(row, "position_id", None)),
            ("symbol", getattr(row, "symbol", None)),
            ("side", getattr(row, "side", None)),
            ("volume_lots", getattr(row, "volume_lots", None)),
            ("volume_lots_proven", getattr(row, "volume_lots_proven", True)),
            ("entry_price", getattr(row, "entry_price", None)),
            ("sl", getattr(row, "sl", None)),
            ("tp", getattr(row, "tp", None)),
            ("unrealized_pnl", getattr(row, "unrealized_pnl", None)),
        ):
            if isinstance(value, Decimal):
                out[key] = str(value)
            else:
                out[key] = value
        open_time = getattr(row, "open_time", None)
        out["open_time"] = _iso(open_time) if open_time is not None else None
        return out

    @staticmethod
    def _order_to_dict(row: Any) -> dict:
        """Serialize an account_state.PendingOrder (Decimal-safe) to JSON."""
        from decimal import Decimal

        out: dict[str, Any] = {}
        for key, value in (
            ("order_id", getattr(row, "order_id", None)),
            ("position_id", getattr(row, "position_id", None)),
            ("symbol", getattr(row, "symbol", None)),
            ("side", getattr(row, "side", None)),
            ("order_type", getattr(row, "order_type", None)),
            ("price", getattr(row, "price", None)),
            ("volume_lots", getattr(row, "volume_lots", None)),
            ("volume_lots_proven", getattr(row, "volume_lots_proven", True)),
            ("stop_loss", getattr(row, "stop_loss", None)),
            ("take_profit", getattr(row, "take_profit", None)),
            ("status", getattr(row, "status", None)),
            ("comment", getattr(row, "comment", None)),
        ):
            if isinstance(value, Decimal):
                out[key] = str(value)
            else:
                out[key] = value
        creation_time = getattr(row, "creation_time", None)
        out["creation_time"] = _iso(creation_time) if creation_time is not None else None
        return out

